import { useEffect, useState } from "react";
import { clock, monitorPollMs, useQuery } from "../shared/api";
import { beijingInput, prettyDateTime } from "../shared/time";
import { Meteogram, metrics, type Metric } from "./meteogram";
import { marketLink, updatePageQuery, usePageQuery } from "../app/navigation";
import type { Market } from "../app/navigation";
import { QueryStatus } from "../shared/query-status";
import { ArchiveDatePicker } from "../shared/archive-date-picker";
import type { DateSelection } from "../shared/archive-date-picker";
import { WeatherExtremes } from "./weather-extremes";
import { Dialog } from "../shared/forms";
import { weatherFormat, weatherPoints } from "../shared/weather-metrics";

type Mode = "history" | "forecast";
type Source = {
  model?:string; source_version?:string; issued_at?:string|null; available_at?:string|null;
  acquired_at?:string|null; interval_hours?:number; issue_basis?:"initialization"|"retrieval"|null;
  availability_basis?:string;
};
type Batch = Source & {
  hours: {hour:number;[field:string]:number|string|null|undefined}[];
  reason?:string|null; field_hours:Partial<Record<Metric,number>>;
};
type Run = Source & {id:string; start:string; end:string; day_count:number};
type ForecastDay = {date:string;field_hours:Partial<Record<Metric,number>>;ranges:Partial<Record<Metric,[string,string]>>};
export type WeatherDay = {
  date:string; city:string; city_name:string; cities:{id:string;name:string}[];
  dates:string[]; forecast_days:ForecastDay[]; runs:Run[]; selected_run:string|null; weather_mode:Mode;
  history_metric_days?:Record<string,{hours:number;range:[string,string]|null}>;
  observation:Batch; forecast:Batch;
};

function modelLabel(model?:string) {
  if (model==="ecmwf_ec46_ensemble_mean") return "EC46 集合均值";
  if (model==="gfs_global") return "GFS 全球";
  return model;
}

function issueLabel(source:Source) {
  return source.issue_basis === "retrieval" ? "取回批次" : "起报";
}

type Choice = {value:string;label:string;detail?:string;search?:string};
function SearchChoice({label,options,value,choose,placeholder}: {
  label:string;options:Choice[];value:string;choose:(value:string)=>void;placeholder:string;
}) {
  const [open,setOpen]=useState(false), [search,setSearch]=useState("");
  const normalize=(text:string)=>text.trim().toLowerCase().replace(/[/.]/g,"-");
  const terms=normalize(search).split(/\s+/);
  const results=options.filter(o=>{
    const text=normalize([o.label,o.detail,o.search,o.value].join(" "));
    return terms.every(term=>text.includes(term));
  });
  const current=options.find(o=>o.value===value);
  return <><button type="button" className="weather-choice" aria-label={label} aria-haspopup="dialog" disabled={!options.length}
    onClick={()=>{setSearch("");setOpen(true);}}><span>{current?.label ?? "暂无"+label}</span><span aria-hidden="true">⌄</span></button>
    {open && <Dialog title={"选择"+label} close={()=>setOpen(false)} className="weather-choice-dialog">
      <div className="dialog-body"><input autoFocus type="search" aria-label={"检索"+label} placeholder={placeholder}
        value={search} onChange={e=>setSearch(e.target.value)} onKeyDown={e=>{
          if(e.key==="Enter" && results.length===1) { e.preventDefault();choose(results[0].value);setOpen(false); }
          if(e.key==="ArrowDown") { e.preventDefault();e.currentTarget.closest("dialog")?.querySelector<HTMLButtonElement>(".weather-choice-list button")?.focus(); }
        }}/>
        <div className="weather-choice-list">{results.map(o=><button key={o.value} type="button" data-value={o.value}
          aria-pressed={value===o.value} onClick={()=>{choose(o.value);setOpen(false);}}>
          <span>{o.label}{value===o.value && <b aria-label="当前选择"> ✓</b>}</span>{o.detail && <small>{o.detail}</small>}</button>)}</div>
        {!results.length && <p role="status">没有匹配的{label}。</p>}</div></Dialog>}</>;
}

function rangeLabel(range:readonly string[]|null|undefined, unit:string) {
  return range ? weatherFormat(Number(range[0]))+"–"+weatherFormat(Number(range[1]))+" "+unit : "无读数";
}

