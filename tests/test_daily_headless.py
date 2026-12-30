"""Exercise the daily command in a fresh interpreter without the workbench."""

from pathlib import Path
import subprocess
import sys
from unittest import TestCase


class HeadlessDaily(TestCase):
    def test_non_server_commands_and_market_imports_without_http_stack(self):
        script = """
import runpy
import sys

class NoWeb:
    def find_spec(self, fullname, path=None, target=None):
        if fullname in {"fastapi", "starlette", "uvicorn", "openpyxl", "xlrd", "PIL"}:
            raise AssertionError(f"Command imported {fullname}")

sys.meta_path.insert(0, NoWeb())
from src import operations
from src.markets import inspection
from src.forecast import board_reports
from src.markets.guangdong import sync
from src.markets.registry import market_directory
assert market_directory()
sys.argv = ["workbench", "forecast-list", "--help"]
runpy.run_module("src.workbench", run_name="__main__")
"""
        result = subprocess.run([sys.executable, "-B", "-c", script], cwd=Path(__file__).resolve().parents[1],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--portfolio", result.stdout)

    def test_manual_candidate_report_without_http_stack(self):
        script = """
import sys
from contextlib import nullcontext
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

class NoInteractive:
    def find_spec(self, fullname, path=None, target=None):
        if fullname in {"fastapi", "starlette", "uvicorn", "src.workbench", "src.adoption"}:
            raise AssertionError(f"Daily delivery imported {fullname}")

sys.meta_path.insert(0, NoInteractive())
from src import runtime
runtime.ROOT = runtime.ROOT / "tests" / "absent-business-root"
from src import daily
with (TemporaryDirectory() as temp, patch.object(daily, "ROOT", Path(temp).resolve()),
      patch.object(daily, "hainan_connection", return_value="unused"),
      patch.object(daily.schedule, "load_settings", side_effect=FileNotFoundError)):
    (daily.ROOT / ".local").mkdir()
    blocked = daily.collect_hainan("unused", date(2026, 12, 20))
    assert blocked["issues"] == ["schedule_unavailable"] and len(blocked["products"]) == 6
from src.forecast import candidates, report_context, report_notes
from tests.test_daily_forecasts import candidate

snapshot = candidate()
dates = ["2026-12-11"]
snapshot.update(method=candidates.MANUAL_REFERENCE_METHOD, shared_reference_dates=dates,
                reference_window_dates=dates, params={"reference_dates": dates, "reference_basis": "同类日"})
for user in snapshot["users"]:
    user["reference_dates"] = dates
with (patch.object(candidates, "read", return_value=snapshot),
      patch.object(daily.store, "_read", return_value=nullcontext()),
      patch.object(report_context, "frozen_source_id", return_value=None),
      patch.object(report_notes, "read", return_value={"note": None})):
    report, text = daily.daily_forecasts.forecast_report("unused", snapshot)
print(report["report_status"], report["reference_basis"], report["report_context"]["weather_weight_basis"])
print("人工选择的参考日,2026-12-11" in text)
"""
        result = subprocess.run([sys.executable, "-B", "-c", script], cwd=Path(__file__).resolve().parents[1],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["candidate_preview 同类日 equal_city_average", "True"])
