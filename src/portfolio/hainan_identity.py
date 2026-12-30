"""Match Hainan contracts to the original accepted rows, within the receiving transaction only."""

from collections import defaultdict
from datetime import datetime

from psycopg.rows import dict_row

from ..upstream.datasets import CONTRACT_YEARS
from ..versions import fingerprint


def relation_id(dataset, item):
    return "HN-R-" + fingerprint([dataset, item["contract_no"]])


def source_row(dataset, item):
    return f"{dataset} · {fingerprint(item)}"


def originals(conn, batches, previous, previous_year):
    """Recover the exact accepted source, including the year-end file pinned by the baseline."""
    needed = {}
    # A later clip/cancellation may repeat the original source_row without receiving it again.
    for batch in sorted(batches, key=lambda b: b["document"]["known_at"]):
        for row in batch["document"]["records"]:
            key = row["relation_id"]
            if row["source_row"] == previous[key]["source_row"]:
                needed.setdefault(key, batch)
            else:
                needed.pop(key, None)
    requests = defaultdict(list)
    verified = {b["batch_id"] for b in batches if fingerprint(b["document"]) == b["normalized_source_sha256"]}

    def request(batch, dataset, key):
        doc = batch["document"]
        pin = (doc.get("contract_receipts") or {}).get(dataset)
        if (dataset in CONTRACT_YEARS and isinstance(pin, dict) and type(pin.get("id")) is int
                and batch["batch_id"] in verified):
            requests[pin["id"]].append((key, dataset, pin.get("sha256"), datetime.fromisoformat(doc["known_at"])))

    for key, batch in needed.items():
        request(batch, previous[key]["source_row"].partition(" · ")[0], key)
    for batch in batches:
        if batch["kind"] == "baseline":
            request(batch, previous_year, None)
    if not requests:
        return {}, []
    result, year_end = {}, []
    with conn.cursor(row_factory=dict_row) as cur:
        rows = cur.execute("""
            SELECT id, dataset, fetched_at, row_count, content_sha256, payload
            FROM upstream_data.sync_batches WHERE id = ANY(%s)
        """, (list(requests),))
        for batch in rows:
            dataset, payload = batch["dataset"], batch["payload"]
            if (not isinstance(payload, list) or len(payload) != batch["row_count"]
                    or fingerprint(dict(schema=1, dataset=dataset, rows=payload)) != batch["content_sha256"]):
                continue
            by_key = defaultdict(list)
            for item in payload:
                if isinstance(item, dict) and item.get("contract_no"):
                    by_key[relation_id(dataset, item)].append(item)
            for key, expected, digest, known in requests[batch["id"]]:
                if dataset != expected or digest != batch["content_sha256"] or batch["fetched_at"] > known:
                    continue
                if key is None:
                    year_end = payload
                elif len(by_key[key]) == 1:
                    item, = by_key[key]
                    row = previous[key]
                    if (source_row(dataset, item) == row["source_row"] and item.get("user_code") == row["user_code"]
                            and item.get("start_date") == row["valid_from"]):
                        result[key] = item
    return result, year_end


def _identifier(item):
    value = item.get("credit_code")
    if not isinstance(value, str):
        return None
    value = value.strip().upper()
    if (not value.isascii() or len(set(value)) < 2 or any(c in value for c in "*?#_ ")
            or "XXX" in value or value in {"NONE", "NULL", "UNKNOWN", "NA", "N/A"}):
        return None
    return value


def same_year_end(before, after):
    """A corrected price cannot introduce a second owner. Conflicting year-end evidence stays open."""
    return (before and after and _identifier(before) == _identifier(after)
            and all(before.get(k) == after.get(k) for k in ("seller", "user_name", "start_date", "contract_no")))


def same_load_customer(first, second):
    """Only verified, unreleased contracts can share a physical load forecast."""
    credit = _identifier(first)
    return bool(credit and len(credit) == 18 and credit.isalnum() and credit == _identifier(second)
                and all(first.get(k) and first[k] == second.get(k) for k in ("user_code", "user_name", "seller"))
                and all(row["status"] == "已确认" and not row.get("release_status") and not row.get("release_date")
                        for row in (first, second)))


def compare(before, after, profile, start):
    """Only a unique pair with two complete identifiers proves a change. Never expose either ID."""
    review = dict(source_names=[after["user_name"]], history_review=True)
    if (not before or before["user_code"] != after["user_code"] or before.get("seller") != after.get("seller")
            or len(profile.get("source_names", ())) > 1 or profile.get("history_review")):
        return review
    old, new = _identifier(before), _identifier(after)
    if not old or not new:
        return review
    if old != new:
        if (any(len(value) != 18 or not value.isalnum() for value in (old, new))
                or any(r["status"] not in {"已确认", "已变更", "已生效"} or r.get("release_status")
                       or r.get("release_date") for r in (before, after))):
            return review
        return dict(source_names=[after["user_name"]], history_start=start)
    if before["user_name"] != after["user_name"]:
        return review
    return profile


def project(desired, spans, items, previous, originals, prior_year, ignored):
    """Pair by user and effective term. Never carry a later term's profile into an earlier one."""
    by_user = defaultdict(list)
    for row in previous.values():
        if not row["cancelled"] and not row["profile"].get("history_review"):
            by_user[row["user_code"]].append(row)
    review = {}
    for code, dates in spans.items():
        preceding = None
        approved = by_user.get(code, ())
        for start, end, key in dates:
            if key in ignored:
                continue
            row, item = desired[key], items[key]
            old = previous.get(key)
            if old and old["user_code"] != code:
                old = None
            current = [r for r in approved if r["valid_from"] < end and start < r["valid_to"]]
            ended = [r for r in approved if r["valid_to"] <= start]
            prior = current[0] if current else max(ended, key=lambda r: r["valid_to"], default=None)
            if not prior and old and old in approved:
                prior = old  # The same contract's start date can be corrected to an earlier day.
            changed = preceding and any(desired[preceding][field] != previous.get(preceding, {}).get(field)
                                        for field in ("source_row", "profile"))
            if len(current) > 1:
                row["profile"] = compare(None, item, {}, start)
            elif preceding and (changed or not prior or prior["valid_from"] <= desired[preceding]["valid_from"]):
                # One receipt may split an old term. A correction to its first part can also
                # change the sampling boundary for an otherwise unchanged second part.
                row["profile"] = compare(items[preceding], item, desired[preceding]["profile"], start)
            elif old and old["source_row"] == row["source_row"] and not old["profile"].get("history_review"):
                row["profile"] = old["profile"]
            elif prior:
                before = originals.get(prior["relation_id"])
                row["profile"] = compare(before, item, prior["profile"], start)
                if prior is old and row["profile"].get("history_start") == old["valid_from"]:
                    row["profile"] = {**row["profile"], "history_start": start}
            elif code in prior_year:
                row["profile"] = compare(prior_year[code], item, row["profile"], start)
            elif not _identifier(item) or (old and old["profile"].get("history_review")):
                row["profile"] = compare(None, item, {}, start)
            if row["profile"].get("history_review"):
                # A confirmed end of the preceding term must still take effect. A new
                # member with unresolved provenance may enroll without borrowing samples.
                terminated = (preceding and prior and preceding == prior["relation_id"]
                              and desired[preceding]["valid_to"] <= start)
                hold = old in approved or (current and not terminated)
                review[code] = review.get(code, False) or bool(hold)
            preceding = key
    return review
