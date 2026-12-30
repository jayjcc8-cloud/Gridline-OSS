import json
import subprocess
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from deploy.verify_mac_backup import publish, snapshots
from src import cloud_backup
from src.versions import fingerprint


class BackupTransfer(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.archive = root / ("a" * 64)
        self.archive.mkdir()
        (self.archive / "manifest.json").write_text('{"captured_at":"2026-12-29T04:20:00+00:00"}')
        self.status = root / "backup.json"
        self.status.write_text("previous")
        self.enterContext(patch.object(cloud_backup, "STATUS", self.status))
        self.enterContext(patch.object(cloud_backup.primary, "local_business", return_value=True))
        self.enterContext(patch.object(cloud_backup.primary, "CONFIG", {
            "host": "paired", "key": "private-key-path", "machine_sha256": "b" * 64}))
        self.remote = self.enterContext(patch.object(cloud_backup.primary, "run"))
        self.transfer = self.enterContext(patch.object(cloud_backup.subprocess, "run"))
        self.enterContext(patch("time.sleep"))
        self.timeout = subprocess.CompletedProcess([], 255, stderr=b"Timeout, server paired not responding.")

    def test_interrupted_transfer_reuses_snapshot_then_verifies_once(self):
        self.transfer.side_effect = [self.timeout, subprocess.CompletedProcess([], 0)]
        cloud_backup.upload(self.archive)
        first, second = self.transfer.call_args_list
        self.assertEqual(first, second)
        self.assertIn(str(self.archive) + "/", first.args[0])
        self.assertNotIn("--inplace", first.args[0])
        self.assertEqual(self.remote.call_count, 2)
        self.assertEqual(self.remote.call_args.args[-1], self.archive.name)
        self.assertEqual(json.loads(self.status.read_text())["identifier"], self.archive.name)

    def test_connection_reset_during_lookup_retries_before_transferring(self):
        def remote(*args, **streams):
            if self.remote.call_count == 1:
                streams["stderr"].write(b"kex_exchange_identification: Connection reset by peer")
                raise RuntimeError("SSH failed")
            if "stdout" in streams:
                streams["stdout"].write(b"c" * 64)

        self.remote.side_effect = remote
        self.transfer.return_value = subprocess.CompletedProcess([], 0)
        cloud_backup.upload(self.archive)
        self.assertEqual(self.remote.call_count, 3)
        self.transfer.assert_called_once()
        self.assertIn("--link-dest=" + cloud_backup.REMOTE + "/" + "c" * 64, self.transfer.call_args.args[0])

    def test_unclassified_lookup_failure_does_not_retry(self):
        self.remote.side_effect = RuntimeError("SSH failed")
        with self.assertRaisesRegex(RuntimeError, "SSH failed"):
            cloud_backup.upload(self.archive)
        self.remote.assert_called_once()
        self.transfer.assert_not_called()
        self.assertEqual(self.status.read_text(), "previous")

    def test_exhaustion_or_auth_failure_preserves_receipt_without_publishing(self):
        denied = subprocess.CompletedProcess([], 255, stderr=b"Permission denied (publickey).")
        for result, expected in ((self.timeout, 3), (denied, 1)):
            with self.subTest(result=result):
                self.remote.reset_mock()
                self.transfer.reset_mock()
                self.transfer.return_value = result
                with self.assertRaisesRegex(RuntimeError, "255") as error:
                    cloud_backup.upload(self.archive)
                self.assertNotIn("private-key-path", str(error.exception))
                self.assertNotIn("paired", str(error.exception))
                self.assertEqual(self.transfer.call_count, expected)
                self.remote.assert_called_once()
                self.assertEqual(self.status.read_text(), "previous")

    def test_failed_verification_is_never_retried_as_a_transfer(self):
        self.transfer.return_value = subprocess.CompletedProcess([], 0)
        self.remote.side_effect = [None, RuntimeError("verification failed")]
        with self.assertRaisesRegex(RuntimeError, "verification failed"):
            cloud_backup.upload(self.archive)
        self.transfer.assert_called_once()
        self.assertEqual(self.remote.call_count, 2)
        self.assertEqual(self.status.read_text(), "previous")


class BackupPublication(TestCase):
    def test_only_a_verified_snapshot_captured_less_than_six_hours_ago_skips_backup(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        status = root / "backup.json"
        self.enterContext(patch.object(cloud_backup, "STATUS", status))
        self.enterContext(patch.object(cloud_backup, "runtime"))
        self.enterContext(patch.object(cloud_backup, "os"))
        self.enterContext(patch.object(cloud_backup.primary, "DIRECTORY", root))
        self.enterContext(patch.object(cloud_backup.primary, "local_business", return_value=True))
        self.enterContext(patch.object(cloud_backup, "local_connection", return_value="unused"))
        create = self.enterContext(patch.object(cloud_backup.recovery, "create", return_value="a" * 64))
        upload = self.enterContext(patch.object(cloud_backup, "upload"))
        clock = self.enterContext(patch.object(cloud_backup, "datetime", wraps=datetime))
        clock.now.return_value = datetime(2026, 12, 26, 12, tzinfo=UTC)
        self.enterContext(patch("builtins.print"))
        recent = {"identifier": "b" * 64, "captured_at": "2026-12-26T14:00:01+08:00",
                  "verified_at": "2026-12-26T11:00:00+00:00"}
        status.write_text(json.dumps(recent))
        cloud_backup.main()
        create.assert_not_called()
        upload.assert_not_called()
        for invalid in (
            None, "{", "null", {}, {"captured_at": recent["captured_at"]},
            dict(recent, identifier="invalid"), dict(recent, verified_at=None),
            dict(recent, captured_at="2026-12-26T06:00:00+00:00"),
            dict(recent, captured_at="2026-12-26T06:00:01"),
            dict(recent, verified_at="2026-12-26T06:00:00+00:00"),
            dict(recent, verified_at="2026-12-26T12:00:01+00:00"),
        ):
            with self.subTest(receipt=invalid):
                create.reset_mock()
                upload.reset_mock()
                if invalid is None:
                    status.unlink()
                else:
                    status.write_text(invalid if isinstance(invalid, str) else json.dumps(invalid))
                cloud_backup.main()
                create.assert_called_once()
                upload.assert_called_once_with(create.call_args.kwargs["directory"] / create.return_value)

    def test_partial_transfer_keeps_previous_point_and_retries_safely(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        incoming = root / ".incoming"
        payload = incoming / "payload"

        def stage(data):
            payload.mkdir(parents=True)
            manifest = {"files": {"database.dump": sha256(data).hexdigest()}}
            (incoming / "manifest.json").write_text(json.dumps(manifest))
            (payload / "database.dump").write_bytes(data)
            return fingerprint(manifest)

        first = root / stage(b"db 0")
        publish(root, first.name)
        key = stage(b"db 1")
        (payload / "database.dump").write_bytes(b"partial")
        with self.assertRaisesRegex(ValueError, "指纹"):
            publish(root, key)
        self.assertEqual(snapshots(root), [first])
        self.assertEqual((first / "payload/database.dump").read_bytes(), b"db 0")
        (payload / "database.dump").write_bytes(b"db 1")
        publish(root, key)
        self.assertEqual(len(snapshots(root)), 2)
        self.assertEqual((root / key / "payload/database.dump").read_bytes(), b"db 1")