type DailyRange = {date:string;range:[string,string]|null;hours:number};
function DailyRanges({days,date,metric,choose,forecast}: {days:DailyRange[];date:string;metric:Metric;choose:(date:string)=>void;forecast:boolean}) {
  const {name,unit}=metrics[metric];
  const bounds=days.flatMap(d=>(d.range ?? []).map(Number));
  if (!days.length) return null;
  const min=bounds.length ? Math.min(...bounds) : 0, max=bounds.length ? Math.max(...bounds) : 0;
  const left=70, right=482, top=11, bottom=66;
  const step=(right-left)/Math.max(1,days.length-1);
  const x=(i:number)=>days.length===1 ? (left+right)/2 : left+i*step;
  const y=(v:number)=>max===min ? (bottom+top)/2 : bottom-(v-min)/(max-min)*(bottom-top);
  const hitWidth=Math.min(step,40);
  const current=days.find(d=>d.date===date);
  const readout=(d:DailyRange)=>d.range ? rangeLabel(d.range,unit)+" · "+d.hours+" 个时次" : "无归档读数";
  return <div className="weather-horizon">
    <div className="weather-horizon-title"><b>{forecast?"预报有效期":"区间趋势"} · {name}</b>{current && <span>{date.slice(5)}　{readout(current)}</span>}</div>
    <svg viewBox="0 0 504 88" role="group" aria-label={"按有效日浏览"+name+"范围"}>
      {(bounds.length===0 ? [] : max===min ? [min] : [max,min]).map(v=><g key={v}>
        <line className="horizon-grid" x1={left} x2={right} y1={y(v)} y2={y(v)}/>
        <text x={left-24} y={y(v)+4} textAnchor="end">{weatherFormat(v)}</text>
      </g>)}
      {days.map((d,i)=>{
        const range=d.range, pos=x(i);
        return <g key={d.date} data-date={d.date} role="button" aria-label={d.date+" "+readout(d)}
          aria-pressed={date===d.date} tabIndex={date===d.date || (!current && i===0) ? 0 : -1}
          onClick={()=>choose(d.date)} onKeyDown={e=>{
            const next=({ArrowLeft:Math.max(0,i-1),ArrowRight:Math.min(days.length-1,i+1),
              Home:0,End:days.length-1,Enter:i," ":i} as Record<string,number>)[e.key];
            if(next!==undefined) {
              e.preventDefault();
              choose(days[next].date);
              e.currentTarget.ownerSVGElement?.querySelector<SVGGElement>('[data-date="'+days[next].date+'"]')?.focus();
            }
          }}>
          <title>{d.date}　{readout(d)}</title>
          <rect x={pos-hitWidth/2} y={top-4} width={hitWidth} height={bottom-top+9} fill="transparent"/>
          {range ? <line className="horizon-range" x1={pos} x2={pos} y1={y(Number(range[1]))} y2={y(Number(range[0]))}
            strokeWidth={Math.max(.7,Math.min(8,hitWidth*.6))}/> :
            <line className="horizon-missing" x1={pos-2} x2={pos+2} y1={bottom} y2={bottom}/>}
        </g>;
      })}
      <text x={left} y="84">{days[0].date.slice(5)}</text>
      <text x={right} y="84" textAnchor="end">{days[days.length-1].date.slice(5)}</text>
    </svg>
  </div>;
}

function WeatherReadings({day,metric,chosenHour,setHour,chooseMetric}: {
  day:WeatherDay;metric:Metric;chosenHour:number|null;setHour:(hour:number)=>void;chooseMetric:(metric:Metric)=>void;
}) {
  const forecast=day.weather_mode==="forecast", batch=forecast ? day.forecast : day.observation;
  const {name,unit}=metrics[metric], points=weatherPoints(batch,metric);
  const valid=batch.hours.filter(row=>points[row.hour]!=null);
  const now=beijingInput();
  const focus=forecast ? day.date===now.slice(0,10) ? Number(now.slice(11,13)) : 0 : 23;
  const closest=valid.reduce<number|undefined>((prev,{hour})=>prev===undefined || Math.abs(hour-focus)<Math.abs(prev-focus) ? hour : prev,undefined);
  const [hover,preview]=useState<number|null>(null);
  const hour=hover ?? chosenHour ?? closest ?? focus;
  const label=forecast?"批次预报":"格点实况";
  const available=Object.values(batch.field_hours).some(count=>count>0);
  return <>
    <div className="weather-caption"><strong>{day.date}　{clock(hour)}</strong><span>{day.city_name} · {label} · 北京时间</span>
      <span>{name} {batch.field_hours[metric] ?? 0} / 24 时次有值</span>
      {(batch.interval_hours ?? 1)>1 && <span>资料间隔 {batch.interval_hours} 小时</span>}</div>
    {!valid.length && <p role="status" className="weather-unavailable">{day.city_name}当天暂无{name}读数</p>}
    {available && <><Meteogram batch={batch} field={metric} chooseMetric={chooseMetric} hour={hour} chooseHour={setHour} preview={preview} city={day.city_name}/>
    <div className="weather-readout"><b>{clock(hour)}</b><span>{label} <strong>{points[hour]==null?"该时次无归档值":weatherFormat(Number(points[hour]))+" "+unit}</strong></span>
      {valid.length<24 && <span>斜线表示无归档值</span>}
      <span>资料可用 {batch.available_at ? prettyDateTime(batch.available_at,true) : "未登记"}</span></div></>}
    <details className="weather-sources"><summary>气象来源与覆盖</summary><div><strong>{label} · {batch.model || "无可用批次"}</strong>
      {batch.issued_at && <p>{issueLabel(batch)} {prettyDateTime(batch.issued_at,true)}</p>}
      {batch.source_version && <p>来源版本 {batch.source_version}</p>}
      {batch.availability_basis && <p>{batch.availability_basis}</p>}
      {!!batch.reason && <p>{batch.reason}</p>}</div></details>
  </>;
}

