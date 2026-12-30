from datetime import date, timedelta
from unittest import TestCase

from src.modeling import similar_marginal as model


def curve(a, b=0):
    return [str(a), str(b)]+["0"]*22


class MarginalTests(TestCase):
    def test_own_improvement_can_worsen_combined_error(self):
        result = model.realized({"a": curve(1), "b": curve(9)}, {"a": curve(3), "b": curve(9)},
                                {"a": curve(4), "b": curve(6)})
        a = result["users"]["a"]
        self.assertEqual((a["own_mwh"], a["last_mwh"], result["change_mwh"]), ("-2", "2", "2"))
        self.assertEqual(a["bound_mwh"], "2")

    def test_opposite_answers_when_other_moves_are_already_present(self):
        result = model.realized({"a": curve(5), "b": curve(5)}, {"a": curve(7), "b": curve(7)},
                                {"a": curve(6), "b": curve(6)})
        self.assertEqual(result["change_mwh"], "0")
        for row in result["users"].values():
            self.assertEqual((row["alone_mwh"], row["last_mwh"]), ("-2", "2"))
        self.assertEqual(model._verdict([-2]*8, [2]*8)["status"], "mixed")

    def test_no_false_precision_or_missing_labels(self):
        third = "0."+"3"*28
        d = {"a": curve(0), "b": curve(1000)}
        x = model.realized(d, {**d, "a": curve(third)}, d)
        self.assertEqual(x["change_mwh"], third)
        with self.assertRaisesRegex(ValueError, "固定评分户"):
            model.realized(d, d, {"a": curve(0)})
        with self.assertRaisesRegex(ValueError, "有限"):
            model.realized(d, d, {**d, "a": curve("NaN")})

    def test_joint_check_rejects_incompatible_support(self):
        base = {"a": curve(5, 5), "b": curve(5, 5)}
        adjusted = {"a": curve(6, 5), "b": curve(5, 6)}
        pool = {str(i): {"a": curve(x, y), "b": curve(5, 5)}
                for i, (x, y) in enumerate([(7, 7), (7, 7), (3, 7), (7, 3)])}
        r = model._assess(base, adjusted, model._changes(base, adjusted), pool)
        self.assertEqual(r["counts"], {"supported": 2})
        self.assertEqual(r["keep"], [])
        self.assertEqual(r["joint_change_mwh"], ["-2", "-2", "0", "0"])
        self.assertEqual(r["subtotal_hours"], curve(10, 10))

    def test_scenarios_exclude_references_quarantine_and_level_checks(self):
        d = date(2026, 12, 9)
        days = [d-timedelta(days=i) for i in range(13)]
        base = {"a": curve(1)}
        choice = {"reference_dates": days[:2], "predictions": base, "sample_fallbacks": {}}
        proposal = {"predictions": {"a": curve(2)},
                    "users": {"a": {"reason": "level_support", "checks": [{"day": str(days[2])}]}}}
        audit = {"candidates": [{"day": day, "score": i, "age": i} for i, day in enumerate(days)]}
        history = {"a": {day: {"amounts": curve(3)} for day in days}}
        def assess(last, valid):
            return model.stress(choice, proposal, audit, history, {"a": set(valid)}, {days[3]}, last)
        r = assess(d, days)
        self.assertEqual(r["support"]["dates"], sorted(map(str, days[4:12])))
        self.assertEqual(r["keep"], ["a"])
        sparse = assess(d, days[:7])
        self.assertEqual((sparse["counts"], sparse["keep"]), ({"unknown": 1}, []))
        with self.assertRaisesRegex(ValueError, "截止"):
            assess(days[1], days)

    def test_magnitude_and_frequency_must_agree(self):
        self.assertEqual(model._verdict([-1]*3+[5], [-1]*4)["status"], "mixed")
        self.assertEqual(model._verdict([1]*3+[0], [1]*4)["status"], "adverse")
        self.assertEqual(model._verdict([], [])["status"], "unknown")
