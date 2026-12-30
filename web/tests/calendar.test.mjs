import assert from "node:assert/strict";
import test from "node:test";
import { beijingInput, shiftDay } from "../src/shared/time.ts";

test("dates around midnight in China and leap days stay in the delivery calendar", () => {
  assert.equal(beijingInput("2026-12-31T16:00:00Z").slice(0,10), "2027-01-01");
  assert.equal(shiftDay("2027-01-01", -1), "2026-12-31");
  assert.equal(shiftDay("2024-03-01", -1), "2024-02-29");
  assert.equal(shiftDay("2026-02-29", 1), "");
  assert.equal(shiftDay("0001-01-01", -1), "");
  assert.equal(shiftDay("9999-12-31", 1), "");
});
