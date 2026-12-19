#!/usr/bin/env python3
# Copyright (C) 2026 Jonas Brehmer

"""Use the signed device release to provision a Raspberry Pi."""

import argparse
import fcntl
from pathlib import Path
import shutil
import subprocess
from urllib.parse import urlsplit
from uuid import uuid4

from setup import write_unit
from updater import Updater, extract_release, load_json, release_version, write_json

SOURCE = Path(__file__).resolve().parents[1]
TV_HOME = Path("/var/lib/photobooth-tv-updater")


def booth_config(app, origin, channel):
    # A source-based installation can keep its settings and local media.
    current = subprocess.run(
        ["systemctl", "--user", "show", "photobooth.service", "-p", "WorkingDirectory", "--value"],
        capture_output=True, text=True, check=False,
    ).stdout.strip()
    existing = Path(current) / "config.json"
    if current and existing.is_file():
        config = load_json(existing)
    else:
        config = load_json(app / "config.json")
    config["gallery_environment"] = channel
    previous = urlsplit(config.get("upload_url", ""))
    previous_origin = previous._replace(path="", query="", fragment="").geturl()
    if channel == "production" and previous_origin != origin:
        config["upload_url"] = origin + "/api/uploads"
        config["upload_token"] = ""
    write_json(app / "config.json", config)


def provision_booth(payload, origin, key, channel):
    # The virtual environment and kiosk shortcut need a permanent app path.
    root = Path.home() / ".local/share/photobooth-install"
    app = root / "photobooth"
    shutil.copytree(SOURCE / "photobooth", app, dirs_exist_ok=True, ignore=shutil.ignore_patterns("config.json"))
    if not (app / "config.json").exists():
        shutil.copyfile(SOURCE / "photobooth/config.json", app / "config.json")
    shutil.copytree(payload, app, dirs_exist_ok=True)
    shutil.copytree(SOURCE / "device-updates", root / "device-updates", dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns("__pycache__"))
    booth_config(app, origin, channel)
    subprocess.run(["bash", app / "install.sh", "--updates", origin, key], check=True)


def provision_tv(payload, origin, key):
    app = SOURCE / "tv-display"
    shutil.copytree(payload, app, dirs_exist_ok=True, ignore=shutil.ignore_patterns("player-static"))
    shutil.copytree(payload / "player-static", SOURCE / "gallery/static")
    subprocess.run(["bash", app / "install.sh", origin + "/tv", "--release-key", key], check=True)


def upgrade(home, kind, origin, version, bundle, signature, key):
    with (home / "update.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        updater = Updater(home)
        if (updater.kind != kind or updater.config["origin"].rstrip("/") != origin
                or (home / "release-key.pem").read_bytes() != key.read_bytes()):
            raise ValueError("The chosen release channel does not match the device's configured Gallery and key.")
        if "pending" in updater.state:
            raise ValueError("Wait for the updater to finish recovering the previous release.")
        previous = updater.link.resolve(strict=True)
        installed = release_version(previous)
        if version == installed:
            write_unit(home / "updater.py", Path(__file__).with_name("updater.py").read_text())
            print(f"Release {version} is already installed.")
            return
        if version <= max(installed, updater.state["highest"]):
            raise ValueError("An existing device can install a release newer than its highest attempted version.")
        target = updater.releases / f"{version}-{uuid4()}"
        try:
            candidate = updater.prepare_release(bundle, signature, target, version)
            with updater.booth_lock() as capture_lock:
                if capture_lock:
                    try:
                        fcntl.flock(capture_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError as exc:
                        raise ValueError("Wait for the booth to finish its capture.") from exc
                if not updater.matching_environment(updater.local_health()):
                    raise ValueError("Wait for the device to start with its configured Gallery.")
                installed_ok = updater.activate(candidate, previous, version)
        except (OSError, ValueError, subprocess.SubprocessError):
            if "pending" not in updater.state:
                updater.progress("failed", version)
            raise
        # The setup archive is verified separately before this script is run.
        # Refresh the stable updater so future Gallery updates can report progress.
        if not installed_ok:
            raise ValueError("The device restored the previous release after the health check failed.")
        write_unit(home / "updater.py", Path(__file__).with_name("updater.py").read_text())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=("booth", "tv"))
    parser.add_argument("channel", choices=("dev", "production"))
    parser.add_argument("origin")
    parser.add_argument("version", type=int)
    for name in ("bundle", "signature", "key"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    home = Path.home() / ".local/share/photobooth-updater" if args.kind == "booth" else TV_HOME
    try:
        if (home / "config.json").is_file():
            upgrade(home, args.kind, args.origin, args.version, args.bundle, args.signature, args.key)
        else:
            payload = SOURCE / "payload"
            payload.mkdir()
            extract_release(args.bundle, payload, args.kind, args.version)
            if args.kind == "booth":
                provision_booth(payload, args.origin, args.key, args.channel)
            else:
                provision_tv(payload, args.origin, args.key)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
