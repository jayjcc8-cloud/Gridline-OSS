import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { marketPresentationConfig, presentationForMarket } from "../src/app/market-presentation.ts";
import {
  activeWeightScope, chooseWeightScope, cityName, cityWeightRows, initialWeightScopeState, mapLabelOffset, profileCategoryLabels,
  profileEvidence, profileWeightsUrl, regionAxisLabel, regionIncluded, regionMapAriaLabel, regionShapeId,
  resetWeightScope, resolveWeightScope, showsRosterDate, sourceLabel, weightScopeLabels, weightScopeOptions,
  weightsRequestParams,
} from "../src/profiles/profile-model.ts";

const directoryFacts = (overrides = {}) => ({
  code: "guangdong", name: "广东", workbench: true, meter_scope: "settlement_user", forward: true, machine_learning: true,
  ...overrides,
});
const hainanFacts = (overrides = {}) => directoryFacts({
  code: "hainan", name: "海南", meter_scope: "hainan_user_rollup", machine_learning: false, ...overrides,
});

const gd = presentationForMarket(directoryFacts(), "广东零售");
const hnRetail = presentationForMarket(hainanFacts(), "海南零售");
const hnOther = presentationForMarket(hainanFacts(), "海南其他盘");
const unknown = presentationForMarket(directoryFacts({
  code: "new_province", name: "第三测试省", meter_scope: "regional_rollup",
}), "测试零售");

test("configured archives expose evidence mode, weight scopes and map metadata per profile scope", () => {
  assert.deepEqual(gd.profile, { evidence: "initial-judgment", weightScopes: ["roster", "sample"] });
  assert.deepEqual(gd.map, {
    regionCode: "440000", boundaryFile: "/maps/440000.json", regionPrefix: "GD_", title: "广东地市",
    axisLabel: "广东省", excludeAdcodes: [],
  });
  assert.deepEqual(hnRetail.profile, { evidence: "roster", weightScopes: ["roster"] });
  assert.deepEqual(hnOther.profile, { evidence: "roster", weightScopes: ["roster"] });
  for (const value of [hnRetail, hnOther, presentationForMarket(hainanFacts(), null), presentationForMarket(hainanFacts())]) {
    assert.deepEqual(value.profile, { evidence: "roster", weightScopes: ["roster"] });
    assert.deepEqual(value.map, {
      regionCode: "460000", boundaryFile: "/maps/460000.json", regionPrefix: "HN_", title: "海南本岛",
      axisLabel: "海南本岛", excludeAdcodes: [460300],
    });
  }
  assert.deepEqual(unknown.profile, { evidence: "known-fields-and-lists", weightScopes: [] });
  assert.equal(unknown.map, null);
  assert.equal(unknown.marketName, "第三测试省");
  // An unselected Guangdong portfolio keeps the configured archive capabilities.
  assert.deepEqual(presentationForMarket(directoryFacts(), null).profile, gd.profile);
  assert.deepEqual(presentationForMarket(directoryFacts(), null).map, gd.map);
});

test("renaming a market code or display name never changes its configured profile or map", () => {
  const renamedConfig = {
    ...marketPresentationConfig,
    trial_guangdong: marketPresentationConfig.guangdong,
    trial_hainan: marketPresentationConfig.hainan,
  };
  const renamedGd = presentationForMarket(
    directoryFacts({ code: "trial_guangdong", name: "测试粤市" }), "测试业务盘", undefined, renamedConfig,
  );
  assert.equal(renamedGd.marketName, "测试粤市");
  assert.deepEqual(renamedGd.profile, gd.profile);
  assert.deepEqual(renamedGd.map, gd.map);
  const renamedHn = presentationForMarket(
    hainanFacts({ code: "trial_hainan", name: "测试琼市" }), "测试业务盘", undefined, renamedConfig,
  );
  assert.equal(renamedHn.marketName, "测试琼市");
  assert.deepEqual(renamedHn.profile, hnOther.profile);
  assert.deepEqual(renamedHn.map, hnOther.map);
  // A changed display name for the existing code only changes marketName.
  const displayOnly = presentationForMarket(directoryFacts({ name: "测试粤市" }), "广东零售");
  assert.equal(displayOnly.marketName, "测试粤市");
  assert.deepEqual({ ...displayOnly, marketName: gd.marketName }, gd);
});

