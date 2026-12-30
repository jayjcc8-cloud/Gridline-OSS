import { useState } from "react";
import { clock, monitorPollMs, useQuery } from "../shared/api";
import { QueryStatus } from "../shared/query-status";
import { prettyDateTime } from "../shared/time";
import "./weather-extremes.css";

type RiskMetric = "temperature_c" | "precipitation_mm" | "wind_speed_10m_ms";
type Kind = "heat" | "cold" | "rain" | "wind";
type Rule = {
  kind:Kind; label:string; metric:RiskMetric; operator:string; threshold:string; unit:string;
  reference:string; url:string; assessed:number; hits:number; missing:number; incompatible:number;
  extreme:{date:string;hour:number;value:string;source_version:string;model:string}|null;
};
type Event = {kind:Kind; date:string; start_hour:number; end_hour:number; peak_hour:number; peak:string;
  model:string; source_version:string; available_at:string; issued_at:string|null; interval_hours:number; issue_basis:string|null;
  availability_basis:string};
type Result = {city_name:string; hours:number; rules:Rule[]; events:Event[]};
type Props = {
  market:string; city:string; cityName?:string; mode:"history"|"forecast"; run:string|null;
  date:string; dates:readonly string[]; start?:string; end?:string;
  refreshKey?:number;
  inspect:(iso:string,hour:number,metric:RiskMetric,start:string,end:string)=>void;
};

function priorWeek(date:string) {
  const day=new Date(date+"T00:00:00Z");
  day.setUTCDate(day.getUTCDate()-6);
  return day.toISOString().slice(0,10);
}

export function WeatherExtremes(props:Props) {
  const {mode,date,start,end,dates}=props;
  if (!date || !dates.length) return <p className="notice">该城市当前来源暂无可筛查的气象档案。</p>;
  const first=mode==="forecast" ? dates[0] : priorWeek(date);
  const last=mode==="forecast" ? dates[dates.length-1] : date;
  return <Screen {...props} start={start || first} end={end || last}/>;
}

function Screen({market,city,cityName,mode,run,start,end,refreshKey,inspect}:Props & {start:string; end:string}) {
  const query=new URLSearchParams({view:"weather_extremes",market,city,weather_mode:mode,start,end});
  if (mode==="forecast" && run) query.set("run",run);
  const result=useQuery<Result>("/api/monitor/day?"+query,undefined,monitorPollMs,refreshKey);
  const data=result.data;
  const basis=mode==="forecast" ? "所选预报批次" : "历史格点";
  return <section className="weather-extremes" aria-label="极端气象监测">
    <header><div><h3>极端气象监测</h3><small>{cityName || data?.city_name || city}格点 · {basis} · 北京时间</small></div>
      <span>{start===end ? start : start+" 至 "+end}</span></header>
    {result.error && data && <p className="notice error" role="alert">更新失败，以下为上次核查结果。
      {result.error} <button type="button" onClick={result.refresh}>重新核查</button></p>}
    {data ? <RiskResults key={query.toString()} data={data} inspect={(iso,h,metric)=>inspect(iso,h,metric,start,end)}/> :
      <QueryStatus error={result.error} retry={result.retry} loading="正在核查区间内的气象记录…"/>}
  </section>;
}

