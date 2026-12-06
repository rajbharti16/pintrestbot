"""instagram.py - Instagram reels / photos / carousels / stories downloader.

bot.py ke saath exact match:
    from instagram import IG_RE, IGError, IGSessionError, fetch_instagram
    ig.set_dead_hook(fn)          # session dead hone pe owner ko DM
    await ig.watchdog_once()      # har ghante session check
    res = await fetch_instagram(link, folder, all_slides=False)
    res.items[i].kind / .path ,  res.title ,  res.url ,  res.total

Download order (Posts / Reels / Photos):
  1) yt-dlp (BINA session)                  -> public reels / videos
  2) Public embed page (BINA session)       -> public photos / full carousel
  3) api.riteshyt.in /api/platform/extract  -> API fallback (BINA session, full carousel)
  4) OpenGraph tags (BINA session)          -> single photo/video fallback
  5) Instagram API + session                -> sirf last fallback (private posts / stories)

Config Vars (Heroku -> Settings -> Config Vars):
  IG_SESSIONID   = browser cookie 'sessionid' ki value   (sirf private posts / stories ke liye)
  IG_COOKIES     = (optional) poori cookie file: Netscape text / JSON / "a=b; c=d"
  API_URL, API_KEY  (optional, fallback ke liye)

requirements.txt: httpx, yt-dlp
"""
import asyncio
import html as _html
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import List, Optional, Tuple
from urllib.parse import parse_qs, urlencode, urljoin, urlparse, urlunparse

import httpx
import yt_dlp

try:
    from config import MAX_FILE_MB
except Exception:  # standalone test
    MAX_FILE_MB = 50

log = logging.getLogger("pinbot")

# ---------------------------------------------------------------- config
API_URL = os.getenv("API_URL", "https://api.riteshyt.in").rstrip("/")
API_KEY = os.getenv("API_KEY", "riteshfreee0aac51ec0bc9720157ffc57").strip()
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

UA_APP = (
    "Instagram 275.0.0.27.98 Android (33/13; 420dpi; 1080x2400; samsung; "
    "SM-G991B; o1s; exynos2100; en_US; 458229237)"
)
UA_WEB = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
IG_HEADERS = {"User-Agent": UA_APP, "X-IG-App-ID": "567067343352427", "Accept-Language": "en-US"}


class IGError(Exception):
    """User ko dikhane layak error message."""


class IGSessionError(IGError):
    """Instagram session expire / logout / challenge."""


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


# ---------------------------------------------------------------- session / cookies
def _parse_cookies(raw: str) -> dict:
    raw = (raw or "").strip()
    out: dict = {}
    if not raw:
        return out
    if raw[0] in "[{":  # JSON (browser extension export)
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                data = data.get("cookies") or [data]
            for c in data:
                if isinstance(c, dict) and c.get("name"):
                    out[c["name"]] = str(c.get("value", ""))
            if out:
                return out
        except Exception:
            pass
    if "\t" in raw:  # Netscape cookies.txt
        for line in raw.splitlines():
            line = line.strip()
            if line.startswith("#HttpOnly_"):
                line = line[len("#HttpOnly_"):]
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) >= 7:
                out[parts[5]] = parts[6]
        if out:
            return out
    for chunk in raw.replace("\n", ";").split(";"):  # "a=b; c=d"
        if "=" in chunk:
            k, v = chunk.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def _load_cookies() -> dict:
    c = _parse_cookies(os.getenv("IG_COOKIES", ""))
    for env, name in (("IG_SESSIONID", "sessionid"), ("IG_CSRFTOKEN", "csrftoken"),
                      ("IG_DS_USER_ID", "ds_user_id")):
        v = (os.getenv(env) or "").strip()
        if v:
            c[name] = v
    sid = c.get("sessionid", "")
    if ":" in sid:  # decoded paste -> encode
        c["sessionid"] = sid.replace(":", "%3A")
    return c


