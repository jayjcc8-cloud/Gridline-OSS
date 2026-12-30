import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import {
  alternateMethodId,
  batchLabel,
  canonicalMethodKey,
  defaultMethod,
  findMethod,
  isMainSchemeReport,
  normalizeCatalog,
} from "../src/forward/catalog.ts";

const names = {
  similar: "全天相似日等权",
  pool: "分时多日加权（研究）",
  workbench: "分时多日加权",
  ml: "机器学习组合",
  manual: "人工原选",
  "v4.workbench": "V1 工作台",
  "v4.priority": "V2 重点户",
  "v4.priority_site_g": "V3 重点户＋样本户G",
  "v4.layered": "V4 综合分层",
  "v4.layered_no_state": "V4 简化版",
  "v4.weekend_state": "海南分层选日",
};

const scope = {market: "hainan", portfolio: "海南零售"};

const generalRow = (overrides = {}) => ({
  day: "2026-12-25",
  kind: "daily",
  primary: true,
  lead: 1,
  cutoff: "2026-12-24T09:07:28.000703+08:00",
  frozen_at: "2026-12-24T09:07:54.000843+08:00",
  algorithm_ids: {similar: "AF_s_1225", workbench: "AF_w_1225"},
  research_id: "AF_pool_1225",
  ...overrides,
});

const researchIds = {
  "v4.workbench": "AF_v4_wb",
  "v4.priority": "AF_v4_priority",
  "v4.priority_site_g": "AF_v4_priority_site_g",
  "v4.layered": "AF_v4_layered",
  "v4.layered_no_state": "AF_v4_layered_no_state",
};

const previewRow = (overrides = {}) => ({
  day: "2026-12-25",
  kind: "preview",
  primary: true,
  lead: 1,
  cutoff: "2026-12-24T09:57:36.000053+08:00",
  frozen_at: "2026-12-24T09:57:50.000727+08:00",
  source: "v4",
  algorithm_ids: {"v4.weekend_state": "AF_v4_ws_1225"},
  validation: {
    through: "2026-12-20", total: "5265.745200", common: 395, covered: null,
    status: "pending", wape: null, user_wape: null,
  },
  ...overrides,
});

const dayAheadRow = (overrides = {}) => ({
  day: "2026-12-24",
  kind: "day_ahead",
  primary: true,
  lead: 1,
  cutoff: "2026-12-23T12:00:00+08:00",
  frozen_at: "2026-12-23T12:07:37.000947+08:00",
  source: "v4",
  algorithm_ids: {...researchIds},
  ...overrides,
});

const catalogOf = (rows, extraNames = names, targetScope = scope) =>
  normalizeCatalog({names: extraNames, rows}, targetScope);

const methodOf = (batch, key) => batch.methods.find(m => m.key === key);

test("batch labels come from the source convention, not from a market name", () => {
  assert.equal(batchLabel({kind: "preview", primary: true, source: "v4"}), "即时试算");
  assert.equal(batchLabel({kind: "preview", primary: true, source: "research"}), "即时试算");
  assert.equal(batchLabel({kind: "day_ahead", primary: true, source: "v4"}), "日前留样");
  assert.equal(batchLabel({kind: "daily", primary: true, source: "v4"}), "最新留样");
  assert.equal(batchLabel({kind: "daily", primary: false, source: "v4"}), "更早留样");
  assert.equal(batchLabel({kind: "advance", primary: false, lead: 2}), "提前 2 天");
  assert.equal(batchLabel({kind: "daily", primary: true}), "当日主批");
  assert.equal(batchLabel({kind: "daily", primary: false}), "当日早批");
  assert.equal(batchLabel({kind: "manual", primary: false}), "人工配对");
  assert.equal(batchLabel({kind: "prior", primary: false}), "定版前");

  const catalog = catalogOf([generalRow(), previewRow({primary: true}), dayAheadRow(),
    generalRow({kind: "manual", primary: false, day: "2026-12-19", algorithm_ids: {similar: "m1", workbench: "m2", manual: "m3"}}),
    generalRow({kind: "prior", primary: false, day: "2026-12-17", research_id: null, algorithm_ids: {similar: "p1", pool: "p2"}}),
    previewRow({primary: false, frozen_at: "2026-12-24T09:30:00.000000+08:00"}),
    previewRow({kind: "daily", primary: false, frozen_at: "2026-12-24T09:40:00.000000+08:00"})]);
  assert.deepEqual(catalog.batches.map(b => b.label),
    ["当日主批", "即时试算", "日前留样", "人工配对", "定版前", "即时试算", "更早留样"]);
});

