"""Prospective V4 comparisons, grouped by delivery conditions fixed at cutoff."""

from collections import defaultdict
from decimal import Decimal

from ..amounts import exact_sum
from ..forecast import metrics
from .hainan_layered import METHOD, PARAMETERS, SIMPLE, SIMPLE_VERSION

PAIR = (METHOD, SIMPLE)


def validate(batch):
    curves = batch["curves"]
    changes = batch.get("simple_changes")
    watch = batch.get("watch", {})
    if (not isinstance(changes, dict) or not set(PAIR) <= curves.keys()
            or batch["methods"].get(SIMPLE) != SIMPLE_VERSION
            or curves[METHOD].keys() != curves[SIMPLE].keys()
            or changes.keys() != {u for u in curves[METHOD] if curves[METHOD][u] != curves[SIMPLE][u]}
            or not changes.keys() <= watch.get("users", {}).keys()
            or watch.get("peak_methods") != list(PAIR)):
        raise ValueError("V4 简化版版本、覆盖名单或变动户不一致")
    for u, info in changes.items():
        original = batch["layered"]["decisions"][u]
        if (original["mode"] != "state" or original["shape"] != "state"
                or original.get("age", 0) >= PARAMETERS["industrial_days"]
                or info["mode"] != "temperature" or info["shape"] != original["shape"]):
            raise ValueError("V4 简化版只能取消通用运行状态保护")


def compare(batch, actual):
    """Only changed accounts need additional settlement detail. Missing labels stay absent."""
    result = {}
    for u in batch["simple_changes"]:
        info = batch["watch"]["users"][u]
        item = result[u] = {"name": info["name"], "delta_c": info["delta_c"]}
        if u in actual:
            item["energy"] = exact_sum(abs(Decimal(x)) for x in actual[u])
        for method in PAIR:
            values = batch["curves"][method][u]
            record = item[method] = {"forecast": exact_sum(values)}
            if u in actual:
                hours = metrics.paired_hours(actual[u], values)
                worst = max(hours, key=lambda h: abs(Decimal(h["error_mwh"])))
                record.update(metrics.summarize(hours), worst=worst)
    return result


def _rate(amount, energy):
    return 100 * amount / energy if energy else None


def _peak(points):
    day, h = max(points, key=lambda p: abs(Decimal(p[1]["error_mwh"])))
    return dict(day=day, hour=h["hour"], error_mwh=h["error_mwh"], user=h.get("user"))


def _summary(rows):
    changes = defaultdict(list)
    for r in rows:
        for u, item in r["pair"].items():
            if "energy" in item:
                changes[u].append((r["day"], item))
    users = {}
    for u, entries in changes.items():
        energy = sum(Decimal(v["energy"]) for _, v in entries)
        item = users[u] = dict(name=entries[0][1]["name"], days=len(entries))
        for m in PAIR:
            loss = sum(Decimal(v[m]["absolute_mwh"]) for _, v in entries)
            item[m] = dict(wape=_rate(loss, energy), absolute=loss,
                           peak=_peak((day, v[m]["worst"]) for day, v in entries))
        item["saved_mwh"] = item[METHOD]["absolute"] - item[SIMPLE]["absolute"]

    result = dict(days=len(rows), users=users, changed=sum(len(r["pair"]) for r in rows),
                  evaluated=sum(map(len, changes.values())),
                  improved=sum(v["saved_mwh"] > 0 for v in users.values()),
                  worsened=sum(v["saved_mwh"] < 0 for v in users.values()))
    for m in PAIR:
        parts = [(r["day"], r["scores"][m]) for r in rows]

        def total(key):
            return sum(Decimal(s[key]) for _, s in parts)

        rates = [(Decimal(s["wape"]), day) for day, s in parts if s["wape"] is not None]
        result[m] = dict(
            wape=_rate(total("absolute"), total("energy")),
            user_wape=_rate(total("gross"), total("user_energy")),
            daily_wape=_rate(total("daily_absolute"), total("energy")),
            daily_user_wape=_rate(total("daily_gross"), total("user_energy")),
            worst_day=dict(zip(("wape", "day"), max(rates))) if rates else None,
            portfolio_peak=_peak((d, h) for d, s in parts for h in s["hours"]),
            user_peak=_peak((d, s["user_peak"]) for d, s in parts),
            over=sum(len(s["over"]) for _, s in parts),
            absolute=total("absolute"), gross=total("gross"),
        )
    result["saved_mwh"] = result[METHOD]["absolute"] - result[SIMPLE]["absolute"]
    result["user_saved_mwh"] = result[METHOD]["gross"] - result[SIMPLE]["gross"]
    for key, a, b in (("added", SIMPLE, METHOD), ("resolved", METHOD, SIMPLE)):
        result[key] = sum(len(set(r["scores"][a]["over"]) - set(r["scores"][b]["over"])) for r in rows)
    return result


