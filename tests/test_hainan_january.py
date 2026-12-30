"""Contract roster selection, January fallback evidence and common-cohort scoring."""

from copy import deepcopy
from datetime import date, datetime, timedelta
from decimal import Decimal
import gzip
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from src import daily_verify
from src.forecast import candidates, evidence, similar
from src.markets import LOCAL
from src.markets.hainan import january, profile_roster, store
from src.modeling import forward_scores, forward_validation, similar_base, similar_decision
from src.versions import fingerprint
from tests.hainan_models import hainan_forward as forward


DAY = timedelta(days=1)
END = date(2026, 12, 25)
START = date(2027, 1, 1)
CUTOFF = datetime(2026, 12, 28, 12, tzinfo=LOCAL)


def roster(codes, day=START):
    scope = store.METER_SCOPE
    return dict(market="hainan", portfolio=profile_roster.PORTFOLIO, baseline_id=profile_roster.CONTRACT_BASE,
                delivery_date=str(day), roster_version="frozen", members=sorted(codes), conflicts={},
                scopes=dict.fromkeys(codes, scope), relations=[
                    dict(user_code=u, scope=scope, valid_from=str(START), valid_to="2028-01-01",
                         source_row="contracts", profile=dict(source_names=["name-" + u])) for u in codes])


def entry(code, mode):
    data = dict(mode=mode, method="原月度方案", name="name-" + code, events=["中秋"],
                values={str(START + i * DAY): ["0.25"] * 24 for i in range(31)})
    if mode != "monthly":
        data["weekend"] = dict.fromkeys(["2027-01-09", "2027-01-10", "2027-01-16", "2027-01-17"], "12")
    return data


def fact(amount):
    return dict(record_status="VALID", amounts=[Decimal(amount)] * 24)


