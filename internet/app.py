import os, re, json, socket, hashlib, hmac, base64, threading, mimetypes, ipaddress, html
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, unquote, quote

PORT = int(os.environ.get("PORT", 10000))
ADMIN_KEY = os.environ.get("ADMIN_KEY", "")
DB_FILE = "registry.json"
LOCK = threading.RLock()
MAX_BODY = 8 * 1024 * 1024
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
    known = {"wasm": "application/wasm", "js": "text/javascript"}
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


def error_page(kind, host):
    h = f"<b>{html.escape(host)}</b>"
    title, text, code = {
        "nx": ("This site can’t be reached", f"{h}’s server IP address could not be found.", "DNS_PROBE_FINISHED_NXDOMAIN"),
        "404": (f"This {html.escape(host)} page can’t be found", f"No webpage was found for this address on {h}.", "HTTP ERROR 404"),
        "refused": ("This site can’t be reached", f"{h} refused to connect.", "ERR_CONNECTION_REFUSED"),
        "timeout": ("This site can’t be reached", f"{h} took too long to respond.", "ERR_CONNECTION_TIMED_OUT"),
        "bad": ("This page isn’t working", f"{h} sent an invalid response.", "ERR_INVALID_RESPONSE"),
    }[kind]
    return f"""<!DOCTYPE html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(host)}</title><style>
:root{{color-scheme:light dark}}body{{font:15px/1.6 system-ui,sans-serif;background:#fff;color:#5f6368;margin:0;padding:14vh 24px}}
main{{max-width:540px;margin:auto}}h1{{font-size:24px;font-weight:500;color:#202124}}.i{{font-size:56px}}small{{display:block;margin:12px 0 32px}}
button{{float:right;background:#1a73e8;color:#fff;border:0;border-radius:20px;padding:9px 22px;cursor:pointer}}
@media(prefers-color-scheme:dark){{body{{background:#202124;color:#9aa0a6}}h1{{color:#e8eaed}}button{{background:#8ab4f8;color:#202124}}}}
</style><main><div class="i">☹</div><h1>{title}</h1><p>{text}</p>
<p>Try:</p><ul><li>Checking the address for typos</li><li>Checking the connection</li></ul>
<small>{code}</small><button onclick="location.reload()">Reload</button></main>""".encode()


