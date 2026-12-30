import json
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, time, timedelta
from decimal import Decimal
from importlib.util import find_spec
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import patch

from src import update_data
from src.markets import LOCAL
from src.modeling import forward_scores, forward_validation, hainan_focus
from tests.hainan_models import hainan_forward as study
from src.modeling import hainan_priority as model
from tests.hainan_models import hainan_run_hours as industrial
from src.versions import frozen_json, load_frozen

CUT = datetime(2026, 12, 22, 21, tzinfo=LOCAL)
DAY = timedelta(days=1)


class HainanForward(TestCase):
    def setUp(self):
        self.enterContext(patch.object(update_data.primary, "CONFIG", None))
        self.enterContext(patch.object(study, "read_snapshot", return_value=nullcontext()))
        self.ledger = self.enterContext(patch.object(industrial.forecast_load, "batches", return_value={}))
        self.home = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch("builtins.print"))

    def test_focus_users_require_a_complete_unique_local_mapping(self):
        path = self.home / "users.json"
        with self.assertRaisesRegex(ValueError, "恢复海南研究名单"):
            hainan_focus.load_users(path)
        users = {name: f"{i:014d}" for i, name in enumerate(hainan_focus.NAMES)}
        path.write_text(json.dumps(users))
        self.assertEqual(hainan_focus.load_users(path), users)
        for bad in ({}, {**users, "样本户G": users["样本户A"]}, {**users, "样本户G": "bad"}):
            path.write_text(json.dumps(bad))
            with self.assertRaisesRegex(ValueError, "九个简称"):
                hainan_focus.load_users(path)

    @skipUnless(find_spec("numpy"), "使用负荷实验环境运行")
    def test_ranking_uses_only_completed_history_and_protects_zeros(self):
        end = CUT.date() - 4 * DAY
        dates = [end - i * DAY for i in range(40)]
        target = CUT.date() + DAY
        history = {
            u: {d: {"amounts": [100 + i * k] * 24} for i, d in enumerate(dates)}
            for k, u in enumerate("abcd")
        }
        history["a"][target] = {"amounts": [10**8] * 24}
        forecast = {
            "blocks": [23] * 4,
            "issued_at": CUT.isoformat(),
            "available_at": CUT.isoformat(),
        }
        window = SimpleNamespace(
            day=target,
            cutoff=CUT,
            end=end,
            cities=dict.fromkeys(history, "c"),
            history=history,
            valid={u: set(h) for u, h in history.items()},
            calendar=dict.fromkeys(dates, "工"),
            observed={"c": {d: [23] * 4 for d in dates}},
            issued={"c": {target: forecast}},
        )
        base = {u: ["1"] * 24 for u in history}
        base["c"] = ["0"] * 24
        result, evidence = model.predict(window, base)
        self.assertEqual(set(evidence), {"c", "d"})
        self.assertEqual([u for u in base if base[u] != result[u]], ["d"])
        self.assertAlmostEqual(
            float(result["d"][0]), 0.5 + 0.5 * evidence["d"]["regression"][0]
        )
        self.assertEqual(max(evidence["d"]["training_dates"]), end)
        self.assertFalse(evidence["d"]["outside_blocks"])
        forecast["blocks"] = [22, 23, 23, 25]
        _, evidence = model.predict(window, base)
        self.assertEqual(evidence["d"]["outside_blocks"], [0, 18])
        forecast["available_at"] = (CUT + DAY).isoformat()
        with self.assertRaisesRegex(ValueError, "晚于"):
            model.predict(window, base)
        window.issued = {}
        self.assertEqual(model.predict(window, base)[0], base)

    def test_missing_lead_retries_original_cutoff_and_never_overwrites(self):
        def build(_, day, cut):
            if day == CUT.date() + 3 * DAY:
                raise study.NoReference("weather", "预报不足")
            return {"origin": {"day": str(day), "cutoff": cut.isoformat()}}, None, {}

        with (
            patch.object(
                forward_validation, "_clock", return_value=CUT + timedelta(minutes=5)
            ),
            patch.object(study, "_prepare_primary", side_effect=build) as make,
            patch.object(study, "require_synced") as gate,
        ):
            study.capture(self.home, None, CUT, "pilot")
            gate.assert_called_once_with(None, cutoff=CUT, through=CUT.date() + 7 * DAY)
            gate.reset_mock()
            folder = self.home / "pilot" / str(CUT.date())
            old = (folder / "1.json.gz").read_bytes()
            self.assertEqual(len(list(folder.glob("*.gz"))), 6)
            make.reset_mock()
            make.side_effect = None
            make.return_value = ({
                "origin": {"day": str(CUT.date() + 3 * DAY), "cutoff": CUT.isoformat()}
            }, None, {})
            study.capture(self.home, None, CUT + timedelta(minutes=2), "pilot")
            gate.assert_called_once_with(None, cutoff=CUT, through=CUT.date() + 3 * DAY)
            make.assert_called_once_with(None, CUT.date() + 3 * DAY, CUT)
            self.assertEqual((folder / "1.json.gz").read_bytes(), old)
            self.assertEqual(
                load_frozen(folder / "3.json.gz")["origin"]["cutoff"], CUT.isoformat()
            )

    def test_evening_contract_overlap_keeps_only_independently_verified_december_leads(self):
        cutoff = CUT.replace(day=28)
        folder = self.home / "daily" / str(cutoff.date())
        overlap = study.ContractOverlap("合同重叠")

        def build(_, day, cut):
            return {"origin": {"day": str(day), "cutoff": cut.isoformat()}}, None, {}

        with (patch.object(forward_validation, "_clock", return_value=cutoff + timedelta(minutes=7)),
              patch.object(study, "_prepare_primary", side_effect=build) as make,
              patch.object(study, "require_synced", side_effect=[overlap, None]) as gate):
            self.assertEqual(study.capture(self.home, "dsn", cutoff, "daily"), ["合同重叠"])
            self.assertEqual([c.kwargs for c in gate.call_args_list], [
                dict(cutoff=cutoff, through=cutoff.date() + n * DAY) for n in (7, 3)])
            self.assertEqual([c.args[1] for c in make.call_args_list], [cutoff.date() + n * DAY for n in (2, 3)])
            self.assertEqual(json.loads((folder / "missing.json").read_text()),
                             {str(n): "合同重叠" for n in range(4, 8)})
            original = {p.name: p.read_bytes() for p in folder.glob("*.json.gz")}
            self.assertEqual(set(original), {"2.json.gz", "3.json.gz"})
            gate.side_effect = overlap
            with self.assertRaises(study.ContractOverlap):
                study.capture(self.home, "dsn", cutoff, "daily")
            gate.side_effect = None
            self.assertEqual(study.capture(self.home, "dsn", cutoff, "daily"), [])
            self.assertEqual(len(list(folder.glob("*.json.gz"))), 6)
            self.assertEqual(json.loads((folder / "missing.json").read_text()), {})
            self.assertEqual({p: (folder / p).read_bytes() for p in original}, original)

    def test_contract_overlap_cannot_mask_a_failed_december_cutoff_or_shorten_a_pilot(self):
        cutoff = CUT.replace(day=28)
        overlap = study.ContractOverlap("合同重叠")
        with (patch.object(study, "require_synced",
                           side_effect=[overlap, study.SyncRequired("当时分时缺失"), overlap]) as gate,
              patch.object(study, "_prepare_primary") as make):
            with self.assertRaisesRegex(study.SyncRequired, "当时分时缺失.*合同重叠"):
                study.capture(self.home, "dsn", cutoff, "daily")
            with self.assertRaises(study.ContractOverlap):
                study.capture(self.home, "dsn", cutoff, "pilot")
            self.assertEqual(gate.call_count, 3)
            make.assert_not_called()
            self.assertFalse(list(self.home.iterdir()))

    def test_revision_from_partial_to_complete_and_no_pilot_in_summary(self):
        noon = CUT.replace(hour=12)
        source = {
            "date_to": "2026-12-23",
            "available_at": noon.isoformat(),
            "meter_scope": "m",
            "revision": 2,
            "snapshot_id": "s",
        }
        curves = {
            "workbench": {"a": ["12"] * 24, "b": ["0"] * 24},
            "priority": {"a": ["10"] * 24, "b": ["0"] * 24},
        }
        batch = {
            "version": model.VERSION,
            "parameters": model.PARAMETERS,
            "market": "hainan",
            "portfolio": model.PORTFOLIO,
            "origin": {
                "day": "2026-12-23",
                "cutoff": noon.isoformat(),
                "input_revision": 1,
            },
            "baseline": "workbench",
            "curves": curves,
            "evidence": {},
            "members": 2,
            "missing": {},
            "source": source,
            "load_through": "2026-12-18",
        }
        at = noon + 5 * DAY
        with (
            patch.object(study, "LEADS", [1]),
            patch.object(study, "_prepare_primary", return_value=(batch, None, {})),
            patch.object(forward_validation, "_clock", return_value=noon),
            patch.object(study, "received_source", return_value=source),
            patch.object(forward_scores, "receipt_times", return_value=[at]) as times,
            patch.object(forward_scores.similar_pairs, "received_labels") as labels,
        ):
            for kind in ("pilot", "day_ahead"):
                study.capture(self.home, None, noon, kind)
            self.assertFalse(study.report(self.home, None, noon, noon.date(), noon.date())["summary"])
            labels.assert_not_called()
            labels.return_value = (source, {"a": [Decimal(10)] * 24}, {"b": "缺段"})
            data = study.report(self.home, None, at, noon.date(), noon.date())
            self.assertEqual(len(data["summary"]), 2)
            item = data["summary"][1]
            self.assertEqual(
                (item["days"], item["status"], item["resolved"], item["saved_mwh"]),
                (1, "incomplete", 4, 48),
            )
            source["revision"] = 3
            times.return_value = [at + DAY]
            labels.return_value = (
                source,
                {"a": [Decimal(10)] * 24, "b": [Decimal(-1)] * 24},
                {},
            )
            data = study.report(self.home, None, at + DAY, noon.date(), noon.date())
            item = data["summary"][1]
            self.assertEqual((item["days"], item["status"]), (1, "scored"))
            self.assertEqual(item["user_wape"], Decimal(100) / 11)
            self.assertEqual(item["wape"], Decimal(100) / 9)
            self.assertEqual(data["rows"][0]["revisions"], 2)
            study.report(self.home, None, at + 2 * DAY, noon.date(), noon.date())
            self.assertEqual(labels.call_count, 4)

    @staticmethod
    def two_versions(conn, day, cutoff):
        return {
            "origin": {"day": str(day), "cutoff": cutoff.isoformat(), "input_revision": 7},
            "source": {"available_at": cutoff.isoformat(), "meter_scope": "m"},
            "load_through": str(cutoff.date() - 4 * DAY),
            "members": 2, "missing": {}, "baseline": "workbench",
            "methods": {"workbench": "base", "priority": model.VERSION},
            "curves": {
                "workbench": {industrial.SITE_G: ["5"] * 24, "other": ["3"] * 24},
                "priority": {industrial.SITE_G: ["4"] * 24, "other": ["2"] * 24},
            },
        }

    @patch.object(industrial, "compare")
    def test_overlay_preserves_priority_even_if_site_g_is_ranked(self, compare):
        batch = self.two_versions(None, CUT.date() + DAY, CUT)
        base = batch["curves"]["workbench"]
        prior = batch["curves"]["priority"]
        for lead in range(4, 8):
            self.assertEqual(industrial.site_g_overlay(None, batch, lead)[0], prior)
        compare.assert_not_called()
        compare.return_value = {"changed": False, "reduced": False}
        self.assertEqual(industrial.site_g_overlay(None, batch, 1)[0], prior)
        compare.side_effect = industrial.HistoryUnavailable("缺日")
        self.assertEqual(industrial.site_g_overlay(None, batch, 1), (prior, "缺日"))
        compare.side_effect = ValueError("版本有误")
        with self.assertRaisesRegex(ValueError, "版本有误"):
            industrial.site_g_overlay(None, batch, 1)
        base[industrial.SITE_G] = prior[industrial.SITE_G] = ["0"] * 24
        self.assertEqual(industrial.site_g_overlay(None, batch, 1)[0], prior)
        del base[industrial.SITE_G], prior[industrial.SITE_G]
        self.assertEqual(industrial.site_g_overlay(None, batch, 1)[0], prior)

    def prepared(self, conn, day, cutoff):
        window = SimpleNamespace(day=day, cutoff=cutoff, end=cutoff.date() - 4 * DAY, issued={}, cities={})
        return self.two_versions(conn, day, cutoff), window, {}

    @staticmethod
    def layered_fixture(window, profiles, baseline, site_g):
        curves = dict(baseline)
        if site_g is not None:
            curves[industrial.SITE_G] = site_g
        return curves, {u: {"mode": "base"} for u in curves}

    def test_preview_and_replay_use_the_same_curves_without_freezing(self):
        day = CUT.date() + DAY
        now = CUT + 6 * DAY
        labels = ({"revision": 9}, {industrial.SITE_G: [Decimal(1)] * 24}, {"other": "未到件"})
        with (
            patch.object(study.layered, "predict", side_effect=self.layered_fixture),
            patch.object(model, "prepare", side_effect=self.prepared) as make,
            patch.object(industrial, "compare", return_value={"changed": True, "candidate": [1.] * 24}),
            patch.object(study.similar_pairs, "received_labels", return_value=labels) as actual,
            patch.object(forward_validation, "_freeze") as freeze,
        ):
            preview = study.trial_row(None, day, CUT)
            actual.assert_not_called()
            self.assertEqual([Decimal(v) for v in preview["totals"].values()], [192, 144, 72, 96, 96])
            result = study.replay(None, day, day, [1, 4, 1], now)
            self.assertEqual([c.args[2] for c in make.call_args_list], [CUT, CUT, CUT - 3 * DAY])
            self.assertEqual(result["rows"][0]["totals"], preview["totals"])
            self.assertEqual(result["rows"][0]["covered"], 1)
            v4 = [r for r in result["summary"] if r["method"] == study.V4]
            self.assertEqual([r["daily_wape"] for r in v4], [0, 400])
            self.assertEqual([r["daily_user_wape"] for r in v4], [0, 400])
            self.assertEqual(result["rows"][1]["gap"], 8)
            v3 = [r for r in result["summary"] if r["method"] == study.V3]
            self.assertEqual([r["vs_priority_mwh"] for r in v3], [72, 0])
            self.assertEqual([r["status"] for r in v3], ["incomplete"] * 2)
            with self.assertRaises(ValueError):
                study.replay(None, day, now.date(), [1], now)
            midday = CUT.replace(hour=12)
            early = study.replay(None, day, day, [1, 4], now, cutoff_time=midday.time())
            self.assertEqual([r["cutoff"] for r in early["rows"]], [midday, midday - 3 * DAY])
            self.assertEqual([c.args[2] for c in make.call_args_list[-2:]], [midday, midday - 3 * DAY])
            self.assertEqual(study.CLOCK, CUT.time())
            with self.assertRaisesRegex(ValueError, "北京时间"):
                study.replay(None, day, day, [1], now, cutoff_time=midday.timetz())
            freeze.assert_not_called()

    @staticmethod
    def event_window(day, cutoff):
        end = cutoff.date() - 4 * DAY
        history = {end - i * DAY: {"amounts": [Decimal(i == 0)] * 24} for i in range(4)}
        return SimpleNamespace(day=day, cutoff=cutoff, end=end, received=end, cities={}, issued={}, observed={},
                               history={"other": history}, valid={"other": set(history)}, issues={},
                               calendar=dict.fromkeys(history, "工"))

    def primary_inputs(self, conn, day, cutoff, *, include_ranked, base_only, pinned_batches=None):
        self.assertTrue(include_ranked and base_only)
        batch = self.two_versions(conn, day, cutoff)
        batch.update(version=model.VERSION, parameters=model.PARAMETERS, portfolio=model.PORTFOLIO,
                     market="hainan", ranked_users=["other"], reference_weights={},
                     members=3, missing={"no_sample": "缺样"})
        if pinned_batches:
            batch["origin"]["user_hourly_batches"] = pinned_batches
        return batch, self.event_window(day, cutoff), {"other": {"source_names": ["仅本机查看"]}}

    def primary_fixture(self):
        get = self.enterContext(patch.object(model, "prepare", side_effect=self.primary_inputs))
        self.enterContext(patch.object(industrial, "site_g_candidate", return_value=(None, "未触发")))
        self.enterContext(patch.object(study.layered, "predict", return_value=(
            {industrial.SITE_G: ["5"] * 24, "other": ["3"] * 24},
            {industrial.SITE_G: {"mode": "keep"}, "other": {"mode": "state"}})))
        self.enterContext(patch.object(study.hainan_behavior, "plan",
                                      return_value=({study.PRIMARY: {"other": ["1"] * 24}}, {})))
        return get

    def test_primary_replay_pairs_workbench_and_preserves_coverage_clock_and_signed_errors(self):
        prepare = self.primary_fixture()
        day, now = CUT.date() + DAY, CUT + 7 * DAY
        actual = ({"revision": 8, "user_hourly_batch": 9}, {"other": [Decimal(2)] * 24},
                  {industrial.SITE_G: "未到件"})
        pending = ({"revision": 8}, {}, {"other": "未到件", industrial.SITE_G: "未到件"})
        with (
            patch.object(study.similar_pairs, "received_labels", side_effect=[actual, actual, pending]) as labels,
            patch.object(forward_validation, "_freeze", side_effect=AssertionError),
            patch.object(study, "build", side_effect=AssertionError),
        ):
            preview = study.trial_row(None, day, CUT.replace(hour=12), primary=True)
            labels.assert_not_called()
            self.assertEqual(set(preview["totals"]), {study.PRIMARY})
            result = study.replay(None, day, day, [3, 1, 1], now, primary=True)
            self.assertEqual([r["cutoff"] for r in result["rows"]], [CUT.replace(hour=12), CUT - 2 * DAY])
            self.assertEqual(result["baseline"], "workbench")
            self.assertEqual(result["primary_version"], study.hainan_behavior.VERSION)
            self.assertEqual(result["rows"][0]["user_hourly_batch"], 9)
            self.assertEqual(result["rows"][0]["totals"][study.PRIMARY], preview["totals"][study.PRIMARY])
            self.assertEqual([s["method"] for s in result["summary"]], ["workbench", study.PRIMARY] * 2)
            for s in result["summary"]:
                self.assertEqual((s["roster_user_days"], s["forecast_user_days"], s["scored_user_days"]), (3, 2, 1))
                self.assertEqual(s["status"], "incomplete")
                self.assertEqual(s["wape"], 50)
                self.assertEqual(s["net_mwh"], 24 if s["method"] == "workbench" else -24)
                self.assertEqual(s["net_mwh"], s["over_mwh"] - s["under_mwh"])
            gap = study.replay(None, day, day, [1], now, primary=True, cutoff_time=time(11))
            self.assertEqual(prepare.call_args.args[2], CUT.replace(hour=11))
            self.assertEqual(gap["rows"][0]["status"], "pending")
            self.assertEqual(gap["summary"], [])
            self.assertEqual(labels.call_args.args[3], now)
            with self.assertRaisesRegex(ValueError, "不能混用"):
                study.replay(None, day, day, [1], now, primary=True, behavior=True)
            with self.assertRaisesRegex(study.StudyInputError, "已结束"):
                study.replay(None, day, day, [1], CUT, primary=True)
            self.assertEqual(labels.call_count, 3)

    def test_verify_primary_replays_original_selection_and_rejects_drift_without_writing(self):
        noon = CUT.replace(hour=12)
        day, now = noon.date() + DAY, CUT + 2 * DAY
        prepare = self.primary_fixture()
        path = self.home / "frozen.json.gz"
        data = study.build_primary(None, day, noon)
        with patch.object(forward_validation, "_clock", return_value=noon):
            saved = forward_validation._freeze(path, dict(data, kind="day_ahead"))
        original = path.read_bytes()
        self.ledger.reset_mock()
        self.ledger.side_effect = AssertionError
        with (
            patch.object(study, "datetime", wraps=datetime) as clock,
            patch.object(study.similar_pairs, "received_labels", side_effect=AssertionError),
            patch.object(forward_validation, "_freeze", side_effect=AssertionError),
            patch.object(forward_validation, "publish", side_effect=AssertionError),
            patch.object(study, "check_write_paths", side_effect=AssertionError),
            patch.object(study, "local_connection", return_value="dsn"),
            patch("sys.argv", ["hainan-forward", "--verify-primary", str(path)]),
        ):
            clock.now.return_value = now
            study.main()
            restored = study.verify_primary(None, path, now)
            self.assertEqual((restored["status"], restored["users"], restored["roster"]), ("verified", 2, 3))
            self.assertEqual(restored["control_basis"], "verified_fingerprint")
            previous = saved.copy()
            del previous["workbench_fingerprint"]
            with patch.object(study, "load_frozen", return_value=previous):
                self.assertEqual(study.verify_primary(None, path, now)["control_basis"], "reconstructed")
            self.assertEqual(prepare.call_args.kwargs["pinned_batches"], {})
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(list(self.home.iterdir()), [path])
            reviewed = study.verify_primary(None, path, now, events=True)
            self.assertEqual(reviewed["event_basis"], "按原截止复核")
            self.assertEqual(reviewed["event_details"]["operating"]["alerts"][0]["name"], "仅本机查看")
            self.assertEqual(list(self.home.iterdir()), [path])
            selected = {"2026-12-18": 8}
            pinned = deepcopy(saved)
            pinned["origin"]["user_hourly_batches"] = selected
            with patch.object(study, "load_frozen", return_value=pinned):
                self.assertEqual(study.verify_primary(None, path, now)["user_hourly_batches"], selected)
                self.assertEqual(prepare.call_args.kwargs["pinned_batches"], selected)
            for field, value, message in [
                ("methods", {study.PRIMARY: study.hainan_behavior.LEGACY_VERSION}, "版本"),
                ("market", "guangdong", "来源|海南"),
                ("source", dict(saved["source"], meter_scope="other"), "来源"),
                ("origin", dict(saved["origin"], input_revision=10), "来源"),
                ("frozen_at", noon.replace(minute=30).isoformat(), "截止"),
                ("frozen_at", noon.replace(tzinfo=None).isoformat(), "时区"),
                ("origin", dict(saved["origin"], cutoff=noon.replace(hour=11).isoformat()), "截止"),
                ("origin", dict(saved["origin"], cutoff=noon.replace(tzinfo=None).isoformat()), "时区"),
                ("run_hour_batches", {"2026-12-17": 2}, "窗口"),
                ("curves", {study.PRIMARY: {industrial.SITE_G: ["5"] * 24, "other": ["2", "0"] + ["1"] * 22}},
                 "复算不一致"),
            ]:
                with self.subTest(field=field), patch.object(study, "load_frozen", return_value=dict(saved, **{field: value})):
                    with self.assertRaisesRegex(study.StudyInputError if field == "methods" else ValueError, message):
                        study.verify_primary(None, path, now)
            self.ledger.assert_not_called()

    def test_event_evidence_is_separate_bound_to_its_sample_and_never_rewritten(self):
        self.primary_fixture()
        noon, day = CUT.replace(hour=12), CUT.date() + DAY
        folder = self.home / "day_ahead" / str(noon.date())
        path = folder / "1.json.gz"
        evidence = study._event_path(path)
        review = study._events

        def after_freeze(saved, window, profiles):
            self.assertEqual(load_frozen(path), saved)
            return review(saved, window, profiles)

        with (patch.object(forward_validation, "_clock", return_value=noon),
              patch.object(study.similar_pairs, "received_labels", side_effect=AssertionError),
              patch.object(study, "_events", side_effect=after_freeze) as check):
            self.assertEqual(study.capture(self.home, None, noon, "day_ahead"), [])
            saved = load_frozen(path)
            self.assertFalse({"event_details", "event_review"} & saved.keys())
            self.assertEqual(list(folder.rglob("*.json.gz")), [path])
            self.assertEqual(evidence.stat().st_mode & 0o777, 0o600)
            self.assertEqual(evidence.parent.stat().st_mode & 0o777, 0o700)
            original = (path.read_bytes(), evidence.read_bytes())
            record = load_frozen(evidence)
            self.assertEqual(record["forecast"], study.fingerprint(saved))
            self.assertEqual(study.capture(self.home, None, noon, "day_ahead"), [])
            check.assert_called_once()
        with patch.object(study.similar_pairs, "received_labels", side_effect=AssertionError):
            preview = study.trial_row(None, day, noon, primary=True)
            self.assertNotIn("event_details", preview)
            self.assertNotIn("仅本机查看", frozen_json(preview))
            self.assertEqual(preview["event_review"], study.hainan_events.summary(record["review"]))
            verified = study.verify_primary(None, path, CUT, events=True)
            self.assertEqual(verified["event_basis"], "定时清单已核对")
            self.assertEqual(verified["event_details"], record["review"])
            with patch.object(study, "_events", return_value={"unavailable": True}):
                with self.assertRaisesRegex(ValueError, "事件复算"):
                    study.verify_primary(None, path, CUT, events=True)
            with self.assertRaisesRegex(ValueError, "原始留样"):
                study._saved_events(path, dict(saved, members=99))
        self.assertEqual((path.read_bytes(), evidence.read_bytes()), original)
        with patch.object(study, "received_source", return_value={}):
            def read():
                return study.report(self.home, None, CUT, noon.date(), noon.date())["rows"][0]

            row = read()
            self.assertEqual(row.pop("event_review"), preview["event_review"])
            for name in ("report.json", "海南滚动验证.md"):
                self.assertNotIn("仅本机查看", (self.home / name).read_text())
            evidence.write_bytes(b"corrupt")
            with self.assertLogs(study.logger, "WARNING"):
                damaged = read()
            self.assertEqual(damaged.pop("event_review")["title"], "事件复核不可用")
            self.assertEqual(damaged, row)
            evidence.unlink()
            self.assertEqual(read(), row)
            self.assertEqual(study.capture(self.home, None, noon, "day_ahead"), [])
            self.assertFalse(evidence.exists())
        self.assertEqual(path.read_bytes(), original[0])

    def test_unwritable_event_directory_does_not_redirect_or_block_the_forecast(self):
        self.primary_fixture()
        noon = CUT.replace(hour=12)
        folder = self.home / "day_ahead" / str(noon.date())
        path = folder / "1.json.gz"
        folder.mkdir(parents=True)
        outside = self.home / "other"
        outside.mkdir(mode=0o700)
        (folder / "events").symlink_to(outside, target_is_directory=True)
        with (patch.object(forward_validation, "_clock", return_value=noon), self.assertLogs(study.logger, "WARNING")):
            self.assertEqual(study.capture(self.home, None, noon, "day_ahead"), [])
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual(study.verify_primary(None, path, CUT)["status"], "verified")
        with self.assertRaisesRegex(ValueError, "符号链接"):
            study.verify_primary(None, path, CUT, events=True)

    def test_missing_holiday_reference_reports_the_day_type_but_still_fails(self):
        cutoff = CUT.replace(month=2, day=14, hour=12)
        day = cutoff.date() + DAY
        with (patch.object(study, "local_connection", return_value="dsn"),
              patch.object(study, "datetime", wraps=datetime) as clock,
              patch.object(study, "require_synced") as gate,
              patch.object(study, "trial_row", side_effect=study.NoReference("calendar", "缺假期参考")),
              patch.object(study, "publish_report_snapshot", side_effect=AssertionError),
              patch("sys.argv", ["hainan-forward", "--preview", str(day), "--events"]),
              patch("sys.stderr", new_callable=StringIO) as stderr, self.assertRaises(SystemExit) as error):
            clock.now.return_value = cutoff
            study.main()
        gate.assert_called_once_with("dsn", cutoff=cutoff, through=day)
        self.assertEqual(error.exception.code, 1)
        self.assertIn("2026-02-15 · 假期。缺假期参考。未生成预测", stderr.getvalue())

    def test_workbench_drift_hidden_by_a_primary_replacement_still_fails_before_scoring(self):
        noon, day = CUT.replace(hour=12), CUT.date() + DAY
        prepare = self.primary_fixture()
        original = study.build_primary(None, day, noon)
        saved = json.loads(frozen_json(dict(original, kind="day_ahead", frozen_at=noon)))
        self.assertEqual(set(saved["curves"]), {study.PRIMARY})

        def changed(*args, **kwargs):
            batch, window, profiles = self.primary_inputs(*args, **kwargs)
            batch["curves"]["workbench"]["other"][:2] = ["2", "4"]
            return batch, window, profiles

        prepare.side_effect = changed
        self.assertEqual(study.build_primary(None, day, noon)["curves"], saved["curves"])
        with (patch.object(study.similar_pairs, "received_labels", side_effect=AssertionError),
              self.assertRaisesRegex(ValueError, "workbench_fingerprint")):
            study.trial_row(None, day, noon, primary=True, frozen=saved, score_at=CUT + 2 * DAY)

    def test_primary_omits_industrial_history_when_the_rule_cannot_run(self):
        self.ledger.side_effect = AssertionError
        with (patch.object(model, "prepare") as prepare,
              patch.object(industrial, "settled_history", side_effect=AssertionError),
              patch.object(study.layered, "predict") as predict,
              patch.object(study.hainan_behavior, "plan", return_value=({study.PRIMARY: {}}, {}))):
            for case in ("zero", "identity", "absent", "long"):
                with self.subTest(case=case):
                    day = CUT.date() + (4 if case == "long" else 1) * DAY
                    batch, _, _ = self.primary_inputs(None, day, CUT, include_ranked=True, base_only=True)
                    workbench = batch["curves"]["workbench"]
                    if case == "identity":
                        batch["origin"]["history_start"] = {industrial.SITE_G: None}
                    if case == "zero":
                        workbench[industrial.SITE_G] = ["0"] * 24
                    if case == "absent":
                        del workbench[industrial.SITE_G]
                        batch["missing"][industrial.SITE_G] = "缺样"
                    prepare.return_value = batch, None, {}
                    predict.return_value = workbench, {k: {"mode": "keep"} for k in workbench}
                    result = study.build_primary(None, day, CUT)
                    self.assertNotIn("run_hour_batches", result)
                    self.assertFalse(result["site_g"]["changed"])
                    self.assertEqual(result["curves"][study.PRIMARY], workbench)

    def test_frozen_ledger_selection_requires_a_completed_hainan_day_in_the_reference_window(self):
        start = CUT.date() + DAY - model.similar_base.WINDOW * DAY
        with patch.object(model.pattern_inputs, "_inputs", side_effect=AssertionError):
            for market, operational, pins in (
                ("guangdong", True, {}), ("hainan", False, {}),
                ("hainan", True, {str(CUT.date()): 1}), ("hainan", True, {str(start - DAY): 2}),
                ("hainan", True, {str(start): True}), ("hainan", True, {str(start): 0}),
                ("hainan", True, {"20261218": 1}), ("hainan", True, []),
            ):
                with self.subTest(market=market, pins=pins), self.assertRaisesRegex(ValueError, "冻结逐户批次"):
                    model.similar_base.prepare(None, market, "test", CUT.date() + DAY, CUT, operational=operational,
                                              version=model.similar_base.VERSION, pinned_batches=pins)

    def test_frozen_pair_scores_only_verified_dates_and_never_replaces_an_absent_record(self):
        noon, day, now = CUT.replace(hour=12), CUT.date() + DAY, CUT + 2 * DAY
        prepare = self.primary_fixture()
        path = self.home / model.VERSION / "day_ahead" / str(noon.date()) / "1.json.gz"
        batch = study.build_primary(None, day, noon)
        with patch.object(forward_validation, "_clock", return_value=noon):
            saved = forward_validation._freeze(path, dict(batch, kind="day_ahead"))
        prepare.reset_mock()
        self.ledger.side_effect = AssertionError
        actual = ({"revision": 11}, {"other": [Decimal(2)] * 24}, {industrial.SITE_G: "未到件"})
        with (patch.object(study, "HOME", self.home),
              patch.object(study.similar_pairs, "received_labels", return_value=actual) as labels,
              patch.object(forward_validation, "_freeze", side_effect=AssertionError)):
            result = study.replay(None, day, day, [1, 2], now, primary=True, frozen_only=True)
            self.assertEqual(result["input_basis"], "frozen_primary")
            self.assertEqual(result["missing"], [dict(day=day, lead=2, reason="无定时留样，不补算")])
            self.assertEqual(prepare.call_count, 1)
            self.assertEqual(prepare.call_args.kwargs["pinned_batches"], {})
            self.assertEqual(len(result["rows"]), 1)
            row = result["rows"][0]
            self.assertEqual(row["frozen_at"], saved["frozen_at"])
            self.assertEqual(row["control_basis"], "verified_fingerprint")
            self.assertEqual({s["control_basis"] for s in result["summary"]}, {"verified_fingerprint"})
            self.assertEqual(row["forecast_gaps"], {"缺样": 1})
            self.assertEqual(row["actual_gaps"], {"未到件": 1})
            self.assertEqual(row["scores"][study.PRIMARY]["net_mwh"], -24)
            self.assertEqual(row["scores"]["workbench"]["net_mwh"], 24)
            self.assertEqual(load_frozen(path), saved)
            saved["curves"][study.PRIMARY]["other"][0] = "4"
            with (patch.object(study, "load_frozen", return_value=saved),
                  self.assertRaisesRegex(ValueError, "复算不一致")):
                study.replay(None, day, day, [1], now, primary=True, frozen_only=True)
            labels.assert_called_once()
            with self.assertRaisesRegex(ValueError, "原始截止"):
                study.replay(None, day, day, [1], now, primary=True, frozen_only=True, cutoff_time=time(11))

    def test_frozen_summary_does_not_pool_reconstructed_and_verified_controls(self):
        noon, day, now = CUT.replace(hour=12), CUT.date() + DAY, CUT + 2 * DAY
        self.primary_fixture()
        actual = ({"revision": 11}, {"other": [Decimal(2)] * 24}, {industrial.SITE_G: "未到件"})
        with patch.object(study.similar_pairs, "received_labels", return_value=actual):
            rows = []
            for offset in (0, 1):
                cutoff, target = noon + offset * DAY, day + offset * DAY
                original = study.build_primary(None, target, cutoff)
                saved = json.loads(frozen_json(dict(original, kind="day_ahead", frozen_at=cutoff)))
                if not offset:
                    del saved["workbench_fingerprint"]
                rows.append(study.trial_row(None, target, cutoff, primary=True, frozen=saved, score_at=now))
        summary = study.summarize(rows, kind="replay")
        self.assertEqual(len(summary), 4)
        self.assertEqual({(s["method"], s["control_basis"], s["days"]) for s in summary},
                         {(m, c, 1) for m in ("workbench", study.PRIMARY)
                          for c in ("reconstructed", "verified_fingerprint")})

    def test_primary_alone_freezes_and_scores_without_legacy_curves(self):
        noon = CUT.replace(hour=12)
        day = noon.date() + DAY
        batch = self.two_versions(None, day, noon)
        key = study.PRIMARY
        source = dict(date_to=str(day), available_at=noon.isoformat(), meter_scope="m", revision=2, snapshot_id="s")
        batch.update(version=model.VERSION, parameters=model.PARAMETERS, portfolio=model.PORTFOLIO,
                     market="hainan", source=source, ranked_users=["other"], reference_weights={})
        decisions = {industrial.SITE_G: {"mode": "site_g"}, "other": {"mode": "state"}}
        with (
            patch.object(model, "prepare", return_value=(batch, self.event_window(day, noon), {})) as prepare,
            patch.object(industrial, "site_g_candidate", return_value=(None, "未触发")),
            patch.object(study.layered, "predict", return_value=(batch["curves"]["workbench"], decisions)) as predict,
            patch.object(study.hainan_behavior, "plan", return_value=({key: {"other": ["1"] * 24}}, {})) as plan,
            patch.object(forward_validation, "_clock", return_value=noon),
            patch.object(study, "received_source", return_value=source),
            patch.object(forward_scores, "receipt_times", return_value=[noon + 5 * DAY]),
            patch.object(forward_scores.similar_pairs, "received_labels",
                         return_value=(source, {"other": [Decimal(2)] * 24}, {industrial.SITE_G: "缺段"})),
        ):
            self.assertEqual(study.capture(self.home, None, noon, "day_ahead"), [])
            prepare.assert_called_once_with(None, day, noon, include_ranked=True, base_only=True)
            self.assertTrue(predict.call_args.kwargs["extrapolate_cold"])
            self.assertTrue(plan.call_args.kwargs["primary_only"])
            data = study.report(self.home, None, noon + 5 * DAY, noon.date(), noon.date())
        row = data["rows"][0]
        self.assertEqual(set(row["algorithm_ids"]), {key})
        self.assertEqual(row["adjusted"], {"state": 1})
        self.assertEqual(Decimal(row["totals"][key]), 144)
        self.assertEqual((row["covered"], row["status"]), (1, "incomplete"))
        self.assertEqual(data["summary"][0]["wape"], 50)
        self.assertIn("工况待核 1 户", row["event_review"]["title"])
        report = (self.home / "海南滚动验证.md").read_text()
        self.assertIn("海南分层选日", report)
        self.assertIn("主方案（分时气温）", report)
        legacy = {key: "hn_layered_v1+weekend_state_v1"}
        cold = {key: "hn_layered_v1+weekend_state_v2"}
        self.assertEqual(row["methods"], {key: "hn_layered_v1+weekend_state_v3"})
        for previous in (legacy, cold):
            study._check_overlay(dict(batch, methods=previous), 1)
            with self.assertRaisesRegex(ValueError, "版本"):
                study._check_primary(dict(batch, methods=previous))
        with self.assertRaisesRegex(ValueError, "版本"):
            study._check_overlay(dict(batch, methods={key: "unknown"}), 1)
        groups = study.summarize([row, dict(row, methods=legacy), dict(row, methods=cold)], kind="day_ahead")
        self.assertEqual({s["primary_version"]: s["days"] for s in groups},
                         {legacy[key]: 1, cold[key]: 1, study.hainan_behavior.VERSION: 1})
        with patch.dict(batch["adjusted"], other="multi_city"):
            with self.assertRaisesRegex(ValueError, "调整范围"):
                study._check_primary(batch)

    def test_old_and_new_cohorts_are_scored_separately(self):
        batch = self.two_versions(None, CUT.date() + DAY, CUT)
        actual = {u: [Decimal(1)] * 24 for u in batch["curves"]["workbench"]}

        def row(curves):
            scores = forward_scores.compare(curves, actual, {}, baseline="workbench")
            return {"kind": "daily", "status": "scored", "lead": 1, "scores": scores}

        old = row(batch["curves"])
        with (
            patch.object(study.layered, "predict", side_effect=self.layered_fixture),
            patch.object(model, "prepare", side_effect=self.prepared),
            patch.object(industrial, "compare", return_value={"changed": True, "candidate": [1.] * 24}),
        ):
            new = study.build(None, CUT.date() + DAY, CUT)
        summary = study.summarize([old, row(new["curves"])])
        self.assertEqual([r["days"] for r in summary], [1] * 7)
        v3 = next(r for r in summary if r["method"] == study.V3)
        self.assertEqual(v3["vs_priority_mwh"], 72)
        self.assertEqual(v3["saved_mwh"], 120)
        self.assertEqual(summary[-1]["method"], study.SIMPLE)
        self.assertEqual(new["curves"]["priority"], batch["curves"]["priority"])
        with self.assertRaisesRegex(ValueError, "提前量"):
            study._check_overlay(new, 4)
        with patch.dict(new["layered"], parameters={"drift": True}):
            with self.assertRaisesRegex(ValueError, "V4"):
                study._check_overlay(new, 1)
        legacy = {**new, "curves": dict(new["curves"]), "methods": dict(new["methods"])}
        del legacy["simple_changes"], legacy["curves"][study.SIMPLE], legacy["methods"][study.SIMPLE]
        study._check_overlay(legacy, 1)
        del legacy["layered"], legacy["curves"][study.V4], legacy["methods"][study.V4]
        study._check_overlay(legacy, 1)
        new["curves"][study.V3]["other"] = ["9"] * 24
        with self.assertRaisesRegex(ValueError, "调整样本户G"):
            study._check_overlay(new, 1)

    def test_replay_flags_keep_validation_order_and_explicit_arguments(self):
        flags = ["--hospitality", "--diagnostics"]
        with (
            patch("sys.argv", ["hainan-forward", *flags]),
            patch("sys.stderr", new_callable=StringIO) as errors,
            patch.object(study, "check_write_paths", side_effect=AssertionError),
            self.assertRaises(SystemExit) as error,
        ):
            study.main()
        self.assertEqual(error.exception.code, 2)
        self.assertTrue(errors.getvalue().rstrip().endswith("--diagnostics 仅用于 --replay"))

        argv = ["hainan-forward", "--replay", "2026-12-01", "2026-12-02", *flags,
                "--leads", "2", "1", "2", "--cutoff-time", "12:00"]
        with (
            patch("sys.argv", argv),
            patch.object(study, "local_connection"),
            patch.object(study, "read_snapshot", return_value=nullcontext("conn")),
            patch.object(study, "replay", return_value={}) as replay,
        ):
            study.main()
        self.assertEqual(replay.call_args.args[3], [2, 1, 2])
        self.assertEqual(replay.call_args.kwargs, dict(
            diagnostics=True, cutoff_time=time(12), primary=False, frozen_only=False, study_hospitality=True, focus=False,
            thermal=False, ablation=False, cold=False, behavior=False,
        ))

    def test_primary_cli_rejects_ambiguous_clocks_and_never_enters_capture(self):
        clock = self.enterContext(patch.object(study, "datetime", wraps=datetime))
        clock.now.return_value = CUT
        replay = ["--replay", "2026-12-05", "2026-12-08"]
        with (patch.object(study, "local_connection", side_effect=AssertionError),
              patch.object(study, "check_write_paths", side_effect=AssertionError)):
            for flags in (["--primary"], ["--frozen-only"], ["--verify-primary", "p", "--enable"],
                          ["--events"], [*replay, "--events"], ["--preview", "2026-12-23", "--events", "--publish-report"],
                          [*replay, "--primary", "--behavior"], [*replay, "--score-at", "2026-12-09T11:00"],
                          [*replay, "--primary", "--frozen-only", "--cutoff-time", "11:00"],
                          [*replay, "--score-at", "2400-01-01T10:00+08:00"]):
                with (self.subTest(flags=flags), patch("sys.argv", ["hainan-forward", *flags]),
                      patch("sys.stderr", new_callable=StringIO), self.assertRaises(SystemExit) as error):
                    study.main()
                self.assertEqual(error.exception.code, 2)
        with (patch.object(study, "local_connection", return_value="dsn"),
              patch("sys.argv", ["hainan-forward", *replay, "--primary", "--score-at", "2026-12-09T05:00Z"]),
              patch.object(study, "replay", return_value={}) as run):
            study.main()
            self.assertTrue(run.call_args.kwargs["primary"])
            self.assertEqual(run.call_args.args[4].isoformat(), "2026-12-09T13:00:00+08:00")

    def test_evening_retry_uses_fixed_local_cutoff_and_morning_only_scores(self):
        with (
            patch.object(study, "HOME", self.home),
            patch.object(study, "local_connection", return_value="dsn"),
            patch.object(study, "capture", return_value=[]) as capture,
            patch.object(study, "report") as report,
            patch.object(study, "datetime", wraps=datetime) as clock,
            patch("sys.argv", ["hainan-forward", "--enable"]),
        ):
            noon = CUT.replace(hour=12)
            clock.now.return_value = noon - timedelta(seconds=1)
            study.main()
            capture.assert_not_called()
            clock.now.return_value = noon + timedelta(minutes=7)
            study.main()
            capture.assert_called_once_with(self.home / model.VERSION, "dsn", noon, "day_ahead")
            capture.reset_mock()
            clock.now.return_value = noon + timedelta(minutes=30)
            study.main()
            capture.assert_not_called()
            clock.now.return_value = CUT - timedelta(minutes=1)
            study.main()
            capture.assert_not_called()
            clock.now.return_value = CUT + timedelta(hours=1, minutes=7)
            study.main()
            capture.assert_called_once_with(
                self.home / model.VERSION, "dsn", CUT, "daily"
            )
            self.assertEqual(report.call_count, 5)

    def test_unsynced_capture_does_not_pin_a_cutoff_or_prevent_scoring(self):
        settings = dict(version=model.VERSION, parameters=model.PARAMETERS,
                        first_day=str(CUT.date()), day_ahead_from=str(CUT.date()))
        (self.home / "settings.json").write_text(json.dumps(settings))
        with (
            patch.object(study, "HOME", self.home),
            patch.object(study, "local_connection", return_value="dsn"),
            patch.object(study, "require_synced", side_effect=RuntimeError("尚未同步")) as gate,
            patch.object(study, "datetime", wraps=datetime) as clock,
            patch.object(study, "report") as report,
            patch.object(study, "_prepare_primary") as build,
        ):
            for hour, args, lead in ((12, [], 1), (21, [], 7), (11, ["--pilot"], 7)):
                clock.now.return_value = CUT.replace(hour=hour, minute=7)
                with patch("sys.argv", ["hainan-forward", *args]), self.assertRaisesRegex(RuntimeError, "尚未同步"):
                    study.main()
                cutoff = clock.now.return_value if args else CUT.replace(hour=hour)
                gate.assert_called_once_with("dsn", cutoff=cutoff, through=CUT.date() + lead * DAY)
                gate.reset_mock()
            clock.now.return_value = CUT.replace(hour=12, minute=7)
            with patch("sys.argv", ["hainan-forward", "--score-only"]):
                study.main()
            gate.assert_not_called()
            build.assert_not_called()
            self.assertEqual(report.call_count, 4)
            self.assertFalse(list((self.home / model.VERSION).iterdir()))

    def test_existing_leads_need_no_sync_but_missing_leads_do(self):
        folder = self.home / "day_ahead" / str(CUT.date())
        noon = CUT.replace(hour=12)
        with (patch.object(study, "_prepare_primary", side_effect=self.prepared) as build,
              patch.object(forward_validation, "_clock", return_value=noon),
              patch.object(study, "require_synced") as gate):
            self.assertEqual(study.capture(self.home, "dsn", noon, "day_ahead"), [])
            original = (folder / "1.json.gz").read_bytes()
            gate.side_effect = RuntimeError("尚未同步")
            self.assertEqual(study.capture(self.home, "dsn", noon, "day_ahead"), [])
            gate.assert_called_once_with("dsn", cutoff=noon, through=noon.date() + DAY)
            self.assertEqual((folder / "1.json.gz").read_bytes(), original)
            with self.assertRaisesRegex(RuntimeError, "尚未同步"):
                study.capture(self.home, "dsn", CUT, "daily")
            self.assertEqual(build.call_count, 1)

    def test_live_previews_require_sync_but_historical_trials_remain_available(self):
        future = str(CUT.date() + DAY)
        past = str(CUT.date() - DAY)
        with (
            patch.object(study, "local_connection", return_value="dsn"),
            patch.object(study, "require_synced", side_effect=RuntimeError("尚未同步")) as gate,
            patch.object(study, "datetime", wraps=datetime) as clock,
            patch.object(study, "trial_row") as trial,
            patch.object(study, "publish_report_snapshot") as publish,
            patch.object(study, "load_frozen", return_value={
                "origin": {"day": future, "cutoff": CUT.replace(hour=12).isoformat()}
            }) as frozen,
            patch.object(study.hainan_hourly, "compare", return_value={}) as compare,
            patch.object(study, "replay", return_value={}) as replay,
        ):
            clock.now.return_value = CUT
            for options in (["--preview", future], ["--preview", future, "--publish-report"], ["--preview", future, "--events"],
                            ["--hourly", "a", "frozen"], ["--shift", "a", "frozen"],
                            ["--run-hours", "a", "frozen"]):
                with patch("sys.argv", ["hainan-forward", *options]), self.assertRaisesRegex(RuntimeError, "尚未同步"):
                    study.main()
                cutoff = CUT if options[0] == "--preview" else CUT.replace(hour=12)
                gate.assert_called_once_with("dsn", cutoff=cutoff, through=CUT.date() + DAY)
                gate.reset_mock()
            trial.assert_not_called()
            publish.assert_not_called()
            compare.assert_not_called()
            frozen.return_value = {"origin": {"day": past}}
            with patch("sys.argv", ["hainan-forward", "--hourly", "a", "frozen"]):
                study.main()
            with patch("sys.argv", ["hainan-forward", "--replay", past, past]):
                study.main()
            compare.assert_called_once()
            replay.assert_called_once()
            gate.assert_not_called()

    def test_only_opted_in_full_schedule_and_healthy_hainan_sync(self):
        marker = self.home / ".local/automation-root"
        marker.parent.mkdir()
        marker.write_text(str(self.home.resolve()))
        config = marker.parent / "hainan-forward/settings.json"
        with (
            patch.object(update_data, "ROOT", self.home),
            patch.object(update_data, "_refresh") as refresh,
            patch.object(update_data, "_command") as command,
            patch("sys.argv", ["update-data", "--scheduled"]),
        ):
            update_data.main()
            command.assert_not_called()
            config.parent.mkdir()
            config.write_text("{}")
            with patch("sys.argv", ["update-data", "--scheduled", "--only", "weather"]):
                update_data.main()
            command.assert_not_called()
            update_data.main()
            command.assert_called_once_with("hainan_forward")

            def refresh_market(market, product):
                if market == "hainan" and product == "settlements":
                    raise ValueError("结算异常")

            refresh.side_effect = refresh_market
            with (
                self.assertLogs(update_data.logger, level="ERROR"),
                self.assertRaises(SystemExit),
            ):
                update_data.main()
            self.assertEqual(command.call_count, 1)

    def test_deadline_at_freeze_no_evening_backfill_and_new_year_gap(self):
        noon = CUT.replace(day=31, hour=12)
        deadline = noon + timedelta(minutes=30)
        with (
            patch.object(study, "_prepare_primary", side_effect=self.prepared),
            patch.object(forward_validation, "_clock", return_value=deadline),
            self.assertLogs(study.logger, level="ERROR"),
        ):
            failures = study.capture(self.home, None, noon, "day_ahead")
        self.assertIn("申报截止", failures[0])
        self.assertFalse(list(self.home.rglob("*.gz")))
        with patch.object(study, "received_source", return_value={}):
            data = study.report(self.home, None, deadline, noon.date(), noon.date())
            self.assertEqual(data["missing"][0]["tags"], ["跨月", "跨年", "元旦假期"])
            data = study.report(self.home, None, deadline + DAY, noon.date(), noon.date())
            self.assertEqual([m["day"] for m in data["missing"] if m["kind"] == "day_ahead"],
                             ["2027-01-01", "2027-01-02"])
            self.assertFalse(data["summary"])
        evening = noon.replace(hour=21)
        with (
            patch.object(study, "_prepare_primary", side_effect=self.prepared),
            patch.object(forward_validation, "_clock", return_value=evening),
        ):
            study.capture(self.home, None, evening, "daily")
        self.assertEqual(sorted(p.name for p in self.home.rglob("*.gz")), [f"{i}.json.gz" for i in range(2, 8)])

    def test_late_ledger_revisions_keep_source_times_and_local_check_time(self):
        day = CUT.date() + DAY
        batch = self.two_versions(None, day, CUT)
        batch.update(market="hainan", portfolio=model.PORTFOLIO, kind="day_ahead", frozen_at=CUT.isoformat())
        users = set(batch["curves"]["workbench"])
        first = (CUT + 5 * DAY).replace(hour=8, minute=45)
        checked = first.replace(hour=9, minute=2)
        caught = checked + timedelta(minutes=3)
        visible = {first: 11}
        source = dict(snapshot_id="s", revision=1, date_to=str(day))

        def execute(query, args):
            if "upstream_data.sync_batches" in query:
                delivery, start, end = args
                self.assertEqual(delivery, day)
                return [dict(fetched_at=t) for t in visible if start <= t <= end]
            return SimpleNamespace(fetchall=lambda: [])

        def labels(conn, market, delivery, at, scope, members):
            stamp = max((t for t in visible if t <= at), default=None)
            if stamp is None:
                return source, {}, dict.fromkeys(members, "未到件")
            version = dict(source, available_at=stamp.isoformat(), user_hourly_batch=visible[stamp])
            return version, {u: [Decimal(visible[stamp])] * 24 for u in members}, {}

        conn = SimpleNamespace(execute=execute)

        def settle(at, previous=None):
            latest = dict(source, user_hourly_batches={str(day): visible[max(visible)]})
            return forward_scores._settle(self.home, conn, batch, users, at, latest, previous)

        with patch.object(forward_scores.similar_pairs, "received_labels", side_effect=labels):
            initial = settle(first)
            (original,) = self.home.rglob("*.json.gz")
            contents = original.read_bytes()
            previous = settle(checked, initial)
            self.assertEqual(previous["revisions"], 1)
            visible.update({first.replace(minute=56): 12, first.replace(minute=59): 13})
            result = settle(caught, previous)
            history = [load_frozen(p) for p in sorted(self.home.rglob("*.json.gz"))]
            self.assertEqual(
                [(r["user_hourly_batch"], r["as_of"], r["available_at"], r["checked_at"]) for r in history],
                [(i, t.isoformat(), t.isoformat(), (first if t == first else caught).isoformat())
                 for t, i in visible.items()],
            )
            self.assertEqual((result["revisions"], result["user_hourly_batch"]), (3, 13))
            self.assertEqual(settle(caught, result)["revisions"], 3)
            self.assertEqual(settle(caught)["revisions"], 3)
            self.assertEqual(original.read_bytes(), contents)

            # A replacement at the archived boundary cannot reuse its immutable file.
            visible[max(visible)] = 14
            retry = settle(caught + timedelta(minutes=1), result)
            self.assertEqual((retry["revisions"], retry["user_hourly_batch"]), (4, 14))
            saved = [load_frozen(p) for p in sorted(self.home.rglob("*.json.gz"))]
            self.assertEqual(saved[:-1], history)
            self.assertEqual(saved[-1]["checked_at"], retry["checked_at"])

    def test_watch_revisions_use_matching_users_and_preserve_signed_errors(self):
        noon = CUT.replace(hour=12)
        day = noon.date() + DAY
        at = noon + 5 * DAY
        u = industrial.SITE_G
        source = dict(date_to=str(day), available_at=noon.isoformat(), meter_scope="m", revision=2, snapshot_id="s")
        with (
            patch.object(study.layered, "predict", side_effect=self.layered_fixture),
            patch.object(model, "prepare", side_effect=self.prepared),
            patch.object(industrial, "compare", return_value={"changed": True, "candidate": [1.] * 24}),
        ):
            batch = study.build(None, day, noon)
        batch.update(version=model.VERSION, parameters=model.PARAMETERS, portfolio=model.PORTFOLIO,
                     market="hainan", evidence={}, source=source)
        with (
            patch.object(study, "_prepare_primary", return_value=(batch, None, {})),
            patch.object(forward_validation, "_clock", return_value=noon),
            patch.object(study, "received_source", return_value=source),
            patch.object(forward_scores, "receipt_times", return_value=[at]) as times,
            patch.object(forward_scores.similar_pairs, "received_labels") as labels,
        ):
            study.capture(self.home, None, noon, "day_ahead")
            labels.return_value = source, {"other": [Decimal(3)] * 24}, {u: "缺段"}
            data = study.report(self.home, None, at, noon.date(), noon.date())
            item = data["rows"][0]["watch"]
            self.assertEqual(data["paired"][0]["status"], "incomplete")
            self.assertNotIn("actual", item["users"][u])
            self.assertEqual(item["portfolio"]["error"], "0")
            source["revision"] += 1
            times.return_value = [at + DAY]
            labels.return_value = source, {u: [Decimal(2)] * 24, "other": [Decimal(3)] * 24}, {}
            for check in (at + DAY, at + 2 * DAY):
                data = study.report(self.home, None, check, noon.date(), noon.date())
                item = data["rows"][0]["watch"]
                pair = next(r for r in data["paired"] if r["tag"] == "全部")
                self.assertEqual((pair["status"], pair["days"], pair["changed"]), ("scored", 1, 0))
                self.assertEqual(pair[study.SIMPLE]["user_peak"]["user"], u)
                self.assertEqual(Decimal(pair[study.SIMPLE]["user_peak"]["error_mwh"]), -1)
                self.assertEqual(pair["saved_mwh"], 0)
                self.assertEqual(Decimal(item["users"][u]["error"]), -24)
                self.assertEqual(Decimal(item["users"][u]["wape"]), 50)
                self.assertEqual(Decimal(item["portfolio"]["wape"]), 20)
            self.assertEqual(labels.call_count, 2)
            self.assertIn("样本户G", (self.home / "海南滚动验证.md").read_text())

    def test_cooling_uses_forecast_pair_and_separates_settlement_boundary(self):
        cutoff = CUT.replace(day=31, hour=12) + 3 * DAY
        day = cutoff.date() + DAY
        weather = {day: {"blocks": [19.] * 4}, day - DAY: {"blocks": [22.] * 4}}
        window = SimpleNamespace(cutoff=cutoff, day=day, end=day - 5 * DAY, issued={"x": weather},
                                 cities={"u": "x", "m": "x"})
        profiles = {"m": {"account_cities": {"1": "x", "2": "y"}}}
        base = {"u": ["1"] * 24, "m": ["3"] * 24}
        watch = study.hainan_watch.context(window, profiles, base)
        self.assertEqual(watch["coverage"], 0.25)
        self.assertEqual(watch["tags"], ["实绩跨月", "实绩跨年", "元旦节后首日", "降温"])
        del weather[day - DAY]
        watch = study.hainan_watch.context(window, profiles, base)
        self.assertIsNone(watch["delta_c"])
        self.assertNotIn("降温", watch["tags"])

    def test_empty_delivery_roster_is_an_explicit_gap(self):
        with (
            patch.object(model.pattern_inputs, "_inputs", return_value=({}, {"members": {}})),
            patch.object(model.similar_base, "operational") as predict,
            self.assertRaisesRegex(study.NoReference, "2027-01 交付名单为空"),
        ):
            model.prepare(None, CUT.replace(day=31).date() + DAY, CUT.replace(day=31))
        predict.assert_not_called()

    def test_unforecast_holiday_displays_only_actuals_and_requires_complete_portfolio(self):
        now = CUT.replace(day=31) + 7 * DAY
        first = CUT.replace(day=31).date()
        source = {"date_to": "2027-01-01", "revision": 2, "meter_scope": "m"}
        u = industrial.SITE_G
        roster = {"members": {u: {}, "other": {}}, "roster_version": "january"}
        with (
            patch.object(study, "received_source", return_value=source),
            patch.object(study.hainan_watch.rosters, "resolve", return_value=roster),
            patch.object(study.similar_pairs, "received_labels") as labels,
        ):
            labels.return_value = source, {u: [Decimal(2)] * 24}, {"other": "缺段"}
            result = study.report(self.home, None, now, first, first)
            gap = next(g for g in result["missing"] if g.get("day") == "2027-01-01")
            self.assertEqual(gap["actual_only"]["users"], {"样本户G": "48"})
            self.assertIsNone(gap["actual_only"]["portfolio"])
            self.assertFalse(result["summary"])
            labels.return_value = source, {u: [Decimal(2)] * 24, "other": [Decimal(3)] * 24}, {}
            result = study.report(self.home, None, now, first, first)
            self.assertIn("海南组合 120.000", study.markdown(result))
            self.assertFalse(result["summary"])

    def test_simplified_multi_day_pair_is_scored_once_per_tag_against_v4(self):
        # The changed customer offsets an unchanged customer's error under V4.
        cutoff = CUT.replace(day=30)
        day = cutoff.date() + 5 * DAY
        curves = {study.V4: {"a": ["2"] * 24, "b": ["0"] * 24},
                  study.SIMPLE: {"a": ["1"] * 24, "b": ["0"] * 24}}
        users = {"a": dict(name="A", delta_c=-3)}
        tags = study.hainan_watch.occasions(day, cutoff, CUT.date()) + ["降温"]
        batch = {"curves": curves, "methods": {study.SIMPLE: study.layered.SIMPLE_VERSION},
                 "watch": {"users": users, "peak_methods": list(study.hainan_pair.PAIR)},
                 "layered": {"decisions": {"a": dict(mode="state", shape="state")}},
                 "simple_changes": {"a": dict(mode="temperature", shape="state")}}
        study.hainan_pair.validate(batch)
        with patch.dict(batch["layered"]["decisions"]["a"], age=3):
            with self.assertRaisesRegex(ValueError, "通用运行状态"):
                study.hainan_pair.validate(batch)
        with patch.dict(curves[study.SIMPLE], b=["3"] * 24):
            with self.assertRaisesRegex(ValueError, "变动户"):
                study.hainan_pair.validate(batch)
        actual = {u: [Decimal(1)] * 24 for u in ("a", "b")}
        scores = forward_scores.compare(curves, actual, {}, baseline=study.V4)
        for item in scores.values():
            item["user_peak"] = dict(user="b", hour=0, error_mwh="-1")
        pair = study.hainan_pair.compare(batch, actual)
        self.assertNotIn("energy", study.hainan_pair.compare(batch, {})["a"])
        row = dict(day=str(day), lead=5, status="scored", scores=scores, pair=pair, kind="daily",
                   watch=dict(tags=tags))
        results = study.hainan_pair.summarize([row, dict(row, kind="pilot"), dict(row, scores={}),
                                               {k: v for k, v in row.items() if k != "pair"}])
        self.assertEqual({s["tag"] for s in results},
                         {"全部", "跨年", "跨月", "实绩跨年", "实绩跨月", "元旦节后首日", "降温"})
        for item in results:
            self.assertEqual((item["days"], item["improved"], item["worsened"]), (1, 1, 0))
            self.assertEqual(item["users"]["a"]["saved_mwh"], 24)
            self.assertEqual(item["user_saved_mwh"], 24)
            self.assertEqual(item["saved_mwh"], -24)
            self.assertEqual((item["added"], item["resolved"]), (4, 0))
            self.assertEqual(item[study.SIMPLE]["worst_day"]["wape"], 50)
            self.assertEqual(Decimal(item[study.SIMPLE]["portfolio_peak"]["error_mwh"]), -1)

    def test_simplified_extreme_deterioration_uses_matched_changed_user_and_zero_load(self):
        # Zero actual hours contribute absolute error even when WAPE is undefined.
        v4, alt = study.V4, study.SIMPLE
        curves = {v4: {"u": ["1"] * 24}, alt: {"u": ["3"] * 24}}
        watch = {"tags": ["降温"], "delta_c": -2, "users": {"u": dict(name="A", delta_c=-2)}}
        batch = {"curves": curves, "simple_changes": {"u": {}}, "watch": watch}
        actual = {"u": [Decimal(0)] * 24}
        scores = forward_scores.compare(curves, actual, {}, baseline=v4)
        for method, value in ((v4, 1), (alt, 3)):
            scores[method]["user_peak"] = dict(user="u", hour=0, error_mwh=str(value))
        row = dict(day="2027-01-05", cutoff=CUT.isoformat(), lead=6, kind="daily", scores=scores,
                   status="scored", totals={v4: 24, alt: 72}, common=1, covered=1, watch=watch,
                   pair=study.hainan_pair.compare(batch, actual))
        groups = study.hainan_pair.summarize([row])
        self.assertEqual(groups[0]["worsened"], 1)
        self.assertIsNone(groups[0][alt]["worst_day"])
        report = "\n".join(study.hainan_pair.markdown(dict(rows=[row], paired=groups)))
        self.assertIn("A（u）|1|48.000|01-05 00时 +3.000", report)
