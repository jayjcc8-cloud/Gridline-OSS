"""Read back shared choices and reproduce curves from the frozen settlement revision."""

import argparse
import json
from contextlib import nullcontext
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from src.local_db import local_connection
from src.markets import LOCAL, history, read_snapshot
from src.markets.day_types import known_day_type
from src.markets.history import curve_issue, window_history
from src.markets.registry import meter_scope
from src.modeling import diagnostics, preprocessing, similar_days, similar_replay
from src.modeling.persistence_forward import load
from src.portfolio import rosters
from src.portfolio.scope import sample_scope_issues


def verify_roster(conn, pack, picked, day, cutoff):
    origin, market = pack["origin"], pack["market"]
    roster = rosters.resolve(conn, market, pack["portfolio"], day, cutoff, persist=False)
    assert roster["roster_version"] == origin["roster_version"]
    members = set(roster["members"])
    assert len(members) == len(roster["members"]) == pack["members"]
    absent = set()
    if "roster_rule" in pack or "month_absent" in pack:
        assert pack["roster_rule"] == "delivery_month_absence_v1"
        # Even partial or quarantined days count as receipts. Do not stop at load_through.
        first, received = day.replace(day=1), date.fromisoformat(origin["last"])
        if received >= first:
            seen = history.observed_users(conn, market, first, received, origin["input_revision"])
            absent = members.difference(seen, sample_scope_issues(roster, meter_scope(market)))
        assert pack["month_absent"] == sorted(absent)
    predicted, missing = picked["predictions"].keys(), picked["missing"].keys()
    assert predicted | missing | absent == members
    assert len(predicted) + len(missing) + len(absent) == len(members)


def verify(pack, *, previous=False, conn=None):
    origin = pack["origin"]
    market = pack["market"]
    day = date.fromisoformat(origin["day"])
    cutoff = datetime.fromisoformat(origin["cutoff"])
    last = date.fromisoformat(origin["last"])
    assert last < cutoff.astimezone(LOCAL).date() < day
    if pack["version"] != similar_days.LEGACY_VERSION:
        assert pack["load_through"] not in pack["quarantined_dates"]
        assert date.fromisoformat(pack["load_through"]) <= last
        last = date.fromisoformat(pack["load_through"])
    if pack["prospective"]:
        generated = datetime.fromisoformat(pack["generated_at"])
        assert cutoff <= generated and generated.astimezone(LOCAL).date() < day
    for forecasts in pack["forecasts"].values():
        for f in forecasts:
            assert datetime.fromisoformat(f["issued_at"]) <= datetime.fromisoformat(f["available_at"]) <= cutoff
    picked = pack["results"]["previous_weather" if previous else "similar"]
    users = picked["predictions"]
    shared = picked["reference_dates"]
    ranking = sorted((r for r in pack["audit"]["candidates"] if "score" in r), key=lambda r: (r["score"], r["age"]))
    if previous:
        update = pack["forecast_update"]
        earlier, latest = (datetime.fromisoformat(update[k]["available_at"]) for k in ("previous_source", "current_source"))
        assert earlier < latest <= cutoff
        assert shared == update["previous_dates"] and set(shared) != set(pack["results"]["similar"]["reference_dates"])
    elif ranking:
        assert shared == [r["day"] for r in ranking[:2] if r["score"] <= ranking[0]["score"]+.5]
    else:
        assert shared == pack["results"]["recent"]["reference_dates"]
    dates = sorted({date.fromisoformat(d) for days in [shared, *picked["sample_fallbacks"].values()] for d in days})
    assert not set(map(str, dates)).intersection(pack["quarantined_dates"])
    assert all(day-56*similar_days.DAY <= d <= last and known_day_type(d, cutoff) == origin["target_kind"] for d in dates)
    with (read_snapshot(local_connection(), market) if conn is None else nullcontext(conn)) as snapshot:
        verify_roster(snapshot, pack, picked, day, cutoff)
        rows = window_history(snapshot, dates[0], dates[-1], origin["input_revision"], cutoff, sorted(users),
                              market=market, dates=dates)
    for u, curve in users.items():
        samples = []
        for d in shared+picked["sample_fallbacks"].get(u, []):
            t = date.fromisoformat(d)
            row = rows[u].get(t)
            if not curve_issue(row, 24):
                assert not preprocessing.export_error(market, t, row["amounts"])
                samples.append(row["amounts"])
        assert len(samples) == len(shared)
        assert [sum(col)/len(shared) for col in zip(*samples, strict=True)] == list(map(Decimal, curve))
    if previous:
        return users
    update = pack.get("forecast_update", {})
    assert bool(update.get("changed")) == ("previous_weather" in pack["results"])
    if update.get("changed"):
        before = verify(pack, previous=True, conn=conn)
        impact = update["impact"]
        common = sorted(before.keys() & users.keys())
        assert len(common) == impact["users"]
        assert sorted(users.keys()-before.keys()) == impact["gained"]
        assert sorted(before.keys()-users.keys()) == impact["lost"]
        delta = [sum(Decimal(users[u][h])-Decimal(before[u][h]) for u in common) for h in range(24)]
        assert delta == list(map(Decimal, impact["hourly_change_mwh"]))
        assert update["hours_up"] == sum(x > 0 for x in delta)
        assert update["hours_down"] == sum(x < 0 for x in delta)
    if len(shared) == 2 and "load_comparisons" in pack:
        pair = pack["load_comparisons"][0]
        direct = users.keys()-picked["sample_fallbacks"].keys()
        assert pair["users"] == len(direct)
        assert [pair["first"], pair["other"]] == shared
        curves = [{u: rows[u][date.fromisoformat(d)]["amounts"] for u in direct} for d in shared]
        x, y = [[sum(col) for col in zip(*c.values(), strict=True)] for c in curves]
        delta = [b-a for a, b in zip(x, y, strict=True)]
        assert delta == list(map(Decimal, pair["hourly_change_mwh"]))
        gross = {u: sum(abs(a-b) for a, b in zip(curves[0][u], curves[1][u], strict=True)) for u in direct}
        assert [r["user_code"] for r in pair["top_changes"][:3]] == sorted(
            (u for u in direct if gross[u]), key=lambda u: (-gross[u], u))[:3]
        sx, sy = sum(map(abs, x)), sum(map(abs, y))
        if sx and sy:
            shape = sum(abs(a/sx-b/sy) for a, b in zip(x, y, strict=True))/2
            assert abs(shape-Decimal(pair["shape_gap"])) < Decimal("1e-24")
            assert abs(sum(gross.values())*2/(sx+sy)-Decimal(pair["gross_gap"])) < Decimal("1e-24")
    return users


