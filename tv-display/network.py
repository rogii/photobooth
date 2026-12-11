#!/usr/bin/env python3
"""Manage the TV's Wi-Fi and expose a restricted local control socket."""

import hashlib
import json
import os
from pathlib import Path
import secrets
import socketserver
import subprocess
import tempfile
import time
import uuid

INTERFACE = "wlan0"
SOCKET = Path("/run/photobooth-tv-network/control")
HOTSPOT_ID = "bb450d0f-1334-434d-877e-32cf10ebcc5f"
HOTSPOT_IP = "10.42.0.1"
PORT = 8780
PROFILE_DIR = Path("/etc/NetworkManager/system-connections")
SECRET_FILE = Path("/var/lib/photobooth-tv-network/hotspot")
JOIN_GRACE = 40
POLL_INTERVAL = 5
HOTSPOT_RETRY_INTERVAL = 60


def nmcli(*args, wait=8, required=True):
    result = subprocess.run(
        ["nmcli", "--wait", str(wait), *args], stdin=subprocess.DEVNULL,
        capture_output=True, text=True, timeout=wait + 3, env={**os.environ, "LC_ALL": "C"},
    )
    if required:
        result.check_returncode()
    return result


def connection_type():
    active = nmcli("-t", "-e", "no", "-f", "UUID,TYPE,DEVICE,STATE", "connection", "show", "--active")
    return classify_connections(active.stdout)


def classify_connections(active):
    hotspot = False
    for line in active.splitlines():
        profile, kind, device, state = line.split(":", 3)
        if state != "activated":
            continue
        if profile == HOTSPOT_ID and device == INTERFACE:
            hotspot = True
        elif device and kind in {"802-11-wireless", "802-3-ethernet", "wifi", "ethernet"}:
            return "connected"
    return "hotspot" if hotspot else "connecting"


def saved_wifi_profiles():
    profiles = []
    saved = nmcli("-t", "-f", "UUID,TYPE,AUTOCONNECT,AUTOCONNECT-PRIORITY", "connection", "show")
    for line in saved.stdout.splitlines():
        profile, kind, autoconnect, priority = line.split(":")
        if profile == HOTSPOT_ID or kind not in {"wifi", "802-11-wireless"} or autoconnect != "yes":
            continue
        details = nmcli(
            "-e", "no", "-g", "802-11-wireless.mode,connection.interface-name,802-11-wireless.hidden,802-11-wireless.ssid",
            "connection", "show", "uuid", profile,
        )
        mode, interface, hidden, ssid = details.stdout.removesuffix("\n").split("\n", 3)
        if mode in {"", "infrastructure"} and interface in {"", INTERFACE} and ssid:
            profiles.append((int(priority), profile, ssid, hidden == "yes"))
    profiles.sort(key=lambda item: -item[0])
    return profiles


def validate_wifi(data):
    ssid, password = data.get("ssid"), data.get("password")
    if not isinstance(ssid, str) or not ssid or len(ssid.encode()) > 32 or not ssid.isprintable():
        raise ValueError("Enter a network name of 1–32 bytes.")
    if not isinstance(password, str) or not 8 <= len(password) <= 63 or not password.isascii() or not password.isprintable():
        raise ValueError("Enter a Wi-Fi password of 8–63 printable ASCII characters.")
    return ssid, password


def write_profile(profile_id, ssid, password, *, hotspot=False):
    # Store only the derived WPA key and keep secrets out of command arguments.
    key = hashlib.pbkdf2_hmac("sha1", password.encode(), ssid.encode(), 4096, 32).hex()
    ssid_bytes = "".join(f"{byte};" for byte in ssid.encode())
    # Use the WPA2 hotspot settings verified with a phone on the Pi Zero 2 W.
    mode = "mode=ap\nband=bg\nchannel=6" if hotspot else "mode=infrastructure\nhidden=true"
    security = "proto=rsn\npmf=1\npairwise=ccmp;\ngroup=ccmp;" if hotspot else ""
    ipv4 = f"method=shared\naddress1={HOTSPOT_IP}/24" if hotspot else "method=auto"
    ipv6 = "disabled" if hotspot else "auto"
    profile = f"""[connection]
id=Photobooth TV {'setup' if hotspot else 'Wi-Fi'}
uuid={profile_id}
type=wifi
interface-name={INTERFACE}
autoconnect=false

[wifi]
ssid={ssid_bytes}
{mode}

[wifi-security]
key-mgmt=wpa-psk
psk={key}
{security}

[ipv4]
{ipv4}

[ipv6]
method={ipv6}
"""
    path = PROFILE_DIR / f"photobooth-tv-{profile_id}.nmconnection"
    with tempfile.NamedTemporaryFile(mode="w", dir=PROFILE_DIR, delete=False) as handle:
        temp = Path(handle.name)
        try:
            handle.write(profile)
            handle.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)
    return path


