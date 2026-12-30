from datetime import datetime
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import MagicMock, patch

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from src import cloud_sync, local_db, primary, update_data
from src.markets import weather_publish
from src.migrations import migrate
from src.upstream import store
from src.upstream.datasets import parse_dataset
from tests.db_fixture import temporary_database
from tests.test_upstream import customer_workbook, market_workbook, contract_2026_workbook, contract_2027_workbook


class TunnelRecovery(TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, GRIDLINE_BACKGROUND_SYNC="1", PGHOSTADDR="", PGSERVICE="",
                                     PGTARGETSESSIONATTRS=""))
        self.enterContext(patch.object(primary, "CONFIG", dict(business_database="gridline_business", port=45432)))
        self.dsn = "host=127.0.0.1 port=45432 connect_timeout=30"
        self.connect = self.enterContext(patch.object(psycopg, "connect"))
        self.clock = self.enterContext(patch.object(cloud_sync, "time"))
        self.clock.monotonic.return_value = 0
        self.clock.sleep.side_effect = self.advance
        self.refused = psycopg.OperationalError("connection failed: could not receive data from server: Connection refused")

    def advance(self, seconds):
        self.clock.monotonic.return_value += seconds

    def test_reopens_only_the_source_before_any_sql(self):
        local, remote = MagicMock(), MagicMock()
        reset = psycopg.OperationalError("connection failed: server closed the connection unexpectedly\nmore detail")
        self.connect.side_effect = [local, self.refused, reset, remote]
        # Even the same transport error during a transaction must escape immediately.
        remote.__enter__.return_value.execute.side_effect = self.refused
        with self.assertRaises(psycopg.OperationalError) as error:
            cloud_sync.replicate(self.dsn, "local")
        self.assertIs(error.exception, self.refused)
        calls = self.connect.call_args_list
        self.assertEqual([c.args[0] for c in calls], ["local", self.dsn, self.dsn, self.dsn])
        self.assertEqual([c.kwargs["connect_timeout"] for c in calls[1:]], [30, 29, 27])
        remote.__exit__.assert_called_once()
        local.__exit__.assert_called_once()

    def test_retry_budget_includes_blocked_connect_and_sleep(self):
        def slow_failure(*args, **kwargs):
            self.advance(14)
            raise self.refused

        self.connect.side_effect = slow_failure
        with self.assertRaises(psycopg.OperationalError):
            cloud_sync._connect_source(self.dsn)
        self.assertEqual([c.kwargs["connect_timeout"] for c in self.connect.call_args_list], [30, 15])
        self.clock.sleep.assert_called_once_with(1)

    def test_ongoing_outage_preserves_receipt_and_does_not_start_local_sql(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(primary, "DIRECTORY", root))
        self.enterContext(patch.object(cloud_sync, "STATUS", root / "status.json"))
        self.enterContext(patch.object(primary, "connection", return_value=self.dsn))
        self.enterContext(patch.object(cloud_sync, "local_connection", return_value="local"))
        cloud_sync.save_status({"received_at": "prior", "failed": False})
        local = MagicMock()

        def offline(dsn, **kwargs):
            if dsn == "local":
                return local
            raise self.refused

        self.connect.side_effect = offline
        with self.assertLogs(cloud_sync.__name__, "WARNING") as logs, self.assertRaises(RuntimeError):
            cloud_sync.pull()
        self.assertEqual(len(logs.output), 1)
        self.assertNotIn("Connection refused", logs.output[0])
        self.assertEqual(self.clock.monotonic(), 27)
        local.__enter__.return_value.execute.assert_not_called()
        self.assertEqual(cloud_sync.status(), {"received_at": "prior", "failed": True})

    def test_late_wakeup_cannot_start_an_unbounded_handshake(self):
        self.clock.sleep.side_effect = lambda seconds: self.advance(31)
        self.connect.side_effect = self.refused
        with self.assertRaises(psycopg.OperationalError):
            cloud_sync._connect_source(self.dsn)
        self.connect.assert_called_once()

    def test_isolated_database_without_a_paired_port_uses_its_own_connection(self):
        with patch.object(primary, "CONFIG", {"business_database": "gridline_business"}):
            self.assertIs(cloud_sync._connect_source(self.dsn), self.connect.return_value)
        self.connect.assert_called_once_with(self.dsn)

    def test_credential_errors_interactive_and_unpaired_connections_are_not_retried(self):
        for env, dsn, error in [
            ({}, self.dsn, psycopg.OperationalError("connection failed: FATAL: Connection refused")),
            ({}, self.dsn, psycopg.errors.InvalidPassword("connection failed: Connection refused")),
            ({}, self.dsn, psycopg.OperationalError("other failure")),
            ({"GRIDLINE_BACKGROUND_SYNC": "0"}, self.dsn, self.refused),
            ({}, self.dsn.replace("45432", "45433"), self.refused),
            ({}, self.dsn + " hostaddr=127.0.0.2", self.refused),
            ({"PGHOSTADDR": "127.0.0.2"}, self.dsn, self.refused),
            ({"PGSERVICE": "other"}, self.dsn, self.refused),
            ({"PGTARGETSESSIONATTRS": "prefer-standby"}, self.dsn, self.refused),
        ]:
            with self.subTest(env=env, dsn=dsn), patch.dict(os.environ, env):
                self.connect.reset_mock()
                self.connect.side_effect = error
                with self.assertRaises(psycopg.OperationalError):
                    cloud_sync._connect_source(dsn)
                self.connect.assert_called_once()
                self.clock.sleep.assert_not_called()


