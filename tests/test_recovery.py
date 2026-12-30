"""Back up and really restore a synthetic workbook and decision history in isolated databases."""

import fcntl
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from deploy.verify_mac_backup import verify as verify_transfer
from src import recovery, recovery_files
from src.forecast import gd_inference, gd_metering
from src.markets.hainan import sync
from src.versions import fingerprint
from tests.daily_fixture import DailyArchiveFixture
from tests.test_hainan_sync import HainanArchiveFixture


class SourceRevision(TestCase):
    def test_read_only_runtime_rejects_capture_and_restore_before_staging(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        with patch("src.runtime.runtime", mirror=True), patch.object(psycopg, "connect") as connect:
            with self.assertRaisesRegex(RuntimeError, "只读"):
                recovery.create(root, "unused", directory=root)
            with self.assertRaisesRegex(RuntimeError, "只读"):
                recovery.capture(root, "unused", root / "mirror")
            with self.assertRaisesRegex(RuntimeError, "只读"):
                recovery.restore(root, "unused", "a" * 64)
            connect.assert_not_called()
        self.assertEqual(list(root.iterdir()), [])

    def test_export_uses_published_revision_or_unknown_without_searching_parent_checkouts(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        revision = root / "REVISION"
        with patch.object(recovery.subprocess, "check_output") as git:
            self.assertIsNone(recovery._revision(root))
            revision.write_text("ab" * 20 + "\n")
            self.assertEqual(recovery._revision(root), "ab" * 20)
            revision.write_text("main")
            with self.assertRaisesRegex(ValueError, "格式"):
                recovery._revision(root)
            revision.unlink()
            revision.symlink_to(root / "elsewhere")
            with self.assertRaisesRegex(ValueError, "符号链接"):
                recovery._revision(root)
            git.assert_not_called()


class RecoveryPoint(HainanArchiveFixture):
    def setUp(self):
        super().setUp()
        self.local = self.workspace / ".local"
        self.local.mkdir()
        (self.local / "db-password").write_text("secret")
        (self.local / "automation-root").write_text("must never travel")
        with psycopg.connect(self.dsn) as connection:
            connection.execute("CREATE TABLE adoptions (id int PRIMARY KEY, note text)")
            connection.execute("INSERT INTO adoptions VALUES (1, 'original')")

    def _install_blend(self):
        model = self.local / gd_inference.MODEL
        model.mkdir(parents=True)
        (model.parent / "settings.json").write_text('{"guangdong_hour_blend_from":"2026-12-30"}')
        (model / "trained.bin").write_bytes(b"sealed")
        (model / "metering.json").write_text("[]")
        manifest = model / "release.json"
        manifest.write_text(json.dumps(recovery.inventory(model)))
        start = self.local / gd_metering.START_FILE
        start.write_text("{}")
        cpu = self.local / gd_inference.CPU
        ext = self.local / gd_inference.EXTENSIONS
        for path in (ext / "typing_extensions.py", cpu / "threadpoolctl.py",
                     cpu / "numpy/.dylibs/lib.dylib", cpu / "sklearn/utils/_repr_html/estimator.css"):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"fixture")
        runtime = {str(p.relative_to(self.local)): recovery_files.digest(p)
                   for base in (cpu, ext) for p in base.rglob("*") if p.is_file()}
        self.enterContext(patch.object(gd_inference, "RELEASE", recovery_files.digest(manifest)))
        self.enterContext(patch.object(gd_metering, "PLAN", recovery_files.digest(model / "metering.json")))
        self.enterContext(patch.object(gd_metering, "START_DIGEST", recovery_files.digest(start)))
        self.enterContext(patch.object(recovery_files, "GD_RUNTIME", fingerprint(runtime)))
        return model, start, cpu

    def test_sealed_blend_restores_without_daily_and_never_enters_mirror(self):
        model, start, cpu = self._install_blend()
        (model / "notes.txt").write_text("unrelated")
        (cpu / "other.py").write_text("unrelated")
        with patch.object(gd_inference, "load_model", side_effect=AssertionError):
            key = recovery.create(self.workspace, self.dsn)
            verify_transfer(self.local / "backups" / key, key)
            recovery.capture(self.workspace, self.dsn, self.workspace / "mirror")
            self.assertEqual(recovery.restore(self.workspace, self.dsn, key)["sources"], {"hainan": 1})
        files = self.local / "backups" / key / "payload/files"
        for path in (model / "trained.bin", model / "release.json", start, cpu / "numpy/.dylibs/lib.dylib",
                     cpu / "sklearn/utils/_repr_html/estimator.css"):
            name = path.relative_to(self.workspace)
            self.assertEqual((files / name).read_bytes(), path.read_bytes())
            self.assertEqual((files / name).stat().st_mode & 0o777, 0o600)
            self.assertFalse((self.workspace / "mirror/files" / name).exists())
        for path in (model / "notes.txt", cpu / "other.py"):
            self.assertFalse((files / path.relative_to(self.workspace)).exists())

    def test_invalid_blend_cannot_publish_a_partial_point(self):
        model, start, cpu = self._install_blend()
        for path in (model / "trained.bin", model / "release.json", start, cpu / "threadpoolctl.py"):
            with self.subTest(path=path.name):
                original = path.read_bytes()
                path.write_bytes(b"changed")
                with self.assertRaises(ValueError):
                    recovery.create(self.workspace, self.dsn)
                path.unlink()
                path.symlink_to(self.local / "db-password")
                with self.assertRaises(ValueError):
                    recovery.create(self.workspace, self.dsn)
                path.unlink()
                path.write_bytes(original)
        (model / "unknown.py").touch()
        with self.assertRaisesRegex(ValueError, "未登记"):
            recovery.create(self.workspace, self.dsn)
        shutil.rmtree(model)
        start.unlink()
        with self.assertRaisesRegex(ValueError, "清单缺失"):
            recovery.create(self.workspace, self.dsn)
        self.assertFalse(list((self.local / "backups").iterdir()))

    def test_concurrent_decision_does_not_enter_dump_and_restore_never_overwrites(self):
        original = recovery.copy_business_files

        def concurrent_write(root, target, **kwargs):
            with psycopg.connect(self.dsn) as conn:
                conn.execute("UPDATE adoptions SET note='later'")
            original(root, target, **kwargs)

        with patch.object(recovery, "copy_business_files", concurrent_write):
            key = recovery.create(self.workspace, self.dsn)
        archive = self.local / "backups" / key
        self.assertFalse(list(archive.rglob("db-password")))
        self.assertFalse(list(archive.rglob("automation-root")))
        manifest = json.loads((archive / "manifest.json").read_text())
        self.assertEqual(manifest["tables"]["public.adoptions"]["rows"], 1)
        self.assertEqual(manifest["sources"], {"hainan": 1})
        self.path.unlink()
        restored = recovery.restore(self.workspace, self.dsn, key, keep=True)
        name = restored["database"]
        self.assertTrue(name.startswith("recovery_"))
        with psycopg.connect(make_conninfo(self.dsn, dbname="postgres"), autocommit=True) as admin:
            try:
                with psycopg.connect(make_conninfo(self.dsn, dbname=name)) as conn:
                    self.assertEqual(conn.execute("SELECT note FROM adoptions").fetchone()[0], "original")
                with psycopg.connect(self.dsn) as conn:
                    self.assertEqual(conn.execute("SELECT note FROM adoptions").fetchone()[0], "later")
                copy = Path(restored["files"]) / self.path.relative_to(self.workspace)
                self.assertEqual(json.loads(copy.read_text()), self.original)
                self.assertFalse(self.path.exists())
            finally:
                admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))

    def test_mismatched_table_digest_rejects_same_size_mutation_and_drops_scratch_db(self):
        key = recovery.create(self.workspace, self.dsn)
        archive = self.local / "backups" / key
        expected = json.loads((archive / "manifest.json").read_text())
        expected["tables"]["public.adoptions"]["sha256"] = "0" * 64
        changed = fingerprint(expected)
        (archive / "manifest.json").write_text(json.dumps(expected))
        archive.rename(archive.parent / changed)
        with patch.object(recovery, "uuid4") as token:
            token.return_value.hex = key[:32]
            with self.assertRaisesRegex(ValueError, "public.adoptions"):
                recovery.restore(self.workspace, self.dsn, changed, keep=True)
        with psycopg.connect(self.dsn) as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM pg_database WHERE datname=%s",
                                           ("recovery_" + key[:32],)).fetchone())
        self.assertFalse(list((self.local / "restores").iterdir()))

    def test_missing_or_modified_original_aborts_before_publishing(self):
        original = next(self.root.rglob("*.xlsx"))
        original.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "原件指纹"):
            recovery.create(self.workspace, self.dsn)
        original.unlink()
        with self.assertRaisesRegex(ValueError, "原件未找到"):
            recovery.create(self.workspace, self.dsn)
        self.assertFalse(list((self.local / "backups").iterdir()))

    def test_partial_update_and_symlinks_block_backup(self):
        pending = self.root.parent / "weather/.pending-weather"
        pending.mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "未完成"):
            recovery.create(self.workspace, self.dsn)
        pending.rmdir()
        (self.root / "link").symlink_to(self.local / "db-password")
        with self.assertRaisesRegex(ValueError, "符号链接"):
            recovery.create(self.workspace, self.dsn)

    def test_unchanged_row_count_cannot_hide_edits_or_empty_table_schema_changes(self):
        with psycopg.connect(self.dsn) as conn:
            conn.execute("CREATE TABLE plans (id int)")
            before = recovery.table_manifest(conn)
            conn.execute("UPDATE adoptions SET note='changed'")
            conn.execute("ALTER TABLE plans ADD COLUMN detail text")
            after = recovery.table_manifest(conn)
        self.assertNotEqual(before["public.adoptions"]["sha256"], after["public.adoptions"]["sha256"])
        self.assertNotEqual(before["public.plans"]["columns"], after["public.plans"]["columns"])
        self.assertEqual(before["public.plans"]["rows"], 0)

    def test_verify_rejects_corrupt_dump_before_restore(self):
        key = recovery.create(self.workspace, self.dsn)
        result = recovery.restore(self.workspace, self.dsn, key)
        self.assertEqual(result["sources"], {"hainan": 1})
        self.assertFalse(list((self.local / "restores").iterdir()))
        dump = self.local / "backups" / key / "payload/database.dump"
        dump.write_bytes(b"truncated")
        with patch.object(recovery, "fresh_database") as fresh, self.assertRaisesRegex(ValueError, "指纹"):
            recovery.restore(self.workspace, self.dsn, key)
        fresh.assert_not_called()

    def test_older_point_without_daily_or_business_input_receipts_still_restores(self):
        key = recovery.create(self.workspace, self.dsn)
        archive = self.local / "backups" / key
        manifest = json.loads((archive / "manifest.json").read_text())
        (archive / "payload/business-inputs.json").unlink()
        manifest["format"] = 1
        del manifest["files"]["business-inputs.json"]
        (archive / "manifest.json").write_text(json.dumps(manifest))
        legacy = fingerprint(manifest)
        archive.rename(archive.with_name(legacy))
        result = recovery.restore(self.workspace, self.dsn, legacy)
        self.assertEqual(result.keys(), {"captured_at", "tables", "sources"})


