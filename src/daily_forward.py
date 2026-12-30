"""Resolve the local Hainan D+1 research archive. Never select by accuracy or UI defaults."""

from datetime import date, datetime, time, timedelta
import json

from .markets import LOCAL, valid_revision
from .modeling import hainan_forward_reports as reports, hainan_priority
from .modeling.forward_archive import Scope, forecast_totals
from .versions import fingerprint, load_frozen


# The first noon window was Dec 23. The standard daily archive still owns deliveries
# through Dec 25 inclusive. Its Dec 26 'advance' sample is D+2, not a daily primary.
FIRST_NOON_REVIEW = date(2026, 12, 26)
NOON_METHOD = "weekend_state"
NOON_VERSIONS = {f"hn_layered_v1+weekend_state_v{v}" for v in (1, 2, 3)}


def home(root):
    return root / ".local/hainan-forward" / hainan_priority.VERSION


def uses_noon(root, portfolio, day):
    """A standalone standard archive without this local handover keeps its original contract."""
    return (portfolio == reports.PORTFOLIO and day >= FIRST_NOON_REVIEW
            and (home(root).exists() or (home(root).parent / "settings.json").exists()))


def method(record):
    return NOON_METHOD if record.get("kind") == "day_ahead" else "workbench"


def _window(day):
    previous = day - timedelta(days=1)
    return datetime.combine(previous, time(12), LOCAL), datetime.combine(previous, time(12, 30), LOCAL)


def noon_rows(root):
    """Only the scheduled report owns D+1. The UI also shows previews and later-lead batches."""
    path = home(root) / "report.json"
    if not path.exists():
        return {}
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("海南午间汇总不能是符号链接")
    report = json.loads(path.read_text(encoding="utf-8"))
    if (report["version"] != hainan_priority.VERSION or report["market"] != reports.MARKET
            or report["portfolio"] != reports.PORTFOLIO):
        raise ValueError("海南午间汇总归属或档案版本不符")
    checked = datetime.fromisoformat(report["checked_at"])
    since = date.fromisoformat(report["day_ahead_from"])
    rows = {}
    for row in report["rows"]:
        if row["kind"] != "day_ahead":
            continue
        day = date.fromisoformat(row["day"])
        if day < FIRST_NOON_REVIEW:
            continue
        # Retain an ambiguous day as unavailable, even if just one row has scores.
        cutoff, deadline = _window(day)
        frozen = datetime.fromisoformat(row["frozen_at"])
        if (day in rows or cutoff.date() < since or type(row["lead"]) is not int or row["lead"] != 1
                or row["cutoff"] != cutoff.isoformat() or not cutoff <= frozen < deadline or frozen > checked
                or set(row["algorithm_ids"]) != {NOON_METHOD} or set(row["methods"]) != {NOON_METHOD}
                or row["methods"][NOON_METHOD] not in NOON_VERSIONS):
            rows[day] = None
        else:
            rows[day] = (row, checked)
    return rows


def noon_primary(root, day, checked_at=None):
    match = noon_rows(root).get(day)
    if not match:
        return None
    row, published = match
    if published > (checked_at or datetime.now(LOCAL)):
        return None
    if row.get("revision") is not None and not valid_revision(row["revision"]):
        return None
    if (row.get("revision") is not None or row.get("checked_at")) and not (
            datetime.fromisoformat(row["frozen_at"]) <= datetime.fromisoformat(row["checked_at"]) <= published):
        return None
    return row


