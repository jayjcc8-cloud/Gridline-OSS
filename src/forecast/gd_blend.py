"""Automatic Guangdong forecasts. The common similar-day payload remains the storage contract."""

from datetime import date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import json
from math import isfinite
import subprocess
import sys

from ..markets import LOCAL
from ..modeling import similar_base
from ..modeling.guangdong_outlook import LAGS, MARKET, MIN_COHORT, PORTFOLIO, _pack
from ..versions import fingerprint
from . import gd_inference, schedule, similar
from .gd_metering import Metering, PLAN, starting_profiles

DAY = timedelta(days=1)
VERSION = "gd_hour_blend_v1"


def enabled(settings, market, portfolio, cutoff):
    start = settings.get("guangdong_hour_blend_from")
    return bool(start and (market, portfolio) == (MARKET, PORTFOLIO)
                and cutoff.astimezone(LOCAL).date() >= date.fromisoformat(start))


def adjusted(value, info, h):
    return Decimal(str(float(value) * info["ratio"][h] * info["factor"]))


def _blend(w, users):
    rows = [u for u in users if not u["gap"]]
    if w.origin["target_kind"] not in ("工", "一", "六", "日"):
        return {"fallback": "特殊日型，低置信度"}
    if (w.day-w.end).days not in LAGS:
        return {"fallback": "超出温区模型已拟合档位"}
    if len(rows) < MIN_COHORT:
        return {"fallback": "有样本户不足"}
    inputs = []
    for u in rows:
        code = u["user_code"]
        loads = {str(d): list(map(float, w.history[code][d]["amounts"])) for d in w.valid.get(code, ())}
        inputs.append(dict(user_code=code, loads=loads, locked=bool(u.get("zeroed")), values=u["values"],
                           reference_dates=u["reference_dates"], reference_weights=u.get("reference_weights"),
                           reference_fallback=u.get("reference_fallback", "weighted")))
    weather = {key: {city: {str(d): v for d, v in records.items()} for city, records in getattr(w, key).items()}
               for key in ("issued", "observed")}
    request = dict(day=str(w.day), cutoff=w.cutoff.isoformat(), end=str(w.end), rows=inputs,
                   cities=sorted(set(w.cities.values())-{None}), **weather)
    raw = json.dumps(request, sort_keys=True, allow_nan=False).encode()
    run = subprocess.run([sys.executable, "-IB", gd_inference.__file__], input=raw, capture_output=True,
                         timeout=180, env={name: "1" for name in ("OMP_NUM_THREADS", "VECLIB_MAXIMUM_THREADS",
                                                                "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS")})
    if run.returncode:
        raise ValueError("广东温区模型校验或推理失败：" + run.stderr.decode(errors="replace")[-350:])
    info = json.loads(run.stdout)
    if info.get("release") != gd_inference.RELEASE or info.get("request") != sha256(raw).hexdigest():
        raise ValueError("温区推理回执与请求不符")
    if "fallback" in info:
        return info
    codes = set(info.pop("adjusted"))
    if (not codes or not codes <= {r["user_code"] for r in rows if not r.get("zeroed")}
            or len(info["ratio"]) != 24 or not all(isfinite(v) and v > 0 for v in [*info["ratio"], info["factor"]])
            or datetime.fromisoformat(info["weather_at"]) > w.cutoff
            or max(info["last_pair"], info["train_through"]) > str(w.end)):
        raise ValueError("广东温区模型输出或资料截止异常")
    for u in rows:
        if u["user_code"] in codes:
            u["gd_adjusted"] = True
            u["values"] = [format(adjusted(v, info, i), "f") for i, v in enumerate(u["values"])]
    return dict(info, adjusted_count=len(codes))


