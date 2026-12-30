"""Verified same-account changes must not move samples, monthly proxies or zero evidence between users."""

from datetime import date, datetime, time
from decimal import Decimal
import json
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import psycopg

from src import daily_readiness
from src.forecast import candidates, evidence, periods, recent_load, reference_days
from src.markets import LOCAL
from src.markets.hainan import forecast_load, january, profile_roster, store
from src.migrations import migrate
from src.modeling import similar_base
from src.portfolio import hainan_contracts as hc, rosters
from src.versions import fingerprint
from tests import test_hainan_contracts as receipts, test_hainan_january as jan
from tests.db_fixture import temporary_database
from tests.hainan_models import hainan_run_hours as run_hours


START, DAY = jan.START, jan.DAY
SWITCH = START + 14 * DAY


def order(code, subject="A", **overrides):
    # Synthetic, full-length tokens only. Never use identifiers from business receipts.
    defaults = dict(credit_code="ABCD1234" * 2 + subject + "7", user_name="name-" + code)
    return receipts.contract(code, **(defaults | overrides))


def december(code, **changes):
    return order(code, start_date="2026-01-01", end_date="2026-12-31", **changes)


def build(roster, history, day, last, *, monthly=None, limit=7):
    cutoff = datetime.combine(day - DAY, time(9), LOCAL)
    source = dict(meter_scope=store.METER_SCOPE, available_at=cutoff.isoformat(),
                  revision=1, unit="MWh", snapshot_id="fixture")
    data = dict(version=january.RELEASE, source_sha256="a" * 64, known_at=jan.CUTOFF.isoformat(),
                source_cutoff=(jan.CUTOFF-DAY).isoformat(), users=monthly or {})
    fixture = SimpleNamespace(rows=roster, history=history, source=source)
    with patch.object(january, "load_frozen", return_value=data), patch.object(jan, "END", last):
        return jan.January.build(fixture, day, as_of=cutoff, last=last, limit=limit)


