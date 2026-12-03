"""
Verdant voice control backend — Multilingual, Slang-Aware, & Local OS/App Automation.

Endpoints:
* POST /api/voice/command   {"text": "...", "lang": "hi-IN", "context": {...}}
* GET  /api/voice/status
* GET  /api/voice/apps
* GET  /api/vscode/status
* POST /api/vscode/install
* POST /api/vscode/theme
"""
import base64
import difflib
import glob
import io
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
import webbrowser
import zipfile
from collections import OrderedDict, deque
from urllib.parse import quote_plus, urlparse

from flask import Blueprint, jsonify, request

voice_bp = Blueprint("voice", __name__)

SYSTEM = platform.system()  # "Windows" | "Darwin" | "Linux"
HERE = os.path.dirname(os.path.abspath(__file__))
VERDANT_ROOT = os.path.abspath(os.path.join(HERE, ".."))
CUSTOM_APPS_FILE = os.path.join(HERE, "voice_apps.json")
CREATE_NO_WINDOW = 0x08000000
VOICE_MODEL = os.environ.get("VERDANT_VOICE_MODEL", "gemini-2.5-flash")

_client_lock = threading.Lock()
_genai_client = None


def init_voice(client=None):
    """Allow an external Flask app (such as app.py) to pass a shared Gemini client."""
    global _genai_client
    with _client_lock:
        if client is not None:
            _genai_client = client
    return _genai_client


# --------------------------------------------------------------------------- Localhost / Origin Guard
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
_LOCAL_ADDRS = ("127.0.0.1", "::1", "::ffff:127.0.0.1")


@voice_bp.before_request
def _only_from_this_computer():
    """Only this computer, only a localhost page, only JSON."""
    def block(msg, code=403):
        return jsonify(ok=False, handled=True, message=msg), code

    if request.remote_addr not in _LOCAL_ADDRS or request.headers.get("X-Forwarded-For"):
        return block("Voice control only works on the computer running Verdant.")
    host = urlparse("//" + (request.host or "")).hostname
    if host not in _LOCAL_HOSTS:
        return block("Blocked: unexpected host name.")
    origin = request.headers.get("Origin")
    if origin and urlparse(origin).hostname not in _LOCAL_HOSTS:
        return block("Blocked: request came from another website.")
    if request.headers.get("Sec-Fetch-Site") == "cross-site":
        return block("Blocked: request came from another website.")
    if request.method == "POST" and request.mimetype != "application/json":
        return block("Expected a JSON request.", 415)
    return None


# --------------------------------------------------------------------------- Small Helpers
def _norm(text):
    """Unicode-aware normalizer: keeps Latin, Devanagari, Gujarati, Arabic, CJK, etc."""
    cleaned = re.sub(r"[^\w\s]+", " ", (text or "").lower(), flags=re.UNICODE)
    cleaned = cleaned.replace("_", " ")
    return re.sub(r"\s+", " ", cleaned).strip()


_SLANG_MAP = {
    "kholo": "open",
    "khol do": "open",
    "chalao": "open",
    "chala do": "open",
    "band karo": "close",
    "band kar": "close",
    "hatao": "close",
    "ruk": "stop",
    "ruko": "stop",
    "ruk jao": "stop",
    "bas": "stop",
    "neeche": "down",
    "niche": "down",
    "upar": "up",
    "awaz": "volume",
    "awaaz": "volume",
    "badhao": "up",
    "kam": "down",
    "likho": "type",
    "bhejo": "send",
    "bhej do": "send",
}


def _expand_slang_tokens(n):
    tokens = n.split()
    out = []
    i = 0
    while i < len(tokens):
        two = " ".join(tokens[i:i + 2])
        if two in _SLANG_MAP:
            out.append(_SLANG_MAP[two])
            i += 2
        elif tokens[i] in _SLANG_MAP:
            out.append(_SLANG_MAP[tokens[i]])
            i += 1
        else:
            out.append(tokens[i])
            i += 1
    return " ".join(out)


def _flags():
    return CREATE_NO_WINDOW if SYSTEM == "Windows" else 0


