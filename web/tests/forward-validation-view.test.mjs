import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";
import { test } from "node:test";
import { mergeValidation } from "../src/forward/catalog.ts";
import {
  filterValidationBatches,
  formatMwh,
  formatWape,
  methodRoleLabel,
  metricStatusLabel,
  rawStatusLabel,
  resolveValidationFilter,
  validationComparison,
  validationFilterOptions,
  validationReportHref,
  validationSourceLabel,
  validationSummaryStatus,
} from "../src/forward/validation-view.ts";

const hainanScope = { market: "hainan", portfolio: "海南零售" };
const guangdongScope = { market: "guangdong", portfolio: "广东零售" };

const ordinaryNames = {
  similar: "全天相似日等权",
  pool: "分时多日加权（研究）",
  workbench: "分时多日加权",
  ml: "机器学习组合",
  manual: "人工原选",
};
const v4Names = {
  "v4.workbench": "V1 工作台",
  "v4.priority": "V2 重点户",
  "v4.priority_site_g": "V3 重点户＋样本户G",
  "v4.layered": "V4 综合分层",
  "v4.layered_no_state": "V4 简化版",
  "v4.weekend_state": "海南分层选日",
};
const catalogNames = { ...ordinaryNames, ...v4Names };

const ok = (response) => ({ status: "ok", response });
const failed = (error = "读取失败") => ({ status: "error", error });
const loading = () => ({ status: "loading" });
const skipped = () => ({ status: "skipped" });

const scoredRow = (overrides = {}) => ({
  day: "2026-12-18",
  kind: "daily",
  primary: true,
  lead: 1,
  gap: 7,
  cutoff: "2026-12-17T18:09:03.000637+08:00",
  frozen_at: "2026-12-17T18:51:12.000080+08:00",
  input_revision: 23,
  through: "2026-12-13",
  common: 520,
  roster: 520,
  covered: 500,
  status: "incomplete",
  branch: "回退",
  period: "其他",
  excluded: { scope: 20 },
  fallbacks: { 连续三日实绩不全: 496 },
  zeroed: 0,
  month_absent: 0,
  ml_zero: { applied: 0, fallback: null },
  coverage: { similar: 520, pool: 520, workbench: 520, ml: 520 },
  totals: {
    similar: "6701.837100",
    pool: "6716.686000",
    workbench: "6716.606000",
    ml: "6574.871400",
  },
  scores: {
    similar: { wape: "3.712400", gross: "102.9", saved: "0.000000", over: [], added: [], resolved: [], worst: null, worst_hour: null },
    pool: { wape: "3.178400", gross: "87.992500", saved: "14.783900", over: [], added: [], resolved: [], worst: null, worst_hour: null },
    workbench: {
      wape: "3.181300", gross: "88.072500", saved: "14.703900",
      over: [4], added: [7], resolved: [], worst: { start: 4, wape: "5.1" }, worst_hour: { hour: 4, error_mwh: "8.123" },
    },
    ml: {
      wape: "8.215500", gross: "227.5", saved: "-124.662900",
      over: [1, 2], added: [1], resolved: [2], worst: { start: 1, wape: "12.5" }, worst_hour: { hour: 1, error_mwh: "12.345" },
    },
  },
  report_methods: ["similar", "workbench", "ml"],
  methods: { similar: "portfolio_similar_days_v3", pool: "pool", workbench: "reference_pool_v1", ml: "gd_16_27_22_regional_v2" },
  algorithm_ids: {
    similar: "AF_gd_similar_1218",
    pool: "AF_gd_pool_1218",
    workbench: "AF_gd_workbench_1218",
    ml: "AF_gd_ml_1218",
  },
  research_id: "AF_gd_pool_1218",
  ...overrides,
});

const pendingRow = (overrides = {}) => ({
  day: "2026-12-25",
  kind: "daily",
  primary: true,
  lead: 1,
  gap: 7,
  cutoff: "2026-12-24T01:12:07.000094+08:00",
  frozen_at: "2026-12-24T02:03:37.000147+08:00",
  input_revision: 27,
  through: "2026-12-18",
  common: 520,
  roster: 520,
  covered: null,
  status: "pending",
  branch: "回退",
  period: "其他",
  excluded: {},
  fallbacks: { 连续三日实绩不全: 496 },
  zeroed: 0,
  month_absent: 0,
  ml_zero: null,
  coverage: { similar: 520, pool: 520, workbench: 520, ml: 520 },
  totals: {
    similar: "6655.283385",
    pool: "6655.283385",
    workbench: "6655.283385",
    ml: "6656.178700",
  },
  scores: {},
  report_methods: ["similar", "workbench", "ml"],
  methods: { similar: "portfolio_similar_days_v3", pool: "pool", workbench: "reference_pool_v1", ml: "gd_16_27_22_regional_v2" },
  algorithm_ids: {
    similar: "AF_gd_similar_1225",
    pool: "AF_gd_pool_1225",
    workbench: "AF_gd_workbench_1225",
    ml: "AF_gd_ml_1225",
  },
  research_id: "AF_gd_pool_1225",
  ...overrides,
});

/** A general row with no machine-learning method, used for manual/prior/advance batches. */
const noMlRow = (overrides = {}) => pendingRow({
  coverage: { similar: 520, workbench: 520 },
  totals: { similar: "5200.000000", workbench: "5201.000000" },
  report_methods: ["similar", "workbench"],
  algorithm_ids: { similar: "AF_plain_similar", workbench: "AF_plain_workbench" },
  research_id: null,
  ...overrides,
});

