import unittest
from decimal import Decimal

from src.modeling import similar_fusion as fusion


def forecasts():
    rows = {}
    for i, name in enumerate(fusion.SOURCES):
        rates = [".01", "-.02", "0" if i == 1 else ".01", "-.02" if i == 2 else ".01"]
        base = {"a": [str(10+i)]*24, "b": ["-2"]*24}
        moved = {"b": base["b"].copy(), "a": [
            str((10+i)*(1+Decimal(r))) for r in rates for _ in range(6)
        ]}
        rows[name] = {"mode": name, "market": "guangdong", "portfolio": "p", "revision": 21,
                      "day": "2026-10-10", "cut": "2026-10-09T21:00:00+08:00", "end": "2026-10-04",
                      "through": "2026-10-04", "kind": "六", "refs": ["2026-10-03"],
                      "issued": "2026-10-09T10:00Z", "available": "2026-10-09T13:00Z",
                      "rates": rates, "curves": {"K": base, "F": moved}}
    return rows


class WeatherFusionTests(unittest.TestCase):
    def test_strict_direction_by_block_and_hourly_mean(self):
        sources = forecasts()
        report = fusion.fuse(sources)
        self.assertEqual([b["direction"] for b in report["blocks"]], ["up", "down", "hold", "hold"])
        self.assertEqual(list(map(Decimal, report["predictions"]["a"])),
                         [Decimal("11.11")]*6 + [Decimal("10.78")]*6 + [11]*12)
        self.assertEqual(report["predictions"]["b"], ["-2"]*24)
        self.assertEqual(sources, forecasts())

    def test_incomplete_or_incompatible_forecast_reverts_whole_day(self):
        for key, value in (("available", "2026-10-09T13:01Z"), ("issued", "2026-10-09T14:00Z"),
                           ("available", None), ("issued", "2026-10-09T09:00"), ("revision", 22),
                           ("mode", "regional"), ("through", "2026-10-03"), ("portfolio", "q"),
                           ("refs", ["2026-10-05"]), ("rates", ["0"]*4), ("rates", ["NaN"]*4)):
            with self.subTest(key=key, value=value):
                sources = forecasts()
                sources["gfs_global"][key] = value
                self.assert_fallback(sources)
        sources = forecasts()
        for curves in sources["gfs_global"]["curves"].values():
            curves["c"] = curves.pop("b")
        self.assert_fallback(sources)
        del sources["gfs_global"]
        self.assert_fallback(sources)

    def assert_fallback(self, sources):
        report = fusion.fuse(sources)
        self.assertEqual(report["status"], "regional_fallback")
        self.assertIn("gfs_global", report["rejected"])
        self.assertEqual(report["predictions"], sources["regional"]["curves"]["F"])

    def test_historical_proxy_does_not_bypass_known_late_forecast(self):
        sources = forecasts()
        for source in sources.values():
            del source["available"]
        del sources["regional"]["issued"]
        with self.assertRaisesRegex(ValueError, "区域来源"):
            fusion.fuse(sources)
        self.assertEqual(fusion.fuse(sources, historical=True)["status"], "fused")
        sources["ecmwf_ifs"]["issued"] = "2026-10-09T13:01Z"
        self.assertEqual(fusion.fuse(sources, historical=True)["status"], "regional_fallback")

    def test_leader_option_uses_only_the_frozen_regional_list(self):
        sources = forecasts()
        with self.assertRaisesRegex(ValueError, "事前大户"):
            fusion.fuse(sources, protect_leaders=True)
        sources["regional"]["leaders"] = ["unknown"]
        with self.assertRaisesRegex(ValueError, "事前大户"):
            fusion.fuse(sources, protect_leaders=True)
        sources["regional"]["leaders"] = ["a"]
        report = fusion.fuse(sources, protect_leaders=True)
        self.assertEqual(report["protected"], ["a"])
        self.assertEqual(report["predictions"]["a"], sources["regional"]["curves"]["F"]["a"])
        self.assertNotEqual(report["predictions"]["a"], fusion.fuse(sources)["predictions"]["a"])

    def test_balanced_transfers_are_allowed_but_must_conserve_every_hour(self):
        sources = forecasts()
        gfs = sources["gfs_global"]["curves"]
        for source in sources.values():
            for variant in source["curves"].values():
                variant["c"] = variant["a"].copy()
        gfs["F"]["a"][0], gfs["F"]["c"][0] = "12.14", "12.10"
        self.assertEqual(fusion.fuse(sources)["status"], "fused")
        gfs["F"]["c"][0], gfs["F"]["c"][1] = "12.12", "12.10"
        self.assert_fallback(sources)

    def test_broken_account_or_unbalanced_hour_blocks_fusion(self):
        for amount in ("10.001", "12", "NaN", "-1"):
            sources = forecasts()
            sources["gfs_global"]["curves"]["F"]["a"][23] = amount
            self.assert_fallback(sources)
        sources = forecasts()
        sources["regional"]["curves"]["K"]["a"].pop()
        with self.assertRaisesRegex(ValueError, "区域来源"):
            fusion.fuse(sources)
        with self.assertRaisesRegex(ValueError, "区域来源"):
            fusion.fuse({})


