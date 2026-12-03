# Verdant — Find your flow

A mood-based focus and music studio. Pick an atmosphere, step into an animated room, run a focus timer, and control everything with your voice.

**Live demo:** _add your Render link here_ · **Demo video:** _add your link here_

![Verdant screenshot](assets/screenshot.png)

## Features
- **Mood atmospheres** – four moods that retheme the whole page, with 3D-tilting cards and an interactive cutaway house.
- **Eight animated rooms** – full-screen room videos with a WebGL sharpening and depth-parallax enhancer.
- **Music studio** – search YouTube Music, play full tracks, build your own playlists and favourites.
- **Voice control** – "create playlist Gym Mix", "add Espresso to Gym Mix", "start timer 25 minutes", "open the ocean room".
- **Focus timer and ambience mixer** – custom timer lengths and layered rain / nature sounds.
- **Accounts** – register and sign in with per-user playlists.

## Tech stack
**Frontend:** HTML, CSS, vanilla JavaScript, Three.js, WebGL (GLSL shaders), Web Speech API
**Backend:** Python, Flask, GraphQL (Ariadne), ytmusicapi, yt-dlp, Google Gemini (optional)

## Security
Signed, expiring login tokens · scrypt password hashing · per-user data isolation · rate limiting · strict CORS · Content-Security-Policy and other security headers · output escaping against XSS · only `index.html` and `/assets` are served.

## Run locally
```bash
cd backend
python -m venv .venv
.venv\Scripts\activate          # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
copy .env.example .env          # then fill in the values (optional: GEMINI_API_KEY)
python app.py
```
Open http://127.0.0.1:4000

## Deploy
Push to GitHub, then on Render choose **New + > Blueprint** and select this repo (`render.yaml` is included). Add `GEMINI_API_KEY` in the dashboard if you want AI mixes.
Note: the free tier sleeps when idle and has a temporary disk, so accounts reset on redeploy. Music streaming may be limited on cloud hosts.

## What I learned
_Add 2-3 lines in your own words: e.g. building the WebGL depth effect, designing a voice-command parser, hardening a Flask API._
