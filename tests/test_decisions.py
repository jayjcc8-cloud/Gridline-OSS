"""Transaction and provenance regression checks in an isolated PostgreSQL database."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from pathlib import Path
from threading import Barrier, Event
import unittest
from unittest.mock import patch
from uuid import uuid4

import psycopg
from psycopg.types.json import Jsonb

from tests.db_fixture import temporary_database

from src.forecast import candidates, decisions, inputs
from src.markets import LOCAL


class TraderDecisions(unittest.TestCase):
    def test_boolean_cannot_select_an_hour_or_acknowledge_a_revision(self):
        cid = self.candidate()
        item = {"kind": "user_target", "user_code": "乙", "hour": 0, "value": "1"}
        with self.assertRaisesRegex(ValueError, "时段编号"):
            self.save(cid, 0, "invalid-hour", [item | {"hour": True}])
        with self.assertRaisesRegex(ValueError, "修订号"):
            self.save(cid, False, "invalid-revision", [item])
        self.assertEqual(decisions.draft(self.dsn, cid)["revision"], 0)

    @classmethod
    def setUpClass(cls):
        cls.dsn = cls.enterClassContext(temporary_database("decisions"))
        with psycopg.connect(cls.dsn) as conn:
            conn.execute(Path("src/forecast/candidates.sql").read_text())

    def candidate(self, *, gap=False, scope="roster", adoptable=True, meter="settlement_user",
                  generated_at=None, delivery=None, market="guangdong"):
        cid = "test_" + uuid4().hex
        day = delivery or (datetime.now(LOCAL).date() + timedelta(days=2))
        start = datetime.combine(day, time.min, LOCAL)
        hours = [{"hour": i, "interval_start": (start + timedelta(hours=i)).isoformat(),
                  "interval_end": (start + timedelta(hours=i+1)).isoformat()} for i in range(2)]
        rows = [{"user_code":"甲", "values":["10", "8"], "meter_scope":"settlement_user"},
                {"user_code":"乙", "values":["20", None if gap else "17"], "meter_scope":meter}]
        for row in rows:
            row.update(reference_dates=["2026-11-20"], gap=None)
        payload = dict(market=market, portfolio=self._testMethodName, delivery_date=day.isoformat(),
                       scope=scope, adoptable=adoptable, hours=hours, users=rows,
                       input={"meter_scope":"settlement_user"}, roster_version="fixture")
        with psycopg.connect(self.dsn) as conn:
            conn.execute("INSERT INTO forecast.candidates (candidate_id,payload,generated_at) VALUES (%s,%s,%s)",
                         (cid, Jsonb(payload), generated_at or start - timedelta(days=1)))
        return cid

    def save(self, cid, revision, key, items):
        return decisions.edit(self.dsn, cid, expected_revision=revision, request_id=key, actor="值班员",
                              reason="检修通知", source="通知第 1 行", items=items)

    def adopt(self, cid, rev=0, current=None, key="confirm"):
        return decisions.confirm(self.dsn, cid, expected_revision=rev, expected_current=current,
                                 request_id=key, actor="值班员")

    def test_input_trace_stops_at_adoption_and_rollback_keeps_no_partial_edit(self):
        cid = self.candidate()
        item = [{"kind": "user_target", "hour": 0, "user_code": "乙", "value": "13"}]
        with patch("src.forecast.decisions.record_inputs", side_effect=RuntimeError("receipt")):
            with self.assertRaisesRegex(RuntimeError, "receipt"):
                self.save(cid, 0, "one", item)
        self.save(cid, 0, "one", item)
        self.save(cid, 0, "one", item)
        adoption = self.adopt(cid, rev=1)
        self.save(cid, 1, "two", [dict(item[0], value="14")])
        chain = inputs.trace(self.dsn, adoption_id=adoption["adoption_id"])
        self.assertEqual([e["kind"] for e in chain], ["candidate", "adjustment", "adoption"])
        self.assertEqual([e["origin"] for e in chain], ["legacy", "recorded", "recorded"])
        self.assertIsNone(chain[0]["backend_sha256"])
        self.assertEqual(chain[1]["inputs"]["request_id"], "one")
        self.assertEqual(inputs.trace(self.dsn, candidate_id=cid, revision=1), chain[:2])
        with psycopg.connect(self.dsn) as conn:
            conn.execute("UPDATE forecast.adjustments SET command='{}' WHERE candidate_id=%s AND revision=2", (cid,))
        self.assertEqual(inputs.trace(self.dsn, adoption_id=adoption["adoption_id"]), chain)
        with self.assertRaisesRegex(ValueError, "输入凭据"):
            inputs.trace(self.dsn, candidate_id=cid)

    def test_draft_keeps_frozen_hours_and_edits(self):
        cid = self.candidate(gap=True)
        self.save(cid, 0, "desk-edit", [{"kind": "user_target", "hour": 0, "user_code": "乙", "value": "13"}])
        full = decisions.draft(self.dsn, cid, workflow=True)
        self.assertEqual(full["revision"], 1)
        self.assertEqual(full["users"][1]["values"], ["20", None])
        self.assertEqual(full["users"][1]["final"], ["13", None])
        self.assertEqual(full["missing_cells"], 1)
        self.assertIn("targets", full["users"][0])

    def test_archive_keeps_candidates_and_every_confirmation_in_its_market_and_scope(self):
        day = datetime.now(LOCAL).date() + timedelta(days=2)
        original, replacement, trial = (self.candidate(delivery=day), self.candidate(delivery=day),
                                        self.candidate(delivery=day, adoptable=False))
        legacy_dates = ["2026-11-20"]
        with psycopg.connect(self.dsn) as conn:
            conn.execute("UPDATE forecast.candidates SET payload=payload || %s WHERE candidate_id=%s",
                         (Jsonb({"shared_reference_dates": None, "params": {"reference_dates": legacy_dates}}), trial))
        first = self.adopt(original)
        next_one = self.adopt(replacement, current=first["adoption_id"])
        sample = self.adopt(trial)
        self.adopt(self.candidate(delivery=day + timedelta(days=1)))
        adoptions = decisions.list_adoptions(self.dsn, "guangdong", self._testMethodName, day)
        versions = candidates.list_candidates(self.dsn, "guangdong", self._testMethodName, day)
        self.assertEqual(decisions.list_adoptions(self.dsn, "hainan", self._testMethodName, day), [])
        self.assertEqual(candidates.list_candidates(self.dsn, "hainan", self._testMethodName, day), [])
        self.assertEqual({row["candidate_id"] for row in versions}, {original, replacement, trial})
        self.assertEqual(next(row["reference_dates"] for row in versions if row["candidate_id"] == trial),
                         legacy_dates)
        records = {row["adoption_id"]: (row["candidate_id"], row["is_current"], row["mode"])
                   for row in adoptions}
        self.assertEqual(records, {first["adoption_id"]: (original, False, "official"),
                                   next_one["adoption_id"]: (replacement, True, "official"),
                                   sample["adoption_id"]: (trial, True, "trial")})
        self.assertEqual(decisions.read_adoption(self.dsn, first["adoption_id"]), first)

    def test_shutdown_restores_original_edits_and_gaps_without_changing_membership(self):
        from src.forecast.review import _effective_edits

        cid = self.candidate(gap=True)
        change = dict(actor="值班员", user_codes=["乙"], stopped=True, expected_revision=1, request_id="stop")
        previous = self.save(cid, 0, "target", [{"kind":"user_target","hour":0,"user_code":"乙","value":"13"}])
        stopped = decisions.set_shutdown(self.dsn, cid, **change)
        self.assertEqual(stopped, decisions.set_shutdown(self.dsn, cid, **change))
        self.assertEqual(stopped["users"][1]["final"], ["0", "0"])
        self.assertEqual(stopped["users"][1]["values"], ["20", None])
        self.assertEqual([h["adopted_mwh"] for h in stopped["hours"]], ["10","8"])
        self.assertEqual(stopped["user_subtotal_mwh"], "18")
        self.assertEqual(stopped["missing_cells"], 0)
        edits = _effective_edits(stopped)
        self.assertEqual(edits[0]["user_target","乙"]["reason"], "交付日停产")
        self.assertEqual(edits[1]["estimate","乙"]["value"], "0")
        with self.assertRaisesRegex(ValueError, "恢复"):
            self.save(cid, 2, "overlap", [{"kind":"user_target","hour":0,"user_code":"乙","value":"2"}])
        adoption = self.adopt(cid, rev=2)
        with self.assertRaises(decisions.Conflict):
            decisions.set_shutdown(self.dsn, cid, **(change | {"stopped":False,"request_id":"stale"}))
        with self.assertRaisesRegex(ValueError, "名单"):
            decisions.set_shutdown(self.dsn, cid, **(change | {"user_codes":["乙","名单外"],"request_id":"invalid","expected_revision":2}))
        restored = decisions.set_shutdown(self.dsn, cid, **(change | {"stopped":False,"request_id":"restore","expected_revision":2}))
        for field in ("users", "hours", "user_subtotal_mwh", "missing_cells"):
            self.assertEqual(restored[field], previous[field])
        self.assertEqual(_effective_edits(restored), _effective_edits(previous))
        self.assertEqual(decisions.read_adoption(self.dsn, adoption["adoption_id"])["total_mwh"], "18")
        other = self.candidate(delivery=date.fromisoformat(stopped["delivery_date"])+timedelta(days=1))
        self.assertFalse(any(u.get("shutdown") for u in decisions.draft(self.dsn, other)["users"]))

    def test_missing_estimate_group_revisions_receipts_and_immutable_adoption(self):
        cid = self.candidate(gap=True)
        before = decisions.draft(self.dsn, cid)
        self.assertEqual(before["missing_cells"], 1)
        self.assertEqual(before["hours"][1]["user_mwh"], "8")
        self.assertIsNone(before["total_mwh"])
        with self.assertRaisesRegex(ValueError, "未解释"):
            self.adopt(cid)
        noop = [{"kind":"group_delta","hour":0,"value":"-100"},
                {"kind":"user_target","user_code":"乙","hour":1,"value":"17"}]
        with self.assertRaisesRegex(ValueError, "起始量"):
            self.save(cid, 0, "atomic", noop)
        self.assertEqual(decisions.draft(self.dsn,cid), before)
        fill = [{"kind":"estimate","hour":1,"user_code":"乙","value":"0"}]
        filled = self.save(cid, 0, "fill", fill)
        self.assertEqual(filled["hours"][1]["estimated_count"], 1)
        self.assertIsNone(filled["users"][1]["values"][1])
        self.assertEqual(filled["users"][1]["final"][1], "0")
        adjust = [
            {"kind":"user_target","hour":0,"user_code":"甲","value":"8"},
            {"kind":"group_delta","hour":1,"value":"-3","adjustment_key":"设备"},
            {"kind":"group_delta","hour":1,"value":"1","adjustment_key":"新增"},
        ]
        self.save(cid, 1, "adjust", adjust)
        recalc = [
            {"kind":"user_target","hour":0,"user_code":"甲","value":"7"},
            {"kind":"group_delta","hour":1,"value":"-2","adjustment_key":"设备"},
        ]
        updated = self.save(cid, 2, "revise", recalc)
        self.assertEqual([h["adopted_mwh"] for h in updated["hours"]], ["27","7"])
        self.assertEqual(updated["total_mwh"], "34")
        self.assertEqual(self.save(cid, 0, "fill", fill), filled)
        with self.assertRaises(decisions.Conflict):
            self.save(cid, 0, "fill", recalc)
        with self.assertRaisesRegex(decisions.Conflict, "修订 3"):
            self.save(cid, 1, "stale", adjust)
        first = self.adopt(cid,3)
        self.assertTrue(first["adoption_id"].startswith("AD_"))
        self.assertEqual(self.adopt(cid,3), first)
        self.save(cid,3,"again",[{"kind":"user_target","hour":0,"user_code":"甲","value":"9"}])
        second = self.adopt(cid,4,first["adoption_id"],"confirm-again")
        self.assertEqual(second["total_mwh"], "36")
        self.assertEqual(decisions.read_adoption(self.dsn,first["adoption_id"]), first)
        self.assertEqual([r["is_current"] for r in decisions.history(self.dsn,cid)], [True,False])

    def test_simultaneous_candidates_confirm_exactly_one_and_separate_trial(self):
        candidates = [self.candidate(), self.candidate()]
        barrier = Barrier(2)
        def confirm_once(cid):
            barrier.wait(timeout=5)
            try:
                return self.adopt(cid)
            except decisions.Conflict:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(confirm_once, candidates))
        self.assertEqual(sum(result is not None for result in results), 1)
        winner = next(result for result in results if result)
        self.assertEqual(decisions.history(self.dsn,candidates[0])[0]["adoption_id"], winner["adoption_id"])
        sample = self.candidate(adoptable=False)
        trial = self.adopt(sample)
        self.assertEqual(trial["mode"], "trial")
        self.assertTrue(trial["adoption_id"].startswith("TR_"))
        self.assertEqual(len(decisions.history(self.dsn,candidates[1])), 1)
        replay = self.candidate(scope="roster", adoptable=False)
        self.assertEqual(decisions.draft(self.dsn,replay)["mode"], "trial")
        day = datetime.now(LOCAL).date()
        retrospective = self.candidate(generated_at=datetime.combine(day, time.min, LOCAL), delivery=day)
        self.assertEqual(decisions.draft(self.dsn,retrospective)["mode"], "trial")

    def test_official_confirmation_closes_at_delivery_but_keeps_its_receipt(self):
        day = datetime.now(LOCAL).date() - timedelta(days=1)
        start = datetime.combine(day, time.min, LOCAL)
        cid = self.candidate(delivery=day)
        with patch.object(decisions, "_confirmation_time", return_value=start - timedelta(microseconds=1)):
            first = self.adopt(cid)
        self.save(cid, 0, "late-edit", [{"kind":"group_delta","hour":0,"value":"1"}])
        with patch.object(decisions, "_confirmation_time", return_value=start), self.assertRaisesRegex(ValueError, "已截止"):
            self.adopt(cid, 1, first["adoption_id"], "at-start")
        with self.assertRaisesRegex(ValueError, "已截止"):
            self.adopt(cid, 1, first["adoption_id"], "after-start")
        self.assertEqual(self.adopt(cid), first)
        self.assertEqual(decisions.current_adoption(self.dsn, "guangdong", self._testMethodName, day, "official"),
                         first["adoption_id"])

    def test_cli_trial_rechecks_time_after_lock_but_replays_an_existing_receipt(self):

        day = datetime.now(LOCAL).date() - timedelta(days=1)
        start = datetime.combine(day, time.min, LOCAL)
        cid = self.candidate(delivery=day, adoptable=False, market="hainan")
        original = dict(request_id="original", expected_revision=0, expected_current=None, actor="值班员")
        with patch.object(decisions, "_confirmation_time", return_value=start - timedelta(microseconds=1)) as clock:
            first = decisions.confirm(self.dsn, cid, require_before_delivery=True, **original)
            self.assertEqual(decisions.by_request(self.dsn, cid, "original"), first)
            self.assertIsNone(decisions.by_request(self.dsn, cid, "unknown"))
            next_request = dict(original, request_id="waiting", expected_current=first["adoption_id"])
            scope = decisions._scope(decisions.draft(self.dsn, cid))
            waiting = Event()
            lock = decisions.lock_scope

            def wait_for_scope(conn, key):
                self.assertEqual(key, scope)
                waiting.set()
                lock(conn, key)

            with ThreadPoolExecutor(max_workers=1) as pool:
                with psycopg.connect(self.dsn) as owner, patch.object(decisions, "lock_scope", wait_for_scope):
                    lock(owner, scope)
                    pending = pool.submit(decisions.confirm, self.dsn, cid, require_before_delivery=True, **next_request)
                    self.assertTrue(waiting.wait(timeout=5))
                    self.assertEqual(clock.call_count, 1)
                    clock.return_value = start
                with self.assertRaisesRegex(decisions.ConfirmationExpired, "已截止"):
                    pending.result(timeout=5)
            self.assertEqual(clock.call_count, 2)
        # The actual database clock is now past delivery. A repeat must recover, even after a client upgrade.
        self.assertEqual(decisions.confirm(self.dsn, cid, require_before_delivery=True, **original), first)
        with self.assertRaises(decisions.ConfirmationExpired):
            decisions.confirm(self.dsn, cid, require_before_delivery=True, **next_request)
        self.assertEqual([r["adoption_id"] for r in decisions.history(self.dsn, cid)], [first["adoption_id"]])
        historical = decisions.confirm(self.dsn, cid, **next_request)
        self.assertEqual(historical["mode"], "trial")
        self.assertNotEqual(historical["adoption_id"], first["adoption_id"])
        self.assertEqual(decisions.confirm(self.dsn, cid, require_before_delivery=True, **next_request), historical)

    def test_unaligned_meter_cannot_be_estimated(self):
        cid = self.candidate(gap=True,meter="meter:未映射")
        with self.assertRaisesRegex(ValueError, "计量归属"):
            self.save(cid,0,"fill",[{"kind":"estimate","hour":1,"user_code":"乙","value":"1"}])
        self.assertEqual(decisions.draft(self.dsn,cid)["revision"], 0)


if __name__ == "__main__":
    unittest.main()
