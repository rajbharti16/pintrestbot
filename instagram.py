"""
instagram.py - Instagram reels / videos / photos / carousels downloader

Flow:
  1. yt-dlp (public reels/videos, no login)
  2. API fallback (photos, carousels, stories, jab yt-dlp fail ho)

ENV (fallback ke liye):
  API_URL   = https://api.riteshyt.in
  API_KEY   = your_key

Requirements:
  pip install yt-dlp aiohttp

Usage:
  from insta import download_instagram, is_instagram_url
  files = await download_instagram(url)
  # files = [{"path": "...", "type": "video" | "photo"}, ...]
"""

import os
import re
import uuid
import shutil
import asyncio
import logging
from typing import List, Dict, Optional

import aiohttp
import yt_dlp

log = logging.getLogger("insta")

API_URL = os.getenv("API_URL", "https://api.riteshyt.in").rstrip("/")
API_KEY = os.getenv("API_KEY", "riteshfreee0aac51ec0bc9720157ffc57")
DOWNLOAD_DIR = os.getenv("DOWNLOAD_DIR", "downloads")
MAX_FILE_MB = 50  # Telegram Bot API upload limit

IG_REGEX = re.compile(
    r"https?://(?:www\.)?instagram\.com/(?:p|reel|reels|tv|stories)/[^\s]+",
    re.IGNORECASE,
)

IG_RE = IG_REGEX  # bot.py compatibility


class IGError(Exception):
    """Download fail hone par (user ko dikhane layak message)."""


class IGSessionError(IGError):
    """Login/session chahiye (private post, kuch stories)."""


VIDEO_EXT = (".mp4", ".mov", ".webm", ".mkv")
PHOTO_EXT = (".jpg", ".jpeg", ".png", ".webp")


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def is_instagram_url(text: str) -> bool:
    return bool(IG_REGEX.search(text or ""))


def extract_instagram_url(text: str) -> Optional[str]:
    m = IG_REGEX.search(text or "")
    return m.group(0) if m else None


def _clean_url(url: str) -> str:
    # tracking params hata do (?igsh=...)
    return url.split("?")[0].rstrip("/") + "/"


def _file_type(path: str) -> str:
    return "video" if path.lower().endswith(VIDEO_EXT) else "photo"


def _new_job_dir() -> str:
    path = os.path.join(DOWNLOAD_DIR, uuid.uuid4().hex[:10])
    os.makedirs(path, exist_ok=True)
    return path


def cleanup(files: List[Dict]) -> None:
    """Upload ke baad call karo - job folder delete kar deta hai."""
    dirs = {os.path.dirname(f["path"]) for f in files}
    for d in dirs:
        shutil.rmtree(d, ignore_errors=True)


# --------------------------------------------------------------------------
# Method 1: yt-dlp
# --------------------------------------------------------------------------
def _ytdlp_sync(url: str, out_dir: str) -> List[Dict]:
    opts = {
        "outtmpl": os.path.join(out_dir, "%(id)s_%(autonumber)s.%(ext)s"),
        "format": "best[ext=mp4]/best",
        "quiet": True,
        "no_warnings": True,
        "noplaylist": False,  # carousel = playlist
        "socket_timeout": 30,
        "retries": 3,
        "max_filesize": MAX_FILE_MB * 1024 * 1024,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([url])

    files = []
    for name in sorted(os.listdir(out_dir)):
        full = os.path.join(out_dir, name)
        if name.lower().endswith(VIDEO_EXT + PHOTO_EXT):
            files.append({"path": full, "type": _file_type(full)})
    return files


async def _download_ytdlp(url: str, out_dir: str) -> List[Dict]:
    loop = asyncio.get_running_loop()
    try:
        return await loop.run_in_executor(None, _ytdlp_sync, url, out_dir)
    except Exception as e:
        log.warning("yt-dlp failed: %s", e)
        return []


# --------------------------------------------------------------------------
# Method 2: API fallback
# --------------------------------------------------------------------------
def _collect_media_urls(data, found: Optional[List[str]] = None) -> List[str]:
    """API response ko recursively scan karke media URLs nikalta hai,
    taaki response ka exact format kuch bhi ho, kaam kare."""
    if found is None:
        found = []
    if isinstance(data, dict):
        for v in data.values():
            _collect_media_urls(v, found)
    elif isinstance(data, list):
        for v in data:
            _collect_media_urls(v, found)
    elif isinstance(data, str) and data.startswith("http"):
        base = data.split("?")[0].lower()
        looks_media = base.endswith(VIDEO_EXT + PHOTO_EXT) or any(
            h in data for h in ("cdninstagram", "fbcdn", "scontent")
        )
        if looks_media and data not in found:
            found.append(data)
    return found


async def _fetch_file(session: aiohttp.ClientSession, url: str, out_dir: str, idx: int) -> Optional[Dict]:
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=120)) as r:
            if r.status != 200:
                return None
            ctype = r.headers.get("Content-Type", "").lower()
            base = url.split("?")[0].lower()

            if "video" in ctype or base.endswith(VIDEO_EXT):
                ext = ".mp4"
            elif "png" in ctype or base.endswith(".png"):
                ext = ".png"
            elif "webp" in ctype or base.endswith(".webp"):
                ext = ".webp"
            else:
                ext = ".jpg"

            path = os.path.join(out_dir, f"media_{idx}{ext}")
            size = 0
            with open(path, "wb") as f:
                async for chunk in r.content.iter_chunked(256 * 1024):
                    size += len(chunk)
                    if size > MAX_FILE_MB * 1024 * 1024:
                        f.close()
                        os.remove(path)
                        return None
                    f.write(chunk)
            return {"path": path, "type": _file_type(path)}
    except Exception as e:
        log.warning("file fetch failed: %s", e)
        return None


