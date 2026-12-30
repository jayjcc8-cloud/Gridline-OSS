"""Cross-domain invariants, using isolated PostgreSQL storage and the business modules."""

import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from io import StringIO
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

import psycopg
from psycopg.types.json import Jsonb

from src import operations
from src.forecast import algorithm_reports, candidates, decisions, metrics, periods, report_notes, review
from src.markets import LOCAL, interval_bounds, quality, read_snapshot
from src.modeling import benchmarks, forward_reports
from src.modeling.forward_archive import Scope
from src.portfolio import management
from src.portfolio.rosters import known_portfolios
from src.trading import positions
from tests.db_fixture import temporary_database
from tests.test_rosters import relation


class Operations(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn = cls.enterClassContext(temporary_database("operations"))
        with psycopg.connect(cls.dsn) as conn:
            conn.execute(Path("src/forecast/candidates.sql").read_text())
        cls.enterClassContext(patch("src.local_db.local_connection", return_value=cls.dsn))

    def setUp(self):
        self.market = "guangdong"
        self.portfolio = self._testMethodName
        self.day = datetime.now(LOCAL).date() + timedelta(days=2)
        self.key = self.market, self.portfolio, self.day

    def test_context_reuses_the_market_snapshot_and_limits_the_revision_list(self):
        from src import cli

        catalog = [
            {"revision": 2, "date_to": "2026-12-09", "snapshot_date_to": "2026-12-12",
             "available_for_monitor": True, "available_for_reports": False},
            {"revision": 1, "date_to": "2026-12-11", "available_for_monitor": False, "available_for_reports": True},
        ]
        with patch("src.operations.cutoff_source") as source, patch("src.operations.market_store") as store:
            source.return_value = {"revision": 2}
            read = store.return_value.catalog_in_snapshot
            read.return_value = {"revisions": catalog}
            self.assertNotIn("revisions", operations.context("guangdong"))
            read.assert_not_called()
            for scope, revision, end in (("monitor", 2, "2026-12-12"), ("reports", 1, "2026-12-11")):
                result = operations.context("guangdong", scope)
                self.assertEqual(result["revisions"], [{"revision": revision, "date_to": end}])
                self.assertIs(read.call_args.args[0], source.call_args.args[1])
                with redirect_stdout(StringIO()) as out:
                    self.assertEqual(cli.main(["context", "--market", "guangdong", "--revisions", scope]), 0)
                self.assertEqual(json.loads(out.getvalue()), result)
            source.side_effect = ValueError("无可用修订")
            missing = operations.context("hainan", "monitor")
            self.assertEqual(missing["revisions"], [])
            self.assertIsNone(missing["source"])
            self.assertEqual(read.call_count, 4)

    def packet(self, rows, batch="base", **extra):
        doc = {
            "market": self.market,
            "portfolio": self.portfolio,
            "batch_id": batch,
            "known_at": "2020-01-01T08:00:00+08:00",
            "known_at_evidence": "回执",
            "evidence": "附件",
            "records": rows,
            **extra,
        }
        if batch == "base":
            doc.update(kind="baseline", baseline_date="2020-01-01")
        else:
            doc.update(kind="change", baseline_id="base")
        return {
            "market": self.market,
            "portfolio": self.portfolio,
            "target": self.day,
            "packet": json.dumps(doc),
        }

    def register(self, rows=None):
        data = self.packet(rows if rows is not None else [relation("A", "2020-01-01")])
        preview = management.import_packet(self.dsn, **data)
        command = dict(data, token=preview["token"])
        self.assertEqual(
            management.import_packet(self.dsn, **data, expected=preview["token"])["status"],
            "imported",
        )
        return command

    def test_preview_is_read_only_expiry_is_exclusive_and_reimport_is_safe(self):
        packet = self.packet([relation("A", "2020-01-01", (self.day + timedelta(days=1)).isoformat())])
        preview = management.import_packet(self.dsn, **packet)
        self.assertIsNone(preview["before"])
        with psycopg.connect(self.dsn) as conn:
            self.assertNotIn(
                self.portfolio,
                known_portfolios(conn, self.market, self.day, datetime.now(LOCAL)),
            )
        management.import_packet(self.dsn, **packet, expected=preview["token"])
        self.assertEqual(
            management.import_packet(self.dsn, **packet, expected=preview["token"])["status"],
            "unchanged",
        )
        with read_snapshot(self.dsn, self.market) as conn:
            result = management.overview(
                conn,
                self.market,
                self.portfolio,
                self.day,
                self.day + timedelta(days=1),
                datetime.now(LOCAL),
            )
        self.assertEqual(
            (result["before"], result["after"], result["rows"][0]["status"]),
            (1, 0, "removed"),
        )
        with self.assertRaises(ValueError):
            management.import_packet(self.dsn, **dict(packet, market="hainan"))

    def test_initial_load_checks_the_same_intervals_and_versions_before_saving(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        path = folder / "roster.json"
        row = relation("A", "2020-01-01")
        path.write_text(self.packet([row])["packet"])
        self.assertEqual(management.load_initial(self.dsn, path)["status"], "imported")
        self.assertEqual(management.load_initial(self.dsn, path)["status"], "unchanged")
        for change in (row, dict(row, relation_id="overlap")):
            packet = self.packet([change], "new")
            path.write_text(packet["packet"])
            with self.assertRaises(ValueError):
                management.load_initial(self.dsn, path)
        self.assertEqual(management.import_packet(self.dsn, **self.packet([relation("B", "2020-01-01")],
                                                                          "new"))["status"], "preview")

    def test_amendment_conflict_and_stale_preview(self):
        self.register()
        packet = self.packet([relation("B", "2020-01-01")], "B")
        preview = management.import_packet(self.dsn, **packet)
        self.assertEqual((preview["before"], preview["after"]), (1, 2))
        other = self.packet([relation("C", "2020-01-01")], "C")
        token = management.import_packet(self.dsn, **other)["token"]
        management.import_packet(self.dsn, **other, expected=token)
        with self.assertRaises(management.PreviewChanged):
            management.import_packet(self.dsn, **packet, expected=preview["token"])
        duplicate = self.packet([relation("A", "2020-01-01", relation_id="duplicate")], "D")
        preview = management.import_packet(self.dsn, **duplicate)
        self.assertEqual(preview["issues"], 1)
        with self.assertRaises(ValueError):
            management.import_packet(self.dsn, **duplicate, expected=preview["token"])
        with self.assertRaises(ValueError):
            management.import_packet(self.dsn, **self.packet([relation("A", "2020-01-01")], "old"))

    def test_overlap_after_preview_and_ambiguous_documents_are_rejected(self):
        self.register()
        later = self.day + timedelta(days=1)
        overlap = self.packet([relation("A", str(later), relation_id="future")], "overlap")
        with self.assertRaises(ValueError) as error:
            management.import_packet(self.dsn, **overlap)
        self.assertIn(str(later), str(error.exception))
        renewal = self.packet(
            [
                relation("A", "2020-01-01", str(later), version=2),
                relation("A", str(later), relation_id="future"),
            ],
            "renew",
        )
        self.assertEqual(management.import_packet(self.dsn, **renewal)["after"], 1)
        for bad in (
            '{"version":1,"version":2}',
            '{"market":"\\u0000"}',
            '{"extra":NaN}',
            "{",
        ):
            with self.subTest(packet=bad), self.assertRaises(ValueError):
                management.import_packet(self.dsn, **{**renewal, "packet": bad})

    def adopt(self, official, value="10", current=None, code="A"):
        cid = str(uuid4())
        payload = {
            "market": self.market,
            "portfolio": self.portfolio,
            "delivery_date": str(self.day),
            "hours": [interval_bounds(self.day, i) for i in range(24)],
            "unit": "MWh",
            "input": {"meter_scope": "settlement_user"},
            "scope": "roster",
            "adoptable": official,
            "users": [
                {
                    "user_code": code,
                    "values": [value] * 24,
                    "meter_scope": "settlement_user",
                }
            ],
        }
        with psycopg.connect(self.dsn) as conn:
            conn.execute(
                "INSERT INTO forecast.candidates (candidate_id,payload) VALUES (%s,%s)",
                (cid, Jsonb(payload)),
            )
        return decisions.confirm(
            self.dsn,
            cid,
            expected_revision=0,
            expected_current=current,
            request_id=str(uuid4()),
            actor="test",
        )["adoption_id"]

    def position(self, **overrides):
        return {
            "market": self.market,
            "portfolio": self.portfolio,
            "day": self.day,
            "request_id": uuid4(),
            "adoption_id": None,
            "expected_revision": 0,
            "values": ["9.99", "10.02"] + ["10"] * 22,
            "actor": "记录人",
            "source": "汇总凭据",
            **overrides,
        }

    def test_cli_uses_existing_roster_confirmations_and_position_guards(self):
        from src import cli

        def run(action, *extra, exit_code=0):
            with redirect_stdout(StringIO()) as out:
                result = cli.main([action, "--market", self.market, "--portfolio", self.portfolio,
                                   "--date", self.day.isoformat(), *extra])
            response = json.loads(out.getvalue())
            self.assertEqual(result, exit_code, response)
            return response

        root = Path(self.enterContext(TemporaryDirectory()))
        packet = root / "roster.json"
        preview = root / "check.json"
        packet.write_text(self.packet([relation("A", "2020-01-01")])["packet"])
        preview.write_text(json.dumps(run("roster-preview", "--file", str(packet))))
        self.assertIsNone(run("rosters")["baseline"])
        confirm = ["--file", str(packet), "--preview-file", str(preview)]
        original = packet.read_bytes()
        packet.write_bytes(original + b" ")
        self.assertEqual(run("roster-confirm", *confirm, exit_code=2)["errors"], ["roster_preview_changed"])
        self.assertIsNone(run("rosters")["baseline"])
        packet.write_bytes(original)
        from src.runtime import Runtime
        with patch("src.runtime.runtime", Runtime.for_root(root, mirror=True)):
            self.assertEqual(run("roster-confirm", *confirm, exit_code=2)["errors"], ["write_disabled"])
            self.assertEqual(run("position-register", "--file", str(packet), exit_code=2)["errors"], ["write_disabled"])
        self.assertIsNone(run("rosters")["baseline"])
        self.assertEqual(run("roster-confirm", *confirm)["status"], "imported")
        self.assertEqual(run("roster-confirm", *confirm)["status"], "unchanged")
        self.assertEqual(run("rosters")["baseline"], "base")
        position = root / "position.json"
        self.assertEqual(run("position-register", "--file", str(position), exit_code=2)["errors"], ["local_inputs_unavailable"])
        position.write_text("invalid-private-input")
        self.assertEqual(run("position-register", "--file", str(position), exit_code=2)["errors"], ["invalid_operation_input"])
        position.write_text(json.dumps(self.position(portfolio="another"), default=str))
        run("position-register", "--file", str(position), exit_code=64)
        self.assertEqual(run("positions")["versions"], [])
        position.write_text(json.dumps(self.position(), default=str))
        for _ in range(2):
            self.assertEqual(run("position-register", "--file", str(position))["revision"], 1)
        position.write_text(json.dumps(self.position(), default=str))
        self.assertEqual(run("position-register", "--file", str(position), exit_code=2)["errors"], ["position_conflict"])
        result = run("positions")
        self.assertIsNone(result["gaps"])
        self.assertEqual(len(result["versions"]), 1)
        self.assertIn("schedule", result)
        with patch("src.local_db.local_connection", side_effect=psycopg.OperationalError("private connection info")):
            self.assertEqual(run("positions", exit_code=2), {"status": "blocked", "errors": ["database_unavailable"]})
            for command in (("roster-confirm", *confirm), ("position-register", "--file", str(position))):
                self.assertEqual(run(*command, exit_code=1), {"status": "failed", "errors": ["write_outcome_unknown"]})
        with psycopg.connect(self.dsn) as conn:
            conn.execute(Path("src/markets/guangdong/schema.sql").read_text())
        for name in ("quality", "actuals"):
            self.assertEqual(run(name, "--revision", "2147483647", exit_code=2)["errors"], ["revision_not_found"])

    def test_same_market_and_day_keep_roster_adoption_position_and_exposure_per_portfolio(self):
        books = {}
        for name, code, value in (("甲盘", "A", "11"), ("乙盘", "B", "13")):
            self.portfolio = name
            self.register([relation(code, "2020-01-01")])
            fields = {"market": self.market, "portfolio": name, "day": self.day}
            adoption = self.adopt(True, value=value, code=code)
            positions.save(self.dsn, **self.position(adoption_id=adoption, values=["10"] * 24))
            books[name] = (fields, adoption, code, str((int(value) - 10) * 24))
        for fields, adoption, code, short in books.values():
            plan = positions.plan(self.dsn, fields["market"], fields["portfolio"], fields["day"])
            self.assertEqual(plan["official"]["id"], adoption)
            self.assertEqual(len(plan["versions"]), 1)
            self.assertEqual(Decimal(plan["short_mwh"]), Decimal(short))
            with read_snapshot(self.dsn, self.market) as conn:
                roster = management.overview(
                    conn,
                    fields["market"],
                    fields["portfolio"],
                    fields["day"],
                    self.day,
                    datetime.now(LOCAL),
                )
            self.assertEqual([r["user_code"] for r in roster["rows"]], [code])

    def test_missing_is_not_zero_trials_never_supply_positions_and_versions_are_pinned(
        self,
    ):
        self.register()
        self.adopt(False)
        command = self.position()
        positions.save(self.dsn, **command)
        positions.save(self.dsn, **command)
        plan = positions.plan(self.dsn, *self.key)
        self.assertIsNone(plan["gaps"])
        self.assertEqual(len(plan["versions"]), 1)
        with self.assertRaises(positions.Changed):
            positions.save(self.dsn, **dict(command, actor="another"))
        current = self.adopt(True)
        stale = self.position(expected_revision=1)
        with self.assertRaises(positions.Changed):
            positions.save(self.dsn, **stale)
        plan = positions.plan(self.dsn, *self.key)
        self.assertEqual(plan["gaps"][:2], ["0.01", "-0.02"])
        self.assertEqual((plan["short_mwh"], plan["excess_mwh"]), ("0.01", "0.02"))
        positions.save(self.dsn, **dict(stale, adoption_id=current))
        self.adopt(True, "0", current)
        plan = positions.plan(self.dsn, *self.key)
        self.assertEqual(plan["versions"][0]["adoption_id"], current)
        self.assertEqual(plan["gaps"][0], "-9.99")
        self.assertIsNone(positions.plan(self.dsn, "hainan", self.portfolio, self.day)["short_mwh"])

    def test_delivery_schedule_separates_trial_missing_position_and_changed_adoption(self):
        self.register()
        self.adopt(False)
        response = positions.plan(
            self.dsn, *self.key, include_schedule=True, latest_only=True,
        )
        schedule = response["schedule"]
        self.assertEqual(len(schedule), 10)
        self.assertEqual(schedule[2]["day"], self.day)
        self.assertIsNone(schedule[2]["official_id"])
        self.assertIsNone(schedule[2]["position"])
        self.assertEqual(schedule[2]["candidate"]["hours"], [None] * 24)
        self.assertIsNone(schedule[3]["candidate"])
        self.assertIsNone(response["gaps"])
        first = self.adopt(True)
        positions.save(self.dsn, **self.position(adoption_id=first))
        second = self.adopt(True, "0", first)
        selected = positions.plan(
            self.dsn, *self.key, include_schedule=True, latest_only=True,
        )["schedule"][2]
        self.assertEqual(selected["official_id"], second)
        self.assertEqual(selected["position"], {"revision": 1, "adoption_id": first})
        self.assertNotIn("schedule", positions.plan(self.dsn, *self.key))
        other = positions.plan(self.dsn, "hainan", self.portfolio, self.day, include_schedule=True)
        self.assertFalse(any(row["candidate"] or row["position"] or row["official_id"] for row in other["schedule"]))

    def test_hourly_position_revision_comparison_and_signed_peaks(self):
        self.register()
        self.assertFalse(any(
            row["portfolio"] == self.portfolio for row in operations.audit("guangdong")["positions"]
        ))
        command = self.position(values=["10"] * 24)
        positions.save(self.dsn, **command)
        first = positions.plan(self.dsn, *self.key)
        self.assertIsNone(first["short_mwh"])
        self.assertIsNone(first["peak_excess_hour"])
        official = self.adopt(True)
        balanced = positions.plan(self.dsn, *self.key)
        self.assertEqual(balanced["short_mwh"], "0")
        self.assertIsNone(balanced["peak_short_hour"])
        self.assertIsNone(balanced["peak_excess_hour"])
        values = ["7", "13", "13.00000000000000000000000000001"] + ["10"] * 20 + ["-3"]
        positions.save(self.dsn, **self.position(values=values, expected_revision=1, adoption_id=official))
        result = positions.plan(self.dsn, *self.key)
        self.assertEqual((result["peak_short_hour"], result["peak_excess_hour"]), (23, 2))
        self.assertEqual(result["short_mwh"], "16")
        self.assertEqual(result["excess_mwh"], "6.00000000000000000000000000001")
        all_versions = positions.plan(self.dsn, *self.key)
        risk = positions.plan(self.dsn, *self.key, latest_only=True)
        self.assertEqual(len(all_versions["versions"]), 2)
        self.assertEqual(risk, {**all_versions, "versions": all_versions["versions"][:1]})
        latest, prior = result["versions"]
        self.assertNotIn("change_to_latest", latest)
        delta = prior["change_to_latest"]
        self.assertEqual(delta["total_mwh"], "-9.99999999999999999999999999999")
        self.assertEqual(delta["hours"][:2], ["-3", "3"])
        self.assertEqual(delta["hours"][-1], "-13")
        self.assertIsNone(prior["adoption_id"])
        records = operations.audit("guangdong")["positions"]
        own = [row for row in records if row["portfolio"] == self.portfolio]
        self.assertEqual([row["revision"] for row in own], [2, 1])
        self.assertEqual(own[-1]["delivery_date"], self.day)
        self.assertEqual(own[-1]["source"], command["source"])
        self.assertEqual(operations.audit("hainan")["positions"], [])

    def test_concurrent_registration_and_invalid_cells(self):
        self.register()
        for values in (["0"] * 23, ["NaN"] * 24, [""] * 24, ["1e4"] * 24):
            with self.subTest(values=values), self.assertRaises(ValueError):
                positions.save(self.dsn, **self.position(values=values))

        def try_save(_):
            try:
                return positions.save(self.dsn, **self.position())["revision"]
            except positions.Changed:
                return "stale"

        with ThreadPoolExecutor(2) as executor:
            self.assertCountEqual(executor.map(try_save, range(2)), [1, "stale"])

    def test_quality_separates_missing_zero_partial_and_outside(self):
        self.register([relation(code, "2020-01-01") for code in "ABC"])
        rows = [{"user_code": code, "record_status": "VALID", "amounts": [Decimal(0)] * 24} for code in "ABD"]
        rows[1]["amounts"][0] = None
        with (
            read_snapshot(self.dsn, self.market) as conn,
            patch("src.markets.quality.market_store") as store,
            patch("src.markets.quality.day_facts", return_value=rows),
        ):
            store.return_value._snapshot.return_value = {"meter_scope": "settlement_user"}
            result = quality.assess(conn, *self.key, 1, datetime.now(LOCAL))
        self.assertEqual(result["counts"], {"absent": 1, "outside": 1, "partial": 1, "zero": 1})

    def test_roll_forward_excludes_future_knowledge_and_uses_common_users(self):
        self.register([relation(code, "2020-01-01") for code in "AB"])
        end = date(2025, 2, 2)
        dates = [end - timedelta(days=n) for n in (7, 14)]
        source = {
            "unit": "MWh",
            "meter_scope": "settlement_user",
            "revision": 1,
            "interval_semantics": "HOUR_STARTING",
        }

        def row(code, value):
            return {
                "user_code": code,
                "amounts": [Decimal(value)] * 24,
                "record_status": "VALID",
            }

        sample = {"A": {dates[0]: row("A", 8), dates[1]: row("A", 12)}}
        with (
            read_snapshot(self.dsn, self.market) as conn,
            patch("src.modeling.benchmarks.market_store") as store,
            patch(
                "src.modeling.benchmarks.day_facts",
                return_value=[row("A", 10), row("B", 500)],
            ),
            patch(
                "src.modeling.benchmarks.forecast_history",
                return_value=(source, [], dates, sample),
            ) as history,
        ):
            store.return_value._snapshot.return_value = source
            result = benchmarks.evaluate(conn, self.market, self.portfolio, end, 1, 2)
        self.assertEqual(history.call_args.args[2], datetime(2025, 2, 1, 21, tzinfo=LOCAL))
        self.assertEqual(result["mae"], ["2", "0"])
        first = result["rows"][0]
        self.assertEqual(first["covered"], 1)
        self.assertEqual(first["excluded"], {"history": 1})
        self.assertEqual(first["hours"][0][0]["error_mwh"], "-2")
        self.assertEqual([r["users"] for r in first["references"]], [1, 1])
        self.assertEqual(result["profiles"][0]["hours"][0]["bias"], "-2")
        self.assertEqual(result["profiles"][0]["wape_pct"], "20")

    def test_metrics_only_include_complete_latest_adoptions(self):
        self.register()
        first = self.adopt(True)
        self.adopt(True, "11", first)
        self.adopt(False, "20")
        for missing in (True, False):
            actuals = {"A": [None if missing else Decimal(10)] + [Decimal(10)] * 23}
            with (
                read_snapshot(self.dsn, self.market) as conn,
                patch(
                    "src.forecast.review._matched_curves",
                    return_value=({}, actuals, [], []),
                ),
            ):
                result = review.performance(conn, *self.key, self.day, "official", 1)
            self.assertEqual(len(result["rows"]), 1)
            self.assertEqual(result["error_mwh"], None if missing else "24")
            self.assertEqual(result["mae"], None if missing else "1")

            self.assertEqual(result["rows"][0]["arrived_cells"], 23 if missing else 24)
            if missing:
                self.assertIsNone(result["profile"])
                self.assertNotIn("hours", result["rows"][0])
            else:
                self.assertEqual(result["profile"]["wape_pct"], "10")
                self.assertEqual(result["profile"]["high"], 24)

    def test_quality_spans_expiry_without_misclassifying_a_missing_batch_or_unknown_users(
        self,
    ):
        self.register([relation(code, "2020-01-01", "2027-01-01") for code in "AB"])
        end = date(2027, 1, 1)
        query = {
            "market": self.market,
            "portfolio": self.portfolio,
            "day": end,
            "days": 4,
            "revision": 1,
        }
        dates = [end - timedelta(days=d) for d in (3, 1, 0)]
        rows = [
            {
                "reading_date": day,
                "user_code": "A",
                "amounts": [Decimal(0)] * 24,
                "record_status": "VALID",
            }
            for day in dates
        ]
        with (
            read_snapshot(self.dsn, self.market) as conn,
            patch("src.markets.quality.market_store") as store,
        ):
            store.return_value._snapshot.return_value = {"meter_scope": "settlement_user"}
            store.return_value._user_days.return_value = rows
            names = store.return_value._names
            names.return_value = {"A": "甲公司"}
            result = quality.assess(
                conn,
                query["market"],
                query["portfolio"],
                query["day"],
                query["revision"],
                datetime.now(LOCAL),
                days=query["days"],
                focus=dates[0],
            )
            self.assertEqual(
                [r["counts"] for r in result["trend"]],
                [
                    {"absent": 1, "zero": 1},
                    {},
                    {"absent": 1, "zero": 1},
                    {"unknown": 1},
                ],
            )
            self.assertEqual(result["trend"][-1]["members"], 0)
            self.assertEqual([row["name"] for row in result["exceptions"]], ["甲公司", None])
            self.assertEqual(names.call_args.args[-2:], (1, ["A", "B"]))
            self.assertEqual(result["exceptions"][1]["dates"], dates[:2])
            self.assertEqual(store.return_value._user_days.call_count, 1)
            result = quality.assess(
                conn,
                query["market"],
                query["portfolio"],
                query["day"],
                query["revision"],
                datetime.now(LOCAL),
                days=query["days"],
                focus=date(2026, 12, 30),
            )
            self.assertEqual((result["received"], result["exceptions"]), (0, []))
            names.assert_called_once()
            with self.assertRaises(ValueError):
                quality.assess(
                    conn,
                    query["market"],
                    query["portfolio"],
                    query["day"],
                    query["revision"],
                    datetime.now(LOCAL),
                    days=query["days"],
                    focus=date(2026, 12, 28),
                )

    def test_portfolio_actuals_uses_the_daily_roster_and_preserves_missing_and_zero(self):
        self.register(
            [
                relation("A", "2020-01-01"),
                relation("B", "2020-01-01"),
                relation("C", "2020-01-01", "2026-12-17"),
                relation("D", "2026-12-18"),
            ]
        )
        end = date(2026, 12, 18)
        dates = [end - timedelta(days=offset) for offset in (2, 1, 0)]

        def fact(day, code, values):
            return {
                "reading_date": day,
                "user_code": code,
                "amounts": [Decimal(value) if value is not None else None for value in values],
                "record_status": "VALID",
            }

        a16 = [Decimal(1)] * 24
        a16[0] = Decimal(0)
        a17 = [Decimal(1)] * 24
        a17[0] = Decimal(0)
        a17[2] = None
        rows = [
            fact(dates[0], "A", a16),
            fact(dates[0], "B", [100] * 24),
            fact(dates[0], "C", [5] * 24),
            fact(dates[0], "X", [99] * 24),
            fact(dates[1], "A", a17),
            fact(dates[1], "B", [100] * 24),
            fact(dates[1], "C", [5] * 24),
            fact(dates[1], "D", [7] * 24),
            fact(dates[2], "A", [1] * 24),
            fact(dates[2], "B", [100] * 24),
            fact(dates[2], "C", [5] * 24),
            fact(dates[2], "D", [2] * 24),
        ]
        query = {
            "market": self.market,
            "portfolio": self.portfolio,
            "day": end.isoformat(),
            "revision": 1,
            "days": 3,
        }
        with (
            read_snapshot(self.dsn, self.market) as conn,
            patch("src.markets.quality.market_store") as store,
            patch("src.markets.quality.sample_scope_issues", return_value={"B": "口径待核"}),
        ):
            store.return_value._snapshot.return_value = {"meter_scope": "settlement_user"}
            store.return_value._user_days.return_value = rows
            result = quality.portfolio_actuals(
                conn,
                query["market"],
                query["portfolio"],
                date.fromisoformat(query["day"]),
                query["revision"],
                datetime.now(LOCAL),
                days=query["days"],
            )
            store.return_value._user_days.assert_called_once()
            self.assertEqual(store.return_value._user_days.call_args.kwargs, {"start_date": dates[0]})

        self.assertEqual((result["start"], result["end"], result["revision"]), (str(dates[0]), str(end), 1))
        self.assertEqual([row["date"] for row in result["days"]], list(map(str, dates)))
        self.assertEqual([row["day_type"] for row in result["days"]], ["工", "工", "工"])
        self.assertEqual(
            [
                (
                    row["members"],
                    row["eligible"],
                    row["scope_excluded"],
                    row["received"],
                    row["complete"],
                    row["status"],
                )
                for row in result["days"]
            ],
            [
                (3, 2, 1, 2, 2, "observed"),
                (2, 1, 1, 1, 0, "partial"),
                (3, 2, 1, 2, 2, "observed"),
            ],
        )
        self.assertTrue(all(len(row["values"]) == 24 for row in result["days"]))
        self.assertEqual(result["days"][0]["values"][:2], ["5", "6"])
        self.assertEqual(result["days"][1]["values"][:4], ["0", "1", None, "1"])
        self.assertEqual(result["days"][2]["values"], ["3"] * 24)
        with read_snapshot(self.dsn, self.market) as conn, self.assertRaises(ValueError):
            quality.portfolio_actuals(
                conn,
                query["market"],
                query["portfolio"],
                date.fromisoformat(query["day"]),
                query["revision"],
                datetime.now(LOCAL),
                days=0,
            )

    def test_portfolio_actuals_keeps_dates_without_a_roster_baseline_blank(self):
        query = {
            "market": self.market,
            "portfolio": self.portfolio + "-missing",
            "day": "2026-12-18",
            "revision": 1,
            "days": 3,
        }
        with (
            read_snapshot(self.dsn, self.market) as conn,
            patch("src.markets.quality.market_store") as store,
        ):
            store.return_value._snapshot.return_value = {"meter_scope": "settlement_user"}
            store.return_value._user_days.return_value = []
            result = quality.portfolio_actuals(
                conn,
                query["market"],
                query["portfolio"],
                date.fromisoformat(query["day"]),
                query["revision"],
                datetime.now(LOCAL),
                days=query["days"],
            )
        self.assertEqual([row["date"] for row in result["days"]], ["2026-12-16", "2026-12-17", "2026-12-18"])
        for row in result["days"]:
            self.assertEqual(
                (row["members"], row["eligible"], row["scope_excluded"], row["received"], row["status"]),
                (None, None, 0, 0, "no_data"),
            )
            self.assertEqual(row["values"], [None] * 24)

    def test_net_bias_does_not_cancel_absolute_error_and_zero_is_not_missing(self):
        first = metrics.paired_hours(["0"] * 24, ["2.75"] * 24)
        second = metrics.paired_hours(["0"] * 24, ["-2.75"] * 24)
        result = metrics.profile([first, second])
        self.assertEqual(Decimal(result["error_mwh"]), 0)
        self.assertEqual(result["mae"], "2.75")
        self.assertEqual(
            result["hours"][23],
            {"hour": 23, "mae": "2.75", "bias": "0.00", "median": "0.00", "high": 1, "low": 1},
        )
        self.assertIsNone(result["wape_pct"])
        self.assertIsNone(metrics.profile([]))
        self.assertEqual(
            metrics.summarize(metrics.paired_hours(["0", "-2"] * 12, ["1", "-2"] * 12))["wape_pct"],
            "50",
        )

    def test_unavailable_replay_dates_never_appear_as_zero_error(self):
        with (
            patch("src.modeling.benchmarks.market_store"),
            read_snapshot(self.dsn, self.market) as conn,
        ):
            result = benchmarks.evaluate(conn, self.market, self.portfolio, date(2024, 1, 1), 3, 1)
        self.assertEqual((result["eligible"], result["mae"], result["profiles"]), (0, [], []))
        self.assertTrue(all("reason" in row and "hours" not in row for row in result["rows"]))

    def test_negative_readings_remain_measured_and_use_original_zero_based_hours(self):
        self.register()
        actual = [Decimal(10)] * 24
        actual[15], actual[23] = Decimal("-4949.62"), Decimal(-1)
        rows = [{"user_code": "A", "record_status": "VALID", "amounts": actual}]
        with (
            read_snapshot(self.dsn, self.market) as conn,
            patch("src.markets.quality.market_store") as store,
            patch("src.markets.quality.day_facts", return_value=rows),
        ):
            store.return_value._snapshot.return_value = {"meter_scope": "settlement_user"}
            result = quality.assess(conn, *self.key, 1, datetime.now(LOCAL))
        self.assertEqual(result["counts"], {"complete": 1})
        self.assertEqual(result["trend"][0]["negative_users"], 1)
        self.assertEqual(result["negative"]["points"][0], {"user_code": "A", "hour": 15, "mwh": "-4949.62"})
        self.assertEqual(result["negative"]["count"], 2)
        self.adopt(True)
        with (
            read_snapshot(self.dsn, self.market) as conn,
            patch("src.forecast.review._matched_curves", return_value=({}, {"A": actual}, [], [])),
        ):
            measured = review.performance(conn, *self.key, self.day, "official", 1)
        self.assertEqual(measured["error_mwh"], "4970.62")
        self.assertEqual(measured["rows"][0]["negative"]["points"], result["negative"]["points"][:1])
        neutral = metrics.paired_hours(["10"] * 24, ["10"] * 24)
        profile = metrics.profile([measured["rows"][0]["hours"], neutral, neutral])
        self.assertEqual(profile["hours"][15]["median"], "0")
        self.assertGreater(Decimal(profile["hours"][15]["bias"]), 1000)

    def test_preview_only_flags_selected_sample_dates_and_propagates_negative_subtotals(self):
        self.register()
        delivery = date(2025, 1, 17)
        dates = [delivery - timedelta(days=n) for n in (7, 14)]
        source = {"meter_scope": "settlement_user", "revision": 1, "unit": "MWh"}
        history = {
            "A": {
                day: {"record_status": "VALID", "amounts": [Decimal(1)] * 23 + [Decimal(n)]}
                for day, n in zip(dates, (2, -6), strict=True)
            }
        }
        query = {
            "market": self.market,
            "portfolio": self.portfolio,
            "delivery_date": delivery,
            "cutoff": "2025-01-16T21:00:00+08:00",
        }
        cutoff = datetime.fromisoformat(query["cutoff"])
        with (
            read_snapshot(self.dsn, self.market) as conn,
            patch(
                "src.forecast.candidates.forecast_history",
                return_value=(source, [interval_bounds(delivery, h) for h in range(24)], dates, history),
            ),
        ):
            latest = candidates.preview_weekday(
                conn, self.market, self.portfolio, delivery, cutoff, 1,
            )
            both = candidates.preview_weekday(
                conn, self.market, self.portfolio, delivery, cutoff, 4,
            )
            with self.assertRaises(ValueError):
                candidates.preview_weekday(
                    conn, self.market, self.portfolio, delivery, cutoff, 2,
                )
        self.assertEqual(latest["method"], "weekday_replay_v1")
        self.assertEqual(latest["negative_hours"], [])
        self.assertIsNone(latest["reference_days"][1]["negative"])
        self.assertEqual(both["negative_hours"], [{"hour": 23, "mwh": "-2"}])
        self.assertEqual(both["reference_days"][1]["negative"]["points"][0]["mwh"], "-6")

    def similar_inputs(self):
        from src.modeling import similar_base as sd

        day = date(2026, 7, 16)
        end = day - 6 * sd.DAY
        # Keep the fixture inside the 56-day window through a 15-day load gap.
        dates = [end - i * sd.DAY for i in range(42)]
        codes = ["A", "B", "C", *(str(i) for i in range(36))]
        self.register([*[relation(u, "2020-01-01") for u in codes],
                       relation("Z", "2020-01-01", str(day+sd.DAY)), relation("Z2", str(day+sd.DAY))])
        history = {
            u: {d: {"record_status": "VALID", "amounts": [Decimal(1)] * 24} for d in dates}
            for u in codes
        }
        # A partial settlement is a real receipt and must remain a gap, even across roster changes.
        for code in ("Z", "Z2"):
            history[code] = {end: {"record_status": "PARTIAL", "amounts": [None] * 24}}
        del history["C"][end]  # Exactly 95% of the roster has the newest day. C needs a replacement.
        history["A"][end]["amounts"][9:11] = [Decimal("1.1"), Decimal("1.2")]
        for d in dates[:3]:
            for code in ("B", "0", "1", "2"):
                history[code][d]["amounts"] = [Decimal(0)] * 24
        history["0"][end]["amounts"][:2] = [Decimal(-1), Decimal(1)]
        history["1"][end]["source_record_status"] = "MISSING"
        history["2"][dates[1]]["sample_changes"] = [{"hour": 0}]
        for d in dates[1:4]:
            history["C"][d]["amounts"] = [Decimal(0)] * 24
        source = {"meter_scope": "settlement_user", "revision": 1, "unit": "MWh", "snapshot_id": "snapshot"}
        target = {"temperature": [20.] * 24, "solar": [0.] * 24}
        past = dict.fromkeys(dates, target)
        past[end] = dict(target, solar=[0.] * 10 + [1000.] * 5 + [0.] * 9)
        # The older pick has nonzero readings, so keeping B's original mean would fail the zero rule.
        weather = ({"C": dict.fromkeys([end, *dates[3:]], [20.] * 4)},
                   {"C": {day+i*sd.DAY: {"blocks": [20.] * 4} for i in range(10)}})
        for module, name, value in (
            (sd.pattern_inputs, "received_source", source),
            (sd.pattern_inputs, "_directory", ("profile", dict.fromkeys(codes, (None, None, "C")))),
            (sd, "observed_bounds", {"last": end}),
            (sd, "window_history", history),
            (sd, "_weather", weather),
            (sd.similar_factor_weather, "as_of", (target, past)),
        ):
            self.enterContext(patch.object(module, name, return_value=value))
        query = {"market": self.market, "portfolio": self.portfolio, "delivery_date": day,
                 "cutoff": datetime.fromisoformat("2026-07-15T21:00:00+08:00")}
        return query, history, dates, weather

    def test_forward_report_is_bound_to_market_and_portfolio(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / ".local/forecast-validation"
            scope = Scope(self.market, self.portfolio)
            self.assertIsNone(forward_reports.published(root, scope))
            path = root / "guangdong.json"
            path.parent.mkdir(parents=True)
            payload = {"market": self.market, "portfolio": self.portfolio, "rows": [{"status": "pending"}]}
            path.write_text(json.dumps(payload))
            self.assertEqual(forward_reports.published(root, scope), payload)
            self.assertIsNone(forward_reports.published(root, Scope(self.market, self.portfolio + "-other")))
            self.assertIsNone(forward_reports.published(root, Scope("hainan", self.portfolio)))
            identifier = "AF_guangdong_" + "1" * 64
            batch = dict(day=str(self.day), kind="daily", primary=True, cutoff="2026-12-16T10:00:00+08:00",
                         frozen_at="2026-12-16T10:01:00+08:00", algorithm_ids={"similar": identifier})
            payload.update(names={"similar": "全天相似日等权"},
                           rows=[dict(batch, hourly={"similar": ["1"] * 24}, scores={"similar": {"hours": []}})])
            path.write_text(json.dumps(payload))
            report = forward_reports.published(root, scope)
            self.assertEqual(forward_reports.report_ids(report["rows"][0]), {"similar": identifier})
            batch["algorithm_ids"].update(pool="research-id", workbench="workbench-id")
            path.write_text(json.dumps(payload))
            report = forward_reports.published(root, scope)
            self.assertEqual(
                forward_reports.report_ids(report["rows"][0]),
                {"similar": identifier, "workbench": "workbench-id"},
            )
            self.assertEqual(report["rows"][0]["algorithm_ids"]["pool"], "research-id")
            with patch("src.forecast.algorithm_reports.ROOT", Path(tmp)):
                key = algorithm_reports.note_key(identifier, "forecast", None)
                self.assertEqual(
                    report_notes.save(self.dsn, key, "预测依据", expected="")["note"],
                    "预测依据",
                )
                with self.assertRaises(report_notes.NoteChanged):
                    report_notes.save(self.dsn, key, "过期写入", expected="")
                key = algorithm_reports.note_key(identifier, "review", None)
                self.assertEqual(
                    report_notes.save(self.dsn, key, "待复盘", expected="")["note"],
                    "待复盘",
                )
                with self.assertRaises(report_notes.NoteChanged):
                    algorithm_reports.note_key(identifier, "review", 1)

    def test_similar_day_recommendation_and_candidate_share_one_ranking(self):
        from src.modeling import similar_base as sd
        from src.modeling import similar_days

        query, _, _, _ = self.similar_inputs()
        with read_snapshot(self.dsn, self.market) as conn:
            pack = similar_days.build(
                conn,
                query["market"],
                query["portfolio"],
                query["delivery_date"],
                query["cutoff"],
                operational=True,
            )
            baseline = similar_days.recommendation(pack)
            pack = similar_days.build(
                conn,
                query["market"],
                query["portfolio"],
                query["delivery_date"],
                query["cutoff"],
                operational=True,
                multifactor=True,
            )
            combined = similar_days.recommendation(pack)
        self.assertEqual((baseline["display_name"], baseline["version"]), ("全天相似日等权", "portfolio_similar_days_v3"))
        factors = combined.pop("multifactor")
        self.assertEqual(combined, baseline)
        self.assertIn("transition", factors["variants"])
        pooled = factors["reference_pool"]
        from src.modeling import similar_factors, similar_revision
        with (
            read_snapshot(self.dsn, self.market) as conn,
            patch.object(similar_revision, "selection", side_effect=AssertionError("正式预测不应比较气象版本")),
            patch.object(sd, "rank", wraps=sd.rank) as ranking,
            patch.object(similar_factors, "select", wraps=similar_factors.select) as experiment,
        ):
            preview = candidates.preview_similar(
                conn, query["market"], query["portfolio"], query["delivery_date"], query["cutoff"],
            )
        self.assertEqual(ranking.call_count, 1)
        experiment.assert_not_called()
        self.assertEqual(preview["coverage"]["covered"], baseline["covered"])
        self.assertEqual(preview["coverage"]["members"], baseline["members"])
        summary = preview["similar_days"]
        self.assertEqual(summary["zeroed"], 1)
        # B falls back to the V3 mean of 0 and 1. Only the operational curve zeroes it.
        self.assertEqual(
            [Decimal(raw) - Decimal(live) for raw, live in
             zip(pooled["subtotal_hours"], preview["subtotal_hours"], strict=True)],
            [Decimal("0.5")] * 24,
        )
        for live, trial in zip(summary["segments"], pooled["segments"], strict=True):
            self.assertEqual(live["fallback"] + summary["zeroed"], trial["fallback"])
            self.assertEqual(live["mean_weights"], trial["mean_weights"])

    def test_month_absence_prevents_old_fallback_and_covers_users_without_history(self):
        from src.forecast import evidence

        query, history, dates, _ = self.similar_inputs()
        del history["Z"]
        history["C"] = {d: row for d, row in history["C"].items() if d.month == 6}
        with read_snapshot(self.dsn, self.market) as conn:
            preview = candidates.preview_similar(
                conn, query["market"], query["portfolio"], query["delivery_date"], query["cutoff"],
            )
        self.assertEqual(preview["method"], "reference_pool_v1")
        self.assertEqual(preview["coverage"], {"members": 40, "covered": 40, "missing": 0})
        self.assertEqual(preview["similar_days"]["month_absent"], ["C", "Z"])
        self.assertEqual(preview["similar_days"]["zeroed"], 1)
        self.assertEqual(preview["total_mwh"], preview["observed_mwh"])
        command = dict(query, method="reference_pool_v1", expected_candidate_id=preview["expected_candidate_id"],
                       request_id=str(uuid4()))
        saved = candidates.generate(self.dsn, scope="roster", **command)
        for user in saved["users"]:
            if user["user_code"] not in ("C", "Z"):
                continue
            self.assertEqual(user["values"], ["0"] * 24)
            self.assertTrue(user["zeroed"] and user["month_absent"])
            self.assertEqual(user["reference_dates"], [])
            self.assertIsNone(user["gap"])
        with patch.object(evidence, "market_store") as store:
            read = store.return_value.frozen_reference_days
            read.return_value = {}
            result = evidence.calculation(self.dsn, saved, "C")
            self.assertEqual(read.call_args.args[1][0], "2026-07-01")
            self.assertEqual(read.call_args.args[1][-1], str(dates[0]))
            self.assertTrue(all(h["matches"] and h["group_matches"] and not h["terms"] for h in result["hours"]))
            read.return_value = {str(dates[0]): {"record_status": "PARTIAL"}}
            with self.assertRaisesRegex(ValueError, "无到件"):
                evidence.calculation(self.dsn, saved, "C")

    def test_similar_day_preview_freezes_weighted_hours_and_preserves_gaps(self):
        from src.forecast import evidence
        from src.modeling import similar_base as sd

        query, history, dates, _ = self.similar_inputs()
        end = dates[0]
        with read_snapshot(self.dsn, self.market) as conn:
            with patch.object(sd, "_weather", return_value=({}, {})):
                with self.assertRaises(ValueError):
                    candidates.preview_similar(
                        conn, query["market"], query["portfolio"], query["delivery_date"], query["cutoff"],
                    )
            preview = candidates.preview_similar(
                conn, query["market"], query["portfolio"], query["delivery_date"], query["cutoff"],
            )
        self.assertEqual(preview["coverage"], {"members": 40, "covered": 39, "missing": 1})
        command = dict(query, method="reference_pool_v1", expected_candidate_id=preview["expected_candidate_id"],
                       request_id=str(uuid4()))
        for override in ({"max_days": 2}, {"reference_dates": [end]}, {"roster_version": "later"}):
            with self.subTest(override=override), self.assertRaises(ValueError):
                candidates.generate(self.dsn, scope="roster", **{**command, **override})
        with self.assertRaises(candidates.ForecastInputsChanged):
            candidates.generate(
                self.dsn, scope="roster", **dict(command, expected_candidate_id="FC_" + "0" * 64),
            )
        saved = candidates.generate(self.dsn, scope="roster", **command)
        self.assertEqual(saved, candidates.generate(self.dsn, scope="roster", **command))
        self.assertEqual(saved["candidate_id"], preview["expected_candidate_id"])
        self.assertEqual(saved["similar_days"], preview["similar_days"])
        self.assertFalse(saved["adoptable"])
        self.assertEqual([h["observed_mwh"] for h in saved["hours"]], preview["subtotal_hours"])
        self.assertIsNone(saved["total_mwh"])
        users = {u["user_code"]: u for u in saved["users"]}
        self.assertEqual(users["Z"]["values"], [None] * 24)
        self.assertEqual(preview["similar_days"]["zeroed"], 1)
        self.assertEqual([c for c, u in users.items() if u.get("zeroed")], ["B"])
        self.assertEqual(users["B"]["values"], ["0"] * 24)
        self.assertEqual(users["B"]["reference_dates"], [])
        self.assertEqual(users["B"]["zero_dates"], list(map(str, reversed(dates[:3]))))
        self.assertNotIn("reference_fallback", users["B"])
        fallback_count = sum("reference_fallback" in u for u in users.values())
        self.assertEqual(sum(saved["similar_days"]["fallbacks"].values()), fallback_count)
        self.assertTrue(all(s["fallback"] == fallback_count for s in saved["similar_days"]["segments"]))
        self.assertEqual(users["C"]["reference_fallback"], "连续三日实绩不全")
        self.assertEqual(saved["reference_source"]["original_dates"], [str(end), str(dates[3])])
        self.assertGreater(Decimal(users["2"]["values"][0]), 0)
        self.assertNotIn(str(end), users["C"]["reference_dates"])
        self.assertEqual(len(users["C"]["reference_dates"]), 2)
        self.assertEqual(saved["similar_days"]["scores"][str(end)]["weather"][2], {"solar": 5.})
        plans = users["A"]["reference_weights"]
        self.assertIn(str(end), plans[1])
        self.assertNotIn(str(end), plans[2])
        with patch.object(evidence, "market_store") as store:
            store.return_value.frozen_reference_days.return_value = {str(d): history["B"][d] for d in dates[:3]}
            zero = evidence.calculation(self.dsn, saved, "B")
            self.assertEqual([s["date"] for s in zero["samples"]], users["B"]["zero_dates"])
            self.assertTrue(all(h["matches"] and h["group_matches"] and not h["terms"] for h in zero["hours"]))
            history["B"][end]["amounts"][0] = Decimal("0.000001")
            with self.assertRaisesRegex(ValueError, "置零依据"):
                evidence.calculation(self.dsn, saved, "B")
            store.return_value.frozen_reference_days.return_value = {str(d): row for d, row in history["A"].items()}
            hours = evidence.calculation(self.dsn, saved, "A")["hours"]
            plans[1][str(end)] += .1
            with self.assertRaisesRegex(ValueError, "权重"):
                evidence.calculation(self.dsn, saved, "A")
            plans[1][str(end)] -= .1
        self.assertEqual(len(hours), 24)
        for h in hours:
            self.assertTrue(h["matches"] and h["group_matches"])
            self.assertAlmostEqual(sum(t["weight"] for t in h["terms"]), 1)
        for h, delta in ((9, .1), (10, .2)):
            self.assertAlmostEqual(float(users["A"]["values"][h]), 1 + delta * plans[1][str(end)] / 2)

    def test_multi_day_uses_each_daily_snapshot_and_adjusts_only_one_day(self):
        from src.forecast import candidates, evidence

        query, history, dates, _ = self.similar_inputs()
        first = query.pop("delivery_date")
        days = [first+timedelta(days=i) for i in range(10)]
        with read_snapshot(self.dsn, self.market) as conn:
            standalone = [
                candidates.preview_similar(
                    conn, query["market"], query["portfolio"], d, query["cutoff"],
                )
                for d in days
            ]
        cmd = dict(query, horizon="multi_day", start_date=days[0], end_date=days[-1], scope="roster")
        version = periods.generate(self.dsn, **cmd)
        self.assertEqual(version["method"], candidates.SIMILAR_METHOD)
        self.assertEqual(periods.generate(self.dsn, **dict(cmd, method=candidates.SIMILAR_METHOD)), version)
        self.assertEqual(candidates.list_candidates(self.dsn, portfolio=self.portfolio), [])
        period_id = version["period_id"]
        self.assertEqual(periods.read(self.dsn, period_id), version)
        self.assertIsNone(version["summary"]["total_mwh"])
        self.assertEqual(version["params"]["max_gap_days"], 14)
        self.assertEqual([d["stale"] for d in version["days"]], [False]*9 + [True])
        self.assertEqual([d["zeroed"] for d in version["days"]], [1]*9 + [0])
        self.assertEqual([d["similar_days"]["zeroed"] for d in standalone], [1, 1] + [0]*8)
        self.assertEqual([(u["user_code"], u["days"], u["first"]) for u in version["coverage_gaps"]["users"]],
                         [("Z2", 9, str(days[1])), ("Z", 1, str(days[0]))])
        for daily, record in zip(standalone, version["days"], strict=True):
            detail = periods.day_detail(self.dsn, period_id, date.fromisoformat(record["date"]))
            gap = (date.fromisoformat(record["date"])-dates[0]).days
            users = {u["user_code"]: u for u in detail["users"]}
            if gap <= 7:
                self.assertEqual(record["expected_candidate_id"], daily["expected_candidate_id"])
            if 8 <= gap <= 14:
                self.assertIn("reference_weights", users["A"])
                self.assertEqual(users["B"]["values"], ["0"]*24)
                self.assertEqual(users["B"]["zero_dates"], list(map(str, reversed(dates[:3]))))
                self.assertNotEqual(record["subtotal_hours"], daily["subtotal_hours"])
            else:
                self.assertEqual(record["subtotal_hours"], daily["subtotal_hours"])
                self.assertEqual(record["observed_mwh"], daily["observed_mwh"])
            if gap > 14:
                self.assertIn("超过 14 天", users["B"]["reference_fallback"])
            self.assertEqual([h["observed_mwh"] for h in detail["hours"]], record["subtotal_hours"])
            self.assertEqual({u["user_code"] for u in detail["users"] if u["values"] == [None]*24},
                             {u["user_code"] for u in daily["gaps"]})
        with patch.object(evidence, "market_store") as store:
            for code in ("A", "B", "C"):
                store.return_value.frozen_reference_days.return_value = {str(d): v for d,v in history[code].items()}
                calc = periods.day_calculation(self.dsn, period_id, days[0], code)
                self.assertEqual(calc["candidate_id"], standalone[0]["expected_candidate_id"])
                self.assertTrue(all(h["matches"] and h["group_matches"] for h in calc["hours"]))
        change = {"user_code": "Z", "values": ["0.1"]*24, "actor": "交易员", "reason": "补量", "source": "复核"}
        adjusted = periods.adjust_user(self.dsn, period_id, days[0], **change)
        self.assertEqual(adjusted["params"], version["params"])
        self.assertEqual(adjusted["days"][1:], version["days"][1:])
        self.assertEqual(adjusted["coverage_gaps"]["users"], version["coverage_gaps"]["users"][:1])
        self.assertEqual(Decimal(adjusted["summary"]["observed_mwh"])-Decimal(version["summary"]["observed_mwh"]),
                         Decimal("2.4"))
        self.assertEqual([Decimal(v) for v in adjusted["days"][0]["subtotal_hours"]],
                         [Decimal(v)+Decimal(".1") for v in standalone[0]["subtotal_hours"]])
        self.assertEqual(periods.read(self.dsn, period_id), version)

    def test_multi_day_never_mixes_methods_or_publishes_a_partial_range(self):
        query, _, _, weather = self.similar_inputs()
        first = query.pop("delivery_date")
        last = first+timedelta(days=1)
        del weather[1]["C"][last]
        cmd = dict(
            query, horizon="multi_day", start_date=first, end_date=last,
            method=candidates.SIMILAR_METHOD, scope="roster",
        )
        for override in (
            {"max_days": 4},
            {"method": "unknown"},
            {"cutoff": datetime.fromisoformat(str(first)+"T00:00:00+08:00")},
            {"horizon": "monthly", "start_date": date(2026, 8, 1), "end_date": date(2026, 8, 31)},
        ):
            with self.subTest(override=override), self.assertRaises(ValueError):
                periods.generate(self.dsn, **(cmd | override))
        with self.assertRaises(ValueError) as error:
            periods.generate(self.dsn, **cmd)
        self.assertIn(str(last), str(error.exception))
        self.assertEqual(periods.list_periods(self.dsn, portfolio=self.portfolio), [])
        self.assertEqual(candidates.list_candidates(self.dsn, portfolio=self.portfolio), [])
