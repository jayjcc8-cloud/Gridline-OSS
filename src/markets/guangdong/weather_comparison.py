"""Guangdong comparison from the local hourly weather archive."""

from .. import weather_archive
from ..weather_archive import UNITS as UNITS, missing_day as missing_day
from . import weather_similarity
from .report_runs import archived_report_forecast as archived_report_forecast


def compare_days(delivery_date, reference_dates, cutoff, weights, archive_dir=None, city_ids=None,
                 *, allow_late_weights=False):
    cities = weather_similarity.CITY_IDS if city_ids is None else set(city_ids)
    error = weather_similarity.CITY_COVERAGE_ERROR if city_ids is None else "省级天气权重须逐一登记该市场全部天气地市"
    return weather_archive.compare_days(delivery_date, reference_dates, cutoff, weights,
                                        archive_dir if archive_dir is not None else weather_similarity.ARCHIVE_DIR, cities, error,
                                        allow_late_weights=allow_late_weights)


def archive_dir():
    return weather_similarity.ARCHIVE_DIR
