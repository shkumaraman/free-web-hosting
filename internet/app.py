import os, re, io, json, socket, hashlib, hmac, base64, threading, mimetypes, ipaddress, html, zipfile
import urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote, quote

PORT = int(os.environ.get("PORT", 10000))
DB_FILE = "registry.json"
LOCK = threading.RLock()
MAX_BODY = 16 * 1024 * 1024
DOMAIN_RE = re.compile(r"^(?=.{3,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9-]{1,63}$")


def load_db():
    with LOCK:
        if not os.path.exists(DB_FILE):
            return {"domains": {}}
        with open(DB_FILE, encoding="utf-8") as f:
            return json.load(f)


def save_db(db):
    with LOCK:
        with open(DB_FILE + ".tmp", "w", encoding="utf-8") as f:
            json.dump(db, f)
        os.replace(DB_FILE + ".tmp", DB_FILE)


def hash_pin(pin, salt):
    return hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(salt), 100_000).hex()


def pin_ok(site, pin):
    if "salt" in site:
        got = hash_pin(pin, site["salt"])
    else:
        got = hashlib.sha256(pin.encode()).hexdigest()
    return hmac.compare_digest(got, site.get("pin_hash", ""))


def find_site(db, host):
    if host in db["domains"]:
        return host, db["domains"][host]
    for name, site in db["domains"].items():
        if host and site.get("dns", {}).get("cname") == host:
            return name, site
    return None, None


def guess_mime(name):
    known = {"wasm": "application/wasm", "js": "text/javascript", "mjs": "text/javascript", "json": "application/json"}
    mime = known.get(name.rsplit(".", 1)[-1].lower()) or mimetypes.guess_type(name)[0] or "application/octet-stream"
    if mime.startswith("text/") or mime == "application/json":
        mime += "; charset=utf-8"
    return mime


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
            raise ConnectionError("connection closed")
        buf.extend(chunk)
    return bytes(buf)


def fetch_node(dns, domain, path):
    ip = ipaddress.IPv6Address(dns["aaaa"])
    if not ip.is_global or ip.ipv4_mapped:
        raise ValueError("only public IPv6 allowed")
    key = dns["enc_key"].encode()
    nonce = os.urandom(16)
    enc = cipher(json.dumps({"domain": domain, "path": path}).encode(), nonce, key)
    packet = nonce + hmac.new(key, nonce + enc, hashlib.sha256).digest() + enc
    with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as s:
        s.settimeout(5)
        s.connect((str(ip), dns["port"]))
        s.sendall(len(packet).to_bytes(4, "big") + packet)
        size = int.from_bytes(recv_exact(s, 4), "big")
        if not 48 <= size <= MAX_BODY:
            raise ValueError("bad response size")
        resp = recv_exact(s, size)
    r_nonce, tag, body = resp[:16], resp[16:48], resp[48:]
    if not hmac.compare_digest(tag, hmac.new(key, r_nonce + body, hashlib.sha256).digest()):
        raise ValueError("HMAC mismatch")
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
    raise ValueError("Sahi GitHub repo URL ya owner/repo dalein.")


