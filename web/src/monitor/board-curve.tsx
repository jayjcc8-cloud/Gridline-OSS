import { useState } from "react";
import { clock, intervalLabel, monitorPollMs, mwh, useQuery, type Hour } from "../shared/api";
import { HourlyCurve, numeric, type Series } from "../shared/hourly-curve";
import { settlementLink, updatePageQuery, usePageQuery, type Market } from "../app/navigation";
import { QueryStatus } from "../shared/query-status";
import { weatherFormat, weatherPoints } from "../shared/weather-metrics";
import type { WeatherDay } from "./market-weather";

type ComparisonDay = {
  date:string; day_type:string|null; users:number; observed_mwh:string|null;
  status:"observed"|"partial"|"no_data"; values:(string|null)[];
  paired:null|{users:number; actual:string[]; baseline:string[]; delta:string[]; daily_delta:string};
};

function signed(value:string) {
  const amount=mwh(value);
  return Number(value)>0 && amount!=="0.000" ? "+"+amount : amount;
}

function HistoryMatrix({days,selected,choose,hour}:{
  days:ComparisonDay[];selected?:string;hour:number;choose:(day:string,h?:number)=>void;
}) {
  const [expanded,setExpanded]=useState(()=>days.slice(7).some(d=>d.date===selected));
  const [preview,setPreview]=useState<{day:ComparisonDay;hour:number}|null>(null);
  const focus=preview?.hour ?? hour;
  const values=days.flatMap(day=>day.values.flatMap(v=>v===null?[]:[Number(v)]));
  const min=Math.min(...values), max=Math.max(...values);
  if (!values.length) return <p className="curve-hint">此前 14 日没有可对照的分时读数。</p>;
  const visible=expanded ? days : days.slice(0,7);
  return <section className="history-matrix" aria-label="历史负荷对照">
    <header><h3>历史负荷</h3><span className="matrix-hint" aria-live="polite">{preview ?
        preview.day.date.slice(5)+"　"+clock(focus)+"　"+(preview.day.values[focus]===null?"无读数":mwh(preview.day.values[focus])+" MWh")
        : "选择对照日与时段"}</span>
      <span className="matrix-scale">{mwh(min)}<i/>{mwh(max)} MWh</span>
      <button type="button" onClick={()=>setExpanded(!expanded)}
        aria-expanded={expanded}>{expanded ? "收起" : "查看 14 日"}</button></header>
    <div className="matrix-row matrix-labels"><span>日期</span><span>日型</span>
      <div>{Array.from({length:24},(_,i)=><span key={i} className={i===focus?"matrix-time":undefined}>{String(i).padStart(2,"0")}</span>)}</div>
      <span>到件户</span><span>已到 MWh</span></div>
    {visible.map(d=><button key={d.date} type="button" className="matrix-row" data-date={d.date}
      disabled={d.observed_mwh===null} aria-pressed={d.date===selected}
      aria-label={d.date+" "+(d.day_type ?? "日型待核")+" "+d.users+" 户 "+mwh(d.observed_mwh)+" MWh"+(d.status==="partial"?" 部分到件":"")}
      onPointerLeave={()=>setPreview(null)}
      onBlur={()=>setPreview(null)}
      onKeyDown={e=>{
        const current=preview?.day===d ? focus : hour;
        const h=({ArrowLeft:Math.max(0,current-1),ArrowRight:Math.min(23,current+1),Home:0,End:23} as Record<string,number>)[e.key];
        if (h===undefined) return;
        e.preventDefault();
        setPreview({day:d,hour:h});
      }}
      onClick={e=>{
        const cell=(e.target as Element).closest<HTMLElement>("[data-slot]");
        choose(d.date,cell ? Number(cell.dataset.slot) : e.detail===0 && preview?.day===d ? focus : undefined);
      }}>
      <span>{d.date.slice(5)}</span><span>{d.day_type ?? "—"}</span>
      <div>{d.values.map((v,i)=><i key={i} data-slot={i}
        className={v===null?"missing":undefined} data-focus={i===focus && (preview ? d===preview.day : selected===d.date)}
        onPointerEnter={e=>{if(e.pointerType==="mouse") setPreview({day:d,hour:i});}}
        style={v===null ? undefined : {backgroundColor:"color-mix(in srgb,var(--primary) "+(max===min ? 60 : 100*(Number(v)-min)/(max-min))+"%,var(--wash))"}}/>)}</div>
      <span>{d.users}</span><span>{d.status==="partial" && "*"}{mwh(d.observed_mwh)}</span>
    </button>)}
    {visible.some(d=>d.status==="partial") && <small>* 记录不完整，仅列已到读数。</small>}
  </section>;
}

