import json
import logging
import os
import re
import secrets
import threading
import time
import uuid
from collections import defaultdict, deque
from functools import wraps
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen

from ariadne import QueryType, graphql_sync, make_executable_schema
from ariadne.explorer import ExplorerGraphiQL
from flask import Flask, Response, g, jsonify, request, send_from_directory, stream_with_context
from flask_cors import CORS
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from werkzeug.exceptions import HTTPException
from werkzeug.security import check_password_hash, generate_password_hash
from google import genai
import yt_dlp
from ytmusicapi import YTMusic

from voice_control import init_voice, voice_bp  # voice commands + VS Code theme sync

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
VERDANT_ROOT = os.path.abspath(os.path.join(BASE_DIR, ".."))

# ---------------------------------------------------------------- Security configuration
logging.basicConfig(level=logging.INFO)
log = logging.getLogger("verdant")

PORT = int(os.environ.get("PORT", "4000"))
HOST = os.environ.get("HOST", "127.0.0.1").strip() or "127.0.0.1"          # loopback by default; set HOST=0.0.0.0 only behind a proper server
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
IS_DEBUG = os.environ.get("FLASK_DEBUG", "0") == "1" and HOST in LOOPBACK_HOSTS   # debug is never allowed on a public interface

# static_folder=None: the project folder is NOT served. Only index.html and /assets are exposed (see routes below).
app = Flask(__name__, static_folder=None)
app.config["MAX_CONTENT_LENGTH"] = 1 * 1024 * 1024   # reject request bodies over 1 MB

DATA_DIR = os.path.join(BASE_DIR, "data")
os.makedirs(DATA_DIR, exist_ok=True)


def _load_secret_key():
    """Signing key for login tokens: env var first, else a random key persisted to data/.secret_key."""
    env_key = os.environ.get("VERDANT_SECRET_KEY", "").strip()
    if len(env_key) >= 32:
        return env_key
    key_path = os.path.join(DATA_DIR, ".secret_key")
    try:
        with open(key_path, "r", encoding="utf-8") as fh:
            stored = fh.read().strip()
            if len(stored) >= 32:
                return stored
    except OSError:
        pass
    new_key = secrets.token_hex(32)
    with open(key_path, "w", encoding="utf-8") as fh:
        fh.write(new_key)
    try:
        os.chmod(key_path, 0o600)
    except OSError:
        pass
    return new_key


app.config["SECRET_KEY"] = _load_secret_key()
_token_signer = URLSafeTimedSerializer(app.config["SECRET_KEY"], salt="verdant-auth-v1")
TOKEN_MAX_AGE = 7 * 24 * 3600

_default_origins = f"http://localhost:{PORT},http://127.0.0.1:{PORT}"
ALLOWED_ORIGINS = [o.strip() for o in os.environ.get("CORS_ORIGINS", _default_origins).split(",") if o.strip() and o.strip() != "*"]
CORS(
    app,
    resources={r"/api/*": {"origins": ALLOWED_ORIGINS}, r"/graphql": {"origins": ALLOWED_ORIGINS}},
    allow_headers=["Content-Type", "Authorization"],
    methods=["GET", "POST", "DELETE", "OPTIONS"],
    supports_credentials=False,
    max_age=600,
)

ytmusic = YTMusic()

# ---- yt-dlp environment options (Render/datacenter IPs are often bot-checked by YouTube) ----
# Optional env vars on Render:
#   YT_COOKIES   = full contents of a Netscape-format cookies.txt exported from a *throwaway* Google account
#   YTDLP_PROXY  = e.g. http://user:pass@host:port (residential proxy), only if cookies alone are not enough
_YT_COOKIE_PATH = ""
if os.environ.get("YT_COOKIES", "").strip():
    try:
        _YT_COOKIE_PATH = os.path.join("/tmp", "yt_cookies.txt")
        with open(_YT_COOKIE_PATH, "w", encoding="utf-8") as _fh:
            _fh.write(os.environ["YT_COOKIES"].strip() + "\n")
    except OSError:
        _YT_COOKIE_PATH = ""
LAST_STREAM_ERROR = {"msg": "", "at": 0}
_BOT_BLOCK_UNTIL = 0.0


def _ydl_env_opts():
    opts = {}
    if _YT_COOKIE_PATH:
        opts["cookiefile"] = _YT_COOKIE_PATH
    if os.environ.get("YTDLP_PROXY", "").strip():
        opts["proxy"] = os.environ["YTDLP_PROXY"].strip()
    return opts


GEMINI_API_KEY = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
genai_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None
init_voice(genai_client)

# Voice control can open apps / lock the PC, so it is only enabled when the server is bound to this computer only.
if HOST in LOOPBACK_HOSTS or os.environ.get("VERDANT_ENABLE_VOICE") == "1":
    app.register_blueprint(voice_bp)
else:
    log.warning("Voice/OS control routes are DISABLED because HOST=%s is not loopback.", HOST)

# ---------------------------------------------------------------- Persistent, per-user storage (JSON files in ./data)
_store_lock = threading.RLock()
USERS_FILE = os.path.join(DATA_DIR, "users.json")
PLAYLISTS_FILE = os.path.join(DATA_DIR, "playlists.json")