def import_github_files(repo_input, branch_input):
    owner, repo, branch, subpath = parse_github_input(repo_input, branch_input)
    branches = [branch] if branch else ["main", "master"]
    zip_bytes = None
    used_branch = ""
    for b in branches:
        url = f"https://codeload.github.com/{quote(owner)}/{quote(repo)}/zip/refs/heads/{quote(b)}"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "BharatRegistryBot/1.0"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                zip_bytes = resp.read(MAX_BODY + 1)
                if len(zip_bytes) > MAX_BODY:
                    raise ValueError("Repository size 16MB se zyada hai.")
                used_branch = b
                break
        except urllib.error.HTTPError as e:
            if e.code == 404:
                continue
            raise ValueError(f"GitHub error: {e.code}")
    if not zip_bytes:
        raise ValueError("GitHub repository ya branch nahi mili.")

    files = {}
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        names = zf.namelist()
        if not names:
            raise ValueError("Repository khali hai.")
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
        raise ValueError("Repository me koi valid web file nahi mili.")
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
input,select,button{font:inherit;color:inherit}
input,select{width:100%;background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:9px}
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
aside{position:fixed;inset:0 0 0 auto;width:min(420px,100%);overflow:auto;padding:16px;background:var(--bg);border-left:1px solid var(--line);z-index:20}
nav{display:flex;gap:4px;margin:8px 0 12px}
nav button{flex:1;border-radius:8px;padding:8px}
nav button[aria-selected=true]{background:var(--bar);font-weight:600}
label{display:block;margin-top:10px;color:var(--mute);font-size:13px}
output{display:block;margin-top:10px;font-size:13px;font-weight:500}
.dom-list{margin-top:16px;border-top:1px solid var(--line);padding-top:12px}
.dom-item{display:flex;align-items:center;justify-content:space-between;gap:8px;padding:8px 10px;background:var(--card);border:1px solid var(--line);border-radius:8px;margin-top:6px}
.dom-name{font-weight:600;color:var(--blue);cursor:pointer;word-break:break-all}
.dom-meta{font-size:12px;color:var(--mute)}
.mini-btn{border:1px solid var(--line);border-radius:6px;padding:4px 10px;font-size:12px}
</style></head><body>
<header>
<button onclick="history.back()" aria-label="Back"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="19" y1="12" x2="5" y2="12"/><polyline points="12 19 5 12 12 5"/></svg></button>
<button onclick="history.forward()" aria-label="Forward"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="5" y1="12" x2="19" y2="12"/><polyline points="12 5 19 12 12 19"/></svg></button>
<button onclick="render()" aria-label="Reload"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/></svg></button>
<form id="go"><input id="addr" aria-label="Address" placeholder="Domain dalein ya search karein" autocomplete="off" autocapitalize="off"></form>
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
<label>Domain<input id="domain" placeholder="name.extension" autocapitalize="off"></label>
<label>Owner PIN (kam se kam 4)<input id="pin" type="password" autocomplete="new-password"></label>
<label>Mode<select id="mode"><option value="BUILTIN">Built-in hosting</option><option value="IPV6_PORT">External IPv6 node</option></select></label>
<label>CNAME (optional, jaise www.name.ext)<input id="cname" autocapitalize="off"></label>
<div id="ext" hidden>
<label>IPv6 address<input id="aaaa" autocapitalize="off"></label>
<label>Port<input id="port" type="number" min="1" max="65535"></label>
<label>Encryption key<input id="enc_key" type="password"></label>
</div>
<button class="main" onclick="save(false)">Register Domain</button>
<button class="sec" onclick="save(true)">Update Existing Records</button>
<output id="status1" role="status"></output>
<div class="dom-list">
<div style="display:flex;justify-content:space-between;align-items:center">
<span style="font-weight:600;font-size:13px">Registered Domains</span>
<button class="mini-btn" onclick="refreshDomains()">Refresh</button>
</div>
<div id="dom-items"></div>
</div>
</section>
<section id="p2" hidden>
<label>Domain<input id="h-domain" placeholder="name.extension" autocapitalize="off"></label>
<label>Owner PIN<input id="h-pin" type="password"></label>
<label>GitHub Repository (URL ya owner/repo)<input id="gh-repo" placeholder="https://github.com/username/repo" autocapitalize="off"></label>
<label>Branch (optional, default main/master)<input id="gh-branch" placeholder="main" autocapitalize="off"></label>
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

function say(num, text, ok) {
  const el = $('status' + num);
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
    return {ok: false, message: 'Server se connect nahi hua.'};
  }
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
    f.sandbox = 'allow-scripts allow-forms allow-modals';
    f.src = '/site/' + host.toLowerCase() + '/' + rest.join('/');
    view.append(f);
    return;
  }
  const d = await api('search', {q});
  const tlds = (d.tlds || []).map(t => `<a class="chip" href="#.${encodeURIComponent(t)}">.${esc(t)}</a>`).join('');
  const list = (d.results || []).map(r =>
    `<a class="res" href="#${encodeURIComponent(r.domain)}"><b>${esc(r.domain)}</b>${esc(r.mode)}${r.cname ? ' • ' + esc(r.cname) : ''}</a>`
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

document.querySelectorAll('nav button').forEach(b => b.onclick = () => {
  document.querySelectorAll('nav button').forEach(x => {
    x.setAttribute('aria-selected', x === b);
    $(x.dataset.t).hidden = x !== b;
  });
  if (b.dataset.t === 'p1') refreshDomains();
});

$('mode').onchange = () => $('ext').hidden = val('mode') !== 'IPV6_PORT';

const fields = ['mode', 'cname', 'aaaa', 'port', 'enc_key'];
async function save(isUpdate) {
  const domain = val('domain').toLowerCase();
  const pin = val('pin');
  const dns = Object.fromEntries(fields.map(f => [f, val(f)]));
  const d = await api('register', {domain, pin, dns, update: isUpdate});
  say(1, d.message, d.ok);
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
    box.innerHTML = '<p class="dom-meta">Abhi koi domain registered nahi hai.</p>';
    return;
  }
  box.innerHTML = d.domains.map(item =>
    `<div class="dom-item">
      <div>
        <div class="dom-name" onclick="openSite('${esc(item.domain)}')">${esc(item.domain)}</div>
        <div class="dom-meta">${esc(item.mode)}${item.github ? ' • ' + esc(item.github) : ''}</div>
      </div>
      <button class="mini-btn" onclick="selectForEdit('${esc(item.domain)}')">Edit</button>
    </div>`
  ).join('');
}

