"""Read-only publication gate for new scheduled Hainan forecasts."""

from datetime import date, timedelta
import json

import psycopg

from . import LOCAL
from .weather_archive import file_identity, timestamp
from .weather_publish import PENDING


def _check_receipts(root, latest, now):
    # Old receipts can lack individual IDs. Only the two current vintages need
    # exact receipts, and either can be in the middle of a replayed batch.
    missing = {row[0]: row for row in latest.values()}
    for path in sorted((root / "acquisitions").glob("weather-*/receipt.json"), reverse=True):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(record, dict) or not isinstance(record.get("batches"), list):
            continue
        for item in record["batches"]:
            if not isinstance(item, dict) or type(item.get("id")) is not int or item["id"] not in missing:
                continue
            batch_id, product, version, acquired, _ = missing[item["id"]]
            if (record["products"] != [f"weather_{product}.csv.gz"] or item["source_version"] != version
                    or timestamp(item["acquired_at"]) != acquired
                    or not acquired <= timestamp(record["received_at"]) <= now):
                raise ValueError
            del missing[batch_id]
        if not missing:
            return
    raise ValueError


def require_published(conn, root, now) -> dict:
    """Check publication at run time. The model separately enforces its frozen weather cutoff."""
    try:
        path = root / "sync-state.json"
        before = file_identity(path)
        if now.utcoffset() is None or (root / PENDING).exists():
            raise ValueError
        state = json.loads(path.read_text(encoding="utf-8"))
        rows = conn.execute("""
            SELECT id, product, source_version, acquired_at, state ->> product
            FROM upstream_data.weather_batches WHERE market='hainan'
        """).fetchall()
        yesterday = now.astimezone(LOCAL).date() - timedelta(days=1)
        latest = {}
        for product in ("observations", "forecasts"):
            batches = [r for r in rows if r[1] == product]
            published = state[product + "_published_ids"]
            # Sequence numbers can commit out of order. A high-water mark cannot prove completeness.
            if (not batches or not isinstance(published, list) or any(type(i) is not int for i in published)
                    or sorted(published) != sorted(r[0] for r in batches)
                    or state[product + "_batch_id"] != max(published)):
                raise ValueError
            parse = date.fromisoformat if product == "observations" else timestamp
            row = max(batches, key=lambda r: (parse(r[4]), r[3], r[0]))
            vintage = parse(row[4])
            _, _, version, acquired, _ = row
            if parse(state[product]) != vintage or not version or acquired > now:
                raise ValueError
            # Match weather_sync.acquire and its previous-complete-run fallback.
            if product == "observations":
                if vintage != yesterday or vintage >= acquired.astimezone(LOCAL).date():
                    raise ValueError
            elif vintage > acquired or vintage.astimezone(LOCAL).date() < yesterday:
                raise ValueError
            archive = root / "database" / f"weather_{product}.csv.gz"
            if not archive.is_file() or not archive.stat().st_size:
                raise ValueError
            latest[product] = row
        _check_receipts(root, latest, now)
        if (root / PENDING).exists() or file_identity(path) != before:
            raise ValueError
        return {product: row[0] for product, row in latest.items()}
    except (psycopg.Error, OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
        raise ValueError("海南气象批次或本机发布回执未通过核验") from None
