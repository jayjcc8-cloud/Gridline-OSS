"""Register newly retained daily workbooks and publish the append-only revisions."""

from collections import Counter
from datetime import date, datetime, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

import psycopg
from .. import LOCAL
from . import store, workbook


def ranges(days):
    result = []
    for day in sorted(set(days)):
        if result and date.fromisoformat(result[-1][1]) + timedelta(days=1) == day:
            result[-1][1] = day.isoformat()
        else:
            result.append([day.isoformat(), day.isoformat()])
    return {"count": len(set(days)), "ranges": result}


def _resume_manifest(path, dsn):
    """Finish a previous database commit before considering newly arrived workbooks."""
    manifest = json.loads(path.read_text(encoding="utf-8"))
    entries = manifest["entries"]
    with psycopg.connect(dsn) as conn:
        if not conn.execute("SELECT to_regclass('hn_settlement.archive_import')").fetchone()[0]:
            return manifest
        saved = conn.execute("""
            SELECT manifest FROM hn_settlement.archive_import
            WHERE jsonb_array_length(manifest->'entries') > %s
        """, (len(entries),)).fetchone()
    if not saved:
        return manifest
    (committed,) = saved
    if committed["entries"][:len(entries)] != entries:
        raise ValueError("磁盘清单与已提交海南归档的前缀不符，请核对修订依据")
    root = path.parent.resolve()
    for entry in committed["entries"][len(entries):]:
        file = (root / entry["archive_path"]).resolve()
        if (not file.is_relative_to(root) or not file.is_file()
                or sha256(file.read_bytes()).hexdigest() != entry["sha256"]):
            raise ValueError(f"无法恢复已提交清单，请核对原件：{entry['archive_path']}")
    with TemporaryDirectory(dir=root) as tmp:
        recovered = Path(tmp) / path.name
        recovered.write_text(json.dumps(committed, ensure_ascii=False, indent=2), encoding="utf-8")
        recovered.replace(path)
    return committed


def sync(root, dsn):
    path = root / "原件清单.json"
    manifest = _resume_manifest(path, dsn)
    entries = manifest["entries"]
    registered = {e["archive_path"]: e["sha256"] for e in entries}
    known = set(registered.values())
    additions = []
    received_at = None
    for file in sorted((root / "daily-exports").rglob("*")):
        if file.suffix.lower() not in (".xls", ".xlsx") or file.name.startswith("~$"):
            continue
        relative = file.relative_to(root).as_posix()
        content = file.read_bytes()
        digest = sha256(content).hexdigest()
        if relative in registered and registered[relative] != digest:
            raise ValueError(f"已登记原件被修改：{file.name}")
        if digest in known:
            continue
        sheet = "电力用户日分时电量"
        rows = list(
            workbook.readings(content, file.suffix.lower(), sheet, decimal=True)
        )
        days = {r["reading_date"] for r in rows}
        if len(days) != 1:
            raise ValueError(f"逐日原件日期不唯一：{file.name}")
        (day,) = days
        users = {r["user_code"] for r in rows}
        with workbook._sheet_rows(content, file.suffix.lower(), sheet) as source:
            header = next(source)
            confirm = header.index("确认时间")
            confirmed = sum(bool(r[confirm]) for r in source if len(r) > confirm)
        complete = sum(None not in r["hours"] for r in rows)
        if received_at is None:
            received_at = datetime.now(LOCAL).replace(microsecond=0)
        entry = dict(
            source_paths=[Path(os.path.relpath(file, manifest["source_root"])).as_posix()],
            archive_path=relative,
            sha256=digest,
            bytes=len(content),
            kind="daily-export",
            primary_sheet=sheet,
            sheets=[dict(name=sheet, rows=len(rows) + 1, columns=len(header))],
            dates=[[day.isoformat(), day.isoformat()]],
            date_count=1,
            user_codes=len(users),
            batch_ids=len({r["batch"] for r in rows}),
            confirmation_status=dict(Counter(r["status"] for r in rows)),
            quality=dict(
                rows=len(rows),
                complete_24_rows=complete,
                extra_rows_with_repeated_key=0,
            ),
            available_at=received_at.isoformat(),
            availability_basis="本机首次发现并归档时间",
        )
        additions.append((day, entry, users, confirmed))
        known.add(digest)
    if additions:
        latest = max(end for e in entries for _, end in e["dates"])
        with psycopg.connect(dsn) as conn:
            users = {
                r[0]
                for r in conn.execute(
                    "SELECT DISTINCT user_code FROM hn_settlement.meter_day_versions"
                )
            }
        for day, entry, new_users, confirmed in sorted(
            additions, key=lambda item: item[0]
        ):
            if day.isoformat() <= latest:
                raise ValueError(f"{day} 与历史日期重叠，请核对修订依据")
            latest = day.isoformat()
            month = manifest["coverage"].setdefault(
                latest[:7],
                {
                    k: ranges([])
                    for k in ("dates", "daily_export_dates", "monthly_detail_dates")
                },
            )
            for k in ("dates", "daily_export_dates"):
                days = [
                    date.fromisoformat(first) + timedelta(days=i)
                    for first, last in month[k]["ranges"]
                    for i in range(
                        (date.fromisoformat(last) - date.fromisoformat(first)).days + 1
                    )
                ]
                month[k] = ranges([*days, day])
            counts = manifest["counts"]
            for k in ("source_workbooks", "unique_sha256", "unique_settlement_dates"):
                counts[k] += 1
            for k in ("original_bytes", "archived_original_bytes"):
                counts[k] += entry["bytes"]
            counts["file_kinds"]["daily-export"] += 1
            users.update(new_users)
            counts["distinct_user_codes_in_originals"] = len(users)
            for k, n in entry["quality"].items():
                manifest["quality_all_files"][k] += n
            manifest["quality_all_files"]["rows_with_confirmation_time"] += confirmed
            for k, n in entry["confirmation_status"].items():
                statuses = manifest["confirmation_status_all_files"]
                statuses[k] = statuses.get(k, 0) + n
            entries.append(entry)
        manifest["archived_on"] = date.today().isoformat()
        with TemporaryDirectory(dir=root) as tmp:
            stage = Path(tmp)
            for _, entry, _, _ in additions:
                target = stage / entry["archive_path"]
                target.parent.mkdir(parents=True, exist_ok=True)
                target.hardlink_to(root / entry["archive_path"])
            (stage / path.name).write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2)
            , encoding="utf-8")
            store.import_archive(dsn, stage)
            (stage / path.name).replace(path)
    else:
        store.import_archive(dsn, root)
    return store.get_catalog(dsn)["latest_date"]
