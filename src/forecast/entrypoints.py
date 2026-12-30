"""Commands for delivery rosters and versioned forecast candidates."""

import argparse
from datetime import date, datetime
import json
from typing import Literal, get_args

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
import psycopg

from ..markets.registry import Market, require_enabled
from ..markets.day_types import display_snapshot
from ..local_db import local_connection
from ..portfolio import rosters
from . import candidates, inputs
from .reference_segments import ReferenceSegment
from .reference_weather import WeightBasis



CandidateMethod = Literal[candidates.MANUAL_REFERENCE_METHOD, candidates.METHOD, candidates.SELECTED_METHOD,
                          candidates.PROVINCE_WEATHER_METHOD, candidates.SIMILAR_METHOD]


class RosterForecastRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    market: Market
    portfolio: str = Field(min_length=1)
    delivery_date: date
    cutoff: AwareDatetime
    scope: Literal["roster"] = "roster"
    actor: str | None = Field(default=None, min_length=1, max_length=120)
    request_id: str | None = Field(default=None, min_length=1, max_length=120)
    shutdown_users: list[str] | None = None
    shutdown_decision_id: str | None = Field(default=None, min_length=1, max_length=120)
    zeroed_users: list[str] | None = Field(
        default=None, description="交付日确认无电量、按零计入组总量的名单用户。",
    )
    zero_basis: str | None = Field(default=None, min_length=1, max_length=500)
    expected_candidate_id: str | None = Field(default=None, pattern=r"^FC_[0-9a-f]{64}$")
    expected_roster_version: str | None = None
    expected_settlement_revision: int | None = Field(default=None, gt=0)
    roster_version: str | None = Field(
        default=None, min_length=1, max_length=120,
        description="使用已冻结的名单版本。可用晚于原资料截止的名单重放交付日成员，用于修正历史预测。",
    )
    correction_of: str | None = Field(
        default=None, min_length=1, max_length=120, description="被修正的原候选标识，仅作追溯记录。",
    )
    method: CandidateMethod | None = Field(
        default=None, description="默认人工手选全组共用参考日。旧式日数参数或天气权重参数仍可指定对应方法。"
    )
    lookback_days: int | None = Field(default=None, gt=0, description="可选回看范围。默认人工选日可使用截止时已有的历史日；旧方法默认 28 天。")
    max_days: int | None = Field(default=None, gt=0)
    min_days: int | None = Field(default=None, gt=0)
    weight_basis: WeightBasis | None = None
    weight_from_candidate: str | None = None
    reference_dates: list[date] | None = None
    reference_segments: list[ReferenceSegment] | None = Field(
        default=None, min_length=3, max_length=3,
        description="早、午、晚依次覆盖 00:00 至 24:00，结束小时不含在该段。早晚共用参考日，午间单独选日。",
    )
    reference_basis: str | None = None
    fill_missing_samples: bool = Field(
        default=False,
        description="为共享参考日不足的名单用户，逐户补用其截止前最近的完整实绩日。",
    )
    sample_fallbacks: dict[str, list[date]] | None = Field(
        default=None,
        description="逐户指定补全的参考日，户号对应一个或多个日期。",
    )


