"""Read-only Hainan delivery planning and reconciliation. No scheduling, generation or adoption."""

from datetime import date, datetime, timedelta
from pathlib import Path

import psycopg
from psycopg.conninfo import make_conninfo

from . import daily_actuals, daily_archive, daily_forecasts, daily_forward, daily_receipt, daily_verify, primary
from .daily_archive import DeliveryError
from .daily_errors import preserve_transient
from .forecast import candidates, schedule
from .local_db import local_connection, read_snapshot
from .markets import LOCAL, day_facts, valid_revision
from .markets.day_types import known_day_type
from .markets.hainan import forecast_load, january, profile_roster, store
from .markets.hainan.profile_roster import active_profiles
from .markets.history import observed_bounds
from .modeling import forward_reports, pattern_inputs, similar_base
from .modeling.forward_archive import Scope
from .modeling.load_patterns import group
from .portfolio import rosters
from .portfolio.scope import sample_scope_issues
from .runtime import ROOT, check_write_paths


_ACTUALS = daily_receipt.ACTUALS
_AHEAD = ("day_ahead", "forecast")
_PREDICTIONS = (*_AHEAD, "multi_day")
_SOURCE_ERRORS = (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, ArithmeticError, EOFError)
_SCHEMA_ERRORS = (psycopg.errors.UndefinedTable, psycopg.errors.UndefinedColumn, psycopg.errors.InvalidSchemaName)
_EVIDENCE_ERRORS = _SOURCE_ERRORS + _SCHEMA_ERRORS + (psycopg.DataError,)


def connection(pilot_db):
    if primary.CONFIG and not primary.local_business():
        raise DeliveryError("海南日常交付禁止连接云端业务库")
    if pilot_db is None:
        return local_connection()
    if not daily_archive.valid_pilot_db(pilot_db):
        raise DeliveryError("隔离库名称无效，请使用 gridline_daily_pilot_YYYYMMDD_HHMM")
    return make_conninfo(local_connection(), dbname=pilot_db, application_name="gridline-daily-pilot")


def archive_target(portfolio, day, end, settings, candidate_id, review_day, revision, *,
            period_id=None, review_candidate=None, review_adoption=None, latest_cutoff=None):
    """Keep current checks, preflight and publication on the same archive identity."""
    cutoff = latest_cutoff or schedule.delivery_cutoff(day, settings)
    # Preserve the identity of historical scheduled archives, including their exact key set.
    basis = {"forecast_basis": "latest_candidate"} if latest_cutoff else {}
    return dict(market="hainan", portfolio=portfolio, delivery_date=str(day), cutoff=cutoff.isoformat(),
                candidate_id=candidate_id, period_id=period_id, period_start=str(day), period_end=str(end),
                period_cutoff=cutoff.isoformat(), review_date=str(review_day), settlement_revision=revision,
                review_cutoff=schedule.delivery_cutoff(review_day, settings).isoformat(),
                review_candidate_id=review_candidate, review_adoption_id=review_adoption, **basis)


def _mark(items, names, code, *, status="blocked", day=None):
    for name in names:
        item = items[name]
        if code not in item["reasons"]:
            item["reasons"].append(code)
        if day is not None and str(day) not in item["blocking_dates"]:
            item["blocking_dates"].append(str(day))
        if status in ("pending", "blocked"):
            item["readiness"] = daily_receipt.worst_status((item["readiness"], status))
        if status == "failed":
            item["verification"] = "failed"
        if item["status"] in ("ready", "pending") or status == "failed":
            item["status"] = status


def _finish(day, items):
    if day["expected_arrival_date"] and day["expected_arrival_status"] == "unverified":
        _mark(items, ("arrival",), "expected_arrival_unverified", day=day["expected_arrival_date"])
    day["readiness"] = daily_receipt.worst_status(item["readiness"] for item in items.values())
    status = day.get("status", day["verification"])
    if status in ("unverified", "verified"):
        status = daily_receipt.worst_status(item["status"] for item in items.values())
    return dict(day, status=status, products=list(items.values()),
                issues=sorted({code for item in items.values() for code in item["reasons"]}))


