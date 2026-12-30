"""Publish immutable forecast snapshots without replacing an earlier run."""

import gzip
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from ..versions import fingerprint, frozen_json, load_frozen as load

__all__ = ["load", "save"]


def save(path, record):
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.loads(frozen_json(record))
    with TemporaryDirectory(dir=path.parent) as temp:
        p = Path(temp)/path.name
        with gzip.open(p, "wt", encoding="utf-8") as stream:
            json.dump({"stamp": fingerprint(payload), "record": payload}, stream, ensure_ascii=False)
        path.hardlink_to(p)
