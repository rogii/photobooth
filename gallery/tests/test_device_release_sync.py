# Copyright (C) 2026 Jonas Brehmer

from datetime import datetime, timezone
import io
import json
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from device_release_sync import sync_device_releases


def candidate(channel, kind, version, *, draft=False, semver=None):
    bundle = f"{kind}-{version}.zip"
    return {
        "tag_name": f"device-{channel}-{kind}-{version}" + (f"-v{semver}" if semver else ""),
        "draft": draft,
        "published_at": "2026-12-19T13:00:00Z",
        "prerelease": channel == "dev",
        "assets": [{"name": name, "state": "uploaded"} for name in (bundle, f"{bundle}.sig")],
    }


class DeviceReleaseSyncTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=3072)

    def signed(self, kind, version, semver=None):
        stream = io.BytesIO()
        release = {"kind": kind, "version": version, "revision": "a" * 40}
        if semver is not None:
            release["semver"] = semver
        with ZipFile(stream, "w") as archive:
            archive.writestr("release.json", json.dumps(release))
        bundle = stream.getvalue()
        return bundle, self.key.sign(bundle, padding.PKCS1v15(), hashes.SHA256())

    def test_import_only_downloads_pending_releases_for_its_channel(self):
        connection, source, report = Mock(), Mock(), Mock()
        connection.execute.return_value = [{"kind": "booth", "version": 1, "complete": True}]
        source.releases.return_value = [
            candidate("production", "tv", 2),
            candidate("dev", "booth", 1),
            candidate("dev", "tv", 1, draft=True),
            candidate("dev", "tv", 3),
            candidate("dev", "tv", 3),
        ]
        bundle, signature = self.signed("tv", 3)
        source.download.side_effect = [bundle, signature]
        with patch("device_release_sync.store_release", return_value=True) as store:
            self.assertEqual(sync_device_releases(connection, source, "dev", self.key.public_key(), report), (1, 0))
            store.assert_called_once_with(connection, {
                "kind": "tv", "version": 3, "revision": "a" * 40,
            }, bundle, signature, released_at=datetime(2026, 12, 19, 13, tzinfo=timezone.utc),
                release_url=source.release_url.return_value)
        self.assertEqual([call.args[:2] for call in source.download.call_args_list], [
            ("device-dev-tv-3", "tv-3.zip"), ("device-dev-tv-3", "tv-3.zip.sig"),
        ])

    def test_invalid_signature_or_wrong_signed_version_does_not_block_a_valid_release(self):
        connection, source, report = Mock(), Mock(), Mock()
        connection.execute.return_value = []
        source.releases.return_value = [
            candidate("dev", "tv", 4), candidate("dev", "tv", 2), candidate("dev", "booth", 1),
        ]
        wrong_version = self.signed("tv", 1)
        valid = self.signed("booth", 1)
        source.download.side_effect = [wrong_version[0], b"bad", *wrong_version, *valid]
        with patch("device_release_sync.store_release", return_value=True) as store:
            self.assertEqual(sync_device_releases(connection, source, "dev", self.key.public_key(), report), (1, 2))
            store.assert_called_once_with(connection, {
                "kind": "booth", "version": 1, "revision": "a" * 40,
            }, *valid, released_at=datetime(2026, 12, 19, 13, tzinfo=timezone.utc),
                release_url=source.release_url.return_value)
        self.assertIn("Invalid release signature", report.call_args_list[0].args[0])
        self.assertIn("does not match", report.call_args_list[1].args[0])

    def test_import_requires_the_signed_semver_to_match_tag_and_channel(self):
        connection, source, report = Mock(), Mock(), Mock()
        connection.execute.return_value = []
        source.releases.return_value = [
            candidate("dev", "booth", 4, semver="1.1.0"),
            candidate("dev", "booth", 4, semver="01.1.0-rc.1"),
            candidate("dev", "booth", 4, semver="1.1.0-rc.1"),
            candidate("dev", "tv", 5, semver="2.0.0-beta.2"),
        ]
        source.download.side_effect = [
            *self.signed("booth", 4, "1.1.0-rc.2"),
            *self.signed("tv", 5, "2.0.0-beta.2"),
        ]
        with patch("device_release_sync.store_release", return_value=True) as store:
            self.assertEqual(sync_device_releases(connection, source, "dev", self.key.public_key(), report), (1, 3))
            self.assertEqual(store.call_args.args[1]["semver"], "2.0.0-beta.2")
        self.assertEqual(source.download.call_count, 4)

    def test_legacy_release_is_linked_using_the_verified_bundle_and_signature(self):
        connection, source, report = Mock(), Mock(), Mock()
        source.releases.return_value = [candidate("dev", "booth", 1)]
        source.release_url.return_value = "https://github.com/owner/repo/releases/tag/device-dev-booth-1"
        bundle, signature = self.signed("booth", 1)
        source.download.side_effect = [bundle, signature]
        connection.execute.side_effect = [[{"kind": "booth", "version": 1, "complete": False}], Mock()]
        with patch("device_release_sync.store_release") as insert:
            self.assertEqual(sync_device_releases(connection, source, "dev", self.key.public_key(), report), (0, 0))
            insert.assert_not_called()
        update = connection.execute.call_args
        self.assertIn("deleted_at IS NULL", update.args[0])
        self.assertIn("bundle = %s AND signature = %s", update.args[0])
        self.assertEqual(update.args[1], (
            datetime(2026, 12, 19, 13, tzinfo=timezone.utc), source.release_url.return_value,
            "booth", 1, bundle, signature,
        ))
