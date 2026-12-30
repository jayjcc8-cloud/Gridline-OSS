"""Guangdong portfolio trials use local, prospective forecasts and revision-specific complete labels."""

import json
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from datetime import UTC, date, datetime
from decimal import Decimal
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import psycopg
from openpyxl import load_workbook

from src import update_data
from src.markets import LOCAL
from src.markets.guangdong import store
from src.modeling import forward_scores as scores
from src.modeling import forward_validation as forward
from src.modeling import guangdong_portfolio as study
from src.modeling import guangdong_portfolio_review as review
from src.modeling.load_patterns import DAY
from src.versions import load_frozen
from tests.db_fixture import temporary_database
from tests.test_guangdong_corrections import seed, workbook

D = date(2026, 11, 6)
CUTOFF = datetime(2026, 11, 5, 11, tzinfo=LOCAL)
NOW = CUTOFF.replace(hour=13)


def sample():
    return {
        "day": D,
        "cutoff": CUTOFF,
        "through": D - 5 * DAY,
        "now": NOW,
        "source": {
            "available_at": (CUTOFF - DAY).isoformat(),
            "meter_scope": "settlement_user",
            "revision": 1,
            "snapshot_id": "s1",
        },
        "methods": {k: k + "_1" for k in study.METHODS},
        "roster_rule": "delivery",
        "evidence": {
            "workbench": "wb",
            "inputs": "input",
            "weather": "forecast",
            "roster": "delivery",
            "training": "model",
            "train_through": "2026-10-01",
            "weather_pairs": 4,
            "pair_sources": "archive",
            "weather_at": CUTOFF.isoformat(),
            "roster_at": CUTOFF.isoformat(),
            "last_pair": "2026-11-01",
            "eligible": 2,
        },
        "joint": {"A": ["1"] * 24, "B": ["1"] * 24},
        "protected": ["B"],
        "factors": {"joint": 1, "stable": 0.98, "hour": 1, "hour_blend": 1.05},
        "adjustable_mwh": 24,
    }


def config():
    return {
        "version": forward.VERSION,
        "model": forward.model.VERSION,
        "first_day": str(D),
        "portfolios": {"hainan": ["海南零售"]},
        "models": {},
    }