COOKIES = _load_cookies()
HAS_SESSION = bool(COOKIES.get("sessionid"))
log.warning("Instagram session: %s", "SET" if HAS_SESSION else "NOT SET (stories/private posts ke liye IG_SESSIONID chahiye)")


def _write_cookiefile(folder: str) -> Optional[str]:
    if not HAS_SESSION:
        return None
    path = os.path.join(folder, ".cookies.txt")
    exp = int(time.time()) + 365 * 24 * 3600
    lines = ["# Netscape HTTP Cookie File"]
    for k, v in COOKIES.items():
        lines.append(f".instagram.com\tTRUE\t/\tTRUE\t{exp}\t{k}\t{v}")
    with open(path, "w") as f:
        f.write("\n".join(lines) + "\n")
    return path


# ---------------------------------------------------------------- dead hook + watchdog
_dead_hook = None


def set_dead_hook(fn) -> None:
    global _dead_hook
    _dead_hook = fn


async def _fire_dead_hook(reason: Optional[str]) -> None:
    if not _dead_hook:
        return
    try:
        res = _dead_hook(reason)
        if asyncio.iscoroutine(res):
            await res
    except Exception as e:
        log.warning("dead hook failed: %r", e)


async def watchdog_once() -> None:
    """Session zinda hai ya nahi. Mara hua mile to owner ko DM (bot.py hook se)."""
    if not HAS_SESSION:
        return
    try:
        async with httpx.AsyncClient(timeout=30, cookies=COOKIES, headers=IG_HEADERS) as c:
            r = await c.get("https://i.instagram.com/api/v1/accounts/current_user/?edit=true")
    except Exception as e:
        log.info("ig watchdog network error: %r", e)
        return
    low = r.text.lower()
    if "challenge" in low or "checkpoint" in low:
        await _fire_dead_hook("challenge")
    elif r.status_code in (401, 403) or "login_required" in low:
        await _fire_dead_hook(None)
    else:
        log.info("ig watchdog: session OK (HTTP %s)", r.status_code)


# ---------------------------------------------------------------- url & json helpers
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
    """-> ("post", shortcode, "p|reel|tv") | ("story", media_id, "") | ("other", "", "")"""
    parts = [x for x in urlparse(url).path.split("/") if x]
    if "stories" in parts:
        i = parts.index("stories")
        if len(parts) > i + 2 and parts[i + 1] != "highlights" and parts[i + 2].isdigit():
            return "story", parts[i + 2], ""
        return "other", "", ""
    for tag in ("p", "reel", "reels", "tv"):
        if tag in parts:
            i = parts.index(tag)
            if len(parts) > i + 1:
                return "post", parts[i + 1], "reel" if tag in ("reel", "reels") else tag
    return "other", "", ""


_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"


def _shortcode_to_id(code: str) -> int:
    if len(code) > 28:  # private post ke lambe shortcodes
        code = code[:-28]
    n = 0
    for ch in code:
        n = n * 64 + _ALPHABET.index(ch)
    return n


def _clear(folder: str) -> None:
    for name in os.listdir(folder):
        p = os.path.join(folder, name)
        if os.path.isfile(p):
            try:
                os.remove(p)
            except OSError:
                pass


def _node_url(node: dict) -> Tuple[Optional[str], Optional[str]]:
    vv = node.get("video_versions") or []
    if vv:
        best = max(vv, key=lambda v: (v.get("width") or 0) * (v.get("height") or 0))
        if best.get("url"):
            return "video", best["url"]
    if node.get("is_video") and node.get("video_url"):
        return "video", node["video_url"]
    cands = (node.get("image_versions2") or {}).get("candidates") or []
    if cands:
        best = max(cands, key=lambda v: (v.get("width") or 0) * (v.get("height") or 0))
        if best.get("url"):
            return "photo", best["url"]
    if node.get("display_url"):
        return "photo", node["display_url"]
    return None, None


