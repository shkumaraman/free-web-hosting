import os, re, io, json, socket, errno, hashlib, hmac, base64, threading, mimetypes, ipaddress, html, zipfile, posixpath, sqlite3, secrets
import urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote, quote

PORT = int(os.environ.get("PORT", 10000))
DB_FILE = "registry.db"
LOCK = threading.RLock()
MAX_BODY = 16 * 1024 * 1024
MAX_RESTORE_BODY = int(os.environ.get("MAX_RESTORE_BODY", 128 * 1024 * 1024))
MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_SITE_BYTES = 12 * 1024 * 1024
MAX_SITE_FILES = 1000
DOMAIN_RE = re.compile(r"^(?=.{3,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9-]{1,63}$")
SUB_LABEL_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")

DH_P = int(
    "FFFFFFFFFFFFFFFFC90FDAA22168C234C4C6628B80DC1CD129024E088A67CC74"
    "020BBEA63B139B22514A08798E3404DDEF9519B3CD3A431B302B0A6DF25F1437"
    "4FE1356D6D51C245E485B576625E7EC6F44C42E9A637ED6B0BFF5CB6F406B7ED"
    "EE386BFB5A899FA5AE9F24117C4B1FE649286651ECE45B3DC2007CB8A163BF05"
    "98DA48361C55D39A69163FA8FD24CF5F83655D23DCA3AD961C62F356208552BB"
    "9ED529077096966D670C354E4ABC9804F1746C08CA18217C32905E462E36CE3B"
    "E39E772C180E86039B2783A2EC07A28FB5C55DF06F4C52C9DE2BCBF695581718"
    "3995497CEA956AE515D2261898FA051015728E5A8AACAA68FFFFFFFFFFFFFFFF", 16
)
DH_G = 2
DH_Q = (DH_P - 1) // 2


class NodeCertificateError(Exception):
    pass


class RedirectLoopError(Exception):
    pass


