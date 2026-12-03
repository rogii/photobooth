"""Upload capture bundles and reconcile removals with the Gallery."""

import hashlib
import json
from pathlib import Path
import urllib.error
import urllib.request
import uuid


def capture_receipt(sessions, session_id, filename):
    return sessions / session_id / "gallery-uploads" / f"{filename}.json"


def write_job(service, path, metadata):
    path.parent.mkdir(parents=True, exist_ok=True)
    service.write_gallery_file(path, json.dumps(metadata, ensure_ascii=False).encode())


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


def capture_assets(original, primary):
    root = primary.parent
    overlays = [
        root / "overlay" / f"{primary.stem}_overlay.jpg",
        root / "overlay" / f"{original.stem}_overlay.jpg",
        root / "overlays" / original.name,
    ]
    overlay = next((path for path in overlays if path.is_file() and not path.is_symlink()), None)
    if overlay:
        yield "overlay", overlay
    sequence = root / "sequence"
    for index in range(1, 5):
        for suffix in (".jpg", ".jpeg"):
            frame = sequence / f"{original.stem}_{index}{suffix}"
            if frame.is_file() and not frame.is_symlink():
                yield f"frame-{index}", frame
                break


def upload_capture(service, endpoint, token, job, sessions):
    metadata = json.loads(job.read_text())
    original, primary = locate_capture(metadata)
    boundary = uuid.uuid4().hex
    fields = {key: metadata[key] for key in ("session_id", "session_name", "idempotency_key", "event_id")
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
    with urllib.request.urlopen(request, timeout=30) as response:
        result = {}
        if assets and service.gallery_api(endpoint) and response.headers.get_content_type() == "application/json":
            result = json.load(response)
    if assets and isinstance(result, dict) and result.get("capture_assets"):
        photo_id = str(uuid.UUID(result["photo_id"]))
        api = service.gallery_api(endpoint)
        for role, path in assets:
            request = urllib.request.Request(
                f"{api}/captures/{photo_id}/assets/{role}", data=path.read_bytes(), method="PUT",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "image/jpeg"},
            )
            with urllib.request.urlopen(request, timeout=30):
                pass
    receipt = capture_receipt(sessions, metadata["session_id"], original.name)
    with service.state_lock:
        if not receipt.exists():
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