def _roster_issue(roster):
    if not roster or not roster["members"]:
        return "roster_missing"
    if roster["conflicts"]:
        return "roster_conflict"
    if sample_scope_issues(roster, store.METER_SCOPE):
        return "roster_scope_mismatch"
    return None


def _forecast_history(conn, day, items, start, as_of):
    """Use actual local receipts. A later settlement revision may only feed the review."""
    source = store.imported_source(conn, as_of)
    if not source:
        _mark(items, _PREDICTIONS, "forecast_settlement_missing")
        return None, None, None
    # An unavailable selection is distinct from a successful query with no eligible ledger batches.
    batches = None
    try:
        if (source["unit"], source["interval_semantics"], source["meter_scope"]) != (
                "MWh", "HOUR_STARTING", store.METER_SCOPE):
            _mark(items, _PREDICTIONS, "forecast_semantics_mismatch")
            return source, None, None
        revision = source["revision"]
        day.update(forecast_revision=revision, forecast_trial=not store.official_semantics(source))
        with conn.transaction():
            batches = forecast_load.batches(conn, start - timedelta(days=similar_base.WINDOW), as_of, revision)
            last = observed_bounds(conn, "hainan", as_of.date(), revision)["last"]
        if batches:
            last = max(last or date.min, date.fromisoformat(max(batches)))
        day["latest_load_date"] = str(last) if last else None
    except _EVIDENCE_ERRORS as exc:
        preserve_transient(exc)
        _mark(items, _PREDICTIONS, "forecast_inputs_unavailable")
        return source, None, batches
    return source, last, batches


def _weather(roster, delivery, last, as_of):
    """Necessary temperature vintages only. The model still has to test weighted coverage."""
    label = known_day_type(delivery, as_of)
    holiday = profile_roster.contract_roster(roster) and january.new_year(delivery, label)
    if group(label) in (None, "法") and not holiday:
        return "calendar_unavailable"
    first = delivery - timedelta(days=similar_base.WINDOW)
    if not last or last < first or last >= as_of.date():
        return "load_window_missing"
    calendar = {first + timedelta(days=i): known_day_type(first + timedelta(days=i), as_of)
                for i in range((last - first).days + 1)}
    if holiday:
        calendar, label = january.weekend_calendar(calendar), january.WEEKEND
    cities = {code: profile.get("city_id") for code, profile in active_profiles(roster).items()}
    observed, issued = pattern_inputs.weather_window("hainan", cities, delivery, as_of, calendar, 1,
                                                     require_receipts=True)
    active = [city for city, records in issued.items() if delivery in records]
    if not active:
        return "forecast_weather_missing"
    if sum(kind == label and any(d in observed.get(city, {}) for city in active)
           for d, kind in calendar.items()) < 2:
        return "reference_weather_insufficient"
    return None


def _forecast_rosters(conn, portfolio, start, end, as_of):
    """Only an ambiguous boundary needs the more expensive day-by-day resolution."""
    try:
        for delivery, roster in rosters.roster_days(conn, "hainan", portfolio, start, end, as_of):
            yield delivery, roster, None
        return
    except ValueError:
        # resolve_span computes all boundaries before returning any of them.
        pass
    for offset in range((end - start).days + 1):
        delivery = start + timedelta(days=offset)
        try:
            roster = rosters.resolve(conn, "hainan", portfolio, delivery, as_of, persist=False)
        except rosters.NoRosterBaseline:
            yield delivery, None, "roster_missing"
        except ValueError:
            yield delivery, None, "roster_conflict"
        else:
            yield delivery, roster, None


