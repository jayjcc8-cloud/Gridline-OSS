import assert from "node:assert/strict";
import { test } from "node:test";
import { normalizeCatalog, MAIN_METHOD_KEY } from "../src/forward/catalog.ts";
import { selectBatch } from "../src/forward/selection.ts";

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
const gdScope = {market: "guangdong", portfolio: "广东零售"};
const hnScope = {market: "hainan", portfolio: "海南零售"};

let sequence = 0;
const stamp = () => String(++sequence).padStart(3, "0");

const gRow = ({day, kind = "daily", primary = false, algorithm_ids, research_id, lead, source, cutoff, frozen_at} = {}) => {
  const n = stamp();
  return {
    day, kind, primary,
    lead: lead ?? (kind === "advance" ? 2 : 1),
    cutoff: cutoff ?? `2026-12-24T${n.slice(0, 2)}:${n.slice(2)}:00+08:00`,
    frozen_at: frozen_at ?? `2026-12-24T${n.slice(0, 2)}:${n.slice(2)}:30+08:00`,
    algorithm_ids: algorithm_ids ?? {similar: `S_${n}`, workbench: `W_${n}`},
    research_id: research_id === undefined ? `P_${n}` : research_id,
    ...(source ? {source} : {}),
  };
};

const researchIds = (tag, overrides = {}) => ({
  "v4.workbench": `V4WB_${tag}`,
  "v4.priority": `V4P_${tag}`,
  "v4.priority_site_g": `V4PB_${tag}`,
  "v4.layered": `V4L_${tag}`,
  "v4.layered_no_state": `V4LS_${tag}`,
  ...overrides,
});

const rRow = ({day, kind = "preview", primary = true, lead = 1, algorithm_ids, validation, cutoff, frozen_at, research_id} = {}) => {
  const n = stamp();
  return {
    day, kind, primary, lead,
    cutoff: cutoff ?? `2026-12-24T${n.slice(0, 2)}:${n.slice(2)}:00+08:00`,
    frozen_at: frozen_at ?? `2026-12-24T${n.slice(0, 2)}:${n.slice(2)}:30+08:00`,
    source: "v4",
    algorithm_ids: algorithm_ids ?? {"v4.weekend_state": `WS_${n}`},
    ...(research_id !== undefined ? {research_id} : {}),
    ...(validation !== undefined ? {validation} : {}),
  };
};

const wsRow = (day, overrides = {}) => rRow({
  day,
  algorithm_ids: {"v4.weekend_state": `WS_${day}`},
  validation: {through: "2026-12-20", total: "100", common: 10, covered: null, status: "pending", wape: null, user_wape: null},
  ...overrides,
});

const cat = (rows, scope = gdScope, catalogueNames = names) => normalizeCatalog({names: catalogueNames, rows}, scope);
const pick = (catalog, intent) => selectBatch(catalog, intent);
const summary = s => ({
  status: s.status,
  day: s.batch?.day ?? null,
  source: s.batch?.source ?? null,
  kind: s.batch?.kind ?? null,
  method: s.method?.key ?? null,
  algorithmId: s.algorithmId,
  highlightId: s.highlightId,
  code: s.reason.code,
  fallback: s.reason.methodFallback,
});

// ---------------------------------------------------------------------------
// Sanitised catalog shapes derived from the T0 baseline (public catalog row
// metadata only: dates, kinds, cutoffs, flags, method keys and algorithm IDs;
// no per-customer rows). Values not recorded in T0 are marked fx_ and constructed.

const HN = {
  s1225: "AF_hainan_example_0001",
  w1225: "AF_hainan_example_0002",
  p1225: "AF_hainan_example_0003",
  ws1225: "AF_hainan_example_0004",
  ws1226: "AF_hainan_fx_ws_1226",
  ad1224: {
    "v4.workbench": "AF_hainan_example_0005",
    "v4.priority": "AF_hainan_fx_1224_priority",
    "v4.priority_site_g": "AF_hainan_fx_1224_priority_site_g",
    "v4.layered": "AF_hainan_example_0006",
    "v4.layered_no_state": "AF_hainan_fx_1224_layered_no_state",
  },
  early1226: {
    "v4.workbench": "AF_hainan_fx_1226_early_wb",
    "v4.priority": "AF_hainan_fx_1226_early_priority",
    "v4.priority_site_g": "AF_hainan_fx_1226_early_priority_site_g",
    "v4.layered": "AF_hainan_fx_1226_early_layered",
    "v4.layered_no_state": "AF_hainan_fx_1226_early_layered_no_state",
  },
  daily1225: {
    "v4.workbench": "AF_hainan_fx_1225_daily_wb",
    "v4.priority": "AF_hainan_fx_1225_daily_priority",
    "v4.priority_site_g": "AF_hainan_fx_1225_daily_priority_site_g",
    "v4.layered": "AF_hainan_fx_1225_daily_layered",
    "v4.layered_no_state": "AF_hainan_fx_1225_daily_layered_no_state",
  },
};

const hainanRows = () => [
  {day: "2026-12-26", kind: "advance", primary: false, lead: 2, cutoff: "2026-12-24T09:07:15.000557+08:00",
    frozen_at: "2026-12-24T09:07:22.000498+08:00", algorithm_ids: {similar: "AF_hainan_fx_1226_adv_s", workbench: "AF_hainan_fx_1226_adv_w"},
    research_id: "AF_hainan_fx_1226_adv_pool"},
  {day: "2026-12-25", kind: "daily", primary: true, lead: null, cutoff: "2026-12-24T09:07:28.000703+08:00",
    frozen_at: "2026-12-24T09:07:54.000843+08:00", algorithm_ids: {similar: HN.s1225, workbench: HN.w1225}, research_id: HN.p1225},
  {day: "2026-12-24", kind: "daily", primary: true, lead: null, cutoff: "2026-12-23T16:37:11.000065+08:00",
    frozen_at: "2026-12-23T16:37:39.000149+08:00", algorithm_ids: {similar: "AF_hainan_fx_1224_s", workbench: "AF_hainan_fx_1224_w"},
    research_id: "AF_hainan_fx_1224_pool"},
  {day: "2026-12-26", kind: "daily", primary: false, lead: null, cutoff: "2026-12-24T09:07:02.000343+08:00",
    frozen_at: "2026-12-24T09:07:09.000987+08:00", algorithm_ids: {similar: "AF_hainan_fx_1226_s", workbench: "AF_hainan_fx_1226_w"},
    research_id: "AF_hainan_fx_1226_pool"},
  {day: "2026-12-25", kind: "preview", primary: true, lead: 1, cutoff: "2026-12-24T09:57:36.000053+08:00",
    frozen_at: "2026-12-24T09:57:50.000727+08:00", source: "v4", algorithm_ids: {"v4.weekend_state": HN.ws1225},
    validation: {through: "2026-12-20", total: "5265.745200", common: 395, covered: null, status: "pending", wape: null, user_wape: null}},
  {day: "2026-12-24", kind: "day_ahead", primary: true, lead: 1, cutoff: "2026-12-23T12:00:00+08:00",
    frozen_at: "2026-12-23T12:07:37.000947+08:00", source: "v4", algorithm_ids: {...HN.ad1224}},
  {day: "2026-12-26", kind: "preview", primary: true, lead: 2, cutoff: "2026-12-24T09:57:36.000053+08:00",
    frozen_at: "2026-12-24T09:58:17.000998+08:00", source: "v4", algorithm_ids: {"v4.weekend_state": HN.ws1226},
    validation: {through: "2026-12-20", total: "1100", common: 395, covered: null, status: "pending", wape: null, user_wape: null}},
  {day: "2026-12-26", kind: "preview", primary: false, lead: 2, cutoff: "2026-12-24T09:29:59.000435+08:00",
    frozen_at: "2026-12-24T09:30:06.000494+08:00", source: "v4", algorithm_ids: {...HN.early1226}},
  {day: "2026-12-25", kind: "daily", primary: false, lead: 2, cutoff: "2026-12-23T21:00:00+08:00",
    frozen_at: "2026-12-23T21:24:28.000587+08:00", source: "v4", algorithm_ids: {...HN.daily1225}},
];