class CloudReception(TestCase):
    def setUp(self):
        self.cloud = self.enterContext(temporary_database("collector"))
        self.mac = self.enterContext(temporary_database("mac"))
        for dsn in (self.cloud, self.mac):
            migrate(dsn)

    def test_catchup_revision_replay_and_interrupted_transfer(self):
        for key, book in [("customer_hourly", customer_workbook), ("market_price_volume", market_workbook),
                          ("retail_contracts_2026", contract_2026_workbook),
                          ("retail_contracts_2027", contract_2027_workbook)]:
            result = store.commit_batch(self.cloud, parse_dataset(key, book(), "test.xlsx"))
            store.record_checks(self.cloud, [result], None)
        with psycopg.connect(self.cloud) as conn:
            conn.execute("""
                INSERT INTO upstream_data.weather_batches
                    (market,product,source_version,acquired_at,location_sha256,state,row_count,rows_gzip)
                VALUES ('hainan','forecasts','a',now(),repeat('0',64),'{}',1,decode('00ff','hex'))
            """)
            conn.execute("SELECT nextval('upstream_data.sync_batches_id_seq')")
        self.assertEqual(cloud_sync.replicate(self.cloud, self.mac),
                         dict(sync_batches=4, sync_checks=4, weather_batches=1))
        self.assertEqual(store.snapshot(self.mac), store.snapshot(self.cloud))
        changed = customer_workbook([[datetime(2026, 1, 5), 24, *([1] * 24)]])
        store.commit_batch(self.cloud, parse_dataset("customer_hourly", changed, "next.xlsx"))
        store.record_checks(self.cloud, [dict(dataset="customer_hourly", status="failed")], None)
        before = store.snapshot(self.mac)
        original = cloud_sync._copy

        def interrupted(source, target, table, ids):
            if table == "customer_hourly":
                raise ConnectionError
            original(source, target, table, ids)

        with patch.object(cloud_sync, "_copy", interrupted), self.assertRaises(ConnectionError):
            cloud_sync.replicate(self.cloud, self.mac)
        self.assertEqual(store.snapshot(self.mac), before)
        with psycopg.connect(self.mac) as conn:
            self.assertEqual(conn.execute("SELECT last_value FROM upstream_data.sync_batches_id_seq").fetchone(), (4,))
        self.assertEqual(cloud_sync.replicate(self.cloud, self.mac)["sync_batches"], 1)
        self.assertEqual(store.snapshot(self.mac), store.snapshot(self.cloud))
        store.restore_batch(self.cloud, "customer_hourly", 1)
        # Restoring a receipt changes the active snapshot without a new history row.
        with patch.object(cloud_sync, "_receipt_ids", side_effect=AssertionError("历史未变，不应传输全部编号")):
            self.assertFalse(any(cloud_sync.replicate(self.cloud, self.mac).values()))
            self.assertEqual(store.snapshot(self.mac), store.snapshot(self.cloud))
            self.assertFalse(any(cloud_sync.replicate(self.cloud, self.mac).values()))
        with psycopg.connect(self.mac) as conn:
            self.assertEqual(bytes(conn.execute("SELECT rows_gzip FROM upstream_data.weather_batches").fetchone()[0]),
                             bytes.fromhex("00ff"))

    def test_same_check_id_with_changed_outcome_rejects_even_a_larger_history(self):
        check = {"dataset": "customer_hourly", "status": "failed"}
        store.record_checks(self.cloud, [check], None)
        cloud_sync.replicate(self.cloud, self.mac)
        with psycopg.connect(self.cloud) as conn:
            conn.execute("UPDATE upstream_data.sync_checks SET status='no_data'")
        store.record_checks(self.cloud, [check], None)
        with self.assertRaisesRegex(ValueError, "sync_checks.*冲突"):
            cloud_sync.replicate(self.cloud, self.mac)
        with psycopg.connect(self.mac) as conn:
            self.assertEqual(conn.execute("SELECT status FROM upstream_data.sync_checks").fetchall(), [("failed",)])

    def test_newer_cloud_commit_waits_for_the_next_poll(self):
        check = {"dataset": "customer_hourly", "status": "failed"}
        store.record_checks(self.cloud, [check], None)
        receipt_ids = cloud_sync._receipt_ids

        def concurrent_check(conn, table):
            if conn.info.dbname == conninfo_to_dict(self.cloud)["dbname"]:
                store.record_checks(self.cloud, [check], None)
            return receipt_ids(conn, table)

        with patch.object(cloud_sync, "_receipt_ids", concurrent_check):
            self.assertEqual(cloud_sync.replicate(self.cloud, self.mac)["sync_checks"], 1)
        self.assertEqual(cloud_sync.replicate(self.cloud, self.mac)["sync_checks"], 1)

    def test_same_model_run_does_not_identify_a_market_or_hide_a_late_id(self):
        cloud = make_conninfo(self.cloud, options="-c TimeZone=Asia/Shanghai")
        mac = make_conninfo(self.mac, options="-c TimeZone=UTC")
        for batch_id in (2, 1):
            with psycopg.connect(cloud) as conn:
                conn.execute("""
                    INSERT INTO upstream_data.weather_batches
                        (id,market,product,source_version,acquired_at,location_sha256,state,row_count,rows_gzip)
                    OVERRIDING SYSTEM VALUE
                    VALUES (%s,'hainan','forecasts',%s,now(),repeat('0',64),'{}',1,decode('00ff','hex'))
                """, (batch_id, f"gfs-{batch_id}"))
            self.assertEqual(cloud_sync.replicate(cloud, mac)["weather_batches"], 1)
        self.assertFalse(any(cloud_sync.replicate(cloud, mac).values()))
        with psycopg.connect(cloud) as conn:
            conn.execute("UPDATE upstream_data.weather_batches SET market='guangdong' WHERE id=2")
        with self.assertRaisesRegex(ValueError, "weather_batches.*冲突"):
            cloud_sync.replicate(cloud, mac)
        with psycopg.connect(mac) as conn:
            rows = conn.execute("SELECT id,market FROM upstream_data.weather_batches ORDER BY id").fetchall()
            self.assertEqual(rows, [(1, "hainan"), (2, "hainan")])

    def test_ledger_receipt_includes_day_even_for_the_same_customer_curves(self):
        with psycopg.connect(self.cloud) as conn:
            conn.execute("""
                INSERT INTO upstream_data.sync_batches(dataset,endpoint,fetched_at,source_filename,raw_sha256,
                    content_sha256,row_count,date_from,date_to,payload)
                VALUES ('user_hourly','test',now(),'parts.json',repeat('a',64),repeat('b',64),1,
                        '2026-12-21','2026-12-21','[]')
            """)
        cloud_sync.replicate(self.cloud, self.mac)
        with psycopg.connect(self.cloud) as conn:
            conn.execute("UPDATE upstream_data.sync_batches SET date_from=date_from+1, date_to=date_to+1")
        with self.assertRaisesRegex(ValueError, "sync_batches.*冲突"):
            cloud_sync.replicate(self.cloud, self.mac)

    def test_ledger_receipts_distinguish_upstream_failure_arrival_and_unchanged_poll(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(cloud_sync, "STATUS", root / "status.json"))
        self.enterContext(patch.object(primary, "DIRECTORY", root))
        self.enterContext(patch.object(primary, "local_business", return_value=True))
        self.enterContext(patch.object(primary, "connection", return_value=self.cloud))
        self.enterContext(patch.object(cloud_sync, "local_connection", return_value=self.mac))
        with psycopg.connect(self.cloud) as conn:
            conn.execute("""
                INSERT INTO upstream_data.sync_batches(dataset,endpoint,fetched_at,source_filename,raw_sha256,
                     content_sha256,row_count,date_from,date_to,payload)
                SELECT 'user_hourly','test',now() - interval '5 minutes','parts.json',repeat('a',64),
                       repeat('b',64),1,d,d,'[]'
                FROM generate_series('2026-12-23'::date,'2026-12-24'::date,'1 day') d
            """)
        store.record_checks(self.cloud, [dict(dataset="user_hourly", status="failed")], None)
        self.assertEqual(cloud_sync.pull()["sync_batches"], 2)
        first = cloud_sync.status()
        self.assertFalse(first["failed"])
        self.assertEqual(first["hainan_ledger"]["status"], "failed")
        arrivals = first["ledger_arrivals"]
        self.assertEqual([r["date"] for r in arrivals], ["2026-12-23", "2026-12-24"])
        for item in arrivals:
            self.assertEqual(item["received_at"], first["received_at"])
            self.assertLess(datetime.fromisoformat(item["fetched_at"]), datetime.fromisoformat(item["received_at"]))
        self.assertFalse(any(cloud_sync.pull().values()))
        self.assertEqual(cloud_sync.status()["ledger_arrivals"], arrivals)
        with patch.object(cloud_sync, "replicate", side_effect=ConnectionError), self.assertRaises(RuntimeError):
            cloud_sync.pull()
        self.assertTrue(cloud_sync.status()["failed"])
        self.assertEqual(cloud_sync.status()["ledger_arrivals"], arrivals)
        # Losing the local evidence must not give existing batches a new arrival time.
        cloud_sync.STATUS.unlink()
        cloud_sync.pull()
        self.assertEqual(cloud_sync.status()["ledger_arrivals"], [])

    def test_older_ledger_correction_does_not_erase_other_dates(self):
        for day, value in (("2026-12-21", 1), ("2026-12-22", 2), ("2026-12-21", 3)):
            with psycopg.connect(self.cloud) as conn:
                conn.execute("SET LOCAL search_path TO upstream_data, pg_catalog")
                batch = conn.execute("""
                    INSERT INTO sync_batches(dataset,endpoint,fetched_at,source_filename,raw_sha256,
                        content_sha256,row_count,date_from,date_to,payload)
                    VALUES ('user_hourly','test',now(),'test',repeat('a',64),repeat(%s,64),1,%s,%s,'[]')
                    RETURNING id
                """, (str(value), day, day)).fetchone()[0]
                conn.execute("DELETE FROM user_hourly WHERE observed_date=%s", (day,))
                conn.execute("""
                    INSERT INTO user_hourly(observed_date,user_code,user_name,total_mwh,hours_mwh,batch_id)
                    VALUES (%s,'u','test',%s,array_fill(%s::numeric,ARRAY[24]),%s)
                """, (day, value * 24, value, batch))
            cloud_sync.replicate(self.cloud, self.mac)
        with psycopg.connect(self.cloud) as conn:
            conn.execute("DELETE FROM upstream_data.user_hourly WHERE batch_id=3")
        with self.assertRaisesRegex(ValueError, "当前批次缺失"):
            cloud_sync.replicate(self.cloud, self.mac)
        with psycopg.connect(self.mac) as conn:
            rows = conn.execute("SELECT batch_id FROM upstream_data.user_hourly ORDER BY observed_date").fetchall()
            self.assertEqual(rows, [(3,), (2,)])


