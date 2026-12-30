import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import {
  additionalCatalogRequested,
  mergeValidation,
  normalizeCatalog,
  VALIDATION_POLL_MS,
  validationRequestPlan,
  validationSourceInput,
} from "../src/forward/catalog.ts";
import { presentationForMarket } from "../src/app/market-presentation.ts";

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

const generalScoredRow = (overrides = {}) => ({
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
  fallbacks: { "连续三日实绩不全": 496 },
  zeroed: 0,
  ml_zero: { applied: 0, fallback: null },
  coverage: { similar: 520, pool: 520, workbench: 520, ml: 520 },
  totals: {
    similar: "6701.837100",
    pool: "6716.686000",
    workbench: "6716.606000",
    ml: "6574.871400",
  },
  scores: {
    similar: { wape: "3.712476", gross: "102.9", saved: "0" },
    pool: { wape: "3.178453", gross: "87.992569", saved: "-0.5" },
    workbench: { wape: "3.181342", gross: "88.072569", saved: "0.1" },
    ml: { wape: "8.215531", gross: "227.5", saved: "0" },
  },
  report_methods: ["similar", "pool", "workbench", "ml"],
  methods: {
    similar: "portfolio_similar_days_v3",
    pool: "pool",
    workbench: "reference_pool_v1",
    ml: "gd_16_27_22_regional_v2",
  },
  algorithm_ids: {
    similar: "AF_g_sim_18",
    pool: "AF_g_pool_18",
    workbench: "AF_g_wb_18",
    ml: "AF_g_ml_18",
  },
  research_id: "AF_g_pool_18",
  ...overrides,
});

const generalPendingRow = (overrides = {}) => ({
  day: "2026-12-25",
  kind: "daily",
  primary: true,
  lead: 1,
  gap: 5,
  cutoff: "2026-12-24T09:07:28.000703+08:00",
  frozen_at: "2026-12-24T09:07:54.000843+08:00",
  input_revision: 164,
  through: "2026-12-20",
  common: 395,
  roster: 395,
  covered: null,
  status: "pending",
  branch: null,
  period: "其他",
  excluded: {},
  fallbacks: { "晚间用电持续上升": 1, "连续三日实绩不全": 1 },
  zeroed: 0,
  ml_zero: null,
  coverage: { similar: 395, pool: 395, workbench: 395 },
  totals: { similar: "5262.047720", pool: "5289.833200", workbench: "5280.283100" },
  scores: {},
  report_methods: ["similar", "workbench"],
  methods: { similar: "portfolio_similar_days_v3", pool: "pool", workbench: "reference_pool_v1" },
  algorithm_ids: { similar: "AF_g_sim_25", pool: "AF_g_pool_25", workbench: "AF_g_wb_25" },
  research_id: "AF_g_pool_25",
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
    covered: null,
    status: "pending",
    wape: null,
    user_wape: null,
  },
  ...overrides,
});

const summaryRow = (overrides = {}) => ({
  lead: 1,
  gap: "≤7天",
  period: "其他",
  branch: null,
  method: "similar",
  days: 3,
  status: "incomplete",
  methods: ["pool", "similar", "workbench"],
  roster_rule: "delivery_month_absence_v1",
  ml_version: null,
  wape: "4.885107",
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
  market: "hainan",
  portfolio: "海南零售",
  names: { ...ordinaryNames },
  rows,
  summary: [summaryRow()],
  notes: [],
  missing: [],
  days: 9,
  scored: 0,
  partial: 4,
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
  algorithm_ids: { similar: row.algorithm_ids.similar, workbench: row.algorithm_ids.workbench },
  research_id: row.research_id ?? null,
});

const ok = (response) => ({ status: "ok", response });
const failed = (error = "读取失败") => ({ status: "error", error });
const loading = () => ({ status: "loading" });
const skipped = () => ({ status: "skipped" });

const methodOf = (entry, key) => entry.methods.find((item) => item.method.key === key);
const merged = (ordinary, catalog, scope = hainanScope) =>
  mergeValidation({ scope, ordinary, catalog });

test("request plan adds one catalog request only for a selected, enabled directory capability", () => {
  const guangdongFacts = {
    code: "guangdong",
    name: "广东",
    workbench: true,
    meter_scope: "settlement_user",
    forward: true,
    machine_learning: true,
  };
  const hainanFacts = {
    code: "hainan",
    name: "海南",
    workbench: true,
    meter_scope: "hainan_user_rollup",
    forward: true,
    machine_learning: false,
  };
  const cases = [
    { facts: guangdongFacts, portfolio: "广东零售", expected: false, label: "guangdong" },
    { facts: hainanFacts, portfolio: "海南零售", expected: true, label: "hainan-retail" },
    { facts: hainanFacts, portfolio: "海南其他盘", expected: false, label: "hainan-other" },
    {
      facts: { ...guangdongFacts, code: "new_market", name: "新市场", meter_scope: "regional_rollup" },
      portfolio: "新业务盘",
      expected: false,
      label: "unknown-market",
    },
    {
      facts: { ...hainanFacts, code: "new_rollup", name: "新回滚市场" },
      portfolio: "海南零售",
      expected: false,
      label: "new-workbench-market",
    },
    { facts: { ...hainanFacts, workbench: false }, portfolio: "海南零售", expected: false, label: "non-workbench" },
    { facts: hainanFacts, portfolio: "", expected: false, label: "unselected-portfolio" },
    { facts: null, portfolio: "海南零售", expected: false, label: "missing-market" },
  ];

  for (const { facts, portfolio, expected, label } of cases) {
    const presentation = presentationForMarket(facts, portfolio);
    const scope = { market: facts?.code ?? "unknown", portfolio };
    const requested = additionalCatalogRequested(scope, presentation);
    assert.equal(requested, expected, label + " capability");

    const plan = validationRequestPlan(scope, requested);
    assert.equal(VALIDATION_POLL_MS, 60_000);
    assert.equal(plan.ordinary.pollMs, VALIDATION_POLL_MS, label + " ordinary polling");
    const ordinaryUrl = new URL(plan.ordinary.url, "http://localhost");
    assert.equal(ordinaryUrl.pathname, "/api/operations/forward-validation", label);
    assert.equal(ordinaryUrl.searchParams.get("market"), scope.market, label);
    assert.equal(ordinaryUrl.searchParams.get("portfolio"), portfolio, label);
    assert.equal(ordinaryUrl.searchParams.has("catalog"), false, label + " ordinary never asks for catalog");

    if (expected) {
      assert.ok(plan.catalog, label + " catalog request");
      const catalogUrl = new URL(plan.catalog.url, "http://localhost");
      assert.equal(catalogUrl.pathname, "/api/operations/forward-validation");
      assert.equal(catalogUrl.searchParams.get("market"), scope.market);
      assert.equal(catalogUrl.searchParams.get("portfolio"), portfolio);
      assert.equal(catalogUrl.searchParams.get("catalog"), "true");
      assert.equal(plan.catalog.pollMs, VALIDATION_POLL_MS);
      assert.notEqual(plan.catalog.url, plan.ordinary.url);
    } else {
      assert.equal(plan.catalog, null, label + " has no second request");
    }
  }

  // At most two list requests per refresh cycle: one ordinary plus one optional catalog.
  const retail = validationRequestPlan(hainanScope, true);
  assert.equal(retail.ordinary.url, validationRequestPlan(hainanScope, false).ordinary.url);
  assert.equal(validationRequestPlan(hainanScope, true).catalog?.url, retail.catalog?.url);
  // An unselected portfolio never becomes a catalog request even if a caller passes true.
  assert.equal(validationRequestPlan({ market: "hainan", portfolio: "" }, true).catalog, null);
  assert.equal(validationRequestPlan({ market: "hainan", portfolio: null }, true).catalog, null);
  assert.equal(validationRequestPlan({ market: "hainan", portfolio: undefined }, true).ordinary.url.includes("portfolio="), true);
  assert.equal(additionalCatalogRequested({ market: "hainan", portfolio: null }, presentationForMarket(hainanFacts, "海南零售")), false);
  // The plan never points at report bodies or another portfolio.
  for (const request of [retail.ordinary, retail.catalog]) {
    const url = new URL(request.url, "http://localhost");
    assert.equal(url.pathname, "/api/operations/forward-validation");
    assert.equal(url.searchParams.get("portfolio"), "海南零售");
  }
});