const GD = {
  s1225: "AF_guangdong_example_0007",
  p1225: "AF_guangdong_example_0008",
  w1225: "AF_guangdong_example_0009",
  m1225: "AF_guangdong_example_0010",
  w1218: "AF_guangdong_example_0011",
  p1218: "AF_guangdong_example_0012",
};

const guangdongRows = () => [
  {day: "2026-12-26", kind: "advance", primary: false, lead: 2, cutoff: "2026-12-24T09:07:02.000343+08:00",
    frozen_at: "2026-12-24T09:07:09.000987+08:00", algorithm_ids: {similar: "AF_gd_fx_adv_s", workbench: "AF_gd_fx_adv_w", ml: "AF_gd_fx_adv_ml"},
    research_id: "AF_gd_fx_adv_pool"},
  {day: "2026-12-25", kind: "daily", primary: true, lead: null, cutoff: "2026-12-24T02:12:07.000094+08:00",
    frozen_at: "2026-12-24T02:03:37.000147+08:00", algorithm_ids: {similar: GD.s1225, workbench: GD.w1225, ml: GD.m1225},
    research_id: GD.p1225},
  {day: "2026-12-18", kind: "daily", primary: true, lead: 1, cutoff: "2026-12-17T18:09:03.000637+08:00",
    frozen_at: "2026-12-17T18:51:12.000080+08:00", status: "incomplete", through: "2026-12-13", common: 520, roster: 520, covered: 520,
    algorithm_ids: {similar: "AF_gd_fx_1218_s", pool: GD.p1218, workbench: GD.w1218},
    totals: {similar: "6701.837100", pool: "6716.686000", workbench: "6716.606000"},
    scores: {similar: {wape: "3.712476", gross: "100"}, pool: {wape: "3.178453", gross: "86"}, workbench: {wape: "3.181343", gross: "88.072500"}},
    report_methods: ["similar", "workbench"], research_id: GD.p1218},
  {day: "2026-12-17", kind: "prior", primary: false, lead: 1, cutoff: "2026-12-16T09:03:22+08:00",
    frozen_at: "2026-12-16T09:03:31.000171+08:00", algorithm_ids: {similar: "AF_gd_fx_prior_s", pool: "AF_gd_fx_prior_p"}, research_id: null},
];

// ---------------------------------------------------------------------------

test("explicit algorithm ID is exact, keeps the old pool ID for the report and rejects date conflicts", () => {
  const hainan = cat(hainanRows(), hnScope);
  const wb = pick(hainan, {kind: "id", id: HN.w1225});
  assert.deepEqual(summary(wb), {status: "ok", day: "2026-12-25", source: "general", kind: "daily", method: "workbench",
    algorithmId: HN.w1225, highlightId: HN.w1225, code: "exact-id", fallback: false});
  assert.equal(wb.batch.researchId, HN.p1225);
  assert.equal(wb.method.alternateId, HN.p1225);

  // Old pool report ID (research_id): report/export stay on the exact old pool ID, picker highlights general workbench.
  const oldPool = pick(hainan, {kind: "id", id: HN.p1225});
  assert.deepEqual(summary(oldPool), {status: "ok", day: "2026-12-25", source: "general", kind: "daily", method: "workbench",
    algorithmId: HN.p1225, highlightId: HN.w1225, code: "exact-research-id", fallback: false});
  assert.equal(oldPool.method.alternateId, HN.p1225);
  assert.notEqual(oldPool.algorithmId, oldPool.highlightId);

  const ws = pick(hainan, {kind: "id", id: HN.ws1225});
  assert.deepEqual(summary(ws), {status: "ok", day: "2026-12-25", source: "research", kind: "preview", method: "v4.weekend_state",
    algorithmId: HN.ws1225, highlightId: HN.ws1225, code: "exact-id", fallback: false});
  assert.equal(ws.method.metrics.status, "pending");
  assert.equal(ws.method.metrics.comparableUsers, 395);
  assert.equal(ws.method.alternateId, null);
  assert.equal(ws.batch.validationPrimary, false, "主方案展示角色不是采用或验证主批");

  // Explicit research workbench: distinct from the general workbench and no cross-link into research_id.
  const researchWb = pick(hainan, {kind: "id", id: HN.ad1224["v4.workbench"]});
  assert.equal(researchWb.status, "ok");
  assert.equal(researchWb.batch.day, "2026-12-24");
  assert.equal(researchWb.method.key, "v4.workbench");
  assert.equal(researchWb.method.family, "research");
  assert.equal(researchWb.method.alternateId, null);
  assert.equal(researchWb.batch.researchId, null);

  // Explicit ID + day: only that day's catalog is searched; a date conflict stays an error.
  assert.equal(pick(hainan, {kind: "id", id: HN.ad1224["v4.layered"], day: "2026-12-24"}).status, "ok");
  const conflictDay = pick(hainan, {kind: "id", id: HN.ad1224["v4.layered"], day: "2026-12-25"});
  assert.equal(conflictDay.status, "version-missing");
  assert.equal(conflictDay.batch, null);
  assert.equal(conflictDay.algorithmId, null);

  const missing = pick(hainan, {kind: "id", id: "AF_hainan_does_not_exist"});
  assert.equal(missing.status, "version-missing");
  assert.equal(missing.reason.code, "version-missing");
  assert.equal(missing.batch, null);
  assert.equal(missing.method, null);
  assert.equal(missing.algorithmId, null);
  assert.equal(pick(hainan, {kind: "id", id: "AF_hainan_does_not_exist"}).status, "version-missing");
});

