import { isDay } from "../shared/time.ts";

export function baselinePacket(market:string, portfolio:string, scope:string, target:string,
    batch:string, evidence:string, knownAt:string, text:string) {
  if (!scope || !batch.trim() || !evidence.trim() || !knownAt) throw Error("请填写批次、原件依据和获知时间。");
  const seen = new Set<string>();
  const records=text.replace(/\r\n?/g,"\n").split("\n").flatMap((row, index)=>{
    if (!row.trim()) return [];
    const cells=row.split("\t").map(value=>value.trim());
    const [relation_id,user_code,valid_from,end]=cells;
    const line="第 "+(index+1)+" 行";
    if (!relation_id || !user_code || cells.length>4 || !isDay(valid_from) || (end && !isDay(end)))
      throw Error(line+"需按关系编号、用户编号、生效日、结束日排列，日期格式为 YYYY-MM-DD。");
    if ([relation_id,user_code].some(value=>/^[+-]?\d+(\.\d+)?e[+-]?\d+$/i.test(value)))
      throw Error(line+"编号出现科学计数，请从原件按文本重新复制。");
    if (seen.has(relation_id)) throw Error(line+"关系编号重复，请核对原件。");
    seen.add(relation_id);
    return [{relation_id,user_code,version:1,scope,valid_from,valid_to:end||null,source_row:"粘贴区第 "+(index+1)+" 行"}];
  });
  if (!records.length) throw Error("请粘贴至少一条有效关系。");
  return JSON.stringify({market,portfolio,batch_id:batch.trim(),kind:"baseline",baseline_date:target,
    known_at:knownAt+"+08:00",known_at_evidence:evidence.trim(),evidence:evidence.trim(),records});
}
