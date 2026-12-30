"""Per-origin load preparation. Never modify facts, target labels or manual edits."""

from collections import Counter, defaultdict, deque
from datetime import date
from decimal import Decimal
from statistics import median

from ..markets import measured_curve
from ..markets.history import curve_issue
from .load_patterns import DAY, group

VERSION = "load_preparation_v1"


def export_error(market, d, values):
    # Re-admit a corrected reading. Signed values in general are not evidence of bad data.
    return market == "guangdong" and d == date(2026, 12, 9) and values[15] == Decimal("-4949.62")


def usable(market, rows):
    curves, quarantined, edits = {}, [], []
    for d, row in rows.items():
        if curve_issue(row, 24):
            continue
        values = row["amounts"]
        if export_error(market, d, values):
            quarantined.append(d)
            continue
        curves[d] = list(map(float, values))
        edits.extend(x["id"] for x in row.get("sample_changes", ()))
    return curves, quarantined, edits


def _fill(values, refs):
    """Estimate only short internal gaps from earlier measured same-label days."""
    missing = [h for h, v in enumerate(values) if v is None]
    if not 1 <= len(missing) <= 2 or 0 in missing or 23 in missing or len(refs) < 4:
        return None
    known = [h for h, v in enumerate(values) if v is not None]
    if any(values[h] < 0 for h in known):
        return None
    total = sum(values[h] for h in known)
    estimates = []
    for day, curve in refs:
        base = sum(curve[h] for h in known)
        if base > 0 and 0.5 <= total / base <= 2:
            estimates.append((day, [curve[h] * total / base for h in missing]))
    if len(estimates) < 4:
        return None
    filled = list(values)
    for i, h in enumerate(missing):
        candidates = [v[i] for _, v in estimates]
        center = median(candidates)
        if center <= 0 or median(abs(v - center) for v in candidates) > 0.25 * center:
            return None
        filled[h] = center
    return filled, [d for d, _ in estimates]


def _diagnose(curve, refs, protected, event):
    """Screen isolated excursions against both prior readings and adjacent hours."""
    flags, points = [], []
    if not any(curve):
        return ["zero"], points
    if min(curve) < 0:
        flags.append("negative")
        event["negative"] = [h for h, v in enumerate(curve) if v < 0]
    if len(refs) < 4:
        return flags, points
    totals = [sum(c) for _, c in refs]
    base = median(totals)
    typical = base / 24
    total = sum(curve)
    deviation = median(abs(t - base) for t in totals)
    if abs(total - base) > max(0.5 * base, 4 * deviation):
        flags.append("level")
        event["level_ratio"] = total / base
    if total > 0 and min(curve) >= 0:
        # Use shape distance to multiple prior days to avoid flagging a single odd comparator.
        distances = [sum(abs(a / total - b / s) for a, b in zip(curve, c)) / 2
                     for (_, c), s in zip(refs, totals)]
        if median(distances) > 0.30:
            flags.append("shape")
            event["shape_distance"] = median(distances)
    for h, v in enumerate(curve):
        if h in protected:
            continue
        neighbors = curve[max(0, h-1):h] + curve[h+1:h+2]
        if min(abs(v - n) for n in neighbors) <= 0.75 * max(typical, abs(total) / 24):
            continue
        earlier = [c[h] for _, c in refs]
        center = median(earlier)
        limit = max(0.75 * typical, 0.75 * center, 6 * median(abs(x - center) for x in earlier))
        if abs(v - center) <= limit or any((v - n) * (v - center) <= 0 for n in neighbors):
            continue
        flag = "spike" if v > center else "dip"
        if flag not in flags:
            flags.append(flag)
        points.append({"hour": h, "value": v, "median": center, "limit": limit})
    return flags, points


def prior_samples(calendar, measured, end):
    """Yield the strictly preceding same-label history, before admitting the current day."""
    history = defaultdict(lambda: deque(maxlen=8))
    for d in sorted(calendar):
        if d > end:
            break
        label = calendar[d]
        refs = history[label]
        while refs and refs[0][0] < d - 56 * DAY:
            refs.popleft()
        yield d, label, tuple(refs)
        curve = measured.get(d)
        if group(label) and curve and min(curve) >= 0 and any(curve):
            # A recurring measured pattern can become normal, but suspect days cannot donate fills.
            refs.append((d, curve))


def reconstruct(values, label, refs, weights):
    if group(label) in (None, "法"):
        return None
    return _fill(values, [(t, c) for t, c in refs if weights[t] == 1])


def prepare(market, rows, calendar, measured, end):
    """Only past complete, non-imputed observations supply reference levels and repairs."""
    curves, weights, events = {}, {}, []
    counts = Counter()
    for d, label, refs in prior_samples(calendar, measured, end):
        row = rows.get(d)
        curve = measured.get(d)
        event = {"day": d, "flags": []}
        flags = event["flags"]
        edits = {x["hour"]: x["id"] for x in (row or {}).get("sample_changes", ())}
        if edits:
            event["edits"] = edits
            flags.append("manual")
        if not row:
            flags.append("absent")
        elif curve is None and export_error(market, d, measured_curve(row)):
            flags.append("export")
        elif not group(label):
            flags.append("calendar")
            curve = None
        elif curve is None:
            values = measured_curve(row)
            missing = [i for i, v in enumerate(values) if v is None]
            if row["record_status"] in ("PARTIAL", "VALID") and missing and len(missing) < 24:
                event["missing"] = missing
                values = [float(v) if v is not None else None for v in values]
                result = reconstruct(values, label, refs, weights)
                if result:
                    curve, event["donors"] = result
                    event["fills"] = {h: curve[h] for h in missing}
                    flags.append("filled")
                else:
                    flags.append("partial")
            else:
                flags.append("invalid")
        if curve is not None:
            problems, points = _diagnose(curve, refs, edits.keys() | event.get("fills", {}).keys(), event)
            flags.extend(problems)
            if points:
                event["points"] = points
            curves[d] = curve
            weights[d] = 0.25 if points else 0.5 if "filled" in flags else 1.
        if flags:
            event["weight"] = weights.get(d, 0)
            events.append(event)
            counts.update(flags)

    # Only complete observed days can confirm a recent change in zero/nonzero status.
    run = 0
    for i in range(14):
        d = end - i * DAY
        if d not in measured or weights.get(d) != 1 or any(measured[d]) != any(measured[end]):
            break
        run += 1
    state = "unknown"
    if run >= 3:
        state = "active" if any(measured[end]) else "zero"
    levels = [sum(map(abs, c)) / 24 for d, c in curves.items() if weights[d] == 1 and any(c)]
    audit = {"version": VERSION, "counts": dict(counts), "events": events, "state": state,
             "run": run, "scale_mwh": median(levels) if levels else None, "usable": len(curves)}
    return curves, weights, audit


def features(curves, calendar, weights, audit):
    """One input window as of one prediction origin. Missing days are omitted, never zeros."""
    scale = audit["scale_mwh"] or 1.0  # Identity scaling keeps observed zero distinct from missing.
    return [{"day": d, "label": calendar[d], "weight": weights[d],
             "values": [v / scale for v in c]}
            for d, c in curves.items()]