def _load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
            return data if isinstance(data, type(default)) else default
    except (OSError, ValueError):
        return default


def _save_json(path, obj):
    tmp = f"{path}.{uuid.uuid4().hex}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


users = _load_json(USERS_FILE, {})                 # email -> {id, name, email, password_hash}
playlists_by_user = _load_json(PLAYLISTS_FILE, {})  # user id -> [playlist, ...]
DEFAULT_PLAYLISTS = [
    {"id": "pl-1", "name": "Trending Worldwide Playlist", "moodKey": "trending", "tracks": [], "readOnly": True},
    {"id": "pl-2", "name": "Sunlit Meadow & Happy Playlist", "moodKey": "meadow", "tracks": [], "readOnly": True},
    {"id": "pl-3", "name": "Moonlit City & Night Playlist", "moodKey": "night", "tracks": [], "readOnly": True},
]

MOOD_QUERIES = {
    "trending": "top songs worldwide",
    "emotional": "emotional sad songs",
    "happy": "happy upbeat songs",
    "night": "late night studying",
    "forest": "calm nature forest music",
    "sunset": "evening chill music",
    "meadow": "acoustic chill music",
}

CIRCLE_COVERS = [
    "assets/44dd3.png", "assets/f502c.png", "assets/5e752.png", "assets/87a5a.png",
    "assets/fd823.png", "assets/2caae.png", "assets/81af4.png", "assets/45875.png",
    "assets/9f50a.png", "assets/b0d76.png", "assets/d9333.png", "assets/7fee5.png",
    "assets/a95f8.png", "assets/3e3cc.png", "assets/fa485.png", "assets/d9b59.png",
    "assets/b7bb6.png", "assets/0f962.png", "assets/a0330.png", "assets/5943f.png",
    "assets/4598f.png", "assets/178f7.png", "assets/024b0.png", "assets/abdc4.png",
    "assets/e808d.png", "assets/ff081.png", "assets/ffdf0.png", "assets/2c279.png",
]

YTM_PLAYLIST_CACHE = {}
STREAM_URL_CACHE = {}


def _fallback_mood_and_query(prompt_text="", mood_key=""):
    """Keep the exact natural phrase the user searched, defaulting to worldwide trending songs."""
    raw_prompt = (prompt_text or "").strip()
    p_clean = raw_prompt.lower()
    m_clean = (mood_key or "").strip().lower()

    if raw_prompt:
        if any(k in p_clean for k in ["bad day", "sad", "emotional", "down", "cry", "heartbroken", "alone", "hurt"]):
            return "emotional", raw_prompt
        if any(k in p_clean for k in ["happy", "joy", "excited", "good mood", "party", "upbeat", "cheerful", "romantic"]):
            return "happy", raw_prompt
        if any(k in p_clean for k in ["study", "studying", "coding", "code", "night", "sleep", "moon", "midnight", "focus"]):
            return "night", raw_prompt
        if any(k in p_clean for k in ["forest", "anxiety", "anxious", "rain", "calm", "peace"]):
            return "forest", raw_prompt
        if any(k in p_clean for k in ["sunset", "evening", "warm", "golden"]):
            return "sunset", raw_prompt
        return (m_clean if m_clean in MOOD_QUERIES else "trending"), raw_prompt

    resolved_mood = m_clean if m_clean in MOOD_QUERIES else "trending"
    return resolved_mood, MOOD_QUERIES[resolved_mood]


def ai_plan_mood_and_youtube_query(prompt_text="", mood_key=""):
    """Use Gemini to pick moodKey and a natural YouTube search phrase."""
    clean_prompt = clean_text(prompt_text, 300)
    fallback_mood, fallback_query = _fallback_mood_and_query(clean_prompt, mood_key)

    if not clean_prompt or not genai_client:
        return fallback_mood, fallback_query

    instruction = (
        "You help a music app turn a user's feeling or search into a moodKey and a short YouTube search query.\n"
        "Allowed moodKey values: trending, meadow, forest, night, sunset, emotional, happy.\n"
        "Write ytQuery like a normal user searching YouTube (for example: 'top songs worldwide', 'late night studying', 'romantic').\n"
        "Respond with ONLY valid JSON: {\"moodKey\": \"...\", \"ytQuery\": \"...\"}"
    )

    try:
        resp = genai_client.models.generate_content(
            model="gemini-2.5-flash",
            contents=f"{instruction}\n\nUser input: {clean_prompt}\nSuggested mood: {fallback_mood}",
        )
        raw_text = (resp.text or "").strip()
        match = re.search(r"\{.*\}", raw_text, re.DOTALL)
        if match:
            parsed = json.loads(match.group(0))
            ai_mood = (parsed.get("moodKey") or fallback_mood).strip().lower()
            ai_query = (parsed.get("ytQuery") or fallback_query).strip()
            if ai_mood not in MOOD_QUERIES:
                ai_mood = fallback_mood
            if not ai_query:
                ai_query = fallback_query
            return ai_mood, ai_query
    except Exception:
        pass

    return fallback_mood, fallback_query


