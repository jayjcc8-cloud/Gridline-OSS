"""One scheduled acquisition, independent of the workbench, Mac and local archives."""

import argparse
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
from time import sleep

from psycopg.conninfo import make_conninfo

from .markets import weather_sync
from .markets.registry import MARKETS
from .runtime import exclusive_lock
from .upstream import ledger
from .upstream.client import UpstreamClient, UpstreamError, parse_target
from .upstream.datasets import DatasetFormatError
from .upstream.platform import JOBS, LOCAL, refresh
from .upstream.store import record_checks
from .upstream.sync import sync_all


def collect_upstream(dsn, data, client, *, manual, started=None):
    # Classify the 10:45 timer before waiting for a concurrent manual refresh.
    started = (started or datetime.now(LOCAL)).astimezone(LOCAL)
    load_only = not manual and started.hour == 10 and started.minute >= 45
    results = []
    with exclusive_lock(data / "upstream.lock"):
        summary_id = summary_stamp = None
        # The timer sets the cadence. Measuring an hour from completion would
        # skip the next run whenever the previous job took time to finish.
        minimum_age = timedelta(minutes=30) if manual else timedelta(0)
        for job in JOBS:
            if load_only and job.action != "hour-data":
                continue
            if results:
                sleep(3)
            try:
                stamp = refresh(client, job, minimum_age=minimum_age)
            except UpstreamError as error:
                print(job.name, str(error)[:120])
                stamp = None
                batch = [dict(dataset=key, status="failed") for key in job.datasets]
            else:
                print(job.action, "平台完成时间", stamp.isoformat(), flush=True)
                batch = sync_all(dsn, client=client, only=job.datasets, root=data / "upstream/originals")
            record_checks(dsn, batch, stamp)
            results.extend(batch)
            if job.action == "hour-data":
                summary_id, summary_stamp = batch[0].get("batch_id"), stamp
        # The additional load slot need not wait for prices and contracts.
        # All ledger dates use this one validated summary, without retriggering it.
        item = dict(dataset=ledger.LEDGER.key, status="failed")
        if summary_id is not None:
            try:
                item = ledger.collect(dsn, client, data / "upstream/originals/ledger", summary_id,
                                      catch_up=load_only)
            except (UpstreamError, DatasetFormatError) as error:
                print("客户逐户分时", str(error)[:160], flush=True)
        record_checks(dsn, [item], summary_stamp)
        results.append(item)
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", choices=("upstream", "refresh", "weather"))
    source = parser.parse_args().source
    secrets = Path(os.environ["CREDENTIALS_DIRECTORY"])
    data = Path(os.environ["STATE_DIRECTORY"])
    dsn = make_conninfo(host="127.0.0.1", port=55440, dbname="workbench", user="gridline_fetch",
                         password=(secrets / "password").read_text(encoding="utf-8").strip(), connect_timeout=5,
                         application_name="gridline-collector")
    failed = False
    if source in ("upstream", "refresh"):
        # systemd grants the service access via a private credential mount and ACL.
        client = UpstreamClient(parse_target((secrets / "auth").read_text(encoding="utf-8")))
        results = collect_upstream(dsn, data, client, manual=source == "refresh")
        for item in results:
            detail = "请检查认证、网络或隔离区" if item["status"] == "failed" else item.get("rows", "")
            print(item["dataset"], item["status"], detail)
            failed |= item["status"] == "failed"
    else:
        for market, spec in MARKETS.items():
            if not spec.weather:
                continue
            for product in ("observations", "forecasts"):
                try:
                    cities = weather_sync.cities_from(Path("locations") / f"{market}.csv.gz")
                    initial = json.loads((Path("locations") / f"{market}.json").read_text(encoding="utf-8"))
                    print(market, product, weather_sync.collect(dsn, market, product, cities, initial))
                except Exception as error:
                    print(market, product, type(error).__name__, str(error)[:240])
                    failed = True
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