test("research validation belongs only to that row's v4.weekend_state", () => {
  const catalog = catalogOf([previewRow(), dayAheadRow()]);
  const preview = catalog.batches[0];
  const ws = methodOf(preview, "v4.weekend_state");
  assert.equal(preview.source, "research");
  assert.equal(preview.primary, true);
  assert.equal(preview.validationPrimary, false, "研究 preview 即使 primary 也不是验证主批");
  assert.equal(preview.instant, true);
  assert.equal(preview.hasMainScheme, true);
  assert.equal(ws.mainScheme, true);
  assert.equal(ws.recommended, true);
  assert.equal(ws.selectable, true);
  assert.equal(ws.alternateId, null);
  assert.deepEqual(ws.metrics, {
    status: "pending",
    predictedMwh: "5265.745200",
    comparableUsers: 395,
    scoredUsers: null,
    rosterUsers: null,
    portfolioWape: null,
    userWape: null,
  });

  const layeredBatch = catalog.batches[1];
  assert.equal(layeredBatch.source, "research");
  assert.equal(layeredBatch.primary, true);
  assert.equal(layeredBatch.validationPrimary, false);
  assert.equal(layeredBatch.hasMainScheme, false);
  assert.equal(layeredBatch.researchId, null, "研究批不持有通用 pool 的 research_id");
  assert.deepEqual(layeredBatch.methods.map(m => m.key),
    ["v4.layered", "v4.workbench", "v4.priority", "v4.priority_site_g", "v4.layered_no_state"]);
  for (const m of layeredBatch.methods) {
    assert.equal(m.metrics.status, "none", m.key + " 不得借用主方案 validation");
    assert.equal(m.metrics.predictedMwh, null);
    assert.equal(m.metrics.portfolioWape, null);
    assert.equal(m.metrics.userWape, null);
    assert.equal(m.family, "research");
    assert.equal(m.alternateId, null);
    assert.equal(m.recommended, false);
  }

  // A research row with both main and layered: only main gets the validation block.
  const mixed = catalogOf([previewRow({algorithm_ids: {"v4.weekend_state": "AF_v4_ws", "v4.layered": "AF_v4_l"}})]);
  assert.equal(methodOf(mixed.batches[0], "v4.weekend_state").metrics.status, "pending");
  assert.equal(methodOf(mixed.batches[0], "v4.layered").metrics.status, "none");

  // A research row whose validation exists but has no main method: nobody borrows it.
  const noMain = catalogOf([dayAheadRow({algorithm_ids: {v4: "x", "v4.layered": "AF_v4_l", "v4.layered_no_state": "AF_v4_ls"},
    validation: {through: "2026-12-20", total: "10", common: 3, covered: 2, status: "scored", wape: "1.5", user_wape: "2.5"}})]);
  // Unknown research keys are not silently dropped, but only known main uses validation.
  for (const m of noMain.batches[0].methods) {
    assert.equal(m.metrics.status, "none", m.key + " 行内没有主方案，不得借用 validation");
    assert.equal(m.metrics.predictedMwh, null);
    assert.equal(m.metrics.comparableUsers, null);
    assert.equal(m.metrics.scoredUsers, null);
    assert.equal(m.metrics.portfolioWape, null);
    assert.equal(m.metrics.userWape, null);
  }
  assert.deepEqual(noMain.batches[0].methods.map(m => m.key), ["v4.layered", "v4", "v4.layered_no_state"]);
});

