import assert from "node:assert/strict";
import { test } from "node:test";
import { presentationForMarket } from "../src/app/market-presentation.ts";
import {
  defaultStandardPatch,
  marketArchiveCatalogUrl,
  monthTargetDate,
  originalExtensionPlan,
  parseSettlementState,
  patchForClearSourceRow,
  patchForDateChange,
  patchForEffectiveRaw,
  patchForHourChoice,
  patchForMonthChange,
  patchForRawFileChoice,
  patchForRawOnly,
  patchForRevisionChoice,
  patchForUserChoice,
  rawIntentAfterAction,
  rawReadingsUrl,
  resolveRawArchive,
  resolveStandard,
  settlementCatalogUrl,
  settlementDayUrl,
  settlementIntervalUrl,
  withRawIntent,
} from "../src/settlements/state.ts";

const catalog = {
  revisions: [
    { revision: 164, date_to: "2026-12-20" },
    { revision: 163, date_to: "2026-12-19" },
  ],
  latest_date: "2026-12-20",
};
const raw = "a".repeat(64);
const effective = "b".repeat(64);
const sources = [{ sha256: raw, kind: "daily-export" }, { sha256: effective, kind: "monthly-export" }];
const stateFor = fields => parseSettlementState(new URLSearchParams(fields));

test("URL parsing separates standardized revisions, explicit invalid revisions and raw-only links", () => {
  const standard = stateFor({ date: "2026-12-20", revision: "164", hour: "9", user: "U1", source: raw, source_row: "12" });
  assert.deepEqual(standard, {
    date: "2026-12-20", invalidDate: null, revision: 164, invalidRevision: null, revisionPresent: true,
    hour: 9, user: "U1", source: raw, sourceRow: 12, mode: "standard",
  });

  const rawOnly = stateFor({ date: "2026-12-20", source: raw, source_row: "12", hour: "9", user: "U1" });
  assert.equal(rawOnly.mode, "raw-only");
  assert.equal(rawOnly.revision, null);
  assert.equal(rawOnly.source, raw);
  assert.equal(rawOnly.sourceRow, 12);
  assert.equal(rawOnly.hour, 9);

  const unset = stateFor({ date: "2026-12-20", hour: "not-an-hour", source_row: "12" });
  assert.equal(unset.mode, "unset");
  assert.equal(unset.hour, 0);
  assert.equal(unset.sourceRow, null, "a row number without a bound source has no meaning");

  for (const bad of ["0", "-1", "abc", "1.5", "00164"]) {
    const invalid = stateFor({ date: "2026-12-20", revision: bad, source: raw });
    assert.equal(invalid.mode, "invalid-revision", bad);
    assert.equal(invalid.revision, null, bad);
    assert.equal(invalid.invalidRevision, bad, bad);
    assert.equal(invalid.revisionPresent, true, bad);
  }

  const invalidDate = stateFor({ date: "2026-02-30", revision: "164" });
  assert.equal(invalidDate.date, null);
  assert.equal(invalidDate.invalidDate, "2026-02-30");
  assert.equal(invalidDate.mode, "standard");

  const rowWithoutSource = stateFor({ source_row: "5" });
  assert.equal(rowWithoutSource.sourceRow, null);
  assert.equal(stateFor({ source: raw, source_row: "1" }).sourceRow, null, "API row numbers start at two");
});

test("only an unset standard view receives default date/revision/hour; source-only and invalid revisions never do", () => {
  assert.deepEqual(defaultStandardPatch(stateFor({}), catalog), {
    date: "2026-12-20", revision: "164", hour: "0",
  });
  assert.deepEqual(defaultStandardPatch(stateFor({ date: "2026-12-07" }), catalog), {
    date: "2026-12-07", revision: "164", hour: "0",
  });
  assert.deepEqual(defaultStandardPatch(stateFor({ revision: "999", date: "2026-12-20" }), catalog), {
    date: "2026-12-20", revision: "999", hour: "0",
  }, "an explicit revision is canonicalized but never replaced");

  assert.equal(defaultStandardPatch(stateFor({ source: raw }), catalog), null);
  assert.equal(defaultStandardPatch(stateFor({ date: "2026-12-20", source: raw }), catalog), null);
  assert.equal(defaultStandardPatch(stateFor({ revision: "abc", date: "2026-12-20" }), catalog), null);
  assert.equal(defaultStandardPatch(stateFor({ date: "2026-12-20" }), { revisions: [], latest_date: null }), null);
  assert.equal(defaultStandardPatch(stateFor({ date: "2026-02-30" }), catalog), null);
  assert.equal(defaultStandardPatch(stateFor({}), null), null);
});

