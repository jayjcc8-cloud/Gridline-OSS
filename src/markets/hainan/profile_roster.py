"""Hainan customer attributes and city weights from the dated retail roster."""

from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal

from psycopg.rows import dict_row

from ...amounts import exact_sum
from ...portfolio.rosters import resolve
from ...portfolio.scope import relation_active
from ..city_weights import WeatherWeightGap, observed_city_weights
from ..history import curve_issue, observed_bounds
from . import store
from .weather_locations import CITY_NAMES

PORTFOLIO = "海南零售"
CONTRACT_BASE = "HN-RETAIL-20270101"
BASIS = "roster_city_actuals"
SOURCE = "海南名单所在城市 × 最近到件日分户实绩（试算）"


def contract_roster(roster):
    return (roster.get("market"), roster.get("portfolio"), roster.get("baseline_id")) == (
        "hainan", PORTFOLIO, CONTRACT_BASE)


def active_profiles(roster):
    by_user = defaultdict(list)
    for row in roster["relations"]:
        if (row["user_code"] in roster["conflicts"] or row["scope"] != store.METER_SCOPE
                or not relation_active(row, roster["delivery_date"])):
            continue
        by_user[row["user_code"]].append(row)
    profiles = {}
    for code, records in by_user.items():
        if len(records) == 1:
            record = records[0]
            profiles[code] = {**(record.get("profile") or {}), "source_row": record["source_row"],
                              "valid_from": record["valid_from"], "valid_to": record["valid_to"]}
    return profiles


def history_limits(roster):
    """First comparable reading per changed account. Unresolved pairs have no eligible history."""
    if not contract_roster(roster):
        return {}
    return {u: None if p.get("history_review") else date.fromisoformat(p["history_start"])
            for u, p in active_profiles(roster).items() if p.get("history_review") or p.get("history_start")}


def _city_split_rows(rows, profiles, account_rows):
    """Attach per-city portions for users whose roster profile maps 户号 to cities."""
    grouped = defaultdict(list)
    for account_row in account_rows:
        grouped[account_row["user_code"]].append(account_row)
    result = []
    for row in rows:
        code = row["user_code"]
        mapping = profiles.get(code, {}).get("account_cities")
        if not isinstance(mapping, dict) or not mapping:
            result.append(row)
            continue
        accounts = grouped.get(code, [])
        if (curve_issue(row, 24) is not None or not accounts
                or any(curve_issue(account_row, 24) is not None for account_row in accounts)):
            result.append({**row, "record_status": "PARTIAL"})
            continue
        parts = defaultdict(list)
        for account_row in accounts:
            city = mapping.get(account_row["account"])
            if city not in CITY_NAMES:
                city = None
            parts[city].extend(account_row["amounts"])
        splits = {city: Decimal(exact_sum(values)) for city, values in parts.items()}
        # A positive user total can still hide a negative weight in another city.
        expected = Decimal(exact_sum(row["amounts"]))
        if Decimal(exact_sum(splits.values())) != expected or (expected >= 0 and min(splits.values()) < 0):
            result.append({**row, "record_status": "PARTIAL"})
            continue
        result.append({**row, "city_splits": splits})
    return result


def roster_weights(connection, portfolio, day, cutoff, source, roster=None, *, excluded=()):
    evidence = {"basis": BASIS, "source": SOURCE, "unit": source["unit"], "city_names": CITY_NAMES,
                "settlement_revision": source["revision"], "snapshot_id": source["snapshot_id"]}
    if roster is None:
        try:
            roster = resolve(connection, "hainan", portfolio, day, cutoff, persist=False)
        except ValueError as exc:
            raise WeatherWeightGap(str(exc), evidence) from exc
    members = set(roster["members"])
    active = members.difference(excluded)
    if not members:
        raise WeatherWeightGap("交付日没有生效的海南名单成员", evidence)
    with connection.cursor(row_factory=dict_row) as cur:
        before = min(day, cutoff.astimezone(store.LOCAL).date())
        latest = observed_bounds(cur, "hainan", before, source["revision"])["last"]
    all_rows = store._user_days(connection, latest, source["revision"]) if latest else []
    limits = history_limits(roster)
    rows = [row for row in all_rows if (code := row["user_code"]) in active
            and (code not in limits or limits[code] and latest >= limits[code])]
    profiles = active_profiles(roster)
    split_codes = sorted(code for code in active
                         if isinstance((entry := profiles.get(code, {})).get("account_cities"), dict)
                         and entry["account_cities"])
    locations = {code: entry.get("city_id") for code, entry in profiles.items() if entry.get("city_id") in CITY_NAMES}
    if split_codes and latest:
        account_rows = store._account_days(connection, latest, source["revision"], user_codes=split_codes)
        rows = _city_split_rows(rows, profiles, account_rows)
    evidence.update(profile_release=roster["baseline_id"], roster_members=len(members),
                    roster_sources={s["batch_id"]: s["normalized_source_sha256"] for s in roster["sources"]},
                    observation_date=latest.isoformat() if latest else None,
                    missing_roster_users=sorted(active - {r["user_code"] for r in rows}),
                    outside_users=sum(row["user_code"] not in members for row in all_rows),
                    available_at=max(datetime.fromisoformat(d) for d in
                                     [source["available_at"], source["semantics_available_at"],
                                      *(s["known_at"] for s in roster["sources"])]).isoformat())
    if split_codes:
        evidence["account_city_users"] = split_codes
    return observed_city_weights(rows, locations, evidence)


def model_directory(connection, source, cutoff, roster):
    attrs = active_profiles(roster)
    names = store._names(connection, source, source["revision"], roster["members"])
    for code in history_limits(roster):
        names[code] = " / ".join(attrs[code]["source_names"])
    return roster["baseline_id"], {
        u: (names.get(u), attrs.get(u, {}).get("city"), attrs.get(u, {}).get("city_id"))
        for u in roster["members"]
    }


def directory(connection, source, cutoff):
    return None, store.name_directory(connection, source["revision"])
