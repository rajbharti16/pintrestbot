"""YouTube downloader: video (360p/720p) aur MP3 - sirf api.riteshyt.in se.
Koi bhi YouTube link chalega: watch, youtu.be, shorts, live, embed, music.youtube.com, m.youtube.com

Download order (har quality ke liye):
  1) {API_URL}/download?query=<id>&dl_type=..&quality=..   (prefetch + retry on 524/5xx)
  2) {API_URL}/downloads/{key}/youtube.com/{id}.mp4|mp3    (direct alias)
  3) {API_URL}/api/musicbot/play/{id}                      (sirf MP3)
  4) {API_URL}/api/platform/extract?url=..                 (last fallback, key optional)
  5) 720p fail ho to automatically 360p

Config Vars (optional): API_KEY, API_URL, YT_MAX_MIN, YT_BIG_MAX_MB, YT_WAIT_SEC

Progress: await download(vid, fmt, folder, progress=make_progress(edit_fn))
  edit_fn = async function jo status message ka text edit kare.

Standalone test (bot ke bina):
  python youtube.py <youtube_url> [v360|v720|mp3]
"""
import asyncio
import html
import json
import logging
import math
import os
import re
import shutil
import time
from dataclasses import dataclass
from urllib.parse import parse_qs, urlencode, urljoin, urlparse, urlunparse

import httpx

try:
    from config import API_HASH, API_ID, MAX_FILE_MB, eid, em
    from tg import btn
except ImportError:  # standalone test ke liye stubs
    API_HASH, API_ID, MAX_FILE_MB = "", "", 50

    def eid(name):
        return None

    def em(name, fallback=""):
        return fallback

    def btn(text, cb=None, **kw):
        return {"text": text, "callback_data": cb}

log = logging.getLogger("pinbot")

# ---------------------------------------------------------------- config
API_URL = os.getenv("API_URL", "https://api.riteshyt.in").rstrip("/")
API_KEY = os.getenv("API_KEY", "riteshfreee0aac51ec0bc9720157ffc57").strip()

MAX_MIN = int(os.getenv("YT_MAX_MIN", "60"))
WAIT_SEC = int(os.getenv("YT_WAIT_SEC", "420"))  # server file banane ke liye max wait
BIG_MAX_MB = int(os.getenv("YT_BIG_MAX_MB", "1000" if (API_ID and API_HASH) else "300"))

FORMATS = {"v360": 360, "v720": 720, "mp3": 0}
LABEL = {"v360": "360p video", "v720": "720p video", "mp3": "MP3"}
TRANSIENT = {408, 425, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524}

# koi bhi YouTube link
YT_RE = re.compile(
    r"https?://(?:www\.|m\.|music\.)?"
    r"(?:youtube\.com/(?:watch\?[^\s]*?v=|shorts/|live/|embed/|v/)|youtu\.be/)"
    r"[\w-]{11}[^\s]*",
    re.I,
)
ID_RE = re.compile(r"(?:v=|youtu\.be/|shorts/|live/|embed/|/v/)([\w-]{11})")


class YTError(Exception):
    pass


@dataclass
class YTInfo:
    id: str
    title: str
    uploader: str
    duration: int
    thumbnail: str


@dataclass
class YTFile:
    path: str
    kind: str  # video | audio
    title: str
    uploader: str
    duration: int
    width: int
    height: int


def video_id(url: str):
    m = ID_RE.search(url or "")
    return m.group(1) if m else None


