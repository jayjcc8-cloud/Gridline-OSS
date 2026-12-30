"""Statically reviewed adapters. A source-only market opts into no business workflows."""

import json
from dataclasses import dataclass
from importlib import import_module
from typing import Literal

from ..runtime import ROOT, check_write_paths, save_json


@dataclass(frozen=True)
class MarketSpec:
    name: str
    schema: str | None = None
    settlement_dir: str | None = None
    weather: bool = False
    forward: bool = False
    machine_learning: bool = False
    province_weather: bool = False
    trial_report_fallback: bool = False
    roster_profiles: bool = False
    native_settlements: bool = False
    upstream: bool = False


MARKETS = {
    "guangdong": MarketSpec("广东", "gd_settlement", ".", weather=True, forward=True,
                            machine_learning=True, province_weather=True),
    "hainan": MarketSpec("海南", "hn_settlement", "settlements", weather=True, forward=True, trial_report_fallback=True,
                         roster_profiles=True, native_settlements=True, upstream=True),
}

WORKBENCH_MARKETS = tuple(code for code, spec in MARKETS.items() if spec.schema)


def enabled_markets(root=ROOT):
    """An existing checkout without a selection retains all supported markets."""
    path = root / ".local/market.json"
    if path.is_symlink():
        raise ValueError("市场配置不能指向其他位置")
    try:
        code = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return WORKBENCH_MARKETS
    if code == "all":
        return WORKBENCH_MARKETS
    if code not in WORKBENCH_MARKETS:
        raise ValueError("请检查 .local/market.json 的市场代码")
    return (code,)


def select_market(root, code):
    """Set the next process's scope. Never change existing scheduler settings."""
    check_write_paths(root)
    path = root / ".local/market.json"
    if path.is_symlink() or code not in (*WORKBENCH_MARKETS, "all"):
        raise ValueError("本机市场配置无效")
    schedule = root / ".local/forecast-schedule/settings.json"
    if code != "all" and schedule.exists():
        settings = json.loads(schedule.read_text(encoding="utf-8"))
        if set(settings["portfolios"]) - {code}:
            raise ValueError("当前定时预测包含其他市场，保留原配置。请使用独立的检出目录。")
    path.parent.mkdir(mode=0o700, exist_ok=True)
    save_json(path, code)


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