test("research validation states and zero metrics are preserved verbatim", () => {
  const incomplete = catalogOf([previewRow({validation:
    {through: "2026-12-20", total: "0.000000", common: 395, covered: 388, roster: 395, status: "incomplete", wape: "0.000000", user_wape: "0.000000"}})]);
  const metrics = incomplete.batches[0].methods[0].metrics;
  assert.deepEqual(metrics, {
    status: "incomplete",
    predictedMwh: "0.000000",
    comparableUsers: 395,
    scoredUsers: 388,
    rosterUsers: 395,
    portfolioWape: "0.000000",
    userWape: "0.000000",
  });

  const scored = catalogOf([previewRow({validation:
    {through: "2026-12-20", total: "100", common: 395, covered: 395, status: "scored", wape: "0", user_wape: "0"}})]);
  assert.equal(scored.batches[0].methods[0].metrics.status, "scored");
  assert.equal(scored.batches[0].methods[0].metrics.portfolioWape, "0");
  assert.equal(scored.batches[0].methods[0].metrics.userWape, "0");

  const missing = catalogOf([previewRow({validation: null})]);
  assert.equal(missing.batches[0].methods[0].metrics.status, "none");
});

test("general metrics keep real zeros and never turn per-customer MWh error into WAPE", () => {
  const scored = generalRow({
    status: "incomplete",
    through: "2026-12-13",
    common: 520,
    roster: 520,
    covered: 500,
    totals: {similar: "0.000000", pool: "6716.686000", workbench: "6716.606000"},
    scores: {
      similar: {wape: "0.000000", gross: "0.00000", saved: "0.00000"},
      workbench: {wape: "3.181300", gross: "88.072500", saved: "1.5"},
    },
    report_methods: ["similar", "workbench"],
    algorithm_ids: {similar: "S18", pool: "P18", workbench: "W18"},
    research_id: "P18",
    frozen_at: "2026-12-17T18:51:12.000080+08:00",
    cutoff: "2026-12-17T18:09:03.000637+08:00",
    day: "2026-12-18",
  });
  const catalog = catalogOf([scored]);
  const batch = catalog.batches[0];
  assert.equal(batch.validationPrimary, true);
  const wb = methodOf(batch, "workbench");
  assert.deepEqual(wb.metrics, {
    status: "incomplete",
    predictedMwh: "6716.606000",
    comparableUsers: 520,
    scoredUsers: 500,
    rosterUsers: 520,
    portfolioWape: "3.181300",
    userWape: null,
  });
  assert.notEqual(wb.metrics.userWape, "88.072500");
  const sim = methodOf(batch, "similar");
  assert.equal(sim.metrics.status, "incomplete");
  assert.equal(sim.metrics.predictedMwh, "0.000000");
  assert.equal(sim.metrics.portfolioWape, "0.000000");

  const pending = catalogOf([generalRow({status: "pending", totals: {similar: "1", workbench: "2"}, scores: {}, covered: null})]);
  const pendingMetrics = methodOf(pending.batches[0], "workbench").metrics;
  assert.equal(pendingMetrics.status, "pending");
  assert.equal(pendingMetrics.predictedMwh, "2");
  assert.equal(pendingMetrics.portfolioWape, null);
  assert.equal(pendingMetrics.scoredUsers, null);

  const fullyScored = catalogOf([generalRow({
    status: "scored", totals: {workbench: "0"}, scores: {workbench: {wape: "0", gross: "12.5"}}, common: 1, roster: 1, covered: 1,
  })]);
  assert.equal(methodOf(fullyScored.batches[0], "workbench").metrics.status, "scored");
  assert.equal(methodOf(fullyScored.batches[0], "workbench").metrics.userWape, null);

  // Compact catalog rows (catalog=true) carry no per-method metrics: never invented.
  const compact = catalogOf([generalRow({algorithm_ids: {similar: "AF_s_1225", workbench: "AF_w_1225"}})]);
  for (const m of compact.batches[0].methods) {
    assert.equal(m.metrics.status, "none");
    assert.equal(m.metrics.predictedMwh, null);
    assert.equal(m.metrics.comparableUsers, null);
    assert.equal(m.metrics.scoredUsers, null);
    assert.equal(m.metrics.rosterUsers, null);
    assert.equal(m.metrics.portfolioWape, null);
    assert.equal(m.metrics.userWape, null);
  }
});