def _best_thumb(thumbs, fallback_idx=0):
    if isinstance(thumbs, list) and thumbs:
        for item in reversed(thumbs):
            if isinstance(item, dict) and item.get("url"):
                return item["url"]
    return CIRCLE_COVERS[fallback_idx % len(CIRCLE_COVERS)]


def _artist_names(artists):
    if isinstance(artists, list) and artists:
        names = [a.get("name") for a in artists if isinstance(a, dict) and a.get("name")]
        if names:
            return ", ".join(names)
    return "YouTube"


def _extract_playlist_id_from_url(url_str):
    if not url_str:
        return ""
    try:
        parsed = urlparse(url_str)
        qs = parse_qs(parsed.query)
        if "list" in qs and qs["list"]:
            return qs["list"][0]
    except Exception:
        pass
    return ""


def get_global_trending_yt(limit=20):
    """Fetch worldwide trending songs and playlists from YouTube Music charts & YouTube."""
    playlists = []
    tracks = []
    seen_pids = set()
    seen_vids = set()

    try:
        charts = ytmusic.get_charts("ZZ")
        for idx, item in enumerate((charts or {}).get("trending", {}).get("items") or []):
            vid = item.get("videoId") or ""
            if not vid or vid in seen_vids:
                continue
            seen_vids.add(vid)
            album_obj = item.get("album") or {}
            tracks.append({
                "id": f"ytm-trend-{vid}",
                "videoId": vid,
                "title": item.get("title") or "Trending Song",
                "artist": _artist_names(item.get("artists")),
                "album": album_obj.get("name") if isinstance(album_obj, dict) else "Global Trending",
                "cover": _best_thumb(item.get("thumbnails"), idx),
                "previewUrl": f"/api/stream/{vid}",
            })
            if len(tracks) >= limit:
                break

        for idx, item in enumerate((charts or {}).get("videos", {}).get("items") or []):
            vid = item.get("videoId") or ""
            if not vid or vid in seen_vids:
                continue
            seen_vids.add(vid)
            tracks.append({
                "id": f"ytm-vid-{vid}",
                "videoId": vid,
                "title": item.get("title") or "Trending Video",
                "artist": _artist_names(item.get("artists")),
                "album": "Global Trending",
                "cover": _best_thumb(item.get("thumbnails"), idx),
                "previewUrl": f"/api/stream/{vid}",
            })
            if len(tracks) >= limit:
                break
    except Exception as exc:
        log.warning("Trending charts failed: %r", exc)

    try:
        raw_pl = ytmusic.search("global top songs", filter="playlists", limit=10)
        for idx, item in enumerate(raw_pl or []):
            pid = item.get("playlistId") or item.get("browseId") or ""
            if not pid:
                continue
            clean_pid = pid[2:] if pid.startswith("VL") else pid
            if clean_pid in seen_pids:
                continue
            seen_pids.add(clean_pid)
            pl_obj = {
                "id": clean_pid,
                "title": item.get("title") or "Global Trending Playlist",
                "cover": _best_thumb(item.get("thumbnails"), idx),
                "trackCount": 25,
                "creator": item.get("author") or "YouTube Music",
            }
            playlists.append(pl_obj)
            YTM_PLAYLIST_CACHE[clean_pid] = pl_obj
    except Exception:
        pass

    if len(tracks) < limit:
        _, extra_tracks = search_yt_like_user("global top music hits", limit=limit)
        for t in extra_tracks:
            vid = t.get("videoId") or ""
            if vid and vid not in seen_vids:
                seen_vids.add(vid)
                tracks.append(t)
            if len(tracks) >= limit:
                break

    return playlists, tracks[:limit]