# ---------------------------------------------------------------- progress
def fmt_progress(stage: str, done: int, total: int, started: float) -> str:
    el = max(time.monotonic() - started, 0.1)
    mb = 1024 * 1024
    if total:
        pct = min(done * 100 / total, 100)
        filled = int(pct // 10)
        bar = "█" * filled + "░" * (10 - filled)
        speed = done / el
        eta = int((total - done) / speed) if speed else 0
        return (
            f"{stage}\n{bar} {pct:.0f}%\n"
            f"{done / mb:.1f} / {total / mb:.1f} MB\n"
            f"Speed: {speed / mb:.2f} MB/s  •  baki: {eta}s"
        )
    if done:
        return f"{stage}\n{done / mb:.1f} MB download hui  •  {int(el)}s"
    return f"{stage}\n⏳ {int(el)}s ho gaye, thoda wait karo..."


def make_progress(edit, interval: float = 3.0):
    """edit = async fn(text). Throttled progress callback banata hai."""
    st = {"stage": None, "start": 0.0, "last": 0.0}

    async def cb(stage: str, done: int = 0, total: int = 0):
        now = time.monotonic()
        if stage != st["stage"]:
            st.update(stage=stage, start=now, last=0.0)
        finished = bool(total) and done >= total
        if now - st["last"] < interval and not finished:
            return
        st["last"] = now
        try:
            await edit(fmt_progress(stage, done, total, st["start"]))
        except Exception as e:  # edit fail hone se download nahi rukna chahiye
            log.info("progress edit failed: %r", e)

    return cb


async def _prog(progress, stage, done=0, total=0):
    if progress:
        try:
            await progress(stage, done, total)
        except Exception:
            pass


async def _ticker(progress, stage):
    try:
        while True:
            await _prog(progress, stage)
            await asyncio.sleep(3)
    except asyncio.CancelledError:
        pass


# ---------------------------------------------------------------- UI
def _fmt_duration(sec: int) -> str:
    h, rem = divmod(int(sec), 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def menu_text(info: YTInfo) -> str:
    bits = []
    if info.uploader:
        bits.append(html.escape(info.uploader[:60]))
    if info.duration:
        bits.append(_fmt_duration(info.duration))
    meta = f"{em('link', '🔗')} {'  •  '.join(bits)}\n" if bits else ""
    return (
        f"{em('pin', '📌')} <b>{html.escape(info.title[:200])}</b>\n"
        f"{meta}\n"
        f"Quality choose karo:"
    )


def menu_kb(vid: str) -> dict:
    return {
        "inline_keyboard": [
            [
                btn("360p", cb=f"yt:v360:{vid}", style="primary", emoji_id=eid("fire")),
                btn("720p HD", cb=f"yt:v720:{vid}", style="primary", emoji_id=eid("fire")),
            ],
            [btn("MP3 Audio", cb=f"yt:mp3:{vid}", style="success", emoji_id=eid("ok"))],
            [btn("Cancel", cb=f"yt:x:{vid}", style="danger", emoji_id=eid("delete"))],
        ]
    }


# ---------------------------------------------------------------- helpers
def _api_params(**extra) -> dict:
    params = dict(extra)
    if API_KEY:
        params["api_key"] = API_KEY
    return params


def _abs_api_url(url: str) -> str:
    """Relative stream link ko poora karo aur API key jodo (sirf API host ke liye)."""
    if url.startswith("/"):
        url = urljoin(API_URL + "/", url.lstrip("/"))
    parsed = urlparse(url)
    if parsed.netloc == urlparse(API_URL).netloc and API_KEY:
        query = parse_qs(parsed.query, keep_blank_values=True)
        if not query.get("api_key"):
            query["api_key"] = [API_KEY]
            url = urlunparse(parsed._replace(query=urlencode(query, doseq=True)))
    return url


def _thumb(vid: str) -> str:
    return f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"


def _num(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _short(text: str, n: int = 200) -> str:
    low = text.lower()
    if "<html" in low or "<!doctype" in low:
        return "[HTML error page]"
    return text[:n]


def _rm(path: str):
    try:
        os.remove(path)
    except OSError:
        pass


def _ffmpeg_exe() -> str:
    try:
        from pinterest import _ffmpeg_exe as f  # tumhara existing helper
        return f()
    except Exception:
        pass
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        raise YTError("ffmpeg nahi mila.")


# per-download state: key invalid hui to end me clear message dene ke liye
_state = {"key_bad": False}


def _looks_key_error(status: int, text: str) -> bool:
    if status in (401, 403):
        return True
    t = text.lower()
    return "api key" in t or "api_key" in t or "expired" in t or "unauthorized" in t


# ---------------------------------------------------------------- info
async def _api_info(vid: str):
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as c:
            r = await c.get(
                f"{API_URL}/details",
                params=_api_params(link=f"https://www.youtube.com/watch?v={vid}"),
            )
        if r.status_code == 200:
            d = r.json()
            if isinstance(d, dict) and d.get("title"):
                return YTInfo(
                    id=d.get("vidid") or vid,
                    title=d.get("title") or "YouTube video",
                    uploader="",
                    duration=int(_num(d.get("duration_sec"))),
                    thumbnail=d.get("thumbnail") or _thumb(vid),
                )
        log.warning("API /details -> HTTP %s %s", r.status_code, _short(r.text))
    except Exception as e:
        log.warning("API /details failed: %r", e)
    return None


async def _oembed_info(vid: str):
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.get(
                "https://www.youtube.com/oembed",
                params={"url": f"https://www.youtube.com/watch?v={vid}", "format": "json"},
            )
        if r.status_code == 200:
            d = r.json()
            return YTInfo(
                id=vid,
                title=d.get("title") or "YouTube video",
                uploader=d.get("author_name") or "",
                duration=0,
                thumbnail=d.get("thumbnail_url") or _thumb(vid),
            )
    except Exception as e:
        log.info("oEmbed failed: %r", e)
    return None


async def get_info(url: str) -> YTInfo:
    vid = video_id(url)
    if not vid:
        raise YTError("Valid YouTube link nahi mila.")

    api, oem = await asyncio.gather(_api_info(vid), _oembed_info(vid))
    info = api or oem
    if not info:
        return YTInfo(id=vid, title="YouTube video", uploader="", duration=0, thumbnail=_thumb(vid))
    if api and oem:
        info.uploader = oem.uploader  # channel name oEmbed se milta hai
    if info.duration and info.duration > MAX_MIN * 60:
        raise YTError(f"Video {MAX_MIN} minute se lamba hai.")
    return info


# ---------------------------------------------------------------- ffmpeg
async def _probe_media(path: str):
    """(duration_sec, width, height) - Telegram me video sahi dikhe."""
    try:
        proc = await asyncio.create_subprocess_exec(
            _ffmpeg_exe(), "-hide_banner", "-i", path,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        _, err = await proc.communicate()
    except Exception:
        return 0, 0, 0
    text = err.decode(errors="ignore")
    dur = 0
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", text)
    if m:
        dur = int(int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)))
    w = h = 0
    m = re.search(r"Video:.*?,\s*(\d{2,5})x(\d{2,5})", text)
    if m:
        w, h = int(m.group(1)), int(m.group(2))
    return dur, w, h


async def split_file(path: str, folder: str, duration: int):
    """Badi file ko Telegram limit ke andar parts me todo (re-encode nahi hota)."""
    limit = MAX_FILE_MB * 1024 * 1024
    size = os.path.getsize(path)
    if not duration:
        duration, _, _ = await _probe_media(path)
    if not duration:
        raise YTError("File badi hai aur parts me nahi tod paya. Chhota video ya MP3 try karo.")

    ext = os.path.splitext(path)[1] or ".mp4"
    exe = _ffmpeg_exe()
    n = max(2, math.ceil(size / (limit * 0.9)))
    for _ in range(3):
        for name in os.listdir(folder):
            if name.startswith("part_"):
                _rm(os.path.join(folder, name))
        seg = max(1, math.ceil(duration / n))
        proc = await asyncio.create_subprocess_exec(
            exe, "-y", "-loglevel", "error", "-i", path, "-c", "copy",
            "-f", "segment", "-segment_time", str(seg), "-reset_timestamps", "1",
            os.path.join(folder, f"part_%03d{ext}"),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        _, err = await proc.communicate()
        parts = sorted(
            os.path.join(folder, x) for x in os.listdir(folder) if x.startswith("part_")
        )
        if proc.returncode == 0 and parts and all(os.path.getsize(p) <= limit for p in parts):
            return parts
        log.warning("split retry (n=%d): rc=%s %s", n, proc.returncode,
                    err.decode(errors="ignore")[:200])
        n *= 2
    raise YTError("File parts me nahi tut payi. Chhota video ya MP3 try karo.")


# ---------------------------------------------------------------- download core
def _find_link(obj):
    """JSON response me se pehla download link nikalo."""
    if isinstance(obj, str):
        return obj if obj.startswith(("http://", "https://", "/")) else None
    if isinstance(obj, dict):
        for k in ("download_url", "downloadUrl", "stream_url", "link", "url", "file", "stream"):
            if k in obj:
                found = _find_link(obj[k])
                if found:
                    return found
        for v in obj.values():
            found = _find_link(v)
            if found:
                return found
    if isinstance(obj, list):
        for v in obj:
            found = _find_link(v)
            if found:
                return found
    return None


async def _stream_to_file(c, url, path, params=None, progress=None, stage="", wait_stage=""):
    """Returns (size, status, ctype, body). size > 0 matlab file mil gayi."""
    limit = BIG_MAX_MB * 1024 * 1024
    size = 0
    tick = None
    if progress and wait_stage:
        tick = asyncio.create_task(_ticker(progress, wait_stage))
    try:
        async with c.stream("GET", url, params=params) as r:
            if tick:
                tick.cancel()
                tick = None
            ctype = r.headers.get("content-type", "").lower()
            if r.status_code != 200 or "json" in ctype or ctype.startswith("text/"):
                return 0, r.status_code, ctype, (await r.aread())[:2000]
            total = int(_num(r.headers.get("content-length")))
            if total and total > limit:
                raise YTError(f"Video {BIG_MAX_MB}MB se badi hai. MP3 ya chhota video try karo.")
            await _prog(progress, stage, 0, total)
            with open(path, "wb") as f:
                async for chunk in r.aiter_bytes(262144):
                    size += len(chunk)
                    if size > limit:
                        raise YTError(f"Video {BIG_MAX_MB}MB se badi hai. MP3 ya chhota video try karo.")
                    f.write(chunk)
                    await _prog(progress, stage, size, total)
    finally:
        if tick:
            tick.cancel()
    return size, 200, ctype, b""


async def _finish(path: str, vid: str, fmt: str) -> YTFile:
    (dur, w, h), meta = await asyncio.gather(_probe_media(path), _api_info(vid))
    if not meta:
        meta = await _oembed_info(vid)
    return YTFile(
        path=path,
        kind="audio" if fmt == "mp3" else "video",
        title=meta.title if meta else "YouTube",
        uploader=meta.uploader if meta else "",
        duration=dur or (meta.duration if meta else 0),
        width=w,
        height=h,
    )


async def _fetch_direct(url, params, vid, fmt, folder, progress, attempts, ext, tag, max_wait=0):
    """Ek URL se file kheencho. 524/5xx/timeout pe retry (max_wait sec tak).
    Server file background me banata rehta hai, isliye agla attempt aksar
    cache se turant file de deta hai. None = kaam nahi bana."""
    path = os.path.join(folder, f"{vid}.{ext}")
    stage = f"⬇️ Downloading {LABEL[fmt]}"
    wait_stage = f"🛠 Server {LABEL[fmt]} bana raha hai, wait karo"
    t0 = time.monotonic()
    errors = 0
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(600.0, connect=20.0), follow_redirects=True
    ) as c:
        for attempt in range(1, attempts + 1):
            if attempt > 1 and max_wait and time.monotonic() - t0 > max_wait:
                break
            try:
                size, status, ctype, body = await _stream_to_file(
                    c, url, path, params, progress, stage=stage, wait_stage=wait_stage
                )
                if not size:
                    text = body.decode("utf-8", "replace")
                    log.warning("API %s attempt %d -> HTTP %s %s",
                                tag, attempt, status, _short(text, 300))
                    if _looks_key_error(status, text):
                        _state["key_bad"] = True
                        return None
                    if status in TRANSIENT:
                        await asyncio.sleep(4)
                        continue
                    link = None
                    try:
                        link = _find_link(json.loads(text))
                    except Exception:
                        pass
                    if not link:
                        return None
                    link = _abs_api_url(link)
                    log.info("API JSON link mila: %s", link[:120])
                    size, status, ctype, body = await _stream_to_file(
                        c, link, path, None, progress, stage=stage
                    )
                if size >= 10_000:
                    return await _finish(path, vid, fmt)
                if size:
                    log.warning("API %s sirf %d bytes mile", tag, size)
                _rm(path)
            except YTError:
                _rm(path)
                raise
            except httpx.ConnectError as e:
                log.warning("API %s connect fail: %r", tag, e)
                _rm(path)
                return None
            except Exception as e:
                errors += 1
                log.warning("API %s attempt %d failed: %r", tag, attempt, e)
                _rm(path)
                if errors >= 4:
                    return None
            await asyncio.sleep(3)
    return None


# ---------------------------------------------------------------- methods
def _dl_params(vid: str, fmt: str, **extra) -> dict:
    is_audio = fmt == "mp3"
    p = _api_params(query=vid, dl_type="audio" if is_audio else "video", **extra)
    if not is_audio:
        p["quality"] = FORMATS[fmt]
    return p


async def _prefetch(vid, fmt):
    """Server ko batao file background me banana shuru kare."""
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=True) as c:
            await c.get(f"{API_URL}/download", params=_dl_params(vid, fmt, prefetch="true"))
    except Exception:
        pass  # timeout normal hai


async def _m_download(vid, fmt, folder, progress):
    await _prog(progress, f"🚀 {LABEL[fmt]} ki request bhej raha hoon...")
    await _prefetch(vid, fmt)
    return await _fetch_direct(
        f"{API_URL}/download", _dl_params(vid, fmt), vid, fmt, folder, progress,
        99, "mp3" if fmt == "mp3" else "mp4", "download", WAIT_SEC,
    )


async def _m_alias(vid, fmt, folder, progress):
    if not API_KEY:
        return None
    ext = "mp3" if fmt == "mp3" else "mp4"
    params = None if fmt == "mp3" else {"quality": FORMATS[fmt]}
    return await _fetch_direct(
        f"{API_URL}/downloads/{API_KEY}/youtube.com/{vid}.{ext}",
        params, vid, fmt, folder, progress, 1, ext, "alias",
    )


async def _m_musicbot(vid, fmt, folder, progress):
    if fmt != "mp3":
        return None
    return await _fetch_direct(
        f"{API_URL}/api/musicbot/play/{vid}", _api_params(),
        vid, fmt, folder, progress, 1, "mp3", "musicbot",
    )


def _height(f: dict) -> int:
    h = int(_num(f.get("height")))
    if h:
        return h
    for key in ("quality", "format_id", "label", "resolution"):
        m = re.search(r"(\d{3,4})\s*p", str(f.get(key) or ""), re.I)
        if m:
            return int(m.group(1))
    return 0


def _pick_format(data: dict, fmt: str):
    """extract response ke `formats` me se sahi quality ka URL chuno."""
    is_audio = fmt == "mp3"
    limit_h = FORMATS[fmt]
    best, best_score = None, None
    for f in data.get("formats") or []:
        if not isinstance(f, dict) or not f.get("url"):
            continue
        typ = str(f.get("type") or f.get("mime_type") or f.get("mimeType") or "").lower()
        vcodec = str(f.get("vcodec") or "").lower()
        acodec = str(f.get("acodec") or "").lower()
        h = _height(f)
        has_video = h > 0 or typ.startswith("video") or vcodec not in ("", "none")
        audio_only = (typ.startswith("audio") or vcodec == "none") and not has_video
        if is_audio:
            if not audio_only:
                continue
            score = (_num(f.get("abr") or f.get("bitrate") or f.get("tbr")),)
        else:
            if not has_video or (h and h > limit_h):
                continue
            video_only = acodec == "none" or f.get("has_audio") is False
            score = (0 if video_only else 1, h, _num(f.get("tbr") or f.get("bitrate")))
        if best_score is None or score > best_score:
            best, best_score = f["url"], score
    return best


async def _m_extract(vid, fmt, folder, progress):
    link = f"https://www.youtube.com/watch?v={vid}"
    await _prog(progress, "🔎 Link nikal raha hoon...")
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(600.0, connect=20.0), follow_redirects=True
    ) as c:
        data = None
        try:
            r = await c.get(f"{API_URL}/api/platform/extract", params=_api_params(url=link))
            if r.status_code == 200:
                d = r.json()
                if isinstance(d, dict) and d.get("success", True):
                    data = d
            else:
                log.warning("API extract -> HTTP %s %s", r.status_code, _short(r.text))
                if _looks_key_error(r.status_code, r.text):
                    _state["key_bad"] = True
        except Exception as e:
            log.warning("API extract failed: %r", e)
        if not data:
            return None

        stream = _pick_format(data, fmt) or _find_link(data)
        if not stream:
            log.warning("API extract: koi stream URL nahi mila")
            return None
        stream = _abs_api_url(stream)

        path = os.path.join(folder, f"{vid}.{'m4a' if fmt == 'mp3' else 'mp4'}")
        try:
            size, status, ctype, _ = await _stream_to_file(
                c, stream, path, None, progress,
                stage=f"⬇️ Downloading {LABEL[fmt]}",
                wait_stage=f"🔎 {LABEL[fmt]} stream connect ho rahi hai",
            )
        except YTError:
            _rm(path)
            raise
        except Exception as e:
            log.warning("API extract stream failed: %r", e)
            _rm(path)
            return None
        if size >= 10_000:
            return await _finish(path, vid, fmt)
        log.warning("API extract stream -> HTTP %s %s, %d bytes", status, ctype, size)
        _rm(path)
    return None


