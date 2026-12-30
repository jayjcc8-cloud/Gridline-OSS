from contextlib import nullcontext
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from src.markets import LOCAL
from src.modeling import persistence_forward, similar_days, similar_pairs, similar_replay
from src.modeling.load_patterns import DAY
from src.versions import fingerprint


class PairedDays(TestCase):
    def setUp(self):
        self.cutoff = datetime(2026, 12, 14, 10, tzinfo=LOCAL)
        self.delivery = date(2026, 12, 15)
        self.now = self.cutoff + 8*DAY
        origin = {"day": str(self.delivery), "cutoff": self.cutoff.isoformat(), "last": "2026-12-09",
                  "input_revision": 20, "snapshot_id": "a", "roster_version": "r"}
        self.source = {"available_at": self.cutoff.isoformat(), "unit": "MWh", "meter_scope": "user",
                       "revision": 20, "snapshot_id": "a"}
        self.pack = {"market": "guangdong", "portfolio": "test", "version": similar_days.VERSION,
                     "unit": "MWh", "origin": origin, "members": 5, "prospective": True,
                     "generated_at": self.cutoff.isoformat(),
                     "results": {"similar": {"predictions": {u: ["3"]*24 for u in "abce"},
                                             "missing": {"d": "缺样"}, "reference_dates": ["2026-12-01"]}}}
        users = [{"user_code": u, "meter_scope": "user", "gap": u == "c", "values": ["2"]*24} for u in "abcde"]
        self.manual = {"method": "manual_reference_days_v1", "scope": "roster", "market": "guangdong",
                       "portfolio": "test", "delivery_date": str(self.delivery), "unit": "MWh",
                       "cutoff": self.cutoff.isoformat(), "users": users, "params": {"shutdown_users": ["e"]},
                       "settlement_revision": 20, "input": self.source, "roster_version": "r",
                       "shared_reference_dates": ["2026-11-30"]}
        self.record = {"candidate_id": "id", "generated_at": self.cutoff, "payload": self.manual}
        self.item = self.pair()

    def pair(self):
        return dict(similar_pairs.pair(self.pack, self.record, self.source), frozen_at=self.cutoff.isoformat())

    def test_hainan_new_selection_needs_sync_but_frozen_and_closed_replay_use_original_cutoff(self):
        pack = dict(self.pack, market="hainan")
        with (
            TemporaryDirectory() as tmp,
            patch.object(similar_replay, "local_connection", return_value="dsn"),
            patch.object(similar_replay, "read_snapshot", return_value=nullcontext()),
            patch.object(similar_replay, "datetime", wraps=datetime) as clock,
            patch.object(similar_replay, "require_synced", side_effect=RuntimeError("尚未同步")) as gate,
            patch.object(similar_days, "build", return_value=pack.copy()) as build,
        ):
            clock.now.return_value = self.cutoff
            path = Path(tmp) / "selection.gz"
            for prospective in (True, False):
                with self.assertRaisesRegex(RuntimeError, "尚未同步"):
                    similar_replay.freeze(path, "hainan", "test", self.delivery, self.cutoff, prospective=prospective)
                gate.assert_called_once_with("dsn", cutoff=self.cutoff, through=self.delivery)
                gate.reset_mock()
            self.assertFalse(path.exists())
            build.assert_not_called()
            persistence_forward.save(path, pack)
            self.assertEqual(similar_replay.freeze(
                path, "hainan", "test", self.delivery, self.cutoff, prospective=True), pack)
            clock.now.return_value = self.now
            similar_replay.freeze(Path(tmp) / "historical.gz", "hainan", "test", self.delivery,
                                  self.cutoff, prospective=False)
            build.assert_called_once_with(None, "hainan", "test", self.delivery, self.cutoff)
            gate.assert_not_called()

    def test_same_origin_and_full_roster_before_pairing(self):
        self.assertEqual(self.item["excluded"], {"c": "manual_missing", "d": "auto_missing", "e": "override"})
        self.assertEqual(set(self.item["predictions"]["similar"]), {"a", "b"})
        for key, value in (("roster_version", "wrong"), ("settlement_revision", 21),
                           ("correction_of", "prior"), ("roster_evidence", {"retrospective": True}),
                           ("cutoff", self.now.isoformat())):
            with patch.dict(self.manual, {key: value}), self.assertRaises(ValueError):
                self.pair()
        self.manual["users"].pop()
        with self.assertRaisesRegex(ValueError, "完整名单"):
            self.pair()

    def test_empty_cohorts_count_without_scoring_or_changing_the_full_pair(self):
        with (patch.object(similar_pairs, "received_source") as labels,
              patch.object(similar_pairs.thermal_inputs, "source_at", return_value=self.source),
              patch.object(similar_pairs, "without_recent_actual", side_effect=lambda *args: set(args[-1]))):
            recent = similar_pairs.recent_subset(None, self.item)
            self.assertEqual(similar_pairs.assess(None, recent, self.now)["status"], "no_recent")
            self.assertEqual(set(self.item["predictions"]["manual"]), {"a", "b"})
            self.manual["params"]["shutdown_users"] = list("abcde")
            empty = self.pair()
            result = similar_pairs.assess(None, empty, self.now)
            self.assertEqual((result["status"], result["users"], result["excluded"]), ("no_common", 0, 5))
            self.assertNotIn("models", result)
            labels.assert_not_called()
            empty["excluded"].pop("b")
            with self.assertRaisesRegex(ValueError, "固定用户"):
                similar_pairs.assess(None, empty, self.now)

    def test_recent_is_a_separate_group_with_zero_load_eligible(self):
        days = []
        def actuals(conn, market, day, users, source):
            days.append(day)
            return ({"a": [0]*24} if len(days) == 2 else {}), {}
        with patch.object(similar_pairs.thermal_inputs, "source_at", return_value=self.source), \
                patch.object(similar_pairs.persistence_score, "actuals", side_effect=actuals):
            subset = similar_pairs.recent_subset(None, self.item)
        self.assertEqual(days, [date(2026, 12, 9)-n*DAY for n in range(7)])
        self.assertEqual(subset["parent"], fingerprint(self.item))
        self.assertEqual(subset["excluded"]["b"], "no_recent_actual")
        self.assertEqual(set(subset["predictions"]["manual"]), {"a"})
        self.assertEqual(len(self.item["predictions"]["manual"]), 2)

    def test_settle_rechecks_original_weather_and_recent_members_before_scoring(self):
        conn = Mock()
        conn.execute.return_value.fetchone.return_value = self.record
        with (TemporaryDirectory() as tmp, patch.object(similar_pairs, "local_connection"),
              patch.object(similar_pairs, "read_snapshot", return_value=nullcontext(conn)),
              patch.object(similar_pairs.pattern_inputs, "_inputs", return_value=(self.source, {})),
              patch.object(similar_pairs.similar_replay, "reproduce") as reproduce,
              patch.object(similar_pairs, "assess") as assess):
            root = Path(tmp)
            full, recent = (root/group/"forecast.gz" for group in ("pairs", "recent"))
            persistence_forward.save(root/"auto"/full.name, self.pack)
            persistence_forward.save(full, self.item)
            reproduce.side_effect = similar_days.UnverifiedWeather("迟到")
            with self.assertRaisesRegex(similar_days.UnverifiedWeather, "迟到"):
                similar_pairs.settle([full], root)
            reproduce.side_effect = None
            with (patch.object(similar_pairs.thermal_inputs, "source_at", return_value=self.source),
                  patch.object(similar_pairs, "without_recent_actual", return_value={"b"})):
                subset = similar_pairs.recent_subset(conn, self.item)
                similar_pairs.verify_files(conn, recent, subset)
                persistence_forward.save(recent, dict(subset, parent="wrong"))
                with self.assertRaisesRegex(ValueError, "近期配对"):
                    similar_pairs.settle([recent], root)
            assess.assert_not_called()

    def test_before_delivery_does_not_read_actuals_and_late_freeze_fails(self):
        report = similar_pairs.assess(None, self.item, self.cutoff)
        self.assertEqual(report["status"], "pending")
        self.item["frozen_at"] = self.now.isoformat()
        with self.assertRaisesRegex(ValueError, "时点"):
            similar_pairs.assess(None, self.item, self.now)

    def test_recent_settlement_checks_both_clocks_and_typed_contents_before_labels(self):
        tick = timedelta(microseconds=1)
        generated = self.cutoff + 2*tick
        self.record["generated_at"] = generated
        conn = Mock()
        conn.execute.return_value.fetchone.return_value = self.record
        with (TemporaryDirectory() as tmp, patch.object(similar_pairs, "local_connection"),
              patch.object(similar_pairs, "read_snapshot", return_value=nullcontext(conn)),
              patch.object(similar_pairs.pattern_inputs, "_inputs", return_value=(self.source, {})),
              patch.object(similar_replay, "reproduce"),
              patch.object(similar_pairs.thermal_inputs, "source_at", return_value=self.source),
              patch.object(similar_pairs, "without_recent_actual", return_value={"b"}),
              patch.object(similar_pairs, "received_source") as labels):
            for name, when in (("early", self.cutoff-tick), ("before-manual", generated-tick),
                               ("later", generated+tick), ("full-type", generated), ("recent-type", generated)):
                root = Path(tmp)/name
                parent = dict(self.pair(), frozen_at=when.isoformat())
                if name == "full-type":
                    parent["members"] = 5.0
                recent = dict(similar_pairs.recent_subset(conn, parent), frozen_at=generated.isoformat())
                if name == "recent-type":
                    recent["members"] = 5.0
                path = root/"recent"/"case.gz"
                persistence_forward.save(root/"auto"/path.name, self.pack)
                persistence_forward.save(root/"pairs"/path.name, parent)
                persistence_forward.save(path, recent)
                with self.subTest(name=name), self.assertRaisesRegex(ValueError, "时点|近期配对|人工对照"):
                    similar_pairs.settle([path], root/"scores")
                self.assertFalse((root/"scores").exists())
            labels.assert_not_called()

    def test_recent_retry_keeps_initial_time_and_rejects_a_later_parent(self):
        with (TemporaryDirectory() as tmp, patch.object(similar_pairs, "datetime", wraps=datetime) as clock,
              patch.object(similar_pairs.thermal_inputs, "source_at", return_value=self.source),
              patch.object(similar_pairs, "without_recent_actual", return_value=set())):
            path = Path(tmp)/"recent.gz"
            recent = similar_pairs.recent_subset(None, self.item)
            clock.now.return_value = self.cutoff
            saved = similar_pairs.save_pair(path, recent)
            similar_pairs.verify_recent(None, self.item, saved)
            before = path.read_bytes()
            clock.now.return_value = self.now
            self.assertEqual(similar_pairs.save_pair(path, recent), saved)
            with self.assertRaises(ValueError):
                similar_pairs.save_pair(path, dict(recent, members=5.0))
            with self.assertRaises(ValueError):
                similar_pairs.save_pair(path, dict(recent, frozen_at=(self.cutoff+timedelta(microseconds=1)).isoformat()))
            self.assertEqual(path.read_bytes(), before)

    def test_trial_and_automatic_retry_reject_equal_numbers_of_another_type(self):
        with TemporaryDirectory() as tmp:
            auto, trial = Path(tmp)/"auto.gz", Path(tmp)/"trial.gz"
            persistence_forward.save(auto, dict(self.pack, prospective=1))
            with self.subTest("flag"), self.assertRaisesRegex(ValueError, "不能覆盖"):
                similar_replay.freeze(auto, "guangdong", "test", self.delivery, self.cutoff, prospective=True)
            expected = {"baseline_id": fingerprint(self.pack), "segments": [{"start": 0, "weight": Decimal("1")}]}
            saved = similar_replay.freeze_trial(trial, expected, self.cutoff, self.delivery, self.cutoff, capture=True)
            before = trial.read_bytes()
            self.assertEqual(similar_replay.freeze_trial(
                trial, expected, self.cutoff, self.delivery, self.now, capture=True), saved)
            for start in (False, 0.0):
                changed = dict(expected, segments=[{"start": start, "weight": "1"}])
                with self.subTest(start=start), self.assertRaisesRegex(ValueError, "派生试验"):
                    similar_replay.freeze_trial(trial, changed, self.cutoff, self.delivery, self.now, capture=False)
            self.assertEqual(trial.read_bytes(), before)
            early = Path(tmp)/"early.gz"
            with self.assertRaises(ValueError):
                similar_replay.freeze_trial(early, expected, self.cutoff, self.delivery,
                                            self.cutoff-timedelta(microseconds=1), capture=True)
            self.assertFalse(early.exists())

    def test_partial_revision_is_not_scored_and_cancellation_is_explicit(self):
        with patch.object(similar_pairs, "received_source", return_value=self.source), \
                patch.object(similar_pairs.persistence_score, "actuals") as labels:
            labels.return_value = ({"a": [Decimal(1)]*24}, {"b": "未到件"})
            report = similar_pairs.assess(None, self.item, self.now)
            self.assertEqual(report["status"], "incomplete")
            self.assertNotIn("models", report)
            self.assertNotIn("saved_mwh", report)
            self.assertEqual(report["partial_bounds"]["portfolio_mwh"], [-48, 48])
            self.assertEqual(report["partial_bounds"]["gross_mwh"], [-48, 0])
            labels.return_value = ({"a": [Decimal(1)]*24, "b": [Decimal(5)]*24}, {})
            report = similar_pairs.assess(None, self.item, self.now)
            self.assertEqual((report["status"], report["saved_mwh"], report["gross_saved_mwh"]), ("scored", 48, 0))
            self.assertEqual(report["models"]["similar"]["profile"]["wape_pct"], "0")
            self.source["meter_scope"] = "other"
            with self.assertRaisesRegex(ValueError, "口径"):
                similar_pairs.assess(None, self.item, self.now)

    def test_unknown_signed_load_can_reverse_total_even_when_its_forecasts_match(self):
        p = {"manual": {"a": ["2"]*24, "b": ["0"]*24}, "similar": {"a": ["3"]*24, "b": ["0"]*24}}
        y = {"a": [Decimal(3)]*24}
        limits = similar_pairs.partial_bounds(p, y)
        self.assertEqual(limits["gross_mwh"], [24, 24])
        self.assertEqual(limits["portfolio_mwh"], [-24, 24])
        for i, value in enumerate((-10, 10)):
            result = similar_pairs.compare(p, {**y, "b": [Decimal(value)]*24})
            self.assertEqual(result["saved_mwh"], limits["portfolio_mwh"][i])
            self.assertEqual(result["gross_saved_mwh"], 24)
        with self.assertRaisesRegex(ValueError, "部分用户"):
            similar_pairs.partial_bounds(p, {**y, "b": y["a"]})

    def test_offsetting_missing_accounts_have_uncertain_gross_but_equal_totals(self):
        p = {"manual": {"a": [1]*24, "b": [2]*24, "c": [-2]*24},
             "similar": {"a": [1]*24, "b": [-1]*24, "c": [1]*24}}
        result = similar_pairs.partial_bounds(p, {"a": [0]*24})
        self.assertEqual(result["portfolio_mwh"], [0, 0])
        self.assertEqual(result["gross_mwh"], [-144, 144])

    def test_alternative_pair_respects_fixed_users_and_immutable_scores(self):
        predictions = {"baseline": {"a": ["3"]*24}, "robust": {"a": ["2"]*24}}
        def assess():
            return similar_pairs.score_frozen(None, "guangdong", self.delivery, self.now, "user", predictions,
                                              {"status": "pending", "pair": "test"}, methods=("baseline", "robust"))
        with TemporaryDirectory() as tmp, patch.object(similar_pairs, "received_source", return_value=self.source), \
                patch.object(similar_pairs.persistence_score, "actuals") as labels:
            root = Path(tmp)
            labels.return_value = ({}, {"a": "未到件"})
            similar_pairs.save_score(assess(), root)
            self.assertFalse(list(root.iterdir()))
            labels.return_value = ({"a": [Decimal(1)]*24}, {})
            report = assess()
            self.assertEqual(set(report["models"]), {"baseline", "robust"})
            self.assertEqual(report["saved_mwh"], 24)
            similar_pairs.save_score(report, root)
            similar_pairs.save_score(assess(), root)
            self.assertEqual(len(list(root.iterdir())), 1)
            with self.assertRaisesRegex(ValueError, "评分变化"):
                similar_pairs.save_score({**report, "saved_mwh": 0}, root)
            predictions["robust"].clear()
            with self.assertRaisesRegex(ValueError, "固定用户"):
                assess()

    def test_three_day_mean_keeps_precision_through_portfolio_cancellation(self):
        third = "0."+"3"*28
        a = [third]+["0"]*23
        b = ["1000"]+["0"]*23
        p = {"manual": {"a": a, "b": b}, "similar": {"a": ["0"]*24, "b": b}}
        result = similar_pairs.compare(p, p["similar"])
        self.assertEqual(result["saved_mwh"], Decimal(third))
        self.assertEqual(result["gross_saved_mwh"], Decimal(third))

    def test_existing_pair_is_not_replaced_on_retry(self):
        with TemporaryDirectory() as tmp, patch.object(similar_pairs, "datetime", wraps=datetime) as clock:
            clock.now.return_value = self.now
            path = Path(tmp)/"test.json.gz"
            persistence_forward.save(path, self.item)
            self.assertEqual(similar_pairs.save_pair(path, self.item), self.item)
            with self.assertRaises(ValueError):
                similar_pairs.save_pair(path, {**self.item, "candidate_id": "another"})
            self.assertEqual(persistence_forward.load(path), self.item)
            clock.now.return_value = self.cutoff-timedelta(microseconds=1)
            with self.assertRaisesRegex(ValueError, "时点"):
                similar_pairs.save_pair(path, self.item)

    def test_effective_date_travels_with_v2_and_legacy_pair_is_unchanged(self):
        self.assertNotIn("load_through", self.item)
        self.pack.update(load_through="2026-12-08", quarantined_dates=["2026-12-09"])
        item = self.pair()
        self.assertEqual(item["load_through"], "2026-12-08")
        self.assertEqual(item["origin"]["last"], "2026-12-09")
        self.assertEqual(item["predictions"], self.item["predictions"])

    def test_standalone_uses_every_forecast_user_and_reports_no_manual_gain(self):
        with (TemporaryDirectory() as temp, patch.object(similar_pairs.thermal_inputs, "source_at", return_value=self.source),
              patch.object(similar_pairs.similar_replay, "reproduce") as reproduce,
              patch.object(similar_pairs, "received_source", return_value=self.source),
              patch.object(similar_pairs.persistence_score, "actuals") as labels):
            def assess(now=self.now):
                return similar_pairs.assess_automatic(None, self.pack, now)
            self.assertEqual(assess(self.cutoff)["status"], "pending")
            labels.assert_not_called()
            actual = {u: [Decimal(1 if u in "ab" else 5)]*24 for u in "abce"}
            labels.return_value = ({"a": actual["a"]}, dict.fromkeys("bce", "未到件"))
            self.assertEqual(assess()["status"], "incomplete")
            labels.return_value = (actual, {})
            report = assess()
            self.assertEqual((report["cohort"], report["users"], report["excluded"]), ("automatic_only", 4, 1))
            self.assertEqual(Decimal(report["profile"]["absolute_mwh"]), 0)
            self.assertEqual(Decimal(report["gross_mwh"]), 192)
            self.assertFalse({"saved_mwh", "gross_saved_mwh", "wins", "pair"} & report.keys())
            similar_pairs.save_score(report, Path(temp))
            similar_pairs.save_score(assess(), Path(temp))
            self.assertEqual(len(list(Path(temp).glob("auto-*.gz"))), 1)
            labels.reset_mock()
            reproduce.side_effect = ValueError("未能原样复现")
            with self.assertRaisesRegex(ValueError, "原样复现"):
                assess()
            with patch.dict(self.pack, generated_at=self.now.isoformat()), self.assertRaisesRegex(ValueError, "交付前"):
                assess()
            labels.assert_not_called()

    def test_actual_forecast_updates_score_only_on_identical_coverage(self):
        refs = ["2026-11-24"]
        self.pack["forecast_update"] = {"changed": True, "previous_dates": refs}
        prior = {u: ["2"]*24 for u in "abce"}
        self.pack["results"]["previous_weather"] = {"reference_dates": refs, "predictions": prior}
        with (patch.object(similar_pairs.thermal_inputs, "source_at", return_value=self.source),
              patch.object(similar_pairs.similar_replay, "reproduce"),
              patch.object(similar_pairs, "received_source", return_value=self.source),
              patch.object(similar_pairs.persistence_score, "actuals") as labels):
            def assess():
                return similar_pairs.assess_automatic(None, self.pack, self.now)
            labels.return_value = ({u: [Decimal(2)]*24 for u in "abce"}, {})
            report = assess()
            self.assertNotIn("saved_mwh", report)
            self.assertEqual(Decimal(report["profile"]["absolute_mwh"]), 96)
            self.assertEqual(Decimal(report["weather_comparison"]["saved_mwh"]), -96)
            self.assertEqual(Decimal(report["weather_comparison"]["gross_saved_mwh"]), -96)
            prior["d"] = prior.pop("b")
            report = assess()
            self.assertEqual(report["weather_comparison"], {"status": "coverage_changed", "lost": ["d"], "gained": ["b"]})
            self.assertEqual(Decimal(report["profile"]["absolute_mwh"]), 96)
            del self.pack["results"]["previous_weather"]
            with self.assertRaisesRegex(ValueError, "换日记录"):
                assess()
