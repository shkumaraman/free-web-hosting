import gzip
import os
import re
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import unquote, urlencode, urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from flask import Flask, render_template_string, request

app = Flask(__name__)

SITEMAP_URL = "https://filmyzilla97.com/sitemap.xml"
BASE_URL = f"{urlparse(SITEMAP_URL).scheme}://{urlparse(SITEMAP_URL).netloc}"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        " (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
    ),
    "Referer": f"{BASE_URL}/",
    "Accept": "*/*",
}

SITEMAP_CACHE = {"urls": [], "failed": 0, "expires": 0}
PER_PAGE = 60

JUNK_TEXT = re.compile(
    r"\[email\s*protected\]|DMCA\s*Complaint(\s*\(\s*Instant\s*Removal\s*\))?",
    re.IGNORECASE,
)
JUNK_URL = re.compile(r"email-protection|dmca[-_]?complaint", re.IGNORECASE)


def clean_text(text):
    return " ".join(JUNK_TEXT.sub(" ", text).split()).strip(" -|:,")


def fetch_sitemap(sitemap_url):
    try:
        resp = requests.get(sitemap_url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
        content = resp.content
        if content[:2] == b"\x1f\x8b":
            content = gzip.decompress(content)
        root = ET.fromstring(content.strip())
        is_index = root.tag.split("}")[-1] == "sitemapindex"
        locs = []
        for entry in root:
            for child in entry:
                if child.tag.split("}")[-1] == "loc" and child.text:
                    locs.append(child.text.strip())
        return is_index, locs, True
    except Exception as e:
        print(f"Sitemap error ({sitemap_url}): {e}")
        return False, [], False


def parse_sitemap(sitemap_url):
    if time.time() < SITEMAP_CACHE["expires"]:
        return SITEMAP_CACHE["urls"]

    urls = {}
    seen = {sitemap_url}
    pending = [sitemap_url]
    failed = 0

    with ThreadPoolExecutor(max_workers=8) as pool:
        while pending:
            batch, pending = pending, []
            for is_index, locs, ok in pool.map(fetch_sitemap, batch):
                failed += not ok
                for loc in locs:
                    if not is_index:
                        urls[loc] = None
                    elif loc not in seen:
                        seen.add(loc)
                        pending.append(loc)

    SITEMAP_CACHE.update(
        urls=[u for u in urls if not JUNK_URL.search(u)],
        failed=failed,
        expires=time.time() + (60 if failed else 3600),
    )
    print(f"Sitemap: {len(urls)} URLs, {failed} files failed")
    return SITEMAP_CACHE["urls"]


TOP_CACHE = []


def sitemap_name(url):
    name = unquote(urlparse(url).path.rstrip("/").split("/")[-1])
    name = re.sub(r"(\.xml)?(\.gz)?$", "", name)
    return name.replace("-", " ").replace("_", " ") or "sitemap"


def top_sitemaps():
    if not TOP_CACHE:
        is_index, locs, ok = fetch_sitemap(SITEMAP_URL)
        if ok:
            children = locs[:4] if is_index else [SITEMAP_URL]
            TOP_CACHE.extend(
                {"url": u, "name": sitemap_name(u)} for u in children
            )
    return TOP_CACHE


def extract_verified_links(html, base_url):
    verified_links = set()
    patterns = [
        r'https?://[^\s"\'<>\\]+?/verified/[^\s"\'<>\\]+',
        r'["\'](/verified/[^\s"\'<>\\]+)["\']',
    ]
    normalized = html.replace("\\/", "/")

    for pat in patterns:
        for m in re.findall(pat, normalized, re.IGNORECASE):
            verified_links.add(urljoin(base_url, m.strip()))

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
                    verified_links.add(urljoin(base_url, f))

    return sorted(verified_links)


def get_final_cdn_url(url, session):
    resp = session.get(url, allow_redirects=True, timeout=15, stream=True)
    try:
        return resp.url, resp.headers.get("Content-Type", "").lower()
    finally:
        resp.close()


def resolve_page_or_media(target_url):
    session = requests.Session()
    session.headers.update(HEADERS)

    resp = session.get(target_url, allow_redirects=True, timeout=15, stream=True)
    try:
        resp.raise_for_status()
        final_url = resp.url
        content_type = resp.headers.get("Content-Type", "").lower()
        content_disp = resp.headers.get("Content-Disposition", "").lower()
        path = urlparse(final_url).path.lower()

        is_direct_media = (
            ("/verified/" in path and "text/html" not in content_type)
            or "attachment" in content_disp
            or "video/" in content_type
            or "audio/" in content_type
            or "octet-stream" in content_type
            or path.endswith((".mp4", ".mp3", ".mkv", ".webm", ".m4a"))
        )

        if is_direct_media:
            is_audio = "audio/" in content_type or path.endswith(
                (".mp3", ".m4a")
            )
            return {
                "media_kind": "audio" if is_audio else "video",
                "stream_url": final_url,
                "title": (
                    clean_text(
                        unquote(os.path.basename(urlparse(final_url).path))
                    )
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
        clean_text(soup.title.string)
        if (soup.title and soup.title.string)
        else ""
    ) or final_url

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
            and not JUNK_URL.search(u)
        ):
            raw = a.get_text(" ", strip=True)
            text = clean_text(raw)
            if raw and not text:
                continue
            seen.add(u)
            other_links.append({"href": u, "text": text or u})

    direct_stream = None
    media_kind = "video"
    if verified_servers:
        direct_stream, ctype = get_final_cdn_url(verified_servers[0], session)
        if "audio/" in ctype or ".mp3" in direct_stream.lower():
            media_kind = "audio"

    return {
        "media_kind": media_kind,
        "stream_url": direct_stream,
        "title": title,
        "thumbnail": thumbnail,
        "verified_servers": verified_servers,
        "other_links": other_links[:40],
    }


UI_TEMPLATE = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
    <meta name="color-scheme" content="light">
    <meta name="referrer" content="no-referrer">
    <title>{% if data %}{{ data.title }} - {% endif %}StreamBox</title>
    <style>
        * { box-sizing: border-box; margin: 0; padding: 0; }
        html { -webkit-text-size-adjust: 100%; }
        body { font-family: Roboto, system-ui, -apple-system, "Segoe UI", sans-serif; background: #fff; color: #0f0f0f; min-height: 100vh; min-height: 100dvh; overflow-x: hidden; padding: env(safe-area-inset-top) env(safe-area-inset-right) env(safe-area-inset-bottom) env(safe-area-inset-left); }
        a { text-decoration: none; color: inherit; }
        svg { width: 20px; height: 20px; flex: none; fill: none; stroke: currentColor; stroke-width: 2; stroke-linecap: round; stroke-linejoin: round; }
        :focus-visible { outline: 2px solid #065fd4; outline-offset: 2px; }

        .logo { display: inline-flex; align-items: center; gap: 6px; font-size: 20px; font-weight: 700; letter-spacing: -0.5px; flex: none; }
        .logo svg { width: 30px; height: 30px; fill: #f00; stroke: none; }

        .search { display: flex; width: 100%; min-width: 0; height: 44px; }
        .search input { flex: 1; min-width: 0; padding: 0 18px; font: inherit; font-size: 16px; color: inherit; background: #fff; border: 1px solid #ccc; border-radius: 22px 0 0 22px; outline: none; }
        .search input:focus { border-color: #065fd4; }
        .search button { width: 60px; flex: none; display: grid; place-items: center; background: #f8f8f8; color: #0f0f0f; border: 1px solid #ccc; border-left: 0; border-radius: 0 22px 22px 0; cursor: pointer; }
        .search button:hover { background: #eee; }

        .home { min-height: 100vh; min-height: 100dvh; display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 24px; padding: 0 16px 10vh; }
        .home .logo { font-size: 34px; }
        .home .logo svg { width: 48px; height: 48px; }
        .home .search { max-width: 600px; height: 48px; }
        .home .search input { border-radius: 24px 0 0 24px; }
        .home .search button { border-radius: 0 24px 24px 0; }
        .maps { display: flex; flex-wrap: wrap; justify-content: center; gap: 10px; width: 100%; max-width: 600px; }
        .maps .btn { flex: 1 1 0; min-width: 130px; }

        header { position: sticky; top: 0; z-index: 10; background: #fff; border-bottom: 1px solid #e5e5e5; padding: 8px 16px; display: flex; align-items: center; gap: 16px; }
        header .search { max-width: 600px; margin: 0 auto; height: 40px; }

        main { width: 100%; max-width: 1100px; margin: 0 auto; padding: 16px; }
        h1 { font-size: 20px; line-height: 1.4; overflow-wrap: anywhere; }
        h2 { font-size: 16px; margin: 24px 0 12px; }

        .player { background: #000; border-radius: 12px; overflow: hidden; margin-bottom: 14px; }
        video { display: block; width: 100%; aspect-ratio: 16 / 9; max-height: 70vh; object-fit: contain; }
        .audio { background: #f2f2f2; padding: 16px; }
        audio { display: block; width: 100%; }
        .url { margin-top: 6px; font-size: 13px; color: #606060; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
        .actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 12px; }
        .btn { display: inline-flex; align-items: center; justify-content: center; gap: 8px; max-width: 100%; min-height: 40px; padding: 0 16px; border: 0; border-radius: 20px; background: #f2f2f2; color: #0f0f0f; font: inherit; font-size: 14px; font-weight: 500; cursor: pointer; }
        .btn:hover { background: #e5e5e5; }
        .btn.primary { background: #0f0f0f; color: #fff; }
        .btn span { min-width: 0; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
        .thumb { display: block; width: 100%; max-width: 480px; height: auto; border-radius: 12px; margin-top: 12px; }

        .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(min(280px, 100%), 1fr)); gap: 12px; }
        .card { display: flex; align-items: center; gap: 12px; min-width: 0; padding: 14px; border: 1px solid #e5e5e5; border-radius: 12px; }
        .card:hover { background: #f2f2f2; }
        .card span { min-width: 0; font-size: 14px; line-height: 1.45; overflow-wrap: anywhere; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
        .muted { color: #606060; }
        .error { display: flex; gap: 10px; padding: 14px; border-radius: 12px; background: #fdecea; color: #a50e0e; overflow-wrap: anywhere; }
        .error div { min-width: 0; }

        @media (max-width: 600px) {
            header { gap: 10px; padding: 8px 10px; }
            header .logo b { display: none; }
            main { padding: 12px; }
            h1 { font-size: 17px; }
            .search button { width: 50px; }
            .actions .btn { flex: 1; }
        }
    </style>
</head>
<body>
    <svg xmlns="http://www.w3.org/2000/svg" style="display:none">
        <symbol id="logo" viewBox="0 0 24 24"><rect x="1" y="4" width="22" height="16" rx="5"/><path d="M10 8.5v7l6-3.5z" fill="#fff"/></symbol>
        <symbol id="search" viewBox="0 0 24 24"><circle cx="11" cy="11" r="7"/><path d="m20 20-4-4"/></symbol>
        <symbol id="play" viewBox="0 0 24 24"><path d="M7 4.5v15l12-7.5z"/></symbol>
        <symbol id="copy" viewBox="0 0 24 24"><rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V5a1 1 0 0 1 1-1h10"/></symbol>
        <symbol id="download" viewBox="0 0 24 24"><path d="M12 3v12m-5-5 5 5 5-5M4 21h16"/></symbol>
        <symbol id="link" viewBox="0 0 24 24"><path d="M10 14a4 4 0 0 0 6 0l3-3a4 4 0 0 0-6-6l-1 1"/><path d="M14 10a4 4 0 0 0-6 0l-3 3a4 4 0 0 0 6 6l1-1"/></symbol>
        <symbol id="alert" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M12 7v6m0 4h.01"/></symbol>
    </svg>

    {% macro logo() %}
        <a href="/" class="logo" aria-label="StreamBox home"><svg><use href="#logo"/></svg><b>StreamBox</b></a>
    {% endmacro %}

    {% macro searchbar(focus) %}
        <form class="search" method="GET" action="/" role="search">
            <input type="search" name="q" placeholder="Search" aria-label="Search keyword, path or URL" value="{{ query }}" autocomplete="off" required {% if focus %}autofocus{% endif %}>
            <button type="submit" aria-label="Search"><svg><use href="#search"/></svg></button>
        </form>
    {% endmacro %}

    {% if home %}
        <main class="home">
            {{ logo() }}
            {{ searchbar(true) }}
            {% if maps %}
                <nav class="maps" aria-label="Sitemaps">
                    {% for m in maps %}
                        <a class="btn" href="/?sm={{ m.url | urlencode }}" title="{{ m.url }}"><svg><use href="#link"/></svg><span>{{ m.name }}</span></a>
                    {% endfor %}
                </nav>
            {% endif %}
        </main>
    {% else %}
        <header>
            {{ logo() }}
            {{ searchbar(false) }}
        </header>

        <main>
            {% if error %}
                <div class="error"><svg><use href="#alert"/></svg><div>{{ error }}</div></div>
            {% endif %}

            {% if data %}
                {% if data.stream_url %}
                    <div class="player">
                        {% if data.media_kind == 'audio' %}
                            <div class="audio"><audio controls autoplay referrerpolicy="no-referrer" src="{{ data.stream_url }}"></audio></div>
                        {% else %}
                            <video controls autoplay playsinline referrerpolicy="no-referrer" preload="metadata" poster="{{ data.thumbnail or '' }}" src="{{ data.stream_url }}"></video>
                        {% endif %}
                    </div>
                    <h1>{{ data.title }}</h1>
                    <div class="url" title="{{ data.stream_url }}">{{ data.stream_url }}</div>
                    <div class="actions">
                        <button type="button" class="btn" id="copy" data-url="{{ data.stream_url }}"><svg><use href="#copy"/></svg><span>Copy link</span></button>
                        <a class="btn primary" href="{{ data.stream_url }}" target="_blank" rel="noreferrer" download><svg><use href="#download"/></svg><span>Download</span></a>
                    </div>
                {% else %}
                    <h1>{{ data.title }}</h1>
                    {% if data.thumbnail %}<img src="{{ data.thumbnail }}" class="thumb" alt="" referrerpolicy="no-referrer">{% endif %}
                {% endif %}

                {% if data.verified_servers %}
                    <h2>Servers ({{ data.verified_servers|length }})</h2>
                    <div class="actions">
                        {% for srv in data.verified_servers %}
                            <a class="btn" href="/watch?url={{ srv | urlencode }}" title="{{ srv }}"><svg><use href="#play"/></svg><span>Server {{ loop.index }}</span></a>
                        {% endfor %}
                    </div>
                {% endif %}

                {% if data.other_links %}
                    <h2>Page links</h2>
                    <div class="grid">
                        {% for link in data.other_links %}
                            <a class="card" href="/watch?url={{ link.href | urlencode }}" title="{{ link.text }}"><svg><use href="#link"/></svg><span>{{ link.text }}</span></a>
                        {% endfor %}
                    </div>
                {% endif %}
            {% endif %}

            {% if results is not none %}
                <h2>Results ({{ total }})</h2>
                <p class="muted" style="margin-bottom:12px">Searched {{ indexed }} URLs{% if failed %}. {{ failed }} sitemap files could not be loaded, check the terminal{% endif %}.</p>
                <div class="grid">
                    {% for u in results %}
                        <a class="card" href="/watch?url={{ u | urlencode }}" title="{{ u }}"><svg><use href="#play"/></svg><span>{{ u.rstrip('/').split('/')[-1].replace('-', ' ').replace('_', ' ') }}</span></a>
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
        const copy = document.getElementById("copy");
        if (copy) {
            const oldCopy = (text) => {
                const box = document.createElement("textarea");
                box.value = text;
                box.readOnly = true;
                box.style.cssText = "position:fixed;top:0;left:0;opacity:0";
                document.body.appendChild(box);
                box.select();
                box.setSelectionRange(0, text.length);
                const ok = document.execCommand("copy");
                box.remove();
                return ok;
            };
            copy.addEventListener("click", async () => {
                const label = copy.querySelector("span");
                const url = copy.dataset.url;
                let done = false;
                try {
                    await navigator.clipboard.writeText(url);
                    done = true;
                } catch (e) {
                    done = oldCopy(url);
                }
                if (done) {
                    label.textContent = "Copied";
                    setTimeout(() => (label.textContent = "Copy link"), 1500);
                } else {
                    prompt("Copy link:", url);
                }
            });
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
        "error": None,
    }
    values.update(context)
    return render_template_string(UI_TEMPLATE, **values)


def render_results(results, indexed, failed, nav, query=""):
    total = len(results)
    pages = max(1, (total + PER_PAGE - 1) // PER_PAGE)
    page = min(max(request.args.get("page", 1, type=int), 1), pages)
    start = (page - 1) * PER_PAGE
    return render_page(
        query=query,
        results=results[start : start + PER_PAGE],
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
    sitemap = request.args.get("sm", "").strip()

    if sitemap:
        if sitemap not in [m["url"] for m in top_sitemaps()]:
            return render_page(error="Unknown sitemap."), 404
        is_index, locs, ok = fetch_sitemap(sitemap)
        if is_index:
            locs = parse_sitemap(sitemap) if sitemap == SITEMAP_URL else [
                u
                for child in locs
                for u in fetch_sitemap(child)[1]
            ]
        locs = [u for u in locs if not JUNK_URL.search(u)]
        return render_results(
            locs, len(locs), int(not ok), urlencode({"sm": sitemap})
        )

    if not query:
        return render_page(home=True, maps=top_sitemaps())
    if query.startswith(("http://", "https://")):
        return watch(direct_url=query)
    if query.startswith("/"):
        return watch(direct_url=urljoin(BASE_URL, query))

    urls = parse_sitemap(SITEMAP_URL)
    results = [u for u in urls if query.lower() in unquote(u).lower()]
    return render_results(
        results,
        len(urls),
        SITEMAP_CACHE["failed"],
        urlencode({"q": query}),
        query,
    )


@app.route("/watch")
def watch(direct_url=None):
    target_url = direct_url or request.args.get("url", "").strip()
    if not target_url.startswith(("http://", "https://")):
        return render_page(error="Enter a valid http or https URL."), 400

    try:
        return render_page(data=resolve_page_or_media(target_url))
    except Exception as e:
        return render_page(error=f"Could not load this page: {e}")


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
