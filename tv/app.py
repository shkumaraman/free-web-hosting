import os
import re
from urllib.parse import quote, unquote, urljoin, urlparse
import xml.etree.ElementTree as ET
from bs4 import BeautifulSoup
from flask import Flask, Response, render_template_string, request
import requests

app = Flask(__name__)

# Set your sitemap URL here
SITEMAP_URL = "https://www.filmyzilla97.com/sitemap.xml"
BASE_URL = f"{urlparse(SITEMAP_URL).scheme}://{urlparse(SITEMAP_URL).netloc}"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        " (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
    ),
    "Referer": f"{BASE_URL}/",
    "Accept": "*/*",
}

SITEMAP_CACHE = []


def parse_sitemap(sitemap_url, limit=500):
    global SITEMAP_CACHE
    if SITEMAP_CACHE:
        return SITEMAP_CACHE

    urls = []
    try:
        resp = requests.get(sitemap_url, headers=HEADERS, timeout=12)
        resp.raise_for_status()
        root = ET.fromstring(resp.content)
        for elem in root.iter():
            if "}" in elem.tag:
                elem.tag = elem.tag.split("}", 1)[1]

        sitemaps = root.findall(".//sitemap/loc")
        if sitemaps:
            for sm in sitemaps[:5]:
                urls.extend(parse_sitemap(sm.text.strip(), limit))
                if len(urls) >= limit:
                    break
        else:
            for loc in root.findall(".//url/loc"):
                if loc.text:
                    urls.append(loc.text.strip())
                if len(urls) >= limit:
                    break
    except Exception as e:
        print(f"Sitemap error: {e}")

    SITEMAP_CACHE = list(set(urls))
    return SITEMAP_CACHE


# Extract hidden /verified/ server paths from scripts and tag attributes
def extract_verified_links(html, base_url):
    verified_links = set()
    patterns = [
        r'https?://[^\s"\'<>\\]+?/verified/[^\s"\'<>\\]+',
        r'["\'](/verified/[^\s"\'<>\\]+)["\']',
    ]

    for pat in patterns:
        for m in re.findall(pat, html, re.IGNORECASE):
            clean_path = m.replace("\\/", "/").strip()
            verified_links.add(urljoin(base_url, clean_path))

    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.find_all(True):
        for attr_val in tag.attrs.values():
            val_str = (
                " ".join(attr_val)
                if isinstance(attr_val, list)
                else str(attr_val)
            )
            if "/verified/" in val_str:
                for f in re.findall(
                    r'(?:https?://[^\s"\'<>\\]+)?/verified/[^\s"\'<>\\]+',
                    val_str,
                ):
                    verified_links.add(
                        urljoin(base_url, f.replace("\\/", "/"))
                    )

    return sorted(list(verified_links))


def resolve_page_or_media(target_url):
    session = requests.Session()
    session.headers.update(HEADERS)

    resp = session.get(target_url, allow_redirects=True, timeout=15, stream=True)
    try:
        final_url = resp.url
        content_type = resp.headers.get("Content-Type", "").lower()
        content_disp = resp.headers.get("Content-Disposition", "").lower()

        is_direct_media = (
            (
                "/verified/" in final_url.lower()
                and "text/html" not in content_type
            )
            or "attachment" in content_disp
            or "video/" in content_type
            or "audio/" in content_type
            or "octet-stream" in content_type
            or any(
                final_url.lower().endswith(ext)
                for ext in [".mp4", ".mp3", ".mkv", ".webm", ".m4a"]
            )
        )

        if is_direct_media:
            media_kind = (
                "audio"
                if ("audio/" in content_type or ".mp3" in final_url.lower())
                else "video"
            )
            return {
                "media_kind": media_kind,
                "stream_url": final_url,
                "title": (
                    unquote(os.path.basename(urlparse(final_url).path))
                    or "Resolved Media"
                ),
                "thumbnail": None,
                "verified_servers": [],
                "other_links": [],
            }

        html = resp.text
    finally:
        resp.close()

    verified_servers = extract_verified_links(html, final_url)

    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["style", "script", "link"]):
        tag.decompose()

    title = (
        soup.title.string.strip()
        if (soup.title and soup.title.string)
        else final_url
    )

    thumbnail = None
    og_img = soup.find("meta", property="og:image")
    if og_img and og_img.get("content"):
        thumbnail = urljoin(final_url, og_img["content"])
    else:
        img = soup.find("img", src=True)
        if img:
            thumbnail = urljoin(final_url, img["src"])

    base_domain = urlparse(final_url).netloc
    other_links = []
    seen = set()
    for a in soup.find_all("a", href=True):
        u = urljoin(final_url, a["href"]).split("#")[0]
        if (
            urlparse(u).netloc == base_domain
            and u not in seen
            and u not in verified_servers
        ):
            seen.add(u)
            other_links.append({"href": u, "text": a.get_text(strip=True) or u})

    return {
        "media_kind": "video",
        "stream_url": verified_servers[0] if verified_servers else None,
        "title": title,
        "thumbnail": thumbnail,
        "verified_servers": verified_servers,
        "other_links": other_links[:40],
    }