test("initial-judgment evidence keeps baseline city, industry and credit clue wording", () => {
  const view = profileEvidence("initial-judgment", {
    user_code: "U1", company_name: "测试能源", city: "汕尾", district: "陆丰",
    city_basis: "THIRD_PARTY_REGISTERED_ADDRESS", city_confidence: "MEDIUM",
    industry: "电池/电源", industry_basis: "THIRD_PARTY_CLASSIFICATION",
    credit_code: "91441500000000000X", credit_code_basis: "THIRD_PARTY_REGISTERED_CREDIT_CODE",
    listed: true, valid_from: "2026-12-01", valid_to: "2027-01-01", source_row: "Sheet1 行 3", source_names: ["来源甲"],
  });
  assert.equal(view.mode, "initial-judgment");
  assert.equal(view.summary, "档案依据");
  assert.equal(view.message, null);
  assert.deepEqual(view.fields, [
    { key: "city", label: "初判城市", value: "汕尾 · 陆丰　第三方注册地址 · 置信度中" },
    { key: "industry", label: "初判行业", value: "电池/电源 · 第三方行业分类" },
    { key: "credit_code", label: "信用代码线索", value: "91441500000000000X · 第三方登记记录" },
  ]);
  const allText = view.fields.map(field => field.label + field.value).join(" ");
  assert.doesNotMatch(allText, /名单|有效期|原件行号/);
  assert.equal(view.fields.some(field => field.value.includes("来源甲")), false);

  const sparse = profileEvidence("initial-judgment", { user_code: "U2" });
  assert.deepEqual(sparse.fields, [
    { key: "city", label: "初判城市", value: "待核　待核" },
    { key: "industry", label: "初判行业", value: "待核" },
    { key: "credit_code", label: "信用代码线索", value: "待核" },
  ]);
  const pending = profileEvidence("initial-judgment", {
    user_code: "U3", city: "汕头", city_basis: "WEB_QUERY_20261119_WEAK", city_confidence: "UNRECOGNIZED",
    credit_code: "X1", credit_code_basis: "NO_VERIFIED_CREDIT_CODE", industry_basis: "CUSTOM_BASIS",
  });
  assert.equal(pending.fields[0].value, "汕头　旧库公开资料弱匹配 · 置信度待核");
  assert.equal(pending.fields[1].value, "待核 · CUSTOM_BASIS");
  assert.equal(pending.fields[2].value, "X1 · 缺少核实记录");
  assert.equal(sourceLabel("WEB_QUERY_20261119_WEAK"), "旧库公开资料弱匹配");
  assert.equal(sourceLabel(), "待核");
});

test("roster evidence lists member city, industry, validity and source row without initial-judgment clues", () => {
  const member = profileEvidence("roster", {
    user_code: "U4", company_name: "测试实业", city: "昌江", city_basis: "THIRD_PARTY_REGISTERED_ADDRESS",
    city_confidence: "HIGH", industry: "电力、热力、燃气及水生产和供应业", industry_basis: "THIRD_PARTY_CLASSIFICATION",
    credit_code: "CREDIT-SHOULD-NOT-APPEAR", credit_code_basis: "THIRD_PARTY_REGISTERED_CREDIT_CODE",
    listed: true, valid_from: "2026-12-01", valid_to: "2027-01-01", source_row: "Sheet1 行 3", source_names: ["海口测试实业有限公司"],
  });
  assert.equal(member.mode, "roster");
  assert.equal(member.summary, "档案依据");
  assert.equal(member.message, null);
  assert.deepEqual(member.fields, [
    { key: "city", label: "名单所在城市", value: "昌江" },
    { key: "industry", label: "名单行业", value: "电力、热力、燃气及水生产和供应业" },
    { key: "validity", label: "名单有效期", value: "2026-12-01 至 2027-01-01 前" },
    { key: "source_row", label: "原件行号", value: "Sheet1 行 3 · 海口测试实业有限公司" },
  ]);
  const text = JSON.stringify(member);
  for (const forbidden of ["初判", "置信度", "第三方注册地址", "第三方行业分类", "信用代码", "CREDIT-SHOULD-NOT-APPEAR"]) {
    assert.equal(text.includes(forbidden), false, forbidden);
  }
  const sources = profileEvidence("roster", {
    user_code: "U5", listed: true, valid_from: "2026-12-01", valid_to: "2027-01-01", source_row: "行 9",
    source_names: ["来源甲", "来源乙"],
  });
  assert.equal(sources.fields[0].value, "待核（原表缺值）");
  assert.equal(sources.fields[1].value, "待核（原表缺值）");
  assert.equal(sources.fields[3].value, "行 9 · 来源甲 / 来源乙");
  const missing = profileEvidence("roster", { user_code: "U6", listed: true });
  assert.equal(JSON.stringify(missing).includes("undefined"), false);
  assert.deepEqual(missing.fields.map(field => [field.key, field.value]), [
    ["city", "待核（原表缺值）"], ["industry", "待核（原表缺值）"], ["validity", " 至  前"], ["source_row", " · "],
  ]);

  assert.deepEqual(profileEvidence("roster", { user_code: "U7", listed: false }, { hasRelease: true }), {
    mode: "roster", summary: "档案依据", fields: [], message: "该户有结算记录，未列入所选日期名单。",
  });
  assert.deepEqual(profileEvidence("roster", { user_code: "U8", listed: false }, { hasRelease: false }), {
    mode: "roster", summary: "档案依据", fields: [], message: "所选日期暂无已登记的有效名单，显示历史结算用户。",
  });
});

