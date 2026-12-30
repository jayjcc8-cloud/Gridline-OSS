import assert from "node:assert/strict";
import { test } from "node:test";
import {
  canonicalAlgorithmFields, canonicalTraderFields, clearReportPreference, defaultEntryUsesAlgorithm,
  legacyTraderPreferenceKey, loadReportPreference, loadTraderPreference, needsAlgorithmCatalog, parseReportPreference,
  readReportEntry, reportFields, reportPreferenceKey, searchString, sidebarReportFields, storeReportPreference,
  traderPreferenceKey, traderReportContext,
} from "../src/app/report-entry.ts";

const q = value => new URLSearchParams(value);
const storage = () => {
  const values = new Map();
  return {
    values,
    getItem: key => values.has(key) ? values.get(key) : null,
    setItem: (key, value) => { values.set(key, String(value)); },
    removeItem: key => { values.delete(key); },
  };
};

test("sidebar report links use one auto entry for every market and never hard-code a portfolio or algorithm", () => {
  const query = q("view=settlements&market=hainan&portfolio=海南零售&date=2026-12-20&revision=164");
  assert.deepEqual(sidebarReportFields("forecast", query), {view: "reports", report: "forecast", entry: "auto"});
  assert.deepEqual(sidebarReportFields("review", query), {view: "reports", report: "review", entry: "auto"});
  // A renamed / test market gets the same target; no market branch remains.
  assert.deepEqual(sidebarReportFields("forecast", query, {weatherAllowed: true}),
    sidebarReportFields("forecast", query, {weatherAllowed: false}));
  const link = searchString({...sidebarReportFields("forecast", query), market: "hainan", portfolio: "海南零售"});
  const params = q(link);
  assert.equal(params.get("entry"), "auto");
  assert.equal(params.get("algorithm"), null);
  assert.equal(params.get("v4"), null);
  assert.equal(params.get("portfolio"), "海南零售");
  assert.equal(params.get("market"), "hainan");
});

test("sidebar keeps explicit report context before automatic selection", () => {
  const candidate = q("view=forecast&market=hainan&portfolio=海南零售&candidate=c1&version=candidate&horizon=day_ahead");
  const trader = sidebarReportFields("review", candidate, {weatherAllowed: false});
  assert.equal(trader.entry, undefined);
  assert.equal(trader.report, "review");
  assert.equal(trader.candidate, "c1");
  assert.equal(trader.version, "candidate");
  assert.equal(trader.horizon, undefined);
  const adoption = sidebarReportFields("forecast", q("view=benchmarks&candidate=c1&adoption_id=a1&mode=official"), {weatherAllowed: true});
  assert.equal(adoption.adoption_id, "a1");
  assert.equal(adoption.mode, undefined, "unsupported legacy page mode is not carried into reports");
  const algorithmQuery = q("view=reports&report=forecast&portfolio=P&algorithm=AF_X&delivery_date=2026-12-25&weather_basis=published_city_consumption");
  const algorithm = sidebarReportFields("review", algorithmQuery, {weatherAllowed: true});
  assert.deepEqual(algorithm, {
    view: "reports", report: "review", portfolio: "P", algorithm: "AF_X",
    delivery_date: "2026-12-25", weather_basis: "published_city_consumption",
  });
  assert.equal(algorithm.entry, undefined);
  assert.equal(sidebarReportFields("review", algorithmQuery, {weatherAllowed: false}).weather_basis, undefined);
  // A page with no report context and only the old evaluation mode is automatic.
  assert.deepEqual(sidebarReportFields("forecast", q("view=benchmarks&mode=trial")), {view: "reports", report: "forecast", entry: "auto"});
  // A legacy v4 report context becomes the unified algorithm parameter.
  const legacy = sidebarReportFields("review", q("view=reports&market=hainan&portfolio=海南零售&v4=AF_V4&delivery_date=2026-12-25"));
  assert.equal(legacy.algorithm, "AF_V4");
  assert.equal(legacy.v4, undefined);
  assert.equal(legacy.delivery_date, "2026-12-25");
  // Switching trader forecast <-> review keeps only supported parameters.
  const review = q("view=reports&report=forecast&portfolio=P&candidate=c1&adoption_id=a1&revision=7&actual_scope=file&weather_basis=published_city_consumption");
  const toForecast = reportFields("forecast", review, {weatherAllowed: true});
  assert.equal(toForecast.revision, undefined);
  assert.equal(toForecast.actual_scope, undefined);
  assert.equal(toForecast.weather_basis, "published_city_consumption");
  const toReview = reportFields("review", review, {weatherAllowed: true});
  assert.equal(toReview.revision, "7");
  assert.equal(toReview.actual_scope, "file");
  assert.equal(toReview.weather_basis, "published_city_consumption");
  assert.equal(reportFields("forecast", q("view=reports&candidate=c1&weather_basis=published_city_consumption"), {weatherAllowed: false}).weather_basis, undefined);
  assert.equal(reportFields("forecast", q("view=reports&algorithm=AF&weather_basis=unknown")).weather_basis, undefined);
  const publicWeight = q("view=reports&algorithm=AF&weather_basis=published_city_consumption");
  assert.equal(reportFields("forecast", publicWeight, {weatherAllowed: true}).weather_basis, "published_city_consumption");
  assert.equal(reportFields("forecast", publicWeight, {weatherAllowed: false}).weather_basis, undefined);
  assert.equal(reportFields("forecast", q("view=reports&candidate=c1&weather_basis=published_city_consumption"), {weatherAllowed: true}).weather_basis, "published_city_consumption");
});