# ---------------------------------------------------------------- file download
async def _download_file(url: str, folder: str, idx: int, hint: str = "") -> Optional[IGItem]:
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=20.0),
                                     follow_redirects=True,
                                     headers={"User-Agent": UA_WEB}) as c:
            async with c.stream("GET", url) as r:
                if r.status_code != 200:
                    log.warning("file fetch HTTP %s", r.status_code)
                    return None
                ctype = r.headers.get("content-type", "").lower()
                base = urlparse(url).path.lower()
                if "video" in ctype or base.endswith(VIDEO_EXT):
                    kind, ext = "video", ".mp4"
                elif "image" in ctype or base.endswith(PHOTO_EXT):
                    kind = "photo"
                    ext = ".png" if "png" in ctype or base.endswith(".png") else (
                        ".webp" if "webp" in ctype or base.endswith(".webp") else ".jpg")
                elif hint in ("video", "photo"):
                    kind, ext = hint, (".mp4" if hint == "video" else ".jpg")
                else:
                    return None
                path = os.path.join(folder, f"ig_{idx:02d}{ext}")
                limit = MAX_FILE_MB * 1024 * 1024
                size = 0
                with open(path, "wb") as f:
                    async for chunk in r.aiter_bytes(262144):
                        size += len(chunk)
                        if kind == "video" and size > limit:
                            f.close()
                            os.remove(path)
                            raise IGError(f"Video {MAX_FILE_MB}MB se badi hai, Telegram bot bhej nahi sakta.")
                        f.write(chunk)
                if size < 1000:
                    os.remove(path)
                    return None
                return IGItem(kind, path)
    except IGError:
        raise
    except Exception as e:
        log.warning("file fetch failed: %r", e)
        return None


# ---------------------------------------------------------------- method 1: yt-dlp (BINA session)
def _ytdlp_sync(url: str, folder: str, cookiefile: Optional[str]):
    opts = {
        "outtmpl": os.path.join(folder, "yd_%(autonumber)02d.%(ext)s"),
        "format": "best[ext=mp4]/best",
        "quiet": True,
        "no_warnings": True,
        "noplaylist": False,
        "socket_timeout": 30,
        "retries": 3,
    }
    if cookiefile:
        opts["cookiefile"] = cookiefile
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
    title = ""
    if isinstance(info, dict):
        title = ((info.get("description") or info.get("title") or "").strip().split("\n")[0])
    return title


async def _from_ytdlp(url: str, folder: str, canonical: str, use_cookies: bool = False) -> Optional[IGResult]:
    loop = asyncio.get_running_loop()
    cookiefile = _write_cookiefile(folder) if use_cookies else None
    try:
        title = await loop.run_in_executor(None, _ytdlp_sync, url, folder, cookiefile)
    except Exception as e:
        log.warning("yt-dlp failed: %s", str(e)[:300])
        return None
    finally:
        if cookiefile:
            try:
                os.remove(cookiefile)
            except OSError:
                pass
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
        return None
    return IGResult(items=items[:MAX_ITEMS], title=title, url=canonical, total=len(items))


# ---------------------------------------------------------------- method 2: public embed page (BINA session, full carousel)
def _find_key(obj, key):
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for v in obj.values():
            r = _find_key(v, key)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find_key(v, key)
            if r is not None:
                return r
    return None