def get_db():
    conn = sqlite3.connect(DB_FILE, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db():
    with LOCK:
        conn = get_db()
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS domains (
                domain TEXT PRIMARY KEY,
                parent TEXT DEFAULT '',
                salt TEXT DEFAULT '',
                pin_hash TEXT DEFAULT '',
                github TEXT DEFAULT '',
                dns_json TEXT DEFAULT '{}',
                files_json TEXT DEFAULT '{}'
            );
            CREATE INDEX IF NOT EXISTS idx_parent ON domains(parent);
        """)
        conn.commit()
        conn.close()


def hash_pin(pin, salt):
    return hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(salt), 100_000).hex()


def pin_ok(row, pin):
    if not row or not pin:
        return False
    salt = row["salt"]
    got = hash_pin(pin, salt) if salt else hashlib.sha256(pin.encode()).hexdigest()
    return hmac.compare_digest(got, row["pin_hash"] or "")


def fetch_row(conn, domain):
    return conn.execute("SELECT * FROM domains WHERE domain = ?", (domain,)).fetchone()


def get_owner_row(conn, domain):
    row = fetch_row(conn, domain)
    if not row:
        return None, None
    parent = row["parent"]
    if parent:
        prow = fetch_row(conn, parent)
        if prow:
            return parent, prow
    return domain, row


def find_parent_in_db(conn, domain):
    parts = domain.split(".")
    for i in range(1, len(parts) - 1):
        cand = ".".join(parts[i:])
        row = fetch_row(conn, cand)
        if row:
            return get_owner_row(conn, cand)
    return None, None


def find_site(conn, host):
    visited = set()
    cur = host
    all_rows = None
    for _ in range(8):
        if cur in visited:
            raise RedirectLoopError("CNAME redirect loop detected")
        visited.add(cur)
        row = fetch_row(conn, cur)
        if row:
            return cur, row
        if all_rows is None:
            all_rows = conn.execute("SELECT * FROM domains").fetchall()
        next_target = None
        for r in all_rows:
            dns = json.loads(r["dns_json"] or "{}")
            if cur and dns.get("cname") == cur:
                next_target = r["domain"]
                break
        if not next_target:
            return None, None
        cur = next_target
    raise RedirectLoopError("Maximum CNAME resolution depth exceeded")


def guess_mime(name):
    known = {"wasm": "application/wasm", "js": "text/javascript", "mjs": "text/javascript", "json": "application/json", "svg": "image/svg+xml"}
    mime = known.get(name.rsplit(".", 1)[-1].lower()) or mimetypes.guess_type(name)[0] or "application/octet-stream"
    if mime.startswith("text/") or mime == "application/json":
        mime += "; charset=utf-8"
    return mime


def clean_subpath(raw_sub):
    decoded = unquote(raw_sub)
    if "\x00" in decoded:
        raise PermissionError("Invalid null byte in path")
    sub = decoded.lstrip("/")
    if not sub or sub.endswith("/"):
        sub += "index.html"
    parts = [p for p in sub.split("/") if p and p != "."]
    if any(p == ".." or p.startswith(".") for p in parts):
        raise PermissionError("Access to hidden or parent paths is forbidden")
    norm = posixpath.normpath("/" + "/".join(parts)).lstrip("/")
    if not norm or norm == "." or norm.startswith(".."):
        return "index.html"
    return norm


def isolated_runtime_shim(host):
    return (
        '<script>(function(){'
        'let cache={ls:{},ss:{},ck:{}},ready=false,standalone=(window.parent===window);'
        f'const host={json.dumps(host)};'
        'const rawLS=window.localStorage;'
        'if(standalone){try{const saved=rawLS.getItem("standalone_site:"+host);if(saved)Object.assign(cache,JSON.parse(saved))}catch(e){}ready=true}'
        'else{try{const d=JSON.parse(window.name);if(d&&d.h===host){Object.assign(cache,d.s);ready=true}}catch(e){}window.name="";'
        'if(!ready){const p=location.pathname.split("/").slice(3).join("/");'
        'window.parent.postMessage({__bharat_nav:1,host,path:p+location.search+location.hash},"*")}}'
        'function sync(){if(!ready)return;if(standalone){try{rawLS.setItem("standalone_site:"+host,JSON.stringify(cache))}catch(e){}}else{try{window.parent.postMessage({__bharat_storage:1,host,state:cache},"*")}catch(e){}}}'
        'function mk(bucket){return{'
        'get length(){return Object.keys(cache[bucket]).length},'
        'key(n){return Object.keys(cache[bucket])[n]??null},'
        'getItem(k){return Object.prototype.hasOwnProperty.call(cache[bucket],k)?cache[bucket][k]:null},'
        'setItem(k,v){cache[bucket][String(k)]=String(v);sync()},'
        'removeItem(k){delete cache[bucket][String(k)];sync()},'
        'clear(){cache[bucket]={};sync()}'
        '}};'
        'try{'
        'Object.defineProperty(window,"localStorage",{value:mk("ls")});'
        'Object.defineProperty(window,"sessionStorage",{value:mk("ss")});'
        'Object.defineProperty(document,"cookie",{configurable:true,'
        'get(){const now=Date.now();let out=[],ch=false;'
        'for(const[k,v]of Object.entries(cache.ck)){if(v.e&&v.e<now){delete cache.ck[k];ch=true}else out.push(k+"="+v.v)}'
        'if(ch)sync();return out.join("; ")},'
        'set(s){const parts=String(s).split(";");const[kv,...attrs]=parts;const eq=kv.indexOf("=");if(eq<1)return;'
        'const k=kv.slice(0,eq).trim(),v=kv.slice(eq+1).trim();let exp=0;'
        'for(const a of attrs){const t=a.trim().toLowerCase();'
        'if(t.startsWith("max-age=")){const sec=parseInt(t.slice(8),10);if(!isNaN(sec))exp=sec<=0?1:Date.now()+sec*1000}'
        'else if(t.startsWith("expires=")){const d=Date.parse(a.trim().slice(8));if(!isNaN(d))exp=d}}'
        'if(exp===1||(exp&&exp<Date.now()))delete cache.ck[k];else cache.ck[k]={v,e:exp};sync()}'
        '});'
        '}catch(e){}'
        '})();</script>'
    )


def inject_html_runtime(raw_bytes, host):
    text = raw_bytes.decode("utf-8", errors="replace")
    shim = isolated_runtime_shim(host)
    if "<head>" in text:
        text = text.replace("<head>", "<head>" + shim, 1)
    elif "<html" in text:
        idx = text.find(">")
        text = text[:idx + 1] + "<head>" + shim + "</head>" + text[idx + 1:]
    else:
        text = shim + text
    return text.encode("utf-8")


def generate_keypair():
    priv = secrets.randbelow(DH_Q - 2) + 2
    pub = pow(DH_G, priv, DH_P)
    return format(priv, "x"), format(pub, "x")


def verify_schnorr(pub_hex, msg_bytes, sig_hex):
    pub = int(pub_hex, 16)
    if not (2 <= pub <= DH_P - 2) or pow(pub, DH_Q, DH_P) != 1:
        return False
    r_hex, s_hex = sig_hex.split(":", 1)
    r = int(r_hex, 16)
    s = int(s_hex, 16)
    if not (2 <= r <= DH_P - 2) or not (1 <= s < DH_Q):
        return False
    e = int.from_bytes(hashlib.sha256(r.to_bytes(256, "big") + pub.to_bytes(256, "big") + msg_bytes).digest(), "big") % DH_Q
    lhs = pow(DH_G, s, DH_P)
    rhs = (r * pow(pub, e, DH_P)) % DH_P
    return lhs == rhs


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
            raise ConnectionResetError("Connection closed prematurely")
        buf.extend(chunk)
    return bytes(buf)


def fetch_node(dns, domain, path):
    ip = ipaddress.IPv6Address(dns["aaaa"])
    if not ip.is_global or ip.ipv4_mapped:
        raise ValueError("Only global IPv6 addresses are allowed")
    pub_hex = dns.get("pub_key", "")
    if not pub_hex:
        raise NodeCertificateError("Missing node public key")
    eph_priv = secrets.randbelow(DH_Q - 2) + 2
    eph_pub = pow(DH_G, eph_priv, DH_P)
    client_nonce = os.urandom(16)

    hello = json.dumps({"eph_pub": format(eph_pub, "x"), "nonce": client_nonce.hex()}).encode()
    with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as s:
        s.settimeout(6)
        s.connect((str(ip), int(dns["port"])))
        s.sendall(len(hello).to_bytes(4, "big") + hello)

        hs_len = int.from_bytes(recv_exact(s, 4), "big")
        if not 64 <= hs_len <= 16384:
            raise NodeCertificateError("Invalid handshake packet")
        hs = json.loads(recv_exact(s, hs_len))
        srv_eph = int(hs["eph_pub"], 16)
        if not (2 <= srv_eph <= DH_P - 2) or pow(srv_eph, DH_Q, DH_P) != 1:
            raise NodeCertificateError("Invalid server ephemeral key")

        transcript = eph_pub.to_bytes(256, "big") + srv_eph.to_bytes(256, "big") + client_nonce
        if not verify_schnorr(pub_hex, transcript, hs["sig"]):
            raise NodeCertificateError("Node public key signature verification failed")

        shared_secret = pow(srv_eph, eph_priv, DH_P).to_bytes(256, "big")
        session_key = hashlib.sha256(shared_secret + client_nonce).digest()

        req_nonce = os.urandom(16)
        enc = cipher(json.dumps({"domain": domain, "path": path}).encode(), req_nonce, session_key)
        pkt = req_nonce + hmac.new(session_key, req_nonce + enc, hashlib.sha256).digest() + enc
        s.sendall(len(pkt).to_bytes(4, "big") + pkt)

        resp_len = int.from_bytes(recv_exact(s, 4), "big")
        if not 48 <= resp_len <= MAX_BODY:
            raise ValueError("Invalid response size")
        resp = recv_exact(s, resp_len)

    r_nonce, tag, body = resp[:16], resp[16:48], resp[48:]
    if not hmac.compare_digest(tag, hmac.new(session_key, r_nonce + body, hashlib.sha256).digest()):
        raise NodeCertificateError("Session integrity check failed")
    return json.loads(cipher(body, r_nonce, session_key))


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
    total = 0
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
            if info.file_size > MAX_FILE_BYTES:
                continue
            if len(files) >= MAX_SITE_FILES:
                raise ValueError(f"Repository has more than {MAX_SITE_FILES} files.")
            with zf.open(info) as fh:
                data = fh.read(MAX_FILE_BYTES + 1)
            if len(data) > MAX_FILE_BYTES:
                continue
            total += len(data)
            if total > MAX_SITE_BYTES:
                raise ValueError(f"Extracted site exceeds {MAX_SITE_BYTES // (1024 * 1024)} MB limit.")
            files[rel] = {"b64": base64.b64encode(data).decode("ascii")}
    if not files:
        raise ValueError("No valid web files found in repository.")
    return files, f"{owner}/{repo}@{used_branch}"


ERRORS = {
    "nx": (404, "This site can’t be reached", "{h}’s server IP address could not be found.", "DNS_PROBE_FINISHED_NXDOMAIN", "warn"),
    "400": (400, "Bad Request", "Your browser sent a request that {h} could not understand.", "HTTP ERROR 400", "warn"),
    "403": (403, "Access to {plain} was denied", "You don’t have authorization to view this page on {h}.", "HTTP ERROR 403", "lock"),
    "404": (404, "This {plain} page can’t be found", "No webpage was found for this address on {h}.", "HTTP ERROR 404", "warn"),
    "405": (405, "This page isn’t working", "The requested HTTP method is not allowed for {h}.", "HTTP ERROR 405", "warn"),
    "413": (413, "Payload Too Large", "The request entity sent to {h} exceeds the maximum size limit.", "HTTP ERROR 413", "warn"),
    "500": (500, "This page isn’t working", "{h} is currently unable to handle this request.", "HTTP ERROR 500", "warn"),
    "refused": (502, "This site can’t be reached", "{h} refused to connect.", "ERR_CONNECTION_REFUSED", "warn"),
    "unreachable": (502, "This site can’t be reached", "{h} is unreachable from this network.", "ERR_ADDRESS_UNREACHABLE", "warn"),
    "reset": (502, "This site can’t be reached", "The connection to {h} was reset.", "ERR_CONNECTION_RESET", "warn"),
    "bad": (502, "This page isn’t working", "{h} sent an invalid response.", "ERR_INVALID_RESPONSE", "warn"),
    "timeout": (504, "This site can’t be reached", "{h} took too long to respond.", "ERR_CONNECTION_TIMED_OUT", "warn"),
    "loop": (508, "This page isn’t working", "{h} redirected you too many times.", "ERR_TOO_MANY_REDIRECTS", "warn"),
    "cert": (526, "Your connection is not private", "Attackers might be trying to steal your information from {h} (invalid node public key signature).", "ERR_CERT_AUTHORITY_INVALID", "lock"),
}


def error_page(kind, host):
    status, title_tpl, text_tpl, code, icon_type = ERRORS.get(kind, ERRORS["500"])
    plain = html.escape(host)
    h = f"<b>{plain}</b>"
    title = title_tpl.format(plain=plain, h=h)
    text = text_tpl.format(plain=plain, h=h)
    if icon_type == "lock":
        icon = '<svg width="48" height="48" viewBox="0 0 24 24" fill="none" stroke="#d93025" stroke-width="1.6"><rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/></svg>'
    else:
        icon = '<svg width="48" height="48" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg>'
    body = f"""<!DOCTYPE html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{plain}</title><style>
:root{{color-scheme:light dark}}body{{font:15px/1.6 system-ui,sans-serif;background:#fff;color:#5f6368;margin:0;padding:14vh 24px}}
main{{max-width:540px;margin:auto}}h1{{font-size:24px;font-weight:500;color:#202124;margin:12px 0}}small{{display:block;margin:12px 0 32px}}
button{{float:right;background:#1a73e8;color:#fff;border:0;border-radius:20px;padding:9px 22px;cursor:pointer}}
@media(prefers-color-scheme:dark){{body{{background:#202124;color:#9aa0a6}}h1{{color:#e8eaed}}button{{background:#8ab4f8;color:#202124}}}}
</style><main><div>{icon}</div><h1>{title}</h1><p>{text}</p>
<p>Try:</p><ul><li>Checking the address for typos</li><li>Checking the connection</li></ul>
<small>{code}</small><button onclick="location.reload()">Reload</button></main>""".encode()
    return status, body


UI = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>New Tab</title>
<style>
:root{color-scheme:light dark;--bg:#fff;--bar:#f1f3f4;--fg:#202124;--mute:#5f6368;--line:#dadce0;--blue:#1a73e8;--card:#f8f9fa}
@media(prefers-color-scheme:dark){:root{--bg:#202124;--bar:#35363a;--fg:#e8eaed;--mute:#9aa0a6;--line:#5f6368;--blue:#8ab4f8;--card:#292a2d}}
*{box-sizing:border-box}[hidden]{display:none!important}
body{margin:0;height:100dvh;display:flex;flex-direction:column;font:14px system-ui,sans-serif;background:var(--bg);color:var(--fg)}
header{display:flex;align-items:center;gap:4px;padding:8px;background:var(--bar)}header form{flex:1;display:flex;min-width:0}
input,textarea,button{font:inherit;color:inherit}
input,textarea{width:100%;background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:9px}
textarea{font-family:monospace;font-size:12px;min-height:68px}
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
<div style="display:flex;justify-content:space-between;align-items:center;margin-top:10px">
<span style="color:var(--mute);font-size:13px">Node Public Key (DANE)</span>
<button class="mini-btn" type="button" onclick="genKeys()">Generate Keypair</button>
</div>
<textarea id="pub_key" placeholder="Hex public key"></textarea>
<div id="priv-box" hidden>
<label>Node Private Key (Save on your server; not stored in registry)<textarea id="priv_key" readonly></textarea></label>
</div>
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
let activeHost = '';
let activeFrame = null;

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

function storageKeyFor(host) {
  return 'isolated_origin_state:' + host;
}

window.addEventListener('message', ev => {
  const m = ev.data;
  if (!activeFrame || ev.source !== activeFrame.contentWindow || !m) return;
  if (!m.__bharat_storage && !m.__bharat_nav) return;
  const host = String(m.host || '').toLowerCase();
  if (m.__bharat_storage && host === activeHost) {
    try {
      localStorage.setItem(storageKeyFor(activeHost), JSON.stringify(m.state || {}));
    } catch (e) {}
    return;
  }
  if (!/^([a-z0-9-]+\.)+[a-z0-9-]+$/.test(host)) return;
  const path = m.__bharat_nav ? String(m.path || '') : '';
  history.replaceState(null, '', '#' + encodeURIComponent(host + '/' + path));
  render();
});

async function render() {
  const q = decodeURIComponent(location.hash.slice(1));
  $('addr').value = q;
  document.title = q || 'New Tab';
  const view = $('view');
  view.innerHTML = '';
  activeHost = '';
  activeFrame = null;
  const [host, ...rest] = q.replace(/^https?:\/\//i, '').split('/');
  if (q && /^([a-z0-9-]+\.)+[a-z0-9-]+$/i.test(host)) {
    activeHost = host.toLowerCase();
    const f = document.createElement('iframe');
    f.sandbox = 'allow-scripts allow-forms allow-modals';
    let state = {};
    try {
      state = JSON.parse(localStorage.getItem(storageKeyFor(activeHost)) || '{}');
    } catch (e) {}
    f.name = JSON.stringify({h: activeHost, s: state});
    f.src = '/site/' + activeHost + '/' + rest.join('/');
    activeFrame = f;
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
  $('priv-box').hidden = true;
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
  fillRecords(managedRoot, d.dns);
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

function fillRecords(target, dns = {}) {
  $('rec-target').value = target;
  $('cname').value = dns.cname || '';
  $('aaaa').value = dns.aaaa || '';
  $('port').value = dns.port || '';
  $('pub_key').value = dns.pub_key || '';
  $('priv_key').value = '';
  $('priv-box').hidden = true;
}

async function loadTargetRecords(targetDom) {
  const d = await api('manage_info', {domain: targetDom, pin: val('m-pin')});
  say('status-m', d.ok ? 'Loaded DNS records for ' + targetDom + '.' : d.message, d.ok);
  if (d.ok) fillRecords(targetDom, d.dns);
}

async function genKeys() {
  const d = await api('keygen', {});
  if (!d.ok) return;
  $('pub_key').value = d.pub_key;
  $('priv_key').value = d.priv_key;
  $('priv-box').hidden = false;
  say('status-m', 'Keypair generated. Save DNS records and keep the Private Key on your node.', true);
}

async function saveRecords() {
  const target = val('rec-target').toLowerCase() || managedRoot;
  const pin = val('m-pin');
  const dns = {
    cname: val('cname').toLowerCase(),
    aaaa: val('aaaa'),
    port: val('port'),
    pub_key: val('pub_key').toLowerCase()
  };
  const d = await api('records_update', {domain: target, pin, dns});
  say('status-m', d.message, d.ok);
}

async function clearRecords() {
  $('cname').value = '';
  $('aaaa').value = '';
  $('port').value = '';
  $('pub_key').value = '';
  $('priv-box').hidden = true;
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
  a.href = URL.createObjectURL(new Blob([JSON.stringify(d.data)], {type: 'application/json'}));
  a.download = 'registered_domains.json';
  a.click();
}

async function restore() {
  const f = $('restore-file').files[0];
  if (!f) return say('status3', 'Please select a JSON file first.', false);
  say('status3', 'Restoring...', true);
  try {
    const r = await fetch('/api/restore', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: new Blob(['{"data":', f, '}'])
    });
    const d = await r.json();
    say('status3', d.message, d.ok);
    if (d.ok) {
      refreshDomains();
      render();
    }
  } catch (e) {
    say('status3', 'Restore failed. The file may be too large.', false);
  }
}

render();
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    timeout = 20

    def send(self, body, mime, status=200, site=False, cors=False, head_only=False):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        if site or cors:
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, HEAD, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
        if site:
            self.send_header("Content-Security-Policy", "sandbox allow-scripts allow-forms allow-modals")
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def reply(self, ok, message="", status=200, cors=False, **extra):
        self.send(json.dumps({"ok": ok, "message": message, **extra}).encode(), "application/json", status=status, cors=cors)

    def error(self, kind, host, head_only=False):
        status, body = error_page(kind, host)
        self.send(body, "text/html; charset=utf-8", status=status, site=True, head_only=head_only)

    def do_OPTIONS(self):
        self.send(b"", "text/plain", status=204, cors=True)

    def do_HEAD(self):
        self.handle_read(head_only=True)

    def do_GET(self):
        self.handle_read(head_only=False)

    def do_PUT(self):
        self.error("405", self.headers.get("Host", "localhost"))

    def do_DELETE(self):
        self.error("405", self.headers.get("Host", "localhost"))

    def do_PATCH(self):
        self.error("405", self.headers.get("Host", "localhost"))

    def serve_hosted_site(self, host, raw_sub, query_str, head_only=False):
        if not host or not DOMAIN_RE.match(host):
            return self.error("400", host or "invalid-host", head_only=head_only)
        try:
            sub = clean_subpath(raw_sub)
        except PermissionError:
            return self.error("403", host, head_only=head_only)

        conn = get_db()
        try:
            name, row = find_site(conn, host)
        except RedirectLoopError:
            return self.error("loop", host, head_only=head_only)
        finally:
            conn.close()

        if not row:
            return self.error("nx", host, head_only=head_only)

        dns = json.loads(row["dns_json"] or "{}")
        if dns.get("aaaa") and dns.get("port"):
            try:
                ext = fetch_node(dns, name, "/" + sub)
                body = base64.b64decode(ext["b64"]) if "b64" in ext else ext["html"].encode()
                mime = str(ext.get("mime", "text/html; charset=utf-8"))
                if "\r" in mime or "\n" in mime:
                    raise ValueError("Invalid MIME header")
            except NodeCertificateError:
                return self.error("cert", host, head_only=head_only)
            except socket.timeout:
                return self.error("timeout", host, head_only=head_only)
            except ConnectionRefusedError:
                return self.error("refused", host, head_only=head_only)
            except (ConnectionResetError, BrokenPipeError):
                return self.error("reset", host, head_only=head_only)
            except OSError as e:
                if e.errno in (errno.ENETUNREACH, errno.EHOSTUNREACH, errno.EADDRNOTAVAIL):
                    return self.error("unreachable", host, head_only=head_only)
                return self.error("refused", host, head_only=head_only)
            except Exception:
                return self.error("bad", host, head_only=head_only)

            if mime.startswith("text/html"):
                body = inject_html_runtime(body, host)
            return self.send(body, mime, site=True, head_only=head_only)

        files = json.loads(row["files_json"] or "{}")
        entry = files.get(sub)
        if not entry and f"{sub}/index.html" in files:
            self.send_response(301)
            loc = (f"/{quote(sub)}/" if self.path.startswith("http") else f"/site/{quote(host)}/{quote(sub)}/") + (f"?{query_str}" if query_str else "")
            self.send_header("Location", loc)
            self.send_header("Content-Length", "0")
            return self.end_headers()
        if not entry:
            return self.error("404", host, head_only=head_only)
        body = base64.b64decode(entry["b64"])
        mime = guess_mime(sub)
        if mime.startswith("text/html"):
            body = inject_html_runtime(body, host)
        self.send(body, mime, site=True, head_only=head_only)

    def handle_read(self, head_only=False):
        try:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if parsed.scheme in ("http", "https") and parsed.hostname:
                return self.serve_hosted_site(parsed.hostname.lower(), path.lstrip("/"), parsed.query, head_only=head_only)

            hdr_host = self.headers.get("Host", "").split(":")[0].strip().lower()
            if hdr_host and DOMAIN_RE.match(hdr_host) and not hdr_host.endswith(".onrender.com") and hdr_host not in ("localhost", "127.0.0.1"):
                conn = get_db()
                try:
                    _, matched = find_site(conn, hdr_host)
                except RedirectLoopError:
                    return self.error("loop", hdr_host, head_only=head_only)
                finally:
                    conn.close()
                if matched:
                    return self.serve_hosted_site(hdr_host, path.lstrip("/"), parsed.query, head_only=head_only)

            if path == "/":
                return self.send(UI.encode(), "text/html; charset=utf-8", head_only=head_only)

            if path == "/api/v1/resolve":
                dom = qs.get("domain", [""])[0].strip().lower()
                if not dom:
                    return self.reply(False, "Domain parameter is required.", status=400, cors=True)
                conn = get_db()
                try:
                    name, row = find_site(conn, dom)
                except RedirectLoopError:
                    return self.reply(False, "ERR_TOO_MANY_REDIRECTS", status=508, cors=True)
                finally:
                    conn.close()
                if not row:
                    return self.reply(True, "NXDOMAIN", cors=True, exists=False, domain=dom)
                dns = json.loads(row["dns_json"] or "{}")
                ext_mode = bool(dns.get("aaaa") and dns.get("port"))
                info = {
                    "exists": True,
                    "domain": name,
                    "parent": row["parent"] or "",
                    "tld": name.rsplit(".", 1)[-1],
                    "cname": dns.get("cname", ""),
                    "site_url": f"/site/{quote(name)}/"
                }
                if ext_mode:
                    info["aaaa"] = dns.get("aaaa", "")
                    info["port"] = int(dns.get("port", 0))
                    info["pub_key"] = dns.get("pub_key", "")
                return self.reply(True, "NOERROR", cors=True, **info)

            if path == "/api/v1/search":
                q = qs.get("q", [""])[0].strip().lower()
                conn = get_db()
                try:
                    rows = conn.execute("SELECT domain, parent, dns_json FROM domains").fetchall()
                finally:
                    conn.close()
                results = []
                for r in rows:
                    name = r["domain"]
                    cname = json.loads(r["dns_json"] or "{}").get("cname", "")
                    if not q or (name.endswith(q) if q.startswith(".") else (q in name or q in cname)):
                        results.append({
                            "domain": name,
                            "parent": r["parent"] or "",
                            "tld": name.rsplit(".", 1)[-1],
                            "site_url": f"/site/{quote(name)}/"
                        })
                return self.reply(True, "OK", cors=True, query=q, count=len(results), results=results)

            if path == "/api/v1/tlds":
                conn = get_db()
                try:
                    rows = conn.execute("SELECT domain FROM domains").fetchall()
                finally:
                    conn.close()
                tlds = sorted({r["domain"].rsplit(".", 1)[-1] for r in rows})
                return self.reply(True, "OK", cors=True, count=len(tlds), tlds=tlds)

            if not path.startswith("/site/"):
                return self.error("404", self.headers.get("Host", "localhost"), head_only=head_only)

            host, slash, raw_sub = path[6:].partition("/")
            host = unquote(host).lower()
            if not host or not DOMAIN_RE.match(host):
                return self.error("400", host or "invalid-host", head_only=head_only)

            if not slash:
                self.send_response(301)
                self.send_header("Location", f"/site/{quote(host)}/")
                self.send_header("Content-Length", "0")
                return self.end_headers()

            self.serve_hosted_site(host, raw_sub, parsed.query, head_only=head_only)
        except Exception:
            self.error("500", self.headers.get("Host", "localhost"), head_only=head_only)

    def do_POST(self):
        try:
            path = urlparse(self.path).path
            if not path.startswith("/api/"):
                return self.error("405", self.headers.get("Host", "localhost"))
            size = int(self.headers.get("Content-Length", 0))
            limit = MAX_RESTORE_BODY if path == "/api/restore" else MAX_BODY
            if size > limit:
                return self.reply(False, f"HTTP ERROR 413: Payload exceeds {limit // (1024 * 1024)} MB limit.", status=413)
            if size <= 0:
                return self.reply(False, "HTTP ERROR 400: Empty request body.", status=400)
            if not self.headers.get("Content-Type", "").startswith("application/json"):
                return self.reply(False, "HTTP ERROR 400: Content-Type must be application/json.", status=400)
            data = json.loads(self.rfile.read(size))
            with LOCK:
                conn = get_db()
                try:
                    self.api(conn, path, data)
                finally:
                    conn.close()
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            self.reply(False, str(e) or "Invalid request payload.", status=400)
        except Exception:
            self.reply(False, "HTTP ERROR 500: Internal server error.", status=500)

    def api(self, conn, path, p):
        if path == "/api/keygen":
            priv, pub = generate_keypair()
            return self.reply(True, "Generated.", priv_key=priv, pub_key=pub)

        if path == "/api/search":
            q = p.get("q", "").strip().lower()
            rows = conn.execute("SELECT domain, github, dns_json FROM domains").fetchall()
            tlds = sorted({r["domain"].rsplit(".", 1)[-1] for r in rows})
            results = []
            for r in rows:
                name = r["domain"]
                cname = json.loads(r["dns_json"] or "{}").get("cname", "")
                if not q or (name.endswith(q) if q.startswith(".") else (q in name or q in cname)):
                    results.append({"domain": name, "github": r["github"] or "", "cname": cname})
            return self.reply(True, results=results, tlds=tlds)

        if path == "/api/domains":
            rows = conn.execute("SELECT domain, parent, github FROM domains").fetchall()
            sub_counts = {}
            for r in rows:
                if r["parent"]:
                    sub_counts[r["parent"]] = sub_counts.get(r["parent"], 0) + 1
            items = [
                {"domain": r["domain"], "sub_count": sub_counts.get(r["domain"], 0), "github": r["github"] or ""}
                for r in rows if not r["parent"]
            ]
            return self.reply(True, domains=items)

        if path == "/api/backup":
            rows = conn.execute("SELECT * FROM domains").fetchall()
            out = {"domains": {}}
            for r in rows:
                out["domains"][r["domain"]] = {
                    "parent": r["parent"] or "",
                    "salt": r["salt"] or "",
                    "pin_hash": r["pin_hash"] or "",
                    "github": r["github"] or "",
                    "dns": json.loads(r["dns_json"] or "{}"),
                    "files": json.loads(r["files_json"] or "{}")
                }
            return self.reply(True, f"Backup ready for {len(rows)} domains.", data=out)

        if path == "/api/restore":
            new = p.get("data")
            if not isinstance(new, dict) or not isinstance(new.get("domains"), dict):
                return self.reply(False, "Invalid backup JSON format.")
            for name, s in new["domains"].items():
                if not DOMAIN_RE.match(name) or not isinstance(s, dict):
                    return self.reply(False, f"Invalid domain record: {name}")
                for f in s.get("files", {}).values():
                    base64.b64decode(f["b64"], validate=True)
            conn.execute("DELETE FROM domains")
            for name, s in new["domains"].items():
                conn.execute(
                    "INSERT INTO domains(domain, parent, salt, pin_hash, github, dns_json, files_json) VALUES(?,?,?,?,?,?,?)",
                    (
                        name,
                        s.get("parent", ""),
                        s.get("salt", ""),
                        s.get("pin_hash", ""),
                        s.get("github", ""),
                        json.dumps(s.get("dns", {})),
                        json.dumps(s.get("files", {}))
                    )
                )
            conn.commit()
            return self.reply(True, f"Restored {len(new['domains'])} domains.")

        if path == "/api/register":
            domain = p.get("domain", "").strip().lower()
            pin = p.get("pin", "")
            if not DOMAIN_RE.match(domain) or len(pin) < 4:
                return self.reply(False, "Enter a valid domain (example.extension) and a PIN of at least 4 characters.")
            if fetch_row(conn, domain):
                return self.reply(False, "Already registered.")
            parent_name, _ = find_parent_in_db(conn, domain)
            if parent_name:
                return self.reply(False, f"Subdomain of {parent_name}. Create it from the Manage panel.")
            salt = os.urandom(16).hex()
            conn.execute(
                "INSERT INTO domains(domain, parent, salt, pin_hash, github, dns_json, files_json) VALUES(?,?,?,?,?,?,?)",
                (domain, "", salt, hash_pin(pin, salt), "", "{}", "{}")
            )
            conn.commit()
            return self.reply(True, f"{domain} registered successfully.")

        if path == "/api/manage_info":
            domain = p.get("domain", "").strip().lower()
            pin = p.get("pin", "")
            row = fetch_row(conn, domain)
            _, owner_row = get_owner_row(conn, domain)
            if not row or not owner_row:
                return self.reply(False, "Domain not found.")
            if not pin_ok(owner_row, pin):
                return self.reply(False, "Invalid Owner PIN.")
            subs = [
                {"domain": r["domain"], "github": r["github"] or ""}
                for r in conn.execute("SELECT domain, github FROM domains WHERE parent = ?", (domain,)).fetchall()
            ]
            return self.reply(True, "Verified.", dns=json.loads(row["dns_json"] or "{}"), github=row["github"] or "", subdomains=subs)

        if path == "/api/subdomain_create":
            parent = p.get("parent", "").strip().lower()
            prefix = p.get("prefix", "").strip().lower()
            pin = p.get("pin", "")
            root_name, owner_row = get_owner_row(conn, parent)
            if not owner_row:
                return self.reply(False, "Parent domain not found.")
            if not pin_ok(owner_row, pin):
                return self.reply(False, "Invalid Owner PIN.")
            if not SUB_LABEL_RE.match(prefix):
                return self.reply(False, "Enter a valid subdomain label (e.g., blog or app).")
            sub_domain = f"{prefix}.{parent}"
            if not DOMAIN_RE.match(sub_domain):
                return self.reply(False, "Invalid subdomain format.")
            if fetch_row(conn, sub_domain):
                return self.reply(False, "Already registered.")
            conn.execute(
                "INSERT INTO domains(domain, parent, salt, pin_hash, github, dns_json, files_json) VALUES(?,?,?,?,?,?,?)",
                (sub_domain, root_name, "", "", "", "{}", "{}")
            )
            conn.commit()
            return self.reply(True, f"{sub_domain} created.")

        if path == "/api/records_update":
            domain = p.get("domain", "").strip().lower()
            pin = p.get("pin", "")
            row = fetch_row(conn, domain)
            _, owner_row = get_owner_row(conn, domain)
            if not row or not owner_row:
                return self.reply(False, "Domain not found.")
            if not pin_ok(owner_row, pin):
                return self.reply(False, "Invalid Owner PIN.")
            d = p.get("dns", {})
            cname = d.get("cname", "").strip().lower()
            if cname and not (DOMAIN_RE.match(cname) and cname.endswith("." + domain) and not fetch_row(conn, cname)):
                return self.reply(False, f"CNAME must end with .{domain} and not be registered.")
            aaaa = d.get("aaaa", "").strip()
            port_raw = str(d.get("port", "")).strip()
            pub_key = d.get("pub_key", "").strip().lower()
            dns = {}
            if cname:
                dns["cname"] = cname
            if aaaa or port_raw or pub_key:
                if not (aaaa and port_raw and pub_key):
                    return self.reply(False, "Provide IPv6 address, Port, and Public Key together, or clear all fields.")
                ip = ipaddress.IPv6Address(aaaa)
                if not ip.is_global or ip.ipv4_mapped:
                    return self.reply(False, "Enter a valid global IPv6 address.")
                port_num = int(port_raw)
                if not 0 < port_num < 65536:
                    return self.reply(False, "Port must be between 1 and 65535.")
                pub_int = int(pub_key, 16)
                if not (2 <= pub_int <= DH_P - 2) or pow(pub_int, DH_Q, DH_P) != 1:
                    return self.reply(False, "Invalid node Public Key.")
                dns.update(aaaa=str(ip), port=port_num, pub_key=pub_key)
            conn.execute("UPDATE domains SET dns_json = ? WHERE domain = ?", (json.dumps(dns), domain))
            conn.commit()
            return self.reply(True, f"DNS records updated for {domain}.")

        if path == "/api/github_import":
            domain = p.get("domain", "").strip().lower()
            pin = p.get("pin", "")
            row = fetch_row(conn, domain)
            _, owner_row = get_owner_row(conn, domain)
            if not row or not owner_row:
                return self.reply(False, "Domain or subdomain is not registered.")
            if not pin_ok(owner_row, pin):
                return self.reply(False, "Invalid Owner PIN.")
            files, ref = import_github_files(p.get("repo", ""), p.get("branch", ""))
            conn.execute(
                "UPDATE domains SET files_json = ?, github = ? WHERE domain = ?",
                (json.dumps(files), ref, domain)
            )
            conn.commit()
            return self.reply(True, f"Deployed {len(files)} files from {ref} to {domain}.")

        self.reply(False, "Unknown endpoint.", status=404)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    init_db()
    print(f"Running on port {PORT}")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
