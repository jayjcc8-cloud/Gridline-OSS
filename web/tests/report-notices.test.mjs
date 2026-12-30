import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { marketPresentationConfig, presentationForMarket } from "../src/app/market-presentation.ts";
import {
  algorithmReportStateLabel, businessNotices, dedupeNotices, draftNotices, semanticsAssessment,
} from "../src/app/report-notices.ts";
import { WEATHER_BASIS_PARAM } from "../src/app/report-entry.ts";
import {
  PUBLIC_WEATHER_OVERRIDE, weatherEligibility,
} from "../src/app/weather-eligibility.ts";
import { forecastDraftModeLabel, forecastWeightName } from "../src/forecast/forecast-api.ts";

const eligible = (input = {}) => weatherEligibility({
  support: "supported", ...input,
});
const reasons = items => items.map(item => item.reason);
const texts = items => items.map(item => item.text).join("\n");

test("weather override policy is shared and fact-driven for every capability combination", () => {
  assert.equal(PUBLIC_WEATHER_OVERRIDE, WEATHER_BASIS_PARAM);
  // A supported market may keep a legal existing override without gap data.
  const inherited = eligible({ requested: WEATHER_BASIS_PARAM, kind: "forecast" });
  assert.deepEqual(inherited, {
    supported: true, linkBasis: WEATHER_BASIS_PARAM, requestBasis: WEATHER_BASIS_PARAM,
    canSwitch: true, reason: "supported-override",
  });
  // Without an override, both original dynamic facts must match.
  const baseline = eligible({ weightGap: "缺少城市权重", weightBasis: "portfolio_actuals" });
  assert.deepEqual(baseline, {
    supported: true, linkBasis: null, requestBasis: null, canSwitch: true, reason: "supported-base",
  });
  for (const input of [
    { weightGap: null, weightBasis: "portfolio_actuals" },
    { weightGap: "", weightBasis: "portfolio_actuals" },
    { weightGap: "缺少城市权重", weightBasis: "roster_city_actuals" },
    { weightGap: "缺少城市权重", weightBasis: "published_city_consumption" },
    { weightGap: "缺少城市权重", weightBasis: null },
    {},
  ]) {
    const result = eligible(input);
    assert.equal(result.canSwitch, false, JSON.stringify(input));
    assert.equal(result.requestBasis, null);
    assert.equal(result.linkBasis, null);
  }
  // Unsupported and unknown capabilities never enable switch, URL or request.
  for (const support of ["unsupported", null, undefined]) {
    for (const input of [
      { requested: WEATHER_BASIS_PARAM, weightGap: "gap", weightBasis: "portfolio_actuals" },
      { requested: "unknown", weightGap: "gap", weightBasis: "portfolio_actuals" },
    ]) {
      assert.deepEqual(weatherEligibility({ support, ...input }), {
        supported: false, linkBasis: null, requestBasis: null, canSwitch: false, reason: "unsupported",
      });
    }
  }
  // Legal text such as an unknown/legacy value is never carried or requested.
  for (const requested of ["unknown", "PUBLISHED_CITY_CONSUMPTION", "", " ", null]) {
    const result = eligible({ requested });
    assert.equal(result.linkBasis, null);
    assert.equal(result.requestBasis, null);
    assert.equal(result.canSwitch, false);
    assert.equal(result.reason, requested && requested.trim() ? "invalid-override" : "not-eligible");
  }
  // An override may still reveal the selector on a supported baseline-eligible report.
  const invalidWithBase = eligible({
    requested: "unknown", weightGap: "gap", weightBasis: "portfolio_actuals",
  });
  assert.equal(invalidWithBase.canSwitch, true);
  assert.equal(invalidWithBase.linkBasis, null);
  assert.equal(invalidWithBase.reason, "invalid-override");
});