class MonthRiskTests(unittest.TestCase):
    def setUp(self):
        self.sources = forecasts()
        for row in self.sources.values():
            row.update(day="2026-11-01", cut="2026-10-31T21:00:00+08:00", end="2026-10-26", through="2026-10-26")

    def past(self, day, net="2"):
        from datetime import date, timedelta
        d = date.fromisoformat(day)
        return {"market": "guangdong", "portfolio": "p", "version": fusion.VERSION, "day": day,
                "protect_leaders": False, "cut": f"{d-timedelta(days=1)}T21:00:00+08:00",
                "end": str(d-timedelta(days=6)), "available": f"{d+timedelta(days=5)}T13:00Z",
                "blocks": [{"start": h, "net": net, "actual_abs": "100"} for h in (0, 6, 12, 18)]}

    def test_transition_votes_are_not_day_votes(self):
        history = [self.past("2026-09-01"), self.past("2026-09-02", "4")]
        report = fusion.fuse(self.sources, month_history=history)
        self.assertEqual(report["month_risk"]["blocks"][0]["direction"], "insufficient")
        history += [self.past("2026-10-01"), self.past("2026-09-30", "-50")]
        history[2]["blocks"][1]["net"] = "-5"
        history[2]["blocks"][2]["actual_abs"] = "0"
        report = fusion.fuse(self.sources, month_history=history)
        blocks = report["month_risk"]["blocks"]
        self.assertEqual([b["direction"] for b in blocks], ["high", "mixed", "insufficient", "high"])
        self.assertEqual(Decimal(blocks[0]["median_bias"]), Decimal("0.025"))
        original = fusion.fuse(self.sources)
        del report["month_risk"]
        self.assertEqual(report, original)

    def test_fallback_and_cutoff_exclude_unavailable_labels(self):
        del self.sources["ecmwf_ifs"]
        late = self.past("2026-09-01")
        late["available"] = "2026-10-31T13:00:01Z"
        missing = self.past("2026-08-01")
        del missing["available"]
        history = [late, missing, self.past("2026-11-01"), self.past("2026-10-01")]
        result = fusion.fuse(self.sources, month_history=history)
        self.assertEqual(result["status"], "regional_fallback")
        self.assertEqual(result["month_risk"]["history"], [["2026-10-01"]])
        replay = fusion.fuse(self.sources, month_history=history, historical=True)
        self.assertEqual(replay["month_risk"]["history"], [["2026-08-01"], ["2026-10-01"]])

    def test_invalid_history_is_not_pooled(self):
        row = self.past("2026-10-01")
        with self.assertRaisesRegex(ValueError, "一份"):
            fusion.fuse(self.sources, month_history=[row, row])
        for key, value in (("portfolio", "q"), ("cut", "2026-09-30T12:00Z"), ("end", "2026-09-27"),
                           ("protect_leaders", True), ("version", "old"), ("blocks", [])):
            with self.subTest(key=key), self.assertRaises(ValueError):
                fusion.fuse(self.sources, month_history=[{**row, key: value}])

    def test_december_rollover_and_three_previous_transitions(self):
        for row in self.sources.values():
            row.update(day="2026-12-30", cut="2026-12-29T21:00:00+08:00", end="2026-12-24", through="2026-12-24")
        history = [self.past("2026-08-31")] + [self.past("2026-"+d, "-5") for d in ("09-30", "10-31", "11-30")]
        risk = fusion.fuse(self.sources, month_history=history)["month_risk"]
        self.assertEqual((risk["side"], risk["event"]), ("end", "2027-01-01"))
        self.assertEqual(risk["blocks"][0]["direction"], "low")
        self.assertEqual(len(risk["history"]), 3)

    def test_month_trial_is_additive_and_caps_only_positive_load(self):
        history = [self.past("2026-09-01", "12"), self.past("2026-10-01", "9")]
        history[0]["blocks"][1]["net"] = "-1"
        before = fusion.fuse(self.sources)
        trial = fusion.fuse(self.sources, month_history=history, month_trial=True)
        self.assertEqual(before["predictions"], trial["predictions"])
        extra = trial["month_trial"]
        self.assertEqual(extra["rates"], ["-0.03", "0", "-0.03", "-0.03"])
        self.assertEqual(Decimal(extra["predictions"]["a"][0]), Decimal("11.11")*Decimal(".97"))
        self.assertEqual(extra["predictions"]["b"], ["-2"]*24)
        regular = fusion.fuse(forecasts(), month_trial=True)
        self.assertFalse(regular["month_risk"]["review"])
        self.assertEqual(regular["predictions"], regular["month_trial"]["predictions"])

    def test_guangdong_metering_exposure_is_not_an_account_classification(self):
        sources = forecasts()
        sources["regional"]["refs"] = ["2026-09-30"]
        sources["gfs_global"]["refs"] = ["2026-08-31"]
        report = fusion.fuse(sources, month_trial=True)
        risk = report["month_risk"]
        self.assertFalse(risk["metering_verified"])
        self.assertFalse(risk["calendar_month_end"])
        self.assertEqual(set(risk["month_end_references"]), {"regional", "gfs_global"})
        self.assertEqual(report["predictions"], report["month_trial"]["predictions"])
        del sources["ecmwf_ifs"]
        self.assertEqual(fusion.fuse(sources, month_history=[])["month_risk"]["month_end_references"],
                         {"regional": ["2026-09-30"]})

    def test_no_guangdong_trial_for_an_unverified_market(self):
        for source in self.sources.values():
            source["market"] = "hainan"
        result = fusion.fuse(self.sources, month_trial=True)
        self.assertEqual(result["month_risk"]["status"], "unsupported_market")
        self.assertFalse(result["month_risk"]["review"])
        self.assertEqual(result["month_trial"]["predictions"], result["predictions"])