def _forecast_inputs(conn, day, items, start, end, as_of):
    try:
        with conn.transaction():
            source, last, batches = _forecast_history(conn, day, items, start, as_of)
    except _EVIDENCE_ERRORS as exc:
        preserve_transient(exc)
        source = last = batches = None
        _mark(items, _PREDICTIONS, "forecast_inputs_unavailable")
    history_ready = items["multi_day"]["readiness"] == "ready"
    portfolio = day["portfolio"]
    received = start_roster = None
    try:
        with conn.transaction():
            for delivery, roster, issue in _forecast_rosters(conn, portfolio, start, end, as_of):
                names = _PREDICTIONS if delivery == start else ("multi_day",)
                try:
                    issue = issue or _roster_issue(roster)
                    if not issue and received is None:
                        received = {r["batch_id"] for r in conn.execute("""
                            SELECT batch_id FROM portfolio.roster_batches
                            WHERE market='hainan' AND portfolio=%s AND imported_at<=%s
                        """, (portfolio, as_of)).fetchall()}
                    if not issue and (not roster["sources"] or any(
                            r["batch_id"] not in received or datetime.fromisoformat(r["known_at"]) > as_of
                            for r in roster["sources"])):
                        issue = "roster_receipt_unverified"
                    if not issue:
                        if delivery == start:
                            start_roster = roster
                        if history_ready:
                            issue = _weather(roster, delivery, last, as_of)
                except _SOURCE_ERRORS as exc:
                    preserve_transient(exc)
                    issue = "forecast_inputs_unavailable"
                if issue:
                    _mark(items, names, issue, day=delivery)
    except _EVIDENCE_ERRORS as exc:
        preserve_transient(exc)
        _mark(items, _PREDICTIONS, "roster_unavailable")
    return source, start_roster, batches


def _consistent_inputs(conn, frozen, evidence, cutoff):
    """Check available evidence without requiring newer optional fields in historical snapshots."""
    source, roster, batches = evidence
    inputs = frozen.get("input") or {}
    origin = (frozen.get("reference_source") or {}).get("origin") or {}
    if roster is not None:
        if frozen["roster_version"] != roster["roster_version"]:
            return False
        if "users" in frozen:
            daily_verify._forecast_members(frozen["users"], roster)
        if (frozen.get("coverage") or {}).get("members") not in (None, len(roster["members"])):
            return False
    if (origin.get("roster_version") not in (None, frozen["roster_version"])
            or origin.get("day") not in (None, frozen["delivery_date"])
            or origin.get("cutoff") is not None and datetime.fromisoformat(origin["cutoff"]) != cutoff):
        return False
    source = source or {}
    if any(source.get(key) is not None and inputs.get(key) not in (None, source[key])
           for key in ("meter_scope", "unit", "interval_semantics")):
        return False
    revisions = (source.get("revision"), frozen.get("settlement_revision"), inputs.get("revision"),
                 origin.get("input_revision"))
    snapshots = (source.get("snapshot_id"), inputs.get("snapshot_id"), origin.get("snapshot_id"))
    if any(len({value for value in values if value is not None}) > 1 for values in (revisions, snapshots)):
        return False
    if any(inputs.get(field) is not None and datetime.fromisoformat(inputs[field]) > cutoff
           for field in ("available_at", "semantics_available_at")):
        return False
    # Check frozen receipts even if the cutoff-specific ledger selection could not be computed.
    if batches is not None and any(day not in batches or batches[day] != batch
                                   for day, batch in origin.get("user_hourly_batches", {}).items()):
        return False
    daily_verify._january_reference(frozen, cutoff)
    _ledger_receipts(conn, origin, cutoff)
    return True


