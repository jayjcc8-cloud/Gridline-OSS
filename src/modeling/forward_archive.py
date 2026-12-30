"""File identities for forward validation. Portfolio keys are opaque business identifiers."""

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
import re

from pydantic import TypeAdapter

from ..amounts import exact_sum
from ..markets import LOCAL
from ..markets.registry import registered
from ..portfolio.scope import Portfolio
from ..versions import fingerprint, load_frozen

_portfolio = TypeAdapter(Portfolio)

# Only these portfolios ever wrote the pre-partition batch and score directories.
LEGACY = {"guangdong": "广东零售", "hainan": "海南零售"}


@dataclass(frozen=True)
class Scope:
    market: str
    portfolio: str

    def __post_init__(self):
        if not registered(self.market).forward:
            raise ValueError("该市场未启用前瞻验证")
        _portfolio.validate_python(self.portfolio, strict=True)

    @property
    def key(self):
        return f"{self.market}-{fingerprint([self.market, self.portfolio])}"

    def report(self, root):
        return root / f"{self.key}.json"

    def folders(self, root, kind):
        current = root / kind / self.key
        if LEGACY.get(self.market) == self.portfolio:
            return (current, root / kind / self.market)
        return (current,)

    def scores(self, root, batch_id):
        if not re.fullmatch("[0-9a-f]{64}", batch_id):
            raise ValueError("前瞻批次编号不合法")
        paths = (path for folder in self.folders(root, "scores")
                 for path in (folder / batch_id).glob("*.json.gz"))
        return sorted(paths, key=lambda path: path.name)

    def read_score(self, path, batch_id):
        score = load_frozen(path)
        # Legacy records without an owner were only ever written to a market directory.
        legacy = path.parent.parent.name == self.market
        owner = score.get("portfolio", LEGACY.get(self.market) if legacy else None)
        if (score.get("market"), owner, score.get("batch_id")) != (self.market, self.portfolio, batch_id):
            raise ValueError("前瞻评分与市场、业务盘或批次不符")
        return score

    def batch(self, root, day, key):
        current, *legacy = self.folders(root, "batches")
        target = current / str(day) / key
        for folder in legacy:
            previous = folder / str(day) / key
            if (previous / "forecast.json.gz").exists():
                return previous
        return target


def configured(settings):
    groups = settings.get("portfolios", {m: [p] for m, p in LEGACY.items()})
    if not isinstance(groups, dict) or not all(isinstance(items, list) for items in groups.values()):
        raise ValueError("前瞻配置 portfolios 应按市场列出业务盘")
    scopes = [Scope(m, p) for m, items in groups.items() for p in items]
    if len(set(scopes)) != len(scopes):
        raise ValueError("前瞻配置中存在重复业务盘")
    return scopes


def check_time(origin, frozen_at, now):
    cutoff, generated = datetime.fromisoformat(origin["cutoff"]), datetime.fromisoformat(frozen_at)
    if not cutoff <= generated <= now or generated.astimezone(LOCAL).date() >= date.fromisoformat(origin["day"]):
        raise ValueError("档案缺少有效的交付前冻结时间")


def read_batch(path, now):
    batch = load_frozen(path)
    check_time(batch["origin"], batch["frozen_at"], now)
    path = path.with_name("ml.json.gz")
    if path.is_file():
        learned = load_frozen(path)
        check_time(learned["origin"], learned["frozen_at"], now)
        if learned["origin"] != batch["origin"] or learned["baseline"] != fingerprint(batch):
            raise ValueError("机器学习与同批预测不匹配")
        batch["curves"]["ml"] = learned["curves"]["ml"]
        batch["branch"] = learned["source"]
        batch["ml_frozen_at"] = learned["frozen_at"]
        batch["methods"]["ml"] = learned["version"]
        if "zero_model" in learned:
            audit = learned["zero_model"]
            applied = set(audit["applied"])
            if (audit["groups"].keys() != batch["zeroed"].keys() or not applied <= audit["groups"].keys()
                    or any(Decimal(str(v)) for u in applied for v in batch["curves"]["ml"][u])):
                raise ValueError("连续全零分类与机器学习预测不一致")
            batch["ml_zero"] = {
                "applied": len(applied),
                "fallback": audit.get("fallback"),
                "bands": {k: dict(c, users=list(audit["groups"].values()).count(k))
                          for k, c in audit["counts"].items()},
            }
    return batch


def forecast_totals(b):
    """Validate one cohort before aggregating either live or frozen curves."""
    o, curves = b["origin"], b["curves"]
    base = set(curves[b.get("baseline", "similar")])
    if (
        len(base) + len(b["missing"]) != b["members"]
        or base.intersection(b["missing"])
        or any(set(c) != base for k, c in curves.items() if k != "manual")
        or any(
            len(v) != 24 or not all(Decimal(str(a)).is_finite() for a in v)
            for c in curves.values()
            for v in c.values()
        )
    ):
        raise ValueError("留样覆盖、名单或分时电量不完整")
    absent = set(b.get("month_absent", ()))
    if not absent <= base or any(
        Decimal(str(x)) != 0 for name, values in curves.items() if name != "manual"
        for code in absent for x in values[code]
    ):
        raise ValueError("交付月无到件户必须按 24 段零电量计入自动预测")
    users = base.intersection(*curves.values())
    cutoff = datetime.fromisoformat(o["cutoff"]).astimezone(LOCAL)
    if not users or datetime.fromisoformat(b["source"]["available_at"]) > cutoff:
        raise ValueError("同批预测无共同户或资料到件晚于截止")
    hourly = {
        k: [exact_sum(str(x) for x in col) for col in zip(*(c[u] for u in users), strict=True)]
        for k, c in curves.items()
    }
    return users, hourly, {k: exact_sum(hours) for k, hours in hourly.items()}
