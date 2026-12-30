"""Local Guangdong ordinary-day evidence. Never writes candidates, adoptions or readings."""

import argparse
import json
import os
import shutil
import subprocess
import sys
from contextlib import redirect_stdout
from datetime import date, datetime
from itertools import pairwise, product
from pathlib import Path
from tempfile import mkdtemp

import agreement
import as_issued
import collective_review as cr
import event_review
import numpy as np
import research
import supplement
import validation
from archive import HERE, OUT, RUN
from data import DAY, hashfile
from inputs_local import read

STAGES = [
    "archive",
    "stale_review",
    "collective",
    "collective_review",
    "polling",
    "poll_review",
    "layers",
    "calibration",
    "recovery",
    "diagnostics",
    "temperature",
    "freshness",
    "temperature_review",
    "decision",
    "independent",
    "as_issued",
    "seeds",
    "information_value",
    "miss_review",
    "anchor_test",
    "anchor_review",
    "remainder",
    "remainder_review",
    "watchlist",
    "watch_review",
    "group_delay",
    "priority",
    "guard",
    "guard_review",
    "thermal",
    "thermal_review",
    "outside_wx",
    "cool",
    "cool_review",
    "supplement",
    "origins",
    "recurring",
    "recurring_review",
    "relative",
    "relative_review",
    "agreement",
    "overlap",
    "overlap_review",
    "direct_vintages",
    "missing_risk",
]
EXPERIMENTS = (
    "expiry",
    "collective",
    "polling",
    "layers",
    "calibration",
    "recovery",
    "temperature",
    "freshness",
    "anchor",
    "remainder",
    "watchlist",
    "guard",
    "thermal",
    "cool",
    "recurring",
    "relative",
    "overlap",
)
GROUPS = (
    ("dec", "dec18", "12 月 18 天"),
    ("sim4", "sim4", "跨月 D−5"),
    ("sim5", "sim5", "跨月 D−6"),
)


def get(name, root=OUT):
    return read(root / f"{name}.json")


def follow_up_checks(root, models, label, k, original, totals):
    missed = get("missed", root)[label]
    assert (
        missed["actual_up"]
        == original["up"]
        == missed["hit"] + missed["miss"] + missed["reverse"]
    )
    assert missed["hit"] == original["up_hit"]
    assert abs(sum(missed["group_gap"]) - missed["all_gap"]) < 1e-7
    assert abs(sum(missed["four_hours"]) - missed["all_gap"]) < 1e-7
    a = get("anchor_check", root)[label]
    e = get("group_delay", root)[label]
    if label == "dec":
        days = [str(q["day"]) for q in missed["cases"]]
        assert (
            days
            == [f"2026-12-{d}" for d in (17, 18, 21, 25)]
            == [c["day"] for c in e["cases"]]
        )
        assert all(
            r["end"] < r["day"] and r["big"] <= r["selected_big"] == 20
            for r in missed["cases"]
        )
        assert [r["big"] for r in missed["cases"]] == [20, 20, 20, 19]
        assert all(
            0 < r["voters"] <= r["n"] and r["count_up"] + r["count_down"] <= r["voters"]
            for r in missed["cases"]
        )
        assert len(a["details"]) == 18 and all(
            r["through"] < r["day"] for r in a["details"]
        )
    assert a["methods"]["hour"]["main"] == {
        key: q["corrected"] for key, q in totals.items()
    }
    for result in a["methods"].values():
        full = result["all"]
        assert full["hit"] == original["hit"] + full["incremental"] - full["lost"]
        assert (
            full["up_recovered"] <= missed["miss"]
            and full["added_agree"] <= full["added"]
        )
        assert full["guesses"] == full["hit"] + full["false"] + full["reverse"]
    assert set(e["timing"]) == {"visible", "4", "3", "2", "1"}
    for h in e["timing"].values():
        assert h["added"] == h["extra_right"] + h["extra_wrong"] + h["extra_false"]
        assert (
            h["extra_right"]
            == h["extra_onset"] + h["extra_continued"] + h["extra_boundary"]
        )
        assert h["hit"] == original["hit"] + h["extra_right"] and h["lost"] == 0
        assert h["added"] <= h["available"] <= original["n"]
    for experiment, detail, ref in (
        ("anchor", "anchor_check", "hour"),
        ("remainder", "remainder_check", "primary"),
        ("watchlist", "watch_check", "primary"),
    ):
        values = models[experiment]["scores"][k]["models"]
        ref_score = models["temperature"]["scores"][k]["models"][ref]
        paired = get(detail, root)[label]["paired"]
        for metric in ("hourly", "daily", "tail", "net"):
            assert abs(values[ref][metric] - ref_score[metric]) < 1e-7
        assert set(values) == set(paired)
        for tag, score in values.items():
            assert (
                abs(paired[tag]["pp"] - (ref_score["hourly"] - score["hourly"])) < 1e-8
            )
    w = get("watch_check", root)[label]
    u = w["window"]
    assert sum(u["distribution"]) == u["fresh"] == u["exact"] + u["left"]
    assert u["distribution"][0] + u["ahead"] == u["fresh"] <= w["eligible_uses"]
    assert u["used_and_ahead"] <= min(u["used_before"], u["ahead"])
    assert u["same_issue"] <= u["exact"] and sum(u["sums"][:2]) == u["sums"][2]
    for count, dropped, normal in w["reselected"]:
        assert 0 <= normal <= dropped <= count
    for count, used, held in w["forward"]:
        assert 0 <= held <= used <= count
    priority = get("priority", root)[label]
    assert (
        priority["cases"]
        == get("diagnostics", root)[label]["components"]["group_counts"][1]
    )
    assert priority["advance_count"] <= priority["comparable"] <= priority["cases"]
    assert priority["advance_mwh"] <= priority["comparable_mwh"] <= priority["absolute"]
    assert (
        w["full_days"]
        <= w["eligible_days"]
        <= priority["previous_days"]
        <= w["days"]
        == priority["days"]
    )
    for limit in (3, 10):
        n, weight, volume = priority["top" + str(limit)]
        assert n <= min(priority["days"] * limit, priority["cases"])
        assert 0 <= volume <= weight <= priority["absolute"]


