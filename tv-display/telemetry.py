"""Report Raspberry Pi status to the Gallery paired with this kiosk."""

import hashlib
import http.client
import ipaddress
import json
import os
import platform
import secrets
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

SYSTEMCTL = ("/usr/bin/systemctl", "--no-block")
POWER_ACTIONS = {"shutdown": "poweroff", "restart": "reboot"}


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


def system_details():
    disk = shutil.disk_usage("/")
    return {
        "hostname": socket.gethostname(),
        "uptime_seconds": int(float(Path("/proc/uptime").read_text().split()[0])),
        "os": platform_name(),
        "disk_free_bytes": disk.free,
        "disk_total_bytes": disk.total,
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
    def __init__(self, player_url):
        self.origin = urlsplit(player_url)
        self.token = secrets.token_urlsafe(32)
        # Chromium supplies only the digest through its authenticated player session.
        self.player_url = player_url + "#device=" + hashlib.sha256(self.token.encode()).hexdigest()
        self.stopped = threading.Event()
        self.power_controls = False
        threading.Thread(target=self.run, name="tv-status", daemon=True).start()
        threading.Thread(target=self.run_power, name="tv-power", daemon=True).start()

    def close(self):
        self.stopped.set()

    def request(self, path, payload):
        connection = http.client.HTTPSConnection(self.origin.hostname, self.origin.port, timeout=5)
        try:
            connection.request("POST", path, json.dumps(payload), {
                "Authorization": f"Bearer {self.token}", "Content-Type": "application/json",
            })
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

    def run_power(self):
        self.power_controls = all(
            command("sudo", "-n", "-l", *SYSTEMCTL, verb) is not None
            for verb in POWER_ACTIONS.values()
        )
        if not self.power_controls:
            return
        failed = None
        while not self.stopped.is_set():
            response = self.request("/tv/power", {"failed": failed} if failed else {})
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
            self.stopped.wait(2)

    def run(self):
        packages = {}
        check_packages_at = 0
        while not self.stopped.is_set():
            try:
                sent = self.request("/tv/report", {**system_details(), **packages, "power_controls": self.power_controls}) is not None
            except (OSError, ValueError):
                sent = False
            if sent and time.monotonic() >= check_packages_at and not self.stopped.is_set():
                packages = package_details()
                check_packages_at = time.monotonic() + (900 if packages else 120)
            self.stopped.wait(15 if sent else 5)