def _candidate(conn, dsn, day, items, start, cutoff, now, evidence):
    if now < cutoff:
        _mark(items, _PREDICTIONS, "before_cutoff", status="pending")
        return
    saved = schedule.saved_candidate(conn, day["portfolio"], start, cutoff, checked_at=now,
                                   latest=day["forecast_basis"] == "latest_candidate")
    if not saved:
        _mark(items, _AHEAD, "candidate_missing")
        return
    frozen = daily_forecasts.day_ahead(dsn, market="hainan", portfolio=day["portfolio"],
                                            delivery_date=start, cutoff=cutoff, candidate_id=saved)
    if (not daily_receipt.CANDIDATE.fullmatch(saved) or frozen["method"] != candidates.SIMILAR_METHOD
            or not cutoff <= datetime.fromisoformat(frozen["generated_at"]) <= now):
        raise ValueError("invalid daily candidate")
    day["candidate_id"] = saved
    try:
        consistent = _consistent_inputs(conn, frozen, evidence, cutoff)
    except _SCHEMA_ERRORS:
        _mark(items, _AHEAD, "forecast_inputs_unavailable", day=start)
        return
    except _EVIDENCE_ERRORS as exc:
        preserve_transient(exc)
        consistent = False
    if not consistent:
        # Keep the ID in the archive target. A contradictory version is not an absent candidate.
        _mark(items, _AHEAD, "candidate_inputs_mismatch", day=start)


def _ledger_receipts(conn, origin, cutoff):
    """Inspect immutable receipt metadata in one read. Payload arithmetic belongs to verification."""
    pins = origin.get("user_hourly_batches", {})
    if not pins:
        return
    before = cutoff.astimezone(LOCAL).date()
    if any(type(batch) is not int or batch <= 0 or date.fromisoformat(day) >= before
           for day, batch in pins.items()):
        raise ValueError("invalid ledger date or batch")
    with conn.transaction():
        rows = conn.execute("""
            SELECT b.id AS batch_id, b.date_from AS day, b.fetched_at, p.fetched_at AS summary_time
            FROM upstream_data.sync_batches b
            JOIN upstream_data.sync_batches p ON p.id=(b.checks->>'summary_batch_id')::bigint
                                            AND p.dataset='customer_hourly'
                                            AND b.date_from BETWEEN p.date_from AND p.date_to
            WHERE b.dataset='user_hourly' AND b.date_from=b.date_to AND b.id=ANY(%s::bigint[])
              AND b.checks->>'unit'='MWh' AND b.row_count>0 AND p.row_count>0
        """, (list(pins.values()),)).fetchall()
    if (len(rows) != len(pins) or {str(row["day"]): row["batch_id"] for row in rows} != pins
            or any(not row["summary_time"] <= row["fetched_at"] <= cutoff for row in rows)):
        raise ValueError("unavailable ledger receipt")


def _adopted_candidate(conn, saved):
    """Follow the recorded foreign key, including for a trial confirmed after delivery."""
    link = conn.execute("""
        SELECT mode, candidate_id FROM forecast.adoptions
        WHERE adoption_id=%s AND market='hainan' AND portfolio=%s AND delivery_date=%s
    """, (saved["adoption_id"], saved["portfolio"], saved["delivery_date"])).fetchone()
    daily_verify._fields(link, candidate_id=saved["candidate_id"], mode=saved["mode"])
    record = conn.execute("""
        SELECT generated_at, jsonb_build_object(
            'market',payload->'market', 'portfolio',payload->'portfolio', 'delivery_date',payload->'delivery_date',
            'scope',payload->'scope', 'unit',payload->'unit', 'roster_version',payload->'roster_version',
            'cutoff',payload->'cutoff', 'purpose',payload->'purpose', 'adoptable',payload->'adoptable',
            'input',payload->'input', 'settlement_revision',payload->'settlement_revision',
            'reference_source',jsonb_build_object('origin',payload#>'{reference_source,origin}')
        ) AS payload FROM forecast.candidates WHERE candidate_id=%s
    """, (link["candidate_id"],)).fetchone()
    model = record["payload"]
    if (model.get("purpose") == "historical_replay" or saved["mode"] == "official" and not model.get("adoptable")
            or record["generated_at"] > datetime.fromisoformat(saved["confirmed_at"])
            or any(model.get(k) != saved.get(k) for k in ("market", "portfolio", "delivery_date", "scope", "unit",
                                                          "roster_version", "cutoff", "input", "settlement_revision"))):
        raise ValueError("adoption candidate mismatch")
    return model


