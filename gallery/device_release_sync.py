# Copyright (C) 2026 Jonas Brehmer

"""Import signed device bundles from the configured public GitHub repository."""

from datetime import datetime
import http.client
import json
from pathlib import Path
import re
from urllib.parse import urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, Request
from zipfile import BadZipFile

import click
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from device_updates import MAX_RELEASE, read_release, store_release
from release_labels import valid_release_label

TAG = re.compile(r"device-(dev|production)-(booth|tv)-([1-9][0-9]{0,9})(?:-v([0-9A-Za-z.+-]{1,128}))?")
REPO = re.compile(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+")
PAGE_SIZE = 50
GITHUB_HOSTS = {"api.github.com", "github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com"}


class GitHubRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        address = urlsplit(newurl)
        if (address.scheme != "https" or address.hostname not in GITHUB_HOSTS
                or address.username is not None or address.port not in (443, None)):
            raise ValueError("Unexpected GitHub redirect.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class GitHubReleases:
    def __init__(self, repository):
        if not REPO.fullmatch(repository) or repository.rsplit("/", 1)[1] in (".", ".."):
            raise ValueError("Use a GitHub repository in owner/name form.")
        self.repository = repository
        self.opener = build_opener(GitHubRedirects())

    def fetch(self, url, limit, accept):
        request = Request(url, headers={"Accept": accept, "User-Agent": "Photobooth-Gallery"})
        with self.opener.open(request, timeout=15) as response:
            data = response.read(limit + 1)
        if len(data) > limit:
            raise ValueError("GitHub response exceeds the size limit.")
        return data

    def releases(self):
        for page in range(1, 101):
            url = f"https://api.github.com/repos/{self.repository}/releases?per_page={PAGE_SIZE}&page={page}"
            releases = json.loads(self.fetch(url, 4 * 1024 * 1024, "application/vnd.github+json"))
            if not isinstance(releases, list) or not all(isinstance(item, dict) for item in releases):
                raise ValueError("Invalid GitHub releases response.")
            yield from releases
            if len(releases) < PAGE_SIZE:
                return
        raise ValueError("Reached the GitHub release page limit.")

    def download(self, tag, filename, limit):
        url = f"https://github.com/{self.repository}/releases/download/{tag}/{filename}"
        return self.fetch(url, limit, "application/octet-stream")

    def release_url(self, tag):
        return f"https://github.com/{self.repository}/releases/tag/{tag}"


def sync_device_releases(connection, source, channel, key, report):
    # Deleted versions are complete too, so sync cannot restore their bundles.
    existing = {
        (row["kind"], row["version"]): row["complete"]
        for row in connection.execute(
            """SELECT kind, version, (deleted_at IS NOT NULL OR released_at IS NOT NULL) AS complete
               FROM device_releases""",
        )
    }
    imported = failed = 0
    for candidate in source.releases():
        tag = candidate.get("tag_name")
        match = TAG.fullmatch(tag) if isinstance(tag, str) else None
        if not match or match[1] != channel or candidate.get("draft") is not False:
            continue
        if candidate.get("prerelease") is not (channel == "dev"):
            continue
        kind, version, semver = match[2], int(match[3]), match[4]
        identity = kind, version
        if version >= 2**31 or existing.get(identity):
            continue
        filename = f"{kind}-{version}.zip"
        try:
            if semver is not None and not valid_release_label(semver, channel):
                raise ValueError("Invalid semantic version for this release channel.")
            published_at = candidate.get("published_at")
            if not isinstance(published_at, str):
                raise ValueError("GitHub release has no publication time.")
            released_at = datetime.fromisoformat(published_at.replace("Z", "+00:00"))
            if released_at.tzinfo is None:
                raise ValueError("GitHub publication time has no timezone.")
            assets = candidate.get("assets", [])
            if not isinstance(assets, list) or not all(isinstance(item, dict) for item in assets):
                raise ValueError("Invalid GitHub release assets.")
            uploaded = {item.get("name") for item in assets if item.get("state") == "uploaded"}
            if not {filename, f"{filename}.sig"} <= uploaded:
                raise ValueError("Release bundle or signature is missing.")
            bundle = source.download(tag, filename, MAX_RELEASE)
            signed = source.download(tag, f"{filename}.sig", 1024)
            release = read_release(bundle, signed, key)
            if (release["kind"], release["version"], release.get("semver")) != (kind, version, semver):
                raise ValueError("Signed release metadata does not match the GitHub tag.")
        except InvalidSignature:
            report(f"{tag}: Invalid release signature.")
            failed += 1
            continue
        except (OSError, http.client.HTTPException, BadZipFile, KeyError, TypeError, ValueError) as exc:
            report(f"{tag}: {exc}")
            failed += 1
            continue
        release_url = source.release_url(tag)
        if identity in existing:
            # Attach provenance to a manually published or legacy release only if
            # GitHub serves the exact bundle and signature Gallery already has.
            linked = connection.execute(
                """UPDATE device_releases SET released_at = %s, release_url = %s
                   WHERE kind = %s AND version = %s AND deleted_at IS NULL
                     AND bundle = %s AND signature = %s RETURNING version""",
                (released_at, release_url, kind, version, bundle, signed),
            ).fetchone()
            if not linked:
                report(f"{tag}: The verified GitHub assets could not be linked to the stored release.")
                failed += 1
                continue
            report(f"Linked {kind} release {version} to GitHub.")
        elif store_release(connection, release, bundle, signed, released_at=released_at, release_url=release_url):
            report(f"Imported {kind} release {semver or version} ({release['revision']}).")
            imported += 1
        else:
            # A concurrent publisher may have inserted this exact sequence.
            if not connection.execute(
                "SELECT 1 FROM device_releases WHERE kind = %s AND version = %s", identity,
            ).fetchone():
                report(f"{tag}: This semantic version is already assigned to another release.")
                failed += 1
            continue
        existing[identity] = True
    return imported, failed


def register_device_release_sync(app, database):
    @app.cli.command("sync-device-releases")
    @click.option("--repo", envvar="GALLERY_DEVICE_RELEASE_REPO", required=True)
    @click.option("--channel", envvar="GALLERY_DEVICE_RELEASE_CHANNEL",
                  type=click.Choice(["dev", "production"]), required=True)
    @click.option("--public-key", envvar="GALLERY_DEVICE_RELEASE_PUBLIC_KEY",
                  type=click.Path(exists=True, dir_okay=False, path_type=Path), required=True)
    def sync(repo, channel, public_key):
        try:
            source = GitHubReleases(repo)
            key = serialization.load_pem_public_key(public_key.read_bytes())
            if not isinstance(key, rsa.RSAPublicKey) or key.key_size < 3072:
                raise ValueError("Use an RSA release key of at least 3072 bits.")
            imported, failed = sync_device_releases(database(), source, channel, key, click.echo)
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise click.ClickException(f"Could not sync GitHub device releases: {exc}") from exc
        click.echo(f"Imported {imported} device releases.")
        if failed:
            raise click.ClickException(f"{failed} GitHub device releases could not be imported.")
