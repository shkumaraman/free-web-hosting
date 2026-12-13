import os, re, io, json, socket, hashlib, hmac, base64, threading, mimetypes, ipaddress, html, zipfile, posixpath
import urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote, quote

PORT = int(os.environ.get("PORT", 10000))
DB_FILE = "registry.json"
LOCK = threading.RLock()
MAX_BODY = 16 * 1024 * 1024
DOMAIN_RE = re.compile(r"^(?=.{3,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9-]{1,63}$")
SUB_LABEL_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")


def load_db():
    with LOCK:
        if not os.path.exists(DB_FILE):
            return {"domains": {}}
        with open(DB_FILE, encoding="utf-8") as f:
            return json.load(f)


def save_db(db):
    with LOCK:
        tmp = DB_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(db, f)
        os.replace(tmp, DB_FILE)


def hash_pin(pin, salt):
    return hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(salt), 100_000).hex()


def pin_ok(site, pin):
    if not site or not pin:
        return False
    if "salt" in site:
        got = hash_pin(pin, site["salt"])
    else:
        got = hashlib.sha256(pin.encode()).hexdigest()
    return hmac.compare_digest(got, site.get("pin_hash", ""))


def get_owner_site(db, domain):
    domains = db["domains"]
    site = domains.get(domain)
    if not site:
        return None, None
    parent = site.get("parent")
    if parent and parent in domains:
        return parent, domains[parent]
    return domain, site


def find_parent_in_db(db, domain):
    parts = domain.split(".")
    for i in range(1, len(parts) - 1):
        cand = ".".join(parts[i:])
        if cand in db["domains"]:
            root_name, root_site = get_owner_site(db, cand)
            return root_name, root_site
    return None, None


def find_site(db, host):
    if host in db["domains"]:
        return host, db["domains"][host]
    for name, site in db["domains"].items():
        if host and site.get("dns", {}).get("cname") == host:
            return name, site
    return None, None


def guess_mime(name):
    known = {"wasm": "application/wasm", "js": "text/javascript", "mjs": "text/javascript", "json": "application/json", "svg": "image/svg+xml"}
    mime = known.get(name.rsplit(".", 1)[-1].lower()) or mimetypes.guess_type(name)[0] or "application/octet-stream"
    if mime.startswith("text/") or mime == "application/json":
        mime += "; charset=utf-8"
    return mime


def clean_subpath(raw_sub):
    sub = unquote(raw_sub).lstrip("/")
    if not sub or sub.endswith("/"):
        sub += "index.html"
    norm = posixpath.normpath("/" + sub).lstrip("/")
    if norm.startswith("..") or norm == ".":
        return "index.html"
    return norm


def storage_shim(domain):
    dom_json = json.dumps(domain)
    return (
        f'<base href="/site/{quote(domain)}/">'
        f'<script>(function(){{const P="ns_"+{dom_json}+":";'
        f'function mk(st){{return{{get length(){{let c=0;for(let i=0;i<st.length;i++)if(st.key(i).startsWith(P))c++;return c}},'
        f'key(n){{let k=[];for(let i=0;i<st.length;i++)if(st.key(i).startsWith(P))k.push(st.key(i).slice(P.length));return k[n]??null}},'
        f'getItem(k){{return st.getItem(P+k)}},setItem(k,v){{st.setItem(P+k,String(v))}},removeItem(k){{st.removeItem(P+k)}},'
        f'clear(){{let k=[];for(let i=0;i<st.length;i++)if(st.key(i).startsWith(P))k.push(st.key(i));k.forEach(x=>st.removeItem(x))}}}}}}'
        f'try{{const ls=mk(window.localStorage),ss=mk(window.sessionStorage);'
        f'Object.defineProperty(window,"localStorage",{{value:ls}});Object.defineProperty(window,"sessionStorage",{{value:ss}});'
        f'const CK=P+"__cookies__";Object.defineProperty(document,"cookie",{{configurable:true,'
        f'get(){{const m=JSON.parse(window.localStorage.getItem(CK)||"{{}}");const now=Date.now();let out=[],ch=false;'
        f'for(const[k,v]of Object.entries(m)){{if(v.e&&v.e<now){{delete m[k];ch=true}}else out.push(k+"="+v.v)}}'
        f'if(ch)window.localStorage.setItem(CK,JSON.stringify(m));return out.join("; ")}},'
        f'set(s){{const parts=String(s).split(";");const[kv,...attrs]=parts;const eq=kv.indexOf("=");if(eq<1)return;'
        f'const k=kv.slice(0,eq).trim(),v=kv.slice(eq+1).trim();const m=JSON.parse(window.localStorage.getItem(CK)||"{{}}");let exp=0;'
        f'for(const a of attrs){{const t=a.trim().toLowerCase();if(t.startsWith("max-age=")){{const sec=parseInt(t.slice(8),10);if(!isNaN(sec))exp=sec<=0?1:Date.now()+sec*1000}}'
        f'else if(t.startsWith("expires=")){{const d=Date.parse(a.trim().slice(8));if(!isNaN(d))exp=d}}}}'
        f'if(exp===1||exp&&exp<Date.now())delete m[k];else m[k]={{v,e:exp}};window.localStorage.setItem(CK,JSON.stringify(m))}}}})}}catch(e){{}}}})();</script>'
    )


