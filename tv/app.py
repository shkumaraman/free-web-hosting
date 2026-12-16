import gzip
import hmac
import http.client
import io
import ipaddress
import json
import os
import re
import socket
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError
from urllib.parse import unquote, urlencode, urljoin, urlparse
from urllib.request import HTTPHandler, HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener

from bs4 import BeautifulSoup
from flask import Flask, Response, jsonify, render_template_string, request, stream_with_context
from werkzeug.middleware.proxy_fix import ProxyFix

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

SITEMAP_URL = "https://filmyzilla104.com/sitemap.xml"
BASE_URL = f"{urlparse(SITEMAP_URL).scheme}://{urlparse(SITEMAP_URL).netloc}"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        " (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": f"{BASE_URL}/",
    "Accept": "*/*",
}

SITEMAP_LOCK = threading.Lock()
SITEMAP_CACHE = {"urls": [], "titles": {}, "index": {}, "failed": 0, "expires": 0}
TITLE_CACHE = {}
THUMB_CACHE = {}
HOME_CACHE = {"items": [], "expires": 0}
PER_PAGE = 60
HOME_COUNT = 4
SUGGEST_COUNT = 8
TOUCH_LIMIT = 100

ROOMS = {}
ROOMS_LOCK = threading.Lock()
ROOM_COND = threading.Condition(ROOMS_LOCK)
ROOM_TTL = 14400

RATE_LOCK = threading.Lock()
RATE_BUCKETS = {}

JUNK_TEXT = re.compile(
    r"\[email\s*protected\]|DMCA\s*Complaint(\s*\(\s*Instant\s*Removal\s*\))?",
    re.IGNORECASE,
)
JUNK_URL = re.compile(r"email-protection|dmca[-_]?complaint", re.IGNORECASE)
SKIP_PAGES = re.compile(
    r"/(about|contact|privacy|terms|dmca|category|tag|author|page|login|register)([-_/.]|$)",
    re.IGNORECASE,
)
SPLITTER = re.compile(r"[\s\-_/+.]+")
SIZE_RE = re.compile(r"(\d+(?:\.\d+)?\s*(?:[KMGT]i?B|bytes))", re.IGNORECASE)
TOUCH_GENERIC = re.compile(
    r"^(video\s*)?(download\s*)?(link|server|watch|play)?\s*\d*$", re.IGNORECASE
)
DIRECT_MEDIA_RE = re.compile(
    r'["\'](https?://[^"\'\s<>]+\.(?:mp4|m3u8|webm|mp3|m4a)(?:\?[^"\'\s<>]*)?)["\']',
    re.IGNORECASE,
)
META_VIDEO_RE = re.compile(
    r'<meta[^>]+(?:property|name)=["\'](?:og:video(?::url|:secure_url)?|twitter:player)["\'][^>]+content=["\']([^"\']+)["\']',
    re.IGNORECASE,
)


def client_ip():
    return request.remote_addr or "0.0.0.0"


def allow_rate(bucket_key, limit=40, window=60):
    now = time.monotonic()
    with RATE_LOCK:
        dq = RATE_BUCKETS.get(bucket_key)
        if dq is None:
            dq = deque()
            RATE_BUCKETS[bucket_key] = dq
        while dq and now - dq[0] > window:
            dq.popleft()
        if len(dq) >= limit:
            return False
        dq.append(now)
        if len(RATE_BUCKETS) > 10000:
            for k in list(RATE_BUCKETS)[:2000]:
                if not RATE_BUCKETS[k] or now - RATE_BUCKETS[k][-1] > window:
                    del RATE_BUCKETS[k]
        return True


def clean_text(text):
    return " ".join(JUNK_TEXT.sub(" ", text).split()).strip(" -|:,")


def norm(text):
    return " ".join(SPLITTER.split(unquote(text).lower())).strip()


def is_web_url(url):
    return (
        isinstance(url, str)
        and len(url) < 2048
        and url.startswith(("http://", "https://"))
    )


def resolve_public_ip(url):
    if not is_web_url(url):
        return None
    parsed = urlparse(url)
    if parsed.port not in (None, 80, 443):
        return None
    hostname = (parsed.hostname or "").lower()
    if not hostname:
        return None
    try:
        infos = socket.getaddrinfo(hostname, None)
    except (OSError, ValueError, TypeError):
        return None
    if not infos:
        return None
    chosen = None
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0].split("%")[0])
        except ValueError:
            return None
        mapped = getattr(ip, "ipv4_mapped", None)
        if mapped:
            ip = mapped
        if not ip.is_global:
            return None
        if chosen is None:
            chosen = str(ip)
    return chosen


def is_public_url(url):
    return resolve_public_ip(url) is not None


class PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host, port=None, pinned_ip=None, **kwargs):
        super().__init__(host, port=port, **kwargs)
        self._pinned_ip = pinned_ip

    def connect(self):
        self.sock = socket.create_connection((self._pinned_ip, self.port), self.timeout, self.source_address)


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, port=None, pinned_ip=None, **kwargs):
        super().__init__(host, port=port, **kwargs)
        self._pinned_ip = pinned_ip

    def connect(self):
        sock = socket.create_connection((self._pinned_ip, self.port), self.timeout, self.source_address)
        if self._tunnel_host:
            self.sock = sock
            self._tunnel()
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class PinnedHTTPHandler(HTTPHandler):
    def __init__(self, pinned):
        super().__init__()
        self._pinned = pinned

    def http_open(self, req):
        return self.do_open(
            lambda host, **kw: PinnedHTTPConnection(host, pinned_ip=self._pinned[host.split(":")[0].lower()], **kw),
            req,
        )


class PinnedHTTPSHandler(HTTPSHandler):
    def __init__(self, pinned):
        super().__init__()
        self._pinned = pinned

    def https_open(self, req):
        return self.do_open(
            lambda host, **kw: PinnedHTTPSConnection(host, pinned_ip=self._pinned[host.split(":")[0].lower()], **kw),
            req,
        )


class SafeRedirect(HTTPRedirectHandler):
    def __init__(self, pinned):
        super().__init__()
        self._pinned = pinned

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        ip = resolve_public_ip(newurl)
        if not ip:
            raise HTTPError(newurl, code, "Blocked redirect", headers, fp)
        host = (urlparse(newurl).hostname or "").lower()
        self._pinned[host] = ip
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class PinnedResponse:
    def __init__(self, raw_resp):
        self._resp = raw_resp
        self.url = raw_resp.geturl()
        self.status_code = getattr(raw_resp, "status", 200)
        self.headers = {k: v for k, v in raw_resp.headers.items()}

    @property
    def ok(self):
        return 200 <= self.status_code < 400

    def raise_for_status(self):
        if self.status_code >= 400:
            raise ValueError(f"HTTP {self.status_code}")

    def iter_content(self, chunk_size=16384):
        while True:
            chunk = self._resp.read(chunk_size)
            if not chunk:
                break
            yield chunk

    def close(self):
        try:
            self._resp.close()
        except Exception:
            pass


def safe_get(url, headers=None, timeout=15):
    ip = resolve_public_ip(url)
    if not ip:
        raise ValueError("Blocked URL")
    host = (urlparse(url).hostname or "").lower()
    pinned = {host: ip}
    opener = build_opener(ProxyHandler({}), PinnedHTTPHandler(pinned), PinnedHTTPSHandler(pinned), SafeRedirect(pinned))
    req_headers = dict(HEADERS)
    if headers:
        req_headers.update(headers)
    req = Request(url, headers=req_headers)
    try:
        raw = opener.open(req, timeout=timeout)
        return PinnedResponse(raw)
    except HTTPError as e:
        e.close()
        raise ValueError(f"HTTP {e.code}")


def read_limited(resp, max_bytes):
    chunks = []
    total = 0
    for chunk in resp.iter_content(chunk_size=16384):
        if not chunk:
            continue
        total += len(chunk)
        if total > max_bytes:
            raise ValueError("Response too large")
        chunks.append(chunk)
    return b"".join(chunks)


def read_html(resp, max_bytes=524288):
    chunks = []
    total = 0
    for chunk in resp.iter_content(chunk_size=16384):
        if not chunk:
            continue
        chunks.append(chunk)
        total += len(chunk)
        if total >= max_bytes:
            break
    raw = b"".join(chunks)[:max_bytes]
    ctype = ""
    for k, v in resp.headers.items():
        if k.lower() == "content-type":
            ctype = v.lower()
            break
    encoding = "utf-8"
    m = re.search(r"charset=([^\s;]+)", ctype)
    if m:
        encoding = m.group(1).strip("\"'")
    try:
        return raw.decode(encoding, errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


def header_ci(resp, name):
    target = name.lower()
    for k, v in resp.headers.items():
        if k.lower() == target:
            return v
    return ""


def extract_thumbnail(soup, base_url):
    for attr, key in (("property", "og:image"), ("name", "twitter:image")):
        tag = soup.find("meta", attrs={attr: key})
        if tag and tag.get("content"):
            cand = urljoin(base_url, tag["content"].strip())
            if is_web_url(cand):
                return cand
    for img in soup.find_all("img", src=True):
        src = img["src"].strip()
        if not src or src.startswith("data:"):
            continue
        cand = urljoin(base_url, src)
        if is_web_url(cand):
            return cand
    return ""


def fetch_sitemap(sitemap_url):
    try:
        resp = safe_get(sitemap_url, timeout=30)
        try:
            resp.raise_for_status()
            content = read_limited(resp, 5 * 1024 * 1024)
        finally:
            resp.close()
        if content[:2] == b"\x1f\x8b":
            with gzip.GzipFile(fileobj=io.BytesIO(content)) as gz:
                content = gz.read(25 * 1024 * 1024 + 1)
                if len(content) > 25 * 1024 * 1024:
                    raise ValueError("Sitemap too large")
        root = ET.fromstring(content.strip())
        is_index = root.tag.split("}")[-1] == "sitemapindex"
        items = []
        for entry in root:
            loc = ""
            title = ""
            for elem in entry.iter():
                tag = elem.tag.split("}")[-1]
                if tag == "loc" and elem.text and not loc:
                    loc = elem.text.strip()
                elif tag == "title" and elem.text and not title:
                    title = clean_text(elem.text)
            if loc:
                items.append((loc, title))
        return is_index, items, True
    except Exception:
        return False, [], False


def url_key(url):
    parsed = urlparse(url)
    return norm(parsed.path + (" " + parsed.query if parsed.query else ""))


def parse_sitemap(sitemap_url):
    if time.time() < SITEMAP_CACHE["expires"]:
        return SITEMAP_CACHE["urls"]

    with SITEMAP_LOCK:
        if time.time() < SITEMAP_CACHE["expires"]:
            return SITEMAP_CACHE["urls"]

        urls = {}
        titles = {}
        seen = {sitemap_url}
        pending = [sitemap_url]
        failed = 0

        with ThreadPoolExecutor(max_workers=8) as pool:
            while pending:
                batch, pending = pending, []
                for is_index, items, ok in pool.map(fetch_sitemap, batch):
                    failed += not ok
                    for loc, title in items:
                        if not is_index:
                            urls[loc] = None
                            if title:
                                titles[loc] = title
                        elif loc not in seen:
                            seen.add(loc)
                            pending.append(loc)

        clean_urls = [u for u in urls if not JUNK_URL.search(u)]
        TITLE_CACHE.update(titles)
        SITEMAP_CACHE.update(
            urls=clean_urls,
            titles=titles,
            index={u: url_key(u) for u in clean_urls},
            failed=failed,
            expires=time.time() + (60 if failed else 3600),
        )
        return SITEMAP_CACHE["urls"]


def slug_name(url):
    name = unquote(urlparse(url).path.rstrip("/").split("/")[-1])
    name = re.sub(r"\.(html?|php)$", "", name)
    return clean_text(name.replace("-", " ").replace("_", " ")) or url


def search_urls(query, skip_pages=False, limit=None):
    tokens = [t for t in SPLITTER.split(query.lower()) if t]
    if not tokens:
        return []
    index = SITEMAP_CACHE["index"]
    ranked = []
    for pos, url in enumerate(SITEMAP_CACHE["urls"]):
        if skip_pages and (not urlparse(url).path.strip("/") or SKIP_PAGES.search(url)):
            continue
        key = index.get(url) or url_key(url)
        title = norm(TITLE_CACHE.get(url, ""))
        text = f"{key} {title}"
        if not all(t in text for t in tokens):
            continue
        words = text.split()
        prefix = all(any(w.startswith(t) for w in words) for t in tokens)
        ranked.append((0 if prefix else 1, len(text), pos, url))
    ranked.sort()
    found = [r[3] for r in ranked]
    return found[:limit] if limit else found


def fetch_page_meta(url, max_bytes=262144):
    resp = safe_get(url, timeout=8)
    try:
        if "text/html" in header_ci(resp, "Content-Type").lower():
            soup = BeautifulSoup(read_html(resp, max_bytes), "html.parser")
            if resp.ok:
                if not TITLE_CACHE.get(url) and soup.title and soup.title.string:
                    t = clean_text(soup.title.string)
                    if t:
                        TITLE_CACHE[url] = t
                if url not in THUMB_CACHE:
                    THUMB_CACHE[url] = extract_thumbnail(soup, resp.url)
    finally:
        resp.close()


def page_card(url):
    if not TITLE_CACHE.get(url) or url not in THUMB_CACHE:
        try:
            fetch_page_meta(url)
        except Exception:
            pass
    return {
        "url": url,
        "name": TITLE_CACHE.get(url) or slug_name(url),
        "thumb": THUMB_CACHE.get(url) or None,
    }


def home_videos():
    if HOME_CACHE["items"] and time.time() < HOME_CACHE["expires"]:
        return HOME_CACHE["items"]
    pages = [
        u
        for u in parse_sitemap(SITEMAP_URL)
        if urlparse(u).path.strip("/") and not SKIP_PAGES.search(u)
    ][:HOME_COUNT]
    items = []
    if pages:
        with ThreadPoolExecutor(max_workers=HOME_COUNT) as pool:
            items = list(pool.map(page_card, pages))
    HOME_CACHE["items"] = items
    HOME_CACHE["expires"] = time.time() + 3600 if items else 0
    return items


def extract_verified_links(html, base_url):
    verified_links = set()
    normalized = html.replace("\\/", "/")
    for pat in (
        r'https?://[^\s"\'<>\\]+?/verified/[^\s"\'<>\\]+',
        r'["\'](/verified/[^\s"\'<>\\]+)["\']',
    ):
        for m in re.findall(pat, normalized, re.IGNORECASE):
            verified_links.add(urljoin(base_url, m.strip()))

    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.find_all(True):
        for attr_val in tag.attrs.values():
            val_str = " ".join(attr_val) if isinstance(attr_val, list) else str(attr_val)
            if "/verified/" in val_str:
                for f in re.findall(
                    r'(?:https?://[^\s"\'<>\\]+)?/verified/[^\s"\'<>\\]+',
                    val_str,
                ):
                    verified_links.add(urljoin(base_url, f))
    return sorted(verified_links)


def extract_fallback_media(soup, html, base_url):
    for tag in soup.find_all(["video", "source", "audio"], src=True):
        cand = urljoin(base_url, tag["src"].strip())
        if is_web_url(cand) and cand != base_url:
            return cand
    normalized = html.replace("\\/", "/")
    for pat in (DIRECT_MEDIA_RE, META_VIDEO_RE):
        for m in pat.findall(normalized):
            cand = urljoin(base_url, m.strip())
            if is_web_url(cand) and cand != base_url:
                return cand
    return None


def extract_touch_links(soup, base_url):
    found = []
    seen = set()
    for box in soup.find_all("div", class_="touch"):
        size = ""
        tag = box.find("small") or box.find("span")
        m = SIZE_RE.search(tag.get_text(" ", strip=True)) if tag else None
        if not m:
            m = SIZE_RE.search(box.get_text(" ", strip=True))
        if m:
            size = m.group(1)
        for a in box.find_all("a", href=True):
            href = urljoin(base_url, a["href"].strip()).split("#")[0]
            if not is_web_url(href) or href in seen or JUNK_URL.search(href):
                continue
            seen.add(href)
            text = clean_text(a.get_text(" ", strip=True))
            label = slug_name(href) if (not text or TOUCH_GENERIC.match(text)) else text
            found.append({"href": href, "label": label, "text": text, "size": size})
            if len(found) >= TOUCH_LIMIT:
                return found
    return found


def is_playable_response(resp):
    if resp.status_code >= 400:
        return False
    ctype = header_ci(resp, "Content-Type").lower()
    if "text/html" in ctype or "application/json" in ctype or "text/plain" in ctype:
        return False
    disp = header_ci(resp, "Content-Disposition").lower()
    path = urlparse(resp.url).path.lower()
    return (
        "video/" in ctype
        or "audio/" in ctype
        or "mpegurl" in ctype
        or "octet-stream" in ctype
        or "attachment" in disp
        or path.endswith((".mp4", ".mp3", ".mkv", ".webm", ".m4a", ".m3u8"))
    )


def get_final_cdn_url(url, referer=None):
    req_headers = {"Referer": referer} if referer else {}
    resp = safe_get(url, headers=req_headers, timeout=15)
    try:
        if not is_playable_response(resp):
            return None, ""
        return resp.url, header_ci(resp, "Content-Type").lower()
    finally:
        resp.close()


def resolve_page_or_media(target_url):
    resp = safe_get(target_url, timeout=15)
    try:
        resp.raise_for_status()
        final_url = resp.url
        content_type = header_ci(resp, "Content-Type").lower()
        path = urlparse(final_url).path.lower()

        if is_playable_response(resp):
            is_audio = "audio/" in content_type or path.endswith((".mp3", ".m4a"))
            return {
                "page_url": target_url,
                "media_kind": "audio" if is_audio else "video",
                "stream_url": final_url,
                "title": clean_text(unquote(os.path.basename(urlparse(final_url).path))) or "Resolved Media",
                "thumbnail": None,
                "verified_servers": [target_url] if "/verified/" in path else [],
                "touch_links": [],
                "other_links": [],
            }

        html = read_html(resp, 1048576)
    finally:
        resp.close()

    verified_servers = extract_verified_links(html, final_url)
    raw_soup = BeautifulSoup(html, "html.parser")
    fallback_media = extract_fallback_media(raw_soup, html, final_url)

    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["style", "script", "link"]):
        tag.decompose()

    title = (
        clean_text(soup.title.string)
        if (soup.title and soup.title.string)
        else ""
    ) or final_url

    if title and title != final_url:
        TITLE_CACHE[target_url] = title
        TITLE_CACHE[final_url] = title

    thumbnail = extract_thumbnail(soup, final_url) or None
    THUMB_CACHE[target_url] = thumbnail or ""
    THUMB_CACHE[final_url] = thumbnail or ""

    touch_links = extract_touch_links(soup, final_url)
    touch_hrefs = {t["href"] for t in touch_links}

    base_domain = urlparse(final_url).netloc
    other_links = []
    seen = set()
    for a in soup.find_all("a", href=True):
        u = urljoin(final_url, a["href"]).split("#")[0]
        if (
            is_web_url(u)
            and urlparse(u).netloc == base_domain
            and u not in seen
            and u not in verified_servers
            and u not in touch_hrefs
            and not JUNK_URL.search(u)
        ):
            raw = a.get_text(" ", strip=True)
            text = clean_text(raw)
            if raw and not text:
                continue
            seen.add(u)
            if text and text != u:
                TITLE_CACHE[u] = text
            other_links.append(
                {
                    "href": u,
                    "text": text or u,
                    "thumb": THUMB_CACHE.get(u) or None,
                }
            )

    direct_stream = None
    media_kind = "video"
    for server in verified_servers[:5]:
        try:
            cand, ctype = get_final_cdn_url(server, referer=final_url)
            if cand:
                direct_stream = cand
                if "audio/" in ctype or ".mp3" in cand.lower() or ".m4a" in cand.lower():
                    media_kind = "audio"
                break
        except Exception:
            continue

    if not direct_stream and fallback_media:
        direct_stream = fallback_media
        if any(direct_stream.lower().endswith(ext) for ext in (".mp3", ".m4a")):
            media_kind = "audio"

    return {
        "page_url": target_url,
        "media_kind": media_kind,
        "stream_url": direct_stream,
        "title": title,
        "thumbnail": thumbnail,
        "verified_servers": verified_servers,
        "touch_links": touch_links,
        "other_links": other_links[:40],
    }