class DailyRecovery(DailyArchiveFixture):
    def setUp(self):
        super().setUp()
        self.bundle, result = self.deliver("2026-12-06", "2026-12-07")
        self.assertEqual((result["status"], result["errors"]), ("incomplete", []))

    def test_restore_from_saved_originals_at_older_revision_and_keep_private(self):
        self.write_day("2026-12-02", "B")
        sync.sync(self.root, self.dsn)
        (self.bundle / ".DS_Store").write_text("hidden")
        (self.bundle.parent / "tmp-partial").mkdir()
        (self.bundle.parent / "tmp-partial/secret").write_text("skipped")
        shutil.copytree(self.bundle, self.local / "daily-pilot/deliveries" / self.bundle.name)
        key = recovery.create(self.workspace, self.dsn)
        files = self.local / "backups" / key / "payload/files"
        verify_transfer(self.local / "backups" / key, key)
        saved = files / self.bundle.relative_to(self.workspace)
        self.assertFalse((files / ".local/daily-pilot").exists())
        self.assertEqual(list(saved.parent.iterdir()), [saved])
        self.assertFalse((saved / ".DS_Store").exists())
        for item in [saved.parent, saved, *saved.iterdir()]:
            self.assertEqual(item.stat().st_mode & 0o777, 0o700 if item.is_dir() else 0o600)
            item.chmod(0o755 if item.is_dir() else 0o644)
        shutil.rmtree(self.bundle)
        shutil.rmtree(self.root)
        result = recovery.restore(self.workspace, self.dsn, key, keep=True)
        with psycopg.connect(make_conninfo(self.dsn, dbname="postgres"), autocommit=True) as admin:
            try:
                self.assertEqual(result["sources"], {"hainan": 2})
                self.assertEqual(result["daily"], {"incomplete": 1})
                restored = Path(result["files"]) / saved.relative_to(files)
                self.assertEqual(recovery.inventory(restored), recovery.inventory(saved))
                for item in [restored.parent, restored, *restored.iterdir()]:
                    self.assertEqual(item.stat().st_mode & 0o777, 0o700 if item.is_dir() else 0o600)
            finally:
                admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(result["database"])))

    def test_board_originals_and_confirmations_are_private_and_bound_to_archive(self):
        home = self.local / "daily-reports"
        board = home / "board/hainan"
        board.mkdir(parents=True)
        sheet = board / "2026-12-06.json"
        note = board / ("2026-12-06-review-" + "a"*64 + ".json")
        for path in (sheet, note, board / "unrelated.json"):
            path.write_text('{"text":"已核对"}')
        folder = home / self.bundle.name
        edition = folder / ("a"*20)
        edition.mkdir(parents=True)
        draft = dict(archive=self.bundle.name)
        analysis = folder / "analysis.json"
        analysis.write_text(json.dumps(draft))
        for kind in ("预测", "复盘"):
            (edition / f"海南{kind}日报_2026-12-06.png").write_bytes(b"fixture")
        from src.daily_archive import hashes
        (edition / "manifest.json").write_text(json.dumps(dict(draft=draft, files=hashes(edition))))
        (folder / "preview-test").mkdir()
        key = recovery.create(self.workspace, self.dsn)
        files = self.local / "backups" / key / "payload/files"
        verify_transfer(self.local / "backups" / key, key)
        self.assertEqual(recovery.restore(self.workspace, self.dsn, key)["daily"], {"incomplete": 1})
        for path in (sheet, note, analysis, *edition.iterdir()):
            saved = files / path.relative_to(self.workspace)
            self.assertEqual(saved.read_bytes(), path.read_bytes())
            self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
        self.assertFalse((files / ".local/daily-reports/board/hainan/unrelated.json").exists())
        recovery.capture(self.workspace, self.dsn, self.workspace / "mirror")
        self.assertFalse((self.workspace / "mirror/files/.local/daily-reports").exists())
        note.unlink()
        note.symlink_to(sheet)
        with self.assertRaises(ValueError):
            recovery.create(self.workspace, self.dsn)

    def test_archive_lock_and_first_publication_race_never_leak_into_mirror(self):
        home = self.bundle.parent
        pending = home.rename(self.local / "not-yet-published")
        copy = recovery.copy_business_files

        def publish_after_snapshot(root, target, **kwargs):
            self.assertFalse(home.exists())
            pending.rename(home)
            copy(root, target, **kwargs)

        with patch.object(recovery, "copy_business_files", publish_after_snapshot):
            key = recovery.create(self.workspace, self.dsn)
        self.assertFalse((self.local / "backups" / key / "payload/files/.local/daily").exists())

        def check_lock(root, target, **kwargs):
            with (home / ".archive.lock").open() as handle, self.assertRaises(BlockingIOError):
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            copy(root, target, **kwargs)

        with patch.object(recovery, "copy_business_files", check_lock):
            key = recovery.create(self.workspace, self.dsn)
        self.assertTrue((self.local / "backups" / key / "payload/files/.local/daily" / self.bundle.name).is_dir())
        (home / ".archive.lock").unlink()
        recovery.capture(self.workspace, self.dsn, self.workspace / "mirror")
        self.assertFalse((self.workspace / "mirror/files/.local/daily").exists())
        self.assertFalse((home / ".archive.lock").exists())

    def test_damaged_misplaced_or_linked_archive_aborts_without_partial_backup(self):
        view = self.bundle / "arrival.csv"
        original = view.read_bytes()
        view.unlink()
        with self.assertRaises(ValueError):
            recovery.create(self.workspace, self.dsn)
        view.symlink_to(self.path)
        with self.assertRaises(ValueError):
            recovery.create(self.workspace, self.dsn)
        view.unlink()
        view.write_bytes(original + b"!")
        with self.assertRaises(ValueError):
            recovery.create(self.workspace, self.dsn)
        view.write_bytes(original)
        manifest = self.bundle / "manifest.json"
        manifest.write_text(json.dumps(dict(json.loads(manifest.read_text()), pilot_db="isolated")))
        with self.assertRaisesRegex(ValueError, "隔离库"):
            recovery.create(self.workspace, self.dsn)
        self.assertFalse(list((self.local / "backups").iterdir()))

    def test_six_products_need_their_original_generation_receipt_on_restore(self):
        self.deliver_six()
        key = recovery.create(self.workspace, self.dsn)
        replay = recovery.restore(self.workspace, self.dsn, key)
        self.assertEqual(replay["daily"], {"gaps": 1, "incomplete": 1})

        with psycopg.connect(self.dsn) as conn:
            conn.execute("DELETE FROM forecast.generations")
        key = recovery.create(self.workspace, self.dsn)
        with patch.object(recovery, "uuid4") as token:
            token.return_value.hex = key[:32]
            with self.assertRaisesRegex(ValueError, "原件复验"):
                recovery.restore(self.workspace, self.dsn, key, keep=True)
        with psycopg.connect(self.dsn) as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM pg_database WHERE datname=%s",
                                           ("recovery_" + key[:32],)).fetchone())
        self.assertFalse(list((self.local / "restores").iterdir()))
