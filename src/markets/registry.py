"""Statically reviewed adapters. A source-only market opts into no business workflows."""

from importlib import import_module
from typing import Literal

from ..market_config import MARKETS, WORKBENCH_MARKETS, MarketSpec, enabled_markets, select_market

# Keep the full registry for interpreting historical archives. Only expose enabled markets.
ENABLED_MARKETS = enabled_markets()
Market = Literal[*ENABLED_MARKETS]


def require_enabled(code):
    if code not in ENABLED_MARKETS:
        raise ValueError("当前工作台未启用该市场")


def registered(code: str) -> MarketSpec:
    try:
        return MARKETS[code]
    except KeyError as exc:
        raise ValueError("该市场尚未接入") from exc


def settlement_schema(code: str) -> str:
    schema = registered(code).schema
    if not schema:
        raise ValueError("该市场仅支持核查原件")
    return schema


def market_directory():
    return [
        {"code": code, "name": spec.name, "workbench": bool(spec.schema),
         "meter_scope": meter_scope(code) if spec.schema else None,
         "forward": spec.forward, "machine_learning": spec.machine_learning,
         "upstream": spec.upstream}
        for code, spec in MARKETS.items() if not spec.schema or code in ENABLED_MARKETS
    ]


def source_store(market: str):
    # A native archive owns the retained file path, independently of database projections.
    spec = registered(market)
    if spec.schema:
        require_enabled(market)
    adapter = "settlements" if spec.native_settlements else "store"
    return import_module(f"{__package__}.{market}.{adapter}")


def market_store(market: str):
    settlement_schema(market)
    return import_module(f"{__package__}.{market}.store")


def _weather_adapter(market, module):
    settlement_schema(market)
    if not registered(market).weather:
        raise ValueError("该市场未启用气象数据")
    return import_module(f"{__package__}.{market}.{module}")


def market_profiles(market):
    settlement_schema(market)
    module = "profile_roster" if registered(market).roster_profiles else "profiles"
    return import_module(f"{__package__}.{market}.{module}")


def market_weather_weights(market: str):
    return _weather_adapter(market, "weather_weights")


def weather_comparison(market: str):
    return _weather_adapter(market, "weather_comparison")


def weather_directory(market: str):
    return weather_comparison(market).archive_dir()


def province_analog(market: str):
    if not registered(market).province_weather:
        raise ValueError("该市场尚未接入气象选样窗口")
    return _weather_adapter(market, "province_analog")


def report_semantics(market, source):
    # Historical reports expose a named confirmation flag only in the Hainan format.
    if market == "hainan":
        return {"hainan_semantics_confirmed": official_semantics(market, source)}
    return {}


def load_market(market, root, dsn):
    directory = registered(market).settlement_dir
    if directory is None:
        raise ValueError("该市场未启用结算导入")
    return market_store(market).load_archive(dsn, root / directory)


def sync_market(market, root, dsn, *, workbook=None):
    directory = registered(market).settlement_dir
    if directory is None:
        raise ValueError("该市场未启用结算同步")
    adapter = import_module(f"{__package__}.{market}.sync")
    if workbook is not None:
        if market != "guangdong":
            raise ValueError("单份结算补件仅用于广东")
        return adapter.sync(root / directory, dsn, workbook=workbook)
    return adapter.sync(root / directory, dsn)


def official_semantics(market, source):
    return market_store(market).official_semantics(source)


def meter_scope(market: str) -> str:
    return market_store(market).METER_SCOPE