test("acceptance example: two ordinary rows plus one research batch with three methods merge to three batches", () => {
  const scored = generalScoredRow();
  const pending = generalPendingRow();
  const research = researchPreviewRow();
  const ordinary = ordinaryResponse([scored, pending]);
  const catalog = catalogResponse([compactFrom(scored), compactFrom(pending), research]);
  const result = merged(ok(ordinary), ok(catalog));

  assert.equal(result.complete, true);
  assert.equal(result.batches.length, 3);
  assert.equal(result.ordinaryBatches.length, 2);
  assert.equal(result.researchBatches.length, 1);
  assert.deepEqual(result.batches.map((entry) => entry.origin), ["ordinary", "ordinary", "catalog"]);
  assert.deepEqual(result.ordinaryBatches.map((entry) => entry.batch.day), ["2026-12-18", "2026-12-25"]);
  assert.deepEqual(result.unreadable, []);
  assert.deepEqual(result.failed, []);
  assert.deepEqual(result.pending, []);

  // Stable keys come from normalizeCatalog; compact duplicate rows never enter.
  const normalizedOrdinary = normalizeCatalog(ordinary, hainanScope);
  const normalizedCatalog = normalizeCatalog(catalog, hainanScope);
  assert.deepEqual(result.ordinaryBatches.map((entry) => entry.key), normalizedOrdinary.batches.map((batch) => batch.key));
  const catalogResearch = normalizedCatalog.batches.find((batch) => batch.source === "research");
  assert.equal(result.researchBatches[0].key, catalogResearch.key);
  assert.equal(new Set(result.batches.map((entry) => entry.key)).size, 3);
  for (const entry of result.batches) {
    assert.equal(entry.batch.key, entry.key);
    assert.equal(entry.batch.market, "hainan");
    assert.equal(entry.batch.portfolio, "海南零售");
  }

  // The full ordinary payload is kept and drives general metrics, not the compact copy.
  const generalScored = result.ordinaryBatches[0];
  assert.equal(generalScored.raw, scored);
  assert.equal(generalScored.raw.totals.workbench, "6716.606000");
  assert.equal(generalScored.raw.scores.workbench.wape, "3.181342");
  assert.equal(generalScored.raw.coverage.workbench, 520);
  assert.equal(generalScored.raw.excluded.scope, 20);
  assert.equal(generalScored.raw.fallbacks["连续三日实绩不全"], 496);
  assert.equal(generalScored.raw.methods.workbench, "reference_pool_v1");
  assert.deepEqual(generalScored.raw.ml_zero, { applied: 0, fallback: null });
  const workbench = methodOf(generalScored, "workbench");
  assert.equal(workbench.origin, "ordinary");
  assert.equal(workbench.batchKey, generalScored.key);
  assert.equal(workbench.metrics.status, "incomplete");
  assert.equal(workbench.metrics.predictedMwh, "6716.606000");
  assert.equal(workbench.metrics.comparableUsers, 520);
  assert.equal(workbench.metrics.scoredUsers, 500);
  assert.equal(workbench.metrics.rosterUsers, 520);
  assert.equal(workbench.metrics.portfolioWape, "3.181342");
  assert.equal(workbench.metrics.userWape, null, "general gross MWh is never per-user WAPE");
  assert.equal(workbench.through, "2026-12-13");
  assert.equal(methodOf(generalScored, "pool").metrics.predictedMwh, "6716.686000");
  assert.equal(methodOf(generalScored, "pool").metrics.portfolioWape, "3.178453");
  assert.equal(methodOf(generalScored, "pool").metrics.userWape, null);
  // The ordinary pending row also keeps its full fields and its own metrics.
  assert.equal(result.ordinaryBatches[1].raw, pending);
  assert.equal(methodOf(result.ordinaryBatches[1], "workbench").metrics.status, "pending");
  assert.equal(methodOf(result.ordinaryBatches[1], "workbench").metrics.predictedMwh, "5280.283100");
  assert.equal(methodOf(result.ordinaryBatches[1], "workbench").metrics.portfolioWape, null);

  // The research batch keeps all three methods, each with its exact algorithm ID.
  const researchEntry = result.researchBatches[0];
  assert.equal(researchEntry.origin, "catalog");
  assert.deepEqual(researchEntry.methods.map((item) => item.method.key), ["v4.weekend_state", "v4.layered", "v4.priority"]);
  assert.deepEqual(
    researchEntry.methods.map((item) => item.method.algorithmId),
    ["AF_v4_ws_1225", "AF_v4_layered_1225", "AF_v4_priority_1225"],
  );
  for (const methodEntry of researchEntry.methods) {
    assert.equal(methodEntry.origin, "catalog");
    assert.equal(methodEntry.batchKey, researchEntry.key);
    assert.equal(methodEntry.method.family, "research");
    assert.equal(methodEntry.method.name, v4Names[methodEntry.method.key]);
    assert.ok(methodEntry.method.algorithmId.length > 0);
    assert.equal(methodEntry.method.alternateId, null);
  }

  // Only v4.weekend_state owns the row's validation block.
  const main = methodOf(researchEntry, "v4.weekend_state");
  assert.deepEqual(main.metrics, {
    status: "pending",
    predictedMwh: "5265.745200",
    comparableUsers: 395,
    scoredUsers: null,
    rosterUsers: null,
    portfolioWape: null,
    userWape: null,
  });
  assert.equal(main.through, "2026-12-20");
  for (const key of ["v4.layered", "v4.priority"]) {
    const sibling = methodOf(researchEntry, key);
    assert.deepEqual(sibling.metrics, {
      status: "none",
      predictedMwh: null,
      comparableUsers: null,
      scoredUsers: null,
      rosterUsers: null,
      portfolioWape: null,
      userWape: null,
    });
    assert.equal(sibling.through, null);
  }

  // Names are the union: research names come from the catalog, general ones from the ordinary row set.
  assert.equal(result.names["v4.weekend_state"], "海南分层选日");
  assert.equal(result.names["v4.layered"], "V4 综合分层");
  assert.equal(result.names.workbench, "分时多日加权");

  // The independent general summary only comes from the ordinary response.
  assert.equal(result.summary.checkedAt, ordinary.checked_at);
  assert.equal(result.summary.days, 9);
  assert.equal(result.summary.scored, 0);
  assert.equal(result.summary.partial, 4);
  assert.deepEqual(result.summary.rows, ordinary.summary);
  assert.deepEqual(result.summary.notes, []);
  assert.deepEqual(result.summary.missing, []);
});

