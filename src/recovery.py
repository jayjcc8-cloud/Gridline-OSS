"""Create and exercise local recovery points without replacing any running database."""

import argparse
from collections import Counter
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from . import primary
from .local_db import development_connection, local_connection
from .modeling.forward_audit import audit
from .recovery_files import copy_business_files, frozen_files, inventory, verify_references
from .runtime import ROOT, check_write_paths, runtime, windows_install
from .versions import backend_version, fingerprint
from .forecast import inputs as business_inputs


def _directory(root, name):
    check_write_paths(root)
    path = root / ".local" / name
    if path.resolve() != path:
        raise ValueError("恢复目录不能是符号链接")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def _postgres(*command, **streams):
    if windows_install():
        from . import windows_db
        return windows_db.utility(*command, **streams)
    subprocess.run(runtime.compose("exec", "-T", "db", *command), cwd=ROOT, check=True, **streams)


def table_manifest(connection):
    """Order-independent, duplicate-sensitive comparison including tables created on first use."""
    connection.execute("SET LOCAL TIME ZONE 'UTC'")
    names = connection.execute("""
        SELECT ns.nspname, t.relname,
               jsonb_agg(jsonb_build_array(a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull)
                         ORDER BY a.attnum)
        FROM pg_class t JOIN pg_namespace ns ON ns.oid = t.relnamespace
        JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum > 0 AND NOT a.attisdropped
        WHERE t.relkind IN ('r', 'p') AND ns.nspname !~ '^pg_' AND ns.nspname <> 'information_schema'
        GROUP BY ns.nspname, t.relname ORDER BY 1, 2
    """).fetchall()
    result = {}
    for schema, table, columns in names:
        query = sql.SQL("""
            COPY (SELECT sha256(convert_to(to_jsonb(t)::text, 'UTF8')) FROM {} AS t ORDER BY 1)
            TO STDOUT (FORMAT BINARY)
        """).format(sql.Identifier(schema, table))
        digest = hashlib.sha256()
        with connection.cursor() as cursor:
            with cursor.copy(query) as rows:
                for block in rows:
                    digest.update(block)
            result[f"{schema}.{table}"] = {
                "rows": cursor.rowcount, "sha256": digest.hexdigest(), "columns": columns,
            }
    return result


def capture(root, dsn, payload, *, backup=False):
    """Only private recovery points include daily reports and sealed inference files."""
    check_write_paths(root)
    files = payload / "files"
    files.mkdir(parents=True)
    # Export and audit exactly the same database snapshot. After copying, release file
    # writers before the expensive table audit. Later commits belong to the next point.
    with psycopg.connect(dsn) as connection:
        with frozen_files(root, include_daily=backup) as daily_locked:
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            snapshot, stamp = connection.execute("SELECT pg_export_snapshot(), clock_timestamp()").fetchone()
            copy_business_files(root, files, include_daily=daily_locked, include_models=backup, include_reports=backup)
        with (payload / "database.dump").open("xb") as out:
            command = ("pg_dump", "-U", "workbench", "-Fc", "--no-owner", "--no-privileges",
                       "--snapshot", snapshot, "-d", connection.info.dbname)
            if primary.CONFIG and conninfo_to_dict(dsn).get("port") == str(primary.CONFIG["port"]):
                primary.run("docker", "exec", "gridline-primary-db-1", *command, stdout=out)
            else:
                _postgres(*command, stdout=out)
        sources = verify_references(connection, files)
        tables = table_manifest(connection)
        records = business_inputs.inventory(connection)
    (payload / "business-inputs.json").write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
    inputs = audit(files / ".local/forecast-validation", sources)
    (payload / "forward-inputs.json").write_text(json.dumps(inputs, ensure_ascii=False, indent=2), encoding="utf-8")
    return dict(format=2, captured_at=stamp.isoformat(), sources=sources, tables=tables)


def _revision(root):
    """An exported source tree must not inherit an unrelated parent checkout's HEAD."""
    if (root / ".git").exists():
        return subprocess.check_output(["git", "rev-parse", "--verify", "HEAD"], cwd=root, text=True).strip()
    path = root / "REVISION"
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError("发布版本必须是普通文件，不可使用符号链接")
    if not path.exists():
        return None
    revision = path.read_text(encoding="utf-8").strip()
    if not re.fullmatch("[0-9a-f]{40}(?:[0-9a-f]{24})?", revision):
        raise ValueError("发布版本 REVISION 格式不正确")
    return revision


