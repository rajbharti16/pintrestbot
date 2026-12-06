"""instagram.py - Instagram reels / photos / carousels / stories downloader (NO session for public posts).

bot.py ke saath exact match:
    from instagram import IG_RE, IGError, IGSessionError, fetch_instagram
    ig.set_dead_hook(fn)
    await ig.watchdog_once()
    res = await fetch_instagram(link, folder, all_slides=False)
    res.items[i].kind / .path ,  res.title ,  res.url ,  res.total

Download order (ZERO sessionid for reels / photos / carousels):
  Reels (/reel/):
    1) yt-dlp (bina session)
    2) Instagram public GraphQL (bina session)
    3) api.riteshyt.in /api/platform/extract
    4) Public embed page (bina session)
    5) OpenGraph fallback

  Posts / Photos / Carousels (/p/, /tv/):
    1) Instagram public GraphQL (bina session, full carousel)
    2) Public embed page (bina session, full carousel)
    3) api.riteshyt.in /api/platform/extract (full carousel)
    4) yt-dlp (bina session, video fallback)
    5) OpenGraph fallback (single photo/video)
"""
import asyncio
import html as _html
import json
import logging
import os
import re
from dataclasses import dataclass, field
from typing import List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlencode, urljoin, urlparse, urlunparse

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
MAX_ITEMS = 10  # carousel me max itni files ek baar me bhejo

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
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


class IGError(Exception):
    """User ko dikhane layak error message."""


class IGSessionError(IGError):
    """bot.py compatibility ke liye."""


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


# ---------------------------------------------------------------- bot.py hooks (no-op, session disabled)
_dead_hook = None


def set_dead_hook(fn) -> None:
    global _dead_hook
    _dead_hook = fn


async def watchdog_once() -> None:
    """Session disabled hai, kuch check nahi karna."""
    return


# ---------------------------------------------------------------- url & media helpers
async def _normalize(url: str) -> str:
    url = url.strip()
    if "/share/" in url:
        try:
            async with httpx.AsyncClient(
                timeout=20, follow_redirects=True,
                headers={"User-Agent": UA_WEB, "Accept-Language": "en-US"},
            ) as c:
                r = await c.get(url)
            url = str(r.url)
        except Exception as e:
            log.warning("share link resolve failed: %r", e)

    p = urlparse(url)
    # Agar share link login page pe redirect ho jaye to ?next= se asli path nikalo
    if "/accounts/login" in p.path:
        nxt = (parse_qs(p.query).get("next") or [""])[0]
        if nxt:
            nxt = unquote(nxt)
            np = urlparse(urljoin("https://www.instagram.com/", nxt))
            return urlunparse(("https", "www.instagram.com", np.path, "", "", ""))
    return urlunparse((p.scheme or "https", p.netloc or "www.instagram.com", p.path, "", "", ""))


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


def _clear(folder: str) -> None:
    for name in os.listdir(folder):
        p = os.path.join(folder, name)
        if os.path.isfile(p):
            try:
                os.remove(p)
            except OSError:
                pass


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

    dr = node.get("display_resources") or []
    if dr:
        best = max(dr, key=lambda v: (v.get("config_width") or 0) * (v.get("config_height") or 0))
        if best.get("src"):
            return "photo", best["src"]

    if node.get("display_url"):
        return "photo", node["display_url"]
    return None, None


def _extract_shortcode_media(sm: dict) -> Tuple[str, List[Tuple[str, str]]]:
    edges = (sm.get("edge_sidecar_to_children") or {}).get("edges") or []
    if edges:
        nodes = [e.get("node") or {} for e in edges]
    elif isinstance(sm.get("carousel_media"), list) and sm["carousel_media"]:
        nodes = sm["carousel_media"]
    else:
        nodes = [sm]

    out: List[Tuple[str, str]] = []
    seen = set()
    for n in nodes:
        if not isinstance(n, dict):
            continue
        k, u = _node_url(n)
        if k and u and u not in seen:
            seen.add(u)
            out.append((k, u))

    cap_edges = (sm.get("edge_media_to_caption") or {}).get("edges") or []
    if cap_edges:
        title = ((cap_edges[0].get("node") or {}).get("text") or "").strip().split("\n")[0]
    else:
        title = ((sm.get("caption") or {}).get("text") or "").strip().split("\n")[0]
    return title, out