def search_yt_like_user(term, limit=18):
    """Search YouTube & YouTube Music the way a user does and return (playlists, tracks)."""
    query_str = (term or "top songs worldwide").strip()
    if query_str.lower() in ("trending", "trending songs", "trending songs 2026", "top songs worldwide"):
        return get_global_trending_yt(limit=limit)

    playlists = []
    tracks = []
    seen_pids = set()
    seen_vids = set()

    try:
        raw_pl = ytmusic.search(query_str, filter="playlists", limit=10)
        for idx, item in enumerate(raw_pl or []):
            pid = item.get("playlistId") or item.get("browseId") or ""
            if not pid:
                continue
            clean_pid = pid[2:] if pid.startswith("VL") else pid
            if clean_pid in seen_pids:
                continue
            seen_pids.add(clean_pid)
            pl_obj = {
                "id": clean_pid,
                "title": item.get("title") or f"{query_str.title()} Playlist",
                "cover": _best_thumb(item.get("thumbnails"), idx),
                "trackCount": 20,
                "creator": item.get("author") or "YouTube",
            }
            playlists.append(pl_obj)
            YTM_PLAYLIST_CACHE[clean_pid] = pl_obj
    except Exception:
        pass

    try:
        raw_songs = ytmusic.search(query_str, filter="songs", limit=limit)
        for idx, item in enumerate(raw_songs or []):
            vid = item.get("videoId") or ""
            if not vid or vid in seen_vids:
                continue
            seen_vids.add(vid)
            album_obj = item.get("album") or {}
            tracks.append({
                "id": f"ytm-{vid}",
                "videoId": vid,
                "title": item.get("title") or "Song",
                "artist": _artist_names(item.get("artists")),
                "album": album_obj.get("name") if isinstance(album_obj, dict) else "YouTube Music",
                "cover": _best_thumb(item.get("thumbnails"), idx),
                "previewUrl": f"/api/stream/{vid}",
            })
    except Exception:
        pass

    try:
        with yt_dlp.YoutubeDL({
            "quiet": True,
            "no_warnings": True,
            "extract_flat": True,
            "playlistend": limit + 6,
        }) as ydl:
            info = ydl.extract_info(f"ytsearch{limit + 6}:{query_str}", download=False)
            for idx, entry in enumerate((info or {}).get("entries") or []):
                if not isinstance(entry, dict):
                    continue
                entry_type = (entry.get("_type") or "").lower()
                url_val = entry.get("url") or entry.get("webpage_url") or ""
                pid = entry.get("id") if entry_type == "playlist" else _extract_playlist_id_from_url(url_val)

                if pid:
                    clean_pid = pid[2:] if pid.startswith("VL") else pid
                    if clean_pid not in seen_pids and len(playlists) < 12:
                        seen_pids.add(clean_pid)
                        pl_obj = {
                            "id": clean_pid,
                            "title": entry.get("title") or f"{query_str.title()} Playlist",
                            "cover": entry.get("thumbnail") or CIRCLE_COVERS[idx % len(CIRCLE_COVERS)],
                            "trackCount": int(entry.get("playlist_count") or 20),
                            "creator": entry.get("uploader") or entry.get("channel") or "YouTube",
                        }
                        playlists.append(pl_obj)
                        YTM_PLAYLIST_CACHE[clean_pid] = pl_obj

                vid = entry.get("id") or ""
                if vid and len(vid) >= 6 and entry_type != "playlist" and vid not in seen_vids and len(tracks) < limit:
                    seen_vids.add(vid)
                    tracks.append({
                        "id": f"yt-{vid}",
                        "videoId": vid,
                        "title": entry.get("title") or "Song",
                        "artist": entry.get("uploader") or entry.get("channel") or "YouTube",
                        "album": query_str.title(),
                        "cover": entry.get("thumbnail") or CIRCLE_COVERS[idx % len(CIRCLE_COVERS)],
                        "previewUrl": f"/api/stream/{vid}",
                    })
    except Exception:
        pass

    return playlists, tracks


def get_ytm_playlist_tracks(playlist_id, limit=25):
    clean_pid = str(playlist_id or "").strip()
    if clean_pid.startswith("VL"):
        clean_pid = clean_pid[2:]

    cached_pl = YTM_PLAYLIST_CACHE.get(clean_pid) or {}
    title = cached_pl.get("title") or "YouTube Playlist"
    tracks = []
    seen_vids = set()

    if clean_pid:
        for candidate_id in (clean_pid, f"VL{clean_pid}"):
            try:
                data = ytmusic.get_playlist(candidate_id, limit=limit)
                if data.get("title"):
                    title = data["title"]
                for idx, item in enumerate(data.get("tracks") or []):
                    vid = item.get("videoId") or ""
                    if not vid or vid in seen_vids:
                        continue
                    seen_vids.add(vid)
                    album_obj = item.get("album") or {}
                    tracks.append({
                        "id": f"ytm-{vid}",
                        "videoId": vid,
                        "title": item.get("title") or "Song",
                        "artist": _artist_names(item.get("artists")),
                        "album": album_obj.get("name") if isinstance(album_obj, dict) else title,
                        "cover": _best_thumb(item.get("thumbnails"), idx),
                        "previewUrl": f"/api/stream/{vid}",
                    })
                if tracks:
                    return {"id": clean_pid, "title": title, "tracks": tracks}
            except Exception:
                continue

    if clean_pid:
        pl_url = f"https://www.youtube.com/playlist?list={clean_pid}"
        try:
            with yt_dlp.YoutubeDL({
                "quiet": True,
                "no_warnings": True,
                "extract_flat": True,
                "playlistend": limit,
            }) as ydl:
                info = ydl.extract_info(pl_url, download=False)
                if info and info.get("title"):
                    title = info["title"]
                for idx, entry in enumerate((info or {}).get("entries") or []):
                    if not isinstance(entry, dict):
                        continue
                    vid = entry.get("id") or ""
                    if not vid or vid in seen_vids:
                        continue
                    seen_vids.add(vid)
                    tracks.append({
                        "id": f"yt-{vid}",
                        "videoId": vid,
                        "title": entry.get("title") or "Song",
                        "artist": entry.get("uploader") or entry.get("channel") or "YouTube",
                        "album": title,
                        "cover": entry.get("thumbnail") or CIRCLE_COVERS[idx % len(CIRCLE_COVERS)],
                        "previewUrl": f"/api/stream/{vid}",
                    })
                if tracks:
                    return {"id": clean_pid, "title": title, "tracks": tracks}
        except Exception:
            pass

    clean_search = re.sub(r"\b(playlist|mix|2025|2026)\b", "", title, flags=re.IGNORECASE).strip() or title
    _, fallback_tracks = search_yt_like_user(clean_search, limit=limit)
    return {"id": clean_pid, "title": title, "tracks": fallback_tracks}