def _review_origin(conn, frozen, cutoff):
    model = frozen
    if frozen.get("adoption_id"):
        with conn.transaction():
            model = _adopted_candidate(conn, frozen)
    origin = (model.get("reference_source") or {}).get("origin") or {}
    if origin:
        daily_verify._fields(origin, day=model["delivery_date"], input_revision=model["settlement_revision"],
                             roster_version=model["roster_version"], snapshot_id=model["input"]["snapshot_id"])
        if (datetime.fromisoformat(origin["cutoff"]) != cutoff
                or datetime.fromisoformat(model["input"]["available_at"]) > cutoff):
            raise ValueError("review candidate inputs mismatch")
    return origin


def _algorithm_origin(day, roster, source, cutoff, now, algorithm):
    review = date.fromisoformat(day["review_date"])
    batch, _, score = daily_verify._frozen_algorithm(day["portfolio"], review, algorithm, source["revision"])
    daily_verify._algorithm_members(batch, roster)
    daily_verify._algorithm_score(score, source, batch)
    if (datetime.fromisoformat(batch["origin"]["cutoff"]) != cutoff
            or datetime.fromisoformat(score["checked_at"]) > now
            or batch.get("frozen_at") and datetime.fromisoformat(batch["frozen_at"]) > now):
        raise ValueError("review cutoff mismatch")
    return batch["origin"]


def primary_review(portfolio, day, *, checked_at=None):
    if daily_forward.uses_noon(ROOT, portfolio, day):
        return daily_forward.noon_primary(ROOT, day, checked_at)
    report = forward_reports.published(ROOT / ".local/forecast-validation", Scope("hainan", portfolio))
    rows = [r for r in (report or {}).get("rows", []) if r["day"] == str(day)
            and r["kind"] == "daily" and r["primary"]]
    if len(rows) != 1:
        return None
    if checked_at is not None and any(
            record.get("checked_at") and datetime.fromisoformat(record["checked_at"]) > checked_at
            for record in (report, rows[0])):
        return None
    return rows[0]


def _review_snapshot(dsn, target, *, checked_at=None):
    day = date.fromisoformat(target["review_date"])
    frozen = daily_forecasts.read_snapshot(dsn, "hainan", target["portfolio"], day,
                                           target["review_candidate_id"], target["review_adoption_id"])
    if checked_at is not None:
        # Trial confirmations may occur after delivery, but never after the inspection.
        stamp = "confirmed_at" if target["review_adoption_id"] else "generated_at"
        if datetime.fromisoformat(frozen[stamp]) > checked_at:
            raise DeliveryError("指定复盘版本在检查时尚不可用")
    target["review_cutoff"] = frozen["cutoff"]
    return frozen


