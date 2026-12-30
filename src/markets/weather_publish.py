"""Publish a weather acquisition under one writer lock. Undo interrupted replacements on retry."""

from contextlib import contextmanager
from datetime import UTC, datetime
import csv
import gzip
import hashlib
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from ..runtime import exclusive_lock
from . import open_meteo, weather_sync

PENDING = ".pending-weather"


def _export_index(root):
    # Only this historical layout permits replacing a file outside the weather directory.
    if root.parent.name == "guangdong":
        return root.parent / "数据库导出清单.json"


def stage_index(root, stage, files, receipt, fetched_at):
    """Stage the matching receipt or legacy export index before publishing the batch."""
    index = root / "气象来源.json"
    if index.exists():
        data = json.loads(index.read_text(encoding="utf-8"))
        products = [product for product in ("observations", "forecasts")
                    if any(name == f"weather_{product}.csv.gz" for name, _ in files)]
        open_meteo.update_coverage(data, stage, products=products)
        data["acquisitions"].append(str(receipt))
        for product in products:
            data[product]["acquisition"] = str(receipt)
        data["fetched_at"] = fetched_at.isoformat()
        indent = 2
    elif index := _export_index(root):
        data = json.loads(index.read_text(encoding="utf-8"))
        for entry in data["数据表"]:
            staged = stage / Path(entry["文件"]).name
            if staged.exists() and entry["文件"].startswith("weather/database/"):
                with gzip.open(staged, "rb") as stream:
                    entry["解压后SHA256"] = hashlib.file_digest(stream, "sha256").hexdigest()
                with gzip.open(staged, "rt", encoding="utf-8") as stream:
                    entry["行数"] = sum(1 for _ in csv.reader(stream)) - 1
        indent = 1
    else:
        return
    (stage / index.name).write_text(json.dumps(data, ensure_ascii=False, indent=indent), encoding="utf-8")
    files.append((index.name, index))


def _target(root, name):
    if name == "数据库导出清单.json" and _export_index(root):
        path = root.parent / name
    elif name in ("气象来源.json", "sync-state.json") or re.fullmatch(
        r"database/weather_(locations|observations|forecasts)\.csv\.gz|acquisitions/weather-[0-9TZ]+/receipt\.json",
        name,
    ):
        path = root / name
    else:
        raise ValueError(f"未知气象发布目标 {name}")
    if path.resolve() != path:
        raise ValueError(f"气象发布目标指向其他目录 {name}")
    return path


def _recover(root):
    pending = root / PENDING
    if not pending.exists():
        return
    if pending.is_symlink():
        raise ValueError("气象恢复目录不能是符号链接")
    plan = json.loads((pending / "plan.json").read_text(encoding="utf-8"))
    with TemporaryDirectory(dir=root) as temp:
        # Keep every original until the last restore succeeds, even if recovery itself crashes.
        for index, (name, existed) in reversed(list(enumerate(plan))):
            target = _target(root, name)
            if existed:
                restored = Path(temp) / str(index)
                restored.hardlink_to(pending / str(index))
                restored.replace(target)
            else:
                target.unlink(missing_ok=True)
                if target.name == "receipt.json" and target.parent.is_dir() and not any(target.parent.iterdir()):
                    target.parent.rmdir()
        pending.rename(Path(temp) / "recovered")


@contextmanager
def weather_writer(root):
    root = root.resolve()
    with exclusive_lock(root / ".update.lock"):
        _recover(root)
        yield


def recover_if_pending(root):
    if (root / PENDING).exists():
        with exclusive_lock(root / ".update.lock"):
            _recover(root.resolve())


def publish(staging, destinations):
    """Caller holds weather_writer. Directory rename commits the entire undo log at once."""
    root = staging.parent.resolve()
    undo = staging / "undo"
    undo.mkdir()
    plan = []
    for index, (_, target) in enumerate(destinations):
        name = target.name if target.name == "数据库导出清单.json" else target.relative_to(staging.parent).as_posix()
        if _target(root, name) != target.resolve():
            raise ValueError("气象发布路径与归档目录不符")
        plan.append((name, target.exists()))
        if target.exists():
            (undo / str(index)).hardlink_to(target)
    (undo / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
    pending = root / PENDING
    undo.rename(pending)
    try:
        for relative, target in destinations:
            target.parent.mkdir(parents=True, exist_ok=True)
            (staging / relative).replace(target)
        pending.rename(undo)
    except BaseException:
        _recover(root)
        raise


def sync_weather(root, selected_product, *, relay=None):
    db = root / "database"
    state_path = root / "sync-state.json"
    with weather_writer(root):
        cities = weather_sync.cities_from(db / "weather_locations.csv.gz")
        state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
        receipts = []
        batch = (weather_sync.receive(relay, root.parent.name, selected_product, cities, state, receipts=receipts)
                 if relay else weather_sync.acquire(selected_product, cities, state))
        if batch is None:
            return state

        # Even a temporary hard link changes ctime and evicts the reader's weather index.
        acquired, rows = batch
        name = f"weather_{selected_product}.csv.gz"
        now = datetime.now(UTC)
        receipt = root / "acquisitions" / f"weather-{now:%Y%m%dT%H%M%S%fZ}" / "receipt.json"
        with TemporaryDirectory(dir=root, prefix=".weather-stage-") as temp:
            stage = Path(temp)
            (stage / name).hardlink_to(db / name)
            with gzip.open(db / name, "rt", encoding="utf-8") as existing:
                open_meteo.write_gzip(stage / name, next(csv.reader(existing)), rows, retain=True)
            info = {k: v for k, v in state.items() if not k.endswith("_published_ids")}
            info.update(acquired_at=acquired.isoformat(), products=[name])
            if receipts:
                info.update(received_at=now.isoformat(), batches=receipts)
            (stage / "receipt.json").write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
            (stage / state_path.name).write_text(json.dumps(state), encoding="utf-8")
            files = [(name, db / name)]
            stage_index(root, stage, files, receipt, now)
            publish(stage, [*files, ("receipt.json", receipt), (state_path.name, state_path)])
        return state


def refresh(root, market, product, *, relay=None):
    """Drain already received batches in order, or fetch the local product once."""
    root = root / "private-data" / market / "weather"
    if relay:
        path = root / "sync-state.json"
        state = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        while True:
            previous = state
            state = sync_weather(root, product, relay=relay)
            if state == previous:
                return state.get(product, "等待首次采集")
    return sync_weather(root, product)[product]
