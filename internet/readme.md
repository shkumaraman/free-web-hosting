# Universal Custom TLD Registry, Browser Gateway & Web Hosting

A self-contained, zero-dependency Python web gateway, custom Top-Level Domain (TLD) registry, and static/WebAssembly hosting engine. Built entirely on the Python standard library, it enables anyone to register arbitrary domain extensions (e.g., `.bharat`, `.desi`, `.app`), manage owner-verified subdomains, deploy directly from GitHub repositories, or route traffic to encrypted external `IPv6 + Port` nodes without relying on ICANN root servers or third-party SSL Certificate Authorities.

---

## Key Features

- **Zero Third-Party Dependencies:** Runs purely on Python's built-in modules (`sqlite3`, `http.server`, `socket`, `hashlib`, `hmac`, `zipfile`, `ipaddress`, `secrets`). No `pip install` or `requirements.txt` needed.
- **Arbitrary Custom Extensions & Subdomains:** Register any domain and custom extension (`name.extension`). Root domain owners can create and manage unlimited subdomains (`blog.name.extension`) verified via PBKDF2-HMAC-SHA256 PIN authentication.
- **Direct GitHub Repository Deployment:** Import and host static web applications (`HTML`, `CSS`, `JavaScript`, `WebAssembly .wasm`, `SVG`, `JSON`) directly from any public GitHub repository URL or `owner/repo` shorthand, with automatic directory index resolution (`folder` -> `folder/index.html`) and zip-bomb/size safeguards (up to 1,000 files, 4 MB per file, 12 MB extracted site limit).
- **Encrypted External IPv6 + Port Routing (DANE-Style):** Point any domain or subdomain to an independent global IPv6 server and custom port. Uses **2048-bit Ephemeral Diffie-Hellman** key exchange and **Schnorr digital signatures** so the registry only stores the node's public key while traffic remains end-to-end encrypted.
- **Strict Browser Origin Isolation:** Hosted sites render inside sandboxed iframes (`allow-scripts allow-forms allow-modals` without `allow-same-origin`), giving every domain an opaque origin alongside a synchronous `window.name` + `postMessage` storage shim for isolated per-domain `localStorage`, `sessionStorage`, and `document.cookie`.
- **Full Browser Error Engine:** Built-in Chrome-style diagnostic error pages covering DNS resolution (`DNS_PROBE_FINISHED_NXDOMAIN`), certificate/key verification (`ERR_CERT_AUTHORITY_INVALID` / HTTP `526`), routing loops (`ERR_TOO_MANY_REDIRECTS` / HTTP `508`), network faults (`ERR_CONNECTION_REFUSED`, `ERR_ADDRESS_UNREACHABLE`, `ERR_CONNECTION_RESET`, `ERR_CONNECTION_TIMED_OUT`, `ERR_INVALID_RESPONSE`), and HTTP status errors (`400`, `403`, `404`, `405`, `413`, `500`).
- **Public Browser Resolver API:** CORS-enabled JSON endpoints (`/api/v1/resolve`, `/api/v1/search`, `/api/v1/tlds`) allow custom browsers, mobile WebView shells, and browser extensions to resolve custom domains natively.
- **SQLite WAL Storage & Streaming Backup/Restore:** Uses SQLite in Write-Ahead Logging (`WAL`) mode for concurrent reads/writes, paired with one-click full database JSON export and streaming Blob restore (supporting up to 128 MB backups by default).

---

## Project Structure

```text
.
├── app.py          # Complete registry, browser UI, GitHub importer, crypto engine & API server
└── registry.db     # Auto-generated SQLite database (created on first run)
```

---

## Configuration (Environment Variables)

| Variable | Default | Description |
| :--- | :--- | :--- |
| `PORT` | `10000` | HTTP port the gateway server listens on |
| `MAX_RESTORE_BODY` | `134217728` (128 MB) | Maximum upload size in bytes allowed for `/api/restore` |

---

## Quick Start

### 1. Run Locally
Requires **Python 3.9+**.

```bash
python app.py
```

Open `http://localhost:10000` in your browser.