test("review requests require the focused shape while forecast requests do not", () => {
  const forecast = eligible({ requested: WEATHER_BASIS_PARAM, kind: "forecast" });
  assert.equal(forecast.requestBasis, WEATHER_BASIS_PARAM);
  assert.equal(forecast.canSwitch, true);
  const focused = eligible({ requested: WEATHER_BASIS_PARAM, kind: "review", reviewFocus: true });
  assert.equal(focused.requestBasis, WEATHER_BASIS_PARAM);
  assert.equal(focused.linkBasis, WEATHER_BASIS_PARAM);
  assert.equal(focused.canSwitch, true);
  // A candidate review with an invalid/missing revision keeps the legal URL
  // override, but must not send it to the non-focused endpoint (HTTP 422).
  const unfocused = eligible({ requested: WEATHER_BASIS_PARAM, kind: "review", reviewFocus: false });
  assert.deepEqual(unfocused, {
    supported: true, linkBasis: WEATHER_BASIS_PARAM, requestBasis: null, canSwitch: false,
    reason: "review-requires-focus",
  });
  assert.equal(eligible({
    requested: WEATHER_BASIS_PARAM, kind: "review", reviewFocus: false,
    weightGap: "gap", weightBasis: "portfolio_actuals",
  }).canSwitch, false);
  assert.equal(eligible({ kind: "forecast", reviewFocus: false }).canSwitch, false);
});

test("weather capability remains portable when the same profile is configured for another market", () => {
  const facts = {code: "trial_alias", name: "测试地市", workbench: true, meter_scope: "settlement_user",
    forward: true, machine_learning: true};
  const renamed = { ...marketPresentationConfig, trial_alias: marketPresentationConfig.guangdong };
  const presentation = presentationForMarket(facts, "测试业务盘", "测试地市", renamed);
  const capability = weatherEligibility({
    support: presentation.publicWeatherWeight, requested: WEATHER_BASIS_PARAM,
    weightGap: "原带缺口", weightBasis: "portfolio_actuals",
  });
  assert.deepEqual(capability, eligible({
    requested: WEATHER_BASIS_PARAM, weightGap: "原带缺口", weightBasis: "portfolio_actuals",
  }));
  assert.equal(weatherEligibility({ support: presentationForMarket({ ...facts, meter_scope: "other" }).publicWeatherWeight,
    requested: WEATHER_BASIS_PARAM }).canSwitch, false);
});

test("semantic assessment distinguishes confirmed, inferred, unconfirmed, unknown and missing facts", () => {
  assert.deepEqual(semanticsAssessment({ hainan_semantics_confirmed: true }), {
    state: "confirmed", archiveInferred: false, confirmed: true,
  });
  assert.deepEqual(semanticsAssessment({
    unit_status: "CONFIRMED", interval_status: "CONFIRMED", availability_status: "CONFIRMED",
  }), { state: "confirmed", archiveInferred: false, confirmed: true });
  assert.deepEqual(semanticsAssessment({ hainan_semantics_confirmed: false }), {
    state: "unconfirmed", archiveInferred: false, confirmed: false,
  });
  assert.deepEqual(semanticsAssessment({
    unit_status: "INFERRED", interval_status: "INFERRED", availability_status: "INFERRED_FROM_ARCHIVE",
    semantics_status: "APPLIED",
  }), { state: "inferred", archiveInferred: true, confirmed: false });
  assert.deepEqual(semanticsAssessment({ unit_status: "pending" }), {
    state: "unconfirmed", archiveInferred: false, confirmed: false,
  });
  assert.deepEqual(semanticsAssessment({ unit_status: "CONFIRMED", interval_status: "CONFIRMED" }), {
    state: "missing", archiveInferred: false, confirmed: null,
  });
  assert.deepEqual(semanticsAssessment({}), { state: "missing", archiveInferred: false, confirmed: null });
  assert.deepEqual(semanticsAssessment(null), { state: "missing", archiveInferred: false, confirmed: null });
  assert.deepEqual(semanticsAssessment({ unit_status: "NEW_UNRECOGNISED_STATE" }), {
    state: "unknown", archiveInferred: false, confirmed: false,
  });
  // Explicit negatives dominate a contradictory positive flag or CONFIRMED sibling.
  assert.equal(semanticsAssessment({
    hainan_semantics_confirmed: true, unit_status: "INFERRED",
  }).state, "inferred");
  assert.equal(semanticsAssessment({
    hainan_semantics_confirmed: true, interval_status: "NOT_CONFIRMED",
  }).state, "unconfirmed");
  assert.equal(semanticsAssessment({
    forecast_input: { unit_status: "INFERRED", availability_status: "INFERRED_FROM_ARCHIVE" }, unit_status: "CONFIRMED",
  }).state, "inferred");
});