def _embed_parse(page: str) -> Tuple[str, List[Tuple[str, str]]]:
    """-> (title, [(kind, url), ...])"""
    def _extract_from_sm(sm: dict):
        edges = (sm.get("edge_sidecar_to_children") or {}).get("edges") or []
        if edges:
            nodes = [e.get("node") or {} for e in edges]
        elif isinstance(sm.get("carousel_media"), list) and sm["carousel_media"]:
            nodes = sm["carousel_media"]
        else:
            nodes = [sm]
        out = []
        for n in nodes:
            if not isinstance(n, dict):
                continue
            k, u = _node_url(n)
            if k and u:
                out.append((k, u))
        cap_edges = (sm.get("edge_media_to_caption") or {}).get("edges") or []
        if cap_edges:
            title = ((cap_edges[0].get("node") or {}).get("text") or "").strip().split("\n")[0]
        else:
            title = ((sm.get("caption") or {}).get("text") or "").strip().split("\n")[0]
        return title, out

    # 1) Purana contextJSON format
    m = re.search(r'"contextJSON"\s*:\s*"((?:[^"\\]|\\.)*)"', page)
    if m:
        try:
            ctx = json.loads(json.loads('"' + m.group(1) + '"'))
            sm = _find_key(ctx, "shortcode_media") or _find_key(ctx, "xdt_shortcode_media")
            if isinstance(sm, dict):
                title, out = _extract_from_sm(sm)
                if out:
                    return title, out
        except Exception as e:
            log.info("embed contextJSON parse failed: %r", e)

    # 2) Naya Polaris/React embed (<script type="application/json">)
    for blob in re.findall(r'<script[^>]+type="application/json"[^>]*>(.*?)</script>', page, re.S):
        if "shortcode_media" not in blob and "carousel_media" not in blob:
            continue
        try:
            data = json.loads(blob)
        except Exception:
            continue
        sm = _find_key(data, "shortcode_media") or _find_key(data, "xdt_shortcode_media")
        if isinstance(sm, dict):
            title, out = _extract_from_sm(sm)
            if out:
                return title, out
        cm = _find_key(data, "carousel_media")
        if isinstance(cm, list) and cm:
            out = []
            for n in cm:
                if isinstance(n, dict):
                    k, u = _node_url(n)
                    if k and u:
                        out.append((k, u))
            if out:
                return "", out

    # 3) Regex fallback
    out = []

    def _unesc(v: str) -> str:
        try:
            return json.loads('"' + v + '"')
        except Exception:
            return v.replace("\\/", "/").replace("\\u0026", "&")

    vm = re.search(r'"video_url"\s*:\s*"([^"]+)"', page)
    if vm:
        out.append(("video", _unesc(vm.group(1))))
    for u in re.findall(r'class="[^"]*EmbeddedMediaImage[^"]*"[^>]*?src="([^"]+)"', page):
        out.append(("photo", _html.unescape(u)))
    if not out:
        for u in re.findall(r'"display_url"\s*:\s*"([^"]+)"', page):
            u = _unesc(u)
            if ("photo", u) not in out:
                out.append(("photo", u))
    return "", out


async def _from_embed(code: str, folder: str, canonical: str) -> Optional[IGResult]:
    title, media = "", []
    for suffix in ("embed/captioned/", "embed/"):
        try:
            async with httpx.AsyncClient(timeout=30, follow_redirects=True,
                                         headers={"User-Agent": UA_WEB, "Accept-Language": "en-US"}) as c:
                r = await c.get(f"https://www.instagram.com/p/{code}/{suffix}")
            if r.status_code != 200:
                log.warning("embed %s HTTP %s", suffix, r.status_code)
                continue
            title, media = _embed_parse(r.text)
            if media:
                break
            snippet = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", r.text))[:200]
            log.warning("embed %s: media nahi mila | final_url=%s | len=%d | text=%r",
                        suffix, str(r.url)[:80], len(r.text), snippet)
        except Exception as e:
            log.warning("embed %s failed: %r", suffix, e)
    if not media:
        return None
    res = IGResult(title=title, url=canonical, total=len(media))
    for i, (kind, u) in enumerate(media[:MAX_ITEMS]):
        got = await _download_file(u, folder, i, kind)
        if got:
            res.items.append(got)
    return res if res.items else None


