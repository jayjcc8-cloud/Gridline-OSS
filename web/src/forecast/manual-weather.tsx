import { useState } from "react";
import type { CSSProperties } from "react";
import { clock, mwh, useQuery, type Value } from "../shared/api";
import { ForecastWeights } from "./weather-selection";
import { prettyDateTime } from "../shared/time";
import type { ReferenceSegment, WeightEvidence } from "./forecast-api";
import { HourlyCurve } from "../shared/hourly-curve";
import type { Series } from "../shared/hourly-curve";
import { QueryStatus } from "../shared/query-status";
import { weatherFormat, weatherMetrics, weatherPoints } from "../shared/weather-metrics";
import type { WeatherMetric } from "../shared/weather-metrics";
import "./manual-weather.css";

const fields = Object.keys(weatherMetrics) as WeatherMetric[];
type WeatherDay = {
  date:string; reason:string|null; hours:({hour:number} & Record<WeatherMetric,Value>)[];
  field_hours:Record<WeatherMetric,number>; model?:string; source_version?:string;
  issued_at?:string; available_at?:string; acquired_at?:string; availability_basis?:string;
};
type Weather = WeightEvidence & {target:WeatherDay; references:WeatherDay[]; weight_basis:string};
type LoadDay = {date:string; day_type:string|null; covered:number; hours:Value[]; daily_mwh:Value; corrected_cells:number};
type Loads = {members:number; common_users:number; settlement_revision:number; target_day_type:string|null;
  unit:string; days:LoadDay[]; mean_hours:Value[]};
export type ComparisonView = "browse" | "selected" | "segments";
type Props = {
  context:{market:string;portfolio:string;scope:string;delivery_date:string;cutoff:string};
  focused:string; baseline:string; selected:string[]; shutdownCodes:string[];
  shared:string[]; midday:ReferenceSegment|null; view:ComparisonView; setView:(view:ComparisonView)=>void;
  weight?:string; weightOptions:Record<string,string>; setWeight:(basis:string)=>void; weightFromCandidate?:string;
};

function hourlyMean(curves:Value[][]) {
  return Array.from({length:24},(_,h)=>{
    const values = curves.map(points=>points[h]);
    if (!values.length || values.some(v=>v==null)) return null;
    return String(values.reduce((sum,v)=>sum+Number(v),0)/values.length);
  });
}

function dailyValue(day:WeatherDay|undefined, field:WeatherMetric) {
  if (!day || day.field_hours[field] !== 24) return null;
  const sum = weatherPoints(day, field).reduce<number>((total,v)=>total+Number(v),0);
  return field === "precipitation_mm" ? sum : sum / 24;
}

function DaySources({data}: {data:Weather}) {
  return <details className="weather-day-sources"><summary>气象批次、可用时刻与城市权重</summary>
    <ForecastWeights evidence={data}/>
    {[data.target,...data.references].map((d,i)=><div key={d.date}>
      <strong>{d.date} · {i === 0 ? "交付日预报" : "历史格点估算"}</strong>
      {d.source_version && <p>{[d.model,d.source_version].filter(Boolean).join(" · ")}</p>}
      {d.issued_at && <p>起报 {prettyDateTime(d.issued_at)}（北京）</p>}
      {d.acquired_at && <p>取回 {prettyDateTime(d.acquired_at)}（北京）</p>}
      {d.available_at && <p>可用 {prettyDateTime(d.available_at)}（北京）{d.availability_basis && " · "+d.availability_basis}</p>}
      {d.reason && <p>{d.reason}</p>}
    </div>)}
  </details>;
}

// A given reference date keeps its colour when another date is selected.
function referenceColor(date:string) {
  const hue=Math.round(Date.parse(date)/86400000*137.508)%360;
  const angle=hue<180 ? 8+hue*.28 : 82+(hue-180)*.53;
  return `hsl(${angle} ${hue<180?51:38}% ${28+hue%12}%)`;
}

