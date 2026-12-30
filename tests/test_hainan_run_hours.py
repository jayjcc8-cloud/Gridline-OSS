from datetime import date, datetime
from decimal import Decimal
from importlib.util import find_spec
from unittest import TestCase, skipUnless
from unittest.mock import patch

from tests.hainan_models import hainan_diagnostics as diag
from tests.hainan_models import hainan_run_hours as model


@skipUnless(find_spec("numpy"), "使用负荷实验环境运行")
class RunHours(TestCase):
    def setUp(self):
        import numpy as np

        self.history = np.ones((42, 24))
        self.base = [0.8] * 24

    @patch.object(model, "batch_history")
    def test_focus_preserves_blocks_and_only_extends_after_three_days(self, fetch):
        import numpy as np

        h, b = diag.SITE_A, model.SITE_G
        ev = self.history.copy()
        ev[:, :6] = 0
        ev[:, 6] = 5
        self.history[-3:] = 0.1
        fetch.side_effect = lambda conn, batch, user, *args: ev if user == h else self.history
        curves = {h: list(range(24)), b: self.base}
        batch = dict(curves={diag.layered.METHOD: curves}, load_through="2026-12-11",
                     origin={"input_revision": 7})
        short = diag.focus_plan(None, batch, 3)
        fetch.assert_called_once_with(None, batch, h, date(2026, 10, 31))
        np.testing.assert_array_equal(short["site_g"], np.zeros(24))
        trial = diag.focus_plan(None, batch, 4)
        np.testing.assert_allclose(trial["site_g"] + self.base, 0.1)
        shift = trial["site_a"]["within_6h"]
        np.testing.assert_allclose(shift.reshape(4, 6).sum(1), 0, atol=1e-12)
        np.testing.assert_array_equal(shift[:6], np.zeros(6))
        self.assertGreater(shift[6], 0)
        self.assertAlmostEqual(trial["site_a"]["days_42"].sum(), 0)
        hours = [dict(predicted_mwh=1, actual_mwh=1) for _ in range(24)]
        scored = diag.focus_scores(trial, curves, curves, hours)
        np.testing.assert_allclose(scored["portfolio"]["errors"]["joint"], shift + trial["site_g"])
        self.assertIn("missing", diag.focus_scores(trial, curves, {h: curves[h]}, hours))
        fetch.side_effect = model.HistoryUnavailable("缺档")
        self.assertIn("missing", diag.focus_plan(None, batch, 4))
        self.assertEqual(curves[b], [0.8] * 24)

    def test_screen_distinguishes_varying_run_hours_from_a_fixed_shift(self):
        self.history[:] = 0.02
        self.assertIsNone(model.levels(self.history))
        self.history[:, :8] = 0.40
        self.assertFalse(model.levels(self.history)["selected"])
        self.history[::2, :8] = 0.02
        levels = model.levels(self.history)
        self.assertTrue(levels["selected"])
        self.assertAlmostEqual(levels["threshold"], 0.21)
        self.assertEqual(levels["hours"], [0, 4, 8])

    def test_frozen_hysteresis_uses_prior_28_days_and_resets_at_ninety_percent(self):
        self.history[-3:] = 0.71
        self.assertFalse(model.reduced(self.history))
        self.history[-3:] = 0.69
        self.assertTrue(model.reduced(self.history))
        self.history[-3:] = 0.8
        self.assertFalse(model.reduced(self.history))
        self.history[-4] = 0.2
        self.assertTrue(model.reduced(self.history))
        self.history[-3:] = 0.9
        self.assertFalse(model.reduced(self.history))
        self.history[:] = 0
        self.assertFalse(model.reduced(self.history))

    def test_fixed_curve_and_lead_boundary(self):
        import numpy as np

        self.history[:] = 0.1
        self.history[:-3, :8] = 1.0
        for day, hours in zip(self.history[-3:], (1, 2, 3)):
            day[:hours] = 0.6
        # 39 full shifts and six recent running hours. Two expected hours.
        weights = np.array([42, 41, 40, 39, 39, 39, 39, 39] + [0] * 16)
        expected = 0.1 + 2 * 0.9 * weights / weights.sum()
        for lead in range(1, 8):
            result = model.predict(self.history, self.base, lead)
            self.assertTrue(result["reduced"])
            self.assertEqual(result["changed"], lead <= 3)
            np.testing.assert_allclose(
                result["candidate"], expected if lead <= 3 else self.base
            )

    def test_partial_shutdown_never_creates_a_zero_forecast(self):
        self.history[-3:] = 0
        self.history[-1, 0] = 1
        self.assertFalse(model.predict(self.history, self.base, 1)["changed"])
        self.assertFalse(model.predict(self.history, [0] * 24, 1)["changed"])
        self.history[-1, 0] = float("nan")
        with self.assertRaises(ValueError):
            model.predict(self.history, self.base, 1)

    def test_level_requires_three_confirmations_without_weekend_or_restart(self):
        import numpy as np

        end = date(2026, 12, 13)  # Sunday
        self.history[-7] = 0.1
        self.history[-6] = 1.5  # Tuesday restart
        self.history[-5:-2] = 0.7
        self.history[-2:] = 1.3
        result = model.scale_trial(self.history, 0.5, end, self.base, 0.75)
        self.assertEqual(result["signal"], "down")
        self.assertEqual(result["dates"], [date(2026, 12, i) for i in (9, 10, 11)])
        self.assertAlmostEqual(result["reference_mwh"], 24)
        self.assertAlmostEqual(result["operating_mwh"], 16.8)
        self.assertAlmostEqual(result["recent_components"]["night_equivalent_mwh"], 16.8)
        self.assertAlmostEqual(result["recent_components"]["above_night_mwh"], 0)
        self.assertAlmostEqual(result["reference_components"]["above_night_mwh"], 0)
        np.testing.assert_allclose(result["candidate"], (0.8 + 0.75 * 0.7 + 0.25 * 0.1) / 2)
        self.history[-5] = 1
        self.assertEqual(model.scale_trial(self.history, 0.5, end, self.base, 1)["signal"], "stable")
        self.history[-5:-2] = 1.3
        self.assertEqual(model.scale_trial(self.history, 0.5, end, self.base, 1)["signal"], "up")

    def test_equal_daily_shares_and_stale_or_zero_guards(self):
        import numpy as np

        end = date(2026, 12, 11)
        self.history[:] = 0
        self.history[:20, :4] = 1
        self.history[20:40, 4:8] = 3
        result = model.scale_trial(self.history, 0.5, end, self.base, 1)
        np.testing.assert_allclose(result["operating_shares"], [0.125] * 8 + [0] * 16)
        self.assertFalse(model.scale_trial(self.history, 0.5, end, [0] * 24, 1)["changed"])
        self.history[-10:] = 0
        self.assertFalse(model.scale_trial(self.history, 0.5, end, self.base, 1)["changed"])
        self.history[-1] = 1
        self.assertEqual(model.scale_trial(self.history, 0.5, end, self.base, 1)["signal"], "stale")

    @patch.object(model.store, "_user_days")
    def test_replay_respects_frozen_revision_and_rejects_missing_dates(self, fetch):
        end = date(2026, 8, 11)
        batch = {
            "market": "hainan",
            "version": model.hainan_priority.VERSION,
            "origin": {
                "cutoff": "2026-08-15T21:00:00+08:00",
                "day": "2026-08-16",
                "input_revision": 7,
            },
            "load_through": end.isoformat(),
            "curves": {"workbench": {model.SITE_G: self.base}},
        }
        fetch.return_value = [
            {
                "reading_date": model.START + i * model.DAY,
                "record_status": "VALID",
                "amounts": [Decimal("1")] * 24,
            }
            for i in range(42)
        ]
        self.assertEqual(model.compare(None, batch, model.SITE_G)["gap_days"], 5)
        fetch.assert_called_once_with(
            None, end, 7, start_date=model.START, user_code=model.SITE_G
        )
        fetch.return_value.pop(10)
        with self.assertRaisesRegex(ValueError, "不连续"):
            model.compare(None, batch, model.SITE_G)

    def test_industrial_history_seals_both_windows_and_does_not_backfill_missing_users(self):
        delivery = date(2026, 9, 1)
        first = delivery - model.similar_base.WINDOW * model.DAY
        last = delivery - 5 * model.DAY
        cutoff = datetime(2026, 8, 31, 12, tzinfo=model.LOCAL)
        user = model.SITE_G
        older = {str(first - model.DAY): 10}
        recent = {str(first): 11, str(last): 12}
        batch = dict(load_through=str(last), origin=dict(day=str(delivery), cutoff=cutoff.isoformat(),
                                                         input_revision=7, user_hourly_batches=recent))

        def row(d, amount):
            return dict(reading_date=d, record_status="VALID", amounts=[Decimal(amount)] * 24)

        rows = [row(model.START + i * model.DAY, 1) for i in range((last - model.START).days + 1)]
        overlay = {date.fromisoformat(d): {user: row(date.fromisoformat(d), n)} for d, n in (older | recent).items()}
        with patch.object(model.forecast_load, "batches", return_value=older) as latest:
            model.pin_earlier_batches(None, batch)
            latest.assert_called_once_with(None, model.START, cutoff, 7, last=first - model.DAY)
            self.assertEqual(batch["run_hour_batches"], older)
        with (
            patch.object(model.forecast_load, "batches", side_effect=AssertionError),
            patch.object(model.forecast_load, "readings", return_value=overlay) as read,
            patch.object(model.store, "_user_days", return_value=rows),
        ):
            rebuilt = {"origin": batch["origin"], "load_through": str(last)}
            model.pin_earlier_batches(None, rebuilt, frozen=batch)
            self.assertEqual(rebuilt, batch)
            result = model.batch_history(None, rebuilt, user)
            read.assert_called_once_with(None, older | recent, cutoff, [user])
            self.assertEqual([result[(d - model.START).days, 0] for d in overlay], [10, 11, 12])
            overlay[last] = {}
            with self.assertRaisesRegex(model.HistoryUnavailable, "不连续"):
                model.batch_history(None, rebuilt, user)
            with self.assertRaisesRegex(ValueError, "窗口"):
                model.batch_history(None, dict(rebuilt, run_hour_batches={str(first): 22}), user)
            with self.assertRaisesRegex(ValueError, "已结束"):
                model.settled_history(None, user, 7, cutoff.date(), cutoff=cutoff)
            read.reset_mock()
            original = dict(batch, origin={k: v for k, v in batch["origin"].items() if k != "user_hourly_batches"})
            read.return_value = {first - model.DAY: overlay[first - model.DAY]}
            older_only = model.batch_history(None, original, user)
            read.assert_called_once_with(None, older, cutoff, [user])
            self.assertEqual(older_only[(first - model.START).days - 1, 0], 10)
            self.assertEqual(older_only[-1, 0], 1)
            read.reset_mock()
            del original["run_hour_batches"]
            model.pin_earlier_batches(None, original, frozen=original.copy())
            self.assertTrue((model.batch_history(None, original, user) == 1).all())
            read.assert_not_called()

    @patch.object(model.store, "_user_days")
    def test_december_load_cannot_change_the_screen_or_site_g_threshold(self, fetch):
        batch = {
            "market": "hainan",
            "version": model.hainan_priority.VERSION,
            "origin": {
                "cutoff": "2026-12-08T21:00:00+08:00",
                "day": "2026-12-09",
                "input_revision": 9,
            },
            "load_through": "2026-12-04",
            "curves": {"workbench": {model.SITE_G: self.base, "other": self.base}},
        }
        rows = []
        for i in range((date(2026, 12, 4) - model.START).days + 1):
            day = model.START + i * model.DAY
            amounts = [Decimal("0.02")] * 24
            if day.month == 12:
                amounts[0] = Decimal("2")
            elif i % 2:
                amounts[:8] = [Decimal("0.40")] * 8
            rows.append({"reading_date": day, "record_status": "VALID", "amounts": amounts})
        fetch.return_value = rows
        other = model.compare(None, batch, "other")
        self.assertAlmostEqual(other["threshold"], 0.21)
        self.assertEqual(other["recovery"]["state"], "short")
        self.assertEqual(other["weekday"]["weeks"], 6)
        self.assertEqual(other["scale"]["on_delivery"], other["weekday"]["on_delivery"])
        self.assertEqual(other["scale"]["signal"], "insufficient")
        frozen = model.compare(None, batch, model.SITE_G)
        self.assertEqual(frozen["threshold"], 0.60)
        self.assertNotIn("recovery", frozen)
        self.assertNotIn("weekday", frozen)
        self.assertNotIn("scale", frozen)