class LocalRouting(TestCase):
    def test_relay_keeps_shared_pull_and_limits_local_weather_to_active_markets(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(cloud_sync, "ROOT", root))
        self.enterContext(patch.object(cloud_sync, "runtime"))
        self.enterContext(patch.object(cloud_sync, "data_sync_lock"))
        self.enterContext(patch.object(cloud_sync, "local_connection", return_value="relay"))
        schedule = update_data.forecast_schedule
        settings = schedule.enable(root, {"hainan": ["海南零售"]})
        schedule._write_settings(root, dict(settings, sync_configured_only=True))
        with patch.object(cloud_sync, "pull") as pull, patch.object(weather_publish, "refresh") as refresh:
            cloud_sync.main()
        pull.assert_called_once_with()
        self.assertTrue(all(c.args[0] == root and c.kwargs == {"relay": "relay"} for c in refresh.call_args_list))
        self.assertEqual([c.args[1:] for c in refresh.call_args_list],
                         [("hainan", "observations"), ("hainan", "forecasts")])

    def test_one_failed_weather_publication_does_not_block_other_products(self):
        self.enterContext(patch.object(cloud_sync, "ROOT", Path(self.enterContext(TemporaryDirectory()))))
        self.enterContext(patch.object(cloud_sync, "runtime"))
        self.enterContext(patch.object(cloud_sync, "pull", return_value={}))
        self.enterContext(patch.object(cloud_sync, "data_sync_lock"))
        self.enterContext(patch.object(cloud_sync, "local_connection", return_value="relay"))
        refresh = self.enterContext(patch.object(weather_publish, "refresh", side_effect=[OSError(), None, None, None]))
        with self.assertRaises(ExceptionGroup) as error:
            cloud_sync.main()
        self.assertEqual(len(error.exception.exceptions), 1)
        self.assertEqual({c.args[1:] for c in refresh.call_args_list},
                         {(m, p) for m in ("guangdong", "hainan") for p in ("observations", "forecasts")})

    def test_offline_local_writer_and_failed_refresh_keep_last_receive(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(primary, "CONFIG", dict(business_database="gridline_business")))
        self.enterContext(patch.object(primary, "DIRECTORY", root))
        self.enterContext(patch.object(cloud_sync, "STATUS", root / "status.json"))
        self.enterContext(patch.object(local_db, "development_connection", return_value="port=36050 dbname=workbench"))
        cloud_sync.save_status({"received_at": "prior", "failed": False})
        with patch.object(primary, "connection", side_effect=ConnectionError) as remote:
            target = conninfo_to_dict(local_db.local_connection())
            self.assertEqual((target["port"], target["dbname"]), ("36050", "gridline_business"))
            remote.assert_not_called()
            with self.assertRaisesRegex(RuntimeError, "保留本机数据"):
                cloud_sync.pull()
            self.assertEqual(cloud_sync.status(), {"received_at": "prior", "failed": True})
            cloud_sync.STATUS.write_text("null")
            with self.assertRaisesRegex(RuntimeError, "保留本机数据"):
                cloud_sync.pull()
            self.assertEqual(cloud_sync.status(), {"received_at": None, "failed": True})
        with patch.object(primary, "run", side_effect=RuntimeError), patch.object(cloud_sync, "pull") as pull:
            with self.assertRaises(RuntimeError):
                update_data.sync_upstream()
            pull.assert_called_once()
