"""Prepare a recoverable export bundle, then append it to the running database."""

import csv
import gzip
import hashlib
import json
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb

from ..weather_publish import recover_if_pending
from . import store
from .build_exports import parse_workbook, sha256_file, update


def _retain(root, pending, original):
    """Publish a validated original once, including after an interrupted database commit."""
    files = root / "settlements/files"
    name, digest = original["name"], original["sha256"]
    if Path(name).name != name or files.resolve() != root.resolve() / "settlements/files":
        raise ValueError("广东分时原件路径无效")
    source = pending / "settlements/files" / name
    destination = files / name
    store._verify_digest(source, digest)
    try:
        os.link(source, destination)
    except FileExistsError:
        if destination.is_symlink() or not destination.is_file():
            raise ValueError("广东原件不能覆盖链接或目录") from None
        store._verify_digest(destination, digest)


def publish(root, pending, dsn):
    plan = json.loads((pending / "plan.json").read_text(encoding="utf-8"))
    with psycopg.connect(dsn) as conn:
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext('gd_settlement.archive_import'))"
        )
        conn.execute("SET LOCAL search_path TO gd_settlement, pg_catalog")
        sid = conn.execute(
            "SELECT snapshot_id FROM settlement_batches ORDER BY revision DESC LIMIT 1"
        ).fetchone()[0]
        if sid not in (plan["before"], plan["after"]):
            raise ValueError("结算数据库已发生其他修订，请核对待发布批次")
        if "original" in plan:
            _retain(root, pending, plan["original"])
        # Each replacement is atomic. Retain the complete bundle until commit so a retry
        # can finish publishing both archive and database after an interruption.
        for name in plan["paths"]:
            destination = root / name
            temp = pending / "publishing"
            temp.unlink(missing_ok=True)
            if name == "数据库导出清单.json":
                # Weather can publish between a failed settlement import and its retry.
                # Replace only the entries for files carried by this settlement bundle.
                current = json.loads(destination.read_text(encoding="utf-8"))
                staged = json.loads((pending / name).read_text(encoding="utf-8"))
                changed = {e["文件"]: e for e in staged["数据表"] if e["文件"] in plan["paths"]}
                current["数据表"] = [changed.get(e["文件"], e) for e in current["数据表"]]
                current["导出时间"] = staged["导出时间"]
                temp.write_text(json.dumps(current, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
            else:
                os.link(pending / name, temp)
            temp.replace(destination)
        if sid == plan["after"]:
            return
        entries = json.loads((root / "数据库导出清单.json").read_text(encoding="utf-8"))["数据表"]
        by_path = {e["文件"]: e for e in entries}
        exports = {t: by_path[f"settlements/database/{t}.csv.gz"] for t in store.TABLES}
        manifest = json.loads((root / "资料保留清单.json").read_text(encoding="utf-8"))
        sources = store._sources(root, exports["source_files"], manifest)
        for table, entry in exports.items():
            staging = sql.Identifier("stage_" + table)
            target = sql.Identifier(table)
            conn.execute(
                sql.SQL("CREATE TEMP TABLE {} (LIKE {}) ON COMMIT DROP").format(
                    staging, target
                )
            )
            store._verify_csv(root, "stage_" + table, entry, conn)
            if table == "semantics_confirmations":
                conn.execute("""UPDATE semantics_confirmations t SET status=s.status,superseded_by=s.superseded_by
                                FROM stage_semantics_confirmations s WHERE t.confirmation_id=s.confirmation_id
                                AND t.status<>s.status""")
            if table in ("settlement_curve_versions", "settlement_day_versions"):
                # A correction revision closes the prior effective interval. The
                # replacement row has a new primary key and is inserted below.
                conn.execute(
                    sql.SQL("""
                        UPDATE {} t SET next_revision = s.next_revision
                        FROM {} s
                        WHERE t.reading_date = s.reading_date
                          AND t.electricity_user_code = s.electricity_user_code
                          AND t.first_revision = s.first_revision
                          AND t.next_revision IS DISTINCT FROM s.next_revision
                    """).format(target, staging)
                )
            conn.execute(
                sql.SQL(
                    "INSERT INTO {} SELECT * FROM {} ON CONFLICT DO NOTHING"
                ).format(target, staging)
            )
            if (
                conn.execute(
                    sql.SQL("SELECT count(*) FROM {}").format(target)
                ).fetchone()[0]
                != entry["行数"]
            ):
                raise ValueError(f"{table} 导入行数不一致")
        store._check_versions(conn)
        conn.cursor().executemany(
            "INSERT INTO retained_files VALUES(%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
            sources,
        )
        profile = by_path["users/database/user_profiles.csv.gz"]
        store._verify_csv(root, "user_profiles", profile, None)
        with gzip.open(root / profile["文件"], "rt", encoding="utf-8") as f:
            names = [
                (r["snapshot_id"], r["electricity_user_code"], r["company_name"])
                for r in csv.DictReader(f)
                if r["snapshot_id"] == plan["after"]
            ]
        conn.cursor().executemany(
            "INSERT INTO settlement_user_names VALUES(%s,%s,%s)", names
        )
        conn.execute(
            "UPDATE user_name_import SET source_sha256=%s", (profile["解压后SHA256"],)
        )
        fingerprint = hashlib.sha256(
            json.dumps([exports, sorted(sources)], sort_keys=True).encode()
        ).hexdigest()
        conn.execute(
            "UPDATE archive_import SET fingerprint=%s,exports=%s",
            (fingerprint, Jsonb(exports)),
        )


def _manual_file(root, workbook, registered, digest):
    """Validate only the explicitly supplied export. Other incoming files stay untouched."""
    relative = "settlements/files/" + workbook.name
    dest = root / relative
    if not dest.parent.is_dir() or dest.parent.resolve() != root.resolve() / "settlements/files":
        raise ValueError("请核对广东分时原件保留目录")
    if dest.is_symlink() or (dest.exists() and (not dest.is_file() or sha256_file(dest) != digest)):
        raise ValueError("保留目录已有不同内容的同名文件，不能覆盖，请核对原件")
    if relative in registered and registered[relative] != digest:
        raise ValueError("同名原件已登记其他内容，请核对原件")
    for name, sha in registered.items():
        if digest == sha:
            store._verify_digest(store._under(root.resolve(), name), sha)
            return []
    return [(None, workbook, digest)]


def _directory_files(root, registered):
    inputs = []
    for file in (root / "settlements/files").glob("*.xlsx"):
        if file.name.startswith("~$"):
            continue
        digest = sha256_file(file)
        expected = registered.get(file.relative_to(root).as_posix())
        if expected and digest != expected:
            raise ValueError(f"已登记原件被修改：{file.name}")
        if digest not in registered.values():
            _, rows = parse_workbook(file)
            inputs.append((min(r["date"] for r in rows), file, digest))
    return inputs


def _confirmed_revision(dsn, manifest):
    revisions = store.get_catalog(dsn)["revisions"]
    if not revisions or revisions[0]["snapshot_id"] != manifest["current_snapshot"]:
        raise ValueError("广东原件登记与当前数据库修订不一致，请核对保留清单和本机业务库")
    return revisions[0]


def sync(root, dsn, *, workbook=None):
    if workbook is not None:
        workbook = Path(workbook).expanduser()
        if (not workbook.is_file() or workbook.is_symlink() or workbook.suffix != ".xlsx"
                or workbook.name.startswith("~$")):
            raise ValueError("请提供手工导出的广东分时 .xlsx 原件")
        selected = sha256_file(workbook)
    # Both updates replace the same export index. Recover weather before advancing settlement.
    recover_if_pending(root / "weather")
    pending = root / ".pending-settlement"
    resumed = pending.exists()
    if resumed:
        if workbook is not None:
            plan = json.loads((pending / "plan.json").read_text(encoding="utf-8"))
            if plan.get("original", {}).get("sha256") != selected:
                raise ValueError("存在其他待恢复的结算批次，请先复核原批次")
        publish(root, pending, dsn)
        shutil.rmtree(pending)
    manifest = json.loads((root / "资料保留清单.json").read_text(encoding="utf-8"))
    registered = {
        e["file"]["path"]: e["file"]["sha256"] for e in manifest["settlement_files"]
    }
    registered.update(
        {
            e["path"]: e["sha256"]
            for e in manifest.get("additional_retained_input_files", [])
        }
    )
    if workbook is None:
        inputs = _directory_files(root, registered)
    else:
        inputs = _manual_file(root, workbook, registered, selected)
        current = _confirmed_revision(dsn, manifest)
        receipt = {"status": "recovered" if resumed else "duplicate", "sha256": selected}
    for _, file, digest in sorted(inputs):
        if digest in registered.values():
            continue
        with TemporaryDirectory(dir=root) as temp:
            staged = Path(temp) / "bundle"
            paths = [f"settlements/database/{t}.csv.gz" for t in store.TABLES] + [
                "users/database/user_profiles.csv.gz",
                "资料保留清单.json",
                "数据库导出清单.json",
            ]
            for name in paths:
                dest = staged / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(root / name, dest)
            if workbook is None:
                result = update(staged, file)
            else:
                # Parse the private copy. An invalid file must never become input
                # to a later directory scan, even on a failed import or retry.
                relative = Path("settlements/files") / file.name
                source = staged / relative
                source.parent.mkdir(parents=True)
                with file.open("rb") as inp, source.open("xb") as out:
                    shutil.copyfileobj(inp, out)
                source.chmod(0o600)
                store._verify_digest(source, digest)
                store._workbook_header(source)
                result = update(staged, source, retained_path=root.resolve() / relative)
            plan = {"paths": paths, "before": manifest["current_snapshot"], "after": result["snapshot_id"]}
            if workbook is not None:
                plan["original"] = {"name": file.name, "sha256": digest}
            (staged / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
            staged.rename(pending)
        publish(root, pending, dsn)
        shutil.rmtree(pending)
        manifest["current_snapshot"] = result["snapshot_id"]
        registered[f"settlements/files/{file.name}"] = digest
        if workbook is not None:
            current = _confirmed_revision(dsn, manifest)
            receipt["status"] = "imported"
            for key in ("added_user_days", "corrected_user_days", "unchanged_user_days"):
                receipt[key] = result[key]
        print(file.name, result["revision"], result["reading_date"], flush=True)
    if workbook is None:
        return store.get_catalog(dsn)["latest_date"]
    return {**receipt, "revision": current["revision"], "through": current["date_to"]}
