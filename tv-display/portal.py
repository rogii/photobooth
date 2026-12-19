#!/usr/bin/env python3
"""Serve the kiosk's local status page and the hotspot setup form."""

from base64 import b64encode
from functools import lru_cache
import html
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO
from ipaddress import ip_address, ip_network
import json
from pathlib import Path
import secrets
import socket
import time
from urllib.parse import parse_qs, urlsplit

import qrcode

from network import HOTSPOT_IP, PORT, SOCKET
from settings import MAX_URL_LENGTH, read_gallery_urls, save_gallery_url

LOOPBACK = "127.0.0.1"
LOCAL_URL = f"http://{LOOPBACK}:{PORT}/"
SETUP_URL = f"http://{HOTSPOT_IP}:{PORT}/"
SETUP_NETWORK = ip_network(f"{HOTSPOT_IP}/24", strict=False)
FORM_TOKEN = secrets.token_urlsafe(24)
UNAVAILABLE = "Starting Wi-Fi recovery…"
RELEASE_FILE = Path(__file__).resolve().with_name("release.json")
RELEASE_VERSION = json.loads(RELEASE_FILE.read_text())["version"] if RELEASE_FILE.exists() else 0
KIOSK_HEALTH = Path("/run/photobooth-tv-portal/kiosk-health")
UPDATE_PROGRESS = Path("/var/lib/photobooth-tv-updater/progress.json")
UPDATE_PHASES = {
    "downloading": "Downloading software update…",
    "verifying": "Verifying software update…",
    "installing": "Installing software update…",
    "restarting": "Restarting the TV display…",
    "rolling_back": "Restoring the previous release…",
    "retrying": "Download interrupted. Waiting to retry…",
}
WIFI_QR_ESCAPES = str.maketrans({character: "\\" + character for character in ("\\", ";", ",", '"', ":")})


@lru_cache(maxsize=1)
def wifi_qr(ssid, password):
    payload = f"WIFI:T:WPA;S:{ssid.translate(WIFI_QR_ESCAPES)};P:{password.translate(WIFI_QR_ESCAPES)};;"
    image = BytesIO()
    qrcode.make(payload, box_size=8).save(image, "PNG")
    return b64encode(image.getvalue()).decode("ascii")


def control(action, **data):
    try:
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(1)
            client.connect(str(SOCKET))
            client.sendall(json.dumps({"action": action, **data}).encode() + b"\n")
            with client.makefile("rb") as stream:
                return json.loads(stream.readline(2048))
    except (OSError, ValueError):
        return {"mode": "starting", "error": UNAVAILABLE}