test("known-fields-and-lists shows only supplied directory fields and never invents evidence", () => {
  assert.equal(unknown.profile.evidence, "known-fields-and-lists");
  const view = profileEvidence(unknown.profile.evidence, {
    user_code: "U9", company_name: "测试新能源", city: "测试市", industry: "制造业", district: "测试区",
    listed: true, valid_from: "2026-12-01", valid_to: "2027-01-01", source_row: "Sheet1 行 8", source_names: ["测试来源"],
    city_basis: "THIRD_PARTY_REGISTERED_ADDRESS", city_confidence: "HIGH",
    credit_code: "CREDIT-SECRET", credit_code_basis: "THIRD_PARTY_REGISTERED_CREDIT_CODE",
  });
  assert.equal(view.mode, "known-fields-and-lists");
  assert.equal(view.summary, "已知字段");
  assert.equal(view.message, null);
  assert.deepEqual(view.fields, [
    { key: "user_code", label: "用户编码", value: "U9" },
    { key: "company_name", label: "名称", value: "测试新能源" },
    { key: "city", label: "城市", value: "测试市" },
    { key: "industry", label: "行业", value: "制造业" },
  ]);
  const serialized = JSON.stringify(view);
  for (const forbidden of ["初判", "名单", "置信度", "信用代码", "有效期", "原件行号", "档案依据", "CREDIT-SECRET", "Sheet1", "测试来源"]) {
    assert.equal(serialized.includes(forbidden), false, forbidden);
  }
  const sparse = profileEvidence("known-fields-and-lists", {
    user_code: "U10", company_name: null, city: null, industry: "", listed: false,
  });
  assert.deepEqual(sparse, {
    mode: "known-fields-and-lists", summary: "已知字段", message: null,
    fields: [{ key: "user_code", label: "用户编码", value: "U10" }],
  });
  assert.deepEqual(profileEvidence("known-fields-and-lists", { user_code: "U11" }).fields.length, 1);
});

test("filter labels follow the evidence mode instead of a market name", () => {
  assert.deepEqual(profileCategoryLabels("initial-judgment"), { city: "初判城市", industry: "初判行业" });
  assert.deepEqual(profileCategoryLabels("roster"), { city: "名单城市", industry: "名单行业" });
  assert.deepEqual(profileCategoryLabels("known-fields-and-lists"), { city: "城市", industry: "行业" });
  for (const value of Object.values(profileCategoryLabels("known-fields-and-lists"))) {
    assert.doesNotMatch(value, /初判|名单/);
  }
});

test("weight scope options come only from configured scopes", () => {
  assert.deepEqual(weightScopeLabels, { roster: "交付日代理名单", sample: "历史到件样本" });
  assert.deepEqual(weightScopeOptions(gd.profile.weightScopes), [
    { value: "roster", label: "交付日代理名单" },
    { value: "sample", label: "历史到件样本" },
  ]);
  assert.deepEqual(weightScopeOptions(hnRetail.profile.weightScopes), [{ value: "roster", label: "交付日代理名单" }]);
  assert.deepEqual(weightScopeOptions(hnOther.profile.weightScopes), [{ value: "roster", label: "交付日代理名单" }]);
  assert.deepEqual(weightScopeOptions(unknown.profile.weightScopes), []);
  assert.deepEqual(weightScopeOptions(null), []);
  assert.deepEqual(weightScopeOptions(["sample", "sample", "bogus", "roster"]), [
    { value: "sample", label: "历史到件样本" },
    { value: "roster", label: "交付日代理名单" },
  ]);
  assert.equal(weightScopeOptions(gd.profile.weightScopes).some(option => option.value === "sample" && !gd.profile.weightScopes.includes("sample")), false);
});

