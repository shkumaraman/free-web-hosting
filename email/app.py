import os
import smtplib
import ssl
from flask import Flask, render_template_string, request
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.utils import formatdate
from datetime import datetime, timezone

app = Flask(__name__)

HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Mail Sender</title>
    <style>
        * { box-sizing: border-box; }
        body {
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Arial, sans-serif;
            background: #f5f7fa;
            color: #333;
            display: flex;
            justify-content: center;
            align-items: flex-start;
            min-height: 100vh;
            margin: 0;
            padding: 30px 15px;
        }
        .container {
            background: #ffffff;
            padding: 28px;
            border-radius: 10px;
            border: 1px solid #e1e4e8;
            box-shadow: 0 2px 8px rgba(0,0,0,0.05);
            width: 100%;
            max-width: 680px;
        }
        h2 {
            text-align: center;
            color: #2c3e50;
            margin: 0 0 24px;
            font-weight: 600;
            font-size: 1.4em;
        }
        label {
            display: block;
            margin-top: 14px;
            font-weight: 500;
            color: #555;
            font-size: 0.88em;
        }
        input, textarea, select {
            width: 100%;
            padding: 10px 12px;
            margin-top: 5px;
            border: 1px solid #d1d5db;
            border-radius: 6px;
            background: #fff;
            color: #333;
            font-family: inherit;
            font-size: 0.95em;
        }
        input:focus, textarea:focus, select:focus {
            outline: none;
            border-color: #4a90e2;
            box-shadow: 0 0 0 3px rgba(74,144,226,0.15);
        }
        button {
            width: 100%;
            padding: 12px;
            background-color: #4a90e2;
            color: #fff;
            border: none;
            border-radius: 6px;
            margin-top: 22px;
            cursor: pointer;
            font-size: 15px;
            font-weight: 600;
            transition: background 0.2s;
        }
        button:hover { background-color: #3a7bc8; }
        .msg {
            padding: 11px;
            margin-top: 14px;
            border-radius: 6px;
            text-align: center;
            font-size: 0.92em;
        }
        .success { background: #e6f4ea; color: #1e7e34; border: 1px solid #b7dfc2; }
        .error   { background: #fdecea; color: #b02a37; border: 1px solid #f5c2c7; }
        .section-title {
            color: #2c3e50;
            margin-top: 26px;
            margin-bottom: 4px;
            padding-bottom: 6px;
            border-bottom: 1px solid #e1e4e8;
            font-size: 0.98em;
            font-weight: 600;
        }
        .grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; }
        hr { border: none; border-top: 1px solid #e1e4e8; margin: 20px 0; }
        .hint { font-size: 0.8em; color: #888; margin-top: 4px; }
        @media (max-width: 600px) { .grid-2 { grid-template-columns: 1fr; } }
    </style>
</head>
<body>

<div class="container">
    <h2>Mail Sender</h2>

    {% if error %}
        <div class="msg error">{{ error }}</div>
    {% endif %}
    {% if success %}
        <div class="msg success">{{ success }}</div>
    {% endif %}

    <form method="POST">

        <div class="section-title">SMTP Connection</div>
        <div class="grid-2">
            <div>
                <label>SMTP Server</label>
                <input type="text" name="smtp_server" placeholder="smtp.gmail.com" required>
            </div>
            <div>
                <label>Connection Type</label>
                <select name="conn_type" id="conn_type">
                    <option value="tls_587" selected>STARTTLS — Port 587 (default)</option>
                    <option value="ssl_465">SSL/TLS — Port 465</option>
                    <option value="plain_25">None — Port 25 (server relay only)</option>
                    <option value="tls_2525">STARTTLS — Port 2525 (fallback)</option>
                    <option value="custom">Custom…</option>
                </select>
            </div>
        </div>

        <div id="custom_fields" style="display:none">
            <div class="grid-2">
                <div>
                    <label>Port</label>
                    <input type="number" name="smtp_port_custom" placeholder="587" value="587">
                </div>
                <div>
                    <label>Encryption</label>
                    <select name="encryption_custom">
                        <option value="tls">STARTTLS</option>
                        <option value="ssl">SSL</option>
                        <option value="none">None</option>
                    </select>
                </div>
            </div>
            <div class="hint">Custom port use karte waqt encryption manually match karein.</div>
        </div>

        <div class="grid-2">
            <div>
                <label>Login Email</label>
                <input type="email" name="login_email" placeholder="you@example.com" required>
            </div>
            <div>
                <label>App Password / Token</label>
                <input type="password" name="login_password" placeholder="xxxx xxxx xxxx xxxx" required>
            </div>
        </div>

        <div class="section-title">Sender Identity</div>
        <div class="grid-2">
            <div>
                <label>Sender Name</label>
                <input type="text" name="sender_name" placeholder="Support Team" required>
            </div>
            <div>
                <label>From Address</label>
                <input type="email" name="from_address" placeholder="support@yourdomain.com" required>
            </div>
        </div>

        <hr>

        <div class="section-title">Recipient &amp; Content</div>
        <label>Recipient Email</label>
        <input type="email" name="recipient" placeholder="someone@example.com" required>

        <label>Subject</label>
        <input type="text" name="subject" placeholder="Hello" required>

        <label>Message Body (HTML allowed)</label>
        <textarea name="body" rows="8" placeholder="<p>Write your message here...</p>" required></textarea>

        <button type="submit">Send Email</button>
    </form>
</div>

<script>
document.getElementById('conn_type').addEventListener('change', function () {
    document.getElementById('custom_fields').style.display =
        this.value === 'custom' ? 'block' : 'none';
});
</script>
</body>
</html>
"""

CONN_MAP = {
    "tls_587":  ("tls",  587),
    "ssl_465":  ("ssl",  465),
    "plain_25": ("none", 25),
    "tls_2525": ("tls",  2525),
}


def _sanitize_header(value):
    if value is None:
        return ""
    return value.replace("\r", "").replace("\n", "").strip()


def send_email(smtp_server, smtp_port, login_email, login_password,
               sender_name, from_address, recipient, subject, body,
               encryption='tls'):
    server = None
    try:
        smtp_server    = _sanitize_header(smtp_server)
        login_email    = _sanitize_header(login_email)
        recipient      = _sanitize_header(recipient)
        sender_name    = _sanitize_header(sender_name)
        from_address   = _sanitize_header(from_address)
        subject        = _sanitize_header(subject)

        login_password = login_password.replace(" ", "")

        if not body or not body.strip():
            return False, "Message body is empty."

        try:
            smtp_port_int = int(smtp_port)
        except (TypeError, ValueError):
            return False, "Invalid port number."

        domain = from_address.split("@")[-1] if "@" in from_address else "localhost"

        msg = MIMEMultipart("alternative")
        msg["From"]    = f"{sender_name} <{from_address}>"
        msg["To"]      = recipient
        msg["Subject"] = subject
        msg["Date"]    = formatdate(localtime=False)
        msg["Message-ID"] = (
            f"<{datetime.now(timezone.utc).timestamp()}@{domain}>"
        )

        msg.attach(MIMEText(body, "html", "utf-8"))

        timeout = 20
        if encryption == "ssl":
            context = ssl.create_default_context()
            server = smtplib.SMTP_SSL(
                smtp_server, smtp_port_int, context=context, timeout=timeout
            )
        else:
            server = smtplib.SMTP(smtp_server, smtp_port_int, timeout=timeout)
            if encryption == "tls":
                server.ehlo()
                server.starttls(context=ssl.create_default_context())
                server.ehlo()

        server.login(login_email, login_password)

        refused = server.sendmail(login_email, recipient, msg.as_string())
        if refused:
            failed = ", ".join(
                f"{addr}({code})" for addr, (code, _) in refused.items()
            )
            return True, f"Partially sent. Refused: {failed}"

        return True, "Email sent successfully."

    except smtplib.SMTPAuthenticationError:
        return False, "Authentication failed. Check email/password or use an app password."
    except smtplib.SMTPRecipientsRefused:
        return False, "Recipient address was refused by the server."
    except smtplib.SMTPServerDisconnected:
        return False, "Server disconnected unexpectedly. Check port/encryption."
    except smtplib.SMTPException as e:
        return False, f"SMTP error: {e}"
    except ssl.SSLError as e:
        return False, f"SSL error: {e}. Port/encryption mismatch ho sakta hai."
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"
    finally:
        if server is not None:
            try:
                server.quit()
            except Exception:
                pass


@app.route("/", methods=["GET", "POST"])
def index():
    error = None
    success = None

    if request.method == "POST":
        smtp_server   = request.form.get("smtp_server", "").strip()
        login_email   = request.form.get("login_email", "").strip()
        login_password= request.form.get("login_password", "")
        conn_type     = request.form.get("conn_type", "tls_587")

        sender_name   = request.form.get("sender_name", "").strip()
        from_address  = request.form.get("from_address", "").strip()
        recipient     = request.form.get("recipient", "").strip()
        subject       = request.form.get("subject", "").strip()
        body          = request.form.get("body", "")

        if conn_type == "custom":
            smtp_port  = request.form.get("smtp_port_custom", "587").strip()
            encryption = request.form.get("encryption_custom", "tls")
        else:
            encryption, smtp_port = CONN_MAP.get(conn_type, ("tls", 587))

        required = [smtp_server, login_email, login_password,
                    sender_name, from_address, recipient, subject, body]
        if not all(required):
            return render_template_string(
                HTML_TEMPLATE, error="Please fill in all fields."
            )

        ok, message = send_email(
            smtp_server, smtp_port, login_email, login_password,
            sender_name, from_address, recipient, subject, body, encryption
        )

        if ok:
            success = message
        else:
            error = message

    return render_template_string(HTML_TEMPLATE, error=error, success=success)


if __name__ == "__main__":
    app.run(debug=False, host="127.0.0.1", port=8080)