# ---------------------------------------------------------------- method 3: riteshyt extract API (BINA session, full carousel)
def _pick_from_formats(formats) -> Tuple[str, Optional[str]]:
    best, best_kind, best_score = None, "", None
    for f in formats or []:
        if not isinstance(f, dict) or not f.get("url"):
            continue
        typ = str(f.get("type") or "").lower()
        is_vid = "video" in typ or urlparse(f["url"]).path.lower().endswith(VIDEO_EXT)
        m = re.search(r"(\d{3,4})\s*p", str(f.get("quality") or f.get("format_id") or ""), re.I)
        h = int(m.group(1)) if m else int(f.get("height") or 0)
        score = (is_vid, f.get("has_audio") is not False, h, float(f.get("bitrate") or 0))
        if best_score is None or score > best_score:
            best = f["url"]
            best_kind = "video" if is_vid else "photo"
            best_score = score
    return best_kind, best


def _api_entries(data: dict, default_hint: str) -> List[Tuple[str, str]]:
    root = data.get("data") if isinstance(data.get("data"), dict) else data
    nodes = None
    if isinstance(data.get("data"), list) and data["data"] and all(isinstance(x, dict) for x in data["data"]):
        nodes = data["data"]
    else:
        for key in ("items", "medias", "media", "carousel", "slides", "results", "children", "images"):
            v = root.get(key)
            if isinstance(v, list) and v:
                if all(isinstance(x, dict) for x in v):
                    nodes = v
                    break
                if all(isinstance(x, str) for x in v):
                    return [(default_hint, u) for u in dict.fromkeys(v) if u]

    entries: List[Tuple[str, str]] = []
    seen = set()
    for n in nodes or [root]:
        fk, fu = _pick_from_formats(n.get("formats"))
        u = fu or n.get("video_url") or n.get("download_url") or n.get("image_url") or n.get("url")
        if not isinstance(u, str) or not u or u in seen:
            continue
        seen.add(u)
        ntyp = str(n.get("media_type") or n.get("type") or "").lower()
        if fk:
            hint = fk
        elif "video" in ntyp or n.get("video_url") == u:
            hint = "video"
        elif "image" in ntyp or "photo" in ntyp or n.get("image_url") == u:
            hint = "photo"
        else:
            hint = default_hint
        entries.append((hint, u))
    return entries


def _abs_api_url(u: str) -> str:
    if u.startswith("/"):
        u = urljoin(API_URL + "/", u.lstrip("/"))
    p = urlparse(u)
    if p.netloc == urlparse(API_URL).netloc and API_KEY:
        q = parse_qs(p.query, keep_blank_values=True)
        if not q.get("api_key"):
            q["api_key"] = [API_KEY]
            u = urlunparse(p._replace(query=urlencode(q, doseq=True)))
    return u


async def _from_extract(url: str, folder: str, canonical: str) -> Optional[IGResult]:
    try:
        async with httpx.AsyncClient(timeout=60, follow_redirects=True) as c:
            r = await c.get(f"{API_URL}/api/platform/extract",
                            params={"url": url, "api_key": API_KEY} if API_KEY else {"url": url})
        if r.status_code != 200:
            log.warning("extract HTTP %s %s", r.status_code, r.text[:200])
            return None
        data = r.json()
    except Exception as e:
        log.warning("extract failed: %r", e)
        return None
    if not isinstance(data, dict) or data.get("success") is False:
        log.warning("extract returned unsuccessful: %s", str(data)[:200])
        return None
    default_hint = "video" if str(data.get("media_type") or "").lower() == "video" else "photo"
    entries = _api_entries(data, default_hint)
    if not entries:
        log.warning("extract: no media urls found | keys=%s", list(data.keys()))
        return None
    res = IGResult(title=str(data.get("title") or ""), url=canonical, total=len(entries))
    for i, (hint, u) in enumerate(entries[:MAX_ITEMS]):
        got = await _download_file(_abs_api_url(u), folder, i, hint)
        if got:
            res.items.append(got)
    return res if res.items else None