test("fact-first notices: mapping matrix, no false confirmation, missing/unknown stay generic", () => {
  const confirmed = businessNotices({
    semantics: { hainan_semantics_confirmed: true }, mode: "official", defaultNoticeKind: "provisional",
  });
  assert.deepEqual(confirmed, [], "explicit facts override a configured provisional default");
  assert.deepEqual(reasons(businessNotices({ semantics: { unit_status: "INFERRED" }, defaultNoticeKind: "none" })),
    ["unconfirmed"]);
  assert.deepEqual(reasons(businessNotices({ semantics: { hainan_semantics_confirmed: false } })),
    ["unconfirmed"]);
  const inferred = businessNotices({
    semantics: { unit_status: "INFERRED", interval_status: "INFERRED", availability_status: "INFERRED_FROM_ARCHIVE" },
  });
  assert.deepEqual(reasons(inferred), ["archive-inferred", "unconfirmed"],
    "multiple inferred fields still produce one reason each");
  assert.deepEqual(reasons(businessNotices({ semantics: { availability_status: "INFERRED_FROM_ARCHIVE" } })),
    ["archive-inferred"], "archive inference alone is not repeated as a second unconfirmed reason");
  assert.deepEqual(reasons(businessNotices({ semantics: null, defaultNoticeKind: "provisional" })),
    ["status-missing"]);
  assert.deepEqual(businessNotices({ semantics: null, defaultNoticeKind: "none" }), [],
    "an unknown market with no facts gets no long-lived province warning");
  assert.deepEqual(reasons(businessNotices({ semantics: {}, defaultNoticeKind: "provisional" })),
    ["status-missing"], "partial missing fields never prove confirmation");
  assert.deepEqual(reasons(businessNotices({ semantics: { unit_status: "CONFIRMED" }, defaultNoticeKind: "provisional" })),
    ["status-missing"], "one confirmed field cannot silently confirm missing sibling fields");
  assert.deepEqual(reasons(businessNotices({
    semantics: { unit_status: "FUTURE_STATE" }, defaultNoticeKind: "none",
  })), ["status-unknown"]);
  assert.deepEqual(reasons(businessNotices({
    semantics: { unit_status: "NOT_CONFIRMED", availability_status: "INFERRED_FROM_ARCHIVE" }, defaultNoticeKind: "none",
  })), ["archive-inferred", "unconfirmed"], "an independent unconfirmed unit stays distinct from archive inference");
  assert.deepEqual(reasons(businessNotices({
    semantics: { hainan_semantics_confirmed: true, unit_status: "INFERRED" }, defaultNoticeKind: "none",
  })), ["unconfirmed"]);
  // Mode and report-stage categories remain distinct.
  const trial = businessNotices({ mode: "trial", semantics: { unit_status: "INFERRED" }, defaultNoticeKind: "none" });
  assert.deepEqual(reasons(trial), ["trial", "unconfirmed"]);
  assert.deepEqual(reasons(businessNotices({
    mode: "official", semantics: { hainan_semantics_confirmed: false }, defaultNoticeKind: "none",
  })), ["formal-prerequisite"]);
  assert.deepEqual(reasons(businessNotices({ mode: "official", semantics: { unit_status: "INFERRED" } })),
    ["archive-inferred", "formal-prerequisite"].filter(reason => reason !== "archive-inferred"));
  assert.deepEqual(reasons(businessNotices({ reportStatus: "candidate_preview" })), ["preview"]);
  assert.deepEqual(reasons(businessNotices({ batchKind: "preview" })), ["preview"]);
  assert.deepEqual(reasons(businessNotices({ batchKind: "daily" })), []);
  assert.deepEqual(reasons(businessNotices({ historical: true })), ["historical-revision"]);
  const allTones = [...confirmed, ...inferred, ...trial,
    ...businessNotices({ reportStatus: "candidate_preview", historical: true })];
  assert.ok(allTones.every(item => item.tone === "info" || item.tone === "caution"));
  // No generated text claims confirmation; “未确认” is allowed only as a negative.
  for (const item of allTones) assert.doesNotMatch(item.text, /已确认|已核定/);
  assert.doesNotMatch(texts(inferred), /海南|广东/);
});