def review_source(dsn, target, *, checked_at=None):
    """No substitution between a human decision, an unedited candidate and a scored forward sample."""
    if target["review_adoption_id"] or target["review_candidate_id"]:
        return _review_snapshot(dsn, target, checked_at=checked_at)["roster_version"], None
    day = date.fromisoformat(target["review_date"])
    row = primary_review(target["portfolio"], day, checked_at=checked_at)
    if not row:
        return None, "该日无唯一日前主批，按复盘日前一日的计划截止核对名单"
    cutoff = datetime.fromisoformat(row["cutoff"])
    if cutoff.utcoffset() is None or cutoff.astimezone(LOCAL).date() >= day:
        raise DeliveryError("日前主批资料截止时间无效")
    target["review_cutoff"] = row["cutoff"]
    method = daily_forward.method(row)
    if method == daily_forward.NOON_METHOD:
        try:
            daily_forward.check_noon_row(ROOT, day, row)
        except (OSError, ValueError, TypeError, KeyError, IndexError, ArithmeticError, EOFError) as exc:
            preserve_transient(exc)
            return None, "海南午间 D+1 研究留样与冻结原件或评分不符，复盘待核对"
    if row.get("revision") != target["settlement_revision"] or row.get("user_hourly_batch") is not None:
        if method == daily_forward.NOON_METHOD:
            return None, (f"海南午间 D+1 研究留样（{row['methods'][method]}，未采用）已冻结，"
                          f"缺少结算原件修订 {target['settlement_revision']} 的同户评分")
        return None, "该日主批未按指定结算修订评分，保留原名单截止，不替换数据来源"
    if (not row.get("algorithm_ids", {}).get(method) or not row.get("covered")
            or not row.get("scores", {}).get(method)):
        return None, "该日主批缺少可复核的同户评分"
    target["review_algorithm_id"] = row["algorithm_ids"][method]
    return None, None


def _review(conn, dsn, day, items, start, end, settings, now, requested, revision, candidate, adoption):
    source, _, _ = store.monitor_source(conn, revision, include_received_dates=True)
    selected = source["revision"]
    if ((revision is not None and revision != selected) or datetime.fromisoformat(source["available_at"]) > now
            or not store.imported_source(conn, now, selected)):
        raise ValueError("unavailable settlement revision")
    received = source["received_dates"]
    day.update(settlement_revision=selected, latest_arrival_date=str(max(received)) if received else None)
    review = requested or max((d for d in received if d < start), default=None)
    if not review:
        _mark(items, _ACTUALS, "review_date_unavailable")
        return None
    day.update(review_date=str(review), arrival_date=str(review))
    latest = day["forecast_basis"] == "latest_candidate"
    target = archive_target(day["portfolio"], start, end, settings, day["candidate_id"], review, selected,
                           review_candidate=candidate, review_adoption=adoption,
                           latest_cutoff=datetime.fromisoformat(day["cutoff"]) if latest else None)
    try:
        if candidate or adoption:
            frozen = _review_snapshot(dsn, target, checked_at=now)
            version, issue = frozen["roster_version"], None
            day.update(review_candidate_id=candidate, review_adoption_id=adoption)
        else:
            version, issue = review_source(dsn, target, checked_at=now)
        review_cutoff = datetime.fromisoformat(target["review_cutoff"])
        if issue:
            _mark(items, ("review",), "review_source_unavailable", day=review)
    except _SOURCE_ERRORS as exc:
        preserve_transient(exc)
        _mark(items, _ACTUALS, "review_version_unavailable", day=review)
        return None
    day["review_cutoff"] = review_cutoff.isoformat()
    try:
        roster = rosters.delivery_roster(conn, "hainan", day["portfolio"], review, min(now, review_cutoff),
                                        version, persist=False)
        if code := _roster_issue(roster):
            _mark(items, _ACTUALS, code, day=review)
        elif not issue:
            try:
                if algorithm := target.get("review_algorithm_id"):
                    origin = _algorithm_origin(day, roster, source, review_cutoff, now, algorithm)
                    day["review_algorithm_id"] = algorithm
                else:
                    origin = _review_origin(conn, frozen, review_cutoff)
                _ledger_receipts(conn, origin, review_cutoff)
            except _EVIDENCE_ERRORS as exc:
                preserve_transient(exc)
                # Invalid predictions or scores do not invalidate the two monitoring products.
                _mark(items, ("review",), "review_version_unavailable", day=review)
        counts = daily_actuals.coverage(roster, source, day_facts(store, conn, review, selected))[0]
        day["coverage"] = daily_receipt.public_coverage(counts)
        if counts["status"] == "no_data" or (
                counts["status"] == "partial" and not _batch_received(conn, review, selected)):
            _mark(items, _ACTUALS, "settlement_batch_missing", day=review)
        elif daily_receipt.usable_partial(counts):
            # Preserve independent review and roster blocks. Only coverage is advisory.
            for name in _ACTUALS:
                items[name]["reasons"].append("settlement_partial")
        elif counts["status"] != "complete":
            _mark(items, _ACTUALS, "settlement_partial", day=review)
    except _SOURCE_ERRORS + _SCHEMA_ERRORS as exc:
        preserve_transient(exc)
        _mark(items, _ACTUALS, "settlement_coverage_unavailable", day=review)
    return target