test("only allowed scopes become active; sample requires explicit configured sample scope", () => {
  const gdScopes = gd.profile.weightScopes, hnScopes = hnRetail.profile.weightScopes, none = unknown.profile.weightScopes;
  assert.equal(resolveWeightScope(null, gdScopes), "roster");
  assert.equal(resolveWeightScope("roster", gdScopes), "roster");
  assert.equal(resolveWeightScope("sample", gdScopes), "sample");
  assert.equal(resolveWeightScope("bogus", gdScopes), "roster");
  assert.equal(resolveWeightScope("sample", hnScopes), "roster");
  assert.equal(resolveWeightScope(null, hnScopes), "roster");
  assert.equal(resolveWeightScope("sample", none), null);
  assert.equal(resolveWeightScope("roster", none), null);
  assert.equal(resolveWeightScope("sample", ["sample"]), "sample");
  const gdSample = { market: "guangdong", portfolio: "广东零售", scope: "sample" };
  assert.equal(activeWeightScope(initialWeightScopeState("guangdong", "广东零售"), "guangdong", gdScopes, "广东零售"), "roster");
  assert.equal(activeWeightScope(gdSample, "guangdong", gdScopes, "广东零售"), "sample");
  // Another portfolio in the same market starts from roster on that very render,
  // even when its configuration also permits sample.
  assert.equal(activeWeightScope(gdSample, "guangdong", gdScopes, "广东其他盘"), "roster");
  assert.equal(activeWeightScope(gdSample, "hainan", hnScopes, "海南零售"), "roster");
  assert.equal(activeWeightScope(gdSample, "hainan", hnScopes, "海南其他盘"), "roster");
  assert.equal(activeWeightScope({ market: "unknown", portfolio: null, scope: "sample" }, "unknown", none, null), null);
});

test("scope, portfolio and market switches reset stale weight choices to roster", () => {
  const gdScopes = gd.profile.weightScopes, hnScopes = hnRetail.profile.weightScopes;
  assert.deepEqual(initialWeightScopeState("guangdong"), { market: "guangdong", portfolio: null, scope: "roster" });
  const initial = initialWeightScopeState("guangdong", "广东零售");
  assert.deepEqual(initial, { market: "guangdong", portfolio: "广东零售", scope: "roster" });
  const sample = chooseWeightScope("guangdong", "sample", gdScopes, "广东零售");
  assert.deepEqual(sample, { market: "guangdong", portfolio: "广东零售", scope: "sample" });
  assert.equal(activeWeightScope(sample, "guangdong", gdScopes, "广东零售"), "sample");
  // A disallowed choice never sticks.
  assert.deepEqual(chooseWeightScope("hainan", "sample", hnScopes, "海南零售"), { market: "hainan", portfolio: "海南零售", scope: "roster" });
  assert.deepEqual(chooseWeightScope("guangdong", "bogus", gdScopes, "广东零售"), { market: "guangdong", portfolio: "广东零售", scope: "roster" });
  assert.deepEqual(chooseWeightScope("new_province", "sample", [], "测试零售"), { market: "new_province", portfolio: "测试零售", scope: "roster" });
  // Reading old sample state under another portfolio/market renders roster immediately.
  assert.equal(activeWeightScope(sample, "guangdong", gdScopes, "广东其他盘"), "roster");
  assert.equal(activeWeightScope(sample, "hainan", hnScopes, "海南零售"), "roster");
  assert.equal(activeWeightScope(sample, "hainan", hnScopes, "海南其他盘"), "roster");
  assert.equal(activeWeightScope(sample, "trial_guangdong", ["roster", "sample"], "测试业务盘"), "roster");
  // Same market and portfolio reset is an identity no-op.
  assert.equal(resetWeightScope(sample, "guangdong", "广东零售"), sample);
  // A changed portfolio in the same market produces fresh roster state and never revives sample.
  const changedPortfolio = resetWeightScope(sample, "guangdong", "广东其他盘");
  assert.deepEqual(changedPortfolio, { market: "guangdong", portfolio: "广东其他盘", scope: "roster" });
  assert.equal(activeWeightScope(changedPortfolio, "guangdong", gdScopes, "广东其他盘"), "roster");
  assert.equal(activeWeightScope(resetWeightScope(changedPortfolio, "guangdong", "广东零售"), "guangdong", gdScopes, "广东零售"), "roster");
  // A changed market produces fresh roster state.
  const moved = resetWeightScope(sample, "hainan", "海南零售");
  assert.deepEqual(moved, { market: "hainan", portfolio: "海南零售", scope: "roster" });
  assert.equal(activeWeightScope(moved, "hainan", hnScopes, "海南零售"), "roster");
  assert.equal(activeWeightScope(resetWeightScope(moved, "guangdong", "广东零售"), "guangdong", gdScopes, "广东零售"), "roster");
  const movedOther = resetWeightScope(sample, "hainan", "海南其他盘");
  assert.deepEqual(movedOther, { market: "hainan", portfolio: "海南其他盘", scope: "roster" });
  assert.equal(activeWeightScope(movedOther, "hainan", hnScopes, "海南其他盘"), "roster");
  // A market with no weight scopes has no active scope and never turns sample on.
  const none = resetWeightScope(sample, "new_province", "测试零售");
  assert.deepEqual(none, { market: "new_province", portfolio: "测试零售", scope: "roster" });
  assert.equal(activeWeightScope(none, "new_province", [], "测试零售"), null);
  assert.equal(activeWeightScope(none, "new_province", unknown.profile.weightScopes, "测试零售"), null);
  assert.equal(activeWeightScope(sample, "new_province", unknown.profile.weightScopes, "测试零售"), null);
});