const researchPreviewRow = (overrides = {}) => ({
  day: "2026-12-25",
  kind: "preview",
  primary: true,
  lead: 1,
  cutoff: "2026-12-24T09:57:36.000053+08:00",
  frozen_at: "2026-12-24T09:57:50.000727+08:00",
  source: "v4",
  algorithm_ids: {
    "v4.weekend_state": "AF_v4_ws_1225",
    "v4.layered": "AF_v4_layered_1225",
    "v4.priority": "AF_v4_priority_1225",
  },
  validation: {
    through: "2026-12-20",
    total: "5265.745200",
    common: 395,
    covered: 390,
    roster: 395,
    status: "scored",
    wape: "4.5",
    user_wape: "5.25",
  },
  ...overrides,
});

/** The real catalog's old research day_ahead row: five methods and no validation block. */
const researchDayAheadRow = (overrides = {}) => ({
  day: "2026-12-24",
  kind: "day_ahead",
  primary: true,
  lead: 1,
  cutoff: "2026-12-23T12:00:00+08:00",
  frozen_at: "2026-12-23T12:07:37.000947+08:00",
  source: "v4",
  algorithm_ids: {
    "v4.workbench": "AF_v4_wb_1224",
    "v4.priority": "AF_v4_priority_1224",
    "v4.priority_site_g": "AF_v4_site_g_1224",
    "v4.layered": "AF_v4_layered_1224",
    "v4.layered_no_state": "AF_v4_layered_no_state_1224",
  },
  ...overrides,
});

const summaryRow = (overrides = {}) => ({
  lead: 1,
  gap: "≤7天",
  period: "其他",
  branch: "回退",
  method: "similar",
  days: 3,
  status: "incomplete",
  methods: ["ml", "pool", "similar", "workbench"],
  roster_rule: "delivery_month_absence_v1",
  ml_version: "gd_16_27_22_regional_v2",
  wape: "4.885100",
  gross: "869.54739",
  saved: "0.00000",
  over: 1,
  added: 0,
  resolved: 0,
  ...overrides,
});

const ordinaryResponse = (rows, overrides = {}) => ({
  checked_at: "2026-12-24T12:07:07.000941+08:00",
  through: "2026-12-20",
  first_day: "2026-12-17",
  market: "guangdong",
  portfolio: "广东零售",
  names: { ...ordinaryNames },
  rows,
  summary: [summaryRow()],
  notes: [],
  missing: [],
  days: 9,
  scored: 1,
  partial: 2,
  ...overrides,
});

const catalogResponse = (rows, overrides = {}) => ({
  names: { ...catalogNames },
  rows,
  ...overrides,
});

const compactFrom = (row) => ({
  day: row.day,
  kind: row.kind,
  primary: row.primary,
  lead: null,
  cutoff: row.cutoff,
  frozen_at: row.frozen_at,
  algorithm_ids: {
    similar: row.algorithm_ids?.similar,
    workbench: row.algorithm_ids?.workbench,
  },
  research_id: row.research_id ?? null,
});

const merged = (ordinary, catalog, scope = hainanScope) => mergeValidation({ scope, ordinary, catalog });

const optionIds = (model) => validationFilterOptions(model).map((option) => option.id);

test("unified ledger: two ordinary batches plus one research batch with three methods are exactly three rows", () => {
  const scored = scoredRow();
  const pending = pendingRow();
  const research = researchPreviewRow();
  const ordinary = ordinaryResponse([scored, pending]);
  const model = merged(
    ok(ordinary),
    ok(catalogResponse([compactFrom(scored), compactFrom(pending), research])),
  );

  assert.equal(model.batches.length, 3);
  assert.equal(model.ordinaryBatches.length, 2);
  assert.equal(model.researchBatches.length, 1);
  assert.deepEqual(validationFilterOptions(model), [
    { id: "all", label: "全部", count: 3 },
    { id: "daily", label: "当日主批", count: 2 },
    { id: "ml", label: "机器学习组合", count: 2 },
    { id: "preview", label: "即时试算", count: 1 },
  ]);
  assert.equal(filterValidationBatches(model, "all").length, 3);
  // A research preview may be primary in its own source, but never becomes a general daily main batch.
  assert.deepEqual(filterValidationBatches(model, "daily").map((entry) => [entry.origin, entry.batch.day]), [
    ["ordinary", "2026-12-18"],
    ["ordinary", "2026-12-25"],
  ]);
  const preview = filterValidationBatches(model, "preview");
  assert.equal(preview.length, 1);
  assert.equal(preview[0].origin, "catalog");
  assert.equal(preview[0].batch.label, "即时试算");
  assert.equal(validationSourceLabel(preview[0]), "研究目录");
  assert.equal(validationSourceLabel(model.ordinaryBatches[0]), "通用");

  // Every research method is present, with its own exact report target.
  const entry = model.researchBatches[0];
  assert.deepEqual(entry.methods.map((item) => item.method.key), [
    "v4.weekend_state", "v4.layered", "v4.priority",
  ]);
  const expectedIds = {
    "v4.weekend_state": "AF_v4_ws_1225",
    "v4.layered": "AF_v4_layered_1225",
    "v4.priority": "AF_v4_priority_1225",
  };
  for (const item of entry.methods) {
    assert.equal(item.method.algorithmId, expectedIds[item.method.key]);
    for (const report of ["forecast", "review"]) {
      const url = new URL(validationReportHref(hainanScope, report, item.method.algorithmId), "http://localhost");
      assert.equal(url.pathname, "/");
      assert.equal(url.searchParams.get("view"), "reports");
      assert.equal(url.searchParams.get("report"), report);
      assert.equal(url.searchParams.get("market"), "hainan");
      assert.equal(url.searchParams.get("portfolio"), "海南零售");
      assert.equal(url.searchParams.get("algorithm"), expectedIds[item.method.key]);
    }
  }
  assert.equal(new Set(entry.methods.map((item) => item.method.algorithmId)).size, 3);

  // The validation block belongs to v4.weekend_state only; siblings show no metrics.
  const main = entry.methods.find((item) => item.method.key === "v4.weekend_state");
  assert.equal(main.metrics.status, "scored");
  assert.equal(main.metrics.predictedMwh, "5265.745200");
  assert.equal(main.metrics.comparableUsers, 395);
  assert.equal(main.metrics.scoredUsers, 390);
  assert.equal(main.metrics.rosterUsers, 395);
  assert.equal(formatWape(main.metrics.portfolioWape), "4.50%");
  assert.equal(formatWape(main.metrics.userWape), "5.25%");
  assert.equal(main.through, "2026-12-20");
  assert.equal(methodRoleLabel(main.method), "主方案");
  for (const key of ["v4.layered", "v4.priority"]) {
    const sibling = entry.methods.find((item) => item.method.key === key);
    assert.equal(sibling.metrics.status, "none");
    assert.equal(sibling.metrics.predictedMwh, null);
    assert.equal(sibling.metrics.comparableUsers, null);
    assert.equal(sibling.metrics.scoredUsers, null);
    assert.equal(sibling.metrics.portfolioWape, null);
    assert.equal(sibling.metrics.userWape, null);
    assert.equal(sibling.through, null);
    assert.equal(methodRoleLabel(sibling.method), null);
    assert.equal(metricStatusLabel(sibling.metrics.status), "无指标");
    assert.equal(formatWape(sibling.metrics.portfolioWape), "—");
    assert.equal(formatWape(sibling.metrics.userWape), "—");
  }

  // The ordinary rows keep their own full-payload metrics and report IDs.
  const general = model.ordinaryBatches[0];
  assert.equal(general.raw, scored);
  const wb = general.methods.find((item) => item.method.key === "workbench");
  assert.equal(wb.method.algorithmId, "AF_gd_workbench_1218");
  assert.equal(formatMwh(wb.metrics.predictedMwh), "6,716.606");
  assert.equal(formatWape(wb.metrics.portfolioWape), "3.18%");
  assert.equal(wb.metrics.userWape, null, "general gross MWh is never presented as per-user WAPE");
  assert.equal(wb.through, "2026-12-13");
  assert.equal(general.raw.excluded.scope, 20);
  assert.equal(general.raw.fallbacks["连续三日实绩不全"], 496);
  assert.equal(validationSummaryStatus(model), "available");
});

