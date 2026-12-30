import { useState } from "react";
import { marketPresentation } from "../app/markets";
import { weatherEligibility, type WeatherReportKind } from "../app/weather-eligibility";
import { clock } from "../shared/api";
import { prettyDateTime } from "../shared/time";
import { HourlyCurve, type Series } from "../shared/hourly-curve";
import type { useLedgerCursor } from "./report-sheet";

const metrics = [
  ["temperature_c","气温","°C"], ["apparent_temperature_c","体感温度","°C"],
  ["relative_humidity_pct","相对湿度","%"], ["precipitation_mm","降水量","mm"],
  ["shortwave_radiation_w_m2","短波辐照","W/m²"]
] as const;
const columns = [...metrics,["radiation_mj_m2","日辐照量","MJ/m²"]] as const;
type Reading = string | number | null | undefined;
type Hour = {hour:number} & Partial<Record<typeof metrics[number][0],Reading>>;
export type Weather = Partial<Record<typeof columns[number][0],Reading>> & {
  source?: string | null; source_version?: string | null; available_at?: string | null; reason?: string | null;
  historical_backfill?: boolean; issued_at?: string; retrieved_at?: string; hours?:Hour[];
};
type WeatherReference = {date: string; weather?: Weather | null};
const fmt=new Intl.NumberFormat("zh-CN",{minimumFractionDigits:2,maximumFractionDigits:2});
const bases: Record<string,string> = {portfolio_actuals:"组合最近完整实绩", published_city_consumption:"全省公开用电占比（试算）",
  roster_city_actuals:"名单城市实绩占比（试算）", equal_city_average:"地市等权（试算）"};
function valid(v:Reading) { return v!=null && v!=="" && Number.isFinite(Number(v)); }
function read(v:Reading) { return valid(v)?fmt.format(Number(v)):"—"; }
function difference(a:Reading,b:Reading,humidity=false) {
  if (!valid(a)||!valid(b)) return "—";
  const delta=Number(a)-Number(b);
  return (Math.abs(delta)<.005?"0.00":(delta>0?"+":"")+read(delta))+(humidity?" 个百分点":"");
}

function provenance(w?:Weather|null) {
  return [w?.source,w?.source_version,w?.issued_at&&"起报 "+prettyDateTime(w.issued_at),
    w?.available_at&&"可用 "+prettyDateTime(w.available_at),w?.retrieved_at&&"入库 "+prettyDateTime(w.retrieved_at),
    w?.reason].filter(Boolean).join(" · ")||"无气象资料";
}

type Props = {target?:Weather|null; observed?:Weather|null; references:WeatherReference[];
  date:string; selected?:string; onSelect:(date:string)=>void; cursor:ReturnType<typeof useLedgerCursor>;
  weightBasis:string|null; weightGap:string|null; retrospectiveWeightAt?:string|null; backfilled?:boolean; url:URL;
  kind:WeatherReportKind};
