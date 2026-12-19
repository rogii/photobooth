# Copyright (C) 2026 Jonas Brehmer

import fcntl
import json
from pathlib import Path
from subprocess import CompletedProcess
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile, ZipInfo

from setup import write_unit
from updater import Updater, extract_release, set_current, write_json


class UpdaterTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.previous = self.home / "baseline"
        self.previous.mkdir()
        self.candidate = self.home / "candidate"
        self.candidate.mkdir()
        write_json(self.candidate / "release.json", {"version": 1})
        self.origin = "https://gallery.example"
        self.job = {"id": str(uuid4()), "version": 1}
        write_json(self.home / "config.json", {"kind": "booth", "origin": self.origin, "token": "test"})
        self.updater = Updater(self.home)
        set_current(self.updater.link, self.previous)

    def test_setup_replaces_a_profile_symlink_without_writing_through_it(self):
        target = self.home / "other-file"
        target.write_text("original")
        profile = self.home / ".profile"
        profile.symlink_to(target)
        write_unit(profile, "new profile")
        self.assertEqual(target.read_text(), "original")
        self.assertEqual(profile.read_text(), "new profile")
        self.assertFalse(profile.is_symlink())

    def test_booth_uses_the_credential_for_its_pinned_origin(self):
        self.updater.config.pop("token")
        self.updater.config["baseline"] = str(self.previous)
        settings = {"upload_url": self.origin + "/api/uploads", "upload_token": "paired-booth"}
        write_json(self.previous / "config.json", settings)
        self.assertEqual(self.updater.gallery().headers, {
            "Authorization": "Bearer paired-booth", "X-Photobooth-Device": "booth",
        })
        settings.update(gallery_environment="dev", gallery_dev_token="paired-dev-booth")
        write_json(self.previous / "config.json", settings)
        self.assertIsNone(self.updater.gallery())
        self.updater.config["origin"] = "https://fotodev.partition.se"
        self.assertEqual(self.updater.gallery().headers["Authorization"], "Bearer paired-dev-booth")

    def test_tv_reads_the_paired_reporter_credential_as_the_kiosk_user(self):
        self.updater.config.pop("token")
        self.updater.kind = "tv"
        with patch("updater.subprocess.run", return_value=CompletedProcess([], 0, stdout=b"r" * 43)) as run:
            self.assertEqual(self.updater.gallery().headers, {
                "Authorization": "Bearer " + "r" * 43, "X-Photobooth-Device": "tv",
            })
        self.assertEqual(run.call_args.args[0][:4], ["/usr/sbin/runuser", "-u", "photobooth-tv", "--"])

    def test_waits_for_capture_before_switching_release(self):
        with (self.home / "capture.lock").open("a") as capture:
            fcntl.flock(capture, fcntl.LOCK_SH)
            with (patch("updater.Gallery.request", return_value={"job": self.job}),
                  patch.object(self.updater, "local_health", return_value={"origin": self.origin, "capture_guard": True}),
                  patch.object(self.updater, "stage", return_value=self.candidate),
                  patch.object(self.updater, "restart") as restart):
                self.updater.run()
                restart.assert_not_called()
        self.assertEqual(self.updater.link.resolve(), self.previous)
        self.assertEqual(self.updater.state, {"highest": 0})

    def test_rollback_after_unhealthy_release(self):
        with (patch("updater.Gallery.request", return_value={"job": self.job}),
              patch.object(self.updater, "local_health", return_value={"origin": self.origin, "capture_guard": True}),
              patch.object(self.updater, "stage", return_value=self.candidate),
              patch.object(self.updater, "healthy", side_effect=[False, True]),
              patch.object(self.updater, "restart") as restart,
              patch.object(self.updater, "progress", wraps=self.updater.progress) as progress):
            self.updater.run()
        self.assertEqual(restart.call_count, 2)
        self.assertEqual([call.args[0] for call in progress.call_args_list],
                         ["restarting", "rolling_back", "rolled_back"])
        self.assertEqual(self.updater.link.resolve(), self.previous)
        state = json.loads(self.updater.state_file.read_text())
        self.assertEqual(state["highest"], 1)
        self.assertEqual(state["result"]["state"], "rolled_back")
        self.assertNotIn("pending", state)

    def test_local_request_is_sent_once(self):
        marker = self.home / "local-update-request"
        marker.touch()
        with (patch("updater.Gallery.request", return_value={"job": None, "up_to_date": True}) as request,
              patch.object(self.updater, "local_health", return_value={"origin": self.origin, "capture_guard": True})):
            self.updater.run()
            self.assertTrue(request.call_args.kwargs["payload"]["request_latest"])
            self.assertFalse(marker.exists())
            self.assertEqual(json.loads((self.home / "progress.json").read_text())["phase"], "up_to_date")
            self.updater.run()
            self.assertNotIn("request_latest", request.call_args.kwargs["payload"])

    def test_rollback_health_allows_a_booth_environment_switch(self):
        write_json(self.updater.state_file, {
            "highest": 1, "pending": {"id": self.job["id"], "previous": str(self.previous)},
        })
        set_current(self.updater.link, self.candidate)
        updater = Updater(self.home)
        other = {"version": 0, "origin": "https://other.example", "capture_guard": True}
        with (patch.object(updater, "local_health", return_value=other),
              patch.object(updater, "restart"),
              patch("updater.subprocess.run", return_value=CompletedProcess([], 0, stdout="active\n")),
              patch("updater.time.sleep")):
            updater.run()
        self.assertEqual(updater.link.resolve(), self.previous)
        self.assertEqual(updater.state["result"]["state"], "rolled_back")

    def test_interrupted_activation_rolls_back_before_contacting_gallery(self):
        state = {"highest": 1, "pending": {"id": self.job["id"], "previous": str(self.previous)}}
        write_json(self.updater.state_file, state)
        set_current(self.updater.link, self.candidate)
        updater = Updater(self.home)
        with (patch("updater.Gallery.request", side_effect=OSError("Offline")),
              patch.object(updater, "restart"),
              patch.object(updater, "healthy", return_value=True),
              patch.object(updater, "local_health", return_value={"origin": self.origin, "capture_guard": True})):
            with self.assertRaisesRegex(OSError, "Offline"):
                updater.run()
        self.assertEqual(updater.link.resolve(), self.previous)
        self.assertEqual(updater.state["result"]["state"], "rolled_back")

    def test_rejects_traversal_and_cross_device_bundles(self):
        path = self.home / "release.zip"
        with ZipFile(path, "w") as archive:
            metadata = ZipInfo("release.json")
            metadata.external_attr = 0o100644 << 16
            archive.writestr(metadata, json.dumps({"kind": "tv", "version": 1}))
            entry = ZipInfo("../outside")
            entry.external_attr = 0o100644 << 16
            archive.writestr(entry, "file")
        destination = self.home / "unpacked"
        destination.mkdir()
        with self.assertRaisesRegex(ValueError, "does not match"):
            extract_release(path, destination, "booth", 1)
        with self.assertRaisesRegex(ValueError, "unsafe"):
            extract_release(path, destination, "tv", 1)
        self.assertFalse((self.home / "outside").exists())


if __name__ == "__main__":
    unittest.main()