class PortfolioArchive(TestCase):
    def setUp(self):
        # Two customers suffice for the archive arithmetic. Production eligibility is checked separately.
        self.enterContext(patch.object(study, "MIN_COHORT", 2))
        self.home = Path(self.enterContext(TemporaryDirectory()))
        self.path = study.path_for(self.home, D)
        self.args = sample()

    def test_immutable_slot_and_exact_unchanged_protected_values(self):
        self.args["joint"]["B"] = ["-0.05", "0"] * 12
        self.assertTrue(study.retain(self.home, **self.args))
        original = self.path.read_bytes()
        self.assertFalse(study.retain(self.home, **self.args))
        expanded, users, totals = study._expand(load_frozen(self.path), NOW)
        self.assertEqual(users, {"A", "B"})
        self.assertEqual(Decimal(totals["hour_blend"]), Decimal("24.60"))
        for arm in expanded["curves"].values():
            self.assertEqual(arm["B"], self.args["joint"]["B"])
        self.args["factors"]["hour"] = 1.01
        with self.assertRaisesRegex(ValueError, "不能覆盖"):
            study.retain(self.home, **self.args)
        self.assertEqual(self.path.read_bytes(), original)

    def test_forecast_rejects_invalid_cutoffs_foreign_dates_gaps_and_backfills(self):
        a = self.args
        for changes in [
            {"now": NOW + DAY},
            {"now": NOW.replace(tzinfo=None)},
            {"now": CUTOFF.replace(hour=10)},
            {"cutoff": CUTOFF.replace(hour=10)},
            {"cutoff": CUTOFF.replace(tzinfo=None)},
            {"through": D - 4 * DAY},
            {"through": D - 8 * DAY},
            {"source": dict(a["source"], available_at=NOW.isoformat())},
            {"source": dict(a["source"], meter_scope="other")},
            {"evidence": dict(a["evidence"], weather_at=NOW.isoformat())},
            {"evidence": dict(a["evidence"], roster_at=NOW.isoformat())},
            {"evidence": dict(a["evidence"], last_pair=str(D))},
            {"evidence": dict(a["evidence"], weather_pairs=3)},
            {"evidence": dict(a["evidence"], eligible=1)},
            {"evidence": dict(a["evidence"], train_through=str(D))},
            {"methods": {"joint": "new"}},
            {"protected": ["B", "B"]},
            {"protected": ["unknown"]},
            {"factors": dict(a["factors"], hour=1.061)},
            {"factors": dict(a["factors"], hour_blend=-1)},
            {"joint": dict(a["joint"], A=["-1"] * 24)},
            {"joint": dict(a["joint"], A=["1"] * 23)},
            {"joint": dict(a["joint"], B=["NaN"] * 24)},
            {"observation": {k: NOW.isoformat() for k in study.METHODS}},
        ]:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                study.retain(self.home, **(a | changes))
        self.assertFalse(self.path.exists())

    def test_no_delivery_day_label_query_and_no_result_until_received(self):
        study.retain(self.home, **self.args)
        with (
            patch.object(study, "received_source", return_value={"date_to": "2026-11-05"}),
            patch.object(scores.similar_pairs, "received_labels") as labels,
        ):
            early = study.assess(self.home, None, (NOW + DAY).astimezone(UTC))
            late = study.assess(self.home, None, NOW + 2 * DAY)
            labels.assert_not_called()
        self.assertEqual(early["pairs"][0]["status"], "before_delivery_end")
        self.assertEqual(late["pairs"][0]["status"], "waiting_for_actuals")
        self.assertNotIn("metrics", late["pairs"][0])
        self.assertEqual(late["windows"], [])

    def test_failed_writer_does_not_suppress_settlement_or_allocation(self):
        study.retain(self.home, **self.args)
        allocation = Mock(return_value={"status": "existing"})
        issue = Mock(side_effect=ValueError("inference failed"))
        with (
            patch.object(forward, "read_snapshot", return_value=nullcontext()),
            patch.object(forward, "local_connection", return_value="mock"),
            patch.object(forward, "_clock", return_value=NOW),
            patch.object(forward, "capture"),
            patch.object(scores, "received_source", return_value={"date_to": "2026-11-01"}),
            patch.object(study, "received_source", return_value={"date_to": "2026-11-01"}),
            patch.object(forward.outlook, "preview", return_value={"days": []}),
            self.assertLogs(forward.logger, "ERROR"),
            self.assertRaises(RuntimeError),
        ):
            forward.run(
                self.home, config(), review=True, portfolio_writer=issue, allocation_writer=allocation
            )
        allocation.assert_called_once()
        report = json.loads(study.SCOPE.report(self.home).read_text())["assessment"]
        self.assertEqual(report["allocation"]["freeze"]["status"], "existing")
        self.assertEqual(report["portfolio_study"]["freeze"]["status"], "failed")
        self.assertEqual(report["portfolio_study"]["pairs"][0]["roster"], 2)
        self.assertIn("处理失败", (self.home / study.FOLDER / "复盘.md").read_text())

    def test_manual_only_and_calendar_boundaries(self):
        writer = Mock()
        for options in ({}, {"review": True, "score_only_markets": ["guangdong"]}):
            with self.assertRaisesRegex(ValueError, "手动广东"):
                forward.run(self.home, config(), portfolio_writer=writer, **options)
        for d, expected in [
            (date(2026, 12, 31), "month_end"),
            (date(2027, 1, 1), "calendar"),
            (date(2027, 1, 4), "before_cutoff"),
            (date(2027, 1, 31), "month_end"),
        ]:
            now = datetime.combine(d - DAY, CUTOFF.time(), LOCAL)
            now = now.replace(hour=10) if expected == "before_cutoff" else now
            with (
                patch.object(forward, "_clock", return_value=now),
                patch.object(forward, "read_snapshot", return_value=nullcontext()),
                patch.object(forward, "local_connection", return_value="mock"),
                patch.object(forward, "capture"),
                patch.object(scores, "received_source", return_value={"date_to": "2026-11-01"}),
                patch.object(forward.outlook, "preview", return_value={"days": []}),
            ):
                out = forward.run(self.home, config(), review=True, portfolio_writer=writer)
            self.assertEqual(out["assessment"]["portfolio_study"]["freeze"]["status"], expected)
        writer.assert_not_called()

    def test_missing_original_does_not_silently_erase_published_history(self):
        study.retain(self.home, **self.args)
        self.path.rename(self.path.with_suffix(".quarantined"))
        with self.assertRaisesRegex(ValueError, "缺失"):
            study.assess(self.home, None, NOW)

    def test_changed_forecast_is_blocked_before_settlement_even_on_second_attempt(self):
        study.retain(self.home, **self.args)
        with (
            patch.object(forward, "read_snapshot", return_value=nullcontext()),
            patch.object(forward, "local_connection", return_value="mock"),
            patch.object(forward, "_clock", return_value=NOW + 2 * DAY),
            patch.object(scores, "received_source", return_value={"date_to": "2026-11-01"}),
            patch.object(study, "received_source", return_value={"date_to": "2026-11-01"}),
        ):
            options = {"review": True, "score_only_markets": ["guangdong"]}
            forward.run(self.home, config(), **options)
            previous = study.last_verified(self.home)
            backup = self.path.with_suffix(".original")
            self.path.rename(backup)
            self.args["factors"]["hour"] = 1.01
            study.retain(self.home, **self.args)
            with patch.object(scores, "_settle") as settle:
                for _ in range(2):
                    with self.assertLogs(forward.logger, "ERROR"), self.assertRaises(RuntimeError):
                        forward.run(self.home, config(), **options)
                    self.assertEqual(study.last_verified(self.home), previous)
                settle.assert_not_called()
            backup.replace(self.path)
            normal = forward.run(self.home, config(), **options)
            self.assertEqual(normal["assessment"]["portfolio_study"]["status"], "awaiting_fixed_scores")
            self.assertEqual(study.last_verified(self.home), previous)