test("roster date picker follows archive type, explicit portfolio and active roster scope", () => {
  const gdProfile = gd.profile, hnProfile = hnRetail.profile, unknownProfile = unknown.profile;
  assert.equal(showsRosterDate(gdProfile, { weightsTab: true, portfolio: null, scope: "roster" }), true);
  assert.equal(showsRosterDate(gdProfile, { weightsTab: true, portfolio: undefined, scope: "sample" }), false);
  assert.equal(showsRosterDate(gdProfile, { weightsTab: false, portfolio: null, scope: "roster" }), false);
  assert.equal(showsRosterDate(gdProfile, { weightsTab: false, portfolio: null, scope: null }), false);
  // Original explicit-portfolio behavior is kept on every tab.
  assert.equal(showsRosterDate(gdProfile, { weightsTab: false, portfolio: "广东零售", scope: "roster" }), true);
  assert.equal(showsRosterDate(gdProfile, { weightsTab: true, portfolio: "广东零售", scope: "sample" }), true);
  // Roster-evidence archives always show their roster date.
  for (const weightsTab of [true, false]) for (const portfolio of [null, undefined, "海南零售", "海南其他盘"]) {
    assert.equal(showsRosterDate(hnProfile, { weightsTab, portfolio, scope: "roster" }), true);
  }
  // A market without roster scope never gets the picker from the weights tab alone.
  assert.equal(showsRosterDate(unknownProfile, { weightsTab: true, portfolio: null, scope: null }), false);
  assert.equal(showsRosterDate(unknownProfile, { weightsTab: false, portfolio: null, scope: null }), false);
  assert.equal(showsRosterDate(unknownProfile, { weightsTab: false, portfolio: "测试零售", scope: null }), true);
});

