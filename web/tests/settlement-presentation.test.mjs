import assert from "node:assert/strict";
import { test } from "node:test";
import {
  catalogAvailability,
  dayMetrics,
  dayStatus,
  semanticsPresentation,
  unitPresentation,
} from "../src/settlements/presentation.ts";

test("day status distinguishes complete, partial, no receipt and unknown without turning gaps into zero", () => {
  assert.deepEqual(
    ["observed", "partial", "no_data", "unexpected", null].map(status => {
      const view = dayStatus(status);
      return [view.kind, view.label, view.complete, view.hasObservedSubtotal];
    }),
    [
      ["observed", "完整实绩", true, true],
      ["partial", "部分到件", false, true],
      ["no_data", "无到件", false, false],
      ["unknown", "到件状态待核", false, false],
      ["unknown", "到件状态待核", false, false],
    ],
  );
  assert.match(dayStatus("partial").description, /缺失.*不按 0/);
  assert.match(dayStatus("no_data").description, /不显示为 0/);
});

test("partial day metrics expose only the valid observed subtotal and keep an observed zero", () => {
  const partial = dayMetrics({ status: "partial", observed_mwh: "0", total_mwh: "999.000", users: 5, valid_users: 2 });
  assert.deepEqual(partial.map(item => [item.key, item.label, item.value]), [
    ["energy", "有效观测小计（非完整日合计）", "0"],
    ["users", "到件用户", 5],
    ["complete", "24 段完整户", 2],
  ]);
  assert.equal(partial.some(item => String(item.value).includes("999")), false);

  const missing = dayMetrics({ status: "partial", observed_mwh: null, users: 2, valid_users: 0 });
  assert.equal(missing.find(item => item.key === "energy").value, null);
  assert.equal(dayMetrics({ status: "no_data", observed_mwh: "0", total_mwh: "0", users: 0, valid_users: 0 }).length, 0);
  assert.equal(dayMetrics({ status: "unexpected", total_mwh: "10" }).length, 0);

  const completeZero = dayMetrics({ status: "observed", observed_mwh: "0", total_mwh: "0", users: 1, valid_users: 1 });
  assert.equal(completeZero[0].value, "0");
  assert.equal(completeZero[0].label, "标准化日电量（完整实绩）");
  assert.equal(dayMetrics({ status: "observed", observed_mwh: null, total_mwh: "12.5", users: 1, valid_users: 1 })[0].value, "12.5");
  assert.equal(dayMetrics({ status: "observed", observed_mwh: null, total_mwh: null, users: 1, valid_users: 1 })[0].value, null);
});

test("unit labels never promote inferred, unconfirmed, missing or unknown status to confirmed", () => {
  assert.deepEqual(unitPresentation("MWh", "INFERRED"), {
    value: "MWh", text: "MWh（推定，未核定）", state: "inferred", confirmed: false,
  });
  assert.equal(unitPresentation("MWh", "NOT_CONFIRMED").text, "MWh（未核定）");
  assert.equal(unitPresentation("MWh", "CONFIRMED").text, "MWh（已核定）");
  assert.equal(unitPresentation("MWh", "CONFIRMED").confirmed, true);
  assert.equal(unitPresentation("MWh", null).text, "MWh（核定状态未提供）");
  assert.equal(unitPresentation("MWh", "SOMETHING_ELSE").text, "MWh（状态未识别，不能视为已核定）");
  assert.equal(unitPresentation("MWh", "SOMETHING_ELSE").confirmed, false);
  assert.equal(unitPresentation(null, "INFERRED").text, "单位缺失");
  assert.equal(unitPresentation("MWh", "CONFIRMED").state, "confirmed");
});

