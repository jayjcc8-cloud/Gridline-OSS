"""Small public fixtures for new markets and late settlement receipts."""

from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import psycopg

from src import workbench
from src.forecast import candidates
from src.markets import comparison_at, market_store, inspection, registry
from src.markets.registry import MARKETS, MarketSpec
from src.markets.settlement_files import RetainedWorkbook
from src.modeling.forward_archive import Scope
from tests.db_fixture import temporary_database


class MarketBoundaries(TestCase):
    def test_hainan_archive_and_business_queries_use_their_own_adapters(self):
        from src.markets.hainan import settlements, store
        self.assertIs(registry.source_store("hainan"), settlements)
        self.assertIs(market_store("hainan"), store)
        self.assertIs(registry.source_store("guangdong"), market_store("guangdong"))

    def test_retained_file_only_market_cannot_inherit_workbench_actions(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "fixture.xlsx"
        path.write_bytes(b"retained source")
        digest = sha256(path.read_bytes()).hexdigest()
        reader = SimpleNamespace(retained_workbook=lambda _: RetainedWorkbook(path, "missing", "changed"))
        with patch.dict(MARKETS, {"test": MarketSpec("测试")}):
            entries = {entry["code"]:entry for entry in registry.market_directory()}
            self.assertEqual(entries["guangdong"]["meter_scope"], "settlement_user")
            self.assertEqual(entries["hainan"]["meter_scope"], "hainan_user_rollup")
            self.assertFalse(entries["test"]["workbench"])
            self.assertIsNone(entries["test"]["meter_scope"])
            self.assertNotIn("schema", entries["test"])
            with patch("src.markets.registry.import_module", return_value=reader) as adapter:
                workbook = registry.source_store("test").retained_workbook(digest)
                self.assertEqual(workbook.read(digest), path.read_bytes())
                adapter.assert_called_once_with("src.markets.test.store")
            with self.assertRaises(ValueError):
                inspection.Query(market="test")
            with self.assertRaises(ValueError):
                market_store("test")
            with self.assertRaises(ValueError):
                Scope("test", "A")

    def test_settlement_only_market_does_not_inherit_weather_or_forward(self):
        with (patch.dict(MARKETS, {"test": MarketSpec("测试", schema="test_settlement")}),
              patch.object(registry, "import_module") as adapter,
              patch.object(inspection, "next_delivery") as forward,
              patch.object(inspection.primary, "replication_status", return_value=None),
              patch.object(inspection, "get_day", return_value={"market": "test", "users": []})):
            self.assertEqual(inspection._overview("test", None, None), {"market": "test", "weather": None, "user_codes": []})
            for lookup in (registry.weather_directory, registry.market_weather_weights, registry.province_analog):
                with self.assertRaises(ValueError):
                    lookup("test")
            forward.assert_not_called()
            adapter.assert_not_called()

    def test_registered_market_uses_its_own_archive_and_profiles(self):
        with (patch.dict(MARKETS, {"test": MarketSpec("测试", schema="test_settlement", weather=True)}),
              patch.object(registry, "import_module") as adapter):
            adapter.return_value.archive_dir.return_value = Path("own-weather")
            self.assertEqual(registry.weather_directory("test"), Path("own-weather"))
            adapter.assert_called_once_with("src.markets.test.weather_comparison")
            registry.market_profiles("test")
            adapter.assert_called_with("src.markets.test.profiles")

    def test_provincial_candidate_reads_only_its_selected_market(self):
        cutoff = datetime.fromisoformat("2026-12-18T12:15+08:00")
        day = datetime.fromisoformat("2026-12-19").date()
        spec = MarketSpec("测试", schema="test_settlement", weather=True, province_weather=True)
        with (patch.dict(MARKETS, {"test": spec}),
              patch.object(candidates, "delivery_roster", return_value={"members": ["A"]}),
              patch("src.markets.history.cutoff_source", side_effect=ValueError("无可见结算")) as read,
              self.assertRaisesRegex(ValueError, "无可见结算")):
            candidates._candidate_and_history(None, "test", "测试盘", day, cutoff, "roster",
                                              {"lookback_days": 28}, [], candidates.PROVINCE_WEATHER_METHOD)
        read.assert_called_once_with("test", None, cutoff)

    def test_overview_uses_the_market_weather_clock(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        (root / "sync-state.json").write_text(json.dumps({"observations": "2026-12-17"}))
        with (patch.object(inspection, "weather_directory", return_value=root / "database"),
              patch.object(inspection, "get_day", return_value={"market": "hainan", "users": []}),
              patch.object(inspection.primary, "replication_status", return_value=None)):
            data = inspection.inspect(inspection.Query(market="hainan", revision=1))
            self.assertEqual(data["weather"]["observations"], "2026-12-17")
            self.assertNotIn("forward", data)
            self.assertNotIn("users", data)

    def test_cutoff_audit_uses_entire_received_prefix_in_one_snapshot(self):
        with temporary_database("visibility") as dsn:
            with psycopg.connect(dsn) as conn:
                conn.execute(Path("src/markets/hainan/schema.sql").read_text())
                conn.execute("""
                    INSERT INTO semantics_confirmations
                    VALUES ('s','1','APPLIED','INFERRED','2026-12-01','MWh','ENERGY','HOUR_STARTING',
                            'INFERRED','INFERRED',NULL,'{}');
                    INSERT INTO archive_files
                    SELECT r, r::text, 'daily','file','sheet','[]','2026-12-17','2026-12-17',
                           '2026-12-18 10:00+08','inferred','{}','{}','{}',1,'[]',
                           CASE WHEN r=152 THEN '2026-12-21 09:37+08'::timestamptz
                                ELSE '2026-12-20 10:00+08'::timestamptz END
                    FROM generate_series(151,153) r
                """)
            early = comparison_at(dsn, "hainan", datetime.fromisoformat("2026-12-17T08:00+08:00"))
            self.assertIn("unavailable", early["archive"])
            self.assertIn("unavailable", early["received"])
            pending = comparison_at(dsn, "hainan", datetime.fromisoformat("2026-12-19T08:00+08:00"))
            self.assertEqual(pending["archive"]["revision"], 153)
            self.assertIn("unavailable", pending["received"])
            for hour, revision in (("08", 151), ("10", 153)):
                cutoff = datetime.fromisoformat(f"2026-12-21T{hour}:00+08:00")
                result = comparison_at(dsn, "hainan", cutoff)
                self.assertEqual(result["archive"]["revision"], 153)
                self.assertEqual(result["received"]["revision"], revision)
                self.assertNotEqual(result["archive"]["availability_basis"], result["received"]["availability_basis"])
            with patch.object(workbench, "local_connection", return_value=dsn), \
                 patch("sys.argv", ["workbench", "compare-cutoff", "--market", "hainan",
                                    "--cutoff", "2026-12-21T08:00+08:00"]), patch("builtins.print") as output:
                workbench.main()
                self.assertEqual(json.loads(output.call_args.args[0])["received"]["revision"], 151)
