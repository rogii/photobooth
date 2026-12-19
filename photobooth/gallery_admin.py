# Copyright (C) 2026 Jonas Brehmer

"""Outbound Gallery administration for a registered booth."""

import hashlib
import json
import math
import os
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import uuid
from pathlib import Path

SETTING_DEFAULTS = {
    "capture_layout": "side-gallery",
    "event_font": "system",
    "capture_aspect_ratio": "16:9",
    "accent_color": "green",
    "countdown_seconds": 3,
    "sequence_countdown_seconds": 2,
    "capture_lead_seconds": 1.2,
    "sequence_interval_seconds": 0.0,
    "idle_photo_wall_columns": 3,
    "result_timeout_seconds": 8,
    "gpio_flash_enabled": True,
    "gpio_flash_pin": 17,
    "flash_seconds": 0.18,
    "key_single": "a",
    "key_sequence": "b",
    "save_on_camera": False,
}


def read_record(path):
    try:
        record = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return record if isinstance(record, dict) else {}


class GalleryAdmin:
    def __init__(self, booth, data, choices, service_id, *, device_data=None, updates_home=None):
        self.booth = booth
        self.choices = choices
        self.result_path = data / ".gallery-admin-result.json"
        self.counter_path = (device_data if device_data is not None else data) / ".boot-captures.json"
        self.started_at = time.monotonic()
        self.update_origin = read_record(updates_home / "config.json").get("origin") if updates_home else None
        self.update_hint = None
        try:
            self.boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        except OSError:
            self.boot_id = service_id
        record = read_record(self.counter_path)
        self.capture_count = record.get("count", 0) if record.get("boot_id") == self.boot_id else 0
        if not isinstance(self.capture_count, int) or self.capture_count < 0:
            self.capture_count = 0

    def start(self):
        threading.Thread(target=self.worker, daemon=True, name="gallery-admin").start()

    def write_record(self, path, record):
        self.booth.write_gallery_file(path, json.dumps(record).encode())

    def record_capture(self):
        # The caller holds the booth state lock.
        self.capture_count += 1
        try:
            self.write_record(self.counter_path, {"boot_id": self.boot_id, "count": self.capture_count})
        except OSError as exc:
            print(f"Could not persist the boot capture count: {exc}", flush=True)
        self.booth.gallery_status_wakeup.set()

    @staticmethod
    def settings(config):
        return {key: config.get(key, default) for key, default in SETTING_DEFAULTS.items()}

    @staticmethod
    def revision(config):
        settings = GalleryAdmin.settings(config)
        return hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()

    def snapshot(self):
        booth = self.booth
        wifi = booth.wifi.details()
        try:
            disk = shutil.disk_usage(self.counter_path.parent)
        except OSError:
            disk = None
        clock = getattr(time, "CLOCK_BOOTTIME", None)
        with booth.state_lock:
            minimum_countdown = math.ceil(booth.capture_lead(booth.config))
            return {
                "revision": self.revision(booth.config),
                "settings": self.settings(booth.config),
                "choices": self.choices,
                "limits": {
                    "countdown_seconds": minimum_countdown,
                    "sequence_countdown_seconds": minimum_countdown,
                },
                "system": {
                    "hostname": socket.gethostname(),
                    "platform": os.uname().release,
                    "uptime_seconds": int(time.clock_gettime(clock) if clock is not None
                                          else time.monotonic() - self.started_at),
                    "uptime_source": "boot" if clock is not None else "service",
                    "captures_since_boot": self.capture_count,
                    "disk_free_bytes": disk.free if disk else 0,
                    "disk_total_bytes": disk.total if disk else 0,
                    "active_session": (booth.session or {}).get("name"),
                    "queued_uploads": len(tuple(self.result_path.parent.joinpath("upload-queue").glob("*.json"))),
                    "camera_ready": booth.camera_available,
                    "camera_error": booth.camera_error,
                    "busy": booth.busy,
                    "gpio_flash_enabled": booth.config.get("gpio_flash_enabled", True),
                    "flash_ready": booth.flash_available,
                    "demo": booth.demo,
                    "wifi_ssid": wifi.get("ssid"),
                    "wifi_ip": wifi.get("ip"),
                    "wifi_available": booth.wifi.enabled and bool(wifi.get("available")),
                    "wifi_connecting": wifi["connecting"],
                    "wifi_message": wifi["message"],
                    "hotspot": bool(wifi.get("hotspot")),
                    "wifi_hotspot_ssid": (wifi.get("hotspot") or {}).get("ssid"),
                    "remote_available": bool(booth.bluetooth_remote.bluetoothctl),
                    "remote_configured": bool(booth.bluetooth_remote.address),
                    "remote_connected": booth.selfie_connected,
                },
            }

    def apply(self, action, payload):
        booth = self.booth
        if action == "settings":
            changes = payload["changes"]
            if not isinstance(changes, dict) or not changes or changes.keys() - SETTING_DEFAULTS.keys():
                raise ValueError("Invalid Gallery settings change.")
            booth.update_config(changes, gallery_revision=payload["revision"])
            return "Settings saved on the booth.", []
        if action == "pin":
            booth.update_config({"admin_pin": payload["admin_pin"]}, current_pin=payload["current_pin"])
            return "Admin PIN changed.", []
        if action == "wifi_scan":
            return "Wi-Fi scan complete.", booth.wifi.scan()["networks"][:50]
        if action == "wifi_connect":
            booth.wifi.connect(payload["ssid"], payload["security"], payload["password"], payload["hidden"])
            return "Wi-Fi switch requested. Check the booth’s network status as it reconnects.", []
        remote = booth.bluetooth_remote
        if action in {"remote_scan", "remote_devices"}:
            if action == "remote_scan":
                remote.scan()
            return "Bluetooth devices listed. Refresh the device list after discovery.", remote.devices()[:50]
        if action == "remote_pair":
            remote.pair(payload["address"])
            return "Bluetooth remote paired.", []
        if action == "remote_forget":
            remote.forget()
            return "Bluetooth remote forgotten.", []
        raise ValueError("Unrecognized Gallery administration action.")

    def process(self, command, target_key, latest):
        command_id = str(uuid.UUID(command["id"]))
        if latest.get("id") == command_id and latest.get("target") == target_key:
            return
        result = {"id": command_id, "target": target_key, "state": "running"}
        # A service interruption must never replay a hardware or credential change.
        self.write_record(self.result_path, result)
        try:
            message, items = self.apply(command["action"], command["payload"])
            result.update(state="applied", message=message, items=items)
        except (ValueError, RuntimeError) as exc:
            result.update(state="failed", message=str(exc))
        except (OSError, TypeError, KeyError, subprocess.SubprocessError):
            result.update(state="failed", message="The booth could not complete this change.")
        self.write_record(self.result_path, result)

    def check_in(self, target):
        endpoint, token = target
        api = self.booth.gallery_api(endpoint) if endpoint and token else None
        if not api or (urllib.parse.urlsplit(endpoint).scheme != "https" and not self.booth.demo):
            return
        target_key = hashlib.sha256("\0".join(target).encode()).hexdigest()
        latest = read_record(self.result_path)
        ack = None
        if latest.get("target") == target_key:
            ack = {key: value for key, value in latest.items() if key != "target"}
            if ack.get("state") == "running":
                ack.update(state="failed", message="The booth restarted before confirming this change.")
        payload = {"snapshot": self.snapshot(), "ack": ack}
        origin = urllib.parse.urlsplit(endpoint)
        if self.update_origin == f"{origin.scheme}://{origin.netloc}":
            payload["check_for_update"] = True
        response = self.booth.gallery_request(f"{api}/admin", token, payload=payload)
        if self.booth.gallery_target() != target:
            return
        available = response.get("available_update") if payload.get("check_for_update") else None
        if (isinstance(available, dict) and type(available.get("sequence")) is int
                and isinstance(available.get("label"), str) and 0 < len(available["label"]) <= 128):
            self.update_hint = (target, time.monotonic(), available["sequence"], available["label"])
        else:
            self.update_hint = None
        if response.get("command"):
            self.process(response["command"], target_key, latest)

    def available_release(self, installed):
        hint = self.update_hint
        if hint:
            target, checked_at, sequence, label = hint
            if sequence > installed and time.monotonic() - checked_at < 20 and self.booth.gallery_target() == target:
                return label
        return None

    def worker(self):
        wakeup = self.booth.gallery_status_wakeup
        while not self.booth.stop_event.is_set():
            wakeup.clear()
            try:
                self.check_in(self.booth.gallery_target())
            except urllib.error.HTTPError as error:
                if error.code not in {401, 403, 404}:
                    print(f"Gallery admin check-in pending: {error}")
                self.booth.stop_event.wait(5)
            except (OSError, ValueError, KeyError, TypeError) as error:
                print(f"Gallery admin check-in pending: {error}")
                self.booth.stop_event.wait(5)
            else:
                wakeup.wait(5)
