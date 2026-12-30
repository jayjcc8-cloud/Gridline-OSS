"""Public v1 daily summaries shared by the inspector and CLI. No business configuration or DB imports."""

from datetime import date, datetime
from pathlib import Path
import re

from .daily_archive import PERIOD_ID, PRODUCTS


PRODUCT_IDS = tuple(Path(name).stem for name in PRODUCTS)
ACTUALS = ("arrival", "anomalies", "review")
EXIT = {"failed": 1, "incomplete": 1, "blocked": 2, "gaps": 2, "pending": 2, "ready": 0, "verified": 0}
READINESS = ("ready", "pending", "blocked")
VERIFICATION = ("unverified", "verified", "gaps", "incomplete", "failed")
COUNTS = ("expected_users", "received_users", "complete_users", "missing_users", "scope_users",
          "missing_hours", "excluded_users", "zero_users")
CANDIDATE = re.compile(r"FC_[0-9a-f]{64}")
ADOPTION = re.compile(r"(?:AD|TR)_[0-9a-f]{32}")


def valid_rolling_period(start, end):
    """A rolling delivery starts tomorrow and covers two to seven consecutive dates."""
    return 1 <= (end - start).days <= 6


def worst_status(states):
    """Combine separate products or calendar days by severity, never by exit code."""
    return min(states, key=tuple(EXIT).index)


def new_day(market, delivery_date, period_end, review_date=None, expected_arrival_date=None):
    day = dict(market=market, portfolio=None, delivery_date=str(delivery_date), period_end=str(period_end),
               cutoff=None, as_of=None, forecast_revision=None, forecast_trial=None, latest_load_date=None,
               model_coverage="unverified", forecast_basis="scheduled_candidate", candidate_id=None, period_id=None,
               adoption="unverified", latest_arrival_date=None, arrival_date=None, expected_arrival_status="unverified",
               expected_arrival_date=str(expected_arrival_date) if expected_arrival_date else None,
               review_date=str(review_date) if review_date else None, review_cutoff=None, settlement_revision=None,
               review_candidate_id=None, review_adoption_id=None, review_algorithm_id=None, coverage=None,
               archive=None, readiness="ready", verification="unverified", delivery="unverified")
    items = {key: dict(product=key, status="ready", reasons=[], blocking_dates=[],
                       readiness="ready", verification="unverified") for key in PRODUCT_IDS}
    return day, items


def public_coverage(counts):
    """Expose counts only, even if settlement diagnostics grow new fields."""
    if (counts["status"] not in ("complete", "partial", "no_data")
            or any(type(counts[key]) is not int or counts[key] < 0 for key in COUNTS)):
        raise ValueError("invalid coverage")
    return {key: counts[key] for key in (*COUNTS, "status")}


def failed_day(market, start, end, review_date=None, expected_arrival_date=None, *,
               latest=False, reason="inspection_failed", blocked=False):
    day, items = new_day(market, start, end, review_date, expected_arrival_date)
    if latest:
        day["forecast_basis"] = "latest_candidate"
    status = "blocked" if blocked else "failed"
    for item in items.values():
        item.update(status=status, readiness="blocked", reasons=[reason])
    return dict(day, status=status, readiness="blocked", issues=[reason], products=list(items.values()))


def _codes(values):
    return isinstance(values, list) and all(re.fullmatch("[a-z][a-z0-9_]*", code) for code in values)


def _valid_state(item):
    return item["status"] in EXIT and item["readiness"] in READINESS and item["verification"] in VERIFICATION


def _complete_coverage(counts):
    return (counts is not None and counts["status"] == "complete"
            and 0 < counts["expected_users"] == counts["received_users"] == counts["complete_users"]
            and not (counts["missing_users"] or counts["missing_hours"] or counts["scope_users"])
            and counts["zero_users"] <= counts["complete_users"])


def usable_partial(counts):
    """Partial plans need a complete in-scope sample. Never certify full coverage with this rule."""
    if not counts or counts["status"] != "partial" or counts["scope_users"]:
        return False
    expected, received, complete = (counts[k] for k in ("expected_users", "received_users", "complete_users"))
    return (0 < complete <= received <= expected and complete < expected
            and counts["missing_users"] == expected - received and counts["zero_users"] <= complete
            and 24 * counts["missing_users"] <= counts["missing_hours"] <= 24 * (expected - complete))


