#!/usr/bin/env python3
# Copyright (C) 2026 Jonas Brehmer

"""Local photobooth web server for Raspberry Pi and browser based UI testing."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import hmac
import io
import json
import math
import os
import re
import select
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from flask import Flask, jsonify, redirect, render_template, request, send_file, send_from_directory, session
from PIL import Image, ImageDraw, ImageOps

from bluetooth_remote import BluetoothRemote
from gallery_admin import GalleryAdmin
from gallery_recovery import GalleryRecovery
from gallery_media import (
    capture_assets, capture_receipt, capture_sha256, capture_variant_paths, overlay_history, queue_deleted_capture,
    requeue_capture_overlay,
    sync_gallery_deletions, sync_gallery_purges, sync_gallery_session_purges, sync_local_purges, upload_capture, write_job,
)
from wifi import Wifi
from localization import DEFAULT_LANGUAGE, LANGUAGES, localization_context, translate

BASE = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.environ.get("PHOTOBOOTH_CONFIG", BASE / "config.json"))
UPDATE_LOCK = os.environ.get("PHOTOBOOTH_UPDATE_LOCK")
DEVICE_DATA = Path(os.environ.get("PHOTOBOOTH_DATA", Path.home() / "Photobooth"))
GALLERY_DEV_UPLOAD_URL = "https://fotodev.partition.se/api/uploads"


def gallery_data_root(environment):
    production = DEVICE_DATA.resolve()
    if environment == "production":
        return DEVICE_DATA
    development = DEVICE_DATA.with_name(f"{DEVICE_DATA.name}-dev").resolve()
    if production == development or production in development.parents or development in production.parents:
        raise ValueError("Gallery development needs a separate data directory.")
    return development


def set_data_root(root):
    # Select paths before starting any request handlers or background workers.
    global DATA, SESSIONS, UPLOAD_QUEUE, GALLERY_BRANDING, CAPTURE_PURGES, GALLERY_RECOVERY
    global LAST_SESSION, DISPLAY_FILE, NEXT_DISPLAY_FILE, LOCKED_SESSION
    DATA = root
    SESSIONS = root / "sessions"
    UPLOAD_QUEUE = root / "upload-queue"
    GALLERY_BRANDING = root / ".gallery-branding"
    CAPTURE_PURGES = root / ".capture-purges"
    GALLERY_RECOVERY = root / ".gallery-recovery.json"
    LAST_SESSION = root / "last-session.json"
    DISPLAY_FILE = root / "latest-display.jpg"
    NEXT_DISPLAY_FILE = root / "latest-display-next.jpg"
    LOCKED_SESSION = root / "locked-session.json"


set_data_root(DEVICE_DATA)
GALLERY_CATALOG_WAIT_SECONDS = 5
GALLERY_CAPTURE_CHECK_TIMEOUT = 1.0
GALLERY_CAPTURE_CLOSED = "This Gallery session is closed. Choose an open session to take photos."
CAPTURE_TIMINGS_FILENAME = "capture-timings.json"
TIMING_SAMPLE_LIMIT = 3
ADMIN_PORT = 8081
SERVER_INSTANCE_ID = uuid.uuid4().hex
ACCENT_COLORS = {
    "green": "#e2fa83",
    "blue": "#78baff",
    "teal": "#5fe1d0",
    "purple": "#c3a0ff",
    "bright pink": "#ff62cb",
    "red": "#ff7878",
    "orange": "#ffab60",
    "yellow": "#ffdf68",
}
CAPTURE_LAYOUTS = {
    "side-gallery": "Side gallery",
    "filmstrip": "Filmstrip",
    "event-sidebar": "Event sidebar",
    "spotlight": "Spotlight",
    "contact-sheet": "Contact sheet",
    "print-table": "Print table",
}
CAPTURE_ASPECT_RATIOS = ("16:9", "3:2", "4:3", "1:1", "9:16")
DEFAULT_CAPTURE_ASPECT_RATIO = CAPTURE_ASPECT_RATIOS[0]
EVENT_FONTS = {
    "system": "System sans",
    "serif": "Classic serif",
    "mono": "Monospace",
    "cantarell": "Cantarell",
    "comfortaa": "Comfortaa",
    "eb-garamond": "EB Garamond",
    "lato": "Lato",
    "roboto-slab": "Roboto Slab",
}
DEFAULT_ACCENT = "green"
FOOTER_LOGO_UPLOAD_LIMIT = 2 * 1024 * 1024
STANDARD_LOGO_DIR = BASE / "static" / "standard-logos"
STANDARD_LOGOS = json.loads((STANDARD_LOGO_DIR / "logos.json").read_text())


class GalleryCaptureClosed(RuntimeError):
    def __init__(self):
        super().__init__(GALLERY_CAPTURE_CLOSED)


def valid_shared_logo_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:[a-f0-9]{32}|[a-f0-9]{64})--.{1,48}\.png", value):
        return False
    name = value.split("--", 1)[1][:-4]
    return all(char.isalnum() or char in " -_" for char in name)


def exit_kiosk_browser():
    if not hasattr(os, "pidfd_open"):
        raise RuntimeError("The kiosk browser launcher is only available on Linux.")
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
    profile = Path.home() / ".config" / "photobooth-kiosk-chromium"
    try:
        pid = int((runtime / "photobooth-kiosk" / "browser.pid").read_text())
        if pid <= 1:
            raise ValueError("Invalid browser PID")
        fd = os.pidfd_open(pid)
        try:
            process = Path(f"/proc/{pid}")
            args = (process / "cmdline").read_bytes().rstrip(b"\0").split(b"\0")
            profile_arg = os.fsencode(f"--user-data-dir={profile}")
            kiosk_args = b"--kiosk" in args and profile_arg in args
            if len(args) == 1 and (process / "exe").resolve().name in {"chromium", "chromium-browser"}:
                # Chromium can rewrite argv as a single process title.
                title = b" " + args[0] + b" "
                kiosk_args = b" --kiosk " in title and b" " + profile_arg + b" " in title
            if not kiosk_args:
                raise ValueError("Kiosk browser arguments did not match")
            signal.pidfd_send_signal(fd, signal.SIGTERM)
        finally:
            os.close(fd)
    except (OSError, ValueError) as exc:
        raise RuntimeError("No kiosk browser can be closed. Start it with launch-kiosk.sh.") from exc


def read_config():
    try:
        return json.loads(CONFIG_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def sync_path(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class CameraCommandError(RuntimeError):
    """gPhoto2 rejected a command and returned control to the shell."""


class PhotoboothService:
    def __init__(self, demo=False, manage_wifi=False):
        self.config = read_config()
        self.gallery_environment = "dev" if self.config.get("gallery_environment") == "dev" else "production"
        set_data_root(gallery_data_root(self.gallery_environment))
        self.active_dev_token = self.config.get("gallery_dev_token", "").strip()
        if self.active_dev_token == self.config.get("upload_token", "").strip():
            self.active_dev_token = ""
        self.gallery_restart_requested = False
        self.config.setdefault("capture_lead_seconds", 1.2)
        self.config.setdefault("selfie_long_press_seconds", 1.0)
        self.config.setdefault("admin_pin", "1234")
        self.config.setdefault("idle_photo_wall_columns", 3)
        self.config.setdefault("capture_layout", "side-gallery")
        if self.config.get("capture_aspect_ratio") not in CAPTURE_ASPECT_RATIOS:
            self.config["capture_aspect_ratio"] = DEFAULT_CAPTURE_ASPECT_RATIO
        language = self.config.pop("prompt_language", DEFAULT_LANGUAGE)
        language = self.config.get("language", language)
        self.config["language"] = language if isinstance(language, str) and language in LANGUAGES else DEFAULT_LANGUAGE
        self.config.setdefault("event_font", "system")
        self.demo = demo
        self.camera_lock = threading.Lock()
        self.camera_process = None
        self.camera_options = None
        self.state_lock = threading.Lock()
        self.camera_available = bool(demo)
        self.camera_error = "" if demo else "Checking camera connection…"
        self.stop_event = threading.Event()
        self.gallery_wakeup = threading.Event()
        self.gallery_status_wakeup = threading.Event()
        self.upload_wakeup = threading.Event()
        self.recovery = GalleryRecovery(GALLERY_RECOVERY, UPLOAD_QUEUE, self.write_gallery_file)
        self.gallery_catalog = (None, [])
        self.gallery_capture_check = (None, None, 0, False)
        self.gallery_catalog_deadline = time.monotonic() + GALLERY_CATALOG_WAIT_SECONDS
        self.wifi = Wifi(self.stop_event, enabled=manage_wifi and not demo, on_change=self.gallery_status_wakeup.set)
        self.busy = False
        self.status = "Choose or create a session"
        self.countdown = ""
        self.session = None
        self.selfie_connected = False
        self.selfie_seen = False
        self.last_session = self._read_last_session()
        self.locked_session = self._read_session_file(LOCKED_SESSION)
        if self.locked_session:
            self.session = dict(self.locked_session)
            self.last_session = dict(self.locked_session)
            self.status = f"Session ready · {self.session['name']}"
        self.session_timings = self.read_session_timings(self.session)
        self.flash = None
        self.flash_available = False
        self.recent_photo = None
        self.recent_photo_session_id = None
        self.recent_photo_version = ""
        self.recent_photo_time = None
        self.result_duration = 0
        self.phase = "idle"
        self.photo_number = 0
        self.photo_total = 0
        self.prepare_started = None
        self.batch_sequence = False
        self.photo_wall_revision = 0
        self.capture_generation = 0
        self.host_info_lock = threading.Lock()
        self.internet_checked_at = 0.0
        self.internet_connected = False

        self.footer_logo_dir = DATA / "footer-logos"
        self.footer_logo_marker = self.footer_logo_dir / ".active"
        self.active_footer_logo = None
        try:
            self.active_footer_logo = self.footer_logo_path(self.footer_logo_marker.read_text().strip()).name
        except (OSError, ValueError):
            pass

        DATA.mkdir(parents=True, exist_ok=True)
        DEVICE_DATA.mkdir(parents=True, exist_ok=True)
        SESSIONS.mkdir(parents=True, exist_ok=True)
        UPLOAD_QUEUE.mkdir(parents=True, exist_ok=True)
        self.gallery_admin = GalleryAdmin(self, DATA, {
            "capture_layout": CAPTURE_LAYOUTS,
            "event_font": EVENT_FONTS,
            "capture_aspect_ratio": {ratio: ratio for ratio in CAPTURE_ASPECT_RATIOS},
            "accent_color": {color: color.title() for color in ACCENT_COLORS},
        }, SERVER_INSTANCE_ID, device_data=DEVICE_DATA,
            updates_home=Path(UPDATE_LOCK).parent if UPDATE_LOCK else None)
        self.bluetooth_remote = BluetoothRemote(
            DEVICE_DATA / ".selfie-button", self.stop_event, self.set_selfie_connection,
            self.capture_from_remote, lambda: self.config["selfie_long_press_seconds"],
            enabled=not self.demo,
        )
        self._init_gpio()
        self.gallery_admin.start()
        if not self.demo:
            threading.Thread(target=self.camera_health_worker, daemon=True, name="camera-health").start()
        threading.Thread(target=self.gallery_worker, daemon=True, name="gallery-events").start()
        threading.Thread(target=self.overlay_worker, daemon=True, name="session-overlays").start()
        threading.Thread(target=self.upload_worker, daemon=True, name="upload-queue").start()

    def set_selfie_connection(self, connected):
        with self.state_lock:
            if self.selfie_connected != connected:
                self.gallery_status_wakeup.set()
            self.selfie_connected = connected
            if connected and self.session:
                self.selfie_seen = True

    def capture_from_remote(self, count):
        try:
            self.start_configured_capture(count)
        except (RuntimeError, ValueError):
            # A press during another capture or before session selection is ignored.
            pass

    def camera_health_worker(self):
        """Keep checking the camera so the kiosk can recover after USB reconnects."""
        while not self.stop_event.is_set():
            if self.busy or not self.camera_lock.acquire(timeout=0.2):
                self.stop_event.wait(1)
                continue
            error = ""
            try:
                with self.open_camera() as camera:
                    self.sequence_command(camera, "summary", timeout=8)
            except (OSError, RuntimeError) as exc:
                error = str(exc)
            finally:
                self.camera_lock.release()
            with self.state_lock:
                if self.camera_error != error or self.camera_available != (not error):
                    self.gallery_status_wakeup.set()
                self.camera_available = not error
                self.camera_error = error
            self.stop_event.wait(3)

    def _read_last_session(self):
        try:
            value = json.loads(LAST_SESSION.read_text())
            if (SESSIONS / value.get("id", "")).is_dir():
                return value
        except (OSError, json.JSONDecodeError, TypeError):
            pass
        return None

    @staticmethod
    def _read_session_file(path):
        try:
            value = json.loads(path.read_text())
            if (SESSIONS / value.get("id", "")).is_dir():
                return value
        except (OSError, json.JSONDecodeError, TypeError, AttributeError):
            pass
        return None

    def list_sessions(self, include_hidden=False):
        latest = self._read_session_file(LAST_SESSION)
        sessions = []
        for folder in SESSIONS.iterdir():
            if not folder.is_dir():
                continue
            try:
                metadata = json.loads((folder / "session.json").read_text())
            except (OSError, json.JSONDecodeError):
                metadata = {}
            if latest and latest.get("id") == folder.name:
                metadata = {**latest, **metadata}
            try:
                stamp = (folder / "session.json").stat().st_mtime
            except OSError:
                stamp = folder.stat().st_mtime
            try:
                sort_time = datetime.fromisoformat(metadata.get("created_at", "")).timestamp()
            except (TypeError, ValueError):
                sort_time = stamp
            sessions.append({
                "id": folder.name,
                "name": metadata.get("name") or folder.name,
                "created_at": metadata.get("created_at", ""),
                "photo_dir": metadata.get("photo_dir", ""),
                "overlay": metadata.get("overlay", ""),
                "overlay_paused": bool(metadata.get("overlay_paused", False)),
                "overlay_reapply": bool(metadata.get("overlay_reapply", False)),
                "sort_time": sort_time,
                "locked": bool(self.locked_session and self.locked_session.get("id") == folder.name),
                "hidden": bool(metadata.get("hidden", False)),
                "gallery_event_id": metadata.get("gallery_event_id"),
                "gallery_sync": bool(metadata.get("gallery_sync")),
                "origin": metadata.get("origin") or ("gallery" if folder.name.startswith("gallery-") else "local"),
                "active": bool(self.session and self.session.get("id") == folder.name),
            })
        sessions.sort(key=lambda item: item["sort_time"], reverse=True)
        return sessions if include_hidden else [item for item in sessions if not item["hidden"]]

    def host_info(self):
        now = time.monotonic()
        with self.host_info_lock:
            if now - self.internet_checked_at >= 20:
                try:
                    with urllib.request.urlopen("https://connectivitycheck.gstatic.com/generate_204", timeout=2) as response:
                        self.internet_connected = 200 <= response.status < 300
                except (OSError, urllib.error.URLError):
                    self.internet_connected = False
                self.internet_checked_at = time.monotonic()
            try:
                disk = shutil.disk_usage(DATA)
                used = disk.used
                total = disk.total
                free = disk.free
                percent = round(used * 100 / total, 1) if total else 0
            except OSError:
                used = total = free = 0
                percent = 0
            return {
                "disk": {"path": str(DATA), "used_bytes": used, "total_bytes": total, "free_bytes": free, "used_percent": percent},
                "internet_connected": self.internet_connected,
                "hotspot": self.wifi.status["hotspot"],
            }

    @staticmethod
    def session_from_item(item):
        keys = (
            "id", "name", "created_at", "hidden", "photo_dir", "overlay", "overlay_paused", "overlay_reapply",
            "gallery_event_id", "gallery_sync", "origin",
        )
        return {key: item[key] for key in keys if key in item}

    def footer_logo_path(self, filename):
        if not isinstance(filename, str) or Path(filename).name != filename or not filename.endswith(".png"):
            raise ValueError("Footer logo not found")
        if filename in STANDARD_LOGOS:
            return STANDARD_LOGO_DIR / filename
        shared = self.gallery_logo_library(self.gallery_target()[0])
        if ((shared / f".{filename}").exists()
                or (self.footer_logo_dir / ".hidden" / filename).exists()):
            raise ValueError("Footer logo not found")
        for folder in (self.footer_logo_dir, shared):
            path = folder / filename
            if path.is_file() and not path.is_symlink():
                return path
        raise ValueError("Footer logo not found")

    def gallery_logo_library(self, endpoint):
        key = hashlib.sha256(endpoint.encode()).hexdigest()
        return self.footer_logo_dir / ".gallery" / key

    def list_footer_logos(self):
        shared = self.gallery_logo_library(self.gallery_target()[0])
        uploads = {path.name for folder in (self.footer_logo_dir, shared)
                   for path in folder.glob("*.png") if path.is_file() and not path.is_symlink()}
        logos = [{"id": filename, "name": name, "standard": True} for filename, name in STANDARD_LOGOS.items()]
        for filename in sorted(uploads, key=lambda value: value.partition("--")[-1].casefold()):
            try:
                path = self.footer_logo_path(filename)
            except ValueError:
                continue
            logos.append({"id": filename, "name": path.stem.partition("--")[2] or path.stem, "standard": False})
        return logos

    def add_footer_logo(self, upload):
        if not upload or not upload.filename:
            raise ValueError("Choose a PNG, JPEG, or WebP logo")
        content = upload.stream.read(FOOTER_LOGO_UPLOAD_LIMIT + 1)
        if len(content) > FOOTER_LOGO_UPLOAD_LIMIT:
            raise ValueError("Choose a logo no larger than 2 MB")
        try:
            with Image.open(io.BytesIO(content), formats=("PNG", "JPEG", "WEBP")) as source:
                if max(source.size) > 4096:
                    raise ValueError("Logo dimensions must be 4096 pixels or smaller")
                logo = ImageOps.exif_transpose(source).convert("RGBA")
                # Fit both the footer and admin preview at 2x pixel density.
                logo.thumbnail((192, 96), Image.Resampling.LANCZOS)
                logo.info.clear()
        except (OSError, Image.DecompressionBombError) as exc:
            raise ValueError("Could not read the logo as a PNG, JPEG, or WebP image") from exc
        name = self.safe_event_name(Path(upload.filename).stem)[:48].strip() or "Logo"
        filename = f"{uuid.uuid4().hex}--{name}.png"
        self.footer_logo_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=self.footer_logo_dir) as temp_dir:
            pending = Path(temp_dir) / "logo.png"
            logo.save(pending, "PNG")
            pending.replace(self.footer_logo_dir / filename)
        self.gallery_wakeup.set()

    def set_active_footer_logo(self, filename):
        with self.state_lock:
            self._set_active_footer_logo(filename)

    def _set_active_footer_logo(self, filename):
        if filename is None:
            self.footer_logo_marker.unlink(missing_ok=True)
        else:
            self.footer_logo_path(filename)
            self.footer_logo_dir.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=self.footer_logo_dir) as temp_dir:
                pending = Path(temp_dir) / "active"
                pending.write_text(filename, encoding="utf-8")
                pending.replace(self.footer_logo_marker)
        self.active_footer_logo = filename
        self.gallery_wakeup.set()

    def remove_footer_logo(self, filename):
        with self.state_lock:
            self.footer_logo_path(filename)
            if filename in STANDARD_LOGOS:
                raise ValueError("Footer logo not found")
            if filename == self.active_footer_logo:
                self._set_active_footer_logo(None)
            hidden = self.footer_logo_dir / ".hidden"
            hidden.mkdir(exist_ok=True, parents=True)
            (hidden / filename).touch()
            (self.footer_logo_dir / filename).unlink(missing_ok=True)

    def session_overlay_path(self, session):
        shared = self.gallery_asset_path(session, "overlay")
        if shared:
            return shared
        if session.get("overlay_paused"):
            return None
        filename = session.get("overlay")
        if filename not in ("overlay.png", "overlay.webp"):
            return None
        return SESSIONS / session["id"] / filename

    def set_session_overlay(self, session_id, upload=None, remove=False):
        with self.state_lock:
            if self.busy:
                raise RuntimeError("Wait for the current capture to finish")
            folder = SESSIONS / session_id
            if folder.name != session_id or folder.is_symlink() or not folder.is_dir():
                raise ValueError("Session not found")
            item = next((item for item in self.list_sessions(include_hidden=True) if item["id"] == session_id), None)
            if not item:
                raise ValueError("Session not found")
            session = self.session_from_item(item)
            if remove:
                for name in ("overlay.png", "overlay.webp"):
                    (folder / name).unlink(missing_ok=True)
                session.pop("overlay", None)
                session.pop("overlay_paused", None)
                session.pop("overlay_reapply", None)
            else:
                if not upload or not upload.filename:
                    raise ValueError("Choose a PNG or WebP overlay image")
                suffix = Path(upload.filename).suffix.lower()
                if suffix not in (".png", ".webp"):
                    raise ValueError("Overlay must be a PNG or WebP image")
                filename = "overlay.png" if suffix == ".png" else "overlay.webp"
                temporary = folder / f".{filename}.tmp"
                try:
                    with Image.open(upload.stream) as source:
                        if source.width > 8000 or source.height > 8000:
                            raise ValueError("Overlay dimensions must be 8000 pixels or smaller")
                        image = ImageOps.exif_transpose(source).convert("RGBA")
                        image.save(temporary, format="PNG" if suffix == ".png" else "WEBP", lossless=True)
                except (OSError, Image.DecompressionBombError) as exc:
                    temporary.unlink(missing_ok=True)
                    raise ValueError("Could not read overlay image") from exc
                for name in ("overlay.png", "overlay.webp"):
                    (folder / name).unlink(missing_ok=True)
                temporary.replace(folder / filename)
                session["overlay"] = filename
                session["overlay_reapply"] = True
            (folder / "session.json").write_text(json.dumps(session, ensure_ascii=False, indent=2))
            if self.session and self.session.get("id") == session_id:
                self.session = session
                self.last_session = dict(session)
                LAST_SESSION.write_text(json.dumps(session, ensure_ascii=False, indent=2))
            self.photo_wall_revision += 1
            return session

    def pause_session_overlay(self, session_id, paused):
        with self.state_lock:
            if self.busy:
                raise RuntimeError("Wait for the current capture to finish")
            folder = SESSIONS / session_id
            if folder.name != session_id or folder.is_symlink() or not folder.is_dir():
                raise ValueError("Session not found")
            item = next((item for item in self.list_sessions(include_hidden=True) if item["id"] == session_id), None)
            if not item:
                raise ValueError("Session not found")
            session = self.session_from_item(item)
            if not session.get("overlay"):
                raise ValueError("This session has no overlay to pause")
            session["overlay_paused"] = bool(paused)
            (folder / "session.json").write_text(json.dumps(session, ensure_ascii=False, indent=2))
            if self.session and self.session.get("id") == session_id:
                self.session = session
                self.last_session = dict(session)
                LAST_SESSION.write_text(json.dumps(session, ensure_ascii=False, indent=2))
            self.photo_wall_revision += 1
            return session

    def make_overlaid_photo(self, photo, session):
        overlay_path = self.session_overlay_path(session)
        if not overlay_path or not overlay_path.is_file():
            return photo
        output_dir = photo.parent / "overlay"
        output_dir.mkdir(parents=True, exist_ok=True)
        output = output_dir / f"{photo.stem}_overlay.jpg"
        self.render_overlay(photo, overlay_path, output)
        return output

    @staticmethod
    def render_overlay(photo, overlay_path, output):
        with Image.open(photo) as source, Image.open(overlay_path) as overlay_source:
            base = ImageOps.exif_transpose(source).convert("RGBA")
            overlay = ImageOps.exif_transpose(overlay_source).convert("RGBA")
            if overlay.size != base.size:
                overlay = ImageOps.fit(overlay, base.size, method=Image.Resampling.LANCZOS)
            base.alpha_composite(overlay)
            base.convert("RGB").save(output, format="JPEG", quality=92, optimize=True)

    def overlay_for_reapply(self, session):
        shared = self.gallery_asset_path(session, "overlay")
        if shared:
            if self.gallery_asset_manifest(shared.parent).get("overlay_reapply") == shared.stem.removeprefix("overlay-"):
                return shared, False
        elif session["overlay_reapply"] and session["overlay"] in ("overlay.png", "overlay.webp"):
            return SESSIONS / session["id"] / session["overlay"], True
        return None, False

    def reapply_session_overlay(self, session):
        session_id = session["id"]
        folder = SESSIONS / session_id
        overlay, local = self.overlay_for_reapply(session)
        if not overlay or not overlay.is_file():
            return
        stamp = overlay.stat().st_mtime_ns
        revision = capture_sha256(overlay)
        completed = folder / "applied-overlay"
        if completed.is_file() and completed.read_text() == revision:
            return
        root = self.session_photo_dir(session)
        if root.is_symlink() or folder.is_symlink():
            return
        photos = self.local_admin_photos(session_id)[1] + self.local_admin_photos(session_id, deleted=True)[1]
        progress = folder / "overlay-progress.json"
        state = self._read_session_file(progress) or {}
        processed = set(state.get("photos", [])) if state.get("revision") == revision else set()
        failed = False
        for item in photos:
            relative = item["relative_path"]
            if relative in processed:
                continue
            photo = root / relative
            output = photo.parent / "overlay" / f"{photo.stem}_overlay.jpg"
            try:
                # Render without the lock so the kiosk can accept captures during a sweep.
                with tempfile.TemporaryDirectory(prefix=".overlay-", dir=folder) as temporary:
                    staged = Path(temporary) / output.name
                    self.render_overlay(photo, overlay, staged)
                    with self.state_lock:
                        if self.stop_event.is_set() or self.busy or not folder.is_dir():
                            return
                        if not photo.is_file():
                            return
                        if photo.resolve() != photo or output.parent.resolve() != output.parent:
                            raise ValueError("Invalid capture path")
                        if self.overlay_for_reapply(session) != (overlay, local) or overlay.stat().st_mtime_ns != stamp:
                            return
                        previous = self.photo_display_path(photo)
                        if previous == photo:
                            original = photo
                            stem, separator, collision = photo.stem.rpartition("__")
                            if photo.parent.name == "deleted" and separator and collision.isdigit():
                                original = root / (stem + photo.suffix)
                            previous = next((path for role, path in capture_assets(original, photo)
                                             if role == "overlay"), photo)
                        if previous.is_symlink() or previous.resolve() != previous:
                            raise ValueError("Invalid previous overlay path")
                        if previous == photo or capture_sha256(previous) != capture_sha256(staged):
                            output.parent.mkdir(exist_ok=True)
                            sync_path(staged)
                            if previous != photo:
                                index = 1
                                while (old := previous.with_stem(f"{previous.stem}_old{index}")).exists():
                                    if old.samefile(previous):
                                        break
                                    index += 1
                                else:
                                    os.link(previous, old)
                            staged.replace(output)
                            sync_path(output.parent)
                            if previous not in (photo, output):
                                previous.unlink(missing_ok=True)
                                sync_path(previous.parent)
                            if (self.recent_photo and self.recent_photo_session_id == session_id
                                    and self.recent_photo_version == photo.name):
                                self.make_display_image(output)
                            self.photo_wall_revision += 1
                        if local:
                            requeue_capture_overlay(self, UPLOAD_QUEUE, SESSIONS, session, photo, revision)
                        processed.add(relative)
                        write_job(self, progress, {"revision": revision, "photos": sorted(processed)})
            except (OSError, ValueError, Image.DecompressionBombError) as error:
                if photo.is_file():
                    failed = True
                    print(f"Session overlay pending for {photo.name}: {error}")
        if not failed:
            with self.state_lock:
                if folder.is_dir() and overlay.is_file() and overlay.stat().st_mtime_ns == stamp:
                    self.write_gallery_file(completed, revision.encode())
                    progress.unlink(missing_ok=True)

    def overlay_worker(self):
        while not self.stop_event.is_set():
            if not self.busy:
                for session in self.list_sessions(include_hidden=True):
                    if self.stop_event.is_set() or self.busy:
                        break
                    try:
                        self.reapply_session_overlay(session)
                    except (OSError, ValueError) as error:
                        print(f"Session overlay pending for {session['id']}: {error}")
            self.stop_event.wait(10)

    @staticmethod
    def photo_display_path(photo):
        composite = photo.parent / "overlay" / f"{photo.stem}_overlay.jpg"
        legacy_composite = photo.parent / "overlays" / photo.name
        legacy_marker = legacy_composite.with_suffix(legacy_composite.suffix + ".overlay.json")
        if not composite.is_file() and legacy_composite.is_file() and legacy_marker.is_file():
            composite.parent.mkdir(parents=True, exist_ok=True)
            legacy_composite.replace(composite)
            legacy_marker.unlink(missing_ok=True)
        return composite if composite.is_file() else photo

    def session_photo_dir(self, session):
        directory = session.get("photo_dir", "")
        candidate = DATA / directory if directory and Path(directory).name == directory and directory not in (".", "..") else None
        reserved = {DATA.resolve(), SESSIONS.resolve(), UPLOAD_QUEUE.resolve(), CAPTURE_PURGES.resolve()}
        if candidate and candidate.resolve().parent == DATA.resolve() and candidate.resolve() not in reserved:
            return candidate
        legacy_name = self.safe_event_name(session["name"])
        if legacy_name in {SESSIONS.name, UPLOAD_QUEUE.name}:
            legacy_name = f"{legacy_name}--legacy-{session['id']}"
        return DATA / legacy_name

    def set_session_hidden(self, session_id, hidden):
        with self.state_lock:
            if self.busy:
                raise RuntimeError("Wait for the current capture to finish")
            folder = SESSIONS / session_id
            if folder.name != session_id or folder.is_symlink() or not folder.is_dir():
                raise ValueError("Session not found")
            item = next((item for item in self.list_sessions(include_hidden=True) if item["id"] == session_id), None)
            if not item:
                raise ValueError("Session not found")
            session = self.session_from_item(item)
            session["hidden"] = bool(hidden)
            (folder / "session.json").write_text(json.dumps(session, ensure_ascii=False, indent=2))
            return session

    def delete_session(self, session_id, *, gallery_purge=None):
        with self.state_lock:
            if gallery_purge:
                target, event_id = gallery_purge
                if self.stop_event.is_set() or self.gallery_target() != target:
                    return None
                if not isinstance(session_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session_id):
                    raise ValueError("Invalid Gallery session ID")
            if self.busy:
                raise RuntimeError("Wait for the current capture to finish")
            folder = SESSIONS / session_id
            if folder.name != session_id or session_id in ("", ".", "..") or folder.is_symlink():
                raise ValueError("Session not found")
            if folder.is_dir():
                sessions = self.list_sessions(include_hidden=True)
                item = next((item for item in sessions if item["id"] == session_id), None)
                if not item:
                    raise ValueError("Session not found")
                if gallery_purge:
                    metadata = folder / "session.json"
                    saved = None if metadata.is_symlink() else self._read_session_file(metadata)
                    if not saved or saved.get("id") != session_id or saved.get("gallery_event_id") not in (None, event_id):
                        raise ValueError("The booth session does not match the Gallery purge request")
                photo_dir = self.session_photo_dir(item)
                protected = {SESSIONS, UPLOAD_QUEUE, CAPTURE_PURGES, GALLERY_BRANDING, self.footer_logo_dir}
                if (photo_dir.is_symlink() or photo_dir.resolve().parent != DATA.resolve()
                        or photo_dir.resolve() in {path.resolve() for path in protected}):
                    raise ValueError("Invalid session photo directory")
                if any(other["id"] != session_id and self.session_photo_dir(other).resolve() == photo_dir.resolve()
                       for other in sessions):
                    raise ValueError("This photo directory is shared by multiple sessions")
                if photo_dir.exists():
                    shutil.rmtree(photo_dir)
                shutil.rmtree(folder)
            elif not gallery_purge or folder.exists():
                raise ValueError("Session not found")
            for job in UPLOAD_QUEUE.glob("*.json"):
                try:
                    queued = json.loads(job.read_text())
                except (FileNotFoundError, json.JSONDecodeError):
                    continue
                if isinstance(queued, dict) and queued.get("session_id") == session_id:
                    job.unlink(missing_ok=True)
            if self.recent_photo_session_id in (None, session_id):
                DISPLAY_FILE.unlink(missing_ok=True)
                NEXT_DISPLAY_FILE.unlink(missing_ok=True)
                self.recent_photo = None
                self.recent_photo_session_id = None
                self.recent_photo_version = ""
                self.recent_photo_time = None
            if self.session and self.session.get("id") == session_id:
                self.session = None
                self.selfie_seen = False
                self.status = "Choose or create a session"
                self.phase = "idle"
            if self.last_session and self.last_session.get("id") == session_id:
                LAST_SESSION.unlink(missing_ok=True)
                self.last_session = None
            if self.locked_session and self.locked_session.get("id") == session_id:
                LOCKED_SESSION.unlink(missing_ok=True)
                self.locked_session = None
            if gallery_purge:
                self.recovery.forget_session(target, session_id)
            self.photo_wall_revision += 1
            self.gallery_status_wakeup.set()
            return {"deleted": session_id}

    def session_archive(self, session_id):
        item = next((item for item in self.list_sessions(include_hidden=True) if item["id"] == session_id), None)
        if not item:
            raise ValueError("Session not found")
        folder = self.session_photo_dir(item)
        event_root = Path(self.safe_event_name(item["name"]))
        timings = SESSIONS / item["id"] / CAPTURE_TIMINGS_FILENAME
        archive = tempfile.SpooledTemporaryFile(max_size=16 * 1024 * 1024, mode="w+b")
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zipped:
            if folder.is_dir():
                for photo in sorted(folder.rglob("*")):
                    if photo.is_file() and photo.suffix.lower() in (".jpg", ".jpeg"):
                        try:
                            zipped.write(photo, event_root / photo.relative_to(folder))
                        except FileNotFoundError:
                            continue
            if timings.is_file():
                zipped.write(timings, event_root / timings.name)
        archive.seek(0)
        return item, archive

    def local_admin_photos(self, session_id=None, *, deleted=False):
        photos = []
        sessions = self.list_sessions(include_hidden=True)
        for item in sessions:
            if session_id and item["id"] != session_id:
                continue
            folder = self.session_photo_dir(item)
            if not folder.is_dir() or folder.is_symlink():
                continue
            search_folder = folder / "deleted" if deleted else folder
            if search_folder.is_symlink():
                continue
            for photo in search_folder.rglob("*"):
                if photo.is_symlink() or not photo.is_file() or photo.suffix.lower() not in (".jpg", ".jpeg"):
                    continue
                relative = photo.relative_to(folder)
                if {part.lower() for part in photo.relative_to(search_folder).parts} & {"deleted", "overlay", "overlays", "sequence"}:
                    continue
                try:
                    modified = photo.stat().st_mtime
                except OSError:
                    continue
                photos.append({
                    "session_id": item["id"],
                    "session_name": item["name"],
                    "relative_path": relative.as_posix(),
                    "name": photo.name,
                    "modified": modified,
                })
        photos.sort(key=lambda photo: photo["modified"], reverse=True)
        return sessions, photos

    def local_admin_photo_path(self, session_id, relative_path, *, allow_deleted=False):
        if not session_id or Path(session_id).name != session_id:
            raise ValueError("Photo not found")
        item = next((entry for entry in self.list_sessions(include_hidden=True) if entry["id"] == session_id), None)
        if not item:
            raise ValueError("Photo not found")
        relative = Path(relative_path)
        if relative.is_absolute() or not relative.parts or ".." in relative.parts:
            raise ValueError("Photo not found")
        if "deleted" in {part.lower() for part in relative.parts} and not (allow_deleted and relative.parts[0] == "deleted"):
            raise ValueError("Photo not found")
        root = self.session_photo_dir(item).resolve()
        target = root / relative
        if (target.resolve() != target or not target.is_file()
                or target.suffix.lower() not in (".jpg", ".jpeg")):
            raise ValueError("Photo not found")
        return root, target, relative

    def move_local_admin_photos(self, photos, *, notify_gallery=True):
        groups = {}
        with self.state_lock:
            if self.busy:
                raise RuntimeError("Wait for the current capture to finish")
            for entry in photos:
                session_id = str(entry.get("session_id", ""))
                relative_path = str(entry.get("relative_path", ""))
                root, source, relative = self.local_admin_photo_path(session_id, relative_path)
                if len(relative.parts) == 2 and relative.parts[0] == "sequence":
                    base, separator, index = relative.stem.rpartition("_")
                    group_relative = Path(f"{base}{relative.suffix}") if separator and index.isdigit() else relative
                elif len(relative.parts) == 2 and relative.parts[0] == "overlay" and relative.stem.endswith("_overlay"):
                    group_relative = Path(relative.stem.removesuffix("_overlay") + ".jpg")
                else:
                    group_relative = relative
                group_key = (session_id, group_relative.as_posix())
                group = groups.setdefault(group_key, {
                    "root": root, "paths": set(), "primary": group_relative,
                })
                group["paths"].update((relative, group_relative))
                if len(group_relative.parts) == 1 and group_relative.suffix.lower() in (".jpg", ".jpeg"):
                    original = root / group_relative
                    for role, variant in capture_variant_paths(original, original):
                        if role == "overlay":
                            group["paths"].update(old.relative_to(root) for old in overlay_history(variant))
                        if variant.is_file() and not variant.is_symlink():
                            group["paths"].add(variant.relative_to(root))
                            if role == "overlay":
                                marker = variant.with_suffix(variant.suffix + ".overlay.json")
                                if marker.is_file() and not marker.is_symlink():
                                    group["paths"].add(marker.relative_to(root))
                    sequence_dir = root / "sequence"
                    if sequence_dir.is_dir():
                        for candidate in sequence_dir.glob(f"{group_relative.stem}_*.jpg"):
                            index = candidate.stem.rpartition("_")[2]
                            if index.isdigit() and candidate.is_file() and not candidate.is_symlink():
                                group["paths"].add(candidate.relative_to(root))

            moved = 0
            sessions = {item["id"]: item for item in self.list_sessions(include_hidden=True)} if notify_gallery else {}
            for (session_id, _), group in groups.items():
                root = group["root"]
                deleted_root = root / "deleted"
                if deleted_root.resolve() != deleted_root:
                    raise ValueError("Invalid deleted photo path")
                index = 0
                destinations = {relative: deleted_root / relative for relative in group["paths"]}
                while any(path.exists() or path.is_symlink() for path in destinations.values()):
                    index += 1
                    destinations = {
                        relative: deleted_root / relative.with_stem(
                            re.sub(r"(_old\d+)?$", lambda match: f"__{index}{match[0]}", relative.stem, count=1)
                            if relative.parent.name in {"overlay", "overlays"} else f"{relative.stem}__{index}"
                        )
                        for relative in group["paths"]
                    }
                group_moved = False
                deleted_primary = None
                for relative, destination in destinations.items():
                    source = root / relative
                    if not source.is_file() or source.is_symlink():
                        continue
                    if root not in source.resolve().parents:
                        raise ValueError("Invalid photo path")
                    if destination.resolve() != destination:
                        raise ValueError("Invalid deleted photo path")
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(source), str(destination))
                    if relative == group["primary"]:
                        deleted_primary = (source, destination)
                    group_moved = True
                if deleted_primary:
                    source, destination = deleted_primary
                    if notify_gallery and session_id in sessions:
                        queue_deleted_capture(self, UPLOAD_QUEUE, SESSIONS, sessions[session_id], source, destination)
                        self.upload_wakeup.set()
                    if (self.session or {}).get("id") == session_id and self.recent_photo_version == source.name:
                        self.recent_photo = None
                        self.recent_photo_version = ""
                        DISPLAY_FILE.unlink(missing_ok=True)
                if group_moved:
                    moved += 1
            if moved:
                self.photo_wall_revision += 1
        return moved

    def purge_local_admin_photos(self, photos, *, notify_gallery=True):
        purged = 0
        with self.state_lock:
            if self.busy:
                raise RuntimeError("Wait for the current capture to finish")
            sessions = {item["id"]: item for item in self.list_sessions(include_hidden=True)}
            captures = {}
            for entry in photos:
                session_id = str(entry.get("session_id", ""))
                relative_path = str(entry.get("relative_path", ""))
                root, primary, relative = self.local_admin_photo_path(session_id, relative_path, allow_deleted=True)
                if notify_gallery and relative.parts[0] != "deleted":
                    raise ValueError("Move the capture to Deleted first.")
                if any(part.lower() in {"overlay", "overlays", "sequence"} for part in relative.parts[:-1]):
                    raise ValueError("Select the finished capture to delete the entire capture.")
                captures[primary] = (sessions[session_id], root, relative)
            for primary, (session, root, relative) in captures.items():
                self.journal_capture_purge(session, root, primary, relative, notify_gallery)
                purged += 1
            if purged:
                self.photo_wall_revision += 1
                self.gallery_wakeup.set()
        return purged

    def journal_capture_purge(self, session, root, primary, relative, notify_gallery):
        session_id = session["id"]
        deleted = relative.parts[0] == "deleted"
        original = root.joinpath(*(relative.parts[1:] if deleted else relative.parts))
        receipt = capture_receipt(SESSIONS, session_id, original.name)
        pending = UPLOAD_QUEUE / f"{session_id}-{original.name}.json"
        metadata = {}
        candidates = [receipt, pending]
        if deleted and re.search(r"__\d+$", primary.stem):
            name = re.sub(r"__\d+$", "", primary.stem) + primary.suffix
            candidates.insert(0, capture_receipt(SESSIONS, session_id, name))
        for candidate in candidates:
            if candidate.is_file():
                current = json.loads(candidate.read_text())
                if candidate != receipt and candidate != pending and current.get("deleted_file") != str(primary):
                    continue
                metadata = current
                original = Path(metadata["file"]).resolve()
                if root not in original.parents:
                    raise ValueError("Invalid original capture path")
                receipt = capture_receipt(SESSIONS, session_id, original.name)
                pending = UPLOAD_QUEUE / f"{session_id}-{original.name}.json"
                break
        assets = list(capture_assets(original, primary))
        remaining_variants = deleted and primary.name == original.name and not original.exists()
        if remaining_variants:
            assets.extend(capture_assets(original, original))
        digests = [capture_sha256(primary)]
        if overlay := next((path for role, path in assets if role == "overlay"), None):
            digests.append(capture_sha256(overlay))
        paths = {primary, receipt, pending, pending.with_name(f"deleted-{pending.name}")}
        variants = list(capture_variant_paths(original, primary))
        if remaining_variants:
            variants.extend(capture_variant_paths(original, original))
        for role, path in variants:
            paths.add(path)
            if role == "overlay":
                paths.add(path.with_suffix(path.suffix + ".overlay.json"))
                paths.update(overlay_history(path))
        data_root = DATA.resolve()
        paths = {data_root / path.relative_to(DATA) if DATA in path.parents else path for path in paths}
        paths = {path for path in paths if path.is_file() or path.is_symlink()}
        if any(path.resolve() != path or data_root not in path.parents for path in paths):
            raise ValueError("Invalid capture bundle")
        job = CAPTURE_PURGES / f"{uuid.uuid4()}.json"
        record = {
            "session_id": session_id, "session_name": session["name"],
            "event_id": session.get("gallery_event_id"), "filename": original.name, "digests": digests,
            "upload_key": metadata.get("idempotency_key") or uuid.uuid4().hex,
            "legacy_lookup": not metadata.get("idempotency_key") or bool(metadata.get("legacy_lookup")),
            "paths": sorted(map(str, paths)), "notify_gallery": notify_gallery,
        }
        write_job(self, job, record)
        self.finish_capture_purge(record)
        if notify_gallery:
            write_job(self, job, record)
        else:
            job.unlink(missing_ok=True)

    def finish_capture_purge(self, record):
        for filename in record["paths"]:
            Path(filename).unlink(missing_ok=True)
        record["paths"] = []
        if not self.recent_photo_version or (
            (self.session or {}).get("id") == record["session_id"] and self.recent_photo_version == record["filename"]
        ):
            DISPLAY_FILE.unlink(missing_ok=True)
            NEXT_DISPLAY_FILE.unlink(missing_ok=True)
            self.recent_photo = None
            self.recent_photo_version = ""

    def _init_gpio(self):
        if self.demo or not self.config.get("gpio_flash_enabled", True):
            return
        try:
            from gpiozero import DigitalOutputDevice
            self.flash = DigitalOutputDevice(
                int(self.config.get("gpio_flash_pin", 17)),
                active_high=True,
                initial_value=False,
            )
            self.flash_available = True
        except Exception as exc:
            print(f"GPIO flash disabled: {exc}")

    def state(self):
        with self.state_lock:
            session = dict(self.session) if self.session else None
            event_folder = self.session_photo_dir(session) if session else None
            capture_count = len(list(event_folder.glob("*.jpg"))) if event_folder and event_folder.is_dir() else 0
            photo_visible = bool(
                self.recent_photo
                and self.recent_photo_time
                and self.phase == "result"
            )
            photo_wall_columns = max(1, min(12, int(self.config.get("idle_photo_wall_columns", 3))))
            photo_wall_version = f"{session['id'] if session else 'none'}:{self.photo_wall_revision}:{photo_wall_columns}"
            selfie_configured = bool(self.bluetooth_remote.address)
            selfie_connected = self.selfie_connected
            sessions = self.list_sessions(include_hidden=True)
            gallery_logo = self.gallery_asset_path(session, "logo")
            active_footer_logo = self.active_footer_logo
            if active_footer_logo:
                try:
                    self.footer_logo_path(active_footer_logo)
                except ValueError:
                    active_footer_logo = None
            gallery_target = self.gallery_target()
            gallery_closed, gallery_held = self.recovery.warning(gallery_target, (session or {}).get("id"))
            capture_target, capture_source, _, capture_blocked = self.gallery_capture_check
            return {
                "session": session,
                "last_session": dict(self.last_session) if self.last_session else None,
                "sessions": [item for item in sessions if not item["hidden"]],
                "gallery_events": self.gallery_join_choices(sessions),
                "gallery_session_closed": gallery_closed,
                "gallery_held_uploads": gallery_held,
                "gallery_capture_blocked": bool(session and capture_target == gallery_target
                                                and capture_source == session["id"] and capture_blocked),
                "gallery_events_loading": (
                    all(gallery_target) and self.gallery_catalog[0] != gallery_target
                    and time.monotonic() < self.gallery_catalog_deadline
                ),
                "locked_session": dict(self.locked_session) if self.locked_session else None,
                "busy": self.busy,
                "status": self.status,
                "countdown": self.countdown,
                "recent_photo": photo_visible,
                "recent_photo_version": self.recent_photo_version if photo_visible else "",
                "queued_uploads": len(list(UPLOAD_QUEUE.glob("*.json"))),
                "gallery_upload_configured": bool(gallery_target[0]),
                "gallery_environment": self.gallery_environment,
                "capture_count": capture_count,
                "flash_available": self.flash_available,
                "selfie_button_connected": selfie_connected,
                "selfie_button_configured": selfie_configured,
                "selfie_button_status": (
                    ("connected" if selfie_connected else "disconnected")
                    if self.selfie_seen and session else None
                ),
                "camera_available": self.camera_available,
                "camera_error": self.camera_error,
                "demo": self.demo,
                "phase": self.phase,
                "prepare_elapsed": time.monotonic() - self.prepare_started if self.prepare_started is not None else None,
                "prepare_estimate": self.timing_estimate(self.timing_key(self.photo_total), statistics.mean),
                "minimum_single_countdown_seconds": math.ceil(self.capture_lead(self.config)),
                "minimum_sequence_countdown_seconds": math.ceil(self.capture_lead(self.config)),
                "photo_number": self.photo_number,
                "photo_total": self.photo_total,
                "photo_wall_version": photo_wall_version,
                "capture_layout": self.config["capture_layout"],
                "capture_aspect_ratio": self.config["capture_aspect_ratio"],
                "language": self.config["language"],
                "event_font": self.config["event_font"],
                "photo_wall_columns": photo_wall_columns,
                "active_footer_logo": active_footer_logo,
                "gallery_logo": gallery_logo.stem if gallery_logo else None,
                "gallery_overlay": bool(self.gallery_asset_path(session, "overlay")),
                "host_info": self.host_info(),
                "result_duration_seconds": self.result_duration if photo_visible else 0,
                "result_remaining_seconds": max(0, self.recent_photo_time + self.result_duration - time.monotonic()) if photo_visible else 0,
            }

    def photo_wall(self, rows=3):
        event = self.session
        if not event:
            return []
        folder = self.session_photo_dir(event)
        if not folder.is_dir():
            return []
        files = sorted(
            (path for path in folder.glob("*.jpg") if not path.stem.endswith("-sequence-frame")),
            key=lambda path: path.name,
            reverse=True,
        )
        columns = max(1, min(12, int(self.config.get("idle_photo_wall_columns", 3))))
        files = files[:columns * max(1, min(12, int(rows)))]
        result = []
        for path in files:
            display = self.photo_display_path(path)
            relative = display.relative_to(folder).as_posix()
            try:
                version = display.stat().st_mtime_ns
            except FileNotFoundError:
                continue
            url = f"/api/photos/{folder.name}/{relative}?v={version}"
            result.append({"name": path.name, "url": url})
        return result

    @staticmethod
    def safe_event_name(name):
        safe = "".join(c if c.isalnum() or c in " -_" else "_" for c in name).strip(" .")
        return safe[:80] or "Event"

    def update_config(self, values, *, gallery_revision=None, current_pin=None):
        accent = values.get("accent_color", DEFAULT_ACCENT)
        if not isinstance(accent, str) or accent not in ACCENT_COLORS:
            raise ValueError("Choose an available accent color")
        admin_pin = None
        if "admin_pin" in values:
            admin_pin = str(values["admin_pin"]).strip()
            if len(admin_pin) != 4 or not admin_pin.isascii() or not admin_pin.isdigit():
                raise ValueError("Admin PIN must contain exactly four digits")
        boolean_settings = {
            "save_on_camera": "Save captures on camera",
            "gpio_flash_enabled": "GPIO flash",
        }
        for key, label in boolean_settings.items():
            if key in values and not isinstance(values[key], bool):
                raise ValueError(f"{label} must be true or false")
        if "selfie_long_press_seconds" in values:
            seconds = values["selfie_long_press_seconds"]
            if type(seconds) not in (int, float) or not 0.3 <= seconds <= 5:
                raise ValueError("Long press time must be between 0.3 and 5 seconds.")
        allowed = {"countdown_seconds": (0, 30, int), "sequence_countdown_seconds": (0, 30, int), "capture_lead_seconds": (0, 5, float), "sequence_interval_seconds": (0, 10, float), "idle_photo_wall_columns": (1, 12, int), "result_timeout_seconds": (1, 300, int), "gpio_flash_pin": (0, 27, int), "flash_seconds": (0, 5, float)}
        with self.state_lock:
            if self.busy:
                raise RuntimeError("Wait for the current capture to finish before changing settings")
            if gallery_revision is not None and gallery_revision != GalleryAdmin.revision(self.config):
                raise ValueError("Settings changed on the booth. Review the current values before trying again.")
            if current_pin is not None and not hmac.compare_digest(
                str(current_pin).encode(), str(self.config.get("admin_pin", "1234")).encode(),
            ):
                raise ValueError("The current admin PIN is incorrect.")
            config = self.config.copy()
            if "selfie_long_press_seconds" in values:
                config["selfie_long_press_seconds"] = float(seconds)
            if "capture_aspect_ratio" in values:
                ratio = values["capture_aspect_ratio"]
                if ratio not in CAPTURE_ASPECT_RATIOS:
                    raise ValueError("Choose an available capture aspect ratio")
                config["capture_aspect_ratio"] = ratio
            if "language" in values:
                language = values["language"]
                if not isinstance(language, str) or language not in LANGUAGES:
                    raise ValueError("Choose an available interface language")
                config["language"] = language
            for key, choices in (("capture_layout", CAPTURE_LAYOUTS), ("event_font", EVENT_FONTS)):
                if key in values:
                    if not isinstance(values[key], str) or values[key] not in choices:
                        raise ValueError("Choose an available layout and font")
                    config[key] = values[key]
            for key, (low, high, cast) in allowed.items():
                if key in values:
                    config[key] = max(low, min(high, cast(values[key])))
            for key in ("camera_command", "upload_url", "upload_token", "key_single", "key_sequence"):
                if key in values:
                    config[key] = str(values[key]).strip()
            if "upload_token" in values and config["upload_token"] and config["upload_token"] == config.get("gallery_dev_token"):
                raise ValueError("Use a separate booth credential for Gallery dev.")
            if admin_pin is not None:
                config["admin_pin"] = admin_pin
            if "accent_color" in values:
                config["accent_color"] = accent
            for key in boolean_settings.keys() & values.keys():
                config[key] = values[key]
            minimum = math.ceil(self.capture_lead(config))
            for key, label in (
                ("countdown_seconds", "Single-photo"),
                ("sequence_countdown_seconds", "Sequence"),
            ):
                if key in values and config[key] < minimum:
                    raise ValueError(f"{label} countdown must be at least {minimum} seconds for the camera lead.")
            previous_flash = (self.config.get("gpio_flash_enabled", True),
                              self.config.get("gpio_flash_pin", 17))
            previous_gallery_target = self.gallery_target()
            self.save_config(config)
            if self.gallery_target() != previous_gallery_target:
                self.gallery_catalog = (None, [])
                self.gallery_catalog_deadline = time.monotonic() + GALLERY_CATALOG_WAIT_SECONDS
            if {"upload_url", "upload_token"} & values.keys():
                self.gallery_wakeup.set()
                self.upload_wakeup.set()
            if (config.get("gpio_flash_enabled", True), config.get("gpio_flash_pin", 17)) != previous_flash:
                if self.flash:
                    self.flash.close()
                self.flash = None
                self.flash_available = False
                self._init_gpio()
            self.gallery_status_wakeup.set()
            return {key: config.get(key) for key in values if key != "upload_token"}

    def configure_gallery_environment(self, environment, dev_token):
        if environment not in ("production", "dev") or not isinstance(dev_token, str):
            raise ValueError("Choose a Gallery environment.")
        dev_token = dev_token.strip()
        if dev_token and not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", dev_token):
            raise ValueError("Enter a valid Gallery dev booth credential.")
        with self.state_lock:
            if self.stop_event.is_set() or self.busy:
                raise RuntimeError("Wait for the current capture or restart to finish.")
            config = self.config.copy()
            if dev_token:
                config["gallery_dev_token"] = dev_token
            credential = config.get("gallery_dev_token", "")
            if credential and credential == config.get("upload_token", "").strip():
                raise ValueError("Use a separate booth credential for Gallery dev.")
            if environment == "dev" and not credential:
                raise ValueError("Enter a Gallery dev booth credential first.")
            if environment == "dev":
                gallery_data_root(environment).mkdir(parents=True, exist_ok=True)
            changed = environment != self.gallery_environment or (
                environment == "dev" and credential != self.config.get("gallery_dev_token", "")
            )
            config["gallery_environment"] = environment
            self.save_config(config)
            if changed:
                self.gallery_restart_requested = True
                self.stop_event.set()
            return changed

    def save_config(self, config):
        # Call with state_lock held so capture timing history and admin edits stay in sync.
        try:
            with tempfile.TemporaryDirectory(dir=CONFIG_PATH.parent) as temp_dir:
                pending_config = Path(temp_dir) / CONFIG_PATH.name
                pending_config.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n")
                pending_config.chmod(0o600)
                pending_config.replace(CONFIG_PATH)
        except OSError as exc:
            raise RuntimeError("Could not save settings to config.json") from exc
        self.config = config

    @staticmethod
    def read_session_timings(session):
        if not session:
            return {}
        try:
            path = SESSIONS / session["id"] / CAPTURE_TIMINGS_FILENAME
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        return {
            key: [sample for sample in samples[-TIMING_SAMPLE_LIMIT:]
                  if type(sample) in (float, int) and math.isfinite(sample) and sample >= 0]
            for key, samples in data.items() if isinstance(samples, list)
        }

    def timing_estimate(self, key, summarize, default=None):
        samples = self.session_timings.get(key) if self.session else None
        return summarize(samples) if samples else default

    def record_capture_timings(self, samples):
        for key, value in samples.items():
            history = self.session_timings.get(key, [])
            self.session_timings[key] = [*history, round(value, 3)][-TIMING_SAMPLE_LIMIT:]
        path = SESSIONS / self.session["id"] / CAPTURE_TIMINGS_FILENAME
        with tempfile.TemporaryDirectory(dir=path.parent) as temp_dir:
            pending = Path(temp_dir) / path.name
            pending.write_text(json.dumps(self.session_timings, indent=2) + "\n")
            pending.replace(path)

    @staticmethod
    def capture_lead(config):
        return max(0.0, min(5.0, float(config.get("capture_lead_seconds", 1.2))))

    def timing_key(self, count):
        mode = "single"
        if count == 4:
            mode = "batch_collage" if self.batch_sequence else "collage"
        return f"{'demo_' if self.demo else ''}{mode}_prepare_seconds"

    def set_status(self, value):
        with self.state_lock:
            self.status = value

    def set_countdown(self, value):
        with self.state_lock:
            self.countdown = value

    def activate_session(self, selected):
        if not self.session or selected["id"] != self.session["id"]:
            self.selfie_seen = self.selfie_connected
            self.session_timings = self.read_session_timings(selected)
        self.session = selected
        self.gallery_wakeup.set()
        self.gallery_status_wakeup.set()

    def start_local_session(self, session_id, name, created_at, event_id=None):
        selected = {
            "id": session_id, "name": name, "created_at": created_at,
            "hidden": False, "gallery_sync": True,
            "origin": "gallery" if event_id else "local",
        }
        if event_id:
            selected["gallery_event_id"] = event_id
        selected["photo_dir"] = f"{self.safe_event_name(name)}--{session_id}"
        folder = SESSIONS / session_id
        if folder.is_symlink():
            raise ValueError("Invalid session folder")
        self.session_photo_dir(selected).mkdir(parents=True, exist_ok=True)
        folder.mkdir(parents=True, exist_ok=True)
        metadata = json.dumps(selected, ensure_ascii=False, indent=2)
        (folder / "session.json").write_text(metadata)
        LAST_SESSION.write_text(metadata)
        self.activate_session(selected)
        self.last_session = dict(selected)
        self.status = f"Session ready · {name}"
        self.gallery_wakeup.set()
        return dict(selected)

    def create_session(self, name):
        name = name.strip()
        if not name or len(name) > 200 or "\x00" in name:
            raise ValueError("Enter a session name of up to 200 characters")
        with self.state_lock:
            if self.busy:
                raise RuntimeError("Wait for the current capture to finish")
            now = datetime.now()
            session_id = f"{now.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
            return self.start_local_session(session_id, name, now.isoformat())

    def gallery_target(self):
        config = self.config
        if self.gallery_environment == "dev":
            return (GALLERY_DEV_UPLOAD_URL, self.active_dev_token) if self.active_dev_token else ("", "")
        return (config.get("upload_url", "").strip(), config.get("upload_token", "").strip())

    def gallery_join_choices(self, sessions):
        target, events = self.gallery_catalog
        if target != self.gallery_target():
            return []
        local_ids = {item["id"] for item in sessions}
        linked_ids = {item["gallery_event_id"] for item in sessions}
        return [event for event in events if not event.get("uploads_closed")
                and event["session_id"] not in local_ids and event["id"] not in linked_ids]

    def join_gallery_event(self, event_id):
        with self.state_lock:
            if self.busy:
                raise RuntimeError("Wait for the current capture to finish")
            target, events = self.gallery_catalog
            event = next((item for item in events if item["id"] == event_id), None)
            if not event or event.get("uploads_closed") or target != self.gallery_target():
                raise ValueError("Gallery event is unavailable")
        try:
            self.sync_gallery_assets(*target, event)
        except (OSError, ValueError) as exc:
            raise RuntimeError("Could not download event branding. Check the Gallery connection and try again.") from exc

        with self.state_lock:
            if self.busy:
                raise RuntimeError("Wait for the current capture to finish")
            if target != self.gallery_target():
                raise RuntimeError("The Gallery connection changed. Choose the event again.")
            session_id = event["session_id"] or f"gallery-{event['id']}"
            existing = next((item for item in self.list_sessions(include_hidden=True)
                             if item["id"] == session_id or item["gallery_event_id"] == event_id), None)
            if not existing:
                return self.start_local_session(session_id, event["name"], event["created_at"], event_id)
            session_id = existing["id"]
        return self.select_session(session_id)

    def select_session(self, session_id, allow_hidden=False):
        with self.state_lock:
            if self.busy:
                raise RuntimeError("Wait for the current capture to finish")
            folder = SESSIONS / session_id
            if folder.name != session_id or folder.is_symlink() or not folder.is_dir():
                raise ValueError("Session not found")
            item = next((item for item in self.list_sessions(include_hidden=allow_hidden) if item["id"] == session_id), None)
            if not item:
                raise ValueError("Session not found")
            if item["hidden"] and not allow_hidden:
                raise ValueError("This session is hidden from kiosk selection")
            self.activate_session(self.session_from_item(item))
            self.last_session = dict(self.session)
            self.status = f"Session resumed · {self.session['name']}"
            LAST_SESSION.write_text(json.dumps(self.session, ensure_ascii=False, indent=2))
            (folder / "session.json").write_text(json.dumps(self.session, ensure_ascii=False, indent=2))
            return dict(self.session)

    def lock_session(self, session_id=None):
        with self.state_lock:
            if self.busy:
                raise RuntimeError("Wait for the current capture to finish")
            if session_id:
                folder = SESSIONS / session_id
                if folder.name != session_id or folder.is_symlink() or not folder.is_dir():
                    raise ValueError("Session not found")
                item = next((item for item in self.list_sessions(include_hidden=True) if item["id"] == session_id), None)
                if not item:
                    raise ValueError("Session not found")
                self.locked_session = self.session_from_item(item)
                self.activate_session(dict(self.locked_session))
                self.last_session = dict(self.session)
                LAST_SESSION.write_text(json.dumps(self.session, ensure_ascii=False, indent=2))
                LOCKED_SESSION.write_text(json.dumps(self.locked_session, ensure_ascii=False, indent=2))
                (folder / "session.json").write_text(json.dumps(self.locked_session, ensure_ascii=False, indent=2))
            else:
                self.locked_session = None
                self.session = None
                self.selfie_seen = False
                self.last_session = None
                self.status = "Choose or create a session"
                self.phase = "idle"
                LOCKED_SESSION.unlink(missing_ok=True)
                LAST_SESSION.unlink(missing_ok=True)
                self.gallery_status_wakeup.set()
            return dict(self.locked_session) if self.locked_session else None

    def stop_session(self):
        with self.state_lock:
            if self.busy:
                raise RuntimeError("Wait for the current capture to finish")
            self.session = None
            self.selfie_seen = False
            self.last_session = None
            self.locked_session = None
            self.status = "Choose or create a session"
            self.phase = "idle"
            self.recent_photo = None
            self.recent_photo_version = ""
            self.recent_photo_time = None
            LOCKED_SESSION.unlink(missing_ok=True)
            LAST_SESSION.unlink(missing_ok=True)
            self.gallery_status_wakeup.set()
            return {"stopped": True}

    def resume_session(self):
        with self.state_lock:
            if self.busy:
                raise RuntimeError("Wait for the current capture to finish")
            if not self.last_session:
                raise ValueError("There is no previous session to resume")
            self.activate_session(dict(self.last_session))
            self.status = f"Session resumed · {self.session['name']}"
            return dict(self.session)

    def start_configured_capture(self, count):
        if count not in (1, 4):
            raise ValueError("Capture count must be one or four")
        delay = max(0, min(30, int(self.config.get("countdown_seconds", 3))))
        sequence_delay = max(0, min(30, int(self.config.get("sequence_countdown_seconds", 2))))
        interval = max(0, min(10, float(self.config.get("sequence_interval_seconds", 0))))
        self.start_capture(count, delay, interval, sequence_delay)

    def record_gallery_capture_check(self, target, source_id, started, blocked):
        previous_target, previous_source, previous_started, _ = self.gallery_capture_check
        if (previous_target, previous_source) != (target, source_id) or started >= previous_started:
            self.gallery_capture_check = (target, source_id, started, blocked)
            if not blocked and self.session and not self.busy and self.status == GALLERY_CAPTURE_CLOSED:
                self.status = f"Session ready · {self.session['name']}"

    def gallery_capture_closed(self, selected, target):
        endpoint, token = target
        api = self.gallery_api(endpoint) if endpoint else None
        if not api or not token:
            return False
        source_id = selected["id"]
        path = f"{api}/sessions/{urllib.parse.quote(source_id, safe='')}/capture-status"
        if selected.get("gallery_event_id"):
            path += "?" + urllib.parse.urlencode({"event_id": selected["gallery_event_id"]})
        started = time.monotonic()
        try:
            response = self.gallery_request(path, token, timeout=GALLERY_CAPTURE_CHECK_TIMEOUT)
            blocked = response.get("uploads_closed") is True
        except (OSError, ValueError, AttributeError):
            blocked = False
        with self.state_lock:
            if target == self.gallery_target() and (self.session or {}).get("id") == source_id:
                self.record_gallery_capture_check(target, source_id, started, blocked)
        return blocked

    def start_capture(self, count, delay, interval, sequence_delay=None):
        with self.state_lock:
            if self.stop_event.is_set():
                raise RuntimeError("The photobooth is restarting.")
            if self.busy:
                raise RuntimeError("A capture is already running")
            if not self.session:
                raise RuntimeError("Choose or create a session first")
            selected = dict(self.session)
            target = self.gallery_target()
        blocked = self.gallery_capture_closed(selected, target)
        with self.state_lock:
            if self.stop_event.is_set():
                raise RuntimeError("The photobooth is restarting.")
            if self.busy:
                raise RuntimeError("A capture is already running")
            if (self.session or {}).get("id") != selected["id"] or self.gallery_target() != target:
                raise RuntimeError("The session changed. Try again.")
            if blocked:
                self.status = GALLERY_CAPTURE_CLOSED
                raise GalleryCaptureClosed()
            update_lock = None
            if UPDATE_LOCK:
                update_lock = open(UPDATE_LOCK, "a")
                try:
                    fcntl.flock(update_lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except OSError as exc:
                    update_lock.close()
                    raise RuntimeError("The photobooth is updating. Try again shortly.") from exc
            self.busy = True
            self.gallery_status_wakeup.set()
            self.capture_generation += 1
            generation = self.capture_generation
            self.recent_photo = None
            self.recent_photo_version = ""
            self.recent_photo_time = None
            self.batch_sequence = False
            self.status = "Preparing capture"
            self.phase = "countdown"
            self.photo_number = 1
            self.photo_total = count
            sequence_delay = delay if sequence_delay is None else sequence_delay
            if count == 4:
                sequence_delay = max(sequence_delay, math.ceil(self.capture_lead(self.config)))
            else:
                delay = max(delay, math.ceil(self.capture_lead(self.config)))
            first_delay = delay if count == 1 else max(3, sequence_delay)
            self.countdown = str(first_delay) if first_delay else ""
        def capture():
            try:
                self.capture_flow(count, delay, interval, sequence_delay, generation)
            finally:
                if update_lock:
                    update_lock.close()

        thread = threading.Thread(target=capture, daemon=True, name="photo-capture")
        try:
            thread.start()
        except RuntimeError:
            if update_lock:
                update_lock.close()
            with self.state_lock:
                self.busy = False
            raise

    def capture_flow(self, count, delay, interval, sequence_delay, generation):
        result_ready = False
        try:
            files = []
            camera_frames = []
            captured_times = []
            previous_capture_target = None
            capture_lead = self.capture_lead(self.config)
            batch = False
            setup_error = None
            previous_capture = None

            def prepare_camera():
                nonlocal batch, previous_capture_target, setup_error
                try:
                    if not self.demo:
                        previous_capture_target = self.prepare_sequence_card()
                        batch = previous_capture_target is not None
                    with self.state_lock:
                        self.batch_sequence = batch
                except Exception as exc:
                    setup_error = exc

            def collect_capture(pending):
                thread, result = pending
                thread.join()
                if "error" in result:
                    raise result["error"]
                photo = result["photo"]
                if batch:
                    if photo in camera_frames:
                        raise RuntimeError("Camera reported a duplicate frame. Check the memory card.")
                    camera_frames.append(photo)
                else:
                    if not self.demo or self.config["capture_aspect_ratio"] != DEFAULT_CAPTURE_ASPECT_RATIO:
                        self.normalize_photo(photo)
                    files.append(photo)
                captured_times.append(result["captured_at"])

            setup_thread = None
            if count == 4:
                setup_thread = threading.Thread(target=prepare_camera, name="sequence-camera-setup")
                setup_thread.start()

            for index in range(count):
                photo_delay = (delay if count == 1 else max(3, sequence_delay)) if index == 0 else 0
                with self.state_lock:
                    self.photo_number = index + 1
                    self.photo_total = count
                    self.phase = "countdown" if photo_delay else "capturing"
                    self.status = f"Capturing photo {index + 1} of {count}"
                    self.countdown = str(photo_delay) if photo_delay else ""
                    self.prepare_started = None
                capture_result = {}
                capture_thread = None

                def start_camera_capture():
                    nonlocal capture_thread
                    if capture_thread is not None:
                        return

                    def capture_in_background(result=capture_result):
                        try:
                            if self.gallery_capture_closed(self.session, self.gallery_target()):
                                raise GalleryCaptureClosed()
                            if self.flash:
                                self.flash.on()
                                time.sleep(float(self.config.get("flash_seconds", 0.18)))
                            result["captured_at"] = datetime.now(timezone.utc).isoformat()
                            if batch:
                                result["photo"] = self.capture_to_card()
                            else:
                                result["photo"] = self.capture_one(sequence_frame=(count == 4))
                        except Exception as exc:
                            result["error"] = exc
                        finally:
                            if self.flash:
                                self.flash.off()

                    capture_thread = threading.Thread(
                        target=capture_in_background,
                        daemon=True,
                        name="camera-trigger",
                    )
                    capture_thread.start()

                countdown_start = time.monotonic()
                zero_at = countdown_start + photo_delay
                for remaining in range(photo_delay, 0, -1):
                    self.set_countdown(str(remaining))
                    tick_at = countdown_start + photo_delay - remaining + 1
                    show_zero_at = time.monotonic() + 1 if remaining == 1 else None
                    if show_zero_at is not None:
                        tick_at = max(tick_at, show_zero_at + 0.4)
                    showing_zero = False
                    while time.monotonic() < tick_at:
                        now = time.monotonic()
                        setup_ready = setup_thread is None or not setup_thread.is_alive()
                        previous_ready = previous_capture is None or not previous_capture[0].is_alive()
                        if capture_thread is None and setup_ready and previous_ready and now >= zero_at - capture_lead:
                            if setup_error:
                                raise setup_error
                            if previous_capture:
                                collect_capture(previous_capture)
                                previous_capture = None
                            start_camera_capture()
                            # If the camera was busy at the scheduled trigger, preserve
                            # the configured lead before advancing to the next pose.
                            extension = max(0, now + capture_lead - zero_at)
                            countdown_start += extension
                            zero_at += extension
                            tick_at = (max(zero_at, show_zero_at + 0.4)
                                       if show_zero_at is not None else tick_at + extension)
                        if show_zero_at is not None and not showing_zero and now >= show_zero_at:
                            self.set_countdown("0")
                            showing_zero = True
                        time.sleep(min(0.025, max(0.001, tick_at - now)))

                if setup_thread is not None:
                    setup_thread.join()
                    if setup_error:
                        raise setup_error
                if previous_capture:
                    collect_capture(previous_capture)
                    previous_capture = None
                if capture_thread is None:
                    start_camera_capture()
                    if batch and photo_delay and capture_lead:
                        time.sleep(capture_lead)

                defer_collection = batch and index + 1 < count
                with self.state_lock:
                    self.countdown = ""
                    self.phase = "capturing"
                    if not defer_collection:
                        self.prepare_started = time.monotonic()
                if defer_collection:
                    previous_capture = (capture_thread, capture_result)
                else:
                    collect_capture((capture_thread, capture_result))
                if index + 1 < count and interval:
                    time.sleep(interval)
            if batch:
                self.set_status("Downloading four photos")
                files = self.download_sequence(camera_frames)
            if count == 4:
                self.set_status("Preparing collage")
            result = self.make_result(files)
            event_folder = self.session_photo_dir(self.session)
            event_folder.mkdir(parents=True, exist_ok=True)
            if result.parent != event_folder:
                stored = event_folder / f"{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}-strip.jpg"
                shutil.copy2(result, stored)
                result = stored
            if count > 1:
                sequence_folder = event_folder / "sequence"
                sequence_folder.mkdir(parents=True, exist_ok=True)
                for index, photo in enumerate(files, start=1):
                    destination = sequence_folder / f"{result.stem}_{index}{photo.suffix.lower()}"
                    photo.replace(destination)
            session = self.session
            display_result = self.make_overlaid_photo(result, session)
            self.make_display_image(display_result)
            self.queue_gallery_capture(result, session, captured_times[0])
            with self.state_lock:
                self.photo_wall_revision += 1
                self.gallery_admin.record_capture()
                self.recent_photo = DISPLAY_FILE
                self.recent_photo_session_id = session["id"]
                self.recent_photo_version = result.name
                self.result_duration = max(1, int(self.config.get("result_timeout_seconds", 8)))
                self.recent_photo_time = time.monotonic()
                result_deadline = self.recent_photo_time + self.result_duration
                self.status = f"Saved · {result.name}"
                self.phase = "result"
                self.photo_number = 0
                self.photo_total = 0
                result_ready = True
                samples = {self.timing_key(count): self.recent_photo_time - self.prepare_started}
                try:
                    self.record_capture_timings(samples)
                except OSError as exc:
                    print(f"Capture saved, but its timing could not be persisted: {exc}", flush=True)
        except GalleryCaptureClosed:
            self.set_status(GALLERY_CAPTURE_CLOSED)
            try:
                if batch and camera_frames:
                    files = self.download_sequence(camera_frames)
            except (OSError, RuntimeError, ValueError) as exc:
                print(f"Could not download frames from the interrupted sequence: {exc}", flush=True)
            for photo, captured_at in zip(files, captured_times):
                try:
                    stored = photo.replace(self.session_photo_dir(self.session) / photo.name)
                    self.make_overlaid_photo(stored, self.session)
                    self.queue_gallery_capture(stored, self.session, captured_at)
                    with self.state_lock:
                        self.photo_wall_revision += 1
                        self.gallery_admin.record_capture()
                except (OSError, RuntimeError, ValueError) as exc:
                    print(f"Could not finish saving a frame from the interrupted sequence: {exc}", flush=True)
        except Exception as exc:
            with self.state_lock:
                self.camera_available = False
                self.camera_error = str(exc)
            self.set_status(f"Capture failed · {exc}")
        finally:
            if previous_capture_target == "Internal RAM":
                try:
                    with self.camera_connection() as camera:
                        self.sequence_command(camera, "set-config-index capturetarget=0", timeout=5)
                except (OSError, RuntimeError) as exc:
                    print(f"Could not restore the camera capture target: {exc}", flush=True)
            if self.flash:
                self.flash.off()
            self.set_countdown("")
            with self.state_lock:
                self.prepare_started = None
                self.busy = False
                self.gallery_status_wakeup.set()
            if result_ready:
                time.sleep(max(0, result_deadline - time.monotonic()))
            with self.state_lock:
                if generation == self.capture_generation and not self.busy:
                    self.phase = "idle"
                    self.photo_number = 0
                    self.photo_total = 0

    def queue_gallery_capture(self, photo, session, captured_at):
        # The worker may start as soon as the queue entry is visible.
        assets = [path for _, path in capture_assets(photo, photo)]
        for path in [photo, *assets]:
            sync_path(path)
        for directory in dict.fromkeys(path.parent for path in assets):
            sync_path(directory)
        sync_path(photo.parent)

        metadata = {
            "file": str(photo), "session_id": session["id"], "session_name": session["name"],
            "idempotency_key": uuid.uuid4().hex, "event_id": session.get("gallery_event_id"), "captured_at": captured_at,
        }
        receipt = capture_receipt(SESSIONS, session["id"], photo.name)
        write_job(self, receipt, metadata)
        for directory in (receipt.parent.parent, SESSIONS, DATA):
            sync_path(directory)
        write_job(self, UPLOAD_QUEUE / f"{session['id']}-{photo.name}.json", metadata)
        self.upload_wakeup.set()

    def prepare_sequence_card(self):
        try:
            with self.camera_connection() as camera:
                settings = self.sequence_command(camera, "get-config capturetarget")
                storage = self.sequence_command(camera, "storage-info")
                target = re.search(r"^Current: (Internal RAM|Memory card)$", settings, re.MULTILINE)
                if (not target or "Choice: 1 Memory card" not in settings
                        or "Readonly: 0" not in settings
                        or not any("access=0 Read-Write" in section
                                   and re.search(r"^free=[1-9]\d* KB", section, re.MULTILINE)
                                   for section in storage.split("[Storage ")[1:])):
                    return None
                if target[1] == "Internal RAM":
                    self.sequence_command(camera, "set-config-index capturetarget=1")
                return target[1]
        except (OSError, RuntimeError):
            return None

    def close_camera(self):
        camera = self.camera_process
        self.camera_process = None
        if camera is not None:
            try:
                camera.communicate(b"exit\n", timeout=1)
            except subprocess.TimeoutExpired:
                camera.kill()
                camera.communicate()
            except (OSError, ValueError):
                if camera.poll() is None:
                    camera.kill()
                camera.wait()

    @contextmanager
    def open_camera(self):
        """Use the camera process while holding camera_lock."""
        command = self.config.get("camera_command", "gphoto2")
        keep = self.config.get("save_on_camera") is True
        options = (command, keep)
        try:
            if (self.camera_process is None or self.camera_process.poll() is not None
                    or self.camera_options != options):
                self.close_camera()
                if not shutil.which(command):
                    raise RuntimeError(f"Cannot find {command}; install gPhoto2")
                flags = ["--set-config-index", "capturetarget=1", "--keep"] if keep else ["--no-keep"]
                self.camera_process = subprocess.Popen(
                    ["stdbuf", "-oL", command, "--quiet", *flags, "--shell"],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    env={**os.environ, "LC_ALL": "C"},
                )
                self.camera_options = options
            yield self.camera_process
        except (OSError, RuntimeError):
            self.close_camera()
            raise

    @contextmanager
    def camera_connection(self):
        with self.camera_lock, self.open_camera() as camera:
            yield camera

    @staticmethod
    def sequence_command(camera, *commands, timeout=90):
        # A local-only command marks the response boundary and resets the shell's working directory.
        if any("\n" in command or "\r" in command for command in commands):
            raise RuntimeError("The camera command contains an invalid path.")
        camera.stdin.write("\n".join((*commands, "lcd /", "")).encode())
        camera.stdin.flush()
        output = bytearray()
        deadline = time.monotonic() + timeout
        while b"Local directory now '/'.\n" not in output:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([camera.stdout], [], [], remaining)[0]:
                raise RuntimeError("Timed out waiting for the camera.")
            chunk = os.read(camera.stdout.fileno(), 4096)
            if not chunk:
                raise RuntimeError("Camera connection closed.")
            output.extend(chunk)
        result = output.decode(errors="replace")
        error = (re.search(r"^\*\*\* Error.*", result, re.MULTILINE)
                 or re.search(r"^ERROR:.*", result, re.MULTILINE))
        if error:
            raise CameraCommandError(error[0])
        return result

    def trigger_single_jpeg(self, camera):
        """Trigger one frame when the camera reports a known JPEG-only setting."""
        try:
            settings = self.sequence_command(camera, "get-config imageformat", timeout=5)
        except CameraCommandError:
            return False
        current = re.search(r"^Current: (.+)$", settings, re.MULTILINE)
        if not current:
            return False
        words = re.findall(r"[a-z0-9]+", current[1].lower())
        jpeg_extensions = {"jpeg", "jpg"}
        jpeg_options = {"large", "medium", "small", "fine", "normal", "basic", "extra", "super",
                        "standard", "low", "high", "l", "m", "s", "1", "2", "3"}
        if (sum(word in jpeg_extensions for word in words) != 1
                or not set(words) <= jpeg_extensions | jpeg_options):
            return False
        try:
            # Discard pending events before requesting a fresh shutter release.
            self.sequence_command(camera, "wait-event 1ms", timeout=5)
        except CameraCommandError:
            return False
        try:
            self.sequence_command(camera, "trigger-capture")
        except CameraCommandError as exc:
            if "(-6:" not in str(exc):
                raise
            return False
        return True

    def capture_to_card(self):
        with self.camera_connection() as camera:
            if self.trigger_single_jpeg(camera):
                output = self.sequence_command(camera, "wait-event 1f")
                frames = [Path(folder) / name for name, folder in
                          re.findall(r"^FILEADDED (\S+) (/.+)$", output, re.MULTILINE)]
            else:
                output = self.sequence_command(camera, "capture-image")
                frames = [Path(line.strip()) for line in output.splitlines() if line.startswith("/")]
        frames = [frame for frame in frames if frame.suffix.lower() in {".jpg", ".jpeg"}]
        if (len(frames) != 1 or frames[0].suffix.lower() not in {".jpg", ".jpeg"}
                or ".." in frames[0].parts):
            raise RuntimeError("Camera did not identify one captured JPEG. Check the memory card.")
        return frames[0]

    def download_sequence(self, camera_frames):
        folder = self.session_photo_dir(self.session) / "sequence"
        folder.mkdir(parents=True, exist_ok=True)
        files = []
        with tempfile.TemporaryDirectory(dir=folder) as staging:
            with self.camera_connection() as camera:
                for index, frame in enumerate(camera_frames):
                    destination = Path(staging) / str(index)
                    destination.mkdir()
                    self.sequence_command(camera, f"lcd {destination}", f"get {frame}")
                    path = destination / frame.name
                    if not path.is_file():
                        raise RuntimeError(f"Camera did not download {frame.name}.")
                    files.append(path)
            for path in files:
                self.normalize_photo(path)
            prefix = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            saved = [path.replace(folder / f"{prefix}-{index}.jpg")
                     for index, path in enumerate(files)]
        if self.config.get("save_on_camera") is not True:
            for frame in camera_frames:
                try:
                    with self.camera_connection() as camera:
                        self.sequence_command(camera, f"delete {frame}")
                except (RuntimeError, OSError) as exc:
                    print(f"Sequence downloaded; could not remove {frame} from camera: {exc}", flush=True)
        return saved

    def capture_one(self, sequence_frame=False):
        session = self.session
        folder = self.session_photo_dir(session)
        if sequence_frame:
            folder = folder / "sequence"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}.jpg"
        if self.demo:
            self.make_demo_image(path, "DEMO CAPTURE")
            return path
        with tempfile.TemporaryDirectory(dir=folder) as staging:
            with self.camera_connection() as camera:
                command = ("wait-event-and-download 1f" if self.trigger_single_jpeg(camera)
                           else "capture-image-and-download")
                self.sequence_command(camera, f"lcd {staging}", command)
            photos = [photo for photo in Path(staging).iterdir()
                      if photo.is_file() and photo.suffix.lower() in {".jpg", ".jpeg"}]
            if len(photos) != 1:
                raise RuntimeError("Camera did not return one JPEG. Check the image format.")
            photos[0].replace(path)
        return path

    def capture_ratio_dimensions(self):
        width, height = self.config["capture_aspect_ratio"].split(":")
        return int(width), int(height)

    def normalize_photo(self, path):
        """Center crop a capture to the configured ratio and save it as JPEG."""
        with Image.open(path) as source:
            image = ImageOps.exif_transpose(source).convert("RGB")
        width, height = image.size
        ratio_width, ratio_height = self.capture_ratio_dimensions()
        scale = min(width // ratio_width, height // ratio_height)
        if scale:
            crop_width, crop_height = scale * ratio_width, scale * ratio_height
            left, top = (width - crop_width) // 2, (height - crop_height) // 2
            image = image.crop((left, top, left + crop_width, top + crop_height))
        else:
            image = ImageOps.fit(image, (ratio_width, ratio_height), method=Image.Resampling.LANCZOS)
        image.save(path, format="JPEG", quality=94, optimize=True)

    def make_result(self, frames):
        if len(frames) == 1:
            return frames[0]
        images = []
        for path in frames:
            with Image.open(path) as source:
                images.append(ImageOps.exif_transpose(source).convert("RGB"))
        ratio_width, ratio_height = self.capture_ratio_dimensions()
        tile_scale = max(1, max(image.width for image in images) // (2 * ratio_width))
        tile_w, tile_h = tile_scale * ratio_width, tile_scale * ratio_height
        canvas = Image.new("RGB", (tile_w * 2, tile_h * 2))
        for index, image in enumerate(images):
            image = image.resize((tile_w, tile_h), Image.Resampling.LANCZOS)
            x = (index % 2) * tile_w
            y = (index // 2) * tile_h
            canvas.paste(image, (x, y))
        output = SESSIONS / self.session["id"] / f"{datetime.now().strftime('%H%M%S-%f')}-strip.jpg"
        canvas.save(output, quality=92)
        return output

    def make_display_image(self, path):
        """Create a lightweight screen copy at the capture aspect ratio."""
        with Image.open(path) as source:
            image = ImageOps.exif_transpose(source).convert("RGB")
        ratio_width, ratio_height = self.capture_ratio_dimensions()
        scale = min(
            1600 // ratio_width, 1000 // ratio_height,
            image.width // ratio_width, image.height // ratio_height,
        )
        size = (scale * ratio_width, scale * ratio_height)
        if size != image.size:
            image = image.resize(size, Image.Resampling.LANCZOS)
        image.save(NEXT_DISPLAY_FILE, format="JPEG", quality=86, optimize=True)
        NEXT_DISPLAY_FILE.replace(DISPLAY_FILE)

    def make_demo_image(self, path, label):
        width, height = 1600, 900
        image = Image.new("RGB", (width, height), (27, 37, 44))
        draw = ImageDraw.Draw(image)
        draw.ellipse((width * .58, -height * .22, width * 1.04, height * .62), fill=(45, 74, 76))
        draw.ellipse((width * .1, height * .35, width * .9, height * 1.4), fill=(76, 77, 69))
        draw.ellipse((width * .38, height * .13, width * .62, height * .52), fill=(203, 161, 124))
        draw.rounded_rectangle((width * .24, height * .48, width * .76, height * 1.2), radius=180, fill=(55, 91, 92))
        draw.rounded_rectangle((28, 28, 395, 90), radius=18, fill=(12, 21, 27))
        draw.text((52, 48), label, fill=(238, 229, 211))
        image.save(path, format="JPEG", quality=88)

    @staticmethod
    def gallery_request(url, token, *, payload=None, binary=False, png=None, timeout=5):
        headers = {"Authorization": f"Bearer {token}"}
        data = None
        if payload is not None:
            data = json.dumps(payload).encode()
            headers["Content-Type"] = "application/json"
        elif png is not None:
            data = png
            headers["Content-Type"] = "image/png"
        request = urllib.request.Request(url, data=data, headers=headers, method="PUT" if data else "GET")
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read(8 * 1024 * 1024 + 1) if binary else json.load(response)

    @staticmethod
    def gallery_api(endpoint):
        parsed = urllib.parse.urlsplit(endpoint)
        suffix = "/api/uploads"
        if parsed.path.endswith(suffix):
            return parsed._replace(path=parsed.path[:-len(suffix)] + "/api/booth", query="", fragment="").geturl()
        return None

    @staticmethod
    def gallery_asset_manifest(folder):
        try:
            manifest = json.loads((folder / "assets.json").read_text())
        except (OSError, ValueError):
            return {}
        return manifest if isinstance(manifest, dict) else {}

    @staticmethod
    def gallery_asset_path(session, kind):
        if not session or not session.get("gallery_event_id"):
            return None
        try:
            folder = GALLERY_BRANDING / str(uuid.UUID(session["gallery_event_id"]))
        except (ValueError, TypeError):
            return None
        revision = PhotoboothService.gallery_asset_manifest(folder).get(kind, "")
        if isinstance(revision, str) and re.fullmatch(r"[a-f0-9]{64}", revision):
            path = folder / f"{kind}-{revision}.png"
            if path.is_file():
                return path
        return None

    @staticmethod
    def write_gallery_file(path, contents):
        with tempfile.TemporaryDirectory(dir=path.parent) as temp_dir:
            pending = Path(temp_dir) / path.name
            with pending.open("wb") as file:
                file.write(contents)
                file.flush()
                os.fsync(file.fileno())
            pending.replace(path)
            sync_path(path.parent)

    def sync_logo_library(self, endpoint, token):
        api = self.gallery_api(endpoint)
        if not api:
            return
        logos = self.gallery_request(f"{api}/logos", token)["logos"]
        shared = self.gallery_logo_library(endpoint)
        shared.mkdir(parents=True, exist_ok=True)
        known_ids = set()
        for logo in logos:
            if (endpoint, token) != self.gallery_target() or self.stop_event.is_set():
                return
            filename, revision = logo["id"], logo["revision"]
            if not valid_shared_logo_id(filename):
                continue
            known_ids.add(filename)
            path = shared / filename
            removed = shared / f".{filename}"
            if revision is None:
                if not removed.exists():
                    removed.touch()
                path.unlink(missing_ok=True)
                (self.footer_logo_dir / filename).unlink(missing_ok=True)
                continue
            if path.is_file():
                continue
            url = f"{api}/logos/{urllib.parse.quote(filename, safe='')}"
            try:
                content = self.gallery_request(url, token, binary=True)
            except urllib.error.HTTPError as error:
                if error.code == 404:
                    continue
                raise
            if hashlib.sha256(content).hexdigest() != revision:
                continue
            self.write_gallery_file(path, content)
            removed.unlink(missing_ok=True)
        for path in self.footer_logo_dir.glob("*.png"):
            if (endpoint, token) != self.gallery_target() or self.stop_event.is_set():
                return
            if path.name in known_ids or not valid_shared_logo_id(path.name) or path.is_symlink():
                continue
            try:
                content = path.read_bytes()
            except FileNotFoundError:
                continue
            url = f"{api}/logos/{urllib.parse.quote(path.name, safe='')}"
            self.gallery_request(url, token, png=content)

    def sync_gallery_assets(self, endpoint, token, event):
        assets = event.get("assets", {})
        manifest = {**assets}
        if event.get("overlay_reapply") and event["overlay_reapply"] == assets.get("overlay"):
            manifest["overlay_reapply"] = event["overlay_reapply"]
        event_id = str(uuid.UUID(event["id"]))
        folder = GALLERY_BRANDING / event_id
        existing = self.gallery_asset_manifest(folder)
        downloads = {}
        for kind, revision in assets.items():
            if kind not in {"overlay", "logo"} or not re.fullmatch(r"[a-f0-9]{64}", revision):
                raise ValueError("Invalid Gallery branding metadata")
            if existing.get(kind) == revision and (folder / f"{kind}-{revision}.png").is_file():
                continue
            url = f"{self.gallery_api(endpoint)}/events/{event_id}/assets/{kind}/{revision}"
            content = self.gallery_request(url, token, binary=True)
            if len(content) > 8 * 1024 * 1024 or hashlib.sha256(content).hexdigest() != revision:
                raise ValueError("Gallery branding download was incomplete")
            downloads[kind] = content
        if manifest == existing and not downloads:
            return
        with self.state_lock:
            target, events = self.gallery_catalog
            latest = next((item for item in events if item["id"] == event_id), None)
            if (self.busy or target != (endpoint, token) or target != self.gallery_target()
                    or not latest or latest.get("assets", {}) != assets
                    or latest.get("overlay_reapply") != event.get("overlay_reapply")):
                raise ValueError("Gallery branding changed while syncing")
            folder.mkdir(parents=True, exist_ok=True)
            for kind, content in downloads.items():
                self.write_gallery_file(folder / f"{kind}-{assets[kind]}.png", content)
            self.write_gallery_file(folder / "assets.json", json.dumps(manifest).encode())
            for kind, revision in existing.items():
                if (kind in {"logo", "overlay"} and assets.get(kind) != revision
                        and isinstance(revision, str) and re.fullmatch(r"[a-f0-9]{64}", revision)):
                    (folder / f"{kind}-{revision}.png").unlink(missing_ok=True)

    def update_gallery_session(self, target, session_id, event):
        with self.state_lock:
            if self.busy or target != self.gallery_target():
                return
            file = SESSIONS / session_id / "session.json"
            selected = self._read_session_file(file)
            if not selected or (selected.get("gallery_event_id") == event["id"] and selected.get("name") == event["name"]):
                return
            selected = {**selected, "gallery_event_id": event["id"], "name": event["name"]}
            contents = json.dumps(selected, ensure_ascii=False, indent=2).encode()
            self.write_gallery_file(file, contents)
            for attr, persisted in (("locked_session", LOCKED_SESSION), ("last_session", LAST_SESSION), ("session", None)):
                current = getattr(self, attr)
                if current and current["id"] == session_id:
                    if persisted:
                        self.write_gallery_file(persisted, contents)
                    setattr(self, attr, dict(selected))

    def sync_gallery(self, endpoint, token):
        target = (endpoint, token)
        api = self.gallery_api(endpoint)
        if not api or not token:
            return
        started = time.monotonic()
        try:
            events = self.gallery_request(f"{api}/events", token)["events"]
            if not isinstance(events, list):
                raise ValueError("Gallery returned an invalid event list")
        except (OSError, ValueError, KeyError, TypeError):
            with self.state_lock:
                if self.session and target == self.gallery_target():
                    self.record_gallery_capture_check(target, self.session["id"], started, False)
            raise
        with self.state_lock:
            if target != self.gallery_target():
                return
            self.gallery_catalog = (target, events)
            local_sessions = self.list_sessions(include_hidden=True)
            active_session_id = (self.session or {}).get("id")
            active_event_id = (self.session or {}).get("gallery_event_id")
            active_binding = next((event for event in events if active_session_id and event["session_id"] == active_session_id), None)
            active_event = active_binding or next((event for event in events if event["id"] == active_event_id), None)
            if active_session_id and (active_event or not active_event_id):
                self.record_gallery_capture_check(
                    target, active_session_id, started, bool(active_event and active_event.get("uploads_closed")),
                )
            needs_capture_check = dict(self.session) if active_session_id and active_event_id and not active_event else None
            footer_logo_id = self.active_footer_logo
            if footer_logo_id:
                try:
                    self.footer_logo_path(footer_logo_id)
                except ValueError:
                    footer_logo_id = None
        if needs_capture_check:
            self.gallery_capture_closed(needs_capture_check, target)
        bindings = {event["session_id"]: event for event in events if event["session_id"]}
        for item in local_sessions:
            if self.stop_event.is_set() or target != self.gallery_target():
                break
            session_id = item["id"]
            event_id = item["gallery_event_id"]
            bound_event = bindings.get(session_id)
            active = session_id == active_session_id
            url = f"{api}/sessions/{urllib.parse.quote(session_id, safe='')}"
            try:
                if bound_event and event_id in {None, bound_event["id"]}:
                    self.sync_gallery_assets(endpoint, token, bound_event)
                    self.update_gallery_session(target, session_id, bound_event)
                    if active:
                        self.gallery_request(url, token, payload={
                            "event_id": bound_event["id"], "footer_logo_id": footer_logo_id,
                        })
                elif item["gallery_sync"]:
                    payload = {"event_id": event_id} if event_id else {"name": item["name"]}
                    if active:
                        payload["footer_logo_id"] = footer_logo_id
                    self.gallery_request(url, token, payload=payload)
            except urllib.error.HTTPError as error:
                if error.code not in {400, 404, 409}:
                    raise
                print(f"Gallery session sync pending ({session_id}): {error}")
            except ValueError as error:
                print(f"Gallery session sync pending ({session_id}): {error}")

    def gallery_worker(self):
        while not self.stop_event.is_set():
            self.gallery_wakeup.clear()
            target = self.gallery_target()
            endpoint, token = target
            try:
                sync_local_purges(self, CAPTURE_PURGES, endpoint, token)
            except (OSError, ValueError, KeyError, RuntimeError) as error:
                print(f"Gallery purge pending: {error}")
            if endpoint and token:
                try:
                    api = self.gallery_api(endpoint)
                    if api:
                        sync_gallery_session_purges(self, api, target)
                    self.sync_gallery(endpoint, token)
                    if api:
                        sync_gallery_purges(self, api, token, SESSIONS)
                        sync_gallery_deletions(self, api, token)
                except urllib.error.HTTPError as error:
                    if error.code in {401, 403, 404}:
                        with self.state_lock:
                            if target == self.gallery_target():
                                self.gallery_catalog = (target, [])
                    else:
                        print(f"Gallery sync pending: {error}")
                except (OSError, ValueError, KeyError, RuntimeError) as error:
                    print(f"Gallery sync pending: {error}")
                finally:
                    with self.state_lock:
                        if target == self.gallery_target() and self.gallery_catalog[0] != target:
                            self.gallery_catalog = (target, [])
                try:
                    api = self.gallery_api(endpoint)
                    if api and token and target == self.gallery_target():
                        self.recovery.sync(target, api, self.gallery_request)
                        self.upload_wakeup.set()
                except (OSError, ValueError, KeyError) as error:
                    print(f"Gallery recovery sync pending: {error}")
                try:
                    self.sync_logo_library(endpoint, token)
                except urllib.error.HTTPError as error:
                    if error.code not in {401, 403, 404}:
                        print(f"Gallery logo sync pending: {error}")
                except (OSError, ValueError, KeyError, TypeError) as error:
                    print(f"Gallery logo sync pending: {error}")
            self.gallery_wakeup.wait(10)

    def upload_worker(self):
        while not self.stop_event.is_set():
            self.upload_wakeup.clear()
            target = self.gallery_target()
            if target[0]:
                for job in list(UPLOAD_QUEUE.glob("*.json")):
                    if self.stop_event.is_set() or self.gallery_target() != target:
                        break
                    try:
                        upload_capture(self, *target, job, SESSIONS)
                    except (OSError, ValueError, KeyError) as error:
                        print(f"Upload retry pending ({job.name}): {error}")
                        self.stop_event.wait(2)
                    if not job.exists():
                        self.gallery_status_wakeup.set()
            self.upload_wakeup.wait(10)

    def close(self):
        self.stop_event.set()
        self.gallery_wakeup.set()
        self.gallery_status_wakeup.set()
        self.upload_wakeup.set()
        if self.flash:
            self.flash.off()
            self.flash.close()
        if self.camera_lock.acquire(timeout=20):
            try:
                self.close_camera()
            finally:
                self.camera_lock.release()


def create_app(service, admin_port=ADMIN_PORT, kiosk_port=8080):
    web = Flask(__name__, static_folder="static", static_url_path="/static")
    web.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0
    web.secret_key = os.urandom(32)

    release_file = BASE / "release.json"
    release = json.loads(release_file.read_text()) if release_file.exists() else {}
    release_version = release.get("version", 0)
    release_label = release.get("semver") or release_version
    update_home = Path(UPDATE_LOCK).parent if UPDATE_LOCK else None
    active_update_phases = {"waiting", "downloading", "verifying", "installing", "restarting", "rolling_back", "retrying"}

    def update_status():
        if update_home is None:
            return {}
        path = update_home / "progress.json"
        progress = {}
        try:
            age = time.time() - path.stat().st_mtime
            data = json.loads(path.read_text())
            if age < (390 if data["phase"] in active_update_phases else 20):
                progress = data
        except (OSError, KeyError, TypeError, ValueError):
            pass
        if progress.get("phase") not in active_update_phases:
            try:
                if time.time() - (update_home / "local-update-request").stat().st_mtime < 120:
                    return {"phase": "requested"}
            except OSError:
                pass
        return progress

    @web.get("/api/device-update-progress")
    def device_update_progress():
        return jsonify(update_status()), 200, {"Cache-Control": "no-store"}

    @web.post("/api/local-admin/software-update")
    def local_admin_software_update():
        language = service.config["language"]
        if request.headers.get("Origin") != request.host_url.rstrip("/") or not request.is_json:
            return jsonify(error=translate(language, "Open Software updates from the booth’s local admin page.")), 403
        if update_home is None or not (update_home / "local-update-supported").is_file():
            return jsonify(error=translate(language, "The booth update service needs to be set up first.")), 503
        status = update_status()
        if status.get("phase") in active_update_phases or status.get("phase") == "requested":
            return jsonify(status), 202
        try:
            (update_home / "local-update-request").touch()
        except OSError:
            return jsonify(error=translate(language, "Could not request an update. Try again.")), 503
        return jsonify(phase="requested"), 202

    @web.get("/device-update-health")
    def device_update_health():
        if request.remote_addr not in {"127.0.0.1", "::1"}:
            return "", 404
        upload_url, _ = service.gallery_target()
        parts = urllib.parse.urlsplit(upload_url)
        origin = f"{parts.scheme}://{parts.netloc}" if parts.netloc else ""
        return jsonify(version=release_version, origin=origin, capture_guard=bool(UPDATE_LOCK))

    @web.context_processor
    def inject_localization():
        return {
            **localization_context(service.config["language"]),
            "gallery_environment": service.gallery_environment,
            "gallery_dev_credential_configured": bool(service.config.get("gallery_dev_token")),
        }

    def kiosk_wifi_available():
        return (
            service.wifi.enabled
            and request.remote_addr in {"127.0.0.1", "::1"}
            and urllib.parse.urlsplit(request.host_url).hostname in {"localhost", "127.0.0.1", "::1"}
            and int(request.environ.get("SERVER_PORT", 0)) == kiosk_port
        )

    @web.before_request
    def admin_routes():
        if request.method not in {"GET", "HEAD", "OPTIONS"} and service.stop_event.is_set():
            return jsonify({"error": "The photobooth is restarting."}), 503
        if request.endpoint in {"kiosk_wifi_page", "kiosk_wifi_status", "kiosk_wifi_scan", "kiosk_wifi_connect"}:
            if not kiosk_wifi_available():
                return jsonify({"error": "Open Wi-Fi setup on the booth display."}), 403
            if request.method == "POST" and request.headers.get("Origin") != request.host_url.rstrip("/"):
                return jsonify({"error": "Open Wi-Fi setup from the kiosk."}), 403
        regular_admin = {"admin", "save_config", "admin_event", "admin_session_lock", "admin_session_stop", "admin_session_hidden", "admin_session_delete", "admin_session_download", "admin_session_overlay", "admin_session_overlay_pause", "admin_capture", "restart_app", "get_admin_state"}
        local_admin = {"local_admin_page", "local_admin_photos", "local_admin_photo", "local_admin_delete_photos", "local_admin_shutdown", "local_admin_reboot", "local_admin_change_pin", "local_admin_exit_kiosk"}
        regular_admin.update({"admin_selfie_button", "admin_footer_logos", "admin_activate_footer_logo", "admin_remove_footer_logo", "admin_photos_page", "admin_photos", "admin_photo", "admin_delete_photos", "admin_shutdown"})
        regular_admin.update({"admin_wifi_scan", "admin_wifi_connect"})
        regular_admin.add("admin_purge_photos")
        local_admin.add("local_admin_purge_photos")
        local_admin.update({"local_admin_wifi_page", "local_admin_wifi_status", "local_admin_wifi_scan", "local_admin_wifi_connect"})
        regular_admin.add("admin_layout")
        regular_admin.add("admin_recovery_page")
        regular_admin.add("admin_gallery_environment")
        local_admin.add("local_admin_recovery_page")
        local_admin.add("local_admin_gallery_environment")
        local_admin.add("local_admin_software_update")
        local_admin.update({"local_admin_bluetooth_remote", "local_admin_layout", "local_admin_capture_ratio", "local_admin_language"})
        if request.endpoint in regular_admin and int(request.environ.get("SERVER_PORT", 0)) != admin_port:
            return jsonify({"error": f"Open the admin interface on port {admin_port}"}), 404
        if request.endpoint in local_admin and not session.get("admin_unlocked"):
            if request.endpoint in {"local_admin_page", "local_admin_wifi_page", "local_admin_layout", "local_admin_recovery_page"}:
                kiosk_url = request.url_root.replace(f":{admin_port}/", ":8080/")
                return redirect(kiosk_url)
            return jsonify({"error": "Admin PIN required"}), 401

    def valid_admin_pin(pin):
        expected = str(service.config.get("admin_pin", "1234"))
        return isinstance(pin, str) and hmac.compare_digest(pin.encode("utf-8", "surrogatepass"), expected.encode())

    @web.post("/api/admin/unlock")
    def admin_unlock():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or not valid_admin_pin(str(payload.get("pin", ""))):
            return jsonify({"error": "Invalid PIN"}), 401
        session["admin_unlocked"] = True
        return jsonify({"unlocked": True})

    @web.get("/")
    def index():
        if int(request.environ.get("SERVER_PORT", 0)) == admin_port:
            return render_template("admin.html")
        return render_template(
            "kiosk.html", software_update_progress=update_home is not None, installed_release=release_label,
        )

    @web.get("/admin")
    def admin():
        return render_template("admin.html")

    @web.get("/local-admin")
    def local_admin_page():
        return render_template(
            "admin-photos.html", local=True, capture_aspect_ratios=CAPTURE_ASPECT_RATIOS,
            capture_aspect_ratio=service.config["capture_aspect_ratio"],
            software_updates=update_home is not None and (update_home / "local-update-supported").is_file(),
            installed_release=release_label,
        )

    @web.route("/admin/recovery", methods=["GET", "POST"], endpoint="admin_recovery_page")
    @web.route("/local-admin/recovery", methods=["GET", "POST"])
    def local_admin_recovery_page():
        local = request.endpoint == "local_admin_recovery_page"
        target = service.gallery_target()
        error = None
        csrf = session.setdefault("recovery_csrf", uuid.uuid4().hex)
        if request.method == "POST":
            if not hmac.compare_digest(csrf.encode(), request.form.get("csrf", "").encode()):
                return jsonify({"error": "Refresh the admin page and try again."}), 403
            if not local and not valid_admin_pin(request.form.get("pin")):
                error = "Invalid admin PIN"
            else:
                try:
                    keys = {str(uuid.UUID(key)) for key in request.form.getlist("key")}
                    service.recovery.queue_operation(target, request.form.get("session_id", ""), keys,
                                                     request.form.get("name", ""), "local" if local else "remote")
                    service.gallery_wakeup.set()
                    return redirect(request.path, code=303)
                except (ValueError, OSError) as exc:
                    error = str(exc)
        blocked, operations, destinations = service.recovery.page(target)
        return render_template("admin-recovery.html", local=local, blocked=blocked, operations=operations,
                               destinations=destinations, csrf=csrf, error=error), 400 if error else 200

    @web.post("/api/local-admin/capture-aspect-ratio")
    def local_admin_capture_ratio():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or "capture_aspect_ratio" not in payload:
            return jsonify({"error": "Choose an available capture aspect ratio"}), 400
        try:
            return jsonify(service.update_config({"capture_aspect_ratio": payload["capture_aspect_ratio"]}))
        except (ValueError, RuntimeError) as exc:
            return jsonify({"error": str(exc)}), 400

    @web.post("/api/local-admin/language")
    def local_admin_language():
        payload = request.get_json(silent=True)
        language = payload.get("language") if isinstance(payload, dict) else None
        try:
            return jsonify(service.update_config({"language": language}))
        except (ValueError, RuntimeError) as exc:
            return jsonify({"error": str(exc)}), 400

    @web.get("/local-admin/wifi")
    def local_admin_wifi_page():
        return render_template("local-admin-wifi.html")

    @web.get("/kiosk/wifi")
    def kiosk_wifi_page():
        return render_template("local-admin-wifi.html", kiosk=True), 200, {
            "X-Frame-Options": "SAMEORIGIN",
            "Cache-Control": "no-store",
        }

    @web.route("/admin/layout", methods=["GET", "POST"], endpoint="admin_layout")
    @web.route("/local-admin/layout", methods=["GET", "POST"], endpoint="local_admin_layout")
    def capture_layout_page():
        error = ""
        if request.method == "POST":
            payload = request.get_json(silent=True) if request.is_json else request.form
            if request.is_json and not isinstance(payload, dict):
                return jsonify({"error": "Expected a settings object."}), 400
            if "layout_token" not in session or payload.get("token") != session["layout_token"]:
                error = "Reopen the layout picker and try again."
                if request.is_json:
                    return jsonify({"error": error}), 403
                return translate(service.config["language"], error), 403
            keys = ("capture_layout", "event_font")
            values = {key: payload.get(key) for key in keys if not request.is_json or key in payload}
            try:
                if not values:
                    raise ValueError("Choose a layout or event font.")
                service.update_config(values)
                if request.is_json:
                    return jsonify({"saved": True})
                return redirect(request.path + "?saved=1", code=303)
            except (ValueError, RuntimeError) as exc:
                error = str(exc)
                if request.is_json:
                    return jsonify({"error": error}), 400
        if "layout_token" not in session:
            session["layout_token"] = uuid.uuid4().hex
        return render_template(
            "capture-layout.html", local=request.endpoint == "local_admin_layout",
            layouts=CAPTURE_LAYOUTS, fonts=EVENT_FONTS, config=service.config,
            event_name=(service.session or {}).get("name"),
            error=error, saved=request.args.get("saved") == "1",
        ), 400 if error else 200

    @web.get("/admin/captures")
    def admin_photos_page():
        return render_template("admin-photos.html", local=False)

    def configured_accent():
        accent = service.config.get("accent_color")
        return accent if isinstance(accent, str) and accent in ACCENT_COLORS else DEFAULT_ACCENT

    @web.get("/api/appearance")
    def get_appearance():
        response = jsonify({"accent_color": configured_accent(), "colors": ACCENT_COLORS})
        response.headers["Cache-Control"] = "no-store"
        return response

    @web.get("/api/admin/state")
    def get_admin_state():
        result = service.state()
        boot_clock = getattr(time, "CLOCK_BOOTTIME", None)
        result["host_info"]["uptime_seconds"] = time.clock_gettime(boot_clock) if boot_clock is not None else None
        result["sessions"] = service.list_sessions(include_hidden=True)
        result["footer_logos"] = service.list_footer_logos()
        result["wifi"] = service.wifi.details()
        result["config"] = {key: service.config.get(key, "") for key in ("countdown_seconds", "sequence_countdown_seconds", "capture_lead_seconds", "sequence_interval_seconds", "idle_photo_wall_columns", "result_timeout_seconds", "camera_command", "upload_url", "gpio_flash_pin", "flash_seconds", "key_single", "key_sequence")}
        single_minimum = result["minimum_single_countdown_seconds"]
        result["config"]["countdown_seconds"] = max(
            single_minimum, min(30, int(service.config.get("countdown_seconds", 3)))
        )
        minimum = result["minimum_sequence_countdown_seconds"]
        result["config"]["sequence_countdown_seconds"] = max(
            minimum, min(30, int(service.config.get("sequence_countdown_seconds", 2)))
        )
        result["config"]["save_on_camera"] = service.config.get("save_on_camera") is True
        result["config"]["gpio_flash_enabled"] = service.config.get("gpio_flash_enabled", True)
        result["config"]["capture_aspect_ratio"] = result["capture_aspect_ratio"]
        result["config"]["language"] = result["language"]
        result["capture_aspect_ratios"] = CAPTURE_ASPECT_RATIOS
        result["config"]["accent_color"] = configured_accent()
        return jsonify(result)

    @web.get("/api/local-admin/wifi")
    @web.get("/api/kiosk/wifi", endpoint="kiosk_wifi_status")
    def local_admin_wifi_status():
        response = jsonify(service.wifi.details())
        response.headers["Cache-Control"] = "no-store"
        return response

    @web.post("/api/local-admin/wifi/scan", endpoint="local_admin_wifi_scan")
    @web.post("/api/kiosk/wifi/scan", endpoint="kiosk_wifi_scan")
    @web.post("/api/admin/wifi/scan")
    def admin_wifi_scan():
        try:
            return jsonify(service.wifi.scan())
        except (RuntimeError, ValueError, OSError, subprocess.SubprocessError):
            return jsonify({"error": "Wi-Fi scan unavailable. Enter the network name manually or try again."}), 503

    @web.post("/api/local-admin/wifi/connect", endpoint="local_admin_wifi_connect")
    @web.post("/api/kiosk/wifi/connect", endpoint="kiosk_wifi_connect")
    @web.post("/api/admin/wifi/connect")
    def admin_wifi_connect():
        payload = request.get_json(silent=True)
        if request.endpoint == "admin_wifi_connect" and (
            not isinstance(payload, dict) or not valid_admin_pin(payload.get("pin"))
        ):
            return jsonify({"error": "Invalid admin PIN"}), 401
        if not isinstance(payload, dict):
            return jsonify({"error": "Expected a JSON object"}), 400
        try:
            service.wifi.connect(
                payload.get("ssid"), payload.get("security"), payload.get("password", ""), payload.get("hidden", False),
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except RuntimeError as exc:
            return jsonify({"error": str(exc)}), 409
        return jsonify({"connecting": True}), 202

    @web.get("/api/admin/photos", endpoint="admin_photos")
    @web.get("/api/local-admin/photos")
    def local_admin_photos():
        sessions, photos = service.local_admin_photos(
            request.args.get("session_id"), deleted=request.args.get("view") == "deleted",
        )
        return jsonify({
            "sessions": sessions, "photos": photos,
            "capture_aspect_ratio": service.config["capture_aspect_ratio"],
        })

    @web.get("/api/admin/photo/<session_id>/<path:relative_path>", endpoint="admin_photo")
    @web.get("/api/local-admin/photo/<session_id>/<path:relative_path>")
    def local_admin_photo(session_id, relative_path):
        try:
            _, photo, _ = service.local_admin_photo_path(session_id, relative_path, allow_deleted=True)
            return send_file(service.photo_display_path(photo), mimetype="image/jpeg", max_age=0)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 404

    @web.post("/api/admin/delete-photos", endpoint="admin_delete_photos")
    @web.post("/api/local-admin/delete-photos")
    def local_admin_delete_photos():
        payload = request.get_json(silent=True) or {}
        photos = payload.get("photos", [])
        if not isinstance(photos, list) or not all(isinstance(photo, dict) for photo in photos):
            return jsonify({"error": "Invalid photo selection"}), 400
        try:
            moved = service.move_local_admin_photos(photos)
            return jsonify({"moved": moved})
        except (ValueError, RuntimeError, OSError) as exc:
            return jsonify({"error": str(exc)}), 400

    @web.post("/api/admin/purge-photos", endpoint="admin_purge_photos")
    @web.post("/api/local-admin/purge-photos")
    def local_admin_purge_photos():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or payload.get("confirm") is not True:
            return jsonify({"error": "Confirm permanent deletion."}), 400
        if request.endpoint == "admin_purge_photos" and not valid_admin_pin(payload.get("pin")):
            return jsonify({"error": "Invalid admin PIN"}), 401
        photos = payload.get("photos")
        if not isinstance(photos, list) or not photos or not all(isinstance(photo, dict) for photo in photos):
            return jsonify({"error": "Select at least one photo from Deleted."}), 400
        try:
            return jsonify({"purged": service.purge_local_admin_photos(photos)})
        except (ValueError, RuntimeError, OSError) as exc:
            return jsonify({"error": str(exc)}), 400

    @web.post("/api/admin/shutdown")
    def admin_shutdown():
        if not request.is_json:
            return jsonify({"error": "Expected a JSON request"}), 415
        return local_admin_shutdown()

    @web.post("/api/local-admin/shutdown")
    def local_admin_shutdown():
        return request_pi_power_action("poweroff", "shutdown", "shutting_down")

    @web.post("/api/local-admin/reboot")
    def local_admin_reboot():
        if not request.is_json:
            return jsonify({"error": "Expected a JSON request"}), 415
        return request_pi_power_action("reboot", "restart", "restarting")

    def request_pi_power_action(command, action, response_key):
        try:
            result = subprocess.run(
                ["sudo", "-n", "/usr/bin/systemctl", command],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return jsonify({"error": f"Could not request {action}: {exc}"}), 500
        if result.returncode:
            message = (result.stderr or result.stdout or f"Could not request {action}").strip()
            return jsonify({"error": message}), 500
        return jsonify({response_key: True}), 202

    @web.post("/api/local-admin/pin")
    def local_admin_change_pin():
        payload = request.get_json(silent=True) or {}
        pin = payload.get("admin_pin", "")
        if pin != payload.get("confirm_pin"):
            return jsonify({"error": "The PINs did not match"}), 400
        try:
            service.update_config({"admin_pin": pin})
            return jsonify({"saved": True})
        except (ValueError, TypeError, RuntimeError) as exc:
            return jsonify({"error": str(exc)}), 400

    @web.post("/api/local-admin/exit-kiosk")
    def local_admin_exit_kiosk():
        if request.remote_addr not in {"127.0.0.1", "::1"}:
            return jsonify({"error": "Exit to desktop is only available on the kiosk."}), 403
        if not request.is_json:
            return jsonify({"error": "Expected a JSON request"}), 415
        try:
            exit_kiosk_browser()
        except RuntimeError as exc:
            return jsonify({"error": str(exc)}), 409
        return jsonify({"exiting": True})

    @web.post("/api/admin/event")
    def admin_event():
        payload = request.get_json(silent=True) or {}
        try:
            return jsonify({"session": service.create_session(str(payload.get("name", "")))})
        except (ValueError, RuntimeError) as exc:
            return jsonify({"error": str(exc)}), 400

    @web.post("/api/admin/session-lock")
    def admin_session_lock():
        payload = request.get_json(silent=True) or {}
        try:
            return jsonify({"locked_session": service.lock_session(payload.get("session_id"))})
        except (ValueError, RuntimeError) as exc:
            return jsonify({"error": str(exc)}), 400

    @web.post("/api/admin/session-stop")
    def admin_session_stop():
        try:
            return jsonify(service.stop_session())
        except RuntimeError as exc:
            return jsonify({"error": str(exc)}), 400

    @web.post("/api/admin/session-hidden")
    def admin_session_hidden():
        payload = request.get_json(silent=True) or {}
        try:
            return jsonify({"session": service.set_session_hidden(str(payload.get("session_id", "")), bool(payload.get("hidden")))})
        except (ValueError, RuntimeError) as exc:
            return jsonify({"error": str(exc)}), 400

    @web.post("/api/admin/session-delete")
    def admin_session_delete():
        payload = request.get_json(silent=True) or {}
        try:
            return jsonify(service.delete_session(str(payload.get("session_id", ""))))
        except (ValueError, RuntimeError, OSError) as exc:
            return jsonify({"error": str(exc)}), 400

    @web.post("/api/admin/footer-logos")
    def admin_footer_logos():
        if request.content_length and request.content_length > FOOTER_LOGO_UPLOAD_LIMIT + 16 * 1024:
            return jsonify({"error": "Choose a logo no larger than 2 MB"}), 413
        try:
            service.add_footer_logo(request.files.get("logo"))
            return jsonify({"saved": True}), 201
        except (ValueError, OSError) as exc:
            return jsonify({"error": str(exc)}), 400

    @web.post("/api/admin/footer-logos/active")
    def admin_activate_footer_logo():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or "id" not in payload:
            return jsonify({"error": "Choose a footer logo or deactivate it"}), 400
        try:
            service.set_active_footer_logo(payload["id"])
            return jsonify({"saved": True})
        except (ValueError, OSError) as exc:
            return jsonify({"error": str(exc)}), 400

    @web.post("/api/admin/footer-logos/remove")
    def admin_remove_footer_logo():
        payload = request.get_json(silent=True)
        try:
            service.remove_footer_logo(payload.get("id") if isinstance(payload, dict) else None)
            return jsonify({"removed": True})
        except (ValueError, OSError) as exc:
            return jsonify({"error": str(exc)}), 400

    @web.get("/api/session/gallery-logo/<revision>")
    def gallery_session_logo(revision):
        with service.state_lock:
            logo = service.gallery_asset_path(service.session, "logo")
            if not logo or logo.stem != revision:
                return "Event logo not found", 404
            return send_file(logo, mimetype="image/png", max_age=0)

    @web.get("/api/footer-logos/<filename>")
    def footer_logo_file(filename):
        on_admin_port = int(request.environ.get("SERVER_PORT", 0)) == admin_port
        if not on_admin_port and filename != service.active_footer_logo:
            return jsonify({"error": "Footer logo not found"}), 404
        try:
            path = service.footer_logo_path(filename)
            return send_file(path, mimetype="image/png", max_age=0)
        except (ValueError, FileNotFoundError):
            return jsonify({"error": "Footer logo not found"}), 404

    @web.post("/api/admin/session-overlay/<session_id>")
    def admin_session_overlay(session_id):
        try:
            remove = request.form.get("remove") == "1"
            overlay = service.set_session_overlay(session_id, request.files.get("overlay"), remove=remove)
            return jsonify({"session": overlay})
        except (ValueError, RuntimeError, OSError) as exc:
            return jsonify({"error": str(exc)}), 400

    @web.post("/api/admin/session-overlay/<session_id>/pause")
    def admin_session_overlay_pause(session_id):
        payload = request.get_json(silent=True) or {}
        try:
            overlay = service.pause_session_overlay(session_id, payload.get("paused"))
            return jsonify({"session": overlay})
        except (ValueError, RuntimeError, OSError) as exc:
            return jsonify({"error": str(exc)}), 400

    @web.get("/api/admin/session-download/<session_id>")
    def admin_session_download(session_id):
        try:
            session, archive = service.session_archive(session_id)
            download_name = f"{service.safe_event_name(session['name'])}-{session_id}.zip"
            return send_file(archive, mimetype="application/zip", as_attachment=True, download_name=download_name, max_age=0)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 404

    @web.route("/api/local-admin/bluetooth-remote", methods=["GET", "POST"], endpoint="local_admin_bluetooth_remote")
    @web.route("/api/admin/selfie-button", methods=["GET", "POST"])
    def admin_selfie_button():
        remote = service.bluetooth_remote
        try:
            if request.method == "GET":
                result = {}
                if request.args.get("status_only") != "1":
                    result["devices"] = remote.devices()
                with service.state_lock:
                    result["configured"] = bool(remote.address)
                    result["connected"] = service.selfie_connected
                    result["selfie_long_press_seconds"] = service.config["selfie_long_press_seconds"]
                return jsonify(result)
            payload = request.get_json()
            if isinstance(payload, dict) and "selfie_long_press_seconds" in payload:
                key = "selfie_long_press_seconds"
                return jsonify(service.update_config({key: payload[key]}))
            if isinstance(payload, dict) and payload.get("forget") is True:
                remote.forget()
                return jsonify({"forgotten": True})
            if isinstance(payload, dict) and payload.get("scan") is True:
                remote.scan()
                return jsonify({"scanning": True}), 202
            remote.pair(payload.get("address") if isinstance(payload, dict) else None)
            return jsonify({"paired": True})
        except (ValueError, RuntimeError) as exc:
            return jsonify({"error": str(exc)}), 400
        except OSError:
            return jsonify({"error": "Could not save the Bluetooth remote selection."}), 500

    @web.post("/api/admin/capture")
    def admin_capture():
        payload = request.get_json(silent=True) or {}
        try:
            count = int(payload.get("count", 1))
            service.start_configured_capture(count)
            return jsonify({"started": True}), 202
        except GalleryCaptureClosed as exc:
            return jsonify({"error": str(exc)}), 409
        except (ValueError, RuntimeError) as exc:
            return jsonify({"error": str(exc)}), 400

    @web.get("/api/photos/<event>/<path:filename>")
    def photo_file(event, filename):
        folder = DATA / event
        if event in {".", "..", service.footer_logo_dir.name} or DATA.resolve() not in (folder / filename).resolve().parents:
            return jsonify({"error": "Photo not found"}), 404
        return send_from_directory(folder, filename)

    @web.get("/api/photo-wall")
    def photo_wall():
        try:
            rows = max(1, min(12, int(request.args.get("rows", 3))))
        except ValueError:
            rows = 3
        return jsonify({
            "photos": service.photo_wall(rows),
            "columns": max(1, min(12, int(service.config.get("idle_photo_wall_columns", 3)))),
        })

    @web.post("/api/config")
    def save_config():
        payload = request.get_json(silent=True) or {}
        if isinstance(payload, dict) and "admin_pin" in payload:
            if not valid_admin_pin(payload.pop("current_admin_pin", None)):
                return jsonify({"error": "Enter the current admin PIN to change it"}), 401
        try:
            service.update_config(payload)
            return jsonify({"saved": True})
        except (ValueError, TypeError, RuntimeError) as exc:
            return jsonify({"error": str(exc)}), 400

    @web.post("/api/admin/gallery-environment", endpoint="admin_gallery_environment")
    @web.post("/api/local-admin/gallery-environment")
    def local_admin_gallery_environment():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": "Expected a JSON object"}), 400
        if request.endpoint == "admin_gallery_environment" and not valid_admin_pin(payload.get("pin")):
            return jsonify({"error": "Invalid admin PIN"}), 401
        shutdown = web.config.get("shutdown_server")
        if not shutdown:
            return jsonify({"error": "Gallery switching requires restarting the photobooth service."}), 503
        try:
            restarting = service.configure_gallery_environment(payload.get("environment"), payload.get("dev_token", ""))
        except (ValueError, RuntimeError, OSError) as exc:
            return jsonify({"error": str(exc)}), 400
        if restarting:
            threading.Timer(0.3, shutdown).start()
        return jsonify({"restarting": restarting, "server_instance_id": SERVER_INSTANCE_ID})

    @web.get("/api/state")
    def get_state():
        state = service.state()
        public = {key: state[key] for key in ("session", "busy", "status", "countdown", "prepare_elapsed", "prepare_estimate", "photo_number", "photo_total", "recent_photo", "recent_photo_version", "result_duration_seconds", "result_remaining_seconds", "phase", "photo_wall_version", "photo_wall_columns", "capture_layout", "event_font", "active_footer_logo", "capture_count", "queued_uploads", "gallery_upload_configured", "sessions", "locked_session", "host_info", "camera_available", "camera_error", "selfie_button_status")}
        public["gallery_events"] = state["gallery_events"]
        public["available_update"] = service.gallery_admin.available_release(release_version)
        public["gallery_environment"] = state["gallery_environment"]
        public["gallery_session_closed"] = state["gallery_session_closed"]
        public["gallery_held_uploads"] = state["gallery_held_uploads"]
        public["gallery_capture_blocked"] = state["gallery_capture_blocked"]
        public["gallery_events_loading"] = state["gallery_events_loading"]
        public["kiosk_wifi_available"] = kiosk_wifi_available()
        public["gallery_logo"] = state["gallery_logo"]
        public["capture_aspect_ratio"] = state["capture_aspect_ratio"]
        public["language"] = state["language"]
        public["server_instance_id"] = SERVER_INSTANCE_ID
        public["selfie_button_configured"] = state["selfie_button_configured"]
        public["admin_pin_length"] = len(str(service.config.get("admin_pin", "1234")))
        public["keys"] = {"single": service.config.get("key_single", "a"), "sequence": service.config.get("key_sequence", "b")}
        return jsonify(public)

    @web.get("/api/recent-photo")
    def recent_photo():
        state = service.state()
        path = service.recent_photo
        if not state["recent_photo"] or not path or not path.is_file():
            return "No captured photo", 404
        response = send_file(path, mimetype="image/jpeg", max_age=0, conditional=False)
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        return response

    @web.post("/api/session")
    def create_session():
        payload = request.get_json(silent=True) or {}
        try:
            session = service.create_session(str(payload.get("name", "")))
            return jsonify({"session": session}), 201
        except (ValueError, RuntimeError) as exc:
            return jsonify({"error": str(exc)}), 400

    @web.post("/api/session/join-gallery")
    def join_gallery_event():
        payload = request.get_json(silent=True) or {}
        try:
            return jsonify({"session": service.join_gallery_event(str(payload.get("id", "")))})
        except (ValueError, RuntimeError) as exc:
            return jsonify({"error": str(exc)}), 400

    @web.post("/api/session/resume")
    def resume_session():
        try:
            return jsonify({"session": service.resume_session()})
        except (ValueError, RuntimeError) as exc:
            return jsonify({"error": str(exc)}), 400

    @web.post("/api/session/select")
    def select_session():
        payload = request.get_json(silent=True) or {}
        try:
            allow_hidden = int(request.environ.get("SERVER_PORT", 0)) == admin_port
            return jsonify({"session": service.select_session(str(payload.get("id", "")), allow_hidden=allow_hidden)})
        except (ValueError, RuntimeError) as exc:
            return jsonify({"error": str(exc)}), 400

    @web.post("/api/capture")
    def capture():
        payload = request.get_json(silent=True) or {}
        try:
            count = int(payload.get("count", 1))
            default_delay = service.config.get("sequence_countdown_seconds", 2) if count == 4 else service.config.get("countdown_seconds", 3)
            delay = max(0, min(30, int(payload.get("countdown", default_delay))))
            sequence_delay = max(0, min(30, int(service.config.get("sequence_countdown_seconds", 2))))
            interval = max(0, min(10, float(payload.get("interval", service.config.get("sequence_interval_seconds", 0)))))
            if count not in (1, 4):
                raise ValueError("Capture count must be one or four")
            service.start_capture(count, delay, interval, sequence_delay)
            return jsonify({"started": True}), 202
        except GalleryCaptureClosed as exc:
            return jsonify({"error": str(exc)}), 409
        except (ValueError, RuntimeError) as exc:
            return jsonify({"error": str(exc)}), 400

    @web.post("/api/restart")
    def restart_app():
        service.stop_event.set()
        if service.flash:
            service.flash.off()
        shutdown = web.config.get("shutdown_server")
        if shutdown:
            threading.Timer(0.3, shutdown).start()
        return jsonify({"restarting": True})

    return web


def main():
    parser = argparse.ArgumentParser(description="Run the local photobooth web UI")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--admin-port", type=int, default=8081)
    parser.add_argument("--demo", action="store_true", help="Use generated images instead of camera and GPIO")
    parser.add_argument("--manage-wifi", action="store_true", help="Manage Wi-Fi through NetworkManager")
    args = parser.parse_args()
    service = PhotoboothService(demo=args.demo, manage_wifi=args.manage_wifi)
    from werkzeug.serving import make_server
    web = create_app(service, args.admin_port, args.port)
    server = make_server(args.host, args.port, web, threaded=True)
    admin_server = make_server(args.host, args.admin_port, web, threaded=True)
    web.config["shutdown_server"] = server.shutdown
    try:
        threading.Thread(target=admin_server.serve_forever, daemon=True, name="admin-server").start()
        server.serve_forever()
    finally:
        service.close()
        admin_server.shutdown()
        admin_server.server_close()
        server.server_close()
    if service.gallery_restart_requested:
        os.execv(sys.executable, [sys.executable, *sys.argv])


if __name__ == "__main__":
    main()