def inject_html_runtime(raw_bytes, domain):
    text = raw_bytes.decode("utf-8", errors="replace")
    shim = storage_shim(domain)
    if "<head>" in text:
        text = text.replace("<head>", "<head>" + shim, 1)
    elif "<html" in text:
        idx = text.find(">")
        text = text[:idx + 1] + "<head>" + shim + "</head>" + text[idx + 1:]
    else:
        text = shim + text
    return text.encode("utf-8")


def cipher(data, nonce, key):
    out = bytearray()
    for n, i in enumerate(range(0, len(data), 32)):
        block = hashlib.sha256(key + nonce + n.to_bytes(4, "big")).digest()
        out.extend(a ^ b for a, b in zip(data[i:i + 32], block))
    return bytes(out)


def recv_exact(sock, size):
    buf = bytearray()
    while len(buf) < size:
        chunk = sock.recv(min(65536, size - len(buf)))
        if not chunk:
            raise ConnectionError("Connection closed")
        buf.extend(chunk)
    return bytes(buf)


def fetch_node(dns, domain, path):
    ip = ipaddress.IPv6Address(dns["aaaa"])
    if not ip.is_global or ip.ipv4_mapped:
        raise ValueError("Only global IPv6 addresses are allowed")
    key = dns["enc_key"].encode()
    nonce = os.urandom(16)
    enc = cipher(json.dumps({"domain": domain, "path": path}).encode(), nonce, key)
    packet = nonce + hmac.new(key, nonce + enc, hashlib.sha256).digest() + enc
    with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as s:
        s.settimeout(5)
        s.connect((str(ip), int(dns["port"])))
        s.sendall(len(packet).to_bytes(4, "big") + packet)
        size = int.from_bytes(recv_exact(s, 4), "big")
        if not 48 <= size <= MAX_BODY:
            raise ValueError("Invalid response size")
        resp = recv_exact(s, size)
    r_nonce, tag, body = resp[:16], resp[16:48], resp[48:]
    if not hmac.compare_digest(tag, hmac.new(key, r_nonce + body, hashlib.sha256).digest()):
        raise ValueError("HMAC verification failed")
    return json.loads(cipher(body, r_nonce, key))


def parse_github_input(repo_input, branch_input):
    raw = repo_input.strip().rstrip("/")
    if raw.endswith(".git"):
        raw = raw[:-4]
    subpath = ""
    branch = branch_input.strip()
    m = re.match(r"^(?:https?://)?(?:www\.)?github\.com/([^/]+)/([^/]+)(?:/tree/([^/]+)(?:/(.*))?)?$", raw, re.I)
    if m:
        owner, repo = m.group(1), m.group(2)
        if m.group(3) and not branch:
            branch = m.group(3)
        if m.group(4):
            subpath = m.group(4).strip("/")
        return owner, repo, branch, subpath
    m2 = re.match(r"^([a-zA-Z0-9_.-]+)/([a-zA-Z0-9_.-]+)$", raw)
    if m2:
        return m2.group(1), m2.group(2), branch, ""
    raise ValueError("Enter a valid GitHub repository URL or owner/repo.")


def import_github_files(repo_input, branch_input):
    owner, repo, branch, subpath = parse_github_input(repo_input, branch_input)
    branches = [branch] if branch else ["main", "master"]
    zip_bytes = None
    used_branch = ""
    for b in branches:
        url = f"https://codeload.github.com/{quote(owner)}/{quote(repo)}/zip/refs/heads/{quote(b)}"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "DomainRegistryBot/1.0"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                zip_bytes = resp.read(MAX_BODY + 1)
                if len(zip_bytes) > MAX_BODY:
                    raise ValueError("Repository size exceeds 16 MB limit.")
                used_branch = b
                break
        except urllib.error.HTTPError as e:
            if e.code == 404:
                continue
            raise ValueError(f"GitHub HTTP error: {e.code}")
    if not zip_bytes:
        raise ValueError("GitHub repository or branch not found.")

    files = {}
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        names = zf.namelist()
        if not names:
            raise ValueError("Repository is empty.")
        root_prefix = names[0].split("/", 1)[0] + "/"
        full_prefix = root_prefix + (subpath + "/" if subpath else "")
        for info in zf.infolist():
            if info.is_dir() or not info.filename.startswith(full_prefix):
                continue
            rel = info.filename[len(full_prefix):]
            if not rel or rel.startswith(".") or "/." in rel:
                continue
            if info.file_size > 4 * 1024 * 1024:
                continue
            data = zf.read(info.filename)
            files[rel] = {"b64": base64.b64encode(data).decode("ascii")}
    if not files:
        raise ValueError("No valid web files found in repository.")
    return files, f"{owner}/{repo}@{used_branch}"