test("duplicate algorithm IDs are conflicts, but research_id and its own pool method are one report", () => {
  const withinBatch = cat([rRow({day: "2026-12-24", kind: "day_ahead", algorithm_ids: {
    "v4.workbench": "DUP", "v4.priority": "DUP", "v4.layered": "UNIQUE_LAYERED",
  }})], hnScope);
  const conflict = pick(withinBatch, {kind: "id", id: "DUP"});
  assert.equal(conflict.status, "id-conflict");
  assert.equal(conflict.batch, null);
  assert.equal(conflict.method, null);
  assert.equal(conflict.algorithmId, null);
  assert.equal(conflict.reason.code, "id-conflict");
  assert.equal(pick(withinBatch, {kind: "id", id: "UNIQUE_LAYERED"}).status, "ok");

  const acrossBatches = cat([
    wsRow("2026-12-25", {algorithm_ids: {"v4.weekend_state": "SAME_WS"}}),
    wsRow("2026-12-26", {algorithm_ids: {"v4.weekend_state": "SAME_WS"}}),
  ], hnScope);
  assert.equal(pick(acrossBatches, {kind: "id", id: "SAME_WS"}).status, "id-conflict");
  // The report endpoint takes only an ID. A date cannot disambiguate that request.
  assert.equal(pick(acrossBatches, {kind: "id", id: "SAME_WS", day: "2026-12-25"}).status, "id-conflict");
  assert.equal(pick(acrossBatches, {kind: "latest"}).status, "id-conflict");
  const workbenchCollision = cat([gRow({algorithm_ids: {workbench: "W"}, research_id: "W"})]);
  assert.equal(pick(workbenchCollision, {kind: "id", id: "W"}).status, "id-conflict");

  // A normal general row carries the pool ID both as research_id and as its pool method.
  const general = cat([gRow({kind: "daily", primary: true, day: "2026-12-18",
    algorithm_ids: {similar: "S", pool: "P_REAL", workbench: "W_REAL"}, research_id: "P_REAL"})]);
  const resolved = pick(general, {kind: "id", id: "P_REAL"});
  assert.equal(resolved.status, "ok");
  assert.equal(resolved.method.key, "workbench");
  assert.equal(resolved.algorithmId, "P_REAL");
  assert.equal(resolved.highlightId, "W_REAL");
  assert.equal(resolved.reason.code, "exact-research-id");

  // The same ID reused by a different method is a real duplicate.
  const clashing = cat([gRow({kind: "daily", primary: true,
    algorithm_ids: {similar: "P_REAL", workbench: "W_REAL"}, research_id: "P_REAL"})]);
  assert.equal(pick(clashing, {kind: "id", id: "P_REAL"}).status, "id-conflict");
});

test("empty catalog, empty day, missing original source and unreadable history are distinct outcomes", () => {
  const empty = cat([]);
  for (const intent of [{kind: "latest"}, {kind: "latest", day: "2026-12-25"}, {kind: "day", day: "2026-12-25"}, {kind: "id", id: "X"}]) {
    const s = pick(empty, intent);
    assert.equal(s.status, "empty-catalog", JSON.stringify(intent));
    assert.equal(s.batch, null);
    assert.equal(s.algorithmId, null);
    assert.equal(s.reason.code, "empty-catalog");
  }

  const unreadable = cat([{day: "2026-12-25", kind: "prior", primary: false, lead: 1, cutoff: "C", frozen_at: "F", algorithm_ids: {}, research_id: null}]);
  assert.equal(pick(unreadable, {kind: "latest"}).status, "empty-catalog");
  assert.equal(pick(unreadable, {kind: "day", day: "2026-12-25"}).status, "empty-catalog");
  assert.equal(pick(unreadable, {kind: "latest", day: "2026-12-20"}).status, "empty-catalog");
  assert.equal(pick(unreadable, {kind: "id", id: "X"}).status, "version-missing");

  const oneDay = cat([gRow({day: "2026-12-25", kind: "daily", primary: true})]);
  for (const intent of [{kind: "latest", day: "2026-12-20"}, {kind: "day", day: "2026-12-20"}]) {
    const s = pick(oneDay, intent);
    assert.equal(s.status, "day-empty", JSON.stringify(intent));
    assert.equal(s.reason.code, "day-empty");
    assert.equal(s.batch, null);
    assert.equal(s.algorithmId, null);
  }
  // A day without any rows is day-empty even when a source is also requested.
  assert.equal(pick(oneDay, {kind: "day", day: "2026-12-20", source: "research"}).status, "day-empty");
  // On the day that exists, the missing original source is a separate state and never silently falls back.
  const missingSource = pick(oneDay, {kind: "day", day: "2026-12-25", source: "research", method: "v4.layered"});
  assert.equal(missingSource.status, "source-missing");
  assert.equal(missingSource.reason.code, "source-missing");
  assert.equal(missingSource.reason.methodFallback, false, "来源缺失是错误态，不是批内方法回退");
  assert.match(missingSource.reason.text, /没有批次/);
  assert.equal(missingSource.batch, null);
  assert.equal(missingSource.algorithmId, null);
  const latestMissingSource = pick(oneDay, {kind: "latest", source: "research"});
  assert.equal(latestMissingSource.status, "source-missing");
  assert.equal(latestMissingSource.reason.methodFallback, false);

  const researchOnly = cat([wsRow("2026-12-25")], hnScope);
  assert.equal(pick(researchOnly, {kind: "latest", source: "general"}).status, "source-missing");
  assert.equal(pick(researchOnly, {kind: "latest", source: "research"}).status, "ok");

  const hainan = cat(hainanRows(), hnScope);
  assert.equal(pick(hainan, {kind: "latest", source: "research", day: "2026-12-24"}).status, "ok");
  assert.equal(pick(hainan, {kind: "latest", source: "general", day: "2026-12-27"}).status, "day-empty");
});

test("algorithm=latest without a date follows the four tiers and keeps interface order", () => {
  // Tier 1 beats an earlier general primary.
  const mainWins = cat([
    gRow({day: "2026-12-24", kind: "daily", primary: true, algorithm_ids: {similar: "G_S", workbench: "G_W"}}),
    wsRow("2026-12-25", {primary: true, algorithm_ids: {"v4.weekend_state": "WS_25"}}),
    gRow({day: "2026-12-25", kind: "daily", primary: true, algorithm_ids: {similar: "G2_S", workbench: "G2_W"}}),
  ], hnScope);
  assert.deepEqual(summary(pick(mainWins, {kind: "latest"})), {
    status: "ok", day: "2026-12-25", source: "research", kind: "preview", method: "v4.weekend_state",
    algorithmId: "WS_25", highlightId: "WS_25", code: "latest-research-main-primary", fallback: false,
  });
  // Same tier preserves interface order.
  const order = cat([
    wsRow("2026-12-26", {primary: true, algorithm_ids: {"v4.weekend_state": "WS_26"}}),
    wsRow("2026-12-25", {primary: true, algorithm_ids: {"v4.weekend_state": "WS_25"}}),
  ], hnScope);
  assert.equal(pick(order, {kind: "latest"}).algorithmId, "WS_26");

  // Tier 2: general primary when no research main primary exists, even before an earlier research primary.
  const generalTier = cat([
    wsRow("2026-12-26", {primary: false, algorithm_ids: {"v4.weekend_state": "WS_NONPRIMARY"}}),
    gRow({day: "2026-12-24", kind: "daily", primary: true, algorithm_ids: {similar: "G_S", workbench: "G_W"}}),
    rRow({day: "2026-12-25", kind: "day_ahead", primary: true, algorithm_ids: researchIds("AD25")}),
  ], hnScope);
  assert.deepEqual(summary(pick(generalTier, {kind: "latest"})), {
    status: "ok", day: "2026-12-24", source: "general", kind: "daily", method: "workbench",
    algorithmId: "G_W", highlightId: "G_W", code: "latest-general-primary", fallback: false,
  });

  // Same tier (general primary) keeps interface order.
  const twoGeneral = cat([
    gRow({day: "2026-12-24", kind: "daily", primary: true, algorithm_ids: {similar: "A_S", workbench: "A_W"}}),
    gRow({day: "2026-12-23", kind: "daily", primary: true, algorithm_ids: {similar: "B_S", workbench: "B_W"}}),
  ], hnScope);
  assert.equal(pick(twoGeneral, {kind: "latest"}).algorithmId, "A_W");

  // Tier 3: other research primary (no main scheme) beats non-primary general batches and non-primary research.
  const researchTier = cat([
    gRow({day: "2026-12-25", kind: "daily", primary: false, algorithm_ids: {similar: "G_S", workbench: "G_W"}}),
    rRow({day: "2026-12-24", kind: "day_ahead", primary: true, algorithm_ids: researchIds("AD")}),
    rRow({day: "2026-12-25", kind: "daily", primary: false, algorithm_ids: {"v4.weekend_state": "WS_EARLY"}}),
  ], hnScope);
  assert.deepEqual(summary(pick(researchTier, {kind: "latest"})), {
    status: "ok", day: "2026-12-24", source: "research", kind: "day_ahead", method: "v4.layered",
    algorithmId: "V4L_AD", highlightId: "V4L_AD", code: "latest-research-primary", fallback: false,
  });

  // Tier 4: first readable batch in interface order.
  const firstReadable = cat([
    rRow({day: "2026-12-25", kind: "daily", primary: false, algorithm_ids: researchIds("FIRST")}),
    gRow({day: "2026-12-26", kind: "daily", primary: false, algorithm_ids: {similar: "G_S", workbench: "G_W"}}),
  ], hnScope);
  assert.deepEqual(summary(pick(firstReadable, {kind: "latest"})), {
    status: "ok", day: "2026-12-25", source: "research", kind: "daily", method: "v4.layered",
    algorithmId: "V4L_FIRST", highlightId: "V4L_FIRST", code: "latest-first-readable", fallback: false,
  });
  const reversed = cat([
    gRow({day: "2026-12-26", kind: "daily", primary: false, algorithm_ids: {similar: "G_S", workbench: "G_W"}}),
    rRow({day: "2026-12-25", kind: "daily", primary: false, algorithm_ids: researchIds("FIRST")}),
  ], hnScope);
  assert.deepEqual(summary(pick(reversed, {kind: "latest"})), {
    status: "ok", day: "2026-12-26", source: "general", kind: "daily", method: "workbench",
    algorithmId: "G_W", highlightId: "G_W", code: "latest-first-readable", fallback: false,
  });
});

