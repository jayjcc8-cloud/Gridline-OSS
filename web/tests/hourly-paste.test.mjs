import assert from "node:assert/strict";
import test from "node:test";
import { mwhInputPattern, readHourlyPaste, sameMwh } from "../src/shared/hourly-paste.ts";

test("energy comparison distinguishes missing values and preserves differences beyond float precision", () => {
  for (const [left, right] of [[null, ""], ["000.0", "-.00"], ["1.", "+001.000"], ["-.001", "-00.00100"]]) {
    assert.ok(sameMwh(left, right), `${left} should equal ${right}`);
  }
  for (const [left, right] of [[null, "0"], ["", "-0"], ["-.014", "0.014"], ["1.00000000000000001", "1.00000000000000002"]]) {
    assert.ok(!sameMwh(left, right), `${left} differs from ${right}`);
  }
});

test("horizontal and vertical selections preserve exact hourly decimals", () => {
  const day = Array.from({length: 24}, (_, hour) => `${hour}.12345678901234567890`);
  assert.deepEqual(readHourlyPaste(day.join("\t"), 0), day);
  assert.deepEqual(readHourlyPaste(day.join("\r\n") + "\r\n", 0), day);
  assert.deepEqual(readHourlyPaste(" 1,023.456700\r\n-0.01230", 22), ["1023.456700", "-0.01230"]);
  const formPattern = new RegExp(`^(?:${mwhInputPattern})$`, "v");
  for (const value of ["-0.10", "+.4", "100.", "0", ...day]) assert.match(value, formPattern);
});

test("invalid clipboard blocks keep positions and never truncate, skip, or coerce a cell", () => {
  assert.throws(() => readHourlyPaste("1\t2", 23), /超出/);
  assert.throws(() => readHourlyPaste(Array(24).fill("1").join("\t"), 1), /超出/);
  for (const raw of ["\t0", "1\t", "1\n\n", "1\t\t3", "1\n \n3", ""]) {
    assert.throws(() => readHourlyPaste(raw, 0), /为空/);
  }
  assert.throws(() => readHourlyPaste("1\t2\n3\t4", 0), /单行或单列/);
  for (const raw of ["NaN", "1,2", "12:00", "Infinity", "=1+2", "1e3", "—"]) {
    assert.throws(() => readHourlyPaste(`0\n${raw}`, 11), /12:00 的电量格式无效/);
  }
});
