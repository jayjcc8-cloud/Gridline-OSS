import assert from "node:assert/strict";
import { test } from "node:test";
import { marketPresentationConfig, presentationForMarket } from "../src/app/market-presentation.ts";

const directoryFacts = (overrides = {}) => ({
  code: "guangdong",
  name: "广东",
  workbench: true,
  meter_scope: "settlement_user",
  forward: true,
  machine_learning: true,
  ...overrides,
});

const hainanFacts = (overrides = {}) => directoryFacts({
  code: "hainan",
  name: "海南",
  meter_scope: "hainan_user_rollup",
  machine_learning: false,
  ...overrides,
});

const guangdong = {
  commonSettlementAudit: "retained",
  originalExtension: "cells-and-rebuilds",
  profile: { evidence: "initial-judgment", weightScopes: ["roster", "sample"] },
  map: {
    regionCode: "440000",
    boundaryFile: "/maps/440000.json",
    regionPrefix: "GD_",
    title: "广东地市",
    axisLabel: "广东省",
    excludeAdcodes: [],
  },
  publicWeatherWeight: "supported",
  noticeKind: "none",
  additionalAlgorithmCatalog: "none",
};

const hainanRetail = {
  commonSettlementAudit: "enabled",
  originalExtension: "file-versions-and-meters",
  profile: { evidence: "roster", weightScopes: ["roster"] },
  map: {
    regionCode: "460000",
    boundaryFile: "/maps/460000.json",
    regionPrefix: "HN_",
    title: "海南本岛",
    axisLabel: "海南本岛",
    excludeAdcodes: [460300],
  },
  publicWeatherWeight: "unsupported",
  noticeKind: "provisional",
  additionalAlgorithmCatalog: "from-directory",
};

const hainanOther = { ...hainanRetail, additionalAlgorithmCatalog: "none" };

const unconfigured = {
  commonSettlementAudit: "requires-generic-api",
  originalExtension: "none",
  profile: { evidence: "known-fields-and-lists", weightScopes: [] },
  map: null,
  publicWeatherWeight: "unsupported",
  noticeKind: "none",
  additionalAlgorithmCatalog: "none",
};

test("four presentation scopes follow directory capabilities and portfolio role", () => {
  assert.deepEqual(presentationForMarket(directoryFacts(), "广东零售"), { marketName: "广东", ...guangdong });
  assert.deepEqual(presentationForMarket(hainanFacts(), "海南零售"), { marketName: "海南", ...hainanRetail });
  assert.deepEqual(presentationForMarket(hainanFacts(), "海南其他盘"), { marketName: "海南", ...hainanOther });
  assert.deepEqual(
    presentationForMarket(directoryFacts({ code: "new_province", name: "新市场", meter_scope: "regional_rollup", forward: true, machine_learning: true })),
    { marketName: "新市场", ...unconfigured },
  );
});

test("a missing or unselected portfolio never inherits the Hainan retail role", () => {
  for (const portfolio of [null, undefined, "", "海南零售 ", "海南零售x", "海南其他盘", "toString", "__proto__", "constructor"]) {
    const result = presentationForMarket(hainanFacts(), portfolio);
    assert.deepEqual(result, { marketName: "海南", ...hainanOther });
    assert.equal(result.additionalAlgorithmCatalog, "none");
  }
});

test("unknown codes and unrecognised scopes do not inherit a configured market", () => {
  assert.deepEqual(presentationForMarket(undefined, "海南零售", "unknown"), { marketName: "unknown", ...unconfigured });
  assert.deepEqual(presentationForMarket(null, "海南零售", "unknown"), { marketName: "unknown", ...unconfigured });
  const unknownScope = directoryFacts({ code: "new_region", name: "新区域", meter_scope: "regional_rollup" });
  assert.deepEqual(presentationForMarket(unknownScope, "海南零售"), { marketName: "新区域", ...unconfigured });
  // A new workbench market advertising the same scope as Guangdong is still
  // unconfigured: it must not receive Guangdong's map or weather capability.
  const newWorkbench = directoryFacts({ code: "new_market", name: "新工作市场" });
  assert.deepEqual(presentationForMarket(newWorkbench, "测试业务盘"), { marketName: "新工作市场", ...unconfigured });
  const newRollup = hainanFacts({ code: "new_rollup", name: "新回滚市场" });
  const blockedRollup = presentationForMarket(newRollup, "海南零售");
  assert.deepEqual(blockedRollup, { marketName: "新回滚市场", ...unconfigured });
  assert.equal(blockedRollup.map, null);
  assert.equal(blockedRollup.additionalAlgorithmCatalog, "none");
});

test("non-workbench entries and changed directory scopes cannot bypass configuration", () => {
  for (const facts of [
    directoryFacts({ workbench: false }),
    directoryFacts({ code: "hainan", name: "海南", workbench: false, meter_scope: "hainan_user_rollup" }),
    directoryFacts({ meter_scope: "regional_rollup" }),
    directoryFacts({ meter_scope: null }),
    hainanFacts({ meter_scope: "settlement_user" }),
    hainanFacts({ meter_scope: null }),
  ]) {
    const result = presentationForMarket(facts, "海南零售");
    assert.deepEqual(result, { marketName: facts.name, ...unconfigured });
    assert.equal(result.map, null);
    assert.equal(result.publicWeatherWeight, "unsupported");
  }
});

