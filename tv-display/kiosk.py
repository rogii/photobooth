#!/usr/bin/env python3
# Copyright (C) 2026 Jonas Brehmer

"""Start and supervise the Gallery player in a single kiosk window."""

import argparse
import json
from pathlib import Path
import shutil
import signal
import subprocess
import time
from urllib.request import Request, urlopen

from local_player import LocalPlayer
from portal import KIOSK_HEALTH, LOCAL_URL, RELEASE_VERSION, update_progress
from settings import GALLERY_CHECK_INTERVAL, gallery_urls, read_gallery_urls
from telemetry import Reporter, hdmi_available

PROBE_TIMEOUT = 3
PROBE_INTERVAL = 2
RESTART_DELAY = 2
BROWSER_CONFIG = Path("/etc/photobooth-tv/browser")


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


def update_local_health(ready):
    try:
        if ready:
            KIOSK_HEALTH.write_text(str(RELEASE_VERSION))
        else:
            KIOSK_HEALTH.unlink(missing_ok=True)
    except OSError:
        # Without a login runtime directory the updater cannot verify this session.
        pass


def watch_browser(process, urls, *, local, portal_open=True, player=None, cached=False, updating=False):
    missed_checks = 0
    next_check = 0
    while True:
        try:
            status = process.wait(timeout=PROBE_INTERVAL)
        except subprocess.TimeoutExpired:
            update_local_health(True)
            if bool(update_progress()) != updating:
                return True
            if updating:
                continue
            if read_gallery_urls() != urls:
                return
            if player and player.ready != cached:
                print("Switching to local playback." if player.ready else "Local playback is unavailable. Reopening Gallery.", flush=True)
                return
            if cached:
                continue
            if local and not portal_open and fetch_json(LOCAL_URL + "status").get("mode"):
                return
            now = time.monotonic()
            if urls and now >= next_check:
                next_check = now + GALLERY_CHECK_INTERVAL
                if gallery_ready(urls[1]):
                    if local:
                        return
                    if missed_checks >= 2:
                        print("Gallery recovered after a sustained outage. Reopening the player.", flush=True)
                        return
                    if missed_checks:
                        print("Gallery recovered. Keeping the player open.", flush=True)
                    missed_checks = 0
                else:
                    missed_checks += 1
                    if missed_checks == 1:
                        print("Waiting for Gallery to reconnect.", flush=True)
            if not local and missed_checks and fetch_json(LOCAL_URL + "status").get("mode") == "hotspot":
                return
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
    player = None
    previous_urls = None
    uses_cog = Path(browser).name == "cog"
    waiting_for_hdmi = False
    try:
        while True:
            urls = read_gallery_urls()
            if urls != previous_urls:
                if player:
                    player.close()
                if reporter:
                    reporter.close()
                reporter = Reporter(urls[0], cog_profile=profile if uses_cog else None) if urls else None
                player = None
                if reporter:
                    try:
                        player = LocalPlayer(reporter, profile.parent / "cache" / reporter.digest)
                    except OSError as exc:
                        print(f"Could not start local playback: {exc}", flush=True)
                previous_urls = urls
            if uses_cog and not hdmi_available():
                if not waiting_for_hdmi:
                    print("Waiting for an HDMI display before launching Cog.", flush=True)
                    waiting_for_hdmi = True
                update_local_health(True)
                time.sleep(PROBE_INTERVAL)
                continue
            waiting_for_hdmi = False
            updating = bool(update_progress())
            cached = bool(player and player.ready)
            local = not updating and not cached and (not urls or not gallery_ready(urls[1]))
            portal_open = True
            if local:
                print("Showing the local network status page.", flush=True)
                portal_open = bool(fetch_json(LOCAL_URL + "status").get("mode"))
            if updating:
                player_url = LOCAL_URL + "software-update"
            else:
                player_url = player.player_url if cached else LOCAL_URL if local else reporter.player_url
            process = subprocess.Popen(browser_command(browser, player_url, profile))
            switched = False
            try:
                switched = watch_browser(
                    process, urls, local=local, portal_open=portal_open, player=player, cached=cached, updating=updating,
                )
            finally:
                # Switching to or from progress is expected during an update.
                # Keep the existing heartbeat while the replacement browser starts.
                if not switched:
                    update_local_health(False)
                close_browser(process)
            if not switched:
                time.sleep(RESTART_DELAY)
    finally:
        update_local_health(False)
        if player:
            player.close()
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
