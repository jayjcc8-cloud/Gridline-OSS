from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import json
import os

from psycopg.conninfo import conninfo_to_dict

from src import local_db, primary


class PrimaryTarget(TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.object(primary, "DIRECTORY", self.base))
        self.path = self.base / "active.json"
        self.config = dict(port=45432, host="example.invalid", key="/unused", machine_sha256="0" * 64)

    def test_absent_config_only_allows_local_default(self):
        self.assertIsNone(primary.settings(self.path))
        self.path.write_text(json.dumps(self.config))
        self.path.chmod(0o644)
        with self.assertRaises(ValueError):
            primary.settings(self.path)
        self.path.chmod(0o600)
        self.assertEqual(primary.settings(self.path), self.config)
        self.path.write_text(json.dumps(dict(self.config, port=local_db.runtime.db_port)))
        with self.assertRaises(ValueError):
            primary.settings(self.path)
        self.path.unlink()
        self.path.symlink_to(self.base / "missing")
        with self.assertRaises(ValueError):
            primary.settings(self.path)

    def test_background_sync_waits_longer_for_the_same_primary(self):
        secret = self.base / "password"
        secret.write_text("test only")
        secret.chmod(0o600)
        with patch.object(primary, "CONFIG", self.config), patch.dict(os.environ, GRIDLINE_BACKGROUND_SYNC="0"):
            interactive = conninfo_to_dict(local_db.local_connection())
            os.environ["GRIDLINE_BACKGROUND_SYNC"] = "1"
            background = conninfo_to_dict(local_db.local_connection())
        self.assertEqual(interactive["connect_timeout"], "8")
        self.assertEqual(background, dict(interactive, connect_timeout="30"))

    def test_manual_collector_read_allows_the_same_handshake_time_as_background(self):
        secret = self.base / "password"
        secret.write_text("test only")
        secret.chmod(0o600)
        config = dict(self.config, business_database="gridline_business")
        with patch.object(primary, "CONFIG", config), patch.dict(os.environ, GRIDLINE_BACKGROUND_SYNC="0"):
            manual = conninfo_to_dict(primary.connection())
            os.environ["GRIDLINE_BACKGROUND_SYNC"] = "1"
            background = conninfo_to_dict(primary.connection())
        self.assertEqual(manual["connect_timeout"], "30")
        self.assertIn("default_transaction_read_only=on", manual["options"])
        self.assertEqual(manual, background)

    def test_no_fallback_or_docker_start_when_tunnel_or_secret_missing(self):
        with (patch.object(primary, "CONFIG", self.config),
              patch.object(local_db, "development_connection") as development,
              patch.object(local_db.subprocess, "run") as docker):
            with self.assertRaises(FileNotFoundError):
                local_db.local_connection()
            secret = self.base / "password"
            secret.write_text("test only")
            secret.chmod(0o600)
            target = conninfo_to_dict(local_db.local_connection())
            self.assertEqual((target["host"], target["port"]), ("127.0.0.1", "45432"))
            with patch.object(local_db.psycopg, "connect", side_effect=ConnectionError), self.assertRaises(ConnectionError):
                local_db.start_database()
            development.assert_not_called()
            docker.assert_not_called()
