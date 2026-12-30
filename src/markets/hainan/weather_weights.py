"""Equal-city trial comparison retained for Hainan reference-day replay."""

from datetime import datetime

from .. import cutoff_source
from . import profile_roster
from .weather_locations import CITY_NAMES


USES_PROFILE_RELEASES = False
METER_CITIES = frozenset()
WEIGHT_VERSION = "hn-equal-city-v1"
WEIGHT_AVAILABLE_AT = "2025-01-01T00:00:00+08:00"
WEIGHT_SOURCE = "海南 18 个地市/县驻地等权（试算）"
MANUAL_DEFAULTS = {profile_roster.PORTFOLIO: profile_roster.BASIS}
ROSTER_WEIGHT_BASES = {profile_roster.BASIS}
MANUAL_WEIGHT_OPTIONS = {
    "portfolio_actuals": "地市等权（试算）",
    "roster_city_actuals": "名单城市实绩占比（试算）",
}


def province_weights(*, cutoff, weight_basis="portfolio_actuals"):
    if weight_basis == "published_city_consumption":
        raise ValueError("海南尚无公开地市用电占比权重，请使用地市等权试算")
    if cutoff.utcoffset() is None:
        raise ValueError("资料截止时间须带时区")
    if datetime.fromisoformat(WEIGHT_AVAILABLE_AT) > cutoff:
        raise ValueError("资料截止时没有可用的海南地市权重版本")
    return {
        "basis": "equal_city_average",
        "source": WEIGHT_SOURCE,
        "version": WEIGHT_VERSION,
        "available_at": WEIGHT_AVAILABLE_AT,
        "unit": "相对权重",
        "cities": {city: "1" for city in CITY_NAMES},
        "city_names": CITY_NAMES,
        "reason": "无经核实的组合城市映射，按地市/县驻地等权平均；仅供交易员比较参考。",
    }


def gap_identity(basis):
    if basis == profile_roster.BASIS:
        return {"basis": basis, "source": profile_roster.SOURCE}
    return {"basis": "equal_city_average", "source": WEIGHT_SOURCE}


def comparison_weights(connection, delivery_date, cutoff, basis, roster):
    if basis == profile_roster.BASIS:
        source = cutoff_source("hainan", connection, cutoff)
        return profile_roster.roster_weights(connection, profile_roster.PORTFOLIO, delivery_date, cutoff, source, roster)
    return province_weights(cutoff=cutoff, weight_basis=basis)


def roster_weights(connection, portfolio, delivery_date, cutoff, source, roster, *, basis, excluded, release):
    return profile_roster.roster_weights(connection, portfolio, delivery_date, cutoff, source, roster,
                                         excluded=excluded)