test("standard resolution keeps explicit missing revisions in the unavailable state and never selects a standard revision for raw-only", () => {
  assert.deepEqual(resolveStandard(stateFor({ source: raw, date: "2026-12-20" }), catalog), { kind: "raw-only" });
  assert.deepEqual(resolveStandard(stateFor({ revision: "abc", date: "2026-12-20" }), catalog), {
    kind: "invalid-revision", value: "abc",
  });
  assert.deepEqual(resolveStandard(stateFor({ revision: "999", date: "2026-12-20" }), catalog), {
    kind: "missing-revision", revision: 999,
  });
  assert.deepEqual(resolveStandard(stateFor({ revision: "999" }), { revisions: [], latest_date: null }), {
    kind: "missing-revision", revision: 999,
  });
  assert.deepEqual(resolveStandard(stateFor({ date: "2026-12-20" }), { revisions: [], latest_date: null }), {
    kind: "empty-catalog",
  });
  assert.deepEqual(resolveStandard(stateFor({ date: "2026-02-30", revision: "164" }), catalog), {
    kind: "invalid-date", value: "2026-02-30",
  });
  const ready = resolveStandard(stateFor({ revision: "163", date: "2026-12-20", source: raw }), catalog);
  assert.equal(ready.kind, "ready");
  assert.equal(ready.revision, 163);
  assert.equal(ready.date, "2026-12-20");
  assert.equal(ready.active.revision, 163);
  const defaulted = resolveStandard(stateFor({}), catalog);
  assert.equal(defaulted.kind, "ready");
  assert.equal(defaulted.revision, 164);
  assert.equal(defaulted.date, "2026-12-20");
});

test("effective-source resolution preserves conflicts and selects neither raw file until the user decides", () => {
  const pinnedConflict = resolveRawArchive(stateFor({ date: "2026-12-01", revision: "3", source: raw }), {
    date: "2026-12-01", effective_source: effective, sources,
  });
  assert.equal(pinnedConflict.pinned, true);
  assert.equal(pinnedConflict.conflict, true);
  assert.equal(pinnedConflict.requested.sha256, raw);
  assert.equal(pinnedConflict.effective.sha256, effective);
  assert.equal(pinnedConflict.selected, null);

  const matching = resolveRawArchive(stateFor({ date: "2026-12-01", revision: "3", source: effective }), {
    date: "2026-12-01", effective_source: effective, sources,
  });
  assert.equal(matching.conflict, false);
  assert.equal(matching.selected.sha256, effective);

  const implied = resolveRawArchive(stateFor({ date: "2026-12-01", revision: "3" }), {
    date: "2026-12-01", effective_source: effective, sources,
  });
  assert.equal(implied.conflict, false);
  assert.equal(implied.selected.sha256, effective);

  const noReceipt = resolveRawArchive(stateFor({ date: "2026-12-01", revision: "2", source: raw }), {
    date: "2026-12-01", effective_source: null, sources,
  });
  assert.equal(noReceipt.conflict, true);
  assert.equal(noReceipt.effective, null);
  assert.equal(noReceipt.selected, null);

  const missingRequested = resolveRawArchive(stateFor({ date: "2026-12-01", revision: "3", source: "c".repeat(64) }), {
    date: "2026-12-01", effective_source: effective, sources,
  });
  assert.equal(missingRequested.conflict, true);
  assert.equal(missingRequested.requested, null);
  assert.equal(missingRequested.effective.sha256, effective);
  assert.equal(missingRequested.selected, null);

  const rawOnly = resolveRawArchive(stateFor({ date: "2026-12-01", source: raw }), {
    date: "2026-12-01", effective_source: effective, sources,
  });
  assert.equal(rawOnly.pinned, false);
  assert.equal(rawOnly.conflict, false);
  assert.equal(rawOnly.selected.sha256, raw, "raw-only does not bind the archive response's pinned effective source");

  const wrongRaw = resolveRawArchive(stateFor({ date: "2026-12-01", source: "c".repeat(64) }), {
    date: "2026-12-01", sources,
  });
  assert.equal(wrongRaw.requested, null);
  assert.equal(wrongRaw.selected, null);

  const lone = resolveRawArchive(stateFor({ date: "2026-12-01", source_row: "9" }), {
    date: "2026-12-01", sources: [sources[0]],
  });
  assert.equal(lone.selected.sha256, raw);
  assert.equal(resolveRawArchive(stateFor({ date: "2026-12-01" }), { date: "2026-12-01", sources }).selected, null);
  assert.equal(resolveRawArchive(stateFor({ revision: "164", source: raw }), { date: "2026-12-20", effective_source: raw, sources }).selected, null,
    "without a date a revision cannot be pinned to a source");
});

