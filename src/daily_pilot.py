"""Rehearse Hainan deliveries in an existing local pilot. Never run the candidate writer."""

from datetime import datetime
import json

from psycopg.conninfo import make_conninfo

from . import daily, daily_archive, daily_readiness, daily_receipt
from .daily_errors import preserve_transient, retryable_reads, transient
from .forecast import schedule
from .markets import LOCAL, valid_revision
from .runtime import exclusive_lock
from .versions import fingerprint


def _isolate(args, output, cutoff, revision):
    daily.check_write_paths(daily.ROOT)
    daily_archive.check_directory(output)
    dsn = daily_readiness.connection(args.pilot_db)
    daily.check_local_endpoint(dsn, args.pilot_db)
    with daily.read_snapshot(make_conninfo(dsn, options="-c default_transaction_read_only=on"), "hn_settlement") as conn:
        daily.check_local_database(conn, args.pilot_db)
        if args.settlement_at_cutoff and revision is None:
            source = daily.store.imported_source(conn, cutoff)
            revision = source.get("revision") if source else None
    return dsn, revision


def _status(args, start, end, now, revision):
    """Inspect the actual archive and all six products, including partial deliveries."""
    day = daily_readiness.inspect_day(
        "status", market=args.market, portfolio=args.portfolio, delivery_date=start, period_end=end,
        expected_arrival_date=args.expect_arrival_date, revision=revision, pilot_db=args.pilot_db, now=now)
    daily_receipt.validate(day, "status", args.market, args.portfolio, start, end, args.expect_arrival_date,
                           revision=revision)
    json.dumps(day, allow_nan=False)
    return day


def _not_ready(args, start, end, reason, cutoff=None, pending=False):
    day, items = daily_receipt.new_day(args.market, start, end, expected_arrival_date=args.expect_arrival_date)
    if cutoff:
        day.update(portfolio=args.portfolio, cutoff=cutoff.isoformat())
    daily_readiness._mark(items, items, reason, status="pending" if pending else "blocked")
    return daily_readiness._finish(day, items)


def _history(output, archive, pilot_db):
    """The status read has verified the latest. An earlier damaged package must not be hidden."""
    folder = output / archive
    manifest = daily_archive.read(folder, "manifest.json")
    history = daily_archive._history(output, manifest["target"], pilot_db)
    if not history or history[-1].folder != folder:
        raise daily.DeliveryError("预检后归档顺序发生变化")
    for previous in history[:-1]:
        daily_archive.validate(previous.folder, pilot_db)
    return {entry.folder for entry in history}


def _stop(day, attempt, result, reason=None):
    attempt.update(result=result, reason=reason)
    if result == "failed":
        day = dict(day, status="failed", issues=sorted({*day["issues"], reason}))
    return day


def _publish(args, dsn, output, day, pinned, step):
    existing = _history(output, day["archive"], args.pilot_db) if day["archive"] else set()
    # Refresh must actually rerun generation. Only a newly visible archive is proof of a
    # completed publication after a lost acknowledgement.
    if existing and (not args.refresh or day["archive"] != pinned["archive"]):
        return _stop(day, step, "reused")
    if not existing and "archive_missing" not in day["issues"]:
        return _stop(day, step, "failed", "archive_target_unresolved")
    step["stage"] = "generate"
    request = daily.generation_request(day, args.pilot_db)
    folder, generated = daily.run(dsn, request, output, preflight=day)
    if not folder or generated["status"] == "failed":
        return _stop(day, step, "failed", "generation_failed")
    step["stage"] = "verify"
    checked = _status(args, request.delivery_date, request.period_end, datetime.now(LOCAL), request.revision)
    if (checked["status"] == "failed" or checked["archive"] != folder.name
            or checked["verification"] != generated["status"]):
        return _stop(checked, step, "failed", "publication_unverified")
    daily.check_preflight(checked, pinned)
    return _stop(checked, step, "reused" if folder in existing else "generated")


@retryable_reads()
def run_day(args, start, end, now, attempts):
    """Bound retries per day. A second attempt first looks for an already-published result."""
    revision = args.revision
    pinned = None
    day = daily_receipt.failed_day(args.market, start, end, expected_arrival_date=args.expect_arrival_date)
    output = daily.ROOT / ".local/daily-pilot/deliveries"
    for retry in range(2):
        step = dict(started_at=datetime.now(LOCAL).isoformat(), stage="preflight")
        attempts.append(step)
        try:
            if args.market != "hainan" or not daily_archive.valid_pilot_db(args.pilot_db):
                raise daily.DeliveryError("演练市场或隔离库无效")
            try:
                settings = schedule.load_settings()
            except (ValueError, OSError) as exc:
                preserve_transient(exc)
                return _stop(_not_ready(args, start, end, "schedule_unavailable"), step, "skipped",
                             "schedule_unavailable")
            if args.portfolio not in settings["portfolios"].get(args.market, ()):
                return _stop(_not_ready(args, start, end, "portfolio_disabled"), step, "skipped", "portfolio_disabled")
            cutoff = schedule.delivery_cutoff(start, settings)
            if now < cutoff:
                return _stop(_not_ready(args, start, end, "before_cutoff", cutoff, pending=True), step, "skipped",
                             "before_cutoff")

            step["stage"] = "isolation"
            dsn, revision = _isolate(args, output, cutoff, revision)
            if args.settlement_at_cutoff and not valid_revision(revision):
                reason = "settlement_at_cutoff_missing"
                return _stop(_not_ready(args, start, end, reason, cutoff), step, "skipped", reason)

            output.mkdir(mode=0o700, parents=True, exist_ok=True)
            owner = fingerprint([args.pilot_db, args.portfolio])[:16]
            with exclusive_lock(output / f".pilot-{owner}.lock"):
                step["stage"] = "inspect"
                # The slot's cutoff stays fixed. Another writer or a previous attempt can publish
                # between invocation and lock acquisition, so inspect at the actual read time.
                day = _status(args, start, end, datetime.now(LOCAL), revision)
                if day["status"] == "failed":
                    return _stop(day, step, "failed", "verification_failed")
                if any(code in day["issues"] for code in (
                        "candidate_inputs_mismatch", "candidate_invalid", "review_version_unavailable",
                        "archive_after_check", "candidate_index_unavailable")):
                    return _stop(day, step, "failed", "unsafe_source")
                if day["cutoff"] and day["cutoff"] != cutoff.isoformat():
                    return _stop(day, step, "failed", "cutoff_changed")
                if not (day["review_date"] and day["review_cutoff"] and day["settlement_revision"]
                        and day["coverage"] and day["cutoff"]):
                    return _stop(day, step, "skipped", "source_unavailable")
                revision = day["settlement_revision"]
                if args.settlement_at_cutoff and day["forecast_revision"] != revision:
                    return _stop(day, step, "failed", "cutoff_revision_changed")
                if pinned is None:
                    pinned = day
                else:
                    daily.check_preflight(day, pinned)
                    if pinned["archive"] and not day["archive"]:
                        return _stop(day, step, "failed", "archive_disappeared")
                return _publish(args, dsn, output, day, pinned, step)
        except daily_archive.ProductRegression:
            return _stop(day, step, "failed", "archive_product_regression")
        except Exception as exc:
            retryable = transient(exc)
            reason = "transient_error" if retryable else step["stage"] + "_failed"
            step.update(result="failed", reason=reason)
            if retry or not retryable:
                return _stop(day, step, "failed", reason)
        finally:
            step["finished_at"] = datetime.now(LOCAL).isoformat()
