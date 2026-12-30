"""Hourly weather from the exact temperature vintages used by shared-day ranking."""

from math import fsum

from ..markets import weather_archive
from ..markets.registry import weather_directory


def aggregate(rows, weights):
    """Keep a field missing if any weighted city lacks a valid hour in this batch."""
    result = {}
    for index, key in enumerate(("temperature", "apparent", "humidity", "solar", "rain")):
        if not weights or any(
            city not in rows or len(rows[city]) != 24 or any(row[index] is None for row in rows[city])
            for city in weights
        ):
            continue
        result[key] = [
            fsum(
                weight * (float(rows[c][h][index] > 0) if key == "rain" else float(rows[c][h][index]))
                for c, weight in weights.items()
            )
            for h in range(24)
        ]
    return result


def batches(path, days, cutoff, cities, *, forecast, replay_clock=True, measurements=None):
    return weather_archive.weather_batches(
        path,
        days,
        cutoff,
        cities,
        forecast=forecast,
        measurements=measurements or weather_archive.measurements,
        merge_conflicts=weather_archive.merge_measurements,
        day_cutoffs=dict.fromkeys(days, cutoff) if replay_clock else None,
    )


def city_rows(cells, city):
    rows = [cells.get((city, h)) for h in range(24)]
    return rows if all(row and row[0] is not None for row in rows) else None


def window_cities(window):
    # A batch's receipt is the latest across the original cities, including partial and unweighted ones.
    return set(window.cities.values()) - {None}


def matched_rows(window, day, source, cells, city, *, forecast):
    """Keep extra fields on the exact vintage used for this city's temperature."""
    if forecast:
        issued = window.issued[city][day]
        if any(issued[k] != v for k, v in source.items()):
            return None
        original = issued["blocks"]
    else:
        original = window.observed.get(city, {}).get(day)
    rows = city_rows(cells, city)
    if rows:
        blocks = [float(sum(row[0] for row in rows[i : i + 6]) / 6) for i in range(0, 24, 6)]
        if original != blocks:
            raise ValueError("气象试验与原气温批次不一致")
    return rows


def as_of(market, window, weights):
    """As in pattern_inputs._temperatures, choose the first complete temperature batch per city."""
    folder = weather_directory(market)
    cities = window_cities(window)
    dates = {d for d in window.calendar if d <= window.end and d not in window.quarantine}

    def read(days, forecast):
        if not weights or not days:
            return {}
        file = "weather_forecasts.csv.gz" if forecast else "weather_observations.csv.gz"
        selected = {d: {} for d in days}
        for d, source, cells in batches(folder / file, days, window.cutoff, cities, forecast=forecast):
            for c in weights:
                if c in selected[d]:
                    continue
                rows = matched_rows(window, d, source, cells, c, forecast=forecast)
                if not rows:
                    continue
                selected[d][c] = rows
        return {d: aggregate(values, weights) for d, values in selected.items()}

    return read({window.day}, True).get(window.day, {}), read(dates, False)
