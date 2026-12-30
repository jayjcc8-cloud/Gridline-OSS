"""File half of a local recovery point. Only include reviewed business directories."""

from contextlib import ExitStack, contextmanager
import hashlib
import json
import re
import shutil

from psycopg import sql

from . import daily_archive
from .forecast import gd_inference, gd_metering
from .markets.registry import WORKBENCH_MARKETS, market_store, registered
from .markets.weather_publish import PENDING
from .runtime import check_write_paths, exclusive_lock
from .versions import fingerprint

# The sealed v1 runtime is platform-specific. Never archive the surrounding research environments.
GD_RUNTIME = None  # No private revision is authorized by this distribution.


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _local(path):
    if path.resolve() != path:
        raise ValueError(f"备份路径包含符号链接 {path}")
    return path


@contextmanager
def frozen_files(root, *, include_daily=True):
    """Use the writers' locks in a fixed order. Never repair the live archive during backup."""
    check_write_paths(root)
    with ExitStack() as locks:
        locks.enter_context(exclusive_lock(root / ".local/data-sync.lock"))
        for name in ("forecast-validation", "hainan-forward", "forecast-schedule"):
            forward = _local(root / ".local" / name)
            if forward.exists():
                locks.enter_context(exclusive_lock(forward / ".lock"))
        for market in WORKBENCH_MARKETS:
            home = _local(root / "private-data" / market)
            weather = _local(home / "weather")
            if weather.exists():
                locks.enter_context(exclusive_lock(weather / ".update.lock"))
            if (weather / PENDING).exists() or (home / ".pending-settlement").exists():
                raise ValueError(f"{market} 有未完成的更新，请先重试同步")
        # A first publication after this check belongs to the next recovery point.
        # A partial export must not create a daily directory or lock.
        daily = root / ".local/daily"
        daily_locked = include_daily and _local(daily).exists()
        if daily_locked:
            locks.enter_context(exclusive_lock(daily / ".archive.lock"))
        yield daily_locked


def _business_paths(root):
    for market in WORKBENCH_MARKETS:
        home = root / "private-data" / market
        for name in ("资料保留清单.json", "数据库导出清单.json"):
            yield home / name
        for name in ("settlements", "users", "weather", "policies"):
            yield home / name
    yield root / ".local/forecast-validation"
    yield root / ".local/hainan-forward"
    yield root / ".local/forecast-schedule/settings.json"
    for name in ("packs", "forward"):
        yield root / ".local/similar-convergence" / name


def _files(path, *, skip_hidden=False):
    if path.is_symlink():
        raise ValueError(f"备份不接受符号链接 {path}")
    if path.is_file():
        yield path
    elif path.is_dir():
        for child in path.iterdir():
            if not skip_hidden or not child.name.startswith((".", "~$")):
                yield from _files(child, skip_hidden=skip_hidden)
    else:
        raise ValueError(f"无法归档非常规文件 {path}")


def _copy_daily(root, target):
    """Copy only validated production bundles, never staging directories or local metadata."""
    home = _local(root / ".local/daily")
    if not home.exists():
        return
    destination = _local(target / ".local/daily")
    for folder in sorted(home.iterdir()):
        if not folder.name[:1].isdigit():
            continue
        manifest = daily_archive.validate(folder)
        destination.mkdir(mode=0o700, parents=True, exist_ok=True)
        copy = destination / folder.name
        copy.mkdir(mode=0o700)
        for name in ("manifest.json", *manifest["files"]):
            path = copy / name
            path.touch(mode=0o600, exist_ok=False)
            shutil.copyfile(folder / name, path, follow_symlinks=False)
        if daily_archive.validate(copy) != manifest:
            raise ValueError("备份过程中日常交付归档发生了变化")


def _gd_runtime(local):
    cpu = local / gd_inference.CPU
    yield local / gd_inference.EXTENSIONS / "typing_extensions.py"
    yield cpu / "threadpoolctl.py"
    # sklearn reads all three stylesheets at import time, even in a headless process.
    yield from (cpu / "sklearn/utils/_repr_html").glob("*.css")
    for package in ("cloudpickle", "joblib", "narwhals", "numpy", "scipy", "sklearn"):
        for path in _local(cpu / package).rglob("*"):
            if path.suffix in (".py", ".so", ".dylib") and "tests" not in path.relative_to(cpu).parts:
                yield path


