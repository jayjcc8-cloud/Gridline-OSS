"""Weights for one common Guangdong hourly weather curve."""

from collections import defaultdict
from datetime import datetime
from decimal import Decimal

from psycopg.rows import dict_row

from ...portfolio.scope import member_scope_issue, relation_active
from ...amounts import exact_sum
from ...versions import fingerprint
from .. import LOCAL
from ..city_weights import WeatherWeightGap, observed_city_weights
from . import store
from ..history import curve_issue


# Guangdong Statistical Yearbook 2025, table 7-7, column 2024, in 100 million kWh.
# The provincial total includes unallocated losses. Normalize the 21 city figures.
_CITY_DATA = (
    ("440100", "广州", "1280.71"), ("440200", "韶关", "184.62"), ("440300", "深圳", "1214.88"),
    ("440400", "珠海", "275.00"), ("440500", "汕头", "293.88"), ("440600", "佛山", "856.52"),
    ("440700", "江门", "391.66"), ("440800", "湛江", "320.65"), ("440900", "茂名", "183.26"),
    ("441200", "肇庆", "252.46"), ("441300", "惠州", "610.60"), ("441400", "梅州", "130.90"),
    ("441500", "汕尾", "88.37"), ("441600", "河源", "134.07"), ("441700", "阳江", "183.01"),
    ("441800", "清远", "285.56"), ("441900", "东莞", "1118.32"), ("442000", "中山", "401.99"),
    ("445100", "潮州", "134.16"), ("445200", "揭阳", "269.14"), ("445300", "云浮", "121.31"),
)
CITY_NAMES = {"GD_" + code: name for code, name, _ in _CITY_DATA}
USES_PROFILE_RELEASES = True
METER_CITIES = CITY_NAMES
RETAIL_PORTFOLIO = "广东零售"
MANUAL_DEFAULTS = {RETAIL_PORTFOLIO: "roster_city_actuals"}
ROSTER_WEIGHT_BASES = {"portfolio_actuals", "roster_city_actuals"}
MANUAL_WEIGHT_OPTIONS = {
    "portfolio_actuals": "组合最近完整实绩",
    "roster_city_actuals": "名单城市实绩占比（试算）",
    "published_city_consumption": "全省公开用电占比（试算）",
}
ROSTER_PROFILE_SOURCE = "广东交付日名单 × 旧库档案初判城市 × 最近到件日分户实绩（试算）"
_PUBLIC_AT = "2025-12-10T00:00:00+08:00"


def _member_cities(roster, members, scope, day):
    locations = defaultdict(set)
    for row in (roster or {}).get("relations", ()):
        if (row["scope"] == scope and row["user_code"] in members and relation_active(row, day)):
            code = row.get("weather_city_id")
            locations[row["user_code"]].add(code if code in CITY_NAMES and row.get("weather_city_evidence") else None)
    return {user: next(iter(values)) for user, values in locations.items() if len(values) == 1 and None not in values}


def _daily_mwh(row):
    if curve_issue(row, 24) is not None:
        return None
    total = exact_sum(row["amounts"])
    return total if Decimal(total) >= 0 else None


def published_weights(cutoff):
    if cutoff < datetime.fromisoformat(_PUBLIC_AT):
        raise WeatherWeightGap("截止时尚无该版公开城市用电权重", {"basis": "published_city_consumption", "available_at": _PUBLIC_AT})
    return {"version": "gd-yearbook-2025-table7-7-col2024-v1", "basis": "published_city_consumption",
            "source": "广东统计年鉴 2025 · 表 7-7 各市电力消费量 · 2024 年列",
            "source_url": "https://stats.gd.gov.cn/gdtjnj/content/post_4810393.html",
            "available_at": _PUBLIC_AT, "unit": "亿千瓦时", "city_names": CITY_NAMES,
            "cities": {"GD_" + code: value for code, _, value in _CITY_DATA}}


def province_weights(*, cutoff, members, history, meter_scope, delivery_date, weight_basis,
                     roster, source, invalid_members=()):
    if cutoff.utcoffset() is None:
        raise ValueError("城市权重的资料截止需要明确时区")
    if weight_basis == "published_city_consumption":
        return published_weights(cutoff)
    if weight_basis != "portfolio_actuals":
        raise ValueError("未知的省级天气权重口径")
    users = set(members)
    cities = _member_cities(roster, users, meter_scope, delivery_date.isoformat())
    issues = sorted(set(invalid_members) & users)
    missing_city = sorted(users - cities.keys())
    coverage = {"expected_users": len(users), "mapped_users": len(cities), "missing_city_users": missing_city,
                "scope_conflict_users": issues}
    evidence = {"basis": weight_basis, "source": "冻结名单最近完整实绩日的分市电量",
                "roster_version": (roster or {}).get("roster_version"), "settlement_revision": source["revision"],
                "snapshot_id": source["snapshot_id"], "coverage": coverage, "unit": "MWh", "city_names": CITY_NAMES}
    # Keep the same observation date and full membership across cities, including measured zeroes.
    end = min(delivery_date, cutoff.astimezone(LOCAL).date())
    days = sorted({d for u in users for d in history.get(u, {}) if d < end}, reverse=True)
    amounts = {}
    if days:
        for day in days:
            amounts = {u: _daily_mwh(history.get(u, {}).get(day)) for u in users}
            missing = sorted(u for u, value in amounts.items() if value is None)
            if day == days[0]:
                coverage.update(latest_observed_date=day.isoformat(), latest_missing_actual_users=missing,
                                missing_actual_users=missing)
            if not missing:
                evidence["observation_date"] = day.isoformat()
                coverage["missing_actual_users"] = []
                break
    else:
        coverage["missing_actual_users"] = sorted(users)
    reasons = []
    if not users:
        reasons.append("名单内没有用户")
    if missing_city:
        reasons.append(f"{len(missing_city)}/{len(users)} 户缺少经核实的计量用电城市")
    if issues:
        reasons.append(f"{len(issues)} 户计量范围有冲突")
    if not evidence.get("observation_date"):
        reasons.append("回看窗口内没有全名单 24 段实绩齐全且日电量非负的共同日期")
    if reasons:
        raise WeatherWeightGap("；".join(reasons), evidence)
    by_city = defaultdict(list)
    for user, amount in amounts.items():
        by_city[cities[user]].append(amount)
    raw_weights = {city: exact_sum(by_city[city]) or "0" for city in CITY_NAMES}
    if not any(Decimal(v) > 0 for v in raw_weights.values()):
        raise WeatherWeightGap("最近完整日的名单实绩合计为零，无法计算城市占比", evidence)
    timestamps = [source["available_at"], source["semantics_available_at"]]
    timestamps.extend(row["known_at"] for row in roster["sources"])
    evidence.update(cities=raw_weights, available_at=max(map(datetime.fromisoformat, timestamps)).isoformat(),
                    member_amounts={u: {"city_id": cities[u], "mwh": amounts[u]} for u in sorted(users)})
    return {**evidence, "version": "portfolio-weather-" + fingerprint(evidence)}