# ---------------------------------------------------------------- public
async def download(vid: str, fmt: str, folder: str, progress=None) -> YTFile:
    if fmt not in FORMATS:
        raise YTError("Ye quality available nahi hai.")
    os.makedirs(folder, exist_ok=True)
    _state["key_bad"] = False

    tries = [fmt] + (["v360"] if fmt == "v720" else [])
    for q in tries:
        for method in (_m_download, _m_alias, _m_musicbot, _m_extract):
            f = await method(vid, q, folder, progress)
            if f:
                return f
        if q != tries[-1]:
            log.warning("%s fail hua, ab %s try kar rahe hain", q, tries[-1])
            await _prog(progress, "⚠️ 720p nahi hua, 360p try kar raha hoon...")

    if _state["key_bad"]:
        raise YTError("API key invalid ya expire ho gayi hai. Dashboard se nayi key lekar API_KEY update karo.")
    raise YTError("Download abhi nahi ho paya. Thodi der baad try karo.")


# ---------------------------------------------------------------- standalone test
if __name__ == "__main__":
    import sys

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if len(sys.argv) < 2:
        print("Usage: python youtube.py <youtube_url> [v360|v720|mp3]")
        sys.exit(1)

    async def _test():
        url, q = sys.argv[1], (sys.argv[2] if len(sys.argv) > 2 else "v360")
        info = await get_info(url)
        print("INFO:", info)

        async def show(text):
            print(text.replace("\n", " | "))

        out = os.path.join("downloads", info.id)
        res = await download(info.id, q, out, progress=make_progress(show, 2.0))
        print("DONE:", res)

    asyncio.run(_test())
