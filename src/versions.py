"""Stable identifiers for persisted JSON snapshot contents."""

from base64 import b64decode
from datetime import date
from hashlib import sha256
import gzip
import json

from .runtime import ROOT


def fingerprint(value, *, compact=True):
    # The persisted load-sample and city-actuals formats include JSON whitespace in their hashes.
    data = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":") if compact else None)
    return sha256(data.encode()).hexdigest()


def decode_cursor(cursor):
    """Both sample and dataset pages pin a version, a date and a user code."""
    fields = json.loads(b64decode(cursor, altchars=b"-_", validate=True))
    if not isinstance(fields, list) or len(fields) < 3 or any(
            not isinstance(s, str) or not s or "\x00" in s for s in fields[:3]):
        raise ValueError("无效的分页游标")
    return fields


def frozen_json(obj):
    """Preserve date and decimal encodings used in frozen forecasts and benchmark files."""
    return json.dumps(obj, ensure_ascii=False, allow_nan=False, separators=(",", ":"),
                      default=lambda v: v.isoformat() if isinstance(v, date) else str(v))


def load_frozen(path):
    with gzip.open(path) as stream:
        item = json.load(stream)
    if fingerprint(item["record"]) != item["stamp"]:
        raise ValueError("留样内容与指纹不一致")
    return item["record"]


def backend_version():
    """Fingerprint runtime inputs identically in a checkout and its Git-free release."""
    inputs = {}
    for path in (ROOT / "src").rglob("*"):
        name = path.relative_to(ROOT).as_posix()
        if path.suffix not in (".py", ".sql") and name not in (
                "src/forecast/method_names.json", "src/forecast/hainan_replays.json"):
            continue
        # These workstation-only annual studies are excluded from release archives.
        if path.match("src/markets/jiangsu/annual_*.py") or path.is_symlink() or not path.is_file():
            continue
        inputs[name] = sha256(path.read_bytes()).hexdigest()
    return fingerprint(inputs)
