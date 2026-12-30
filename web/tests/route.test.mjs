import assert from "node:assert/strict";
import { test } from "node:test";
import { matchesScope, portfolioMode, readRoute, resolvePortfolio, switchScope } from "../src/app/route.ts";

const fields = params => Object.fromEntries(new URL(params, "https://example.test").searchParams);

test("market and portfolio switches share the same explicit filter rules", () => {
  const old = {
    market:"a", portfolio:"旧盘", candidate:"c", adoption_id:"a", version:"v", algorithm:"ml",
    user:"u", user_code:"u", hour:"9", revision:"16", dataset:"d", period:"period", group:"page",
    action:"generate", stage:"edit", focus:"u", expected_snapshot:"snapshot", roster_version:"r",
    position_revision:"5", reference_snapshot:"draft", reference_date:"2026-06-01", compare_version:"old",
    date:"2026-11-11", date_end:"2026-11-20", day:"2026-11-09", days:"28", unknown:"secret"
  };
  for (const [input, keep] of [
    [{view:"monitor"}, {tab:"users", date:old.date}],
    [{view:"reports"}, {report:"review"}],
    [{view:"profiles", tab:"weights"}, {tab:"weights"}],
    [{view:"forecast", horizon:"annual"}, {horizon:"annual"}],
    [{view:"samples", tab:"selection"}, {tab:"selection"}],
    [{view:"archive", adopted:"1"}, {date:old.date, date_end:old.date_end, adopted:"1"}],
    [{view:"quality"}, {day:old.day, days:old.days}],
    [{view:"performance"}, {day:old.day, days:old.days}],
    [{view:"audit"}, {}],
    [{view:"rosters",target:"2026-12-01"}, {day:old.day, target:"2026-12-01"}],
    [{view:"samples",tab:"processing",scope:"user",start_date:old.date,end_date:old.date_end},
      {tab:"processing", scope:"roster", start_date:old.date, end_date:old.date_end}],
    [{view:"actuals"}, {day:old.day, days:old.days}],
    [{view:"delivery"}, {day:old.day}],
    [{view:"positions"}, {day:old.day}],
    [{view:"benchmarks", comparison:"forward"}, {day:old.day, days:old.days, comparison:"forward"}],
  ]) {
    const query = new URLSearchParams({...old,...input});
    const expected = {view:input.view,...keep};
    assert.deepEqual(fields(switchScope(query, "b")), {market:"b", ...expected});
    assert.deepEqual(fields(switchScope(query, "a", "盘.2 + &")), {market:"a", portfolio:"盘.2 + &", ...expected});
    assert.equal(query.get("candidate"), "c");
  }
});

test("legacy routes preserve their intent and only primary version IDs bypass auto selection", () => {
  for (const [query, view, mode] of [
    ["", "monitor", null],
    ["date=2026-01-01&revision=2", "settlements", null],
    ["view=samples&tab=raw&candidate=1", "settlements", null],
    ["view=samples&candidate=1", "samples", "history"],
    ["view=samples&tab=datasets&candidate=1", "samples", null],
    ["candidate=1", "forecast", "history"],
    ["candidate=1&horizon=monthly", "forecast", "required"],
    ["period=2&horizon=multi_day", "forecast", "history"],
    ["view=reports&candidate=1&algorithm=latest", "reports", "required"],
    ["view=archive", "archive", "archive"],
    ["view=upstream", "upstream", null],
    ["view=reports&candidate=1&v4=latest", "reports", "required"],
  ]) {
    const r = readRoute(new URLSearchParams(query));
    assert.equal(r.view, view);
    assert.equal(portfolioMode(r.view, r.pinned, r.sampleTab), mode);
  }
});

test("a missing or wrong portfolio never falls back to a different one", () => {
  assert.ok(resolvePortfolio("required", "", []).notice);
  assert.deepEqual(resolvePortfolio("required", "", ["A"]), {auto:"A"});
  assert.ok(resolvePortfolio("required", "", ["A","B"]).notice);
  assert.ok(resolvePortfolio("required", "B", ["A"]).error);
  for (const mode of ["archive", "history", "rosters", "audit"])
    assert.deepEqual(resolvePortfolio(mode, "B", ["A"]), {});
  const owner = {market:"b", portfolio:"B"};
  assert.ok(matchesScope(owner, null, null));
  assert.ok(!matchesScope(owner, "a", "B"));
  assert.ok(!matchesScope(owner, "b", "A"));
  assert.ok(!matchesScope({market:"b"}, "b", "A"));
});

test("switching market or portfolio on a report keeps only kind and delivery day, clearing old report identities", () => {
  const query = new URLSearchParams({
    view:"reports", report:"review", market:"hainan", portfolio:"旧盘", candidate:"c", adoption_id:"a",
    version:"v", algorithm:"AF_OLD", v4:"AF_V4", revision:"7", actual_scope:"file", source:"sha",
    source_row:"12", user:"U", hour:"9", weather_basis:"published_city_consumption",
    delivery_date:"2026-12-25", entry:"auto", mode:"trial", date:"2026-12-20", day:"2026-12-01",
    reference_date:"2026-06-01", weight_basis:"published_city_consumption",
  });
  const fields = Object.fromEntries(new URL(switchScope(query, "guangdong", "新盘"), "https://example.test").searchParams);
  assert.deepEqual(fields, {
    market:"guangdong", portfolio:"新盘", view:"reports", report:"review", delivery_date:"2026-12-25",
  });
  // The original query is never mutated by switching.
  assert.equal(query.get("candidate"), "c");
  assert.equal(query.get("algorithm"), "AF_OLD");
});