function RiskResults({data,inspect}:{data:Result;inspect:(iso:string,hour:number,metric:RiskMetric)=>void}) {
  const [kind,setKind]=useState<Kind|null>(null), [requested,setPage]=useState(0);
  const visibleRules=data.rules.filter(r=>!kind || r.kind===kind);
  const rows=data.events.filter(e=>!kind || e.kind===kind);
  const perPage=5, pageCount=Math.ceil(rows.length/perPage), page=Math.max(0,Math.min(requested,pageCount-1));
  const affected=visibleRules.some(r=>r.assessed>0);
  const incomplete=visibleRules.some(r=>r.missing>0 || r.incompatible>0);
  const selected=kind && visibleRules[0];
  return <>
    <div className="risk-screens">{data.rules.map(rule=><button type="button" key={rule.kind} aria-pressed={kind===rule.kind}
      onClick={()=>{setKind(kind===rule.kind ? null : rule.kind);setPage(0);}}>
      <span>{rule.label} <small>{rule.operator} {rule.threshold} {rule.unit}{rule.kind==="rain" && "/1 h"}</small></span>
      <b className={rule.hits ? "risk-hit" : ""}>{rule.hits ? rule.hits+" 个时次" : rule.assessed ? "未触发" : "无法判定"}</b>
      {rule.extreme && <small>{rule.kind==="cold" ? "最低" : "最高"} {rule.extreme.value} {rule.unit}</small>}
      <small>可判断 {rule.assessed.toLocaleString()} / {data.hours.toLocaleString()} 时次</small>
    </button>)}</div>
    {selected && selected.extreme && <p className="risk-empty">区间{selected.kind==="cold" ? "最低" : "最高"}值　<button
      type="button" className="risk-inspect" onClick={()=>{const v=selected.extreme!;inspect(v.date,v.hour,selected.metric);}}>
      {selected.extreme.date} {clock(selected.extreme.hour)}　{selected.extreme.value} {selected.unit} ↗</button>　{selected.extreme.model}</p>}
    {rows.length ? <><div className="risk-event-table"><table><thead><tr><th>达到阈值的时次</th><th>指标</th><th>极值</th><th>来源</th></tr></thead>
      <tbody>{rows.slice(page*perPage,(page+1)*perPage).map(row=>{
        const rule=data.rules.find(r=>r.kind===row.kind)!;
        return <tr key={[row.kind,row.date,row.start_hour].join("-")}><td>{row.date} <br/>{clock(row.start_hour)}
          {row.start_hour!==row.end_hour && "–"+clock(row.end_hour)}</td><td>{rule.label}</td>
          <td><button className="risk-inspect" type="button" onClick={()=>inspect(row.date,row.peak_hour,rule.metric)}
            aria-label={"查看"+row.date+" "+clock(row.peak_hour)+" "+rule.label+"曲线"}>{row.peak} {rule.unit} ↗</button>
            <small>{clock(row.peak_hour)}</small></td>
          <td><details><summary>{row.model==="gfs_global"?"GFS":row.model}</summary>{row.interval_hours} h · {row.source_version}<br/>
            {row.issued_at && <>{row.issue_basis==="retrieval" ? "取回" : "起报"} {prettyDateTime(row.issued_at,true)}<br/></>}
            可用 {prettyDateTime(row.available_at,true)} · {row.availability_basis}</details></td></tr>;
      })}</tbody></table></div>
      {pageCount>1 && <div className="risk-paging"><span>{rows.length} 段 · 第 {page+1} / {pageCount} 页</span>
        <button type="button" disabled={!page} onClick={()=>setPage(page-1)}>上一页</button>
        <button type="button" disabled={page+1>=pageCount} onClick={()=>setPage(page+1)}>下一页</button></div>}</> :
      <p className="risk-empty" role="status">{affected ? "可判断的时次均未达到所选阈值。" : "所选时段缺少可用于判断的读数。"}
        {incomplete && affected && " 其余时次覆盖不全。"}</p>}
    <details className="risk-method"><summary>筛查口径与资料覆盖</summary>
      <p>本城市格点按北京时间逐个整点筛查。相邻命中时次按日归组。阈值用于交易监测，各地气象预警以当地气象台发布为准。</p>
      <p>气温取 2 米格点值，风速取 10 米格点值，雨量取整点前 1 小时累计。稀疏预报只评估归档时次，较长间隔的降水跳过小时雨量筛查。</p>
      <ul>{data.rules.map(r=><li key={r.kind}>{r.label} · 缺少读数 {r.missing.toLocaleString()} 时次
        {r.incompatible>0 && " · 粒度不符 "+r.incompatible.toLocaleString()+" 时次"} · <a href={r.url} target="_blank" rel="noreferrer">{r.reference}</a></li>)}</ul>
    </details>
  </>;
}
