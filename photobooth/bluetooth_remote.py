# Copyright (C) 2026 Jonas Brehmer

"""Pair Bluetooth capture remotes and monitor Bluetooth HID input events."""

import logging
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

try:
    import evdev
except ImportError:
    evdev = None


ADDRESS = r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}"
BLUETOOTH_BUS = 0x05
RECONNECT_INTERVAL = 5
CONNECT_TIMEOUT = 10
CONNECT_STALL_GRACE = 45
INPUT_STALL_GRACE = 15
RECOVERY_INTERVAL = 60
LOG = logging.getLogger(__name__)


class BluetoothRemote:
    def __init__(self, marker, stop_event, on_connection, on_press, long_press_time, enabled):
        self.marker = marker
        self.stop_event = stop_event
        self.on_connection = on_connection
        self.on_press = on_press
        self.long_press_time = long_press_time
        self.bluetoothctl = shutil.which("bluetoothctl") if enabled and evdev else None
        self.setup_lock = threading.Lock()
        self.scan_process = None
        self.ready_address = ""
        try:
            self.address = marker.read_text().strip().upper()
        except OSError:
            self.address = ""
        if not re.fullmatch(ADDRESS, self.address):
            self.address = ""
        if self.bluetoothctl:
            threading.Thread(target=self.monitor, daemon=True, name="bluetooth-remote").start()
            threading.Thread(target=self.reconnect, daemon=True, name="bluetooth-reconnect").start()

    def command(self, *args, timeout=5):
        if not self.bluetoothctl:
            raise RuntimeError("Bluetooth capture remotes require BlueZ and python3-evdev on the Pi.")
        try:
            result = subprocess.run(
                # With --timeout, BlueZ 5.82 keeps the client alive even after replying.
                [self.bluetoothctl, *args], capture_output=True, text=True, timeout=timeout,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError("Bluetooth did not respond.") from exc
        details = (result.stdout + result.stderr).strip().splitlines()
        # Some bluetoothctl commands print failures while returning status zero.
        failure = next((line for line in details if line.startswith("Failed ")), None)
        if failure or result.returncode:
            raise RuntimeError(failure or (details[-1] if details else "Bluetooth command failed."))
        return result.stdout

    def scan(self):
        with self.setup_lock:
            self.command("power", "on")
            try:
                if self.scan_process and self.scan_process.poll() is None:
                    self.scan_process.terminate()
                    try:
                        self.scan_process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        self.scan_process.kill()
                # BlueZ keeps discovery active while this client is connected.
                process = subprocess.Popen(
                    [self.bluetoothctl, "--timeout", "45", "scan", "on"],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
            except OSError as exc:
                raise RuntimeError("Could not start Bluetooth discovery.") from exc
            self.scan_process = process
            threading.Thread(target=self.finish_scan, args=(process,), daemon=True).start()

    def finish_scan(self, process):
        self.stop_event.wait(45)
        if process.poll() is None:
            process.terminate()
        process.wait()

    def devices(self):
        return [
            {"address": address, "name": name or address}
            for address, name in re.findall(
                rf"^Device ({ADDRESS})(?: ([^\r\n]*))?$", self.command("devices"), re.MULTILINE
            )
        ]

    def pair(self, address):
        if not isinstance(address, str) or not re.fullmatch(ADDRESS, address):
            raise ValueError("Choose a Bluetooth device from the list.")
        with self.setup_lock:
            info = self.command("info", address)
            if not re.search(r"^\s*Paired: yes\s*$", info, re.MULTILINE):
                self.command("--agent", "NoInputNoOutput", "pair", address, timeout=20)
                info = self.command("info", address)
                if not re.search(r"^\s*Paired: yes\s*$", info, re.MULTILINE):
                    raise RuntimeError("Pairing failed. Put the button in pairing mode and try again.")
            self.command("trust", address)
            if not re.search(r"^\s*Connected: yes\s*$", info, re.MULTILINE):
                self.command("connect", address, timeout=15)

            with tempfile.TemporaryDirectory(dir=self.marker.parent) as temp_dir:
                pending = Path(temp_dir) / self.marker.name
                pending.write_text(address + "\n")
                pending.replace(self.marker)
            self.address = address

    def forget(self):
        with self.setup_lock:
            address = self.address
            if not address:
                return
            try:
                self.command("remove", address)
            except RuntimeError as exc:
                if str(exc) != f"Device {address} not available":
                    raise
            self.marker.unlink(missing_ok=True)
            self.address = ""

    def reconnect(self):
        address = ""
        pending_since = input_missing_since = None
        next_recovery = 0.0
        while not self.stop_event.wait(RECONNECT_INTERVAL):
            if not self.setup_lock.acquire(blocking=False):
                continue
            try:
                if address != self.address:
                    address = self.address
                    pending_since = input_missing_since = None
                    next_recovery = 0.0
                if not address or address == self.ready_address:
                    pending_since = input_missing_since = None
                    continue
                if self.scan_process and self.scan_process.poll() is None:
                    pending_since = input_missing_since = None
                    continue

                info = self.command("info", address)
                if not re.search(r"^\s*Paired: yes\s*$", info, re.MULTILINE):
                    pending_since = input_missing_since = None
                    continue
                if self.stop_event.is_set() or address == self.ready_address:
                    pending_since = input_missing_since = None
                    continue

                now = time.monotonic()
                if re.search(r"^\s*Connected: yes\s*$", info, re.MULTILINE):
                    pending_since = None
                    if input_missing_since is None:
                        input_missing_since = now
                    if now - input_missing_since < INPUT_STALL_GRACE:
                        continue
                    reason = "BlueZ connected without a capture input device"
                else:
                    input_missing_since = None
                    try:
                        self.command("connect", address, timeout=CONNECT_TIMEOUT)
                    except RuntimeError as exc:
                        if "org.bluez.Error.InProgress" not in str(exc):
                            pending_since = None
                            LOG.debug("Bluetooth remote connection attempt failed: %s", exc)
                            continue
                        now = time.monotonic()
                        if pending_since is None:
                            pending_since = now
                        if now - pending_since < CONNECT_STALL_GRACE:
                            continue
                    else:
                        pending_since = None
                        continue
                    reason = "BlueZ connection attempt stayed in progress"

                if now >= next_recovery and address != self.ready_address and not self.stop_event.is_set():
                    next_recovery = now + RECOVERY_INTERVAL
                    pending_since = input_missing_since = None
                    LOG.warning("Resetting the Bluetooth connection for the saved remote: %s", reason)
                    try:
                        self.command("disconnect", address)
                    except RuntimeError as exc:
                        LOG.warning("Could not reset the Bluetooth connection for the saved remote: %s", exc)
            except RuntimeError as exc:
                pending_since = input_missing_since = None
                LOG.debug("Bluetooth remote status check failed: %s", exc)
            finally:
                self.setup_lock.release()

    def monitor(self):
        captures = {
            evdev.ecodes.KEY_A: 1,
            evdev.ecodes.KEY_B: 4,
        }
        keyboard_keys = captures.keys()
        volume_keys = {evdev.ecodes.KEY_VOLUMEUP, evdev.ecodes.KEY_VOLUMEDOWN}
        supported_keys = keyboard_keys | volume_keys
        devices = {}
        volume_presses = {}
        address = ""
        connected = False
        next_search = 0.0
        last_press = float("-inf")
        try:
            while not self.stop_event.is_set():
                now = time.monotonic()
                selected_address = self.address
                if address != selected_address:
                    for device in devices.values():
                        device.close()
                    devices.clear()
                    volume_presses.clear()
                    address = selected_address
                    next_search = 0.0
                    last_press = float("-inf")

                if now >= next_search:
                    next_search = now + (0.25 if address and not self.ready_address else 1)
                    for path in evdev.list_devices():
                        if path in devices:
                            continue
                        try:
                            device = evdev.InputDevice(path)
                        except OSError:
                            continue
                        try:
                            if device.info.bustype != BLUETOOTH_BUS:
                                continue
                            keys = set(device.capabilities().get(evdev.ecodes.EV_KEY, []))
                            if supported_keys.isdisjoint(keys):
                                continue
                            if address and (device.uniq or "").upper() == address and keyboard_keys & keys:
                                # Only take exclusive access to the keyboard selected in Admin.
                                device.grab()
                            devices[path] = device
                            volume_presses[path] = {}
                        except OSError:
                            pass
                        finally:
                            if path not in devices:
                                device.close()

                for path, device in list(devices.items()):
                    try:
                        for event in device.read():
                            if event.type != evdev.ecodes.EV_KEY:
                                continue
                            count = None
                            if event.code in volume_keys:
                                held = volume_presses[path]
                                if event.value == 1 and event.code not in held:
                                    held[event.code] = (event.timestamp(), self.long_press_time())
                                # Decide on release so each gesture starts at most one capture.
                                elif event.value == 0:
                                    press = held.pop(event.code, None)
                                    if press is not None:
                                        started, threshold = press
                                        count = 4 if event.timestamp() - started >= threshold else 1
                            elif event.value == 1:
                                count = captures.get(event.code)
                            if count is not None and now - last_press >= 0.3:
                                last_press = now
                                self.on_press(count)
                    except BlockingIOError:
                        pass
                    except OSError:
                        device.close()
                        del devices[path]
                        del volume_presses[path]
                        next_search = 0.0
                self.ready_address = address if address and any(
                    (device.uniq or "").upper() == address for device in devices.values()
                ) else ""
                input_ready = bool(self.ready_address) if address else bool(devices)
                if input_ready != connected:
                    connected = input_ready
                    self.on_connection(connected)
                self.stop_event.wait(0.1)
        finally:
            self.ready_address = ""
            for device in devices.values():
                device.close()
            if connected:
                self.on_connection(False)