def equal(a, b):
    np.testing.assert_allclose(a, b, atol=1e-7, rtol=0)


def check_comparisons(root, models, label, k, original, totals):
    target = models["temperature"]["scores"][k]
    n = target["days"]

    def results(name):
        return models[name]["scores"][k]["models"]

    def compare(first, second, tag):
        for metric in ("hourly", "daily", "tail", "net", "gain_mwh"):
            equal(first[tag][metric], second[tag][metric])

    for name in ("guard", "thermal", "cool", "recurring", "relative", "overlap"):
        for tag in ("hour", "primary"):
            compare(results(name), results("temperature"), tag)
    for tag in ("hour_midpoint", "primary_midpoint"):
        compare(results("cool"), results("thermal"), tag)
    for name in ("recurring", "overlap"):
        compare(results(name), results("cool"), "hour_blend")
    compare(results("overlap"), results("guard"), "references")

    guard = get("guard_check", root)[label]
    temp = get("thermal_check", root)[label]
    cool = get("cool_check", root)[label]
    missed = get("missed", root)[label]
    for ref in ("primary", "hour"):
        data = guard[ref]["groups"]
        assert data["all"]["n"] == n
        assert data["all"]["changed"] == data["up"]["n"] + data["down"]["n"]
        assert data["pause"]["n"] == data["skip_up"]["n"] + data["skip_down"]["n"]
        assert data["miss"]["n"] == missed["miss"]
        equal(data["miss"]["net"][0], missed["all_gap"])
        equal(data["all"]["gain"], data["up"]["gain"] + data["down"]["gain"])
        equal(data["all"]["skip_gain"], -data["pause"]["gain"])
        for name, pair in guard[ref]["paired"].items():
            equal(
                pair["pp"],
                results("guard")[ref]["hourly"] - results("guard")[name]["hourly"],
            )
        bands = temp[ref]["bands"]
        assert sum(v["days"] for v in bands.values()) == n
        equal(sum(v["gain"] for v in bands.values()), data["all"]["gain"])
        for method, checks in (("thermal", temp[ref]["models"]), ("cool", cool[ref])):
            for tag, test in checks.items():
                scores = results(method)
                equal(
                    test["paired"]["vs_" + ref + "_pp"],
                    scores[ref]["hourly"] - scores[tag]["hourly"],
                )
                warning = test["warning"]
                assert (
                    warning["actual"] == original["actual"]
                    and warning["n"] == original["n"]
                )
                assert (
                    warning["guesses"]
                    == warning["hit"] + warning["false"] + warning["reverse"]
                )
                assert (
                    warning["actual"]
                    == warning["hit"] + warning["miss"] + warning["reverse"]
                )
                assert (
                    warning["first"]
                    == warning["first_up"] + warning["first_down"]
                    <= totals["onset"]["n"]
                )
        blend = cool[ref][ref + "_blend"]
        assert blend["changed"] <= sum(
            v["days"] for t, v in bands.items() if t in ("mild", "cold")
        )
        if ref == "hour":
            assert blend["changed"] == (17 if label == "dec" else 2)

    for name in ("recurring", "relative", "overlap"):
        review = get(name + "_check", root)[label]
        scores = results(name)
        assert review["paired"].keys() == scores.keys()
        for tag, pair in review["paired"].items():
            ref = "hour_blend" if name == "overlap" else "hour"
            if name == "recurring":
                ref = {"primary_repeat": "primary", "blend_repeat": "hour_blend"}.get(
                    tag, ref
                )
            equal(pair["pp"], scores[ref]["hourly"] - scores[tag]["hourly"])
            assert pair["wins"] + pair["losses"] <= n
    repeat = get("recurring_check", root)[label]["subsets"]
    assert repeat["miss"]["n"] == missed["miss"]
    equal(repeat["all"]["gain"], repeat["miss"]["gain"] + repeat["other"]["gain"])
    overlap = get("overlap_check", root)[label]
    for key, ref in (("from_baseline", "joint"), ("from_hour", "hour")):
        summary = overlap["robustness"][key]
        assert len(summary["blocks"]) == 6
        equal(summary["gain"], sum(summary["blocks"]))
        equal(
            summary["gain"],
            results("cool")["hour_blend"]["gain_mwh"]
            - results("cool")[ref]["gain_mwh"],
        )
    equal(
        overlap["robustness"]["from_hour"]["gain"],
        cool["slices"]["hour_blend"]["all"]["gain"],
    )
    for tag, groups in overlap["groups"].items():
        parts = [groups[t] for t in ("opposed", "agree", "inactive")]
        assert sum(p["n"] for p in parts) == n
        equal(
            sum(p["hour_gain"] for p in parts),
            target["den"] * overlap["paired"][tag]["pp"] / 100,
        )
    if label == "dec":
        cases = [q for q in guard["cases"] if q["miss"]]
        assert [q["day"] for q in cases] == [r["day"] for r in missed["cases"]]
        equal(
            np.sum([q["gap"] for q in cases], axis=0),
            guard["primary"]["groups"]["miss"]["net"],
        )
        for day, g in zip(cool["days"], guard["cases"], strict=True):
            assert (
                g["first"]
                <= g["last"]
                <= g["through"]
                == day["through"]
                < g["day"]
                == day["day"]
            )
            equal(day["actual"] - day["mwh"][0], g["gap"][3])
            equal(day["error"][0], g["hourly"][3])
        check = cool["slices"]["hour_blend"]
        equal(check["timing"]["issued"][0], check["all"]["gain"])
        assert check["timing"]["shift_count"] == n - 1


