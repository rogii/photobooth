# Copyright (C) 2026 Jonas Brehmer

"""Synchronize Gallery previews and serve playback over loopback."""

from contextlib import contextmanager
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlsplit

from local_rotation import Rotation
from settings import GALLERY_CHECK_INTERVAL, RELEASE_LABEL, RELEASE_VERSION
from tv_schedule import slideshow_active

MAX_ASSET = 8 * 1024**2
MAX_MANIFEST = 32 * 1024**2
CACHE_LIMIT = 2 * 1024**3
DISK_RESERVE = 256 * 1024**2
CEC_RETRY_SECONDS = 60
STATIC_FILES = {
    "/static/tv-display.css": "text/css",
    "/static/tv-display.js": "text/javascript",
    "/static/tv-grid.js": "text/javascript",
}


def atomic_write(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
            handle.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def read_json(path):
    try:
        return json.loads(path.read_bytes())
    except (OSError, ValueError):
        return {}


def asset_location(url):
    return "/media/" + hashlib.sha256(url.encode()).hexdigest()


def asset_paths(manifest, budget):
    paths = {}
    ordered = [event[key] for event in manifest["events"] for key in ("logo", "qr")]
    ordered.extend(photo[key] for photo in manifest["photos"] for key in ("image", "tile"))
    for url in dict.fromkeys(filter(None, ordered)):
        if not url.startswith(("/tv/photos/", "/tv/events/")):
            continue
        size = int(parse_qs(urlsplit(url).query).get("size", [1024**2])[0])
        if 0 < size <= min(MAX_ASSET, budget):
            paths[asset_location(url)] = url
            budget -= size
    return paths


def local_manifest(manifest):
    def local(record, fields):
        return {**record, **{key: asset_location(record[key]) if record[key] else None for key in fields}}

    return {**manifest, "events": [local(event, ("logo", "qr")) for event in manifest["events"]],
            "photos": [local(photo, ("image", "tile")) for photo in manifest["photos"]]}


def send_cec(command):
    try:
        result = subprocess.run(
            ["cec-ctl", "--skip-info", "--verbose", "--playback", "--no-rc-passthrough", "--to", "0", command],
            timeout=5, capture_output=True, text=True,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    # cec-ctl may exit successfully even if the TV did not acknowledge the message.
    return result.returncode == 0 and any(line.strip().startswith("Tx, OK") for line in result.stdout.splitlines())


class PlayerHandler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(4)
        super().setup()

    def log_message(self, *_):
        pass

    def reply(self, body=b"", content_type="application/json", status=200):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; base-uri 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        player = self.server.player
        if self.headers.get("Host") != urlsplit(player.url).netloc:
            return self.reply(status=421)
        if self.path == "/":
            with player.lock:
                page = player.manifest.get("page") if player.ready else None
            return self.reply(page.encode(), "text/html; charset=utf-8") if page else self.reply(status=404)
        if self.path in STATIC_FILES:
            asset = Path(__file__).parent / "player-static" / self.path.rsplit("/", 1)[-1]
            if asset.is_file():
                return self.reply(asset.read_bytes(), STATIC_FILES[self.path])
        with player.lock:
            url = player.assets.get(self.path)
            try:
                body = player.file(self.path).read_bytes() if url and self.path in player.available else None
            except OSError:
                body = None
        if body is None:
            return self.reply(status=404)
        return self.reply(body, "image/jpeg" if url.startswith("/tv/photos/") else "image/png")

    def do_POST(self):
        player = self.server.player
        if (self.headers.get("Host") != urlsplit(player.url).netloc
                or self.headers.get("Origin") != player.url.rstrip("/")
                or self.headers.get_content_type() != "application/json"):
            return self.reply(status=403)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 4096:
                return self.reply(status=400)
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                return self.reply(status=400)
        except ValueError:
            return self.reply(status=400)
        if self.path == "/tv/state":
            state = player.state(payload)
            return self.reply(json.dumps(state).encode()) if state else self.reply(status=401)
        if self.path == "/tv/power-ready":
            return self.reply(status=player.power_ready(payload))
        return self.reply(status=404)


class LocalPlayer:
    def __init__(self, reporter, directory):
        self.reporter = reporter
        self.directory = directory
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.stopped = threading.Event()
        self.lock = threading.Lock()
        self.manifest = {}
        self.assets = {}
        self.asset_retry = {}
        self.available = set()
        self.images = set()
        self.used_bytes = 0
        self.active = False
        self.current = None
        self.power = None
        self.update_offer = (None, 0)
        self.status_at = 0
        self.online = False
        self.retry_at = time.monotonic()
        self.history = read_json(directory / "rotation.json")
        self.rotation = Rotation(self.history)
        saved = read_json(directory / "library.json")
        if saved:
            try:
                self.use_manifest(saved)
            except (ValueError, KeyError, TypeError):
                (directory / "library.json").unlink(missing_ok=True)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), PlayerHandler)
        self.server.player = self
        self.url = f"http://127.0.0.1:{self.server.server_port}/"
        self.player_url = self.url + "#device=" + reporter.digest
        for target in (self.server.serve_forever, self.sync, self.report):
            threading.Thread(target=target, daemon=True).start()
        self.cec_thread = threading.Thread(target=self.control_hdmi, daemon=True)
        self.cec_thread.start()

    @property
    def ready(self):
        return self.active

    def close(self):
        self.stopped.set()
        self.server.shutdown()
        self.server.server_close()
        self.cec_thread.join()

    def file(self, location):
        return self.directory / location.rsplit("/", 1)[-1]

    def gallery_connection(self):
        origin = self.reporter.origin
        return http.client.HTTPSConnection(origin.hostname, origin.port, timeout=4)

    @contextmanager
    def request(self, method, path, payload=None, *, connection=None):
        private_connection = connection is None
        if private_connection:
            connection = self.gallery_connection()
        try:
            headers = {"Authorization": f"Bearer {self.reporter.token}", "Content-Type": "application/json"}
            connection.request(method, path, json.dumps(payload) if payload is not None else None, headers)
            with connection.getresponse() as response:
                try:
                    yield response
                finally:
                    if not response.isclosed():
                        connection.close()
        finally:
            if private_connection:
                connection.close()

    def use_manifest(self, manifest):
        files = {path.name: path.stat().st_size for path in self.directory.iterdir() if len(path.name) == 64}
        free = shutil.disk_usage(self.directory).free
        budget = min(CACHE_LIMIT, max(0, free + sum(files.values()) - DISK_RESERVE))
        assets = asset_paths(manifest, budget)
        local = local_manifest(manifest)
        with self.lock:
            if self.manifest and self.manifest["display"] != manifest["display"]:
                self.rotation = Rotation({})
                self.history = {}
                self.active = False
            self.manifest = local
            self.assets = assets
            now = time.monotonic()
            self.asset_retry = {location: retry for location, retry in self.asset_retry.items()
                                if location in assets and retry > now}
            self.available = {location for location in assets if self.file(location).name in files}
            self.used_bytes = sum(files[self.file(location).name] for location in self.available)
            self.images = {photo["image"] for photo in local["photos"]}
            self.active = self.active or not self.images or bool(self.images & self.available)
            for name in files.keys() - {self.file(location).name for location in assets}:
                (self.directory / name).unlink(missing_ok=True)

    def clear(self):
        with self.lock:
            self.manifest = {}
            self.active = False
            self.assets = {}
            self.asset_retry.clear()
            self.available.clear()
            self.used_bytes = 0
            self.current = self.power = None
            self.update_offer = (None, 0)
            self.status_at = 0
            self.rotation = Rotation({})
            self.history = {}
            for path in self.directory.iterdir():
                if path.name in {"library.json", "rotation.json"} or len(path.name) == 64:
                    path.unlink(missing_ok=True)

    def sync(self):
        connection = self.gallery_connection()
        try:
            while not self.stopped.is_set():
                self.retry_at = time.monotonic() + GALLERY_CHECK_INTERVAL
                try:
                    self.sync_once(connection, deadline=self.retry_at)
                except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException):
                    connection.close()
                    self.online = False
                self.stopped.wait(max(0, self.retry_at - time.monotonic()))
        finally:
            connection.close()

    def sync_once(self, connection=None, *, deadline=None):
        if deadline is None:
            deadline = time.monotonic() + GALLERY_CHECK_INTERVAL
        with self.request("GET", "/tv/sync", connection=connection) as response:
            if response.status == 401:
                self.online = False
                if self.manifest:
                    print("Gallery revoked the local playback pairing. Clearing its library.", flush=True)
                    self.clear()
                return
            if response.status != 200:
                self.online = False
                return
            raw = response.read(MAX_MANIFEST + 1)
            if len(raw) > MAX_MANIFEST:
                raise ValueError("Gallery playback library is too large")
            manifest = json.loads(raw)
        if self.stopped.is_set():
            return
        self.use_manifest(manifest)
        saved = self.directory / "library.json"
        if not saved.exists() or saved.read_bytes() != raw:
            atomic_write(saved, raw)
        self.online = True
        for location, url in self.assets.items():
            if self.stopped.is_set() or time.monotonic() >= deadline:
                break
            if location in self.available or location in self.asset_retry:
                continue
            try:
                if self.download(location, url, connection):
                    continue
            except (OSError, http.client.HTTPException):
                if connection:
                    connection.close()
                self.online = False
                break
            self.asset_retry[location] = time.monotonic() + 15

    def download(self, location, url, connection):
        with self.request("GET", url, connection=connection) as response:
            if response.status != 200 or response.headers.get_content_type() not in ("image/jpeg", "image/png"):
                return
            data = response.read(MAX_ASSET + 1)
        if data and len(data) <= MAX_ASSET and not self.stopped.is_set():
            with self.lock:
                if self.used_bytes + len(data) > CACHE_LIMIT or shutil.disk_usage(self.directory).free - len(data) < DISK_RESERVE:
                    return
                atomic_write(self.file(location), data)
                self.available.add(location)
                self.used_bytes += len(data)
                self.active = self.active or location in self.images
                return True

    def state(self, payload):
        with self.lock:
            if not self.ready:
                return None
            scheduled_off = not slideshow_active(self.manifest["settings"].get("slideshow_schedule"))
            if scheduled_off:
                state = {"scheduled_off": True}
            else:
                state = self.rotation.play(self.manifest, self.available.__contains__, payload)
                history = self.rotation.history()
                if history != self.history:
                    atomic_write(self.directory / "rotation.json", json.dumps(history).encode())
                    self.history = history
            self.current = None if scheduled_off else payload.get("current")
            self.status_at = time.monotonic()
            offer, checked_at = self.update_offer
            available = offer if self.online and time.monotonic() - checked_at < 20 else None
            return {**state, "power": self.power, "release": {"installed": RELEASE_LABEL, "available": available},
                    "sync_delay_ms": None if self.online else
                    max(0, round((self.retry_at - time.monotonic()) * 1000))}

    def control_hdmi(self):
        requested = None
        applied = None
        retry_at = 0
        standby_requested = False
        while not self.stopped.is_set():
            with self.lock:
                schedule = self.manifest.get("settings", {}).get("slideshow_schedule")
            if isinstance(schedule, dict) and schedule.get("cec") is True:
                command = "--image-view-on" if slideshow_active(schedule) else "--standby"
            else:
                command = "--image-view-on" if standby_requested else None
            if command != requested:
                requested = command
                retry_at = 0
            if command is None:
                applied = None
            elif command != applied and time.monotonic() >= retry_at:
                if command == "--standby":
                    standby_requested = True
                if send_cec(command):
                    applied = command
                    standby_requested = command == "--standby"
                else:
                    # The prior state is uncertain if a transmission was not acknowledged.
                    applied = None
                    if not retry_at:
                        print(f"HDMI-CEC {command[2:]} was not acknowledged. Retrying in {CEC_RETRY_SECONDS} seconds.", flush=True)
                    retry_at = time.monotonic() + CEC_RETRY_SECONDS
            self.stopped.wait(2)

    def report(self):
        while not self.stopped.is_set():
            delay = 2
            if self.online and self.status_at and time.monotonic() - self.status_at <= 10:
                try:
                    with self.request("POST", "/tv/local-status", {"current": self.current, "release_status": True}) as response:
                        if response.status == 200:
                            data = json.loads(response.read(4096))
                            self.power = data.get("power")
                            release = data.get("release")
                            offer = release.get("available") if isinstance(release, dict) else None
                            if (not isinstance(offer, dict) or type(offer.get("sequence")) is not int
                                    or offer["sequence"] <= RELEASE_VERSION):
                                offer = None
                            self.update_offer = (offer, time.monotonic())
                        else:
                            self.power = None
                            self.update_offer = (None, 0)
                            delay = GALLERY_CHECK_INTERVAL
                except (OSError, ValueError, http.client.HTTPException):
                    self.power = None
                    self.update_offer = (None, 0)
                    delay = GALLERY_CHECK_INTERVAL
            self.stopped.wait(delay)

    def power_ready(self, payload):
        try:
            with self.request("POST", "/tv/power-ready", payload) as response:
                return response.status
        except (OSError, http.client.HTTPException):
            return 503