def _extract_stream_from_info(info):
    if not info:
        return ""
    if info.get("url"):
        return info["url"]
    formats = info.get("formats") or []
    audio_only = [f for f in formats if f.get("acodec") and f.get("acodec") != "none" and f.get("url")]
    m4a_first = [f for f in audio_only if "m4a" in (f.get("ext") or "").lower() or "mp4a" in (f.get("acodec") or "").lower()]
    for candidate in reversed(m4a_first + audio_only):
        if candidate.get("url"):
            return candidate["url"]
    return ""


def resolve_youtube_direct_stream(video_id="", title="", artist=""):
    global _BOT_BLOCK_UNTIL
    target_vid = (video_id or "").strip()
    if not target_vid:
        _, found = search_yt_like_user(f"{title} {artist}".strip(), limit=1)
        if found and found[0].get("videoId"):
            target_vid = found[0]["videoId"]

    if not target_vid:
        return "", ""

    now = time.time()
    cached = STREAM_URL_CACHE.get(target_vid)
    if cached and cached["expires_at"] > now:
        return target_vid, cached["url"]
    if now < _BOT_BLOCK_UNTIL:          # YouTube is bot-blocking this server: do not waste 20s per click
        return target_vid, ""

    target_url = f"https://www.youtube.com/watch?v={target_vid}"
    base_opts = {
        "format": "bestaudio[ext=m4a]/bestaudio/best",
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 15,
        "retries": 2,
        **_ydl_env_opts(),
    }
    clients = [None, ["tv", "web_safari"], ["mweb"], ["android_vr"], ["ios"], ["web_embedded"]]
    attempts = []
    for c in clients:
        o = dict(base_opts)
        if c:
            o["extractor_args"] = {"youtube": {"player_client": c}}
        attempts.append(o)

    last_err = ""
    bot_hits = 0
    for opts in attempts:
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(target_url, download=False)
                stream_url = _extract_stream_from_info(info)
                if stream_url:
                    STREAM_URL_CACHE[target_vid] = {"url": stream_url, "expires_at": now + 900}
                    return target_vid, stream_url
        except Exception as exc:
            last_err = str(exc)[:300]
            if "sign in" in last_err.lower() or "not a bot" in last_err.lower():
                bot_hits += 1
                if bot_hits >= 2:
                    break
            continue

    if bot_hits >= 2:
        _BOT_BLOCK_UNTIL = time.time() + 600
    LAST_STREAM_ERROR.update({"msg": last_err or "no playable audio format", "at": int(now)})
    log.warning("yt-dlp could not resolve %s: %s", target_vid, last_err)
    return target_vid, ""


type_defs = """
  type SongPlaylist {
    id: ID!
    title: String!
    cover: String!
    trackCount: Int!
    creator: String!
  }

  type SongTrack {
    id: ID!
    videoId: String!
    title: String!
    artist: String!
    album: String!
    cover: String!
    previewUrl: String!
  }

  type SongDiscovery {
    moodKey: String!
    query: String!
    playlists: [SongPlaylist!]!
    tracks: [SongTrack!]!
  }

  type PlaylistDetail {
    id: ID!
    title: String!
    tracks: [SongTrack!]!
  }

  type Query {
    discoverMoodPlaylists(mood: String, prompt: String): SongDiscovery!
    searchYouTubeMusic(q: String!, limit: Int): SongDiscovery!
    playlistTracks(playlistId: ID!): PlaylistDetail!
    playFullSong(videoId: String, title: String!, artist: String!): SongTrack!
  }
"""

query = QueryType()


@query.field("discoverMoodPlaylists")
def resolve_discover_mood_playlists(_, info, mood="", prompt=""):
    mood_key, search_term = ai_plan_mood_and_youtube_query(
        prompt_text=clean_text(prompt, 300),
        mood_key=(mood if MOOD_KEY_RE.match(mood or "") else "trending"),
    )
    playlists, tracks = search_yt_like_user(search_term, limit=20)
    if not tracks and playlists:
        first_pl = get_ytm_playlist_tracks(playlists[0]["id"], limit=20)
        tracks = first_pl.get("tracks") or []
    return {
        "moodKey": mood_key,
        "query": search_term,
        "playlists": playlists,
        "tracks": tracks,
    }


@query.field("searchYouTubeMusic")
def resolve_search_ytm(_, info, q="", limit=20):
    clean_q = clean_text(q, 200)
    playlists, tracks = search_yt_like_user(clean_q, limit=max(1, min(int(limit or 20), 30)))
    return {
        "moodKey": "",
        "query": clean_q,
        "playlists": playlists,
        "tracks": tracks,
    }


@query.field("playlistTracks")
def resolve_playlist_tracks(_, info, playlistId):
    if not PLAYLIST_ID_RE.match(playlistId or ""):
        raise ValueError("Invalid playlist id.")
    return get_ytm_playlist_tracks(playlistId, limit=25)