test("URL patches clean fields according to what became stale", () => {
  const linked = stateFor({ date: "2026-12-20", revision: "164", hour: "9", user: "U1", source: raw, source_row: "12" });
  assert.deepEqual(patchForDateChange(linked, "2026-12-19"), {
    view: "settlements", date: "2026-12-19", source: "", source_row: "", user: "", hour: "",
  }, "changing day keeps the standardized revision but clears old raw/user/hour context");
  assert.deepEqual(patchForDateChange(linked, "2026-12-20"), { view: "settlements" });
  assert.deepEqual(patchForDateChange(linked, "not-a-day"), {});

  const programs = {
    months: {
      "2026-11": { dates: { count: 2, ranges: [["2026-11-26", "2026-11-27"]] } },
      "2026-12": { dates: { count: 1, ranges: [["2026-12-01", "2026-12-01"]] } },
    },
  };
  assert.equal(monthTargetDate(programs, "2026-11"), "2026-11-27");
  assert.equal(monthTargetDate(programs, "2026-10"), null);
  assert.deepEqual(patchForMonthChange(linked, programs, "2026-12"), {
    view: "settlements", date: "2026-12-01", source: "", source_row: "", user: "", hour: "",
  });
  assert.deepEqual(patchForMonthChange(linked, programs, "2026-10"), {});

  assert.deepEqual(patchForRawFileChoice(linked, effective), {
    view: "settlements", revision: "", source: effective, source_row: "",
  }, "choosing another raw file is raw-only, retains date/user/hour and clears the old worksheet row");
  assert.deepEqual(patchForRawOnly(linked), { view: "settlements", revision: "" },
    "raw-only keeps the requested source and its worksheet row for locating");
  assert.deepEqual(patchForEffectiveRaw(linked, effective), {
    view: "settlements", source: effective, source_row: "",
  }, "viewing the effective raw file keeps the standardized revision");
  assert.deepEqual(patchForRevisionChoice(linked, "163"), {
    view: "settlements", revision: "163", source: "", source_row: "",
  }, "choosing a standardized revision drops the old raw selection");
  assert.deepEqual(patchForRevisionChoice(linked, "abc"), {});
  assert.deepEqual(patchForClearSourceRow(linked), { view: "settlements", source_row: "" });
  const noRow = stateFor({ date: "2026-12-20", revision: "164", hour: "9", user: "U1" });
  assert.deepEqual(patchForClearSourceRow(noRow), { view: "settlements" });
  assert.deepEqual(patchForHourChoice(linked, 14), { view: "settlements", hour: "14" });
  assert.deepEqual(patchForHourChoice(linked, 24), {});
  assert.deepEqual(patchForUserChoice(linked, "U2"), {
    view: "settlements", user: "U2", source_row: "",
  }, "a worksheet row from another user is stale");
  assert.deepEqual(patchForUserChoice(linked, "U1"), { view: "settlements", user: "U1" });
  assert.deepEqual(patchForUserChoice(linked, ""), {});
});

test("capability planning enables only the supported raw extension and preserves generic originals", () => {
  const facts = (code, name, meter_scope) => ({
    code, name, workbench: true, meter_scope, forward: true, machine_learning: false,
  });
  const guangdong = presentationForMarket(facts("guangdong", "广东", "settlement_user"), "广东零售");
  const hainan = presentationForMarket(facts("hainan", "海南", "hainan_user_rollup"), "海南零售");
  const unknown = presentationForMarket(facts("new_province", "新市场", "regional_rollup"), "新盘");

  assert.deepEqual(originalExtensionPlan(guangdong.originalExtension), {
    kind: "generic-cells", dedicated: false, strategy: "interval-sources",
  });
  assert.deepEqual(originalExtensionPlan(hainan.originalExtension), {
    kind: "file-versions", dedicated: true, strategy: "market-archive",
  });
  assert.deepEqual(originalExtensionPlan(unknown.originalExtension), {
    kind: "none", dedicated: false, strategy: "none",
  });
  assert.deepEqual(originalExtensionPlan("unrecognized"), { kind: "none", dedicated: false, strategy: "none" });
  assert.deepEqual(originalExtensionPlan(null), { kind: "none", dedicated: false, strategy: "none" });
});