test("algorithm=latest with a date only matches that day, then applies the same tiers", () => {
  const hainan = cat(hainanRows(), hnScope);
  const day25 = pick(hainan, {kind: "latest", day: "2026-12-25"});
  assert.equal(day25.batch.day, "2026-12-25");
  assert.equal(day25.batch.source, "research");
  assert.equal(day25.method.key, "v4.weekend_state");
  assert.equal(day25.algorithmId, HN.ws1225);

  // 2026-12-24: research day_ahead primary exists but has no main scheme, so general primary wins.
  const day24 = pick(hainan, {kind: "latest", day: "2026-12-24"});
  assert.equal(day24.batch.day, "2026-12-24");
  assert.equal(day24.batch.source, "general");
  assert.equal(day24.method.key, "workbench");
  assert.equal(day24.algorithmId, "AF_hainan_fx_1224_w");

  // Legacy v4=latest / v4-latest intent: restricted to the research family.
  const legacyNoDay = pick(hainan, {kind: "latest", source: "research"});
  assert.equal(legacyNoDay.batch.source, "research");
  assert.equal(legacyNoDay.batch.day, "2026-12-25");
  assert.equal(legacyNoDay.method.key, "v4.weekend_state");
  assert.equal(legacyNoDay.algorithmId, HN.ws1225);

  const legacyDay26 = pick(hainan, {kind: "latest", source: "research", day: "2026-12-26"});
  assert.equal(legacyDay26.batch.source, "research");
  assert.equal(legacyDay26.batch.day, "2026-12-26");
  assert.equal(legacyDay26.algorithmId, HN.ws1226);

  // 2026-12-24 research-only: primary layered day_ahead (old v4Default primary snapshot), default version() -> layered.
  const legacyDay24 = pick(hainan, {kind: "latest", source: "research", day: "2026-12-24"});
  assert.equal(legacyDay24.batch.source, "research");
  assert.equal(legacyDay24.batch.kind, "day_ahead");
  assert.equal(legacyDay24.method.key, "v4.layered");
  assert.equal(legacyDay24.algorithmId, HN.ad1224["v4.layered"]);
  assert.equal(legacyDay24.reason.code, "latest-research-primary");

  // Legacy research latest never falls back to general batches.
  assert.equal(pick(hainan, {kind: "latest", source: "research", day: "2026-12-20"}).status, "day-empty");
  const gdOnly = cat(guangdongRows());
  assert.equal(pick(gdOnly, {kind: "latest", source: "research"}).status, "source-missing");
});

test("same-day default: main-scheme recommended batch, then same-day batch with the method, then first recommended/readable", () => {
  const hainan = cat(hainanRows(), hnScope);

  // No method preference: main-scheme recommended research preview wins over general batch that day.
  const main = pick(hainan, {kind: "day", day: "2026-12-26"});
  assert.deepEqual(summary(main), {status: "ok", day: "2026-12-26", source: "research", kind: "preview", method: "v4.weekend_state",
    algorithmId: HN.ws1226, highlightId: HN.ws1226, code: "same-day-main-primary", fallback: false});

  // General source stays general and picks its recommended batch.
  const general = pick(hainan, {kind: "day", day: "2026-12-25", source: "general"});
  assert.deepEqual(summary(general), {status: "ok", day: "2026-12-25", source: "general", kind: "daily", method: "workbench",
    algorithmId: HN.w1225, highlightId: HN.w1225, code: "same-day-recommended", fallback: false});

  // Keeping v4.layered_no_state across days: on 2026-12-26 the main preview exists but lacks the method,
  // so the other same-day research batch that has it is chosen.
  const keep26 = pick(hainan, {kind: "day", day: "2026-12-26", source: "research", method: "v4.layered_no_state"});
  assert.deepEqual(summary(keep26), {status: "ok", day: "2026-12-26", source: "research", kind: "preview", method: "v4.layered_no_state",
    algorithmId: HN.early1226["v4.layered_no_state"], highlightId: HN.early1226["v4.layered_no_state"],
    code: "same-day-method-batch", fallback: false});

  // Same on 2026-12-25: a non-primary research snapshot keeps the selected method instead of falling back to main.
  const keep25 = pick(hainan, {kind: "day", day: "2026-12-25", source: "research", method: "v4.layered_no_state"});
  assert.equal(keep25.status, "ok");
  assert.equal(keep25.batch.day, "2026-12-25");
  assert.equal(keep25.batch.source, "research");
  assert.equal(keep25.batch.primary, false);
  assert.equal(keep25.method.key, "v4.layered_no_state");
  assert.equal(keep25.algorithmId, HN.daily1225["v4.layered_no_state"]);
  assert.equal(keep25.reason.code, "same-day-method-batch");
  assert.equal(keep25.reason.methodFallback, false);

  // Main method stays main when present.
  const keepMain = pick(hainan, {kind: "day", day: "2026-12-25", source: "research", method: "v4.weekend_state"});
  assert.equal(keepMain.method.key, "v4.weekend_state");
  assert.equal(keepMain.algorithmId, HN.ws1225);
  assert.equal(keepMain.reason.code, "same-day-main-primary");

  // Switch to a day whose research catalog has only the layered day_ahead batch:
  // same method is preserved when present...
  const layered24 = pick(hainan, {kind: "day", day: "2026-12-24", source: "research", method: "v4.layered"});
  assert.equal(layered24.status, "ok");
  assert.equal(layered24.batch.source, "research");
  assert.equal(layered24.batch.kind, "day_ahead");
  assert.equal(layered24.method.key, "v4.layered");
  assert.equal(layered24.algorithmId, HN.ad1224["v4.layered"]);
  assert.equal(layered24.reason.code, "same-day-method-batch");
  assert.equal(layered24.reason.methodFallback, false);

  // ...and a missing method falls back inside that same source with an explicit fallback flag.
  const missing24 = pick(hainan, {kind: "day", day: "2026-12-24", source: "research", method: "v4.weekend_state"});
  assert.equal(missing24.status, "ok");
  assert.equal(missing24.batch.source, "research");
  assert.equal(missing24.batch.day, "2026-12-24");
  assert.equal(missing24.method.key, "v4.layered");
  assert.equal(missing24.algorithmId, HN.ad1224["v4.layered"]);
  assert.equal(missing24.reason.code, "same-day-recommended");
  assert.equal(missing24.reason.methodFallback, true);
  assert.match(missing24.reason.text, /回退/);
});

