import json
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

COBALT_ENDPOINTS = [
    "https://api.cobalt.tools/",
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


def http_post_json(url: str, payload: dict, timeout: int = 10) -> dict:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
            "Accept": "application/json",
            "Content-Type": "application/json",
        },
        method="POST",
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


def find_ytm_candidates(query: str) -> List[dict]:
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

    watch_url = f"https://www.youtube.com/watch?v={video_id}"
    for endpoint in COBALT_ENDPOINTS:
        try:
            data = http_post_json(
                endpoint,
                {"url": watch_url, "downloadMode": "audio"},
                timeout=10,
            )
            if isinstance(data, dict) and data.get("url"):
                return data["url"]
        except Exception:
            continue

    return None


@app.get("/health")
def health_check():
    return {"status": "ok", "ffmpeg": shutil.which("ffmpeg") is not None}


@app.get("/resolve")
def resolve_audio(url: str, format: str, request: Request):
    if not url or not url.strip():
        raise HTTPException(status_code=400, detail="Missing url parameter")

    fmt_key = format.lower().strip()
    if fmt_key not in FORMAT_MAP:
        raise HTTPException(status_code=400, detail=f"Unsupported format: {format}")

    ext, ffmpeg_codec_args = FORMAT_MAP[fmt_key]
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
    direct_vid = extract_video_id(raw_input)
    candidate_ids: List[str] = []

    if direct_vid:
        candidate_ids.append(direct_vid)
    else:
        candidates = find_ytm_candidates(search_query)
        if not candidates:
            return {
                "title": track_title,
                "thumbnail": cover_url,
                "format": fmt_key,
                "url": "",
                "fallback": True,
                "message": "Đã xác thực thông tin bài hát, chưa tìm thấy nguồn âm thanh tương thích.",
            }
        top = candidates[0]
        artist_names = ", ".join(a.get("name", "") for a in top.get("artists", []) if a.get("name"))
        clean_title = top.get("title") or search_query
        track_title = f"{artist_names} - {clean_title}" if artist_names else clean_title
        candidate_ids = [c["videoId"] for c in candidates[:3]]

    stream_url = None
    for vid in candidate_ids:
        stream_url = fetch_direct_audio_stream(vid)
        if stream_url:
            break

    if not stream_url:
        return {
            "title": track_title,
            "thumbnail": cover_url,
            "format": fmt_key,
            "url": "",
            "fallback": True,
            "message": "Các máy chủ trung gian đang bận hoặc giới hạn bài này, vui lòng thử lại sau ít phút.",
        }

    job_id = str(uuid.uuid4())
    out_dir = DOWNLOAD_DIR / job_id
    out_dir.mkdir(parents=True, exist_ok=True)

    safe_name = re.sub(r'[\\/*?:"<>|]', "_", track_title).strip() or "audio"
    out_file = out_dir / f"{safe_name}.{ext}"

    cmd = [
        FFMPEG_BIN,
        "-y",
        "-user_agent",
        "Mozilla/5.0",
        "-i",
        stream_url,
        "-vn",
        *ffmpeg_codec_args,
        "-metadata",
        f"title={track_title}",
        str(out_file),
    ]

    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
    if proc.returncode != 0 or not out_file.exists():
        shutil.rmtree(out_dir, ignore_errors=True)
        return {
            "title": track_title,
            "thumbnail": cover_url,
            "format": fmt_key,
            "url": "",
            "fallback": True,
            "message": "Không thể chuyển đổi định dạng cho luồng âm thanh này.",
            "detail": (proc.stderr or "").strip()[-200:],
        }

    base_url = str(request.base_url).rstrip("/")
    encoded_name = urllib.parse.quote(out_file.name)

    return {
        "title": track_title,
        "thumbnail": cover_url,
        "url": f"{base_url}/file/{job_id}/{encoded_name}",
        "format": fmt_key,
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
