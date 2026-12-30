"""Checkout-local market selection, without access to a real database or scheduler."""

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase

from src.markets.registry import enabled_markets, select_market


class MarketSelection(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()

    def test_implicit_and_explicit_both_and_repeated_single(self):
        self.assertEqual(enabled_markets(self.root), ("guangdong", "hainan"))
        self.assertFalse((self.root / ".local").exists())
        for choice in ("hainan", "hainan", "guangdong", "all"):
            select_market(self.root, choice)
            self.assertEqual(enabled_markets(self.root),
                             ("guangdong", "hainan") if choice == "all" else (choice,))

    def test_invalid_selection_cannot_expand_scope_or_override_scheduled_work(self):
        select_market(self.root, "hainan")
        schedule = self.root / ".local/forecast-schedule/settings.json"
        schedule.parent.mkdir()
        schedule.write_text(json.dumps({"portfolios": {"hainan": ["sample"]}}))
        before = schedule.read_bytes()
        for value in ("unknown", "guangdong"):
            with self.assertRaises(ValueError):
                select_market(self.root, value)
        self.assertEqual(enabled_markets(self.root), ("hainan",))
        self.assertEqual(schedule.read_bytes(), before)
        path = self.root / ".local/market.json"
        path.write_text("null")
        with self.assertRaises(ValueError):
            enabled_markets(self.root)
        path.unlink()
        path.symlink_to(schedule)
        with self.assertRaises(ValueError):
            enabled_markets(self.root)
        with self.assertRaises(ValueError):
            select_market(self.root, "all")

    def test_fresh_process_applies_choice_before_cli_sync_and_archive_access(self):
        program = """
from pathlib import Path
import sys
from typing import get_args
from unittest.mock import patch
from src import runtime
runtime.ROOT = Path(sys.argv[1])
code, other = sys.argv[2:]
from src.markets import registry
from src.forecast import schedule, periods
from src import cli, update_data, workbench
assert [m["code"] for m in registry.market_directory()] == [code]
assert get_args(registry.Market) == (code,)
from importlib.util import find_spec
if find_spec("fastapi"):
    from tests.test_web import request
    from src.web import create_app
    app = create_app()
    assert [m["code"] for m in request(app, "/api/markets")[1]] == [code]
    assert request(app, "/api/monitor/day?view=overview&market="+other)[0] == 422
    assert request(app, "/api/monitor/load?market="+other, {})[0] == 422
    assert request(app, "/api/operations/rosters/preview",
                   dict(market=other, portfolio="P", packet="{}", target="2026-12-01"))[0] == 422
    if other == "hainan":
        assert request(app, "/api/markets/hainan/settlements")[0] == 404
assert schedule.sync_markets({}) == (code,)
assert workbench.ENABLED_MARKETS == (code,)
assert update_data.ENABLED_MARKETS == (code,)
assert cli.main(["context", "--market", other]) == 2
if other == "hainan":
    assert cli.main(["adoption", "preview"]) == 2
    assert cli.main(["report", "status", "old"]) == 2
try:
    schedule.validate_settings(dict(version=schedule.VERSION, portfolios={other: ["example"]}, cutoff="11:00"))
except ValueError:
    pass
else:
    raise AssertionError("inactive market could be scheduled")
try:
    periods._require_multi_day(dict(market=other, horizon="multi_day"))
except ValueError:
    pass
else:
    raise AssertionError("inactive market period was accessible")
with (patch.object(workbench, "start_database"), patch.object(workbench, "migrate"),
      patch.object(workbench, "local_connection"), patch.object(workbench, "load_market") as load,
      patch.object(workbench, "load_initial") as roster):
    sys.argv = ["src.workbench", "load", "--if-present"]
    workbench.main()
    load.assert_not_called()
    roster.assert_not_called()
with patch.object(update_data, "_run_update") as run:
    sys.argv = ["src.update_data", "--market", other]
    try:
        update_data.main()
    except SystemExit as error:
        assert error.code == 2
    run.assert_not_called()
"""
        for code, other in (("hainan", "guangdong"), ("guangdong", "hainan")):
            root = self.root / code
            root.mkdir()
            select_market(root, code)
            hidden = root / "private-data" / other / "users" / "sample"
            hidden.mkdir(parents=True)
            (hidden / "roster.json").write_text("{}")
            result = subprocess.run([sys.executable, "-B", "-c", program, str(root), code, other],
                                    cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("market_disabled", result.stdout)
