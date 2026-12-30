"""Guangdong reviews use isolated fixtures and never publish business candidates."""

from contextlib import nullcontext, redirect_stdout
from datetime import date, datetime, timedelta
from decimal import Decimal
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from src import update_data
from src.markets import LOCAL
from src.modeling import forward_scores as scores, forward_validation as forward
from src.modeling import guangdong_outlook as outlook, guangdong_review as review
from src.modeling.forward_archive import Scope
from src.modeling.similar_decision import NoReference

START = date(2027, 1, 1)
NOW = datetime(2026, 12, 29, 11, 32, tzinfo=LOCAL)
SCOPE = Scope("guangdong", "广东零售")


def _row(i, base=10, trial=9, energy=100, **overrides):
    def result(x):
        return dict(energy=str(energy), user_energy=str(energy * 2), absolute=str(x), gross=str(x * 2),
                    hours=[{"error_mwh": str(-x)}], over=[])

    row = dict(day=str(START + timedelta(days=i)), primary=True, kind="daily", lead=1,
               status="scored", roster=2, covered=2, cohort="first", fixed_cutoff="11:00:00",
               methods={"workbench": "base", "ml": "trial"}, roster_rule="month",
               scores={"workbench": result(base), "ml": result(trial)})
    return dict(row, **overrides)