def error_page(kind, host):
    h = f"<b>{html.escape(host)}</b>"
    title, text, code = {
        "nx": ("This site can’t be reached", f"{h}’s server IP address could not be found.", "DNS_PROBE_FINISHED_NXDOMAIN"),
        "404": (f"This {html.escape(host)} page can’t be found", f"No webpage was found for this address on {h}.", "HTTP ERROR 404"),
        "refused": ("This site can’t be reached", f"{h} refused to connect.", "ERR_CONNECTION_REFUSED"),
        "timeout": ("This site can’t be reached", f"{h} took too long to respond.", "ERR_CONNECTION_TIMED_OUT"),
        "bad": ("This page isn’t working", f"{h} sent an invalid response.", "ERR_INVALID_RESPONSE"),
    }[kind]
    icon = '<svg width="48" height="48" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg>'
    return f"""<!DOCTYPE html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(host)}</title><style>
:root{{color-scheme:light dark}}body{{font:15px/1.6 system-ui,sans-serif;background:#fff;color:#5f6368;margin:0;padding:14vh 24px}}
main{{max-width:540px;margin:auto}}h1{{font-size:24px;font-weight:500;color:#202124;margin:12px 0}}small{{display:block;margin:12px 0 32px}}
button{{float:right;background:#1a73e8;color:#fff;border:0;border-radius:20px;padding:9px 22px;cursor:pointer}}
@media(prefers-color-scheme:dark){{body{{background:#202124;color:#9aa0a6}}h1{{color:#e8eaed}}button{{background:#8ab4f8;color:#202124}}}}
</style><main><div>{icon}</div><h1>{title}</h1><p>{text}</p>
<p>Try:</p><ul><li>Checking the address for typos</li><li>Checking the connection</li></ul>
<small>{code}</small><button onclick="location.reload()">Reload</button></main>""".encode()


