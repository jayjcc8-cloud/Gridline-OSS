import { useEffect, useRef, useState } from "react";
import { clock, intervalLabel, mwh, useQuery, type Value } from "../shared/api";
import { HourlyCurve } from "../shared/hourly-curve";
import type { Series } from "../shared/hourly-curve";
import { marketLink, updatePageQuery, usePageQuery } from "../app/navigation";
import type { Market } from "../app/navigation";
import { QueryStatus } from "../shared/query-status";

const flagNames = {
  missing_hours:"缺时段", daily_check:"日合计待核", invalid:"记录无效", negative:"负读数",
  zero:"全天零电量", high:"用量偏高", low:"用量偏低",
};
type Flag = keyof typeof flagNames;
type Grain = "meter_point" | "settlement_user";
type Identity = Record<string,string>;
type Reading = {
  identity:Identity; user_code:string; account:string | null; meter:string | null; user_name:string | null;
  meter_name:string | null; flags:Flag[]; received_hours:number;
  reported_mwh:Value; observed_mwh:Value; reference_mwh:Value; difference_mwh:Value; reference_count:number;
};
type Source = {
  file:string | null; sheet:string | null; row:number | null; recorded_row:number | null;
  sha256:string | null; evidence:"original" | "reconstructed" | "unlocated";
};
type Point = Reading & {
  sources:Source[]; reference_days:{date:string; mwh:Value}[];
  hours:{hour:number; current_mwh:Value; reference_mwh:Value; difference_mwh:Value}[];
};
type Results = {
  granularity:Grain; identity_fields:string[];
  summary:{total_points:number; flagged_points:number; affected_users:number; flag_counts:Partial<Record<Flag,number>>};
  matching_points:number; offset:number; rows:Reading[];
};
type Context = {market:Market; date:string; revision:number; trial?:boolean};
const pageSize = 6;
export const clearedInspection = {check_user_code:"",check_account:"",check_meter:"",check_hour:""};

function recordQuery({market,date,revision}:Context, fields:Record<string,string>) {
  return "/api/monitor/day?"+new URLSearchParams({view:"meters",market,date,revision:String(revision),...fields});
}
function signed(value:Value) {
  return (value !== null && Number(value)>0 ? "+" : "")+mwh(value);
}
function findings(row:Reading) {
  if (row.flags.length) return row.flags.map(flag=>flagNames[flag]).join(" · ");
  if (row.reference_count<3) return "参考不足 "+row.reference_count+"/3";
  return Number(row.reference_mwh)===0 ? "参考均值为零" : "阈值内";
}