test("adding a research preview makes four rows without changing the ordinary summary", () => {
  const scored = scoredRow();
  const pending = pendingRow();
  const ordinary = ordinaryResponse([scored, pending]);
  const firstPreview = researchPreviewRow();
  const before = merged(ok(ordinary), ok(catalogResponse([compactFrom(scored), compactFrom(pending), firstPreview])));

  const addedPreview = researchPreviewRow({
    day: "2026-12-24",
    cutoff: "2026-12-23T09:57:36.000053+08:00",
    frozen_at: "2026-12-23T09:57:50.000727+08:00",
    algorithm_ids: { "v4.weekend_state": "AF_v4_ws_1224", "v4.layered": "AF_v4_layered_1224" },
    validation: {
      through: "2026-12-20", total: "1310.5", common: 395, covered: null, status: "pending",
      wape: null, user_wape: null,
    },
  });
  const after = merged(ok(ordinary), ok(catalogResponse([compactFrom(scored), compactFrom(pending), firstPreview, addedPreview])));

  assert.equal(before.batches.length, 3);
  assert.equal(after.batches.length, 4);
  assert.equal(after.ordinaryBatches.length, 2);
  assert.equal(after.researchBatches.length, 2);
  assert.deepEqual(after.summary, before.summary);
  assert.deepEqual(after.ordinaryBatches, before.ordinaryBatches);
  assert.equal(after.summary.days, 9);
  assert.equal(after.summary.scored, 1);
  assert.equal(after.summary.partial, 2);
  assert.equal(after.summary.rows.length, 1);
  assert.equal(after.summary.rows[0].wape, summaryRow().wape);
  assert.equal(after.summary.rows[0].days, 3);
  assert.equal(validationSummaryStatus(after), "available");

  assert.equal(filterValidationBatches(after, "all").length, 4);
  assert.equal(validationFilterOptions(after).find((option) => option.id === "preview").count, 2);
  assert.deepEqual(filterValidationBatches(after, "preview").map((entry) => entry.batch.day), [
    "2026-12-25", "2026-12-24",
  ]);
  // Adding a preview does not change the general daily-main filter.
  assert.deepEqual(filterValidationBatches(after, "daily").map((entry) => entry.key), before.ordinaryBatches.map((entry) => entry.key));
});

test("legacy research rows without validation stay discoverable with all their report links", () => {
  const ordinary = ordinaryResponse([pendingRow()]);
  const dayAhead = researchDayAheadRow();
  const model = merged(ok(ordinary), ok(catalogResponse([dayAhead])));

  assert.deepEqual(optionIds(model), ["all", "daily", "ml", "day_ahead"]);
  assert.equal(validationFilterOptions(model).find((option) => option.id === "day_ahead").label, "日前留样");
  const found = filterValidationBatches(model, "day_ahead");
  assert.equal(found.length, 1);
  assert.equal(found[0].batch.label, "日前留样");
  assert.equal(found[0].batch.source, "research");
  assert.equal(found[0].origin, "catalog");
  // Even though the source marks this row primary, it is not a general daily main batch.
  assert.equal(filterValidationBatches(model, "daily").some((entry) => entry.origin === "catalog"), false);
  assert.equal(found[0].batch.validationPrimary, false);

  const ids = Object.values(dayAhead.algorithm_ids);
  assert.deepEqual(found[0].methods.map((item) => item.method.key), [
    "v4.layered", "v4.workbench", "v4.priority", "v4.priority_site_g", "v4.layered_no_state",
  ]);
  assert.deepEqual(found[0].methods.map((item) => item.method.algorithmId).sort(), [...ids].sort());
  for (const item of found[0].methods) {
    assert.equal(item.metrics.status, "none");
    assert.equal(item.through, null);
    assert.equal(metricStatusLabel(item.metrics.status), "无指标");
    for (const report of ["forecast", "review"]) {
      const url = new URL(validationReportHref(hainanScope, report, item.method.algorithmId), "http://localhost");
      assert.equal(url.searchParams.get("algorithm"), item.method.algorithmId);
      assert.equal(url.searchParams.get("report"), report);
    }
  }
  assert.equal(found[0].methods.some((item) => item.method.mainScheme), false);
});

