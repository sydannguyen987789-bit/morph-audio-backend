import json
import re
import shutil
import subprocess
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from ytmusicapi import YTMusic

FFMPEG_BIN = shutil.which("ffmpeg") or "ffmpeg"

app = FastAPI()
ytmusic = YTMusic()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

DOWNLOAD_DIR = Path("/tmp/morph_audio")
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

FORMAT_MAP = {
    "m4a-128": ("m4a", ["-c:a", "aac", "-b:a", "128k"]),
    "m4a-256": ("m4a", ["-c:a", "aac", "-b:a", "256k"]),
    "mp3-128": ("mp3", ["-c:a", "libmp3lame", "-b:a", "128k"]),
    "mp3-320": ("mp3", ["-c:a", "libmp3lame", "-b:a", "320k"]),
    "opus-160": ("opus", ["-c:a", "libopus", "-b:a", "160k"]),
    "flac": ("flac", ["-c:a", "flac"]),
    "alac": ("m4a", ["-c:a", "alac"]),
    "wav": ("wav", ["-c:a", "pcm_s16le"]),
}

PIPED_INSTANCES = [
    "https://pipedapi.kavin.rocks",
    "https://pipedapi.adminforge.de",
    "https://api.piped.private.coffee",
    "https://pipedapi.nosebs.ru",
    "https://piped-api.lunar.icu",
    "https://pipedapi.drgns.space",
    "https://pipedapi.moomoo.me",
]

INVIDIOUS_INSTANCES = [
    "https://inv.nadeko.net",
    "https://invidious.nerdvpn.de",
    "https://yewtu.be",
    "https://iv.ggtyler.dev",
    "https://invidious.privacyredirect.com",
    "https://vid.puffyan.us",
]


def http_get_json(url: str, timeout: int = 8) -> dict:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def get_spotify_oembed(spotify_url: str) -> dict:
    encoded = urllib.parse.quote(spotify_url, safe="")
    data = http_get_json(f"https://open.spotify.com/oembed?url={encoded}", timeout=10)
    return {
        "title": data.get("title", "").strip(),
        "thumbnail": data.get("thumbnail_url", "").strip(),
    }


def score_ytm_item(item: dict, query_lower: str) -> int:
    score = 0
    title = (item.get("title") or "").lower()
    artists = " ".join(a.get("name", "") for a in item.get("artists", [])).lower()
    combined = f"{title} {artists}"

    if "topic" in artists:
        score += 25
    if item.get("resultType") == "song":
        score += 15

    for token in re.findall(r"\w+", query_lower):
        if len(token) > 2 and token in combined:
            score += 5

    noisy_words = ["cover", "live", "karaoke", "instrumental", "remix", "nightcore", "slowed", "sped up", "8d"]
    for word in noisy_words:
        if word in title and word not in query_lower:
            score -= 30

    return score


def find_ytm_candidates(query: str) -> list[dict]:
    candidates = ytmusic.search(query, filter="songs", limit=6) or []
    if not candidates:
        candidates = ytmusic.search(query, limit=6) or []
    valid = [c for c in candidates if c.get("videoId")]
    q_lower = query.lower()
    valid.sort(key=lambda item: score_ytm_item(item, q_lower), reverse=True)
    return valid


def extract_video_id(raw_url: str) -> Optional[str]:
    m = re.search(r"(?:v=|youtu\.be/)([A-Za-z0-9_-]{11})", raw_url)
    return m.group(1) if m else None


def fetch_direct_audio_stream(video_id: str) -> Optional[str]:
    for base in PIPED_INSTANCES:
        try:
            data = http_get_json(f"{base}/streams/{video_id}", timeout=7)
            streams = data.get("audioStreams") or []
            streams = [s for s in streams if s.get("url")]
            if streams:
                streams.sort(key=lambda s: int(s.get("bitrate") or 0), reverse=True)
                return streams[0]["url"]
        except Exception:
            continue

    for base in INVIDIOUS_INSTANCES:
        try:
            data = http_get_json(f"{base}/api/v1/videos/{video_id}", timeout=7)
            formats = data.get("adaptiveFormats") or []
            audio_only = [
                f for f in formats
                if f.get("url") and str(f.get("type", "")).startswith("audio/")
            ]
            if audio_only:
                audio_only.sort(key=lambda f: int(f.get("bitrate") or 0), reverse=True)
                return audio_only[0]["url"]
        except Exception:
            continue

    return None


@app.get("/health")
def health_check():
    return {"status": "ok", "ffmpeg": shutil.which("ffmpeg") is not None}


@app.get("/resolve")
def resolve_audio(url: str
