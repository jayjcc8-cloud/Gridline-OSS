import { memo, useEffect, useRef, useState } from "react";
import { clock, intervalLabel, mwh, useQuery, type Value } from "../shared/api";
import { historicalSeries, HourlyCurve } from "../shared/hourly-curve";
import { updatePageQuery, type Market } from "../app/navigation";
import { QueryStatus } from "../shared/query-status";

type DailyCurve = {date:string; values:Value[]};
type SummaryDay = DailyCurve & {status:string; mwh:Value};
type Batch = {start:string; end:string; revision:number; users:Record<string,SummaryDay[]>};
type Entry = {user_code:string; company_name:string|null; city?:string; industry?:string; rank_mwh:Value; complete_days:number};
const batchSize = 8;

const HistoryPlot=memo(function HistoryPlot({days,end,name}:{days:SummaryDay[];end:string;name:string}) {
  const lines=historicalSeries(days,end,end);
  const last=days.find(d=>d.date===end);
  if (last) lines.push({label:end,points:last.values,tone:"actual"});
  return <HourlyCurve compact chartLabel={name+"近 25 日原始分时电量"} series={lines} emptyLabel="窗口内无有效结算读数"/>;
});

function CurveRows({users,market,revision,actuals_at,end,byMean,open,href,hour}: BrowserProps) {
  const params = new URLSearchParams({market,revision:String(revision),view:"curves",...(actuals_at && {actuals_at}),...(end && {date:end})});
  users.forEach(u=>params.append("user_codes",u.user_code));
  const query = useQuery<Batch>("/api/monitor/day?"+params);
  if (!query.data) return <div className="profile-batch-loading"><QueryStatus loading="读取分户曲线…" error={query.error} retry={query.retry}/></div>;
  const batch = query.data;
  return <div className="profile-cards">{users.map(u=>{
    const days = batch.users[u.user_code], last = days.find(d=>d.date===batch.end);
    const values=last?.values ?? Array<Value>(24).fill(null);
    const observed=values.flatMap(v=>v===null?[]:[Number(v)]);
    const low=Math.min(...observed), high=Math.max(...observed);
    const name = u.company_name || u.user_code;
    const dayValue = !last ? "截止日未到件" : last.status==="invalid" ? "截止日记录无效" :
      last.status==="complete" ? "截止日 "+mwh(last.mwh)+" MWh" : "截止日不完整"+(last.mwh==null ? "" : " · 已读 "+mwh(last.mwh)+" MWh");
    return <article key={u.user_code} className="curve-card">
      <header><h2><a href={href(u.user_code)} data-profile={u.user_code} onClick={e=>{
        if (!e.metaKey && !e.ctrlKey && !e.shiftKey && !e.altKey) {e.preventDefault();open(u.user_code);}
      }}>{name}</a></h2><span>{[u.user_code,u.city,u.industry].filter(Boolean).join("　")}</span>
        {(byMean || u.rank_mwh===null) && <small>{dayValue}</small>}</header>
      <div className="card-usage"><span>{byMean ? "完整日均" : "截止日电量"}</span><b>{mwh(u.rank_mwh)}</b>
        {byMean && <span>{u.complete_days} 个完整日</span>}</div>
      <HistoryPlot days={days} end={batch.end} name={name}/>
      <div className="profile-scan" role="group" aria-label={name+" 截止日分时电量"}>
        {values.map((v,h)=><button key={h} type="button" aria-pressed={h===hour} tabIndex={h===hour?0:-1}
          aria-label={clock(h)+" "+(v===null?"无读数":mwh(v)+" MWh")} title={clock(h)+"　"+mwh(v)+" MWh"}
          onClick={()=>updatePageQuery({hour:String(h)})}
          onKeyDown={e=>{
            const next=({ArrowRight:Math.min(h+1,23),ArrowLeft:Math.max(h-1,0),Home:0,End:23} as Record<string,number>)[e.key];
            if (next===undefined) return;
            e.preventDefault();
            updatePageQuery({hour:String(next)});
            e.currentTarget.parentElement?.querySelectorAll("button")[next].focus({preventScroll:true});
          }}>
          <i className={v===null?"no-reading":undefined} style={v===null?undefined:{opacity:high===low ? Number(v)===0 ? .07 : .55 : .07+.93*(Number(v)-low)/(high-low)}}/>
        </button>)}
      </div>
      <div className="profile-reading"><span>{clock(hour)}</span><b>{mwh(values[hour])}</b></div>
    </article>;
  })}</div>;
}

type BrowserProps = {actuals_at?:string; hour:number; users:Entry[]; market:Market; revision:number; end?:string; byMean:boolean;
  open:(code:string)=>void; href:(code:string)=>string};

export function ProfileBrowser({active,...props}:BrowserProps & {active:boolean}) {
  const [count,setCount]=useState(batchSize);
  const sentinel=useRef<HTMLButtonElement>(null);
  const {users}=props;
  const more=count<users.length;
  useEffect(()=>{
    const node=sentinel.current;
    if (!active || !more || !node) return;
    const observer=new IntersectionObserver(entries=>{
      if (entries.some(e=>e.isIntersecting)) {observer.disconnect();setCount(n=>n+batchSize);}
    });
    observer.observe(node);
    return ()=>observer.disconnect();
  },[active,more,count]);
  const batches=[];
  for (let i=0;i<Math.min(count,users.length);i+=batchSize) {
    batches.push(<CurveRows key={i} {...props} users={users.slice(i,i+batchSize)}/>);
  }
  return <section hidden={!active} aria-label="连续浏览用户曲线">
    <div className="profile-browse-key">
      <h2>分户负荷对照</h2>
      <span className="age-key"/>近 25 日 <span className="last-key"/>截止日
      <span className="scan-guide">逐户按当日用电量着色 · 浅低深高，斜线缺测</span>
      <label>比较时段 <select value={props.hour} onChange={e=>updatePageQuery({hour:e.target.value})}>
        {Array.from({length:24},(_,h)=><option value={h} key={h}>{intervalLabel(h)}</option>)}
      </select></label>
    </div>
    <div className="profile-labels"><span>企业 / 用户编号</span><span>{props.byMean?"日均":"日电量"} MWh</span>
      <span>近 25 日曲线　MWh</span>
      <div className="profile-scan">{Array.from({length:24},(_,h)=><span key={h}>{String(h).padStart(2,"0")}</span>)}</div>
      <span>{clock(props.hour)} MWh</span></div>
    {batches}
    {more && <button type="button" className="btn browse-more" ref={sentinel} onClick={()=>setCount(n=>n+batchSize)}>继续浏览下一组用户</button>}
  </section>;
}