test("a research row carrying all six methods keeps every method reachable and scores only the main scheme", () => {
  const sixMethod = researchPreviewRow({
    day: "2026-12-30",
    cutoff: "2026-12-29T09:57:36.000053+08:00",
    frozen_at: "2026-12-29T09:57:50.000727+08:00",
    algorithm_ids: {
      "v4.weekend_state": "AF_v4_ws_allsix",
      "v4.layered": "AF_v4_layered_allsix",
      "v4.workbench": "AF_v4_wb_allsix",
      "v4.priority": "AF_v4_priority_allsix",
      "v4.priority_site_g": "AF_v4_site_g_allsix",
      "v4.layered_no_state": "AF_v4_layered_no_state_allsix",
    },
    validation: {
      through: "2026-12-20", total: "1300", common: 395, covered: 390, roster: 395,
      status: "scored", wape: "1.5", user_wape: "2.5",
    },
  });
  const model = merged(ok(ordinaryResponse([pendingRow()])), ok(catalogResponse([sixMethod])));
  assert.deepEqual(optionIds(model), ["all", "daily", "ml", "preview"]);
  const entry = filterValidationBatches(model, "preview")[0];
  assert.equal(entry.methods.length, 6);
  assert.deepEqual(entry.methods.map((item) => item.method.key), [
    "v4.weekend_state", "v4.layered", "v4.workbench", "v4.priority", "v4.priority_site_g", "v4.layered_no_state",
  ]);
  assert.equal(new Set(entry.methods.map((item) => item.method.algorithmId)).size, 6);
  for (const item of entry.methods) {
    assert.equal(item.method.algorithmId, sixMethod.algorithm_ids[item.method.key]);
    assert.equal(item.method.name, v4Names[item.method.key]);
    for (const report of ["forecast", "review"]) {
      const url = new URL(validationReportHref(hainanScope, report, item.method.algorithmId), "http://localhost");
      assert.equal(url.searchParams.get("algorithm"), sixMethod.algorithm_ids[item.method.key], item.method.key + " " + report);
      assert.equal(url.searchParams.get("report"), report);
      assert.equal(url.searchParams.get("market"), "hainan");
      assert.equal(url.searchParams.get("portfolio"), "海南零售");
    }
    if (item.method.key === "v4.weekend_state") {
      assert.equal(item.metrics.status, "scored");
      assert.equal(item.metrics.predictedMwh, "1300");
      assert.equal(formatWape(item.metrics.portfolioWape), "1.50%");
      assert.equal(formatWape(item.metrics.userWape), "2.50%");
      assert.equal(item.through, "2026-12-20");
      assert.equal(methodRoleLabel(item.method), "主方案");
    } else {
      assert.equal(item.metrics.status, "none");
      assert.equal(item.metrics.predictedMwh, null);
      assert.equal(item.metrics.portfolioWape, null);
      assert.equal(item.metrics.userWape, null);
      assert.equal(item.through, null);
      assert.equal(methodRoleLabel(item.method), null);
    }
  }
});

test("Guangdong ordinary-only data keeps every displayed field and the summary unchanged", () => {
  const scored = scoredRow();
  const pending = pendingRow();
  const ordinary = ordinaryResponse([scored, pending]);
  const before = merged(ok(ordinary), skipped(), guangdongScope);
  // Merging the compact catalog copies of the same ordinary rows must not move or reshape them.
  const withCompactCopies = merged(
    ok(ordinary),
    ok(catalogResponse([compactFrom(scored), compactFrom(pending)])),
    guangdongScope,
  );
  assert.deepEqual(withCompactCopies.batches, before.batches);
  assert.deepEqual(withCompactCopies.summary, before.summary);
  assert.equal(withCompactCopies.complete, true);
  assert.equal(before.complete, true);
  assert.equal(before.sources.catalog.status, "skipped");
  assert.equal(before.batches.length, 2);
  assert.equal(before.researchBatches.length, 0);
  assert.deepEqual(optionIds(before), ["all", "daily", "ml"]);

  const entry = before.ordinaryBatches[0];
  assert.equal(entry.raw, scored);
  const workbench = entry.methods.find((item) => item.method.key === "workbench");
  assert.equal(workbench.method.name, "分时多日加权");
  assert.equal(workbench.metrics.status, "incomplete");
  assert.equal(formatMwh(workbench.metrics.predictedMwh), "6,716.606");
  assert.equal(formatWape(workbench.metrics.portfolioWape), "3.18%");
  assert.equal(workbench.metrics.userWape, null);
  assert.equal(workbench.through, "2026-12-13");
  assert.equal(workbench.metrics.scoredUsers, 500);
  assert.equal(workbench.metrics.comparableUsers, 520);
  assert.equal(workbench.metrics.rosterUsers, 520);
  for (const key of ["similar", "pool", "workbench", "ml"]) {
    const method = entry.methods.find((item) => item.method.key === key);
    assert.equal(method.metrics.predictedMwh, scored.totals[key], "raw total preserved for " + key);
    assert.equal(method.metrics.portfolioWape, scored.scores[key].wape, "raw WAPE preserved for " + key);
    assert.equal(method.through, scored.through, "own row through preserved for " + key);
  }
  const pendingEntry = before.ordinaryBatches[1];
  assert.equal(pendingEntry.raw, pending);
  const pendingMl = pendingEntry.methods.find((item) => item.method.key === "ml");
  assert.equal(pendingMl.metrics.status, "pending");
  assert.equal(pendingMl.metrics.predictedMwh, pending.totals.ml);
  assert.equal(pendingMl.metrics.portfolioWape, null);
  assert.equal(formatWape(pendingMl.metrics.portfolioWape), "—");

  assert.deepEqual(before.summary.rows, ordinary.summary);
  assert.equal(before.summary.days, 9);
  assert.equal(before.summary.scored, 1);
  assert.equal(before.summary.partial, 2);
  assert.equal(before.summary.checkedAt, ordinary.checked_at);
  const summary = before.summary.rows[0];
  assert.equal(formatWape(summary.wape), "4.89%");
  assert.equal(formatMwh(summary.gross), "869.547");
  assert.equal(formatMwh(summary.saved), "0.000");
  assert.equal(summary.days, 3);
  assert.equal(summary.over, 1);
  assert.equal(summary.added, 0);
  assert.equal(summary.resolved, 0);
  assert.deepEqual(summary.methods, ["ml", "pool", "similar", "workbench"]);
  assert.equal(validationSummaryStatus(before), "available");
});

