#!/usr/bin/env python3
"""Start and supervise the Gallery player in a single Chromium kiosk window."""

import argparse
import json
from pathlib import Path
import shutil
import signal
import subprocess
import time
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

CONFIG = Path("/etc/photobooth-tv/gallery-url")
PROBE_TIMEOUT = 3
PROBE_INTERVAL = 5
RESTART_DELAY = 2


def gallery_urls(value):
    if any(character.isspace() or ord(character) < 32 for character in value) or "\\" in value:
        raise ValueError("Enter an HTTPS Gallery URL ending in /tv.")
    parts = urlsplit(value)
    path = parts.path.rstrip("/")
    if (parts.scheme != "https" or not parts.hostname or parts.username is not None
            or parts.query or parts.fragment or path != "/tv"):
        raise ValueError("Enter an HTTPS Gallery URL ending in /tv.")
    # Accessing port also rejects malformed or out-of-range values.
    parts.port
    return parts._replace(path="/tv").geturl(), parts._replace(path="/healthz").geturl()


def gallery_ready(health_url):
    try:
        request = Request(health_url, headers={"Accept": "application/json", "Cache-Control": "no-cache"})
        with urlopen(request, timeout=PROBE_TIMEOUT) as response:
            if response.status != 200 or response.url != health_url:
                return False
            data = json.loads(response.read(4096))
            return isinstance(data, dict) and data.get("status") == "ok"
    except (OSError, ValueError):
        return False


def browser_command(browser, player_url, profile):
    return [
        browser,
        "--ozone-platform=wayland",
        "--kiosk",
        f"--user-data-dir={profile}",
        "--no-first-run",
        "--no-default-browser-check",
        "--noerrdialogs",
        "--disable-session-crashed-bubble",
        "--password-store=basic",
        "--disk-cache-size=16777216",
        player_url,
    ]


def watch_browser(process, health_url):
    outage = False
    while True:
        try:
            status = process.wait(timeout=PROBE_INTERVAL)
        except subprocess.TimeoutExpired:
            reachable = gallery_ready(health_url)
            if reachable and outage:
                print("Gallery is reachable again. Reopening the player.", flush=True)
                return
            if not reachable and not outage:
                outage = True
                print("Waiting for Gallery to reconnect.", flush=True)
        else:
            print(f"Chromium exited ({status}). Reopening the player.", flush=True)
            return


def close_browser(process):
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=8)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def run_kiosk(browser, player_url, health_url, profile):
    command = browser_command(browser, player_url, profile)
    while True:
        if not gallery_ready(health_url):
            print("Waiting for Gallery before opening the player.", flush=True)
            while True:
                time.sleep(PROBE_INTERVAL)
                if gallery_ready(health_url):
                    break
        process = subprocess.Popen(command)
        try:
            watch_browser(process, health_url)
        finally:
            close_browser(process)
        time.sleep(RESTART_DELAY)


def shutdown(*_args):
    raise KeyboardInterrupt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-url", metavar="URL", help="Validate and print the player URL without launching Chromium.")
    args = parser.parse_args()
    if args.check_url is not None:
        try:
            player_url, _ = gallery_urls(args.check_url)
        except ValueError as exc:
            parser.error(str(exc))
        print(player_url)
        return

    try:
        player_url, health_url = gallery_urls(CONFIG.read_text().strip())
    except (OSError, ValueError) as exc:
        parser.exit(1, f"Could not read the TV player URL from {CONFIG}. {exc}\n")
    browser = shutil.which("chromium")
    if not browser:
        parser.exit(1, "Chromium was not found. Run the TV installer.\n")
    profile = Path.home() / ".local" / "share" / "photobooth-tv" / "chromium"
    profile.mkdir(mode=0o700, parents=True, exist_ok=True)
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGHUP, shutdown)
    try:
        run_kiosk(browser, player_url, health_url, profile)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
