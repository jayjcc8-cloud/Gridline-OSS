import { type ReactNode, useLayoutEffect, useRef, useState } from "react";
import { clock, intervalLabel, mwh, type Value } from "./api";
import "./hourly-curve.css";

export function numeric(value: Value): number | null {
  if (value == null || !value.trim()) return null;
  const number = Number(value);
  return Number.isFinite(number) ? number : null;
}
type Tone = "prediction" | "actual" | "benchmark" | "cohort";
export type Series = {label: string; points: Value[]; tone: Tone; color?: string; historyAge?: number};

export function historicalSeries(days:{date:string; values:Value[]}[], end:string, selected:string):Series[] {
  return days.filter(d=>d.date!==selected && d.values.some(v=>v!==null))
    .sort((a,b)=>a.date.localeCompare(b.date)).map(d=>({
      label:d.date, points:d.values, tone:"actual", historyAge:(Date.parse(end)-Date.parse(d.date))/86400000
    }));
}

function extent(values: number[]): [number,number] {
  const low = Math.min(...values), high = Math.max(...values);
  const padding = Math.max((high-low)*.04, Math.abs(high)*.01, .01);
  return [low >= 0 ? Math.max(0, low-padding) : low-padding, high+padding];
}
function axisTicks(low:number, high:number, minStep:number) {
  const base=10**Math.floor(Math.log10((high-low)/5));
  const step=Math.max(minStep,base*([1,2,2.5,5,10].find(s=>s*base >= (high-low)/5) ?? 10));
  const first=Math.floor(low/step), last=Math.ceil(high/step);
  return Array.from({length:last-first+1},(_,i)=>(first+i)*step);
}
export function HourlyCurve({series, selection, unit="MWh", format=mwh, minStep=0, hourBand,
  emptyLabel="暂无可绘制的分时电量", chartLabel, reportPlot=false, compact=false, onPreview, tracks, extrema}: {chartLabel?:string; reportPlot?:boolean; compact?:boolean;  series: Series[]; unit?:string; format?:(v:number)=>string;
  hourBand?:{start:number;end:number;label:string};
  onPreview?:(hour:number|null)=>void;
  tracks?:{height:number; draw:(x:(hour:number)=>number,step:number)=>ReactNode; describe:(hour:number)=>string};
  extrema?: {peak:number; valley:number};
  minStep?:number; emptyLabel?:string; selection?: {
  hour: number; choose: (hour: number) => void; label: string; pointLabel?:(hour:number)=>string;
}}) {
  const rows = series.map(line=>line.points.map(numeric));
  const values = rows.flat().filter((v): v is number=>v !== null);
  const svg = useRef<SVGSVGElement>(null);
  const [hover, setHover] = useState<number | null>(null);
  function preview(h:number|null) {
    if (onPreview) { setHover(h); onPreview(h); }
  }
  const [width, setWidth] = useState(660);
  const interactive = !!selection && values.length > 0;
  useLayoutEffect(() => {
    const element = svg.current;
    if (!interactive || !element) return;
    const measure = () => setWidth(Math.max(240, Math.round(element.getBoundingClientRect().width)));
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => observer.disconnect();
  }, [interactive]);
  if (!values.length) return <div className="sheet-plot-empty">{emptyLabel}</div>;
  const [lower,upper] = extent(values);
  const grid=axisTicks(lower,upper,minStep);
  const low=grid[0], high=grid[grid.length-1];
  const w=selection ? width : compact ? 410 : 660, h=compact ? 150 : selection && w<420 ? 174 : reportPlot ? Math.min(312,Math.round(174+w*.14)) : tracks ? 212 : 232;
  const tickText=(value:number)=>tracks && Number.isInteger(value) ? String(value) : format(value);
  const left=Math.max(tracks ? 50 : 36, ...grid.map(v=>tickText(v).length*8+10)), right=24, top=14, bottom=reportPlot ? 32 : 24;
  const step=(w-left-right)/(tracks ? 24 : 23);
  const x=(i:number)=>left+(i+(tracks ? .5 : 0))*step;
  const y=(v:number)=>top+(high-v)*(h-top-bottom)/(high-low);
  const ticks=w<480 ? [0,6,12,18,23] : w<(reportPlot ? 900 : 620) ? [0,4,8,12,16,20,23] : [0,3,6,9,12,15,18,21,23];
  const selected = onPreview ? hover ?? selection?.hour : undefined;
  const cursor=selected ?? selection?.hour ?? 0;
  const height=h+(tracks?.height ?? 0);
  const labelY=height-(reportPlot ? 8 : 5);
  return <svg ref={svg} className="sheet-plot" viewBox={`0 0 ${w} ${height}`} role={selection ? "group" : "img"}
    onPointerLeave={()=>preview(null)}
    aria-label={selection?.label ?? chartLabel ?? series.map(line=>line.label).join("与")+"逐时曲线"}>
      {hourBand && <rect x={x(Math.max(0,hourBand.start-.5))} y={top}
        width={x(Math.min(23,hourBand.end-.5))-x(Math.max(0,hourBand.start-.5))} height={h-bottom-top} fill="var(--wash)">
        <title>{hourBand.label}</title></rect>}
      {grid.map((value,i)=>{
        return <g key={i}><line x1={left} y1={y(value)} x2={w-right} y2={y(value)} stroke="var(--line)"
          strokeDasharray={!tracks && !reportPlot && i!==0?"5 3":undefined}/>
          <text x={left-7} y={y(value)+4} textAnchor="end">{tickText(value)}</text></g>;
      })}
      {tracks && <g transform={`translate(0 ${h-bottom})`} aria-hidden="true">{tracks.draw(x,step)}</g>}
      {ticks.filter(i=>selected === undefined || Math.abs(i-selected)*step>(reportPlot ? 46 : 38))
        .map(i=><text x={x(i)} y={labelY} key={i} textAnchor="middle">{clock(i)}</text>)}
      {selected !== undefined && <g className="curve-selection">
        <rect x={x(selected)-step/2} y={top} width={step} height={height-bottom-top} fill="var(--primary)" opacity=".075"/>
        {reportPlot && <rect className="curve-time" x={x(selected)-24} y={height-23} width="48" height="22" rx="4" fill="var(--ink)"/>}
        <text x={x(selected)} y={labelY} textAnchor="middle">{clock(selected)}</text>
      </g>}
    {series.map((line,k)=>{
      const age=line.historyAge;
      const stroke=line.color ?? (age===undefined ? `var(--${line.tone})` : "var(--history)");
      let path="";
      rows[k].forEach((v,i)=>{if(v!==null) path+=(i===0 || rows[k][i-1]===null?" M":" L")+x(i)+" "+y(v);});
      return <g key={line.label} data-series={line.label} opacity={age===undefined ? 1 : Math.max(0.22,0.68-age*0.019)}>
        <path d={path} fill="none" stroke={stroke} strokeWidth={age===undefined ? tracks ? line.tone==="actual" ? 2.5 : 1.8 : 2.5 : 1.3}
        strokeDasharray={line.tone==="prediction" || (tracks && line.tone==="benchmark")?"8 5":undefined} strokeLinejoin="round" strokeLinecap="round"/>
        {extrema && line.tone==="actual" && [extrema.peak,extrema.valley].map((hour,i)=>{
          const value=rows[k][hour];
          return value!==null && <path key={hour} className={i===0?"peak-marker":"valley-marker"}
            transform={`translate(${x(hour)} ${y(value)}) rotate(${i===0?0:180})`} d="M0 -12L-5 -4H5Z"/>;
        })}
        {rows[k].map((v,i)=>v!==null && rows[k][i-1]==null && rows[k][i+1]==null &&
          <circle key={i} cx={x(i)} cy={y(v)} r={2.5} fill={stroke}/>)}</g>;
    })}
    {selection && <g className="hour-cursor">
      <line x1={x(cursor)} x2={x(cursor)} y1={top} y2={height-bottom} stroke="var(--muted)" strokeDasharray="3 3"/>
      {rows.map((line,k)=>series[k].historyAge===undefined && line[cursor] != null && <circle key={k} cx={x(cursor)} cy={y(line[cursor]!)}
        r={tracks || reportPlot ? 4.5 : 3.5} fill={series[k].color ?? `var(--${series[k].tone})`} stroke="white" strokeWidth={1.5}/>)}
      {Array.from({length:24}, (_,hour)=>{
        const label = [(selection.pointLabel ?? intervalLabel)(hour), ...series.flatMap((s,i)=>{
          if (s.historyAge!==undefined) return [];
          const value=rows[i][hour];
          return s.label+" "+(value==null ? "缺测" : format(value)+" "+unit);
        }), ...(tracks ? [tracks.describe(hour)] : [])].join("，");
        return <rect key={hour} className="curve-hit" data-hour={hour} role="button" aria-label={label}
          tabIndex={hour===selection.hour ? 0 : -1} aria-pressed={hour===selection.hour}
          x={x(hour)-step/2} y={top} width={step} height={height-bottom-top} fill="transparent"
          onPointerEnter={e=>{if(e.pointerType==="mouse") preview(hour);}}
          onPointerLeave={()=>preview(null)}
          onClick={()=>selection.choose(hour)} onKeyDown={e=>{
            preview(null);
            const next=({ArrowLeft:Math.max(0,hour-1), ArrowRight:Math.min(23,hour+1), Home:0, End:23,
              Enter:hour, " ":hour} as Record<string,number>)[e.key];
            if(next===undefined) return;
            e.preventDefault();
            selection.choose(next);
            e.currentTarget.ownerSVGElement?.querySelector<SVGRectElement>(`[data-hour="${next}"]`)?.focus();
          }}>{!onPreview && <title>{label}</title>}</rect>;
      })}
    </g>}
  </svg>;
}