test("weights URL keeps cutoff and sends roster_date only for an active roster scope with a date", () => {
  const cutoff = "2026-12-24T06:40:28.955559+00:00";
  const decode = url => {
    const parsed = new URL(url, "http://127.0.0.1");
    return { path: parsed.pathname, params: [...parsed.searchParams], get: key => parsed.searchParams.get(key) };
  };
  const roster = decode(profileWeightsUrl("guangdong", { cutoff, portfolio: "广东零售", rosterDate: "2026-12-24", scope: "roster" }));
  assert.equal(roster.path, "/api/markets/guangdong/profiles/weights");
  assert.deepEqual(roster.params.map(([key]) => key), ["cutoff", "portfolio", "roster_date"]);
  assert.equal(roster.get("cutoff"), cutoff);
  assert.equal(roster.get("portfolio"), "广东零售");
  assert.equal(roster.get("roster_date"), "2026-12-24");

  // Sample scope is anchored by cutoff; a stale roster date is never sent.
  const sample = decode(profileWeightsUrl("guangdong", { cutoff, portfolio: "广东零售", rosterDate: "2026-12-24", scope: "sample" }));
  assert.equal(sample.path, "/api/markets/guangdong/profiles/weights");
  assert.deepEqual(sample.params.map(([key]) => key), ["cutoff", "portfolio"]);
  assert.equal(sample.get("cutoff"), cutoff);
  assert.equal(sample.get("roster_date"), null);
  assert.equal(sample.get("portfolio"), "广东零售");

  const hainan = decode(profileWeightsUrl("hainan", { cutoff, portfolio: "海南零售", rosterDate: "2026-12-24", scope: "roster" }));
  assert.equal(hainan.path, "/api/markets/hainan/profiles/weights");
  assert.equal(hainan.get("portfolio"), "海南零售");
  assert.equal(hainan.get("roster_date"), "2026-12-24");

  for (const input of [
    { cutoff, portfolio: "测试零售", rosterDate: "2026-12-24", scope: null },
    { cutoff, portfolio: "测试零售", rosterDate: "2026-12-24", scope: "sample" },
  ]) {
    const result = decode(profileWeightsUrl("new_province", input));
    assert.equal(result.path, "/api/markets/new_province/profiles/weights");
    assert.equal(result.get("cutoff"), cutoff);
    assert.equal(result.get("portfolio"), "测试零售");
    assert.equal(result.get("roster_date"), null);
  }
  const noDate = weightsRequestParams({ cutoff, rosterDate: "", scope: "roster" });
  assert.deepEqual([...noDate], [["cutoff", cutoff]]);
  const withDate = weightsRequestParams({ cutoff, rosterDate: "2026-12-24", scope: "roster" });
  assert.deepEqual([...withDate], [["cutoff", cutoff], ["roster_date", "2026-12-24"]]);
});

test("city weight rows accept only record maps and skip malformed amounts without NaN rows", () => {
  assert.equal(cityName("测试甲市"), "测试甲");
  assert.equal(cityName("测试乙县"), "测试乙");
  assert.equal(cityName("测试丙自治县"), "测试丙");
  assert.equal(cityName("测试丁黎族自治县"), "测试丁");
  assert.equal(cityName("测试戊区"), "测试戊区");
  const facts = {
    source: "fixture", unit: "MWh",
    city_names: { "9901": "测试甲市", "9902": "测试乙县", "9903": "测试丙自治县", "9904": "测试丁市" },
    cities: { "9901": "120.000", "9902": 80, "9903": "0", "9904": "not-a-number" },
    city_users: { "9901": 5, "9902": 15, "9903": 0, "9904": 9 },
  };
  assert.deepEqual(cityWeightRows(facts, false), [
    { id: "9901", name: "测试甲", users: 5, amount: "120.000", value: 120 },
    { id: "9902", name: "测试乙", users: 15, amount: "80", value: 80 },
    { id: "9903", name: "测试丙", users: 0, amount: "0", value: 0 },
  ]);
  assert.deepEqual(cityWeightRows(facts, true).map(row => [row.name, row.users, row.value]), [
    ["测试乙", 15, 15], ["测试甲", 5, 5], ["测试丙", 0, 0],
  ]);
  // Missing, null, array and non-record cities mean no allocatable rows; never a throw or a NaN row.
  for (const weights of [null, undefined, {}, { cities: undefined }, { cities: null }, { cities: "oops" }, { cities: 42 },
    { cities: true }, { cities: [] }, { cities: ["9901", "120"] }, { cities: { "9901": null } }, { cities: { "9901": "" } },
    { cities: { "9901": " " } }, { cities: { "9901": "NaN" } }, { cities: { "9901": Infinity } }, { cities: { "9901": {} } }]) {
    assert.deepEqual(cityWeightRows(weights, false), []);
    assert.deepEqual(cityWeightRows(weights, true), []);
  }
  // Malformed/missing side maps and user counts degrade to id labels and zero household weight only.
  assert.deepEqual(cityWeightRows({ cities: { raw: "12.5" }, city_names: null, city_users: null }, false), [
    { id: "raw", name: "raw", users: undefined, amount: "12.5", value: 12.5 },
  ]);
  assert.deepEqual(cityWeightRows({ cities: { a: "10" }, city_names: "oops", city_users: ["15"] }, true), [
    { id: "a", name: "a", users: undefined, amount: "10", value: 0 },
  ]);
  assert.deepEqual(cityWeightRows({ cities: { a: "10" }, city_names: { a: "" }, city_users: { a: "5" } }, true), [
    { id: "a", name: "a", users: undefined, amount: "10", value: 0 },
  ]);
  assert.deepEqual(cityWeightRows({ cities: { a: " 10.5 " }, city_names: { a: "测试甲市" }, city_users: { a: NaN } }, false), [
    { id: "a", name: "测试甲", users: undefined, amount: "10.5", value: 10.5 },
  ]);
  // Only invalid city entries disappear; valid siblings still sort normally.
  assert.deepEqual(cityWeightRows({ cities: { bad: "x", low: "2", high: "5" } }, false).map(row => row.id), ["high", "low"]);
});