def _batch_received(conn, expected, revision):
    """A supplement or platform ledger is not receipt of a full-day settlement export."""
    with conn.transaction():
        row = conn.execute("""
            SELECT EXISTS (
                SELECT 1 FROM hn_settlement.meter_day_versions m
                JOIN hn_settlement.archive_files f ON f.revision = m.first_revision
                WHERE m.reading_date = %s AND m.first_revision <= %s
                  AND (m.next_revision IS NULL OR m.next_revision > %s)
                  AND f.kind <> ALL(%s::text[])
            ) AS received
        """, (expected, revision, revision, sorted(forecast_load.ADDITIVE_KINDS))).fetchone()
    return row["received"]


def _expected_arrival(conn, day, items, expected):
    revision = day["settlement_revision"]
    if expected is None:
        return
    if revision is not None:
        try:
            day["expected_arrival_status"] = "received" if _batch_received(conn, expected, revision) else "missing"
        except _SCHEMA_ERRORS:
            pass
    if day["expected_arrival_status"] != "received":
        reason = "expected_arrival_missing" if day["expected_arrival_status"] == "missing" else "expected_arrival_unverified"
        _mark(items, ("arrival",), reason, day=expected)


def _unverified_archive(day, items, reason):
    # Absence is a package-level finding, even if all inputs are independently blocked.
    status = "incomplete" if reason == "archive_missing" else "blocked"
    day["status"] = status
    for item in items.values():
        item["reasons"].append(reason)
        if item["readiness"] == "ready":
            item["status"] = status


def _archive(dsn, day, items, target, pilot_db, now):
    output = ROOT / (".local/daily-pilot/deliveries" if pilot_db else ".local/daily")
    daily_archive.check_directory(output)
    if target is None and any(output.glob(f"{day['delivery_date']}-*")):
        return _unverified_archive(day, items, "archive_target_unresolved")
    folder = daily_archive.latest(output, target, pilot_db) if target is not None else None
    if folder is None:
        return _unverified_archive(day, items, "archive_missing")
    result = daily_verify.recheck(dsn, folder, pilot_db)
    if result["status"] == "failed":
        day["verification"] = "failed"
        _mark(items, items, "verification_failed", status="failed")
        return
    manifest = daily_archive.read(folder, "manifest.json")
    if datetime.fromisoformat(manifest["created_at"]) > now:
        return _unverified_archive(day, items, "archive_after_check")
    day.update(verification=result["status"], archive=folder.name, period_id=manifest["target"]["period_id"])
    for name in daily_archive.PRODUCTS:
        key = Path(name).stem
        state = ("incomplete" if name in result.get("unavailable", ())
                 else daily_verify._status({name: result["checks"][name]}, ()))
        items[key]["verification"] = state
        if state != "verified" or items[key]["readiness"] == "ready":
            items[key]["status"] = state
            if state == "verified" and "settlement_partial" in items[key]["reasons"]:
                items[key]["status"] = "gaps"
        if state != "verified":
            items[key]["reasons"].append("verification_gaps" if state == "gaps" else "archive_product_missing")