async def _download_api(url: str, out_dir: str) -> List[Dict]:
    if not API_KEY:
        log.warning("API_KEY set nahi hai, API fallback skip")
        return []

    # NOTE: endpoint/param names apni API docs ke hisaab se adjust kar lena
    endpoint = f"{API_URL}/instagram"
    params = {"url": url, "api_key": API_KEY}
    headers = {"x-api-key": API_KEY}

    try:
        async with aiohttp.ClientSession(headers=headers) as session:
            async with session.get(
                endpoint, params=params, timeout=aiohttp.ClientTimeout(total=60)
            ) as r:
                if r.status != 200:
                    log.warning("API status %s", r.status)
                    return []
                data = await r.json(content_type=None)

            urls = _collect_media_urls(data)
            if not urls:
                log.warning("API response me media URL nahi mila")
                return []

            tasks = [_fetch_file(session, u, out_dir, i) for i, u in enumerate(urls)]
            results = await asyncio.gather(*tasks)
            return [x for x in results if x]
    except Exception as e:
        log.warning("API fallback failed: %s", e)
        return []


# --------------------------------------------------------------------------
# Public function
# --------------------------------------------------------------------------
async def download_instagram(url: str) -> List[Dict]:
    """
    Instagram reel / post / carousel / story download karo.
    Returns: [{"path": str, "type": "video"|"photo"}, ...]
    Empty list = fail. Upload ke baad cleanup(files) call karna.
    """
    url = _clean_url(extract_instagram_url(url) or url)
    out_dir = _new_job_dir()

    # Stories direct API se (yt-dlp ko login chahiye hota hai)
    if "/stories/" not in url:
        files = await _download_ytdlp(url, out_dir)
        if files:
            return files

    files = await _download_api(url, out_dir)
    if not files:
        shutil.rmtree(out_dir, ignore_errors=True)
    return files


# --------------------------------------------------------------------------
# bot.py compatibility: from instagram import IG_RE, IGError, IGSessionError, fetch_instagram
# --------------------------------------------------------------------------
async def fetch_instagram(url: str, folder: Optional[str] = None) -> List[Dict]:
    """
    Returns: [{"path", "type": "video"|"photo", "kind": same, "caption": ""}, ...]
    Fail hone par IGError raise karta hai (private/login wale case me IGSessionError).
    """
    files = await download_instagram(url)
    if not files:
        if "/stories/" in url:
            raise IGSessionError("Story download nahi hui (login chahiye ya expire ho gayi).")
        raise IGError("Download nahi ho paya. Post private ho sakta hai ya link galat hai.")

    if folder:
        os.makedirs(folder, exist_ok=True)
        moved = []
        for f in files:
            dst = os.path.join(folder, os.path.basename(f["path"]))
            shutil.move(f["path"], dst)
            f["path"] = dst
            moved.append(f)
        files = moved

    for f in files:
        f["kind"] = f["type"]
        f.setdefault("caption", "")
    return files


# --------------------------------------------------------------------------
# Quick test:  python insta.py <instagram_url>
# --------------------------------------------------------------------------
if __name__ == "__main__":
    import sys

    logging.basicConfig(level=logging.INFO)
    if len(sys.argv) < 2:
        print("Usage: python insta.py <instagram_url>")
        sys.exit(1)

    result = asyncio.run(download_instagram(sys.argv[1]))
    for f in result:
        print(f["type"], "->", f["path"])
    if not result:
        print("Download fail ho gaya")