export function WeatherTable({target,observed,references,weightBasis,weightGap,retrospectiveWeightAt,backfilled,
  date,selected,onSelect,cursor,url,kind}:Props) {
  const [metric,setMetric]=useState(0);
  const review=observed!==undefined;
  const forecast={label:"交付日预报",date,weather:target,tone:"prediction"} as const;
  const actual={label:"格点实况",date,weather:observed,tone:"actual"} as const;
  const refs=references.map(ref=>({...ref,label:"参考日",tone:"benchmark" as const}));
  const reference=refs.find(row=>row.date===selected);
  const rows=[forecast,...(review?[actual]:[]),...refs];
  const baseline=review?actual:reference;
  const active=[forecast,...(review?[actual]:[]),...(reference?[reference]:[])];
  const [key,label,unit]=metrics[metric];
  const series:Series[]=active.map(row=>({label:row.tone==="benchmark"?row.date.slice(5):row.label,tone:row.tone,
    points:Array.from({length:24},(_,i)=>{
      const value=row.weather?.hours?.[i]?.[key];
      return valid(value)?String(value):null;
    })}));
  const eligibility=weatherEligibility({
    support:marketPresentation(url.searchParams.get("market") ?? "", url.searchParams.get("portfolio") ?? "").publicWeatherWeight,
    requested:url.searchParams.get("weather_basis"), weightBasis, weightGap, kind, reviewFocus:true,
  });
  const override=eligibility.requestBasis;
  const canSwitch=eligibility.canSwitch;
  function changeBasis(basis:string) {
    const next=new URL(url);
    if (basis!=="original") next.searchParams.set("weather_basis",basis);
    else next.searchParams.delete("weather_basis");
    location.assign(next.href);
  }
  const hasHours=active.some(row=>row.weather?.hours?.length);
  return <section className="sheet-weather" aria-labelledby="sheet-weather-title">
    <header className="sheet-section-head"><h3 id="sheet-weather-title">气象对照</h3>
      {canSwitch&&<select aria-label="气象权重" className="sheet-weight-select" value={override??"original"} onChange={e=>changeBasis(e.target.value)}>
        <option value="original">原预测权重</option><option value="published_city_consumption">{bases.published_city_consumption}</option>
      </select>}
      <span>{bases[weightBasis??""]??weightBasis}</span>
      {(refs.length>1||review&&refs.length>0)&&<label className="sheet-reference">联动参考日
        <select value={selected} onChange={e=>onSelect(e.target.value)}>
          {review&&<option value="">只看交付日</option>}
          {refs.map(ref=><option key={ref.date}>{ref.date}</option>)}
        </select></label>}
    </header>
    {weightGap&&<p className="sheet-caption">{weightGap}</p>}
    {retrospectiveWeightAt&&<p className="sheet-caption">按截止后城市权重回算 · 权重可用时间 {prettyDateTime(retrospectiveWeightAt)}（北京）</p>}
    {backfilled&&<p className="sheet-caption">交付日实况在本次结算修订之后补录。</p>}
    <div className="sheet-scroll"><table className="weather-daily" aria-label={review?"复盘气象对照":"预测气象对照"}>
      <thead><tr><th>日期与来源</th>{columns.map(([field,name,u])=>
        <th key={field}>{field==="precipitation_mm"?"日":field==="radiation_mj_m2"?"":"平均"}{name} <small>{u}</small></th>)}</tr></thead>
      <tbody>{rows.map(row=><tr key={row.tone+row.date}>
        <th scope="row"><i className={"sheet-swatch "+row.tone}/>{row.label} {row.date}
          <small title={provenance(row.weather)}>{row.weather?.source||"—"}{row.weather?.historical_backfill&&" · 历史补录"}</small></th>
        {columns.map(([field,name,u])=><td key={field} data-field={name+" "+u} title={row.weather?.reason||undefined}>{read(row.weather?.[field])}</td>)}
      </tr>)}</tbody>
      {baseline&&<tfoot><tr><th>预报 − {review?"实况":"参考日 "+baseline.date.slice(5)}</th>
        {columns.map(([field,name,u])=><td key={field} data-field={name+" "+u}>{difference(target?.[field],baseline.weather?.[field],field==="relative_humidity_pct")}</td>)}
      </tr></tfoot>}
    </table></div>
    {hasHours?<div className="weather-hourly">
      <div>
        <div className="sheet-section-head"><h4>逐时{label} <small>{unit}</small></h4>
          <div className="sheet-legend">{series.map(line=><span key={line.tone}><i className={"sheet-swatch "+line.tone}/>
            {line.label} {line.points.filter(v=>v!=null).length}/24</span>)}</div></div>
        <HourlyCurve compact series={series} unit={unit} format={v=>String(Number(v.toFixed(2)))} minStep={.01}
          selection={{hour:cursor.focus,choose:cursor.choose,label:"逐时"+label}} onPreview={cursor.preview} emptyLabel="本版缺少该指标的逐时资料"/>
      </div>
      <div className="sheet-scroll"><table className="weather-pick" aria-label="逐时气象读数">
        <thead><tr><th>{clock(cursor.focus)} <small>切换指标</small></th>{active.map((row,i)=><th key={row.tone}>{series[i].label}</th>)}
          {baseline&&<th>{review?"预报 − 实况":"预报 − 参考"}</th>}</tr></thead>
        <tbody>{metrics.map(([field,name,u],i)=><tr key={field} onClick={()=>setMetric(i)} className={metric===i?"reading-hour":""}>
          <th scope="row"><button type="button" aria-pressed={metric===i}>{name} <small>{u}</small></button></th>
          {active.map(row=><td key={row.tone}>{read(row.weather?.hours?.[cursor.focus]?.[field])}</td>)}
          {baseline&&<td title={review?"预报减实况":"预报减参考日"}>{difference(target?.hours?.[cursor.focus]?.[field],
            baseline.weather?.hours?.[cursor.focus]?.[field],field==="relative_humidity_pct")}</td>}
        </tr>)}</tbody>
      </table></div>
    </div>:<p className="sheet-caption">本版没有可用的逐时气象记录。</p>}
    {hasHours&&<details className="sheet-audit weather-matrix"><summary>逐时气象明细 · 24 小时</summary>
      <div className="sheet-scroll"><table aria-label="逐时气象明细">
        <thead>
          <tr><th rowSpan={2} scope="col">北京时间</th>{metrics.map(([field,name,u])=>
            <th scope="colgroup" colSpan={series.length} key={field}>{name} <small>{u}</small></th>)}</tr>
          <tr>{metrics.flatMap(([field])=>series.map(line=>
            <th key={field+line.tone} scope="col" className={line.tone}>
              {line.tone==="prediction"?"预报":line.tone==="actual"?"实况":line.label}
            </th>))}</tr>
        </thead>
        <tbody>{Array.from({length:24},(_,h)=><tr key={h} {...cursor.row(h)}>{cursor.heading(h)}
          {metrics.flatMap(([field])=>active.map(row=>
            <td key={field+row.tone}>{read(row.weather?.hours?.[h]?.[field])}</td>))}
        </tr>)}</tbody>
      </table></div>
    </details>}
    <details className="sheet-audit"><summary>气象批次与资料可用时间</summary>
      <dl>{rows.map(row=><div className="sheet-audit-edit" key={row.tone+row.date}>
        <dt>{row.label} {row.date}</dt><dd>{provenance(row.weather)}</dd>
      </div>)}</dl>
    </details>
  </section>;
}