test("recorded draft reasons win as facts, are deduplicated, and structured fallback works without them", () => {
  const draft = draftNotices({
    mode: "trial",
    semantics: { unit_status: "INFERRED" },
    trialReasons: ["相似日分时加权当前仅用于试算", "结算单位尚未核定", "结算单位尚未核定"],
    confirmationIssues: ["仍有 3 个未解释户段，请先补齐依据", "仍有 3 个未解释户段，请先补齐依据"],
    defaultNoticeKind: "provisional",
  });
  assert.deepEqual(draft.map(item => item.text), [
    "仍有 3 个未解释户段，请先补齐依据", "相似日分时加权当前仅用于试算", "结算单位尚未核定",
  ]);
  assert.deepEqual(draft.map(item => item.reason), ["formal-prerequisite", "trial", "trial"]);
  assert.equal(new Set(draft.map(item => item.key)).size, 3);
  // Even when raw reasons exist, the result is never promoted to confirmed or adopted.
  assert.ok(draft.every(item => item.tone === "caution"));
  const fallback = draftNotices({ mode: "trial", semantics: { unit_status: "INFERRED" }, defaultNoticeKind: "none" });
  assert.deepEqual(reasons(fallback), ["trial", "unconfirmed"]);
  const missing = draftNotices({ mode: "trial", defaultNoticeKind: "provisional" });
  assert.deepEqual(reasons(missing), ["trial", "status-missing"]);
  const confirmed = draftNotices({ mode: "official", semantics: {
    unit_status: "CONFIRMED", interval_status: "CONFIRMED", availability_status: "CONFIRMED",
  }, defaultNoticeKind: "provisional" });
  assert.deepEqual(confirmed, []);
});

test("dedupe removes repeated reasons but keeps distinct reason categories", () => {
  const items = [
    { key: "semantics:unconfirmed", reason: "unconfirmed", text: "结算口径未核定。", tone: "caution" },
    { key: "semantics:unconfirmed", reason: "unconfirmed", text: "另一条重复原因", tone: "caution" },
    { key: "other:unconfirmed", reason: "unconfirmed", text: "结算口径未核定。", tone: "caution" },
    { key: "trial", reason: "trial", text: "当前版本为试算版。", tone: "caution" },
    { key: "blank", reason: "trial", text: "   ", tone: "caution" },
  ];
  assert.deepEqual(dedupeNotices(items).map(item => item.reason), ["unconfirmed", "trial"]);
  assert.equal(dedupeNotices(items)[0].text, "结算口径未核定。");
});

test("review state labels keep pending, provisional and scored states distinct", () => {
  assert.equal(algorithmReportStateLabel({ review: false, main: true, hasSettled: false }), "主方案");
  assert.equal(algorithmReportStateLabel({ review: false, main: false, hasSettled: true }), "未采用");
  assert.equal(algorithmReportStateLabel({ review: true, main: true, status: "pending", hasSettled: false }), "待实绩");
  assert.equal(algorithmReportStateLabel({ review: true, main: true, status: "pending", hasSettled: true }), "已评分",
    "settled facts retain the original priority over pending status wording");
  assert.equal(algorithmReportStateLabel({ review: true, main: true, status: "incomplete", hasSettled: true }), "实绩不全 · 暂评");
  assert.equal(algorithmReportStateLabel({ review: true, main: true, status: null, hasSettled: false }), "待实绩");
  assert.equal(algorithmReportStateLabel({ review: true, main: true, status: "scored", hasSettled: false }), "待实绩",
    "a scored label without settled data does not invent a score");
  assert.equal(algorithmReportStateLabel({ review: true, main: true, status: "scored", hasSettled: true }), "已评分");
  assert.equal(algorithmReportStateLabel({ review: true, main: true, status: null, hasSettled: true }), "已评分");
});