test("semantics facts follow actual response fields for Hainan, Guangdong and a fully confirmed fixture", () => {
  const hainan = semanticsPresentation({
    unit: "MWh", unit_status: "INFERRED", interval_semantics: "HOUR_STARTING", interval_status: "INFERRED",
    display_timezone: "Asia/Shanghai", source_timezone_status: "NOT_CONFIRMED",
    availability_status: "INFERRED_FROM_ARCHIVE", meter_scope: "hainan_user_rollup",
    semantics_version: "hn-archive-v1-inferred", semantics_status: "APPLIED",
    semantics_statement: "单位、时段端点、时区均按归档数值暂定；待平台书面确认。",
  });
  assert.equal(hainan.confirmed, false);
  assert.equal(hainan.overall.state, "inferred");
  assert.match(hainan.overall.label, /推定.*未核定/);
  assert.equal(hainan.facts.find(fact => fact.key === "unit").value, "MWh（推定，未核定）");
  assert.equal(hainan.facts.find(fact => fact.key === "interval").value, "HOUR_STARTING · 推定（未核定）");
  assert.equal(hainan.facts.find(fact => fact.key === "timezone").value, "Asia/Shanghai · 源时区：未核定");
  assert.equal(hainan.facts.find(fact => fact.key === "availability").value, "按归档推定（未核定）");
  assert.equal(hainan.facts.find(fact => fact.key === "scope").value, "hainan_user_rollup");
  assert.equal(hainan.statement, "单位、时段端点、时区均按归档数值暂定；待平台书面确认。");

  const guangdong = semanticsPresentation({
    unit: "MWh", interval_semantics: "HOUR_STARTING", display_timezone: "Asia/Shanghai",
    source_timezone_status: "NOT_CONFIRMED", meter_scope: "settlement_user",
    semantics_version: "1.2.1+2026-12-18",
  });
  assert.equal(guangdong.confirmed, false);
  assert.equal(guangdong.overall.state, "missing");
  assert.match(guangdong.overall.label, /不能视为.*核定/);
  assert.equal(guangdong.facts.find(fact => fact.key === "unit").value, "MWh（核定状态未提供）");
  assert.equal(guangdong.facts.find(fact => fact.key === "interval").value, "HOUR_STARTING · 状态未提供");
  assert.equal(guangdong.facts.find(fact => fact.key === "timezone").value, "Asia/Shanghai · 源时区：未核定");
  assert.equal(guangdong.facts.find(fact => fact.key === "availability").value, "状态未提供");
  assert.equal(guangdong.statement, null);
  assert.equal(guangdong.overall.label, "接口未提供完整核定状态（不能视为已核定）");
  assert.equal(guangdong.facts.some(fact => fact.state === "confirmed"), false);

  const confirmed = semanticsPresentation({
    unit: "MWh", unit_status: "CONFIRMED", interval_semantics: "HOUR_STARTING", interval_status: "CONFIRMED",
    display_timezone: "Asia/Shanghai", source_timezone_status: "CONFIRMED", availability_status: "CONFIRMED",
    meter_scope: "test_scope", semantics_version: "v1",
  });
  assert.equal(confirmed.confirmed, true);
  assert.equal(confirmed.overall.state, "confirmed");
  assert.equal(confirmed.overall.label, "口径字段均已核定");

  const missing = semanticsPresentation({});
  assert.equal(missing.confirmed, false);
  assert.equal(missing.facts.find(fact => fact.key === "scope").value, "缺失");
  assert.equal(missing.facts.find(fact => fact.key === "unit").value, "单位缺失");
});

test("catalog availability uses the recorded basis and timestamp instead of a province-specific label", () => {
  assert.deepEqual(catalogAvailability({
    available_at: "2026-12-24T01:07:05+00:00", availability_basis: "本机首次发现并归档时间",
    date_from: "2026-12-20", date_to: "2026-12-20",
  }), {
    time: "2026-12-24T01:07:05+00:00", basis: "本机首次发现并归档时间", coverage: "2026-12-20 至 2026-12-20",
  });
  assert.deepEqual(catalogAvailability({ available_at: null }), {
    time: "未提供", basis: "接口未提供", coverage: "未提供",
  });
});