UI_TEMPLATE = """
<!DOCTYPE html>
<html>
<head>
    <title>StreamBox Resolver</title>
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <style>
        * { box-sizing: border-box; margin: 0; padding: 0; }
        body { font-family: system-ui, -apple-system, sans-serif; background: #0f0f0f; color: #f1f1f1; }
        header { background: #181818; padding: 12px 20px; display: flex; gap: 10px; align-items: center; border-bottom: 1px solid #2a2a2a; flex-wrap: wrap; }
        .logo { font-size: 20px; font-weight: bold; color: #ff0000; text-decoration: none; margin-right: 10px; }
        form { display: flex; flex: 1; gap: 8px; min-width: 260px; }
        input { flex: 1; padding: 10px 14px; border-radius: 20px; border: 1px solid #333; background: #121212; color: #fff; outline: none; }
        input:focus { border-color: #3ea6ff; }
        button, .btn { padding: 10px 16px; border-radius: 20px; border: none; background: #272727; color: #fff; cursor: pointer; font-weight: 600; text-decoration: none; display: inline-flex; align-items: center; gap: 6px; font-size: 13px; }
        button:hover, .btn:hover { background: #3f3f3f; }
        .btn-server { background: #1a3a5c; border: 1px solid #3ea6ff; color: #7cc0ff; }
        .btn-server:hover { background: #255282; }
        .btn-download { background: #cc0000; }
        .btn-download:hover { background: #ff1a1a; }
        .container { max-width: 1050px; margin: 20px auto; padding: 0 16px; }
        .player-box { background: #000; border-radius: 12px; overflow: hidden; margin-bottom: 16px; }
        video { width: 100%; max-height: 600px; display: block; }
        audio { width: 100%; margin: 15px 0; }
        .info-bar { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 12px; padding-bottom: 16px; border-bottom: 1px solid #272727; }
        .server-bar { display: flex; flex-wrap: wrap; gap: 10px; margin: 16px 0; }
        .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(280px, 1fr)); gap: 14px; margin-top: 16px; }
        .card { background: #181818; padding: 14px; border-radius: 10px; border: 1px solid #262626; }
        .card a { color: #3ea6ff; text-decoration: none; word-break: break-all; font-size: 14px; }
        .thumb { max-width: 320px; border-radius: 8px; margin: 12px 0; display: block; }
    </style>
</head>
<body>
    <header>
        <a href="/" class="logo">▶ StreamBox</a>
        <form method="GET" action="/">
            <input type="text" name="q" placeholder="Search keyword, /server/... path, or full URL" value="{{ query }}">
            <button type="submit">Go</button>
        </form>
    </header>

    <div class="container">
        {% if error %}
            <div style="background:#3a1515; color:#ff8080; padding:14px; border-radius:8px;">{{ error }}</div>
        {% endif %}

        {% if data %}
            {% if data.stream_url %}
                <div class="player-box">
                    {% if data.media_kind == 'audio' %}
                        <audio controls autoplay>
                            <source src="/stream?url={{ data.stream_url | urlencode }}&mode=play">
                        </audio>
                    {% else %}
                        <video controls autoplay playsinline preload="metadata" poster="{{ data.thumbnail or '' }}">
                            <source src="/stream?url={{ data.stream_url | urlencode }}&mode=play" type="video/mp4">
                        </video>
                    {% endif %}
                </div>

                <div class="info-bar">
                    <div>
                        <h2 style="font-size:18px;">{{ data.title }}</h2>
                        <div style="font-size:12px; color:#888; margin-top:4px;">Active Server: {{ data.stream_url }}</div>
                    </div>
                    <div style="display:flex; gap:10px;">
                        <a class="btn" href="/stream?url={{ data.stream_url | urlencode }}&mode=play" target="_blank">🔗 Direct Play</a>
                        <a class="btn btn-download" href="/stream?url={{ data.stream_url | urlencode }}&mode=download">⬇ Download</a>
                    </div>
                </div>
            {% else %}
                <h2>{{ data.title }}</h2>
                {% if data.thumbnail %}<img src="{{ data.thumbnail }}" class="thumb">{% endif %}
            {% endif %}

            {% if data.verified_servers %}
                <h3 style="margin-top:18px; font-size:15px; color:#aaa;">Detected Verified Servers ({{ data.verified_servers|length }}):</h3>
                <div class="server-bar">
                    {% for srv in data.verified_servers %}
                        <a class="btn btn-server" href="/watch?url={{ srv | urlencode }}">
                            ▶ {{ srv.split('/')[-1] }} ({{ srv.split('/')[-2] if srv.split('/')|length > 2 else 'Play' }})
                        </a>
                    {% endfor %}
                </div>
            {% endif %}

            {% if data.other_links %}
                <h3 style="margin-top:24px; font-size:15px; color:#aaa;">Page Links:</h3>
                <div class="grid">
                    {% for link in data.other_links %}
                        <div class="card">
                            <a href="/watch?url={{ link.href | urlencode }}">{{ link.text }}</a>
                        </div>
                    {% endfor %}
                </div>
            {% endif %}
        {% endif %}

        {% if results is not none %}
            <h3>Results ({{ results|length }})</h3>
            <div class="grid">
                {% for u in results %}
                    <div class="card">
                        <a href="/watch?url={{ u | urlencode }}">{{ u }}</a>
                    </div>
                {% else %}
                    <p style="color:#888;">No matching links found.</p>
                {% endfor %}
            </div>
        {% endif %}
    </div>
</body>
</html>
"""