test("legacy v4 bookmarks translate to normalized selection intents; algorithm always wins over v4", () => {
  assert.deepEqual(readReportEntry(q("view=reports&v4=AF_V4")), {mode: "algorithm", intent: {kind: "id", id: "AF_V4", day: null}});
  assert.deepEqual(readReportEntry(q("v4=AF_V4&delivery_date=2026-12-25")), {mode: "algorithm", intent: {kind: "id", id: "AF_V4", day: "2026-12-25"}});
  assert.deepEqual(readReportEntry(q("v4=latest&delivery_date=2026-12-25")), {mode: "algorithm", intent: {kind: "latest", day: "2026-12-25", source: "research"}});
  assert.deepEqual(readReportEntry(q("algorithm=v4-latest")), {mode: "algorithm", intent: {kind: "latest", day: null, source: "research"}});
  assert.deepEqual(readReportEntry(q("algorithm=AF_EXPLICIT&v4=AF_OLD")), {mode: "algorithm", intent: {kind: "id", id: "AF_EXPLICIT", day: null}});
  assert.deepEqual(readReportEntry(q("algorithm=latest&v4=AF_OLD")), {mode: "algorithm", intent: {kind: "latest", day: null, source: null}});
  assert.deepEqual(readReportEntry(q("algorithm=v4-latest&v4=AF_OLD")), {mode: "algorithm", intent: {kind: "latest", day: null, source: "research"}});
  assert.equal(reportFields("forecast", q("view=reports&algorithm=AF_EXPLICIT&v4=AF_OLD&portfolio=P")).algorithm, "AF_EXPLICIT");
  assert.equal(reportFields("forecast", q("view=reports&algorithm=latest&v4=AF_OLD&portfolio=P")).algorithm, "latest");
});

test("only entry=auto starts automatic selection; explicit trader actions and bare report links stay on the trader", () => {
  assert.deepEqual(readReportEntry(q("view=reports&report=forecast")), {mode: "trader", explicit: false});
  assert.deepEqual(readReportEntry(q("view=reports&entry=auto")), {mode: "auto"});
  for (const context of ["candidate=c1", "adoption_id=a1", "version=candidate", "candidate=c1&algorithm="])
    assert.equal(readReportEntry(q("view=reports&entry=auto&" + context)).mode, "trader");
  assert.deepEqual(readReportEntry(q("entry=auto&adoption_id=a1")), {mode: "trader", explicit: true});
  // Empty legacy parameters are absent, not invalid versions; a bad non-empty v4 is an error intent.
  assert.deepEqual(readReportEntry(q("view=reports&report=forecast&v4=")), {mode: "trader", explicit: false});
  assert.deepEqual(readReportEntry(q("v4=AF_MISSING")), {mode: "algorithm", intent: {kind: "id", id: "AF_MISSING", day: null}});
  // The marker is ignored as soon as an explicit algorithm intent exists.
  assert.equal(readReportEntry(q("entry=auto&algorithm=latest")).mode, "algorithm");
  assert.equal(readReportEntry(q("entry=auto&v4=latest")).mode, "algorithm");
  const trader = {mode: "trader", explicit: true};
  assert.equal(needsAlgorithmCatalog(trader, {mode: "algorithm", id: "AF", day: null, weatherBasis: null}, true), false);
});