def inspect_day(action, *, market, portfolio, delivery_date, period_end, review_date=None, revision=None,
                review_candidate=None, review_adoption=None, expected_arrival_date=None, pilot_db=None, now,
                latest_cutoff=None):
    """Inspect one explicit calendar slot. Missing evidence never changes the set of six products."""
    if (action not in ("plan", "status") or market != "hainan" or now.utcoffset() is None
            or not 1 <= (period_end - delivery_date).days <= 365
            or (review_date and review_date >= delivery_date) or (revision is not None and not valid_revision(revision))
            or (expected_arrival_date and expected_arrival_date >= delivery_date)
            or (review_candidate is not None and not daily_receipt.CANDIDATE.fullmatch(review_candidate))
            or (review_adoption is not None and not daily_receipt.ADOPTION.fullmatch(review_adoption))
            or (review_candidate is not None and review_adoption is not None)):
        raise ValueError("invalid daily request")
    now = now.astimezone(LOCAL)
    day, items = daily_receipt.new_day(market, delivery_date, period_end, review_date, expected_arrival_date)
    if latest_cutoff is not None:
        if (pilot_db or latest_cutoff.utcoffset() is None or latest_cutoff > now
                or latest_cutoff.astimezone(LOCAL).date() != delivery_date - timedelta(days=1)
                or not daily_receipt.valid_rolling_period(delivery_date, period_end)):
            raise ValueError("invalid latest forecast window")
        day.update(forecast_basis="latest_candidate", cutoff=latest_cutoff.isoformat(), as_of=latest_cutoff.isoformat())
    try:
        settings = schedule.load_settings()
        cutoff = latest_cutoff or schedule.delivery_cutoff(delivery_date, settings)
    except _SOURCE_ERRORS as exc:
        preserve_transient(exc)
        _mark(items, items, "schedule_unavailable")
        return _finish(day, items)
    if portfolio not in settings["portfolios"].get(market, ()):
        _mark(items, items, "portfolio_disabled")
        return _finish(day, items)
    as_of = min(now, cutoff)
    day.update(portfolio=portfolio, cutoff=cutoff.isoformat(), as_of=as_of.isoformat())
    try:
        check_write_paths(ROOT)
        dsn = make_conninfo(connection(pilot_db), options="-c default_transaction_read_only=on")
        with read_snapshot(dsn, "hn_settlement") as conn:
            # Savepoints isolate an uninitialized schema without losing the shared read-only snapshot.
            evidence = _forecast_inputs(conn, day, items, delivery_date, period_end, as_of)
            try:
                with conn.transaction():
                    _candidate(conn, dsn, day, items, delivery_date, cutoff, now, evidence)
            except _SCHEMA_ERRORS:
                _mark(items, _AHEAD, "candidate_index_unavailable")
            except _SOURCE_ERRORS as exc:
                preserve_transient(exc)
                _mark(items, _AHEAD, "candidate_invalid")
            try:
                with conn.transaction():
                    target = _review(conn, dsn, day, items, delivery_date, period_end, settings, now, review_date,
                                     revision, review_candidate, review_adoption)
            except _SOURCE_ERRORS + _SCHEMA_ERRORS as exc:
                preserve_transient(exc)
                target = None
                _mark(items, _ACTUALS, "settlement_unavailable")
            _expected_arrival(conn, day, items, expected_arrival_date)
            if {"candidate_invalid", "candidate_index_unavailable"}.intersection(items["day_ahead"]["reasons"]):
                target = None
    except (psycopg.Error, OSError, RuntimeError, ValueError) as exc:
        preserve_transient(exc)
        _mark(items, items, "database_unavailable")
        return _finish(day, items)
    if action == "status":
        if now < cutoff:
            _mark(items, _ACTUALS, "before_cutoff", status="pending")
        else:
            try:
                _archive(dsn, day, items, target, pilot_db, now)
            except _SOURCE_ERRORS + (psycopg.Error,) as exc:
                preserve_transient(exc)
                day["verification"] = "failed"
                _mark(items, items, "archive_invalid", status="failed")
    return _finish(day, items)