def check_direction(root, label, totals):
    origins = get("origins", root)[label]
    relative = get("relative_check", root)[label]
    by_rule = get("agreement", root)[label]
    assert (
        relative["all"]["n"] == origins["adjacent"] == (17 if label == "dec" else 162)
    )
    assert relative["all"]["observed"] <= relative["all"]["possible"]
    assert relative["all"]["stable"] == relative["stable_only"]["n"]
    for field in ("n", "observed", "possible", "stable"):
        assert (
            relative["same"][field] + relative["different"][field]
            == relative["all"][field]
        )
    starts = origins["series"]["all"]
    assert sum(c["n"] for c in starts.values()) == totals["onset"]["n"]
    assert (
        sum(c["hits"] for c in starts.values()) == totals["onset"]["corrected"]["hit"]
    )
    for v in starts.values():
        values = v["signed_average"]
        equal(values[0], sum(values[1:]))
        assert sum(v["robust"]) == v["n"]
    for group in ("all", "same", "different"):
        for section in ("full", "stable"):
            row = by_rule[section][group]
            assert row["n"] == relative[group]["n" if section == "full" else "stable"]
            for name, score in row["policies"].items():
                assert row["actual"] == score["hit"] + score["reverse"] + score["miss"]
                assert (
                    score["alerts"] == score["hit"] + score["reverse"] + score["false"]
                )
                assert score["firm_hit"] <= score["hit"] <= score["possible_hit"]
                equal(
                    row["large_change_mwh"], score["missed_mwh"] + score["covered_mwh"]
                )
                if section == "full" and name in relative[group]["methods"]:
                    test = relative[group]["methods"][name]
                    assert all(
                        score[f] == test[f] for f in ("hit", "reverse", "miss", "false")
                    )
    if label != "dec":
        return
    assert relative["all"]["observed"] == 7854 and relative["all"]["possible"] == 7942
    assert by_rule["alternate"] == by_rule["full"]
    assert sorted(by_rule["counterfactual"]) == ["2026-12-23", "2026-12-24"]
    for day, info in zip(relative["dates"], by_rule["days"], strict=True):
        assert day["through"] < day["date"] == info["date"]
        assert day["n"] + day["missing"] == day["before"]
        equal((day["up"] - day["down"]) / day["n"], day["actual"])
        assert day["stable"] and (cr.classes(day["bounds"]) == info["truth"]).all()
        np.testing.assert_array_equal(agreement.rule(day["pred"]), info["calls"])
    rows = {d["date"]: d for d in relative["dates"]}
    for d in origins["adjacent_cases"]:
        equal(d["total"], d["load"] + d["anchor"] + d["membership"])
        r = rows[d["day"]]
        equal([d["direct"], d["delta_mwh"]], [r["actual"], r["net_mwh"]])
        assert r["n"] == d["n"]