test("adding a research preview yields four batches without changing general counts or summary", () => {
  const scored = generalScoredRow();
  const pending = generalPendingRow();
  const ordinary = ordinaryResponse([scored, pending]);
  const baseCatalog = catalogResponse([compactFrom(scored), compactFrom(pending), researchPreviewRow()]);
  const before = merged(ok(ordinary), ok(baseCatalog));

  const preview = researchPreviewRow({
    day: "2026-12-24",
    kind: "preview",
    primary: true,
    cutoff: "2026-12-23T09:57:36.000053+08:00",
    frozen_at: "2026-12-23T09:57:50.000727+08:00",
    algorithm_ids: { "v4.weekend_state": "AF_v4_ws_1224", "v4.layered": "AF_v4_layered_1224" },
    validation: {
      through: "2026-12-20",
      total: "1310.5",
      common: 395,
      covered: null,
      status: "pending",
      wape: null,
      user_wape: null,
    },
  });
  const withPreview = merged(ok(ordinary), ok(catalogResponse([...baseCatalog.rows, preview])));
  assert.equal(withPreview.batches.length, 4);
  assert.equal(withPreview.ordinaryBatches.length, 2);
  assert.equal(withPreview.researchBatches.length, 2);
  const discovered = withPreview.batches.find((entry) => entry.batch.day === "2026-12-24");
  assert.ok(discovered, "research preview is discoverable in the merged list");
  assert.equal(discovered.origin, "catalog");
  assert.equal(discovered.batch.source, "research");
  assert.equal(discovered.batch.kind, "preview");
  assert.equal(discovered.batch.instant, true);
  assert.equal(discovered.batch.primary, true, "research primary is the source convention");
  assert.equal(discovered.batch.validationPrimary, false);
  assert.equal(methodOf(discovered, "v4.weekend_state").metrics.status, "pending");
  assert.equal(methodOf(discovered, "v4.layered").metrics.status, "none");

  // General counts, keys, summary and the general daily-primary filter do not change.
  assert.deepEqual(withPreview.ordinaryBatches.map((entry) => entry.key), before.ordinaryBatches.map((entry) => entry.key));
  assert.deepEqual(withPreview.summary, before.summary);
  const mainBatchKeys = (result) => result.ordinaryBatches
    .filter((entry) => entry.batch.validationPrimary)
    .map((entry) => entry.key);
  assert.deepEqual(mainBatchKeys(withPreview), mainBatchKeys(before));
  assert.deepEqual(mainBatchKeys(withPreview), before.ordinaryBatches.map((entry) => entry.key));
  // The research preview is never part of the general validation-main set.
  assert.equal(withPreview.batches.filter((entry) => entry.batch.validationPrimary).every((entry) => entry.origin === "ordinary"), true);
  assert.equal(discovered.batch.validationPrimary, false);
});

test("ordinary rows without algorithm IDs or research IDs stay in place", () => {
  const scored = generalScoredRow();
  const history = {
    day: "2026-12-16",
    kind: "prior",
    primary: false,
    lead: 1,
    cutoff: "2026-12-15T18:00:00+08:00",
    frozen_at: "2026-12-15T18:30:00+08:00",
    through: null,
    status: "pending",
  };
  const nullIds = {
    day: "2026-12-14",
    kind: "prior",
    primary: false,
    lead: 1,
    cutoff: "2026-12-13T18:00:00+08:00",
    frozen_at: "2026-12-13T18:30:00+08:00",
    algorithm_ids: null,
    research_id: null,
  };
  const ordinary = ordinaryResponse([history, scored, nullIds]);
  const catalog = catalogResponse([compactFrom(scored), researchPreviewRow()]);
  const result = merged(ok(ordinary), ok(catalog));

  assert.equal(result.ordinaryBatches.length, 3);
  assert.equal(result.batches.length, 4);
  const first = result.ordinaryBatches[0];
  assert.equal(first.batch.day, "2026-12-16");
  assert.equal(first.origin, "ordinary");
  assert.equal(first.raw, history);
  assert.deepEqual(first.batch.methods, []);
  assert.deepEqual(first.methods, []);
  assert.equal(first.batch.label, "定版前");
  assert.equal(first.batch.validationPrimary, false);
  const last = result.ordinaryBatches[2];
  assert.equal(last.raw, nullIds);
  assert.equal(last.batch.day, "2026-12-14");
  assert.deepEqual(last.methods, []);
  assert.equal(last.batch.label, "定版前");
  assert.equal(new Set(result.batches.map((entry) => entry.key)).size, 4);
});