function PointEvidence({point,context,grain}: {point:Point; context:Context; grain:Grain}) {
  const params=usePageQuery();
  const hours=point.hours;
  const firstIssue=hours.find(h=>h.current_mwh===null || Number(h.current_mwh)<0);
  const peak=hours.reduce((top,h)=>Math.abs(Number(h.difference_mwh))>Math.abs(Number(top.difference_mwh)) ? h : top);
  const picked=params.get("check_hour");
  const reading=hours[picked && /^(?:[0-9]|1[0-9]|2[0-3])$/.test(picked) ? Number(picked) : firstIssue?.hour ?? peak.hour];
  const choose=(h:number)=>updatePageQuery({check_hour:String(h)});
  const isPoint=grain==="meter_point";
  const title=isPoint?"计量点":"用户结算";
  const series:Series[]=[{label:isPoint?"本点实绩":"本户实绩",tone:"actual",points:hours.map(h=>h.current_mwh)}];
  if (point.reference_count===3) series.push({label:"同日型均值",tone:"benchmark",points:hours.map(h=>h.reference_mwh)});
  const fields={date:context.date,revision:String(context.revision),user:point.user_code,hour:String(reading.hour)};
  const source=point.sources[0];
  const pinnedRow:Record<string,string>=isPoint && source?.evidence==="original" && source.sha256 && source.row ?
    {source:source.sha256,source_row:String(source.row)} : {};
  const original=marketLink(context.market,{view:"settlements",...fields,...pinnedRow});
  return <>
    <div className="meter-identity"><strong>{(isPoint && (point.meter_name || point.meter)) || point.user_name || point.user_code}</strong>
      {isPoint && <span>{point.user_name || point.user_code}</span>}</div>
    <div className="meter-identifiers"><span>用户 {point.user_code}</span>{isPoint && <><span>户号 {point.account}</span><span>点号 {point.meter}</span></>}</div>
    <dl className="meter-evidence-values">
      {isPoint && <div><dt>原表日电量</dt><dd>{mwh(point.reported_mwh)}</dd></div>}
      <div><dt>已到 {point.received_hours} 段合计</dt><dd>{mwh(point.observed_mwh)}</dd></div>
      <div><dt>同日型日均</dt><dd>{mwh(point.reference_mwh)}</dd></div>
      <div><dt>日差额</dt><dd>{signed(point.difference_mwh)}</dd></div>
    </dl>
    {isPoint && point.flags.includes("daily_check") && <p className="meter-ref-days">原表日合计 {point.reported_mwh ?? "缺失"}，
      已到时段合计 {point.observed_mwh ?? "缺失"} MWh。</p>}
    <div className="mon-subhead"><h3>{title}逐时曲线 <small>MWh</small></h3>
      <div className="mon-legend">{series.map(s=><span key={s.tone}><i style={{background:`var(--${s.tone})`}}/>{s.label}</span>)}</div></div>
    <HourlyCurve series={series} selection={{hour:reading.hour,choose,label:title+"逐时电量"}}/>
    <div className="mon-readout"><label>时段 <select aria-label={title+"核查时段"} value={reading.hour} onChange={e=>choose(Number(e.target.value))}>
      {hours.map(h=><option key={h.hour} value={h.hour}>{intervalLabel(h.hour)}</option>)}</select></label>
      <span>原值 <b>{reading.current_mwh ?? "缺读数"}</b></span>
      <span>参考 {mwh(reading.reference_mwh)}</span><span>差额 {signed(reading.difference_mwh)} MWh</span></div>
    <p className="meter-ref-days">同日型参考 {point.reference_count}/3 天
      {point.reference_days.map(d=><span key={d.date}>{d.date}（{mwh(d.mwh)} MWh）</span>)}</p>
    <details className="meter-hours"><summary>24 段读数与差额</summary><div className="mon-scroll"><table>
      <thead><tr><th>原表时段</th><th>原值 MWh</th><th>同日型均值 MWh</th><th>差额 MWh</th></tr></thead>
      <tbody>{hours.map(h=><tr key={h.hour}><th scope="row">{clock(h.hour)}</th>
        <td>{h.current_mwh ?? "缺读数"}</td><td>{mwh(h.reference_mwh)}</td><td>{signed(h.difference_mwh)}</td></tr>)}</tbody>
    </table></div></details>
    <footer className="meter-source">{point.sources.map((s,i)=><span key={i}>{s.file?.split("/").pop() || "文件名未登记"}
      {s.sheet && " · "+s.sheet}{s.evidence==="original" && s.row ? " · 原表第 "+s.row+" 行" :
        s.evidence==="reconstructed" ? " · 重建文件" : " · 原行未定位"}</span>)}
      <a href={original}>{pinnedRow.source_row ? "核对原表第 "+pinnedRow.source_row+" 行" : "核对该户结算来源"}</a>
      <a href={marketLink(context.market,{view:"profiles",...fields})}>查看用户档案</a></footer>
  </>;
}

function RecordEvidence({identity,context,grain,close}: {identity:Identity;context:Context;grain:Grain;close:()=>void}) {
  const query=useQuery<{point:Point}>(recordQuery(context,identity));
  const title=grain==="meter_point"?"计量点核查明细":"用户结算核查明细";
  const element=useRef<HTMLElement>(null);
  useEffect(()=>{element.current?.focus();},[]);
  return <section ref={element} id="meter-point-detail" className="meter-detail" tabIndex={-1} aria-label={title}>
    <header className="meter-detail-head"><h3>{title}</h3><button type="button" className="link-btn" onClick={close}>收起明细</button></header>
    {query.data ? <PointEvidence point={query.data.point} context={context} grain={grain}/> :
      <QueryStatus loading="读取分时电量与参考日原值…" error={query.error} retry={query.retry}/>}
  </section>;
}

