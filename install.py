#!/usr/bin/env python3
# Copyright (C) 2026 Jonas Brehmer

"""Install a signed Photobooth booth or TV release on Raspberry Pi OS."""

import argparse
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, Request
from zipfile import BadZipFile, ZipFile

REPO = "rogii/photobooth"
ORIGINS = {"production": "https://foto.partition.se", "dev": "https://fotodev.partition.se"}
HOSTS = {"api.github.com", "github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com"}
TAG_LABEL = r"[0-9]+\.[0-9]+\.[0-9]+[0-9A-Za-z.+-]*"
KEYS = {
    "production": """-----BEGIN PUBLIC KEY-----
MIIBojANBgkqhkiG9w0BAQEFAAOCAY8AMIIBigKCAYEA7CC++PsaIkh+j9b3T+dF
zDnue7DteLo69zzDIlYtxzFwpsfQO3CZjLPOj4DLJotGsnZCjNW/OdK7IHgGQS9M
trDftrZBmj4NgLBQzti9M3z2F0Adj37F8GswbNwXVS/iQz5/AgPofZFN0xQa5yWA
u+BXVnE5bUZg6Zdu8nCWCpFZx7+bblY7Tc2rIy6iaYlLJ1avTNfx2B7wTdtiP6HI
Pna/zcd7ryWbxT6EJxvOSHiv6TKO/M19JLiIU6yoehK5VwxlKIKhWPPhtcANqQnc
xhQjKigHzD8d95Gt+OxUCcxaY0uOxsJJ4DqKbUVOM69OKgy3NW9XuqxNfDLjoFb5
9sxlYjJJ4V1TH8Lw+wdyI7LK6nLRFXO9RjABejJMgwwxCKjc8CbiGpt+IZBsaPX5
vo3j23S6maizebvTKMEKybibGVYVDRCJuQ1RlbZqFsqbHTaFFF7hd4UXxzgMVbQ0
xeGtLyJBT73Ljd9nDuS3qumpYga6LUn4+mIeDs8eaU1NAgMBAAE=
-----END PUBLIC KEY-----""",
    "dev": """-----BEGIN PUBLIC KEY-----
MIIBojANBgkqhkiG9w0BAQEFAAOCAY8AMIIBigKCAYEArf9tLFlwVSrku0cuVjvR
WT4z32DGk0fiwdM55sndOdXJy9TFcVFxx7gE2V5IBF4t24X/6LT2so4u0svc8+2j
hiOTs4Qqc3nQg3Pz/Ikl33iXxRgH0eNA0Ecn+t4UGRWBb0msHmMLMxyBZRdNoa4v
0m5Ms1Yru/GcZB/7/vyFH2x/HHfj3tf3rhv7pxseFbMo/QSZn0LpsJcxC7GcZ4u/
c1NM4SScEXkmQXTmxNZNp/LLJnLmuzCEHS7KNV6O+6VUQJb3draYfl/bhEadLB+q
uWzVv11K91XYVyxtz9uBN2Wved8PVPfm7OKeRXEBreGf0LygiUhPkjC8jaESFWI2
PkkiL/fs5cCpbSOec7lRq4a6pg7NUvOR7dg8ftubh0+MWJMDhmGGvBpaE8LdsF8X
nhkkrnQbsMSTvuDRICmtRbSXX7rc+zToe7rRPfIQQQmOtWeAcICmq2KxWx9L2P+c
18DX5Wfujb0qNzR9UvsTPFZkOaLK3E5iPMMSlXN4FpvlAgMBAAE=
-----END PUBLIC KEY-----""",
}


class GitHubRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        address = urlsplit(newurl)
        if (address.scheme != "https" or address.hostname not in HOSTS
                or address.username is not None or address.port not in (443, None)):
            raise ValueError("Unexpected GitHub redirect.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(opener, url, limit):
    request = Request(url, headers={"User-Agent": "Photobooth-Installer"})
    with opener.open(request, timeout=30) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("GitHub response exceeds the download limit.")
    return data


def available_releases(opener, kind, channel):
    pattern = re.compile(rf"device-{channel}-{kind}-([1-9][0-9]{{0,9}})(?:-v({TAG_LABEL}))?")
    for page in range(1, 21):
        releases = json.loads(fetch(opener, f"https://api.github.com/repos/{REPO}/releases?per_page=50&page={page}",
                                    4 * 1024 * 1024))
        for release in releases:
            match = pattern.fullmatch(release["tag_name"])
            if (match and int(match[1]) < 2**31 and len(match[2] or "") <= 128
                    and not release["draft"] and release["prerelease"] == (channel == "dev")):
                yield int(match[1]), match[2], release["tag_name"], {
                    asset["name"] for asset in release["assets"] if asset["state"] == "uploaded"
                }
        if len(releases) < 50:
            return
    raise ValueError("Reached the GitHub release page limit.")


def choose_releases(releases, kind, version):
    releases = sorted(releases, key=lambda release: release[0], reverse=True)
    for number, label, tag, assets in releases:
        bundle = f"{kind}-{number}.zip"
        if {bundle, f"{bundle}.sig"} <= assets and (version == "latest" or version in (number, label)):
            break
    else:
        raise ValueError(f"No {kind} release matching {version} was found.")
    installer = f"{kind}-installer.zip"
    required = {installer, f"{installer}.sig"}
    installer_tag = tag if required <= assets else next(
        (candidate for _, _, candidate, names in releases if required <= names), None,
    )
    if installer_tag is None:
        raise ValueError(f"No signed {kind} installer is available in this channel yet.")
    return number, label, tag, bundle, installer_tag, installer


def download_signed(opener, folder, tag, filename, key):
    base = f"https://github.com/{REPO}/releases/download/{tag}/{filename}"
    bundle = folder / filename
    signature = folder / f"{filename}.sig"
    bundle.write_bytes(fetch(opener, base, 16 * 1024 * 1024))
    signature.write_bytes(fetch(opener, base + ".sig", 1024))
    subprocess.run(["openssl", "dgst", "-sha256", "-verify", key, "-signature", signature, bundle], check=True)
    return bundle, signature


def extract_installer(bundle, destination):
    with ZipFile(bundle) as archive:
        members = archive.infolist()
        if len(members) > 256 or sum(item.file_size for item in members) > 32 * 1024 * 1024:
            raise ValueError("Installer exceeds unpacked size limits.")
        for member in members:
            relative = PurePosixPath(member.filename)
            if (not relative.parts or relative.is_absolute() or ".." in relative.parts or "\\" in member.filename
                    or not stat.S_ISREG(member.external_attr >> 16)):
                raise ValueError("Installer contains an unsafe archive entry.")
            path = destination.joinpath(*relative.parts)
            path.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(member) as source, path.open("xb") as target:
                shutil.copyfileobj(source, target)
            path.chmod(0o755 if (member.external_attr >> 16) & 0o111 else 0o644)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", choices=("booth", "tv"), help="Choose the device type.")
    parser.add_argument("--channel", choices=ORIGINS, default="production")
    parser.add_argument("--version", default="latest", help="Semantic version, release sequence, or latest (default).")
    args = parser.parse_args()
    version = args.version
    if re.fullmatch(r"[1-9][0-9]{0,9}", version) and int(version) < 2**31:
        version = int(version)
    elif version != "latest" and (len(version) > 128 or not re.fullmatch(TAG_LABEL, version)):
        parser.error("Use a semantic version, a positive release sequence below 2147483648, or latest.")
    kind = args.device
    if not kind and sys.stdin.isatty():
        kind = input("Install a booth or tv? ").strip().lower()
    if kind not in ("booth", "tv"):
        parser.error("Choose --device booth or --device tv.")
    if kind == "booth" and os.geteuid() == 0:
        parser.error("Run the booth installer as its desktop user.")
    if kind == "tv" and os.geteuid() != 0:
        parser.error("Run the TV installer with sudo.")
    if not shutil.which("openssl"):
        parser.error("Install openssl on Raspberry Pi OS before running this script.")
    try:
        if b"Raspberry Pi" not in Path("/proc/device-tree/model").read_bytes():
            raise ValueError("Run this installer on the target Raspberry Pi.")
        opener = build_opener(GitHubRedirects())
        number, label, tag, filename, setup_tag, setup_name = choose_releases(
            available_releases(opener, kind, args.channel), kind, version,
        )
        with tempfile.TemporaryDirectory(prefix="photobooth-install-") as folder:
            work = Path(folder)
            key = work / "public.pem"
            key.write_text(KEYS[args.channel] + "\n")
            bundle, signature = download_signed(opener, work, tag, filename, key)
            with ZipFile(bundle) as archive:
                if archive.getinfo("release.json").file_size > 1024:
                    raise ValueError("Release metadata is too large.")
                release = json.loads(archive.read("release.json"))
                if (not isinstance(release, dict) or type(release.get("version")) is not int
                        or (release.get("kind"), release.get("version"), release.get("semver")) != (kind, number, label)):
                    raise ValueError("Signed release metadata does not match the GitHub release.")
            signed_setup, _ = download_signed(opener, work, setup_tag, setup_name, key)
            source = work / "setup"
            extract_installer(signed_setup, source)
            command = [sys.executable, source / "device-updates/provision.py", kind, args.channel,
                       ORIGINS[args.channel], str(number), bundle, signature, key]
            subprocess.run(command, check=True)
    except (OSError, ValueError, KeyError, BadZipFile, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Could not install Photobooth: {error}\n")


if __name__ == "__main__":
    main()
