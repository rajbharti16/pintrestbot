"""instagram.py - Instagram reels / photos / carousels downloader (sirf yt-dlp, bina login).

bot.py ke saath match:
    from instagram import IG_RE, IGError, fetch_instagram
    res = await fetch_instagram(link, folder, all_slides=False)
    res.items[i].kind / .path ,  res.title ,  res.url ,  res.total

Sirf PUBLIC posts/reels/carousel ke liye. Koi session, cookie ya API use nahi hoti.
Private posts aur stories support nahi hain (wo login maangti hain).

requirements.txt: httpx, yt-dlp
"""
import asyncio
import logging
import os
from dataclasses import dataclass, field
from typing import List
from urllib.parse import urlparse, urlunparse

import httpx
import yt_dlp

try:
    from config import MAX_FILE_MB
except Exception:  # standalone test
    MAX_FILE_MB = 50

import re

log = logging.getLogger("pinbot")

MAX_ITEMS = 10  # carousel me max itni files bhejo

IG_RE = re.compile(
    r"https?://(?:www\.)?instagram\.com/"
    r"(?:(?:[\w.]+/)?(?:p|reel|reels|tv)/[\w-]+"
    r"|stories/[\w.]+/\d+"
    r"|share/(?:p|reel|r)/[\w-]+)"
    r"[^\s]*",
    re.I,
)

VIDEO_EXT = (".mp4", ".mov", ".webm", ".mkv")
PHOTO_EXT = (".jpg", ".jpeg", ".png", ".webp")

UA_WEB = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


class IGError(Exception):
    """User ko dikhane layak error message."""


@dataclass
class IGItem:
    kind: str  # "video" | "photo"
    path: str


@dataclass
class IGResult:
    items: List[IGItem] = field(default_factory=list)
    title: str = ""
    url: str = ""
    total: int = 0


# ---------------------------------------------------------------- url helpers
async def _normalize(url: str) -> str:
    url = url.strip()
    if "/share/" in url:  # share link -> asli link
        try:
            async with httpx.AsyncClient(timeout=20, follow_redirects=True,
                                         headers={"User-Agent": UA_WEB}) as c:
                r = await c.get(url)
            url = str(r.url)
        except Exception as e:
            log.warning("share link resolve failed: %r", e)
    p = urlparse(url)
    return urlunparse((p.scheme or "https", p.netloc, p.path, "", "", ""))


def _parse(url: str):
    """-> ("post", shortcode, "p|reel|tv") | ("story", "", "") | ("other", "", "")"""
    parts = [x for x in urlparse(url).path.split("/") if x]
    if "stories" in parts:
        return "story", "", ""
    for tag in ("p", "reel", "reels", "tv"):
        if tag in parts:
            i = parts.index(tag)
            if len(parts) > i + 1:
                return "post", parts[i + 1], "reel" if tag in ("reel", "reels") else tag
    return "other", "", ""


def _clear(folder: str) -> None:
    for name in os.listdir(folder):
        p = os.path.join(folder, name)
        if os.path.isfile(p):
            try:
                os.remove(p)
            except OSError:
                pass


# ---------------------------------------------------------------- yt-dlp
def _ytdlp_sync(url: str, folder: str) -> str:
    opts = {
        "outtmpl": os.path.join(folder, "yd_%(autonumber)02d.%(ext)s"),
        "format": "best[ext=mp4]/best",
        "quiet": True,
        "no_warnings": True,
        "noplaylist": False,
        "playlistend": MAX_ITEMS,
        "socket_timeout": 30,
        "retries": 3,
        "http_headers": {"User-Agent": UA_WEB},
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
    title = ""
    if isinstance(info, dict):
        title = (info.get("description") or info.get("title") or "").strip().split("\n")[0]
    return title


async def _from_ytdlp(url: str, folder: str, canonical: str) -> IGResult:
    loop = asyncio.get_running_loop()
    try:
        title = await loop.run_in_executor(None, _ytdlp_sync, url, folder)
    except Exception as e:
        msg = str(e)
        log.warning("yt-dlp failed: %s", msg[:300])
        low = msg.lower()
        if "login" in low or "private" in low or "rate-limit" in low or "cookies" in low:
            raise IGError("Ye post private hai ya Instagram ne login maanga hai. Sirf public posts download hoti hain.")
        raise IGError("Download nahi ho paya. Post delete ho gayi ho ya private ho sakti hai.")

    items = []
    for name in sorted(os.listdir(folder)):
        full = os.path.join(folder, name)
        low = name.lower()
        if low.endswith(VIDEO_EXT):
            if os.path.getsize(full) > MAX_FILE_MB * 1024 * 1024:
                raise IGError(f"Video {MAX_FILE_MB}MB se badi hai, Telegram bot bhej nahi sakta.")
            items.append(IGItem("video", full))
        elif low.endswith(PHOTO_EXT):
            items.append(IGItem("photo", full))
    if not items:
        raise IGError("Download nahi ho paya. Post me koi media nahi mili.")
    return IGResult(items=items[:MAX_ITEMS], title=title, url=canonical, total=len(items))


# ---------------------------------------------------------------- public
async def fetch_instagram(url: str, folder: str, all_slides: bool = False) -> IGResult:
    """Carousel me saari slides (max 10) aati hain. all_slides sirf compatibility ke liye."""
    os.makedirs(folder, exist_ok=True)
    url = await _normalize(url)
    kind, key, path_kind = _parse(url)

    if kind == "story":
        raise IGError("Stories download nahi hoti (login chahiye). Sirf public reels / posts bhejo.")

    canonical = f"https://www.instagram.com/{path_kind}/{key}/" if kind == "post" else url
    try:
        return await _from_ytdlp(url, folder, canonical)
    except IGError:
        _clear(folder)
        raise


# ---------------------------------------------------------------- standalone test
if __name__ == "__main__":
    import sys
    import tempfile

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if len(sys.argv) < 2:
        print("Usage: python instagram.py <instagram_url>")
        sys.exit(1)

    async def _t():
        tmp = tempfile.mkdtemp(prefix="igtest_")
        try:
            res = await fetch_instagram(sys.argv[1], tmp)
            print("title:", res.title, "| total:", res.total)
            for it in res.items:
                print(it.kind, it.path, os.path.getsize(it.path), "bytes")
        except IGError as e:
            print("IGError:", e)

    asyncio.run(_t())
