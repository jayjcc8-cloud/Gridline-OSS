"""Trial weather weights from located customers with complete, nonnegative daily totals."""

from collections import defaultdict
from decimal import Decimal

from ..amounts import exact_sum
from ..versions import fingerprint
from .history import curve_issue


class WeatherWeightGap(ValueError):
    def __init__(self, message, evidence):
        super().__init__(message)
        self.evidence = evidence


def observed_city_weights(rows, cities, evidence):
    city_names = evidence["city_names"]
    totals = defaultdict(list)
    counts = defaultdict(int)
    mapped_codes = set()
    invalid, unmapped, negative = [], [], {}
    for row in rows:
        code = row["user_code"]
        if curve_issue(row, 24) is not None:
            invalid.append(code)
            continue
        amount = exact_sum(row["amounts"])
        if Decimal(amount) < 0:
            negative[code] = amount
            continue
        splits = row.get("city_splits")
        if splits is None:
            splits = {cities.get(code): amount}
        missing_city = False
        for city, part in splits.items():
            if city not in city_names:
                city = None
            totals[city].append(part)
            if city is None:
                missing_city = True
            else:
                mapped_codes.add(code)
                counts[city] += 1
        if missing_city:
            unmapped.append(code)
    raw = {code: exact_sum(totals[code]) or "0" for code in city_names}
    evidence.update(city_users={code: counts[code] for code in city_names},
                    coverage={"expected_users": len(rows), "mapped_users": len(mapped_codes),
                              "missing_actual_users": sorted(set(invalid)), "missing_city_users": sorted(set(unmapped)),
                              "negative_users": negative, "negative_mwh": exact_sum(negative.values()) or "0",
                              "unmapped_mwh": exact_sum(totals[None]) or "0", "mapped_mwh": exact_sum(raw.values())})
    if not any(Decimal(v) > 0 for v in raw.values()):
        raise WeatherWeightGap("最近到件日没有可分配到城市的正电量", evidence)
    evidence["cities"] = raw
    return {**evidence, "version": "city-actuals-" + fingerprint(evidence, compact=False)}