def check_noon_row(root, day, row):
    """Bind the rolling summary to the original file and its own settlement score."""
    batch = noon_batch(root, day)
    common, hourly, totals = forecast_totals(batch)
    key = fingerprint([batch["portfolio"], batch["origin"], batch["kind"], batch["frozen_at"],
                       NOON_METHOD, hourly[NOON_METHOD]])
    if (row["algorithm_ids"][NOON_METHOD] != "AF_hainan_" + key or row["methods"] != batch["methods"]
            or row["frozen_at"] != batch["frozen_at"] or row["input_revision"] != batch["origin"]["input_revision"]
            or row["hourly"] != hourly or row["totals"] != totals or row["roster"] != batch["members"]
            or row["common"] != len(common) or row["coverage"] != {NOON_METHOD: len(common)}):
        raise ValueError("海南午间汇总与原始冻结留样不符")
    # The sheet reader resolves an ID across snapshots too. Catch collisions before declaring it ready.
    found = reports.lookup(home(root).parent, row["algorithm_ids"][NOON_METHOD])
    if (not found or found[0]["version"] != batch["version"] or found[2] != NOON_METHOD
            or found[1] != dict(row, primary=False)):
        raise ValueError("海南午间算法编号未唯一指向该批已发布留样")
    if row.get("revision") is not None and row.get("user_hourly_batch") is None and row.get("covered"):
        score = noon_score(root, batch, row["revision"])
        if (any(row[k] != score[k] for k in ("batch_id", "status", "covered", "scores", "available_at"))
                or datetime.fromisoformat(score["checked_at"]) > datetime.fromisoformat(row["checked_at"])):
            raise ValueError("海南午间汇总与原始结算评分不符")
    return batch, common, hourly[NOON_METHOD]


def noon_batch(root, day):
    """Read only the immutable D+1 file, also when rechecking an old package without its live report."""
    cutoff, deadline = _window(day)
    folder = home(root) / "day_ahead" / str(cutoff.date())
    path = folder / "1.json.gz"
    stamp = folder / "cutoff"
    if (day < FIRST_NOON_REVIEW or any(p.is_symlink() for p in (home(root), folder.parent, folder, path, stamp))
            or stamp.read_text(encoding="utf-8") != cutoff.isoformat()):
        raise ValueError("海南午间留样路径或截止不符")
    batch = load_frozen(path)
    origin = batch["origin"]
    if (batch["kind"] != "day_ahead" or batch["market"] != reports.MARKET
            or batch["portfolio"] != reports.PORTFOLIO or batch["version"] != hainan_priority.VERSION
            or batch["parameters"] != hainan_priority.PARAMETERS
            or origin["day"] != str(day) or origin["cutoff"] != cutoff.isoformat()
            or not cutoff <= datetime.fromisoformat(batch["frozen_at"]) < deadline
            or batch["baseline"] != NOON_METHOD or set(batch["curves"]) != {NOON_METHOD}
            or set(batch["methods"]) != {NOON_METHOD} or batch["methods"][NOON_METHOD] not in NOON_VERSIONS):
        raise ValueError("海南午间留样归属、提前期、时间或算法不符")
    return batch


def noon_score(root, batch, revision):
    scope = Scope(reports.MARKET, reports.PORTFOLIO)
    key = fingerprint([batch["origin"], batch["kind"], batch["frozen_at"], list(batch["curves"])])
    records = (scope.read_score(path, key) for path in scope.scores(home(root), key))
    matches = [s for s in records if s["revision"] == revision and s.get("user_hourly_batch") is None]
    if len(matches) != 1:
        raise ValueError("海南午间留样缺少唯一的指定修订结算评分")
    score = matches[0]
    as_of = datetime.fromisoformat(score["as_of"])
    users = batch["curves"][NOON_METHOD].keys()
    if (any(score[k] != batch[k] for k in ("kind", "origin", "frozen_at"))
            or not valid_revision(score["revision"]) or set(score["scores"]) != {NOON_METHOD}
            or type(score["covered"]) is not int or not score["covered"] or not score["issues"].keys() <= users
            or score["covered"] != len(users) - len(score["issues"])
            or score["status"] != ("incomplete" if score["issues"] else "scored")
            or as_of.utcoffset() is None or as_of.astimezone(LOCAL).date() <= date.fromisoformat(batch["origin"]["day"])
            or not datetime.fromisoformat(score["available_at"]) <= as_of <= datetime.fromisoformat(score["checked_at"])):
        raise ValueError("海南午间评分与冻结来源不一致")
    return score
