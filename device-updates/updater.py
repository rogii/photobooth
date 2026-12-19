#!/usr/bin/env python3
# Copyright (C) 2026 Jonas Brehmer

"""Pull and install a signed Photobooth application release."""

import argparse
import base64
from contextlib import nullcontext
import fcntl
import hashlib
import http.client
import json
import os
import re
from pathlib import Path, PurePosixPath
import shutil
import stat
import subprocess
import tempfile
import time
from urllib.parse import urlsplit
from uuid import UUID
from zipfile import BadZipFile, ZipFile

MAX_BUNDLE = 16 * 1024 * 1024
MAX_EXPANDED = 64 * 1024 * 1024
GALLERY_DEV_ORIGIN = "https://fotodev.partition.se"
TV_UNITS = ("photobooth-tv-network.service", "photobooth-tv-portal.service", "getty@tty1.service")


def sync_directory(path):
    directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def write_json(path, data, *, public=False):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            json.dump(data, stream)
            stream.flush()
            if public:
                # This transient file contains only a phase, version and percentage.
                os.fchmod(stream.fileno(), 0o644)
            else:
                os.fsync(stream.fileno())
            tmp.replace(path)
            if not public:
                sync_directory(path.parent)
        finally:
            tmp.unlink(missing_ok=True)


def set_current(link, target):
    temporary = link.with_name(".current-next")
    temporary.unlink(missing_ok=True)
    temporary.symlink_to(target, target_is_directory=True)
    temporary.replace(link)
    sync_directory(link.parent)


def load_json(path, default=None):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        if default is not None:
            return default
        raise


def release_version(path):
    data = load_json(path / "release.json", {})
    return data.get("version", 0)