test("catalog ownership policy: only explicit algorithm, algorithm preference or allowed first default reads it", () => {
  const auto = {mode: "auto"};
  const explicit = {mode: "algorithm", intent: {kind: "latest", day: null, source: null}};
  const algorithmPref = {mode: "algorithm", id: "AF", day: null, weatherBasis: null};
  const traderPref = {mode: "trader", candidate: "c1", adoptionId: null, version: "candidate", revision: null, actualScope: null, weatherBasis: null};
  assert.equal(needsAlgorithmCatalog(explicit, null, false), true);
  assert.equal(needsAlgorithmCatalog(auto, null, true), true);
  assert.equal(needsAlgorithmCatalog(auto, null, false), false);
  assert.equal(needsAlgorithmCatalog(auto, algorithmPref, false), true);
  assert.equal(needsAlgorithmCatalog(auto, algorithmPref, true), true);
  assert.equal(needsAlgorithmCatalog(auto, traderPref, true), false);
  assert.equal(needsAlgorithmCatalog({mode: "trader", explicit: false}, algorithmPref, true), false);
  for (const [additional, research, allowed] of [[false, true, false], [false, false, false], [true, false, false], [true, true, true]])
    assert.equal(defaultEntryUsesAlgorithm(additional, research), allowed);
});

test("preference keys separate market, portfolio and forecast/review, including trader targets", () => {
  const keys = new Set([
    reportPreferenceKey("hainan", "海南零售", "forecast"),
    reportPreferenceKey("hainan", "海南零售", "review"),
    reportPreferenceKey("hainan", "海南其他盘", "forecast"),
    reportPreferenceKey("guangdong", "海南零售", "forecast"),
  ]);
  assert.equal(keys.size, 4);
  assert.notEqual(traderPreferenceKey("hainan", "海南零售", "forecast"), traderPreferenceKey("hainan", "海南零售", "review"));
  assert.notEqual(legacyTraderPreferenceKey("hainan", "海南零售"), traderPreferenceKey("hainan", "海南零售", "forecast"));
  const a = storage();
  const scope = {market: "hainan", portfolio: "海南零售", kind: "forecast"};
  storeReportPreference(a, scope, "?algorithm=AF_FORECAST&delivery_date=2026-12-25");
  storeReportPreference(a, {...scope, kind: "review"}, "?algorithm=AF_REVIEW");
  storeReportPreference(a, {...scope, portfolio: "海南其他盘"}, "?algorithm=AF_OTHER");
  storeReportPreference(a, {...scope, market: "guangdong"}, "?algorithm=AF_GD");
  assert.equal(loadReportPreference(a, scope).preference.id, "AF_FORECAST");
  assert.equal(loadReportPreference(a, {...scope, kind: "review"}).preference.id, "AF_REVIEW");
  assert.equal(loadReportPreference(a, {...scope, portfolio: "海南其他盘"}).preference.id, "AF_OTHER");
  assert.equal(loadReportPreference(a, {...scope, market: "guangdong"}).preference.id, "AF_GD");
  clearReportPreference(a, scope);
  assert.equal(loadReportPreference(a, scope).preference, null);
  assert.equal(loadReportPreference(a, scope).raw, null);
  assert.equal(loadReportPreference(a, {...scope, kind: "review"}).preference.id, "AF_REVIEW");
});

