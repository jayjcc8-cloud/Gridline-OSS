"""Immutable local delivery bundles. No database access or forecast generation."""

from datetime import UTC, date, datetime
from hashlib import file_digest
from itertools import pairwise
import json
from pathlib import Path
import re
from typing import NamedTuple

from .runtime import exclusive_lock
from .versions import fingerprint


PRODUCTS = {
    "arrival.json": "实绩到站", "anomalies.json": "用户曲线监测",
    "day_ahead.json": "日前电量", "multi_day.json": "多日电量",
    "forecast.csv": "日前预测日报", "review.csv": "日前复盘日报",
}
_TARGET_KEYS = {
    "market", "portfolio", "delivery_date", "cutoff", "candidate_id", "period_id", "period_start", "period_end",
    "period_cutoff", "review_date", "settlement_revision", "review_cutoff",
    "review_algorithm_id", "review_candidate_id", "review_adoption_id", "forecast_basis",
}
_PUBLICATION = {"archive_version", "created_at", "sequence"}
PERIOD_ID = re.compile(r"PF_[0-9a-f]{64}")


class DeliveryError(ValueError):
    """Operator-facing messages containing no customer or database details."""


class ProductRegression(DeliveryError):
    """A pilot refresh must not displace a package with more verified products."""


def valid_pilot_db(name):
    return isinstance(name, str) and re.fullmatch(r"gridline_daily_pilot_[0-9]{8}_[0-9]{4}", name) is not None


class _Publication(NamedTuple):
    sequence: int
    stamp: datetime
    folder: Path
    manifest: dict


def check_directory(directory):
    if directory.resolve() != directory.absolute() or (directory.exists() and not directory.is_dir()):
        raise DeliveryError("交付目录不可含符号链接或指向文件")


def read(directory, name):
    path = directory / name
    if path.is_symlink() or not path.is_file():
        raise DeliveryError("档案缺失或指向其他文件")
    try:
        item = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise DeliveryError("归档内容格式异常") from exc
    if not isinstance(item, dict):
        raise DeliveryError("归档内容须为对象")
    return item


def hashes(directory):
    result = {}
    for path in sorted(directory.iterdir()):
        if path.is_symlink() or not path.is_file():
            raise DeliveryError("交付包仅可包含普通文件")
        if path.name not in ("manifest.json", ".DS_Store"):
            with path.open("rb") as stream:
                result[path.name] = file_digest(stream, "sha256").hexdigest()
    return result


def _scope_tag(target, pilot_db):
    # A new period version is a new publication for the same requested window.
    return fingerprint([pilot_db, {**target, "period_id": None}])[:16]


def _name(manifest):
    day = manifest["target"]["delivery_date"]
    if date.fromisoformat(day).isoformat() != day:
        raise DeliveryError("归档交割日格式异常")
    tag = _scope_tag(manifest["target"], manifest["pilot_db"]) + "-" if "archive_version" in manifest else ""
    return f"{day}-{tag}{fingerprint(manifest)[:16]}"


def _now():
    return datetime.now(UTC)


def _publication(folder, manifest):
    """V1 excluded created_at from the digest. Its timestamp can never break a tie."""
    try:
        stamp = datetime.fromisoformat(manifest["created_at"])
        if stamp.utcoffset() is None or stamp > _now():
            raise DeliveryError("归档时间缺少时区或晚于当前时间")
        if manifest["target"].keys() - _TARGET_KEYS:
            raise DeliveryError("归档包含未知业务参数")
        if "archive_version" not in manifest and "sequence" not in manifest:
            sequence = 0
            bound = {k: v for k, v in manifest.items() if k != "created_at"}
        else:
            version = manifest["archive_version"]
            sequence = manifest["sequence"]
            if type(version) is not int or version != 2 or type(sequence) is not int or sequence < 1:
                raise DeliveryError("归档版本或发布顺序无效")
            bound = manifest
        if folder.name != _name(bound):
            raise DeliveryError("目录与归档摘要不符，请核对内容、时间及发布顺序")
        return _Publication(sequence, stamp, folder, manifest)
    except DeliveryError:
        raise
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError) as exc:
        raise DeliveryError("归档时间、业务范围或发布顺序无效") from exc


def _check_record(manifest, recorded):
    issues = manifest.get("issues")
    status = manifest.get("status")
    if (not isinstance(issues, dict) or not issues.keys() <= PRODUCTS.keys() - {"arrival.json", "anomalies.json"}
            or ("day_ahead.json" in issues) != ("forecast.csv" in issues)
            or status not in ("verified", "gaps", "incomplete") or (status == "incomplete") != bool(issues)
            or status != recorded.get("status") or recorded.get("errors") != []
            or recorded.get("unavailable", []) != sorted(issues)
            or manifest.get("delivery") != "unverified" or recorded.get("delivery") != "unverified"):
        raise DeliveryError("归档和核验状态不一致")
    products = PRODUCTS.keys() - issues.keys()
    views = {name.replace(".json", ".csv") for name in products if name.endswith(".json")}
    if (not isinstance(recorded.get("checks"), dict) or recorded["checks"].keys() != products
            or not isinstance(manifest.get("csv_rows"), dict) or manifest["csv_rows"].keys() != views
            or not isinstance(manifest.get("files"), dict)
            or manifest["files"].keys() != products | views | {"交付摘要.md", "verification.json"}):
        raise DeliveryError("归档文件与核验项目或缺件声明不符")