def render(status, *, on_tv, admin=False, submitted=False, message=""):
    mode = status.get("mode")
    error = html.escape(status.get("error", ""))
    refresh = ""
    if on_tv and not admin:
        refresh = '<meta http-equiv="refresh" content="3">'
        if mode == "hotspot":
            ssid = html.escape(status["ssid"])
            password = html.escape(status["password"])
            qr = wifi_qr(status["ssid"], status["password"])
            content = f"""
                <section class="wifi-popup" aria-labelledby="wifi-connect">
                    <h1 id="wifi-connect">Connect to Wi-Fi</h1>
                    <p>Scan with your phone camera to join the setup hotspot.</p>
                    <img src="data:image/png;base64,{qr}" alt="QR code to join the Wi-Fi setup hotspot">
                    <p>Network <strong>{ssid}</strong><br>Password <strong>{password}</strong></p>
                    <p>After joining, open <strong>{SETUP_URL}</strong>.</p>
                    <p><a href="/setup">Open Local Admin</a></p>
                </section>
            """
        else:
            title = "Connecting to Wi-Fi"
            if mode == "connected":
                title = "Waiting for Gallery" if read_gallery_urls() else "Set up Gallery"
            content = f'<h1>{title}</h1><p><a href="/setup">Open Local Admin</a></p>'
    elif submitted:
        refresh = '<meta http-equiv="refresh" content="4;url=/">'
        content = """
            <h1>Connecting to Wi-Fi</h1>
            <p>Your phone may disconnect. If the TV shows the setup network again, reconnect to it and reopen this page.</p>
        """
    elif admin or mode == "hotspot":
        urls = read_gallery_urls()
        gallery_url = html.escape(urls[0], quote=True) if urls else ""
        content = f"""
            <h1>{'TV Local Admin' if admin else 'TV setup'}</h1>
            <h2>Gallery</h2>
            <form method="post">
                <input type="hidden" name="token" value="{FORM_TOKEN}">
                <label>Gallery HTTPS address
                    <input type="url" name="gallery_url" value="{gallery_url}" placeholder="https://gallery.example.com"
                           required maxlength="{MAX_URL_LENGTH}" autocapitalize="none" spellcheck="false">
                </label>
                <button name="action" value="gallery">Save Gallery</button>
            </form>
        """
        if admin:
            content += '<p><a href="/">Back to connection status</a></p>'
        else:
            content += "<p>Save your Gallery address above before joining venue Wi-Fi.</p>"
    else:
        refresh = '<meta http-equiv="refresh" content="4">'
        content = "<h1>Waiting for Wi-Fi setup</h1>"
    if mode == "hotspot" and not on_tv and not submitted:
        content += f"""
            <h2>Venue Wi-Fi</h2>
            <form method="post">
                <input type="hidden" name="token" value="{FORM_TOKEN}">
                <label>Network name<input name="ssid" required maxlength="32" autocapitalize="none" spellcheck="false"></label>
                <label>Wi-Fi password<input type="password" name="password" required minlength="8" maxlength="63"></label>
                <button name="action" value="join">Connect</button>
                <button name="action" value="retry" formnovalidate>Retry saved Wi-Fi</button>
            </form>
        """
    return f"""<!doctype html>
        <html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
        {refresh}<title>Photobooth TV</title><style>
          :root {{ color-scheme: dark; font: 1.15rem/1.5 system-ui, sans-serif; }}
          body {{ margin: 0; min-height: 100vh; display: grid; place-items: center; background: #101012; color: #fff; }}
          main {{ padding: 1.5rem; max-width: 34rem; }} h1 {{ line-height: 1.1; }} form {{ display: grid; gap: .9rem; }}
          .wifi-popup {{ padding: clamp(.85rem, 3vh, 1.75rem); text-align: center; background: #1b1b20;
            border: 1px solid #494950; border-radius: .75rem; }}
          .wifi-popup h1 {{ margin: 0; }}
          .wifi-popup p {{ margin: .55rem 0; }}
          .wifi-popup img {{ display: block; width: min(100%, 18rem, 43vh); height: auto; margin: .8rem auto; }}
          a {{ color: #b7d5ff; }}
          input:not([type=hidden]), button {{ display: block; box-sizing: border-box; width: 100%; padding: .6rem; font: inherit; }}
        </style><main>{content}<p role="status">{error or html.escape(message)}</p></main></html>""".encode()


def kiosk_ready():
    try:
        version = int(KIOSK_HEALTH.read_text())
        return version == RELEASE_VERSION and time.time() - KIOSK_HEALTH.stat().st_mtime < 18
    except (OSError, ValueError):
        return False


def update_progress():
    try:
        age = time.time() - UPDATE_PROGRESS.stat().st_mtime
        data = json.loads(UPDATE_PROGRESS.read_text())
        if age < 390 and data["phase"] in UPDATE_PHASES:
            return data
    except (OSError, KeyError, TypeError, ValueError):
        pass
    return {}