def _spawn(cmd, cwd=None):
    subprocess.Popen(
        cmd,
        cwd=cwd,
        creationflags=_flags(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _startfile(target):
    if SYSTEM == "Windows":
        os.startfile(target)  # noqa: S606
    elif SYSTEM == "Darwin":
        subprocess.Popen(["open", target], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        subprocess.Popen(["xdg-open", target], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# --------------------------------------------------------------------------- Built-in App Registry
def _open_vscode():
    code = shutil.which("code") or shutil.which("code.cmd")
    if not code and SYSTEM == "Windows":
        for base in (
            os.environ.get("LOCALAPPDATA", ""),
            os.environ.get("ProgramFiles", ""),
            os.environ.get("ProgramFiles(x86)", ""),
        ):
            cand = os.path.join(base, "Programs", "Microsoft VS Code", "Code.exe")
            if base and os.path.exists(cand):
                _spawn([cand, VERDANT_ROOT])
                return True, "Opening VS Code"
    if code:
        _spawn([code, VERDANT_ROOT])
        return True, "Opening VS Code"
    if SYSTEM == "Darwin":
        _spawn(["open", "-a", "Visual Studio Code"])
        return True, "Opening VS Code"
    return False, "VS Code wasn't found. Install it or add `code` to PATH."


def _open_chrome():
    if SYSTEM == "Windows":
        for p in (
            os.path.expandvars(r"%ProgramFiles%\Google\Chrome\Application\chrome.exe"),
            os.path.expandvars(r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"),
            os.path.expandvars(r"%LocalAppData%\Google\Chrome\Application\chrome.exe"),
        ):
            if os.path.exists(p):
                _spawn([p])
                return True, "Opening Chrome"
        _startfile("https://www.google.com")
        return True, "Opening default browser"
    if SYSTEM == "Darwin":
        _spawn(["open", "-a", "Google Chrome"])
        return True, "Opening Chrome"
    for b in ("google-chrome", "chromium", "chromium-browser"):
        if shutil.which(b):
            _spawn([b])
            return True, "Opening Chrome"
    return False, "Google Chrome wasn't found."


def _open_claude():
    if SYSTEM == "Windows":
        exe = os.path.expandvars(r"%LocalAppData%\AnthropicClaude\claude.exe")
        if os.path.exists(exe):
            _spawn([exe])
            return True, "Opening Claude"
        matches = glob.glob(os.path.expandvars(r"%LocalAppData%\AnthropicClaude\app-*\claude.exe"))
        if matches:
            _spawn([sorted(matches)[-1]])
            return True, "Opening Claude"
        _startfile("claude://")
        return True, "Opening Claude"
    if SYSTEM == "Darwin":
        _spawn(["open", "-a", "Claude"])
        return True, "Opening Claude"
    webbrowser.open("https://claude.ai")
    return True, "Opening Claude in browser"


def _win_or_cmd(win_cmd, mac_app, linux_bins, label, fallback_url=None):
    if SYSTEM == "Windows":
        _spawn(win_cmd)
        return True, f"Opening {label}"
    if SYSTEM == "Darwin" and mac_app:
        _spawn(["open", "-a", mac_app])
        return True, f"Opening {label}"
    for b in linux_bins or ():
        if shutil.which(b):
            _spawn([b])
            return True, f"Opening {label}"
    if fallback_url:
        webbrowser.open(fallback_url)
        return True, f"Opening {label}"
    return False, f"{label} isn't available on {SYSTEM}."


BUILTIN_APPS = {
    "notepad": {
        "label": "Notepad",
        "aliases": ["note pad", "notes", "text editor", "editor"],
        "close": ["notepad.exe", "Notepad"],
        "launch": lambda: _win_or_cmd(["notepad.exe"], "TextEdit", ["gedit", "mousepad", "kate", "nano"], "Notepad"),
    },
    "calculator": {
        "label": "Calculator",
        "aliases": ["calc", "maths", "math"],
        "close": ["CalculatorApp.exe", "calc.exe", "Calculator"],
        "launch": lambda: _win_or_cmd(["calc.exe"], "Calculator", ["gnome-calculator", "kcalc", "qalculate-gtk"], "Calculator"),
    },
    "paint": {
        "label": "Paint",
        "aliases": ["ms paint", "drawing", "canvas"],
        "close": ["mspaint.exe", "Paint"],
        "launch": lambda: _win_or_cmd(["mspaint.exe"], None, ["kolourpaint", "gimp", "pinta"], "Paint"),
    },
    "word": {
        "label": "Word",
        "aliases": ["ms word", "microsoft word", "document", "docs"],
        "close": ["WINWORD.EXE", "Microsoft Word"],
        "launch": lambda: _win_or_cmd(["cmd", "/c", "start", "winword"], "Microsoft Word", ["libreoffice"], "Word", "https://www.office.com/launch/word"),
    },
    "excel": {
        "label": "Excel",
        "aliases": ["ms excel", "microsoft excel", "spreadsheet", "sheets"],
        "close": ["EXCEL.EXE", "Microsoft Excel"],
        "launch": lambda: _win_or_cmd(["cmd", "/c", "start", "excel"], "Microsoft Excel", ["libreoffice"], "Excel", "https://www.office.com/launch/excel"),
    },
    "vscode": {
        "label": "VS Code",
        "aliases": ["vs code", "v s code", "visual studio code", "code", "the ide", "ide"],
        "close": ["Code.exe", "Visual Studio Code", "code"],
        "launch": _open_vscode,
    },
    "chrome": {
        "label": "Chrome",
        "aliases": ["google chrome", "browser", "web browser", "internet"],
        "close": ["chrome.exe", "Google Chrome", "chrome"],
        "launch": _open_chrome,
    },
    "claude": {
        "label": "Claude",
        "aliases": ["claude ai", "anthropic", "cloud"],
        "close": ["claude.exe", "Claude"],
        "launch": _open_claude,
    },
    "spotify": {
        "label": "Spotify",
        "aliases": ["spotify app"],
        "close": ["Spotify.exe", "Spotify"],
        "launch": lambda: _win_or_cmd(["cmd", "/c", "start", "spotify:"], "Spotify", ["spotify"], "Spotify", "https://open.spotify.com"),
    },
    "terminal": {
        "label": "Terminal",
        "aliases": ["command prompt", "cmd", "powershell", "console", "shell"],
        "close": ["WindowsTerminal.exe", "cmd.exe", "Terminal"],
        "launch": lambda: _win_or_cmd(["wt.exe"], "Terminal", ["gnome-terminal", "konsole", "xterm"], "Terminal"),
    },
    "explorer": {
        "label": "File Explorer",
        "aliases": ["files", "file manager", "finder", "folders"],
        "close": ["explorer.exe", "Finder"],
        "launch": lambda: _win_or_cmd(["explorer.exe"], "Finder", ["nautilus", "dolphin", "thunar"], "File Explorer"),
    },
    "settings": {
        "label": "Settings",
        "aliases": ["system settings", "preferences", "control panel"],
        "close": ["SystemSettings.exe", "System Settings"],
        "launch": lambda: _win_or_cmd(["cmd", "/c", "start", "ms-settings:"], "System Settings", ["gnome-control-center"], "Settings"),
    },
}

SITES = {
    "youtube": ("YouTube", "https://www.youtube.com"),
    "github": ("GitHub", "https://github.com"),
    "google": ("Google", "https://www.google.com"),
    "gmail": ("Gmail", "https://mail.google.com"),
    "chatgpt": ("ChatGPT", "https://chatgpt.com"),
    "gemini": ("Gemini", "https://gemini.google.com"),
    "reddit": ("Reddit", "https://www.reddit.com"),
    "netflix": ("Netflix", "https://www.netflix.com"),
    "whatsapp": ("WhatsApp Web", "https://web.whatsapp.com"),
    "discord": ("Discord", "https://discord.com/app"),
    "notion": ("Notion", "https://www.notion.so"),
    "figma": ("Figma", "https://www.figma.com"),
    "stackoverflow": ("Stack Overflow", "https://stackoverflow.com"),
    "stack overflow": ("Stack Overflow", "https://stackoverflow.com"),
    "x": ("X", "https://x.com"),
    "twitter": ("X", "https://x.com"),
    "instagram": ("Instagram", "https://www.instagram.com"),
    "linkedin": ("LinkedIn", "https://www.linkedin.com"),
}


# --------------------------------------------------------------------------- Custom Apps (voice_apps.json)
_custom = {"mtime": None, "apps": {}, "error": None}
_custom_lock = threading.Lock()


def _os_override(entry):
    if not isinstance(entry, dict):
        return {}
    key = {"Windows": "windows", "Darwin": "mac", "Linux": "linux"}.get(SYSTEM)
    sub = entry.get(key) if key else None
    merged = dict(entry)
    if isinstance(sub, dict):
        merged.update(sub)
    return merged


def _validate_custom(raw_data):
    if not isinstance(raw_data, dict):
        raise ValueError("voice_apps.json must be a JSON object mapping spoken names to targets.")
    items = raw_data.get("apps") if isinstance(raw_data.get("apps"), dict) and set(raw_data.keys()) <= {"apps"} else raw_data
    apps = {}
    for name, spec in items.items():
        key = _norm(name)
        if not key:
            continue
        if isinstance(spec, str):
            spec = {"url": spec}
        if not isinstance(spec, dict):
            raise ValueError(f"Entry '{name}' must be a string or an object.")
        eff = _os_override(spec)
        kinds = [k for k in ("path", "protocol", "command", "url") if eff.get(k)]
        if len(kinds) != 1:
            raise ValueError(f"Entry '{name}' must set exactly one of path, protocol, command, or url.")
        if "url" in kinds:
            u = str(eff["url"]).strip()
            if urlparse(u).scheme not in ("http", "https"):
                raise ValueError(f"Entry '{name}' url must start with http:// or https://.")
            eff["url"] = u
        if "protocol" in kinds:
            p = str(eff["protocol"]).strip()
            if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", p):
                raise ValueError(f"Entry '{name}' protocol must look like 'obsidian://'.")
            eff["protocol"] = p
        if "command" in kinds:
            cmd = eff["command"]
            parts = cmd if isinstance(cmd, list) else shlex.split(str(cmd), posix=(SYSTEM != "Windows"))
            if not parts:
                raise ValueError(f"Entry '{name}' command is empty.")
            eff["_argv"] = parts
        eff.setdefault("label", str(name).strip())
        aliases = eff.get("aliases") or []
        if isinstance(aliases, str):
            aliases = [aliases]
        eff["_aliases"] = [_norm(a) for a in aliases if _norm(a)]
        apps[key] = eff
    return apps


def _load_custom():
    with _custom_lock:
        try:
            st = os.stat(CUSTOM_APPS_FILE)
        except FileNotFoundError:
            _custom.update({"mtime": None, "apps": {}, "error": None})
            return _custom["apps"]
        except OSError as exc:
            _custom["error"] = f"Couldn't read voice_apps.json: {exc}"
            return _custom["apps"]

        if st.st_mtime == _custom["mtime"]:
            return _custom["apps"]
        try:
            with open(CUSTOM_APPS_FILE, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            _custom.update({"mtime": st.st_mtime, "apps": _validate_custom(data), "error": None})
        except Exception as exc:
            _custom["mtime"] = st.st_mtime
            _custom["error"] = f"voice_apps.json error: {exc}"
        return _custom["apps"]


def _launch_custom(key, eff):
    label = eff["label"]
    if eff.get("url"):
        webbrowser.open(eff["url"])
        return True, f"Opening {label}"
    if eff.get("protocol"):
        _startfile(eff["protocol"])
        return True, f"Opening {label}"
    if eff.get("path"):
        p = os.path.expandvars(os.path.expanduser(str(eff["path"])))
        if not os.path.exists(p):
            return False, f"Couldn't find {label} at '{p}'. Check its path in voice_apps.json."
        args = [str(a) for a in (eff.get("args") or [])]
        cwd = eff.get("cwd") or os.path.dirname(p) or None
        _spawn([p, *args], cwd=cwd)
        return True, f"Opening {label}"
    if eff.get("_argv"):
        argv = list(eff["_argv"])
        exe = shutil.which(argv[0]) or (argv[0] if os.path.exists(argv[0]) else None)
        if not exe:
            return False, f"Command '{argv[0]}' for {label} wasn't found. Check voice_apps.json or PATH."
        argv[0] = exe
        _spawn(argv, cwd=eff.get("cwd"))
        return True, f"Running {label}"
    return False, f"Nothing configured to launch {label}."


# --------------------------------------------------------------------------- Installed Apps Discovery
_installed_cache = {"at": 0.0, "apps": {}}


def _scan_installed():
    found = {}
    if SYSTEM == "Windows":
        roots = [
            os.path.expandvars(r"%ProgramData%\Microsoft\Windows\Start Menu\Programs"),
            os.path.expandvars(r"%AppData%\Microsoft\Windows\Start Menu\Programs"),
        ]
        for root in roots:
            if not root or not os.path.isdir(root):
                continue
            for dirpath, _, filenames in os.walk(root):
                for fn in filenames:
                    low = fn.lower()
                    if low.endswith((".lnk", ".url")) and not any(w in low for w in ("uninstall", "remove", "help", "faq", "readme")):
                        label = os.path.splitext(fn)[0].strip()
                        k = _norm(label)
                        if k and k not in found:
                            found[k] = {"label": label, "target": os.path.join(dirpath, fn)}
    elif SYSTEM == "Darwin":
        for root in ("/Applications", "/System/Applications", os.path.expanduser("~/Applications")):
            if not os.path.isdir(root):
                continue
            for entry in os.listdir(root):
                if entry.endswith(".app"):
                    label = entry[:-4]
                    k = _norm(label)
                    if k and k not in found:
                        found[k] = {"label": label, "target": os.path.join(root, entry)}
    else:
        dirs = ["/usr/share/applications", "/usr/local/share/applications", os.path.expanduser("~/.local/share/applications")]
        for d in dirs:
            if not os.path.isdir(d):
                continue
            for fn in os.listdir(d):
                if not fn.endswith(".desktop"):
                    continue
                path = os.path.join(d, fn)
                name = exec_line = ""
                try:
                    with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                        for line in fh:
                            if line.startswith("Name=") and not name:
                                name = line[5:].strip()
                            elif line.startswith("Exec=") and not exec_line:
                                exec_line = line[5:].strip()
                except OSError:
                    continue
                argv = [a for a in shlex.split(exec_line) if not a.startswith("%")] if exec_line else []
                if name and argv and shutil.which(argv[0]):
                    k = _norm(name)
                    if k and k not in found:
                        found[k] = {"label": name, "argv": argv}
    return found


def _installed_apps():
    now = time.monotonic()
    if now - _installed_cache["at"] > 300 or not _installed_cache["apps"]:
        _installed_cache["apps"] = _scan_installed()
        _installed_cache["at"] = now
    return _installed_cache["apps"]


def _launch_installed(item):
    if "argv" in item:
        _spawn(item["argv"])
        return True, f"Opening {item['label']}"
    _startfile(item["target"])
    return True, f"Opening {item['label']}"


# --------------------------------------------------------------------------- Fuzzy App Matching & Closing
_SPOKEN_FIXES = {
    "note pad": "notepad", "not pad": "notepad", "notepad plus": "notepad",
    "calculater": "calculator", "calculate": "calculator",
    "visuall studio": "vscode", "visual studio": "vscode", "vs coat": "vscode",
    "crome": "chrome", "chrom": "chrome", "google": "chrome",
    "claud": "claude", "kloud": "claude", "cloud": "claude",
    "spotifiy": "spotify", "spotifi": "spotify",
    "exel": "excel", "excell": "excel",
}


def _candidates():
    custom = _load_custom()
    out = []
    for key, eff in custom.items():
        out.append(("custom", key, eff["label"], [key, _norm(eff["label"]), *eff.get("_aliases", [])], eff))
    for key, spec in BUILTIN_APPS.items():
        out.append(("builtin", key, spec["label"], [key, _norm(spec["label"]), *[_norm(a) for a in spec["aliases"]]], spec))
    for key, item in _installed_apps().items():
        out.append(("installed", key, item["label"], [key, _norm(item["label"])], item))
    return out


def _match_app(spoken):
    q = _norm(spoken)
    q = _SPOKEN_FIXES.get(q, q)
    if not q:
        return None
    cands = _candidates()

    for tier in ("custom", "builtin", "installed"):
        for kind, key, label, names, payload in cands:
            if kind == tier and q in names:
                return (kind, key, label, payload, 1.0)

    for tier in ("custom", "builtin", "installed"):
        for kind, key, label, names, payload in cands:
            if kind == tier and any(re.search(r"(?:^| )" + re.escape(n) + r"(?:$| )", q) for n in names if len(n) >= 3):
                return (kind, key, label, payload, 0.9)

    best = None
    for kind, key, label, names, payload in cands:
        for n in names:
            if abs(len(n) - len(q)) > 4:
                continue
            r = difflib.SequenceMatcher(None, q, n).ratio()
            if r >= 0.78 and (best is None or r > best[4]):
                best = (kind, key, label, payload, r)
    return best


def _close_targets_for(spoken):
    m = _match_app(spoken)
    if m:
        kind, key, label, payload, _ = m
        if kind == "builtin":
            return label, list(payload.get("close") or [])
        if kind == "custom" and payload.get("close"):
            c = payload["close"]
            return label, c if isinstance(c, list) else [c]
    q = _norm(spoken)
    return spoken.strip(), [q, q + ".exe"]


def _close_app(spoken):
    label, targets = _close_targets_for(spoken)
    if not targets:
        return False, f"Don't know how to close {label}."
    if SYSTEM == "Windows":
        killed = False
        for t in targets:
            proc = subprocess.run(["taskkill", "/IM", t, "/F"], capture_output=True, text=True, creationflags=CREATE_NO_WINDOW)
            if proc.returncode == 0:
                killed = True
        return (True, f"Closed {label}") if killed else (False, f"{label} doesn't seem to be open.")
    if SYSTEM == "Darwin":
        for t in targets:
            proc = subprocess.run(["osascript", "-e", f'tell application "{t}" to quit'], capture_output=True, text=True)
            if proc.returncode == 0:
                return True, f"Closed {label}"
        return False, f"{label} doesn't seem to be open."
    killed = False
    for t in targets:
        proc = subprocess.run(["pkill", "-f", t], capture_output=True, text=True)
        if proc.returncode == 0:
            killed = True
    return (True, f"Closed {label}") if killed else (False, f"{label} doesn't seem to be open.")


# --------------------------------------------------------------------------- URL & Web Search Helpers
def _looks_like_url(s):
    s = s.strip()
    if not s or " " in s:
        return False
    if re.match(r"^https?://", s, re.I):
        return True
    return bool(re.match(r"^[a-z0-9-]+(\.[a-z0-9-]+)+(/.*)?$", s, re.I))


def _open_url_or_site(raw_target):
    t = raw_target.strip().strip('"').strip("'")
    low = _norm(t)
    if low in SITES:
        label, url = SITES[low]
        webbrowser.open(url)
        return True, f"Opening {label}"
    for k, (label, url) in SITES.items():
        if re.search(r"\b" + re.escape(k) + r"\b", low):
            webbrowser.open(url)
            return True, f"Opening {label}"
    if _looks_like_url(t):
        url = t if re.match(r"^https?://", t, re.I) else "https://" + t
        webbrowser.open(url)
        return True, f"Opening {url}"
    return False, None


def _web_search(query, engine="google"):
    q = (query or "").strip()
    if not q:
        return False, "What should I search for?"
    if engine == "youtube":
        webbrowser.open("https://www.youtube.com/results?search_query=" + quote_plus(q))
        return True, f"Searching YouTube for “{q}”"
    webbrowser.open("https://www.google.com/search?q=" + quote_plus(q))
    return True, f"Searching Google for “{q}”"


# --------------------------------------------------------------------------- OS-Level Actions
def _os_action(action):
    if action == "volume_up":
        if SYSTEM == "Windows":
            subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "$w = New-Object -ComObject WScript.Shell; 1..5 | ForEach-Object { $w.SendKeys([char]175) }"],
                creationflags=CREATE_NO_WINDOW,
            )
            return True, "System volume up"
        if SYSTEM == "Darwin":
            subprocess.run(["osascript", "-e", "set volume output volume (min 100 ((output volume of (get volume settings)) + 12))"])
            return True, "System volume up"
        if shutil.which("pactl"):
            subprocess.run(["pactl", "set-sink-volume", "@DEFAULT_SINK@", "+10%"])
            return True, "System volume up"
        return False, "System volume control isn't supported here."

    if action == "volume_down":
        if SYSTEM == "Windows":
            subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "$w = New-Object -ComObject WScript.Shell; 1..5 | ForEach-Object { $w.SendKeys([char]174) }"],
                creationflags=CREATE_NO_WINDOW,
            )
            return True, "System volume down"
        if SYSTEM == "Darwin":
            subprocess.run(["osascript", "-e", "set volume output volume (max 0 ((output volume of (get volume settings)) - 12))"])
            return True, "System volume down"
        if shutil.which("pactl"):
            subprocess.run(["pactl", "set-sink-volume", "@DEFAULT_SINK@", "-10%"])
            return True, "System volume down"
        return False, "System volume control isn't supported here."

    if action == "volume_mute":
        if SYSTEM == "Windows":
            subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "(New-Object -ComObject WScript.Shell).SendKeys([char]173)"],
                creationflags=CREATE_NO_WINDOW,
            )
            return True, "Toggled system mute"
        if SYSTEM == "Darwin":
            subprocess.run(["osascript", "-e", "set volume output muted (not (output muted of (get volume settings)))"])
            return True, "Toggled system mute"
        if shutil.which("pactl"):
            subprocess.run(["pactl", "set-sink-mute", "@DEFAULT_SINK@", "toggle"])
            return True, "Toggled system mute"
        return False, "System mute isn't supported here."

    if action == "show_desktop":
        if SYSTEM == "Windows":
            subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "(New-Object -ComObject Shell.Application).MinimizeAll()"],
                creationflags=CREATE_NO_WINDOW,
            )
            return True, "Minimized windows"
        if SYSTEM == "Darwin":
            subprocess.run(["osascript", "-e", 'tell application "System Events" to key code 103'])
            return True, "Show desktop"
        return False, "Show desktop isn't supported here."

    if action == "lock_screen":
        if SYSTEM == "Windows":
            subprocess.run(["rundll32.exe", "user32.dll,LockWorkStation"], creationflags=CREATE_NO_WINDOW)
            return True, "Locking screen"
        if SYSTEM == "Darwin":
            subprocess.run(["pmset", "displaysleepnow"])
            return True, "Locking screen"
        return False, "Lock screen isn't supported here."

    if action == "screenshot":
        shots_dir = os.path.join(os.path.expanduser("~"), "Pictures", "Verdant Screenshots")
        os.makedirs(shots_dir, exist_ok=True)
        path = os.path.join(shots_dir, f"shot_{time.strftime('%Y%m%d_%H%M%S')}.png")
        if SYSTEM == "Windows":
            ps = (
                "Add-Type -AssemblyName System.Windows.Forms,System.Drawing; "
                "$b = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds; "
                "$bmp = New-Object System.Drawing.Bitmap $b.Width, $b.Height; "
                "$g = [System.Drawing.Graphics]::FromImage($bmp); "
                "$g.CopyFromScreen($b.Location, [System.Drawing.Point]::Empty, $b.Size); "
                f"$bmp.Save('{path.replace(chr(39), chr(39)*2)}')"
            )
            proc = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True, creationflags=CREATE_NO_WINDOW)
            if proc.returncode == 0 and os.path.exists(path):
                return True, f"Saved screenshot to {path}"
            return False, "Couldn't take a screenshot."
        if SYSTEM == "Darwin":
            proc = subprocess.run(["screencapture", "-x", path], capture_output=True, text=True)
            return (True, f"Saved screenshot to {path}") if proc.returncode == 0 else (False, "Couldn't take a screenshot.")
        for tool, args in (("gnome-screenshot", ["-f", path]), ("scrot", [path]), ("import", ["-window", "root", path])):
            if shutil.which(tool):
                proc = subprocess.run([tool, *args], capture_output=True, text=True)
                if proc.returncode == 0:
                    return True, f"Saved screenshot to {path}"
        return False, "Install gnome-screenshot or scrot for screenshots."

    return False, f"Unknown OS action '{action}'."