test("duplicate research rows keep distinct stable keys in catalog order after every ordinary row", () => {
  const ordinary = ordinaryResponse([generalScoredRow(), generalPendingRow()]);
  const duplicate = researchPreviewRow();
  const later = researchPreviewRow({
    day: "2026-12-24",
    cutoff: "2026-12-23T09:57:36.000053+08:00",
    frozen_at: "2026-12-23T09:57:50.000727+08:00",
    algorithm_ids: { "v4.weekend_state": "AF_later_ws" },
    validation: null,
  });
  const catalog = catalogResponse([compactFrom(ordinary.rows[0]), duplicate, later, { ...duplicate }]);
  const result = merged(ok(ordinary), ok(catalog));

  assert.equal(result.ordinaryBatches.length, 2);
  assert.equal(result.researchBatches.length, 3);
  assert.equal(result.batches.length, 5);
  assert.deepEqual(result.batches.map((entry) => entry.origin), ["ordinary", "ordinary", "catalog", "catalog", "catalog"]);
  assert.deepEqual(result.researchBatches.map((entry) => entry.batch.day), ["2026-12-25", "2026-12-24", "2026-12-25"]);
  const [first, lone, second] = result.researchBatches;
  assert.equal(first.key, normalizeCatalog(catalog, hainanScope).batches.find((batch) => batch.source === "research").key);
  assert.equal(second.key, first.key + "#2");
  assert.notEqual(first.key, second.key);
  assert.equal(new Set(result.batches.map((entry) => entry.key)).size, 5);
  assert.equal(lone.batch.day, "2026-12-24");
  assert.equal(lone.methods.length, 1);
  assert.equal(lone.methods[0].method.algorithmId, "AF_later_ws");
  assert.equal(lone.methods[0].metrics.status, "none");
  for (const entry of [first, second]) {
    assert.deepEqual(entry.methods.map((item) => item.method.algorithmId),
      ["AF_v4_ws_1225", "AF_v4_layered_1225", "AF_v4_priority_1225"]);
  }

  // A hypothetical research row in the ordinary response already owns its key;
  // the identical catalog copy is not appended again, so keys stay unique.
  const ordinaryResearch = ordinaryResponse([duplicate]);
  const deduped = merged(ok(ordinaryResearch), ok(catalogResponse([duplicate])));
  assert.equal(deduped.researchBatches.length, 0);
  assert.equal(deduped.ordinaryBatches.length, 1);
  assert.equal(deduped.batches.length, 1);
  assert.equal(deduped.ordinaryBatches[0].origin, "ordinary");
});

test("catalog general rows are never added, even when absent from the ordinary response", () => {
  const scored = generalScoredRow();
  const pending = generalPendingRow();
  const catalogOnlyCompact = {
    day: "2026-12-23",
    kind: "daily",
    primary: true,
    lead: null,
    cutoff: "2026-12-22T09:00:00+08:00",
    frozen_at: "2026-12-22T09:30:00+08:00",
    algorithm_ids: { similar: "AF_compact_s_23", workbench: "AF_compact_wb_23" },
    research_id: "AF_compact_pool_23",
  };
  const catalog = catalogResponse([
    compactFrom(scored),
    compactFrom(pending),
    catalogOnlyCompact,
    researchPreviewRow(),
  ]);
  const result = merged(ok(ordinaryResponse([scored, pending])), ok(catalog));

  assert.equal(result.batches.length, 3, "compact general duplicates and the catalog-only general row are excluded");
  assert.equal(result.ordinaryBatches.length, 2);
  assert.equal(result.researchBatches.length, 1);
  assert.equal(result.batches.some((entry) => entry.batch.day === "2026-12-23"), false);
  assert.equal(result.batches.filter((entry) => entry.batch.source === "general").length, 2);
  assert.equal(result.batches.filter((entry) => entry.origin === "catalog").every((entry) => entry.batch.source === "research"), true);
});

test("catalog without research rows leaves the ordinary view unchanged and complete", () => {
  const ordinary = ordinaryResponse([generalScoredRow(), generalPendingRow()]);
  const compactOnly = merged(
    ok(ordinary),
    ok(catalogResponse([compactFrom(ordinary.rows[0]), compactFrom(ordinary.rows[1])])),
  );
  const emptyCatalog = merged(ok(ordinary), ok(catalogResponse([])));
  const nullCatalog = merged(ok(ordinary), ok({ names: null, rows: null }));
  const expectedKeys = normalizeCatalog(ordinary, hainanScope).batches.map((batch) => batch.key);

  for (const result of [compactOnly, emptyCatalog, nullCatalog]) {
    assert.equal(result.complete, true);
    assert.equal(result.researchBatches.length, 0);
    assert.equal(result.batches.length, 2);
    assert.equal(result.ordinaryBatches.length, 2);
    assert.deepEqual(result.ordinaryBatches.map((entry) => entry.key), expectedKeys);
    assert.deepEqual(result.failed, []);
    assert.deepEqual(result.pending, []);
    assert.deepEqual(result.unreadable, []);
    assert.equal(result.summary.days, 9);
    assert.equal(result.summary.checkedAt, ordinary.checked_at);
  }
  assert.deepEqual(compactOnly.batches.map((entry) => entry.key), expectedKeys);
  assert.deepEqual(compactOnly.batches.map((entry) => entry.key), emptyCatalog.batches.map((entry) => entry.key));
});