export function BoardCurve({data,hour,choose,refreshKey}: {
  data: {market:Market;date:string;revision:number;actuals_at?:string;hours:Hour[];summary:{current_users:number;status:string}};
  hour:number;choose:(h:number)=>void;refreshKey?:number;
}) {
  const params=usePageQuery(), city=params.get("station_city") || params.get("weather_city") || "";
  const [preview,setPreview]=useState<number|null>(null);
  const focus=preview ?? hour;
  const {market,date,revision}=data;
  const history=useQuery<{days:ComparisonDay[]}>("/api/monitor/day?"+new URLSearchParams({
    view:"history",market,date,revision:String(revision),...(data.actuals_at && {actuals_at:data.actuals_at})
  }));
  const weather=useQuery<WeatherDay>(refreshKey!==undefined && data.summary.current_users ? "/api/monitor/day?"+new URLSearchParams({
    view:"weather",market,date,...(city && {city})
  }) : null,undefined,monitorPollMs,refreshKey);
  const station=weather.data?.date===date ? weather.data : undefined;
  const tracks=station ? [
    {name:"气温",unit:"°C",color:"#b24e27",values:weatherPoints(station.observation,"temperature_c").map(numeric)},
    {name:"辐照",unit:"W/m²",color:"#a77b17",values:weatherPoints(station.observation,"shortwave_radiation_w_m2").map(numeric)}
  ] : [];
  const days=history.data?.days ?? [];
  const selected=params.get("compare_day");
  const other=selected===null ? days[0] : days.find(d=>d.date===selected);
  const pair=other?.paired;
  const paired=!!pair && params.get("compare_scope")==="paired";
  const showDay=(day:string,h?:number)=>updatePageQuery({
    compare_day:day===days[0]?.date?"":day,compare_scope:paired && days.find(d=>d.date===day)?.paired ? "paired" : "",...(h!==undefined && {hour:String(h)})
  });
  const points=paired ? pair.actual : data.hours.map(h=>h.mwh);
  const baseline=paired ? pair.baseline : other?.values;
  const series:Series[]=[{label:"已到电量",tone:"actual",points}];
  if (other && baseline && other.observed_mwh!==null)
    series.unshift({label:other===days[0]?"前一日":"对照日",tone:"benchmark",points:baseline});
  const complete=paired || (data.summary.status==="complete" && points.every(v=>v!==null));
  const values=points.map(Number), peak=values.indexOf(Math.max(...values)), valley=values.indexOf(Math.min(...values));
  const showExtrema=complete && peak!==valley;
  const magnitude=pair && Math.max(...pair.delta.map(v=>Math.abs(Number(v))));
  const deltaHeight=pair ? 68 : 0;
  const weatherLabel=(h:number)=>tracks.map(t=>t.name+" "+weatherFormat(t.values[h])+" "+t.unit).join("，");
  return <section className="panel mon-market-curve" aria-labelledby="mon-curve-title">
    <div className="panel-head"><h2 id="mon-curve-title">结算分时曲线 <small>MWh</small></h2>
      <div className="curve-compare" role="group" aria-label="分时对照">
        <button type="button" aria-pressed={selected==="off"} onClick={()=>showDay("off")}>单日</button>
        <button type="button" aria-label="对照前一日" aria-pressed={other!=null && other===days[0]}
          disabled={!days[0]} onClick={()=>showDay(days[0].date)}>前一日</button>
        <button type="button" aria-pressed={other!=null && other===days[6]} disabled={!days[6]} onClick={()=>showDay(days[6].date)}>上周同日</button>
        {other && other!==days[0] && other!==days[6] && <span>{other.date.slice(5)}</span>}
      </div>
      {pair && <label className="paired-only"><input type="checkbox" checked={paired}
        onChange={()=>updatePageQuery({compare_scope:paired?"":"paired"})}/>只看两日完整同户</label>}
    </div>
    <div className="curve-key" data-preview={preview!==null && preview!==hour}>
      <strong>{preview!==null && preview!==hour && "预览 "}{clock(focus)}</strong>
      <span><i/>{date.slice(5)} <b>{mwh(points[focus])}</b></span>
      {other && <span><i className="reference"/>{other.date.slice(5)} <b>{mwh(baseline?.[focus])}</b></span>}
      {pair && <span>同户差 <b>{signed(pair.delta[focus])}</b></span>}
      {showExtrema && <div className="curve-extrema">{[peak,valley].map((h,i)=>
        <button type="button" key={h} title={"定位到"+(i?"谷":"峰")+"值时段"} onClick={()=>choose(h)} aria-pressed={h===hour}>
          <span>{i?"谷":"峰"}</span>{clock(h)} <b>{mwh(points[h])}</b></button>)}</div>}
    </div>
    {!complete && <p className="curve-hint">按已到读数绘制，到件不全时不标峰谷。</p>}
    {selected!=="off" && (!history.data ? <QueryStatus {...history} loading="正在读取历史负荷…"/> :
      !other || other.observed_mwh===null ? <p className="curve-hint" role="status">{other?.date ?? "所选日期"} 无可用对照，请从下方历史负荷选日。</p> :
      !pair && <p className="curve-hint">两日没有均完整到件的同户，无法计算同户差。</p>)}
    <div className="mon-plot"><HourlyCurve series={series} selection={{hour,choose,label:"24 小时结算电量"}}
      extrema={showExtrema ? {peak,valley} : undefined} onPreview={setPreview}
      tracks={{height:deltaHeight+tracks.length*18,describe:h=>(pair?"同户差 "+signed(pair.delta[h])+" MWh，":"")+weatherLabel(h),
        draw:(x,step)=><>
          {pair && <g className="paired-deltas" transform="translate(0 36)">
            <text x={x(-.5)-7} y="4" textAnchor="end">同户差</text>
            {!!magnitude && [-1,1].map(sign=><text key={sign} x={x(-.5)-7} y={-sign*23+4} textAnchor="end">
              {sign>0?"+":"−"}{Number(magnitude.toPrecision(3))}</text>)}
            <line x1={x(-.5)} x2={x(23.5)} stroke="var(--edge)"/>
            {pair.delta.map((v,i)=>{
              const length=26*Math.abs(Number(v))/(magnitude || 1);
              return <rect key={i} x={x(i)-step*.34} width={step*.68} y={Number(v)>0?-length:0} height={length}
                fill={Number(v)>0?"var(--rise)":"var(--fall)"} opacity={focus===i?1:.76}/>;
            })}</g>}
          {tracks.map((row,i)=>{
            const valid=row.values.filter(v=>v!==null), low=Math.min(...valid), high=Math.max(...valid);
            return <g key={row.name} transform={`translate(0 ${deltaHeight+i*18+2})`}>
              <text x={x(-.5)-7} y="11" textAnchor="end">{row.name}</text>
              {row.values.map((v,h)=>v===null ? <text key={h} x={x(h)} y="11" textAnchor="middle">–</text> :
                <rect key={h} x={x(h)-step/2+.6} width={step-1.2} height="14" fill={row.color}
                  opacity={high===low ? .3 : .1+.85*(v-low)/(high-low)}/>)}
            </g>;
          })}
        </>}}/></div>
    {station && <div className="station-reading">
      <select aria-label="结算日实况城市" value={station.city} onChange={e=>updatePageQuery({station_city:e.target.value})}>
        {station.cities.map(c=><option key={c.id} value={c.id}>{c.name}</option>)}</select>
      <span>{date.slice(5)} {clock(focus)} 格点实况</span>
      {tracks.map(t=><span key={t.name}>{t.name} <b>{weatherFormat(t.values[focus])}</b> {t.unit}</span>)}
      <details><summary>图表口径</summary>
        <p>气温、辐照分别按当日范围着色，颜色越深数值越高。两条曲线默认各自汇总当日到件户，同户差只比较两日读数均完整的用户。</p>
      </details>
    </div>}
    {weather.error && <p className="curve-hint">结算日气象读取失败{station?"，保留上次读数":""}。<button className="link-btn" onClick={weather.refresh}>重试</button></p>}
    {other && other.observed_mwh!==null && <p className="comparison-basis">
      {!paired && <span>两日到件 {data.summary.current_users} / {other.users} 户{other.status==="partial" && "（对照日不完整）"}</span>}
      {pair && <span>完整同户 {pair.users} 户　全天同户差 <b>{signed(pair.daily_delta)} MWh</b></span>}</p>}
    <div className="mon-readout"><label>时段<select aria-label="结算核查时段" value={hour} onChange={e=>choose(Number(e.target.value))}>
      {data.hours.map(h=><option key={h.hour} value={h.hour}>{intervalLabel(h.hour)}</option>)}</select></label>
      <span>已到电量 <strong>{mwh(data.hours[hour]?.mwh)} MWh</strong></span>
      <span>有效读数 {data.hours[hour]?.users} / {data.summary.current_users} 户</span>
      <a href={settlementLink(market,date,revision,"",hour)}>核对本段结算</a></div>
    {days.length>0 && <HistoryMatrix key={date} hour={focus} days={days} selected={other?.date} choose={showDay}/>}
  </section>;
}
