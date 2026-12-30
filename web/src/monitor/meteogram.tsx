import { useEffect, useRef, useState } from "react";
import { area, curveMonotoneX, line } from "d3-shape";
import { clock } from "../shared/api";
import { weatherFormat, weatherMetrics, weatherPoints } from "../shared/weather-metrics";
import "./meteogram.css";

export const metrics = {...weatherMetrics,
  wind_speed_10m_ms: {name:"10 米风速", unit:"m/s"},
  cloud_cover_pct: {name:"总云量", unit:"%"},
};
export type Metric = keyof typeof metrics;
const colors:Record<Metric,string>={
  temperature_c:"var(--actual)",apparent_temperature_c:"var(--actual)",relative_humidity_pct:"#526447",
  precipitation_mm:"#196456",wind_speed_10m_ms:"#67703a",shortwave_radiation_w_m2:"#976610",cloud_cover_pct:"var(--muted)",
};
const standard:Metric[]=["temperature_c","precipitation_mm","wind_speed_10m_ms","shortwave_radiation_w_m2"];
const hours=Array.from({length:24},(_,i)=>i);
const plotHeight=334;
const xAt=(i:number,width:number)=>(i+.5)*width/24;

function Track({field,values,top,height,width,hour}:{
  field:Metric;values:(number|null)[];top:number;height:number;width:number;hour:number;
}) {
  const present=values.filter(v=>v!==null);
  const color=colors[field],rain=field==="precipitation_mm";
  const fromZero=rain || field==="shortwave_radiation_w_m2" || field==="wind_speed_10m_ms";
  const max=Math.max(...present), min=Math.min(...present,fromZero?0:Infinity);
  const x=(i:number)=>xAt(i,width);
  const bottom=top+height-10;
  const y=(v:number)=>max===min ? fromZero?bottom:top+height/2 : bottom-(height-20)*(v-min)/(max-min);
  const value=values[hour];
  const stroke=line<number|null>().defined(v=>v!==null).curve(curveMonotoneX).x((_,i)=>x(i)).y(v=>y(v!));
  const fill=area<number|null>().defined(v=>v!==null).curve(curveMonotoneX).x((_,i)=>x(i)).y0(bottom).y1(v=>y(v!));
  return <g data-field={field}>
    <path d={`M0 ${top}H${width}`} stroke="var(--line)"/>
    {present.length>0 && <>
      <path d={`M0 ${bottom}H${width}`} stroke="var(--line)"/>
      {[...new Set([max,min])].map(v=><text key={v} x={-6} y={y(v)+4} textAnchor="end">{weatherFormat(v)}</text>)}
      {!rain && <>
        <path d={fill(values) ?? ""} fill={color} opacity={field==="shortwave_radiation_w_m2"?.19:.07}/>
        <path d={stroke(values) ?? ""} fill="none" stroke={color} strokeWidth={height>90?2:1.5}/>
      </>}
    </>}
    {values.map((v,i)=>{
      if(v===null) return <path key={i} d={`M${x(i)-1.5} ${bottom+2}l3 -4`} stroke="var(--faint)" strokeWidth="1.4"/>;
      if(rain) return <rect key={i} x={x(i)-width/72} width={width/36} y={y(v)-.75}
        height={Math.max(1.5,bottom-y(v)+.75)} fill={color} opacity={v===0?.54:.85}/>;
      if(values[i-1]==null || values[i+1]==null) return <circle key={i} cx={x(i)} cy={y(v)} r="2.35" fill={color}/>;
      return null;
    })}
    {value!==null && <circle cx={x(hour)} cy={y(value)} r="4" fill={color} stroke="white" strokeWidth="1.5"/>}
  </g>;
}

export function Meteogram({batch,field,chooseMetric,hour,chooseHour,preview,city}:{
  batch:Parameters<typeof weatherPoints>[0]; field:Metric; chooseMetric:(key:Metric)=>void;
  hour:number;chooseHour:(h:number)=>void; preview:(h:number|null)=>void; city:string;
}) {
  const root=useRef<SVGSVGElement>(null);
  const [size,resize]=useState(430);
  useEffect(()=>{
    const observer=new ResizeObserver(([entry])=>resize(Math.round(entry.contentRect.width)));
    observer.observe(root.current!);
    return ()=>observer.disconnect();
  },[]);
  const width=Math.max(100,size-42);
  const tracks=[field,...standard.filter(k=>k!==field).slice(0,3)].map((key,i)=>({
    field:key,values:weatherPoints(batch,key).map(v=>v==null?null:Number(v)),
    top:i===0?0:130+68*(i-1),height:i===0?130:68,
  }));
  const reading=(h:number)=>clock(h)+" "+tracks.map(t=>{
    const value=t.values[h];
    return metrics[t.field].name+(value==null?"无归档值":weatherFormat(value)+metrics[t.field].unit);
  }).join("，");
  return <div className="meteogram" role="group" aria-label={city+"逐时"+metrics[field].name}>
    <div className="met-fields">{tracks.map(t=>
      <button type="button" key={t.field} aria-pressed={field===t.field} style={{height:t.height,color:colors[t.field]}}
        onClick={()=>chooseMetric(t.field)}>
        <span>{metrics[t.field].name}</span>
        <b>{weatherFormat(t.values[hour])}</b> <small>{metrics[t.field].unit}</small>
      </button>)}
    </div>
    <svg ref={root} height={plotHeight+27} width="100%" onPointerLeave={()=>preview(null)}
      onKeyDown={e=>{
        const h=({ArrowLeft:Math.max(hour-1,0),ArrowRight:Math.min(hour+1,23),Home:0,End:23,Enter:hour," ":hour} as Record<string,number>)[e.key];
        if(h===undefined) return;
        e.preventDefault();
        preview(null);
        chooseHour(h);
        root.current?.querySelector<SVGGElement>('[data-hour="'+h+'"]')?.focus({preventScroll:true});
      }}>
      <g transform="translate(38 0)">
        {hours.filter(h=>h%(width<330?6:3)===0 || h===23).map(h=>
          <g key={h} transform={`translate(${xAt(h,width)} 0)`}>
            <path d={"M0 0V"+plotHeight} stroke="var(--line)" strokeDasharray="3 3"/>
            <text y={plotHeight+17} textAnchor={h===23?"end":"middle"}>{String(h).padStart(2,"0")}</text>
          </g>)}
        <rect x={hour*width/24} width={width/24} height={plotHeight} fill="var(--wash)"/>
        <path d={`M${xAt(hour,width)} 0V${plotHeight}`} stroke="var(--muted)" strokeDasharray="4 3"/>
        {tracks.map(t=><Track key={t.field} {...t} width={width} hour={hour}/>)}
        {hours.map(h=><g key={h} data-hour={h} tabIndex={h===hour?0:-1} role="button" aria-label={reading(h)}
          aria-pressed={hour===h} onPointerMove={e=>{if(e.pointerType==="mouse")preview(h);}}
          onClick={()=>{preview(null);chooseHour(h);}}>
          <rect x={h*width/24} width={width/24} height={plotHeight+22} fill="transparent"/>
        </g>)}
      </g>
    </svg>
  </div>;
}