test("partial failures keep the readable side and never claim a complete result", () => {
  const scored = generalScoredRow();
  const pending = generalPendingRow();
  const ordinary = ordinaryResponse([scored, pending]);
  const research = researchPreviewRow();
  const catalog = catalogResponse([compactFrom(scored), compactFrom(pending), research]);

  // Ordinary succeeds, catalog fails: all ordinary content stays, research is marked unreadable.
  const ordinaryOnly = merged(ok(ordinary), failed("研究目录超时"));
  assert.equal(ordinaryOnly.complete, false);
  assert.equal(ordinaryOnly.sources.ordinary.status, "ok");
  assert.equal(ordinaryOnly.sources.ordinary.requested, true);
  assert.equal(ordinaryOnly.sources.ordinary.readable, true);
  assert.equal(ordinaryOnly.sources.ordinary.fresh, true);
  assert.equal(ordinaryOnly.sources.ordinary.error, null);
  assert.equal(ordinaryOnly.sources.catalog.status, "error");
  assert.equal(ordinaryOnly.sources.catalog.requested, true);
  assert.equal(ordinaryOnly.sources.catalog.readable, false);
  assert.equal(ordinaryOnly.sources.catalog.fresh, false);
  assert.equal(ordinaryOnly.sources.catalog.error, "研究目录超时");
  assert.deepEqual(ordinaryOnly.unreadable, ["catalog"]);
  assert.deepEqual(ordinaryOnly.failed, ["catalog"]);
  assert.deepEqual(ordinaryOnly.pending, []);
  assert.equal(ordinaryOnly.batches.length, 2);
  assert.equal(ordinaryOnly.ordinaryBatches.length, 2);
  assert.equal(ordinaryOnly.researchBatches.length, 0);
  assert.equal(ordinaryOnly.ordinaryBatches[0].raw, scored);
  assert.equal(methodOf(ordinaryOnly.ordinaryBatches[0], "workbench").metrics.predictedMwh, "6716.606000");
  assert.equal(ordinaryOnly.summary.days, 9);
  assert.equal(ordinaryOnly.summary.checkedAt, ordinary.checked_at);
  assert.deepEqual(ordinaryOnly.summary.rows, ordinary.summary);

  // Ordinary fails, catalog succeeds: research content stays readable, general data is marked unreadable.
  const researchOnly = merged(failed("通用留样超时"), ok(catalog));
  assert.equal(researchOnly.complete, false);
  assert.equal(researchOnly.sources.ordinary.status, "error");
  assert.equal(researchOnly.sources.ordinary.readable, false);
  assert.equal(researchOnly.sources.ordinary.error, "通用留样超时");
  assert.equal(researchOnly.sources.catalog.status, "ok");
  assert.equal(researchOnly.sources.catalog.readable, true);
  assert.equal(researchOnly.sources.catalog.fresh, true);
  assert.deepEqual(researchOnly.unreadable, ["ordinary"]);
  assert.deepEqual(researchOnly.failed, ["ordinary"]);
  assert.equal(researchOnly.ordinaryBatches.length, 0);
  assert.equal(researchOnly.researchBatches.length, 1);
  assert.equal(researchOnly.batches.length, 1, "the catalog's compact general rows do not masquerade as research");
  assert.equal(researchOnly.batches[0].origin, "catalog");
  assert.equal(researchOnly.batches[0].batch.source, "research");
  assert.equal(methodOf(researchOnly.batches[0], "v4.weekend_state").metrics.predictedMwh, "5265.745200");
  assert.equal(methodOf(researchOnly.batches[0], "v4.layered").metrics.status, "none");
  assert.equal(researchOnly.names["v4.layered"], "V4 综合分层");
  assert.deepEqual(researchOnly.summary, {
    checkedAt: null,
    days: null,
    scored: null,
    partial: null,
    notes: [],
    missing: [],
    rows: [],
  });

  // Both fail: nothing readable, both sources failed, no totals are presented.
  const both = merged(failed("普通失败"), failed("目录失败"));
  assert.equal(both.complete, false);
  assert.deepEqual(both.batches, []);
  assert.deepEqual(both.ordinaryBatches, []);
  assert.deepEqual(both.researchBatches, []);
  assert.deepEqual(both.unreadable, ["ordinary", "catalog"]);
  assert.deepEqual(both.failed, ["ordinary", "catalog"]);
  assert.deepEqual(both.pending, []);
  assert.equal(both.sources.ordinary.error, "普通失败");
  assert.equal(both.sources.catalog.error, "目录失败");
  assert.deepEqual(both.names, {});
  assert.equal(both.summary.rows.length, 0);
});

test("loading, stale and skipped sources stay explicit and never inflate completeness", () => {
  const ordinary = ordinaryResponse([generalScoredRow()]);
  const research = researchPreviewRow();
  const catalog = catalogResponse([research]);

  const bothLoading = merged(loading(), loading());
  assert.equal(bothLoading.complete, false);
  assert.deepEqual(bothLoading.pending, ["ordinary", "catalog"]);
  assert.deepEqual(bothLoading.unreadable, ["ordinary", "catalog"]);
  assert.deepEqual(bothLoading.failed, []);
  assert.deepEqual(bothLoading.batches, []);

  const ordinaryReady = merged(ok(ordinary), loading());
  assert.equal(ordinaryReady.complete, false);
  assert.equal(ordinaryReady.sources.ordinary.fresh, true);
  assert.equal(ordinaryReady.sources.catalog.status, "loading");
  assert.equal(ordinaryReady.sources.catalog.readable, false);
  assert.deepEqual(ordinaryReady.pending, ["catalog"]);
  assert.deepEqual(ordinaryReady.unreadable, ["catalog"]);
  assert.deepEqual(ordinaryReady.batches.map((entry) => entry.origin), ["ordinary"]);
  assert.equal(ordinaryReady.summary.days, 9);

  const stale = merged({ status: "stale", response: ordinary, error: "刷新失败" }, ok(catalog));
  assert.equal(stale.complete, false);
  assert.equal(stale.sources.ordinary.status, "stale");
  assert.equal(stale.sources.ordinary.readable, true);
  assert.equal(stale.sources.ordinary.fresh, false);
  assert.equal(stale.sources.ordinary.error, "刷新失败");
  assert.deepEqual(stale.failed, ["ordinary"]);
  assert.deepEqual(stale.unreadable, []);
  assert.equal(stale.batches.length, 2);
  assert.equal(stale.summary.days, 9);

  const catalogStale = merged(ok(ordinary), { status: "stale", response: catalog, error: "目录刷新失败" });
  assert.equal(catalogStale.complete, false);
  assert.equal(catalogStale.sources.ordinary.status, "ok");
  assert.equal(catalogStale.sources.catalog.status, "stale");
  assert.equal(catalogStale.sources.catalog.readable, true);
  assert.equal(catalogStale.sources.catalog.fresh, false);
  assert.equal(catalogStale.sources.catalog.error, "目录刷新失败");
  assert.deepEqual(catalogStale.failed, ["catalog"]);
  assert.deepEqual(catalogStale.unreadable, []);
  assert.equal(catalogStale.batches.length, 2);
  assert.equal(catalogStale.researchBatches.length, 1);
  assert.equal(catalogStale.summary.days, 9);

  const skippedCatalog = merged(ok(ordinary), skipped());
  assert.equal(skippedCatalog.complete, true);
  assert.equal(skippedCatalog.sources.catalog.status, "skipped");
  assert.equal(skippedCatalog.sources.catalog.requested, false);
  assert.equal(skippedCatalog.sources.catalog.readable, false);
  assert.deepEqual(skippedCatalog.failed, []);
  assert.deepEqual(skippedCatalog.unreadable, []);
  assert.equal(skippedCatalog.batches.length, 1);
  assert.equal(skippedCatalog.researchBatches.length, 0);

  // Query snapshot conversion shared by the component.
  assert.deepEqual(validationSourceInput({}), { status: "loading" });
  assert.deepEqual(validationSourceInput({ error: "失败" }), { status: "error", error: "失败" });
  assert.deepEqual(validationSourceInput({ data: null, error: "失败" }), { status: "error", error: "失败" });
  assert.deepEqual(validationSourceInput({ data: ordinary }), { status: "ok", response: ordinary });
  const staleInput = validationSourceInput({ data: ordinary, error: "刷新失败" });
  assert.equal(staleInput.status, "stale");
  assert.equal(staleInput.response, ordinary);
  assert.equal(staleInput.error, "刷新失败");
  assert.deepEqual(validationSourceInput({ data: ordinary }, false), { status: "skipped" });
  assert.deepEqual(validationSourceInput({ error: "失败" }, false), { status: "skipped" });
});

