#!/usr/bin/env python3
"""Enroll the updater on an existing Raspberry Pi booth or TV installation."""

import argparse
import fcntl
import getpass
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from updater import Gallery, TV_UNITS, set_current, write_json

TIMER = """[Unit]
Description=Check Gallery for device updates

[Timer]
OnStartupSec=20s
OnUnitInactiveSec=30s

[Install]
WantedBy=timers.target
"""


def write_unit(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(content)
            stream.flush()
            os.fchmod(stream.fileno(), 0o644)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=("tv", "booth"))
    parser.add_argument("origin")
    parser.add_argument("public_key", type=Path)
    parser.add_argument("--booth-app", type=Path, help="Existing booth application directory.")
    args = parser.parse_args()
    booth = args.kind == "booth"
    if (os.geteuid() == 0) == booth or booth != (args.booth_app is not None):
        parser.error("Run as the booth service user with --booth-app, or as root for a TV.")
    origin = args.origin.rstrip("/")
    Gallery(origin, "")
    if booth:
        home = Path.home() / ".local/share/photobooth-updater"
        units = Path.home() / ".config/systemd/user"
        baseline = args.booth_app.resolve(strict=True)
        for path in (home, baseline):
            if not re.fullmatch(r"/[A-Za-z0-9._/-]+", str(path)):
                parser.error("The booth installation path contains unsupported systemd characters.")
        if not (baseline / ".venv/bin/python").is_file() or not (baseline / "config.json").is_file():
            parser.error("Install the booth app and its virtual environment first.")
        services = ("photobooth.service",)
        ctl = ["systemctl", "--user"]
    else:
        home = Path("/var/lib/photobooth-tv-updater")
        units = Path("/etc/systemd/system")
        baseline = Path("/usr/local/lib/photobooth-tv")
        if not (baseline / "session.sh").is_file():
            parser.error("Install the TV kiosk first.")
        services = TV_UNITS
        ctl = ["systemctl"]
    if not shutil.which("openssl"):
        parser.error("Install the openssl package before enrolling.")
    public_key = args.public_key.read_bytes()
    key_path = home / "release-key.pem"
    if key_path.exists() and key_path.read_bytes() != public_key:
        parser.error("The existing release key differs. Preserve the current key when re-enrolling.")
    token = getpass.getpass("Gallery update credential: ").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        parser.error("Invalid Gallery update credential.")
    home.mkdir(parents=True, exist_ok=True)
    home.chmod(0o700 if booth else 0o755)
    with (home / "update.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        install(args, origin, token, home, units, baseline, services, ctl, public_key)


def install(args, origin, token, home, units, baseline, services, ctl, public_key):
    booth = args.kind == "booth"
    key_path = home / "release-key.pem"
    write_json(home / "config.json", {
        "kind": args.kind, "origin": origin, "token": token, "baseline": str(baseline), "port": 8080 if booth else 8780,
    })
    key_path.write_bytes(public_key)
    shutil.copyfile(Path(__file__).with_name("updater.py"), home / "updater.py")
    if not (home / "current").is_symlink():
        set_current(home / "current", baseline)
    if booth:
        write_unit(units / "photobooth.service.d/70-device-updater.conf", f"""[Service]
WorkingDirectory={home}/current
Environment=PHOTOBOOTH_CONFIG={baseline}/config.json
Environment=PHOTOBOOTH_UPDATE_LOCK={home}/capture.lock
ExecStart=
ExecStart={baseline}/.venv/bin/python {home}/current/app.py --host 0.0.0.0 --port 8080 --manage-wifi
""")
    else:
        for unit, script in zip(services, ("network.py", "portal.py")):
            runtime_dir = ""
            if script == "portal.py":
                runtime_dir = "RuntimeDirectory=\nRuntimeDirectory=photobooth-tv-portal\nRuntimeDirectoryMode=0700\n"
            write_unit(units / f"{unit}.d/70-device-updater.conf", f"""[Service]
{runtime_dir}ExecStart=
ExecStart=/usr/bin/python3 {home}/current/{script}
""")
        profile = Path(__file__).resolve().parents[1] / "tv-display/profile"
        write_unit(Path("/var/lib/photobooth-tv/.profile"), profile.read_text())
    write_unit(units / "photobooth-device-update.service", f"""[Unit]
Description=Install a queued Photobooth release from Gallery

[Service]
Type=oneshot
TimeoutStartSec=6min
ExecStart=/usr/bin/python3 {home}/updater.py {home}
""")
    write_unit(units / "photobooth-device-update.timer", TIMER)
    subprocess.run([*ctl, "daemon-reload"], check=True)
    subprocess.run([*ctl, "restart", *services], check=True)
    subprocess.run([*ctl, "enable", "--now", "photobooth-device-update.timer"], check=True)


if __name__ == "__main__":
    main()