test("numeric zeros, missing fields and null or undefined inputs stay explicit", () => {
  const zeroGeneral = catalogOf([generalRow({
    status: "scored",
    totals: {workbench: 0, similar: 0},
    scores: {workbench: {wape: 0, gross: 0}, similar: {wape: "0", gross: "0"}},
    common: 0, roster: 0, covered: 0,
  })]).batches[0];
  assert.deepEqual(methodOf(zeroGeneral, "workbench").metrics, {
    status: "scored", predictedMwh: "0", comparableUsers: 0, scoredUsers: 0, rosterUsers: 0,
    portfolioWape: "0", userWape: null,
  });
  assert.equal(methodOf(zeroGeneral, "similar").metrics.portfolioWape, "0");

  const zeroResearch = catalogOf([previewRow({validation: {
    through: "2026-12-20", total: 0, common: 0, covered: 0, status: "scored", wape: 0, user_wape: "0.000",
  }})]).batches[0];
  assert.deepEqual(methodOf(zeroResearch, "v4.weekend_state").metrics, {
    status: "scored", predictedMwh: "0", comparableUsers: 0, scoredUsers: 0, rosterUsers: null,
    portfolioWape: "0", userWape: "0.000",
  });

  const partialValidation = catalogOf([previewRow({validation: {
    through: "2026-12-20", total: "10", common: 5, covered: 4, status: "incomplete", wape: null, user_wape: null,
  }})]).batches[0];
  assert.equal(methodOf(partialValidation, "v4.weekend_state").metrics.status, "incomplete");
  assert.equal(methodOf(partialValidation, "v4.weekend_state").metrics.portfolioWape, null);
  assert.equal(methodOf(partialValidation, "v4.weekend_state").metrics.userWape, null);

  // Bad method entries are ignored instead of producing phantom IDs; missing names fall back to the key.
  const sparse = catalogOf([{
    day: "2026-12-25", kind: "daily", primary: false,
    algorithm_ids: {similar: undefined, pool: "", workbench: null, manual: "M_ONLY"},
    research_id: undefined, cutoff: null, frozen_at: null, lead: undefined, validation: undefined,
  }], {});
  assert.equal(sparse.batches[0].methods.length, 1);
  assert.equal(sparse.batches[0].methods[0].key, "manual");
  assert.equal(sparse.batches[0].methods[0].name, "manual");
  assert.equal(sparse.batches[0].cutoff, null);
  assert.equal(sparse.batches[0].frozenAt, null);
  assert.equal(sparse.batches[0].lead, null);
  assert.equal(sparse.batches[0].researchId, null);
  assert.equal(sparse.batches[0].methods[0].metrics.status, "none");

  // Null rows and non-object entries are skipped, not crashed on; null responses become empty catalogs.
  assert.deepEqual(normalizeCatalog(null, scope).batches, []);
  assert.deepEqual(normalizeCatalog({names: null, rows: null}, scope).batches, []);
  const skipped = normalizeCatalog({names: null, rows: [null, undefined, 0, "x", generalRow()]}, scope);
  assert.equal(skipped.batches.length, 1);
  assert.deepEqual(skipped.names, {});
});