test("research validation maps pending, incomplete, scored, true zero and missing without inventing metrics", () => {
  const scenarios = [
    {
      label: "pending",
      validation: {
        through: "2026-12-20",
        total: "5265.745200",
        common: 395,
        covered: null,
        status: "pending",
        wape: null,
        user_wape: null,
      },
      expected: {
        status: "pending",
        predictedMwh: "5265.745200",
        comparableUsers: 395,
        scoredUsers: null,
        rosterUsers: null,
        portfolioWape: null,
        userWape: null,
      },
      through: "2026-12-20",
    },
    {
      label: "incomplete",
      validation: {
        through: "2026-12-20",
        total: "1200.5",
        common: 395,
        covered: 390,
        roster: 395,
        status: "incomplete",
        wape: "9.25",
        user_wape: "2.5",
      },
      expected: {
        status: "incomplete",
        predictedMwh: "1200.5",
        comparableUsers: 395,
        scoredUsers: 390,
        rosterUsers: 395,
        portfolioWape: "9.25",
        userWape: "2.5",
      },
      through: "2026-12-20",
    },
    {
      label: "scored zeros",
      validation: {
        through: "2026-12-20",
        total: "0.000000",
        common: 0,
        covered: 0,
        status: "scored",
        wape: "0.000000",
        user_wape: "0.000000",
      },
      expected: {
        status: "scored",
        predictedMwh: "0.000000",
        comparableUsers: 0,
        scoredUsers: 0,
        rosterUsers: null,
        portfolioWape: "0.000000",
        userWape: "0.000000",
      },
      through: "2026-12-20",
    },
    {
      label: "missing validation",
      validation: null,
      expected: {
        status: "none",
        predictedMwh: null,
        comparableUsers: null,
        scoredUsers: null,
        rosterUsers: null,
        portfolioWape: null,
        userWape: null,
      },
      through: null,
    },
  ];

  for (const scenario of scenarios) {
    const result = merged(
      ok(ordinaryResponse([])),
      ok(catalogResponse([researchPreviewRow({ validation: scenario.validation })])),
    );
    const entry = result.researchBatches[0];
    const main = methodOf(entry, "v4.weekend_state");
    assert.deepEqual(main.metrics, scenario.expected, scenario.label);
    assert.equal(main.through, scenario.through, scenario.label);
    for (const key of ["v4.layered", "v4.priority"]) {
      const sibling = methodOf(entry, key);
      assert.equal(sibling.metrics.status, "none", scenario.label + " " + key);
      assert.equal(sibling.metrics.predictedMwh, null, scenario.label + " " + key);
      assert.equal(sibling.metrics.portfolioWape, null, scenario.label + " " + key);
      assert.equal(sibling.metrics.userWape, null, scenario.label + " " + key);
      assert.equal(sibling.through, null, scenario.label + " " + key);
    }
  }

  // A validation block with no matching main-scheme method belongs to nobody.
  const layeredOnly = researchPreviewRow({
    day: "2026-12-24",
    validation: {
      through: "2026-12-20",
      total: "5306.104",
      common: 395,
      covered: 395,
      status: "scored",
      wape: "4.2",
      user_wape: "1.1",
    },
    algorithm_ids: { "v4.layered": "AF_layered_only", "v4.workbench": "AF_wb_only" },
  });
  const mixed = researchPreviewRow({
    day: "2026-12-23",
    cutoff: "2026-12-22T09:57:36.000053+08:00",
    frozen_at: "2026-12-22T09:57:50.000727+08:00",
    validation: {
      through: "2026-12-20",
      total: "5306.104",
      common: 395,
      covered: 395,
      status: "scored",
      wape: "4.2",
      user_wape: "1.1",
    },
    algorithm_ids: { "v4.weekend_state": "AF_ws_mixed", "v4.layered": "AF_layered_mixed" },
  });
  const multi = merged(ok(ordinaryResponse([])), ok(catalogResponse([layeredOnly, mixed])));
  const [layeredEntry, mixedEntry] = multi.researchBatches;
  for (const methodEntry of layeredEntry.methods) {
    assert.equal(methodEntry.metrics.status, "none");
    assert.equal(methodEntry.metrics.predictedMwh, null);
    assert.equal(methodEntry.metrics.portfolioWape, null);
    assert.equal(methodEntry.metrics.userWape, null);
    assert.equal(methodEntry.through, null);
  }
  assert.equal(methodOf(mixedEntry, "v4.weekend_state").metrics.status, "scored");
  assert.equal(methodOf(mixedEntry, "v4.weekend_state").metrics.portfolioWape, "4.2");
  assert.equal(methodOf(mixedEntry, "v4.weekend_state").metrics.userWape, "1.1");
  assert.equal(methodOf(mixedEntry, "v4.weekend_state").through, "2026-12-20");
  assert.equal(methodOf(mixedEntry, "v4.layered").metrics.status, "none");
  assert.equal(methodOf(mixedEntry, "v4.layered").metrics.portfolioWape, null);
  assert.equal(methodOf(mixedEntry, "v4.layered").metrics.userWape, null);
  assert.equal(methodOf(mixedEntry, "v4.layered").through, null);
});