class GuangdongComparison(TestCase):
    def test_weighted_same_users_and_version_and_no_double_counting(self):
        groups = review.compare([
            _row(0), _row(1, 10, 11, 300, covered=1, status="incomplete"),
            _row(1, kind="manual"), _row(1, kind="advance"), _row(1, fixed_cutoff=None),
            _row(2, cohort="same_size_other_members"), _row(3, methods={"workbench": "base", "ml": "old"}),
            _row(4, fixed_cutoff=None, primary=False), _row(5, fixed_cutoff=None, lead=2),
        ])
        self.assertEqual([g["days"] for g in groups], [1, 1, 2])
        pair = groups[-1]
        self.assertEqual(pair["user_days"], 3)
        self.assertEqual(pair["metrics"]["workbench"]["portfolio_wape_pct"], 5)
        self.assertEqual(pair["metrics"]["ml"]["user_wape_pct"], 5)
        self.assertEqual(Decimal(pair["metrics"]["workbench"]["net_mwh"]), -20)
        self.assertIn("incomplete_coverage", pair["reasons"])
        self.assertEqual(pair["decision"], "hold")
        self.assertIsNone(pair["full_book_ml_minus_workbench"])

    def test_full_book_range_survives_missing_signed_labels_and_combines_with_complete_days(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        source = dict(snapshot_id="v", revision=3, date_to="2026-12-20", meter_scope="settlement_user",
                      available_at=NOW.isoformat())
        base = {"a": ["1"] * 24, "b": ["0"] * 24}
        trial = {"a": [2.0] * 24, "b": [-0.1] * 24}
        batch = dict(origin=dict(day="2026-12-20", cutoff="2026-12-19T10:00:00+08:00"),
                     kind="daily", frozen_at="2026-12-19T11:00:00+08:00", source=source, members=2,
                     curves=dict(similar=base, workbench=base, ml=trial), market=SCOPE.market, portfolio=SCOPE.portfolio)
        with (patch.object(scores, "receipt_times", return_value=[NOW]),
              patch.object(scores.similar_pairs, "received_labels",
                           return_value=(source, {"a": ["1"] * 24}, {"b": "未到件"}))):
            partial = scores._settle(root, None, batch, set(base), NOW, source)
        mixed = [_row(0, **partial), _row(1, base=10, trial=9)]
        delta = review.compare(mixed)[0]["full_book_ml_minus_workbench"]
        self.assertEqual(list(map(Decimal, delta["portfolio_mwh"])), [Decimal("-22.6"), Decimal("20.6")])
        self.assertEqual(list(map(Decimal, delta["gross_mwh"])), [Decimal("19.6"), Decimal("24.4")])
        partial["partial_bounds"]["methods"].reverse()
        with self.assertRaisesRegex(ValueError, "界限"):
            review.compare(mixed)

    def test_no_alternate_when_designated_trial_is_missing(self):
        rows = [_row(1, primary=False, scores={}), _row(1, fixed_cutoff=None)]
        self.assertEqual(review.compare(rows), [])
        with self.assertRaisesRegex(ValueError, "多份主批"):
            review.compare([_row(1), _row(1)])

    def test_bad_denominator_and_zero_actual(self):
        wrong = _row(1)
        wrong["scores"]["ml"]["user_energy"] = "500"
        with self.assertRaisesRegex(ValueError, "分母"):
            review.compare([wrong])
        result, = review.compare([_row(1, energy=0)])
        self.assertIsNone(result["metrics"]["workbench"]["portfolio_wape_pct"])
        self.assertIsNone(result["metrics"]["ml"]["user_wape_pct"])
        self.assertIn("zero_denominator", result["reasons"])

    def test_intraday_redistribution_cannot_offset_volume_errors_across_dates(self):
        one, two = _row(0), _row(1)
        for row, signed in ((one, [8, -2]), (two, [2, -8])):
            row["scores"]["workbench"]["hours"] = [{"error_mwh": str(v)} for v in signed]
        metrics = review.compare([one, two])[0]["metrics"]["workbench"]
        self.assertEqual(metrics["net_mwh"], "0")
        self.assertEqual(metrics["fixed_daily_volume_floor_pct"], 6)
        self.assertEqual(metrics["max_shape_gain_pp"], 4)

    def test_two_complete_months_only_recommend_review_and_short_or_volatile_series_hold(self):
        rows = [_row(i) for i in range(59)]  # January and February 2027
        before = _row(-1, status="incomplete", covered=1)
        full, = review.compare([before, *rows])
        self.assertEqual((full["days"], full["decision"]), (59, "manual_review"))
        self.assertEqual(full["improvements"]["absolute"]["lower_95_pct"], 10)
        for case in (rows[:-1], rows[:12] + rows[13:], [dict(r, fixed_cutoff=None) for r in rows],
                     [dict(before, day=str(START)), *rows[1:]]):
            self.assertEqual(review.compare(case)[0]["decision"], "hold")
        outlier, = review.compare([_row(0, 100, 0)] + [_row(i, 5, 6) for i in range(1, 59)])
        self.assertIn("absolute_stability", outlier["reasons"])
        tail, = review.compare([_row(0, 10, 30)] + [_row(i) for i in range(1, 59)])
        self.assertIn("tail_risk", tail["reasons"])

    def test_legacy_denominator_requires_original_labels_and_keeps_score_immutable(self):
        actual = {"a": ["10"] * 24, "b": ["-1"] * 24}
        curves = {k: actual for k in ("similar", "workbench", "ml")}
        source = dict(snapshot_id="s", revision=3, date_to="2026-12-20", meter_scope="settlement_user",
                      available_at=NOW.isoformat())
        batch = dict(origin=dict(day="2026-12-20", cutoff="2026-12-19T10:00:00+08:00"),
                     kind="daily", frozen_at="2026-12-19T11:00:00+08:00", source=source, curves=curves,
                     market=SCOPE.market, portfolio=SCOPE.portfolio)
        root = Path(self.enterContext(TemporaryDirectory()))

        def settle(previous=None):
            return scores._settle(root, None, batch, set(actual), NOW, source, previous)

        self.enterContext(patch.object(scores, "receipt_times", return_value=[NOW - timedelta(hours=1)]))
        labels = self.enterContext(patch.object(scores.similar_pairs, "received_labels",
                                                return_value=(source, actual, {})))
        previous = settle()
        path, = root.rglob("*.json.gz")
        old = forward.load(path)
        for metric in old["scores"].values():
            del metric["user_energy"]
        path.unlink()
        forward.save(path, old)
        original = path.read_bytes()
        metric = settle(previous)["scores"]["ml"]
        self.assertEqual((Decimal(metric["energy"]), Decimal(metric["user_energy"])), (216, 264))
        self.assertEqual(labels.call_args.args[3], NOW - timedelta(hours=1))
        labels.return_value = (source, dict(actual, b=["1"] * 24), {})
        with self.assertRaisesRegex(ValueError, "指纹"):
            settle(previous)
        self.assertEqual(original, path.read_bytes())


class GuangdongOutlook(TestCase):
    def test_history_subset_only_for_coverage_and_never_fill_new_users(self):
        from src.modeling.similar_base import Window

        window = Window(**({k: None for k in Window.__annotations__} | {
            "origin": {}, "cities": {"old": "a", "new": None, "partial": None, "conflict": None},
            "history": {"old": {1: {}}, "partial": {1: {"record_status": "invalid"}}},
            "issues": {"conflict": "scope"},
        }))
        partial = {"results": {"similar": {"missing": {"new": "missing"}}}}
        with patch.object(outlook.similar_base, "operational_pack",
                          side_effect=[NoReference("coverage", "不足"), partial]) as build:
            self.assertEqual(outlook._pack(window, 14), (partial, 1))
            self.assertEqual(build.call_args.args[0].origin["ranking_excluded"], ["new"])
            self.assertEqual(window.origin, {})
        with patch.object(outlook.similar_base, "operational_pack",
                          side_effect=[NoReference("coverage", "不足"), {"results": {"similar": {"missing": {}}}}]):
            with self.assertRaisesRegex(ValueError, "不得"):
                outlook._pack(window, 14)

    def test_partial_curve_cannot_be_a_portfolio_total(self):
        users = [{"values": ["1.1"] * 24, "gap": None, "reference_weights": []},
                 {"values": [None] * 24, "gap": "missing"}]
        win = SimpleNamespace(source={"revision": 2}, end=START, history={}, valid={})
        plan = {"similar_days": {"zeroed": 0, "month_absent": [], "fallbacks": {}}}
        with (patch.object(outlook.rosters, "resolve", return_value={"members": ["a", "b"]}),
              patch.object(outlook.similar_base, "prepare", return_value=win),
              patch.object(outlook, "_pack", return_value=({"pool_trial": {"status": "trial"}}, 1)),
              patch.object(outlook.similar, "from_pack", return_value=(users, plan))):
            result = outlook._day(None, START, NOW, 14)
        self.assertEqual((result["status"], result["covered"], result["total_mwh"]), ("partial", 1, None))
        self.assertEqual(result["observed_mwh"], "26.4")
        self.assertEqual(result["subtotal_hours"], ["1.1"] * 24)

    def test_first_receipt_does_not_turn_never_observed_users_into_zeros(self):
        absent = ["new", "old", "recent"]
        members = [*absent, "measured", "active"]
        users = [dict(user_code=code, gap=None, values=["1" if code == "active" else "0"] * 24)
                 for code in members]
        source = dict(revision=4, date_from=date(2025, 1, 1))
        window = SimpleNamespace(source=source, end=START, received=START, history={"recent": {1: {}}}, valid={})
        pack = {"pool_trial": {"status": "trial"}, "month_absent": absent}
        plan = {"similar_days": {"zeroed": 1, "month_absent": absent, "fallbacks": {}}}
        with (patch.object(outlook.rosters, "resolve", return_value={"members": members}),
              patch.object(outlook.similar_base, "prepare", return_value=window),
              patch.object(outlook, "_pack", return_value=(pack, 0)),
              patch.object(outlook.similar, "from_pack", return_value=(users, plan)),
              patch.object(outlook, "observed_users", return_value=["old", "active", "measured"]) as observed):
            result = outlook._day(None, START + timedelta(days=3), NOW, 14)
        observed.assert_called_once_with(None, "guangdong", source["date_from"], START, 4)
        self.assertEqual((result["status"], result["covered"], result["total_mwh"]), ("partial", 4, None))
        self.assertEqual((result["observed_mwh"], result["month_absent"], result["zeroed"]), ("24", 2, 1))
        self.assertEqual(users[0]["values"], ["0"] * 24)

    def test_calendar_and_missing_roster_are_gaps_not_fatal_errors(self):
        with (patch.object(outlook.rosters, "resolve", side_effect=[outlook.rosters.NoRosterBaseline(),
                    *[{"members": ["x"]}] * 6]),
              patch.object(outlook.similar_base, "prepare", side_effect=NoReference("calendar", "不可比"))):
            rows = outlook.preview(None, NOW)["days"]
        self.assertEqual([r["reason"] for r in rows], ["missing_roster"] + ["calendar"] * 6)
        self.assertTrue(all(r["total_mwh"] is None and r["status"] == "blocked" for r in rows))


class GuangdongWorkflow(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / ".local/forecast-validation"
        self.home.mkdir(parents=True)
        self.settings = dict(version=forward.VERSION, model=forward.model.VERSION, models={},
                             first_day="2026-12-30", portfolios={"hainan": ["海南零售"]})
        self.config = self.home / "settings.json"
        self.config.write_text(json.dumps(self.settings))
        self.now = NOW
        self.enterContext(patch.object(forward, "_clock", side_effect=lambda: self.now))
        self.enterContext(patch.object(forward, "HOME", self.home))
        self.enterContext(patch.object(forward, "local_connection", return_value="fixture"))
        self.snapshot = self.enterContext(patch.object(forward, "read_snapshot", return_value=nullcontext()))
        self.collect = self.enterContext(patch.object(scores, "collect", side_effect=self._report))
        self.preview = self.enterContext(patch.object(outlook, "preview", return_value={"days": []}))
        self.capture = self.enterContext(patch.object(forward, "capture"))
        self.enterContext(patch.object(update_data, "ROOT", self.root))

    def _report(self, root, conn, market, portfolio, now, first, notes):
        return dict(market=market, portfolio=portfolio, checked_at=now.isoformat(), through="2026-12-25",
                    rows=[], notes=notes, comparison=[])

    def command(self, *extra):
        stdout = StringIO()
        with redirect_stdout(stdout), patch("sys.argv", ["forward-validation", "--guangdong-review", *extra]):
            forward.main()
        return json.loads(stdout.getvalue())

    def test_opt_in_is_local_only_and_before_clock_skips_freeze(self):
        initial = self.config.read_bytes()
        self.now = NOW.replace(hour=9)
        self.assertEqual(self.command()["fixed"]["status"], "waiting")
        self.capture.assert_not_called()
        self.now = NOW
        self.command()
        self.capture.assert_called_once()
        self.assertEqual(self.capture.call_args.kwargs["fixed_cutoff"], NOW.replace(minute=0))
        self.assertEqual(self.capture.call_args.args[2], SCOPE)
        self.assertTrue(all(c.args[1] == "guangdong" for c in self.snapshot.call_args_list))
        self.assertTrue(SCOPE.report(self.home).is_file())
        self.assertFalse(any(self.home.glob("hainan*")))
        self.assertEqual(self.config.read_bytes(), initial)

    def test_scores_without_weather_or_inference_and_incompatible_scopes_rejected(self):
        result = self.command("--score-only-market=guangdong")
        self.assertEqual(result["mode"], "scores")
        self.assertEqual(result["assessment"]["portfolio"], [])
        self.assertEqual(result["assessment"]["allocation"]["status"], "no_pairs")
        self.assertNotIn("outlook", result)
        self.capture.assert_not_called()
        self.preview.assert_not_called()
        with patch("sys.stderr", StringIO()), self.assertRaises(SystemExit):
            self.command("--exclude-market=hainan")
        self.collect.assert_called_once()

    def test_failed_allocation_is_visible_without_losing_the_portfolio_review(self):
        self.collect.return_value = self._report(None, None, SCOPE.market, SCOPE.portfolio, NOW, None, [])
        self.collect.side_effect = None
        self.collect.return_value["rows"] = [_row(0)]
        with (patch("src.modeling.guangdong_allocation.assess", side_effect=ValueError("bad pair")),
              self.assertLogs(forward.logger, "ERROR"), self.assertRaises(RuntimeError)):
            self.command("--score-only-market=guangdong")
        saved = json.loads(SCOPE.report(self.home).read_text())
        self.assertEqual(saved["assessment"]["allocation"], {"status": "failed"})
        self.assertEqual(saved["assessment"]["portfolio"][0]["days"], 1)
        self.assertEqual(saved["assessment"]["portfolio"][0]["decision"], "hold")
        self.capture.assert_not_called()

    def test_local_writer_requires_manual_review_and_original_workbench_cutoff(self):
        def write(root, day):
            self.capture.assert_called_once()
            self.assertEqual(self.capture.call_args.kwargs["fixed_cutoff"], NOW.replace(minute=0))
            self.assertEqual(self.capture.call_args.args[2], SCOPE)
            return {"day": str(day), "status": "frozen"}

        writer = Mock(side_effect=write)
        for options in ({}, {"review": True, "score_only_markets": ["guangdong"]}):
            with self.assertRaisesRegex(ValueError, "手动广东"):
                forward.run(self.home, self.settings, allocation_writer=writer, **options)
        self.now = NOW.replace(hour=10)
        early = forward.run(self.home, self.settings, review=True, allocation_writer=writer)
        self.assertEqual(early["assessment"]["allocation"]["freeze"]["status"], "before_cutoff")
        writer.assert_not_called()
        self.capture.assert_not_called()
        self.now = NOW
        done = forward.run(self.home, self.settings, review=True, allocation_writer=writer)
        writer.assert_called_once_with(self.home, NOW.date() + timedelta(days=1))
        self.assertEqual(done["assessment"]["allocation"]["freeze"]["status"], "frozen")

    def test_writer_failure_preserves_scoring_and_does_not_retry_against_a_later_clock(self):
        writer = Mock(side_effect=ValueError("changed workbench"))
        with self.assertLogs(forward.logger, "ERROR"), self.assertRaises(RuntimeError):
            forward.run(self.home, self.settings, review=True, allocation_writer=writer)
        writer.assert_called_once()
        self.collect.assert_called_once()
        saved = json.loads(SCOPE.report(self.home).read_text())
        self.assertEqual(saved["assessment"]["allocation"]["freeze"]["status"], "failed")
        self.assertIn("fixed", saved)
        self.assertIn("outlook", saved)

    def test_partial_pair_only_exposes_a_subtotal(self):
        day, cutoff = NOW.date() + timedelta(days=1), NOW.replace(minute=0)
        report = self._report(None, None, SCOPE.market, SCOPE.portfolio, NOW, None, [])
        report["rows"] = [dict(fixed_cutoff="11:00:00", day=str(day), cutoff=cutoff.isoformat(),
                               frozen_at=NOW.isoformat(), ml_frozen_at=NOW.isoformat(), input_revision=1,
                               through="2026-12-25", roster=2, common=1, coverage={"workbench": 1, "ml": 1},
                               totals={"workbench": "24", "ml": "12"}, fallbacks={}, zeroed=0, month_absent=0)]
        fixed = outlook.fixed_summary(report, day, cutoff)
        self.assertIsNone(fixed["totals"])
        self.assertEqual(fixed["subtotals"], report["rows"][0]["totals"])

    def test_delta_is_latest_minus_fixed_for_same_full_book_and_method_only(self):
        day, cutoff = NOW.date() + timedelta(days=1), NOW.replace(minute=0)
        report = self._report(None, None, SCOPE.market, SCOPE.portfolio, NOW, None, [])
        base = dict(day=str(day), cohort="first", fixed_cutoff="11:00:00", cutoff=cutoff.isoformat(),
                    frozen_at=NOW.isoformat(), ml_frozen_at=NOW.isoformat(), input_revision=1,
                    through="2026-12-18", roster=4, common=4, coverage={"workbench": 4, "ml": 4},
                    totals={"workbench": "24", "ml": "12"}, fallbacks={"stale": 1}, zeroed=1, month_absent=1,
                    methods={"workbench": "base"}, hourly={"workbench": ["1"] * 24})
        latest = dict(day=str(day), cohort="first", status="complete", subtotal_hours=["2", "0"] + ["1"] * 22)
        report.update(rows=[base], outlook=dict(method="base", days=[latest]))
        fixed = outlook.fixed_summary(report, day, cutoff)
        self.assertEqual(fixed["weighted"], 1)
        change = fixed["latest_change"]
        self.assertEqual((change["daily_change_mwh"], change["absolute_change_mwh"]), ("0", "2"))
        self.assertEqual((change["peak_hour"], change["peak_change_mwh"]), (0, "1"))
        for incompatible in (dict(cohort="other"), dict(status="partial"), dict(day="2027-01-02")):
            report["outlook"]["days"] = [dict(latest, **incompatible)]
            self.assertNotIn("latest_change", outlook.fixed_summary(report, day, cutoff))
        report["outlook"] = dict(method="other", days=[latest])
        self.assertNotIn("latest_change", outlook.fixed_summary(report, day, cutoff))

    def test_outlook_failure_does_not_suppress_receipt_scoring(self):
        self.preview.side_effect = RuntimeError("broken")
        with self.assertLogs(forward.logger, "ERROR"), self.assertRaises(RuntimeError):
            self.command()
        report = json.loads(SCOPE.report(self.home).read_text())
        self.assertNotIn("outlook", report)
        self.assertEqual(report["through"], "2026-12-25")
        self.assertTrue(report["notes"])

    def test_update_trigger_limits_scope_and_recovers_on_partial_failure(self):
        with (patch.object(update_data, "_command") as command,
              patch.object(update_data, "_sync_inputs") as sync, patch("builtins.print")):
            def run(*extra):
                with patch("sys.argv", ["update-data", "--market", "guangdong", *extra]):
                    update_data.main()
                self.assertEqual(sync.call_args.args[1], ("guangdong",))
            run()
            command.assert_not_called()
            run("--review")
            cmd = "forward_validation"
            command.assert_called_once_with(cmd, "--guangdong-review")
            for failure in (None, "forecasts", "settlements"):
                command.reset_mock()
                def step(event, markets, **kwargs):
                    if failure:
                        event.failed_inputs.add("guangdong")
                    if failure == "settlements":
                        event.failed_settlements.add("guangdong")
                sync.side_effect = step
                run("--review", *([] if failure else ["--only", "settlements"]))
                if failure == "settlements":
                    command.assert_not_called()
                else:
                    command.assert_called_once_with(cmd, "--guangdong-review", "--score-only-market=guangdong")

    def test_review_cannot_expand_automation_or_hainan_scopes(self):
        for extra in ([], ["--market", "hainan"], ["--market", "guangdong", "--scheduled"],
                      ["--market", "guangdong", "--only", "weather"]):
            with (patch("sys.argv", ["update-data", "--review", *extra]), patch("sys.stderr", StringIO()),
                  patch.object(update_data, "_sync_inputs") as sync, self.assertRaises(SystemExit)):
                update_data.main()
            sync.assert_not_called()


class FixedCapture(TestCase):
    def test_unseen_account_does_not_freeze_a_false_zero(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        source = dict(revision=3, snapshot_id="s", date_from=date(2024, 1, 1))
        win = SimpleNamespace(history={}, source=source, received=NOW.date() - timedelta(days=1))
        with (patch.object(forward, "_clock", return_value=NOW), patch.object(forward, "local_connection"),
              patch.object(forward, "read_snapshot", return_value=nullcontext()),
              patch.object(forward.pattern_inputs, "_inputs", return_value=(source, {"members": ["new", "a"]})),
              patch.object(forward.similar_base, "operational", return_value=({"month_absent": ["new"]}, win)),
              patch.object(outlook, "observed_users", return_value=["a"]), self.assertRaisesRegex(NoReference, "1 户")):
            forward.capture(root, {}, SCOPE, NOW.date() + timedelta(days=1), fixed_cutoff=NOW.replace(minute=0))
        self.assertEqual(list(root.rglob("*.json.gz")), [])

    def test_same_slot_stays_pinned_after_input_change_and_rolling_run_is_separate(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        source = {"revision": 1, "snapshot_id": "old"}
        roster = {"members": ["a"]}
        cutoff = NOW.replace(minute=0)
        day = NOW.date() + timedelta(days=1)

        def build(conn, market, portfolio, delivery, at, **options):
            return ({"origin": {"day": str(day), "cutoff": at.isoformat()}, "curves": {"similar": {}}},
                    SimpleNamespace(source=source, history={}, valid={}))
        with (patch.object(forward, "_clock", return_value=NOW),
              patch.object(forward, "local_connection"),
              patch.object(forward, "read_snapshot", return_value=nullcontext()),
              patch.object(forward.pattern_inputs, "_inputs", return_value=(source, roster)),
              patch.object(forward.similar_base, "operational", side_effect=build) as prepared,
              patch.object(forward, "_curves", side_effect=lambda pack, *_: pack), patch("builtins.print")):
            forward.capture(root, {}, SCOPE, day, fixed_cutoff=cutoff)
            original, = root.rglob("forecast.json.gz")
            self.assertEqual(forward.load(original)["frozen_at"], NOW.isoformat())
            digest = original.read_bytes()
            source.update(revision=2, snapshot_id="new")
            forward.capture(root, {}, SCOPE, day, fixed_cutoff=cutoff)
            with patch.object(forward.model, "PREDICTION_VERSION", "new_model"), self.assertRaisesRegex(
                    NoReference, "原批次"):
                forward.capture(root, {}, SCOPE, day, fixed_cutoff=cutoff)
            with self.assertRaisesRegex(NoReference, "原批次"):
                forward.capture(root, {}, SCOPE, day, fixed_cutoff=cutoff.replace(hour=10))
            self.assertEqual(list(root.rglob("forecast.json.gz")), [original])
            prepared.assert_called_once()
            self.assertEqual(prepared.call_args.args[4], cutoff)
            forward.capture(root, {}, SCOPE, day)
            self.assertEqual(len(list(root.rglob("forecast.json.gz"))), 2)
            self.assertEqual(original.read_bytes(), digest)
            for invalid in (cutoff - timedelta(days=1), cutoff.replace(hour=12), cutoff.replace(tzinfo=None)):
                with self.assertRaises(ValueError):
                    forward.capture(root, {}, SCOPE, day, fixed_cutoff=invalid)
