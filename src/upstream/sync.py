"""Paced snapshot synchronization. No automatic retry."""

from datetime import UTC, datetime
from hashlib import sha256
import os
from tempfile import NamedTemporaryFile
from pathlib import Path
import time

from ..runtime import ROOT
from . import client as upstream_client
from .client import UpstreamError, UpstreamNoData
from .datasets import DatasetFormatError, SPEC_BY_KEY, SPECS, parse_dataset
from .store import commit_batch

ORIGINALS = ROOT / "private-data/hainan/upstream/originals"


def retain_original(content, raw_sha256, root=ORIGINALS):
    root = Path(root)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = root / f"{raw_sha256}.xlsx"
    # Publish only complete files. A past interrupted write must never pass as valid evidence.
    with NamedTemporaryFile(dir=root) as staged:
        staged.write(content)
        staged.flush()
        try:
            os.link(staged.name, target)
        except FileExistsError:
            if target.is_symlink() or target.read_bytes() != content:
                raise DatasetFormatError("留存的上游原件与指纹不一致，请核查归档")
    return target


def _archive(key, content, filename, root):
    try:
        batch = parse_dataset(key, content, filename)
    except DatasetFormatError:
        retain_original(content, sha256(content).hexdigest(), Path(root).parent / "quarantine")
        raise
    retain_original(content, batch.raw_sha256, root)
    return batch


def sync_all(dsn, *, auth_path=upstream_client.DEFAULT_AUTH, only=None, min_interval=3.0,
             client=None, root=ORIGINALS, sleep=time.sleep, clock=lambda: datetime.now(UTC)):
    """Download reviewed GET endpoints once each, spaced by min_interval seconds."""
    selected = list(SPECS)
    if only:
        unknown = set(only) - set(SPEC_BY_KEY)
        if unknown:
            raise ValueError(f"未知上游数据集：{sorted(unknown)}")
        selected = [spec for spec in SPECS if spec.key in set(only)]
    if min_interval < 0:
        raise ValueError("请求间隔不能为负数")
    client = client or upstream_client.UpstreamClient(upstream_client.load_target(auth_path))
    results = []
    for index, spec in enumerate(selected):
        if index and min_interval:
            sleep(min_interval)
        try:
            download = client.download("/prod-api" + spec.endpoint)
            batch = _archive(spec.key, download.content, download.filename, root)
            result = commit_batch(dsn, batch, fetched_at=clock())
            results.append({**result, "name": spec.name, "filename": download.filename})
        except UpstreamNoData as error:
            # A dynamic upstream may have nothing for a year/product today.
            # Keep the last verified snapshot rather than deleting it.
            results.append({"dataset": spec.key, "name": spec.name, "status": "no_data",
                            "message": str(error)})
        except (UpstreamError, DatasetFormatError) as error:
            results.append({"dataset": spec.key, "name": spec.name, "status": "failed",
                            "message": str(error)})
    return results


def import_file(dsn, key, path, *, filename=None, fetched_at=None, root=ORIGINALS):
    """Archive an already downloaded reviewed workbook (for recovery/backfill)."""
    if key not in SPEC_BY_KEY:
        raise ValueError(f"未知上游数据集：{key}")
    path = Path(path)
    content = path.read_bytes()
    batch = _archive(key, content, filename or path.name, root)
    fetched_at = fetched_at or datetime.fromtimestamp(path.stat().st_mtime, UTC)
    return commit_batch(dsn, batch, fetched_at=fetched_at)