@query.field("playFullSong")
def resolve_play_full_song(_, info, videoId="", title="", artist=""):
    safe_vid = videoId if VIDEO_ID_RE.match(videoId or "") else ""
    videoId = safe_vid
    resolved_vid = safe_vid
    if not resolved_vid:
        _, found = search_yt_like_user(f"{clean_text(title, 200)} {clean_text(artist, 200)}".strip(), limit=1)
        if found and found[0].get("videoId"):
            resolved_vid = found[0]["videoId"]
    # The browser tries /api/stream first and falls back to YouTube's own player if the server is blocked.
    stream_path = f"/api/stream/{resolved_vid}" if resolved_vid else ""
    return {
        "id": f"yt-{resolved_vid or videoId or uuid.uuid4().hex[:6]}",
        "videoId": resolved_vid or (videoId or ""),
        "title": title or "Full Song",
        "artist": artist or "YouTube",
        "album": "YouTube",
        "cover": CIRCLE_COVERS[0],
        "previewUrl": stream_path,
    }


# ---------------------------------------------------------------- Validation, auth and rate limiting
VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
PLAYLIST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{2,80}$")
MOOD_KEY_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,189}\.[^@\s]{2,}$")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f<>]")
STREAM_HOST_SUFFIXES = (".googlevideo.com", ".youtube.com", ".googleusercontent.com", ".ytimg.com")
_DUMMY_HASH = generate_password_hash("verdant-timing-equaliser")


def clean_text(value, max_len):
    return _CTRL_RE.sub("", str(value or "")).strip()[:max_len]


_hits = defaultdict(deque)
_hits_lock = threading.Lock()


def allow_request(key, limit, window):
    """Sliding-window rate limiter (in memory). Returns (allowed, retry_after_seconds)."""
    now = time.monotonic()
    with _hits_lock:
        if len(_hits) > 20000:
            for k in [k for k, q in _hits.items() if not q or now - q[-1] > 3600]:
                _hits.pop(k, None)
        q = _hits[key]
        while q and now - q[0] > window:
            q.popleft()
        if len(q) >= limit:
            return False, max(1, int(window - (now - q[0])))
        q.append(now)
        return True, 0


