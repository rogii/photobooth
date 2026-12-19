# Copyright (C) 2026 Jonas Brehmer

"""Upload capture bundles and reconcile removals with the Gallery."""

import hashlib
import json
from pathlib import Path
import urllib.error
import urllib.parse
import urllib.request
import uuid

from gallery_recovery import http_json


def capture_receipt(sessions, session_id, filename):
    return sessions / session_id / "gallery-uploads" / f"{filename}.json"


def write_job(service, path, metadata):
    path.parent.mkdir(parents=True, exist_ok=True)
    service.write_gallery_file(path, json.dumps(metadata, ensure_ascii=False).encode())


def capture_sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def queue_deleted_capture(service, queue, sessions, session, original, deleted):
    receipt = capture_receipt(sessions, session["id"], original.name)
    pending = queue / f"{session['id']}-{original.name}.json"
    metadata = None
    for candidate in (receipt, pending):
        try:
            metadata = json.loads(candidate.read_text())
            break
        except FileNotFoundError:
            continue
    if metadata is None:
        metadata = {
            "file": str(original), "session_id": session["id"], "session_name": session["name"],
            "event_id": session.get("gallery_event_id"), "idempotency_key": uuid.uuid4().hex,
            "legacy_lookup": True,
        }
    metadata["deleted_file"] = str(deleted)
    write_job(service, receipt, metadata)
    write_job(service, queue / f"deleted-{pending.name}", metadata)


def locate_capture(metadata):
    original = Path(metadata["file"])
    if metadata.get("deleted_file"):
        candidates = [Path(metadata["deleted_file"])]
    else:
        candidates = [original, original.parent / "deleted" / original.name]
    for path in candidates:
        if path.is_file() and not path.is_symlink():
            return original, path
    raise FileNotFoundError("The capture file is unavailable.")


def capture_variant_paths(original, primary):
    root = primary.parent
    collision = primary.stem.removeprefix(original.stem) if primary != original else ""
    suffix = collision if collision.startswith("__") and collision[2:].isdigit() else ""
    yield "overlay", root / "overlay" / f"{original.stem}_overlay{suffix}.jpg"
    if suffix:
        yield "overlay", root / "overlay" / f"{primary.stem}_overlay.jpg"
    yield "overlay", root / "overlays" / f"{original.stem}{suffix}{original.suffix}"
    sequence = root / "sequence"
    for index in range(1, 5):
        for extension in (".jpg", ".jpeg"):
            yield f"frame-{index}", sequence / f"{original.stem}_{index}{suffix}{extension}"


def capture_assets(original, primary):
    seen = set()
    for role, path in capture_variant_paths(original, primary):
        if role not in seen and path.is_file() and not path.is_symlink():
            seen.add(role)
            yield role, path


def overlay_history(path):
    prefix = f"{path.stem}_old"
    return (
        candidate for candidate in path.parent.glob(f"*{path.suffix}")
        if candidate.stem.startswith(prefix) and candidate.stem.removeprefix(prefix).isdigit()
    )


def requeue_capture_overlay(service, queue, sessions, session, primary, revision):
    session_id = session["id"]
    names = [primary.name]
    if primary.parent.name == "deleted":
        stem, separator, collision = primary.stem.rpartition("__")
        if separator and collision.isdigit():
            names.insert(0, stem + primary.suffix)
    for name in names:
        receipt = capture_receipt(sessions, session_id, name)
        if receipt.is_file():
            metadata = json.loads(receipt.read_text())
            if str(primary) == (metadata.get("deleted_file") or metadata.get("file")):
                # A newer overlay can be queued while the previous upload is still in flight.
                pending = queue / f"overlay-{revision[:12]}-{session_id}-{name}.json"
                write_job(service, pending, metadata)
                service.upload_wakeup.set()
                return


def upload_capture(service, endpoint, token, job, sessions):
    metadata = json.loads(job.read_text())
    target = (endpoint, token)
    api = service.gallery_api(endpoint)
    if api and service.recovery.held(target, metadata):
        return
    try:
        original, primary = locate_capture(metadata)
    except FileNotFoundError:
        if job.name.startswith("overlay-"):
            job.unlink(missing_ok=True)
            return
        if api and service.recovery.routed(target, metadata):
            service.recovery.report_transfer_failure(target, api, service.gallery_request, metadata)
        raise
    boundary = uuid.uuid4().hex
    fields = {key: metadata[key] for key in ("session_id", "session_name", "idempotency_key", "event_id", "captured_at")
              if metadata.get(key)}
    if primary != original:
        fields["booth_deleted"] = "1"
    if metadata.get("legacy_lookup"):
        fields["legacy_lookup"] = "1"
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode()
        for key, value in fields.items()
    ]
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="{original.name}"\r\n'
        'Content-Type: image/jpeg\r\n\r\n'.encode()
    )
    parts.extend((primary.read_bytes(), f"\r\n--{boundary}--\r\n".encode()))
    headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(endpoint, data=b"".join(parts), headers=headers, method="POST")
    assets = list(capture_assets(original, primary))
    result = {}
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            if api and response.headers.get_content_type() == "application/json":
                result = json.load(response)
        if assets and isinstance(result, dict) and result.get("capture_assets"):
            photo_id = str(uuid.UUID(result["photo_id"]))
            for role, path in assets:
                request = urllib.request.Request(
                    f"{api}/captures/{photo_id}/assets/{role}", data=path.read_bytes(), method="PUT",
                    headers={"Authorization": f"Bearer {token}", "Content-Type": "image/jpeg"},
                )
                with urllib.request.urlopen(request, timeout=30):
                    pass
        if api and isinstance(result, dict) and result.get("recovery"):
            service.recovery.mark_transfer(target, api, service.gallery_request, metadata, "complete")
    except urllib.error.HTTPError as error:
        if api and error.code == 409:
            response = http_json(error)
            if response.get("error") == "session_closed":
                service.recovery.mark_closed(target, metadata, response.get("event_id"))
                service.gallery_wakeup.set()
                return
        if error.code != 410 or not api:
            if api and isinstance(result, dict) and result.get("recovery"):
                service.recovery.report_transfer_failure(target, api, service.gallery_request, metadata)
            raise
        job.unlink(missing_ok=True)
        return
    except OSError:
        if api and isinstance(result, dict) and result.get("recovery"):
            service.recovery.report_transfer_failure(target, api, service.gallery_request, metadata)
        raise
    receipt = capture_receipt(sessions, metadata["session_id"], original.name)
    with service.state_lock:
        if not receipt.exists() and primary.is_file():
            write_job(service, receipt, metadata)
        job.unlink(missing_ok=True)