def validate(folder: Path, pilot_db=None):
    """Check an archive without accessing its sources or acquiring the writer's lock."""
    check_directory(folder)
    manifest = read(folder, "manifest.json")
    if "pilot_db" not in manifest or manifest["pilot_db"] != pilot_db:
        raise DeliveryError("归档与所选本机业务库或隔离库不一致")
    _publication(folder, manifest)
    if hashes(folder) != manifest.get("files"):
        raise DeliveryError("成品缺失或内容与原归档摘要不符")
    _check_record(manifest, read(folder, "verification.json"))
    return manifest


def scheduled_periods(output, portfolio, start, end, cutoff, candidate_id):
    """Different review revisions can refer to the same scheduled forecast."""
    check_directory(output)
    expected = dict(market="hainan", portfolio=portfolio, delivery_date=str(start), candidate_id=candidate_id,
                    period_start=str(start), period_end=str(end), cutoff=cutoff.isoformat(),
                    period_cutoff=cutoff.isoformat())
    matches = set()
    for folder in output.glob(f"{start}-*"):
        check_directory(folder)
        manifest = read(folder, "manifest.json")
        _publication(folder, manifest)
        target = manifest["target"]
        if (manifest["pilot_db"] is not None
                or target.get("forecast_basis", "scheduled_candidate") != "scheduled_candidate"
                or any(target.get(k) != v for k, v in expected.items()) or target.get("period_id") is None):
            continue
        period_id = target["period_id"]
        if (validate(folder) != manifest or not isinstance(period_id, str) or not PERIOD_ID.fullmatch(period_id)
                or read(folder, "multi_day.json").get("period_id") != period_id):
            raise DeliveryError("多日版本与定时归档不一致")
        matches.add(period_id)
    return sorted(matches)


def _history(output, target, pilot_db):
    # Check scope before filtering. Otherwise an edited revision could silently hide the latest bundle.
    scope = {**target, "period_id": None}
    history = []
    day = target["delivery_date"]
    for folder in output.glob(f"{day}-*"):
        check_directory(folder)
        manifest = read(folder, "manifest.json")
        if "pilot_db" not in manifest or not isinstance(manifest.get("target"), dict):
            raise DeliveryError("归档缺少业务库或业务范围")
        if manifest["pilot_db"] != pilot_db or {**manifest["target"], "period_id": None} != scope:
            if "archive_version" in manifest:
                tag = _scope_tag(manifest["target"], manifest["pilot_db"])
                matches = folder.name.startswith(f"{day}-{tag}-")
            else:
                legacy = {k: v for k, v in manifest.items() if k != "created_at"}
                matches = folder.name == f"{day}-{fingerprint(legacy)[:16]}"
            if not matches:
                raise DeliveryError("目录与归档业务范围不符，无法确定最新版本")
            continue
        history.append(_publication(folder, manifest))
    history.sort(key=lambda entry: entry.sequence)
    for previous, current in pairwise(history):
        if previous.sequence and (previous.sequence == current.sequence or previous.stamp > current.stamp):
            raise DeliveryError("同范围归档的发布顺序或时间冲突")
    return history


def latest(output, target, pilot_db):
    history = _history(output, target, pilot_db)
    if not history:
        return None
    if len(history) > 1 and not history[-1].sequence:
        raise DeliveryError("同范围有多份旧归档，无法确认发布顺序，请用 --verify 指定目录")
    return history[-1].folder


def publish(output, staging, content, *, preserve_products=False):
    """Assign order only after verification, under the same lock as atomic publication."""
    _check_record(content, read(staging, "verification.json"))
    with exclusive_lock(output / ".archive.lock"):
        history = _history(output, content["target"], content["pilot_db"])
        if preserve_products and history:
            # The legacy writer shares this lock and may have published since pilot preflight.
            current = validate(history[-1].folder, content["pilot_db"])
            if content["issues"].keys() - current["issues"].keys():
                raise ProductRegression("同范围刷新会丢失已核验成品，保留原归档")
        for saved in history:
            if {k: v for k, v in saved.manifest.items() if k not in _PUBLICATION} == content:
                if hashes(saved.folder) != content["files"]:
                    raise DeliveryError("同名历史交付包已变化，拒绝覆盖")
                return saved.folder
        stamp = _now()
        if content["target"].get("forecast_basis") == "latest_candidate":
            cutoff = datetime.fromisoformat(content["target"]["cutoff"])
            if stamp < cutoff or stamp.astimezone(cutoff.tzinfo).date() != cutoff.date():
                raise DeliveryError("滚动试算已跨日，请重新同步并核对交割日")
        sequence = history[-1].sequence + 1 if history else 1
        if sequence > 1 and stamp < history[-1].stamp:
            raise DeliveryError("归档时钟倒退，无法确认发布顺序")
        manifest = dict(content, archive_version=2, sequence=sequence, created_at=stamp.isoformat())
        destination = output / _name(manifest)
        check_directory(destination)
        if destination.exists():
            raise DeliveryError("同名历史交付包已存在，拒绝覆盖")
        (staging / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        staging.rename(destination)
        return destination