test("general zeros and gross error stay separate from WAPE in merged methods", () => {
  const zeroRow = generalScoredRow({
    day: "2026-12-19",
    status: "scored",
    covered: 0,
    common: 0,
    roster: 0,
    totals: { similar: "0", workbench: "0.000000" },
    scores: {
      similar: { wape: "0.000000", gross: "0.00000", saved: "0" },
      workbench: { wape: "0", gross: "88.072569", saved: "0" },
    },
    report_methods: ["similar", "workbench"],
    algorithm_ids: { similar: "AF_zero_s", workbench: "AF_zero_wb" },
    research_id: null,
  });
  const grossOnly = generalScoredRow({
    day: "2026-12-17",
    status: "incomplete",
    covered: 500,
    common: 520,
    roster: 520,
    totals: { workbench: "2716.6" },
    scores: { workbench: { gross: "88.072569", saved: "1.2" } },
    report_methods: ["workbench"],
    algorithm_ids: { workbench: "AF_gross_only" },
    research_id: null,
  });
  const result = merged(ok(ordinaryResponse([zeroRow, grossOnly])), skipped());
  const [zeroEntry, grossEntry] = result.ordinaryBatches;

  const similar = methodOf(zeroEntry, "similar");
  assert.deepEqual(similar.metrics, {
    status: "scored",
    predictedMwh: "0",
    comparableUsers: 0,
    scoredUsers: 0,
    rosterUsers: 0,
    portfolioWape: "0.000000",
    userWape: null,
  });
  assert.equal(similar.through, "2026-12-13");
  const workbench = methodOf(zeroEntry, "workbench");
  assert.equal(workbench.metrics.status, "scored");
  assert.equal(workbench.metrics.predictedMwh, "0.000000");
  assert.equal(workbench.metrics.portfolioWape, "0");
  assert.equal(workbench.metrics.userWape, null);
  assert.notEqual(workbench.metrics.userWape, "88.072569");

  const grossOnlyMetrics = methodOf(grossEntry, "workbench").metrics;
  assert.equal(grossOnlyMetrics.status, "incomplete");
  assert.equal(grossOnlyMetrics.predictedMwh, "2716.6");
  assert.equal(grossOnlyMetrics.portfolioWape, null, "gross error MWh must never become WAPE");
  assert.equal(grossOnlyMetrics.userWape, null, "gross error MWh must never become per-user WAPE");
  assert.notEqual(grossOnlyMetrics.portfolioWape, "88.072569");
});

test("empty strings are missing values while numeric zeros and string zeros stay real", () => {
  const research = researchPreviewRow({
    validation: {
      through: " ",
      total: "",
      common: 0,
      covered: 0,
      status: "",
      wape: "",
      user_wape: "\t",
    },
  });
  const empty = merged(ok(ordinaryResponse([])), ok(catalogResponse([research]))).researchBatches[0];
  const main = methodOf(empty, "v4.weekend_state");
  assert.deepEqual(main.metrics, {
    status: "pending",
    predictedMwh: null,
    comparableUsers: 0,
    scoredUsers: 0,
    rosterUsers: null,
    portfolioWape: null,
    userWape: null,
  });
  assert.equal(main.through, null, "blank through is missing, not an empty score");

  const zeros = researchPreviewRow({
    validation: {
      through: "2026-12-20",
      total: "0",
      common: 0,
      covered: 0,
      status: "scored",
      wape: "0",
      user_wape: "0.000000",
    },
  });
  const zeroEntry = merged(ok(ordinaryResponse([])), ok(catalogResponse([zeros]))).researchBatches[0];
  assert.deepEqual(methodOf(zeroEntry, "v4.weekend_state").metrics, {
    status: "scored",
    predictedMwh: "0",
    comparableUsers: 0,
    scoredUsers: 0,
    rosterUsers: null,
    portfolioWape: "0",
    userWape: "0.000000",
  });
  assert.equal(methodOf(zeroEntry, "v4.weekend_state").through, "2026-12-20");

  const blankGeneral = generalScoredRow({
    status: "",
    through: "",
    totals: { workbench: "", similar: "0" },
    scores: { workbench: { wape: "", gross: "88.07", saved: "" }, similar: { wape: "0", gross: "0", saved: "0" } },
    report_methods: ["similar", "workbench"],
    algorithm_ids: { similar: "AF_s", workbench: "AF_w" },
    research_id: null,
  });
  const generalEntry = merged(ok(ordinaryResponse([blankGeneral])), skipped()).ordinaryBatches[0];
  const blankWorkbench = methodOf(generalEntry, "workbench");
  assert.deepEqual(blankWorkbench.metrics, {
    status: "pending",
    predictedMwh: null,
    comparableUsers: 520,
    scoredUsers: 500,
    rosterUsers: 520,
    portfolioWape: null,
    userWape: null,
  });
  assert.equal(blankWorkbench.through, null);
  assert.equal(methodOf(generalEntry, "similar").metrics.status, "scored");
  assert.equal(methodOf(generalEntry, "similar").metrics.predictedMwh, "0");
  assert.equal(methodOf(generalEntry, "similar").metrics.portfolioWape, "0");
  assert.equal(methodOf(generalEntry, "similar").through, null);
});

test("research primary, preview and validationPrimary stay separate from general daily primary", () => {
  const ordinary = ordinaryResponse([
    generalScoredRow({ day: "2026-12-18", primary: true, kind: "daily" }),
    generalScoredRow({
      day: "2026-12-19",
      primary: false,
      kind: "daily",
      cutoff: "2026-12-18T18:00:00+08:00",
      frozen_at: "2026-12-18T19:00:00+08:00",
    }),
    generalScoredRow({ day: "2026-12-20", primary: true, kind: "advance", lead: 2 }),
  ]);
  const catalog = catalogResponse([
    compactFrom(ordinary.rows[0]),
    researchPreviewRow({ primary: true }),
    researchPreviewRow({
      day: "2026-12-26",
      primary: false,
      cutoff: "2026-12-25T09:57:36.000053+08:00",
      frozen_at: "2026-12-25T09:57:50.000727+08:00",
      algorithm_ids: { "v4.weekend_state": "AF_v4_ws_1226" },
      validation: {
        through: "2026-12-20",
        total: "1300",
        common: 395,
        covered: null,
        status: "pending",
        wape: null,
        user_wape: null,
      },
    }),
    researchPreviewRow({
      day: "2026-12-27",
      kind: "daily",
      primary: true,
      cutoff: "2026-12-26T09:00:00+08:00",
      frozen_at: "2026-12-26T10:00:00+08:00",
      algorithm_ids: { "v4.weekend_state": "AF_v4_ws_1227" },
      validation: null,
    }),
  ]);
  const result = merged(ok(ordinary), ok(catalog));
  const [generalDaily, generalEarly, generalAdvance] = result.ordinaryBatches;
  assert.equal(generalDaily.batch.primary, true);
  assert.equal(generalDaily.batch.validationPrimary, true);
  assert.equal(generalEarly.batch.primary, false);
  assert.equal(generalEarly.batch.validationPrimary, false);
  assert.equal(generalAdvance.batch.primary, true);
  assert.equal(generalAdvance.batch.validationPrimary, false, "primary advance batches are not validation main");

  const primaryPreview = result.researchBatches.find((entry) => entry.batch.day === "2026-12-25");
  assert.equal(primaryPreview.batch.primary, true, "research primary keeps its source convention");
  assert.equal(primaryPreview.batch.validationPrimary, false);
  assert.equal(primaryPreview.batch.instant, true);
  const regularPreview = result.researchBatches.find((entry) => entry.batch.day === "2026-12-26");
  assert.equal(regularPreview.batch.primary, false);
  assert.equal(regularPreview.batch.validationPrimary, false);
  assert.equal(regularPreview.batch.instant, true);
  const researchDaily = result.researchBatches.find((entry) => entry.batch.day === "2026-12-27");
  assert.equal(researchDaily.batch.primary, true);
  assert.equal(researchDaily.batch.validationPrimary, false, "research daily primary is not the general validation main batch");
  assert.equal(researchDaily.batch.instant, false);
  assert.equal(methodOf(researchDaily, "v4.weekend_state").metrics.status, "none");

  // The old general daily-primary filter can only see ordinary batches.
  const generalMain = result.batches.filter((entry) => entry.batch.validationPrimary);
  assert.deepEqual(generalMain.map((entry) => entry.origin), ["ordinary"]);
  assert.deepEqual(generalMain.map((entry) => entry.batch.day), ["2026-12-18"]);
});