# --------------------------------------------------------------------------- VS Code Theme Pack & Sync
_THEME_SPECS = [
    ("Verdant Sunset Bedroom", "dark", "#1a1118", "#f6e7ef", "#e888a8", "#34202e", "#e888a8", "#f4b860", "#82d8b8", "#9ec5ff", "#d9a7ff", "#988292"),
    ("Verdant Attic Library", "dark", "#17130f", "#efe6d8", "#d8a25e", "#2b2219", "#e0a96d", "#f2c14e", "#95c68b", "#8ab6d6", "#cfa0e9", "#9c8e7e"),
    ("Verdant Rainy Tea Room", "dark", "#10191d", "#e2eff3", "#6fb3c8", "#1d2d35", "#7ec4cf", "#e6be7a", "#7ec8a8", "#6fb3c8", "#a8c7fa", "#7d96a1"),
    ("Verdant Vine Greenhouse", "dark", "#0f1a14", "#e3f1e8", "#68b684", "#1b2e23", "#74c69d", "#e9c46a", "#52b788", "#80cbc4", "#b7e4c7", "#7c9687"),
    ("Verdant Blossom Atrium", "dark", "#1b1218", "#f7e8f0", "#e5989b", "#31202b", "#f28482", "#f6bd60", "#84a59d", "#a9def9", "#e4c1f9", "#9d8594"),
    ("Verdant Ocean Night Room", "dark", "#0b1320", "#e2ecf7", "#5c9ead", "#152338", "#64dfdf", "#ffd166", "#4ea8de", "#48bfe3", "#90e0ef", "#748ca8"),
    ("Verdant Garden Lounge", "dark", "#131912", "#e8f0e4", "#8ab17d", "#212c1f", "#a3b18a", "#e9c46a", "#74c69d", "#90be6d", "#c7f9cc", "#849480"),
    ("Verdant Sunset Kitchen", "dark", "#1d130e", "#f7e8de", "#f4845f", "#332118", "#f79d65", "#f6bd60", "#90be6d", "#f9c74f", "#f28482", "#a3897b"),
    ("Verdant Daylight", "light", "#f7f5ef", "#1e2421", "#2f6f4e", "#eae5d9", "#2f6f4e", "#9c6214", "#2b7a5b", "#285e8a", "#6a4c93", "#6b736e"),
]