# ---------------------------------------------------------------- method 4: OpenGraph tags (BINA session, single item)
async def _from_og(url: str, folder: str, canonical: str) -> Optional[IGResult]:
    """Instagram crawlers (Facebook preview) ko og:image / og:video dikhata hai. Carousel me sirf pehli."""
    try:
        async with httpx.AsyncClient(
            timeout=30, follow_redirects=True,
            headers={"User-Agent": "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)",
                     "Accept-Language": "en-US"},
        ) as c:
            r = await c.get(url)
        if r.status_code != 200:
            log.warning("og HTTP %s", r.status_code)
            return None
        page = r.text
    except Exception as e:
        log.warning("og failed: %r", e)
        return None

    def meta(prop):
        m = re.search(r'<meta[^>]+property="%s"[^>]+content="([^"]+)"' % prop, page) or \
            re.search(r'<meta[^>]+content="([^"]+)"[^>]+property="%s"' % prop, page)
        return _html.unescape(m.group(1)) if m else ""

    video, image = meta("og:video"), meta("og:image")
    title = meta("og:title") or meta("og:description")
    media = [("video", video)] if video else ([("photo", image)] if image else [])
    if not media:
        log.warning("og: tags nahi mile | len=%d", len(page))
        return None
    got = await _download_file(media[0][1], folder, 0, media[0][0])
    if not got:
        return None
    return IGResult(items=[got], title=title.split("\n")[0], url=canonical, total=1)


# ---------------------------------------------------------------- method 5: Instagram API + session (private / stories fallback)
async def _api_media(media_id) -> dict:
    """Pehle web endpoint (web session ke saath match karta hai), phir app endpoint."""
    web_headers = {
        "User-Agent": UA_WEB,
        "X-IG-App-ID": "936619743392459",
        "X-ASBD-ID": "129477",
        "X-Requested-With": "XMLHttpRequest",
        "Referer": "https://www.instagram.com/",
        "Accept-Language": "en-US",
    }
    if COOKIES.get("csrftoken"):
        web_headers["X-CSRFToken"] = COOKIES["csrftoken"]
    attempts = [
        ("web", f"https://www.instagram.com/api/v1/media/{media_id}/info/", web_headers),
        ("app", f"https://i.instagram.com/api/v1/media/{media_id}/info/", IG_HEADERS),
    ]
    err: Optional[IGError] = None
    for tag, url, headers in attempts:
        try:
            async with httpx.AsyncClient(timeout=30, follow_redirects=True,
                                         cookies=COOKIES, headers=headers) as c:
                r = await c.get(url)
        except Exception as e:
            log.warning("ig api %s network error: %r", tag, e)
            continue
        low = r.text.lower()
        if r.status_code == 200:
            try:
                items = (r.json() or {}).get("items") or []
            except Exception:
                items = []
            if items:
                log.info("ig api %s OK", tag)
                return items[0]
            log.warning("ig api %s: 200 par items khali | %s", tag, r.text[:200])
            err = IGError("Post nahi mili.")
            continue
        log.warning("ig api %s HTTP %s | %s", tag, r.status_code, r.text[:200])
        if "challenge" in low or "checkpoint" in low:
            await _fire_dead_hook("challenge")
            err = IGSessionError("Instagram account pe verification maanga hai.")
        elif r.status_code in (401, 403) or "login_required" in low:
            err = IGSessionError("Instagram session expire ho gaya hai.")
        elif r.status_code in (400, 404):
            err = err or IGError("Post nahi mili, delete ho gayi, ya ye account us private profile ko follow nahi karta.")
        else:
            err = err or IGError(f"Instagram API error (HTTP {r.status_code}).")
    raise err or IGError("Instagram API se jawab nahi aaya.")


async def _from_api(media_id, folder: str, canonical: str) -> IGResult:
    item = await _api_media(media_id)
    nodes = item.get("carousel_media") or [item]
    caption = ((item.get("caption") or {}).get("text") or "").strip().split("\n")[0]
    res = IGResult(title=caption, url=canonical, total=len(nodes))
    log.info("ig api: media_type=%s, nodes=%d", item.get("media_type"), len(nodes))
    for i, node in enumerate(nodes[:MAX_ITEMS]):
        kind, url = _node_url(node)
        if not url:
            continue
        got = await _download_file(url, folder, i, kind)
        if got:
            res.items.append(got)
    return res