@app.route("/")
def index():
    query = request.args.get("q", "").strip()

    if query.startswith("http://") or query.startswith("https://"):
        return watch(direct_url=query)
    if query.startswith("/"):
        return watch(direct_url=urljoin(BASE_URL, query))

    if not query:
        return watch(direct_url=BASE_URL)

    urls = parse_sitemap(SITEMAP_URL)
    results = [u for u in urls if query.lower() in u.lower()]
    return render_template_string(
        UI_TEMPLATE, query=query, results=results, data=None, error=None
    )


@app.route("/watch")
def watch(direct_url=None):
    target_url = direct_url or request.args.get("url", "").strip()
    if not target_url:
        return "URL required", 400

    try:
        resolved = resolve_page_or_media(target_url)
        return render_template_string(
            UI_TEMPLATE, query="", results=None, data=resolved, error=None
        )
    except Exception as e:
        return render_template_string(
            UI_TEMPLATE, query="", results=None, data=None, error=f"Error: {e}"
        )


# Proxy stream to override Content-Disposition attachment headers for inline playback
@app.route("/stream")
def stream():
    media_url = request.args.get("url")
    mode = request.args.get("mode", "play")
    if not media_url:
        return "Missing URL", 400

    req_headers = dict(HEADERS)
    if "Range" in request.headers:
        req_headers["Range"] = request.headers["Range"]

    r = requests.get(
        media_url,
        headers=req_headers,
        stream=True,
        allow_redirects=True,
        timeout=25,
    )

    def generate():
        try:
            for chunk in r.iter_content(chunk_size=1024 * 512):
                if chunk:
                    yield chunk
        finally:
            r.close()

    orig_type = r.headers.get("Content-Type", "").lower()
    raw_name = unquote(os.path.basename(urlparse(r.url).path)) or "video.mp4"
    # Prevent WSGI latin-1 header encoding crash on non-ASCII filenames
    safe_ascii = (
        re.sub(r"[^\x20-\x7E]", "_", raw_name).replace('"', "") or "video.mp4"
    )
    utf8_name = quote(raw_name)

    if "audio" in orig_type or raw_name.lower().endswith(".mp3"):
        clean_type = "audio/mpeg"
    elif "video" in orig_type or "octet-stream" in orig_type or not orig_type:
        clean_type = "video/mp4"
    else:
        clean_type = orig_type

    resp_headers = {
        "Content-Type": clean_type,
        "Accept-Ranges": "bytes",
    }
    if "Content-Length" in r.headers:
        resp_headers["Content-Length"] = r.headers["Content-Length"]
    if "Content-Range" in r.headers:
        resp_headers["Content-Range"] = r.headers["Content-Range"]

    disposition = "attachment" if mode == "download" else "inline"
    resp_headers["Content-Disposition"] = (
        f'{disposition}; filename="{safe_ascii}"; filename*=UTF-8\'\'{utf8_name}'
    )

    return Response(generate(), status=r.status_code, headers=resp_headers)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
