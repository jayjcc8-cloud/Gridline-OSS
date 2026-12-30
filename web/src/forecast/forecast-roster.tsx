import { useState } from "react";
import { useUserNames } from "../shared/api";

import type { RosterPreview } from "./forecast-api";

export function DeliveryRoster({preview, stopped, onToggle, busy = false, segmented = false}: {
  preview: RosterPreview; stopped: Set<string>; onToggle: (code: string) => void; busy?: boolean; segmented?:boolean;
}) {
  const {members, excluded, gaps, days} = preview;
  const [filter, setFilter] = useState("members");
  const [term, setTerm] = useState("");
  const {names} = useUserNames(preview.market, preview.settlement_revision);
  const missing = Object.keys(gaps).filter(code => !stopped.has(code)).length;
  const modeled = members.length - missing - stopped.size;
  const complete = segmented ? "全天样本齐全" : stopped.size ? "按样本预测" : "参与计算";
  const outside = Object.keys(excluded);
  const category = days.length || filter === "stopped" ? filter : "members";
  const candidates = category === "excluded" ? outside : members;
  const search = term.trim().toLocaleLowerCase();
  const name = (code: string) => preview.names[code] || names?.[code] || "";
  const codes = candidates.filter(code => (category !== "stopped" || stopped.has(code)) && (category !== "missing" || (!stopped.has(code) && gaps[code])) &&
    (category !== "covered" || (!stopped.has(code) && !gaps[code])) && (code + " " + name(code)).toLocaleLowerCase().includes(search));
  return <section className="delivery-roster" aria-label="交付日预测名单">
    <h3>交付日预测名单 · {members.length} 户</h3>
    <p>{preview.delivery_date}　{preview.portfolio}　<span className="muted">名单批次 {preview.baseline_id}</span></p>
    {!members.length && <p>该交付日没有生效的代理关系，请核对名单适用期间。</p>}
    {days.length > 0 && <><p role="status"><strong>{complete} {modeled} 户</strong>　名单内缺样本 {missing} 户　名单外已剔除 {outside.length} 户</p>
      {days.length > 1 && <details><summary>逐日覆盖</summary><table><thead><tr><th>参考日</th><th>名单内完整</th><th>名单内缺口</th><th>名单外剔除</th></tr></thead>
        <tbody>{days.map(d=><tr key={d.date}><th>{d.date}</th><td>{d.covered}</td><td>{d.missing}</td><td>{d.excluded}</td></tr>)}</tbody></table></details>}</>}
    {stopped.size > 0 && <p role="status"><strong>当日停产 {stopped.size} 户</strong> · 这些用户的全天预测电量按 0 MWh 计。</p>}
    <details><summary>核对用户明细 · 停产剔除 / 恢复</summary>
      <div className="roster-filters"><label>用户范围<select value={category} onChange={e=>setFilter(e.target.value)}>
        <option value="members">交付日名单（{members.length}）</option>
        <option value="stopped">当日停产（{stopped.size}）</option>
        {!!days.length && <><option value="covered">{segmented ? complete : "按样本预测"}（{modeled}）</option>
          <option value="missing">名单内缺样本（{missing}）</option><option value="excluded">名单外已剔除（{outside.length}）</option></>}
      </select></label><label>查找用户<input type="search" value={term} onChange={e=>setTerm(e.target.value)}/></label></div>
      <div className="roster-scroll"><table aria-label="预测名单用户明细"><thead><tr><th>户号</th><th>企业名称</th><th>样本状态</th><th>交付日操作</th></tr></thead>
        <tbody>{codes.map(code=><tr key={code}><td>{code}</td><td>{name(code) || "—"}</td>
          <td>{category === "excluded" ? "名单外 · " + excluded[code].join("、") : stopped.has(code) ? "停产 · 全天 0 MWh" : gaps[code] ?
            Object.entries(gaps[code]).map(([day,why])=>day+" "+why).join("、") : days.length ? "参与计算" : "待选参考日"}</td>
          <td>{category !== "excluded" && <button type="button" className="link-btn" disabled={busy}
            aria-label={(stopped.has(code) ? "恢复预测 " : "停产剔除 ") + code} onClick={() => onToggle(code)}>
            {stopped.has(code) ? "恢复预测" : "停产剔除"}</button>}</td></tr>)}</tbody>
      </table>{!codes.length && <p>没有符合条件的用户。</p>}</div>
    </details>
  </section>;
}
