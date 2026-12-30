"""Daily weather measurements that can be reproduced from a forecast's frozen hourly evidence."""

from decimal import Decimal, InvalidOperation


def report_weather(selection, day):
    if not selection:
        return None
    profiles = [selection.get("target"), *(p for p in selection.get("ranked_days", []) if p.get("selected"))]
    profile = next((p for p in profiles if p and p.get("date") == day), None)
    if not profile:
        return None
    hours = profile.get("hours") or []
    if len(hours) != 24 or {h.get("hour") for h in hours} != set(range(24)):
        return None
    readings = {}
    for field in ("temperature_c", "precipitation_mm"):
        try:
            values = [Decimal(h[field]) for h in hours]
        except (InvalidOperation, TypeError, KeyError, ValueError):
            continue
        if all(v.is_finite() and (field != "precipitation_mm" or v >= 0) for v in values):
            total = sum(values)
            readings[field] = format(total / 24 if field == "temperature_c" else total, "f")
    if not readings:
        return None
    weights = selection.get("weights") or {}
    ordered = sorted(hours, key=lambda point: point["hour"])
    return {**readings, "hours": [{"hour": point["hour"], **{key: point[key] for key in readings}}
                                  for point in ordered], "source": profile.get("model"), "weight_basis": weights.get("basis"),
            "source_version": profile.get("source_version"), "available_at": profile.get("available_at"),
            "weight_version": weights.get("version"), "weather_version": selection.get("weather_version")}