test("raw-only intent survives date/month cleanup without leaking into a normal date-only standard link", () => {
  const rawOnly = stateFor({ date: "2026-12-20", source: raw });
  const changed = patchForDateChange(rawOnly, "2026-12-19");
  assert.deepEqual(changed, {
    view: "settlements", date: "2026-12-19", source: "", source_row: "", user: "", hour: "",
  });
  const afterCleanup = stateFor({ date: changed.date });
  assert.equal(afterCleanup.mode, "unset");
  assert.ok(defaultStandardPatch(afterCleanup, catalog), "a fresh date-only link still receives the standard default");

  const keepRaw = rawIntentAfterAction(false, rawOnly, { type: "date", date: "2026-12-19" });
  assert.equal(keepRaw, true);
  const preserved = withRawIntent(afterCleanup, keepRaw);
  assert.equal(preserved.mode, "raw-only");
  assert.equal(defaultStandardPatch(preserved, catalog), null, "the shared default effect must not rewrite the raw-only intent");
  assert.deepEqual(resolveStandard(preserved, catalog), { kind: "raw-only" });
  const archive = resolveRawArchive(preserved, { date: "2026-12-19", sources: [sources[0]] });
  assert.equal(archive.selected.sha256, raw, "the archive alone may select its lone unbound file");

  assert.equal(rawIntentAfterAction(true, preserved, { type: "month", month: "2026-11", archive: null }), true);
  assert.equal(rawIntentAfterAction(true, preserved, { type: "hour", hour: 13 }), true);
  assert.equal(rawIntentAfterAction(false, rawOnly, { type: "raw-file", source: effective }), true);
  assert.equal(rawIntentAfterAction(true, preserved, { type: "revision", revision: "164" }), false);
  assert.equal(rawIntentAfterAction(true, preserved, { type: "effective-raw", source: raw }), false);
  assert.equal(rawIntentAfterAction(true, stateFor({ date: "2026-12-19", revision: "164" }), { type: "date", date: "2026-12-18" }), false);
  assert.equal(rawIntentAfterAction(true, stateFor({ date: "2026-12-19", revision: "164" }), { type: "hour", hour: 2 }), false);
  assert.equal(withRawIntent(afterCleanup, false), afterCleanup);
});

test("settlement request builders stay on the passed market and never carry a portfolio filter", () => {
  assert.equal(settlementCatalogUrl("hainan"), "/api/catalog?market=hainan");
  assert.equal(settlementDayUrl("hainan", "2026-12-20", 164), "/api/day?market=hainan&date=2026-12-20&revision=164");
  assert.equal(settlementIntervalUrl("hainan", "2026-12-20", 164, 9),
    "/api/interval?market=hainan&date=2026-12-20&revision=164&hour=9");
  const userInterval = new URL(settlementIntervalUrl("test_market", "2026-12-01", 3, 13, "U 1"), "https://example.test");
  assert.equal(userInterval.pathname, "/api/interval");
  assert.equal(userInterval.searchParams.get("market"), "test_market");
  assert.equal(userInterval.searchParams.get("user_code"), "U 1");
  assert.equal(userInterval.searchParams.has("portfolio"), false);

  assert.equal(marketArchiveCatalogUrl("test_market", stateFor({ date: "2026-12-01", revision: "3", source: raw })),
    "/api/markets/test_market/settlements?date=2026-12-01&revision=3");
  assert.equal(marketArchiveCatalogUrl("test_market", stateFor({ date: "2026-12-01", source: raw })),
    "/api/markets/test_market/settlements?date=2026-12-01");
  assert.equal(marketArchiveCatalogUrl("test_market", stateFor({ date: "2026-12-01", revision: "abc" })),
    "/api/markets/test_market/settlements?date=2026-12-01");
  assert.equal(marketArchiveCatalogUrl("test_market", stateFor({ revision: "3" })),
    "/api/markets/test_market/settlements");

  const readings = new URL(rawReadingsUrl("test_market", raw, {
    date: "2026-12-01", userCode: "U 1", sourceRow: 12, offset: 8, limit: 8,
  }), "https://example.test");
  assert.equal(readings.pathname, "/api/markets/test_market/settlements/" + raw + "/readings");
  assert.equal(readings.searchParams.get("market"), null);
  assert.equal(readings.searchParams.get("portfolio"), null);
  assert.equal(readings.searchParams.get("user_code"), "U 1");
  assert.equal(readings.searchParams.get("source_row"), "12");
  assert.equal(readings.searchParams.get("q"), null);
  const search = new URL(rawReadingsUrl("test_market", raw, { date: "2026-12-01", q: "名称", offset: 0, limit: 8 }), "https://example.test");
  assert.equal(search.searchParams.get("q"), "名称");
  assert.equal(search.searchParams.get("user_code"), null);
});