def _copy_gd_model(local, target):
    folder = _local(local / gd_inference.MODEL)
    start = _local(local / gd_metering.START_FILE)
    settings = _local(local / "forecast-schedule/settings.json")
    if not folder.exists() and not start.exists():
        if not settings.is_file() or not json.loads(settings.read_text(encoding="utf-8")).get("guangdong_hour_blend_from"):
            return
    model = gd_inference.verified_release(folder)
    if model.get("metering.json") != gd_metering.PLAN:
        raise ValueError("广东高供低计样本清单不符")
    if not start.is_file() or digest(start) != gd_metering.START_DIGEST:
        raise ValueError("广东启用前分摊底稿缺失或指纹不符")
    files = {}
    for path in _gd_runtime(local):
        if not _local(path).is_file():
            raise ValueError(f"广东推理依赖缺失 {path.name}")
        files[path.relative_to(local).as_posix()] = digest(path)
    if fingerprint(files) != GD_RUNTIME:
        raise ValueError("广东推理依赖指纹不符，请核对定版运行环境")
    files[gd_metering.START_FILE] = gd_metering.START_DIGEST
    files.update({f"{gd_inference.MODEL}/{name}": stamp for name, stamp in model.items()})
    for name, stamp in files.items():
        dest = _local(target / name)
        dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        dest.touch(mode=0o600, exist_ok=False)
        shutil.copyfile(_local(local / name), dest, follow_symlinks=False)
        if digest(dest) != stamp:
            raise ValueError(f"备份过程中广东模型或依赖发生变化 {name}")


def _copy_reports(root, target):
    """Only board originals, revisions and analysis tied to a copied production bundle."""
    home = _local(root / ".local/daily-reports")
    if not home.exists():
        return

    def copy(path):
        source = _local(path)
        dest = target / source.relative_to(root)
        dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        dest.touch(mode=0o600, exist_ok=False)
        shutil.copyfile(source, dest, follow_symlinks=False)
        if digest(source) != digest(dest):
            raise ValueError("备份时日报发生变化")

    board = _local(home / "board")
    if board.exists():
        with exclusive_lock(board / ".lock"):
            for market in WORKBENCH_MARKETS:
                for path in _local(board / market).glob("*.json"):
                    if re.fullmatch(r"\d{4}-\d{2}-\d{2}(-(forecast|review)-[0-9a-f]{64})?\.json", path.name):
                        daily_archive.read(_local(path).parent, path.name)
                        copy(path)
    for bundle in (target / ".local/daily").glob("20*"):
        folder = _local(home / bundle.name)
        analysis = _local(folder / "analysis.json")
        if not analysis.exists():
            continue
        with exclusive_lock(folder / "analysis.lock"):
            if daily_archive.read(folder, analysis.name).get("archive") != bundle.name:
                raise ValueError("日报确认依据与交付包不符")
            copy(analysis)
            for edition in folder.iterdir():
                if not re.fullmatch("[0-9a-f]{20}", edition.name):
                    continue
                manifest = daily_archive.read(_local(edition), "manifest.json")
                files = daily_archive.hashes(edition)
                if (manifest.get("draft", {}).get("archive") != bundle.name
                        or manifest.get("files") != files or len(files) != 2
                        or not all(re.fullmatch(r"海南(预测|复盘)日报_\d{4}-\d{2}-\d{2}\.png", n) for n in files)):
                    raise ValueError("定稿图片或清单与交付包不符")
                for name in ("manifest.json", *files):
                    copy(edition / name)


def copy_business_files(root, target, *, include_daily=True, include_models=True, include_reports=True):
    for path in _business_paths(root):
        if _local(path).exists():
            for source in _files(path, skip_hidden=True):
                dest = target / source.relative_to(root)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, dest)
                if digest(source) != digest(dest):
                    raise ValueError(f"备份过程中源文件发生了变化 {source.name}")
    if include_models:
        _copy_gd_model(root / ".local", target / ".local")
    if include_daily:
        _copy_daily(root, target)
    if include_reports:
        _copy_reports(root, target)


def inventory(root):
    return {path.relative_to(root).as_posix(): digest(path) for path in _files(root)}


def verify_references(connection, files):
    """Resolve database references against the copy, never against the live data directory."""
    verified = {}
    for market in WORKBENCH_MARKETS:
        home = files / "private-data" / market
        schema = registered(market).schema
        exists = connection.execute("SELECT to_regnamespace(%s) IS NOT NULL", (schema,)).fetchone()[0]
        if not home.exists():
            if not exists or not connection.execute(sql.SQL("SELECT 1 FROM {} LIMIT 1").format(
                    sql.Identifier(schema, "archive_import"))).fetchone():
                continue
        if not exists or not home.is_dir():
            raise ValueError(f"{market} 结算库和文件目录未配齐")
        verified[market] = market_store(market).verify_archive(connection, home)
    if not verified:
        raise ValueError("未找到可核验的市场结算归档")
    forward = files / ".local/forecast-validation"
    settings = forward / "settings.json"
    if forward.exists() and not settings.is_file():
        raise ValueError("前瞻配置缺失")
    if settings.is_file():
        config = json.loads(settings.read_text(encoding="utf-8"))
        for lag, expected in config["models"].items():
            path = forward / f"{config['model']}-{lag}.npz"
            if path.parent != forward or digest(path) != expected:
                raise ValueError(f"定版模型指纹不符 {path.name}")
    return verified
