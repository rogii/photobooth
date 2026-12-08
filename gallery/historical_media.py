"""Validate historical ZIP sources and prepare Gallery capture images."""

import hashlib
import io
import os
from pathlib import PurePosixPath
import re
import shutil
import stat
import struct
from contextlib import contextmanager
from datetime import datetime, time, timedelta, timezone
import zipfile
import zlib

from PIL import Image, ImageOps
from werkzeug.exceptions import HTTPException

from capture_media import decode_jpeg, save_previews

WEB_ARCHIVE_LIMIT = 20 * 1024**2
INBOX_ARCHIVE_LIMIT = 8 * 1024**3
MAX_MEMBER = 64 * 1024**2
MAX_EXPANDED = 32 * 1024**3
MAX_ENTRIES = 10_000
RESERVE_SPACE = 128 * 1024**2
RATIOS = ("original", "16:9", "3:2", "4:3", "1:1", "9:16")


class ImportProblem(ValueError):
    pass


def inbox_name(name):
    return (
        isinstance(name, str) and 1 <= len(name) <= 250 and name.lower().endswith(".zip")
        and not name.startswith(".") and not re.search(r"[/\\:\x00-\x1f\x7f]", name)
    )


def inbox_identity(file):
    info = os.fstat(file.fileno())
    if not stat.S_ISREG(info.st_mode):
        raise ImportProblem("The inbox entry is not a regular file.")
    if not 0 < info.st_size <= INBOX_ARCHIVE_LIMIT:
        raise ImportProblem("The inbox ZIP must be between 1 byte and 8 GiB.")
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


@contextmanager
def open_inbox(root, name, expected=None):
    if not inbox_name(name):
        raise ImportProblem("Choose a ZIP from the import inbox.")
    try:
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        finally:
            os.close(directory)
    except OSError as exc:
        raise ImportProblem("The inbox ZIP could not be opened.") from exc
    with os.fdopen(fd, "rb") as file:
        actual = inbox_identity(file)
        if expected is not None and actual != expected:
            raise ImportProblem("The inbox ZIP changed. Select it again to start a new batch.")
        yield file
        if inbox_identity(file) != actual:
            raise ImportProblem("The inbox ZIP changed while it was being read.")


def list_inbox(root):
    try:
        entries = [
            entry.name for entry in root.iterdir()
            if inbox_name(entry.name) and not entry.is_symlink() and entry.is_file()
        ]
    except OSError:
        return []
    return sorted(entries, key=str.casefold)


def has_space(path, required):
    if shutil.disk_usage(path).free < RESERVE_SPACE + required:
        raise ImportProblem("Gallery does not have enough free space for this batch.")


def sync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def copy_browser_archive(source, destination):
    has_space(destination.parent, WEB_ARCHIVE_LIMIT)
    remaining = WEB_ARCHIVE_LIMIT
    with destination.open("wb") as target:
        for chunk in iter(lambda: source.read(1024**2), b""):
            remaining -= len(chunk)
            if remaining < 0:
                raise ImportProblem("Browser ZIP uploads are limited to 20 MiB. Use the SCP inbox for larger archives.")
            target.write(chunk)
        if remaining == WEB_ARCHIVE_LIMIT:
            raise ImportProblem("Choose a ZIP containing at least one JPEG.")
        target.flush()
        os.fsync(target.fileno())
    sync_directory(destination.parent)


def open_zip(source):
    # ZipFile reads the entire central directory into memory, so bound it first, including ZIP64.
    try:
        end = zipfile._EndRecData(source)
    except (OSError, EOFError, struct.error, zipfile.BadZipFile) as exc:
        raise ImportProblem("The file is not a valid ZIP archive.") from exc
    if not end:
        raise ImportProblem("The file is not a valid ZIP archive.")
    if end[zipfile._ECD_ENTRIES_TOTAL] > MAX_ENTRIES or not 0 <= end[zipfile._ECD_SIZE] <= 16 * 1024**2:
        raise ImportProblem("The ZIP has too many entries or an oversized directory.")
    try:
        return zipfile.ZipFile(source)
    except (EOFError, UnicodeError, struct.error, zipfile.BadZipFile) as exc:
        raise ImportProblem("The file is not a valid ZIP archive.") from exc


