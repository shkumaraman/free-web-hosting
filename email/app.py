import smtplib
import ssl
from flask import Flask, render_template_string, request
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from datetime import datetime

app = Flask(__name__)

# HTML Template with inline CSS (No external files)
HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Pro Email Spoofing</title>
    <style>
        body { 
            font-family: 'Courier New', Courier, monospace; 
            background-color: #0d1117; 
            color: #c9d1d9; 
            display: flex; 
            justify-content: center; 
            align-items: center; 
            min-height: 100vh; 
            margin: 0; 
            padding: 20px;
            box-sizing: border-box;
        }
        .container { 
            background: #161b22; 
            padding: 2rem; 
            border-radius: 8px; 
            border: 1px solid #30363d;
            box-shadow: 0 4px 12px rgba(0,0,0,0.5); 
            width: 100%; 
            max-width: 700px; 
        }
        h2 { 
            text-align: center; 
            color: #58a6ff; 
            margin-bottom: 25px; 
            text-transform: uppercase;
            letter-spacing: 2px;
        }
        label { 
            display: block; 
            margin-top: 15px; 
            font-weight: bold; 
            color: #8b949e; 
            font-size: 0.9em;
        }
        input, textarea, select { 
            width: 100%; 
            padding: 12px; 
            margin-top: 5px; 
            border: 1px solid #30363d; 
            border-radius: 6px; 
            box-sizing: border-box; 
            background: #0d1117; 
            color: white; 
            font-family: inherit;
        }
        input:focus, textarea:focus { 
            outline: none; 
            border-color: #58a6ff; 
            box-shadow: 0 0 0 2px rgba(88, 166, 255, 0.2);
        }
        button { 
            width: 100%; 
            padding: 14px; 
            background-color: #238636; 
            color: white; 
            border: none; 
            border-radius: 6px; 
            margin-top: 25px; 
            cursor: pointer; 
            font-size: 16px; 
            font-weight: bold; 
            transition: background 0.2s;
        }
        button:hover { background-color: #2ea043; }
        .msg { padding: 12px; margin-top: 15px; border-radius: 6px; text-align: center; font-weight: bold; }
        .success { background-color: #238636; color: #fff; border: 1px solid #2ea043; }
        .error { background-color: #da3633; color: #fff; border: 1px solid #f85149; }
        .section-title { 
            color: #ffd700; 
            margin-top: 30px; 
            margin-bottom: 10px;
            border-bottom: 1px dashed #30363d;
            padding-bottom: 5px;
            font-size: 1.1em;
        }
        .grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 15px; }
        @media (max-width: 600px) { .grid-2 { grid-template-columns: 1fr; } }
    </style>
</head>
<body>

<div class="container">
    <h2>🎭 Ultimate Spoof Tool</h2>
    
    {% if error %}
        <div class="msg error">{{ error }}</div>
    {% endif %}
    {% if success %}
        <div class="msg success">{{ success }}</div>
    {% endif %}

    <form method="POST">
        
        <!-- SECTION 1: SMTP CREDENTIALS -->
        <div class="section-title">1. SMTP Connection Details (Your Gateway)</div>
        <div class="grid-2">
            <div>
                <label>SMTP Server</label>
                <input type="text" name="smtp_server" placeholder="smtp.gmail.com" required>
            </div>
            <div>
                <label>Port</label>
                <input type="number" name="smtp_port" placeholder="587" value="587" required>
            </div>
        </div>
        <div class="grid-2">
            <div>
                <label>Your Login Email</label>
                <input type="email" name="login_email" placeholder="your_real@gmail.com" required>
            </div>
            <div>
                <label>Your App Password / Token</label>
                <input type="password" name="login_password" placeholder="xxxx xxxx xxxx" required>
            </div>
        </div>
        <label>Encryption</label>
        <select name="encryption">
            <option value="tls">STARTTLS (Recommended for 587)</option>
            <option value="ssl">SSL (For 465)</option>
            <option value="none">None</option>
        </select>

        <!-- SECTION 2: SPOOFED IDENTITY -->
        <div class="section-title">2. The Fake Identity (What Victim Sees)</div>
        <div class="grid-2">
            <div>
                <label>Spoofed Name</label>
                <input type="text" name="fake_name" placeholder="Facebook Support" required>
            </div>
            <div>
                <label>Spoofed From Address</label>
                <input type="email" name="fake_from" placeholder="support@facebook.com" required>
            </div>
        </div>

        <hr style="border-color: #30363d; margin: 20px 0;">

        <!-- SECTION 3: RECIPIENT & CONTENT -->
        <label>Recipient Email</label>
        <input type="email" name="recipient" placeholder="victim@example.com" required>

        <label>Subject Line</label>
        <input type="text" name="subject" placeholder="Urgent Action Required" required>

        <label>Message Body (Supports HTML)</label>
        <textarea name="body" rows="8" placeholder="<h2>Hello User,</h2><p>Please click below to verify...</p>"></textarea>

        <button type="submit">🚀 Send Spoofed Email</button>
    </form>
</div>

</body>
</html"""

def send_email(smtp_server, smtp_port, login_email, login_password, fake_name, fake_from, recipient, subject, body, encryption='tls'):
    try:
        msg = MIMEMultipart('mixed')
        
        # Set Headers
        msg['From'] = f"{fake_name} <{fake_from}>"
        msg['To'] = recipient
        msg['Subject'] = subject
        
        # Add Date and Message-ID for better deliverability (looks more professional)
        msg['Date'] = datetime.now().strftime("%a, %d %b %Y %H:%M:%S +0000")
        msg['Message-ID'] = f"<{datetime.now().timestamp()}@{fake_from.split('@')[1]}>"

        # Attach Body
        msg.attach(MIMEText(body, 'html'))

        # Connect to SMTP
        if encryption == 'ssl':
            context = ssl.create_default_context()
            server = smtplib.SMTP_SSL(smtp_server, int(smtp_port), context=context)
        else:
            server = smtplib.SMTP(smtp_server, int(smtp_port))
            if encryption == 'tls':
                server.ehlo()
                server.starttls(context=ssl.create_default_context())
                server.ehlo()

        # Login with REAL credentials
        server.login(login_email, login_password)
        
        # Send Mail
        # Important: We send FROM login_email but the header says fake_from
        server.sendmail(login_email, recipient, msg.as_string())
        
        server.quit()
        return True, "Email sent successfully! Check inbox/spam."
        
    except smtplib.SMTPAuthenticationError:
        return False, "Authentication Failed. Check your Email/Password or use an App Password."
    except smtplib.SMTPException as e:
        return False, f"SMTP Error: {str(e)}"
    except Exception as e:
        return False, f"Connection Error: {str(e)}"

@app.route('/', methods=['GET', 'POST'])
def index():
    error = None
    success = None
    
    if request.method == 'POST':
        # Get inputs
        smtp_server = request.form.get('smtp_server')
        smtp_port = request.form.get('smtp_port', '587')
        login_email = request.form.get('login_email')
        login_password = request.form.get('login_password')
        encryption = request.form.get('encryption', 'tls')
        
        fake_name = request.form.get('fake_name')
        fake_from = request.form.get('fake_from')
        recipient = request.form.get('recipient')
        subject = request.form.get('subject')
        body = request.form.get('body')

        if not all([smtp_server, login_email, login_password, fake_from, recipient]):
            return render_template_string(HTML_TEMPLATE, error="Please fill in SMTP details and core fields.")

        status, message = send_email(
            smtp_server, smtp_port, login_email, login_password,
            fake_name, fake_from, recipient, subject, body, encryption
        )
        
        if status:
            success = message
        else:
            error = message
            
    return render_template_string(HTML_TEMPLATE, error=error, success=success)

if __name__ == '__main__':
    app.run(debug=True, host='0.0.0.0', port=8080)
