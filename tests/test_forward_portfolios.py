"""Exercise real batch persistence, scoring, publication and lookup with synthetic inputs."""

from contextlib import nullcontext
from datetime import date, datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch


from src.forecast import algorithm_reports
from src.markets import LOCAL
from src.modeling import forward_reports, forward_scores as scores, forward_validation as forward
from src.modeling.forward_archive import Scope, configured
from src.modeling.forward_audit import audit


class PortfolioValidation(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / ".local/forecast-validation"
        self.now = datetime(2026, 12, 16, 9, tzinfo=LOCAL)
        self.day = date(2026, 12, 17)
        self.a = Scope("hainan", "海南零售")
        self.b = Scope("hainan", "B/../甲")
        self.settings = dict(version=forward.VERSION, model=forward.model.VERSION, first_day=str(self.day),
                             portfolios={"hainan": [self.a.portfolio, self.b.portfolio]})
        self.source = dict(revision=1, snapshot_id="input", available_at=self.now.isoformat(),
                           date_to="2026-12-12", meter_scope="hainan_user_rollup")
        self.enterContext(patch.object(forward, "_clock", side_effect=lambda: self.now))
        self.enterContext(patch.object(forward, "local_connection"))
        self.enterContext(patch.object(forward, "read_snapshot", return_value=nullcontext()))
        self.hourly = self.enterContext(patch.object(forward.forecast_load, "batches", return_value={}))
        self.enterContext(patch.object(forward.selection_replay, "_archive", return_value={}))
        self.enterContext(patch.object(forward.pattern_inputs, "_inputs",
                                       return_value=(self.source, {"members": ["same"]})))
        self.enterContext(patch.object(forward.similar_base, "operational", side_effect=self.inputs))
        self.enterContext(patch.object(forward, "_curves", side_effect=lambda pack, *_: pack))
        self.enterContext(patch.object(scores, "received_source", return_value=self.source))
        self.enterContext(patch.object(algorithm_reports, "ROOT", self.root))

    def inputs(self, conn, market, portfolio, day, cutoff, **options):
        value = "1" if portfolio == self.a.portfolio else "2"
        pack = dict(market=market, portfolio=portfolio, members=1, missing={}, source=self.source,
                    load_through=self.source["date_to"], kind="daily",
                    origin=dict(day=str(day), cutoff=cutoff.isoformat(), input_revision=1),
                    curves={name: {"same": [value] * 24} for name in ("similar", "pool")})
        return pack, SimpleNamespace(source=self.source, history={}, valid={})

    def test_new_hourly_revision_counts_as_new_input_even_when_file_revision_is_unchanged(self):
        for version, count in ((1, 1), (1, 1), (2, 2)):
            self.hourly.return_value = {"2026-12-13": version}
            forward.capture(self.home, self.settings, self.a, self.day)
            self.assertEqual(len(list(self.home.rglob("forecast.json.gz"))), count)

    def test_independent_batches_reports_and_scores_at_identical_cutoff(self):
        forward.run(self.home, self.settings)
        files = {p: p.read_bytes() for p in self.home.rglob("forecast.json.gz")}
        self.assertEqual(len(files), 2)
        forward.run(self.home, self.settings)
        self.assertEqual(files, {p: p.read_bytes() for p in self.home.rglob("forecast.json.gz")})
        statuses = forward_reports.next_delivery(self.root, "hainan", self.now.date())["portfolios"]
        self.assertCountEqual([s["portfolio"] for s in statuses], [self.a.portfolio, self.b.portfolio])
        later = self.now + timedelta(days=2)
        latest = dict(self.source, date_to=str(self.day), revision=2)
        labels = latest, {"same": [Decimal(1)] * 24}, {}
        with patch.object(scores, "received_source", return_value=latest), \
             patch.object(scores, "receipt_times", return_value=[later]), \
             patch.object(scores.similar_pairs, "received_labels", return_value=labels):
            for scope, expected in ((self.a, 0), (self.b, 24)):
                row = forward_reports.published(self.home, scope)["rows"][0]
                report, _, method = algorithm_reports._lookup(row["algorithm_ids"]["pool"])
                self.assertEqual((report["portfolio"], method), (scope.portfolio, "pool"))
                scored = scores.collect(self.home, None, scope.market, scope.portfolio, later, str(self.day), [])
                score = scored["rows"][0]["scores"]["pool"]
                self.assertEqual(Decimal(score["absolute"]), expected)
        self.assertEqual(len(list((self.home / "scores").rglob("*.json.gz"))), 2)

        a, b = [next(scope.folders(self.home, "scores")[0].rglob("*.json.gz")) for scope in (self.a, self.b)]
        b.write_bytes(a.read_bytes())
        with self.assertRaisesRegex(ValueError, "业务盘"):
            scores.collect(self.home, None, self.b.market, self.b.portfolio, later, str(self.day), [])

    def test_recovery_index_needs_the_actual_frozen_batch(self):
        forward.run(self.home, self.settings)
        inputs = audit(self.home, ["hainan"])
        self.assertCountEqual([item["portfolio"] for item in inputs], [self.a.portfolio, self.b.portfolio])
        self.assertTrue(all(item["settlement"]["snapshot_id"] == "input" for item in inputs))
        next(self.a.folders(self.home, "batches")[0].rglob("forecast.json.gz")).unlink()
        with self.assertRaisesRegex(ValueError, "留样缺失"):
            audit(self.home, ["hainan"])

    def test_catalog_is_scoped_even_with_shared_user_and_day(self):
        forward.run(self.home, self.settings)
        versions = []
        for scope in (self.a, self.b):
            report = forward_reports.published(self.home, scope)
            self.assertEqual(report["portfolio"], scope.portfolio)
            methods = forward_reports.report_ids(report["rows"][0])
            self.assertTrue(methods)
            versions.append(set(methods.values()))
        self.assertFalse(versions[0] & versions[1])

    def test_corruption_does_not_restore_old_report_or_hide_other_portfolio(self):
        forward.run(self.home, self.settings)
        a, b = self.a.report(self.home), self.b.report(self.home)
        old = self.home / "hainan.json"
        old.write_bytes(a.read_bytes())
        self.assertEqual(len(forward_reports.reports(self.home, "hainan")[0]), 2)
        invalid = json.loads(a.read_bytes())
        invalid["rows"][0]["algorithm_ids"] = None
        a.write_text(json.dumps(invalid))
        self.assertEqual(forward_reports.reports(self.home, "hainan")[0], [forward_reports.published(self.home, self.b)])
        a.write_bytes(b.read_bytes())
        with self.assertRaisesRegex(ValueError, "业务盘"):
            forward_reports.published(self.home, self.a)
        before = b.read_bytes()
        with self.assertLogs(forward.logger, level="ERROR"), self.assertRaises(RuntimeError):
            forward.run(self.home, self.settings)
        self.assertEqual(before, b.read_bytes())
        self.assertEqual(forward_reports.reports(self.home, "hainan")[0], [forward_reports.published(self.home, self.b)])

    def test_legacy_scope_reuses_existing_batch_and_old_links(self):
        forward.run(self.home, self.settings)
        current, legacy = self.a.folders(self.home, "batches")
        current.rename(legacy)
        old = self.home / "hainan.json"
        self.a.report(self.home).rename(old)
        frozen = old.read_bytes()
        identifier = json.loads(frozen)["rows"][0]["algorithm_ids"]["similar"]
        forward.run(self.home, self.settings)
        self.assertFalse(current.exists())
        self.assertEqual(old.read_bytes(), frozen)
        self.assertEqual(algorithm_reports._lookup(identifier)[0]["portfolio"], self.a.portfolio)
        self.assertEqual(len(list(self.home.rglob("forecast.json.gz"))), 2)
        with self.assertRaises(ValueError):
            configured({"portfolios": {"hainan": ["A", "A"]}})