class January(TestCase):
    def setUp(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "source.json.gz"
        self.enterContext(patch.object(january, "REFERENCE", path))
        self.data = dict(version=january.RELEASE, known_at=CUTOFF.isoformat(), source_sha256="a" * 64,
                         source_cutoff=(CUTOFF-DAY).isoformat(), users={
                             "normal": entry("normal", "holiday"), "special": entry("special", "separate"),
                             "cold": entry("cold", "monthly"), "zero": entry("zero", "monthly")})
        self.save()
        self.source = dict(meter_scope=store.METER_SCOPE, available_at=CUTOFF.isoformat(), unit="MWh",
                           revision=10, snapshot_id="known")
        self.history = {u: {END - i*DAY: fact(1) for i in range(48)} for u in ("normal", "special")}
        self.history["zero"] = {END - i*DAY: fact(0) for i in range(3)}
        self.rows = roster(["normal", "special", "cold", "new", "zero"])

    def save(self):
        january.REFERENCE.write_bytes(gzip.compress(json.dumps(dict(record=self.data, stamp=fingerprint(self.data))).encode()))

    def build(self, day=START, *, as_of=CUTOFF, last=END, limit=7, unmapped=()):
        class Clock(datetime):
            @classmethod
            def now(cls, tz):
                return as_of.astimezone(tz)

        self.rows["delivery_date"] = str(day)
        locations = {u: ("name-" + u, "海南", "city") for u in self.history if u not in unmapped}
        weather = dict(temperature=[24] * 24)
        dates = [day - i*DAY for i in range(1, similar_base.WINDOW+1) if day - i*DAY <= min(last, END)]
        history = {u: {d: v for d, v in rows.items() if d in dates} for u, rows in self.history.items()}
        with (
            patch.object(similar_base, "datetime", Clock),
            patch.object(similar_base.pattern_inputs, "_inputs", return_value=(self.source, self.rows)),
            patch.object(similar_base.pattern_inputs, "_directory", return_value=("profiles", locations)),
            patch.object(similar_base, "observed_bounds", return_value={"last": last}),
            patch.object(similar_base, "window_history", return_value=history),
            patch.object(similar_base.forecast_load, "batches", return_value={}),
            patch.object(similar_base, "_weather", return_value=({"city": dict.fromkeys(dates, [24] * 4)},
                         {"city": {day: {"blocks": [24] * 4}}})),
            patch.object(similar_base.similar_factor_weather, "as_of", return_value=(weather, dict.fromkeys(dates, weather))),
        ):
            pack, win = similar_base.operational(None, "hainan", self.rows["portfolio"], day, as_of,
                                                max_gap_days=limit)
        users, meta = similar.from_pack(self.rows, pack, self.history, win.valid, candidates.SIMILAR_METHOD, limit)
        return {u["user_code"]: u for u in users}, meta, pack, win

    def test_cross_year_weekend_coverage_and_nonzero_gap(self):
        users, meta, pack, win = self.build()
        self.assertEqual(pack["members"], 5)
        self.assertEqual(pack["origin"]["ranking_excluded"], ["cold", "new", "zero"])
        self.assertEqual({win.calendar[d] for d in win.dates}, {"六", "日"})
        self.assertEqual(meta["day_type"], "法")
        self.assertEqual(meta["similar_days"]["january_reference"]["counts"],
                         {"monthly": 1, "holiday": 1, "separate": 1})
        self.assertEqual(users["normal"]["values"], ["0.50000000"] * 24)
        self.assertEqual(users["cold"]["values"], ["0.25"] * 24)
        self.assertEqual(users["new"]["values"], [None] * 24)
        self.assertTrue(users["new"]["gap"])
        self.assertEqual(users["zero"]["zero_dates"], [str(END - i*DAY) for i in (2, 1, 0)])
        self.assertNotIn("january_reference", users["zero"])
        before = deepcopy(pack["results"]["similar"])
        batch = forward_validation._curves(pack, self.source, self.rows, self.history, win.valid, None)
        self.assertEqual(set(batch["shared_fallbacks"]), {"cold", "zero"})
        self.assertEqual(set(batch["missing"]), {"new"})
        self.assertEqual(forward_scores.forecast_totals(batch)[0], set(users) - {"new"})
        self.assertEqual(pack["results"]["similar"], before)
        self.assertTrue(all(sum(s["classes"].values()) == 4 and s["classes"]["monthly"] == 1
                            for s in meta["similar_days"]["segments"]))

    def test_new_unmapped_customer_does_not_block_weather_ranking_or_lose_own_history(self):
        self.history["new"] = {END - i*DAY: fact(9) for i in range(48)}
        users, meta, pack, _ = self.build(unmapped=["new"])
        self.assertIn("new", pack["origin"]["ranking_excluded"])
        self.assertIn("保留逐户测算", meta["calendar_basis"])
        self.assertEqual(pack["audit"]["weights"], {"city": 1.0})
        self.assertTrue(users["new"]["reference_dates"])
        self.assertEqual(list(map(Decimal, users["new"]["values"])), [9] * 24)

    def test_primary_retains_applied_january_curves_and_rechecks_them(self):
        users, _, _, win = self.build()
        references = {u: row["january_reference"] for u, row in users.items() if "january_reference" in row}
        workbench = {u: row["values"] for u, row in users.items() if not row["gap"]}
        workbench["ordinary"] = ["3"] * 24
        batch = dict(origin=win.origin, methods={"workbench": candidates.SIMILAR_METHOD},
                     curves={"workbench": workbench}, january_references=references,
                     reference_weights={}, ranked_users=list(workbench))
        with (
            patch.object(forward.model, "prepare", return_value=(batch, win, {})),
            patch.object(forward.hainan_run_hours, "site_g_candidate", return_value=(None, "未触发")),
            patch.object(forward.layered, "predict", return_value=(
                {"ordinary": ["4"] * 24, "zero": ["0"] * 24},
                {"ordinary": {"mode": "state"}, "zero": {"mode": "keep"}})) as layered,
            patch.object(forward.hainan_behavior, "plan",
                         return_value=({forward.PRIMARY: {"ordinary": ["5"] * 24}}, {})),
        ):
            current = forward.build_primary(None, START, CUTOFF)
        self.assertEqual(set(layered.call_args.args[2]), {"ordinary", "zero"})
        result = current["curves"][forward.PRIMARY]
        self.assertEqual({u: result[u] for u in references}, {u: workbench[u] for u in references})
        self.assertEqual(result["ordinary"], ["5"] * 24)
        self.assertEqual(current["adjusted"], {"ordinary": "state"})
        result["special"] = ["9"] * 24
        with self.assertRaisesRegex(ValueError, "月度参考复算"):
            forward._check_primary(current, archived=True)

    def test_cutoff_absent_or_damaged_reference_keeps_ordinary_curves(self):
        for case in ("not_yet_known", "missing", "corrupt", "bad_digest"):
            with self.subTest(case):
                if case == "missing":
                    january.REFERENCE.unlink()
                elif case == "corrupt":
                    january.REFERENCE.write_bytes(b"not-gzip")
                elif case == "bad_digest":
                    self.data["source_sha256"] = "x" * 64
                    self.save()
                users, meta, _, _ = self.build(as_of=CUTOFF-DAY if case == "not_yet_known" else CUTOFF)
                info = meta["similar_days"]["january_reference"]
                self.assertTrue(info["unavailable"])
                self.assertEqual(info["counts"], {})
                self.assertEqual(list(map(Decimal, users["normal"]["values"])), [1] * 24)
                self.assertTrue(users["cold"]["gap"])

    def test_new_account_old_name_bad_curve_and_missing_hour_are_isolated(self):
        self.data["users"]["normal"]["name"] = "old"
        self.data["users"]["special"]["values"][str(START)].pop()
        self.history["zero"][END]["amounts"][2] = None
        self.save()
        users, meta, _, _ = self.build()
        self.assertEqual(meta["similar_days"]["january_reference"]["counts"], {"invalid": 2, "monthly": 2})
        self.assertNotIn("zeroed", users["zero"])
        self.assertEqual(users["normal"]["values"], users["special"]["values"])
        self.assertEqual(users["new"]["values"], [None] * 24)
        self.rows["conflicts"]["cold"] = "冲突"
        self.assertEqual(self.build()[0]["cold"]["gap"], "冲突")
        self.rows["conflicts"].clear()
        self.rows["scopes"]["cold"] = "other"
        self.assertTrue(self.build()[0]["cold"]["gap"])

    def test_malformed_monthly_row_cannot_stop_other_customers(self):
        self.data["users"]["special"]["weekend"] = list(self.data["users"]["special"]["weekend"])
        self.data["users"]["cold"]["values"][str(START)] = "1" * 24
        self.save()
        users, meta, _, _ = self.build()
        self.assertEqual(meta["similar_days"]["january_reference"]["counts"], {"invalid": 2, "holiday": 1})
        self.assertEqual(users["normal"]["values"], ["0.50000000"] * 24)
        self.assertEqual(list(map(Decimal, users["special"]["values"])), [1] * 24)
        self.assertTrue(users["cold"]["gap"])

    def test_prior_january_is_a_separate_as_of_source_only_for_gaps(self):
        samples = {"2026-01-01": ["0.35"] * 24, "2026-01-02": ["0.21"] * 24,
                   "2026-01-05": ["0.10"] * 24, "2026-01-12": ["0.20"] * 24}
        source = dict(version=january.PRIOR, source_sha256="b" * 64, source_cutoff=CUTOFF.isoformat(),
                      known_at=(CUTOFF + DAY).isoformat(), users={
                          code: dict(name="name-" + code, mode="monthly", samples=samples)
                          for code in self.rows["members"]})
        path = january.REFERENCE.with_name("prior-january.json.gz")
        forward_scores.save(path, source)
        original, meta, _, _ = self.build()
        self.assertTrue(original["new"]["gap"])
        self.assertNotIn("prior_january", meta["similar_days"]["january_reference"])
        as_of = CUTOFF + DAY
        users, meta, _, _ = self.build(as_of=as_of)
        self.assertEqual(users["new"]["values"], ["0.35000000"] * 24)
        self.assertIn("均摊", users["new"]["january_reference"]["basis"])
        self.assertEqual(meta["similar_days"]["january_reference"]["prior_january"]["count"], 1)
        self.assertIn("低", meta["calendar_basis"])
        self.assertEqual(users["cold"]["values"], ["0.25"] * 24)
        self.assertTrue(users["zero"]["zeroed"])
        self.assertEqual(self.build(START + DAY, as_of=as_of, limit=14)[0]["new"]["values"],
                         ["0.21000000"] * 24)
        self.assertEqual(self.build(START + 3*DAY, as_of=as_of, limit=14)[0]["new"]["values"],
                         ["0.15000000"] * 24)
        self.history["new"] = deepcopy(self.history["normal"])
        recovered = self.build(as_of=as_of)[0]["new"]
        self.assertNotIn("january_reference", recovered)
        self.assertFalse(recovered["gap"])
        path.unlink()
        frozen = dict(delivery_date=str(START), users=list(users.values()), **meta)
        daily_verify._january_reference(frozen, as_of)
        with self.assertRaisesRegex(ValueError, "可用时间"):
            daily_verify._january_reference(frozen, CUTOFF)
        users["new"]["january_reference"]["prior_hours"]["2026-01-01"][0] = "0.45"
        with self.assertRaisesRegex(ValueError, "逐时复算"):
            daily_verify._january_reference(frozen, as_of)

    def test_prior_january_requires_valid_complete_same_type_samples(self):
        for day, samples in [
            (START, {"2025-01-01": ["1"] * 24}),
            (START, {"2026-01-01": ["1"] * 23}),
            (START, {"2026-01-01": ["-1"] * 24}),
            (START, {"2026-01-02": ["1"] * 24}),
            (START + 3*DAY, {"2026-01-05": ["1"] * 24}),
        ]:
            with self.subTest(day=day, date=next(iter(samples))), self.assertRaises(ValueError):
                january.prior_curve(samples, day, CUTOFF)

    def test_hold_calendar_boundary_no_second_discount_or_fourth_day_compensation(self):
        for i in (1, 2, 3):
            users, meta, _, _ = self.build(START + i*DAY, limit=14)
            expected = ["0.50000000"] * 24 if i < 3 else ["1.000000000000"] * 24
            self.assertEqual(users["normal"]["values"], expected)
            self.assertEqual("元旦" in meta["calendar_basis"], i < 3)
        self.rows["baseline_id"] = "unrelated"
        with self.assertRaises(similar_decision.NoReference):
            self.build()
        self.rows["baseline_id"] = profile_roster.CONTRACT_BASE
        with self.assertRaises(similar_decision.NoReference):
            self.build(date(2027, 2, 5))
        self.assertFalse(january.new_year(START, "工"))
        self.assertFalse(january.new_year(START, "法2"))
        self.assertFalse(january.new_year(START + 3*DAY, None))

    def test_new_term_missing_day_keeps_proxy_then_fresh_user_history_wins(self):
        self.history["cold"] = {date(2026, 11, 30): fact(2)}
        users, _, _, _ = self.build(date(2027, 1, 4), as_of=datetime(2027, 1, 3, tzinfo=LOCAL),
                                    last=date(2027, 1, 2), limit=14)
        self.assertEqual(users["cold"]["values"], ["0.25"] * 24)
        self.assertIsNotNone(users["new"]["gap"])
        self.history["cold"] = deepcopy(self.history["normal"])
        users, _, _, _ = self.build()
        self.assertNotIn("january_reference", users["cold"])
        self.assertTrue(users["cold"]["reference_dates"])

    def test_rounding_and_immutable_hourly_replay(self):
        self.data["users"]["normal"]["weekend"] = dict.fromkeys(self.data["users"]["normal"]["weekend"], "7")
        self.save()
        users, meta, _, _ = self.build()
        self.assertEqual(sum(map(Decimal, users["normal"]["values"])), Decimal("20.57142857"))
        sums = [sum(Decimal(u["values"][i]) for u in users.values() if not u["gap"]) for i in range(24)]
        candidate = dict(candidate_id="candidate", market="hainan", method=candidates.SIMILAR_METHOD, input=self.source,
                         delivery_date=str(START), users=list(users.values()), settlement_revision=10, **meta,
                         hours=[dict(hour=i, observed_mwh=str(v)) for i, v in enumerate(sums)])
        january.REFERENCE.unlink()
        users["normal"]["january_reference"]["ordinary_hours"][0] = "1.0"
        daily_verify._january_reference(candidate, CUTOFF)
        with self.assertRaises(ValueError):
            daily_verify._january_reference(candidate, CUTOFF-DAY)
        for code in ("normal", "cold"):
            facts = {str(d): row for d, row in self.history.get(code, {}).items()}
            with patch.object(evidence, "_frozen_facts", return_value=facts):
                calc = evidence.calculation(None, candidate, code)
                self.assertTrue(all(h["matches"] and h["group_matches"] for h in calc["hours"]))
        users["normal"]["january_reference"]["ordinary_hours"][0] = "2"
        with self.assertRaisesRegex(ValueError, "分时复算"):
            daily_verify._january_reference(candidate, CUTOFF)