test("an old ordinary batch with no algorithms or metrics remains listed and only shows existing fields", () => {
  const old = {
    day: "2026-12-16",
    kind: "prior",
    primary: false,
    cutoff: "2026-12-15T18:00:00+08:00",
    frozen_at: "2026-12-15T18:30:00+08:00",
    through: null,
    status: "pending",
  };
  const model = merged(ok(ordinaryResponse([old, pendingRow()])), ok(catalogResponse([])), guangdongScope);
  const entry = model.ordinaryBatches[0];
  assert.equal(entry.batch.day, "2026-12-16");
  assert.equal(entry.batch.label, "定版前");
  assert.deepEqual(entry.methods, []);
  assert.equal(entry.batch.primary, false);
  assert.equal(rawStatusLabel(entry.raw.status), "待实绩");
  assert.equal(rawStatusLabel(null), "—");
  assert.equal(validationSourceLabel(entry), "通用");
  assert.equal(filterValidationBatches(model, "all").includes(entry), true);
  assert.equal(filterValidationBatches(model, "prior").includes(entry), true);
  assert.equal(filterValidationBatches(model, "ml").includes(entry), false);
  // The untouched raw row still carries every existing detail for the Details panel.
  assert.equal(entry.raw.cutoff, old.cutoff);
  assert.equal(entry.raw.frozen_at, old.frozen_at);
  assert.equal(entry.raw.status, "pending");
});

test("one filter group classifies ordinary and research kinds without mixing them", () => {
  const scored = scoredRow();
  const pending = pendingRow();
  const dailyEarly = pendingRow({
    day: "2026-12-23", primary: false,
    cutoff: "2026-12-22T01:12:07+08:00", frozen_at: "2026-12-22T02:03:37+08:00",
  });
  const advance = noMlRow({
    day: "2026-12-26", kind: "advance", primary: false, lead: 2,
    cutoff: "2026-12-23T09:00:00+08:00", frozen_at: "2026-12-23T09:05:00+08:00",
    algorithm_ids: { similar: "AF_adv_similar", workbench: "AF_adv_workbench" },
  });
  const manual = noMlRow({
    day: "2026-12-22", kind: "manual", primary: false, lead: null,
    cutoff: "2026-12-21T09:00:00+08:00", frozen_at: "2026-12-21T09:05:00+08:00",
    algorithm_ids: { similar: "AF_manual_similar", workbench: "AF_manual_workbench" },
  });
  const prior = noMlRow({
    day: "2026-12-20", kind: "prior", primary: false, lead: null,
    cutoff: "2026-12-19T09:00:00+08:00", frozen_at: "2026-12-19T09:05:00+08:00",
    algorithm_ids: { similar: "AF_prior_similar", workbench: "AF_prior_workbench" },
  });
  const preview = researchPreviewRow();
  const dayAhead = researchDayAheadRow();
  const ordinaryRows = [scored, pending, dailyEarly, advance, manual, prior];
  const model = merged(
    ok(ordinaryResponse(ordinaryRows)),
    ok(catalogResponse([...ordinaryRows.map(compactFrom), preview, dayAhead])),
  );

  assert.deepEqual(validationFilterOptions(model), [
    { id: "all", label: "全部", count: 8 },
    { id: "daily", label: "当日主批", count: 2 },
    { id: "advance", label: "提前批次", count: 1 },
    { id: "ml", label: "机器学习组合", count: 3 },
    { id: "manual", label: "人工配对", count: 1 },
    { id: "prior", label: "定版前", count: 1 },
    { id: "day_ahead", label: "日前留样", count: 1 },
    { id: "preview", label: "即时试算", count: 1 },
  ]);
  const days = (id) => filterValidationBatches(model, id).map((entry) => entry.batch.day);
  const origins = (id) => filterValidationBatches(model, id).map((entry) => entry.origin);
  assert.deepEqual(days("daily"), ["2026-12-18", "2026-12-25"]);
  assert.deepEqual(days("advance"), ["2026-12-26"]);
  assert.deepEqual(days("ml"), ["2026-12-18", "2026-12-25", "2026-12-23"]);
  assert.deepEqual(origins("ml"), ["ordinary", "ordinary", "ordinary"]);
  assert.deepEqual(days("manual"), ["2026-12-22"]);
  assert.deepEqual(days("prior"), ["2026-12-20"]);
  assert.deepEqual(days("day_ahead"), ["2026-12-24"]);
  assert.deepEqual(origins("day_ahead"), ["catalog"]);
  assert.deepEqual(days("preview"), ["2026-12-25"]);
  assert.deepEqual(origins("preview"), ["catalog"]);
  for (const option of validationFilterOptions(model)) {
    assert.equal(filterValidationBatches(model, option.id).length, option.count, option.id + " count");
  }
  // Every catalog compact copy of a general batch is ignored: only the two research rows are added.
  assert.equal(model.ordinaryBatches.length, 6);
  assert.equal(model.researchBatches.length, 2);

  assert.equal(resolveValidationFilter(validationFilterOptions(model), "preview"), "preview");
  assert.equal(resolveValidationFilter(validationFilterOptions(model), "does-not-exist"), "all");
  assert.deepEqual(filterValidationBatches(model, "does-not-exist"), []);
});