# ---------------------------------------------------------------- file download
async def _download_file(url: str, folder: str, idx: int, hint: str = "") -> Optional[IGItem]:
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(120.0, connect=20.0),
            follow_redirects=True,
            headers={"User-Agent": UA_WEB, "Referer": "https://www.instagram.com/"},
        ) as c:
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


async def _download_many(entries: List[Tuple[str, str]], folder: str) -> List[IGItem]:
    tasks = [
        _download_file(u, folder, i, kind)
        for i, (kind, u) in enumerate(entries[:MAX_ITEMS])
    ]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    items: List[IGItem] = []
    for r in results:
        if isinstance(r, IGError):
            raise r
        if isinstance(r, IGItem):
            items.append(r)
    return items


# ---------------------------------------------------------------- method 1: yt-dlp (BINA session)
def _ytdlp_sync(url: str, folder: str):
    opts = {
        "outtmpl": os.path.join(folder, "yd_%(autonumber)02d.%(ext)s"),
        "format": "best[ext=mp4]/best",
        "quiet": True,
        "no_warnings": True,
        "noplaylist": False,
        "socket_timeout": 30,
        "retries": 3,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
    title = ""
    if isinstance(info, dict):
        title = ((info.get("description") or info.get("title") or "").strip().split("\n")[0])
    return title


async def _from_ytdlp(url: str, folder: str, canonical: str) -> Optional[IGResult]:
    loop = asyncio.get_running_loop()
    try:
        title = await loop.run_in_executor(None, _ytdlp_sync, url, folder)
    except Exception as e:
        log.warning("yt-dlp failed: %s", str(e)[:300])
        return None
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


# ---------------------------------------------------------------- method 2: public GraphQL (BINA session, full carousel)
async def _from_graphql(code: str, folder: str, canonical: str) -> Optional[IGResult]:
    headers = {
        "User-Agent": UA_WEB,
        "X-IG-App-ID": "936619743392459",
        "X-FB-LSD": "AVqbxe3J_YA",
        "X-ASBD-ID": "129477",
        "Sec-Fetch-Site": "same-origin",
        "Origin": "https://www.instagram.com",
        "Referer": f"https://www.instagram.com/p/{code}/",
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
    }
    variables = json.dumps({
        "shortcode": code,
        "fetch_tagged_user_count": None,
        "hoisted_comment_id": None,
        "hoisted_reply_id": None,
    })

    for doc_id in ("8845758582119845", "10015901848480474"):
        payload = {
            "av": "0",
            "__d": "www",
            "__user": "0",
            "__a": "1",
            "__req": "3",
            "dpr": "2",
            "__ccg": "UNKNOWN",
            "__comet_req": "7",
            "lsd": "AVqbxe3J_YA",
            "fb_api_caller_class": "RelayModern",
            "fb_api_req_friendly_name": "PolarisPostActionLoadPostQueryQuery",
            "variables": variables,
            "server_timestamps": "true",
            "doc_id": doc_id,
        }
        try:
            async with httpx.AsyncClient(timeout=25, follow_redirects=True, headers=headers) as c:
                r = await c.post("https://www.instagram.com/graphql/query", data=payload)
            if r.status_code != 200:
                log.warning("graphql doc=%s HTTP %s", doc_id, r.status_code)
                continue
            data = r.json()
            sm = (
                (data.get("data") or {}).get("xdt_shortcode_media")
                or (data.get("data") or {}).get("shortcode_media")
                or _find_key(data, "xdt_shortcode_media")
                or _find_key(data, "shortcode_media")
            )
            if isinstance(sm, dict):
                title, media = _extract_shortcode_media(sm)
                if media:
                    items = await _download_many(media, folder)
                    if items:
                        return IGResult(items=items, title=title, url=canonical, total=len(media))
            log.warning("graphql doc=%s: media khali | %s", doc_id, r.text[:180])
        except IGError:
            raise
        except Exception as e:
            log.warning("graphql doc=%s failed: %r", doc_id, e)
    return None


# ---------------------------------------------------------------- method 3: public embed page (BINA session, full carousel)
def _embed_parse(page: str) -> Tuple[str, List[Tuple[str, str]]]:
    # 1) contextJSON
    m = re.search(r'"contextJSON"\s*:\s*"((?:[^"\\]|\\.)*)"', page)
    if m:
        try:
            ctx = json.loads(json.loads('"' + m.group(1) + '"'))
            sm = _find_key(ctx, "xdt_shortcode_media") or _find_key(ctx, "shortcode_media")
            if isinstance(sm, dict):
                title, out = _extract_shortcode_media(sm)
                if out:
                    return title, out
        except Exception as e:
            log.info("embed contextJSON parse failed: %r", e)

    # 2) Polaris/React JSON script blobs
    for blob in re.findall(r'<script[^>]+type="application/json"[^>]*>(.*?)</script>', page, re.S):
        if not any(k in blob for k in ("shortcode_media", "carousel_media", "edge_sidecar_to_children")):
            continue
        try:
            data = json.loads(blob)
        except Exception:
            continue
        sm = _find_key(data, "xdt_shortcode_media") or _find_key(data, "shortcode_media")
        if isinstance(sm, dict):
            title, out = _extract_shortcode_media(sm)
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

    # 3) window.__additionalDataLoaded
    am = re.search(r"window\.__additionalDataLoaded\s*\([^,]+,\s*(\{.*?\})\s*\)\s*;", page, re.S)
    if am:
        try:
            data = json.loads(am.group(1))
            sm = _find_key(data, "xdt_shortcode_media") or _find_key(data, "shortcode_media")
            if isinstance(sm, dict):
                title, out = _extract_shortcode_media(sm)
                if out:
                    return title, out
        except Exception:
            pass

    # 4) Regex fallback (normal + double-escaped)
    out: List[Tuple[str, str]] = []
    seen = set()

    def _unesc(v: str) -> str:
        try:
            return json.loads('"' + v.replace('\\"', '"') + '"')
        except Exception:
            return v.replace("\\/", "/").replace("\\u0026", "&")

    for pat in (r'"video_url"\s*:\s*"([^"]+)"', r'\\"video_url\\"\s*:\s*\\"([^\\]+(?:\\.[^\\]*)*)\\"'):
        for raw in re.findall(pat, page):
            u = _unesc(raw)
            if u.startswith("http") and u not in seen:
                seen.add(u)
                out.append(("video", u))

    for u in re.findall(r'class="[^"]*EmbeddedMediaImage[^"]*"[^>]*?src="([^"]+)"', page):
        u = _html.unescape(u)
        if u.startswith("http") and u not in seen:
            seen.add(u)
            out.append(("photo", u))

    if not out:
        for pat in (r'"display_url"\s*:\s*"([^"]+)"', r'\\"display_url\\"\s*:\s*\\"([^\\]+(?:\\.[^\\]*)*)\\"'):
            for raw in re.findall(pat, page):
                u = _unesc(raw)
                if u.startswith("http") and u not in seen:
                    seen.add(u)
                    out.append(("photo", u))
    return "", out


async def _from_embed(code: str, folder: str, canonical: str) -> Optional[IGResult]:
    title, media = "", []
    for suffix in ("embed/captioned/", "embed/"):
        try:
            async with httpx.AsyncClient(
                timeout=30, follow_redirects=True,
                headers={"User-Agent": UA_WEB, "Accept-Language": "en-US"},
            ) as c:
                r = await c.get(f"https://www.instagram.com/p/{code}/{suffix}")
            if r.status_code != 200:
                log.warning("embed %s HTTP %s", suffix, r.status_code)
                continue
            title, media = _embed_parse(r.text)
            if media:
                break
            log.warning("embed %s: media nahi mila | len=%d", suffix, len(r.text))
        except Exception as e:
            log.warning("embed %s failed: %r", suffix, e)
    if not media:
        return None
    items = await _download_many(media, folder)
    return IGResult(items=items, title=title, url=canonical, total=len(media)) if items else None


# ---------------------------------------------------------------- method 4: riteshyt extract API (full carousel fallback)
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
    if isinstance(root.get("result"), dict):
        root = root["result"]

    nodes = None
    if isinstance(data.get("data"), list) and data["data"] and all(isinstance(x, dict) for x in data["data"]):
        nodes = data["data"]
    else:
        for key in ("items", "medias", "media", "carousel", "slides", "results",
                    "children", "entries", "gallery", "images", "urls", "download_urls"):
            v = root.get(key)
            if isinstance(v, list) and v:
                if all(isinstance(x, dict) for x in v):
                    nodes = v
                    break
                if all(isinstance(x, str) for x in v):
                    return [(default_hint, u) for u in dict.fromkeys(v) if u]

    # Agar API ne carousel ki saari slides seedha formats[] me daali hon
    if nodes is None and isinstance(root.get("formats"), list) and len(root["formats"]) > 1:
        fmts = [f for f in root["formats"] if isinstance(f, dict) and f.get("url")]
        is_carousel_type = str(root.get("media_type") or root.get("type") or "").lower() in ("carousel", "album", "sidecar")
        img_fmts = [
            f for f in fmts
            if "image" in str(f.get("type") or "").lower()
            or "photo" in str(f.get("type") or "").lower()
            or urlparse(f["url"]).path.lower().endswith(PHOTO_EXT)
        ]
        # Multiple distinct photos (ya explicit carousel type) -> sab slides lo
        if is_carousel_type or (len(img_fmts) > 1 and len(img_fmts) == len(fmts)):
            out: List[Tuple[str, str]] = []
            seen = set()
            for f in fmts:
                u = f["url"]
                if u in seen:
                    continue
                seen.add(u)
                t = str(f.get("type") or "").lower()
                k = "video" if ("video" in t or urlparse(u).path.lower().endswith(VIDEO_EXT)) else "photo"
                out.append((k, u))
            if out:
                return out

    entries: List[Tuple[str, str]] = []
    seen = set()
    for n in nodes or [root]:
        fk, fu = _pick_from_formats(n.get("formats"))
        u = (
            fu
            or n.get("video_url")
            or n.get("download_url")
            or n.get("image_url")
            or n.get("url")
            or (n.get("thumbnail") if default_hint == "photo" else None)
        )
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
            r = await c.get(
                f"{API_URL}/api/platform/extract",
                params={"url": url, "api_key": API_KEY} if API_KEY else {"url": url},
            )
        if r.status_code != 200:
            log.warning("extract HTTP %s %s", r.status_code, r.text[:250])
            return None
        data = r.json()
    except Exception as e:
        log.warning("extract failed: %r", e)
        return None
    if not isinstance(data, dict) or data.get("success") is False:
        log.warning("extract unsuccessful: %s", str(data)[:250])
        return None

    default_hint = "video" if str(data.get("media_type") or "").lower() == "video" else "photo"
    entries = _api_entries(data, default_hint)
    log.info("extract parsed %d entries | keys=%s | media_type=%s",
             len(entries), list(data.keys()), data.get("media_type"))
    if not entries:
        log.warning("extract empty media | raw=%s", json.dumps(data)[:350])
        return None

    abs_entries = [(hint, _abs_api_url(u)) for hint, u in entries[:MAX_ITEMS]]
    items = await _download_many(abs_entries, folder)
    if not items:
        return None
    return IGResult(items=items, title=str(data.get("title") or ""), url=canonical, total=len(entries))


# ---------------------------------------------------------------- method 5: OpenGraph tags (single photo/video fallback)
async def _from_og(url: str, folder: str, canonical: str) -> Optional[IGResult]:
    try:
        async with httpx.AsyncClient(
            timeout=30, follow_redirects=True,
            headers={
                "User-Agent": "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)",
                "Accept-Language": "en-US",
            },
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


# ---------------------------------------------------------------- public entry
async def fetch_instagram(url: str, folder: str, all_slides: bool = False) -> IGResult:
    """Bina sessionid ke public reels, photos aur full carousels download karta hai."""
    os.makedirs(folder, exist_ok=True)
    url = await _normalize(url)
    kind, key, path_kind = _parse(url)
    canonical = f"https://www.instagram.com/{path_kind}/{key}/" if kind == "post" else url

    # ---- Stories: sirf extract API (no session)
    if kind == "story":
        res = await _from_extract(url, folder, canonical)
        if res:
            log.info("ig: story downloaded via extract API (%d items)", len(res.items))
            return res
        _clear(folder)
        raise IGError("Story download nahi ho payi.")

    # ---- Reels: pehle yt-dlp, phir GraphQL, phir extract API, phir embed/og
    if path_kind == "reel":
        res = await _from_ytdlp(canonical, folder, canonical)
        if res:
            log.info("ig: reel downloaded via yt-dlp")
            return res
        _clear(folder)

        res = await _from_graphql(key, folder, canonical)
        if res:
            log.info("ig: reel downloaded via graphql")
            return res
        _clear(folder)

        res = await _from_extract(canonical, folder, canonical)
        if res:
            log.info("ig: reel downloaded via extract API")
            return res
        _clear(folder)

        res = await _from_embed(key, folder, canonical)
        if res:
            log.info("ig: reel downloaded via embed")
            return res
        _clear(folder)

        res = await _from_og(canonical, folder, canonical)
        if res:
            log.info("ig: reel downloaded via og")
            return res
        _clear(folder)
        raise IGError("Reel download nahi ho payi. Check karo ki account public ho.")

    # ---- Posts / Photos / Carousels (/p/, /tv/, other)
    # 1) Public GraphQL (bina session, saari carousel photos + videos)
    if kind == "post":
        res = await _from_graphql(key, folder, canonical)
        if res:
            log.info("ig: post downloaded via graphql (%d items)", len(res.items))
            return res
        _clear(folder)

    # 2) Public Embed page (bina session, saari carousel photos + videos)
    if kind == "post":
        res = await _from_embed(key, folder, canonical)
        if res:
            log.info("ig: post downloaded via embed (%d items)", len(res.items))
            return res
        _clear(folder)

    # 3) riteshyt extract API (bina session, full carousel fallback)
    res = await _from_extract(canonical, folder, canonical)
    if res:
        log.info("ig: post downloaded via extract API (%d items)", len(res.items))
        return res
    _clear(folder)

    # 4) yt-dlp fallback (bina session, agar video post ho)
    res = await _from_ytdlp(canonical, folder, canonical)
    if res:
        log.info("ig: post downloaded via yt-dlp (%d items)", len(res.items))
        return res
    _clear(folder)

    # 5) OpenGraph last fallback (single photo/video)
    if kind == "post":
        res = await _from_og(canonical, folder, canonical)
        if res:
            log.info("ig: post downloaded via og (single item)")
            return res
        _clear(folder)

    raise IGError("Download nahi ho paya. Check karo ki post public aur available ho.")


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