def profile_city_weights(connection, cutoff, delivery_date, source, release, *, roster=None, excluded=(), invalid_members=()):
    evidence = {"basis": "roster_city_actuals" if roster is not None else "profile_sample_actuals",
                "source": ROSTER_PROFILE_SOURCE if roster is not None else "旧库初判城市 × 最近到件日分户实绩（试算）",
                "settlement_revision": source["revision"], "snapshot_id": source["snapshot_id"],
                "city_names": CITY_NAMES, "unit": "MWh"}
    if roster is not None:
        members = set(roster["members"])
        active = members.difference(excluded)
        evidence.update(roster_version=roster["roster_version"], roster_members=len(members), active_members=len(active))
    if release is None:
        raise WeatherWeightGap("资料截止时尚无已发布的广东用户城市档案", evidence)
    day, rows = store.latest_sample_rows(connection, source, min(delivery_date, cutoff.astimezone(LOCAL).date()))
    city_ids = {name: code for code, name in CITY_NAMES.items()}
    with connection.cursor(row_factory=dict_row) as cur:
        entries = cur.execute("""
            SELECT electricity_user_code, city FROM gd_settlement.profile_entries WHERE release_id = %s
        """, (release["release_id"],))
        cities = {r["electricity_user_code"]: city_ids.get(r["city"]) for r in entries}
    timestamps = [release["published_at"], datetime.fromisoformat(source["available_at"]),
                  datetime.fromisoformat(source["semantics_available_at"])]
    if roster is not None:
        received = {row["user_code"] for row in rows}
        conflicts = set(invalid_members)
        evidence.update(profile_city_users=sum(bool(cities.get(code)) for code in active),
                        scope_conflict_users=sorted(conflicts), missing_roster_users=sorted(active - received),
                        outside_users=len(received - members))
        eligible = active - conflicts
        rows = [r for r in rows if r["user_code"] in eligible]
        timestamps.extend(datetime.fromisoformat(s["known_at"]) for s in roster["sources"])
    evidence.update(profile_release=release["release_id"], observation_date=day.isoformat() if day else None,
                    available_at=max(timestamps).isoformat())
    return observed_city_weights(rows, cities, evidence)


def gap_identity(basis):
    sources = {"roster_city_actuals": ROSTER_PROFILE_SOURCE,
               "published_city_consumption": "广东统计年鉴 2025 · 表 7-7"}
    return {"basis": basis, "source": sources.get(basis, "冻结名单最近完整实绩日的分市电量")}


def comparison_weights(connection, delivery_date, cutoff, basis, roster):
    if basis == "published_city_consumption":
        return published_weights(cutoff)
    raise ValueError("历史结算样本没有经核实的用电城市名单，无法计算组合实绩权重")


def frozen_source(connection, source):
    with connection.cursor(row_factory=dict_row) as cur:
        record = cur.execute("SELECT date_from, date_to FROM gd_settlement.archive_snapshots WHERE snapshot_id=%s",
                             (source["snapshot_id"],)).fetchone()
    if not record:
        raise ValueError("缺少本版预测冻结的结算实绩")
    if "window_start" in source:
        record.update(date_from=source["window_start"], date_to=source["window_end"])
    return {**source, **record}


def profile_release(connection, cutoff, revision, basis, original):
    if basis != "roster_city_actuals":
        return None
    same_basis = original.get("basis") == basis
    release_id = original.get("profile_release") if same_basis else None
    if not same_basis or release_id is not None:
        return store.published_profile_release(connection, cutoff, revision, release_id)


def roster_weights(connection, portfolio, delivery_date, cutoff, source, roster, *, basis, excluded, release):
    members = sorted(set(roster["members"]).difference(excluded))
    issues = [u for u in members if member_scope_issue(roster, u, source["meter_scope"])]
    if basis == "roster_city_actuals":
        return profile_city_weights(connection, cutoff, delivery_date, source, release,
                                    roster=roster, excluded=excluded, invalid_members=issues)
    history = store.portfolio_weight_history(connection, source, cutoff.astimezone(LOCAL).date(), members)
    return province_weights(cutoff=cutoff, delivery_date=delivery_date, members=members, history=history,
                            invalid_members=issues, meter_scope=source["meter_scope"], weight_basis=basis,
                            roster=roster, source=source)
