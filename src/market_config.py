"""Read and select markets before importing the market-dependent API schemas."""

import json
from dataclasses import dataclass

from .runtime import ROOT, check_write_paths, save_json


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