test("filters are data driven: a kind or method with no rows is omitted", () => {
  const model = merged(ok(ordinaryResponse([pendingRow()])), ok(catalogResponse([researchPreviewRow()])));
  assert.deepEqual(optionIds(model), ["all", "daily", "ml", "preview"]);
  assert.equal(optionIds(model).includes("advance"), false);
  assert.equal(optionIds(model).includes("manual"), false);
  assert.equal(optionIds(model).includes("prior"), false);
  assert.equal(optionIds(model).includes("day_ahead"), false);
  assert.equal(resolveValidationFilter(validationFilterOptions(model), "advance"), "all");
  assert.deepEqual(filterValidationBatches(model, "advance"), []);

  // A market without the extra catalog stays on the same logic with its ordinary kinds only.
  const guangdong = merged(ok(ordinaryResponse([pendingRow()])), skipped(), guangdongScope);
  assert.deepEqual(optionIds(guangdong), ["all", "daily", "ml"]);
  assert.equal(guangdong.sources.catalog.requested, false);
  assert.equal(validationSummaryStatus(guangdong), "available");
});

test("the independent summary is general-only and reports loading, stale and unavailable sources", () => {
  const ordinary = ordinaryResponse([pendingRow()]);
  const research = researchPreviewRow();

  const catalogOnly = merged(failed("通用读取失败"), ok(catalogResponse([research])));
  assert.equal(validationSummaryStatus(catalogOnly), "unavailable");
  assert.deepEqual(optionIds(catalogOnly), ["all", "preview"]);
  assert.deepEqual(catalogOnly.unreadable, ["ordinary"]);
  assert.equal(catalogOnly.summary.rows.length, 0);
  assert.equal(catalogOnly.summary.days, null);
  assert.equal(catalogOnly.summary.checkedAt, null);
  assert.equal(filterValidationBatches(catalogOnly, "all").length, 1);
  assert.equal(filterValidationBatches(catalogOnly, "all")[0].origin, "catalog");
  assert.equal(validationSourceLabel(filterValidationBatches(catalogOnly, "all")[0]), "研究目录");
  assert.equal(catalogOnly.complete, false);

  const ordinaryOnly = merged(ok(ordinary), failed("目录读取失败"));
  assert.equal(validationSummaryStatus(ordinaryOnly), "available");
  assert.equal(ordinaryOnly.summary.days, 9);
  assert.equal(ordinaryOnly.summary.rows.length, 1);
  assert.deepEqual(filterValidationBatches(ordinaryOnly, "all").map((entry) => entry.origin), ["ordinary"]);
  assert.equal(ordinaryOnly.complete, false);
  assert.deepEqual(ordinaryOnly.failed, ["catalog"]);

  const staleOrdinary = merged({ status: "stale", response: ordinary, error: "旧结果" }, failed("目录读取失败"));
  assert.equal(validationSummaryStatus(staleOrdinary), "stale");
  assert.equal(staleOrdinary.summary.days, 9);
  assert.equal(staleOrdinary.summary.rows.length, 1);
  assert.equal(staleOrdinary.complete, false);

  const whileOrdinaryLoads = merged(loading(), ok(catalogResponse([research])));
  assert.equal(validationSummaryStatus(whileOrdinaryLoads), "loading");
  assert.equal(filterValidationBatches(whileOrdinaryLoads, "all").length, 1);
  assert.equal(whileOrdinaryLoads.summary.days, null);

  const none = merged(failed(), failed());
  assert.equal(validationSummaryStatus(none), "unavailable");
  assert.deepEqual(validationFilterOptions(none), [{ id: "all", label: "全部", count: 0 }]);
  assert.equal(filterValidationBatches(none, "all").length, 0);
});