def _previous(conn, w, codes):
    if (w.day+DAY).day != 1 or not codes:
        return {}
    rows = conn.execute("""
        SELECT c.candidate_id, c.payload FROM forecast.generations g
        JOIN forecast.candidates c USING (candidate_id)
        WHERE g.actor=%s AND g.created_at<=%s AND c.payload->>'market'=%s AND c.payload->>'portfolio'=%s
          AND c.payload->>'delivery_date' BETWEEN %s AND %s
          AND c.payload->'similar_days'->'guangdong'->>'version'=%s
    """, (schedule.ACTOR, w.cutoff, MARKET, PORTFOLIO, str(w.day.replace(day=1)), str(w.day-DAY), VERSION))
    previous = starting_profiles(w.day, w.cutoff)
    for row in rows:
        p = row["payload"]
        d = date.fromisoformat(p["delivery_date"])
        if "FC_" + fingerprint(p) != row["candidate_id"] or datetime.fromisoformat(p["cutoff"]) > w.cutoff:
            raise ValueError("变损分配所用日前版本与原件不符")
        for user in p["users"]:
            if user["user_code"] in codes and not user["gap"] and not user.get("gd_loss"):
                previous[user["user_code"], d] = row["candidate_id"], list(map(Decimal, user["values"]))
    return previous


def select(conn, day, cutoff, roster, method, limit, preceding):
    cutoff = cutoff.astimezone(LOCAL)
    metering = Metering()
    w = similar_base.prepare(conn, MARKET, PORTFOLIO, day, cutoff, operational=True,
                            version=similar_base.VERSION, gd_metering=metering)
    pack, _ = _pack(w, limit)
    users, meta = similar.from_pack(roster, pack, w.history, w.valid, method, limit)
    for u in users:
        code = u["user_code"]
        changes = {str(d): row["sample_changes"] for d, row in w.history.get(code, {}).items()
                   if row.get("sample_changes") and str(d) in u["reference_dates"]}
        if changes:
            u["sample_changes"] = changes
    info = _blend(w, users)
    codes = metering.codes.intersection(roster["members"])
    previous = _previous(conn, w, codes)
    if (day+DAY).day == 1 and codes:
        for stamp, payload in (preceding or {}).items():
            if datetime.fromisoformat(payload["cutoff"]) != cutoff or stamp >= str(day):
                raise ValueError("变损分摊需要同一截止的前序日预测")
            key = "FC_" + fingerprint(payload)
            for u in payload["users"]:
                if u["user_code"] in codes and not u["gap"] and not u.get("gd_loss"):
                    previous[u["user_code"], date.fromisoformat(stamp)] = key, list(map(Decimal, u["values"]))
    losses = metering.apply(users, w, previous)
    meta["similar_days"]["guangdong"] = dict(info, version=VERSION, through_limit=str(cutoff.date()-4*DAY),
                                           metering=PLAN, restored=metering.restored, losses=losses)
    if "reference_kind" in w.origin:
        meta["calendar_basis"] = "法定假期采用普通周末气象相似日，低置信度"
    meta["calendar_basis"] += "。广东" + ("相似日基准，" + info["fallback"] if "fallback" in info else "温区混合")
    if losses:
        meta["calendar_basis"] += "，月末按户分摊变损"
    return w.source, w.history, users, meta


def scheduled_week(dsn, start, cutoff, saved):
    """The caller holds the schedule lock. Only append missing originals, never refresh a saved slot."""
    from . import periods
    from .storage import publish_snapshot
    first = {k: v for k, v in saved.items() if k not in ("candidate_id", "generated_at")}
    key = saved["candidate_id"]
    if ("FC_" + fingerprint(first) != key or first["delivery_date"] != str(start)
            or datetime.fromisoformat(first["cutoff"]) != cutoff
            or (first["market"], first["portfolio"]) != (MARKET, PORTFOLIO)
            or first["similar_days"].get("guangdong", {}).get("version") != VERSION):
        raise ValueError("原日前版本不符合本次定时预测，保留原件，停止生成多日")

    def publish(conn):
        if existing := schedule.guangdong_period(conn, key):
            return existing
        header, calendar, evidence = periods._build_daily(
            conn, start, start+6*DAY, MARKET, PORTFOLIO, cutoff, first=first)
        header["schedule_candidate_id"] = key
        pid = periods._period_id(header, calendar, evidence)
        return periods._save(conn, pid, header, calendar, evidence)["period_id"]

    return publish_snapshot(dsn, MARKET, "periods", publish)