ROOM_TO_THEME = {
    "bedroom": "Verdant Sunset Bedroom",
    "attic": "Verdant Attic Library",
    "rain": "Verdant Rainy Tea Room",
    "greenhouse": "Verdant Vine Greenhouse",
    "atrium": "Verdant Blossom Atrium",
    "ocean": "Verdant Ocean Night Room",
    "living": "Verdant Garden Lounge",
    "kitchen": "Verdant Sunset Kitchen",
}

MOOD_TO_THEME = {
    "rose": "Verdant Blossom Atrium",
    "sunlight": "Verdant Sunset Kitchen",
    "greenish": "Verdant Vine Greenhouse",
    "blue": "Verdant Ocean Night Room",
    "default": "Verdant Daylight",
}


def _slug(name):
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def _theme_json(spec):
    name, ui_theme, bg, fg, accent, panel, kw, str_c, fn_c, var_c, type_c, cmt = spec
    return {
        "name": name,
        "type": ui_theme,
        "colors": {
            "editor.background": bg,
            "editor.foreground": fg,
            "activityBar.background": panel,
            "activityBar.foreground": fg,
            "activityBar.activeBorder": accent,
            "sideBar.background": panel,
            "sideBar.foreground": fg,
            "sideBarTitle.foreground": accent,
            "statusBar.background": accent,
            "statusBar.foreground": "#111315" if ui_theme == "dark" else "#ffffff",
            "titleBar.activeBackground": panel,
            "titleBar.activeForeground": fg,
            "focusBorder": accent,
            "button.background": accent,
            "button.foreground": "#111315" if ui_theme == "dark" else "#ffffff",
            "list.activeSelectionBackground": accent + "33",
            "list.activeSelectionForeground": fg,
            "editorCursor.foreground": accent,
            "editorLineNumber.foreground": cmt,
            "editorLineNumber.activeForeground": accent,
        },
        "tokenColors": [
            {"scope": ["comment", "punctuation.definition.comment"], "settings": {"foreground": cmt, "fontStyle": "italic"}},
            {"scope": ["keyword", "storage.type", "storage.modifier"], "settings": {"foreground": kw}},
            {"scope": ["string", "punctuation.definition.string"], "settings": {"foreground": str_c}},
            {"scope": ["entity.name.function", "support.function"], "settings": {"foreground": fn_c}},
            {"scope": ["variable", "support.variable", "parameter"], "settings": {"foreground": var_c}},
            {"scope": ["entity.name.type", "entity.name.class", "support.type"], "settings": {"foreground": type_c}},
        ],
    }