test("general comparison refuses a missing baseline, coverage, users or total instead of producing NaN", () => {
  const entryFor = (row) => merged(ok(ordinaryResponse([row])), skipped(), guangdongScope).ordinaryBatches[0];
  const full = entryFor(scoredRow());
  const comparison = validationComparison(full, catalogNames);
  assert.equal(comparison.comparable, true);
  assert.equal(comparison.common, 520);
  assert.equal(comparison.baselineName, "全天相似日等权");
  assert.deepEqual(comparison.methods.map((item) => item.key), ["similar", "workbench", "ml"]);
  assert.equal(comparison.methods[0].baseline, true);
  assert.equal(comparison.methods[0].delta, "基准");
  assert.equal(comparison.methods[1].total, "6,716.606");
  assert.match(comparison.methods[1].delta, /^\+14\.769$/);
  assert.equal(comparison.methods[1].algorithmId, "AF_gd_workbench_1218");
  assert.equal(comparison.methods[2].note, "区域回退");
  assert.match(comparison.footer, /条形表示预测量之差/);
  assert.equal(comparison.footer.startsWith("等待实绩"), false);
  assert.equal(JSON.stringify(comparison).includes("NaN"), false);
  assert.equal(comparison.methods.every((item) => !Number.isNaN(Number(item.width.replace("%", "")))), true);

  const pendingComparison = validationComparison(entryFor(pendingRow()), catalogNames);
  assert.equal(pendingComparison.comparable, true);
  assert.match(pendingComparison.footer, /^等待实绩 · /);
  assert.equal(pendingComparison.methods.every((item) => item.delta !== "基准" || item.baseline), true);

  const noSimilarTotal = scoredRow({ totals: { workbench: "6716.606000", ml: "6574.871400" } });
  const missingTotal = validationComparison(entryFor(noSimilarTotal), catalogNames);
  assert.equal(missingTotal.comparable, false);
  assert.match(missingTotal.message, /无法比较/);
  assert.equal(JSON.stringify(missingTotal).includes("NaN"), false);

  const noSimilarCoverage = scoredRow({ coverage: { pool: 520, workbench: 520, ml: 520 } });
  assert.equal(validationComparison(entryFor(noSimilarCoverage), catalogNames).comparable, false);

  const blankBaseline = scoredRow({ totals: { ...scoredRow().totals, similar: "" } });
  assert.equal(validationComparison(entryFor(blankBaseline), catalogNames).comparable, false);

  const missingMethodTotal = scoredRow({
    totals: { similar: "6701.837100", pool: "6716.686000", workbench: "6716.606000" },
  });
  const missingMethod = validationComparison(entryFor(missingMethodTotal), catalogNames);
  assert.equal(missingMethod.comparable, false);
  assert.match(missingMethod.message, /无法比较/);
  assert.match(missingMethod.message, /机器学习组合/);

  assert.equal(validationComparison(entryFor(scoredRow({ common: 0 })), catalogNames).comparable, false);
  assert.equal(validationComparison(entryFor(scoredRow({ common: null })), catalogNames).comparable, false);
  assert.equal(validationComparison(entryFor(scoredRow({ report_methods: null, coverage: {} })), catalogNames).comparable, false);
  const notANumber = scoredRow({ totals: { ...scoredRow().totals, workbench: "NaN" } });
  assert.equal(validationComparison(entryFor(notANumber), catalogNames).comparable, false);

  // A real zero baseline is not missing; it must not turn any displayed value into NaN.
  const zeroBaseline = scoredRow({ totals: { ...scoredRow().totals, similar: "0.000" } });
  const withZero = validationComparison(entryFor(zeroBaseline), catalogNames);
  assert.equal(withZero.comparable, true);
  assert.equal(withZero.methods[0].delta, "基准");
  assert.equal(withZero.methods.some((item) => item.delta.includes("NaN") || item.total.includes("NaN")), false);

  // Research rows never enter the general comparison, even with validation values.
  const researchModel = merged(ok(ordinaryResponse([])), ok(catalogResponse([researchPreviewRow()])));
  const researchComparison = validationComparison(researchModel.researchBatches[0], catalogNames);
  assert.equal(researchComparison.comparable, false);
  assert.match(researchComparison.message, /无法比较/);
});

test("missing metrics render as dashes while real zeros render as scored zero", () => {
  assert.equal(formatWape(0), "0.00%");
  assert.equal(formatWape("0"), "0.00%");
  assert.equal(formatWape("0.000000"), "0.00%");
  assert.equal(formatWape(null), "—");
  assert.equal(formatWape(undefined), "—");
  assert.equal(formatWape(""), "—");
  assert.equal(formatWape("NaN"), "—");
  assert.equal(formatWape("Infinity"), "—");
  assert.equal(formatMwh(0), "0.000");
  assert.equal(formatMwh("0"), "0.000");
  assert.equal(formatMwh(null), "—");
  assert.equal(formatMwh(""), "—");
  assert.equal(formatMwh("NaN"), "—");
  assert.equal(formatMwh("6716.606000"), "6,716.606");
  assert.equal(metricStatusLabel("none"), "无指标");
  assert.equal(metricStatusLabel("pending"), "待实绩");
  assert.equal(metricStatusLabel("incomplete"), "实绩不全 · 暂评");
  assert.equal(metricStatusLabel("scored"), "已评分");
  assert.equal(rawStatusLabel("pending"), "待实绩");
  assert.equal(rawStatusLabel("scored"), "已评分");

  const zeroGeneral = scoredRow({
    status: "scored",
    scores: { ...scoredRow().scores, workbench: { ...scoredRow().scores.workbench, wape: "0", gross: "0", saved: "0" } },
  });
  const generalModel = merged(ok(ordinaryResponse([zeroGeneral, pendingRow()])), skipped(), guangdongScope);
  const wb = generalModel.ordinaryBatches[0].methods.find((item) => item.method.key === "workbench");
  assert.equal(wb.metrics.status, "scored");
  assert.equal(formatWape(wb.metrics.portfolioWape), "0.00%");
  assert.equal(wb.metrics.userWape, null);
  const pendingWb = generalModel.ordinaryBatches[1].methods.find((item) => item.method.key === "workbench");
  assert.equal(pendingWb.metrics.status, "pending");
  assert.equal(metricStatusLabel(pendingWb.metrics.status), "待实绩");
  assert.equal(formatWape(pendingWb.metrics.portfolioWape), "—");
  assert.equal(formatMwh(pendingWb.metrics.predictedMwh), "6,655.283");

  const zeroResearch = researchPreviewRow({
    validation: {
      through: "2026-12-20", total: "0", common: 395, covered: 390, roster: 395,
      status: "scored", wape: "0", user_wape: "0",
    },
  });
  const researchModel = merged(ok(ordinaryResponse([pendingRow()])), ok(catalogResponse([zeroResearch])));
  const main = researchModel.researchBatches[0].methods.find((item) => item.method.key === "v4.weekend_state");
  const sibling = researchModel.researchBatches[0].methods.find((item) => item.method.key === "v4.layered");
  assert.equal(main.metrics.status, "scored");
  assert.equal(formatWape(main.metrics.portfolioWape), "0.00%");
  assert.equal(formatWape(main.metrics.userWape), "0.00%");
  assert.equal(formatMwh(main.metrics.predictedMwh), "0.000");
  assert.equal(sibling.metrics.status, "none");
  assert.equal(formatWape(sibling.metrics.userWape), "—");
});