test("general workbench and pool cross-links keep the real old pool research_id", () => {
  const normal = catalogOf([generalRow({
    algorithm_ids: {similar: "S", pool: "P_REAL", workbench: "W_REAL"},
    research_id: "P_REAL",
    report_methods: ["similar", "workbench"],
  })]).batches[0];
  assert.equal(normal.researchId, "P_REAL");
  assert.deepEqual(normal.methods.map(m => m.key), ["workbench", "pool", "similar"]);
  const wb = methodOf(normal, "workbench");
  const pool = methodOf(normal, "pool");
  assert.equal(wb.family, "general");
  assert.equal(wb.alternateId, "P_REAL");
  assert.equal(wb.selectable, true);
  assert.equal(wb.recommended, true);
  assert.equal(pool.family, "general");
  assert.equal(pool.selectable, false, "有通用工作台时 pool 是旧稿互查，不作为可选项");
  assert.equal(pool.alternateId, "W_REAL");
  assert.equal(pool.recommended, false);
  assert.equal(defaultMethod(normal).key, "workbench");
  assert.equal(alternateMethodId(normal, {method: "workbench"}), "P_REAL");
  assert.equal(alternateMethodId(normal, {method: "pool"}), "W_REAL");
  assert.equal(alternateMethodId(normal, {method: "similar"}), null);

  const compact = catalogOf([generalRow({algorithm_ids: {similar: "AF_s_1225", workbench: "AF_w_1225"}, research_id: "AF_pool_1225"})]).batches[0];
  assert.equal(compact.researchId, "AF_pool_1225");
  assert.equal(methodOf(compact, "workbench").alternateId, "AF_pool_1225");
  assert.equal(methodOf(compact, "pool"), undefined);
  // The old pool report opened from a compact catalog row still links back to general workbench.
  assert.equal(alternateMethodId(compact, {method: "pool"}), "AF_w_1225");
  assert.equal(alternateMethodId(compact, {method: "workbench"}), "AF_pool_1225");
  assert.equal(alternateMethodId(compact, {method: "pool", source: "v4"}), null);

  const prior = catalogOf([generalRow({kind: "prior", primary: false, lead: 1, research_id: null,
    algorithm_ids: {similar: "S17", pool: "P17"}})]).batches[0];
  assert.equal(prior.researchId, null);
  assert.deepEqual(prior.methods.map(m => m.key), ["pool", "similar"]);
  assert.equal(methodOf(prior, "pool").selectable, true);
  assert.equal(methodOf(prior, "pool").alternateId, null);
  assert.equal(defaultMethod(prior).key, "pool", "原 version() 在无 workbench 时先取 pool");
  assert.equal(alternateMethodId(prior, {method: "pool"}), null, "无工作台的历史批没有可互查的工作台稿");

  // A research row that (hypothetically) carries research_id must not leak it into v4.workbench.
  const research = catalogOf([dayAheadRow({research_id: "GENERAL_POOL_ID"})]).batches[0];
  assert.equal(research.researchId, null);
  assert.equal(methodOf(research, "v4.workbench").alternateId, null);
  assert.equal(methodOf(research, "v4.workbench").family, "research");
});

test("general and research workbench stay distinct and never merge", () => {
  const catalog = catalogOf([
    generalRow({research_id: "POOL_G", algorithm_ids: {workbench: "WB_G", similar: "S_G"}}),
    dayAheadRow({algorithm_ids: {"v4.workbench": "WB_R", "v4.layered": "L_R"}}),
    // A mixed row: both keys coexist and keep separate families/alternates.
    generalRow({day: "2026-12-23", frozen_at: "2026-12-22T10:00:00+08:00", research_id: "POOL_M",
      algorithm_ids: {workbench: "WB_M_G", "v4.workbench": "WB_M_R"}}),
  ]);
  const general = catalog.batches[0];
  const research = catalog.batches[1];
  const mixed = catalog.batches[2];
  assert.equal(methodOf(general, "workbench").family, "general");
  assert.equal(methodOf(research, "v4.workbench").family, "research");
  assert.equal(methodOf(general, "workbench").name, "分时多日加权");
  assert.equal(methodOf(research, "v4.workbench").name, "V1 工作台",
    "name conflicts between general workbench and research v4.workbench resolve per canonical key");
  assert.equal(methodOf(mixed, "workbench").algorithmId, "WB_M_G");
  assert.equal(methodOf(mixed, "v4.workbench").algorithmId, "WB_M_R");
  assert.equal(methodOf(mixed, "workbench").name, "分时多日加权");
  assert.equal(methodOf(mixed, "v4.workbench").name, "V1 工作台");
  assert.equal(methodOf(mixed, "workbench").alternateId, "POOL_M");
  assert.equal(methodOf(mixed, "v4.workbench").alternateId, null);
  assert.equal(alternateMethodId(mixed, {method: "workbench", source: "v4"}), null,
    "V4 的 workbench 报告不能互查到通用 workbench / pool");
  assert.equal(alternateMethodId(mixed, {method: "workbench"}), "POOL_M");
  assert.equal(isMainSchemeReport({method: "weekend_state", source: "v4"}), true);
  assert.equal(isMainSchemeReport({method: "weekend_state"}), true);
  assert.equal(isMainSchemeReport({method: "workbench", source: "v4"}), false);
  assert.equal(isMainSchemeReport({method: "layered", source: "v4"}), false);
});