def sync_gallery_deletions(service, api, token):
    try:
        deletions = service.gallery_request(f"{api}/deletions", token)["deletions"]
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return
        raise
    for deletion in deletions:
        session_id = deletion["session_id"]
        filename = deletion["filename"]
        photos = service.local_admin_photos(session_id)[1]
        if filename:
            photo = next((item for item in photos if item["relative_path"] == filename), None)
        else:
            photo = find_legacy_photo(service, photos, deletion["sha256"])
        if photo:
            service.move_local_admin_photos([photo], notify_gallery=False)
        photo_id = str(uuid.UUID(deletion["id"]))
        service.gallery_request(f"{api}/deletions/{photo_id}", token, payload={})


def sync_local_purges(service, journal, endpoint, token):
    api = service.gallery_api(endpoint) if endpoint else None
    for job in sorted(journal.glob("*.json")):
        with service.state_lock:
            if service.busy:
                return
            record = json.loads(job.read_text())
            if record["paths"]:
                service.finish_capture_purge(record)
                write_job(service, job, record)
                service.photo_wall_revision += 1
            if not record["notify_gallery"]:
                job.unlink(missing_ok=True)
                continue
        if not api or not token or (endpoint, token) != service.gallery_target():
            continue
        session_id = urllib.parse.quote(record["session_id"], safe="")
        upload_key = str(uuid.UUID(record["upload_key"]))
        payload = {key: record[key] for key in ("session_name", "event_id", "filename", "digests", "legacy_lookup")}
        service.gallery_request(f"{api}/sessions/{session_id}/purges/{upload_key}", token, payload=payload)
        job.unlink(missing_ok=True)


def sync_gallery_purges(service, api, token, sessions):
    try:
        purges = service.gallery_request(f"{api}/purges", token)["purges"]
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return
        raise
    for purge in purges:
        session_id = purge["session_id"]
        photos = service.local_admin_photos(session_id)[1] + service.local_admin_photos(session_id, deleted=True)[1]
        matching = []
        receipt_matches = []
        named = False
        filename = purge["filename"]
        for photo in photos:
            if filename and photo["name"] != filename:
                stem, separator, suffix = Path(photo["name"]).stem.rpartition("__")
                if not (separator and suffix.isdigit() and filename == stem + Path(photo["name"]).suffix):
                    continue
            try:
                _, path, _ = service.local_admin_photo_path(session_id, photo["relative_path"], allow_deleted=True)
                named = named or bool(filename)
                receipt = capture_receipt(sessions, session_id, filename or path.name)
                if receipt.is_file():
                    metadata = json.loads(receipt.read_text())
                    if (str(path) in (metadata.get("file"), metadata.get("deleted_file"))
                            and str(uuid.UUID(metadata["idempotency_key"])) == purge["upload_key"]):
                        receipt_matches.append(photo)
                digest = purge["sha256"]
                if (not digest or capture_sha256(path) == digest
                        or any(role == "overlay" and capture_sha256(asset) == digest
                               for role, asset in capture_assets(path.with_name(filename or path.name), path))):
                    matching.append(photo)
            except (FileNotFoundError, ValueError):
                continue
        matching = receipt_matches or matching
        if len(matching) > 1 or (not matching and named):
            print("Gallery purge pending: could not identify a unique local capture.")
            continue
        if matching:
            service.purge_local_admin_photos(matching, notify_gallery=False)
        photo_id = str(uuid.UUID(purge["id"]))
        service.gallery_request(f"{api}/purges/{photo_id}", token, payload={})


def sync_gallery_session_purges(service, api, target):
    try:
        purges = service.gallery_request(f"{api}/session-purges", target[1])["purges"]
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return
        raise
    for purge in purges:
        try:
            event_id = str(uuid.UUID(str(purge["event_id"])))
            deleted = service.delete_session(purge["session_id"], gallery_purge=(target, event_id))
        except (KeyError, OSError, ValueError, RuntimeError) as error:
            print(f"Gallery session purge pending: {error}")
            continue
        if deleted is None or service.gallery_target() != target:
            return
        service.gallery_request(f"{api}/session-purges/{event_id}", target[1], payload={})


def find_legacy_photo(service, photos, digest):
    if digest:
        for photo in photos:
            try:
                _, path, _ = service.local_admin_photo_path(photo["session_id"], photo["relative_path"])
                if hashlib.sha256(path.read_bytes()).hexdigest() == digest:
                    return photo
            except FileNotFoundError:
                continue
    return None