test("same-day default keeps a preferred method in another batch, prefers recommended methods, and respects source", () => {
  const manualBatch = gRow({day: "2026-12-25", kind: "manual", primary: false, algorithm_ids: {
    similar: "M_S", pool: "M_P", workbench: "M_W", manual: "M_MANUAL",
  }, research_id: "M_P", source: "forward"});
  const primaryDaily = gRow({day: "2026-12-25", kind: "daily", primary: true, algorithm_ids: {similar: "P_S", workbench: "P_W"}, research_id: "P_P"});
  const catalog = cat([primaryDaily, manualBatch, wsRow("2026-12-25", {primary: true, algorithm_ids: {"v4.weekend_state": "WS"}})], hnScope);

  // Tier 1 main exists but lacks "manual"; another same-day batch contains it -> that batch is chosen.
  const manual = pick(catalog, {kind: "day", day: "2026-12-25", source: "general", method: "manual"});
  assert.equal(manual.status, "ok");
  assert.equal(manual.batch.primary, false);
  assert.equal(manual.method.key, "manual");
  assert.equal(manual.algorithmId, "M_MANUAL");
  assert.equal(manual.reason.code, "same-day-method-batch");
  assert.equal(manual.reason.methodFallback, false);

  // Without "manual" available anywhere in the source: fall back to a same-source recommended method.
  const noManual = cat([primaryDaily, wsRow("2026-12-25", {primary: true, algorithm_ids: {"v4.weekend_state": "WS"}})], hnScope);
  const fallback = pick(noManual, {kind: "day", day: "2026-12-25", source: "general", method: "manual"});
  assert.equal(fallback.status, "ok");
  assert.equal(fallback.batch.source, "general");
  assert.equal(fallback.method.key, "workbench");
  assert.equal(fallback.algorithmId, "P_W");
  assert.equal(fallback.reason.code, "same-day-recommended-method");
  assert.equal(fallback.reason.methodFallback, true);

  // Research source: missing preferred method falls back to the main scheme if some batch carries it.
  const researchFallback = cat([
    gRow({day: "2026-12-25", kind: "daily", primary: true, algorithm_ids: {similar: "G_S", workbench: "G_W"}}),
    rRow({day: "2026-12-25", kind: "daily", primary: false, algorithm_ids: {"v4.weekend_state": "WS_EARLY", "v4.layered": "L_EARLY"}}),
  ], hnScope);
  const fb = pick(researchFallback, {kind: "day", day: "2026-12-25", source: "research", method: "v4.priority"});
  assert.equal(fb.status, "ok");
  assert.equal(fb.batch.source, "research");
  assert.equal(fb.method.key, "v4.weekend_state");
  assert.equal(fb.algorithmId, "WS_EARLY");
  assert.equal(fb.reason.code, "same-day-recommended-method");
  assert.equal(fb.reason.methodFallback, true);

  // Without tier 1 or a method match: first recommended batch in interface order, then first readable.
  const firstRecommended = cat([
    gRow({day: "2026-12-25", kind: "daily", primary: false, algorithm_ids: {similar: "N_S", workbench: "N_W"}}),
    gRow({day: "2026-12-25", kind: "daily", primary: true, algorithm_ids: {similar: "R1_S", workbench: "R1_W"}}),
    gRow({day: "2026-12-25", kind: "daily", primary: true, algorithm_ids: {similar: "R2_S", workbench: "R2_W"}}),
  ], hnScope);
  const recommended = pick(firstRecommended, {kind: "day", day: "2026-12-25"});
  assert.equal(recommended.batch.primary, true);
  assert.equal(recommended.method.key, "workbench");
  assert.equal(recommended.algorithmId, "R1_W");
  assert.equal(recommended.reason.code, "same-day-recommended");

  const allSecondary = cat([
    rRow({day: "2026-12-25", kind: "daily", primary: false, algorithm_ids: {...researchIds("X"), "v4.layered": "L_FIRST"}}),
    gRow({day: "2026-12-25", kind: "daily", primary: false, algorithm_ids: {similar: "G_S", workbench: "G_W"}}),
  ], hnScope);
  const first = pick(allSecondary, {kind: "day", day: "2026-12-25"});
  assert.equal(first.batch.source, "research");
  assert.equal(first.method.key, "v4.layered");
  assert.equal(first.algorithmId, "L_FIRST");
  assert.equal(first.reason.code, "same-day-first-readable");

  // Source restriction: switching day from general never picks the research main batch, and vice versa.
  const mixed = cat([
    gRow({day: "2026-12-26", kind: "daily", primary: true, algorithm_ids: {similar: "G26_S", workbench: "G26_W"}}),
    wsRow("2026-12-25", {primary: true, algorithm_ids: {"v4.weekend_state": "WS25"}}),
  ], hnScope);
  const generalOnly = pick(mixed, {kind: "day", day: "2026-12-25", source: "general", method: "workbench"});
  assert.equal(generalOnly.status, "source-missing");
  assert.equal(generalOnly.batch, null);
  assert.equal(pick(mixed, {kind: "day", day: "2026-12-26", source: "research", method: "v4.weekend_state"}).status, "source-missing");
  assert.equal(pick(mixed, {kind: "day", day: "2026-12-25", source: "research", method: "v4.weekend_state"}).algorithmId, "WS25");
  assert.equal(pick(mixed, {kind: "day", day: "2026-12-26", source: "general", method: "workbench"}).algorithmId, "G26_W");
});