function openSite(dom) {
  panel.hidden = true;
  location.hash = encodeURIComponent(dom);
  render();
}

async function selectForEdit(dom) {
  $('domain').value = dom;
  $('h-domain').value = dom;
  const pin = val('pin');
  if (!pin) {
    say(1, 'Edit karne ke liye upar Owner PIN dalein aur phir Edit dabayein.', false);
    return;
  }
  const d = await api('domain', {domain: dom, pin});
  say(1, d.message, d.ok);
  if (!d.ok) return;
  fields.forEach(f => $(f).value = d.dns[f] ?? '');
  if (!val('mode')) $('mode').value = 'BUILTIN';
  $('mode').onchange();
  if (d.github) $('gh-repo').value = d.github.split('@')[0];
}

async function importGithub() {
  const domain = val('h-domain').toLowerCase();
  const pin = val('h-pin');
  const repo = val('gh-repo');
  const branch = val('gh-branch');
  say(2, 'GitHub se import ho raha hai...', true);
  const d = await api('github_import', {domain, pin, repo, branch});
  say(2, d.message, d.ok);
  if (d.ok) {
    refreshDomains();
    openSite(domain);
  }
}

async function backup() {
  const d = await api('backup', {});
  say(3, d.message, d.ok);
  if (!d.ok) return;
  const a = document.createElement('a');
  a.href = URL.createObjectURL(new Blob([JSON.stringify(d.data, null, 2)], {type: 'application/json'}));
  a.download = 'registered_domains.json';
  a.click();
}