def add_commands(commands):
    trace = commands.add_parser("forecast-inputs", help="只读回查预测、人工调整、采用与已保存复盘的输入版本")
    target = trace.add_mutually_exclusive_group(required=True)
    for name in ("candidate", "period", "adoption"):
        target.add_argument(f"--{name}-id")
    trace.add_argument("--revision", type=int, help="候选的人工调整版本，或采用记录对应的结算修订号")
    generate = commands.add_parser("forecast-generate", help="按指定截止和样本配置生成候选")
    roster = commands.add_parser("roster-resolve", help="按交付日和资料截止冻结有据名单")
    for command in (generate, roster):
        command.add_argument("--market", required=True, choices=get_args(Market))
        command.add_argument("--portfolio", required=True)
        command.add_argument("--date", dest="delivery_date", type=date.fromisoformat, required=True)
        command.add_argument("--cutoff", type=datetime.fromisoformat, required=True)
    generate.add_argument("--actor", help="登记生成候选的操作人")
    generate.add_argument("--request-id", help="相同生成请求的重试标识")
    generate.add_argument("--scope", choices=["roster"], default="roster")
    generate.add_argument("--method", choices=get_args(CandidateMethod),
                          help="默认手动选择参考日，可用 --reference-dates 传一个或多个日期")
    generate.add_argument("--lookback-days", type=int)
    generate.add_argument("--max-days", type=int)
    generate.add_argument("--min-days", type=int)
    generate.add_argument("--weight-basis", choices=get_args(WeightBasis))
    generate.add_argument("--shutdown-decision-id", help="同一次手工停产判断的重试标识")
    generate.add_argument("--shutdown-users", nargs="+", help="交付日全天停产的名单内户号")
    generate.add_argument("--zeroed-users", nargs="+", help="交付日确认无电量、按零计入的名单内户号")
    generate.add_argument("--zero-basis", help="按零处理的依据，填写按零用户时必填")
    generate.add_argument("--expected-candidate-id", help="只保存与预览指纹一致的候选")
    generate.add_argument("--expected-roster-version")
    generate.add_argument("--expected-settlement-revision", type=int)
    generate.add_argument("--roster-version", help="使用已冻结的名单版本，可晚于本版资料截止")
    generate.add_argument("--correction-of", help="被修正的原候选标识，仅作追溯记录")
    generate.add_argument("--weight-from-candidate", help="沿用同一范围和截止时刻的候选气象权重")
    generate.add_argument("--reference-dates", nargs="+", type=date.fromisoformat, help="全组共用的参考日，格式 YYYY-MM-DD")
    generate.add_argument("--reference-segments", type=json.loads,
                          help="早、午、晚三个连续时段的 JSON 数组，含 start_hour、end_hour 和 reference_dates")
    generate.add_argument("--reference-basis", help="可选的人工选日说明")
    generate.add_argument("--fill-missing-samples", action="store_true",
                          help="为共享参考日不足的名单用户补用其截止前最近的完整实绩日")
    generate.add_argument("--sample-fallback", action="append", default=None, dest="sample_fallbacks",
                          metavar="USER=YYYY-MM-DD", help="逐户指定补全参考日，可重复")
    history = commands.add_parser("forecast-list", help="按市场、代理组及交付日查看候选索引")
    history.add_argument("--market", required=True, choices=get_args(Market))
    history.add_argument("--portfolio", required=True)
    history.add_argument("--date", dest="delivery_date", type=date.fromisoformat, required=True)
    commands.add_parser("forecast-show", help="按候选号读取已保存的结果").add_argument("candidate_id")
    commands.add_parser("roster-show", help="按名单版本读取冻结成员").add_argument("roster_version")


def run_command(args: argparse.Namespace):
    dsn = local_connection()
    if args.action == "forecast-inputs":
        result = inputs.trace(dsn, candidate_id=args.candidate_id, period_id=args.period_id,
                              adoption_id=args.adoption_id, revision=args.revision)
        for record in result:
            if market := record["inputs"].get("market"):
                require_enabled(market)
    elif args.action == "forecast-show":
        result = display_snapshot(candidates.read(dsn, args.candidate_id))
    elif args.action == "forecast-list":
        result = candidates.list_candidates(dsn, args.market, args.portfolio, args.delivery_date)
    elif args.action == "forecast-generate":
        data = {field: getattr(args, field) for field in RosterForecastRequest.model_fields}
        if data.get("sample_fallbacks"):
            parsed = {}
            for item in data["sample_fallbacks"]:
                code, separator, day = item.partition("=")
                if not separator or not code.strip():
                    raise ValueError("逐户补全参考日请使用 USER=YYYY-MM-DD")
                parsed.setdefault(code.strip(), []).append(date.fromisoformat(day))
            data["sample_fallbacks"] = parsed
        request = RosterForecastRequest(**data)
        result = candidates.generate(dsn, **request.model_dump())
    else:
        with psycopg.connect(dsn) as conn:
            if args.action == "roster-show":
                result = rosters.read_version(conn, args.roster_version)
                require_enabled(result["market"])
            else:
                result = rosters.resolve(conn, args.market, args.portfolio, args.delivery_date, args.cutoff)
    print(json.dumps(result, ensure_ascii=False, default=str))