class Network:
    def __init__(self):
        if not SECRET_FILE.exists():
            SECRET_FILE.write_text(secrets.token_hex(8))
        self.password = SECRET_FILE.read_text().strip()
        self.ssid = f"Photobooth-TV-{self.password[-4:].upper()}"
        self.mode = "connecting"
        self.error = ""
        self.pending = None
        self.retry_at = time.monotonic() + JOIN_GRACE
        self.hotspot_retry_at = None
        self.attempted_profiles = set()

    def snapshot(self):
        state = {"mode": self.mode, "error": self.error}
        if self.mode == "hotspot":
            state.update(ssid=self.ssid, password=self.password)
        return state

    def start_hotspot(self):
        path = write_profile(HOTSPOT_ID, self.ssid, self.password, hotspot=True)
        nmcli("connection", "load", str(path))
        nmcli("connection", "up", "uuid", HOTSPOT_ID, "ifname", INTERFACE, wait=20)
        self.mode = "hotspot"
        self.hotspot_retry_at = time.monotonic() + HOTSPOT_RETRY_INTERVAL

    def retry_from_hotspot(self):
        try:
            saved = saved_wifi_profiles()
            if not saved:
                return
            try:
                scan = nmcli("-e", "no", "-g", "SSID", "device", "wifi", "list",
                             "ifname", INTERFACE, "--rescan", "yes")
                visible = set(scan.stdout.splitlines()) - {""}
            except (OSError, subprocess.SubprocessError):
                # Some adapters cannot scan while serving the hotspot.
                visible = set()
            profiles = [profile for _, profile, ssid, hidden in saved if not visible or ssid in visible or hidden]
            if not profiles:
                return
            profile = next((profile for profile in profiles if profile not in self.attempted_profiles), None)
            if profile is None:
                self.attempted_profiles.difference_update(profiles)
                profile = profiles[0]
            self.attempted_profiles.add(profile)
            try:
                nmcli("connection", "up", "uuid", profile, "ifname", INTERFACE, wait=15)
            except (OSError, subprocess.SubprocessError):
                self.mode = connection_type()
                if self.mode == "connecting":
                    self.start_hotspot()
            else:
                self.mode = "connected"
                self.retry_at = time.monotonic() + JOIN_GRACE
                self.error = ""
                self.attempted_profiles.clear()
        finally:
            self.hotspot_retry_at = time.monotonic() + HOTSPOT_RETRY_INTERVAL

    def join(self, ssid, password):
        profile_id = str(uuid.uuid4())
        path = write_profile(profile_id, ssid, password)
        try:
            nmcli("connection", "load", str(path))
            nmcli("connection", "up", "uuid", profile_id, "ifname", INTERFACE, wait=25)
            nmcli("connection", "modify", "uuid", profile_id, "connection.autoconnect", "yes",
                  "connection.autoconnect-priority", "20")
        except (OSError, subprocess.SubprocessError):
            try:
                nmcli("connection", "delete", "uuid", profile_id, required=False)
            finally:
                path.unlink(missing_ok=True)
            raise
        self.mode = "connected"

    def tick(self):
        if self.pending is not None:
            action, credentials, ready_at = self.pending
            if time.monotonic() < ready_at:
                return
            self.pending = None
            self.retry_at = time.monotonic() + JOIN_GRACE
            if action == "retry":
                nmcli("connection", "down", "uuid", HOTSPOT_ID, required=False)
            else:
                try:
                    self.join(*credentials)
                except (OSError, subprocess.SubprocessError):
                    self.error = "Could not join that Wi-Fi network. Check its name and password, then try again."
                    self.start_hotspot()
            return

        mode = connection_type()
        if mode == "connected":
            if self.mode == "hotspot":
                nmcli("connection", "down", "uuid", HOTSPOT_ID, required=False)
            self.retry_at = time.monotonic() + JOIN_GRACE
            self.hotspot_retry_at = None
            self.attempted_profiles.clear()
            self.error = ""
        self.mode = mode
        if mode == "hotspot":
            if self.hotspot_retry_at is None:
                self.hotspot_retry_at = time.monotonic() + HOTSPOT_RETRY_INTERVAL
            elif time.monotonic() >= self.hotspot_retry_at:
                self.retry_from_hotspot()
        if mode == "connecting" and time.monotonic() >= self.retry_at:
            self.start_hotspot()

    def request(self, data):
        action = data.get("action")
        if action == "status":
            return self.snapshot()
        if self.mode != "hotspot" or self.pending is not None:
            raise ValueError("Wi-Fi setup is unavailable right now.")
        if action == "join":
            credentials = validate_wifi(data)
        elif action == "retry":
            credentials = ()
        else:
            raise ValueError("Choose a Wi-Fi setup action.")
        self.pending = (action, credentials, time.monotonic() + 2)
        self.mode = "connecting"
        self.error = ""
        return self.snapshot()


class Control(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(2)
        try:
            data = json.loads(self.rfile.readline(2048))
            if not isinstance(data, dict):
                raise ValueError("Invalid request.")
            reply = self.server.network.request(data)
        except (UnicodeError, ValueError, TimeoutError) as error:
            reply = {"error": str(error)}
        self.wfile.write(json.dumps(reply).encode() + b"\n")


def main():
    network = Network()
    SOCKET.unlink(missing_ok=True)
    with socketserver.UnixStreamServer(str(SOCKET), Control) as server:
        server.network = network
        server.timeout = 0.5
        # The systemd unit assigns the kiosk group to the daemon.
        SOCKET.chmod(0o660)
        poll_at = 0
        while True:
            if time.monotonic() >= poll_at:
                try:
                    network.tick()
                except (OSError, subprocess.SubprocessError, ValueError):
                    print("NetworkManager operation failed. Will retry.", flush=True)
                poll_at = time.monotonic() + POLL_INTERVAL
            server.handle_request()


if __name__ == "__main__":
    os.umask(0o077)
    main()
