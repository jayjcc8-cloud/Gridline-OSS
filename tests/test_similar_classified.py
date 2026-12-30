import json
from copy import deepcopy
from datetime import date
from decimal import Decimal, localcontext
from unittest import TestCase

from src.modeling import similar_classified as sc
from src.modeling import similar_days as sd
from src.modeling import similar_profile as sp
from src.modeling.load_patterns import DAY


class ClassifiedTests(TestCase):
    def setUp(self):
        self.day = date(2026, 12, 15)
        self.end = self.day-6*DAY
        self.days = [self.end-i*DAY for i in range(50)]
        self.calendar = dict.fromkeys(self.days, "工")
        self.curves = {d: [10.]*24 for d in self.days}
        self.detail = {"band": "low", "profile": True, "response": []}

    def label(self, **kwargs):
        return sc._classify({**self.detail, **kwargs}, self.day, self.end, self.curves, self.calendar, "工")

    def test_periodicity_requires_an_advantage_at_the_target_weekday(self):
        self.assertEqual(self.label(), "regular")
        for d in self.days:
            if d.weekday() == self.day.weekday():
                self.curves[d] = [11.]*24
        self.assertEqual(self.label(), "periodic")
        self.assertEqual(self.label(response=[{"boost": 1}]), "thermal")
        self.assertEqual(self.label(band="high"), "high")
        for d in self.days[:3]:
            self.curves[d] = [25.]*24
        self.assertEqual(self.label(response=[{"boost": 1}]), "shift")
        self.curves.pop(self.end)
        self.assertEqual(self.label(), "missing")
        self.end -= 2*DAY
        self.assertEqual(self.label(), "stale")

    def test_class_choice_excludes_both_sets_of_references_and_preserves_fills(self):
        cities = dict.fromkeys(["meterA", "meterB"], "C")
        obs = {"C": {d: [22]*4 for d in self.days}}
        issued = {"C": {self.day: {"blocks": [22]*4}}}
        valid = {u: set(self.days) for u in cities}
        masses = dict.fromkeys(cities, 240.)
        history = {u: {d: {"amounts": [Decimal(10)]*24, "record_status": "VALID"} for d in self.days}
                   for u in cities}
        a, b, fill = self.days[4:7]
        history["meterA"][a]["amounts"] = [Decimal(1)]*24
        obs["C"][b] = [22.6]*4
        for d in self.days[6:14]:
            obs["C"][d] = [25]*4
        audit = sd.rank(self.day, self.end, self.days[4:14], masses, cities, valid, obs, issued)

        def predict(refs):
            return sd.predict(history, valid, {}, refs, self.days)

        base = predict([a])
        base["sample_fallbacks"]["meterB"] = [fill]
        saved = deepcopy(base)
        trial = sp.evaluate(self.day, self.end, audit, history, valid, masses, self.calendar, cities,
                            obs, issued, base, predict)
        # Isolate the routing from the weekly-band estimator.
        trial["users"]["meterA"].update(self.detail)
        sc.extend(trial, self.day, self.end, audit, history, valid, masses, self.calendar, obs, issued, base, predict)
        raw = trial["variants"]["classified"]
        self.assertEqual(raw["changes"], {"regular": {"dates": [b], "users": 1}})
        self.assertEqual(raw["predictions"]["meterB"], base["predictions"]["meterB"])
        self.assertEqual(base, saved)
        view = sp.summary(trial)
        dates = view["classification"]["guard"]["dates"]
        self.assertTrue(dates)
        self.assertFalse(set(dates) & set(map(str, (a, b, fill))))
        for key in ("meterA", "meterB", "predictions", "sample_fallbacks"):
            self.assertNotIn(key, json.dumps(view, default=str))

        def text_only(refs):
            return {**base, "predictions": {u: [v+".0" for v in values] for u, values in base["predictions"].items()}}

        sc.extend(trial, self.day, self.end, audit, history, valid, masses, self.calendar,
                  obs, issued, base, text_only)
        self.assertEqual(trial["classification"]["choices"]["regular"]["substituted"], 1)
        self.assertEqual(trial["variants"]["classified"]["status"], "unchanged")
        self.assertEqual(trial["classification"]["guard"]["fallback"], "no_adjustments")

    def test_edited_samples_and_future_data_cannot_trigger_a_change(self):
        u = "account"
        valid = {u: set(self.days+[self.day])}
        history = {u: {d: {"amounts": [Decimal(10)]*24} for d in valid[u]}}
        history[u][self.days[2]]["sample_changes"] = ["edited"]
        history[u][self.days[3]]["source_record_status"] = "OTHER"
        observed = sp.raw_history(history, valid, u, self.end)
        self.assertEqual(set(observed), set(self.days)-set(self.days[2:4]))
        self.assertEqual(self.label(band="insufficient"), "insufficient")
        self.assertEqual(self.label(band="zero"), "zero")

    def test_guard_requires_support_for_both_orders(self):
        base = {"a": ["10"]*24, "b": ["10"]*24}
        proposal = {"a": ["12"]*24, "b": ["12"]*24}
        pool = {str(i): {"a": ["11"]*24, "b": ["11"]*24} for i in range(4)}
        labels = {"a": "regular", "b": "thermal"}
        # Adding either group alone fixes the error, adding it last destroys the improvement.
        final, guard = sc._guard(base, proposal, labels, pool)
        self.assertEqual(final, base)
        self.assertEqual(guard["fallback"], "no_supported_class")
        self.assertEqual(guard["tests"]["thermal"]["better"], 0)
        proposal["a"] = base["a"]
        self.assertEqual(sc._guard(base, proposal, labels, pool)[0], proposal)
        pool.pop("0")
        self.assertEqual(sc._guard(base, proposal, labels, pool)[1]["fallback"], "insufficient_days")

    def test_untested_accounts_never_follow_a_supported_group(self):
        base = {str(i): ["10"]*24 for i in range(20)}
        proposal = {u: ["11"]*24 for u in base}
        pool = {str(i): {u: proposal[u] for u in base if u != "0"} for i in range(4)}
        final, audit = sc._guard(base, proposal, dict.fromkeys(base, "thermal"), pool)
        self.assertEqual(audit["retained"], 19)
        self.assertEqual(final["0"], base["0"])
        self.assertTrue(all(r["kind"] == "broad" for r in audit["exposure"]))
        base["0"] = ["1"]*24
        with localcontext() as context:
            context.prec = 15
            low = sc._guard(base, proposal, dict.fromkeys(base, "thermal"), pool)
        self.assertEqual(low, sc._guard(base, proposal, dict.fromkeys(base, "thermal"), pool))
        base["0"] = ["1000"]*24
        final, audit = sc._guard(base, proposal, dict.fromkeys(base, "thermal"), pool)
        self.assertEqual(audit["fallback"], "insufficient_coverage")
        self.assertEqual(final, base)
