from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from openpyxl import Workbook
import psycopg

from src.markets.guangdong import store as guangdong
from src.markets.hainan import settlements as hainan
from tests.db_fixture import temporary_database


class SettlementDownloads(TestCase):
    def test_registered_bytes_are_verified_before_use(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        dsn = self.enterContext(temporary_database("downloads"))
        self.enterContext(patch.object(guangdong, "DATA", root / "gd"))
        self.enterContext(patch.object(guangdong, "local_connection", return_value=dsn))
        self.enterContext(patch.object(hainan, "ARCHIVE", root / "hn"))
        gd_path = guangdong.DATA / "settlements/files/重建件.xlsx"
        hn_path = hainan.ARCHIVE / "结算原件.xlsx"
        for path in (gd_path, hn_path):
            path.parent.mkdir(parents=True)
            book = Workbook()
            book.active.append([path.stem, 12])
            book.save(path)
            book.close()
        gd_hash, hn_hash = (sha256(p.read_bytes()).hexdigest() for p in (gd_path, hn_path))
        registered = "3" * 64
        with psycopg.connect(dsn) as conn:
            conn.execute(Path(guangdong.__file__).with_name("schema.sql").read_text())
            conn.execute("""INSERT INTO retained_files VALUES (%s,%s,%s,'reconstructed','原表', '{}',NULL,24)""",
                         (registered, str(gd_path.relative_to(guangdong.DATA)), gd_hash))
        (hainan.ARCHIVE / "原件清单.json").write_text(json.dumps({"entries": [
            {"sha256": hn_hash, "archive_path": hn_path.name}]}), encoding="utf-8")
        for store, digest, path in ((guangdong, gd_hash, gd_path), (hainan, hn_hash, hn_path)):
            with self.subTest(path=path):
                self.assertEqual(store.retained_workbook(digest).read(digest), path.read_bytes())
                path.write_bytes(b"changed")
                with self.assertRaises(ValueError):
                    store.retained_workbook(digest).read(digest)
                with self.assertRaises(FileNotFoundError):
                    store.retained_workbook("f" * 64)