### 2. Deploy on Render
1. Push `app.py` to a GitHub repository.
2. Create a new **Web Service** on Render connected to the repository.
3. Configure the service settings:
   - **Runtime:** Python 3
   - **Build Command:** *(leave empty)*
   - **Start Command:** `python app.py`
4. Open the generated `.onrender.com` URL.

---

## Usage Guide

### Registering a Domain
1. Click the **Menu (`⋮`)** icon in the top-right corner of the browser bar.
2. Under the **Domain** tab, enter a domain with any custom extension (e.g., `aman.bharat`) and set an **Owner PIN** (minimum 4 characters).
3. Click **Register Domain**.

### Managing Subdomains & DNS Records
1. In the **Registered Domains** list, click **Manage** next to your domain and enter your Owner PIN.
2. **Subdomains:** Enter a prefix (e.g., `blog`) and click **Create Subdomain** to provision `blog.aman.bharat`.
3. **DNS Records:** Expand **DNS Records** to configure:
   - `CNAME Record`: Map an alias (e.g., `www.aman.bharat`) to the target host (with automatic redirect loop detection).
   - `AAAA Record (IPv6)` & `Port`: Route requests to an external global IPv6 node.
   - `Node Public Key (DANE)`: Click **Generate Keypair** to create a public/private keypair. Save the public key in the registry and keep the private key on your external node.

### Deploying from GitHub
1. Open the **GitHub Deploy** tab in the menu drawer.
2. Enter your registered domain or subdomain and Owner PIN.
3. Enter a GitHub repository URL (e.g., `https://github.com/username/repo`) or `username/repo` and an optional branch name.
4. Click **Import from GitHub** to fetch and publish the site immediately.

### Backup & Restore
Open the **Backup** tab to download the full `registered_domains.json` snapshot or select a previous backup file to restore all domains, records, and hosted files.

---

## Public Browser Resolver API

Third-party browsers, mobile apps, and browser extensions can integrate custom domain resolution using the built-in CORS-enabled REST endpoints.

### 1. Resolve a Domain
```http
GET /api/v1/resolve?domain=aman.bharat
```

**Response (`200 OK`):**
```json
{
  "ok": true,
  "message": "NOERROR",
  "exists": true,
  "domain": "aman.bharat",
  "parent": "",
  "tld": "bharat",
  "cname": "",
  "site_url": "/site/aman.bharat/"
}
```
*(If the domain is not registered, `exists` is `false` and `message` is `"NXDOMAIN"`. If external IPv6 routing is configured, `aaaa`, `port`, and `pub_key` are included.)*

### 2. Search Registered Domains
```http
GET /api/v1/search?q=bharat
```

**Response (`200 OK`):**
```json
{
  "ok": true,
  "message": "OK",
  "query": "bharat",
  "count": 1,
  "results": [
    {
      "domain": "aman.bharat",
      "parent": "",
      "tld": "bharat",
      "site_url": "/site/aman.bharat/"
    }
  ]
}
```

### 3. List Active Custom Extensions (TLDs)
```http
GET /api/v1/tlds
```

**Response (`200 OK`):**
```json
{
  "ok": true,
  "message": "OK",
  "count": 2,
  "tlds": ["bharat", "desi"]
}
```

---

## Security Architecture

- **Credential Protection:** Owner PINs are salted with 16 random bytes and hashed using `PBKDF2-HMAC-SHA256` (100,000 iterations) with constant-time verification (`hmac.compare_digest`).
- **Authenticated Ephemeral Transport:** Connections to external IPv6 nodes perform a 2048-bit MODP Diffie-Hellman key exchange authenticated via Schnorr signatures against the node's registered public key, followed by SHA-256 counter-mode stream encryption and HMAC-SHA256 integrity tags.
- **Cross-Site Isolation & Path Hardening:** Hosted pages execute inside restricted sandboxed iframes without `allow-same-origin` privileges, preventing untrusted scripts from accessing the parent gateway DOM or other hosted domains' storage. Hidden files (`.git`, `.env`) and path traversal sequences (`..`) are blocked with `HTTP 403`.