def create(root, dsn, *, directory=None):
    if directory is None:
        directory = _directory(root, "backups")
    else:
        check_write_paths(root)
    with TemporaryDirectory(dir=directory) as temp:
        staging = Path(temp)
        payload = staging / "payload"
        manifest = capture(root, dsn, payload, backup=True)
        for name in ("pyproject.toml", "uv.lock"):
            shutil.copyfile(ROOT / name, payload / Path(name).name)
        # HEAD alone cannot identify a checkout with uncommitted Python or SQL changes.
        manifest.update(revision=_revision(ROOT), backend=backend_version(), files=inventory(payload))
        identifier = fingerprint(manifest)
        (staging / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        staging.rename(directory / identifier)
    return identifier


@contextmanager
def fresh_database(dsn, name, keep):
    with psycopg.connect(make_conninfo(dsn, dbname="postgres"), autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(name)))
        try:
            yield make_conninfo(dsn, dbname=name)
        except BaseException:
            keep = False
            raise
        finally:
            if not keep:
                admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))


def _recheck_daily(dsn, files):
    home = files / ".local/daily"
    if not home.exists():
        return {}
    from .daily_verify import recheck

    statuses = Counter()
    read_dsn = make_conninfo(dsn, options="-c default_transaction_read_only=on")
    home.chmod(0o700)
    for folder in sorted(home.iterdir()):
        result = recheck(read_dsn, folder, source_root=files)
        if result["status"] not in ("verified", "gaps", "incomplete") or result["errors"]:
            raise ValueError(f"恢复后日常交付未通过原件复验 {folder.name}")
        # Some backup transports reset the original modes. Tighten before --keep can expose them.
        folder.chmod(0o700)
        for item in folder.iterdir():
            item.chmod(0o600)
        statuses[result["status"]] += 1
    return dict(statuses)


def restore(root, dsn, identifier, *, keep=False):
    """Always restore to a fresh generated database. Keep files and DB only on explicit success."""
    if not re.fullmatch("[0-9a-f]{64}", identifier):
        raise ValueError("备份编号格式不正确")
    archive = _directory(root, "backups") / identifier
    if archive.is_symlink() or (archive / "manifest.json").is_symlink():
        raise ValueError("备份目录或清单不能是符号链接")
    manifest = json.loads((archive / "manifest.json").read_text(encoding="utf-8"))
    if fingerprint(manifest) != identifier or manifest.get("format") not in (1, 2):
        raise ValueError("备份清单与编号或格式不符")
    payload = archive / "payload"
    if inventory(payload) != manifest["files"]:
        raise ValueError("备份文件缺失或指纹不符")
    directory = _directory(root, "restores")
    name = "recovery_" + uuid4().hex
    with TemporaryDirectory(dir=directory) as temp, fresh_database(dsn, name, keep) as restored:
        target = Path(temp) / "files"
        shutil.copytree(payload / "files", target)
        expected_files = {k.removeprefix("files/"): v for k, v in manifest["files"].items()
                          if k.startswith("files/")}
        if inventory(target) != expected_files:
            raise ValueError("恢复后的文件与备份不符")
        with (payload / "database.dump").open("rb") as dump:
            _postgres("pg_restore", "-U", "workbench", "--single-transaction", "--exit-on-error",
                      "--no-owner", "--no-privileges", "-d", name, stdin=dump)
        with psycopg.connect(restored) as connection:
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            if verify_references(connection, target) != manifest["sources"]:
                raise ValueError("恢复库与原件清单不符")
            inputs = json.loads((payload / "forward-inputs.json").read_text(encoding="utf-8"))
            if audit(target / ".local/forecast-validation", manifest["sources"]) != inputs:
                raise ValueError("前瞻留样与输入清单不符")
            if manifest["format"] >= 2:
                expected_inputs = json.loads((payload / "business-inputs.json").read_text(encoding="utf-8"))
                if business_inputs.inventory(connection) != expected_inputs:
                    raise ValueError("业务输入与快照不符")
            actual = table_manifest(connection)
            expected = manifest["tables"]
            different = sorted(k for k in actual.keys() | expected.keys() if actual.get(k) != expected.get(k))
            if different:
                raise ValueError(f"恢复后表内容与快照不符 {different}")
        result = dict(captured_at=manifest["captured_at"], tables=len(actual), sources=manifest["sources"])
        daily = _recheck_daily(restored, target)
        if daily:
            result["daily"] = daily
        if keep:
            target.rename(directory / name)
            result.update(database=name, files=str(directory / name))
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("create", help="创建当前工作台数据备份")
    for key, help_text in (("verify", "在临时库中实际恢复并核对"), ("restore", "核对后保留新库和独立文件目录")):
        actions.add_parser(key, help=help_text).add_argument("identifier")
    args = parser.parse_args()
    try:
        check_write_paths(ROOT)
        if args.action == "create":
            print(create(ROOT, local_connection()))
        else:
            # Verification always creates a disposable database on the local instance.
            dsn = local_connection() if windows_install() else development_connection()
            result = restore(ROOT, dsn, args.identifier, keep=args.action == "restore")
            print(json.dumps(result, ensure_ascii=False))
    except (ValueError, OSError, psycopg.Error, subprocess.CalledProcessError, RuntimeError) as error:
        parser.exit(1, f"恢复点操作失败 {error}\n")


if __name__ == "__main__":
    main()
