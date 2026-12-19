import io
import json
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from device_release_sync import sync_device_releases


def candidate(channel, kind, version, *, draft=False):
    bundle = f"{kind}-{version}.zip"
    return {
        "tag_name": f"device-{channel}-{kind}-{version}",
        "draft": draft,
        "prerelease": channel == "dev",
        "assets": [{"name": name, "state": "uploaded"} for name in (bundle, f"{bundle}.sig")],
    }


class DeviceReleaseSyncTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=3072)

    def signed(self, kind, version):
        stream = io.BytesIO()
        with ZipFile(stream, "w") as archive:
            archive.writestr("release.json", json.dumps({
                "kind": kind, "version": version, "revision": "a" * 40,
            }))
        bundle = stream.getvalue()
        return bundle, self.key.sign(bundle, padding.PKCS1v15(), hashes.SHA256())

    def test_import_only_downloads_unpublished_releases_for_its_channel(self):
        connection, source, report = Mock(), Mock(), Mock()
        connection.execute.return_value = [{"kind": "booth", "version": 1}]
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
            }, bundle, signature)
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
            }, *valid)
        self.assertIn("Invalid release signature", report.call_args_list[0].args[0])
        self.assertIn("does not match", report.call_args_list[1].args[0])