UI = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>New Tab</title>
<style>
:root{color-scheme:light dark;--bg:#fff;--bar:#f1f3f4;--fg:#202124;--mute:#5f6368;--line:#dadce0;--blue:#1a73e8}
@media(prefers-color-scheme:dark){:root{--bg:#202124;--bar:#35363a;--fg:#e8eaed;--mute:#9aa0a6;--line:#5f6368;--blue:#8ab4f8}}
*{box-sizing:border-box}[hidden]{display:none!important}
body{margin:0;height:100dvh;display:flex;flex-direction:column;font:14px system-ui,sans-serif;background:var(--bg);color:var(--fg)}
header{display:flex;gap:4px;padding:8px;background:var(--bar)}header form{flex:1;display:flex;min-width:0}
input,select,textarea,button{font:inherit;color:inherit}
input,select,textarea{width:100%;background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:9px}
#addr{border-radius:20px;padding:8px 16px}
button{cursor:pointer;background:none;border:0;border-radius:18px;padding:6px 10px}
.main{background:var(--blue);color:var(--bg);padding:10px;width:100%;margin-top:12px}
#view{flex:1;overflow:auto;min-height:0}iframe{width:100%;height:100%;border:0;background:#fff;display:block}
.list{max-width:640px;margin:32px auto;padding:0 16px}.res{display:block;padding:12px 0;color:var(--mute);text-decoration:none}.res b{display:block;font-size:18px;font-weight:500;color:var(--blue)}
aside{position:fixed;inset:0 0 0 auto;width:min(420px,100%);overflow:auto;padding:16px;background:var(--bg);border-left:1px solid var(--line)}
nav{display:flex;gap:4px;margin:8px 0}nav button[aria-selected=true]{background:var(--bar);font-weight:600}
label{display:block;margin-top:10px;color:var(--mute)}textarea{min-height:200px;font-family:monospace}
output{display:block;margin-top:10px}
</style></head><body>
<header>
<button onclick="history.back()" aria-label="Back">←</button><button onclick="history.forward()" aria-label="Forward">→</button><button onclick="render()" aria-label="Reload">↻</button>
<form id="go"><input id="addr" aria-label="Address" placeholder="Search or type a URL" autocomplete="off" autocapitalize="off"></form>
<button onclick="panel.hidden=!panel.hidden" aria-label="Menu">⋮</button>
</header>
<div id="view"></div>
<aside id="panel" hidden>
<button onclick="panel.hidden=true" style="float:right" aria-label="Close">✕</button>
<nav><button data-t="p1" aria-selected="true">Domain</button><button data-t="p2">Hosting</button><button data-t="p3">Backup</button></nav>
<label>Domain<input id="domain" placeholder="name.extension" autocapitalize="off"></label>
<label>Owner PIN (kam se kam 4)<input id="pin" type="password" autocomplete="new-password"></label>
<section id="p1">
<label>Title<input id="title"></label><label>Description<input id="description"></label>
<label>Mode<select id="mode"><option value="BUILTIN">Built-in hosting</option><option value="IPV6_PORT">External IPv6 node</option></select></label>
<label>CNAME (optional, jaise www.name.ext)<input id="cname"></label>
<div id="ext" hidden><label>IPv6 address<input id="aaaa"></label><label>Port<input id="port" type="number" min="1" max="65535"></label><label>Encryption key<input id="enc_key" type="password"></label></div>
<button class="main" onclick="save()">Save domain</button><button onclick="loadDomain()">Load saved records</button>
</section>
<section id="p2" hidden>
<label>File name<input id="file" placeholder="index.html"></label><button onclick="loadFile()">Open file</button>
<label>Code<textarea id="code" spellcheck="false"></textarea></label>
<label>Ya file upload karein<input id="upload" type="file"></label>
<button class="main" onclick="publish()">Publish file</button>
</section>
<section id="p3" hidden>
<label>Admin key (server par set ho tabhi)<input id="key" type="password"></label><button class="main" onclick="backup()">Download backup</button>
<label>Backup file<input id="restore" type="file" accept=".json"></label><button class="main" onclick="restore()">Restore backup</button>
</section>
<output id="status" role="status"></output>
</aside>
<script>
const $ = id => document.getElementById(id);
const val = id => $(id).value.trim();
const say = t => $('status').textContent = t;
const esc = s => String(s).replace(/[&<>"']/g, c => '&#' + c.charCodeAt(0) + ';');
const domain = () => val('domain').toLowerCase();

async function api(path, body) {
  try {
    const r = await fetch('/api/' + path, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
    const d = await r.json();
    say(d.message || '');
    return d;
  } catch (e) { say('Server se connect nahi hua.'); return {}; }
}

async function render() {
  const q = decodeURIComponent(location.hash.slice(1));
  $('addr').value = q;
  document.title = q || 'New Tab';
  const view = $('view');
  view.innerHTML = '';
  if (!q) return;
  const [host, ...rest] = q.replace(/^https?:\/\//i, '').split('/');
  if (/^([a-z0-9-]+\.)+[a-z0-9-]+$/i.test(host)) {
    const f = document.createElement('iframe');
    f.sandbox = 'allow-scripts allow-forms allow-modals';
    f.src = '/site/' + host.toLowerCase() + '/' + rest.join('/');
    view.append(f);
    return;
  }
  const d = await api('search', {q});
  view.innerHTML = '<div class="list"><p>' + (d.results || []).length + ' results</p>' + (d.results || []).map(r =>
    `<a class="res" href="#${encodeURIComponent(r.domain)}">${esc(r.domain)}<b>${esc(r.title)}</b>${esc(r.description)}</a>`).join('') + '</div>';
}
window.onhashchange = render;
$('go').onsubmit = e => {
  e.preventDefault();
  const h = encodeURIComponent(val('addr'));
  if (location.hash.slice(1) === h) render(); else location.hash = h;
};

document.querySelectorAll('nav button').forEach(b => b.onclick = () => {
  document.querySelectorAll('nav button').forEach(x => {
    x.setAttribute('aria-selected', x === b);
    $(x.dataset.t).hidden = x !== b;
  });
  say('');
});
$('mode').onchange = () => $('ext').hidden = val('mode') !== 'IPV6_PORT';

const fields = ['mode', 'cname', 'aaaa', 'port', 'enc_key'];
async function save() {
  const dns = Object.fromEntries(fields.map(f => [f, val(f)]));
  await api('register', {domain: domain(), pin: val('pin'), title: val('title'), description: val('description'), dns});
}
async function loadDomain() {
  const d = await api('domain', {domain: domain(), pin: val('pin')});
  if (!d.ok) return;
  $('title').value = d.title;
  $('description').value = d.description;
  fields.forEach(f => $(f).value = d.dns[f] ?? '');
  if (!val('mode')) $('mode').value = 'BUILTIN';
  $('mode').onchange();
}

async function loadFile() {
  const d = await api('file', {domain: domain(), pin: val('pin'), filename: val('file') || 'index.html'});
  if (d.ok) $('code').value = d.text;
}
function toB64(bytes) {
  let s = '';
  for (let i = 0; i < bytes.length; i += 32768) s += String.fromCharCode(...bytes.subarray(i, i + 32768));
  return btoa(s);
}
async function publish() {
  const f = $('upload').files[0];
  if (!f && !$('code').value) return say('Code likhein ya file chunein.');
  const filename = val('file') || (f ? f.name : 'index.html');
  const bytes = f ? new Uint8Array(await f.arrayBuffer()) : new TextEncoder().encode($('code').value);
  const d = await api('upload', {domain: domain(), pin: val('pin'), filename, b64: toB64(bytes)});
  if (d.ok) { $('upload').value = ''; location.hash = domain(); render(); }
}

async function backup() {
  const d = await api('backup', {key: val('key')});
  if (!d.ok) return;
  const a = document.createElement('a');
  a.href = URL.createObjectURL(new Blob([JSON.stringify(d.data)], {type: 'application/json'}));
  a.download = 'registry_backup.json';
  a.click();
}
async function restore() {
  const f = $('restore').files[0];
  if (!f) return say('Pehle backup file chunein.');
  try { await api('restore', {key: val('key'), data: JSON.parse(await f.text())}); }
  catch (e) { say('File valid JSON nahi hai.'); }
}
render();
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    timeout = 20

    def send(self, body, mime, status=200, site=False):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        if site:
            self.send_header("Content-Security-Policy", "sandbox allow-scripts allow-forms allow-modals")
            self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def reply(self, ok, message="", **extra):
        self.send(json.dumps({"ok": ok, "message": message, **extra}).encode(), "application/json")

    def error(self, kind, host, status):
        self.send(error_page(kind, host), "text/html; charset=utf-8", status, site=True)

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/":
            return self.send(UI.encode(), "text/html; charset=utf-8")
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
                return self.reply(False, "File bahut badi hai ya request khali hai.")
            if not self.headers.get("Content-Type", "").startswith("application/json"):
                return self.reply(False, "Invalid request.")
            data = json.loads(self.rfile.read(size))
            with LOCK:
                self.api(urlparse(self.path).path, data)
        except (ValueError, KeyError, TypeError, AttributeError):
            self.reply(False, "Invalid data. Fields check karein.")

    def api(self, path, p):
        db = load_db()
        if path == "/api/search":
            q = p["q"].strip().lower()
            results = []
            for name, s in db["domains"].items():
                text = f"{name} {s.get('title', '')} {s.get('description', '')}".lower()
                if name.endswith(q) if q.startswith(".") else q in text:
                    results.append({"domain": name, "title": s.get("title") or name, "description": s.get("description", "")})
            return self.reply(True, results=results)

        if path in ("/api/backup", "/api/restore"):
            if ADMIN_KEY and not hmac.compare_digest(p.get("key", "").encode(), ADMIN_KEY.encode()):
                return self.reply(False, "Galat admin key.")
            if path == "/api/backup":
                return self.reply(True, "Backup ready.", data=db)
            new = p["data"]
            for name, s in new["domains"].items():
                if not DOMAIN_RE.match(name) or not isinstance(s.get("pin_hash"), str):
                    raise ValueError
                for f in s.get("files", {}).values():
                    base64.b64decode(f["b64"], validate=True)
            save_db(new)
            return self.reply(True, f"{len(new['domains'])} domains restore ho gaye.")

        domain, pin = p["domain"].strip().lower(), p["pin"]
        site = db["domains"].get(domain)
        if site and not pin_ok(site, pin):
            return self.reply(False, "Galat PIN, ya yeh domain kisi aur ka hai.")

        if path == "/api/register":
            if not DOMAIN_RE.match(domain) or len(pin) < 4:
                return self.reply(False, "Sahi domain (name.extension) aur 4+ PIN dalein.")
            d = p["dns"]
            dns = {"mode": "IPV6_PORT" if d["mode"] == "IPV6_PORT" else "BUILTIN", "cname": d["cname"].strip().lower()}
            c = dns["cname"]
            if c and not (DOMAIN_RE.match(c) and c.endswith("." + domain) and c not in db["domains"]):
                return self.reply(False, f"CNAME .{domain} par khatam hona chahiye aur free hona chahiye.")
            if dns["mode"] == "IPV6_PORT":
                ipaddress.IPv6Address(d["aaaa"])
                dns.update(aaaa=d["aaaa"], port=int(d["port"]), enc_key=d["enc_key"])
                if not 0 < dns["port"] < 65536 or not dns["enc_key"]:
                    raise ValueError
            if not site:
                salt = os.urandom(16).hex()
                site = db["domains"][domain] = {"salt": salt, "pin_hash": hash_pin(pin, salt), "files": {}}
            site.update(title=p["title"][:120], description=p["description"][:300], dns=dns)
            save_db(db)
            return self.reply(True, f"{domain} save ho gaya.")

        if not site:
            return self.reply(False, "Yeh domain registered nahi hai.")
        if path == "/api/domain":
            return self.reply(True, "Records load ho gaye.", title=site.get("title", ""),
                              description=site.get("description", ""), dns=site.get("dns", {}))
        filename = p["filename"].strip().lstrip("/")
        if not filename or len(filename) > 200:
            return self.reply(False, "File name dalein.")
        if path == "/api/file":
            entry = site.get("files", {}).get(filename)
            if not entry:
                return self.reply(False, "File nahi mili.")
            try:
                text = base64.b64decode(entry["b64"]).decode()
            except UnicodeDecodeError:
                return self.reply(False, "Binary file editor mein nahi khulti.")
            if "\0" in text:
                return self.reply(False, "Binary file editor mein nahi khulti.")
            return self.reply(True, f"{filename} khul gayi.", text=text)
        if path == "/api/upload":
            base64.b64decode(p["b64"], validate=True)
            site.setdefault("files", {})[filename] = {"b64": p["b64"]}
            save_db(db)
            return self.reply(True, f"{filename} publish ho gayi.")
        self.reply(False, "Unknown request.")

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    print(f"Running on port {PORT}")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