def render_update():
    status = update_progress()
    message = UPDATE_PHASES.get(status.get("phase"), "Returning to the display…")
    percent = status.get("percent")
    determined = status.get("phase") == "downloading" and type(percent) is int and 0 <= percent <= 100
    value = f' value="{percent}"' if determined else ""
    percent_label = f"<p>{percent}%</p>" if determined else ""
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="1"><title>Software update</title>
<style>
body {{ margin: 0; min-height: 100vh; display: grid; place-items: center; background: #10191a;
        color: #fff; font: 1.3rem system-ui, sans-serif; text-align: center; }}
main {{ width: min(85vw, 36rem); }}
h1 {{ font-size: clamp(2rem, 5vw, 4rem); }}
progress {{ width: 100%; height: 1.2rem; accent-color: #83d6ce; }}
</style></head>
<body><main><h1>Software update</h1><p role="status">{message}</p>
<progress max="100"{value} aria-label="Software update progress"></progress>{percent_label}
</main></body></html>""".encode()


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(1)
        super().setup()

    def log_message(self, *_):
        pass

    @property
    def on_tv(self):
        return self.server.server_address[0] == LOOPBACK

    def valid_host(self):
        return (self.headers.get("Host") == f"{self.server.server_address[0]}:{PORT}"
                and (self.on_tv or ip_address(self.client_address[0]) in SETUP_NETWORK))

    def reply(self, body, content_type="text/html; charset=utf-8", code=200):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; img-src data:; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'",
        )
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self.valid_host():
            self.send_error(421)
        elif self.path == "/":
            self.reply(render(control("status"), on_tv=self.on_tv))
        elif self.path == "/setup" and self.on_tv:
            self.reply(render(control("status"), on_tv=True, admin=True))
        elif self.path == "/status" and self.on_tv:
            status = control("status")
            self.reply(json.dumps({"mode": status.get("mode")}).encode(), "application/json")
        elif self.path == "/software-update" and self.on_tv:
            self.reply(render_update())
        elif self.path == "/device-update-health" and self.on_tv:
            status = control("status")
            urls = read_gallery_urls()
            parts = urlsplit(urls[0]) if urls else None
            origin = f"{parts.scheme}://{parts.netloc}" if parts else ""
            self.reply(json.dumps({"version": RELEASE_VERSION, "origin": origin}).encode(),
                       "application/json", 200 if status.get("mode") != "starting" and kiosk_ready() else 503)
        else:
            self.send_error(404)

    def do_POST(self):
        path, origin = ("/setup", LOCAL_URL) if self.on_tv else ("/", SETUP_URL)
        if (self.path != path or not self.valid_host()
                or self.headers.get("Origin") != origin.rstrip("/")
                or self.headers.get_content_type() != "application/x-www-form-urlencoded"):
            self.send_error(403)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 8192:
                raise ValueError
            form = parse_qs(self.rfile.read(length).decode(), keep_blank_values=True, max_num_fields=4)
            actions = (["gallery"],) if self.on_tv else (["gallery"], ["join"], ["retry"])
            if form.get("token") != [FORM_TOKEN] or form.get("action") not in actions:
                raise ValueError
        except (ValueError, UnicodeError):
            self.send_error(400)
            return
        action = form["action"][0]
        if action == "gallery":
            status = control("status")
            if not self.on_tv and status.get("mode") != "hotspot":
                self.send_error(403)
                return
            message = "Gallery address saved."
            try:
                save_gallery_url(form.get("gallery_url", [""])[0])
            except ValueError as exc:
                status["error"] = str(exc)
            except OSError:
                status["error"] = "Could not save the Gallery address. Check the TV setup service and try again."
            else:
                status["error"] = ""
            self.reply(render(status, on_tv=self.on_tv, admin=self.on_tv, message=message))
            return
        result = control(action, ssid=form.get("ssid", [""])[0], password=form.get("password", [""])[0])
        status = control("status") if result.get("error") else result
        if result.get("error"):
            status["error"] = result["error"]
        self.reply(render(status, on_tv=False, submitted=not result.get("error")))


def main():
    with HTTPServer((LOOPBACK, PORT), Handler) as local:
        local.timeout = 0.25
        hotspot = None
        check_at = 0
        while True:
            if time.monotonic() >= check_at:
                mode = control("status").get("mode")
                if mode == "hotspot" and hotspot is None:
                    try:
                        hotspot = HTTPServer((HOTSPOT_IP, PORT), Handler)
                        hotspot.timeout = 0
                    except OSError:
                        pass
                elif mode != "hotspot" and hotspot is not None:
                    hotspot.server_close()
                    hotspot = None
                check_at = time.monotonic() + 2
            local.handle_request()
            if hotspot is not None:
                hotspot.handle_request()


if __name__ == "__main__":
    main()