export function MarketWeather({market,date,refreshKey}: {market:Market;date:string;refreshKey:number}) {
  const page=usePageQuery();
  const forecast=page.get("weather_mode")==="forecast", mode:Mode=forecast?"forecast":"history";
  const prefix=forecast?"forecast":"weather", dateKey=prefix+"_date";
  const pinned=page.get(dateKey) || "", requested=pinned || (forecast?"":date);
  const city=page.get("weather_city") || "", run=forecast ? page.get("weather_run") || "" : "";
  const field=page.get("weather_field") || "", metric=Object.hasOwn(metrics,field)?field as Metric:"temperature_c";
  const legacy=page.get(prefix+"_compare");
  const start=page.get(prefix+"_start") || (legacy && pinned ? (legacy<pinned?legacy:pinned) : "");
  const end=page.get(prefix+"_end") || (legacy && pinned ? (legacy>pinned?legacy:pinned) : "");
  const ranged=!!start && !!end && start<=end;
  const params=new URLSearchParams({view:"weather",market,weather_mode:mode});
  if (requested) params.set("date",requested);
  if (city) params.set("city",city);
  if (run) params.set("run",run);
  if (!forecast) params.set("weather_field",metric);
  const query=useQuery<WeatherDay>("/api/monitor/day?"+params,undefined,monitorPollMs,refreshKey);
  const day=query.data;
  const [previous,setPrevious]=useState<WeatherDay>();
  useEffect(()=>{if(day) setPrevious(day);},[day]);
  const catalog=day ?? previous;
  const controls=day ?? (catalog && catalog.weather_mode===mode && (!city || city===catalog.city) && (!run || run===catalog.selected_run) ? catalog : null);
  const primary=day?.date || requested || controls?.date || "";
  const hourParam=page.get("weather_hour");
  const hour=hourParam && /^(?:[0-9]|1[0-9]|2[0-3])$/.test(hourParam) ? Number(hourParam) : null;
  const clearRange={[prefix+"_start"]:"",[prefix+"_end"]:"",[prefix+"_compare"]:""};
  const resetRun={forecast_date:"",forecast_start:"",forecast_end:"",forecast_compare:""};
  function apply(value:DateSelection) {
    const span=value.start!==value.end;
    const focus=span && value.start<=primary && primary<=value.end ? primary : value.start;
    updatePageQuery({...clearRange,[dateKey]:focus,[prefix+"_start"]:span?value.start:"",[prefix+"_end"]:span?value.end:"",
      ...(forecast && {weather_run:controls?.selected_run || ""})});
  }
  const daily=new Map<string,DailyRange>();
  for (const row of controls?.forecast_days ?? []) daily.set(row.date,{date:row.date,hours:row.field_hours[metric] ?? 0,range:row.ranges[metric] ?? null});
  for (const [date,entry] of Object.entries(controls?.history_metric_days ?? {})) daily.set(date,{date,...entry});
  const dayInfo=(iso:string)=>{
    const entry=daily.get(iso);
    return entry?.range ? {label:rangeLabel(entry.range,metrics[metric].unit)+" · "+entry.hours+" 个时次",
      lines:[weatherFormat(Number(entry.range[1])),weatherFormat(Number(entry.range[0]))]} : "无归档读数";
  };
  const rangeDays:DailyRange[]=[];
  if (controls?.dates.length && (ranged || forecast)) {
    const first=controls.dates[0], last=controls.dates[controls.dates.length-1];
    const low=ranged && start>first ? start : first, high=ranged && end<last ? end : last;
    for(let t=Date.parse(low); t<=Date.parse(high); t+=86_400_000) {
      const date=new Date(t).toISOString().slice(0,10);
      rangeDays.push(daily.get(date) ?? {date,hours:0,range:null});
    }
  }
  const changeFocus=(iso:string)=>updatePageQuery({[dateKey]:iso,...(forecast && {weather_run:controls?.selected_run || ""})});
  const chooseMetric=(key:string)=>updatePageQuery({weather_field:key});
  const recentObservation=controls && (forecast?null:controls.dates.at(-1));
  const latestRun=controls?.runs[0];
  const ageDays=recentObservation && query.checkedAt ? Math.round((Date.parse(beijingInput(query.checkedAt).slice(0,10))-Date.parse(recentObservation))/86_400_000) : null;
  return <section className="panel board-weather" aria-labelledby="board-weather-title">
    <div className="panel-head"><h2 id="board-weather-title">气象监控</h2>
      <div className="weather-modes" role="group" aria-label="气象资料">
      {(["history","forecast"] as const).map(m=><button type="button" key={m} aria-pressed={mode===m}
        onClick={()=>updatePageQuery({weather_mode:m})}>{m==="history"?"实况监测":"预报监测"}</button>)}</div>
      <div className="weather-controls"><SearchChoice label="气象城市" value={city || catalog?.city || ""}
        options={(catalog?.cities ?? []).map(c=>({value:c.id,label:c.name,detail:c.id}))} placeholder="城市名称或编码"
        choose={v=>updatePageQuery({weather_city:v,weather_run:"",...resetRun})}/>
        <SearchChoice label="气象指标" value={metric} options={Object.entries(metrics).map(([value,m])=>({value,label:m.name+"（"+m.unit+"）"}))}
          choose={chooseMetric} placeholder="指标名称或单位"/></div></div>
    <div className="weather-freshness" role="status">
      {!forecast && <span>实况归档至 <b>{recentObservation || "—"}</b>{ageDays!=null && (ageDays===0?" · 今天":" · 距今 "+ageDays+" 天")}</span>}
      {latestRun && <span>最新预报{issueLabel(latestRun)} <b>{latestRun.issued_at ? prettyDateTime(latestRun.issued_at) : "—"}</b></span>}
      <span>{query.checkedAt?"上次检查 "+prettyDateTime(new Date(query.checkedAt).toISOString()):"正在检查归档"} · 每 5 分钟</span></div>
    {query.error && <p className="notice error" role="alert">{query.checkedAt?"更新失败，保留上次读数。":""}{query.error}
      <button className="link-btn" onClick={()=>updatePageQuery({weather_city:"",weather_date:"",weather_run:"",...resetRun,weather_start:"",weather_end:"",weather_compare:"",weather_mode:""})}>恢复默认查询</button></p>}
    <div className="weather-timeline">
    {forecast && controls && <div className="weather-run">预报批次
      <SearchChoice label="预报批次" value={run || controls.selected_run || ""} placeholder="模型、起报时间或有效日期"
        options={controls.runs.map(r=>({value:r.id,label:modelLabel(r.model)+" · "+issueLabel(r)+" "+prettyDateTime(r.issued_at ?? "",true),
          detail:r.start+" 至 "+r.end+" · "+r.day_count+" 个有效日",search:r.source_version}))}
        choose={r=>updatePageQuery({weather_run:r,...resetRun})}/></div>}
    {controls && <div className="weather-date-browser">
      <ArchiveDatePicker label={forecast?"预报有效日":"监测日期"} dates={controls.dates} range
        value={ranged?{start,end}:{start:primary,end:primary}} onChange={apply} dayInfo={dayInfo}
        legend={metrics[metric].name+"（"+metrics[metric].unit+"） · 上排最高，下排最低"}/>
      {(pinned || ranged || run) && <button type="button" className="link-btn" onClick={()=>updatePageQuery({...clearRange,[dateKey]:"",...(forecast && {weather_run:""})})}>{forecast?"跟随最新批次":date?"返回业务日":"跟随最新实况"}</button>}
    </div>}
    </div>
    {day ? <>
      <div className="weather-monitor-grid"><div className="weather-monitor-trend">
      {rangeDays.length>0 && <DailyRanges days={rangeDays} date={day.date} metric={metric} choose={changeFocus} forecast={forecast}/>}
      <WeatherReadings day={day} metric={metric} chosenHour={hour} setHour={h=>updatePageQuery({weather_hour:String(h)})} chooseMetric={chooseMetric}/>
      </div>
      <WeatherExtremes refreshKey={refreshKey} market={market} city={day.city} cityName={day.city_name} mode={mode} run={day.selected_run}
        date={day.date} dates={day.dates} start={ranged?start:requested || undefined} end={ranged?end:requested || undefined}
        inspect={(iso,h,field,first,last)=>updatePageQuery({...clearRange,[dateKey]:iso,weather_hour:String(h),weather_field:field,
          ...(first!==last && {[prefix+"_start"]:first,[prefix+"_end"]:last}),...(forecast && {weather_run:day.selected_run || ""})})}/>
      </div>
      <a className="weather-analysis-link" href={marketLink(market,{view:"forecast",horizon:"day_ahead",stage:"inputs",action:"reference-days"})}>进入日前预测核对参考日 →</a></> :
      !query.error && <div className="weather-pending"><QueryStatus loading="读取城市气象归档…" retry={query.retry}/></div>}
  </section>;
}