async function restore() {
  const f = $('restore-file').files[0];
  if (!f) return say(3, 'Pehle JSON file chunein.', false);
  try {
    const parsed = JSON.parse(await f.text());
    const d = await api('restore', {data: parsed});
    say(3, d.message, d.ok);
    if (d.ok) {
      refreshDomains();
      render();
    }
  } catch (e) {
    say(3, 'Valid JSON file nahi hai.', false);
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
            self.send_header("Content-Security-Policy", "sandbox allow-scripts allow-forms allow-modals")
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
                return self.reply(False, "domain parameter required", status=400, cors=True)
            db = load_db()
            name, site = find_site(db, dom)
            if not site:
                return self.reply(True, "NXDOMAIN", cors=True, exists=False, domain=dom)
            dns = site.get("dns", {})
            mode = dns.get("mode", "BUILTIN")
            info = {
                "exists": True,
                "domain": name,
                "tld": name.rsplit(".", 1)[-1],
                "mode": mode,
                "cname": dns.get("cname", ""),
                "site_url": f"/site/{quote(name)}/"
            }
            if mode == "IPV6_PORT":
                info["aaaa"] = dns.get("aaaa", "")
                info["port"] = dns.get("port", 0)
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
                        "tld": name.rsplit(".", 1)[-1],
                        "mode": s.get("dns", {}).get("mode", "BUILTIN"),
                        "site_url": f"/site/{quote(name)}/"
                    })
            return self.reply(True, "OK", cors=True, query=q, count=len(results), results=results)

        if path == "/api/v1/tlds":
            db = load_db()
            tlds = sorted({name.rsplit(".", 1)[-1] for name in db["domains"]})
            return self.reply(True, "OK", cors=True, count=len(tlds), tlds=tlds)

        if not path.startswith("/site/"):
            return self.error("404", self.headers.get("Host", "localhost"), 404)

        host, slash, sub = path[6:].partition("/")
        host = unquote(host).lower()
        if not slash:
            self.send_response(301)
            self.send_header("Location", f"/site/{quote(host)}/")
            self.send_header("Content-Length", "0")
            return self.end_headers()
        sub = unquote(sub)
        if not sub or sub.endswith("/"):
            sub += "index.html"
        name, site = find_site(load_db(), host)
        if not site:
            return self.error("nx", host, 404)
        dns = site.get("dns", {})
        if dns.get("mode") == "IPV6_PORT":
            try:
                ext = fetch_node(dns, name, "/" + sub)
                body = base64.b64decode(ext["b64"]) if "b64" in ext else ext["html"].encode()
                mime = str(ext.get("mime", "text/html; charset=utf-8"))
                if "\r" in mime or "\n" in mime:
                    raise ValueError("bad mime")
            except socket.timeout:
                return self.error("timeout", host, 504)
            except OSError:
                return self.error("refused", host, 502)
            except Exception:
                return self.error("bad", host, 502)
            return self.send(body, mime, site=True)
        entry = site.get("files", {}).get(sub)
        if not entry:
            return self.error("404", host, 404)
        self.send(base64.b64decode(entry["b64"]), guess_mime(sub), site=True)

    def do_POST(self):
        try:
            size = int(self.headers.get("Content-Length", 0))
            if not 0 < size <= MAX_BODY:
                return self.reply(False, "Request bahut badi hai ya khali hai.")
            if not self.headers.get("Content-Type", "").startswith("application/json"):
                return self.reply(False, "Invalid request.")
            data = json.loads(self.rfile.read(size))
            with LOCK:
                self.api(urlparse(self.path).path, data)
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            self.reply(False, str(e) or "Invalid data. Fields check karein.")

    def api(self, path, p):
        db = load_db()

        if path == "/api/search":
            q = p.get("q", "").strip().lower()
            tlds = sorted({name.rsplit(".", 1)[-1] for name in db["domains"]})
            results = []
            for name, s in db["domains"].items():
                dns = s.get("dns", {})
                cname = dns.get("cname", "")
                if not q or (name.endswith(q) if q.startswith(".") else (q in name or q in cname)):
                    results.append({"domain": name, "mode": dns.get("mode", "BUILTIN"), "cname": cname})
            return self.reply(True, results=results, tlds=tlds)

        if path == "/api/domains":
            items = []
            for name, s in db["domains"].items():
                items.append({
                    "domain": name,
                    "mode": s.get("dns", {}).get("mode", "BUILTIN"),
                    "github": s.get("github", "")
                })
            return self.reply(True, domains=items)

        if path == "/api/backup":
            return self.reply(True, f"{len(db['domains'])} domains backup ready.", data=db)

        if path == "/api/restore":
            new = p.get("data")
            if not isinstance(new, dict) or not isinstance(new.get("domains"), dict):
                return self.reply(False, "Invalid backup JSON format.")
            for name, s in new["domains"].items():
                if not DOMAIN_RE.match(name) or not isinstance(s.get("pin_hash"), str):
                    return self.reply(False, f"Invalid record: {name}")
                for f in s.get("files", {}).values():
                    base64.b64decode(f["b64"], validate=True)
            save_db(new)
            return self.reply(True, f"{len(new['domains'])} domains restore ho gaye.")

        domain = p.get("domain", "").strip().lower()
        pin = p.get("pin", "")
        site = db["domains"].get(domain)

        if path == "/api/register":
            is_update = bool(p.get("update"))
            if not DOMAIN_RE.match(domain) or len(pin) < 4:
                return self.reply(False, "Sahi domain (name.extension) aur 4+ PIN dalein.")
            if not is_update and site:
                return self.reply(False, "Already registered.")
            if is_update and not site:
                return self.reply(False, "Yeh domain abhi registered nahi hai.")
            if site and not pin_ok(site, pin):
                return self.reply(False, "Galat Owner PIN.")

            d = p.get("dns", {})
            dns = {"mode": "IPV6_PORT" if d.get("mode") == "IPV6_PORT" else "BUILTIN", "cname": d.get("cname", "").strip().lower()}
            c = dns["cname"]
            if c and not (DOMAIN_RE.match(c) and c.endswith("." + domain) and c not in db["domains"]):
                return self.reply(False, f"CNAME .{domain} par khatam hona chahiye aur free hona chahiye.")
            if dns["mode"] == "IPV6_PORT":
                ipaddress.IPv6Address(d.get("aaaa", ""))
                dns.update(aaaa=d["aaaa"].strip(), port=int(d["port"]), enc_key=d.get("enc_key", ""))
                if not 0 < dns["port"] < 65536 or not dns["enc_key"]:
                    return self.reply(False, "Sahi IPv6, Port aur Encryption Key dalein.")

            if not site:
                salt = os.urandom(16).hex()
                site = db["domains"][domain] = {"salt": salt, "pin_hash": hash_pin(pin, salt), "files": {}}
            site["dns"] = dns
            save_db(db)
            return self.reply(True, f"{domain} {'update' if is_update else 'register'} ho gaya.")

        if not site:
            return self.reply(False, "Yeh domain registered nahi hai.")
        if not pin_ok(site, pin):
            return self.reply(False, "Galat Owner PIN.")

        if path == "/api/domain":
            return self.reply(True, "Records load ho gaye.", dns=site.get("dns", {}), github=site.get("github", ""))

        if path == "/api/github_import":
            repo = p.get("repo", "")
            branch = p.get("branch", "")
            files, ref = import_github_files(repo, branch)
            site["files"] = files
            site["github"] = ref
            site.setdefault("dns", {})["mode"] = "BUILTIN"
            save_db(db)
            return self.reply(True, f"{ref} se {len(files)} files import ho gayi.")

        self.reply(False, "Unknown request.")

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    print(f"Running on port {PORT}")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
