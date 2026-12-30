"""Build an as-of training/evaluation dataset in an isolated PostgreSQL database."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
from src.sample_processing import save
import unittest
from unittest.mock import patch

import psycopg

from tests.db_fixture import temporary_database

from src.modeling import datasets, pattern_inputs
from src.markets import open_meteo, read_snapshot
from src.samples import load_sample_page
from src.portfolio.rosters import import_roster


START = date(2026, 11, 22)
SPLIT = date(2026, 11, 24)
END = date(2026, 11, 25)
LABEL_CUTOFF = datetime.fromisoformat('2026-11-26T15:00:00+08:00')
PORTFOLIO = '测试代理组'


def cutoff(day, hour):
    return datetime.fromisoformat(f'2026-11-{day:02}T{hour:02}:00:00+08:00')


class ModelingDatasetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn = cls.enterClassContext(temporary_database("model_dataset"))
        with psycopg.connect(cls.dsn) as conn:
            conn.execute(Path('src/markets/guangdong/schema.sql').read_text())
            conn.execute("""
                INSERT INTO semantics_confirmations
                (confirmation_id, imported_at, unit, measure_type, interval_semantics, status, version)
                VALUES ('gd-hour','2026-11-19T08:00:00+08:00','MWh','ENERGY','HOUR_STARTING','APPLIED','1')
            """)
            for rev, available in enumerate([cutoff(20, 8), cutoff(22, 11), cutoff(23, 9), cutoff(26, 12)], 1):
                conn.execute("""
                    INSERT INTO archive_snapshots(snapshot_id, ingested_at, date_from, date_to, summary)
                    VALUES (%s,%s,'2026-10-01',%s,'{}')
                """, (f'S{rev}', available, available.date()))
                conn.execute('INSERT INTO settlement_batches VALUES (%s,%s)', (f'S{rev}', rev))
            def fact(user, day, first, last, amounts, status='VALID'):
                conn.execute("INSERT INTO settlement_day_versions VALUES (%s,%s,%s,%s,%s,NULL,'{}')",
                             (user, day, first, last, status))
                conn.execute('INSERT INTO settlement_curve_versions VALUES (%s,%s,%s,%s,%s)',
                             (user, day, first, last, amounts))

            fact('A', START - timedelta(days=7), 1, 2, [0] * 24)
            fact('A', START - timedelta(days=7), 2, None, [90] * 24)
            fact('A', START - timedelta(days=14), 1, None, [2] * 24)
            fact('A', START - timedelta(days=21), 1, None, [999] * 24, 'INVALID')
            fact('A', START - timedelta(days=28), 1, None, [4, None] + [4] * 22)
            # A user known only on a non-reference day must still be in the observed population.
            fact('HISTORY', START - timedelta(days=3), 1, None, [11] * 24)
            fact('A', START, 3, 4, [0] * 24)
            fact('A', START, 4, None, [91] * 24)
            # This training label exists only after the first backtest issuance.
            fact('HISTORY', START, 4, None, [17] * 24)
            fact('A', SPLIT, 4, None, [0, None] + [8] * 22)
            fact('LABEL_ONLY', SPLIT, 4, None, [99] * 24)
            fact('A', END, 4, None, [90] * 24, 'INVALID')
        base = dict(market='guangdong', portfolio=PORTFOLIO, batch_id='dataset-base', kind='baseline',
                    baseline_date='2026-11-01', known_at=cutoff(20, 8).isoformat(), evidence='测试名单',
                    known_at_evidence='固定签收时间')
        def member(user, key=None, **kwargs):
            return dict(user_code=user, scope='settlement_user', relation_id=key or user, source_row=key or user,
                        version=1, valid_from='2026-11-01', **kwargs)
        base['records'] = [member('A'), member('DEPART', valid_to='2026-11-24'), member('CONFLICT', 'c1'), member('CONFLICT', 'c2')]
        change = {k: v for k, v in base.items() if k != 'baseline_date'}
        change.update(kind='change', batch_id='dataset-change', baseline_id='dataset-base',
                      known_at=cutoff(22, 11).isoformat(), records=[member('LATE')])
        with TemporaryDirectory() as tmp:
            file = Path(tmp) / 'roster.json'
            for batch in (base, change):
                file.write_text(json.dumps(batch, ensure_ascii=False))
                import_roster(cls.dsn, file)

    def build(self, **changes):
        args = dict(market='guangdong', scope='observed', start_date=START, end_date=END,
                    backtest_start=SPLIT, label_cutoff=LABEL_CUTOFF)
        return datasets.generate(self.dsn, **(args | changes))

    def row(self, manifest, day, user, hour=0):
        records = datasets.rows_page(self.dsn, manifest['dataset_id'], delivery_date=day, user_code=user, hour=hour)['rows']
        self.assertEqual(len(records), 1)
        return records[0]

    def test_patterns_respect_knowledge_time_delivery_scope_and_complete_days(self):
        def profile(day, at):
            with read_snapshot(self.dsn, "guangdong") as conn:
                data = pattern_inputs.build(conn, "guangdong", PORTFOLIO, day, at)
            return data, {r["user_code"]: r for r in data["rows"]}

        early, rows = profile(START, cutoff(21, 10))
        self.assertEqual(early["revision"], 1)
        self.assertEqual(set(rows), {"A", "CONFLICT", "DEPART"})
        self.assertTrue(rows["CONFLICT"]["scope_issue"])
        self.assertEqual((rows["A"]["days"], rows["A"]["daily_mwh"]), (2, 24))
        self.assertEqual(rows["DEPART"]["days"], 0)
        later, rows = profile(SPLIT, cutoff(23, 10))
        self.assertEqual(later["revision"], 3)
        self.assertEqual(set(rows), {"A", "CONFLICT", "LATE"})
        self.assertEqual(rows["A"]["daily_mwh"], 48)
        self.assertEqual(rows["A"]["latest"], START)
        with self.assertRaisesRegex(ValueError, "早于交付日"):
            profile(START, cutoff(22, 10))

    def test_pattern_replay_cannot_see_a_forecast_before_local_receipt(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(pattern_inputs, "weather_directory", return_value=directory))
        self.enterContext(patch.object(pattern_inputs, "_directory", return_value=(None, {"A": ("A", "city", "c")})))
        payload = {"hourly_units": open_meteo.UNITS, "hourly": {
            "time": [cutoff(22, h).isoformat() for h in range(24)], "temperature_2m": [24] * 24,
        }}
        rows = list(open_meteo.rows(payload, source_version="run", model="gfs_global", source_url="",
                                    issued=cutoff(21, 1), available_of=lambda _: cutoff(21, 8),
                                    cities=[{"location_id": "c"}]))
        for row in rows:
            row["ingested_at"] = cutoff(21, 11).isoformat()
            data = json.loads(row["variables_and_units"])
            data["fetched_at"] = cutoff(21, 8).isoformat()
            row["variables_and_units"] = json.dumps(data)
        open_meteo.write_gzip(directory / "weather_forecasts.csv.gz", tuple(rows[0]), rows)
        with read_snapshot(self.dsn, "guangdong") as conn:
            def forecast(hour):
                replay = pattern_inputs.build(conn, "guangdong", PORTFOLIO, START, cutoff(21, hour), replay=True)
                return next(r["trace"]["forecast"] for r in replay["rows"] if r["user_code"] == "A")
            self.assertEqual(forecast(11)["blocks"], [24] * 4)
            self.assertIsNone(forecast(10))

    def test_frozen_training_references_match_algorithm_samples(self):
        saved = self.build(scope='roster', portfolio=PORTFOLIO)
        for day in saved['days']:
            target = date.fromisoformat(day['date'])
            references = {}
            for lag in (7, 14, 21, 28):
                reading = target - timedelta(days=lag)
                page = load_sample_page(self.dsn, market='guangdong', scope='roster', portfolio=PORTFOLIO,
                                        roster_date=target, start_date=reading, end_date=reading,
                                        cutoff=datetime.fromisoformat(day['feature_cutoff']))
                self.assertEqual(page['source']['revision'], day['feature_source']['revision'])
                self.assertEqual(page['roster_version'], day['roster_version'])
                references[reading.isoformat()] = {r['user_code']:r for r in page['rows']}
            rows = list(datasets.iter_rows(self.dsn, saved['dataset_id'], delivery_date=target))
            self.assertEqual({r['user_code'] for r in rows}, {code for by_code in references.values() for code in by_code})
            for row in rows:
                for ref in row['references']:
                    sample = references[ref['date']][row['user_code']]
                    value = sample['values'][row['hour']] if sample['status'] in ('complete', 'partial') else None
                    self.assertEqual(ref['value_mwh'], value)
                    self.assertEqual(row['scope_issue'], sample['scope_issue'])

    def test_sample_processing_versions_features_and_keeps_settlement_labels(self):
        original = self.build()
        before = self.row(original, START, "A")
        feature_id, label_id = uuid4(), uuid4()
        for day, revision, token in [(START-timedelta(days=7),1,feature_id),(START,3,label_id)]:
            save(self.dsn, market="guangdong", revision=revision, day=day, user_code="A",
                 hour=0, value="12", actor="测试交易员", reason="测试小时修正", request_id=token, expected=None)
        # Place these two actions before their respective cutoffs in the isolated fixture.
        with psycopg.connect(self.dsn) as conn:
            conn.execute("UPDATE forecast.sample_changes SET applied_at=%s WHERE id=%s", (cutoff(21, 8),feature_id))
            conn.execute("UPDATE forecast.sample_changes SET applied_at=%s WHERE id=%s", (cutoff(23, 9),label_id))
        try:
            revised = self.build()
            after = self.row(revised, START, "A")
            self.assertNotEqual(original["dataset_id"], revised["dataset_id"])
            self.assertEqual((before["lag7_mwh"], after["lag7_mwh"]), ("0","12"))
            self.assertEqual((before["label_mwh"], after["label_mwh"]), ("0","0"))
            self.assertEqual(self.row(original, START, "A"), before)
        finally:
            with psycopg.connect(self.dsn) as conn:
                conn.execute("DELETE FROM forecast.sample_changes WHERE id IN (%s,%s)", (feature_id,label_id))

    def test_features_and_labels_respect_separate_issuance_times(self):
        result = self.build()
        details = {d['date']: d for d in result['days']}
        self.assertEqual([details[d]['feature_source']['revision'] for d in sorted(details)], [1, 1, 3, 3])
        self.assertEqual([details[d]['label_source']['revision'] for d in sorted(details)], [3, 3, 4, 4])
        self.assertEqual(datetime.fromisoformat(details['2026-11-22']['feature_cutoff']), cutoff(21, 10))
        self.assertEqual(datetime.fromisoformat(details['2026-11-22']['label_cutoff']), cutoff(23, 10))
        self.assertEqual(datetime.fromisoformat(details['2026-11-24']['label_cutoff']), LABEL_CUTOFF)
        self.assertEqual((result['summary']['train_rows'], result['summary']['backtest_rows']), (96, 96))
        self.assertEqual(result['summary']['labeled_rows'], 24 + 23)
        row = self.row(result, START, 'A')
        self.assertEqual((row['weekday'], row['split'], row['reference_count']), (7, 'train', 3))
        self.assertEqual(Decimal(row['lag7_mwh']), 0)
        self.assertEqual(Decimal(row['mean4_mwh']), 2)
        self.assertEqual(Decimal(row['label_mwh']), 0)
        refs = {r['date']: r for r in row['references']}
        self.assertEqual(set(refs), {(START - timedelta(weeks=i)).isoformat() for i in range(1, 5)})
        self.assertEqual(Decimal(refs['2026-11-15']['value_mwh']), 0)
        self.assertIsNone(refs['2026-11-01']['value_mwh'])
        self.assertEqual(refs['2026-11-01']['status'], 'invalid')
        partial = self.row(result, START, 'A', 1)
        self.assertEqual(partial['reference_count'], 2)
        self.assertEqual(Decimal(partial['mean4_mwh']), 1)
        self.assertIsNone(self.row(result, START, 'HISTORY')['label_mwh'])
        self.assertEqual(self.row(result, START + timedelta(days=1), 'A')['label_status'], 'not_ended')
        backtest = self.row(result, SPLIT, 'A')
        self.assertEqual(backtest['split'], 'backtest')
        self.assertEqual(Decimal(backtest['label_mwh']), 0)
        self.assertIsNone(self.row(result, SPLIT, 'A', 1)['label_mwh'])
        self.assertEqual(self.row(result, END, 'A')['label_status'], 'invalid')
        self.assertEqual(datasets.rows_page(self.dsn, result['dataset_id'], user_code='LABEL_ONLY')['rows'], [])
        with psycopg.connect(self.dsn) as cn:
            self.assertIsNone(cn.execute("SELECT to_regnamespace('forecast')").fetchone()[0])

    def test_roster_as_known_on_each_issue_and_date(self):
        result = self.build(scope='roster', portfolio=PORTFOLIO)
        self.assertEqual([d['users'] for d in result['days']], [3, 3, 3, 3])
        for d, expected in [(START, {'A', 'DEPART', 'CONFLICT'}), (SPLIT, {'A', 'LATE', 'CONFLICT'})]:
            rows = datasets.rows_page(self.dsn, result['dataset_id'], delivery_date=d, hour=0)['rows']
            self.assertEqual({r['user_code'] for r in rows}, expected)
        conflict = self.row(result, SPLIT, 'CONFLICT')
        self.assertTrue(conflict['scope_issue'])
        self.assertEqual(conflict['label_status'], 'scope_conflict')
        self.assertEqual((conflict['reference_count'], conflict['mean4_mwh'], conflict['label_mwh']), (0, None, None))
        missing = self.row(result, START, 'DEPART')
        self.assertEqual((missing['label_status'], missing['reference_count'], missing['lag7_mwh']), ('missing', 0, None))
        self.assertTrue(all(d['roster_version'] for d in result['days']))

    def test_version_replay_filtered_paging_and_concurrent_requests(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            reports = list(pool.map(lambda _: self.build(label_cutoff=cutoff(26, 13)), range(2)))
        first = reports[0]
        version = first['dataset_id']
        self.assertEqual(first, reports[1])
        self.assertEqual(datasets.read_dataset(self.dsn, version), first)
        self.assertIn(version, {r["dataset_id"] for r in datasets.list_datasets(self.dsn, market="guangdong")})
        self.assertEqual(datasets.list_datasets(self.dsn, market="hainan"), [])
        later = self.build()
        self.assertNotEqual(version, later['dataset_id'])
        official = list(datasets.iter_rows(self.dsn, version, split='train', limit=7))
        page = datasets.rows_page(self.dsn, version, split='train', limit=19)
        self.assertEqual(page['rows'], official[:19])
        self.assertEqual(len(official), first['summary']['train_rows'])
        keys = [(r['date'], r['user_code'], r['hour']) for r in official]
        self.assertEqual(keys, sorted(set(keys)))
        self.assertEqual(datasets.rows_page(self.dsn, version, split='train', limit=19, cursor=page['next_cursor'])['rows'], official[19:38])
        with self.assertRaisesRegex(ValueError, "分页游标"):
            datasets.rows_page(self.dsn, version, split='train', cursor="!" + page["next_cursor"])
        for dataset_id, split in [(version, 'backtest'), (later['dataset_id'], 'train')]:
            with self.assertRaises(ValueError):
                datasets.rows_page(self.dsn, dataset_id, split=split, cursor=page['next_cursor'])

    def test_interrupted_write_rolls_back_and_can_be_retried(self):
        # Initialize schema, then reject just the second day during a different build.
        self.build()
        before = {r['dataset_id'] for r in datasets.list_datasets(self.dsn)}
        with psycopg.connect(self.dsn) as conn:
            count = conn.execute('SELECT count(*) FROM modeling.user_days').fetchone()[0]
            conn.execute("""
                CREATE FUNCTION modeling.reject_test_insert() RETURNS trigger AS $$
                BEGIN
                  IF NEW.delivery_date = '2026-11-23'::date THEN
                    RAISE EXCEPTION 'test write interrupted after first day';
                  END IF;
                  RETURN NEW;
                END;
                $$ LANGUAGE plpgsql;
                CREATE TRIGGER dataset_interrupt BEFORE INSERT ON modeling.user_days
                FOR EACH ROW EXECUTE FUNCTION modeling.reject_test_insert()
            """)
        try:
            with self.assertRaisesRegex(psycopg.Error, 'test write interrupted'):
                self.build(label_cutoff=cutoff(26, 14))
            self.assertEqual({r['dataset_id'] for r in datasets.list_datasets(self.dsn)}, before)
            with psycopg.connect(self.dsn) as conn:
                self.assertEqual(conn.execute('SELECT count(*) FROM modeling.user_days').fetchone()[0], count)
        finally:
            with psycopg.connect(self.dsn) as conn:
                conn.execute('DROP TRIGGER dataset_interrupt ON modeling.user_days')
                conn.execute('DROP FUNCTION modeling.reject_test_insert()')
        retry = self.build(label_cutoff=cutoff(26, 14))
        self.assertNotIn(retry['dataset_id'], before)
        self.assertEqual(len(list(datasets.iter_rows(self.dsn, retry['dataset_id']))), retry['summary']['rows'])

    def test_missing_input_or_roster_does_not_create_an_empty_publication(self):
        before = {r['dataset_id'] for r in datasets.list_datasets(self.dsn)}
        with self.assertRaises(ValueError):
            self.build(start_date=date(2026, 11, 19))
        with self.assertRaises(ValueError):
            self.build(scope='roster', portfolio='无可用名单')
        self.assertEqual({r['dataset_id'] for r in datasets.list_datasets(self.dsn)}, before)


if __name__ == '__main__':
    unittest.main()
