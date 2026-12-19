# Copyright (C) 2026 Jonas Brehmer

"""Persist closed-session holds and recovery requests across kiosk restarts."""

import hashlib
import json
from pathlib import Path
import threading
import urllib.error
import urllib.parse
import uuid

MAX_MANIFEST = 20_000
MAX_OPERATION = 5000


def http_json(error):
    try:
        result = json.loads(error.read(2 * 1024 * 1024))
        return result if isinstance(result, dict) else {}
    except (OSError, ValueError):
        return {}


def capture_key(metadata):
    return str(uuid.UUID(metadata["idempotency_key"]))


class GalleryRecovery:
    def __init__(self, path, queue, write):
        self.path, self.queue, self.write = path, queue, write
        self.lock = threading.Lock()
        try:
            data = json.loads(path.read_text())
            self.data = data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            self.data = {}

    def state(self, target):
        fingerprint = hashlib.sha256("\0".join(target).encode()).hexdigest()
        return self.data.setdefault(fingerprint, {"report": {}, "operations": []})

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.write(self.path, json.dumps(self.data, ensure_ascii=False).encode())

    def held(self, target, metadata):
        source_id = metadata["session_id"]
        key = capture_key(metadata)
        with self.lock:
            report = self.state(target)["report"]
            return key in report.get("held", {}).get(source_id, ()) or (
                source_id in report.get("closed", ()) and key not in report.get("ready", {}).get(source_id, ())
            )

    def mark_closed(self, target, metadata, event_id):
        source_id = metadata["session_id"]
        key = capture_key(metadata)
        with self.lock:
            report = self.state(target)["report"]
            held = report.setdefault("held", {}).setdefault(source_id, [])
            if key not in held:
                held.append(key)
            if metadata.get("event_id") == event_id:
                closed = report.setdefault("closed", [])
                if source_id not in closed:
                    closed.append(source_id)
            self.save()

    def warning(self, target, active_source):
        with self.lock:
            report = self.state(target)["report"]
            held = sum(len(keys) for keys in report.get("held", {}).values())
            return bool(held or active_source in report.get("closed", ())), held

    def routed(self, target, metadata):
        source_id = metadata["session_id"]
        key = capture_key(metadata)
        with self.lock:
            return key in self.state(target)["report"].get("destinations", {}).get(source_id, {})

    def forget_session(self, target, source_id):
        with self.lock:
            state = self.state(target)
            operations = [
                operation for operation in state["operations"]
                if operation["session_id"] != source_id or operation["status"] != "waiting"
            ]
            if operations != state["operations"]:
                previous = state["operations"]
                state["operations"] = operations
                try:
                    self.save()
                except OSError:
                    state["operations"] = previous
                    raise

    def captures(self):
        rows = {}
        for job in sorted(self.queue.glob("*.json")):
            try:
                metadata = json.loads(job.read_text())
                source_id = metadata["session_id"]
                key = capture_key(metadata)
                rows[(source_id, key)] = {
                    "session_id": source_id, "key": key, "filename": Path(metadata["file"]).name,
                    "name": metadata["session_name"],
                }
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                continue
        return list(rows.values())

    def page(self, target):
        rows = self.captures()
        with self.lock:
            state = self.state(target)
            report = state["report"]
            blocked = {}
            for row in rows:
                source, key = row["session_id"], row["key"]
                if key in report.get("destinations", {}).get(source, {}):
                    continue
                if (key in report.get("held", {}).get(source, ()) or source in report.get("closed", ())) and (
                    key not in report.get("ready", {}).get(source, ())
                ):
                    blocked.setdefault(source, {"name": row["name"], "captures": []})["captures"].append(row)
            for group in blocked.values():
                group["captures"] = group["captures"][:MAX_OPERATION]
            still_queued = {(row["session_id"], row["key"]) for row in rows}
            operations = []
            reported = {entry["id"]: entry for entry in report.get("operations", ())}
            for entry in reversed(state["operations"]):
                remote = reported.pop(entry["id"], None)
                source = entry["session_id"]
                keys = set(entry["keys"])
                queued = {key for key in keys if (source, key) in still_queued}
                failed = queued.intersection(report.get("failed", {}).get(source, ()))
                progress = {
                    "total": len(keys), "completed": len(keys - queued),
                    "waiting": len(queued - failed), "failed": len(failed),
                }
                if remote:
                    progress = {key: remote[key] for key in ("total", "completed", "failed")}
                    progress["waiting"] = progress["total"] - progress["completed"] - progress["failed"]
                operations.append(entry | progress)
            for entry in reported.values():
                operations.append(entry | {"name": entry["destination"], "status": "accepted",
                                           "waiting": entry["total"] - entry["completed"] - entry["failed"],
                                           "result": {"destination": entry["destination"]}})
            return blocked, operations, report.get("destinations", {})

    def queue_operation(self, target, source_id, keys, name, surface):
        name = name.strip()
        if not all(target) or not keys or len(keys) > MAX_OPERATION or not 1 <= len(name) <= 200 or "\x00" in name:
            raise ValueError("Select queued captures and enter a new Gallery session name.")
        pending = {row["key"] for row in self.captures() if row["session_id"] == source_id}
        if not keys <= pending:
            raise ValueError("The booth queue changed. Review the remaining captures.")
        with self.lock:
            operations = self.state(target)["operations"]
            if any(operation["status"] == "waiting" and operation["session_id"] == source_id
                   and keys.intersection(operation["keys"]) for operation in operations):
                raise ValueError("A recovery request is already waiting for those captures.")
            operations.append({"id": str(uuid.uuid4()), "session_id": source_id, "keys": sorted(keys),
                               "name": name, "surface": surface, "status": "waiting"})
            self.save()

    def sync(self, target, api, request):
        token = target[1]
        with self.lock:
            pending = [dict(operation) for operation in self.state(target)["operations"]
                       if operation["status"] == "waiting"]
        for operation in pending:
            try:
                response = request(f"{api}/recovery/operations/{operation['id']}", token, payload=operation)
                status = "accepted"
            except urllib.error.HTTPError as error:
                if error.code != 409:
                    if error.code == 404:
                        return
                    raise
                response = http_json(error)
                status = "conflict"
            with self.lock:
                for stored in self.state(target)["operations"]:
                    if stored["id"] == operation["id"]:
                        stored.update(status=status, result=response)
                        break
                self.save()
        rows = self.captures()[:MAX_MANIFEST]
        try:
            report = request(f"{api}/recovery", token, payload={"captures": rows})
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return
            raise
        with self.lock:
            state = self.state(target)
            if state["report"] != report:
                state["report"] = report
                self.save()

    def mark_transfer(self, target, api, request, metadata, state):
        source = urllib.parse.quote(metadata["session_id"], safe="")
        key = capture_key(metadata)
        request(f"{api}/recovery/{source}/captures/{key}", target[1], payload={"state": state})

    def report_transfer_failure(self, target, api, request, metadata):
        try:
            self.mark_transfer(target, api, request, metadata, "failed")
        except OSError:
            pass
