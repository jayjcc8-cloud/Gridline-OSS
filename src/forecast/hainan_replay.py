"""Read-only reconstruction at historical cutoffs. Never capture, adopt or sync."""

from datetime import datetime
from decimal import Decimal
import json
from pathlib import Path

from ..amounts import exact_sum
from ..local_db import local_connection
from ..markets import LOCAL, read_snapshot
from ..markets.hainan import forecast_load, store
from ..markets.hainan.profile_roster import PORTFOLIO
from ..versions import fingerprint
from . import candidates, periods
from .daily_reports import sheet_values


PINS = Path(__file__).with_name("hainan_replays.json")


class ReplayMismatch(ValueError):
    """A fixed error code, never a source row or private path."""


def _check(ok, code):
    if not ok:
        raise ReplayMismatch(code)


def _period(conn, day, period_id):
    """Only a verified single-edit child may overlay its immutable parent."""
    row = conn.execute("SELECT header, evidence FROM forecast.periods WHERE period_id=%s",
                       (period_id,)).fetchone()
    _check(row, "replay_period_missing")
    parent = row["header"].get("parent_period_id")
    header, daily = periods.frozen_daily(conn, parent or period_id)
    changes = {}
    if parent:
        evidence = row["evidence"]
        edits = evidence.get("adjustments", {})
        changes = edits.get(str(day), {})
        _check(evidence["daily"] == daily and list(edits) == [str(day)] and len(changes) == 1,
               "replay_adjustment_mismatch")
        user, change = next(iter(changes.items()))
        _check("PF_" + fingerprint([parent, str(day), user, change]) == period_id,
               "replay_adjustment_mismatch")
    return header["params"]["max_gap_days"], daily[str(day)], changes


def _forecast(conn, day, pin):
    cutoff = datetime.fromisoformat(pin["cutoff"]).astimezone(LOCAL)
    changes = {}
    if pin["method"] == candidates.SIMILAR_METHOD:
        limit, saved = None, None
        if period_id := pin.get("period_id"):
            limit, saved, changes = _period(conn, day, period_id)
        candidate, _ = candidates.similar_candidate(conn, "hainan", PORTFOLIO, day, cutoff,
                                                     persist_roster=False, max_gap_days=limit)
        _check(saved is None or saved == candidate, "replay_period_mismatch")
        origin = candidate["reference_source"]["origin"]
        users = {r["user_code"]: r["values"] for r in candidate["users"] if not r["gap"]}
        _check(len(users) == len(candidate["users"]) and changes.keys() <= users.keys(),
               "replay_coverage_mismatch")
        users.update({code: change["values"] for code, change in changes.items()})
    else:
        from ..modeling import hainan_forward

        batch = hainan_forward.replay_primary(conn, day, cutoff, pin["method"])
        origin = batch["origin"]
        users = batch["curves"][hainan_forward.PRIMARY]
    _check(origin["day"] == str(day) and datetime.fromisoformat(origin["cutoff"]) == cutoff
           and origin["input_revision"] == pin["input_revision"] and origin["last"] == pin["load_through"]
           and fingerprint(origin["roster_version"]) == pin["roster_sha256"], "replay_input_mismatch")
    return users, len(changes)


def _actual(conn, day, pin):
    if "ledger_batch" in pin:
        selected = {str(day): pin["ledger_batch"]}
        rows = forecast_load.readings(conn, selected, datetime.now(LOCAL)).get(day)
        _check(rows, "replay_actual_missing")
        return {code: row["amounts"] for code, row in rows.items()}
    rows = store._user_days(conn, day, pin["settlement_revision"])
    return {row["user_code"]: row["amounts"] for row in rows}


def _hours(users, expected, field):
    # Check each customer before adding. Opposite errors must not cancel in the total.
    _check(users and all(len(v) == 24 and None not in v for v in users.values()), "replay_coverage_mismatch")
    curves = {k: [str(Decimal(x)) for x in v] for k, v in users.items()}
    _check(fingerprint(curves) == expected, f"replay_{field}_mismatch")
    return [exact_sum(h) for h in zip(*curves.values(), strict=True)]


def replay(day, portfolio):
    pin = json.loads(PINS.read_text(encoding="utf-8")).get(str(day))
    _check(pin and portfolio == PORTFOLIO, "replay_not_registered")
    with read_snapshot(local_connection(autostart=False), "hainan") as conn:
        forecast, adjusted = _forecast(conn, day, pin)
        actual = _actual(conn, day, pin)
    _check(actual.keys() <= forecast.keys(), "replay_coverage_mismatch")
    evidence = ("frozen_period" if "period_id" in pin else
                "advance_sample" if pin["method"] == candidates.SIMILAR_METHOD else "algorithm_reconstruction")
    values = sheet_values("hainan", _hours(forecast, pin["forecast_sha256"], "forecast"),
                          _hours(actual, pin["actual_sha256"], "actual"))
    return dict(market="hainan", portfolio=portfolio, kind="review", date=str(day), **values,
                inputs={k: v for k, v in pin.items() if not k.endswith("_sha256")},
                coverage=dict(forecast=len(forecast), actual=len(actual), missing=len(forecast) - len(actual)),
                forecast_evidence=evidence, adjusted_users=adjusted, comparison="portfolio_minus_observed")
