"""Reviewed team platform jobs. Never execute a URL supplied by a status response."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from time import sleep
from zoneinfo import ZoneInfo

from .client import UpstreamError
from .datasets import SPEC_BY_KEY

LOCAL = ZoneInfo("Asia/Shanghai")


@dataclass(frozen=True)
class Job:
    name: str
    action: str
    datasets: tuple[str, ...]


JOBS = (
    Job("客户分时电量", "hour-data", ("customer_hourly",)),
    Job("海南全市场电价电量", "syn-eap", ("market_price_volume",)),
    Job("海南零售合同", "retail-contract", ("retail_contracts_2026", "retail_contracts_2027")),
)


def _job_row(rows, job):
    if not isinstance(rows, list):
        raise UpstreamError("团队平台同步状态格式异常")
    matches = [row for row in rows if isinstance(row, dict) and row.get("name") == job.name]
    if len(matches) != 1 or not isinstance(matches[0].get("opts"), list):
        raise UpstreamError("团队平台同步任务不唯一或缺失")
    row = matches[0]
    options = [opt for opt in row["opts"] if isinstance(opt, dict)]
    actions = [opt.get("synApi") for opt in options if opt.get("opt") == "syn"]
    downloads = [opt.get("dlApi") for opt in options if opt.get("opt") == "download"]
    expected = [SPEC_BY_KEY[k].endpoint for k in job.datasets]
    if (actions != ["/sys/data-syn/" + job.action] or len(downloads) != len(expected)
            or any(path not in downloads for path in expected)):
        raise UpstreamError("同步任务或下载范围已变更，请重新核对海南业务")
    return row


def _updated_at(row):
    try:
        return datetime.strptime(row["updateTime"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=LOCAL)
    except (KeyError, TypeError, ValueError) as error:
        raise UpstreamError("团队平台更新时间无效") from error


def completed_at(rows, job):
    row = _job_row(rows, job)
    return _updated_at(row) if row.get("status") == "同步完成" else None


def refresh(client, job, *, minimum_age, now=None, wait=sleep):
    """Submit at most once. A timeout is ambiguous, so only poll read-only status afterwards."""
    rows = client.job_status()
    row = _job_row(rows, job)
    if job.action == "hour-data":
        # The customer row has no province label. Require this session's Hainan context.
        completed_at(rows, JOBS[1])
    started = now or datetime.now(LOCAL)
    # A terminal load failure otherwise blocks every subsequent timer. Its
    # timestamp is a retry boundary only, never a successful download receipt.
    retry_load = job == JOBS[0] and row.get("status") == "同步失败"
    if not retry_load and row.get("status") != "同步完成":
        raise UpstreamError("任务未完成或平台时间异常，已跳过触发")
    previous = _updated_at(row)
    if previous > started:
        raise UpstreamError("平台时间异常，已跳过触发")
    if retry_load and started - previous < max(minimum_age, timedelta(minutes=30)):
        raise UpstreamError("分时任务同步失败，尚未到重试时间")
    if not retry_load and started - previous < minimum_age:
        return previous
    print(job.action, "请求平台同步", flush=True)
    try:
        client.trigger(job.action)
    except UpstreamError as error:
        # The platform may keep processing the contract job after a gateway timeout.
        cause = error.__cause__
        if not isinstance(cause, OSError) or getattr(cause, "code", 500) < 500:
            raise
    for _ in range(30):
        wait(10)
        row = _job_row(client.job_status(), job)
        if row.get("status") not in ("同步完成", "同步失败"):
            continue
        updated = _updated_at(row)
        if updated <= previous:
            continue
        if row["status"] == "同步失败":
            raise UpstreamError("平台同步失败，本轮不重复提交")
        if updated > (now or datetime.now(LOCAL)):
            raise UpstreamError("平台完成时间异常，本轮不重复提交")
        return updated
    raise UpstreamError("尚未确认新的完成时间，本轮不重复提交")