def row(n, base=10, blend=5, amount=100, **changes):
    def arm(err):
        hours = [{"actual_mwh": str(amount), "error_mwh": str(-err)}] + [
            {"actual_mwh": "0", "error_mwh": "0"} for _ in range(23)
        ]
        return {
            "absolute": str(abs(err)),
            "energy": str(amount),
            "hours": hours,
            "over": [],
            "daily_absolute": str(abs(err)),
        }

    return {
        "day": str(D + n * DAY),
        "fixed": True,
        "methods": sample()["methods"],
        "status": "scored",
        "roster": 2,
        "covered": 2,
        "cohort": "same",
        "roster_rule": "delivery",
        "training": "model1",
        "train_through": "2026-10-01",
        "scores": {k: arm(blend if k == "hour_blend" else base) for k in study.METHODS},
    } | changes


class PortfolioMetrics(TestCase):
    def test_pending_coverage_only_lists_ordinary_days_without_promising_a_prediction(self):
        days = [
            {"day": day, "status": "partial", "members": 42, "covered": 8, "ranking_excluded": 34}
            for day in ("2026-12-31", "2027-01-01", "2027-01-04")
        ]
        rows = study.readiness({"as_of": "2026-12-30T11:30:00+08:00", "days": days})
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            (rows[0]["day"], rows[0]["covered"], rows[0]["below_minimum"]), ("2027-01-04", 8, True)
        )
        empty = {"status": "no_pairs", "pairs": [], "windows": [], "readiness": rows, "minimum_cohort": 100}
        text = review.render(empty, NOW.isoformat(), "2026-12-25")
        self.assertIn("34 户缺少选日所需历史", text)
        self.assertIn("8 / 42", text)
        self.assertNotIn("2027-01-01", text)

    def test_unmodified_minimum_blocks_unrepresentative_trial_even_when_workbench_is_complete(self):
        self.assertEqual(study.MIN_COHORT, 100)
        with TemporaryDirectory() as temp, self.assertRaisesRegex(ValueError, "可用样本"):
            study.retain(Path(temp), **sample())

    def test_windows_use_one_fixed_set_per_date_and_never_merge_observations_or_partial_labels(self):
        fixed = [
            row(1),
            row(2, amount=300),
            row(3, covered=1, status="incomplete"),
            row(4, cohort="changed"),
            row(5, methods=dict(sample()["methods"], hour="v2")),
        ]
        windows = review.windows([row(1, fixed=False), *fixed])
        self.assertEqual([w["days"] for w in windows], [1, 1, 1, 2])
        self.assertEqual(len(review.windows([row(1), row(2, training="model2")])), 2)
        self.assertIn("incomplete_coverage", windows[2]["reasons"])
        self.assertEqual(windows[0]["screen"], "hold")
        group = windows[-1]
        self.assertEqual(group["screen"], "research_signal")
        self.assertEqual(group["relative_pct"], 50)
        self.assertEqual(group["without_best_pct"], 50)
        m = group["metrics"]["hour"]
        self.assertEqual((m["net_mwh"], m["under_days"]), ("-20", 2))
        self.assertEqual((m["hourly_wape_pct"], m["daily_wape_pct"], m["worst_decile_pct"]), (5, 5, 10))
        with self.assertRaisesRegex(ValueError, "多份"):
            review.windows([fixed[0]] * 2)
        bad = row(1)
        bad["scores"]["hour"]["hours"][0]["actual_mwh"] = "10"
        with self.assertRaisesRegex(ValueError, "相同实绩"):
            review.windows([bad])

    def test_tail_outlier_zero_volume_and_best_day_removal(self):
        (w,) = review.windows([row(1, base=100, blend=10), row(2, base=5, blend=6)])
        self.assertIn("best_day_dependency", w["reasons"])
        self.assertEqual(w["without_best_pct"], -20)
        (w,) = review.windows([row(1, blend=14), row(2, blend=1), row(3, blend=1)])
        self.assertIn("tail_risk", w["reasons"])
        (w,) = review.windows([row(1, amount=0)])
        self.assertIsNone(w["metrics"]["hour"]["hourly_wape_pct"])
        self.assertIsNone(w["metrics"]["hour"]["daily_wape_pct"])
        self.assertIn("zero_denominator", w["reasons"])


