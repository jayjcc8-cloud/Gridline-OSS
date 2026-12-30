from contextlib import nullcontext
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from src.markets import LOCAL
from src.modeling import similar_readiness as readiness
from src.modeling.load_patterns import DAY


class Readiness(TestCase):
    def setUp(self):
        self.scored = {"day": "2026-12-15", "lead_days": 1, "settlement_lag_days": 5, "target_kind": "工",
                       "status": "scored", "selection": "ready", "decision": "ready", "full_comparison": True,
                       "manual": {"error_mwh": "-2", "absolute_mwh": "10"},
                       "similar": {"error_mwh": "1", "absolute_mwh": "9"},
                       "saved_mwh": "1", "gross_saved_mwh": "-0.1"}

    def test_leads_coverage_and_offset_remain_separate(self):
        rows = [self.scored, dict(self.scored, day="2026-12-16", lead_days=4),
                dict(self.scored, day="2026-12-17", full_comparison=False, settlement_lag_days=4,
                     saved_mwh="-2", gross_saved_mwh="4", manual={"error_mwh": "2", "absolute_mwh": "7"}),
                dict(self.scored, day="2026-12-18", status="incomplete"),
                {"day": "2026-12-19", "status": "no_original"},
                {"day": "2026-12-20", "status": "not_frozen", "lead_days": 1}]
        summary = readiness.summarize(rows)
        r = summary["day_ahead"]
        self.assertEqual((r["days"], r["scored"], r["full_ready"]), (4, 2, 1))
        self.assertEqual((r["wins"], r["losses"], r["offset_days"]), (1, 1, 1))
        self.assertEqual((r["saved_mwh"], r["gross_saved_mwh"], r["worst_saved_mwh"]), ("-1", "3.9", "-2"))
        self.assertEqual(r["manual"], {"error_mwh": "0", "absolute_mwh": "17"})
        self.assertEqual(summary["day_ahead_selection_ready"]["scored"], 2)
        self.assertEqual(summary["day_ahead_full_ready"]["saved_mwh"], "1")
        self.assertEqual(len(summary["groups"]), 3)

    def test_single_support_has_separate_denominators_and_never_grants_release(self):
        supported = dict(self.scored, single_support={"status": "supported"}, decision="review", full_comparison=False)
        pending = dict(supported, day="2026-12-16", single_support={"status": "insufficient"}, status="pending")
        multi_day = dict(supported, day="2026-12-17", lead_days=3)
        paired = dict(self.scored, day="2026-12-18")
        summary = readiness.summarize([supported, pending, multi_day, paired])
        single = summary["day_ahead_single_support"]
        self.assertEqual(single["supported"]["days"], 1)
        self.assertEqual(single["supported"]["full_ready"], 0)
        self.assertNotIn("saved_mwh", single["insufficient"])
        self.assertEqual(summary["day_ahead"]["days"], 3)
        self.assertEqual(summary["day_ahead_full_ready"]["days"], 1)

    def test_direction_runs_keep_dates_and_show_coverage_drift(self):
        rows = [dict(self.scored, day=f"2026-12-{d}", algorithm="v3", scoring_cohort="u",
                     full_comparison=d != 16) for d in range(15, 19)]
        rows[-1]["scoring_cohort"] = "v"
        result = readiness.summarize(rows[::-1])["day_ahead_bias_runs"]
        auto, = result["similar"]
        manual, = result["manual"]
        self.assertEqual((auto["start"], auto["end"], auto["days"]), ("2026-12-15", "2026-12-18", 4))
        self.assertEqual((auto["direction"], auto["error_mwh"], auto["absolute_mwh"]), ("high", "4", "36"))
        self.assertEqual((auto["same_users"], auto["full_days"]), (False, 3))
        self.assertEqual((manual["direction"], manual["error_mwh"]), ("low", "-8"))

    def test_direction_runs_never_bridge_missing_labels_versions_or_flat_days(self):
        rows = [dict(self.scored, day=f"2026-12-{d}", algorithm="v3") for d in range(15, 20)]
        for change in ({"status": "incomplete"}, {"lead_days": 2}, {"algorithm": "v1"},
                       {"similar": {"error_mwh": "0"}}, {"similar": {"error_mwh": "-1"}}):
            cases = rows[:2]+[dict(rows[2], **change)]+rows[3:]
            self.assertEqual(readiness.bias_runs(cases, "similar"), [])
        self.assertEqual(readiness.bias_runs(rows[:2]+rows[3:], "similar"), [])
        self.assertIsNone(readiness.bias_runs(rows, "similar")[0]["same_users"])

    def test_empty_does_not_count_as_zero_error_and_cannot_double_count_dates(self):
        r = readiness.summarize([dict(self.scored, status="pending")])
        self.assertNotIn("saved_mwh", r["day_ahead"])
        with self.assertRaisesRegex(ValueError, "重复"):
            readiness.summarize([self.scored, self.scored])

    def test_late_or_missing_forecasts_are_visible_and_never_backfilled(self):
        day = date(2020, 1, 3)
        record = {"candidate_id": "id", "payload": {"cutoff": "2020-01-01T16:30:00+00:00"}}
        with (TemporaryDirectory() as temp, patch.object(readiness, "local_connection"),
              patch.object(readiness, "read_snapshot", return_value=nullcontext()),
              patch.object(readiness.selection_replay, "_archive", return_value={day: record}),
              patch.object(readiness.similar_pairs, "freeze_record") as freeze):
            report = readiness.run("guangdong", "test", day, day+DAY, Path(temp), capture=True)
        freeze.assert_not_called()
        self.assertEqual([r["status"] for r in report["daily"]], ["not_frozen", "no_original"])
        self.assertEqual(report["summary"]["day_ahead"]["days"], 1)

    def test_refused_today_survives_retry_and_delivery_without_forecast_or_labels(self):
        now = datetime.now(LOCAL)
        day = now.date()+DAY
        record = {"candidate_id": "id", "generated_at": now,
                  "payload": {"cutoff": now.isoformat(), "roster_version": "r", "settlement_revision": 1,
                              "input": {"snapshot_id": "s"}}}
        with (TemporaryDirectory() as temp, patch.object(readiness, "local_connection"),
              patch.object(readiness, "read_snapshot", return_value=nullcontext()),
              patch.object(readiness.similar_pairs, "local_connection"),
              patch.object(readiness.similar_pairs, "read_snapshot", return_value=nullcontext()),
              patch.object(readiness.similar_pairs.pattern_inputs, "_inputs",
                           return_value=({"revision": 1, "snapshot_id": "s"}, {"roster_version": "r"})),
              patch.object(readiness, "known_day_type", return_value="法-1"),
              patch.object(readiness.similar_pairs, "known_day_type", return_value="法-1"),
              patch.object(readiness.selection_replay, "_archive", return_value={day: record}),
              patch.object(readiness.similar_pairs, "assess") as assess,
              patch.object(readiness.similar_pairs, "freeze_record",
                           side_effect=readiness.similar_decision.NoReference("calendar", "日历未核")) as freeze):
            args = ("hainan", "test", day, day, Path(temp))
            report = readiness.run(*args, capture=True)
            self.assertEqual(report, readiness.run(*args, capture=True))
            self.assertEqual(report, readiness.run(*args))
            with patch.object(readiness, "datetime", wraps=datetime) as clock:
                clock.now.return_value = now+2*DAY
                self.assertEqual(report, readiness.run(*args, capture=True))
            self.assertEqual(report["summary"]["day_ahead"]["states"], {"refused": 1})
            self.assertEqual(report["summary"]["coverage"][0]["target_kind"], "法")
            self.assertEqual(report["daily"][0]["reasons"], ["calendar"])
            self.assertNotIn("saved_mwh", report["daily"][0])
            path, = (Path(temp)/"refused").glob("*.gz")
            self.assertEqual(readiness.persistence_forward.load(path)["decision"]["reasons"][0]["message"], "日历未核")
            freeze.assert_called_once()
            assess.assert_not_called()
            with patch.dict(record["payload"], roster_version="changed"), self.assertRaisesRegex(ValueError, "冲突"):
                readiness.run(*args)
            other = Path(temp)/"retry"
            altered = other/"refused"/path.name
            readiness.persistence_forward.save(altered, dict(readiness.persistence_forward.load(path), input_revision=True))
            with self.assertRaisesRegex(ValueError, "拒选记录"):
                readiness.run(*args[:-1], other)
            self.assertEqual(list(other.rglob("*.gz")), [altered])
            readiness.persistence_forward.save(Path(temp)/"auto"/path.name, {})
            with self.assertRaisesRegex(ValueError, "冲突"):
                readiness.run(*args)

    def test_operational_day_counts_do_not_select_only_scored_days(self):
        pending = dict(self.scored, day="2026-12-16", status="pending", generated_on_cutoff_date=True)
        refused = {"day": "2026-12-17", "lead_days": 1, "target_kind": "工", "status": "refused",
                   "reasons": ["coverage", "coverage"]}
        absent = {"day": "2026-12-18", "status": "no_original"}
        summary = readiness.summarize([self.scored, pending, refused, absent])
        cell, = summary["coverage"]
        self.assertEqual((cell["days"], cell["selection_ready"], cell["full_ready"], cell["same_cutoff_date"]),
                         (3, 2, 2, 1))
        self.assertEqual(cell["review_reasons"], {"coverage": 1})
        self.assertEqual(sum(summary["states"].values()), 4)
        self.assertEqual(summary["day_ahead"]["scored"], 1)

    def test_mismatched_pair_stops_before_reading_labels(self):
        item = {"market": "hainan", "portfolio": "test", "origin": {"day": "2026-12-15",
                "cutoff": "2026-12-14T20:00+08:00"}, "candidate_id": "wrong"}
        with (patch.object(readiness.similar_pairs.pattern_inputs, "_inputs", return_value=({}, {})),
              patch.object(readiness.similar_pairs, "pair", return_value=dict(item, candidate_id="original")),
              patch.object(readiness.similar_pairs, "assess") as assess,
              self.assertRaisesRegex(ValueError, "不一致")):
            readiness._measure(None, item, {}, {"payload": {}}, datetime.now(LOCAL), None)
        assess.assert_not_called()

    def test_algorithm_versions_and_usable_load_lags_do_not_share_groups(self):
        a = dict(self.scored, algorithm="v1", load_lag_days=6)
        b = dict(a, day="2026-12-16", algorithm="v2")
        c = dict(b, day="2026-12-17", load_lag_days=5)
        report = readiness.summarize([a, b, c])
        self.assertEqual(len(report["groups"]), 3)
        self.assertNotIn("saved_mwh", report["day_ahead"])
        self.assertEqual(report["day_ahead"]["by_algorithm"]["v2"]["saved_mwh"], "2")
        self.assertTrue(all(r["days"] == 1 for r in report["groups"]))

    def test_unverified_weather_stops_before_delivery_labels_even_with_comparisons(self):
        item = {"market": "hainan", "portfolio": "test", "origin": {"day": "2026-12-15",
                "cutoff": "2026-12-14T20:00+08:00"}}
        with (patch.object(readiness.similar_pairs.pattern_inputs, "_inputs", return_value=({}, {})),
              patch.object(readiness.similar_pairs, "pair", return_value=item),
              patch.object(readiness.similar_pairs.similar_replay, "reproduce",
                           side_effect=readiness.similar_days.UnverifiedWeather("迟到")),
              patch.object(readiness.similar_pairs, "assess") as assess):
            result = readiness._measure(None, item, {"load_comparisons": []}, {"payload": {}}, datetime.now(LOCAL), None)
        assess.assert_not_called()
        self.assertEqual(result["status"], "unverified_weather")
        self.assertNotIn("saved_mwh", result)

    def test_group_attribution_keeps_fixed_members_and_separates_lost_offsets(self):
        def predictions(first):
            return [str(first)]+["0"]*23

        manual = {u: predictions(10) for u in "abcdef"}
        auto = {u: predictions(11) for u in "abcde"} | {"f": predictions(10)}
        item = {"market": "hainan", "origin": {"day": "2026-12-15"},
                "predictions": {"manual": manual, "similar": auto}}
        bands = dict.fromkeys(manual, "medium")
        exposure = readiness.similar_marginal.paired_exposure(item["predictions"], bands)
        with patch.object(readiness.persistence_score, "actuals") as labels:
            for status in ("pending", "incomplete"):
                before = readiness._group_report(None, item, exposure, {"status": status})
                self.assertNotIn("outcome", before["alerts"][0])
            labels.assert_not_called()
            self.assertEqual(before["bands"], {"medium": 6})
            self.assertEqual(before["changed_users"], 5)
            for baseline, pattern in [(11, "lost_offset"), (9, "aligned_loss")]:
                actual = {**dict.fromkeys("abcde", predictions(baseline)), "f": predictions(4)}
                labels.return_value = (actual, {})
                score = dict(readiness.similar_pairs.compare(item["predictions"], actual), revision=42)
                after = readiness._group_report(None, item, exposure, score)
                self.assertEqual(before["exposure_id"], after["exposure_id"])
                self.assertEqual(after["alerts"][0]["outcome"]["pattern"], pattern)
            with self.assertRaisesRegex(ValueError, "归因与配对评分"):
                readiness._group_report(None, item, exposure, dict(score, saved_mwh=0))
            labels.return_value = ({}, {"f": "未到件"})
            with self.assertRaisesRegex(ValueError, "完整实绩"):
                readiness._group_report(None, item, exposure, score)
        bands["a"] = "low"
        split = readiness.similar_marginal.paired_exposure(item["predictions"], bands)
        self.assertEqual(split["counts"], {"small": 2})
        del bands["f"]
        with self.assertRaisesRegex(ValueError, "缺少"):
            readiness.similar_marginal.paired_exposure(item["predictions"], bands)