test("a manually picked batch stays on that batch and only falls back inside it", () => {
  const gd = cat(guangdongRows());
  const advance = gd.batches.find(b => b.day === "2026-12-26" && b.kind === "advance");
  assert.ok(advance);

  const stay = pick(gd, {kind: "batch", batchKey: advance.key, method: "workbench"});
  assert.equal(stay.status, "ok");
  assert.equal(stay.batch.key, advance.key);
  assert.equal(stay.batch.day, "2026-12-26");
  assert.equal(stay.batch.primary, false, "手选旧批不被默认主批抢回");
  assert.equal(stay.method.key, "workbench");
  assert.equal(stay.algorithmId, "AF_gd_fx_adv_w");
  assert.equal(stay.reason.code, "manual-batch");
  assert.equal(stay.reason.methodFallback, false);

  const missingMethod = pick(gd, {kind: "batch", batchKey: advance.key, method: "v4.layered"});
  assert.equal(missingMethod.status, "ok");
  assert.equal(missingMethod.batch.key, advance.key);
  assert.equal(missingMethod.method.key, "workbench");
  assert.equal(missingMethod.algorithmId, "AF_gd_fx_adv_w");
  assert.equal(missingMethod.reason.code, "manual-batch");
  assert.equal(missingMethod.reason.methodFallback, true);
  assert.match(missingMethod.reason.text, /回退/);

  const badBatch = pick(gd, {kind: "batch", batchKey: "not-a-real-key"});
  assert.equal(badBatch.status, "batch-missing");
  assert.equal(badBatch.reason.code, "batch-missing");
  assert.equal(badBatch.batch, null);

  // A fresh normalisation with the same rows in a different order keeps the same keys for manual picks.
  const reordered = cat([...guangdongRows()].reverse());
  const reorderedAdvance = reordered.batches.find(b => b.day === "2026-12-26" && b.kind === "advance");
  assert.equal(reorderedAdvance.key, advance.key);
  const stillThere = pick(reordered, {kind: "batch", batchKey: advance.key, method: "workbench"});
  assert.equal(stillThere.status, "ok");
  assert.equal(stillThere.algorithmId, "AF_gd_fx_adv_w");
  assert.equal(stillThere.batch.key, advance.key);

  const unreadable = cat([{day: "2026-12-25", kind: "prior", primary: false, lead: 1, cutoff: "C", frozen_at: "F", algorithm_ids: {}, research_id: null}]);
  assert.equal(pick(unreadable, {kind: "batch", batchKey: unreadable.batches[0].key}).status, "version-missing");

  // Same-day batch picker flow for Hainan: choosing the non-primary snapshot stays there.
  const hainan = cat(hainanRows(), hnScope);
  const snapshot = hainan.batches.find(b => b.day === "2026-12-26" && b.kind === "preview" && !b.primary);
  const picked = pick(hainan, {kind: "batch", batchKey: snapshot.key, method: "v4.layered_no_state"});
  assert.equal(picked.batch.key, snapshot.key);
  assert.equal(picked.algorithmId, HN.early1226["v4.layered_no_state"]);
  assert.equal(picked.method.key, "v4.layered_no_state");
});

test("empty-method rows are never selected as readable batches, and duplicate-key rows keep stable keys", () => {
  const emptyPrimary = {day: "2026-12-25", kind: "daily", primary: true, lead: 1, cutoff: "C_EMPTY", frozen_at: "F_EMPTY",
    algorithm_ids: {}, research_id: null};
  const readableSecondary = gRow({day: "2026-12-25", kind: "daily", primary: false, algorithm_ids: {similar: "S_READ", workbench: "W_READ"}});
  const withEmpty = cat([emptyPrimary, readableSecondary], hnScope);
  assert.equal(withEmpty.batches.length, 2);
  assert.equal(withEmpty.batches[0].methods.length, 0);
  const latest = pick(withEmpty, {kind: "latest"});
  assert.equal(latest.status, "ok");
  assert.equal(latest.batch.primary, false, "空方法批即使 primary 也不作为可读批");
  assert.equal(latest.algorithmId, "W_READ");
  assert.equal(latest.batch.validationPrimary, false);
  const day = pick(withEmpty, {kind: "day", day: "2026-12-25"});
  assert.equal(day.status, "ok");
  assert.equal(day.algorithmId, "W_READ");
  assert.equal(pick(withEmpty, {kind: "batch", batchKey: withEmpty.batches[0].key}).status, "version-missing");

  // Two rows that share every key-tuple component but differ in pool ID get deterministic suffixes.
  const sameTuple = [
    gRow({day: "2026-12-25", kind: "daily", primary: true, algorithm_ids: {similar: "SAME", workbench: "WB"}, research_id: "POOL_A", cutoff: "C", frozen_at: "F"}),
    gRow({day: "2026-12-25", kind: "daily", primary: true, algorithm_ids: {similar: "SAME", workbench: "WB"}, research_id: "POOL_B", cutoff: "C", frozen_at: "F"}),
  ];
  const forward = cat(sameTuple, hnScope);
  const backward = cat([...sameTuple].reverse(), hnScope);
  assert.notEqual(forward.batches[0].key, forward.batches[1].key);
  for (const pool of ["POOL_A", "POOL_B"]) {
    const a = forward.batches.find(b => b.researchId === pool);
    const b = backward.batches.find(b => b.researchId === pool);
    assert.equal(a.key, b.key, pool + " 的 key 不随返回顺序变化");
    const picked = pick(backward, {kind: "batch", batchKey: a.key});
    assert.equal(picked.status, "id-conflict", "批次键不能消除正文 ID 冲突");
    assert.equal(pick(backward, {kind: "id", id: pool}).batch.key, a.key);
  }
});

test("non-selectable pool highlights general workbench while the report ID stays the old pool ID", () => {
  const withWorkbench = cat([gRow({
    day: "2026-12-25", kind: "daily", primary: true,
    algorithm_ids: {similar: "S", pool: "P_REAL", workbench: "W_REAL"}, research_id: "P_REAL",
    report_methods: ["similar", "workbench"],
  })], hnScope);
  const batch = withWorkbench.batches[0];
  assert.equal(batch.methods.find(m => m.key === "pool").selectable, false);

  const viaMethod = pick(withWorkbench, {kind: "day", day: "2026-12-25", method: "pool"});
  assert.equal(viaMethod.status, "ok");
  assert.equal(viaMethod.method.key, "pool");
  assert.equal(viaMethod.algorithmId, "P_REAL", "正文/导出仍是精确的旧 pool 稿");
  assert.equal(viaMethod.highlightId, "W_REAL", "下拉高亮真实的工作台版本");
  assert.equal(viaMethod.reason.methodFallback, false);

  const viaPoolId = pick(withWorkbench, {kind: "id", id: "P_REAL"});
  assert.equal(viaPoolId.status, "ok");
  assert.equal(viaPoolId.algorithmId, "P_REAL");
  assert.equal(viaPoolId.highlightId, "W_REAL");

  // Even without research_id, a non-selectable pool method opens its exact ID and highlights workbench.
  const noResearchId = cat([gRow({
    day: "2026-12-25", kind: "daily", primary: true,
    algorithm_ids: {similar: "S", pool: "P_ONLY", workbench: "W_ONLY"}, research_id: null,
  })], hnScope);
  const poolOnly = pick(noResearchId, {kind: "id", id: "P_ONLY"});
  assert.equal(poolOnly.status, "ok");
  assert.equal(poolOnly.method.key, "pool");
  assert.equal(poolOnly.algorithmId, "P_ONLY");
  assert.equal(poolOnly.highlightId, "W_ONLY");
});

test("a research batch carrying both main scheme and layered keeps the main default and layered reachable", () => {
  const catalog = cat([rRow({
    day: "2026-12-25", kind: "preview", primary: true,
    algorithm_ids: {"v4.weekend_state": "WS_BOTH", "v4.layered": "L_BOTH"},
    validation: {through: "2026-12-20", total: "10", common: 3, covered: 2, status: "scored", wape: "1.1", user_wape: "2.2"},
  })], hnScope);
  const batch = catalog.batches[0];
  assert.deepEqual(batch.methods.map(m => m.key), ["v4.weekend_state", "v4.layered"]);
  const main = pick(catalog, {kind: "latest"});
  assert.equal(main.method.key, "v4.weekend_state");
  assert.equal(main.algorithmId, "WS_BOTH");
  assert.equal(main.method.metrics.status, "scored");
  const layered = pick(catalog, {kind: "id", id: "L_BOTH"});
  assert.equal(layered.status, "ok");
  assert.equal(layered.method.key, "v4.layered");
  assert.equal(layered.algorithmId, "L_BOTH");
  assert.equal(layered.method.metrics.status, "none", "同批 layered 不借用主方案 validation");
  assert.equal(layered.method.metrics.userWape, null);
  assert.ok(Object.isFrozen(main));
  assert.ok(Object.isFrozen(main.reason));
});