test("expired or malformed preferences clear only their own report item and never another kind or trader target", () => {
  const a = storage();
  const scope = {market: "hainan", portfolio: "海南零售", kind: "forecast"};
  const trader = "?view=reports&report=forecast&market=hainan&portfolio=海南零售&candidate=c1&version=candidate";
  storeReportPreference(a, scope, trader);
  assert.ok(loadTraderPreference(a, scope));
  assert.equal(loadTraderPreference(a, {...scope, kind: "review"}), trader, "legacy shared trader target is available for a kind without its own");
  assert.equal(loadTraderPreference(a, {...scope, market: "guangdong"}), null, "legacy trader fallback never crosses market");
  assert.equal(loadTraderPreference(a, {...scope, portfolio: "海南其他盘"}), null, "legacy trader fallback never crosses portfolio");
  storeReportPreference(a, {...scope, kind: "review"}, "?algorithm=AF_REVIEW");
  // A failed or expired algorithm location does not produce a new preference.
  assert.equal(storeReportPreference(a, scope, "?algorithm=latest"), null);
  assert.equal(loadReportPreference(a, scope).raw, trader, "invalid writes leave the stored target untouched");
  clearReportPreference(a, scope);
  assert.equal(loadReportPreference(a, scope).raw, null);
  assert.equal(loadTraderPreference(a, scope), trader, "clearing the report preference keeps the explicit trader target");
  assert.equal(loadTraderPreference(a, {...scope, kind: "review"}), trader, "clearing forecast does not clear review trader target");
  assert.equal(loadReportPreference(a, {...scope, kind: "review"}).preference.id, "AF_REVIEW");
  assert.equal([...a.values.keys()].filter(key => key === reportPreferenceKey("hainan", "海南零售", "forecast")).length, 0);
  assert.equal([...a.values.keys()].length, 3, "review report, trader.forecast and legacy trader remain");
  const broken = {getItem() { throw Error("blocked"); }, setItem() { throw Error("blocked"); }, removeItem() { throw Error("blocked"); }};
  assert.deepEqual(loadReportPreference(broken, scope), {raw: null, preference: null});
  assert.equal(storeReportPreference(broken, scope, trader).mode, "trader");
  assert.equal(loadTraderPreference(broken, scope), null);
  clearReportPreference(broken, scope);
});

test("preference writes remember a trader target per kind and restore the same kind first", () => {
  const a = storage();
  const scope = {market: "guangdong", portfolio: "广东零售", kind: "forecast"};
  const forecast = "?view=reports&report=forecast&market=guangdong&portfolio=广东零售&candidate=forecast-c1&version=candidate";
  const review = "?view=reports&report=review&market=guangdong&portfolio=广东零售&candidate=review-c1&adoption_id=a1&revision=7&actual_scope=portfolio";
  assert.equal(storeReportPreference(a, scope, forecast).mode, "trader");
  assert.equal(storeReportPreference(a, {...scope, kind: "review"}, review).mode, "trader");
  assert.equal(loadTraderPreference(a, scope), forecast);
  assert.equal(loadTraderPreference(a, {...scope, kind: "review"}), review);
  // Algorithm reports overwrite report.<kind> but leave the trader target intact.
  storeReportPreference(a, scope, "?view=reports&report=forecast&market=guangdong&portfolio=广东零售&algorithm=AF_GD&delivery_date=2026-12-25");
  assert.equal(loadReportPreference(a, scope).preference.id, "AF_GD");
  assert.equal(loadTraderPreference(a, scope), forecast);
  assert.deepEqual(parseReportPreference("?algorithm=latest"), null);
  assert.deepEqual(parseReportPreference("?v4=AF_V4"), null);
  assert.deepEqual(parseReportPreference("?candidate="), null);
  assert.deepEqual(parseReportPreference("?view=reports&report=forecast"), null);
  assert.deepEqual(parseReportPreference("?algorithm=AF&weather_basis=unknown"), {mode: "algorithm", id: "AF", day: null, weatherBasis: null});
});

