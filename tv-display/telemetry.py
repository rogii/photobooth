# Copyright (C) 2026 Jonas Brehmer

"""Report Raspberry Pi status to the Gallery paired with this kiosk."""

from contextlib import closing
import hashlib
import http.client
import ipaddress
import json
import os
import platform
import secrets
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from settings import GALLERY_CHECK_INTERVAL

SYSTEMCTL = ("/usr/bin/systemctl", "--no-block")
POWER_ACTIONS = {"shutdown": "poweroff", "restart": "reboot"}
DRM_DEVICES = Path("/sys/class/drm")


def hdmi_available():
    statuses = list(DRM_DEVICES.glob("card*-HDMI-A-*/status"))
    try:
        return not statuses or any(status.read_text().strip() != "disconnected" for status in statuses)
    except OSError:
        return True


def persistent_token(player_url):
    directory = Path.home() / ".local" / "share" / "photobooth-tv"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    destination = directory / f"reporter-{hashlib.sha256(player_url.encode()).hexdigest()}"
    try:
        return destination.read_text(encoding="ascii")
    except FileNotFoundError:
        token = secrets.token_urlsafe(32)
        with tempfile.NamedTemporaryFile(mode="w", encoding="ascii", dir=directory, delete=False) as handle:
            temporary = Path(handle.name)
            try:
                handle.write(token)
                handle.close()
                temporary.replace(destination)
            finally:
                temporary.unlink(missing_ok=True)
        return token


def command(*args, timeout=4):
    try:
        return subprocess.run(
            args, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, check=True, env={**os.environ, "LC_ALL": "C"},
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None


def network_details():
    addresses = []
    for value in (command("hostname", "-I") or "").split():
        try:
            address = ipaddress.ip_address(value)
        except ValueError:
            continue
        if not (address.is_loopback or address.is_link_local or address.is_unspecified):
            addresses.append(str(address))
    networks = command("nmcli", "-t", "-e", "no", "-f", "ACTIVE,SSID", "device", "wifi", "list", "--rescan", "no")
    wifi = next((line[4:] for line in (networks or "").splitlines() if line.startswith("yes:")), "")
    return {"wifi": wifi, "addresses": list(dict.fromkeys(addresses))[:12]}


def memory_details():
    try:
        memory = {}
        with Path("/proc/meminfo").open() as source:
            for line in source:
                key, _, value = line.partition(":")
                if key in {"MemTotal", "MemAvailable"}:
                    memory[key] = int(value.split()[0]) * 1024
        total, available = memory["MemTotal"], memory["MemAvailable"]
    except (OSError, ValueError, IndexError, KeyError):
        return {}
    if not 0 <= available <= total or total == 0:
        return {}
    return {"ram_total_bytes": total, "ram_used_bytes": total - available}


def system_details():
    disk = shutil.disk_usage("/")
    return {
        "hostname": socket.gethostname(),
        "uptime_seconds": int(float(Path("/proc/uptime").read_text().split()[0])),
        "os": platform_name(),
        "disk_free_bytes": disk.free,
        "disk_total_bytes": disk.total,
        **memory_details(),
        "display_connected": hdmi_available(),
        **network_details(),
    }


def platform_name():
    try:
        return platform.freedesktop_os_release().get("PRETTY_NAME", "")
    except OSError:
        return ""


def package_details():
    output = command("apt", "list", "--upgradable", timeout=30)
    if output is None:
        return {}
    updates = {"package_updates": sum("[upgradable" in line for line in output.splitlines())}
    try:
        updates["package_lists_at"] = int(Path("/var/lib/apt/periodic/update-success-stamp").stat().st_mtime)
    except OSError:
        pass
    return updates


class Reporter:
    def __init__(self, player_url, *, cog_profile=None):
        self.origin = urlsplit(player_url)
        self.cog_profile = cog_profile
        self.token = persistent_token(player_url)
        self.digest = hashlib.sha256(self.token.encode()).hexdigest()
        # The player links only the digest through its authenticated session.
        self.player_url = player_url + "#device=" + self.digest
        self.stopped = threading.Event()
        self.power_controls = False
        threading.Thread(target=self.run, name="tv-status", daemon=True).start()
        threading.Thread(target=self.run_power, name="tv-power", daemon=True).start()

    def close(self):
        self.stopped.set()

    def request(self, path, payload, *, cookie=None):
        connection = http.client.HTTPSConnection(self.origin.hostname, self.origin.port, timeout=5)
        try:
            headers = {"Content-Type": "application/json"}
            if cookie is None:
                headers["Authorization"] = f"Bearer {self.token}"
            else:
                headers["Cookie"] = f"photobooth_tv_device={cookie}"
            connection.request("POST", path, json.dumps(payload), headers)
            with connection.getresponse() as response:
                if response.status == 204:
                    return {}
                if response.status == 200:
                    result = json.loads(response.read(4096))
                    return result if isinstance(result, dict) else None
        except (OSError, ValueError, http.client.HTTPException):
            pass
        finally:
            connection.close()

    def link_cog(self):
        if self.cog_profile is None or self.stopped.is_set():
            return
        cookie_jar = self.cog_profile / "cookies.sqlite"
        host = self.origin.hostname
        try:
            with closing(sqlite3.connect(f"{cookie_jar.as_uri()}?mode=ro", uri=True, timeout=1)) as db:
                cookie = db.execute(
                    "SELECT value FROM moz_cookies WHERE name = 'photobooth_tv_device' "
                    "AND host IN (?, ?) AND path = '/tv' AND isSecure = 1 AND expiry > ? ORDER BY expiry DESC LIMIT 1",
                    (host, "." + host, int(time.time())),
                ).fetchone()
        except sqlite3.Error:
            return
        if cookie:
            self.request("/tv/device-link", {"device": self.digest}, cookie=cookie[0])

    def run_power(self):
        self.power_controls = all(
            command("sudo", "-n", "-l", *SYSTEMCTL, verb) is not None
            for verb in POWER_ACTIONS.values()
        )
        if not self.power_controls:
            return
        failed = None
        while not self.stopped.is_set():
            payload = {"display_connected": hdmi_available()}
            if failed:
                payload["failed"] = failed
            response = self.request("/tv/power", payload)
            if response is not None:
                failed = None
            queued = response.get("command") if response else None
            if isinstance(queued, dict) and not self.stopped.is_set():
                action = queued.get("action")
                verb = POWER_ACTIONS.get(action) if isinstance(action, str) else None
                if verb:
                    if command("sudo", "-n", *SYSTEMCTL, verb) is not None:
                        return
                    failed = queued.get("id")
            self.stopped.wait(2 if response is not None else GALLERY_CHECK_INTERVAL)

    def run(self):
        packages = {}
        check_packages_at = 0
        while not self.stopped.is_set():
            try:
                sent = self.request("/tv/report", {**system_details(), **packages, "power_controls": self.power_controls}) is not None
            except (OSError, ValueError):
                sent = False
            if not sent:
                self.link_cog()
            if sent and time.monotonic() >= check_packages_at and not self.stopped.is_set():
                packages = package_details()
                check_packages_at = time.monotonic() + (900 if packages else 120)
            self.stopped.wait(15 if sent else GALLERY_CHECK_INTERVAL)