test("merge never mutates either response, keeps stable keys and returns frozen views", () => {
  const ordinary = ordinaryResponse([
    generalScoredRow(),
    generalPendingRow(),
    {
      day: "2026-12-16",
      kind: "prior",
      primary: false,
      lead: 1,
      cutoff: "2026-12-15T18:00:00+08:00",
      frozen_at: "2026-12-15T18:30:00+08:00",
    },
  ]);
  const catalog = catalogResponse([compactFrom(ordinary.rows[0]), researchPreviewRow()]);
  const snapshot = JSON.stringify([ordinary, catalog]);
  const deepFreeze = (value) => {
    if (value && typeof value === "object" && !Object.isFrozen(value)) {
      for (const child of Object.values(value)) deepFreeze(child);
      Object.freeze(value);
    }
    return value;
  };
  deepFreeze(ordinary);
  deepFreeze(catalog);

  const first = merged(ok(ordinary), ok(catalog));
  assert.equal(JSON.stringify([ordinary, catalog]), snapshot, "inputs must stay untouched");
  assert.ok(Object.isFrozen(first));
  assert.ok(Object.isFrozen(first.scope));
  assert.ok(Object.isFrozen(first.names));
  assert.ok(Object.isFrozen(first.batches));
  assert.ok(Object.isFrozen(first.ordinaryBatches));
  assert.ok(Object.isFrozen(first.researchBatches));
  assert.ok(Object.isFrozen(first.sources));
  assert.ok(Object.isFrozen(first.sources.ordinary));
  assert.ok(Object.isFrozen(first.sources.catalog));
  assert.ok(Object.isFrozen(first.unreadable));
  assert.ok(Object.isFrozen(first.failed));
  assert.ok(Object.isFrozen(first.pending));
  assert.ok(Object.isFrozen(first.summary));
  assert.ok(Object.isFrozen(first.summary.rows));
  assert.ok(Object.isFrozen(first.summary.notes));
  assert.ok(Object.isFrozen(first.summary.missing));
  for (const entry of first.batches) {
    assert.ok(Object.isFrozen(entry));
    assert.ok(Object.isFrozen(entry.methods));
    for (const methodEntry of entry.methods) {
      assert.ok(Object.isFrozen(methodEntry));
      assert.ok(Object.isFrozen(methodEntry.metrics));
    }
  }

  const again = merged(ok(ordinary), ok(catalog));
  assert.deepEqual(again, first);
  assert.notEqual(again, first);
  assert.equal(again.ordinaryBatches[0].key, first.ordinaryBatches[0].key);
  assert.equal(
    first.researchBatches[0].key,
    normalizeCatalog(catalog, hainanScope).batches.find((batch) => batch.source === "research").key,
  );

  // Scope identity is part of every batch key, and catalog research rows are never general rows.
  const otherScope = mergeValidation({
    scope: { market: "hainan", portfolio: "海南其他盘" },
    ordinary: ok(ordinary),
    catalog: skipped(),
  });
  assert.notEqual(otherScope.ordinaryBatches[0].key, first.ordinaryBatches[0].key);
  assert.equal(first.ordinaryBatches[0].batch.portfolio, "海南零售");
  assert.equal(otherScope.ordinaryBatches[0].batch.portfolio, "海南其他盘");
  assert.equal(first.researchBatches.every((entry) => entry.origin === "catalog" && entry.batch.source === "research"), true);
});

test("forward-validation page wires the unified data layer into one merged view", () => {
  const source = readFileSync(new URL("../src/forward/forward-validation.tsx", import.meta.url), "utf8")
    .replace(/\s+/g, " ");
  assert.match(source, /marketPresentation\(/);
  assert.match(source, /additionalCatalogRequested\(/);
  assert.match(source, /validationRequestPlan\(/);
  assert.match(source, /validationSourceInput\(/);
  assert.match(source, /mergeValidation\(/);
  // Exactly two list queries: ordinary always, catalog only through the planned nullable URL.
  assert.equal((source.match(/useQuery<RawBatchResponse>/g) ?? []).length, 2);
  assert.match(source, /useQuery<RawBatchResponse>\(plan\.ordinary\.url, undefined, plan\.ordinary\.pollMs\)/);
  assert.match(source, /useQuery<RawBatchResponse>\(plan\.catalog\?\.url \?\? null, undefined, plan\.catalog\?\.pollMs\)/);
  // The old catalog-only view and hardcoded market split are gone from this file.
  assert.doesNotMatch(source, /hainanPrimary/);
  assert.doesNotMatch(source, /catalog: "true"/);
  assert.doesNotMatch(source, /scope\.market === "hainan"/);
  // The two old per-capability views are gone; the merged model feeds one ledger.
  assert.doesNotMatch(source, /function HainanValidation|function ComparisonArchive|mainValidationMethod/);
  assert.match(source, /export function ForwardValidation\(\{ scope \}: \{ scope: Scope \}\)/);
  assert.match(source, /<ValidationNotices validation=\{model\} ordinary=\{ordinary\} catalog=\{catalog\} \/>/);
  assert.match(source, /filterValidationBatches\(model, active\)/);
  assert.match(source, /validationSummaryStatus\(validation\)/);
  assert.match(source, /onClick=\{ordinary\.retry\}/);
  assert.match(source, /onClick=\{catalog\.retry\}/);
  assert.match(source, /普通失败|读取失败|不可读/);
});