test("canonical algorithm URLs keep scope/day/weather, drop legacy markers, and round-trip without drift", () => {
  const fields = canonicalAlgorithmFields({
    kind: "review", market: "guangdong", portfolio: "广东零售", algorithmId: "AF_GD_1",
    day: "2026-12-25", weatherBasis: "published_city_consumption",
  });
  assert.deepEqual(fields, {
    view: "reports", report: "review", market: "guangdong", portfolio: "广东零售",
    algorithm: "AF_GD_1", delivery_date: "2026-12-25", weather_basis: "published_city_consumption",
  });
  const once = searchString(fields);
  const parsed = parseReportPreference(once);
  assert.deepEqual(parsed, {mode: "algorithm", id: "AF_GD_1", day: "2026-12-25", weatherBasis: "published_city_consumption"});
  const repaired = canonicalAlgorithmFields({
    kind: "review", market: "guangdong", portfolio: "广东零售", algorithmId: parsed.id,
    day: parsed.day, weatherBasis: parsed.weatherBasis,
  });
  assert.equal(searchString(repaired), once, "a second canonicalization must be identical (replace does not loop)");
  assert.deepEqual(readReportEntry(q(once)), {mode: "algorithm", intent: {kind: "id", id: "AF_GD_1", day: "2026-12-25"}});
  for (const absent of ["v4", "entry", "candidate", "adoption_id", "version", "revision", "actual_scope", "mode"])
    assert.equal(q(once).has(absent), false);
  // A concrete legacy ID normalizes to algorithm; a latest alias normalizes only after selection.
  const normalized = canonicalAlgorithmFields({kind: "forecast", market: "hainan", portfolio: "", algorithmId: "AF_HN", day: "2026-12-26"});
  assert.equal(normalized.portfolio, undefined);
  assert.equal(normalized.algorithm, "AF_HN");
  assert.equal(normalized.v4, undefined);
  assert.equal(normalized.entry, undefined);
});

test("canonical trader URLs preserve adopted versions and review-only parameters", () => {
  assert.deepEqual(readReportEntry(q("entry=auto&delivery_date=2026-12-25")), {mode: "trader", explicit: false});
  const adopted = canonicalTraderFields({
    day: "2026-12-25",
    kind: "review", market: "hainan", portfolio: "海南零售", candidate: "c1", adoptionId: "a1",
    version: "candidate", revision: 164, actualScope: "file", weatherBasis: "published_city_consumption",
  });
  assert.deepEqual(adopted, {
    delivery_date: "2026-12-25",
    view: "reports", report: "review", market: "hainan", portfolio: "海南零售", candidate: "c1",
    adoption_id: "a1", revision: "164", actual_scope: "file", weather_basis: "published_city_consumption",
  });
  assert.equal(adopted.version, undefined);
  const preview = canonicalTraderFields({kind: "forecast", market: "hainan", portfolio: "海南零售", candidate: "c2",
    adoptionId: null, version: "candidate", revision: "9", actualScope: "file"});
  assert.equal(preview.version, "candidate");
  assert.equal(preview.adoption_id, undefined);
  assert.equal(preview.revision, undefined);
  assert.equal(preview.actual_scope, undefined);
  const explicitForecast = canonicalTraderFields({kind: "forecast", market: "hainan", portfolio: "海南零售", candidate: "c2",
    adoptionId: null, version: null});
  assert.equal(explicitForecast.version, "candidate");
  for (const absent of ["v4", "entry", "algorithm"]) assert.equal(absent in adopted, false);
  assert.deepEqual(parseReportPreference("?" + new URLSearchParams(adopted)), {
    mode: "trader", candidate: "c1", adoptionId: "a1", version: null, revision: "164",
    actualScope: "file", weatherBasis: "published_city_consumption",
  });
  assert.deepEqual(traderReportContext(q("reference_date=2026-12-01&user=U1&hour=7&algorithm=AF&v4=OLD&entry=auto&weather_basis=published_city_consumption")),
    {reference_date: "2026-12-01", user: "U1", hour: "7"});
  assert.deepEqual(traderReportContext(q("reference_date=&user=&hour=")), {});
});