test("legacy research method aliases normalize inside the research source", () => {
  assert.equal(canonicalMethodKey("weekend_state"), "v4.weekend_state");
  assert.equal(canonicalMethodKey("layered"), "v4.layered");
  assert.equal(canonicalMethodKey("layered_no_state"), "v4.layered_no_state");
  assert.equal(canonicalMethodKey("workbench", true), "v4.workbench");
  assert.equal(canonicalMethodKey("workbench", false), "workbench");
  assert.equal(canonicalMethodKey("v4.priority"), "v4.priority");

  const aliased = catalogOf([previewRow({
    algorithm_ids: {weekend_state: "AF_ws_alias", layered: "AF_layered_alias", workbench: "AF_wb_alias"},
  })]);
  const batch = aliased.batches[0];
  assert.equal(batch.source, "research");
  assert.deepEqual(batch.methods.map(m => m.key), ["v4.weekend_state", "v4.layered", "v4.workbench"]);
  assert.equal(methodOf(batch, "v4.weekend_state").name, "海南分层选日");
  assert.equal(methodOf(batch, "v4.layered").name, "V4 综合分层");
  assert.equal(methodOf(batch, "v4.workbench").name, "V1 工作台");
  assert.equal(findMethod(batch, "weekend_state").algorithmId, "AF_ws_alias");
  assert.equal(findMethod(batch, "layered_no_state"), null);
  assert.equal(defaultMethod(batch).key, "v4.weekend_state");
  assert.equal(defaultMethod(batch, "workbench").key, "v4.workbench");
  assert.equal(defaultMethod(batch, "missing").key, "v4.weekend_state");

  const namedFallback = catalogOf([previewRow({
    algorithm_ids: {workbench: "AF_wb_raw"},
    source: "v4",
  })], {workbench: "分时多日加权", "v4.workbench": "V1 工作台"});
  assert.equal(namedFallback.batches[0].methods[0].key, "v4.workbench");
  assert.equal(namedFallback.batches[0].methods[0].name, "V1 工作台");
  assert.equal(namedFallback.batches[0].methods[0].family, "research");
  assert.equal(namedFallback.batches[0].hasMainScheme, false);
});

test("batch keys are stable per scope/source/time and keep history rows", () => {
  const a = {similar: "S1", workbench: "W1", pool: "P1"};
  const b = {pool: "P1", workbench: "W1", similar: "S1"};
  const first = catalogOf([generalRow({algorithm_ids: a})]);
  const second = catalogOf([generalRow({algorithm_ids: b})]);
  assert.equal(first.batches[0].key, second.batches[0].key, "方法顺序变化不改变批次 key");
  assert.deepEqual(first.batches[0].methods.map(m => m.key), second.batches[0].methods.map(m => m.key),
    "方法顺序不随接口键序漂移");
  assert.equal(catalogOf([generalRow({algorithm_ids: a})]).batches[0].key, first.batches[0].key, "重复归一化 key 稳定");

  // Same time, different source: no collision.
  const sameTime = catalogOf([
    generalRow({day: "2026-12-25", kind: "daily", source: "forward", cutoff: "T", frozen_at: "F", algorithm_ids: {similar: "SHARED_ID"}}),
    dayAheadRow({day: "2026-12-25", kind: "daily", primary: false, cutoff: "T", frozen_at: "F", algorithm_ids: {"v4.layered": "SHARED_ID"}}),
  ]);
  assert.equal(sameTime.batches.length, 2);
  assert.notEqual(sameTime.batches[0].key, sameTime.batches[1].key);
  assert.deepEqual(sameTime.batches.map(b => b.source).sort(), ["general", "research"]);

  // Same time/source/methods but different old pool ID: both retained with unique keys.
  const pools = catalogOf([
    generalRow({research_id: "POOL_A", algorithm_ids: {similar: "SAME", workbench: "WB"}, cutoff: "C_SAME", frozen_at: "F_SAME"}),
    generalRow({research_id: "POOL_B", algorithm_ids: {workbench: "WB", similar: "SAME"}, cutoff: "C_SAME", frozen_at: "F_SAME"}),
  ]);
  assert.equal(pools.batches.length, 2);
  assert.notEqual(pools.batches[0].key, pools.batches[1].key);
  assert.deepEqual(pools.batches.map(b => b.researchId), ["POOL_A", "POOL_B"]);
  // Suffixes attach to the same row even when the server returns the duplicate-key rows in reverse order.
  const poolsReversed = catalogOf([
    generalRow({research_id: "POOL_B", algorithm_ids: {workbench: "WB", similar: "SAME"}, cutoff: "C_SAME", frozen_at: "F_SAME"}),
    generalRow({research_id: "POOL_A", algorithm_ids: {similar: "SAME", workbench: "WB"}, cutoff: "C_SAME", frozen_at: "F_SAME"}),
  ]);
  for (const researchId of ["POOL_A", "POOL_B"]) {
    assert.equal(
      poolsReversed.batches.find(b => b.researchId === researchId).key,
      pools.batches.find(b => b.researchId === researchId).key,
      researchId + " 的 key 不随重复行的返回顺序变化",
    );
  }

  // History rows without any algorithm ID or research ID are kept, not dropped.
  const history = catalogOf([
    {day: "2026-12-17", kind: "prior", primary: false, lead: 1, cutoff: "C1", frozen_at: "F1"},
    {day: "2026-12-17", kind: "prior", primary: false, lead: 1, cutoff: "C2", frozen_at: "F2", algorithm_ids: null, research_id: null},
  ]);
  assert.equal(history.batches.length, 2);
  assert.deepEqual(history.batches.map(b => b.methods.length), [0, 0]);
  assert.notEqual(history.batches[0].key, history.batches[1].key);
  assert.deepEqual(history.batches.map(b => b.label), ["定版前", "定版前"]);
  assert.deepEqual(history.batches.map(b => b.researchId), [null, null]);

  // Different scope identity yields a different key for the same row.
  const otherScope = catalogOf([generalRow({algorithm_ids: a})], names, {market: "guangdong", portfolio: "广东零售"});
  assert.notEqual(otherScope.batches[0].key, first.batches[0].key);
  assert.equal(otherScope.batches[0].market, "guangdong");
});

