"""Hainan hourly weather comparison using the local Open-Meteo archive."""

from ...local_db import ROOT
from .. import weather_archive
from ..weather_archive import UNITS as UNITS, missing_day as missing_day
from .weather_locations import CITY_NAMES


archived_report_forecast = None
ARCHIVE_DIR = ROOT / "private-data/hainan/weather/database"
CITY_IDS = frozenset(CITY_NAMES)


def compare_days(delivery_date, reference_dates, cutoff, weights, archive_dir=None, *, allow_late_weights=False):
    """Return the target forecast and each reference observation at the same cutoff."""
    return weather_archive.compare_days(
        delivery_date, reference_dates, cutoff, weights,
        archive_dir=ARCHIVE_DIR if archive_dir is None else archive_dir,
        city_ids=CITY_IDS, coverage_error="省级天气权重须逐一登记该市场全部天气地市",
        allow_late_weights=allow_late_weights,
    )


def archive_dir():
    return ARCHIVE_DIR
