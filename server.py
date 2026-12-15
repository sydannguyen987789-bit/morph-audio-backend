import json
import os
import re
import shutil
import subprocess
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import List, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from ytmusicapi import YTMusic

FFMPEG_BIN = shutil.which("ffmpeg") or "ffmpeg"
COOKIE_FILE = Path("/tmp/yt_cookies.txt")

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
    "m4a-128": ("m4a", "128K"),
    "m4a-256": ("m4a", "256K"),
    "mp3-128": ("mp3", "128K"),
    "mp3-320": ("mp3", "320K"),
    "opus-160": ("opus", "160K"),
    "flac": ("flac", "0"),
    "alac": ("m4a", "0"),
    "wav": ("wav", "0"),
}


def sync_cookie_file() -> Optional[str]:
    raw_cookies = os.environ.get("YT_COOKIES", "").strip()
    if not raw_cookies:
        return None
    COOKIE_FILE.write_text(raw_cookies + "\n", encoding="utf-8")
    return str(COOKIE_FILE)


def get_spotify_oembed(spotify_url: str) -> dict:
    encoded = urllib.parse.quote(spotify_url, safe="")
    oembed_url = f"https://open.spotify.com/oembed?url={encoded}"
    req = urllib.request.Request(oembed_url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8"))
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


def find_ytm_candidates(query: str) -> List[dict]:
    candidates = ytmusic.search(query, filter="songs", limit=5) or []
    if not candidates:
        candidates = ytmusic.search(query, limit=5) or []
    valid = [c for c in candidates if c.get("videoId")]
    q_lower = query.lower()
    valid.sort(key=lambda item: score_ytm_item(item, q_lower), reverse=True)
    return valid


@app.get("/health")
def health_check():
    return {
        "status": "ok",
        "ffmpeg": shutil.which("ffmpeg") is not None,
        "has_cookies": bool(os.environ.get("YT_COOKIES", "").strip()),
    }


@app.get("/resolve")
def resolve_audio(url: str, format: str, request: Request):
    if not url or not url.strip():
        raise HTTPException(status_code=400, detail="Missing url parameter")

    fmt_key = format.lower().strip()
    if fmt_key not in FORMAT_MAP:
        raise HTTPException(status_code=400, detail=f"Unsupported format: {format}")

    ext, quality = FORMAT_MAP[fmt_key]
    raw_input = url.strip()
    search_query = raw_input
    cover_url = ""

    if "open.spotify.com" in raw_input:
        try:
            meta = get_spotify_oembed(raw_input)
            if not meta["title"]:
                raise ValueError("Empty title from oEmbed")
            search_query = meta["title"]
            cover_url = meta["thumbnail"]
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Cannot read Spotify track info: {exc}")

    track_title = search_query
    if raw_input.startswith(("http://", "https://")) and "open.spotify.com" not in raw_input:
        target_urls = [raw_input]
    else:
        candidates = find_ytm_candidates(search_query)
        if not candidates:
            return {
                "title": track_title,
                "thumbnail": cover_url,
                "format": fmt_key,
                "url": "",
                "fallback": True,
                "message": "Không tìm thấy bản phát tương thích cho bài hát này.",
            }
        top = candidates[0]
        artist_names = ", ".join(a.get("name", "") for a in top.get("artists", []) if a.get("name"))
        clean_title = top.get("title") or search_query
        track_title = f"{artist_names} - {clean_title}" if artist_names else clean_title
        target_urls = [f"https://www.youtube.com/watch?v={c['videoId']}" for c in candidates[:2]]

    cookie_path = sync_cookie_file()
    job_id = str(uuid.uuid4())
    out_dir = DOWNLOAD_DIR / job_id
    out_dir.mkdir(parents=True, exist_ok=True)

    safe_name = re.sub(r'[\\/*?:"<>|]', "_", track_title).strip() or "audio"
    out_template = str(out_dir / f"{safe_name}.%(ext)s")

    last_err = ""
    for target_url in target_urls:
        cmd = [
            "yt-dlp",
            "--no-playlist",
            "--no-warnings",
            "--force-ipv4",
            target_url,
            "-f",
            "bestaudio/best",
            "-x",
            "--audio-format",
            ext,
            "--audio-quality",
            quality,
            "--embed-metadata",
            "--ffmpeg-location",
            FFMPEG_BIN,
            "-o",
            out_template,
        ]
        if cookie_path:
            cmd.extend(["--cookies", cookie_path])

        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
        files = list(out_dir.glob(f"*.{ext}"))
        if proc.returncode == 0 and files:
            file_path = files[0]
            base_url = str(request.base_url).rstrip("/")
            encoded_name = urllib.parse.quote(file_path.name)
            return {
                "title": track_title,
                "thumbnail": cover_url,
                "url": f"{base_url}/file/{job_id}/{encoded_name}",
                "format": fmt_key,
            }
        last_err = (proc.stderr or "").strip()[-250:]

    shutil.rmtree(out_dir, ignore_errors=True)
    return {
        "title": track_title,
        "thumbnail": cover_url,
        "format": fmt_key,
        "url": "",
        "fallback": True,
        "message": "Nguồn âm thanh từ chối yêu cầu tải từ máy chủ. Hãy kiểm tra lại YT_COOKIES trên Render.",
        "detail": last_err,
    }


@app.get("/file/{job_id}/{filename}")
def serve_file(job_id: str, filename: str):
    file_path = DOWNLOAD_DIR / job_id / filename
    if not file_path.exists() or not file_path.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(
        path=str(file_path),
        filename=filename,
        media_type="application/octet-stream",
    )