test("normalization never mutates the response and outputs are frozen", () => {
  const response = {
    names: {...names},
    rows: [
      generalRow({algorithm_ids: {similar: "S", pool: "P", workbench: "W"}, totals: {workbench: "1"}, scores: {workbench: {wape: "2"}}}),
      previewRow(),
      dayAheadRow(),
    ],
  };
  const snapshot = JSON.stringify(response);
  const frozenResponse = structuredClone(response);
  Object.freeze(frozenResponse.names);
  for (const row of frozenResponse.rows) {
    if (row.algorithm_ids) Object.freeze(row.algorithm_ids);
    if (row.scores) for (const s of Object.values(row.scores)) s && Object.freeze(s);
    if (row.totals) Object.freeze(row.totals);
    if (row.validation) Object.freeze(row.validation);
    Object.freeze(row);
  }
  frozenResponse.rows = Object.freeze(frozenResponse.rows);
  Object.freeze(frozenResponse);

  const normalized = normalizeCatalog(frozenResponse, scope);
  assert.equal(JSON.stringify(response), snapshot, "原响应不得被修改");
  assert.ok(Object.isFrozen(normalized));
  assert.ok(Object.isFrozen(normalized.batches));
  assert.ok(Object.isFrozen(normalized.names));
  for (const batch of normalized.batches) {
    assert.ok(Object.isFrozen(batch));
    assert.ok(Object.isFrozen(batch.methods));
    for (const method of batch.methods) {
      assert.ok(Object.isFrozen(method));
      assert.ok(Object.isFrozen(method.metrics));
    }
  }
  assert.deepEqual(normalizeCatalog(response, scope), normalized);
  assert.deepEqual(normalizeCatalog(null, scope).batches, []);
  assert.deepEqual(normalizeCatalog(undefined, scope).batches, []);
});

test("catalog.ts and selection.ts are pure modules without browser or network access", () => {
  for (const file of ["../src/forward/catalog.ts", "../src/forward/selection.ts"]) {
    const source = readFileSync(new URL(file, import.meta.url), "utf8");
    for (const pattern of [/\blocation\b/, /\bwindow\b/, /\bdocument\b/, /\blocalStorage\b/, /\bsessionStorage\b/,
      /\bfetch\s*\(/, /\bXMLHttpRequest\b/, /\bDate\.now\b/, /\bnew\s+Date\b/, /\bhistory\b/]) {
      assert.doesNotMatch(source, pattern, file + " 不应访问 " + pattern);
    }
    assert.doesNotMatch(source, /guangdong|hainan|广东|海南/, file + " 不应按市场名称/代码做业务判断");
  }
});