UI = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>New Tab</title>
<style>
:root{color-scheme:light dark;--bg:#fff;--bar:#f1f3f4;--fg:#202124;--mute:#5f6368;--line:#dadce0;--blue:#1a73e8;--card:#f8f9fa}
@media(prefers-color-scheme:dark){:root{--bg:#202124;--bar:#35363a;--fg:#e8eaed;--mute:#9aa0a6;--line:#5f6368;--blue:#8ab4f8;--card:#292a2d}}
*{box-sizing:border-box}[hidden]{display:none!important}
body{margin:0;height:100dvh;display:flex;flex-direction:column;font:14px system-ui,sans-serif;background:var(--bg);color:var(--fg)}
header{display:flex;align-items:center;gap:4px;padding:8px;background:var(--bar)}header form{flex:1;display:flex;min-width:0}
input,button{font:inherit;color:inherit}
input{width:100%;background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:9px}
#addr{border-radius:20px;padding:8px 16px}
button{cursor:pointer;background:none;border:0;border-radius:18px;padding:7px;display:inline-flex;align-items:center;justify-content:center}
button:hover{background:rgba(128,128,128,0.14)}
.main{background:var(--blue);color:var(--bg);padding:10px;width:100%;margin-top:12px;border-radius:8px;font-weight:600}
.main:hover{opacity:0.92;background:var(--blue)}
.sec{border:1px solid var(--line);padding:9px;width:100%;margin-top:8px;border-radius:8px}
#view{flex:1;overflow:auto;min-height:0}iframe{width:100%;height:100%;border:0;background:#fff;display:block}
.list{max-width:640px;margin:28px auto;padding:0 16px}
.tlds{display:flex;flex-wrap:wrap;gap:6px;margin-bottom:14px}
.chip{background:var(--card);border:1px solid var(--line);border-radius:99px;padding:4px 12px;font-size:13px;cursor:pointer;text-decoration:none;color:var(--blue)}
.res{display:block;padding:12px 0;border-bottom:1px solid var(--line);color:var(--mute);text-decoration:none}
.res b{display:block;font-size:17px;font-weight:500;color:var(--blue)}
aside{position:fixed;inset:0 0 0 auto;width:min(440px,100%);overflow:auto;padding:16px;background:var(--bg);border-left:1px solid var(--line);z-index:20}
nav{display:flex;gap:4px;margin:8px 0 12px}
nav button{flex:1;border-radius:8px;padding:8px}
nav button[aria-selected=true]{background:var(--bar);font-weight:600}
label{display:block;margin-top:10px;color:var(--mute);font-size:13px}
output{display:block;margin-top:10px;font-size:13px;font-weight:500}
.dom-list{margin-top:16px;border-top:1px solid var(--line);padding-top:12px}
.dom-item{display:flex;align-items:center;justify-content:space-between;gap:8px;padding:9px 10px;background:var(--card);border:1px solid var(--line);border-radius:8px;margin-top:6px}
.dom-name{font-weight:600;color:var(--blue);cursor:pointer;word-break:break-all}
.dom-meta{font-size:12px;color:var(--mute)}
.mini-btn{border:1px solid var(--line);border-radius:6px;padding:5px 10px;font-size:12px;gap:4px}
.box{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px;margin-top:12px}
.row{display:flex;gap:6px;align-items:center}
details{margin-top:12px;border:1px solid var(--line);border-radius:10px;padding:10px 12px;background:var(--card)}
summary{cursor:pointer;font-weight:600;font-size:13px;user-select:none}
</style></head><body>
<header>
<button onclick="history.back()" aria-label="Back"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="19" y1="12" x2="5" y2="12"/><polyline points="12 19 5 12 12 5"/></svg></button>
<button onclick="history.forward()" aria-label="Forward"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="5" y1="12" x2="19" y2="12"/><polyline points="12 5 19 12 12 19"/></svg></button>
<button onclick="render()" aria-label="Reload"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/></svg></button>
<form id="go"><input id="addr" aria-label="Address" placeholder="Search or enter domain" autocomplete="off" autocapitalize="off"></form>
<button onclick="togglePanel()" aria-label="Menu"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="5" r="1.5"/><circle cx="12" cy="12" r="1.5"/><circle cx="12" cy="19" r="1.5"/></svg></button>
</header>
<div id="view"></div>
<aside id="panel" hidden>
<div style="display:flex;justify-content:space-between;align-items:center">
<strong>Registry & Hosting</strong>
<button onclick="panel.hidden=true" aria-label="Close"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg></button>
</div>
<nav>
<button data-t="p1" aria-selected="true">Domain</button>
<button data-t="p2">GitHub Deploy</button>
<button data-t="p3">Backup</button>
</nav>

<section id="p1">
<div id="reg-view">
<label>Domain<input id="domain" placeholder="example.extension" autocapitalize="off"></label>
<label>Owner PIN (minimum 4 characters)<input id="pin" type="password" autocomplete="new-password"></label>
<button class="main" onclick="registerDomain()">Register Domain</button>
<output id="status1" role="status"></output>

<div class="dom-list">
<div style="display:flex;justify-content:space-between;align-items:center">
<span style="font-weight:600;font-size:13px">Registered Domains</span>
<button class="mini-btn" onclick="refreshDomains()">Refresh</button>
</div>
<div id="dom-items"></div>
</div>
</div>

<div id="manage-view" hidden>
<div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:8px">
<button class="mini-btn" onclick="closeManage()"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="19" y1="12" x2="5" y2="12"/><polyline points="12 19 5 12 12 5"/></svg> Back</button>
<strong id="m-title" style="color:var(--blue);word-break:break-all"></strong>
</div>

<label>Owner PIN<input id="m-pin" type="password" placeholder="Enter Owner PIN"></label>
<button class="sec" onclick="unlockManage()">Unlock Domain Settings</button>
<output id="status-m" role="status"></output>

<div id="m-body" hidden>
<div class="box">
<div style="font-weight:600;font-size:13px;margin-bottom:6px">Subdomains</div>
<div class="row">
<input id="sub-prefix" placeholder="blog" autocapitalize="off" style="flex:1">
<span id="sub-suffix" style="color:var(--mute);font-size:13px;white-space:nowrap"></span>
</div>
<button class="main" onclick="createSubdomain()">Create Subdomain</button>
<div id="sub-list" style="margin-top:10px"></div>
</div>

<details>
<summary>DNS Records</summary>
<label>Target Host<input id="rec-target" autocapitalize="off"></label>
<label>CNAME Record<input id="cname" placeholder="www.example.extension" autocapitalize="off"></label>
<label>AAAA Record (IPv6)<input id="aaaa" placeholder="2401:4900:..." autocapitalize="off"></label>
<label>Port<input id="port" type="number" min="1" max="65535" placeholder="9443"></label>
<label>Encryption Key<input id="enc_key" type="password"></label>
<button class="main" onclick="saveRecords()">Save DNS Records</button>
<button class="sec" onclick="clearRecords()">Clear DNS Records</button>
</details>
</div>
</div>
</section>

<section id="p2" hidden>
<label>Domain or Subdomain<input id="h-domain" placeholder="example.extension" autocapitalize="off"></label>
<label>Owner PIN<input id="h-pin" type="password"></label>
<label>GitHub Repository (URL or owner/repo)<input id="gh-repo" placeholder="https://github.com/username/repo" autocapitalize="off"></label>
<label>Branch (default: main/master)<input id="gh-branch" placeholder="main" autocapitalize="off"></label>
<button class="main" onclick="importGithub()">Import from GitHub</button>
<output id="status2" role="status"></output>
</section>

<section id="p3" hidden>
<button class="main" onclick="backup()">Download Registered Domains JSON</button>
<label style="margin-top:16px">Select Backup JSON<input id="restore-file" type="file" accept=".json"></label>
<button class="sec" onclick="restore()">Restore Domains JSON</button>
<output id="status3" role="status"></output>
</section>
</aside>

<script>
const $ = id => document.getElementById(id);
const val = id => $(id).value.trim();
const esc = s => String(s).replace(/[&<>"']/g, c => '&#' + c.charCodeAt(0) + ';');
let managedRoot = '';

function say(id, text, ok) {
  const el = $(id);
  el.textContent = text || '';
  el.style.color = ok === undefined ? '' : (ok ? '#34a853' : '#ea4335');
}

async function api(path, body) {
  try {
    const r = await fetch('/api/' + path, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(body || {})
    });
    return await r.json();
  } catch (e) {
    return {ok: false, message: 'Unable to connect to server.'};
  }
}

function showTab(tabId) {
  document.querySelectorAll('nav button').forEach(x => {
    x.setAttribute('aria-selected', x.dataset.t === tabId);
    $(x.dataset.t).hidden = x.dataset.t !== tabId;
  });
  if (tabId === 'p1') refreshDomains();
}

function togglePanel() {
  panel.hidden = !panel.hidden;
  if (!panel.hidden) refreshDomains();
}

async function render() {
  const q = decodeURIComponent(location.hash.slice(1));
  $('addr').value = q;
  document.title = q || 'New Tab';
  const view = $('view');
  view.innerHTML = '';
  const [host, ...rest] = q.replace(/^https?:\/\//i, '').split('/');
  if (q && /^([a-z0-9-]+\.)+[a-z0-9-]+$/i.test(host)) {
    const f = document.createElement('iframe');
    f.sandbox = 'allow-scripts allow-forms allow-modals allow-same-origin';
    f.src = '/site/' + host.toLowerCase() + '/' + rest.join('/');
    view.append(f);
    return;
  }
  const d = await api('search', {q});
  const tlds = (d.tlds || []).map(t => `<a class="chip" href="#.${encodeURIComponent(t)}">.${esc(t)}</a>`).join('');
  const list = (d.results || []).map(r =>
    `<a class="res" href="#${encodeURIComponent(r.domain)}"><b>${esc(r.domain)}</b>${r.github ? esc(r.github) : 'Ready'}${r.cname ? ' • ' + esc(r.cname) : ''}</a>`
  ).join('');
  view.innerHTML = '<div class="list">' + (tlds ? '<div class="tlds">' + tlds + '</div>' : '') +
    '<p style="color:var(--mute)">' + (d.results || []).length + ' domains</p>' + list + '</div>';
}

window.onhashchange = render;
$('go').onsubmit = e => {
  e.preventDefault();
  const h = encodeURIComponent(val('addr'));
  if (location.hash.slice(1) === h) render();
  else location.hash = h;
};

document.querySelectorAll('nav button').forEach(b => b.onclick = () => showTab(b.dataset.t));

async function registerDomain() {
  const domain = val('domain').toLowerCase();
  const pin = val('pin');
  const d = await api('register', {domain, pin});
  say('status1', d.message, d.ok);
  if (d.ok) {
    $('h-domain').value = domain;
    $('h-pin').value = pin;
    refreshDomains();
  }
}

async function refreshDomains() {
  const d = await api('domains', {});
  const box = $('dom-items');
  if (!d.ok || !d.domains || d.domains.length === 0) {
    box.innerHTML = '<p class="dom-meta">No domains registered yet.</p>';
    return;
  }
  box.innerHTML = d.domains.map(item =>
    `<div class="dom-item">
      <div>
        <div class="dom-name" onclick="openSite('${esc(item.domain)}')">${esc(item.domain)}</div>
        <div class="dom-meta">${item.sub_count ? item.sub_count + ' subdomains • ' : ''}${item.github ? esc(item.github) : 'No repository'}</div>
      </div>
      <button class="mini-btn" onclick="openManage('${esc(item.domain)}')">Manage</button>
    </div>`
  ).join('');
}

function openSite(dom) {
  panel.hidden = true;
  location.hash = encodeURIComponent(dom);
  render();
}

function openManage(dom) {
  managedRoot = dom;
  $('reg-view').hidden = true;
  $('manage-view').hidden = false;
  $('m-title').textContent = dom;
  $('sub-suffix').textContent = '.' + dom;
  $('rec-target').value = dom;
  $('m-pin').value = val('pin');
  $('m-body').hidden = true;
  say('status-m', '');
  if (val('m-pin')) unlockManage();
}

function closeManage() {
  $('manage-view').hidden = true;
  $('reg-view').hidden = false;
  refreshDomains();
}

async function unlockManage() {
  const pin = val('m-pin');
  const d = await api('manage_info', {domain: managedRoot, pin});
  say('status-m', d.message, d.ok);
  if (!d.ok) return;
  $('m-body').hidden = false;
  $('h-domain').value = managedRoot;
  $('h-pin').value = pin;
  renderManageData(d);
}

function renderManageData(d) {
  const dns = d.dns || {};
  $('cname').value = dns.cname || '';
  $('aaaa').value = dns.aaaa || '';
  $('port').value = dns.port || '';
  $('enc_key').value = dns.enc_key || '';
  const subs = d.subdomains || [];
  $('sub-list').innerHTML = subs.length === 0
    ? '<p class="dom-meta">No subdomains created yet.</p>'
    : subs.map(s =>
      `<div class="dom-item">
        <div>
          <div class="dom-name" onclick="openSite('${esc(s.domain)}')">${esc(s.domain)}</div>
          <div class="dom-meta">${s.github ? esc(s.github) : 'No repository'}</div>
        </div>
        <div class="row">
          <button class="mini-btn" onclick="loadTargetRecords('${esc(s.domain)}')">Records</button>
          <button class="mini-btn" onclick="deployFor('${esc(s.domain)}')">Deploy</button>
        </div>
      </div>`
    ).join('');
}

async function createSubdomain() {
  const prefix = val('sub-prefix').toLowerCase();
  const pin = val('m-pin');
  const d = await api('subdomain_create', {parent: managedRoot, prefix, pin});
  say('status-m', d.message, d.ok);
  if (d.ok) {
    $('sub-prefix').value = '';
    unlockManage();
  }
}

async function loadTargetRecords(targetDom) {
  $('rec-target').value = targetDom;
  const d = await api('manage_info', {domain: targetDom, pin: val('m-pin')});
  say('status-m', d.ok ? 'Loaded DNS records for ' + targetDom + '.' : d.message, d.ok);
  if (d.ok) {
    const dns = d.dns || {};
    $('cname').value = dns.cname || '';
    $('aaaa').value = dns.aaaa || '';
    $('port').value = dns.port || '';
    $('enc_key').value = dns.enc_key || '';
  }
}

async function saveRecords() {
  const target = val('rec-target').toLowerCase() || managedRoot;
  const pin = val('m-pin');
  const dns = {
    cname: val('cname').toLowerCase(),
    aaaa: val('aaaa'),
    port: val('port'),
    enc_key: val('enc_key')
  };
  const d = await api('records_update', {domain: target, pin, dns});
  say('status-m', d.message, d.ok);
}

async function clearRecords() {
  $('cname').value = '';
  $('aaaa').value = '';
  $('port').value = '';
  $('enc_key').value = '';
  await saveRecords();
}

function deployFor(targetDom) {
  $('h-domain').value = targetDom;
  $('h-pin').value = val('m-pin');
  showTab('p2');
}

async function importGithub() {
  const domain = val('h-domain').toLowerCase();
  const pin = val('h-pin');
  const repo = val('gh-repo');
  const branch = val('gh-branch');
  say('status2', 'Importing from GitHub...', true);
  const d = await api('github_import', {domain, pin, repo, branch});
  say('status2', d.message, d.ok);
  if (d.ok) {
    refreshDomains();
    openSite(domain);
  }
}

async function backup() {
  const d = await api('backup', {});
  say('status3', d.message, d.ok);
  if (!d.ok) return;
  const a = document.createElement('a');
  a.href = URL.createObjectURL(new Blob([JSON.stringify(d.data, null, 2)], {type: 'application/json'}));
  a.download = 'registered_domains.json';
  a.click();
}

async function restore() {
  const f = $('restore-file').files[0];
  if (!f) return say('status3', 'Please select a JSON file first.', false);
  try {
    const parsed = JSON.parse(await f.text());
    const d = await api('restore', {data: parsed});
    say('status3', d.message, d.ok);
    if (d.ok) {
      refreshDomains();
      render();
    }
  } catch (e) {
    say('status3', 'Invalid JSON file.', false);
  }
}

render();
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    timeout = 20

    def send(self, body, mime, status=200, site=False, cors=False):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        if site or cors:
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
        if site:
            self.send_header("Content-Security-Policy", "sandbox allow-scripts allow-forms allow-modals allow-same-origin")
        self.end_headers()
        self.wfile.write(body)

    def reply(self, ok, message="", status=200, cors=False, **extra):
        self.send(json.dumps({"ok": ok, "message": message, **extra}).encode(), "application/json", status=status, cors=cors)

    def error(self, kind, host, status):
        self.send(error_page(kind, host), "text/html; charset=utf-8", status, site=True)

    def do_OPTIONS(self):
        self.send(b"", "text/plain", status=204, cors=True)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if path == "/":
            return self.send(UI.encode(), "text/html; charset=utf-8")

        if path == "/api/v1/resolve":
            dom = qs.get("domain", [""])[0].strip().lower()
            if not dom:
                return self.reply(False, "Domain parameter is required.", status=400, cors=True)
            db = load_db()
            name, site = find_site(db, dom)
            if not site:
                return self.reply(True, "NXDOMAIN", cors=True, exists=False, domain=dom)
            dns = site.get("dns", {})
            ext_mode = bool(dns.get("aaaa") and dns.get("port"))
            info = {
                "exists": True,
                "domain": name,
                "parent": site.get("parent", ""),
                "tld": name.rsplit(".", 1)[-1],
                "cname": dns.get("cname", ""),
                "site_url": f"/site/{quote(name)}/"
            }
            if ext_mode:
                info["aaaa"] = dns.get("aaaa", "")
                info["port"] = int(dns.get("port", 0))
            return self.reply(True, "NOERROR", cors=True, **info)

        if path == "/api/v1/search":
            q = qs.get("q", [""])[0].strip().lower()
            db = load_db()
            results = []
            for name, s in db["domains"].items():
                cname = s.get("dns", {}).get("cname", "")
                if not q or (name.endswith(q) if q.startswith(".") else (q in name or q in cname)):
                    results.append({
                        "domain": name,
                        "parent": s.get("parent", ""),
                        "tld": name.rsplit(".", 1)[-1],
                        "site_url": f"/site/{quote(name)}/"
                    })
            return self.reply(True, "OK", cors=True, query=q, count=len(results), results=results)

        if path == "/api/v1/tlds":
            db = load_db()
            tlds = sorted({name.rsplit(".", 1)[-1] for name in db["domains"]})
            return self.reply(True, "OK", cors=True, count=len(tlds), tlds=tlds)

        if not path.startswith("/site/"):
            return self.error("404", self.headers.get("Host", "localhost"), 404)

        host, slash, raw_sub = path[6:].partition("/")
        host = unquote(host).lower()
        if not slash:
            self.send_response(301)
            self.send_header("Location", f"/site/{quote(host)}/")
            self.send_header("Content-Length", "0")
            return self.end_headers()

        sub = clean_subpath(raw_sub)
        name, site = find_site(load_db(), host)
        if not site:
            return self.error("nx", host, 404)

        dns = site.get("dns", {})
        if dns.get("aaaa") and dns.get("port"):
            try:
                ext = fetch_node(dns, name, "/" + sub)
                body = base64.b64decode(ext["b64"]) if "b64" in ext else ext["html"].encode()
                mime = str(ext.get("mime", "text/html; charset=utf-8"))
                if "\r" in mime or "\n" in mime:
                    raise ValueError("Invalid MIME header")
            except socket.timeout:
                return self.error("timeout", host, 504)
            except OSError:
                return self.error("refused", host, 502)
            except Exception:
                return self.error("bad", host, 502)
            if mime.startswith("text/html"):
                body = inject_html_runtime(body, name)
            return self.send(body, mime, site=True)

        entry = site.get("files", {}).get(sub)
        if not entry:
            return self.error("404", host, 404)
        body = base64.b64decode(entry["b64"])
        mime = guess_mime(sub)
        if mime.startswith("text/html"):
            body = inject_html_runtime(body, name)
        self.send(body, mime, site=True)

    def do_POST(self):
        try:
            size = int(self.headers.get("Content-Length", 0))
            if not 0 < size <= MAX_BODY:
                return self.reply(False, "Request body is empty or exceeds size limit.")
            if not self.headers.get("Content-Type", "").startswith("application/json"):
                return self.reply(False, "Invalid content type.")
            data = json.loads(self.rfile.read(size))
            with LOCK:
                self.api(urlparse(self.path).path, data)
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            self.reply(False, str(e) or "Invalid request payload.")

    def api(self, path, p):
        db = load_db()

        if path == "/api/search":
            q = p.get("q", "").strip().lower()
            tlds = sorted({name.rsplit(".", 1)[-1] for name in db["domains"]})
            results = []
            for name, s in db["domains"].items():
                cname = s.get("dns", {}).get("cname", "")
                if not q or (name.endswith(q) if q.startswith(".") else (q in name or q in cname)):
                    results.append({"domain": name, "github": s.get("github", ""), "cname": cname})
            return self.reply(True, results=results, tlds=tlds)

        if path == "/api/domains":
            items = []
            for name, s in db["domains"].items():
                if s.get("parent"):
                    continue
                sub_count = sum(1 for v in db["domains"].values() if v.get("parent") == name)
                items.append({
                    "domain": name,
                    "sub_count": sub_count,
                    "github": s.get("github", "")
                })
            return self.reply(True, domains=items)

        if path == "/api/backup":
            return self.reply(True, f"Backup ready for {len(db['domains'])} domains.", data=db)

        if path == "/api/restore":
            new = p.get("data")
            if not isinstance(new, dict) or not isinstance(new.get("domains"), dict):
                return self.reply(False, "Invalid backup JSON format.")
            for name, s in new["domains"].items():
                if not DOMAIN_RE.match(name) or not isinstance(s, dict):
                    return self.reply(False, f"Invalid domain record: {name}")
                for f in s.get("files", {}).values():
                    base64.b64decode(f["b64"], validate=True)
            save_db(new)
            return self.reply(True, f"Restored {len(new['domains'])} domains.")

        if path == "/api/register":
            domain = p.get("domain", "").strip().lower()
            pin = p.get("pin", "")
            if not DOMAIN_RE.match(domain) or len(pin) < 4:
                return self.reply(False, "Enter a valid domain (example.extension) and a PIN of at least 4 characters.")
            if domain in db["domains"]:
                return self.reply(False, "Already registered.")
            parent_name, _ = find_parent_in_db(db, domain)
            if parent_name:
                return self.reply(False, f"Subdomain of {parent_name}. Create it from the Manage panel.")
            salt = os.urandom(16).hex()
            db["domains"][domain] = {
                "salt": salt,
                "pin_hash": hash_pin(pin, salt),
                "dns": {},
                "files": {}
            }
            save_db(db)
            return self.reply(True, f"{domain} registered successfully.")

        if path == "/api/manage_info":
            domain = p.get("domain", "").strip().lower()
            pin = p.get("pin", "")
            site = db["domains"].get(domain)
            _, owner_site = get_owner_site(db, domain)
            if not site or not owner_site:
                return self.reply(False, "Domain not found.")
            if not pin_ok(owner_site, pin):
                return self.reply(False, "Invalid Owner PIN.")
            subs = [
                {"domain": k, "github": v.get("github", "")}
                for k, v in db["domains"].items()
                if v.get("parent") == domain
            ]
            return self.reply(True, "Verified.", dns=site.get("dns", {}), github=site.get("github", ""), subdomains=subs)

        if path == "/api/subdomain_create":
            parent = p.get("parent", "").strip().lower()
            prefix = p.get("prefix", "").strip().lower()
            pin = p.get("pin", "")
            root_name, owner_site = get_owner_site(db, parent)
            if not owner_site:
                return self.reply(False, "Parent domain not found.")
            if not pin_ok(owner_site, pin):
                return self.reply(False, "Invalid Owner PIN.")
            if not SUB_LABEL_RE.match(prefix):
                return self.reply(False, "Enter a valid subdomain label (e.g., blog or app).")
            sub_domain = f"{prefix}.{parent}"
            if not DOMAIN_RE.match(sub_domain):
                return self.reply(False, "Invalid subdomain format.")
            if sub_domain in db["domains"]:
                return self.reply(False, "Already registered.")
            db["domains"][sub_domain] = {
                "parent": root_name,
                "dns": {},
                "files": {}
            }
            save_db(db)
            return self.reply(True, f"{sub_domain} created.")

        if path == "/api/records_update":
            domain = p.get("domain", "").strip().lower()
            pin = p.get("pin", "")
            site = db["domains"].get(domain)
            _, owner_site = get_owner_site(db, domain)
            if not site or not owner_site:
                return self.reply(False, "Domain not found.")
            if not pin_ok(owner_site, pin):
                return self.reply(False, "Invalid Owner PIN.")
            d = p.get("dns", {})
            cname = d.get("cname", "").strip().lower()
            if cname and not (DOMAIN_RE.match(cname) and cname.endswith("." + domain) and cname not in db["domains"]):
                return self.reply(False, f"CNAME must end with .{domain} and not be registered.")
            aaaa = d.get("aaaa", "").strip()
            port_raw = str(d.get("port", "")).strip()
            enc_key = d.get("enc_key", "").strip()
            dns = {}
            if cname:
                dns["cname"] = cname
            if aaaa or port_raw or enc_key:
                if not (aaaa and port_raw and enc_key):
                    return self.reply(False, "Provide IPv6 address, Port, and Encryption Key together, or clear all fields.")
                ip = ipaddress.IPv6Address(aaaa)
                if not ip.is_global or ip.ipv4_mapped:
                    return self.reply(False, "Enter a valid global IPv6 address.")
                port_num = int(port_raw)
                if not 0 < port_num < 65536:
                    return self.reply(False, "Port must be between 1 and 65535.")
                dns.update(aaaa=str(ip), port=port_num, enc_key=enc_key)
            site["dns"] = dns
            save_db(db)
            return self.reply(True, f"DNS records updated for {domain}.")

        if path == "/api/github_import":
            domain = p.get("domain", "").strip().lower()
            pin = p.get("pin", "")
            site = db["domains"].get(domain)
            _, owner_site = get_owner_site(db, domain)
            if not site or not owner_site:
                return self.reply(False, "Domain or subdomain is not registered.")
            if not pin_ok(owner_site, pin):
                return self.reply(False, "Invalid Owner PIN.")
            files, ref = import_github_files(p.get("repo", ""), p.get("branch", ""))
            site["files"] = files
            site["github"] = ref
            save_db(db)
            return self.reply(True, f"Deployed {len(files)} files from {ref} to {domain}.")

        self.reply(False, "Unknown request.")

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    print(f"Running on port {PORT}")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