test("report links keep exact algorithm IDs and the explicit portfolio", () => {
  const href = validationReportHref({ market: "hainan", portfolio: "海南零售" }, "review", "AF/weird id+?&=");
  const url = new URL(href, "http://localhost");
  assert.equal(url.pathname, "/");
  assert.equal(url.searchParams.get("view"), "reports");
  assert.equal(url.searchParams.get("report"), "review");
  assert.equal(url.searchParams.get("market"), "hainan");
  assert.equal(url.searchParams.get("portfolio"), "海南零售");
  assert.equal(url.searchParams.get("algorithm"), "AF/weird id+?&=");
  assert.equal(url.searchParams.has("delivery_date"), false);
  assert.equal(url.searchParams.has("revision"), false);
  assert.equal(url.searchParams.has("actual_scope"), false);
  assert.equal(url.searchParams.has("include_users"), false);

  const forecast = new URL(validationReportHref(guangdongScope, "forecast", "AF_gd_ml_1225"), "http://localhost");
  assert.equal(forecast.searchParams.get("report"), "forecast");
  assert.equal(forecast.searchParams.get("portfolio"), "广东零售");
  assert.equal(forecast.searchParams.get("algorithm"), "AF_gd_ml_1225");
  assert.notEqual(
    validationReportHref(hainanScope, "forecast", "AF_one"),
    validationReportHref(hainanScope, "forecast", "AF_two"),
  );
});

test("the forward-validation page is one merged view with one filter group and two separate ledgers", () => {
  const source = readFileSync(new URL("../src/forward/forward-validation.tsx", import.meta.url), "utf8")
    .replace(/\s+/g, " ");
  assert.match(source, /export function ForwardValidation\(/);
  assert.doesNotMatch(source, /HainanValidation|ComparisonArchive|mainValidationMethod|setArchive|历史对照/);
  assert.doesNotMatch(source, /scope\.market\s*===\s*"hainan"/);
  assert.doesNotMatch(source, /scope\.portfolio\s*===\s*"海南零售"/);
  assert.equal((source.match(/aria-label="筛选留样批次"/g) ?? []).length, 1);
  // Exactly two Ledgers: the unified batch ledger and the preserved general summary ledger.
  assert.equal((source.match(/<Ledger\b/g) ?? []).length, 2);
  assert.match(source, /headers=\{\["交付日", "提前量", "资料截止", "实绩截至", "覆盖（评分 \/ 可比 \/ 名单）", "预测量 MWh", "组合 WAPE", "逐户 WAPE", "状态", "方法 \/ 日报", "通用明细"\]\}/);
  assert.match(source, /headers=\{\["实绩", "提前量 \/ 实绩间隔", "日期 \/ 气象", "算法", "天数", "组合 WAPE", "组合绝差节省 MWh", "逐户绝差 MWh", "超线 \/ 新增 \/ 消除"\]\}/);
  assert.match(source, /仅覆盖通用主批 \/ 通用验证明细/);
  assert.match(source, /通用验证留样当前不可读，独立验证汇总不可用/);
  assert.match(source, /正在显示上次成功读取的通用验证留样/);
  assert.match(source, /来源未全部读取/);
  assert.match(source, /onClick=\{ordinary\.retry\}/);
  assert.match(source, /onClick=\{catalog\.retry\}/);
  assert.match(source, /aria-label="筛选留样批次"/);
  assert.doesNotMatch(source, /NaN/);
});

test("the evaluation forward branch uses the shared title and the removed route exports have no consumers", () => {
  const evaluation = readFileSync(new URL("../src/evaluation/evaluation.tsx", import.meta.url), "utf8")
    .replace(/\s+/g, " ");
  assert.match(evaluation, /forward \? "前瞻验证" :/);
  assert.doesNotMatch(evaluation, /日前及多日预测验证|日前预测验证/);
  assert.doesNotMatch(evaluation, /scope\.market === "hainan"/);
  assert.doesNotMatch(evaluation, /scope\.portfolio === "海南零售"/);

  const routes = readFileSync(new URL("../src/operations/routes.ts", import.meta.url), "utf8");
  assert.doesNotMatch(routes, /hainanPrimary|ForwardBatch|batchLabel|BatchLabelFacts/);
  assert.match(routes, /export type Scope/);
  assert.match(routes, /export type \{ Operation \}/);
  assert.match(routes, /export function endpoint/);

  const root = new URL("../src/", import.meta.url);
  const leftovers = [];
  for (const file of readdirSync(root, { recursive: true })) {
    if (!/\.tsx?$/.test(file)) continue;
    const text = readFileSync(new URL(file, root), "utf8");
    if (/hainanPrimary|ForwardBatch|HainanValidation|ComparisonArchive/.test(text)) leftovers.push(file);
  }
  assert.deepEqual(leftovers, []);
  assert.match(evaluation, /ForwardValidation scope=\{scope\}/);
});
