import assert from "node:assert/strict";
import test from "node:test";
import {
  actualHours,
  actualsTsv,
  clipboardMwh,
  orderActualDays,
} from "../src/portfolio/actuals-matrix.ts";

test("actuals TSV keeps 24 ordered hours as rows, dates as columns, blanks and real zeros", () => {
  const older = {
    date: "2026-12-17",
    observed_mwh: "259.2446",
    values: [null, "0", "-0.0004", ...Array(21).fill("12.345")],
  };
  const newer = {
    date: "2026-12-18",
    observed_mwh: "12345.6789",
    values: ["12345.6789", ...Array(23).fill("")],
  };
  const input = [newer, older];
  assert.deepEqual(orderActualDays(input).map((day) => day.date), ["2026-12-17", "2026-12-18"]);
  assert.equal(input[0], newer);

  const lines = actualsTsv(input).split("\n");
  assert.equal(lines.length, 26);
  assert.equal(lines[0], ["时段", "2026-12-17", "2026-12-18"].join("\t"));
  const firstHour = lines[1].split("\t");
  const secondHour = lines[2].split("\t");
  const thirdHour = lines[3].split("\t");
  const fourthHour = lines[4].split("\t");
  const fifthHour = lines[5].split("\t");
  assert.equal(firstHour.length, 3);
  assert.equal(secondHour.length, 3);
  assert.equal(firstHour[0], "00:00");
  assert.equal(firstHour[1], "");
  assert.equal(firstHour[2], "12345.679");
  assert.equal(secondHour[0], "01:00");
  assert.equal(secondHour[1], "0.000");
  assert.equal(secondHour[2], "");
  assert.equal(thirdHour[0], "02:00");
  assert.equal(thirdHour[1], "0.000");
  assert.equal(thirdHour[2], "");
  assert.equal(fourthHour[0], "03:00");
  assert.equal(fourthHour[1], "12.345");
  assert.equal(fourthHour[2], "");
  assert.equal(fifthHour[0], "04:00");
  assert.deepEqual(
    lines.slice(1, 25).map((line) => line.split("\t")[0]),
    actualHours,
  );
  assert.equal(lines[25], ["到件日总量", "259.245", "12345.679"].join("\t"));
  assert.equal(clipboardMwh("-0.0004"), "0.000");
  assert.equal(clipboardMwh("1234.5"), "1234.500");
});

test("daily readings keep a missing subtotal blank and preserve measured zero", () => {
  const rows = actualsTsv([
    { date: "2026-12-17", observed_mwh: null, values: Array(24).fill(null) },
    { date: "2026-12-18", observed_mwh: "0", values: Array(24).fill("0") },
  ]).split("\n");
  assert.deepEqual(rows.at(-1).split("\t"), ["到件日总量", "", "0.000"]);
});