def check_receipts(root, models, days):
    for estimates in (
        get("thermal_check", root)["training"],
        get("relative_check", root)["fits"],
    ):
        assert len(estimates) == 9
        for k, fit in estimates.items():
            assert (
                fit["first"] <= fit["last"] <= fit["stop"]
                and k == f"{fit['stop']}-{fit['lag']}"
            )
    outside = get("outside_wx", root)
    assert outside["label_revision"] == 28 and len(outside["excluded"]) == 5
    assert [r["day"] for r in outside["issued"]] == [
        "2026-11-28",
        "2026-11-29",
        "2026-12-02",
    ]
    for r in outside["issued"]:
        clock = datetime.fromisoformat(r["cutoff"])
        assert (
            max(datetime.fromisoformat(r[key]) for key in ("received", "latest_wx"))
            <= clock
        )
        assert (
            r["training"]["last"]
            <= r["training"]["stop"]
            == "2026-09-25"
            < r["through"]
            < r["cutoff"]
        )
        assert clock.date() + DAY == date.fromisoformat(r["day"])
        assert (
            100 <= r["measured"] <= r["population"]
            and sum(r["voters"]) <= r["measured"]
        )
        equal(r["truth"], (r["voters"][0] - r["voters"][1]) / r["measured"])
    overlap = get("overlap_check", root)
    for tag in ("joint", "primary", "hour", "hour_blend"):
        equal(
            overlap["earlier_pair"]["hourly"][tag],
            models["cool"]["scores"]["alternate"]["models"][tag]["hourly"],
        )
    paired = overlap["paired_dates"]
    for outcome in (
        paired["from_baseline"],
        paired["from_hour"],
        *paired["proposals"].values(),
    ):
        assert sum(outcome[c] for c in ("better", "worse", "other", "unchanged")) == 179
    assert paired["from_hour"]["unchanged"] == 177
    risk = get("missing_risk", root)
    assert sum(r["users"] for r in risk["parts"].values()) == 520
    assert sum(r["missing"] for r in risk["parts"].values()) == 529
    for a, b in zip(risk["days"], days, strict=True):
        assert a["date"] == b["day"] and a["missing"] == b["gaps"]
    equal(np.sum([a["limits"] for a in risk["days"]], axis=0), risk["limits"])
    equal(np.asarray(risk["limits"])[:, 0], np.asarray(overlap["dec"]["bounds"])[:, 2:])
    seen = risk["seen"]
    assert seen["users"] == 520 - risk["parts"]["persistent"]["users"] == 496
    assert seen["complete_days"] == sum(r["scored"] == seen["users"] for r in days)
    priority = seen["priority"]
    assert (
        priority["day"] == days[-1]["day"]
        and priority["users"] == seen["users"] - days[-1]["scored"]
    )
    equal(priority["mwh"], risk["days"][-1]["missing_mwh_forecast"])
    for n in (3, 5):
        equal(
            sum(r["mwh"] for r in priority["top"][:n]),
            priority["mwh"] * priority["shares"][str(n)],
        )
    for item in seen["examples"]:
        older, newer = item["snapshots"]
        assert (
            item["day"] < older["received"] < newer["received"]
            and older["revision"] < newer["revision"]
        )
        assert older["observed"] < newer["observed"] <= seen["users"]
    direct = get("direct_vintages", root)
    batches = {}
    for r in get("vintages", root)["records"]:
        batches.setdefault(r["day"], []).append(r["cutoff"])
    pairs = {
        (a, b)
        for x, y in pairwise(sorted(batches))
        for a, b in product(batches[x], batches[y])
    }
    assert len(direct["days"]) == 7 and len(direct["rows"]) == len(pairs) == 17
    assert pairs == {(r["earlier"], r["cutoff"]) for r in direct["rows"]}
    issued = {r["cutoff"]: r["pred"][1] for r in direct["rows"]}
    replayed = {
        r["date"]: r["pred"][3] for r in get("relative_check", root)["dec"]["dates"]
    }
    assert [c["day"] for c in direct["clock_effect"]] == [
        "2026-12-22",
        "2026-12-22",
        "2026-12-25",
    ]
    for c in direct["clock_effect"]:
        old, now = c["versions"]
        equal(old["signal"], issued[old["cutoff"]])
        equal(now["signal"], replayed[c["day"]])
        equal(sum(c["effects"].values()), now["signal"] - old["signal"])
        for version in c["versions"]:
            assert version["through"] < version["cutoff"] < c["day"]
            for part in version["weather"]:
                for start, received in part["clocks"]:
                    assert (
                        datetime.fromisoformat(start)
                        <= datetime.fromisoformat(received)
                        <= datetime.fromisoformat(version["cutoff"])
                    )
    for r in direct["rows"]:
        assert r["earlier"] < r["cutoff"] < r["date"] and r["through"] < r["cutoff"]
        assert 100 <= r["measured"] <= r["n_prior"] <= 520
        equal((r["pred"][0] + r["pred"][1]) / 2, r["pred"][2])
        np.testing.assert_array_equal(cr.classes(r["pred"][:3]), r["calls"][:3])
    for mark in ("first", "last"):
        trial = get("cool_check", root)["vintages"][mark]["score"]
        previous = get("vintage_weather", root)["results"][mark]
        assert (
            trial["days"] == previous["days"] == 8
            and trial["coverage"] == previous["coverage"]
        )
        equal(trial["models"]["hour"]["hourly"], previous["models"]["hour"]["hourly"])
        cases = [r for r in direct["rows"] if r[mark]]
        assert len(cases) == len({r["date"] for r in cases}) == 7
        actual = cr.classes([r["truth"] for r in cases])
        assert np.count_nonzero(actual) == direct[mark]["actual"]
        for tag, calls in zip(
            direct["order"], np.asarray([r["calls"] for r in cases]).T, strict=True
        ):
            score = direct[mark]["tests"][tag]
            assert (
                score["alerts"]
                == np.count_nonzero(calls)
                == score["hit"] + score["false"] + score["reverse"]
            )
            assert score["hit"] == np.count_nonzero((calls == actual) & (actual != 0))
            assert score["reverse"] == np.count_nonzero(calls * actual < 0)
            assert (
                score["miss"] + score["hit"] + score["reverse"]
                == direct[mark]["actual"]
            )


