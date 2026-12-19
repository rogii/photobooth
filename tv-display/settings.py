# Copyright (C) 2026 Jonas Brehmer

"""Read and update the TV's Gallery address."""

import json
from pathlib import Path
import tempfile
from urllib.parse import urlsplit

STATE_CONFIG = Path("/var/lib/photobooth-tv-portal/gallery-url")
LEGACY_CONFIG = Path("/etc/photobooth-tv/gallery-url")
URL_ERROR = "Enter an HTTPS Gallery address, such as https://gallery.example.com."
MAX_URL_LENGTH = 512
GALLERY_CHECK_INTERVAL = 30
RELEASE_FILE = Path(__file__).resolve().with_name("release.json")
RELEASE = json.loads(RELEASE_FILE.read_text()) if RELEASE_FILE.exists() else {}
RELEASE_VERSION = RELEASE.get("version", 0)
RELEASE_LABEL = RELEASE.get("semver") or (str(RELEASE_VERSION) if RELEASE_VERSION else None)


def gallery_urls(value):
    value = value.strip()
    if (len(value) > MAX_URL_LENGTH or any(character.isspace() or ord(character) < 32 for character in value)
            or any(character in value for character in "\\?#")):
        raise ValueError(URL_ERROR)
    try:
        parts = urlsplit(value)
        parts.port  # Reject malformed or out-of-range ports.
        if (parts.scheme != "https" or not parts.hostname or parts.username is not None
                or parts.path not in ("", "/", "/tv", "/tv/")):
            raise ValueError
    except ValueError:
        raise ValueError(URL_ERROR) from None
    return parts._replace(path="/tv").geturl(), parts._replace(path="/healthz").geturl()


def read_gallery_urls():
    for path in (STATE_CONFIG, LEGACY_CONFIG):
        try:
            return gallery_urls(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            return None
    return None


def save_gallery_url(value):
    player_url, _ = gallery_urls(value)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=STATE_CONFIG.parent, delete=False) as handle:
        temporary_path = Path(handle.name)
        try:
            handle.write(player_url + "\n")
            handle.close()
            temporary_path.replace(STATE_CONFIG)
        finally:
            temporary_path.unlink(missing_ok=True)


if __name__ == "__main__":
    import sys

    save_gallery_url(sys.argv[1])