# ---------------------------------------------------------------- public
async def fetch_instagram(url: str, folder: str, all_slides: bool = False) -> IGResult:
    """Carousel me hamesha saari slides (max 10) aati hain, all_slides sirf compatibility ke liye."""
    os.makedirs(folder, exist_ok=True)
    url = await _normalize(url)
    kind, key, path_kind = _parse(url)
    canonical = f"https://www.instagram.com/{path_kind}/{key}/" if kind == "post" else url

    session_err: Optional[IGError] = None
    last_err: Optional[IGError] = None

    # ---- Stories: seedha session API (agar set ho), warna extract API
    if kind == "story":
        if HAS_SESSION:
            try:
                res = await _from_api(key, folder, canonical)
                if res.items:
                    return res
            except IGSessionError as e:
                log.warning("ig api story: session error: %s", e)
                session_err = e
            except IGError as e:
                log.warning("ig api story: %s", e)
                last_err = e
            except Exception:
                log.exception("instagram story api failed")
            _clear(folder)

        res = await _from_extract(url, folder, canonical)
        if res:
            return res
        _clear(folder)

        if session_err:
            raise session_err
        if last_err:
            raise last_err
        raise IGError("Story download nahi hui. Story ke liye bot owner ko Instagram session set karna padta hai.")

    # ---- Public Posts / Reels / Photos (BINA session)
    # 1) yt-dlp bina cookies ke (reels / videos)
    if kind in ("post", "other"):
        res = await _from_ytdlp(url, folder, canonical, use_cookies=False)
        if res:
            log.info("ig: downloaded via yt-dlp (no session, %d items)", len(res.items))
            return res
        _clear(folder)

    # 2) Public embed bina cookies ke (saari carousel photos/videos)
    if kind == "post":
        res = await _from_embed(key, folder, canonical)
        if res:
            log.info("ig: downloaded via embed (no session, %d items)", len(res.items))
            return res
        _clear(folder)

    # 3) riteshyt extract API fallback (bina session, saari carousel slides)
    res = await _from_extract(url, folder, canonical)
    if res:
        log.info("ig: downloaded via extract API (no session, %d items)", len(res.items))
        return res
    _clear(folder)

    # 4) OpenGraph fallback (sirf 1st photo/video milti hai, isliye extract API ke baad)
    if kind == "post":
        res = await _from_og(canonical, folder, canonical)
        if res:
            log.info("ig: downloaded via og (no session, single item)")
            return res
        _clear(folder)

    # 5) Last fallback: Instagram API + session (private / restricted posts ke liye)
    if HAS_SESSION and kind == "post":
        try:
            media_id = _shortcode_to_id(key)
            res = await _from_api(media_id, folder, canonical)
            if res.items:
                log.info("ig: downloaded via session API (fallback, %d items)", len(res.items))
                return res
        except IGSessionError as e:
            log.warning("ig api fallback: session error: %s", e)
            session_err = e
        except IGError as e:
            log.warning("ig api fallback: %s", e)
            last_err = e
        except ValueError:
            log.warning("shortcode decode nahi hua: %s", key)
        except Exception:
            log.exception("instagram api fallback failed")
        _clear(folder)

    if session_err:
        raise session_err
    if last_err:
        raise last_err
    if HAS_SESSION:
        raise IGError("Download nahi ho paya. Post delete ho gayi ho ya ye account us private profile ko follow nahi karta.")
    raise IGError("Download nahi ho paya. Agar post private hai to bot owner ko Instagram session (IG_SESSIONID) set karna padega.")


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
        print("session:", "YES" if HAS_SESSION else "NO")
        try:
            res = await fetch_instagram(sys.argv[1], tmp)
            print("title:", res.title, "| total:", res.total)
            for it in res.items:
                print(it.kind, it.path, os.path.getsize(it.path), "bytes")
        except IGError as e:
            print("IGError:", e)

    asyncio.run(_t())