test("map helpers use configured boundary, prefix, exclusions, title and label offsets", () => {
  assert.equal(gd.map.boundaryFile, "/maps/440000.json");
  assert.equal(hnRetail.map.boundaryFile, "/maps/460000.json");
  assert.equal(unknown.map, null);
  assert.equal(regionShapeId(gd.map, 440100), "GD_440100");
  assert.equal(regionShapeId(hnRetail.map, 460100), "HN_460100");
  assert.equal(regionShapeId({ regionPrefix: "ZZ_" }, 460100), "ZZ_460100");
  assert.equal(regionIncluded(gd.map, 440100), true);
  assert.equal(regionIncluded(gd.map, 460300), true);
  assert.equal(regionIncluded(hnRetail.map, 460100), true);
  assert.equal(regionIncluded(hnRetail.map, 460300), false);
  assert.equal(regionIncluded({ excludeAdcodes: [1, 2] }, 2), false);
  // Offsets are keyed by complete region ids: only GD_ ids receive them.
  assert.deepEqual(mapLabelOffset("GD_440100"), [0, -5]);
  assert.deepEqual(mapLabelOffset("GD_440300"), [10, 5]);
  assert.deepEqual(mapLabelOffset("GD_440500"), [15, 10]);
  assert.equal(mapLabelOffset("GD_440200"), undefined);
  assert.equal(mapLabelOffset("HN_440100"), undefined);
  assert.equal(mapLabelOffset("HN_460100"), undefined);
  assert.equal(mapLabelOffset("ZZ_440100"), undefined);
  assert.equal(mapLabelOffset("toString"), undefined);
  // Axis and aria titles come from the map configuration; no map means none.
  assert.equal(regionAxisLabel(gd.map), "广东省");
  assert.equal(regionAxisLabel(hnRetail.map), "海南本岛");
  assert.equal(regionAxisLabel(null), null);
  assert.equal(regionMapAriaLabel(gd.map), "广东地市分布");
  assert.equal(regionMapAriaLabel(hnRetail.map), "海南本岛分布");
  assert.equal(regionMapAriaLabel(unknown.map), null);
  for (const field of ["regionCode", "title", "axisLabel"]) {
    assert.equal(typeof gd.map[field], "string");
    assert.equal(typeof hnRetail.map[field], "string");
  }
});

test("profile page and map sources contain no market-name branches or map asset literals", () => {
  for (const file of ["user-profiles.tsx", "region-map.tsx"]) {
    const source = readFileSync(new URL(`../src/profiles/${file}`, import.meta.url), "utf8");
    assert.doesNotMatch(source, /market\s*[!=]==?\s*["'`]/, file + " branches on a market literal");
    assert.doesNotMatch(source, /["'`](guangdong|hainan|GD_|HN_|440000|460000|460300)["'`]/, file + " spells a market/map literal");
    assert.doesNotMatch(source, /\/maps\/|\.json/, file + " builds a map asset path");
  }
  const model = readFileSync(new URL("../src/profiles/profile-model.ts", import.meta.url), "utf8");
  assert.doesNotMatch(model, /market\s*[!=]==?\s*["'`]/);
  assert.doesNotMatch(model, /\/maps\/|\.json|440000\.json|460000\.json/);
});