def summarize(rows):
    groups = defaultdict(list)
    for row in rows:
        if ("pair" not in row or not row["scores"] or row["kind"] == "pilot"
                or (row["kind"] == "daily" and row["lead"] == 1)):
            continue
        for tag in ("全部", *row["watch"]["tags"]):
            groups[row["lead"], row["status"], tag].append(row)
    return [dict(lead=lead, status=status, tag=tag, **_summary(parts))
            for (lead, status, tag), parts in sorted(groups.items())]


def _display(key, value):
    if value is None:
        return "—"
    if key == "worst_day":
        return f"{value['day'][5:]} {value['wape']:.3f}"
    if key in ("user_peak", "portfolio_peak"):
        code = f"{value['user']} " if value['user'] else ""
        return f"{code}{value['day'][5:]} {value['hour']:02}时 {Decimal(value['error_mwh']):+.3f}"
    return f"{value:.3f}"


def markdown(data):
    rows = [r for r in data["rows"] if "pair" in r and r["kind"] != "pilot"]
    if not rows:
        return ["## V4 与简化版同批验证", "等待首批同步留样。旧批次不补算，试运行不计分。"]
    lines = [
        "## V4 与简化版同批验证",
        "简化版只取消通用运行状态保护。分组按截止前可见的预报和日历划分，各组可能重叠。"
        "逐户和组合按已到件共同户评分。改善户数只累计该户曲线发生变化的日期。",
        "",
        "|最近交付日|提前|标签|预报温差 ℃|变动户|V4 日量|简化版日量|实绩到件|",
        "|---|---:|---|---:|---:|---:|---:|---:|",
    ]
    latest = {}
    for r in sorted(rows, key=lambda x: x["cutoff"]):
        latest[r["lead"]] = r
    for lead, r in sorted(latest.items()):
        delta = r["watch"]["delta_c"]
        temp = f"{delta:+.1f}" if delta is not None else "—"
        labels = "、".join(r["watch"]["tags"]) or "常规"
        lines.append(f"|{r['day']}|D+{lead}|{labels}|{temp}|{len(r['pair'])}|"
                     f"{Decimal(r['totals'][METHOD]):.3f}|{Decimal(r['totals'][SIMPLE]):.3f}|"
                     f"{r.get('covered', 0)}/{r['common']}|")
    if not data["paired"]:
        return lines + ["", "尚无同批可评分实绩。"]
    lines.extend([
        "", "各对数值按 V4 / 简化版显示。组合最差日为当日分时 WAPE，最大小时偏差保留方向，单位 MWh。"
        "新增和消除均相对同批 V4，按六小时 WAPE 超过 10% 统计。",
        "", "|提前|场景|状态|天数|变动户日到件|改善 / 恶化户|逐户分时 %|组合分时 %|最差日 %|单户最大小时|组合最大小时|新增 / 消除|",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ])
    for s in data["paired"]:
        def pair(key):
            return " / ".join(_display(key, s[m][key]) for m in PAIR)

        state = "齐全" if s["status"] == "scored" else "暂计"
        lines.append(f"|D+{s['lead']}|{s['tag']}|{state}|{s['days']}|{s['evaluated']}/{s['changed']}|"
                     f"{s['improved']} / {s['worsened']}|{pair('user_wape')}|{pair('wape')}|"
                     f"{pair('worst_day')}|{pair('user_peak')}|{pair('portfolio_peak')}|"
                     f"{s['added']} / {s['resolved']}|")
    adverse = []
    for s in data["paired"]:
        users = s["users"]
        if s["tag"] != "全部" or not users:
            continue
        code, item = min(users.items(), key=lambda entry: entry[1]["saved_mwh"])
        if item["saved_mwh"] >= 0:
            continue
        label = "齐全" if s["status"] == "scored" else "暂计"
        peak = item[SIMPLE]["peak"]
        adverse.append(f"|D+{s['lead']}|{label}|{item['name']}（{code}）|{item['days']}|"
                       f"{-item['saved_mwh']:.3f}|{_display('user_peak', peak)}|")
    if adverse:
        lines.extend(["", "各提前天数累计逐时绝差增幅最大的变动户，仅统计实际有变化且实绩已到的日期。",
                      "", "|提前|状态|用户|天数|绝差增加 MWh|简化版最大小时偏差 MWh|",
                      "|---|---|---|---:|---:|---:|", *adverse])
    return lines