test("selection never depends on market codes or names, only on the normalized data", () => {
  const rows = [...hainanRows(), ...guangdongRows()];
  const renamedScope = {market: "trial_region", portfolio: "测试盘"};
  const original = cat(rows, hnScope);
  const renamed = cat(rows, renamedScope);
  assert.notEqual(original.batches[0].key, renamed.batches[0].key, "范围身份仍是批次 key 的一部分");
  assert.equal(original.batches[0].market, "hainan");
  assert.equal(renamed.batches[0].market, "trial_region");

  const intents = [
    {kind: "latest"},
    {kind: "latest", day: "2026-12-25"},
    {kind: "latest", day: "2026-12-24"},
    {kind: "latest", source: "research"},
    {kind: "latest", source: "general"},
    {kind: "day", day: "2026-12-26", source: "research", method: "v4.layered_no_state"},
    {kind: "day", day: "2026-12-25", source: "general", method: "workbench"},
    {kind: "day", day: "2026-12-24", source: "research", method: "v4.weekend_state"},
    {kind: "id", id: HN.p1225},
    {kind: "id", id: GD.p1225},
    {kind: "id", id: GD.w1218},
    {kind: "id", id: "missing"},
    {kind: "day", day: "2026-12-20", source: "research"},
  ];
  for (const intent of intents) {
    const a = pick(original, intent);
    const b = pick(renamed, intent);
    assert.deepEqual(summary(a), summary(b), JSON.stringify(intent));
    if (a.batch && b.batch) {
      assert.deepEqual({...a.method, metrics: undefined}, {...b.method, metrics: undefined});
    }
  }
});

test("both general and research workbench in one batch stay reachable and same-time sources keep distinct keys", () => {
  const mixed = cat([{
    day: "2026-12-25", kind: "daily", primary: true, source: "forward", lead: 1,
    cutoff: "2026-12-24T10:00:00+08:00", frozen_at: "2026-12-24T10:05:00+08:00",
    algorithm_ids: {workbench: "WB_G", "v4.workbench": "WB_V4", similar: "S_G"}, research_id: "POOL_G",
  }], hnScope);
  const batch = mixed.batches[0];
  assert.deepEqual(batch.methods.map(m => [m.key, m.family]), [
    ["workbench", "general"], ["similar", "general"], ["v4.workbench", "research"],
  ]);
  const latest = pick(mixed, {kind: "latest"});
  assert.equal(latest.method.key, "workbench");
  assert.equal(latest.method.family, "general");
  assert.equal(latest.algorithmId, "WB_G");
  assert.equal(latest.method.alternateId, "POOL_G");

  const research = pick(mixed, {kind: "id", id: "WB_V4"});
  assert.equal(research.status, "ok");
  assert.deepEqual([research.method.key, research.method.family, research.method.alternateId],
    ["v4.workbench", "research", null]);
  assert.equal(research.algorithmId, "WB_V4");
  assert.equal(research.highlightId, "WB_V4");

  const pool = pick(mixed, {kind: "id", id: "POOL_G"});
  assert.equal(pool.status, "ok");
  assert.equal(pool.method.key, "workbench");
  assert.equal(pool.algorithmId, "POOL_G");
  assert.equal(pool.highlightId, "WB_G");

  // Same timestamp, same method ID, different sources: distinct row keys cannot resolve the shared report ID.
  const sameTime = cat([
    {day: "2026-12-25", kind: "daily", primary: true, source: "forward", cutoff: "C", frozen_at: "F",
      algorithm_ids: {similar: "SHARED"}, research_id: "GP"},
    {day: "2026-12-25", kind: "daily", primary: true, source: "v4", cutoff: "C", frozen_at: "F",
      algorithm_ids: {"v4.layered": "SHARED"}},
  ], hnScope);
  assert.equal(sameTime.batches.length, 2);
  assert.notEqual(sameTime.batches[0].key, sameTime.batches[1].key);
  assert.equal(pick(sameTime, {kind: "id", id: "SHARED"}).status, "id-conflict");
  const byKey = pick(sameTime, {kind: "batch", batchKey: sameTime.batches[1].key});
  assert.equal(byKey.status, "id-conflict");
  assert.equal(byKey.algorithmId, null);
  assert.equal(pick(sameTime, {kind: "id", id: "GP"}).batch.source, "general");
});

test("preferred workbench methods never cross between general and research sources", () => {
  const researchOnly = cat([rRow({day: "2026-12-24", kind: "day_ahead", primary: true, algorithm_ids: researchIds("R")})], hnScope);
  const researchFallback = pick(researchOnly, {kind: "day", day: "2026-12-24", method: "workbench"});
  assert.equal(researchFallback.status, "ok");
  assert.equal(researchFallback.method.key, "v4.layered");
  assert.notEqual(researchFallback.method.key, "v4.workbench", "通用 workbench 偏好不能匹配研究 v4.workbench");
  assert.equal(researchFallback.reason.methodFallback, true);
  assert.equal(researchFallback.reason.code, "same-day-recommended");

  const researchExact = pick(researchOnly, {kind: "day", day: "2026-12-24", method: "v4.workbench"});
  assert.equal(researchExact.method.key, "v4.workbench");
  assert.equal(researchExact.reason.code, "same-day-method-batch");
  assert.equal(researchExact.reason.methodFallback, false);
  assert.equal(researchExact.method.alternateId, null);

  const generalOnly = cat([gRow({day: "2026-12-24", kind: "daily", primary: true, algorithm_ids: {similar: "S", workbench: "W"}})], hnScope);
  const generalExact = pick(generalOnly, {kind: "day", day: "2026-12-24", method: "workbench"});
  assert.equal(generalExact.method.key, "workbench");
  assert.equal(generalExact.reason.methodFallback, false);
  const wrongFamily = pick(generalOnly, {kind: "day", day: "2026-12-24", method: "v4.workbench"});
  assert.equal(wrongFamily.status, "ok");
  assert.equal(wrongFamily.method.key, "workbench");
  assert.equal(wrongFamily.reason.methodFallback, true);
  assert.equal(wrongFamily.reason.code, "same-day-recommended-method");

  // Legacy unprefixed research aliases (report method names) still resolve inside the research source.
  const alias = pick(researchOnly, {kind: "day", day: "2026-12-24", method: "layered"});
  assert.equal(alias.method.key, "v4.layered");
  assert.equal(alias.reason.methodFallback, false);
});