def _build_vsix_bytes():
    pkg = {
        "name": "verdant-rooms",
        "displayName": "Verdant Rooms",
        "description": "One VS Code theme for each Verdant room and mood.",
        "version": "1.0.0",
        "publisher": "verdant",
        "engines": {"vscode": "^1.75.0"},
        "categories": ["Themes"],
        "contributes": {
            "themes": [
                {"label": s[0], "uiTheme": "vs-dark" if s[1] == "dark" else "vs", "path": f"./themes/{_slug(s[0])}.json"}
                for s in _THEME_SPECS
            ]
        },
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("extension/package.json", json.dumps(pkg, indent=2))
        for s in _THEME_SPECS:
            zf.writestr(f"extension/themes/{_slug(s[0])}.json", json.dumps(_theme_json(s), indent=2))
    return buf.getvalue()


def _vscode_settings_path():
    if SYSTEM == "Windows":
        return os.path.join(os.environ.get("APPDATA", ""), "Code", "User", "settings.json")
    if SYSTEM == "Darwin":
        return os.path.expanduser("~/Library/Application Support/Code/User/settings.json")
    return os.path.expanduser("~/.config/Code/User/settings.json")


def _theme_installed():
    ext_root = os.path.expanduser("~/.vscode/extensions")
    if not os.path.isdir(ext_root):
        return False
    return any(n.startswith("verdant.verdant-rooms-") for n in os.listdir(ext_root))


def _vscode_status():
    sp = _vscode_settings_path()
    current = None
    if os.path.exists(sp):
        try:
            current = json.loads(open(sp, "r", encoding="utf-8-sig").read()).get("workbench.colorTheme")
        except Exception:
            current = None
    return {
        "installed": _theme_installed(),
        "currentTheme": current,
        "settingsPath": sp,
        "cliAvailable": bool(shutil.which("code") or shutil.which("code.cmd")),
        "themes": [s[0] for s in _THEME_SPECS],
    }


def _install_vscode_extension(body=None):
    body = body or {}
    ext_id = (body.get("extension_id") or "").strip()
    vsix_b64 = (body.get("vsix_base64") or "").strip()
    if ext_id and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*\.[A-Za-z0-9][A-Za-z0-9._-]*", ext_id):
        return False, "Invalid extension id (expected publisher.name)."     # also blocks '--flag' injection into the code CLI
    if vsix_b64:
        try:
            if len(vsix_b64) > 8 * 1024 * 1024:
                return False, "VSIX too large."
            raw = base64.b64decode(vsix_b64, validate=True)
            if not raw.startswith(b"PK"):
                return False, "That is not a valid VSIX (zip) file."
            fd, tmp_vsix = tempfile.mkstemp(suffix=".vsix", prefix="verdant_")
            with os.fdopen(fd, "wb") as fh:
                fh.write(raw)
            code_bin = shutil.which("code") or shutil.which("code.cmd")
            if not code_bin:
                return False, "VS Code `code` CLI not found in PATH"
            proc = subprocess.run([code_bin, "--install-extension", tmp_vsix, "--force"], capture_output=True, text=True, creationflags=_flags())
            try:
                os.remove(tmp_vsix)
            except OSError:
                pass
            if proc.returncode == 0:
                return True, "Installed Verdant Rooms theme pack into VS Code"
            return False, proc.stderr.strip() or "Failed to install VSIX"
        except Exception as exc:
            return False, f"Failed to install VSIX: {exc}"
    if ext_id and shutil.which("code"):
        proc = subprocess.run(["code", "--install-extension", ext_id, "--force"], capture_output=True, text=True)
        if proc.returncode == 0:
            return True, f"Installed VS Code extension {ext_id}"
        return False, proc.stderr.strip() or f"Failed to install {ext_id}"
    return False, "Provide extension_id (with `code` in PATH) or vsix_base64"


def _set_vscode_theme(theme_name):
    if not theme_name or not isinstance(theme_name, str):
        return False, "Missing theme name"
    sp = _vscode_settings_path()
    os.makedirs(os.path.dirname(sp), exist_ok=True)
    data = {}
    if os.path.exists(sp):
        try:
            cur = json.loads(open(sp, "r", encoding="utf-8-sig").read())
            if isinstance(cur, dict):
                data = cur
        except Exception:
            pass
    theme_name = re.sub(r"[\x00-\x1f\x7f]", "", theme_name).strip()[:80]
    if not theme_name:
        return False, "Missing theme name"
    data["workbench.colorTheme"] = theme_name
    with open(sp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=4)
    return True, f"Set VS Code theme to {theme_name}"


# --------------------------------------------------------------------------- Intent Types & History
BACKEND_TYPES = {"open_app", "close_app", "open_url", "web_search", "os_action", "vscode_install", "vscode_theme"}

INTENT_NAMES = {
    "open_app": "Open app",
    "close_app": "Close app",
    "open_url": "Open site",
    "web_search": "Web search",
    "os_action": "System",
    "vscode_install": "VS Code themes",
    "vscode_theme": "VS Code theme",
    "music_play": "Play music",
    "music_pause": "Pause music",
    "music_resume": "Resume music",
    "music_next": "Next song",
    "music_restart": "Restart song",
    "music_repeat": "Repeat song",
    "volume": "Music volume",
    "ambience": "Ambience",
    "mood": "Mood",
    "room_enter": "Enter room",
    "room_exit": "Leave room",
    "scroll": "Scroll",
    "stop": "Stop",
    "new_chat": "New chat",
    "press_key": "Key press",
    "type_text": "Type text",
    "page_action": "Page action",
}

_HISTORY = deque(maxlen=40)
_history_lock = threading.Lock()


def _record(text, itype, ok, message):
    entry = {
        "id": f"vc_{int(time.time() * 1000)}_{threading.get_ident() % 1000}",
        "time": time.strftime("%H:%M:%S"),
        "text": text,
        "type": itype,
        "label": INTENT_NAMES.get(itype, itype),
        "ok": bool(ok),
        "message": message,
    }
    with _history_lock:
        _HISTORY.appendleft(entry)
    return entry


def _recent_history(limit=12):
    with _history_lock:
        return list(_HISTORY)[:limit]


# --------------------------------------------------------------------------- Gemini AI Intent Parser
_AI_SYSTEM_PROMPT = """You are Verdant's multilingual, slang-aware voice command interpreter.
Convert the user's spoken or typed phrase (in ANY language, transliteration, or casual slang) into ONE JSON action object.

Allowed action shapes:
1. {"type": "open_app", "app": "<app name>"}
2. {"type": "close_app", "app": "<app name>"}
3. {"type": "open_url", "url_or_site": "<url or site name>"}
4. {"type": "web_search", "query": "<search query>", "engine": "google" | "youtube"}
5. {"type": "os_action", "action": "volume_up" | "volume_down" | "volume_mute" | "show_desktop" | "lock_screen" | "screenshot"}
6. {"type": "music_play", "query": "<song or vibe query>"}
7. {"type": "music_pause"}
8. {"type": "music_resume"}
9. {"type": "music_next"}
10. {"type": "music_restart"}
11. {"type": "music_repeat", "enabled": true | false}
12. {"type": "volume", "mode": "up" | "down" | "set" | "max" | "mute" | "unmute", "amount": <0-100>}
13. {"type": "ambience", "channel": "breeze" | "downpour" | "stream" | "glow" | "all", "mode": "on" | "off" | "up" | "down" | "set", "amount": <0-100>}
14. {"type": "mood", "mood": "rose" | "sunlight" | "greenish" | "blue"}
15. {"type": "room_enter", "room": "bedroom" | "attic" | "rain" | "greenhouse" | "atrium" | "ocean" | "living" | "kitchen"}
16. {"type": "room_exit"}
17. {"type": "scroll", "target": "down" | "up" | "top" | "bottom" | "how" | "moods" | "studio", "continuous": true | false}
18. {"type": "stop"}
19. {"type": "unknown", "reason": "<short reason>"}

Reply with ONLY a single JSON object. No markdown fences, no commentary."""


_AI_CACHE = OrderedDict()
_AI_CACHE_MAX = 128
_ai_cache_lock = threading.Lock()


def _get_genai_client():
    global _genai_client
    with _client_lock:
        if _genai_client is not None:
            return _genai_client
    api_key = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
    if not api_key:
        return None
    try:
        from google import genai
        client = genai.Client(api_key=api_key)
        with _client_lock:
            if _genai_client is None:
                _genai_client = client
        return _genai_client
    except Exception:
        return None


def _ai_intent(text, lang="", context=None):
    client = _get_genai_client()
    if not client:
        return None
    cache_key = f"{lang}:{_norm(text)}"
    with _ai_cache_lock:
        if cache_key in _AI_CACHE:
            _AI_CACHE.move_to_end(cache_key)
            return dict(_AI_CACHE[cache_key])

    ctx_snippet = ""
    if isinstance(context, dict) and context:
        ctx_snippet = f"\nContext: {json.dumps(context, ensure_ascii=False)}"
    lang_snippet = f"\nSelected language: {lang}" if lang else ""

    try:
        resp = client.models.generate_content(
            model=VOICE_MODEL,
            contents=f"{_AI_SYSTEM_PROMPT}{lang_snippet}{ctx_snippet}\nUser phrase: {text}",
        )
        raw = (resp.text or "").strip()
        m = re.search(r"\{.*\}", raw, re.DOTALL)
        if not m:
            return None
        obj = json.loads(m.group(0))
        if not isinstance(obj, dict) or not obj.get("type"):
            return None
        with _ai_cache_lock:
            _AI_CACHE[cache_key] = dict(obj)
            while len(_AI_CACHE) > _AI_CACHE_MAX:
                _AI_CACHE.popitem(last=False)
        return obj
    except Exception:
        return None


# --------------------------------------------------------------------------- Heuristic & Normalization Pipeline
def _heuristic_intent(text, context=None):
    n = _norm(text)
    if not n:
        return None
    expanded = _expand_slang_tokens(n)

    if re.fullmatch(r"(?:stop|stop scroll|stop scrolling|stop auto ?scroll|pause scroll|ruk|ruko|ruk jao|bas|band karo|रुको|रुक जाओ|बस|बंद करो)", expanded):
        return {"type": "stop"}

    if re.fullmatch(r"(?:scroll|auto ?scroll|keep scrolling|scroll slowly|slow scroll|scroll down slowly|neeche scroll|niche scroll|scroll karo|neeche jao|नीचे स्क्रॉल|स्क्रॉल करो)", expanded):
        return {"type": "scroll", "target": "down", "continuous": True}

    if re.fullmatch(r"(?:scroll up slowly|keep scrolling up|upar scroll|upar scroll karo|upar jao|ऊपर स्क्रॉल)", expanded):
        return {"type": "scroll", "target": "up", "continuous": True}

    m_close = re.match(r"^(?:close|quit|exit|kill|band)\s+(.+)$", expanded)
    if m_close and not re.fullmatch(r"(?:the |this )?room", m_close.group(1).strip()):
        return {"type": "close_app", "app": m_close.group(1).strip()}

    m_open = re.match(r"^(?:open|launch|start|run)\s+(.+)$", expanded)
    if m_open:
        target = m_open.group(1).strip()
        if _looks_like_url(target) or _norm(target) in SITES:
            return {"type": "open_url", "url_or_site": target}
        return {"type": "open_app", "app": target}

    m_yt = re.match(r"^(?:search|look up|find)\s+(.+?)\s+(?:on|in)\s+(?:youtube|yt)$", expanded) or re.match(r"^(?:youtube|yt)\s+search\s+(.+)$", expanded)
    if m_yt:
        return {"type": "web_search", "query": m_yt.group(1).strip(), "engine": "youtube"}

    m_g = re.match(r"^(?:search(?:\s+google)?(?:\s+for)?|google(?:\s+for)?|look up)\s+(.+)$", expanded)
    if m_g:
        return {"type": "web_search", "query": m_g.group(1).strip(), "engine": "google"}

    if any(k in expanded for k in ("screenshot", "screen shot", "capture screen")):
        return {"type": "os_action", "action": "screenshot"}
    if any(k in expanded for k in ("show desktop", "minimize all", "hide windows")):
        return {"type": "os_action", "action": "show_desktop"}
    if any(k in expanded for k in ("lock screen", "lock pc", "lock computer", "lock mac")):
        return {"type": "os_action", "action": "lock_screen"}
    if re.search(r"\b(?:system volume|pc volume|computer volume|mac volume)\b.*\b(?:up|louder|higher)\b", expanded):
        return {"type": "os_action", "action": "volume_up"}
    if re.search(r"\b(?:system volume|pc volume|computer volume|mac volume)\b.*\b(?:down|quieter|lower)\b", expanded):
        return {"type": "os_action", "action": "volume_down"}

    return None


def parse_and_normalize(text, lang="", context=None):
    """Return (intent_dict, source_str) where source_str is 'rules' or 'ai'."""
    h = _heuristic_intent(text, context=context)
    if h is not None:
        return h, "rules"

    ai = _ai_intent(text, lang=lang, context=context)
    if ai is not None:
        return ai, "ai"

    return {"type": "unknown", "reason": f'I didn\'t catch a command in "{text}".'}, "rules"


# --------------------------------------------------------------------------- Backend Execution
def _execute(intent):
    itype = intent.get("type")

    if itype == "open_app":
        spoken = intent.get("app") or ""
        m = _match_app(spoken)
        if not m:
            return False, f"Couldn't find an app matching “{spoken}”. Check voice_apps.json or your installed apps.", intent
        kind, key, label, payload, _ = m
        if kind == "builtin":
            ok, msg = payload["launch"]()
        elif kind == "custom":
            ok, msg = _launch_custom(key, payload)
        else:
            ok, msg = _launch_installed(payload)
        return ok, msg, {**intent, "app": label}

    if itype == "close_app":
        spoken = intent.get("app") or ""
        ok, msg = _close_app(spoken)
        return ok, msg, intent

    if itype == "open_url":
        raw_t = intent.get("url_or_site") or intent.get("url") or ""
        ok, msg = _open_url_or_site(raw_t)
        if ok:
            return True, msg, intent
        if _looks_like_url(raw_t):
            url = raw_t if re.match(r"^https?://", raw_t, re.I) else "https://" + raw_t
            webbrowser.open(url)
            return True, f"Opening {url}", intent
        return False, f"Couldn't open “{raw_t}”.", intent

    if itype == "web_search":
        q = intent.get("query") or ""
        eng = (intent.get("engine") or "google").lower()
        ok, msg = _web_search(q, engine="youtube" if "yt" in eng or "youtube" in eng else "google")
        return ok, msg, intent

    if itype == "os_action":
        act = intent.get("action") or ""
        ok, msg = _os_action(act)
        return ok, msg, intent

    if itype == "vscode_install":
        vsix_path = os.path.join(HERE, "verdant-rooms.vsix")
        if os.path.exists(vsix_path):
            with open(vsix_path, "rb") as fh:
                b64 = base64.b64encode(fh.read()).decode("ascii")
        else:
            b64 = base64.b64encode(_build_vsix_bytes()).decode("ascii")
        ok, msg = _install_vscode_extension({"vsix_base64": b64})
        return ok, msg, intent

    if itype == "vscode_theme":
        room = (intent.get("room") or "").strip().lower()
        mood = (intent.get("mood") or "default").strip().lower()
        theme_name = intent.get("theme") or ROOM_TO_THEME.get(room) or MOOD_TO_THEME.get(mood) or "Verdant Daylight"
        ok, msg = _set_vscode_theme(theme_name)
        return ok, msg, {**intent, "theme": theme_name, "installed": _theme_installed()}

    return False, f"Unsupported backend action: {itype}", intent


def _all_apps_list():
    custom = _load_custom()
    rows = []
    for key, eff in custom.items():
        rows.append({"source": "custom", "key": key, "label": eff["label"], "aliases": eff.get("_aliases", [])})
    for key, spec in BUILTIN_APPS.items():
        rows.append({"source": "builtin", "key": key, "label": spec["label"], "aliases": spec["aliases"]})
    for key, item in _installed_apps().items():
        rows.append({"source": "installed", "key": key, "label": item["label"], "aliases": []})
    return rows


# --------------------------------------------------------------------------- Routes
@voice_bp.route("/api/voice/command", methods=["POST"])
def voice_command():
    body = request.get_json(silent=True) or {}
    text = (body.get("text") or "").strip()
    lang = (body.get("lang") or "").strip()
    context = body.get("context") if isinstance(body.get("context"), dict) else {}
    if not text:
        return jsonify(ok=False, handled=False, message="No voice text received"), 400

    intent, source = parse_and_normalize(text, lang=lang, context=context)
    itype = intent.get("type", "unknown")

    if itype == "unknown":
        msg = intent.get("reason") or f'I didn\'t catch a command in "{text}"'
        entry = _record(text, "unknown", False, msg)
        return jsonify(
            ok=False,
            handled=False,
            source=source,
            intent=intent,
            message=msg,
            history=_recent_history(),
            entry=entry,
        )

    if itype in BACKEND_TYPES:
        ok, msg, action = _execute(intent)
        entry = _record(text, itype, ok, msg)
        return jsonify(
            ok=ok,
            handled=True,
            source=source,
            intent=intent,
            action=action,
            actions=[action],
            message=msg,
            history=_recent_history(),
            entry=entry,
        )

    msg = f"{INTENT_NAMES.get(itype, itype)}: {text}"
    entry = _record(text, itype, True, msg)
    return jsonify(
        ok=True,
        handled=True,
        source=source,
        intent=intent,
        action=intent,
        actions=[intent],
        message=msg,
        history=_recent_history(),
        entry=entry,
    )


@voice_bp.route("/api/voice/status", methods=["GET"])
def voice_status():
    _load_custom()
    ai_on = bool(_get_genai_client())
    return jsonify(
        ok=True,
        system=SYSTEM,
        ai=ai_on,
        ai_enabled=ai_on,
        model=VOICE_MODEL,
        custom_apps_file=CUSTOM_APPS_FILE,
        custom_apps_count=len(_custom["apps"]),
        custom_apps_error=_custom["error"],
        history=_recent_history(),
    )


@voice_bp.route("/api/voice/apps", methods=["GET"])
def voice_apps():
    return jsonify(ok=True, apps=_all_apps_list())


@voice_bp.route("/api/vscode/status", methods=["GET"])
def vscode_status():
    return jsonify(_vscode_status())


@voice_bp.route("/api/vscode/install", methods=["POST"])
def vscode_install():
    body = request.get_json(silent=True) or {}
    ok, msg = _install_vscode_extension(body)
    return jsonify(ok=ok, message=msg, status=_vscode_status()), (200 if ok else 400)


@voice_bp.route("/api/vscode/theme", methods=["POST"])
def vscode_theme():
    body = request.get_json(silent=True) or {}
    theme = body.get("theme") or body.get("colorTheme") or ""
    ok, msg = _set_vscode_theme(theme)
    return jsonify(ok=ok, message=msg, status=_vscode_status()), (200 if ok else 400)