def check_results(root):
    assert not root.is_symlink()
    models = {k: get(k, root) for k in EXPERIMENTS}
    report = get("diagnostics", root)
    alerts = get("early_check", root)
    decision = get("decision", root)
    events = get("events", root)
    n = get("reconciliation", root)
    assert (
        n["cases"] == 8831
        and n["voters"] == 8361
        and len(n["cutoff_perturbations"]) == 6
    )
    assert n["used"] == report["dec"]["timing"]["references"]
    assert n["distinct"] == report["dec"]["timing"]["distinct"]
    assert n["repeated"] == report["dec"]["timing"]["repeated"]
    assert [row["day"] for row in report["dec"]["days"]] == [
        f"2026-12-{d:02}" for d in range(8, 26)
    ]
    assert sum(d["gaps"] for d in report["dec"]["days"]) == 529
    for label, k, title in GROUPS:
        base = models["layers"]["scores"][k]
        expected = 18 if label == "dec" else 179
        assert base["days"] == expected
        for item in models.values():
            assert set(item["issued"]) == {"dec", "sim4", "sim5"}
            assert set(item["scores"]) == {
                "dec18",
                "dec23",
                "dec15",
                "fixed18",
                "sim4",
                "sim5",
                "alternate",
            }
            s = item["scores"][k]
            assert (
                s["days"] == expected
                and s["coverage"] == base["coverage"]
                and abs(s["den"] - base["den"]) < 1e-7
            )
            assert s["models"]["joint"] == base["models"]["joint"]
            for test in s["models"].values():
                assert (
                    0 <= test["daily"] <= test["hourly"] + 1e-9
                    and test["win"] + test["loss"] <= expected
                )
                assert (
                    abs(
                        test["pp"]
                        - (base["models"]["joint"]["hourly"] - test["hourly"])
                    )
                    < 1e-8
                )
        main = base["models"]["primary"]
        for name, t in (
            ("calibration", "primary"),
            ("recovery", "three"),
            ("temperature", "primary"),
            ("freshness", "primary"),
            ("anchor", "primary"),
            ("remainder", "primary"),
            ("watchlist", "primary"),
        ):
            x = models[name]["scores"][k]["models"][t]
            np.testing.assert_allclose(
                [x[c] for c in ("hourly", "daily", "tail", "net")],
                [main[c] for c in ("hourly", "daily", "tail", "net")],
                atol=1e-7,
                rtol=0,
            )
        assert abs(main["gain_mwh"] - sum(report[label]["components"]["gains"])) < 1e-7
        assert (
            abs(
                main["hourly"]
                - get("post_outcome", root)[label]["scores"]["primary"]["hourly"]
            )
            < 1e-10
        )
        assert (
            abs(
                get("weather_check", root)[label]["tests"]["hour"]["vs_primary_pp"]
                - alerts[label]["tests"]["hour"]["vs_primary_pp"]
            )
            < 1e-9
        )
        for signal in alerts[label]["tests"].values():
            avg = signal["blended"]
            assert avg["guesses"] == avg["hit"] + avg["reverse"] + avg["false"]
            assert avg["actual"] == avg["hit"] + avg["miss"] + avg["reverse"]
            assert avg["n"] == avg["actual"] + avg["false"] + avg["quiet"]
            assert avg["n"] == (18 if label == "dec" else 175)
            assert sum(a["right"] for a in signal["calls"].values()) == avg["hit"]
            assert signal["certain"] <= avg["hit"] <= signal["possible"]
        assert sum(x["n"] for x in decision[label]["parts"].values()) == expected
        for variant in events[label].values():
            groups = variant["groups"]
            for name, one in groups.items():
                for model in event_review.POLICIES:
                    t = one[model]
                    assert (
                        t["new_calls"]
                        == t["new_hit"] + t["new_reverse"] + t["new_false"]
                    )
                    assert t["new_calls"] <= t["alerts"]
                    assert name != "boundary" or not t["new_calls"]
                    assert t["up_hit"] + t["down_hit"] == t["hit"]
                    assert t["hit"] + t["reverse"] <= t["alerts"] <= one["n"]
                    if name == "onset":
                        assert t["new_hit"] <= t["hit"] <= one["up"] + one["down"]
        totals = events[label]["full"]["groups"]
        original = alerts[label]["tests"]["hour"]["blended"]
        assert sum(x["corrected"]["hit"] for x in totals.values()) == original["hit"]
        assert sum(t["n"] for t in totals.values()) == original["n"]
        assert sum(t["up"] + t["down"] for t in totals.values()) == original["actual"]
        follow_up_checks(root, models, label, k, original, totals)
        check_comparisons(root, models, label, k, original, totals)
        check_direction(root, label, totals)
        assert (
            decision[label]["score"]["models"]["continuous"]
            == models["temperature"]["scores"][k]["models"]["hour"]
        )
        for tag in ("hour", "full"):
            v = models["freshness"]["scores"][k]["models"][tag]
            assert (
                abs(
                    v["hourly"]
                    - models["temperature"]["scores"][k]["models"][tag]["hourly"]
                )
                < 1e-10
            )
    assert models["layers"]["scores"]["fixed18"]["coverage"] == 448 * 18
    check_receipts(root, models, report["dec"]["days"])
    shadow = get("priority", root)["observation"]
    assert shadow["signature"] == as_issued.ORIGINAL_SHA
    assert len(shadow["cases"]) == 3 and shadow["same_order"]
    assert shadow["through"] < shadow["cutoff"] < shadow["day"]
    assert (
        abs(sum(abs(row["signed"]) for row in shadow["cases"]) - shadow["included"])
        < 1e-8
    )
    for row in shadow["cases"]:
        assert row["old"] and len(row["recent"]) == 3
        assert all(
            d <= shadow["through"]
            for d, _ in row["old"] + row["remaining"] + row["recent"]
        )
        assert abs(row["stable"] - row["signed"]) < 1e-8
    assert len(get("seeds", root)["scores"]) == 15
    assert (
        len(get("vintages", root)["records"]) == 12
        and get("vintages", root)["shadow"] == as_issued.ORIGINAL_SHA
    )
    assert get("vintage_weather", root)["targets"] == hashfile(root / "vintages.json")
    for a, b in zip(
        events["original"]["records"], get("vintages", root)["records"], strict=True
    ):
        assert a["day"] == b["day"] and a["cutoff"] == b["cutoff"]
    dec = alerts["dec"]
    assert len(dec["clock"]) == 18 and len(dec["days"]) == 18
    assert all(d["through"] < d["newest"] < d["day"] for d in dec["clock"])
    assert sum(d["revisions"] for d in dec["clock"]) == 0
    assert all(
        r["day"] == d["day"] for r, d in zip(dec["clock"], dec["days"], strict=True)
    )