test("applying the same configured profile to another market code keeps capabilities", () => {
  const original = presentationForMarket(directoryFacts(), "广东零售");
  const renamedConfig = { ...marketPresentationConfig, trial_guangdong: marketPresentationConfig.guangdong };
  const renamed = presentationForMarket(
    directoryFacts({ code: "trial_guangdong", name: "测试粤市" }), "测试业务盘", undefined, renamedConfig,
  );
  assert.deepEqual(renamed, { marketName: "测试粤市", ...guangdong });
  const { marketName: originalName, ...originalCapabilities } = original;
  const { marketName: renamedName, ...renamedCapabilities } = renamed;
  assert.equal(originalName, "广东");
  assert.equal(renamedName, "测试粤市");
  assert.deepEqual(renamedCapabilities, originalCapabilities);

  const hainanConfig = { ...marketPresentationConfig, trial_rollup: marketPresentationConfig.hainan };
  assert.deepEqual(
    presentationForMarket(hainanFacts({ code: "trial_rollup", name: "测试琼市" }), "海南零售", undefined, hainanConfig),
    { marketName: "测试琼市", ...hainanRetail },
  );
  assert.deepEqual(
    presentationForMarket(hainanFacts({ code: "trial_rollup", name: "测试琼市" }), "测试其他盘", undefined, hainanConfig),
    { marketName: "测试琼市", ...hainanOther },
  );
  // Without an explicit configuration entry the renamed code stays on the safe default.
  assert.deepEqual(presentationForMarket(directoryFacts({ code: "trial_guangdong", name: "测试粤市" })), { marketName: "测试粤市", ...unconfigured });
  assert.deepEqual(presentationForMarket(hainanFacts({ code: "trial_rollup", name: "测试琼市" }), "海南零售"), { marketName: "测试琼市", ...unconfigured });
});

test("presentation values are frozen and cannot be rewritten by callers", () => {
  assert.ok(Object.isFrozen(marketPresentationConfig));
  assert.ok(Object.isFrozen(marketPresentationConfig.guangdong));
  assert.ok(Object.isFrozen(marketPresentationConfig.hainan));
  assert.ok(Object.isFrozen(marketPresentationConfig.hainan.portfolioCapabilities));
  assert.throws(() => { marketPresentationConfig.hainan.meterScope = "changed"; }, TypeError);
  const result = presentationForMarket(hainanFacts(), "海南零售");
  assert.ok(Object.isFrozen(result));
  assert.ok(Object.isFrozen(result.map));
  assert.ok(Object.isFrozen(result.map.excludeAdcodes));
  assert.ok(Object.isFrozen(result.profile));
  assert.ok(Object.isFrozen(result.profile.weightScopes));
  assert.throws(() => { result.map.title = "changed"; }, TypeError);
  assert.throws(() => { result.profile.weightScopes.push("sample"); }, TypeError);
  assert.throws(() => { result.map.excludeAdcodes.push(1); }, TypeError);
  assert.equal(presentationForMarket(hainanFacts(), "海南零售").map.title, "海南本岛");
  assert.equal(presentationForMarket(hainanFacts(), "海南零售").map.axisLabel, "海南本岛");
  assert.equal(presentationForMarket(directoryFacts(), "广东零售").map.axisLabel, "广东省");
  assert.equal(presentationForMarket(directoryFacts({ code: "new_province", name: "新市场", meter_scope: "regional_rollup" })).map, null);
});

test("markets.ts exposes the static presentation for loaded directory names only", async () => {
  const markets = await import("../src/app/markets.ts");
  const entries = [
    { code: "guangdong", name: "测试粤市", workbench: true, meter_scope: "settlement_user", forward: true, machine_learning: true },
    { code: "hainan", name: "测试琼市", workbench: true, meter_scope: "hainan_user_rollup", forward: true, machine_learning: false },
    { code: "new_market", name: "新工作市场", workbench: true, meter_scope: "settlement_user", forward: true, machine_learning: true },
    { code: "archive_only", name: "原件核查市场", workbench: false, meter_scope: "archive_only", forward: false, machine_learning: false },
  ];
  const requests = [];
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    requests.push(String(url));
    if (String(url) !== "/api/markets" || init?.method) throw new Error("unexpected request " + url);
    return new Response(JSON.stringify(entries), { status: 200, headers: { "content-type": "application/json" } });
  };
  try {
    await markets.loadMarkets();
    assert.equal(markets.marketPresentation("guangdong").marketName, markets.marketName("guangdong"));
    assert.deepEqual(markets.marketPresentation("guangdong"), { marketName: "测试粤市", ...guangdong });
    assert.deepEqual(markets.marketPresentation("hainan", "海南零售"), { marketName: "测试琼市", ...hainanRetail });
    assert.deepEqual(markets.marketPresentation("hainan", "海南工业"), { marketName: "测试琼市", ...hainanOther });
    assert.deepEqual(markets.marketPresentation("hainan"), { marketName: "测试琼市", ...hainanOther });
    assert.deepEqual(markets.marketPresentation("archive_only", "海南零售"), { marketName: "原件核查市场", ...unconfigured });
    assert.deepEqual(markets.marketPresentation("missing", "海南零售"), { marketName: "missing", ...unconfigured });
    assert.deepEqual(markets.marketPresentation("", "海南零售"), { marketName: "", ...unconfigured });
    assert.deepEqual(markets.marketPresentation("__proto__", "海南零售"), { marketName: "__proto__", ...unconfigured });
    assert.deepEqual(markets.marketPresentation("new_market", "测试业务盘"), { marketName: "新工作市场", ...unconfigured });
    assert.equal(markets.marketPresentation("guangdong").publicWeatherWeight, "supported");
    assert.equal(markets.marketPresentation("hainan").publicWeatherWeight, "unsupported");
    assert.equal(markets.marketPresentation("missing").publicWeatherWeight, "unsupported");
    assert.equal(markets.marketPresentation("").publicWeatherWeight, "unsupported");
    assert.deepEqual(requests, ["/api/markets"]);
  } finally {
    globalThis.fetch = originalFetch;
  }
});
