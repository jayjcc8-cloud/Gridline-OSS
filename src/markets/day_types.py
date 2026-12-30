"""Trading day labels shared by both markets, from the published national calendar."""

from datetime import date, datetime
from . import LOCAL


# National holiday notices: publication, blocks of days off, weekend working days.
# Each block gives its start, length, and festival dates when different from the start
# or when two festivals share a block. Lunar dates and Qingming follow the HKO calendar.
# Intraday publication times are unknown: use notices from the next local midnight.
_SCHEDULES = {
    2023: ("2022-12-08", (("2022-12-31", 3, "2023-01-01"), ("2023-01-21", 7, "2023-01-22"),
                           ("2023-04-05", 1), ("2023-04-29", 5, "2023-05-01"),
                           ("2023-06-22", 3), ("2023-09-29", 8, "2023-09-29", "2023-10-01")),
           ("01-28", "01-29", "04-23", "05-06", "06-25", "10-07", "10-08")),
    2024: ("2023-10-25", (("2023-12-30", 3, "2024-01-01"), ("2024-02-10", 8), ("2024-04-04", 3),
                           ("2024-05-01", 5), ("2024-06-08", 3, "2024-06-10"),
                           ("2024-09-15", 3, "2024-09-17"), ("2024-10-01", 7)),
           ("02-04", "02-18", "04-07", "04-28", "05-11", "09-14", "09-29", "10-12")),
    2025: ("2024-11-12", (("2025-01-01", 1), ("2025-01-28", 8, "2025-01-29"), ("2025-04-04", 3),
                           ("2025-05-01", 5), ("2025-05-31", 3),
                           ("2025-10-01", 8, "2025-10-01", "2025-10-06")),
           ("01-26", "02-08", "04-27", "09-28", "10-11")),
    2026: ("2025-11-04", (("2026-01-01", 3), ("2026-02-15", 9, "2026-02-17"),
                           ("2026-04-04", 3, "2026-04-05"), ("2026-05-01", 5), ("2026-06-19", 3),
                           ("2026-09-25", 3), ("2026-10-01", 7)),
           ("01-04", "02-14", "02-28", "05-09", "09-20", "10-10")),
    2027: ("2026-11-05", (("2027-01-01", 3), ("2027-02-05", 9, "2027-02-06"),
                           ("2027-04-03", 3, "2027-04-05"), ("2027-05-01", 5), ("2027-06-09", 1),
                           ("2027-09-15", 1), ("2027-10-01", 7)),
           ("01-31", "02-14", "05-08", "09-26", "10-09")),
}


def _holiday_label(day, festivals):
    # Before the first festival, days off share 法1. Each festival restarts the count.
    previous = max((d for d in festivals if d <= day), default=None)
    if previous is None:
        return "法1"
    elapsed = (day - previous).days
    return "法" if elapsed == 0 else f"法{elapsed + 1}"


def _classification(day: date, cutoff: datetime) -> tuple[str, str]:
    if cutoff.utcoffset() is None:
        raise ValueError("日型资料截止时间需要明确时区")
    as_of = cutoff.astimezone(LOCAL).date()
    ordinary = None
    for year in (day.year, day.year + 1):
        entry = _SCHEDULES.get(year)
        if entry is None or as_of <= date.fromisoformat(entry[0]):
            continue
        published, holidays, working_weekends = entry
        version = f"cn-office-{published}-daytype-v2"
        for start, length, *festivals in holidays:
            if 0 <= (day - date.fromisoformat(start)).days < length:
                return _holiday_label(day, map(date.fromisoformat, festivals or [start])), version
        if year == day.year:
            if day.isoformat()[5:] in working_weekends:
                return "工", version
            ordinary = ("一", "工", "工", "工", "工", "六", "日")[day.weekday()], version
    if ordinary is None:
        raise ValueError(f"{day.year} 年日型日历在该截止时刻尚无已登记的放假安排")
    return ordinary


def day_type(day: date, cutoff: datetime) -> str:
    return _classification(day, cutoff)[0]


def known_day_type(day: date, cutoff: datetime) -> str | None:
    try:
        return day_type(day, cutoff)
    except ValueError:
        return None


def calendar_version(day: date, cutoff: datetime) -> str:
    return _classification(day, cutoff)[1]


def display_snapshot(snapshot):
    """Show current labels for a frozen forecast while retaining its original selection evidence."""
    old = snapshot.get("day_type")
    if not old or not old.startswith("法"):
        return snapshot
    label = day_type(date.fromisoformat(snapshot["delivery_date"]), datetime.fromisoformat(snapshot["cutoff"]))
    if label == old:
        return snapshot
    display = {**snapshot, "day_type": label, "frozen_day_type": old}
    old_basis = f"按交付日和历史日的市场日型匹配：{old}"
    if snapshot.get("calendar_basis") == old_basis:
        display["calendar_basis"] = f"按交付日和历史日的市场日型匹配：{label}"
    return display