export function SettlementInvestigation({context,checkedAt}: {context:Context;checkedAt?:number}) {
  const params=usePageQuery();
  const flag=params.get("check_flag") || "flagged", q=params.get("check_q") || "";
  const requestedOffset=Number(params.get("check_offset"));
  const offset=Number.isSafeInteger(requestedOffset) && requestedOffset>0 ? requestedOffset : 0;
  const [input,setInput]=useState(q);
  const opener=useRef<HTMLButtonElement | null>(null);
  const query=useQuery<Results>(recordQuery(context,{flag,q,offset:String(offset),limit:String(pageSize)}),undefined,undefined,checkedAt);
  const data=query.data, s=data?.summary, isPoint=data?.granularity==="meter_point";
  const unit=isPoint?"点":"户", record=isPoint?"计量点":"结算记录";
  const count=(n?:number)=>n===undefined ? "" : "（"+n+" "+unit+"）";
  const selected:Identity={};
  for (const key of data?.identity_fields ?? []) {
    const value=params.get("check_"+key);
    if (value) selected[key]=value;
  }
  const complete=data?.identity_fields.every(key=>selected[key]);
  function filter(fields:Record<string,string>) { updatePageQuery({...clearedInspection,check_offset:"",...fields}); }
  function close() { updatePageQuery(clearedInspection); opener.current?.focus({preventScroll:true}); }
  function openRecord(identity:Identity) {
    const fields:Record<string,string>={...clearedInspection,tab:"records",date:context.date,revision:String(context.revision)};
    for (const [key,value] of Object.entries(identity)) fields["check_"+key]=value;
    updatePageQuery(fields);
  }
  return <section className="panel meter-monitor" aria-labelledby="meter-monitor-title">
    <div className="panel-head"><h2 id="meter-monitor-title">{data ? record+"异常监控" : "结算异常监控"}</h2>
      <span>{context.date} · 修订 {context.revision}{context.trial && " · 试算"}</span></div>
    {s && <p className="meter-summary">到件 <b>{s.total_points}</b> {unit}<span>异常 <strong>{s.flagged_points}</strong> {unit}</span>
      {isPoint ? <>涉及 <b>{s.affected_users}</b> 户</> : "分户原件核查，另计负读数，同户去重"}</p>}
    <form className="mon-table-tools meter-tools" onSubmit={e=>{e.preventDefault();filter({check_q:input.trim()});}}>
      <label>核查范围 <select value={flag} onChange={e=>filter({check_flag:e.target.value})}>
        <option value="flagged">全部异常{count(s?.flagged_points)}</option>
        {Object.entries(s?.flag_counts ?? {}).map(([key,n])=><option key={key} value={key}>{flagNames[key as Flag]}{count(n)}</option>)}
        <option value="all">全部到件{count(s?.total_points)}</option></select></label>
      <label>查{record} <input type="search" value={input} maxLength={128} placeholder={isPoint?"点号、户号或名称":"用户编码或名称"} onChange={e=>setInput(e.target.value)}/></label>
      <button className="btn" type="submit">查询</button>
      {q && <button className="link-btn" type="button" onClick={()=>{setInput("");filter({check_q:""});}}>清除搜索</button>}
    </form>
    {query.error && data && <p role="alert" className="notice error">结算核查更新失败。{query.error} <button onClick={query.refresh}>重试</button></p>}
    {!data ? <QueryStatus loading="读取结算记录与异常…" error={query.error} retry={query.retry}/> : <>
      {data.rows.length ? <div className="mon-scroll"><table className="meter-list"><thead><tr>
        <th scope="col">{isPoint ? "计量点 / 用户" : "企业 / 用户编码"}</th><th scope="col">核查项</th><th scope="col">已到 MWh</th><th scope="col">同日型均值</th><th scope="col">差额 MWh</th></tr></thead>
        <tbody>{data.rows.map(row=>{
          const open=!!complete && data.identity_fields.every(k=>row.identity[k]===selected[k]);
          return <tr key={JSON.stringify(row.identity)} className={open?"selected":undefined}><td>
            <button type="button" aria-expanded={open} aria-controls={open?"meter-point-detail":undefined} onClick={e=>{
              if (open) { close(); return; } opener.current=e.currentTarget;openRecord(row.identity);
            }}><b>{isPoint ? row.meter : row.user_name || row.user_code}</b><small>{isPoint ? row.user_name || row.user_code : row.user_code}</small></button></td>
            <td>{findings(row)}</td><td>{mwh(row.observed_mwh)}</td>
            <td>{row.reference_count<3 ? "参考 "+row.reference_count+"/3" : mwh(row.reference_mwh)}</td><td>{signed(row.difference_mwh)}</td></tr>;
        })}</tbody></table></div> : <p className="mon-zero" role="status">{!data.summary.total_points?"该日期与修订尚无到件记录。":
          !data.summary.flagged_points && flag==="flagged" && !q?"已核查全部到件记录，未检出异常。":"当前筛选没有匹配记录。"}</p>}
      {(data.matching_points>0 || offset>0) && <div className="pagination">
        <span>{data.rows.length ? (data.offset+1)+"–"+(data.offset+data.rows.length)+" / " : ""}{data.matching_points} {unit}</span>
        <button type="button" disabled={!data.offset} onClick={()=>filter({check_offset:String(Math.max(0,data.offset-pageSize))})}>上一页</button>
        <button type="button" disabled={data.offset+data.rows.length>=data.matching_points} onClick={()=>filter({check_offset:String(data.offset+pageSize)})}>下一页</button></div>}
      {complete && <RecordEvidence key={JSON.stringify(selected)} identity={selected} context={context} grain={data.granularity} close={close}/>}
      <details className="hour-rule meter-rules"><summary>{record}核查口径</summary>
        {isPoint ? <p>按用户、户号和点号核对缺读数、负读数、全天 24 段为零，以及原表日合计缺失或与完整分时之和不符。</p> :
          <p>当前原件按用户提供 24 段电量，缺少独立计量点编码。可从所选用户和时段定位结算来源。</p>}
        <p>用量偏高、偏低以最近三个完整同日型的日均电量为基准，差幅超过 10% 时列入。一条记录可同时命中多项。</p></details>
    </>}
  </section>;
}