def verify():
    if not __debug__ or RUN != HERE or (HERE / "manifest.json").is_symlink():
        raise RuntimeError("请从 study 入口启用断言并核对原始资料")
    seal = read(HERE / "manifest.json")
    required = (
        {p.name for p in HERE.glob("*.py")}
        | {"study", "protocol.md", "observation.json", "temperature_observation.json"}
        | {"result/" + p.name for p in OUT.glob("*.json")}
    )
    assert set(seal) == required
    for name, sha in seal.items():
        path = HERE / name
        if path.is_symlink() or not path.is_file() or hashfile(path) != sha:
            raise ValueError(f"封存研究有变化，请核对 {name}")
    with redirect_stdout(sys.stderr):
        research.verify()
    validation.check()
    supplement.verify()
    check_results(OUT)
    print(
        f"已核对本轮 {len(seal)} 项，包括 {sum(n.startswith('result/') for n in seal)} 份结果、原件签名和两份独立留样。",
        file=sys.stderr,
    )
    return seal


def reproduce():
    seal = verify()
    scratch = Path(mkdtemp(prefix="replay-", dir=HERE))
    try:
        for name in STAGES:
            print(f"复算 {name}", flush=True)
            with (scratch / "run.log").open("a") as out:
                subprocess.run(
                    [sys.executable, "-Bu", str(HERE / f"{name}.py")],
                    cwd=HERE.parents[1],
                    env={**os.environ, "GD_REF_SCRATCH": str(scratch)},
                    stdout=out,
                    stderr=subprocess.STDOUT,
                    check=True,
                )
        check_results(scratch / "result")
        issued = {
            "result/" + p.name: hashfile(p) for p in (scratch / "result").glob("*.json")
        }
        expected = {k: v for k, v in seal.items() if k.startswith("result/")}
        if issued != expected:
            raise ValueError(
                [
                    k
                    for k in sorted(issued.keys() | expected.keys())
                    if issued.get(k) != expected.get(k)
                ]
            )
        assert verify() == seal
    except BaseException:
        print(f"保留输入和日志 {scratch}", file=sys.stderr)
        raise
    shutil.rmtree(scratch)
    print(
        f"独立重建 393 批、替代批、12 个原始批次及 30 日两份留样，{len(issued)} 份结果签名一致。"
    )


