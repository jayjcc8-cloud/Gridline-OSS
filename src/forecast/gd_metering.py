"""Guangdong high-supply/low-metering adjustments on the prediction copy only."""

from datetime import date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import json
from statistics import median

from ..local_db import ROOT
from ..markets.history import curve_issue, window_history
from ..modeling.preprocessing import export_error
from .gd_inference import MODEL

DAY = timedelta(days=1)
START_FILE = "forecast-schedule/gd-hour-blend-start.json"
START_DIGEST = None  # No private revision is authorized by this distribution.
PLAN = None  # No private revision is authorized by this distribution.


def starting_profiles(day, cutoff):
    """Pre-launch ordinary estimates are allocation weights only, never official forecasts."""
    if day != date(2026, 12, 31):
        return {}
    if START_DIGEST is None:
        raise ValueError("未提供授权的广东计量底稿")
    raw = (ROOT / ".local" / START_FILE).read_bytes()
    if sha256(raw).hexdigest() != START_DIGEST:
        raise ValueError("广东启用前分摊底稿不符")
    return {(code, date.fromisoformat(stamp)): ({"simulation": row["source"], "known_at": row["known_at"],
                                               "through": row["through"]}, values)
            for stamp, row in json.loads(raw, parse_float=Decimal).items()
            if datetime.fromisoformat(row["known_at"]) <= cutoff for code, values in row["ordinary"].items()}


def _previous_ends(day):
    for _ in range(4):
        day = day.replace(day=1) - DAY
        yield day


def _ordinary(actuals, day):
    refs = [day - i*7*DAY for i in range(1, 5)]
    if all(d in actuals for d in refs):
        return list(map(median, zip(*(actuals[d] for d in refs), strict=True)))


def _curve(values):
    return list(map(str, values))


class Metering:
    def __init__(self):
        if PLAN is None:
            raise ValueError("未提供授权的广东计量底稿")
        data = (ROOT / ".local" / MODEL / "metering.json").read_bytes()
        if sha256(data).hexdigest() != PLAN:
            raise ValueError("广东高供低计样本清单校验失败")
        self.plan = {(r["c"], date.fromisoformat(r["d"])): r for r in json.loads(data, parse_float=Decimal)}
        self.codes = {code for code, _ in self.plan}
        self.increments = {}
        self.restored = {}

    def restore(self, conn, day, cutoff, revision, through, history, members):
        ends = list(_previous_ends(day))
        codes = sorted(self.codes.intersection(members))
        if not codes or through < min(ends):
            return
        raw = window_history(conn, min(ends)-28*DAY, through, revision, cutoff, codes, market="guangdong")
        for code in codes:
            rows = raw.get(code, {})
            actuals = {d: r["amounts"] for d, r in rows.items() if not curve_issue(r, 24)
                       and not export_error("guangdong", d, r["amounts"])}
            increments = self.increments[code] = {}
            for d in ends:
                if d not in actuals:
                    continue
                current = actuals[d]
                if frozen := self.plan.get((code, d)):
                    if list(map(float, current)) != list(map(float, frozen["raw"])):
                        raise ValueError(f"{code} {d} 结算已修订，请复核高供低计还原值")
                    normal = frozen["v"]
                else:
                    normal = _ordinary(actuals, d)
                if normal is None:
                    # Never use the uncorrected spike as an ordinary reference.
                    history.get(code, {}).pop(d, None)
                    continue
                increments[str(d)] = str(sum(current)-sum(normal))
                if d in history.get(code, {}):
                    self.restored.setdefault(code, {})[str(d)] = dict(raw=_curve(current), normal=_curve(normal))
                    history[code][d]["amounts"] = normal

    def apply(self, users, window, previous):
        """Freeze the allocation basis, including proxies for unsettled days."""
        day = window.day
        if (day + DAY).day != 1:
            return {}
        report = {}
        for user in users:
            code = user["user_code"]
            if code not in self.codes:
                continue
            if "gd_loss" in user:
                raise ValueError("高供低计变损不得重复加入")
            past = self.increments.get(code, {})
            item = report[code] = dict(increments=past, added="0")
            if user["gap"] or user.get("zeroed"):
                item["reason"] = "缺样或置零"
                continue
            if len(past) != 4:
                item["reason"] = "近四个月末样本不全"
                continue
            extra = median(map(Decimal, past.values()))
            if extra <= 0:
                item["reason"] = "历史增量中位数非正"
                continue
            valid = {d: window.history[code][d]["amounts"] for d in window.valid[code]}
            ordinary = list(map(Decimal, user["values"]))
            profile = ordinary.copy()
            sources = {}
            for n in range(1, day.day):
                d = day.replace(day=n)
                if d in valid:
                    values = valid[d]
                elif (code, d) in previous:
                    key, values = previous[code, d]
                    sources[str(d)] = key
                else:
                    refs = [d - 7*i*DAY for i in range(1, 9) if d - 7*i*DAY in valid][:4]
                    if not refs:
                        raise ValueError(f"{code} 缺少 {d} 变损分配依据")
                    sources[str(d)] = list(map(str, refs))
                    values = list(map(median, zip(*(valid[r] for r in refs), strict=True)))
                profile = [v+w for v, w in zip(profile, values, strict=True)]
            if min(profile) < 0 or sum(profile) <= 0:
                raise ValueError(f"{code} 当月分时电量不能分配变损")
            user["gd_loss"] = dict(month_profile=_curve(profile), added=str(extra), sources=sources)
            user["values"] = _curve([add_loss(v, user["gd_loss"], h) for h, v in enumerate(ordinary)])
            item["added"] = str(extra)
        return report


def add_loss(value, loss, hour):
    profile = list(map(Decimal, loss["month_profile"]))
    return value + Decimal(loss["added"]) * profile[hour] / sum(profile)
