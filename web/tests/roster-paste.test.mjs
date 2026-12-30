import {test} from "node:test";
import assert from "node:assert/strict";
import {baselinePacket} from "../src/portfolio/roster-paste.ts";

const parse=text=>JSON.parse(baselinePacket("market","自选业务盘","meter","2026-12-01","b1","原件登记","2026-11-30T12:00",text));
test("Excel 首次导入保留编号、时区、起止和来源，不预置业务盘",()=>{
  const doc=parse("01\t0001\t2026-12-01\t\r\n02\t0002\t2026-12-01\t2027-01-01\n");
  assert.equal(doc.portfolio,"自选业务盘");
  assert.equal(doc.known_at,"2026-11-30T12:00+08:00");
  assert.deepEqual(doc.records.map(r=>[r.user_code,r.valid_to]),[["0001",null],["0002","2027-01-01"]]);
  assert.equal(doc.records[1].source_row,"粘贴区第 2 行");
});
test("拒绝空白、错列、Excel 科学计数、无效日期和重复关系",()=>{
  for (const row of ["\n","01\t0001","a\t1.25E+12\t2026-12-01","a\tu\t2026-02-30","a\tu\t2026-12-01\na\tv\t2026-12-02"])
    assert.throws(()=>parse(row));
});
