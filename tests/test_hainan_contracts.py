"""Exercise the collector → local receipt → as-of forecast roster boundary."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from datetime import date, datetime
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import psycopg

from src import cloud_sync, primary
from src.markets import LOCAL
from src.markets.hainan import profile_roster, store
from src.migrations import migrate
from src.portfolio import hainan_contracts as contracts, rosters
from src.upstream import __main__ as cli, datasets, store as upstream
from tests.db_fixture import temporary_database


def contract(code, **extras):
    return {**dict(contract_no="ref-" + code, user_code=code, user_name="用户" + code, seller="同一售电主体",
                   status="已确认", start_date="2027-01-01", end_date="2027-12-31", change_count=1,
                   release_status=None, release_date=None, credit_code="sensitive", contract_energy=12345), **extras}


def put(dsn, *records, year=2027):
    spec = datasets.SPEC_BY_KEY[f"retail_contracts_{year}"]
    batch = datasets._batch(spec, b"fixture", "test.xlsx", sorted(records, key=lambda r: r["contract_no"]), {})
    return upstream.commit_batch(dsn, batch)["batch_id"]


def manual(dsn, day="2026-12-01"):
    doc = dict(market="hainan", portfolio=contracts.PORTFOLIO, batch_id="manual", kind="baseline",
               baseline_date=day, evidence="confirmed", known_at_evidence="received",
               known_at="2026-12-01T09:00:00+08:00", records=[
                   dict(relation_id="manual-" + u, user_code=u, scope=store.METER_SCOPE,
                        source_row="manual", version=1, valid_from=day, valid_to="2027-02-01",
                        profile=dict(source_names=["用户" + u], city_id="HN_460100", city="海口", industry="卫生",
                                     account_cities={"acct": "HN_460100"}))
                   for u in ("B", "C", "old")])
    raw = json.dumps(doc).encode()
    with psycopg.connect(dsn) as conn:
        rosters.save_batch(conn, rosters._document(raw), raw)


class ContractRoster(TestCase):
    def setUp(self):
        self.dsn = self.enterContext(temporary_database("retail"))
        migrate(self.dsn)
        self.cross = contract("A", start_date="2026-01-01", end_date="2027-01-31")
        put(self.dsn, self.cross, contract("dec", start_date="2026-01-01", end_date="2026-12-31"), year=2026)

    def roster(self, day="2027-01-01", cutoff=None, *, persist=False):
        with psycopg.connect(self.dsn) as conn:
            return rosters.resolve(conn, "hainan", contracts.PORTFOLIO, date.fromisoformat(day),
                                   cutoff or datetime.now(LOCAL), persist=persist)

    def test_cross_year_profiles_and_non_disclosure(self):
        manual(self.dsn)
        dec = self.roster("2026-12-31")
        self.assertEqual(contracts.refresh(self.dsn)["status"], "held")
        put(self.dsn, contract("B"), contract("C", user_name="同编码待核名称"),
            contract("D", status="待确认"), contract("E", start_date="2027-03-01"))
        result = contracts.refresh(self.dsn)
        self.assertEqual((result["records"], result["issues"]), (4, {"unconfirmed": 1}))
        self.assertEqual(self.roster("2026-12-31", datetime.fromisoformat(dec["cutoff"])), dec)
        self.assertEqual(self.roster("2026-12-31")["members"], ["B", "C", "old"])
        jan = self.roster("2027-01-31")
        self.assertEqual(jan["members"], ["A", "B", "C"])
        self.assertEqual(jan["conflicts"], {})
        profiles = profile_roster.active_profiles(jan)
        self.assertEqual(profiles["B"]["account_cities"], {"acct": "HN_460100"})
        self.assertEqual(profiles["B"]["industry"], "卫生")
        self.assertNotIn("city_id", profiles["C"])
        self.assertEqual(self.roster("2027-02-01")["members"], ["B", "C"])
        self.assertEqual(self.roster("2027-03-01")["members"], ["B", "C", "E"])
        with psycopg.connect(self.dsn) as conn:
            doc, = conn.execute("SELECT document FROM portfolio.roster_batches WHERE batch_id=%s",
                                (contracts.BASE,)).fetchone()
        for private in ("ref-B", "sensitive", "credit_code", "contract_energy"):
            self.assertNotIn(private, json.dumps(doc))

    def test_effective_release_renewal_and_as_of_replay(self):
        first = put(self.dsn, contract("B"), contract("C"))
        self.assertEqual(contracts.refresh(self.dsn)["kind"], "baseline")
        before = self.roster("2027-02-01", persist=True)
        released = contract("B", status="已解除", release_date="2027-02-01")
        changed = contract("C", status="已变更", end_date="2027-04-30", change_count=2)
        pending = contract("D", release_status="待确认", release_date="2027-01-15", end_date="2027-01-31")
        put(self.dsn, released, changed, pending,
            contract("E", release_status="已解除", release_date="2027-01-01"))
        result = contracts.refresh(self.dsn)
        self.assertEqual((result["kind"], result["records"]), ("change", 3))
        self.assertEqual(result["issues"], {"release_pending": 1})
        self.assertEqual(self.roster("2027-01-31")["members"], ["A", "B", "C", "D"])
        self.assertEqual(self.roster("2027-02-01")["members"], ["C"])
        self.assertEqual(self.roster("2027-05-01")["members"], [])
        self.assertEqual(contracts.refresh(self.dsn)["status"], "unchanged")
        self.assertEqual(self.roster("2027-02-01", datetime.fromisoformat(before["cutoff"])), before)
        with psycopg.connect(self.dsn) as conn:
            self.assertEqual(rosters.read_version(conn, before["roster_version"]), before)
        upstream.restore_batch(self.dsn, "retail_contracts_2027", first)
        self.assertEqual(contracts.refresh(self.dsn)["kind"], "change")
        self.assertEqual(self.roster("2027-02-01")["members"], ["B", "C"])

    def test_reassigned_number_with_unclear_owner_holds_both_sides_only(self):
        put(self.dsn, contract("B"))
        contracts.refresh(self.dsn)
        changed = contract("C", contract_no="ref-B", status="已变更")
        put(self.dsn, {**changed, "status": "待确认"}, contract("D"))
        result = contracts.refresh(self.dsn)
        self.assertEqual(result["issues"], {"unconfirmed": 1, "linked_change": 1})
        self.assertEqual(self.roster()["members"], ["A", "B", "D"])
        renewed = contract("B", contract_no="other", start_date="2027-03-01")
        put(self.dsn, changed, contract("C"), renewed, contract("D"), contract("E"))
        result = contracts.refresh(self.dsn)
        self.assertEqual(result["issues"], {"overlap": 1, "linked_change": 1})
        self.assertEqual(result["records"], 1)
        self.assertEqual(self.roster("2027-03-01")["members"], ["B", "D", "E"])
        put(self.dsn, changed, renewed, contract("D"), contract("E"))
        self.assertFalse(contracts.refresh(self.dsn)["issues"])
        self.assertEqual(self.roster()["members"], ["A", "C", "D", "E"])
        self.assertEqual(self.roster("2027-03-01")["members"], ["B", "C", "D", "E"])
        self.assertEqual(contracts.refresh(self.dsn)["status"], "unchanged")

    def test_pending_renewal_does_not_suppress_a_confirmed_termination(self):
        put(self.dsn, contract("B"), contract("C"))
        contracts.refresh(self.dsn)
        put(self.dsn, contract("B", release_status="已解约", release_date="2027-01-15"),
            contract("B", contract_no="renew", status="待确认", start_date="2027-01-15"),
            contract("C", status="已变更", end_date="2027-03-31"), contract("D", status="待确认"))
        result = contracts.refresh(self.dsn)
        self.assertEqual(result["issues"], {"unconfirmed": 2})
        self.assertEqual(self.roster("2027-01-14")["members"], ["A", "B", "C"])
        self.assertEqual(self.roster("2027-01-15")["members"], ["A", "C"])
        self.assertEqual(self.roster("2027-04-01")["members"], [])

    def test_cli_rechecks_existing_receipts_and_direct_download(self):
        put(self.dsn, contract("B"))
        with (patch.object(cli, "local_connection", return_value=self.dsn),
              patch.object(cli.primary, "CONFIG", None), patch.object(cli, "check_write_paths"),
              patch.object(cli, "sync_all") as network, redirect_stdout(StringIO()) as out):
            cli.main(["roster"])
            network.assert_not_called()
        self.assertEqual(json.loads(out.getvalue())["kind"], "baseline")
        put(self.dsn, contract("B"), contract("C"))
        self.assertIsNone(contracts.after_download(self.dsn, [dict(dataset="user_hourly", status="updated")]))
        result = contracts.after_download(self.dsn, [dict(dataset="retail_contracts_2027", status="updated")])
        self.assertEqual(result["records"], 1)
        self.assertEqual(self.roster()["members"], ["A", "B", "C"])

    def test_isolate_overlaps_bad_terminations_and_missing_projections(self):
        put(self.dsn, contract("B"), contract("C"))
        contracts.refresh(self.dsn)
        put(self.dsn, contract("B"), contract("B", contract_no="another", start_date="2027-04-01"),
            contract("C", release_status="已解除"), contract("D"))
        result = contracts.refresh(self.dsn)
        self.assertEqual(result["issues"], {"overlap": 1, "release_date_missing": 1})
        self.assertEqual(result["records"], 1)
        self.assertEqual(self.roster("2027-04-05")["members"], ["B", "C", "D"])
        self.assertFalse(self.roster("2027-04-05")["conflicts"])
        with psycopg.connect(self.dsn) as conn:
            conn.execute("UPDATE upstream_data.retail_contracts SET status='已解除' WHERE user_code='D'")
        self.assertEqual(contracts.refresh(self.dsn)["reason"], "contract_receipts_unverified")
        with psycopg.connect(self.dsn) as conn:
            conn.execute("DELETE FROM upstream_data.retail_contracts WHERE user_code='D'")
        self.assertEqual(contracts.refresh(self.dsn)["status"], "held")
        self.assertIn("D", self.roster()["members"])

    def test_verified_carryover_counts_one_load_without_replacing_either_contract(self):
        credit = "TESTCREDIT00000001"
        carry = dict(self.cross, credit_code=credit, end_date="2027-12-31")
        renewal = contract("A", credit_code=credit, contract_no="renewal", contract_energy=500)
        put(self.dsn, carry, year=2026)
        put(self.dsn, contract("B"))
        contracts.refresh(self.dsn)
        original = self.roster()
        put(self.dsn, contract("B"), renewal)
        for _ in range(2):
            result = contracts.refresh(self.dsn)
            self.assertEqual((result["status"], result["records"], result["issues"]), ("unchanged", 0, {}))
            self.assertEqual(result["overlap_counted_once"], 1)
            self.assertIn("合同重叠", result["warning"])
            self.assertNotIn(credit, str(result))
        self.assertEqual(self.roster()["sources"], original["sources"])
        for day in ("2027-01-01", "2027-01-05", "2027-12-31"):
            self.assertEqual(self.roster(day)["members"], ["A", "B"])
        with psycopg.connect(self.dsn) as conn:
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM upstream_data.retail_contracts WHERE user_code='A'").fetchone()[0], 2)
        for change in (dict(credit_code=None), dict(credit_code="TESTCREDIT00000002"), dict(user_name="另一主体"),
                       dict(release_status="待确认"), dict(end_date="2028-01-02")):
            with self.subTest(change=tuple(change)):
                put(self.dsn, contract("B"), {**renewal, **change})
                blocked = contracts.refresh(self.dsn)
                self.assertEqual(blocked["issues"], {"overlap": 1})
                self.assertNotIn("overlap_counted_once", blocked)
        put(self.dsn, contract("B"), renewal, contract("C", status="待确认"))
        mixed = contracts.refresh(self.dsn)
        self.assertEqual(mixed["issues"], {"unconfirmed": 1})
        self.assertEqual(mixed["overlap_counted_once"], 1)
        self.assertIn("合同未确认", mixed["warning"])

    def test_month_members_limit_only_current_forecasts_across_receipts(self):
        from src.portfolio.management import import_packet

        put(self.dsn, contract("A", start_date="2026-01-01"), year=2026)
        put(self.dsn, contract("B"), contract("C"))
        contracts.refresh(self.dsn)
        before = self.roster(persist=True)
        packet = json.dumps(dict(market="hainan", portfolio=contracts.PORTFOLIO, batch_id="jan",
                                 baseline_id=contracts.BASE, kind="change", source="hainan_month_members",
                                 known_at=datetime.now(LOCAL).isoformat(), known_at_evidence="confirmed",
                                 evidence="January export", month="2027-01", members=["B", "C"], records=[]))
        args = self.dsn, "hainan", contracts.PORTFOLIO, contracts.START, packet
        preview = import_packet(*args)
        self.assertEqual((preview["before"], preview["after"]), (3, 2))
        import_packet(*args, expected=preview["token"])
        self.assertEqual(contracts.refresh(self.dsn)["status"], "unchanged")
        put(self.dsn, contract("B"), contract("C", end_date="2027-01-15"), contract("D"))
        self.assertEqual(contracts.refresh(self.dsn)["status"], "imported")
        self.assertEqual(self.roster(cutoff=datetime.fromisoformat(before["cutoff"])), before)
        self.assertEqual(self.roster()["members"], ["B", "C"])
        with psycopg.connect(self.dsn) as conn:
            span = rosters.resolve_span(conn, "hainan", contracts.PORTFOLIO, contracts.START,
                                        date(2027, 2, 1), datetime.now(LOCAL), persist=False)
            self.assertEqual(span[date(2027, 1, 16)]["members"], ["B"])
            self.assertEqual(span[date(2027, 2, 1)]["members"], ["A", "B", "D"])
            self.assertEqual(rosters.read_version(conn, before["roster_version"]), before)

    def test_manual_baseline_is_not_overwritten(self):
        manual(self.dsn, "2027-01-01")
        put(self.dsn, contract("B"))
        self.assertEqual(contracts.refresh(self.dsn)["reason"], "manual_baseline")
        self.assertEqual(self.roster()["baseline_id"], "manual")

    def test_concurrent_local_reception_has_one_writer(self):
        put(self.dsn, contract("B"))
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(contracts.refresh, [self.dsn, self.dsn]))
        self.assertCountEqual([r["status"] for r in results], ["imported", "unchanged"])
        self.assertEqual(len(self.roster()["sources"]), 1)

    def test_future_withdrawal_and_active_disappearance_are_distinct(self):
        item = contract("B")
        desired, _ = contracts._records([dict(dataset="retail_contracts_2027", records=[item])],
                                        {}, {}, "2026-12-20")
        previous = {row["relation_id"]: row for row in desired}
        withdrawn, issues = contracts._records([], previous, {}, "2026-12-31")
        self.assertTrue(withdrawn[0]["cancelled"])
        self.assertFalse(issues)
        self.assertEqual(contracts._records([], previous, {}, "2027-01-03"),
                         ([], {"B": "active_contract_missing"}))

    def test_replacement_uses_only_overlapping_terms_and_replays_after_expiry(self):
        previous = {}

        def receive(today, *items):
            snapshots = [dict(dataset="retail_contracts_2027", records=items)]
            changes, issues = contracts._records(snapshots, previous, {}, today)
            previous.update({r["relation_id"]: r for r in changes})
            self.assertEqual(contracts._records(snapshots, previous, {}, today), ([], issues))
            return issues

        jan = contract("B", contract_no="jan", end_date="2027-01-31")
        feb = contract("B", contract_no="feb", start_date="2027-02-01")
        mar = contract("B", contract_no="mar", start_date="2027-03-01")
        self.assertFalse(receive("2026-12-24", jan, feb))
        self.assertEqual(receive("2027-02-05", jan), {"B": "active_contract_missing"})
        self.assertFalse(receive("2027-02-05", jan, mar))
        self.assertEqual(sorted((r["valid_from"], r["valid_to"]) for r in previous.values() if not r["cancelled"]),
                         [("2027-01-01", "2027-02-01"), ("2027-02-01", "2027-03-01"), ("2027-03-01", "2028-01-01")])
        self.assertFalse(receive("2028-01-15", jan, feb))
        self.assertEqual(sum(not r["cancelled"] for r in previous.values()), 2)

    def test_missing_running_contract_keeps_future_term_and_rejects_expired_substitute(self):
        def snapshot(*records):
            return [dict(dataset="retail_contracts_2027", records=records)]

        jan = contract("B", end_date="2027-01-31")
        expired = contract("B", contract_no="short", end_date="2027-01-02")
        future = contract("B", contract_no="next", start_date="2027-03-01")
        today = "2027-01-16"
        initial, _ = contracts._records(snapshot(jan), {}, {}, today)
        for incoming, added in (([future], 1), ([expired], 0), ([expired, future], 1)):
            with self.subTest(rows=[r["contract_no"] for r in incoming]):
                previous = {row["relation_id"]: row for row in initial}
                changes, issues = contracts._records(snapshot(*incoming), previous, {}, today)
                self.assertEqual(issues, {"B": "active_contract_missing"})
                self.assertEqual(len(changes), added)
                previous.update({r["relation_id"]: r for r in changes})
                self.assertEqual(contracts._records(snapshot(*incoming), previous, {}, today), ([], issues))
                for d, n in (("2027-01-16", 1), ("2027-01-31", 1), ("2027-02-01", 0), ("2027-03-01", added)):
                    self.assertEqual(sum(rosters.relation_active(r, d) for r in previous.values()), n)

    def test_invalid_end_date_is_local_to_one_customer(self):
        put(self.dsn, contract("B", end_date="9999-12-31"), contract("C"))
        result = contracts.refresh(self.dsn)
        self.assertEqual(result["issues"], {"invalid_term": 1})
        self.assertEqual(self.roster()["members"], ["A", "C"])

    def test_warning_only_poll_is_visible_in_sync_and_status_without_journal_churn(self):
        mac = self.enterContext(temporary_database("retailmac"))
        migrate(mac)
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(primary, "CONFIG", {"business_database": "gridline_business"}))
        self.enterContext(patch.object(primary, "DIRECTORY", root))
        self.enterContext(patch.object(primary, "connection", return_value=self.dsn))
        self.enterContext(patch.object(primary, "local_business", return_value=True))
        self.enterContext(patch.object(cloud_sync, "STATUS", root / "replication.json"))
        self.enterContext(patch.object(cloud_sync, "local_connection", return_value=mac))
        self.enterContext(patch.object(cli, "local_connection", return_value=mac))
        self.enterContext(patch.object(cli, "check_write_paths"))
        self.enterContext(patch.object(primary, "run"))
        put(self.dsn, contract("B"))
        cloud_sync.pull()
        put(self.dsn, contract("B"), contract("C", status="待确认"))
        with self.assertLogs("src.cloud_sync", "WARNING") as logs, redirect_stdout(StringIO()) as out:
            cli.main(["sync"])
        warning = "海南预测名单有 1 户待核（合同未确认 1 户）。"
        self.assertIn(warning, logs.output[0])
        self.assertIn(warning, out.getvalue())
        with self.assertNoLogs("src.cloud_sync", "WARNING"):
            self.assertFalse(any(cloud_sync.pull().values()))
        with redirect_stdout(StringIO()) as out:
            cli.main(["status"])
        relay = json.loads(out.getvalue())["replication"]
        self.assertFalse(relay["failed"])
        receipt = relay["hainan_roster"]
        self.assertEqual((receipt["status"], receipt["records"], receipt["warning"]), ("unchanged", 0, warning))
        self.assertNotIn("用户C", json.dumps(receipt, ensure_ascii=False))
        with psycopg.connect(mac) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM portfolio.roster_batches").fetchone()[0], 1)
        put(self.dsn, contract("B"), contract("C"))
        cloud_sync.pull()
        self.assertNotIn("warning", cloud_sync.status()["hainan_roster"])
        with psycopg.connect(mac) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM portfolio.roster_batches").fetchone()[0], 2)

    def test_cloud_rollover_activates_only_mac_roster_and_retries(self):
        cloud = self.enterContext(temporary_database("retailcloud"))
        migrate(cloud)
        # Independent source and target sequences must start with the same receipts.
        with psycopg.connect(self.dsn) as conn:
            conn.execute("TRUNCATE upstream_data.sync_batches RESTART IDENTITY CASCADE")
        put(cloud, self.cross, year=2026)
        first = put(cloud, contract("B"))
        receipt = {}
        cloud_sync.replicate(cloud, self.dsn, receipt=receipt)
        self.assertEqual(receipt["hainan_roster"]["status"], "imported")
        self.assertEqual(self.roster()["members"], ["A", "B"])
        with psycopg.connect(cloud) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM portfolio.roster_batches").fetchone()[0], 0)
        put(cloud, contract("B", contract_no="renewed"), contract("Z", start_date="2098-01-04", end_date="2098-12-31"))
        cloud_sync.replicate(cloud, self.dsn, receipt=receipt)
        self.assertFalse(self.roster()["conflicts"])
        self.assertEqual(self.roster("2027-01-04")["members"], ["A", "B"])
        self.assertEqual(self.roster("2098-01-04")["members"], ["Z"])
        self.assertFalse(any(cloud_sync.replicate(cloud, self.dsn, receipt=receipt).values()))
        self.assertEqual(receipt["hainan_roster"]["status"], "unchanged")
        upstream.restore_batch(cloud, "retail_contracts_2027", first)
        cloud_sync.replicate(cloud, self.dsn, receipt=receipt)
        self.assertEqual(self.roster("2027-01-04")["members"], ["A", "B"])
        self.assertEqual(self.roster("2098-01-04")["members"], [])
        self.assertEqual(len(self.roster()["sources"]), 3)
