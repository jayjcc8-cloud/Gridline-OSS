import { intervalLabel, mwh, type Value } from "./api";
import { LoadHeatLegend, loadHeatColor, loadHeatScale } from "./load-heat-scale";

export type HeatDay = {date:string; values:Value[]; corrections:Record<number,string>};

function MiniCurve({values,low,high}:{values:Value[];low:number;high:number}) {
  const y=(v:string)=>17-(Number(v)-low)/(high-low||1)*15;
  const path=values.map((v,i)=>v===null ? "" : ((i===0 || values[i-1]===null)?"M":"L")+i*3+" "+y(v)).join(" ");
  return <svg aria-hidden="true" viewBox="0 0 70 20"><path d={path} fill="none" stroke="currentColor" strokeWidth="1.5"/>
    {values.map((v,i)=>v!==null && values[i-1]==null && values[i+1]==null && <circle key={i} cx={3*i} cy={y(v)} r="1.5"/>)}</svg>;
}

export function LoadHeatmap({days,date,hour,select,inspect}: {days:HeatDay[];date:string;hour:number;select:(day:string,h:number)=>void;inspect:()=>void}) {
  const scale=loadHeatScale(days);
  function keyMove(e:React.KeyboardEvent<HTMLButtonElement>, row:number,h:number) {
    const steps:Record<string,[number,number]>={ArrowLeft:[0,-1],ArrowRight:[0,1],ArrowUp:[-1,0],ArrowDown:[1,0]};
    if (!steps[e.key]) return;
    e.preventDefault();
    const [dy,dx]=steps[e.key], nextRow=Math.max(0,Math.min(days.length-1,row+dy)), nextHour=Math.max(0,Math.min(23,h+dx));
    select(days[nextRow].date,nextHour);
    e.currentTarget.closest(".heat-grid")?.querySelector<HTMLButtonElement>(`[data-cell="${nextRow}-${nextHour}"]`)?.focus();
  }
  return <section className="profile-heat"><h3>逐日逐时热力图</h3>
    <LoadHeatLegend scale={scale} corrections/>
    <div className="heat-scroll"><div className="heat-grid">
      <div className="heat-row heat-head"><span>日期</span><span>日曲线</span>
        {Array.from({length:24},(_,h)=><span key={h}>{h%3===0 || h===23?h:""}</span>)}</div>
      {days.map((d,row)=><div key={d.date} className={"heat-row"+(d.date===date?" is-selected":"")}>
        <button className="heat-day" aria-label={"查看 "+d.date+" 曲线"} onClick={()=>{select(d.date,hour);inspect();}}>{d.date.slice(5)}</button>
        <MiniCurve values={d.values} low={Math.min(scale?.low ?? 0,0)} high={Math.max(scale?.high ?? 0,0)}/>
        {d.values.map((v,h)=>{
          const active=d.date===date && hour===h, corrected=d.corrections[h]!==undefined;
          const label=d.date+" "+intervalLabel(h)+" · 结算 "+(v===null?"缺失":mwh(v)+" MWh")+(corrected?" · 样本 "+mwh(d.corrections[h])+" MWh":"");
          return <button key={h} type="button" data-cell={row+"-"+h} className={"heat-cell"+(v===null?" heat-missing":"")}
            style={loadHeatColor(v,scale)}
            tabIndex={active?0:-1} aria-pressed={active} aria-label={label} title={label}
            onClick={()=>{select(d.date,h);inspect();}} onKeyDown={e=>keyMove(e,row,h)}>{corrected?"◆":""}</button>;
        })}
      </div>)}
    </div></div></section>;
}