test("forecast weight and draft labels come from actual method/weight fields, not the market name", () => {
  const expected = {
    roster_city_actuals: "名单城市实绩试算",
    equal_city_average: "地市等权试算",
    portfolio_actuals: "组合实绩权重",
    published_city_consumption: "公开权重试算",
  };
  for (const [weight_basis, label] of Object.entries(expected)) {
    for (const market of ["hainan", "guangdong", "test_market"]) {
      assert.equal(forecastWeightName({ market, weight_basis }), label);
    }
  }
  assert.equal(forecastWeightName({ market: "hainan", weight_basis: null }), "");
  assert.equal(forecastWeightName({ market: "hainan", weight_basis: "future_basis" }), "future_basis",
    "an unrecognised non-empty basis is kept as a raw fact, not mislabeled or dropped");
  // Actual metadata wins when present (Hainan's portfolio_actuals key resolves
  // to the backend's equal_city_average profile).
  assert.equal(forecastWeightName({
    market: "hainan", weight_basis: "portfolio_actuals",
    weather_selection: { weights: { basis: "equal_city_average" } },
  }), "地市等权试算");
  assert.equal(forecastWeightName({ market: "hainan", weight_basis: "portfolio_actuals" }), "组合实绩权重");
  const draft = (extra = {}) => ({
    market: "test_market", mode: "trial", params: {}, ...extra,
  });
  assert.equal(forecastDraftModeLabel(draft({ mode: "official" })), "正式代理组");
  assert.equal(forecastDraftModeLabel(draft({ similar_days: { load_through: "2026-12-20" } })), "相似日试算");
  assert.equal(forecastDraftModeLabel(draft({ params: { weight_basis: "published_city_consumption" } })), "公开权重试算");
  assert.equal(forecastDraftModeLabel(draft({ params: { weight_basis: "roster_city_actuals" } })), "名单城市权重试算");
  assert.equal(forecastDraftModeLabel(draft({ params: { weight_basis: "equal_city_average" } })), "地市等权试算");
  assert.equal(forecastDraftModeLabel(draft({
    weather_selection: { weights: { basis: "published_city_consumption" } },
  })), "公开权重试算", "public weather selection remains explicit for a trial draft");
  assert.equal(forecastDraftModeLabel(draft()), "试算稿");
});

test("business callers have no hard-coded market branches for weather or notices", () => {
  const files = [
    "forecast/forecast-api.ts", "forecast/forecast-edit.tsx", "forecast/workspace.tsx",
    "forecast/samples.tsx", "forecast/periods.tsx", "modeling/model-datasets.tsx",
    "settlements/source-samples.tsx", "operations/index.tsx", "app/navigation.ts",
    "reports/forecast-review.tsx", "reports/report-weather.tsx", "reports/report-sheet.tsx",
    "reports/review-sheet.tsx", "reports/algorithm-sheet.tsx", "reports/page.tsx",
  ];
  const comparisons = /\bmarket\b\s*[!=]==?\s*["'](?:hainan|guangdong)["']|["'](?:hainan|guangdong)["']\s*[!=]==?\s*(?:[A-Za-z_$][\w$]*\.)?market\b/i;
  for (const file of files) {
    const source = readFileSync(new URL("../src/" + file, import.meta.url), "utf8");
    assert.doesNotMatch(source, comparisons, `${file} still branches on a market name`);
    if (file !== "forecast/forecast-api.ts") {
      for (const [index, line] of source.split("\n").entries()) {
        assert.doesNotMatch(line, /海南|广东/, `${file}:${index + 1} hard-codes a province label: ${line.trim()}`);
      }
    } else {
      for (const [index, line] of source.split("\n").entries()) {
        if (/海南|广东/.test(line)) {
          assert.match(line, /provinceWeatherMethod/, `${file}:${index + 1} hard-codes a province outside the method name`);
        }
      }
    }
  }
});