def extract_release(bundle, destination, kind, version):
    with ZipFile(bundle) as archive:
        members = archive.infolist()
        if len(members) > 2048 or sum(member.file_size for member in members) > MAX_EXPANDED:
            raise ValueError("Release exceeds unpacked size limits.")
        if archive.getinfo("release.json").file_size > 1024:
            raise ValueError("Release metadata is too large.")
        metadata = json.loads(archive.read("release.json"))
        if metadata["kind"] != kind or metadata["version"] != version:
            raise ValueError("Release does not match the requested device and version.")
        for member in members:
            relative = PurePosixPath(member.filename)
            if (not relative.parts or relative.is_absolute() or ".." in relative.parts or "\\" in member.filename
                    or not stat.S_ISREG(member.external_attr >> 16)):
                raise ValueError("Release contains an unsafe archive entry.")
            target = destination.joinpath(*relative.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(member) as source, target.open("xb") as output:
                shutil.copyfileobj(source, output)
                output.flush()
                os.fsync(output.fileno())
            target.chmod(0o755 if (member.external_attr >> 16) & 0o111 else 0o644)
        for directory, _, _ in os.walk(destination, topdown=False):
            sync_directory(directory)


class Gallery:
    def __init__(self, origin, token, *, device_kind=None):
        self.origin = urlsplit(origin)
        if (self.origin.scheme != "https" or not self.origin.hostname or self.origin.username
                or self.origin.password or self.origin.path not in ("", "/") or self.origin.query or self.origin.fragment):
            raise ValueError("Use the Gallery's HTTPS origin.")
        self.headers = {"Authorization": f"Bearer {token}"}
        if device_kind:
            self.headers["X-Photobooth-Device"] = device_kind

    def request(self, method, path, *, payload=None, bundle=None, progress=None):
        connection = http.client.HTTPSConnection(self.origin.hostname, self.origin.port, timeout=15)
        try:
            headers = dict(self.headers)
            body = None
            if payload is not None:
                headers["Content-Type"] = "application/json"
                body = json.dumps(payload)
            connection.request(method, "/api/device-updates" + path, body=body, headers=headers)
            with connection.getresponse() as response:
                if response.status == 401 and payload is not None and "X-Photobooth-Device" in self.headers:
                    # An unregistered booth or an unpaired TV can try again after setup.
                    return {"job": None}
                if response.status != 200:
                    raise OSError(f"Gallery returned HTTP {response.status}.")
                if bundle is None:
                    return json.loads(response.read(4096))
                signature = base64.b64decode(response.getheader("X-Release-Signature", ""), validate=True)
                if not 1 <= len(signature) <= 1024:
                    raise ValueError("Missing or invalid release signature.")
                total = 0
                size = response.length
                if progress:
                    progress(0, size)
                while chunk := response.read(64 * 1024):
                    total += len(chunk)
                    if total > MAX_BUNDLE:
                        raise ValueError("Release exceeds download size limit.")
                    bundle.write(chunk)
                    if progress:
                        progress(total, size)
                return signature
        finally:
            connection.close()


class Updater:
    def __init__(self, home):
        self.home = home
        self.config = load_json(home / "config.json")
        self.kind = self.config["kind"]
        self.link = home / "current"
        self.state_file = home / "state.json"
        self.state = load_json(self.state_file, {"highest": 0})
        self.releases = home / "releases"
        self.units = ("photobooth.service",) if self.kind == "booth" else TV_UNITS
        self.systemctl = ["/usr/bin/systemctl"] + (["--user"] if self.kind == "booth" else [])

    def progress(self, phase, version=None, percent=None):
        try:
            write_json(self.home / "progress.json", {
                "phase": phase, "version": version, "percent": percent,
            }, public=True)
        except OSError as exc:
            print(f"Could not report update progress: {exc}", flush=True)

    def save(self):
        write_json(self.state_file, self.state)

    def complete(self, job_id, status, detail):
        self.state.pop("pending", None)
        if job_id is not None:
            self.state["result"] = {"id": job_id, "state": status, "detail": detail}
        self.save()
        self.progress(status, self.state["highest"])
        print(detail, flush=True)

    def restart(self):
        subprocess.run([*self.systemctl, "restart", *self.units], check=True, timeout=75)

    def local_health(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.config["port"], timeout=2)
        try:
            connection.request("GET", "/device-update-health")
            with connection.getresponse() as response:
                if response.status == 200:
                    return json.loads(response.read(2048))
        except (OSError, ValueError, http.client.HTTPException):
            pass
        finally:
            connection.close()
        return {}

    def matching_environment(self, health):
        origin = self.config["origin"].rstrip("/")
        return health.get("origin") == origin and (self.kind != "booth" or health.get("capture_guard") is True)

    def gallery(self):
        origin = self.config["origin"].rstrip("/")
        # An installed updater from before normal enrollment can still use its
        # existing update-only credential.
        if token := self.config.get("token"):
            return Gallery(origin, token)
        if self.kind == "booth":
            settings = load_json(Path(self.config["baseline"]) / "config.json", {})
            if settings.get("gallery_environment") == "dev":
                if origin != GALLERY_DEV_ORIGIN:
                    return None
                token = settings.get("gallery_dev_token", "")
            else:
                target = urlsplit(settings.get("upload_url", "").strip())
                if origin != target._replace(path="", query="", fragment="").geturl():
                    return None
                token = settings.get("upload_token", "")
            if not isinstance(token, str):
                return None
            token = token.strip()
            if not re.fullmatch(r"[!-~]{1,256}", token):
                return None
        else:
            reporter = hashlib.sha256(f"{origin}/tv".encode()).hexdigest()
            path = Path("/var/lib/photobooth-tv/.local/share/photobooth-tv") / f"reporter-{reporter}"
            try:
                # The TV user owns this path. Read it with that user's access.
                result = subprocess.run(
                    ["/usr/sbin/runuser", "-u", "photobooth-tv", "--", "/usr/bin/head", "-c", "64", "--", path],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5,
                )
                token = result.stdout.decode("ascii") if result.returncode == 0 else ""
            except (OSError, UnicodeError, subprocess.TimeoutExpired):
                return None
            if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
                return None
        return Gallery(origin, token, device_kind=self.kind)

    def healthy(self, expected, *, require_origin=True):
        deadline = time.monotonic() + 40
        consecutive = 0
        while time.monotonic() < deadline:
            health = self.local_health()
            capture_safe = self.kind != "booth" or health.get("capture_guard") is True
            same_origin = not require_origin or self.matching_environment(health)
            if health.get("version") == expected and capture_safe and same_origin:
                try:
                    active = subprocess.run([*self.systemctl, "is-active", *self.units],
                                            capture_output=True, text=True, timeout=5).stdout.splitlines()
                except subprocess.TimeoutExpired:
                    active = []
                consecutive = consecutive + 1 if active == ["active"] * len(self.units) else 0
                if consecutive >= 3:
                    return True
            else:
                consecutive = 0
            time.sleep(2)
        return False

    def rollback(self):
        pending = self.state["pending"]
        previous = Path(pending["previous"])
        self.progress("rolling_back", self.state["highest"])
        set_current(self.link, previous)
        self.restart()
        if not self.healthy(release_version(previous), require_origin=False):
            raise OSError("Previous release restored on disk. Its service health check is still failing.")
        self.complete(pending["id"], "rolled_back", "Previous release restored and verified.")

    def booth_lock(self):
        if self.kind == "booth":
            return (self.home / "capture.lock").open("a")
        return nullcontext()

    def stage(self, gallery, job_id, version):
        self.releases.mkdir(exist_ok=True)
        target = self.releases / f"{version}-{job_id}"
        if target.is_dir():
            return target
        last_report = 0

        def download_progress(received, size):
            nonlocal last_report
            now = time.monotonic()
            if not received or now - last_report >= 0.5 or received == size:
                percent = min(100, received * 100 // size) if size and size > 0 else None
                self.progress("downloading", version, percent)
                last_report = now

        with tempfile.TemporaryDirectory(dir=self.releases) as work:
            folder = Path(work)
            bundle = folder / "release.zip"
            with bundle.open("wb") as stream:
                self.progress("downloading", version)
                signature = gallery.request("GET", f"/{job_id}/bundle", bundle=stream, progress=download_progress)
            signed = folder / "release.sig"
            signed.write_bytes(signature)
            return self.prepare_release(bundle, signed, target, version)

    def prepare_release(self, bundle, signed, target, version):
        self.releases.mkdir(exist_ok=True)
        self.progress("verifying", version)
        if subprocess.run(["openssl", "dgst", "-sha256", "-verify", self.home / "release-key.pem",
                           "-signature", signed, bundle], check=False, timeout=15).returncode:
            raise ValueError("Release signature verification failed.")
        self.progress("installing", version)
        with tempfile.TemporaryDirectory(dir=self.releases) as work:
            payload = Path(work) / "payload"
            payload.mkdir()
            extract_release(bundle, payload, self.kind, version)
            if self.kind == "booth":
                fonts = Path(self.config["baseline"]) / "static" / "event-fonts"
                if fonts.is_dir():
                    (payload / "static" / "event-fonts").symlink_to(fonts, target_is_directory=True)
                    sync_directory(payload / "static")
            payload.chmod(0o755)
            payload.rename(target)
            sync_directory(self.releases)
        return target

    def activate(self, candidate, previous, version, job_id=None):
        self.state["highest"] = version
        self.state["pending"] = {"id": job_id, "previous": str(previous)}
        self.save()
        try:
            set_current(self.link, candidate)
            self.progress("restarting", version)
            # Give an open display time to pick up the restart phase before its service stops.
            time.sleep(3 if self.kind == "tv" else 1)
            self.restart()
            if not self.healthy(version):
                raise OSError("Candidate did not pass its service health checks.")
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"Rolling back: {exc}", flush=True)
            self.rollback()
            return False
        self.state["previous"] = str(previous)
        self.complete(job_id, "installed", "Installed and verified locally.")
        return True

    def clean_releases(self):
        if not self.releases.exists():
            return
        current = self.link.resolve()
        previous = self.state.get("previous")
        for path in self.releases.iterdir():
            if path != current and str(path) != previous:
                shutil.rmtree(path)

    def run(self):
        local_request = self.home / "local-update-request"
        requested = False
        if self.kind == "booth":
            (self.home / "local-update-supported").touch(exist_ok=True)
            try:
                requested = time.time() - local_request.stat().st_mtime < 120
                if not requested:
                    local_request.unlink(missing_ok=True)
            except FileNotFoundError:
                pass
        if "pending" in self.state:
            with self.booth_lock() as capture_lock:
                if capture_lock:
                    try:
                        fcntl.flock(capture_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        return
                self.rollback()
        health = self.local_health()
        if not self.matching_environment(health):
            if requested:
                local_request.unlink(missing_ok=True)
                self.progress("unavailable")
            return
        gallery = self.gallery()
        if gallery is None:
            if requested:
                local_request.unlink(missing_ok=True)
                self.progress("unavailable")
            return
        previous = self.link.resolve(strict=True)
        installed = release_version(previous)
        payload = {
            "installed": installed, "highest": max(installed, self.state["highest"]), "result": self.state.get("result"),
        }
        if requested:
            payload["request_latest"] = True
        try:
            response = gallery.request("POST", "", payload=payload)
        except (OSError, http.client.HTTPException):
            if requested:
                local_request.unlink(missing_ok=True)
                self.progress("unavailable")
            raise
        job = response.get("job")
        if requested:
            local_request.unlink(missing_ok=True)
            if not job:
                self.progress("up_to_date" if response.get("up_to_date") is True else "unavailable")
        if not job:
            self.clean_releases()
            return
        job_id = str(UUID(job["id"]))
        version = job["version"]
        if type(version) is not int or not max(installed, self.state["highest"]) < version < 2**31:
            self.complete(job_id, "failed", "Release number is invalid or has already been attempted.")
            return
        try:
            candidate = self.stage(gallery, job_id, version)
        except (BadZipFile, KeyError, TypeError, ValueError) as exc:
            print(f"Release rejected: {exc}", flush=True)
            self.complete(job_id, "failed", "Release signature or bundle validation failed.")
            return
        except (OSError, http.client.HTTPException):
            self.progress("retrying", version)
            raise
        with self.booth_lock() as capture_lock:
            if capture_lock:
                try:
                    fcntl.flock(capture_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    self.progress("waiting", version)
                    return
            if not self.matching_environment(self.local_health()):
                self.progress("unavailable")
                return
            self.activate(candidate, previous, version, job_id)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    # Prevent manual runs or reordered timer events from switching the application concurrently.
    with (args.directory / "update.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        Updater(args.directory).run()


if __name__ == "__main__":
    main()