def jpeg_entries(archive):
    entries = []
    expanded = 0
    members = archive.infolist()
    if len(members) > MAX_ENTRIES:
        raise ImportProblem("The ZIP has too many entries or an oversized directory.")
    for member in members:
        name = member.orig_filename
        path = PurePosixPath(name)
        mode = stat.S_IFMT(member.external_attr >> 16)
        if (
            re.search(r"[\\:\x00-\x1f\x7f]", name) or not path.name or path.is_absolute()
            or ".." in path.parts or mode not in (0, stat.S_IFDIR, stat.S_IFREG)
            or member.flag_bits & 1 or len(path.name) > 250
        ):
            raise ImportProblem(f"Unsafe or encrypted ZIP entry: {name[:250]!r}")
        if member.is_dir() or "__MACOSX" in path.parts or path.name.casefold() in {
            ".ds_store", "thumbs.db", "desktop.ini",
        } or path.name.startswith("._"):
            continue
        if path.suffix.casefold() not in {".jpg", ".jpeg"}:
            raise ImportProblem(f"Unsupported file in ZIP: {name[:250]!r}")
        if member.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise ImportProblem(f"Unsupported compression for ZIP entry: {name[:250]!r}")
        if not 0 < member.file_size <= MAX_MEMBER:
            raise ImportProblem(f"JPEG exceeds the size limit or is empty: {name[:250]!r}")
        expanded += member.file_size
        if expanded > MAX_EXPANDED:
            raise ImportProblem("The ZIP expands beyond 32 GiB.")
        entries.append(member)
    if not entries:
        raise ImportProblem("Choose a ZIP containing at least one JPEG.")
    return entries, expanded


def member_jpeg(archive, member):
    try:
        with archive.open(member) as file:
            raw = file.read(MAX_MEMBER + 1)
            if len(raw) != member.file_size or len(raw) > MAX_MEMBER:
                raise ImportProblem(f"Unexpected decompressed size: {member.filename[:250]!r}")
            return (io.BytesIO(raw), hashlib.sha256(raw).hexdigest())
    except (OSError, RuntimeError, EOFError, zlib.error, zipfile.BadZipFile) as exc:
        raise ImportProblem(f"Could not read ZIP entry: {member.filename[:250]!r}") from exc


def capture_time(stream, event_date):
    fallback = datetime.combine(event_date, time.min, timezone.utc)
    try:
        with Image.open(stream, formats=["JPEG"]) as image:
            exif = image.getexif()
            data = exif.get_ifd(34665)
            raw = data.get(36867) or exif.get(306)
            offset = data.get(36881) or "+00:00"
            if isinstance(raw, str) and isinstance(offset, str):
                captured = datetime.strptime(raw + offset, "%Y:%m:%d %H:%M:%S%z")
                if 1900 <= captured.year and captured <= datetime.now(timezone.utc) + timedelta(days=1):
                    return captured
    except (OSError, ValueError, TypeError, SyntaxError, struct.error, Image.DecompressionBombError):
        pass
    finally:
        stream.seek(0)
    return fallback


def render_capture(stream, ratio, overlay, filename):
    try:
        image = decode_jpeg(stream, preview_size=(1920, 1920))
    except (HTTPException, OSError, ValueError, SyntaxError, struct.error) as exc:
        raise ImportProblem(f"Invalid or oversized JPEG: {filename[:250]!r}") from exc
    finally:
        stream.seek(0)
    if ratio != "original":
        width, height = image.size
        numerator, denominator = map(int, ratio.split(":"))
        crop = min(width, max(1, height * numerator // denominator)), min(height, max(1, width * denominator // numerator))
        image = ImageOps.fit(image, crop, Image.Resampling.LANCZOS)
    image.thumbnail((1920, 1920), Image.Resampling.LANCZOS)
    if overlay:
        with Image.open(io.BytesIO(overlay)) as source:
            art = ImageOps.contain(source.convert("RGBA"), image.size, Image.Resampling.LANCZOS)
        background = image.convert("RGBA")
        background.alpha_composite(art, ((image.width - art.width) // 2, (image.height - art.height) // 2))
        image = background.convert("RGB")
    return image


def prepare_media(directory, stream, image, has_overlay):
    directory.mkdir()
    (directory / "original.jpg").write_bytes(stream.getbuffer())
    if has_overlay:
        image.save(directory / "overlay.jpg", "JPEG", quality=94, optimize=True)
    save_previews(image, directory)
    for file in directory.iterdir():
        with file.open("rb") as written:
            os.fsync(written.fileno())
    sync_directory(directory)