class ManualPortfolioFlow(TestCase):
    """Run both command parsers and actual PostgreSQL imports. Only the subprocess boundary is in-process."""

    def setUp(self):
        self.enterContext(patch.object(study, "MIN_COHORT", 2))
        self.app = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root = self.app / "private-data/guangdong"
        self.home = self.app / ".local/forecast-validation"
        self.home.mkdir(parents=True)
        (self.home / "settings.json").write_text(json.dumps(config()))
        self.inbox = self.app / "inbox"
        (self.inbox / "settlements/files").mkdir(parents=True)
        seed(self.root)
        self.dsn = self.enterContext(temporary_database("gd_portfolio"))
        store.import_exports(self.dsn, self.root)
        # The generic correction fixture starts with blank imported timestamps.
        with psycopg.connect(self.dsn) as conn:
            conn.execute("UPDATE gd_settlement.archive_snapshots SET ingested_at=%s", (CUTOFF - DAY,))
            conn.execute("UPDATE gd_settlement.semantics_confirmations SET imported_at=%s", (CUTOFF - DAY,))
        self.enterContext(patch.object(update_data.primary, "CONFIG", None))
        for module in (update_data, forward):
            self.enterContext(patch.object(module, "ROOT", self.app))
            self.enterContext(patch.object(module, "local_connection", return_value=self.dsn))
        self.enterContext(patch.object(forward, "HOME", self.home))
        self.enterContext(patch.object(update_data, "_command", side_effect=self.child))
        self.enterContext(
            patch.object(update_data, "_sync_inputs", side_effect=AssertionError("non-local input"))
        )
        self.enterContext(patch.object(forward, "capture", side_effect=AssertionError("unexpected forecast")))
        self.enterContext(redirect_stderr(StringIO()))
        study.retain(self.home, **sample())
        self.file = study.path_for(self.home, D)
        self.original = self.file.read_bytes()

    def child(self, module, *args):
        self.assertEqual(module, "forward_validation")
        self.assertEqual(args, ("--guangdong-review", "--score-only-market=guangdong"))
        with patch("sys.argv", [module, *args]), redirect_stdout(self.out):
            forward.main()

    def receive(self, path):
        self.out = StringIO()
        cmd = ["update-data", "--market", "guangdong", "--review", "--settlement-file", str(path)]
        with patch("sys.argv", cmd):
            update_data.main()
        r = json.loads(self.out.getvalue())
        self.assertEqual(r["mode"], "scores")
        self.assertEqual(r["assessment"]["allocation"]["status"], "no_pairs")
        self.assertNotIn("outlook", r)
        self.assertEqual(self.original, self.file.read_bytes())
        self.assertFalse(list(self.home.glob("hainan*")))
        out = r["assessment"]["portfolio_study"]
        self.assertEqual(
            out, json.loads(study.SCOPE.report(self.home).read_text())["assessment"]["portfolio_study"]
        )
        self.assertEqual(len(out["pairs"]), 1)
        self.assertNotIn("freeze", out)
        self.assertEqual(out["windows"][0]["screen"], "hold")
        return out["pairs"][0]

    def test_new_duplicate_partial_filled_correction_and_retry(self):
        first = workbook(self.inbox, "first.xlsx", ("20261106", 1.05))
        p = self.receive(first)
        self.assertEqual((p["status"], p["covered"], p["revision"], p["revisions"]), ("incomplete", 1, 2, 1))
        self.assertEqual(Decimal(p["actual_mwh"]), Decimal("25.2"))
        self.assertEqual(Decimal(p["hourly_saved_mwh"]), Decimal("1.20"))
        self.assertEqual(Decimal(p["metrics"]["hour_blend"]["net_mwh"]), 0)
        self.assertEqual(Decimal(p["metrics"]["hour_blend"]["matched_forecast_mwh"]), Decimal("25.2"))
        self.assertEqual(Decimal(p["total_mwh"]["hour_blend"]), Decimal("49.2"))
        self.assertEqual(p["issues"], {"未到件": 1})
        self.assertEqual(p, self.receive(first))
        folder = self.home / study.FOLDER / "scores"
        (original,) = folder.rglob("*.json.gz")
        first_score = original.read_bytes()
        second = workbook(self.inbox, "second.xlsx", ("20261106", 0))
        book = load_workbook(second)
        book.active["A2"] = "B"
        book.save(second)
        p = self.receive(second)
        self.assertEqual((p["status"], p["covered"], p["revision"], p["revisions"]), ("scored", 2, 3, 2))
        self.assertEqual(Decimal(p["actual_mwh"]), Decimal("25.2"))
        self.assertEqual(Decimal(p["metrics"]["hour"]["net_mwh"]), Decimal("22.8"))
        self.assertEqual(Decimal(p["metrics"]["hour"]["matched_forecast_mwh"]), Decimal(48))
        self.assertEqual(p["first_receipt"]["covered"], 1)
        corrected = workbook(self.inbox, "corrected.xlsx", ("20261106", 0.95))
        with (
            patch.object(study, "assess", side_effect=RuntimeError("interrupted")),
            self.assertLogs(forward.logger, "ERROR"),
            self.assertRaises(SystemExit),
        ):
            self.receive(corrected)
        self.assertEqual(len(store.get_catalog(self.dsn)["revisions"]), 4)
        self.assertIn("复核失败", (self.home / study.FOLDER / "复盘.md").read_text())
        p = self.receive(corrected)
        self.assertEqual((p["revision"], p["revisions"]), (4, 3))
        self.assertEqual(Decimal(p["hourly_saved_mwh"]), Decimal("-1.20"))
        self.assertEqual(p["first_receipt"]["revision"], 2)
        self.assertEqual(Decimal(p["first_receipt"]["hourly_saved_mwh"]), Decimal("1.20"))
        self.assertEqual(self.receive(corrected), p)
        self.assertEqual(len(list(folder.rglob("*.json.gz"))), 3)
        self.assertEqual(first_score, original.read_bytes())
        self.assertEqual(len(store.get_catalog(self.dsn)["revisions"]), 4)
        content = (self.home / study.FOLDER / "复盘.md").read_text()
        self.assertIn("全部到齐", content)
        self.assertIn("首次到件为修订 2", content)
        self.assertIn("评分用修订 4", content)
        self.assertIn("同户预测", content)
        self.assertNotIn("最大获益日（无）", content)
        self.assertNotIn("测试户", content)

        original.rename(original.with_suffix(".missing"))
        with self.assertLogs(forward.logger, "ERROR"), self.assertRaises(SystemExit):
            self.receive(corrected)
        self.assertEqual(len(list(folder.rglob("*.json.gz"))), 2)
        original.with_suffix(".missing").rename(original)
        self.assertEqual(self.receive(corrected), p)

    def test_offline_review_preserves_intermediate_receipts_without_reissuing(self):
        originals = [
            workbook(self.inbox, f"part{i}.xlsx", ("20261106", x)) for i, x in enumerate((1.05, 1.10, 0.95))
        ]
        with redirect_stdout(StringIO()):
            for file in originals:
                run = update_data.UpdateRun(self.app)
                self.assertEqual(update_data.receive_guangdong_file(run, file)["status"], "imported")
                run.finish()
        self.assertFalse((self.home / study.FOLDER / "scores").exists())
        result = self.receive(originals[-1])
        self.assertEqual((result["revision"], result["revisions"]), (4, 3))
        self.assertEqual(result["first_receipt"]["revision"], 2)
        self.assertEqual(Decimal(result["first_receipt"]["hourly_saved_mwh"]), Decimal("1.20"))
        self.assertEqual(Decimal(result["hourly_saved_mwh"]), Decimal("-1.20"))
        self.assertEqual(result, self.receive(originals[0]))
        paths = study.SCOPE.scores(self.home / study.FOLDER, result["batch_id"])
        self.assertEqual([load_frozen(path)["revision"] for path in paths], [2, 3, 4])
