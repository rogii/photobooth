#!/usr/bin/env python3
"""Start and supervise the Gallery player in a single kiosk window."""

import argparse
import json
from pathlib import Path
import shutil
import signal
import subprocess
import time
from urllib.request import Request, urlopen

from portal import LOCAL_URL
from settings import gallery_urls, read_gallery_urls
from telemetry import Reporter

PROBE_TIMEOUT = 3
PROBE_INTERVAL = 5
RESTART_DELAY = 2
BROWSER_CONFIG = Path("/etc/photobooth-tv/browser")
DRM_DEVICES = Path("/sys/class/drm")


def fetch_json(url):
    try:
        request = Request(url, headers={"Accept": "application/json", "Cache-Control": "no-cache"})
        with urlopen(request, timeout=PROBE_TIMEOUT) as response:
            if response.status != 200 or response.url != url:
                return {}
            data = json.loads(response.read(4096))
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def gallery_ready(health_url):
    return fetch_json(health_url).get("status") == "ok"


def hdmi_available():
    statuses = list(DRM_DEVICES.glob("card*-HDMI-A-*/status"))
    try:
        return not statuses or any(status.read_text().strip() != "disconnected" for status in statuses)
    except OSError:
        return True


def browser_command(browser, player_url, profile):
    if Path(browser).name == "cog":
        return [
            browser,
            "--platform=wl",
            "--webprocess-failure=exit",
            f"--cookie-jar=sqlite:{profile / 'cookies.sqlite'}",
            player_url,
        ]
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


def watch_browser(process, urls, *, local, portal_open=True):
    outage = False
    while True:
        try:
            status = process.wait(timeout=PROBE_INTERVAL)
        except subprocess.TimeoutExpired:
            if read_gallery_urls() != urls:
                return
            reachable = bool(urls and gallery_ready(urls[1]))
            if local and reachable:
                return
            if local and not portal_open and fetch_json(LOCAL_URL + "status").get("mode"):
                return
            if not local and not reachable and fetch_json(LOCAL_URL + "status").get("mode") == "hotspot":
                return
            if reachable and outage:
                print("Gallery is reachable again. Reopening the player.", flush=True)
                return
            if urls and not reachable and not outage:
                outage = True
                print("Waiting for Gallery to reconnect.", flush=True)
        else:
            print(f"The browser exited ({status}). Reopening the player.", flush=True)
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


def run_kiosk(browser, profile):
    reporter = None
    previous_urls = None
    uses_cog = Path(browser).name == "cog"
    try:
        while True:
            if uses_cog and not hdmi_available():
                print("Waiting for an HDMI display before launching Cog.", flush=True)
                while not hdmi_available():
                    time.sleep(PROBE_INTERVAL)
            urls = read_gallery_urls()
            local = not urls or not gallery_ready(urls[1])
            if urls != previous_urls:
                if reporter:
                    reporter.close()
                reporter = Reporter(urls[0]) if urls else None
                previous_urls = urls
            portal_open = True
            if local:
                print("Showing the local network status page.", flush=True)
                portal_open = bool(fetch_json(LOCAL_URL + "status").get("mode"))
            player_url = LOCAL_URL if local else reporter.player_url
            process = subprocess.Popen(browser_command(browser, player_url, profile))
            try:
                watch_browser(process, urls, local=local, portal_open=portal_open)
            finally:
                close_browser(process)
            time.sleep(RESTART_DELAY)
    finally:
        if reporter:
            reporter.close()


def shutdown(*_args):
    raise KeyboardInterrupt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-url", metavar="URL", help="Validate and print the player URL.")
    args = parser.parse_args()
    if args.check_url is not None:
        try:
            player_url, _ = gallery_urls(args.check_url)
        except ValueError as exc:
            parser.error(str(exc))
        print(player_url)
        return

    try:
        browser_name = BROWSER_CONFIG.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        browser_name = "chromium"
    if browser_name not in {"chromium", "cog"}:
        parser.exit(1, "Invalid TV browser configuration. Run the TV installer.\n")
    browser = shutil.which(browser_name)
    if not browser:
        parser.exit(1, f"The {browser_name} browser was not found. Run the TV installer.\n")
    profile = Path.home() / ".local" / "share" / "photobooth-tv" / browser_name
    profile.mkdir(mode=0o700, parents=True, exist_ok=True)
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGHUP, shutdown)
    try:
        run_kiosk(browser, profile)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