def rate_limit(name, limit, window):
    def deco(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            ok, retry = allow_request((name, request.remote_addr), limit, window)
            if not ok:
                resp = jsonify({"error": "Too many requests. Please slow down."})
                resp.status_code = 429
                resp.headers["Retry-After"] = str(retry)
                return resp
            return fn(*args, **kwargs)
        return wrapper
    return deco


def issue_token(user_id):
    return _token_signer.dumps({"uid": user_id})


def require_auth(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        header = request.headers.get("Authorization", "")
        token = header[7:].strip() if header.lower().startswith("bearer ") else ""
        try:
            uid = _token_signer.loads(token, max_age=TOKEN_MAX_AGE).get("uid") if token else None
        except (BadSignature, SignatureExpired):
            uid = None
        user = next((u for u in users.values() if u.get("id") == uid), None) if uid else None
        if not user:
            return jsonify({"error": "Authentication required."}), 401
        g.user = user
        return fn(*args, **kwargs)
    return wrapper


def public_user(user):
    return {"id": user["id"], "name": user["name"], "email": user["email"]}


def _stream_host_ok(url):
    try:
        p = urlparse(url or "")
        return p.scheme == "https" and bool(p.hostname) and p.hostname.endswith(STREAM_HOST_SUFFIXES)
    except ValueError:
        return False


schema = make_executable_schema(type_defs, query)
explorer_html = ExplorerGraphiQL().html(None)


@app.get("/graphql")
def graphql_explorer():
    if not IS_DEBUG:          # the interactive explorer is a development tool only
        return jsonify({"error": "Not found."}), 404
    return explorer_html, 200


@app.post("/graphql")
@rate_limit("graphql", 90, 60)
def graphql_server():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or len(str(data.get("query", ""))) > 4000:
        return jsonify({"error": "Invalid GraphQL request."}), 400
    data = {"query": data.get("query"), "variables": data.get("variables") if isinstance(data.get("variables"), dict) else None, "operationName": data.get("operationName")}
    success, result = graphql_sync(
        schema,
        data,
        context_value={"request": request},
        debug=IS_DEBUG,
    )
    status_code = 200 if success else 400
    return jsonify(result), status_code


@app.get("/api/playlist/<playlist_id>")
@rate_limit("playlist", 60, 60)
def get_playlist_by_id(playlist_id):
    if not PLAYLIST_ID_RE.match(playlist_id):
        return jsonify({"error": "Invalid playlist id."}), 400
    detail = get_ytm_playlist_tracks(playlist_id, limit=25)
    return jsonify(detail)


@app.get("/api/diag")
@rate_limit("diag", 10, 60)
def diag():
    """Open /api/diag?v=VIDEO_ID on your live site to see exactly why playback fails."""
    vid = request.args.get("v", "dQw4w9WgXcQ")
    if not VIDEO_ID_RE.match(vid):
        return jsonify({"error": "bad id"}), 400
    _, url = resolve_youtube_direct_stream(video_id=vid)
    return jsonify({
        "yt_dlp_version": yt_dlp.version.__version__,
        "cookies_loaded": bool(_YT_COOKIE_PATH),
        "proxy_set": bool(os.environ.get("YTDLP_PROXY")),
        "resolved": bool(url),
        "host_ok": _stream_host_ok(url) if url else False,
        "last_error": LAST_STREAM_ERROR["msg"] if not url else "",
    })


@app.get("/api/stream/<video_id>")
@rate_limit("stream", 120, 60)
def stream_full_song(video_id):
    if not VIDEO_ID_RE.match(video_id):
        return jsonify({"error": "Invalid video id."}), 400
    _, direct_url = resolve_youtube_direct_stream(video_id=video_id)
    if not direct_url or not _stream_host_ok(direct_url):
        hint = LAST_STREAM_ERROR["msg"]
        bot = "sign in" in hint.lower() or "bot" in hint.lower()
        return jsonify({"error": "Unable to resolve full audio stream.",
                        "reason": "youtube_bot_check" if bot else "resolve_failed"}), 404

    req_headers = {"User-Agent": "Mozilla/5.0"}
    if request.headers.get("Range"):
        req_headers["Range"] = request.headers["Range"]

    try:
        upstream = urlopen(Request(direct_url, headers=req_headers), timeout=20)
    except (HTTPError, URLError, TimeoutError):
        STREAM_URL_CACHE.pop(video_id, None)
        _, refreshed_url = resolve_youtube_direct_stream(video_id=video_id)
        if not refreshed_url or not _stream_host_ok(refreshed_url):
            return jsonify({"error": "Upstream audio stream unavailable."}), 502
        upstream = urlopen(Request(refreshed_url, headers=req_headers), timeout=20)

    content_type = upstream.headers.get("Content-Type") or "audio/mp4"
    status_code = getattr(upstream, "status", 200)

    response_headers = {
        "Content-Type": content_type,
        "Accept-Ranges": upstream.headers.get("Accept-Ranges", "bytes"),
        "Cache-Control": "no-store",
    }
    for hdr in ("Content-Length", "Content-Range"):
        if upstream.headers.get(hdr):
            response_headers[hdr] = upstream.headers[hdr]

    def generate():
        try:
            while True:
                chunk = upstream.read(65536)
                if not chunk:
                    break
                yield chunk
        finally:
            upstream.close()

    return Response(stream_with_context(generate()), status=status_code, headers=response_headers)


@app.get("/")
@app.get("/index.html")
def serve_index():
    index_path = os.path.join(VERDANT_ROOT, "index.html")
    if os.path.exists(index_path):
        resp = send_from_directory(VERDANT_ROOT, "index.html")
        resp.headers["Cache-Control"] = "no-cache"
        return resp
    return jsonify({"ok": True, "message": "Verdant Flask backend running."})


@app.get("/assets/<path:filename>")
def serve_asset(filename):
    # send_from_directory refuses path traversal (../). Only the assets folder is reachable.
    return send_from_directory(os.path.join(VERDANT_ROOT, "assets"), filename, max_age=3600)


@app.get("/api/health")
def health():
    return jsonify({"ok": True, "service": "verdant-ytmusic-backend"})


# ---------------------------------------------------------------- Authentication
@app.post("/api/auth/register")
@rate_limit("register", 10, 3600)
def register():
    body = request.get_json(silent=True) or {}
    email = clean_text(body.get("email"), 254).lower()
    password = body.get("password") if isinstance(body.get("password"), str) else ""
    name = clean_text(body.get("name"), 80) or (email.split("@")[0] if email else "User")

    if not EMAIL_RE.match(email):
        return jsonify({"error": "Please enter a valid email address."}), 400
    if not (8 <= len(password) <= 128):
        return jsonify({"error": "Password must be 8 to 128 characters."}), 400

    with _store_lock:
        if email in users:
            return jsonify({"error": "Account already exists. Please login."}), 409
        user_id = f"usr_{uuid.uuid4().hex}"
        users[email] = {"id": user_id, "name": name, "email": email, "password_hash": generate_password_hash(password)}
        _save_json(USERS_FILE, users)
    return jsonify({"token": issue_token(user_id), "user": {"id": user_id, "name": name, "email": email}}), 201


@app.post("/api/auth/login")
@rate_limit("login", 20, 300)
def login():
    body = request.get_json(silent=True) or {}
    email = clean_text(body.get("email"), 254).lower()
    password = body.get("password") if isinstance(body.get("password"), str) else ""

    if not email or not password or len(password) > 128:
        return jsonify({"error": "Email and password are required."}), 400
    ok, retry = allow_request(("login-email", email), 8, 900)   # slow down guessing against one account
    if not ok:
        resp = jsonify({"error": "Too many attempts. Try again later."})
        resp.status_code = 429
        resp.headers["Retry-After"] = str(retry)
        return resp

    user = users.get(email)
    # Always run one hash check so response time does not reveal whether the account exists.
    valid = check_password_hash(user["password_hash"] if user else _DUMMY_HASH, password)
    if not user or not valid:
        return jsonify({"error": "Invalid credentials."}), 401
    return jsonify({"token": issue_token(user["id"]), "user": public_user(user)})


@app.get("/api/auth/me")
@require_auth
def whoami():
    return jsonify({"user": public_user(g.user)})


# ---------------------------------------------------------------- AI mood mix (rate limited: it costs money)
@app.post("/api/mood-mix")
@rate_limit("mood-mix", 20, 60)
def mood_mix():
    body = request.get_json(silent=True) or {}
    prompt = clean_text(body.get("prompt"), 300)
    requested_mood = body.get("moodKey") if MOOD_KEY_RE.match(str(body.get("moodKey") or "")) else "trending"
    mood_key, search_term = ai_plan_mood_and_youtube_query(prompt, requested_mood)
    return jsonify({"moodKey": mood_key, "query": search_term, "prompt": prompt})


# ---------------------------------------------------------------- Playlists: each user only ever sees and changes their own
@app.get("/api/playlists")
@require_auth
def list_playlists():
    mine = playlists_by_user.get(g.user["id"], [])
    return jsonify({"playlists": DEFAULT_PLAYLISTS + mine})


@app.post("/api/playlists")
@require_auth
@rate_limit("playlist-write", 60, 60)
def add_playlist():
    body = request.get_json(silent=True) or {}
    name = clean_text(body.get("name"), 60) or "Untitled Playlist"
    mood_key = body.get("moodKey") if MOOD_KEY_RE.match(str(body.get("moodKey") or "")) else "trending"
    raw_tracks = body.get("tracks") if isinstance(body.get("tracks"), list) else []
    tracks = [
        {"id": clean_text(t.get("id"), 80), "videoId": t.get("videoId") if VIDEO_ID_RE.match(str(t.get("videoId") or "")) else "",
         "title": clean_text(t.get("title"), 200), "artist": clean_text(t.get("artist"), 200)}
        for t in raw_tracks[:200] if isinstance(t, dict)
    ]
    created = {"id": f"pl_{uuid.uuid4().hex[:12]}", "name": name, "moodKey": mood_key, "tracks": tracks}
    with _store_lock:
        mine = playlists_by_user.setdefault(g.user["id"], [])
        if len(mine) >= 100:
            return jsonify({"error": "Playlist limit reached."}), 400
        mine.append(created)
        _save_json(PLAYLISTS_FILE, playlists_by_user)
    return jsonify({"playlist": created}), 201


@app.delete("/api/playlists/<playlist_id>")
@require_auth
def delete_playlist(playlist_id):
    with _store_lock:
        mine = playlists_by_user.get(g.user["id"], [])
        remaining = [pl for pl in mine if str(pl.get("id")) != str(playlist_id)]
        if len(remaining) == len(mine):          # not found OR belongs to someone else: same answer
            return jsonify({"error": "Playlist not found."}), 404
        playlists_by_user[g.user["id"]] = remaining
        _save_json(PLAYLISTS_FILE, playlists_by_user)
    return jsonify({"deleted": True, "id": playlist_id})


# ---------------------------------------------------------------- Security headers + error handling
CSP_HEADER = (
    "default-src 'self'; script-src 'self' 'unsafe-inline' https://esm.sh https://www.youtube.com https://s.ytimg.com; "
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src 'self' https://fonts.gstatic.com data:; "
    "img-src 'self' data: blob: https:; media-src 'self' blob: https:; frame-src https://www.youtube.com https://www.youtube-nocookie.com; "
    f"connect-src 'self' http://localhost:{PORT} http://127.0.0.1:{PORT} https://esm.sh https://www.youtube.com; "
    "worker-src 'self' blob:; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
)


@app.after_request
def add_security_headers(resp):
    h = resp.headers
    h["X-Content-Type-Options"] = "nosniff"
    h["X-Frame-Options"] = "DENY"
    h["Referrer-Policy"] = "strict-origin-when-cross-origin"
    h["Permissions-Policy"] = "geolocation=(), camera=(), payment=(), microphone=(self)"
    h["Cross-Origin-Opener-Policy"] = "same-origin"
    if request.is_secure or request.headers.get("X-Forwarded-Proto", "").lower() == "https":
        h["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    if request.path.startswith(("/api/", "/graphql")):
        h.setdefault("Cache-Control", "no-store")
    if resp.mimetype == "text/html" and not (IS_DEBUG and request.path == "/graphql"):
        h["Content-Security-Policy"] = CSP_HEADER
    return resp


@app.errorhandler(Exception)
def handle_unexpected_error(exc):
    if isinstance(exc, HTTPException):
        return jsonify({"error": exc.description if exc.code and exc.code < 500 else "Server error."}), exc.code
    log.exception("Unhandled error")                 # details stay in the server log, never in the response
    return jsonify({"error": "Something went wrong."}), 500


if __name__ == "__main__":
    if os.environ.get("FLASK_DEBUG", "0") == "1" and not IS_DEBUG:
        log.warning("FLASK_DEBUG ignored: debug mode is only allowed when HOST is loopback.")
    app.run(host=HOST, port=PORT, debug=IS_DEBUG)