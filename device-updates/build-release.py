#!/usr/bin/env python3
# Copyright (C) 2026 Jonas Brehmer

"""Build a signed device bundle from a committed revision."""

import argparse
import io
import json
from pathlib import Path, PurePosixPath
import subprocess
import sys
import tarfile
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "gallery"))
from release_labels import valid_release_label

TV_FILES = {
    "kiosk.py", "local_player.py", "local_rotation.py", "network.py",
    "portal.py", "session.sh", "settings.py", "telemetry.py",
}

INSTALL_FILES = {
    "booth": (
        "photobooth/install.sh", "photobooth/install-service.sh", "photobooth/config.json",
        "photobooth/boot-splash",
    ),
    "tv": (
        "tv-display/install.sh", "tv-display/profile", "tv-display/apt-periodic.conf",
        "tv-display/labwc", "tv-display/systemd", "tv-display/photobooth-tv-power.sudoers",
    ),
}
PROVISIONING_FILES = ("device-updates/provision.py", "device-updates/setup.py", "device-updates/updater.py")


def git_archive(root, revision, paths):
    tree = subprocess.check_output(["git", "-C", root, "archive", revision, "--", *paths])
    return tarfile.open(fileobj=io.BytesIO(tree))


def add_member(bundle, archive, member, name):
    entry = ZipInfo(name)
    entry.external_attr = (0o100755 if member.mode & 0o111 else 0o100644) << 16
    bundle.writestr(entry, archive.extractfile(member).read(), compress_type=ZIP_DEFLATED)


def sign(bundle, key):
    signature = bundle.with_suffix(bundle.suffix + ".sig")
    with signature.open("xb") as stream:
        subprocess.run(["openssl", "dgst", "-sha256", "-sign", key, bundle], check=True, stdout=stream)


def build_installer(root, kind, output, key):
    # The provisioning tools come from the trusted workflow checkout even
    # when the requested application comes from an older commit.
    paths = (*INSTALL_FILES[kind], *PROVISIONING_FILES)
    with git_archive(root, "HEAD", paths) as archive, ZipFile(output, "x", ZIP_DEFLATED) as bundle:
        for member in archive:
            if member.isfile():
                add_member(bundle, archive, member, member.name)
    sign(output, key)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=("tv", "booth"))
    parser.add_argument("version", type=int, help="Increasing internal release sequence.")
    parser.add_argument("ref")
    parser.add_argument("private_key", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--installer", type=Path, help="Also build a signed Raspberry Pi setup archive.")
    parser.add_argument("--semver", help="Semantic version to include in the signed metadata.")
    parser.add_argument("--channel", choices=("production", "dev"), default="production")
    args = parser.parse_args()
    if not 1 <= args.version < 2**31:
        parser.error("Use a positive release number below 2147483648.")
    if args.semver is not None and not valid_release_label(args.semver, args.channel):
        parser.error("Use a SemVer prerelease for dev, or a stable SemVer for production.")
    root = ROOT
    revision = subprocess.check_output(
        ["git", "-C", root, "rev-parse", "--verify", "--end-of-options", args.ref + "^{commit}"], text=True,
    ).strip()
    if args.kind == "booth":
        # Dependencies and generated event fonts come from the initial local installation.
        paths = ["photobooth"]
    else:
        paths = [f"tv-display/{name}" for name in sorted(TV_FILES)]
        paths += [f"gallery/static/{name}" for name in ("tv-display.css", "tv-display.js", "tv-grid.js")]
        shared_schedule = "gallery/tv_schedule.py"
        if subprocess.check_output(["git", "-C", root, "ls-tree", revision, "--", shared_schedule]):
            paths.append(shared_schedule)
    meta = {"kind": args.kind, "version": args.version, "revision": revision}
    if args.semver is not None:
        meta["semver"] = args.semver
    with git_archive(root, revision, paths) as archive, ZipFile(args.output, "x", ZIP_DEFLATED) as bundle:
        metadata = ZipInfo("release.json")
        metadata.external_attr = 0o100644 << 16
        bundle.writestr(metadata, json.dumps(meta))
        for member in archive:
            if not member.isfile():
                continue
            path = PurePosixPath(member.name)
            if args.kind == "booth":
                relative = path.relative_to("photobooth")
                if relative.parts[0] in {"tests", "boot-splash"} or relative.name in {"config.json", "install.sh", "install-service.sh"}:
                    continue
            elif path.parent == PurePosixPath("gallery/static"):
                relative = PurePosixPath("player-static", path.name)
            else:
                relative = PurePosixPath(path.name)
            add_member(bundle, archive, member, relative.as_posix())
    sign(args.output, args.private_key)
    if args.installer:
        build_installer(root, args.kind, args.installer, args.private_key)
    print(f"{args.kind} release {args.semver or args.version} (sequence {args.version}) from {revision}")


if __name__ == "__main__":
    main()