def bump_room(room):
    room["version"] = room.get("version", 0) + 1
    ROOM_COND.notify_all()


def ensure_host(room):
    active_pids = set(room["members"].keys())
    if any(u["host"] and u["pid"] in active_pids for u in room["users"].values()):
        return True
    for u in room["users"].values():
        u["host"] = False
    for pid, member in room["members"].items():
        for u in room["users"].values():
            if u["pid"] == pid:
                u["host"] = True
                member["is_host"] = True
                room["host_name"] = u["name"]
                add_message(room, system=True, text=f"{u['name']} is now the host")
                bump_room(room)
                return True
    return False


def cleanup_rooms():
    now = time.time()
    stale = []
    for rid, room in ROOMS.items():
        active_members = {
            pid: m
            for pid, m in room["members"].items()
            if now - m["last_seen"] < 120
        }
        if len(active_members) != len(room["members"]):
            room["members"] = active_members
            bump_room(room)
        if not active_members:
            if now - room["last_active"] > 120:
                stale.append(rid)
            continue
        ensure_host(room)
        if now - room["created_at"] > ROOM_TTL:
            stale.append(rid)
    for rid in stale:
        ROOMS.pop(rid, None)


UI_TEMPLATE = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
    <meta name="color-scheme" content="light">
    <meta name="referrer" content="no-referrer">
    <title>{% if data %}{{ data.title }} - {% endif %}StreamBox</title>
    <script src="https://cdn.jsdelivr.net/npm/hls.js@1.5.20/dist/hls.min.js"></script>
    <style>
        * { box-sizing: border-box; margin: 0; padding: 0; }
        html { -webkit-text-size-adjust: 100%; }
        body { font-family: Roboto, system-ui, -apple-system, "Segoe UI", sans-serif; background: #fff; color: #0f0f0f; min-height: 100dvh; overflow-x: hidden; padding: env(safe-area-inset-top) env(safe-area-inset-right) env(safe-area-inset-bottom) env(safe-area-inset-left); }
        a { text-decoration: none; color: inherit; }
        svg { width: 20px; height: 20px; flex: none; fill: none; stroke: currentColor; stroke-width: 2; stroke-linecap: round; stroke-linejoin: round; }
        :focus-visible { outline: 2px solid #065fd4; outline-offset: 2px; }

        .logo { display: inline-flex; align-items: center; gap: 6px; font-size: 20px; font-weight: 700; letter-spacing: -0.5px; flex: none; }
        .logo svg { width: 30px; height: 30px; fill: #f00; stroke: none; }

        .icon-btn { width: 40px; height: 40px; flex: none; display: inline-grid; place-items: center; border: 0; border-radius: 50%; background: transparent; color: #0f0f0f; cursor: pointer; position: relative; }
        .icon-btn:hover { background: #f2f2f2; }
        .icon-btn.danger { color: #c5221f; }
        .icon-btn.danger:hover { background: #fdecea; }
        .badge { position: absolute; top: 3px; right: 3px; min-width: 16px; height: 16px; padding: 0 4px; border-radius: 8px; background: #0f0f0f; color: #fff; font-size: 10px; font-weight: 700; display: grid; place-items: center; }

        .search-wrap { position: relative; width: 100%; max-width: 600px; min-width: 0; }
        .search { display: flex; width: 100%; min-width: 0; height: 44px; }
        .search input { flex: 1; min-width: 0; padding: 0 18px; font: inherit; font-size: 16px; color: inherit; background: #fff; border: 1px solid #ccc; border-radius: 22px 0 0 22px; outline: none; }
        .search input:focus { border-color: #065fd4; }
        .search button { width: 60px; flex: none; display: grid; place-items: center; background: #f8f8f8; color: #0f0f0f; border: 1px solid #ccc; border-left: 0; border-radius: 0 22px 22px 0; cursor: pointer; }
        .search button:hover { background: #eee; }

        .suggest-box { position: absolute; top: calc(100% + 6px); left: 0; right: 0; background: #fff; border: 1px solid #e0e0e0; border-radius: 16px; box-shadow: 0 8px 24px rgba(0,0,0,0.14); z-index: 35; overflow: hidden; max-height: 420px; overflow-y: auto; text-align: left; }
        .suggest-item { display: flex; align-items: center; gap: 12px; padding: 8px 12px; font-size: 14px; color: #0f0f0f; border-bottom: 1px solid #f4f4f4; }
        .suggest-item:last-child { border-bottom: 0; }
        .suggest-item:hover, .suggest-item.active { background: #f2f2f2; }
        .suggest-media { width: 72px; aspect-ratio: 16 / 9; border-radius: 6px; background: #f2f2f2; display: grid; place-items: center; flex: none; overflow: hidden; }
        .suggest-media img { width: 100%; height: 100%; object-fit: contain; display: block; }
        .suggest-item span { min-width: 0; line-height: 1.35; overflow-wrap: anywhere; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }

        .top-float { position: fixed; top: calc(10px + env(safe-area-inset-top)); left: calc(12px + env(safe-area-inset-left)); z-index: 15; }

        .home { min-height: 100dvh; display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 24px; padding: 0 16px 8vh; }
        .home .logo { font-size: 34px; }
        .home .logo svg { width: 48px; height: 48px; }
        .home .search { height: 48px; }
        .home .search input { border-radius: 24px 0 0 24px; }
        .home .search button { border-radius: 0 24px 24px 0; }
        .videos { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; width: 100%; max-width: 780px; }
        .video-card { min-width: 0; display: flex; flex-direction: column; align-items: center; gap: 8px; padding: 10px; border-radius: 12px; background: #f2f2f2; text-align: center; overflow: hidden; }
        .video-card:hover { background: #e5e5e5; }
        .video-card svg { width: 40px; height: 40px; }
        .video-card img.home-thumb { width: 100%; aspect-ratio: 16 / 9; object-fit: contain; border-radius: 8px; background: #e0e0e0; display: block; }
        .video-card .home-fallback { width: 100%; aspect-ratio: 16 / 9; border-radius: 8px; background: #e0e0e0; display: grid; place-items: center; }
        .video-card span { min-width: 0; max-width: 100%; font-size: 13px; line-height: 1.4; overflow-wrap: anywhere; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
        .btn.active { background: #0f0f0f; color: #fff; }
        .btn.loading { opacity: 0.6; pointer-events: none; }
        [hidden] { display: none !important; }

        header { position: sticky; top: 0; z-index: 10; background: #fff; border-bottom: 1px solid #e5e5e5; padding: 8px 12px; display: flex; align-items: center; gap: 10px; }
        header .search-wrap { margin: 0 auto; }
        header .search { height: 40px; }
        .header-room-actions { display: flex; align-items: center; gap: 4px; margin-left: auto; flex: none; }

        main { width: 100%; max-width: 1100px; margin: 0 auto; padding: 16px; }
        h1 { font-size: 20px; line-height: 1.4; overflow-wrap: anywhere; }
        h2 { font-size: 16px; margin: 24px 0 12px; }

        .player { background: #000; border-radius: 12px; overflow: hidden; margin-bottom: 14px; position: relative; min-height: 200px; }
        video { display: block; width: 100%; aspect-ratio: 16 / 9; max-height: 70vh; object-fit: contain; background: #000; }
        .audio { background: #f2f2f2; padding: 16px; }
        audio { display: block; width: 100%; }
        .sync-pill { position: absolute; top: 10px; right: 10px; z-index: 4; background: rgba(15,15,15,0.78); color: #fff; font-size: 11px; font-weight: 600; padding: 4px 10px; border-radius: 999px; pointer-events: none; }

        .tap-overlay { position: absolute; inset: 0; z-index: 3; display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 10px; background: rgba(0, 0, 0, 0.52); cursor: pointer; color: #fff; font-size: 13px; font-weight: 600; }
        .tap-overlay.floating { position: fixed; z-index: 70; }
        .tap-btn { width: 76px; height: 76px; border: 0; border-radius: 50%; background: rgba(255, 255, 255, 0.96); color: #0f0f0f; display: grid; place-items: center; cursor: pointer; box-shadow: 0 6px 24px rgba(0, 0, 0, 0.35); transition: transform 0.15s ease; }
        .tap-btn:hover { transform: scale(1.06); }
        .tap-btn:focus-visible { outline: 3px solid #fff; outline-offset: 4px; }
        .tap-btn svg { width: 34px; height: 34px; fill: #0f0f0f; stroke: #0f0f0f; margin-left: 4px; }

        .touch-list { display: flex; flex-direction: column; gap: 10px; }
        .touch-link { display: flex; align-items: center; gap: 14px; min-width: 0; padding: 12px 14px; border-radius: 14px; background: #0f0f0f; color: #fff; transition: background 0.15s ease, transform 0.15s ease; -webkit-tap-highlight-color: transparent; outline: none; }
        .touch-link:hover { background: #272727; }
        .touch-link:active { transform: scale(0.99); }
        .touch-link:focus, .touch-link:focus-visible { outline: none; }
        .touch-play { width: 44px; height: 44px; flex: none; border-radius: 50%; background: #fff; display: grid; place-items: center; }
        .touch-play svg { width: 20px; height: 20px; fill: #0f0f0f; stroke: #0f0f0f; margin-left: 2px; }
        .touch-info { flex: 1; min-width: 0; display: flex; flex-direction: column; gap: 2px; }
        .touch-label { font-size: 15px; font-weight: 600; line-height: 1.35; overflow-wrap: anywhere; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
        .touch-sub { font-size: 12px; opacity: 0.7; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
        .touch-size { flex: none; background: rgba(255, 255, 255, 0.16); padding: 4px 10px; border-radius: 999px; font-size: 12px; font-weight: 600; white-space: nowrap; }

        .url { margin-top: 6px; font-size: 13px; color: #606060; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
        .actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 12px; }
        .btn { display: inline-flex; align-items: center; justify-content: center; gap: 8px; max-width: 100%; min-height: 40px; padding: 0 16px; border: 0; border-radius: 20px; background: #f2f2f2; color: #0f0f0f; font: inherit; font-size: 14px; font-weight: 500; cursor: pointer; }
        .btn:hover { background: #e5e5e5; }
        .btn.primary { background: #0f0f0f; color: #fff; }
        .btn.primary:hover { background: #272727; }
        .btn span { min-width: 0; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
        .thumb { display: block; width: 100%; max-width: 340px; height: auto; max-height: 60vh; object-fit: contain; border-radius: 12px; margin: 14px auto 0; }

        .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(min(300px, 100%), 1fr)); gap: 12px; }
        .card { display: flex; align-items: center; gap: 12px; min-width: 0; padding: 10px; border: 1px solid #e5e5e5; border-radius: 12px; }
        .card:hover { background: #f2f2f2; }
        .card-media { width: 128px; aspect-ratio: 16 / 9; border-radius: 8px; background: #f0f0f0; display: grid; place-items: center; flex: none; overflow: hidden; }
        .card-media img { width: 100%; height: 100%; object-fit: contain; display: block; }
        .card span { min-width: 0; font-size: 14px; line-height: 1.45; overflow-wrap: anywhere; display: -webkit-box; -webkit-line-clamp: 3; -webkit-box-orient: vertical; overflow: hidden; }
        .muted { color: #606060; }
        .error { display: flex; gap: 10px; padding: 14px; border-radius: 12px; background: #fdecea; color: #a50e0e; overflow-wrap: anywhere; margin-bottom: 12px; }
        .error div { min-width: 0; }

        .backdrop { position: fixed; inset: 0; background: rgba(0, 0, 0, 0.45); z-index: 40; }
        .drawer { position: fixed; top: 0; left: 0; bottom: 0; width: min(340px, 86vw); background: #fff; z-index: 50; display: flex; flex-direction: column; border-right: 1px solid #e5e5e5; transform: translateX(-100%); transition: transform 0.22s ease; }
        .drawer.open { transform: translateX(0); }
        .drawer-head { display: flex; align-items: center; justify-content: space-between; padding: 12px 14px; border-bottom: 1px solid #e5e5e5; }
        .drawer-head strong { font-size: 16px; }
        .drawer-search { padding: 10px 14px; border-bottom: 1px solid #f0f0f0; }
        .drawer-search input { width: 100%; height: 38px; padding: 0 14px; border: 1px solid #ccc; border-radius: 19px; font: inherit; font-size: 14px; outline: none; }
        .drawer-search input:focus { border-color: #065fd4; }
        .room-list { flex: 1; overflow-y: auto; padding: 10px 14px; display: flex; flex-direction: column; gap: 8px; }
        .room-item { display: flex; align-items: center; gap: 10px; padding: 10px; border: 1px solid #e5e5e5; border-radius: 12px; background: #fff; text-align: left; cursor: pointer; width: 100%; font: inherit; }
        .room-item:hover { background: #f5f5f5; }
        .room-thumb { width: 72px; aspect-ratio: 16 / 9; border-radius: 8px; background: #f2f2f2; display: grid; place-items: center; flex: none; overflow: hidden; }
        .room-thumb img { width: 100%; height: 100%; object-fit: contain; display: block; }
        .room-item-info { flex: 1; min-width: 0; }
        .room-item-title { font-size: 14px; font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
        .room-item-meta { font-size: 12px; color: #606060; margin-top: 2px; display: flex; align-items: center; gap: 6px; }

        .modal-center { position: fixed; inset: 0; z-index: 60; display: grid; place-items: center; padding: 16px; }
        .modal-card { width: 100%; max-width: 380px; background: #fff; border-radius: 16px; padding: 20px; box-shadow: 0 12px 36px rgba(0, 0, 0, 0.2); display: flex; flex-direction: column; gap: 12px; }
        .modal-card h3 { font-size: 18px; overflow-wrap: anywhere; }
        .field { display: flex; flex-direction: column; gap: 5px; }
        .field label { font-size: 12px; font-weight: 600; color: #444; }
        .field input { height: 42px; padding: 0 14px; border: 1px solid #ccc; border-radius: 10px; font: inherit; font-size: 15px; outline: none; }
        .field input:focus { border-color: #065fd4; }
        .modal-foot { display: flex; justify-content: flex-end; gap: 8px; margin-top: 4px; }

        .sheet { position: fixed; left: 0; right: 0; bottom: 0; z-index: 60; background: #fff; border-radius: 18px 18px 0 0; max-height: 72vh; display: flex; flex-direction: column; box-shadow: 0 -8px 30px rgba(0, 0, 0, 0.18); transform: translateY(100%); transition: transform 0.22s ease; padding-bottom: env(safe-area-inset-bottom); }
        .sheet.open { transform: translateY(0); }
        .sheet-handle { width: 38px; height: 4px; border-radius: 2px; background: #ccc; margin: 10px auto 4px; }
        .sheet-head { display: flex; align-items: center; justify-content: space-between; padding: 8px 16px 12px; border-bottom: 1px solid #eee; }
        .sheet-list { overflow-y: auto; padding: 10px 16px 18px; display: flex; flex-direction: column; gap: 8px; }
        .member-row { display: flex; align-items: center; justify-content: space-between; gap: 8px; padding: 10px 12px; border-radius: 10px; background: #f6f6f6; font-size: 14px; }
        .member-name { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
        .member-tags { display: flex; align-items: center; gap: 6px; font-size: 11px; color: #606060; flex: none; }
        .tag-host { background: #0f0f0f; color: #fff; padding: 2px 7px; border-radius: 999px; font-weight: 600; }
        .kick-btn { width: 30px; height: 30px; border: 0; border-radius: 50%; background: #fdecea; color: #c5221f; display: inline-grid; place-items: center; cursor: pointer; }
        .kick-btn:hover { background: #fad2cf; }
        .kick-btn svg { width: 16px; height: 16px; }

        .chat-wrap { margin-top: 14px; border: 1px solid #e5e5e5; border-radius: 14px; display: flex; flex-direction: column; height: 320px; background: #fff; overflow: hidden; }
        .chat-messages { flex: 1; overflow-y: auto; padding: 12px; display: flex; flex-direction: column; gap: 8px; }
        .msg { font-size: 14px; line-height: 1.4; background: #f2f2f2; padding: 8px 12px; border-radius: 12px; align-self: flex-start; max-width: 85%; overflow-wrap: anywhere; }
        .msg.me { background: #0f0f0f; color: #fff; align-self: flex-end; }
        .msg.sys { background: transparent; color: #606060; font-size: 12px; align-self: center; padding: 2px 6px; }
        .msg b { display: block; font-size: 11px; opacity: 0.75; margin-bottom: 2px; }
        .play-link-btn { display: inline-block; margin-left: 8px; padding: 2px 9px; border: 0; border-radius: 999px; background: #065fd4; color: #fff; font: inherit; font-size: 11px; font-weight: 600; cursor: pointer; vertical-align: middle; }
        .chat-bar { display: flex; align-items: center; gap: 6px; padding: 8px; border-top: 1px solid #e5e5e5; background: #fff; }
        .chat-input-box { position: relative; flex: 1; min-width: 0; display: flex; align-items: center; }
        .chat-input-box input { width: 100%; height: 40px; padding: 0 42px 0 14px; border: 1px solid #ccc; border-radius: 20px; font: inherit; font-size: 14px; outline: none; }
        .chat-input-box input:focus { border-color: #065fd4; }
        .av-btn { width: 40px; height: 40px; flex: none; border-radius: 50%; border: 0; background: #f2f2f2; color: #0f0f0f; display: grid; place-items: center; cursor: pointer; }
        .av-btn.on { background: #0f0f0f; color: #fff; }
        .av-btn.off { background: #fdecea; color: #c5221f; }
        .send-btn { position: absolute; right: 4px; width: 32px; height: 32px; border-radius: 50%; border: 0; background: #0f0f0f; color: #fff; display: grid; place-items: center; cursor: pointer; }
        .send-btn:hover { background: #272727; }
        .send-btn svg { width: 16px; height: 16px; }

        @supports (-webkit-touch-callout: none) {
            input { font-size: 16px !important; }
        }

        @media (max-width: 700px) {
            .videos { grid-template-columns: repeat(2, minmax(0, 1fr)); max-width: 420px; }
        }

        @media (max-width: 600px) {
            header { gap: 6px; padding: 8px; }
            header .logo b { display: none; }
            main { padding: 10px; }
            h1 { font-size: 17px; }
            .search button { width: 46px; }
            .actions .btn { flex: 1; }
            .player { border-radius: 0; margin-left: -10px; margin-right: -10px; }
            .chat-wrap { height: 280px; }
            .card-media { width: 104px; }
            .thumb { max-width: 280px; }
            .touch-link { padding: 10px 12px; gap: 12px; }
            .touch-play { width: 40px; height: 40px; }
        }
    </style>
</head>
<body>
    <svg xmlns="http://www.w3.org/2000/svg" style="display:none">
        <symbol id="logo" viewBox="0 0 24 24"><rect x="1" y="4" width="22" height="16" rx="5"/><path d="M10 8.5v7l6-3.5z" fill="#fff"/></symbol>
        <symbol id="menu" viewBox="0 0 24 24"><path d="M4 6h16M4 12h16M4 18h16"/></symbol>
        <symbol id="close" viewBox="0 0 24 24"><path d="M18 6 6 18M6 6l12 12"/></symbol>
        <symbol id="search" viewBox="0 0 24 24"><circle cx="11" cy="11" r="7"/><path d="m20 20-4-4"/></symbol>
        <symbol id="play" viewBox="0 0 24 24"><path d="M7 4.5v15l12-7.5z"/></symbol>
        <symbol id="copy" viewBox="0 0 24 24"><rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V5a1 1 0 0 1 1-1h10"/></symbol>
        <symbol id="download" viewBox="0 0 24 24"><path d="M12 3v12m-5-5 5 5 5-5M4 21h16"/></symbol>
        <symbol id="alert" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M12 7v6m0 4h.01"/></symbol>
        <symbol id="users" viewBox="0 0 24 24"><path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M22 21v-2a4 4 0 0 0-3-3.87M16 3.13a4 4 0 0 1 0 7.75"/></symbol>
        <symbol id="kick" viewBox="0 0 24 24"><path d="M16 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="8.5" cy="7" r="4"/><path d="m17 8 5 5m0-5-5 5"/></symbol>
        <symbol id="share" viewBox="0 0 24 24"><circle cx="18" cy="5" r="3"/><circle cx="6" cy="12" r="3"/><circle cx="18" cy="19" r="3"/><path d="m8.59 13.51 6.83 3.98M15.41 6.51l-6.82 3.98"/></symbol>
        <symbol id="trash" viewBox="0 0 24 24"><path d="M3 6h18M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/></symbol>
        <symbol id="mic" viewBox="0 0 24 24"><rect x="9" y="2" width="6" height="12" rx="3"/><path d="M5 10a7 7 0 0 0 14 0M12 19v3M8 22h8"/></symbol>
        <symbol id="mic-off" viewBox="0 0 24 24"><path d="m2 2 20 20M9 9v3a3 3 0 0 0 5.12 2.12M15 9.34V5a3 3 0 0 0-5.94-.6"/><path d="M17 16.95A7 7 0 0 1 5 12v-2m14 0v2c0 .87-.16 1.71-.46 2.49M12 19v3M8 22h8"/></symbol>
        <symbol id="speaker" viewBox="0 0 24 24"><path d="M11 5 6 9H2v6h4l5 4V5z"/><path d="M15.54 8.46a5 5 0 0 1 0 7.07M19.07 4.93a10 10 0 0 1 0 14.14"/></symbol>
        <symbol id="speaker-off" viewBox="0 0 24 24"><path d="M11 5 6 9H2v6h4l5 4V5zM23 9l-6 6M17 9l6 6"/></symbol>
        <symbol id="send" viewBox="0 0 24 24"><path d="m22 2-7 20-4-9-9-4Z"/><path d="M22 2 11 13"/></symbol>
        <symbol id="lock" viewBox="0 0 24 24"><rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/></symbol>
    </svg>

    {% macro logo() %}
        <a href="/" class="logo" aria-label="StreamBox home"><svg><use href="#logo"/></svg><b>StreamBox</b></a>
    {% endmacro %}

    {% macro searchbar(focus) %}
        <div class="search-wrap" id="searchWrap">
            <form class="search" method="GET" action="/" role="search">
                <input type="search" id="searchInput" name="q" placeholder="Search" aria-label="Search keyword, path or URL" aria-autocomplete="list" aria-controls="suggestBox" aria-expanded="false" value="{{ query }}" autocomplete="off" required {% if focus %}autofocus{% endif %}>
                <button type="submit" aria-label="Search"><svg><use href="#search"/></svg></button>
            </form>
            <div class="suggest-box" id="suggestBox" role="listbox" hidden></div>
        </div>
    {% endmacro %}

    {% macro copybutton() %}
        <button type="button" class="btn" id="copy"><svg><use href="#copy"/></svg><span>Copy link</span></button>
    {% endmacro %}

    <div class="backdrop" id="backdrop" hidden></div>

    <aside class="drawer" id="drawer" aria-label="Rooms Menu">
        <div class="drawer-head">
            <strong>Watch Rooms</strong>
            <button type="button" class="icon-btn" id="closeDrawer" aria-label="Close menu"><svg><use href="#close"/></svg></button>
        </div>
        <div class="drawer-search">
            <input type="search" id="roomSearch" placeholder="Search rooms..." autocomplete="off">
        </div>
        <div class="room-list" id="roomList">
            <p class="muted" style="font-size:13px">Loading rooms...</p>
        </div>
    </aside>

    <div class="modal-center" id="createModal" hidden>
        <form class="modal-card" id="createForm">
            <h3>Create Watch Room</h3>
            <div class="field">
                <label for="createNick">Your Nickname</label>
                <input type="text" id="createNick" maxlength="24" placeholder="Enter nickname" required>
            </div>
            <div class="field">
                <label for="createPass">Password (Optional)</label>
                <input type="password" id="createPass" maxlength="32" placeholder="Leave blank for open room">
            </div>
            <div class="modal-foot">
                <button type="button" class="btn" id="cancelCreate">Cancel</button>
                <button type="submit" class="btn primary">Start Room</button>
            </div>
        </form>
    </div>

    <div class="modal-center" id="joinModal" hidden>
        <form class="modal-card" id="joinForm">
            <h3 id="joinTitle">Join Room</h3>
            <div class="field">
                <label for="joinNick">Your Nickname</label>
                <input type="text" id="joinNick" maxlength="24" placeholder="Enter nickname" required>
            </div>
            <div class="field" id="joinPassField" hidden>
                <label for="joinPass">Room Password</label>
                <input type="password" id="joinPass" maxlength="32" placeholder="Enter room password" required>
            </div>
            <p class="muted" id="joinError" style="color:#c5221f;font-size:13px" hidden></p>
            <div class="modal-foot">
                <button type="button" class="btn" id="cancelJoin">Cancel</button>
                <button type="submit" class="btn primary">Join</button>
            </div>
        </form>
    </div>

    <div class="sheet" id="participantsSheet" aria-label="Participants">
        <div class="sheet-handle"></div>
        <div class="sheet-head">
            <strong id="sheetTitle">Participants (0)</strong>
            <button type="button" class="icon-btn" id="closeSheet" aria-label="Close"><svg><use href="#close"/></svg></button>
        </div>
        <div class="sheet-list" id="participantsList"></div>
    </div>

    <div id="remoteAudios" hidden></div>

    {% if home %}
        <div class="top-float">
            <button type="button" class="icon-btn" id="openDrawer" aria-label="Rooms menu"><svg><use href="#menu"/></svg></button>
        </div>
        <main class="home">
            {{ logo() }}
            {{ searchbar(true) }}
            {% if videos %}
                <nav class="videos" aria-label="Videos">
                    {% for v in videos[:4] %}
                        <a class="video-card" href="/watch?url={{ v.url | urlencode }}" title="{{ v.name }}" data-thumb-url="{{ v.url }}">
                            {% if v.thumb %}
                                <img class="home-thumb" src="{{ v.thumb }}" alt="" referrerpolicy="no-referrer" onerror="this.outerHTML='<div class=&quot;home-fallback&quot;><svg><use href=&quot;#play&quot;/></svg></div>'">
                            {% else %}
                                <div class="home-fallback"><svg><use href="#play"/></svg></div>
                            {% endif %}
                            <span>{{ v.name }}</span>
                        </a>
                    {% endfor %}
                </nav>
            {% else %}
                <p class="muted">Videos could not be loaded from the sitemap.</p>
            {% endif %}
        </main>
    {% else %}
        <header>
            <button type="button" class="icon-btn" id="openDrawer" aria-label="Rooms menu"><svg><use href="#menu"/></svg></button>
            {{ logo() }}
            {{ searchbar(false) }}
            <div class="header-room-actions" id="roomHeaderActions" hidden>
                <button type="button" class="icon-btn" id="openParticipants" aria-label="Participants">
                    <svg><use href="#users"/></svg>
                    <span class="badge" id="memberBadge">1</span>
                </button>
                <button type="button" class="icon-btn" id="shareRoomBtn" aria-label="Share room">
                    <svg><use href="#share"/></svg>
                </button>
                <button type="button" class="icon-btn danger" id="deleteRoomBtn" aria-label="Delete room" hidden>
                    <svg><use href="#trash"/></svg>
                </button>
            </div>
        </header>

        <main>
            {% if error %}
                <div class="error"><svg><use href="#alert"/></svg><div>{{ error }}</div></div>
            {% endif %}

            {% if data %}
                {% if data.stream_url %}
                    <div class="player" id="player">
                        {% if data.media_kind == 'audio' %}
                            <div class="audio"><audio id="mediaEl" controls autoplay referrerpolicy="no-referrer" src="{{ data.stream_url }}"></audio></div>
                        {% else %}
                            <video id="mediaEl" controls autoplay playsinline referrerpolicy="no-referrer" preload="metadata" poster="{{ data.thumbnail or '' }}" src="{{ data.stream_url }}"></video>
                        {% endif %}
                        <span class="sync-pill" id="syncPill" hidden>Synced</span>
                    </div>
                    <h1 id="mediaTitle">{{ data.title }}</h1>
                    <div class="url" id="url" title="{{ data.stream_url }}">{{ data.stream_url }}</div>
                    <div class="actions" id="mediaActions">
                        {{ copybutton() }}
                        <button type="button" class="btn primary" id="openCreateRoom"><svg><use href="#users"/></svg><span>Create Room</span></button>
                        <a class="btn" id="download" href="{{ data.stream_url }}" target="_blank" rel="noreferrer" download><svg><use href="#download"/></svg><span>Download</span></a>
                    </div>
                {% else %}
                    <div class="player" id="player" hidden></div>
                    <h1 id="mediaTitle">{{ data.title }}</h1>
                    {% if data.thumbnail %}<img id="mediaThumb" src="{{ data.thumbnail }}" class="thumb" alt="" referrerpolicy="no-referrer">{% endif %}
                    <div class="actions" id="mediaActions" hidden>
                        {{ copybutton() }}
                        <button type="button" class="btn primary" id="openCreateRoom"><svg><use href="#users"/></svg><span>Create Room</span></button>
                    </div>
                {% endif %}

                <div id="serverOptions" {% if not data.verified_servers %}hidden{% endif %}>
                    <h2 id="serverHeading">Servers ({{ data.verified_servers|length if data.verified_servers else 0 }})</h2>
                    <div class="actions" id="serverList">
                        {% for srv in data.verified_servers %}
                            <a class="btn server{% if loop.first and data.stream_url %} active{% endif %}" data-url="{{ srv }}" data-idx="{{ loop.index0 }}" href="/watch?url={{ srv | urlencode }}" title="{{ srv }}"><svg><use href="#play"/></svg><span>Server {{ loop.index }}</span></a>
                        {% endfor %}
                    </div>
                </div>

                <section class="chat-wrap" id="roomChatSection" hidden>
                    <div class="chat-messages" id="chatMessages"></div>
                    <form class="chat-bar" id="chatForm">
                        <button type="button" class="av-btn off" id="micBtn" aria-label="Toggle Mic" title="Mic Off"><svg><use href="#mic-off"/></svg></button>
                        <button type="button" class="av-btn on" id="speakerBtn" aria-label="Toggle Speaker" title="Speaker On"><svg><use href="#speaker"/></svg></button>
                        <div class="chat-input-box">
                            <input type="text" id="chatInput" placeholder="Message room..." autocomplete="off">
                            <button type="submit" class="send-btn" aria-label="Send"><svg><use href="#send"/></svg></button>
                        </div>
                    </form>
                </section>

                <div id="normalOptions">
                    {% if data.touch_links %}
                        <h2>Links ({{ data.touch_links|length }})</h2>
                        <div class="touch-list" id="touchList">
                            {% for t in data.touch_links %}
                                <a class="touch-link" href="/watch?url={{ t.href | urlencode }}" title="{{ t.href }}">
                                    <span class="touch-play"><svg><use href="#play"/></svg></span>
                                    <span class="touch-info">
                                        <span class="touch-label">{{ t.label }}</span>
                                        {% if t.text and t.text != t.label %}<span class="touch-sub">{{ t.text }}</span>{% endif %}
                                    </span>
                                    {% if t.size %}<span class="touch-size">{{ t.size }}</span>{% endif %}
                                </a>
                            {% endfor %}
                        </div>
                    {% endif %}

                    {% if data.other_links %}
                        <h2>Page links</h2>
                        <div class="grid">
                            {% for link in data.other_links %}
                                <a class="card" href="/watch?url={{ link.href | urlencode }}" title="{{ link.text }}" data-thumb-url="{{ link.href }}">
                                    <div class="card-media">
                                        {% if link.thumb %}
                                            <img src="{{ link.thumb }}" alt="" referrerpolicy="no-referrer" onerror="this.outerHTML='<svg><use href=&quot;#play&quot;/></svg>'">
                                        {% else %}
                                            <svg><use href="#play"/></svg>
                                        {% endif %}
                                    </div>
                                    <span>{{ link.text }}</span>
                                </a>
                            {% endfor %}
                        </div>
                    {% endif %}
                </div>
            {% endif %}

            {% if results is not none %}
                <h2>Results ({{ total }})</h2>
                <p class="muted" style="margin-bottom:12px">Searched {{ indexed }} URLs{% if failed %}. {{ failed }} sitemap files could not be loaded, check the terminal{% endif %}.</p>
                <div class="grid">
                    {% for item in results %}
                        <a class="card" href="/watch?url={{ item.url | urlencode }}" title="{{ item.title }}" data-thumb-url="{{ item.url }}">
                            <div class="card-media">
                                {% if item.thumb %}
                                    <img src="{{ item.thumb }}" alt="" referrerpolicy="no-referrer" onerror="this.outerHTML='<svg><use href=&quot;#play&quot;/></svg>'">
                                {% else %}
                                    <svg><use href="#play"/></svg>
                                {% endif %}
                            </div>
                            <span>{{ item.title }}</span>
                        </a>
                    {% else %}
                        <p class="muted">No results. Try a different keyword.</p>
                    {% endfor %}
                </div>
                {% if pages > 1 %}
                    <div class="actions" style="justify-content:center; align-items:center">
                        {% if page > 1 %}<a class="btn" href="/?{{ nav }}&page={{ page - 1 }}">Previous</a>{% endif %}
                        <span class="muted">{{ page }} / {{ pages }}</span>
                        {% if page < pages %}<a class="btn" href="/?{{ nav }}&page={{ page + 1 }}">Next</a>{% endif %}
                    </div>
                {% endif %}
            {% endif %}
        </main>
    {% endif %}

    <script>
        const PAGE_DATA = {{ data | tojson if data else 'null' }};
        const INIT_ROOM = {{ room_info | tojson if room_info else 'null' }};

        const $ = (id) => document.getElementById(id);
        const player = $("player");
        let latest = 0;
        let hlsInstance = null;
        let loadWatchdog = null;
        let thumbActive = 0;
        const thumbQueue = [];

        function pumpThumbs() {
            while (thumbActive < 4 && thumbQueue.length) {
                const task = thumbQueue.shift();
                thumbActive++;
                Promise.resolve().then(task).catch(() => {}).finally(() => {
                    thumbActive--;
                    pumpThumbs();
                });
            }
        }

        function queueThumb(task) {
            thumbQueue.push(task);
            pumpThumbs();
        }

        function fetchThumb(url) {
            return fetch("/thumb?url=" + encodeURIComponent(url))
                .then((r) => r.json())
                .then((j) => j.thumb || null)
                .catch(() => null);
        }

        function escapeHtml(str) {
            return String(str || "").replace(/[&<>"']/g, (c) => ({
                "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
            }[c]));
        }

        function clearLoadWatchdog() {
            if (loadWatchdog) {
                clearTimeout(loadWatchdog);
                loadWatchdog = null;
            }
        }

        function attachSource(media, src, onFatal) {
            if (!src || !(src.startsWith("http://") || src.startsWith("https://"))) return;
            if (hlsInstance) {
                hlsInstance.destroy();
                hlsInstance = null;
            }
            if (src.includes(".m3u8") && !media.canPlayType("application/vnd.apple.mpegurl") && window.Hls && Hls.isSupported()) {
                const h = new Hls();
                hlsInstance = h;
                h.on(Hls.Events.ERROR, (ev, data) => {
                    if (data && data.fatal && onFatal) {
                        h.destroy();
                        if (hlsInstance === h) hlsInstance = null;
                        onFatal();
                    }
                });
                h.loadSource(src);
                h.attachMedia(media);
            } else {
                media.src = src;
            }
        }

        function getMediaEl() {
            return $("mediaEl");
        }

        function showTapToPlay(err) {
            if (err && err.name && err.name !== "NotAllowedError") return;
            if ($("tapPlay")) return;
            const inPlayer = player && !player.hidden;
            const overlay = document.createElement("div");
            overlay.id = "tapPlay";
            overlay.className = "tap-overlay" + (inPlayer ? "" : " floating");
            const btn = document.createElement("button");
            btn.type = "button";
            btn.className = "tap-btn";
            btn.setAttribute("aria-label", "Play");
            btn.innerHTML = '<svg><use href="#play"/></svg>';
            const label = document.createElement("span");
            label.textContent = "Tap to play";
            overlay.append(btn, label);
            const start = () => {
                const m = getMediaEl();
                if (m) m.play().catch(() => {});
                document.querySelectorAll("#remoteAudios audio").forEach((a) => a.play().catch(() => {}));
                overlay.remove();
            };
            overlay.addEventListener("click", start);
            (inPlayer ? player : document.body).appendChild(overlay);
            btn.focus({ preventScroll: true });
        }

        function renderServerButtons(list, activeIdx) {
            const box = $("serverOptions");
            const listEl = $("serverList");
            const headEl = $("serverHeading");
            if (!box || !listEl || !headEl) return;
            const serversArr = Array.isArray(list) ? list : [];
            if (!serversArr.length) {
                box.hidden = true;
                return;
            }
            headEl.textContent = "Servers (" + serversArr.length + ")";
            listEl.replaceChildren();
            serversArr.forEach((srv, idx) => {
                const a = document.createElement("a");
                a.className = "btn server" + (idx === activeIdx ? " active" : "");
                a.dataset.url = srv;
                a.dataset.idx = String(idx);
                a.href = "/watch?url=" + encodeURIComponent(srv);
                a.title = srv;
                a.innerHTML = '<svg><use href="#play"/></svg><span>Server ' + (idx + 1) + "</span>";
                a.addEventListener("click", async (event) => {
                    event.preventDefault();
                    await selectLocalMirror(idx, true);
                });
                listEl.appendChild(a);
            });
            box.hidden = false;
        }

        function setServerLoading(idx, loading) {
            document.querySelectorAll("#serverList .server").forEach((el) => {
                if (idx === null || Number(el.dataset.idx) === idx) {
                    el.classList.toggle("loading", loading);
                }
            });
        }

        function setActiveServerHighlight(idx) {
            document.querySelectorAll("#serverList .server").forEach((el) => {
                el.classList.toggle("active", Number(el.dataset.idx) === idx);
            });
        }

        function computeSyncTarget() {
            const st = roomState.pendingRemoteState;
            const res = roomState.localResume;
            const fromState = () => {
                if (!st) return null;
                const since = roomState.stateFetchedAt ? (performance.now() - roomState.stateFetchedAt) / 1000 : 0;
                return {
                    time: (st.time || 0) + (st.playing ? (st.age || 0) + since : 0),
                    playing: !!st.playing
                };
            };
            const fromRes = () => {
                if (!res) return null;
                return {
                    time: (res.time || 0) + (res.playing ? (performance.now() - res.at) / 1000 : 0),
                    playing: !!res.playing
                };
            };
            return roomState.isHost ? (fromRes() || fromState()) : (fromState() || fromRes());
        }

        function applySyncAfterLoad(media) {
            if (!media) return;
            let applied = false;
            const doSync = () => {
                if (applied) return;
                applied = true;
                const targetInfo = computeSyncTarget();
                if (targetInfo) {
                    roomState.applyingRemote = true;
                    if (isFinite(targetInfo.time) && targetInfo.time > 0) {
                        try {
                            media.currentTime = targetInfo.time;
                            roomState.lastSeekAt = performance.now();
                        } catch (e) {}
                    }
                    if (targetInfo.playing) {
                        media.play().catch(showTapToPlay);
                    } else {
                        media.pause();
                    }
                    roomState.localResume = null;
                    if (roomState.isHost) {
                        roomState.pendingRemoteState = null;
                    }
                    setTimeout(() => { roomState.applyingRemote = false; }, 600);
                }
                roomState.hostReady = true;
                if (roomState.id && roomState.isHost) {
                    pushHostControl(true);
                }
            };
            if (media.readyState >= 1) {
                doSync();
            } else {
                media.addEventListener("loadedmetadata", doSync, { once: true });
                media.addEventListener("canplay", doSync, { once: true });
            }
        }

        async function selectLocalMirror(idx, isManual) {
            const list = roomState.verifiedServers || (PAGE_DATA && PAGE_DATA.verified_servers) || [];
            if (idx < 0 || idx >= list.length) return false;
            const srvUrl = list[idx];
            if (!srvUrl) return false;

            if (isManual) {
                roomState.manualMirrorSelected = true;
                roomState.triedServers = new Set([idx]);
            } else {
                roomState.triedServers.add(idx);
            }
            roomState.currentServerIdx = idx;
            setActiveServerHighlight(idx);
            setServerLoading(null, true);

            const prevMedia = getMediaEl();
            if (prevMedia && prevMedia.readyState >= 1) {
                roomState.localResume = {
                    time: prevMedia.currentTime || 0,
                    playing: !prevMedia.paused && !prevMedia.ended,
                    at: performance.now()
                };
            }

            const request = ++latest;
            try {
                const res = await fetch("/stream?url=" + encodeURIComponent(srvUrl));
                const data = await res.json();
                if (request !== latest) return false;
                if (res.ok && data.stream_url) {
                    roomState.lastStreamUrl = data.stream_url;
                    play({
                        stream_url: data.stream_url,
                        media_kind: data.media_kind || "video",
                        page_url: srvUrl,
                        verified_servers: list,
                        server_idx: idx
                    });
                    return true;
                }
            } catch (e) {} finally {
                setServerLoading(null, false);
            }

            roomState.lastStreamUrl = srvUrl;
            play({
                stream_url: srvUrl,
                media_kind: (PAGE_DATA && PAGE_DATA.media_kind) || "video",
                page_url: srvUrl,
                verified_servers: list,
                server_idx: idx
            });
            return true;
        }

        async function autoSwitchNextServer(failedMedia) {
            if (failedMedia && failedMedia.dataset.autoSwitched === "1") return;
            if (failedMedia) failedMedia.dataset.autoSwitched = "1";
            clearLoadWatchdog();

            const list = roomState.verifiedServers || (PAGE_DATA && PAGE_DATA.verified_servers) || [];
            if (!list.length) return;

            for (let i = 0; i < list.length; i++) {
                if (!roomState.triedServers.has(i)) {
                    await selectLocalMirror(i, false);
                    return;
                }
            }
        }

        function startLoadWatchdog(media) {
            clearLoadWatchdog();
            if (!media) return;
            loadWatchdog = setTimeout(() => {
                if (getMediaEl() !== media) return;
                if (media.readyState >= 2) return;
                if (roomState.id && !roomState.isHost && roomState.pendingRemoteState && !roomState.pendingRemoteState.playing) {
                    return;
                }
                autoSwitchNextServer(media);
            }, 9000);
        }

        function bindMediaEvents(media) {
            if (!media) return;
            media.addEventListener("error", () => {
                autoSwitchNextServer(media);
            });
            media.addEventListener("loadeddata", () => {
                clearLoadWatchdog();
                roomState.streamHealthy = true;
            });
            media.addEventListener("playing", () => {
                clearLoadWatchdog();
                roomState.streamHealthy = true;
                const tap = $("tapPlay");
                if (tap) tap.remove();
            });
            ["play", "pause", "seeked"].forEach((evt) => {
                media.addEventListener(evt, () => {
                    if (evt === "seeked" && !roomState.isHost) {
                        roomState.applyingRemote = false;
                    }
                    if (roomState.id && roomState.isHost && !roomState.applyingRemote) {
                        pushHostControl(true);
                    }
                });
            });
        }

        function play(data) {
            clearLoadWatchdog();
            if (roomState.isHost) {
                roomState.hostReady = false;
            }
            const thumbEl = $("mediaThumb");
            if (thumbEl) thumbEl.hidden = true;
            roomState.streamHealthy = false;

            const audio = data.media_kind === "audio";
            const media = document.createElement(audio ? "audio" : "video");
            media.id = "mediaEl";
            media.controls = true;
            media.autoplay = true;
            media.setAttribute("playsinline", "");
            media.setAttribute("referrerpolicy", "no-referrer");

            attachSource(media, data.stream_url, () => autoSwitchNextServer(media));

            if (audio) {
                const box = document.createElement("div");
                box.className = "audio";
                box.appendChild(media);
                player.replaceChildren(box);
            } else {
                player.replaceChildren(media);
            }

            const pill = document.createElement("span");
            pill.className = "sync-pill";
            pill.id = "syncPill";
            pill.hidden = !roomState.id;
            pill.textContent = roomState.isHost ? "Hosting" : "Synced";
            player.appendChild(pill);
            player.hidden = false;

            bindMediaEvents(media);
            applySyncAfterLoad(media);
            startLoadWatchdog(media);

            const vServers = data.verified_servers || roomState.verifiedServers || (PAGE_DATA && PAGE_DATA.verified_servers) || [];
            if (vServers.length) {
                roomState.verifiedServers = vServers;
                const activeIdx = typeof data.server_idx === "number" ? data.server_idx : roomState.currentServerIdx;
                renderServerButtons(vServers, activeIdx);
            }

            const mediaActs = $("mediaActions");
            if (mediaActs && !roomState.id) mediaActs.hidden = false;
            const url = $("url");
            const download = $("download");
            if (url) url.textContent = url.title = data.stream_url;
            if (download) download.href = data.stream_url;
            if (PAGE_DATA) {
                PAGE_DATA.stream_url = data.stream_url;
                PAGE_DATA.media_kind = data.media_kind;
                if (data.page_url) PAGE_DATA.page_url = data.page_url;
                if (vServers.length) PAGE_DATA.verified_servers = vServers;
            }
        }

        async function loadNewVideoUrl(targetUrl, shouldBroadcast) {
            if (!targetUrl) return;
            const request = ++latest;
            try {
                const response = await fetch("/stream?url=" + encodeURIComponent(targetUrl));
                const data = await response.json();
                if (request !== latest) return;
                if (!response.ok) throw new Error(data.error || "Could not load stream");

                const nextVideoId = (roomState.videoId || 1) + 1;
                roomState.videoId = nextVideoId;
                roomState.lockedVideoId = nextVideoId;
                roomState.lastStreamUrl = data.stream_url;
                roomState.pageUrl = targetUrl;
                roomState.verifiedServers = data.verified_servers || [];
                roomState.currentServerIdx = 0;
                roomState.triedServers = new Set([0]);
                roomState.manualMirrorSelected = false;
                roomState.pendingRemoteState = null;
                roomState.localResume = { time: 0, playing: true, at: performance.now() };

                play({
                    stream_url: data.stream_url,
                    media_kind: data.media_kind,
                    page_url: targetUrl,
                    verified_servers: roomState.verifiedServers,
                    server_idx: 0
                });

                if (shouldBroadcast && roomState.id && roomState.isHost) {
                    pushHostControl(true);
                }
            } catch (e) {
                alert(e.message || "Could not load stream");
            }
        }

        const copy = $("copy");
        if (copy) {
            copy.addEventListener("click", async () => {
                const link = window.location.href;
                const label = copy.querySelector("span");
                let done = false;
                try {
                    await navigator.clipboard.writeText(link);
                    done = true;
                } catch (e) {
                    const box = document.createElement("textarea");
                    box.value = link;
                    box.readOnly = true;
                    box.style.cssText = "position:fixed;top:0;left:0;opacity:0";
                    document.body.appendChild(box);
                    box.select();
                    box.setSelectionRange(0, link.length);
                    done = document.execCommand("copy");
                    box.remove();
                }
                if (done) {
                    label.textContent = "Copied";
                    setTimeout(() => (label.textContent = "Copy link"), 1500);
                } else {
                    prompt("Copy link:", link);
                }
            });
        }

        document.querySelectorAll("#serverList .server").forEach((button) => {
            button.addEventListener("click", async (event) => {
                event.preventDefault();
                const idx = Number(button.dataset.idx || "0");
                await selectLocalMirror(idx, true);
            });
        });

        (function initTouchLinks() {
            const list = $("touchList");
            if (!list) return;
            const links = Array.from(list.querySelectorAll(".touch-link"));
            if (!links.length) return;
            list.addEventListener("keydown", (e) => {
                if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
                const idx = links.indexOf(document.activeElement);
                if (idx < 0) return;
                e.preventDefault();
                const next = e.key === "ArrowDown" ? Math.min(idx + 1, links.length - 1) : Math.max(idx - 1, 0);
                links[next].focus();
            });
            if (!INIT_ROOM && !$("tapPlay")) {
                links[0].focus({ preventScroll: true });
            }
        })();

        (function initLazyThumbnails() {
            const cards = document.querySelectorAll("[data-thumb-url]");
            if (!cards.length) return;
            const loadThumb = (card) => {
                const target = card.dataset.thumbUrl;
                if (!target || card.querySelector("img")) return;
                queueThumb(async () => {
                    const thumb = await fetchThumb(target);
                    if (!thumb) return;
                    const img = document.createElement("img");
                    img.src = thumb;
                    img.alt = "";
                    img.setAttribute("referrerpolicy", "no-referrer");
                    if (card.classList.contains("video-card")) {
                        img.className = "home-thumb";
                        img.onerror = () => { img.outerHTML = '<div class="home-fallback"><svg><use href="#play"/></svg></div>'; };
                        const oldBox = card.querySelector(".home-fallback, svg");
                        if (oldBox) oldBox.replaceWith(img);
                    } else {
                        const holder = card.querySelector(".card-media");
                        if (!holder) return;
                        img.onerror = () => { holder.innerHTML = '<svg><use href="#play"/></svg>'; };
                        holder.replaceChildren(img);
                    }
                });
            };

            if ("IntersectionObserver" in window) {
                const obs = new IntersectionObserver((entries) => {
                    entries.forEach((entry) => {
                        if (entry.isIntersecting) {
                            obs.unobserve(entry.target);
                            loadThumb(entry.target);
                        }
                    });
                }, { rootMargin: "150px" });
                cards.forEach((c) => {
                    if (!c.querySelector("img")) obs.observe(c);
                });
            } else {
                cards.forEach(loadThumb);
            }
        })();

        (function initSearchSuggest() {
            const input = $("searchInput");
            const box = $("suggestBox");
            const wrap = $("searchWrap");
            if (!input || !box || !wrap) return;

            let timer = null;
            let seq = 0;
            let activeIdx = -1;
            let controller = null;
            let lastQuery = "";

            function isUrlLike(q) {
                return q.startsWith("http://") || q.startsWith("https://") || q.startsWith("/");
            }

            function hideBox() {
                box.hidden = true;
                activeIdx = -1;
                input.setAttribute("aria-expanded", "false");
            }

            function setActive(idx) {
                const items = box.querySelectorAll(".suggest-item");
                activeIdx = idx;
                items.forEach((el, i) => {
                    const on = i === idx;
                    el.classList.toggle("active", on);
                    el.setAttribute("aria-selected", on ? "true" : "false");
                    if (on) el.scrollIntoView({ block: "nearest" });
                });
            }

            function renderSuggest(items) {
                if (!items.length) {
                    box.replaceChildren();
                    hideBox();
                    return;
                }
                box.replaceChildren();
                activeIdx = -1;
                items.forEach((item) => {
                    const a = document.createElement("a");
                    a.className = "suggest-item";
                    a.setAttribute("role", "option");
                    a.href = "/watch?url=" + encodeURIComponent(item.url);
                    a.title = item.title;
                    const media = document.createElement("div");
                    media.className = "suggest-media";
                    const showFallback = () => { media.innerHTML = '<svg><use href="#play"/></svg>'; };
                    const showImage = (src) => {
                        const img = document.createElement("img");
                        img.alt = "";
                        img.setAttribute("referrerpolicy", "no-referrer");
                        img.onerror = showFallback;
                        img.src = src;
                        media.replaceChildren(img);
                    };
                    if (item.thumb) {
                        showImage(item.thumb);
                    } else {
                        showFallback();
                        queueThumb(async () => {
                            const thumb = await fetchThumb(item.url);
                            if (thumb && a.isConnected) showImage(thumb);
                        });
                    }
                    const span = document.createElement("span");
                    span.textContent = item.title;
                    a.append(media, span);
                    box.appendChild(a);
                });
                box.hidden = false;
                input.setAttribute("aria-expanded", "true");
            }

            async function runSuggest(q) {
                if (controller) controller.abort();
                controller = new AbortController();
                const cur = ++seq;
                try {
                    const res = await fetch("/api/suggest?q=" + encodeURIComponent(q), { signal: controller.signal });
                    const data = await res.json();
                    if (cur !== seq || input.value.trim() !== q) return;
                    lastQuery = q;
                    renderSuggest(data.items || []);
                } catch (e) {}
            }

            input.addEventListener("input", () => {
                clearTimeout(timer);
                const q = input.value.trim();
                if (q.length < 2 || isUrlLike(q)) {
                    seq++;
                    if (controller) controller.abort();
                    hideBox();
                    return;
                }
                timer = setTimeout(() => runSuggest(q), 150);
            });

            input.addEventListener("focus", () => {
                const q = input.value.trim();
                if (q.length >= 2 && !isUrlLike(q) && box.children.length && q === lastQuery) {
                    box.hidden = false;
                    input.setAttribute("aria-expanded", "true");
                }
            });

            input.addEventListener("keydown", (e) => {
                if (e.key === "Escape") {
                    hideBox();
                    return;
                }
                if (box.hidden) return;
                const items = box.querySelectorAll(".suggest-item");
                if (!items.length) return;
                if (e.key === "ArrowDown") {
                    e.preventDefault();
                    setActive((activeIdx + 1) % items.length);
                } else if (e.key === "ArrowUp") {
                    e.preventDefault();
                    setActive((activeIdx - 1 + items.length) % items.length);
                } else if (e.key === "Enter" && activeIdx >= 0) {
                    e.preventDefault();
                    window.location.href = items[activeIdx].href;
                }
            });

            box.addEventListener("mousedown", (e) => e.preventDefault());

            input.form.addEventListener("submit", () => {
                clearTimeout(timer);
                seq++;
                if (controller) controller.abort();
                hideBox();
            });

            document.addEventListener("click", (e) => {
                if (!wrap.contains(e.target)) hideBox();
            });
        })();

        const backdrop = $("backdrop");
        const drawer = $("drawer");
        const roomSearch = $("roomSearch");
        const roomListEl = $("roomList");
        const createModal = $("createModal");
        const joinModal = $("joinModal");
        const participantsSheet = $("participantsSheet");

        let cachedRooms = [];
        let pendingJoinRoom = null;

        const roomState = {
            id: null,
            peerId: "",
            token: "",
            hostReady: false,
            nick: localStorage.getItem("sb_nick") || "",
            isHost: false,
            lastMsgId: 0,
            lastSigId: 0,
            syncTimer: null,
            eventSource: null,
            syncing: false,
            micOn: false,
            speakerOn: true,
            localStream: null,
            peers: {},
            outboxSignals: [],
            outboxMsgs: [],
            lastStreamUrl: PAGE_DATA ? PAGE_DATA.stream_url : null,
            pageUrl: PAGE_DATA ? PAGE_DATA.page_url : null,
            verifiedServers: PAGE_DATA ? (PAGE_DATA.verified_servers || []) : [],
            videoId: 1,
            lockedVideoId: 0,
            currentServerIdx: 0,
            triedServers: new Set([0]),
            manualMirrorSelected: false,
            streamHealthy: false,
            localResume: null,
            applyingRemote: false,
            lastSeekAt: 0,
            pendingRemoteState: null,
            stateFetchedAt: 0
        };

        (function initInitialMedia() {
            const m = getMediaEl();
            if (m && PAGE_DATA && PAGE_DATA.stream_url) {
                attachSource(m, PAGE_DATA.stream_url, () => autoSwitchNextServer(m));
                bindMediaEvents(m);
                startLoadWatchdog(m);
                m.play().catch(showTapToPlay);
            }
        })();

        function closeAllOverlays() {
            drawer.classList.remove("open");
            participantsSheet.classList.remove("open");
            createModal.hidden = true;
            joinModal.hidden = true;
            backdrop.hidden = true;
        }

        backdrop.addEventListener("click", closeAllOverlays);

        if ($("openDrawer")) {
            $("openDrawer").addEventListener("click", () => {
                closeAllOverlays();
                backdrop.hidden = false;
                drawer.classList.add("open");
                loadRooms();
            });
        }
        if ($("closeDrawer")) $("closeDrawer").addEventListener("click", closeAllOverlays);

        async function loadRooms() {
            try {
                const res = await fetch("/api/rooms");
                const json = await res.json();
                cachedRooms = json.rooms || [];
                renderRoomList();
            } catch (e) {
                roomListEl.innerHTML = '<p class="muted" style="font-size:13px">Could not load rooms.</p>';
            }
        }

        function renderRoomList() {
            const q = (roomSearch.value || "").trim().toLowerCase();
            const filtered = cachedRooms.filter((r) =>
                r.title.toLowerCase().includes(q) || r.host_name.toLowerCase().includes(q)
            );
            if (!filtered.length) {
                roomListEl.innerHTML = '<p class="muted" style="font-size:13px">No active rooms found.</p>';
                return;
            }
            roomListEl.replaceChildren();
            filtered.forEach((r) => {
                const btn = document.createElement("button");
                btn.type = "button";
                btn.className = "room-item";
                const thumbHtml = r.thumbnail
                    ? `<img src="${escapeHtml(r.thumbnail)}" alt="" referrerpolicy="no-referrer" onerror="this.outerHTML='<svg><use href=&quot;#play&quot;/></svg>'">`
                    : '<svg><use href="#play"/></svg>';
                btn.innerHTML = `
                    <div class="room-thumb">${thumbHtml}</div>
                    <div class="room-item-info">
                        <div class="room-item-title">${escapeHtml(r.title)}</div>
                        <div class="room-item-meta">
                            <span>Host: ${escapeHtml(r.host_name)}</span>
                            <span>• ${r.count} watching</span>
                            ${r.has_password ? '<svg style="width:12px;height:12px"><use href="#lock"/></svg>' : ''}
                        </div>
                    </div>
                `;
                btn.addEventListener("click", () => {
                    if (!PAGE_DATA) {
                        window.location.href = "/watch?room=" + encodeURIComponent(r.id);
                        return;
                    }
                    openJoinModal(r);
                });
                roomListEl.appendChild(btn);
            });
        }

        roomSearch.addEventListener("input", renderRoomList);

        if ($("openCreateRoom")) {
            $("openCreateRoom").addEventListener("click", () => {
                closeAllOverlays();
                $("createNick").value = roomState.nick;
                $("createPass").value = "";
                backdrop.hidden = false;
                createModal.hidden = false;
                $("createNick").focus();
            });
        }

        if ($("cancelCreate")) $("cancelCreate").addEventListener("click", closeAllOverlays);

        if ($("createForm")) {
            $("createForm").addEventListener("submit", async (e) => {
                e.preventDefault();
                const nick = $("createNick").value.trim();
                const password = $("createPass").value;
                if (!nick) return;
                roomState.nick = nick;
                localStorage.setItem("sb_nick", nick);

                const m = getMediaEl();
                const actuallyPlaying = m ? (!m.paused && !m.ended) : true;
                try {
                    const res = await fetch("/api/rooms", {
                        method: "POST",
                        headers: { "Content-Type": "application/json" },
                        body: JSON.stringify({
                            title: PAGE_DATA ? PAGE_DATA.title : "Watch Room",
                            page_url: PAGE_DATA ? PAGE_DATA.page_url : null,
                            stream_url: roomState.lastStreamUrl || (PAGE_DATA ? PAGE_DATA.stream_url : null),
                            verified_servers: roomState.verifiedServers || (PAGE_DATA ? PAGE_DATA.verified_servers : []),
                            video_id: 1,
                            media_kind: PAGE_DATA ? PAGE_DATA.media_kind : "video",
                            thumbnail: PAGE_DATA ? PAGE_DATA.thumbnail : null,
                            host_name: nick,
                            password: password,
                            playing: actuallyPlaying,
                            time: m && m.readyState >= 1 ? m.currentTime : 0
                        })
                    });
                    const data = await res.json();
                    if (res.ok) {
                        closeAllOverlays();
                        enterRoom(data, true);
                    } else {
                        alert(data.error || "Could not create room");
                    }
                } catch (err) {
                    alert("Could not create room");
                }
            });
        }

        function openJoinModal(roomObj) {
            closeAllOverlays();
            pendingJoinRoom = roomObj;
            $("joinTitle").textContent = "Join: " + roomObj.title;
            $("joinNick").value = roomState.nick;
            const passInput = $("joinPass");
            passInput.value = "";
            $("joinPassField").hidden = !roomObj.has_password;
            passInput.required = !!roomObj.has_password;
            $("joinError").hidden = true;
            backdrop.hidden = false;
            joinModal.hidden = false;
            $("joinNick").focus();
        }

        if ($("cancelJoin")) $("cancelJoin").addEventListener("click", closeAllOverlays);

        function savedToken(id) {
            try { return sessionStorage.getItem("sb_room_" + id) || ""; } catch (e) { return ""; }
        }

        async function joinRoom(id, name, password) {
            try {
                if (roomState.id && roomState.id !== id) {
                    await fetch("/api/rooms/" + encodeURIComponent(roomState.id) + "/leave", {
                        method: "POST",
                        headers: { "Content-Type": "application/json" },
                        body: JSON.stringify({ token: roomState.token })
                    }).catch(() => {});
                    cleanupPeers();
                }
                const res = await fetch("/api/rooms/" + encodeURIComponent(id) + "/join", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ token: savedToken(id), name, password })
                });
                const data = await res.json();
                if (!res.ok) return data.error || "Failed to join room";
                closeAllOverlays();
                enterRoom(data, false);
                return "";
            } catch (e) {
                return "Failed to join room";
            }
        }

        if ($("joinForm")) {
            $("joinForm").addEventListener("submit", async (e) => {
                e.preventDefault();
                if (!pendingJoinRoom) return;
                const nick = $("joinNick").value.trim();
                if (!nick) return;
                roomState.nick = nick;
                localStorage.setItem("sb_nick", nick);
                const message = await joinRoom(pendingJoinRoom.id, nick, $("joinPass").value);
                const err = $("joinError");
                err.textContent = message;
                err.hidden = !message;
            });
        }

        function loadGuestVideoFromState(state) {
            roomState.pendingRemoteState = state;
            roomState.stateFetchedAt = performance.now();
            if (state.page_url) roomState.pageUrl = state.page_url;
            if (Array.isArray(state.verified_servers)) {
                roomState.verifiedServers = state.verified_servers;
            }
            const vid = state.video_id || 1;
            roomState.videoId = vid;
            roomState.lockedVideoId = vid;
            roomState.triedServers = new Set([0]);
            roomState.manualMirrorSelected = false;
            roomState.currentServerIdx = 0;

            const initialUrl = state.stream_url || (roomState.verifiedServers && roomState.verifiedServers[0]);
            if (!initialUrl) {
                roomState.hostReady = true;
                return;
            }
            roomState.lastStreamUrl = initialUrl;
            play({
                stream_url: initialUrl,
                media_kind: state.media_kind || "video",
                page_url: state.page_url,
                verified_servers: roomState.verifiedServers,
                server_idx: 0
            });
        }

        function updateRoomRoleUI() {
            const thumbEl = $("mediaThumb");
            if (thumbEl) thumbEl.hidden = true;
            $("roomHeaderActions").hidden = false;
            $("deleteRoomBtn").hidden = !roomState.isHost;
            const normalOpts = $("normalOptions");
            if (normalOpts) normalOpts.hidden = true;
            const mediaActs = $("mediaActions");
            if (mediaActs) mediaActs.hidden = true;
            const chatSec = $("roomChatSection");
            if (chatSec) chatSec.hidden = false;
            const pill = $("syncPill");
            if (pill) {
                pill.hidden = false;
                pill.textContent = roomState.isHost ? "Hosting" : "Synced";
            }
            if (roomState.verifiedServers && roomState.verifiedServers.length) {
                renderServerButtons(roomState.verifiedServers, roomState.currentServerIdx);
            }
        }

        function startEventStream() {
            if (roomState.eventSource) {
                try { roomState.eventSource.close(); } catch (e) {}
                roomState.eventSource = null;
            }
            if (!roomState.id || !roomState.token || !window.EventSource) return;
            const es = new EventSource(
                "/api/rooms/" + encodeURIComponent(roomState.id) + "/events?token=" + encodeURIComponent(roomState.token)
            );
            roomState.eventSource = es;
            es.onmessage = () => {
                syncRoomTick();
            };
            es.onerror = () => {
                if (es.readyState === EventSource.CLOSED) {
                    roomState.eventSource = null;
                }
            };
        }

        function enterRoom(data, created) {
            const room = data.room;
            const isHost = data.is_host;
            roomState.token = data.token;
            roomState.peerId = data.peer_id;
            roomState.hostReady = created;
            try { sessionStorage.setItem("sb_room_" + room.id, data.token); } catch (e) {}
            roomState.id = room.id;
            roomState.isHost = isHost;
            roomState.lastMsgId = 0;
            roomState.lastSigId = 0;
            roomState.lastSeekAt = 0;
            if (room.state) {
                if (room.state.page_url) roomState.pageUrl = room.state.page_url;
                if (Array.isArray(room.state.verified_servers) && room.state.verified_servers.length) {
                    roomState.verifiedServers = room.state.verified_servers;
                }
                roomState.videoId = room.state.video_id || 1;
            }

            const urlObj = new URL(window.location.href);
            urlObj.searchParams.set("room", room.id);
            history.replaceState(null, "", urlObj.toString());

            updateRoomRoleUI();
            const titleEl = $("mediaTitle");
            if (titleEl && room.title) titleEl.textContent = room.title;

            if (!created) {
                loadGuestVideoFromState(room.state);
            } else {
                roomState.lockedVideoId = roomState.videoId;
            }

            updateMembersUI(room.members || {});
            renderMessages(room.messages || []);

            if (roomState.syncTimer) clearInterval(roomState.syncTimer);
            roomState.syncTimer = setInterval(syncRoomTick, 1200);
            startEventStream();
            syncRoomTick();
        }

        function cleanupPeers() {
            Object.values(roomState.peers).forEach((pc) => {
                try { pc.close(); } catch (e) {}
            });
            roomState.peers = {};
            roomState.outboxSignals = [];
            $("remoteAudios").replaceChildren();
        }

        function releaseLocalMic() {
            if (roomState.localStream) {
                roomState.localStream.getTracks().forEach((t) => {
                    try { t.stop(); } catch (e) {}
                });
                roomState.localStream = null;
            }
            Object.values(roomState.peers).forEach(stopMic);
            roomState.micOn = false;
        }

        function exitRoomLocal(alertMsg) {
            if (roomState.syncTimer) clearInterval(roomState.syncTimer);
            if (roomState.eventSource) {
                try { roomState.eventSource.close(); } catch (e) {}
                roomState.eventSource = null;
            }
            const oldId = roomState.id;
            if (oldId) {
                try { sessionStorage.removeItem("sb_room_" + oldId); } catch (e) {}
            }
            roomState.id = null;
            roomState.isHost = false;
            releaseLocalMic();
            cleanupPeers();
            updateAvButtons();

            const urlObj = new URL(window.location.href);
            urlObj.searchParams.delete("room");
            history.replaceState(null, "", urlObj.toString());

            $("roomHeaderActions").hidden = true;
            const normalOpts = $("normalOptions");
            if (normalOpts) normalOpts.hidden = false;
            const mediaActs = $("mediaActions");
            if (mediaActs) mediaActs.hidden = !(PAGE_DATA && PAGE_DATA.stream_url);
            const chatSec = $("roomChatSection");
            if (chatSec) chatSec.hidden = true;
            const pill = $("syncPill");
            if (pill) pill.hidden = true;
            const tap = $("tapPlay");
            if (tap) tap.remove();

            if (alertMsg) alert(alertMsg);
            if (INIT_ROOM) window.location.href = "/";
        }

        function currentHostState() {
            const m = getMediaEl();
            if (m && m.readyState < 1) return null;
            const actuallyPlaying = m ? (!m.paused && !m.ended) : true;
            return {
                playing: actuallyPlaying,
                time: m ? m.currentTime : 0,
                stream_url: roomState.lastStreamUrl || (PAGE_DATA ? PAGE_DATA.stream_url : null),
                page_url: roomState.pageUrl || (PAGE_DATA ? PAGE_DATA.page_url : null),
                verified_servers: roomState.verifiedServers || (PAGE_DATA ? PAGE_DATA.verified_servers : []),
                video_id: roomState.videoId || 1,
                media_kind: PAGE_DATA ? PAGE_DATA.media_kind : "video",
                thumbnail: PAGE_DATA ? PAGE_DATA.thumbnail : null
            };
        }

        function pushHostControl(force) {
            if (!roomState.id || !roomState.isHost || !roomState.hostReady) return;
            const hs = force ? currentHostState() : null;
            if (force && !hs) return;
            fetch("/api/rooms/" + encodeURIComponent(roomState.id) + "/sync", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    token: roomState.token,
                    mic: roomState.micOn,
                    last_msg_id: roomState.lastMsgId,
                    last_sig_id: roomState.lastSigId,
                    host_state: hs
                })
            }).catch(() => {});
        }

        async function syncRoomTick() {
            if (!roomState.id || roomState.syncing) return;
            roomState.syncing = true;
            const msgsToSend = roomState.outboxMsgs.splice(0);
            const sigsToSend = roomState.outboxSignals.splice(0);
            const hs = roomState.isHost && roomState.hostReady ? currentHostState() : null;

            try {
                const res = await fetch("/api/rooms/" + encodeURIComponent(roomState.id) + "/sync", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({
                        token: roomState.token,
                        mic: roomState.micOn,
                        last_msg_id: roomState.lastMsgId,
                        last_sig_id: roomState.lastSigId,
                        messages: msgsToSend,
                        signals: sigsToSend,
                        host_state: hs
                    })
                });
                const data = await res.json();
                if (data.kicked) {
                    exitRoomLocal("You were removed from the room by the host.");
                    return;
                }
                if (data.deleted || res.status === 404) {
                    exitRoomLocal("Room was closed by the host.");
                    return;
                }
                if (res.status === 403) {
                    exitRoomLocal("Your room session has expired.");
                    return;
                }
                if (!res.ok) {
                    roomState.outboxMsgs.unshift(...msgsToSend);
                    roomState.outboxSignals.unshift(...sigsToSend);
                    return;
                }

                updateMembersUI(data.members || {});
                renderMessages(data.messages || []);
                await handleIncomingSignals(data.signals || []);

                if (!roomState.isHost && data.state) {
                    applyRemotePlayback(data.state);
                }
            } catch (e) {
                roomState.outboxMsgs.unshift(...msgsToSend);
                roomState.outboxSignals.unshift(...sigsToSend);
            } finally {
                roomState.syncing = false;
            }
        }

        function applyRemotePlayback(state) {
            roomState.pendingRemoteState = state;
            roomState.stateFetchedAt = performance.now();
            if (state.page_url) roomState.pageUrl = state.page_url;
            if (Array.isArray(state.verified_servers) && state.verified_servers.length) {
                const prevLen = (roomState.verifiedServers || []).length;
                roomState.verifiedServers = state.verified_servers;
                if (!prevLen) {
                    renderServerButtons(roomState.verifiedServers, roomState.currentServerIdx);
                }
            }

            const incomingVideoId = state.video_id || 1;
            if (incomingVideoId !== roomState.lockedVideoId) {
                loadGuestVideoFromState(state);
                return;
            }

            if (!roomState.streamHealthy && !roomState.manualMirrorSelected && state.stream_url && state.stream_url !== roomState.lastStreamUrl) {
                roomState.lastStreamUrl = state.stream_url;
                play({
                    stream_url: state.stream_url,
                    media_kind: state.media_kind || "video",
                    page_url: state.page_url,
                    verified_servers: roomState.verifiedServers,
                    server_idx: roomState.currentServerIdx
                });
                return;
            }

            const m = getMediaEl();
            if (!m) return;

            if (state.playing && m.paused) {
                m.play().catch(showTapToPlay);
            } else if (!state.playing && !m.paused) {
                m.playbackRate = 1.0;
                m.pause();
            }

            if (m.readyState < 2) return;

            roomState.applyingRemote = true;
            const elapsed = state.playing ? Math.max(0, state.age || 0) : 0;
            const targetTime = (state.time || 0) + elapsed;
            const curTime = m.currentTime || 0;
            const diff = targetTime - curTime;
            const absDiff = Math.abs(diff);
            const now = performance.now();

            if (!m.seeking && isFinite(targetTime)) {
                if (absDiff > 2.5 && (now - roomState.lastSeekAt > 5000 || !state.playing)) {
                    try {
                        m.currentTime = targetTime;
                        roomState.lastSeekAt = now;
                        m.playbackRate = 1.0;
                    } catch (e) {}
                } else if (state.playing && absDiff > 0.6 && absDiff <= 2.5) {
                    m.playbackRate = diff > 0 ? 1.05 : 0.95;
                } else if (m.playbackRate !== 1.0) {
                    m.playbackRate = 1.0;
                }
            }

            setTimeout(() => { roomState.applyingRemote = false; }, 500);
        }

        async function kickMember(targetPid) {
            if (!roomState.id || !roomState.isHost) return;
            try {
                const res = await fetch("/api/rooms/" + encodeURIComponent(roomState.id) + "/kick", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ token: roomState.token, target_pid: targetPid })
                });
                if (res.ok) syncRoomTick();
            } catch (e) {}
        }

        function updateMembersUI(members) {
            const entries = Object.entries(members);
            const me = members[roomState.peerId];
            if (me && !!me.is_host !== roomState.isHost) {
                roomState.isHost = !!me.is_host;
                roomState.hostReady = !!me.is_host;
                if (me.is_host) roomState.pendingRemoteState = null;
                updateRoomRoleUI();
            }

            $("memberBadge").textContent = entries.length;
            $("sheetTitle").textContent = "Participants (" + entries.length + ")";

            const list = $("participantsList");
            list.replaceChildren();
            entries.forEach(([pid, info]) => {
                const row = document.createElement("div");
                row.className = "member-row";
                const canKick = roomState.isHost && pid !== roomState.peerId;
                row.innerHTML = `
                    <span class="member-name">${escapeHtml(info.name)} ${pid === roomState.peerId ? "(You)" : ""}</span>
                    <div class="member-tags">
                        ${info.mic ? '<span>Mic On</span>' : '<span>Muted</span>'}
                        ${info.is_host ? '<span class="tag-host">Host</span>' : ''}
                        ${canKick ? '<button type="button" class="kick-btn" aria-label="Kick" title="Kick"><svg><use href="#kick"/></svg></button>' : ''}
                    </div>
                `;
                if (canKick) {
                    row.querySelector(".kick-btn").addEventListener("click", () => kickMember(pid));
                }
                list.appendChild(row);

                if (pid !== roomState.peerId && !roomState.peers[pid] && roomState.peerId < pid) {
                    createPeerConnection(pid, true);
                }
            });

            Object.keys(roomState.peers).forEach((pid) => {
                if (!members[pid]) {
                    try { roomState.peers[pid].close(); } catch (e) {}
                    delete roomState.peers[pid];
                    const a = $("audio_" + pid);
                    if (a) a.remove();
                }
            });
        }

        function extractFirstUrl(text) {
            const m = String(text || "").match(/https?:\/\/[^\s<>"']+/i);
            return m ? m[0].replace(/[),.;!?]+$/, "") : null;
        }

        function renderMessages(msgs) {
            if (!msgs.length) return;
            const box = $("chatMessages");
            msgs.forEach((m) => {
                if (m.id <= roomState.lastMsgId) return;
                roomState.lastMsgId = m.id;
                const div = document.createElement("div");
                if (m.system) {
                    div.className = "msg sys";
                    div.textContent = m.text;
                } else {
                    div.className = "msg" + (m.peer_id === roomState.peerId ? " me" : "");
                    div.innerHTML = `<b>${escapeHtml(m.name)}</b><span>${escapeHtml(m.text)}</span>`;
                    const foundUrl = extractFirstUrl(m.text);
                    if (foundUrl && roomState.isHost) {
                        const pBtn = document.createElement("button");
                        pBtn.type = "button";
                        pBtn.className = "play-link-btn";
                        pBtn.textContent = "Play";
                        pBtn.addEventListener("click", () => loadNewVideoUrl(foundUrl, true));
                        div.appendChild(pBtn);
                    }
                }
                box.appendChild(div);
            });
            box.scrollTop = box.scrollHeight;
        }

        if ($("chatForm")) {
            $("chatForm").addEventListener("submit", (e) => {
                e.preventDefault();
                const input = $("chatInput");
                const text = input.value.trim();
                if (!text || !roomState.id) return;
                input.value = "";
                roomState.outboxMsgs.push(text);
                syncRoomTick();
            });
        }

        const micBtn = $("micBtn");
        const speakerBtn = $("speakerBtn");

        function updateAvButtons() {
            if (!micBtn || !speakerBtn) return;
            micBtn.className = "av-btn " + (roomState.micOn ? "on" : "off");
            micBtn.title = roomState.micOn ? "Mic On" : "Mic Off";
            micBtn.innerHTML = `<svg><use href="#${roomState.micOn ? "mic" : "mic-off"}"/></svg>`;
            speakerBtn.className = "av-btn " + (roomState.speakerOn ? "on" : "off");
            speakerBtn.title = roomState.speakerOn ? "Speaker On" : "Speaker Off";
            speakerBtn.innerHTML = `<svg><use href="#${roomState.speakerOn ? "speaker" : "speaker-off"}"/></svg>`;
            document.querySelectorAll("#remoteAudios audio").forEach((a) => {
                a.muted = !roomState.speakerOn;
                if (roomState.speakerOn) a.play().catch(() => {});
            });
        }

        if (micBtn) {
            micBtn.addEventListener("click", async () => {
                if (!roomState.micOn) {
                    try {
                        releaseLocalMic();
                        roomState.localStream = await navigator.mediaDevices.getUserMedia({
                            audio: {
                                echoCancellation: true,
                                noiseSuppression: true,
                                autoGainControl: false
                            }
                        });
                        Object.values(roomState.peers).forEach(sendMic);
                        roomState.micOn = true;
                    } catch (e) {
                        releaseLocalMic();
                        alert("Microphone permission denied or unavailable.");
                        return;
                    }
                } else {
                    releaseLocalMic();
                }
                updateAvButtons();
                syncRoomTick();
            });
        }

        if (speakerBtn) {
            speakerBtn.addEventListener("click", () => {
                roomState.speakerOn = !roomState.speakerOn;
                updateAvButtons();
            });
        }

        function sendMic(pc) {
            const track = roomState.localStream && roomState.localStream.getAudioTracks()[0];
            if (pc && pc.audioSender && track) {
                pc.audioSender.replaceTrack(track).catch(() => {});
            }
        }

        function stopMic(pc) {
            if (pc && pc.audioSender) {
                pc.audioSender.replaceTrack(null).catch(() => {});
            }
        }

        function serializeDesc(desc) {
            return desc ? { type: desc.type, sdp: desc.sdp } : null;
        }

        function createPeerConnection(remoteId, initiator) {
            if (roomState.peers[remoteId]) return roomState.peers[remoteId];
            const pc = new RTCPeerConnection({
                iceServers: [
                    { urls: "stun:stun.l.google.com:19302" },
                    { urls: "stun:stun1.l.google.com:19302" }
                ]
            });
            roomState.peers[remoteId] = pc;
            pc.queued = [];

            pc.onicecandidate = (e) => {
                if (e.candidate) {
                    const cand = e.candidate.toJSON ? e.candidate.toJSON() : e.candidate;
                    roomState.outboxSignals.push({ to: remoteId, type: "ice", candidate: cand });
                }
            };

            pc.ontrack = (e) => {
                let audio = $("audio_" + remoteId);
                if (!audio) {
                    audio = document.createElement("audio");
                    audio.id = "audio_" + remoteId;
                    audio.autoplay = true;
                    audio.setAttribute("playsinline", "");
                    $("remoteAudios").appendChild(audio);
                }
                audio.srcObject = (e.streams && e.streams[0]) || new MediaStream([e.track]);
                audio.muted = !roomState.speakerOn;
                if (roomState.speakerOn) audio.play().catch(showTapToPlay);
            };

            if (initiator) {
                pc.audioSender = pc.addTransceiver("audio", { direction: "sendrecv" }).sender;
                sendMic(pc);
                pc.createOffer()
                    .then((offer) => {
                        if (roomState.peers[remoteId] !== pc) return;
                        return pc.setLocalDescription(offer);
                    })
                    .then(() => {
                        if (roomState.peers[remoteId] === pc && pc.localDescription) {
                            roomState.outboxSignals.push({ to: remoteId, type: "offer", sdp: serializeDesc(pc.localDescription) });
                        }
                    })
                    .catch(() => {});
            }
            return pc;
        }

        async function handleIncomingSignals(signals) {
            for (const sig of signals) {
                if (sig.id && sig.id <= roomState.lastSigId) continue;
                if (sig.id) roomState.lastSigId = sig.id;
                const pc = createPeerConnection(sig.from, false);
                try {
                    if (sig.type === "ice") {
                        if (pc.remoteDescription) await pc.addIceCandidate(sig.candidate);
                        else pc.queued.push(sig.candidate);
                        continue;
                    }
                    if (sig.type === "offer" && pc.signalingState !== "stable") {
                        continue;
                    }
                    await pc.setRemoteDescription(sig.sdp);
                    if (roomState.peers[sig.from] !== pc) continue;
                    if (sig.type === "offer") {
                        const transceiver = pc.getTransceivers()[0];
                        if (transceiver) {
                            transceiver.direction = "sendrecv";
                            pc.audioSender = transceiver.sender;
                            sendMic(pc);
                        }
                        const answer = await pc.createAnswer();
                        if (roomState.peers[sig.from] !== pc) continue;
                        await pc.setLocalDescription(answer);
                        if (roomState.peers[sig.from] === pc) {
                            roomState.outboxSignals.push({ to: sig.from, type: "answer", sdp: serializeDesc(pc.localDescription) });
                        }
                    }
                    for (const candidate of pc.queued.splice(0)) await pc.addIceCandidate(candidate);
                } catch (e) {}
            }
        }

        if ($("openParticipants")) {
            $("openParticipants").addEventListener("click", () => {
                closeAllOverlays();
                backdrop.hidden = false;
                participantsSheet.classList.add("open");
            });
        }
        if ($("closeSheet")) $("closeSheet").addEventListener("click", closeAllOverlays);

        if ($("shareRoomBtn")) {
            $("shareRoomBtn").addEventListener("click", async () => {
                const shareUrl = window.location.origin + "/watch?room=" + encodeURIComponent(roomState.id);
                if (navigator.share) {
                    try {
                        await navigator.share({ title: document.title, url: shareUrl });
                        return;
                    } catch (e) {}
                }
                try {
                    await navigator.clipboard.writeText(shareUrl);
                    alert("Room link copied!");
                } catch (e) {
                    prompt("Share this room link:", shareUrl);
                }
            });
        }

        if ($("deleteRoomBtn")) {
            $("deleteRoomBtn").addEventListener("click", async () => {
                if (!roomState.id || !roomState.isHost) return;
                if (!confirm("Delete this room for everyone?")) return;
                await fetch("/api/rooms/" + encodeURIComponent(roomState.id), {
                    method: "DELETE",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ token: roomState.token })
                });
                exitRoomLocal();
            });
        }

        window.addEventListener("pagehide", () => {
            releaseLocalMic();
            if (roomState.id) {
                navigator.sendBeacon(
                    "/api/rooms/" + encodeURIComponent(roomState.id) + "/leave",
                    new Blob([JSON.stringify({ token: roomState.token })], { type: "application/json" })
                );
            }
        });

        if (INIT_ROOM) {
            if (savedToken(INIT_ROOM.id)) {
                joinRoom(INIT_ROOM.id, roomState.nick, "").then((error) => error && openJoinModal(INIT_ROOM));
            } else {
                openJoinModal(INIT_ROOM);
            }
        }
    </script>
</body>
</html>
"""


def render_page(**context):
    values = {
        "home": False,
        "query": "",
        "results": None,
        "data": None,
        "room_info": None,
        "error": None,
    }
    values.update(context)
    return render_template_string(UI_TEMPLATE, **values)


def render_results(results, indexed, failed, nav, query=""):
    total = len(results)
    pages = max(1, (total + PER_PAGE - 1) // PER_PAGE)
    page = min(max(request.args.get("page", 1, type=int), 1), pages)
    start = (page - 1) * PER_PAGE
    items = [
        {
            "url": u,
            "title": TITLE_CACHE.get(u) or slug_name(u),
            "thumb": THUMB_CACHE.get(u) or None,
        }
        for u in results[start : start + PER_PAGE]
    ]
    return render_page(
        query=query,
        results=items,
        total=total,
        page=page,
        pages=pages,
        indexed=indexed,
        failed=failed,
        nav=nav,
    )


@app.route("/")
def index():
    query = request.args.get("q", "").strip()

    if not query:
        return render_page(home=True, videos=home_videos())
    if query.startswith(("http://", "https://")):
        return watch(direct_url=query)
    if query.startswith("/"):
        return watch(direct_url=urljoin(BASE_URL, query))

    urls = parse_sitemap(SITEMAP_URL)
    results = search_urls(query)
    return render_results(
        results,
        len(urls),
        SITEMAP_CACHE["failed"],
        urlencode({"q": query}),
        query,
    )


@app.route("/api/suggest")
def api_suggest():
    query = request.args.get("q", "").strip()
    if len(query) < 2 or query.startswith(("http://", "https://", "/")):
        return jsonify(items=[])
    parse_sitemap(SITEMAP_URL)
    matches = [
        {
            "url": u,
            "title": TITLE_CACHE.get(u) or slug_name(u),
            "thumb": THUMB_CACHE.get(u) or None,
        }
        for u in search_urls(query, skip_pages=True, limit=SUGGEST_COUNT)
    ]
    return jsonify(items=matches)


@app.route("/thumb")
def thumb():
    if not allow_rate(f"thumb:{client_ip()}", limit=90, window=60):
        return jsonify(thumb=None), 429
    url = request.args.get("url", "").strip()
    if not is_web_url(url):
        return jsonify(thumb=None), 400
    if url not in THUMB_CACHE:
        try:
            fetch_page_meta(url)
        except Exception:
            THUMB_CACHE[url] = ""
    return jsonify(thumb=THUMB_CACHE.get(url) or None)


@app.route("/stream")
def stream():
    if not allow_rate(f"stream:{client_ip()}", limit=30, window=60):
        return jsonify(error="Too many requests"), 429
    url = request.args.get("url", "").strip()
    if not url.startswith(("http://", "https://")):
        return jsonify(error="Invalid URL"), 400
    try:
        data = resolve_page_or_media(url)
    except Exception:
        return jsonify(error="Could not load this server"), 502
    if not data["stream_url"]:
        return jsonify(error="No media found"), 404
    return jsonify(
        stream_url=data["stream_url"],
        media_kind=data["media_kind"],
        verified_servers=data.get("verified_servers") or [],
    )


@app.route("/watch")
def watch(direct_url=None):
    room_id = request.args.get("room", "").strip()
    if room_id:
        with ROOMS_LOCK:
            cleanup_rooms()
            room = ROOMS.get(room_id)
            if not room:
                return render_page(error="This watch room has ended or does not exist."), 404
            room_info = {
                "id": room["id"],
                "title": room["title"],
                "has_password": bool(room["password"]),
            }
            data = {
                "page_url": room["state"].get("page_url") or "",
                "media_kind": room["state"].get("media_kind") or "video",
                "stream_url": None,
                "title": room["title"],
                "thumbnail": room.get("thumbnail"),
                "verified_servers": room["state"].get("verified_servers") or [],
                "touch_links": [],
                "other_links": [],
            }
        return render_page(data=data, room_info=room_info)

    if not allow_rate(f"watch:{client_ip()}", limit=30, window=60):
        return render_page(error="Too many requests. Try again in a minute."), 429

    target_url = direct_url or request.args.get("url", "").strip()
    if not target_url.startswith(("http://", "https://")):
        return render_page(error="Enter a valid http or https URL."), 400

    try:
        return render_page(data=resolve_page_or_media(target_url))
    except Exception as e:
        return render_page(error=f"Could not load this page: {e}")


def text_of(value, limit, default=""):
    return clean_text(str(value or ""))[:limit] or default


def number(value):
    try:
        result = float(value)
    except (TypeError, ValueError):
        return 0.0
    return result if 0 <= result < 1e7 else 0.0


def make_state(data, old, now):
    url = data.get("stream_url")
    page_url = data.get("page_url")
    raw_servers = data.get("verified_servers")
    servers_list = (
        [s for s in raw_servers if is_web_url(s)][:10]
        if isinstance(raw_servers, list)
        else old.get("verified_servers", [])
    )
    try:
        video_id = int(data.get("video_id") or old.get("video_id") or 1)
    except (TypeError, ValueError):
        video_id = int(old.get("video_id") or 1)
    return {
        "playing": bool(data.get("playing", True)),
        "time": number(data.get("time")),
        "updated_at": now,
        "stream_url": url if is_web_url(url) else old.get("stream_url"),
        "page_url": page_url if is_web_url(page_url) else old.get("page_url"),
        "verified_servers": servers_list,
        "video_id": video_id,
        "media_kind": "audio" if data.get("media_kind") == "audio" else "video",
    }


def live_state(room):
    return dict(room["state"], age=time.time() - room["state"]["updated_at"])


def add_message(room, **fields):
    room["msg_seq"] += 1
    room["messages"].append({"id": room["msg_seq"], **fields})
    room["messages"] = room["messages"][-80:]


def find_user(room, body):
    token = str(body.get("token") or "").encode()
    for key, user in room["users"].items():
        if hmac.compare_digest(key.encode(), token):
            return user
    return None


def touch(room, user, mic=False):
    room["last_active"] = time.time()
    room["members"][user["pid"]] = {
        "name": user["name"],
        "is_host": user["host"],
        "mic": mic,
        "last_seen": time.time(),
    }


def entry(room, token):
    user = room["users"][token]
    return jsonify(
        token=token,
        peer_id=user["pid"],
        is_host=user["host"],
        room={
            "id": room["id"],
            "title": room["title"],
            "thumbnail": room.get("thumbnail"),
            "state": live_state(room),
            "members": room["members"],
            "messages": room["messages"],
        },
    )


@app.route("/api/rooms", methods=["GET"])
def api_list_rooms():
    with ROOMS_LOCK:
        cleanup_rooms()
        items = [
            {
                "id": r["id"],
                "title": r["title"],
                "host_name": r["host_name"],
                "thumbnail": r.get("thumbnail"),
                "count": len(r["members"]),
                "has_password": bool(r["password"]),
            }
            for r in ROOMS.values()
        ]
    return jsonify(rooms=items)


@app.route("/api/rooms", methods=["POST"])
def api_create_room():
    ip = client_ip()
    if not allow_rate(f"create:{ip}", limit=10, window=60):
        return jsonify(error="Too many rooms created"), 429
    body = request.get_json(silent=True) or {}
    name = text_of(body.get("host_name"), 24, "Host")
    raw_thumb = body.get("thumbnail")
    token = uuid.uuid4().hex
    now = time.time()
    room = {
        "id": uuid.uuid4().hex[:12],
        "title": text_of(body.get("title"), 120, "Watch Room"),
        "thumbnail": raw_thumb if is_web_url(raw_thumb) else None,
        "password": str(body.get("password") or "").strip()[:32],
        "host_name": name,
        "created_at": now,
        "last_active": now,
        "version": 1,
        "state": make_state(body, {}, now),
        "users": {token: {"pid": uuid.uuid4().hex[:10], "name": name, "host": True, "ip": ip}},
        "members": {},
        "msg_seq": 0,
        "messages": [],
        "sig_seq": 0,
        "signals": {},
        "fails": [],
        "kicked": set(),
        "kicked_ips": set(),
    }
    touch(room, room["users"][token])
    add_message(room, system=True, text=f"{name} created the room")
    with ROOMS_LOCK:
        cleanup_rooms()
        if len(ROOMS) >= 100:
            return jsonify(error="Too many rooms"), 429
        ROOMS[room["id"]] = room
        return entry(room, token)


@app.route("/api/rooms/<room_id>/join", methods=["POST"])
def api_join_room(room_id):
    ip = client_ip()
    body = request.get_json(silent=True) or {}
    with ROOMS_LOCK:
        cleanup_rooms()
        room = ROOMS.get(room_id)
        if not room:
            return jsonify(error="Room not found or ended"), 404
        user = find_user(room, body)
        if str(body.get("token") or "") in room["kicked"] or (not user and ip in room["kicked_ips"]):
            return jsonify(error="You were removed from this room"), 403
        if user:
            token = str(body["token"])
            room["members"].pop(user["pid"], None)
            user["pid"] = uuid.uuid4().hex[:10]
            user["ip"] = ip
        else:
            now = time.time()
            room["fails"] = [t for t in room["fails"] if now - t < 60]
            if len(room["fails"]) >= 10 or len(room["users"]) >= 200:
                return jsonify(error="Try again later"), 429
            password = str(body.get("password") or "").strip()
            if room["password"] and not hmac.compare_digest(
                room["password"].encode(), password.encode()
            ):
                room["fails"].append(now)
                return jsonify(error="Wrong room password"), 403
            token = uuid.uuid4().hex
            user = {"pid": uuid.uuid4().hex[:10], "name": "Guest", "host": False, "ip": ip}
            room["users"][token] = user
        user["name"] = text_of(body.get("name"), 24, user["name"])
        touch(room, user)
        add_message(room, system=True, text=f"{user['name']} joined")
        bump_room(room)
        return entry(room, token)


@app.route("/api/rooms/<room_id>/events")
def api_room_events(room_id):
    token = request.args.get("token", "")
    with ROOMS_LOCK:
        room = ROOMS.get(room_id)
        if not room or not find_user(room, {"token": token}):
            return jsonify(error="Not allowed"), 403

    def stream_events():
        last_ver = -1
        while True:
            with ROOM_COND:
                room = ROOMS.get(room_id)
                if room and room.get("version", 0) == last_ver:
                    ROOM_COND.wait(timeout=15)
                room = ROOMS.get(room_id)
                ver = room.get("version", 0) if room else None
            if ver is None:
                yield 'data: {"closed":true}\n\n'
                return
            if ver != last_ver:
                last_ver = ver
                yield f"data: {json.dumps({'v': ver})}\n\n"
            else:
                yield ": ping\n\n"

    return Response(
        stream_with_context(stream_events()),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.route("/api/rooms/<room_id>/sync", methods=["POST"])
def api_sync_room(room_id):
    body = request.get_json(silent=True) or {}
    with ROOMS_LOCK:
        cleanup_rooms()
        room = ROOMS.get(room_id)
        if not room:
            return jsonify(deleted=True), 404
        raw_token = str(body.get("token") or "")
        if raw_token in room["kicked"]:
            return jsonify(kicked=True), 403
        user = find_user(room, body)
        if not user:
            return jsonify(error="Not allowed"), 403
        pid = user["pid"]
        prev_mic = room["members"].get(pid, {}).get("mic", False)
        cur_mic = bool(body.get("mic"))
        touch(room, user, cur_mic)

        changed = prev_mic != cur_mic

        host_state = body.get("host_state")
        if user["host"] and isinstance(host_state, dict):
            now = time.time()
            old = room["state"]
            expected = old["time"] + ((now - old["updated_at"]) if old.get("playing") else 0)
            new_state = make_state(host_state, old, now)
            if (
                new_state["playing"] != old.get("playing")
                or new_state["video_id"] != old.get("video_id")
                or new_state["stream_url"] != old.get("stream_url")
                or abs(new_state["time"] - expected) > 1.5
            ):
                changed = True
            room["state"] = new_state
            if is_web_url(host_state.get("thumbnail")):
                room["thumbnail"] = host_state["thumbnail"]

        for text in list(body.get("messages") or [])[:5]:
            message = text_of(text, 400)
            if message:
                add_message(room, peer_id=pid, name=user["name"], text=message)
                changed = True

        for sig in list(body.get("signals") or [])[:120]:
            if isinstance(sig, dict) and sig.get("to") in room["members"]:
                room["sig_seq"] += 1
                queue = room["signals"].setdefault(sig["to"], [])
                queue.append(dict(sig, **{"from": pid, "id": room["sig_seq"]}))
                del queue[:-150]
                changed = True

        if changed:
            bump_room(room)

        last_msg = int(number(body.get("last_msg_id")))
        last_sig = int(number(body.get("last_sig_id")))
        sig_queue = room["signals"].get(pid, [])
        if sig_queue:
            room["signals"][pid] = [s for s in sig_queue if s["id"] > last_sig]
        pending_sigs = [s for s in room["signals"].get(pid, [])]

        return jsonify(
            state=live_state(room),
            members=room["members"],
            messages=[m for m in room["messages"] if m["id"] > last_msg],
            signals=pending_sigs,
        )


@app.route("/api/rooms/<room_id>/kick", methods=["POST"])
def api_kick_member(room_id):
    body = request.get_json(silent=True) or {}
    target_pid = str(body.get("target_pid") or "")
    with ROOMS_LOCK:
        room = ROOMS.get(room_id)
        if not room:
            return jsonify(error="Room not found"), 404
        user = find_user(room, body)
        if not user or not user["host"]:
            return jsonify(error="Only host can kick"), 403
        if target_pid == user["pid"]:
            return jsonify(error="Cannot kick host"), 400
        target_token = next(
            (tok for tok, u in room["users"].items() if u["pid"] == target_pid),
            None,
        )
        if target_token:
            kicked_user = room["users"].pop(target_token)
            room["kicked"].add(target_token)
            if kicked_user.get("ip"):
                room["kicked_ips"].add(kicked_user["ip"])
            room["members"].pop(target_pid, None)
            room["signals"].pop(target_pid, None)
            add_message(room, system=True, text=f"{kicked_user['name']} was removed")
            bump_room(room)
    return jsonify(ok=True)


@app.route("/api/rooms/<room_id>/leave", methods=["POST"])
def api_leave_room(room_id):
    body = request.get_json(silent=True) or {}
    with ROOMS_LOCK:
        room = ROOMS.get(room_id)
        user = find_user(room, body) if room else None
        if user and room["members"].pop(user["pid"], None):
            room["signals"].pop(user["pid"], None)
            add_message(room, system=True, text=f"{user['name']} left")
            bump_room(room)
            if not ensure_host(room):
                ROOMS.pop(room_id, None)
    return jsonify(ok=True)


@app.route("/api/rooms/<room_id>", methods=["DELETE"])
def api_delete_room(room_id):
    body = request.get_json(silent=True) or {}
    with ROOMS_LOCK:
        room = ROOMS.get(room_id)
        if not room:
            return jsonify(ok=True)
        user = find_user(room, body)
        if not user or not user["host"]:
            return jsonify(error="Only host can delete room"), 403
        ROOMS.pop(room_id, None)
        ROOM_COND.notify_all()
    return jsonify(ok=True)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, threaded=True)