class IdentityReceipt(TestCase):
    def setUp(self):
        self.dsn = self.enterContext(temporary_database("hnidentity"))
        migrate(self.dsn)
        receipts.put(self.dsn, december("cross"), year=2026)
        self.peer = order("peer")

    def receive(self, *orders):
        receipts.put(self.dsn, *orders, self.peer)
        return hc.refresh(self.dsn)

    def roster(self, day=START, cutoff=None, *, persist=False):
        with psycopg.connect(self.dsn) as conn:
            stamp = cutoff or conn.execute("SELECT clock_timestamp()").fetchone()[0]
            result = rosters.resolve(conn, "hainan", hc.PORTFOLIO, day, stamp, persist=persist)
        self.assertIsNone(daily_readiness._roster_issue(result))
        return result

    def test_pinned_pair_skips_pending_and_unrelated_receipts_and_preserves_cutoff(self):
        receipts.manual(self.dsn)
        before = order("B", user_name="用户B")
        self.receive(before)
        frozen = self.roster(persist=True)
        self.assertIn("account_cities", profile_roster.active_profiles(frozen)["B"])
        after = order("B", "B", user_name="用户B")
        added = order("addition")
        self.assertEqual(self.receive({**after, "status": "待确认"}, added)["issues"], {"unconfirmed": 1})
        change = self.receive(after, added, order("cross", "B"))
        self.assertEqual((change["records"], change["issues"]), (2, {}))
        self.assertEqual(hc.refresh(self.dsn)["records"], 0)
        accepted = self.roster()
        self.assertEqual(accepted["members"], ["B", "addition", "cross", "peer"])
        self.assertEqual(profile_roster.history_limits(accepted), {"B": START, "cross": START})
        for key in ("industry", "account_cities", "city", "city_id"):
            self.assertNotIn(key, profile_roster.active_profiles(accepted)["B"])
        self.assertEqual(profile_roster.active_profiles(frozen)["peer"], profile_roster.active_profiles(accepted)["peer"])
        self.assertEqual(self.roster(cutoff=datetime.fromisoformat(frozen["cutoff"])), frozen)
        with psycopg.connect(self.dsn) as conn:
            self.assertEqual(rosters.read_version(conn, frozen["roster_version"]), frozen)
            docs = [r[0] for r in conn.execute("SELECT document FROM portfolio.roster_batches")]
        exported = json.dumps([change, accepted, docs])
        for item in (before, after):
            for secret in ("credit_code", "contract_no", "contract_energy", item["contract_no"],
                           item["credit_code"], fingerprint(item["credit_code"])):
                self.assertFalse(secret in exported, "身份或合同字段进入接收输出")
        for amended in ({**after, "contract_energy": 91}, {**after, "contract_no": "renewed"}):
            self.assertEqual(self.receive(amended, added, order("cross", "B"))["issues"], {})
            self.assertEqual(profile_roster.history_limits(self.roster()), {"B": START, "cross": START})

    def test_previous_owner_unverified_or_renamed_is_held_individually(self):
        first = order("normal")
        self.receive(first)
        before = profile_roster.active_profiles(self.roster())["normal"]
        for patch_fields in (dict(user_name="renamed"), dict(credit_code="***"), dict(credit_code=None),
                             dict(credit_code="X" * 18), dict(credit_code="short"), dict(credit_code="0" * 18)):
            with self.subTest(fields=tuple(patch_fields)):
                summary = self.receive(first | patch_fields, order("addition"))
                self.assertEqual(summary["issues"], {"identity_unverified": 1})
                self.assertIn("主体衔接待核", summary["warning"])
                self.assertEqual(profile_roster.active_profiles(self.roster())["normal"], before)
                self.assertIn("addition", self.roster()["members"])
                self.assertEqual(hc.refresh(self.dsn)["records"], 0)
        corrected = order("normal", "B", user_name="renamed")
        self.assertFalse(self.receive(corrected, order("addition"))["issues"])
        self.assertEqual(profile_roster.history_limits(self.roster()), {"normal": START})

    def test_unverifiable_original_does_not_replace_old_contract(self):
        first = receipts.put(self.dsn, order("normal"), self.peer)
        hc.refresh(self.dsn)
        before = profile_roster.active_profiles(self.roster())["normal"]
        receipts.put(self.dsn, order("normal", "B", contract_no="replacement"), order("new"), self.peer)
        with psycopg.connect(self.dsn) as conn:
            conn.execute("UPDATE upstream_data.sync_batches SET payload='[]' WHERE id=%s", (first,))
        result = hc.refresh(self.dsn)
        self.assertEqual((result["issues"], result["records"]), ({"identity_unverified": 1}, 1))
        self.assertEqual(profile_roster.active_profiles(self.roster())["normal"], before)
        self.assertIn("new", self.roster()["members"])

    def test_unverified_reassignment_does_not_move_the_previous_contract_to_another_account(self):
        self.receive(order("old"))
        unverified = order("old", user_name="renamed", contract_no="new-number")
        reassigned = order("other", contract_no="ref-old")
        receipt = self.receive(unverified, reassigned, order("addition"))
        self.assertEqual(receipt["issues"], {"identity_unverified": 1, "linked_change": 1})
        self.assertEqual(self.roster()["members"], ["addition", "old", "peer"])
        self.assertEqual(hc.refresh(self.dsn)["records"], 0)

    def test_a_pending_successor_cannot_cancel_a_confirmed_termination(self):
        self.receive(order("normal"))
        released = order("normal", release_status="已解约", release_date=str(SWITCH))
        pending = order("normal", contract_no="next", start_date=str(SWITCH), credit_code="***")
        summary = self.receive(released, pending)
        self.assertEqual(summary["issues"], {"identity_unverified": 1})
        self.assertFalse(profile_roster.history_limits(self.roster(SWITCH-DAY)))
        self.assertEqual(profile_roster.active_profiles(self.roster(SWITCH-DAY))["normal"]["valid_to"], str(SWITCH))
        self.assertEqual(profile_roster.history_limits(self.roster(SWITCH)), {"normal": None})
        self.assertEqual(hc.refresh(self.dsn)["records"], 0)

    def test_a_unique_earlier_december_end_is_not_evidence_of_continuity(self):
        old = december("normal") | {"end_date": "2026-12-25"}
        receipts.put(self.dsn, old, year=2026)
        self.assertFalse(self.receive(order("normal", "B"))["issues"])
        self.assertEqual(profile_roster.history_limits(self.roster()), {"normal": START})

    def test_first_january_addition_uses_the_prior_accepted_year_end_receipt(self):
        self.receive(order("other"))
        receipts.put(self.dsn, december("another"), year=2026)
        result = self.receive(order("other"), order("cross", "B"))
        self.assertFalse(result["issues"])
        self.assertEqual(profile_roster.history_limits(self.roster()), {"cross": START})

    def test_new_batch_can_split_one_old_term_and_carry_the_isolation_through_renewals(self):
        self.receive(order("normal"))
        rows = (order("normal", end_date=str(SWITCH-DAY)),
                order("normal", "B", start_date=str(SWITCH), end_date="2027-01-31", contract_no="second"),
                order("normal", "B", start_date="2027-02-01", end_date="2027-02-28", contract_no="third"),
                order("normal", "A", start_date="2027-03-01", contract_no="last"))
        self.assertFalse(self.receive(*rows)["issues"])
        for stamp, first in (("2027-01-14", None), ("2027-01-15", "2027-01-15"),
                             ("2027-02-02", "2027-01-15"), ("2027-03-03", "2027-03-01")):
            profile = profile_roster.active_profiles(self.roster(date.fromisoformat(stamp)))["normal"]
            self.assertEqual(profile.get("history_start"), first)
        self.assertEqual(hc.refresh(self.dsn)["records"], 0)

    def test_changed_preceding_owner_protects_an_unchanged_next_contract(self):
        first = order("normal", end_date=str(SWITCH-DAY))
        second = order("normal", start_date=str(SWITCH), contract_no="same-second")
        self.receive(first, second)
        self.assertFalse(profile_roster.history_limits(self.roster(SWITCH)))
        changed = order("normal", "B", end_date=str(SWITCH-DAY))
        self.assertFalse(self.receive(changed, second)["issues"])
        self.assertEqual(profile_roster.history_limits(self.roster()), {"normal": START})
        self.assertEqual(profile_roster.history_limits(self.roster(SWITCH)), {"normal": SWITCH})
        self.assertEqual(hc.refresh(self.dsn)["records"], 0)

    def test_identity_boundary_survives_date_correction_and_unrelated_new_user(self):
        self.receive(order("normal"))
        self.receive(order("normal", "B", start_date=str(SWITCH)))
        self.assertEqual(profile_roster.history_limits(self.roster(SWITCH)), {"normal": SWITCH})
        amended = order("normal", "B", start_date=str(SWITCH-DAY))
        self.receive(amended, order("addition"))
        limit = profile_roster.history_limits(self.roster(SWITCH))
        self.assertIn("normal", limit)
        self.assertGreaterEqual(limit["normal"], SWITCH-DAY)
        self.assertNotIn("addition", limit)

    def test_replacement_with_an_earlier_start_uses_only_a_unique_overlapping_original(self):
        self.receive(order("normal", start_date=str(SWITCH)))
        self.receive(order("normal", "B", contract_no="new", start_date=str(START)))
        self.assertEqual(profile_roster.history_limits(self.roster()), {"normal": START})

    def test_multiple_old_rows_and_masked_new_identifiers_stay_pending(self):
        receipts.put(self.dsn, december("cross"), december("cross", contract_no="other"), year=2026)
        change = self.receive(order("cross", "B"), order("other", credit_code="***"), order("addition"))
        self.assertEqual(change["issues"], {"identity_unverified": 2})
        roster = self.roster()
        self.assertEqual(roster["members"], ["addition", "cross", "other", "peer"])
        self.assertEqual(profile_roster.history_limits(roster), {"cross": None, "other": None})
        self.assertEqual(hc.refresh(self.dsn)["records"], 0)

    def test_month_absence_does_not_zero_a_changed_account_or_reuse_a_legacy_model(self):
        self.receive(order("normal"))
        self.receive(order("normal", "B"))
        day, last = date(2027, 2, 4), date(2027, 2, 2)
        history = {"peer": {last - i*DAY: jan.fact(2) for i in range(50)}, "normal": {SWITCH: jan.fact(3)}}
        users, _, pack, _ = build(self.roster(day), history, day, last)
        self.assertNotIn("normal", pack["month_absent"])
        self.assertFalse(users["normal"].get("zeroed"))
        batch = dict(version=run_hours.hainan_priority.VERSION, market="hainan", origin=pack["origin"],
                     load_through=str(last), curves={"workbench": {"normal": ["2"]*24}})
        with patch.object(run_hours, "SITE_G", "normal"), patch.object(run_hours, "settled_history") as read:
            result, reason = run_hours.site_g_candidate(None, batch, 1)
        self.assertIsNone(result)
        self.assertIn("主体", reason)
        read.assert_not_called()

    def test_identical_identity_terms_and_different_account_do_not_trigger_a_switch(self):
        self.receive(order("normal"))
        result = self.receive(order("normal", contract_no="renewal", contract_energy=34),
                              order("other", "B", contract_no="ref-normal", user_name="name-normal"))
        self.assertFalse(result["issues"])
        self.assertFalse(profile_roster.history_limits(self.roster()))
        self.assertEqual(self.roster()["members"], ["normal", "other", "peer"])

    def test_real_projection_to_holiday_proxy_ledger_and_ordinary_selection(self):
        targets = ("ordinary", "holiday", "separate", "monthly", "zero")
        self.receive(*(order(u) for u in targets))
        before = self.roster()
        self.receive(*(order(u, "B") for u in targets), order("new"))
        after = self.roster()
        self.assertEqual(profile_roster.history_limits(after), dict.fromkeys(targets, START))
        history = {u: {jan.END - i * DAY: jan.fact(2) for i in range(48)}
                   for u in ("ordinary", "holiday", "separate", "peer", "new")}
        ledger = {jan.END - i * DAY: {**{u: jan.fact(2) for u in history}, "zero": jan.fact(0)} for i in range(3)}
        forecast_load.apply(history, ledger)
        refs = {m: jan.entry(m, m) for m in ("holiday", "separate", "monthly")}
        baseline, _, _, _ = build(before, history, START, jan.END, monthly=refs)
        self.assertEqual({u for u, row in baseline.items() if row.get("january_reference")}, refs.keys())
        self.assertTrue(baseline["zero"]["zeroed"])
        for day, limit in ((START, 7), (START+3*DAY, 14)):
            comparison, _, _, _ = build(before, history, day, jan.END, monthly=refs, limit=limit)
            users, meta, _, window = build(after, history, day, jan.END, monthly=refs, limit=limit)
            self.assertEqual(users.keys(), set(after["members"]))
            self.assertFalse(meta["similar_days"]["january_reference"]["counts"])
            for code in targets:
                row = users[code]
                self.assertTrue(row["gap"])
                self.assertFalse(row["reference_dates"] or row.get("zeroed") or row.get("january_reference"))
                self.assertEqual(row["values"], [None] * 24)
                self.assertFalse(window.valid[code] or window.history.get(code))
                self.assertIn(code, window.origin["ranking_excluded"])
            self.assertEqual(users["peer"], comparison["peer"])
            self.assertTrue(users["new"]["reference_dates"])
        self.assertEqual(len(history["zero"]), 3)

    def test_ledger_overlay_cannot_put_a_prior_owner_back_in_the_sampling_window(self):
        self.receive(order("normal"))
        self.receive(order("normal", "B"))
        roster = self.roster()
        source = dict(meter_scope=store.METER_SCOPE, revision=1, snapshot_id="fixture", unit="MWh")
        ledger = {jan.END-i*DAY: {"normal": jan.fact(0), "peer": jan.fact(1)} for i in range(3)}
        pins = {str(d): i for i, d in enumerate(ledger, 1)}

        class Clock(datetime):
            @classmethod
            def now(cls, tz):
                return jan.CUTOFF.astimezone(tz)

        with (
            patch.object(similar_base, "datetime", Clock),
            patch.object(similar_base.pattern_inputs, "_inputs", return_value=(source, roster)),
            patch.object(profile_roster.store, "_names", return_value={"normal": "prior name"}),
            patch.object(similar_base, "observed_bounds", return_value={"last": jan.END-3*DAY}),
            patch.object(similar_base, "window_history", return_value={}),
            patch.object(forecast_load, "batches", return_value=pins),
            patch.object(forecast_load, "readings", return_value=ledger),
            patch.object(similar_base, "_weather", return_value=({}, {})),
        ):
            _, directory = profile_roster.model_directory(None, source, jan.CUTOFF, roster)
            self.assertEqual(directory["normal"], ("name-normal", None, None))
            win = similar_base.prepare(None, "hainan", hc.PORTFOLIO, START, jan.CUTOFF,
                                      operational=True, version=similar_base.VERSION)
        self.assertEqual(win.origin["user_hourly_batches"], pins)
        self.assertEqual(win.valid, {"normal": set(), "peer": set(ledger)})
        self.assertEqual(win.masses, {"normal": 0, "peer": 24})
        self.assertFalse(win.history.get("normal"))
        self.assertEqual(len(ledger), 3)

    def test_effective_day_resets_zero_run_and_uses_only_new_samples(self):
        first, next_order = order("normal", end_date=str(SWITCH-DAY)), order(
            "normal", "B", contract_no="renewal", start_date=str(SWITCH))
        self.receive(first, next_order)
        self.assertEqual(profile_roster.history_limits(self.roster(SWITCH-DAY)), {})
        self.assertEqual(profile_roster.history_limits(self.roster(SWITCH)), {"normal": SWITCH})
        history = {"peer": {SWITCH+10*DAY-i*DAY: jan.fact(1) for i in range(56)},
                   "normal": {SWITCH+i*DAY: jan.fact(0) for i in range(-2, 3)}}
        for i, expected in ((1, False), (2, True)):
            last = SWITCH + i*DAY
            day = last + 2*DAY
            users, _, _, win = build(self.roster(day), history, day, last, monthly={"normal": jan.entry("normal", "monthly")})
            row = users["normal"]
            self.assertEqual(bool(row.get("zeroed")), expected)
            self.assertNotIn("january_reference", row)
            self.assertEqual(win.valid["normal"], {SWITCH + d*DAY for d in range(i+1)})
            if expected:
                self.assertEqual(row["zero_dates"], list(map(str, sorted(win.valid["normal"]))))
            else:
                self.assertTrue(row["gap"])
        for i in range(10):
            history["normal"][SWITCH+i*DAY] = jan.fact(3)
        day, last = SWITCH+11*DAY, SWITCH+9*DAY
        users, _, _, _ = build(self.roster(day), history, day, last)
        self.assertEqual(list(map(Decimal, users["normal"]["values"])), [3]*24)
        self.assertTrue(all(d >= str(SWITCH) for d in users["normal"]["reference_dates"]))

    def test_weekday_template_cannot_bridge_a_change_within_a_month(self):
        self.receive(order("normal", end_date=str(SWITCH-DAY)),
                     order("normal", "B", contract_no="next", start_date=str(SWITCH)))
        days = [jan.END-i*DAY for i in range(28)]
        history = {u: {day: jan.fact(3) for day in days} for u in ("peer", "normal")}
        source = dict(revision=1, unit="MWh", meter_scope=store.METER_SCOPE)
        with psycopg.connect(self.dsn) as conn, patch.object(periods, "sample_history",
                return_value=(source, days[-1], days[0], days, history)):
            cutoff = conn.execute("SELECT clock_timestamp()").fetchone()[0]
            header, calendar, data = periods._build(conn, "monthly", START, START+30*DAY, "hainan",
                hc.PORTFOLIO, "roster", cutoff, dict(lookback_days=28, min_days=1, max_days=4))
        self.assertEqual([d["covered"] for d in calendar["days"]], [2]*14+[1]*17)
        for day in (START, SWITCH):
            users = {r["user_code"]: r for r in periods._day_model(header, data, str(day), day.weekday())}
            self.assertTrue(users["peer"]["reference_dates"])
            self.assertEqual(bool(users["normal"]["reference_dates"]), day < SWITCH)
            self.assertEqual(bool(users["normal"]["gap"]), day >= SWITCH)

    def test_hand_selection_fallbacks_recent_zero_and_evidence_respect_the_same_day(self):
        self.receive(order("normal", end_date=str(SWITCH-DAY)),
                     order("normal", "B", contract_no="next", start_date=str(SWITCH)))
        day = SWITCH+4*DAY
        roster = self.roster(day)
        dates = [SWITCH-DAY, SWITCH-2*DAY]
        cutoff = datetime.combine(day-DAY, time(9), LOCAL)
        history = {u: {d: jan.fact(0) for d in dates+[SWITCH, SWITCH+DAY]} for u in roster["members"]}
        source = dict(meter_scope=store.METER_SCOPE, revision=1, unit="MWh",
                      date_from=str(dates[-1]), date_to=str(SWITCH+DAY))
        with (patch.object(candidates, "delivery_roster", return_value=roster),
              patch.object(candidates, "forecast_history", return_value=(source, [{}]*24, dates, history)),
              patch.object(candidates, "window_history", return_value=history),
              patch.object(candidates, "official_semantics", return_value=True),
              patch.object(candidates, "reference_weights", return_value={})):
            params = dict(reference_basis="手选", reference_dates=list(map(str, dates)), min_days=2, max_days=2,
                          weight_basis="portfolio_actuals", fill_missing_samples=True)
            data, _ = candidates._candidate_and_history(None, "hainan", hc.PORTFOLIO, day, cutoff, "roster",
                params, dates, candidates.MANUAL_REFERENCE_METHOD, persist=False)
            record = {u["user_code"]: u for u in data["users"]}
            row = record["normal"]
            self.assertEqual(row["reference_dates"], [str(SWITCH+DAY), str(SWITCH)])
            self.assertEqual(record["peer"]["reference_dates"], list(map(str, dates)))
            self.assertEqual(row["history_start"], str(SWITCH))
            self.assertNotIn("history_start", record["peer"])
            self.assertEqual(data["roster_reconciliation"]["days"][0]["covered"], 1)
            with self.assertRaisesRegex(ValueError, "不在可补范围"):
                candidates._fill_sample_dates(None, "hainan", cutoff, day,
                    {"sample_fallbacks": {"normal": [str(SWITCH-2*DAY)]}}, roster, source,
                    dates[:1], history, 24)
        samples = [(d, fact["amounts"]) for d, fact in history["normal"].items() if d >= SWITCH-DAY]
        self.assertEqual(recent_load._assess(row, samples, SWITCH+DAY), ("insufficient_days", None))
        self.assertEqual(recent_load._assess(record["peer"], samples, SWITCH+DAY)[0], "recent_zero")
        with patch.object(evidence, "_frozen_facts", return_value={str(d): jan.fact(0) for d in (SWITCH, SWITCH+DAY)}) as read:
            frozen = evidence._source_samples(None, data, row)
        self.assertEqual(set(read.call_args.args[-1]), {str(SWITCH), str(SWITCH+DAY)})
        self.assertTrue(all(s["values"] == [None]*24 for s in frozen if s["date"] < str(SWITCH)))
        with (patch.object(reference_days, "cutoff_source", return_value=source),
              patch.object(reference_days, "delivery_roster", return_value=roster),
              patch.object(reference_days, "changes", return_value=[]),
              patch.object(reference_days, "coverage_by_day", return_value={}) as count):
            reference_days._calendar(None, None, "hainan", hc.PORTFOLIO, day, cutoff, None)
        self.assertEqual([c.args[3:6] for c in count.call_args_list],
                         [(dates[-1], SWITCH-DAY, ["peer"]), (SWITCH, SWITCH+DAY, ["normal", "peer"])])