test("T0-shaped Guangdong catalog: workbench opens, old pool cross-check stays exact, research source is absent", () => {
  const gd = cat(guangdongRows());
  const latest = pick(gd, {kind: "latest"});
  assert.deepEqual(summary(latest), {status: "ok", day: "2026-12-25", source: "general", kind: "daily", method: "workbench",
    algorithmId: GD.w1225, highlightId: GD.w1225, code: "latest-general-primary", fallback: false});
  assert.deepEqual(latest.batch.methods.map(m => m.key), ["workbench", "similar", "ml"]);
  assert.equal(latest.batch.researchId, GD.p1225);
  assert.equal(latest.method.alternateId, GD.p1225, "工作台对旧研究 pool 稿的互查保留真实 research_id");
  assert.equal(latest.method.metrics.status, "none", "精简目录行不补算指标");
  assert.equal(latest.batch.validationPrimary, true);

  const oldPool = pick(gd, {kind: "id", id: GD.p1225});
  assert.equal(oldPool.status, "ok");
  assert.equal(oldPool.method.key, "workbench");
  assert.equal(oldPool.algorithmId, GD.p1225, "正文与导出必须仍是精确的旧 pool 稿 ID");
  assert.equal(oldPool.highlightId, GD.w1225, "选择器高亮通用 workbench");
  assert.equal(oldPool.reason.code, "exact-research-id");

  const poolOnNormalRow = pick(gd, {kind: "id", id: GD.p1218});
  assert.equal(poolOnNormalRow.status, "ok");
  assert.equal(poolOnNormalRow.batch.day, "2026-12-18");
  assert.equal(poolOnNormalRow.method.key, "workbench");
  assert.equal(poolOnNormalRow.algorithmId, GD.p1218);
  assert.equal(poolOnNormalRow.highlightId, GD.w1218);
  assert.equal(poolOnNormalRow.batch.methods.find(m => m.key === "pool").selectable, false);
  const wb18 = pick(gd, {kind: "id", id: GD.w1218});
  assert.equal(wb18.method.metrics.status, "incomplete");
  assert.equal(wb18.method.metrics.userWape, null);
  assert.equal(wb18.method.metrics.portfolioWape, "3.181343");
  assert.equal(wb18.method.alternateId, GD.p1218);

  // Selecting the vanished pool key on the compact catalog falls back to general workbench with an explicit flag.
  const poolFallback = pick(gd, {kind: "day", day: "2026-12-25", source: "general", method: "pool"});
  assert.equal(poolFallback.status, "ok");
  assert.equal(poolFallback.method.key, "workbench");
  assert.equal(poolFallback.algorithmId, GD.w1225);
  assert.equal(poolFallback.reason.code, "same-day-recommended-method");
  assert.equal(poolFallback.reason.methodFallback, true);

  // Prior batch only has similar + pool; pool is selectable and is the default (old version() order).
  const prior = pick(gd, {kind: "day", day: "2026-12-17"});
  assert.equal(prior.status, "ok");
  assert.equal(prior.batch.kind, "prior");
  assert.equal(prior.method.key, "pool");
  assert.equal(prior.algorithmId, "AF_gd_fx_prior_p");
  assert.equal(prior.method.alternateId, null);

  assert.equal(pick(gd, {kind: "latest", source: "research"}).status, "source-missing");
  assert.equal(pick(gd, {kind: "day", day: "2026-12-25", source: "research", method: "v4.layered"}).status, "source-missing");
  // A version that only belongs to another portfolio's catalog is not found here (错盘).
  assert.equal(pick(gd, {kind: "id", id: HN.p1225}).status, "version-missing");
  assert.equal(pick(gd, {kind: "id", id: HN.ws1225}).status, "version-missing");
});

test("T0-shaped Hainan retail catalog: defaults, method persistence and research-only IDs", () => {
  const hainan = cat(hainanRows(), hnScope);
  assert.equal(hainan.names["v4.weekend_state"], "海南分层选日");
  assert.equal(MAIN_METHOD_KEY, "v4.weekend_state");

  const latest = pick(hainan, {kind: "latest"});
  assert.deepEqual(summary(latest), {status: "ok", day: "2026-12-25", source: "research", kind: "preview", method: "v4.weekend_state",
    algorithmId: HN.ws1225, highlightId: HN.ws1225, code: "latest-research-main-primary", fallback: false});
  assert.equal(latest.batch.primary, true);
  assert.equal(latest.batch.validationPrimary, false);
  assert.equal(latest.batch.instant, true);
  assert.equal(latest.method.mainScheme, true);
  assert.deepEqual(latest.method.metrics, {status: "pending", predictedMwh: "5265.745200",
    comparableUsers: 395, scoredUsers: null, rosterUsers: null, portfolioWape: null, userWape: null});

  // Only layered research batch on a day: default method is layered, not a missing main scheme.
  const layeredDay = pick(hainan, {kind: "day", day: "2026-12-24", source: "research"});
  assert.equal(layeredDay.status, "ok");
  assert.equal(layeredDay.batch.day, "2026-12-24");
  assert.equal(layeredDay.batch.source, "research");
  assert.equal(layeredDay.batch.kind, "day_ahead");
  assert.equal(layeredDay.method.key, "v4.layered");
  assert.equal(layeredDay.algorithmId, HN.ad1224["v4.layered"]);
  assert.equal(layeredDay.reason.code, "same-day-recommended");
  assert.equal(layeredDay.reason.methodFallback, false);
  assert.equal(layeredDay.batch.validationPrimary, false);

  // Day 2026-12-24 general source: primary daily workbench.
  const general24 = pick(hainan, {kind: "day", day: "2026-12-24", source: "general"});
  assert.equal(general24.status, "ok");
  assert.equal(general24.batch.source, "general");
  assert.equal(general24.method.key, "workbench");
  assert.equal(general24.algorithmId, "AF_hainan_fx_1224_w");
  assert.equal(general24.batch.validationPrimary, true);

  // Every research method in the day_ahead batch is individually reachable by exact ID; only the main method has metrics.
  for (const [key, id] of Object.entries(HN.ad1224)) {
    const exact = pick(hainan, {kind: "id", id});
    assert.equal(exact.status, "ok", key);
    assert.equal(exact.method.key, key);
    assert.equal(exact.batch.day, "2026-12-24");
    assert.equal(exact.batch.kind, "day_ahead");
    assert.equal(exact.method.metrics.status, "none", key + " 不借用主方案成绩");
  }

  // General batch compact rows have no metrics; research main validation belongs to its own row only.
  const general25 = pick(hainan, {kind: "latest", source: "general"});
  assert.equal(general25.algorithmId, HN.w1225);
  assert.equal(general25.method.metrics.status, "none");
  assert.equal(general25.method.alternateId, HN.p1225);
  assert.equal(general25.batch.researchId, HN.p1225);
  const oldPool = pick(hainan, {kind: "id", id: HN.p1225});
  assert.equal(oldPool.algorithmId, HN.p1225);
  assert.equal(oldPool.highlightId, HN.w1225);
  assert.equal(oldPool.method.key, "workbench");

  // The research preview validation is not borrowed by the non-primary snapshot on the same day.
  const snapshot = pick(hainan, {kind: "id", id: HN.early1226["v4.layered_no_state"]});
  assert.equal(snapshot.method.metrics.status, "none");
  assert.equal(snapshot.batch.day, "2026-12-26");
  assert.equal(snapshot.batch.primary, false);

  // Versions from the Guangdong catalog are not reachable from the Hainan retail catalog (错盘).
  assert.equal(pick(hainan, {kind: "id", id: GD.w1225}).status, "version-missing");
  assert.equal(pick(hainan, {kind: "id", id: GD.p1225}).status, "version-missing");
});
