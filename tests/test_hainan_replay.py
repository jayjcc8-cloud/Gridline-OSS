"""Public replay safeguards, with no database or private input files."""

from contextlib import nullcontext
from datetime import date
import json
from unittest import TestCase
from unittest.mock import patch

from src import cli, runtime
from src.forecast import hainan_replay as replay
from src.versions import fingerprint
from tests.hainan_models import hainan_forward


class Replay(TestCase):
    def test_manifest_and_scope(self):
        pins = json.loads(replay.PINS.read_text(encoding="utf-8"))
        self.assertEqual(pins, {})
        with patch.object(replay, "local_connection") as db:
            for day, portfolio in [(date(2026, 12, 25), "海南零售"), (date(2026, 12, 21), "other")]:
                with self.assertRaisesRegex(replay.ReplayMismatch, "replay_not_registered"):
                    replay.replay(day, portfolio)
            db.assert_not_called()

    def test_no_cancellation_or_incomplete_curves(self):
        key = fingerprint({"a": ["1"] * 24, "b": ["3"] * 24})
        self.assertEqual(replay._hours({"a": [1] * 24, "b": [3] * 24}, key, "actual"), ["4"] * 24)
        for curves in ({"a": [2] * 24, "b": [2] * 24}, {"a": [1] * 23}, {"a": [None] * 24}, {}):
            with self.assertRaises(replay.ReplayMismatch):
                replay._hours(curves, key, "actual")

    def test_only_registered_read_only_path(self):
        args = ["report", "replay", "--market", "hainan", "--kind", "review",
                "--date", "2026-12-21", "--portfolio", "海南零售"]
        synthetic = {"2026-12-21": {"cutoff": "2026-12-20T12:00:00+08:00",
                                    "method": "hn_layered_v1+weekend_state_v1"}}
        self.enterContext(patch.object(replay, "PINS")).read_text.return_value = json.dumps(synthetic)
        token = runtime.READ_ONLY.set(True)
        self.addCleanup(runtime.READ_ONLY.reset, token)
        with (patch.object(replay, "local_connection", return_value="dsn") as db,
              patch.object(replay, "read_snapshot", return_value=nullcontext("connection")) as snapshot,
              patch.object(hainan_forward, "replay_primary", return_value={"origin": {"day": "wrong"},
                           "curves": {hainan_forward.PRIMARY: {}}}) as historical,
              patch.object(hainan_forward, "build_primary") as current):
            self.assertEqual(cli.execute(args[:2])[0], 64)
            self.assertEqual(cli.execute(args + ["archive"])[0], 64)
            self.assertEqual(cli.execute(args[:5] + ["forecast"] + args[6:])[0], 64)
            db.assert_not_called()
            code, result = cli.execute(args)
            self.assertEqual((code, result["errors"]), (2, ["replay_input_mismatch"]))
            db.assert_called_once_with(autostart=False)
            snapshot.assert_called_once_with("dsn", "hainan")
            self.assertEqual(historical.call_args.args[-1], "hn_layered_v1+weekend_state_v1")
            self.assertEqual(historical.call_args.args[2].isoformat(), "2026-12-20T12:00:00+08:00")
            current.assert_not_called()

    def test_modified_period_child_rejected(self):
        day = date(2026, 12, 24)
        values = {str(day): {}}
        changes = {str(day): {"a": {"values": ["1"] * 24}}}
        from unittest.mock import Mock
        conn = Mock()
        conn.execute.return_value.fetchone.return_value = dict(header={"parent_period_id": "parent"},
                                                             evidence=dict(daily=values, adjustments=changes))
        key = "PF_" + fingerprint(["parent", str(day), "a", changes[str(day)]["a"]])
        with patch.object(replay.periods, "frozen_daily", return_value=({"params": {"max_gap_days": 3}}, values)):
            self.assertEqual(replay._period(conn, day, key)[2], changes[str(day)])
            changes[str(day)]["a"]["values"][0] = "2"
            with self.assertRaisesRegex(replay.ReplayMismatch, "replay_adjustment_mismatch"):
                replay._period(conn, day, key)