def verify_current(conn, archived, *, operational):
    origin = archived["origin"]
    live = similar_days.build(conn, archived["market"], archived["portfolio"], date.fromisoformat(origin["day"]),
                              datetime.fromisoformat(origin["cutoff"]), operational=operational)
    assert similar_replay.matches_saved(origin, live["origin"])
    pack = json.loads(json.dumps(live, default=str))
    assert pack["version"] == similar_days.VERSION and ("roster_rule" in pack) is operational
    return pack, verify(dict(pack, prospective=False), conn=conn)


def main(root):
    n = 0
    for directory in sorted((root/"replay").iterdir()):
        baseline = load(directory/"baseline.json.gz")
        assert "actual" not in baseline and all("actual" not in r for r in baseline["rows"])
        for origin in baseline["origins"]:
            item = load(directory/(origin["day"]+".json.gz"))
            assert item["origin"] == origin and not item["prospective"]
            users = verify(item)
            for row in baseline["rows"]:
                if row["day"] == origin["day"]:
                    assert row["hours"] == users[row["user_code"]]
            n += 1
    print("replay", n, "OK", flush=True)
    for file in sorted((root/"forward").glob("*.gz")):
        archived = load(file)
        assert archived["prospective"] is True
        with read_snapshot(local_connection(), archived["market"]) as conn:
            verify(similar_replay.reproduce(conn, archived), conn=conn)
            if archived["version"] != similar_days.VERSION:
                verify_current(conn, archived, operational=False)
            # Even current-version archives were built without the workbench roster rule.
            pack, users = verify_current(conn, archived, operational=True)
        day = date.fromisoformat(pack["origin"]["day"])
        cutoff = datetime.fromisoformat(pack["origin"]["cutoff"])
        market, portfolio = pack["market"], pack["portfolio"]
        expected = similar_days.recommendation(pack)
        assert expected["covered"] == len(users) + len(pack["month_absent"])
        assert expected["full"] is (not pack["results"]["similar"]["missing"])
        assert "generated_at" not in expected and "prospective" not in expected
        response = json.loads(json.dumps(
            diagnostics.recommend_days(market, portfolio, day, cutoff), default=str,
        ))
        assert "detail" not in response
        assert similar_replay.matches_saved(response, expected)
        trial = json.loads(json.dumps(
            diagnostics.recommend_days(market, portfolio, day, cutoff, stability=True), default=str,
        ))
        assert "detail" not in trial
        stability = trial.pop("stability")
        balance = stability["user_balance"]
        assert "predictions" not in balance
        assert 0 <= balance["with_weather"] <= balance["fitted"] <= len(users)
        largest = sorted(users, key=lambda u: (-sum(abs(Decimal(v)) for v in users[u]), u))
        assert balance["by_prediction"] == [u for u in largest if any(map(Decimal, users[u]))][:10]
        protected = set(balance["by_prediction"]) | set(balance["by_recent"])
        assert protected <= users.keys() and balance["protected_users"] == len(protected)
        assert balance["protected"]["changed_users"] <= len(users) - len(protected)
        assert set(balance["synchronous"]["halved_bands"]) <= {"low", "medium", "high"}
        for name in ("gross_mwh", "max_user_mwh", "changed_users"):
            base = Decimal(balance["before"][name])
            assert 0 <= Decimal(balance["protected"][name]) <= base
            assert base/2 <= Decimal(balance["synchronous"][name]) <= base
        agreement = stability["direction_agreement"]
        assert "agreement" not in stability["peer_balance"]
        assert 0 <= agreement["without_leaders"] <= agreement["common"] <= balance["fitted"]
        assert [row["hour"] for row in agreement["hours"]] == list(range(24))
        for row in agreement["hours"]:
            net = Decimal(row["net_mwh"])
            if row["reason"] == "trial":
                assert 5 <= row["participants"] <= agreement["without_leaders"]
                assert abs(net) <= Decimal(row["cap_mwh"])
                assert all(net*Decimal(v) > 0 and abs(net) <= abs(Decimal(v)) for v in row["signals_mwh"])
            else:
                assert net == row["participants"] == 0
        limits = stability["candidate_range"]
        assert 1 <= limits["distinct_curves"] <= limits["single_days"] + limits["pairs"]
        assert Decimal(limits["minimum"]["mwh"]) <= Decimal(limits["selected_mwh"]) <= Decimal(limits["maximum"]["mwh"])
        if "subtotal_hours" in trial:
            assert Decimal(limits["selected_mwh"]) == sum(map(Decimal, trial["subtotal_hours"]))
        coverage = stability["coverage"]
        stale = coverage["stale"]
        assert set(stale) <= users.keys()
        assert coverage["recent_users"] + len(stale) == len(users)
        assert coverage["missing_users"] == len(pack["results"]["similar"]["missing"])
        assert bool(stale) == any(r["code"] == "stale_coverage" for r in trial["decision"]["reasons"])
        scenarios = stability["scenarios"]
        assert [row["value"] for row in scenarios if row["kind"] == "temperature"] == [-1, 1]
        removed = [row for row in scenarios if row["kind"] == "exclude"]
        assert [r["value"] for r in removed] == expected["reference_dates"]
        assert all(r["value"] not in r["reference_dates"] for r in removed)
        flagged = any(r["status"] != "ready" for r in scenarios)
        assert flagged == any(r["code"] == "sensitivity" for r in trial["decision"]["reasons"])
        assert trial.pop("decision")["status"] == ("review" if flagged or stale else expected["decision"]["status"])
        assert similar_replay.matches_saved(trial, {k: v for k, v in expected.items() if k != "decision"})
        preview = json.loads(json.dumps(
            diagnostics.recommend_days(market, portfolio, day, cutoff, robust=True), default=str,
        ))
        assert "detail" not in preview
        candidate = preview.pop("robust")
        assert similar_replay.matches_saved(preview, expected)
        assert "predictions" not in candidate
        if candidate["status"] != "unavailable":
            assert candidate["base"]["reference_dates"] == expected["reference_dates"]
            assert candidate["proposal"]["worst"] <= candidate["base"]["worst"]
            assert candidate["reference_dates"] == candidate["proposal"]["reference_dates"]
            assert 1 <= len(candidate["reference_dates"]) <= 2
            eligible = {r["day"] for r in expected["audit"]["candidates"] if "score" in r}
            assert set(candidate["reference_dates"]) <= eligible
            assert [s["offset"] for s in candidate["scenarios"]] == [-1, 1]
        print(file.name, len(users), "diagnostic, stability and robust OK", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    main(parser.parse_args().root)
