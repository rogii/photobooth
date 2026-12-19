# Copyright (C) 2026 Jonas Brehmer

import json
from pathlib import Path
from subprocess import CompletedProcess
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile, ZipInfo

import install
import provision


class InstallerTests(unittest.TestCase):
    def test_selects_highest_version_and_uses_setup_for_an_older_release(self):
        releases = [
            (1, None, "old", {"booth-1.zip", "booth-1.zip.sig"}),
            (3, "1.1.0", "new", {"booth-3.zip", "booth-3.zip.sig", "booth-installer.zip", "booth-installer.zip.sig"}),
            (2, "1.0.0", "middle", {"booth-2.zip", "booth-2.zip.sig"}),
        ]
        self.assertEqual(install.choose_releases(releases, "booth", "latest"),
                         (3, "1.1.0", "new", "booth-3.zip", "new", "booth-installer.zip"))
        self.assertEqual(install.choose_releases(releases, "booth", 1),
                         (1, None, "old", "booth-1.zip", "new", "booth-installer.zip"))
        self.assertEqual(install.choose_releases(releases, "booth", "1.0.0"),
                         (2, "1.0.0", "middle", "booth-2.zip", "new", "booth-installer.zip"))

    def test_lists_only_published_releases_for_the_device_and_channel(self):
        def release(tag, *, draft=False, prerelease=False):
            return {"tag_name": tag, "draft": draft, "prerelease": prerelease,
                    "assets": [{"name": "booth-1.zip", "state": "uploaded"}]}
        listing = [
            release("device-production-booth-1"),
            release("device-production-booth-2", draft=True),
            release("device-production-tv-1"),
            release("device-dev-booth-1-v1.2.0-rc.1", prerelease=True),
        ]
        with patch("install.fetch", return_value=json.dumps(listing).encode()):
            self.assertEqual(list(install.available_releases(None, "booth", "production")),
                             [(1, None, "device-production-booth-1", {"booth-1.zip"})])
            self.assertEqual(list(install.available_releases(None, "booth", "dev")),
                             [(1, "1.2.0-rc.1", "device-dev-booth-1-v1.2.0-rc.1", {"booth-1.zip"})])

    def test_rejects_an_installer_archive_entry_outside_the_target(self):
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            bundle = folder / "test.zip"
            member = ZipInfo("../outside")
            member.external_attr = 0o100644 << 16
            with ZipFile(bundle, "x") as archive:
                archive.writestr(member, b"example")
            with self.assertRaisesRegex(ValueError, "unsafe"):
                install.extract_installer(bundle, folder / "setup")
            self.assertFalse((folder / "outside").exists())

    def test_preserves_booth_configuration_from_the_existing_gallery(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            before, after = root / "old", root / "new"
            before.mkdir()
            after.mkdir()
            existing = {"upload_url": "https://gallery.example/api/uploads", "upload_token": "paired", "language": "sv"}
            (before / "config.json").write_text(json.dumps(existing))
            with patch("provision.subprocess.run", return_value=CompletedProcess([], 0, stdout=str(before))):
                provision.booth_config(after, "https://gallery.example", "production")
            settings = json.loads((after / "config.json").read_text())
            self.assertEqual(settings, {**existing, "gallery_environment": "production"})