def validate(day, action, market, portfolio, start, end, expected_arrival_date=None, *,
             review_date=None, revision=None, review_candidate=None, review_adoption=None, latest_cutoff=None):
    """Reject private fields, wrong calendar slots and contradictory success before emitting a day."""
    expected, items = new_day(market, start, end, expected_arrival_date=expected_arrival_date)
    if latest_cutoff is not None:
        expected["forecast_basis"] = "latest_candidate"
        if (day["cutoff"] != day["as_of"] or datetime.fromisoformat(day["cutoff"]) != latest_cutoff
                or not valid_rolling_period(start, end)):
            raise ValueError("unexpected latest forecast window")
    fixed = ("market", "delivery_date", "period_end", "delivery", "adoption", "forecast_basis", "model_coverage",
             "expected_arrival_date")
    if (day.keys() != expected.keys() | {"status", "issues", "products"} or not _valid_state(day)
            or any(day[key] != expected[key] for key in fixed)
            or day["expected_arrival_status"] not in ("unverified", "received", "missing")
            or (expected_arrival_date is None and day["expected_arrival_status"] != "unverified")
            or day["portfolio"] not in (None, portfolio) or not _codes(day["issues"])):
        raise ValueError("invalid day receipt")
    products = day["products"]
    if len(products) != len(items) or {p["product"] for p in products} != items.keys():
        raise ValueError("invalid product set")
    for item in products:
        if (item.keys() != items[item["product"]].keys() or not _valid_state(item) or not _codes(item["reasons"])
                or not isinstance(item["blocking_dates"], list)
                or any(date.fromisoformat(d).isoformat() != d for d in item["blocking_dates"])):
            raise ValueError("invalid product receipt")
    if day["coverage"] is not None and day["coverage"] != public_coverage(day["coverage"]):
        raise ValueError("unexpected coverage field")
    for key, pattern in (("candidate_id", CANDIDATE), ("review_candidate_id", CANDIDATE),
                         ("review_adoption_id", ADOPTION), ("review_algorithm_id", r"AF_hainan_[0-9a-f]{64}"),
                         ("period_id", PERIOD_ID), ("archive", str(start) + r"(?:-[0-9a-f]{16}){1,2}")):
        if day[key] is not None and not re.fullmatch(pattern, day[key]):
            raise ValueError("invalid evidence reference")
    for name in ("cutoff", "as_of", "review_cutoff"):
        if day[name] is not None and datetime.fromisoformat(day[name]).utcoffset() is None:
            raise ValueError("timezone required")
    for name in ("review_date", "arrival_date", "expected_arrival_date", "latest_arrival_date", "latest_load_date"):
        if day[name] is not None and date.fromisoformat(day[name]).isoformat() != day[name]:
            raise ValueError("invalid business date")
    for name in ("forecast_revision", "settlement_revision"):
        if day[name] is not None and (type(day[name]) is not int or not 1 <= day[name] <= 2147483647):
            raise ValueError("invalid revision")
    if day["forecast_trial"] is not None and type(day["forecast_trial"]) is not bool:
        raise ValueError("invalid trial flag")
    # Blocked inspections can lack a source, but must never substitute a different one.
    requested = review_candidate or review_adoption
    sources = [day[k] for k in ("review_algorithm_id", "review_candidate_id", "review_adoption_id") if day[k]]
    if ((review_date and day["review_date"] not in (None, str(review_date)))
            or (revision is not None and day["settlement_revision"] not in (None, revision))
            or len(sources) > 1 or (requested and sources and sources[0] != requested)):
        raise ValueError("inconsistent review identity")
    if EXIT[day["status"]] == 0:
        success, verified = ("ready", "unverified") if action == "plan" else ("verified", "verified")
        partial = action == "plan" and usable_partial(day["coverage"])
        warnings = ["settlement_partial"] if partial else []
        required = ("cutoff", "as_of", "forecast_revision", "settlement_revision", "candidate_id",
                    "review_cutoff", "review_date")
        if (any(day[key] is None for key in required) or not sources
                or not (partial or _complete_coverage(day["coverage"]))
                or day["arrival_date"] != day["review_date"] or day["review_date"] >= str(start)
                or datetime.fromisoformat(day["as_of"]) > datetime.fromisoformat(day["cutoff"])
                or (action == "status" and not (day["archive"] and day["period_id"]))):
            raise ValueError("missing or inconsistent success evidence")
        if (day["portfolio"] != portfolio or day["issues"] != warnings
                or (expected_arrival_date is not None and day["expected_arrival_status"] != "received")
                or any(p["status"] != success or p["readiness"] != "ready" or p["verification"] != verified
                       for p in [day, *products])
                or any(p["blocking_dates"] or p["reasons"] != (warnings if p["product"] in ACTUALS else [])
                       for p in products)):
            raise ValueError("contradictory success receipt")