def report():
    verify()
    print(
        "组合普通日 WAPE，日量 / 逐时，单位为 %。所有预测与实绩在同一批企业上按时点配对。"
    )
    for label, key, title in GROUPS:
        s = get("cool")["scores"][key]
        print(f"\n{title}   {s['days']} 天   {s['coverage']:,} 个可比户日")
        for tag, name in (
            ("joint", "原研究基准"),
            ("primary", "分组调整"),
            ("hour", "另校正气温"),
            ("hour_blend", "校温后按温区混合"),
        ):
            b = s["models"][tag]
            print(
                f"  {name}  {b['daily']:.4f} / {b['hourly']:.4f}  最差一成逐时 {b['tail']:.4f}"
            )
        blend = get("cool_check")[label]["hour"]["hour_blend"]
        print(
            f"  温区混合相对单独校温仅改变 {blend['changed']}/{s['days']} 天，以下提示与组合调量分开评估。"
        )
        z = get("early_check")[label]["tests"]["hour"]
        h = z["blended"]
        inc = z["calls"]["new"]
        print(
            f"  同星期偏离按校温合并提示。{h['n']} 天可判，实际 {h['actual']} 天明显，提示 {h['guesses']}，命中 {h['hit']}，虚报 {h['false']}，反向 {h['reverse']}，漏报 {h['miss']}。"
        )
        print(
            f"  原预测未越线的 {inc['calls']} 次新增提示，方向命中 {inc['right']} 次，与原组合应调方向一致 {inc['book_agrees']} 次。"
        )
        events = get("events")[label]["full"]["groups"]
        start = events["onset"]
        continued = events["continuation"]
        print(
            f"  变化首日原组合判对 {start['embedded']['hit']}/{start['n']}，合并判对 {start['corrected']['hit']}/{start['n']}，"
            f"其中 {start['corrected']['new_hit']} 次为新出现的方向。延续日合并判对 {continued['corrected']['hit']}/{continued['n']}。"
        )
        prior = get("priority")[label]
        adjacent = get("agreement")[label]["full"]
        for group, policy, description in (
            ("all", "weather", "同户环比天气提示"),
            ("same", "strict", "同日型环比双方同向且均越线"),
        ):
            series = adjacent[group]
            test = series["policies"][policy]
            print(
                f"  {description}，{series['n']} 个相邻日中实际明显 {series['actual']}，提示 {test['alerts']}，命中 {test['hit']}，虚报 {test['false']}，反向 {test['reverse']}，漏报 {test['miss']}。"
            )
        watch = get("watch_check")[label]
        info = watch["window"]
        again, expired, _ = watch["reselected"][0]
        print(
            f"  连续七天可查的新撤销中，{info['ahead']}/{info['fresh']} 至少可提前一天标记。"
            f"近一周标过又入选的 {again} 条中，今天有 {expired} 条已不符合撤销条件。"
        )
        print(
            f"  前一天可完整识别的撤日影响占 {prior['advance_mwh'] / prior['comparable_mwh']:.1%}，"
            f"每天按影响取前十户覆盖 {prior['top10'][1] / prior['absolute']:.1%}。均按半差绝对值。"
        )
    miss = get("missed")["dec"]
    print(
        f"\n12 月 17、18、21、25 日上行未报，原组合少估 {miss['all_gap']:.2f} MWh。"
        f"可比户中剔除规模前二十户后少估 {miss['group_gap'][1]:.2f} MWh。"
    )
    direct = get("direct_vintages")
    print("原件覆盖 8 个交付日，连续 7 对可查。各批只作复核，不重复计天。")
    for mark, desc in (("first", "最早"), ("last", "最晚")):
        pair = direct[mark]
        h = pair["tests"]["weather"]
        versions = get("cool_check")["vintages"][mark]["score"]["models"]
        print(
            f"  每日取{desc}原件，逐时 WAPE 校温 {versions['hour']['hourly']:.4f}% → 温区混合 {versions['hour_blend']['hourly']:.4f}%。环比天气命中 {h['hit']}/{pair['actual']}，反向 {h['reverse']}，漏报 {h['miss']}。"
        )
    last = direct["days"][-1]
    replay = get("relative_check")["dec"]["dates"][-1]
    print(
        f"  25 日环比净增户占比，原件天气估计 {last['low'][1]:+.2%}，11 时回放 {replay['pred'][3]:+.2%}，可评实绩 {replay['actual']:+.2%}。"
    )
    proof = get("priority")["observation"]
    earlier = read(as_issued.STAMP)
    later = read(supplement.STAMP)
    additions = later["sealed"]["models"]
    print(
        f"30 日原留样生成于 {earlier['generated']}，原封存值 {earlier['sealed']['total'][1]:,.3f} MWh。"
    )
    print(
        f"追加研究对照生成于 {later['generated']}，门槛修正后 {additions['stable']['total']:,.3f}，校温 {additions['hour']['total']:,.3f}，温区混合 {additions['hour_blend']['total']:,.3f} MWh。"
    )
    print(f"12 月 30 日留样，资料截止 {proof['cutoff']}，按已计入撤日影响复核前三户。")
    for r in proof["cases"]:
        print(
            f"  {r['name']}，旧日 {'、'.join(day for day, _ in r['old'])}，半差 {r['signed']:+.3f} MWh。"
        )
    risk = get("missing_risk")
    print(
        f"12 月主窗口缺 529 个户日，其中持续未到 {risk['parts']['persistent']['missing']}，其余 {risk['parts']['mixed']['missing']}。缺报未填零。"
    )
    print("仅供研究。两档跨月模拟日期重叠。月末变损由交易员最终处理，未写入业务预测。")


def observe():
    verify()
    print(
        json.dumps(supplement.compare(), ensure_ascii=False, indent=2, allow_nan=False)
    )


if __name__ == "__main__":
    actions = {
        "report": report,
        "verify": verify,
        "observe": observe,
        "reproduce": reproduce,
    }
    p = argparse.ArgumentParser(
        description="广东组合参考日和同向变化研究，仅用本地已到资料。"
    )
    p.add_argument(
        "mode",
        choices=tuple(actions),
        nargs="?",
        default="report",
        help="报告、验证、独立观察评分或全流程重算",
    )
    actions[p.parse_args().mode]()