export function ReferenceComparison({context,focused,baseline,selected,shared,midday,view,setView,
  weight,weightOptions,setWeight,weightFromCandidate,shutdownCodes}:Props) {
  const [showWeather,setShowWeather] = useState(false);
  const [field,setField] = useState<WeatherMetric>("temperature_c");
  const [hour,setHour] = useState(12);
  const segmented = view === "segments" && midday !== null;
  const ready = !!(shared.length && midday?.reference_dates.length);
  const basket = view === "selected" && selected.length>0;
  const dates = segmented ? [...new Set([...shared,...midday.reference_dates])].sort()
    : basket ? selected : [focused,baseline].filter(Boolean);
  const labels = dates.map((date,i)=>basket ? "已选 "+date :
    (i===0 ? "浏览日 " : "对照日 ")+date+(selected.includes(date) ? " · 已选" : ""));
  const params = new URLSearchParams(context);
  dates.forEach(d=>params.append("reference_dates",d));
  const load = useQuery<Loads>(dates.length ? "/api/forecasts/roster-preview?view=comparison&"+params : null);
  if (weight) params.set("weight_basis",weight);
  if (weightFromCandidate) params.set("weight_from_candidate",weightFromCandidate);
  const shutdowns = JSON.stringify([...shutdownCodes].sort());
  const weather = useQuery<Weather>(dates.length ? "/api/forecasts/reference-weather?"+params : null, shutdowns);
  const data = load.data, met = weather.data;
  const loadDays = dates.map(date=>data?.days.find(d=>d.date===date));
  const weatherDays = [met?.target,...dates.map(date=>met?.references.find(d=>d.date===date))];
  const unit = showWeather ? weatherMetrics[field].unit : data?.unit ?? "MWh";
  const format = showWeather ? weatherFormat : mwh;
  const formatPoint = (value:Value)=>showWeather ? weatherFormat(value===null ? null : Number(value)) : mwh(value);
  const historyLines:Series[] = dates.map((date,i)=>({
    label:labels[i], tone:i===0 ? "actual" : "benchmark",
    color:basket ? referenceColor(date) : undefined,
    points:showWeather ? weatherPoints(weatherDays[i+1],field) : loadDays[i]?.hours ?? Array(24).fill(null),
  }));
  let lines = historyLines.slice();
  if (segmented) {
    const byDate = new Map(dates.map((d,i)=>[d,historyLines[i].points]));
    const mean = (group:string[])=>hourlyMean(group.map(date=>byDate.get(date)!));
    const base = mean(shared), noon = mean(midday.reference_dates);
    lines = [{label:"全天共用基准",tone:"benchmark",points:base},
      {label:"午间替换后",tone:"actual",points:base.map((v,h)=>h>=midday.start_hour && h<midday.end_hour ? noon[h] : v)}];
  }
  if (showWeather && met) lines.unshift({label:"交付日预报",tone:"prediction",points:weatherPoints(met.target,field)});
  if (basket && dates.length>1) {
    const means = showWeather ? hourlyMean(historyLines.map(line=>line.points)) : data?.mean_hours;
    if (means) lines.push({label:"已选日等权均值",tone:"cohort",points:means});
  }
  const plot = showWeather ? weather : load;
  const band = segmented ? {start:midday.start_hour,end:midday.end_hour,label:"午间 "+clock(midday.start_hour)+"–"+clock(midday.end_hour)} : undefined;
  if (!dates.length && !segmented) return null;
  return <section className="reference-analysis" aria-label="参考日多维对照">
    <div className="reference-switch" role="group" aria-label="图表日期范围">
      <button type="button" aria-pressed={!segmented && !basket} onClick={()=>setView("browse")}>浏览与对照</button>
      <button type="button" aria-pressed={basket} disabled={!selected.length} onClick={()=>setView("selected")}>已选参考日（{selected.length}）</button>
      {midday && <button type="button" aria-pressed={segmented} onClick={()=>setView("segments")}>分段预览</button>}
    </div>
    <div className="reference-plot-tools"><div className="reference-switch" role="group" aria-label="对照指标">
      <button type="button" aria-pressed={!showWeather} onClick={()=>setShowWeather(false)}>分时负荷</button>
      <button type="button" aria-pressed={showWeather && !(segmented && field==="shortwave_radiation_w_m2")} onClick={()=>{
        if (segmented && field==="shortwave_radiation_w_m2") setField("temperature_c");
        setShowWeather(true);
      }}>逐时气象</button>
      {segmented && <button type="button" aria-pressed={showWeather && field==="shortwave_radiation_w_m2"}
        onClick={()=>{setField("shortwave_radiation_w_m2");setShowWeather(true);}}>逐时辐照</button>}
    </div>{showWeather ? <label>指标 <select aria-label="气象对照指标" value={field} onChange={e=>setField(e.target.value as WeatherMetric)}>
      {fields.map(f=><option key={f} value={f}>{weatherMetrics[f].name}（{weatherMetrics[f].unit}）</option>)}</select></label>
      : data && <span>固定可比 {data.common_users} 户 · {unit}</span>}</div>
    {segmented && !ready ? <p className="notice" role="status">请为早晚共用组和午间组各选至少一个参考日。</p> : plot.data ? <>
      <div className="ref-series">{band && <span className="ref-band-key">{band.label}</span>}{lines.map(line=><span key={line.label} className={line.tone} style={{"--line-color":line.color ?? "var(--"+line.tone+")"} as CSSProperties}>{line.label}</span>)}</div>
      <HourlyCurve series={lines} unit={unit} format={format} hourBand={band} emptyLabel={showWeather ? "截止时没有该指标的逐时读数" : "对照日期没有共同覆盖的完整户"}
        selection={{hour,choose:setHour,pointLabel:clock,label:showWeather ? "参考日逐时气象" : "同户分时负荷"}}/>
      <div className="ref-hour" aria-live="polite"><b>{clock(hour)}{segmented && (hour>=midday.start_hour && hour<midday.end_hour ? " · 午间组" : " · 早晚共用组")}</b>
        {lines.map(line=><span key={line.label}>{line.label} <strong>{line.points[hour]==null ? "—" : formatPoint(line.points[hour])+" "+unit}</strong></span>)}</div>
      {lines.length>=2 && <details className="ref-hour-ledger"><summary>{showWeather ? "逐时数值与差值" : "逐时样本电量"} · {unit}</summary>
        <div className="weather-table-scroll"><table className="reference-facts"><thead><tr><th>时间</th>
          {lines.map(line=><th key={line.label}>{line.label}</th>)}{showWeather && !basket && !segmented && <th>交付减浏览</th>}</tr></thead>
          <tbody>{lines[0].points.map((v,h)=>{
            const other = lines[1].points[h];
            return <tr key={h}><th>{clock(h)}</th>{lines.map(line=><td key={line.label}>{formatPoint(line.points[h])}</td>)}
              {showWeather && !basket && !segmented && <td>{v==null || other==null ? "—" : weatherFormat(Number(v)-Number(other))}</td>}</tr>;
          })}</tbody></table></div></details>}
    </> : <QueryStatus error={plot.error} retry={plot.retry} loading={showWeather ? "读取截止时可用的天气…" : "核对同户负荷…"}/>}
    <div className="ref-facts-heading"><h4>选日依据</h4>
      <label>城市权重 <select aria-label="城市权重" value={weight ?? met?.weight_basis ?? ""} onChange={e=>setWeight(e.target.value)}>
        {!weight && !met && <option value="" disabled>{weightFromCandidate ? "沿用候选权重" : "组合默认权重"}</option>}
        {Object.entries(weightOptions).map(([basis,label])=><option key={basis} value={basis}>{label}</option>)}
      </select></label></div>
    <div className="weather-table-scroll"><table className="reference-facts" aria-label="参考日多维指标">
      <thead><tr><th>指标</th>{[context.delivery_date,...dates].map((date,i)=>
        <th key={i} scope="col"><small>{i===0 ? "交付日" : segmented ? [shared.includes(date) && "早晚",midday.reference_dates.includes(date) && "午间"].filter(Boolean).join("、")
          : basket ? "已选参考日" : i===1 ? "浏览日" : "对照日"}</small>{date}</th>)}</tr></thead>
      <tbody><tr><th>日型</th><td>{data?.target_day_type ?? "—"}</td>{loadDays.map((d,i)=><td key={i}>{d?.day_type ?? "—"}</td>)}</tr>
        <tr><th>完整样本 / 名单户数</th><td>{data ? data.members+" 户" : "—"}</td>
          {loadDays.map((d,i)=><td key={i}>{d && data ? d.covered+" / "+data.members : "—"}</td>)}</tr>
        <tr><th>同户日电量 · {data?.unit ?? "MWh"}</th><td>待预测</td>{loadDays.map((d,i)=><td key={i}>{mwh(d?.daily_mwh)}</td>)}</tr>
        <tr><th>同户已修正户段</th><td>—</td>{loadDays.map((d,i)=><td key={i}>{d?.corrected_cells ?? "—"}</td>)}</tr>
        {fields.map(f=><tr key={f}><th>{f==="precipitation_mm" ? "累计" : "日均"}{weatherMetrics[f].name} · {weatherMetrics[f].unit}</th>
          {weatherDays.map((d,i)=><td key={i} title={d ? (d.field_hours[f] ?? 0)+"/24 小时有值" : undefined}>{weatherFormat(dailyValue(d,f))}</td>)}</tr>)}
      </tbody></table></div>
    <p className="ref-basis">历史负荷取交付日名单内所示各日均完整的用户，含截止前的样本修正。{(segmented || basket && dates.length>1) && "各组逐时等权，缺值留空。"}{segmented && "分段预览使用该同户样本，候选另计停产及补样。"}日气象指标要求 24 小时齐全。</p>
    {!!dates.length && !showWeather && !met && <QueryStatus error={weather.error} retry={weather.retry} loading="正在读取表内气象指标…"/>}
    {!!dates.length && showWeather && !data && <QueryStatus error={load.error} retry={load.retry} loading="核对表内名单覆盖…"/>}
    {met?.weight_gap && <p className="notice">{met.weight_gap}</p>}
    {met && <DaySources data={met}/>}
  </section>;
}
