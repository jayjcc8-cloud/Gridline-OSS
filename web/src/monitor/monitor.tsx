import { BoardCurve } from "./board-curve";
import { ArchiveDatePicker } from "../shared/archive-date-picker";
import { DeliveryStatus, type ForwardStatus } from "../forward/delivery-status";
import { beijingInput, shiftDay, prettyDateTime } from "../shared/time";
import { LoadHeatmap } from "../shared/load-heatmap";
import type { HeatDay } from "../shared/load-heatmap";
import { MarketWeather } from "./market-weather";
import { SettlementInvestigation, clearedInspection } from "./meter-monitor";
import { SampleEditor } from "../settlements/sample-editor";
import { QueryStatus } from "../shared/query-status";
import { useEffect, useMemo, useRef, useState } from "react";
import { type Catalog, type Hour, send, mirror, intervalLabel, monitorPollMs, mwh, useQuery, useUserNames, type Value } from "../shared/api";
import { marketInfo, marketName } from "../app/markets";
import { portfolioName } from "../forecast/forecast-api";
import type { Header } from "../forecast/forecast-api";
import { historicalSeries, HourlyCurve } from "../shared/hourly-curve";
import type { Series } from "../shared/hourly-curve";
import { marketLink, sampleLink, settlementLink, updatePageQuery, usePageQuery } from "../app/navigation";
import type { Market } from "../app/navigation";
import { UserIdentity } from "../shared/user-identity";
import "./monitor.css";

type Status = "complete" | "partial" | "invalid" | "absent";
const statusNames: Record<Status,string> = {complete:"到件完整", partial:"部分待核", invalid:"记录无效", absent:"未到件"};
const flagNames = {missing_hours:"缺时段", daily_check:"日合计待核", invalid:"记录无效", zero:"全天零电量", high:"用量偏高", low:"用量偏低"};
type Flag = keyof typeof flagNames;
const filters = {all:"全部用户", anomalies:"仅看异常", ...flagNames, insufficient:"同日型参考不足"};
type Filter = keyof typeof filters;
type Reading = {
  user_code: string; current_status: Status; record_status: string | null; received_hours: number;
  current_mwh: Value; observed_mwh: Value; flags: Flag[]; reference_count: number;
  reference_mwh: Value; difference_mwh: Value; deviation_pct: Value;
};
type Actuals = {actuals_at?:string; user_hourly_batch?:string | null};
function cutoff(data:Actuals):Record<string,string> {
  return data.actuals_at ? {actuals_at:data.actuals_at} : {};
}
type SettlementDay = Actuals & {
  market: Market; date: string; day_type: string | null; revision: number; snapshot_id: string; trial?: boolean;
  available_at: string | null; availability_basis: string; latest_received_date: string | null;
  summary: {status: "complete" | "partial" | "no_data"; current_users: number; current_complete_users: number;
    anomaly_users: number; observed_mwh: Value; flag_counts: Record<Flag,number>};
  hours: Hour[]; users: Reading[];
};
type UserReport = Actuals & Reading & Pick<SettlementDay,"date"|"day_type"|"revision"|"market"> & {
  days: {date: string; day_type: string | null; mwh: Value; observed_mwh: Value; status: Status}[];
  hours: {hour: number; current_mwh: Value; reference_mwh: Value}[];
  reference_days: {date: string; mwh: string}[];
};
const fileStatus = {complete:"文件内完整", partial:"文件内待核", no_data:"未到件"};
const rateFormat = new Intl.NumberFormat("zh-CN", {minimumFractionDigits:2, maximumFractionDigits:2});
function percent(row: Reading) {
  if (row.deviation_pct === null) return "—";
  const label = rateFormat.format(Number(row.deviation_pct)) + "%";
  return label === "10.00%" && (row.flags.includes("high") || row.flags.includes("low")) ? ">10.00%" : label;
}
const pageSize = 10;

function updateLink(fields: Record<string,string>) {
  const url = new URL(location.href);
  if (!url.searchParams.has("tab") && url.searchParams.has("user")) url.searchParams.set("tab","users");
  updatePageQuery(fields, url);
}

function userLink(data: Actuals & Pick<SettlementDay,"market"|"revision"|"date">, hour: number, fields: Record<string,string> = {}) {
  const candidate = new URLSearchParams(location.search).get("candidate");
  return marketLink(data.market, {view:"monitor",tab:"users",date:data.date,revision:String(data.revision),...cutoff(data),
    hour:String(hour), ...(candidate && {candidate}), ...fields});
}

function checkResult(row: Reading, kind: string | null) {
  if (row.flags.length) return row.flags.map(f=>flagNames[f]).join(" · ");
  if (row.current_status === "absent") return "未到件";
  if (!kind) return "日型待核";
  if (row.reference_count < 3) return "参考不足 " + row.reference_count + "/3";
  if (Number(row.reference_mwh) === 0) return "同日型均值为零";
  return "阈值内";
}

function matches(row: Reading, filter: Filter) {
  if (filter === "all") return true;
  if (filter === "anomalies") return row.flags.length > 0;
  if (filter === "insufficient") return row.reference_count < 3;
  return row.flags.includes(filter);
}

type OverviewDay = Actuals & Pick<SettlementDay,"market"|"revision"|"date"|"day_type"|"hours"|"summary">;

function SettlementSummary({data, hour}: {data: OverviewDay; hour: number}) {
  const s = data.summary;
  return <dl className="mon-summary" aria-label="结算到件概况">
    <div><dt>结算状态</dt><dd className={'mon-file-status ' + s.status}>{data.user_hourly_batch ? statusNames[s.status==="no_data"?"absent":s.status] : fileStatus[s.status]}</dd>
      <small>{s.current_complete_users} 户记录完整</small></div>
    <div><dt>到件用户</dt><dd>{s.current_users}<small> 户</small></dd></div>
    <div><dt>已到电量</dt><dd>{mwh(s.observed_mwh)}<small> MWh</small></dd></div>
    <div><dt>用户用量异常</dt><dd><a href={userLink(data,hour,{filter:"anomalies"})}>{s.anomaly_users}<small> 户</small></a>
      <small className="mon-scope-note">原件负读数另查</small></dd></div>
  </dl>;
}

function DayFlags({data,hour,filter,apply}: {data:OverviewDay;hour:number;filter?:Filter;apply?:(f:Filter)=>void}) {
  const counts=data.summary.flag_counts;
  const max=Math.max(1,...Object.values(counts));
  return <section className="panel mon-flags" aria-labelledby="mon-flags-title">
    <div className="panel-head"><h2 id="mon-flags-title">全日异常分布</h2><span>同户可有多项</span></div>
    <div className="mon-flag-list">{(Object.keys(flagNames) as Flag[]).map(flag=><button key={flag}
      type="button" aria-pressed={apply ? filter===flag : undefined} aria-controls={apply ? "mon-directory" : undefined} onClick={()=>{
        if (!apply) { location.assign(userLink(data,hour,{filter:flag})); return; }
        apply(filter===flag?"all":flag);
        if (matchMedia("(max-width: 700px)").matches) document.getElementById("mon-directory")?.scrollIntoView();
      }}>
      <span>{flagNames[flag]}</span><i className="mon-bar" aria-hidden="true"><i style={{width:(counts[flag]/max*100)+"%"}}/></i>
      <b>{counts[flag]} <small>户</small></b></button>)}</div>
  </section>;
}

function RecentHistory({report}: {report: UserReport}) {
  const [numDays,setNumDays] = useState(7);
  const [picked,setPicked] = useState("");
  const rows = report.days.slice(-numDays);
  const values = rows.flatMap(r=>r.observed_mwh===null?[]:[Number(r.observed_mwh)]);
  const min=Math.min(0,...values), max=Math.max(0,...values), range=max-min||1;
  const active=rows.find(r=>r.date===picked) ?? rows[rows.length-1];
  return <div className="mon-history"><div className="mon-subhead"><h3>逐日结算电量 <small>MWh</small></h3>
    <select aria-label="查看天数" value={numDays} onChange={e=>setNumDays(Number(e.target.value))}>
      <option value={7}>近 7 天</option><option value={14}>近 14 天</option></select></div>
    <div className="mon-days" style={{gridTemplateColumns:"repeat("+rows.length+",minmax(0,1fr))"}}>
      {rows.map(row=><button className="mon-day" key={row.date} type="button" aria-pressed={row.date===active.date}
        aria-label={[row.date,row.day_type ?? "日型待核",statusNames[row.status],mwh(row.observed_mwh)+" MWh"].join("，")} onClick={()=>setPicked(row.date)}>
        <span className="mon-stick-track" aria-hidden="true">{row.observed_mwh===null ? "—" : <i className="mon-stick"
          style={{bottom:(Math.min(0,Number(row.observed_mwh))-min)/range*100+"%", height:Math.abs(Number(row.observed_mwh))/range*100+"%"}}/>}</span>
        <span>{row.date.slice(numDays===7?5:8)}</span></button>)}
    </div>
    <p className="mon-day-caption" aria-live="polite">{active.date} · {active.day_type ?? "日型待核"} · {statusNames[active.status]} · 已到 {mwh(active.observed_mwh)} MWh</p>
    <details><summary>逐日明细</summary><table><thead><tr><th>结算日</th><th>日型</th><th>已到 MWh</th><th>状态</th></tr></thead>
      <tbody>{rows.map(r=><tr key={r.date}><td>{r.date}</td><td>{r.day_type ?? "日型待核"}</td><td>{mwh(r.observed_mwh)}</td><td>{statusNames[r.status]}</td></tr>)}</tbody></table></details>
  </div>;
}

export function ProfileWindow({market,code,revision,date,windowEnd,hour,choose,actuals_at}: {
  market:Market; code:string; revision:number; actuals_at?:string; date?:string; windowEnd?:string; hour:number; choose:(hour:number)=>void;
}) {
  const anchor=windowEnd || date;
  const args=new URLSearchParams({market,user_code:code,revision:String(revision),profile:"true",...cutoff({actuals_at}),...(anchor && {date:anchor})});
  const query=useQuery<Omit<UserReport,"days"> & {days:(UserReport["days"][number] & HeatDay)[]}>("/api/monitor/user?"+args);
  if (!query.data) return <QueryStatus loading="正在读取 25 日曲线…" error={query.error} retry={query.retry}/>;
  const window=query.data;
  const selected=window.days.find(d=>d.date===date) ?? window.days[window.days.length-1];
  const select=(day:string,h:number)=>updatePageQuery({window_end:window.date,date:day,hour:String(h)});
  return <><div className="profile-window-range">
    <span>{window.days[0].date} 至 <b>{window.date}</b> · 修订 {revision}</span>
    <ArchiveDatePicker label="窗口截止日" value={{start:window.date,end:window.date}}
      onChange={({start})=>updatePageQuery({window_end:start,date:start})}/>
    {anchor && <button className="link-btn" onClick={()=>updatePageQuery({window_end:"",date:""})}>最近到件日</button>}</div>
    <div className="load-analysis">
      <section id="profile-inspect" className="profile-inspect" aria-label="选中日期的曲线">
        <label className="profile-day-picker">对照日 <select aria-label="对照日" value={selected.date} onChange={e=>select(e.target.value,hour)}>
          {[...window.days].reverse().map(d=><option key={d.date}>{d.date}</option>)}</select></label>
        <UserProfile code={code} data={{market,date:selected.date,revision,actuals_at}} hour={hour} choose={choose} embedded
          historyDays={window.days} initial={selected.date===window.date ? window : undefined} corrections={selected.corrections} refresh={query.refresh}/>
      </section><LoadHeatmap days={window.days} date={selected.date} hour={hour} select={select}
      inspect={()=>{if (matchMedia("(max-width:1040px)").matches) document.getElementById("profile-inspect")?.scrollIntoView({block:"start"});}}/>
    </div></>;
}

export function UserProfile({code,name,data:context,hour,choose,embedded=false,initial,historyDays,corrections={},refresh}: {
  code:string; name?:string; data:Actuals & {market:Market; date?:string; revision?:number}; hour:number; choose:(hour:number)=>void; embedded?:boolean;
  initial?:UserReport; historyDays?:HeatDay[]; corrections?:Record<number,string>; refresh?:()=>void;
}) {
  const args=new URLSearchParams({market:context.market,user_code:code,...cutoff(context)});
  if (context.date) args.set("date",context.date);
  if (context.revision) args.set("revision",String(context.revision));
  const query=useQuery<UserReport>(initial ? null : "/api/monitor/user?"+args);
  const data=initial ?? query.data;
  const forecasts=useQuery<Header[]>(data ? "/api/forecasts?"+new URLSearchParams({market:data.market,delivery_date:data.date}) : null);
  const versions=useMemo(()=>{
    const byPortfolio=new Map<string,Header>();
    for (const candidate of forecasts.data ?? []) {
      const key=JSON.stringify([candidate.portfolio,candidate.scope]);
      if (!byPortfolio.has(key)) byPortfolio.set(key,candidate);
    }
    return Array.from(byPortfolio.values());
  },[forecasts.data]);
  const u=data;
  if (!u || !data) return <QueryStatus loading="正在读取结算资料…" retryLabel="重试" error={query.error} retry={query.retry}/>;
  const series:Series[]=[{label:"本户结算",tone:"actual",points:u.hours.map(h=>h.current_mwh)}];
  if (u.reference_count===3) series.push({label:"同日型均值",tone:"benchmark",points:u.hours.map(h=>h.reference_mwh)});
  if (Object.keys(corrections).length) series.push({label:"处理后样本",tone:"prediction",points:u.hours.map(h=>corrections[h.hour] ?? h.current_mwh)});
  const current=u.hours[hour];
  const background=historyDays ? historicalSeries(historyDays,historyDays[historyDays.length-1].date,data.date) : [];
  return <><div className="panel-head mon-profile-head"><div><h2 className="mon-profile-name">
    {embedded ? data.date+" 分时核查" : <UserIdentity code={code} name={name}/>}</h2></div>
    <strong className={u.flags.length?"mon-alert":"mon-neutral"}>{checkResult(u,data.day_type)}</strong>
    {!embedded && <span>{data.date} · 修订 {data.revision}</span>}
    {!embedded && <a href={marketLink(data.market,{view:"profiles",user:code,date:data.date,revision:String(data.revision),...cutoff(data),hour:String(hour)})}>查看用户档案</a>}</div>
    <div className="mon-profile-body"><dl className="mon-user-totals">
      <div><dt>已到电量 · MWh</dt><dd>{mwh(u.observed_mwh)}</dd></div>
      <div><dt>同日型日均 · MWh</dt><dd>{mwh(u.reference_mwh)}</dd></div>
      <div><dt>偏离率</dt><dd>{percent(u)}</dd></div>
    </dl>
    <p className="mon-source-line">{statusNames[u.current_status]} · 有效 {u.received_hours} / 24 段
      {u.current_status==="invalid" && u.record_status && " · 原始状态 "+u.record_status}
      {u.current_status==="partial" && u.received_hours<24 && " · 缺 "+u.hours.filter(h=>h.current_mwh===null).map(h=>String(h.hour).padStart(2,"0")+":00").join("、")}</p>
    <div className="mon-subhead"><h3>{historyDays ? "近 25 日分时曲线" : "本户分时曲线"}</h3><div className="mon-legend">
      {historyDays && <span><i className="age-key"/>历史至近期</span>}{series.map(s=><span key={s.tone}><i style={{background:"var(--"+s.tone+")"}}/>{historyDays && s.tone==="actual" ? "对照日" : s.label}</span>)}</div></div>
    <HourlyCurve series={[...background,...series]} selection={{hour,choose,label:historyDays ? "近 25 日分时曲线对照" : "本户 24 小时结算电量"}}/>
    <div className="mon-readout"><label>时段<select value={hour} onChange={e=>choose(Number(e.target.value))}>
      {u.hours.map(h=><option key={h.hour} value={h.hour}>{intervalLabel(h.hour)}</option>)}</select></label>
      <span>原始结算 <b>{mwh(current.current_mwh)}</b> MWh</span>
      {corrections[hour]!==undefined && <span>修正样本 <b>{mwh(corrections[hour])}</b> MWh</span>}
      {u.reference_count===3 && <span>同日型 <b>{mwh(current.reference_mwh)}</b> MWh</span>}
      <a href={settlementLink(data.market,data.date,data.revision,code,hour)}>查本户本段结算</a>
      {!mirror && !data.user_hourly_batch && ["complete","partial"].includes(u.current_status) && <SampleEditor key={[data.market,data.revision,code,data.date,hour].join("/")} onSaved={refresh} cell={{market:data.market,revision:data.revision,day:data.date,user_code:code,hour}}/>}</div>
    <details className="mon-reference"><summary>同日型参考 · {u.reference_count} / 3 天</summary>
      <p>{!data.day_type ? "该修订缺少当年的日型日历。" : `取该户此前最近 3 个日型为「${data.day_type}」且实绩完整的结算日，偏离日均超过 10% 提示。`}
        {data.day_type && u.reference_count<3 && "参考不足，暂不计算偏离率。"}
        {u.reference_count===3 && Number(u.reference_mwh)===0 && "参考均值为零，偏离率无定义。"}</p>
      {u.reference_days.length>0 && <ul>{u.reference_days.map(r=><li key={r.date}>
        <a href={settlementLink(data.market,r.date,data.revision,code,hour)}>{r.date}</a><span>{mwh(r.mwh)} MWh</span></li>)}</ul>}
    </details>
    <details className="mon-hours"><summary>24 段电量明细</summary><div className="mon-scroll"><table><thead>
      <tr><th>时段</th><th>本户结算 MWh</th><th>同日型均值 MWh</th></tr></thead>
      <tbody>{u.hours.map(h=><tr key={h.hour}><td><a href={settlementLink(data.market,data.date,data.revision,code,h.hour)}>
        {intervalLabel(h.hour)}</a></td><td>{mwh(h.current_mwh)}</td><td>{mwh(h.reference_mwh)}</td></tr>)}</tbody></table></div></details>
    {!embedded && <RecentHistory report={u}/>}
    {versions.length>0 && <details className="mon-forecasts"><summary>同日预测依据</summary>
      {versions.map(c=><a key={c.candidate_id} href={sampleLink(c,hour,code)}>{portfolioName(c.portfolio)} · 最新候选样本</a>)}</details>}
    </div></>;
}

function MonitorContent({data, users}: {data:SettlementDay; users:boolean}) {
  const params=usePageQuery();
  const rawFilter=params.get("filter") ?? "";
  const filter=Object.hasOwn(filters,rawFilter) ? rawFilter as Filter : "all";
  const search=params.get("q") ?? "";
  const selected=params.get("user");
  const pickedHour=Number(params.get("hour"));
  const hour=Number.isInteger(pickedHour) && pickedHour>=0 && pickedHour<24 ? pickedHour : 0;
  const choose=(h:number)=>updateLink({hour:String(h)});
  const {names: labels, error: nameError, retry: retryNames} = useUserNames(data.market, data.revision);
  const matching=useMemo(()=>{
    const term=search.trim().toLowerCase();
    return data.users.filter(row=>matches(row,filter) && (row.user_code.toLowerCase().includes(term) ||
      labels?.[row.user_code]?.toLowerCase().includes(term)));
  },[data.users,labels,filter,search]);
  const pages=Math.ceil(matching.length/pageSize);
  const index=matching.findIndex(u=>u.user_code===selected);
  const targetPage=Math.max(0,(Number.parseInt(params.get("page") ?? "1",10) || 1)-1);
  const page=index>=0 ? Math.floor(index/pageSize) : Math.min(targetPage,Math.max(0,pages-1));
  const rows=matching.slice(page*pageSize,(page+1)*pageSize);
  const active=selected || rows[0]?.user_code;
  const apply=(f:Filter)=>updateLink({filter:f==="all"?"":f,page:"",user:""});
  function selectUser(code:string) {
    updateLink({user:code});
    if (matchMedia("(max-width: 1050px)").matches) {
      requestAnimationFrame(()=>{
        const panel=document.getElementById("monitor-profile");
        panel?.focus({preventScroll:true});
        panel?.scrollIntoView({block:"start"});
      });
    }
  }
  return <>
    <div className="mon-context"><span><b>{data.date}</b> · {data.day_type ?? "日型待核"}</span>
      <span>{marketName(data.market)} · 结算修订 {data.revision}{data.trial && " · 归档口径试算"}</span>
      {data.actuals_at && <span>{data.user_hourly_batch?"逐户台账":"结算文件"} · 实绩截止 {prettyDateTime(data.actuals_at)}</span>}
      <details><summary>结算来源</summary><dl><dt>结算快照</dt><dd>{data.snapshot_id}</dd>
        <dt>最近到件日</dt><dd>{data.latest_received_date ?? "—"}</dd>
        {data.available_at && <><dt>资料可用时间</dt><dd>{prettyDateTime(data.available_at)} · {data.availability_basis}</dd></>}
      </dl></details></div>
    {!users && <><SettlementSummary data={data} hour={hour}/><div className="mon-market-grid">
      <BoardCurve data={data} hour={hour} choose={choose}/><DayFlags data={data} hour={hour} filter={filter} apply={apply}/>
    </div></>}
    <div className={users ? "mon-columns"+(selected?" mon-selected":"") : "mon-full"}>
      <section className="panel mon-ledger" id="mon-directory" aria-labelledby="mon-users-title">
        <div className="panel-head"><h2 id="mon-users-title">{users?"用户列表":"结算用户明细"}</h2>
          {!users && <a href={userLink(data,hour)}>查看全部用户</a>}</div>
        <div className="mon-table-tools"><label>查用户<input type="search"
          value={search} onChange={e=>updateLink({q:e.target.value,user:"",page:""})}/></label>
          <label>筛选<select value={filter} onChange={e=>apply(e.target.value as Filter)}>
            {Object.entries(filters).map(([key,label])=><option key={key} value={key}>{label}</option>)}</select></label></div>
        {nameError && <p className="mon-zero" role="status">用户名称读取失败，可按编码查询。 <button className="link-btn" onClick={retryNames}>重试名称</button></p>}
        <div className="mon-scroll"><table className="mon-table"><thead><tr><th>企业 / 用户编号</th><th>检查结果</th>
          {!users && <><th>有效时段</th><th>已到电量 <small>MWh</small></th><th>同日型日均 <small>MWh</small></th><th>偏离率</th></>}
        </tr></thead><tbody>{rows.map(row=>{
          const code=row.user_code;
          const identity=<UserIdentity code={code} name={labels?.[code]}/>;
          return <tr key={code} className={users && code===active?"selected":""}><td>{users ?
            <button className="mon-identity" aria-controls="monitor-profile" aria-pressed={code===active}
              onClick={()=>selectUser(code)}>{identity}</button> :
            <a className="mon-identity" href={userLink(data,hour,{user:code,...(filter!=="all" && {filter}),...(search && {q:search})})}>{identity}</a>}</td>
            <td className={row.flags.length?"mon-alert":"mon-neutral"}>{checkResult(row,data.day_type)}</td>
            {!users && <><td>{row.received_hours} / 24</td><td>{mwh(row.observed_mwh)}</td>
              <td>{mwh(row.reference_mwh)}</td><td>{percent(row)}</td></>}</tr>;
        })}</tbody></table></div>
        {!rows.length && <p className="mon-zero" role="status">{data.users.length?"当前筛选没有匹配用户。":"该市场在所选日期和修订没有结算到件。"}</p>}
        <div className="pagination"><span>{rows.length ? (page*pageSize+1)+"–"+(page*pageSize+rows.length)+" / "+matching.length+" 户" : "0 户"}</span>
          <button disabled={!page} onClick={()=>updateLink({page:String(page),user:""})}>上页</button>
          <button disabled={page+1>=pages} onClick={()=>updateLink({page:String(page+2),user:""})}>下页</button></div>
      </section>
      {users && <section id="monitor-profile" className="panel mon-profile" tabIndex={-1} aria-label="用户核查">
        {active ? <UserProfile key={active+data.date+data.snapshot_id} code={active} name={labels?.[active]} data={data} hour={hour} choose={choose}/> :
          <p className="mon-zero">请选择有结算记录的用户。</p>}
      </section>}
    </div>
  </>;
}

function MonitorDay({revisions,market,users}: {revisions:Catalog["revisions"]; market:Market; users:boolean}) {
  const params=usePageQuery();
  const revision=Number(params.get("revision") ?? revisions[0].revision);
  const date=params.get("date") ?? "";
  const args=new URLSearchParams({market,revision:String(revision)});
  if (date) args.set("date",date);
  const at=params.get("actuals_at");
  if (at) args.set("actuals_at",at);
  const day=useQuery<SettlementDay>("/api/monitor/day?"+args);
  const shown=date || day.data?.date || "";
  return <div className="mon-workspace"><div className="heading"><h1>{users?"用户监控":"市场看板"}</h1>
    <div className="filters"><ArchiveDatePicker label="结算日期" value={{start:shown,end:shown}}
      onChange={({start})=>updateLink({date:start,page:""})}/>
      <label>结算修订<select value={revision} onChange={e=>updateLink({revision:e.target.value,actuals_at:"",date:shown,page:""})}>
        {!revisions.some(r=>r.revision===revision) && <option value={revision}>无此修订</option>}
        {revisions.map(r=><option key={r.revision} value={r.revision}>修订 {r.revision}</option>)}</select></label>
      {date && <button className="btn" onClick={()=>updateLink({date:"",page:""})}>最近到件日</button>}
    </div></div>
    {day.data ? <MonitorContent data={day.data} users={users}/> : <QueryStatus loading="正在读取结算资料…" retryLabel="重试" error={day.error} retry={day.retry}/>}
  </div>;
}

export function Monitor({market,users}: {market:Market; users:boolean}) {
  const catalog=useQuery<Catalog>("/api/catalog?market="+market);
  if (!catalog.data) return <QueryStatus loading="正在读取结算资料…" retryLabel="重试" error={catalog.error} retry={catalog.retry}/>;
  const revisions=catalog.data.revisions.filter(r=>r.available_for_monitor);
  if (!revisions.length) return <div className="panel empty-state"><h1>{users?"用户监控":"市场看板"}</h1>
    <p>{marketName(market)}尚无已载入的结算修订。</p></div>;
  return <MonitorDay market={market} revisions={revisions} users={users}/>;
}

type MarketState = Partial<OverviewDay> & {
  market:Market; trial?:boolean;
  scheduled?:{portfolio:string; date:string; cutoff:string; candidate_id?:string; total_mwh?:Value; period_id?:string; period_issue?:string}[];
  forecast_issue?:string; sync?:{received_at?:string;failed:boolean};
  settlement_issue?:string;
  forward?:ForwardStatus | null; weather?:{observations?:string; forecasts?:string};
};
type HourUser=Pick<Reading,"user_code"|"current_mwh"|"reference_mwh"|"difference_mwh"|"flags"|"reference_count">;

type HourPage = {users:HourUser[]; names:Record<string,string>; matching_users:number; offset:number};
const hourPageSize = 4;

function HourList({page,data,hour,move}: {page:HourPage; data:OverviewDay; hour:number; move:(offset:number)=>void}) {
  const {users:rows, names, matching_users:total, offset:start} = page;
  const end = start + rows.length;
  const maxDelta=Math.max(0,...rows.map(row=>Math.abs(Number(row.difference_mwh))));
  if (!total) return <p className="mon-zero">{data.summary.current_users ?
    "该结算日没有检出的异常用户。" : "当天尚无结算到件，暂无用户可核查。"}</p>;
  return <><table className="hour-ledger"><thead><tr><th>用户</th><th>本段实绩</th>
    <th title="本段实绩减去该户最近三个完整同日型的同段均值">较同日型</th></tr></thead>
    <tbody>{rows.map(row=>{
      const label=names?.[row.user_code] || row.user_code;
      const delta=row.difference_mwh, sign=delta===null?0:Math.sign(Number(delta));
      return <tr key={row.user_code}><td><a href={marketLink(data.market,{view:"profiles",user:row.user_code,
        date:data.date,revision:String(data.revision),...cutoff(data),hour:String(hour)})} title={label+" · "+row.user_code}>
        {label}</a><small>{row.flags.map(f=>flagNames[f]).join("、")}</small></td>
        <td>{row.current_mwh===null ? "缺读数" : mwh(row.current_mwh)}</td>
        <td className={sign>0 ? "hour-up" : sign<0 ? "hour-down" : ""} title={row.reference_count<3 ?
          "同日型参考 "+row.reference_count+"/3 天" : "同段参考均值 "+mwh(row.reference_mwh)+" MWh"}>
          {sign>0 && "+"}{mwh(delta)}
          {delta!==null && <span className="hour-scale" aria-hidden="true"><i style={{width:(maxDelta?50*Math.abs(Number(delta))/maxDelta:0)+"%"}}/></span>}</td></tr>;
    })}</tbody></table>
    <div className="pagination"><span>{start+1}–{end} / {total} 户</span>
      <button type="button" disabled={start===0} onClick={()=>move(start-hourPageSize)}>上页</button>
      <button type="button" disabled={end>=total} onClick={()=>move(end)}>下页</button></div></>;
}

function HourAnomalies({data,hour,choose,checkedAt}: {
  data:OverviewDay; hour:number; choose:(hour:number)=>void; checkedAt?:number;
}) {
  const [all,setAll]=useState(false);
  const [cursor,setCursor]=useState({hour,offset:0});
  const offset=cursor.hour===hour ? cursor.offset : 0;
  const move=(offset:number)=>setCursor({hour,offset});
  const params=new URLSearchParams({market:data.market,date:data.date,revision:String(data.revision),...cutoff(data),hour:String(hour),
    view:"hour",offset:String(offset),limit:String(hourPageSize),...(all && {include_unflagged:"true"})});
  // Refresh after the overview resolves so every user row belongs to the revision on the chart.
  const list=useQuery<HourPage>("/api/monitor/day?"+params,undefined,undefined,checkedAt);
  return <section className="hour-investigation" aria-labelledby="hour-investigation-title">
    <header><h2 id="hour-investigation-title">分时核查 <small aria-hidden="true">MWh</small></h2>
      <select aria-label="分时核查范围" value={all ? "all" : "flagged"} onChange={e=>{move(0);setAll(e.target.value==="all");}}>
        <option value="flagged">当日异常户</option><option value="all">全部到件户</option></select></header>
    <div className="hour-window">
      <button type="button" aria-label="上一时段" title="上一时段" disabled={hour===0} onClick={()=>choose(hour-1)}/>
      <strong aria-live="polite">{intervalLabel(hour)}</strong>
      <button type="button" aria-label="下一时段" title="下一时段" disabled={hour===23} onClick={()=>choose(hour+1)}/>
    </div>
    {list.error && list.data && <p role="alert" className="notice error">分时核查更新失败，保留本修订上次读数。
      {list.error} <button className="link-btn" onClick={list.refresh}>重新核查</button></p>}
    {list.data ? <HourList page={list.data} move={move} data={data} hour={hour}/> :
      <QueryStatus loading="读取本段用户实绩…" error={list.error} retry={list.retry}/>}
    <details className="hour-rule"><summary>核查口径</summary><p>用量异常不含原件负读数，请另查原件。切换至全部到件户可核查日总量正常的用户。缺失或无效的本段读数排在前面，
      其余按本段实绩与该户最近三个完整同日型同段均值的差额绝对值排序。参考日不足时差额留空。色条按当前页最大绝对差额缩放，向右为正，向左为负。</p></details>
  </section>;
}

const modules=[
  ["board-load","负荷与异常"],["board-weather","气象监控"],["board-meter","原件核查"]
];

function BoardIndex({ready,hasDay}:{ready:boolean;hasDay:boolean}) {
  const [active,set]=useState("board-load");
  const nav=useRef<HTMLElement>(null);
  useEffect(()=>{
    if(!ready) return;
    const sections=modules.map(([id])=>document.getElementById(id)).filter(el=>el!=null);
    const header=nav.current!.parentElement!;
    const measure=()=>header.parentElement?.style.setProperty("--index-height",header.offsetHeight+"px");
    measure();
    const anchor=sections.find(el=>"#"+el.id===location.hash);
    const initial=requestAnimationFrame(()=>anchor?.scrollIntoView());
    function track() {
      const boundary=header.getBoundingClientRect().bottom+32;
      const last=window.innerHeight+window.scrollY>=document.documentElement.scrollHeight-2;
      const current=sections.filter(el=>last || el.getBoundingClientRect().top<=boundary).at(-1);
      set(current?.id ?? "board-load");
    }
    track();
    window.addEventListener("scroll",track,{passive:true});
    const observer=new ResizeObserver(()=>{measure();track();});
    observer.observe(header);
    sections.forEach(el=>observer.observe(el));
    return ()=>{
      cancelAnimationFrame(initial);
      window.removeEventListener("scroll",track);
      observer.disconnect();
    };
  },[ready,hasDay]);
  return <nav ref={nav} aria-label="看板分区">{modules.map(([id,title])=>
    (id!=="board-meter" || hasDay) && <a key={id} href={"#"+id} aria-current={id===active?"location":undefined}>{title}</a>)}</nav>;
}

export function MarketBoard({market}: {market:Market}) {
  const params=usePageQuery();
  const [refreshKey,setRefreshKey]=useState(0);
  const date=params.get("date") ?? "";
  const revision=params.get("revision");
  const selectDate=(value:string)=>updatePageQuery({...clearedInspection,check_offset:"",date:value,revision:"",compare_day:"",compare_scope:""});
  const requestedHour=Number(params.get("hour"));
  const hour=Number.isInteger(requestedHour) && requestedHour>=0 && requestedHour<24 ? requestedHour : 0;
  const choose=(h:number)=>updatePageQuery({hour:String(h)});
  const query=new URLSearchParams({market,view:"overview",...(date && {date}),...(revision && {revision})});
  const readOnly=mirror || !!revision;
  const result=useQuery<MarketState>("/api/monitor/day?"+query,undefined,revision ? undefined : monitorPollMs,refreshKey);
  const [syncing,setSyncing]=useState(false);
  const [syncError,setSyncError]=useState("");
  const [receipt,setReceipt]=useState("");
  async function sync(initial=false) {
    setSyncing(true);
    setSyncError("");
    try {
      setReceipt("");
      const item=await send<{revisions?:number}>("/api/monitor/"+(initial?"load":"refresh")+"?"+new URLSearchParams({market}),{});
      setReceipt(initial ? "档案已核对 · "+item.revisions+" 个结算修订" : "已检查本机结算目录");
      setRefreshKey(key=>key+1);
    } catch (error) {
      setSyncError(error instanceof Error ? error.message : "同步未完成");
    } finally {
      setSyncing(false);
    }
  }
  const data=result.data;
  const day:OverviewDay|null=data?.summary && data.hours && data.date && data.revision ?
    {market,date:data.date,day_type:data.day_type ?? null,revision:data.revision,summary:data.summary,hours:data.hours,...cutoff(data),user_hourly_batch:data.user_hourly_batch} : null;
  const live = !date && !revision;
  const lag = day && live ? (Date.parse(beijingInput().slice(0,10))-Date.parse(day.date))/86400000 : 0;
  return <div className="mon-workspace market-board"><div className="heading">
    <h1>{marketName(market)}市场看板</h1>
    <BoardIndex ready={!!data || !!result.error} hasDay={!!day}/>
    <div className="filters">
      <button className="btn day-step" type="button" aria-label="前一结算日" disabled={!day || !shiftDay(day.date,-1)}
        onClick={()=>day && selectDate(shiftDay(day.date,-1))}>‹</button>
      <ArchiveDatePicker label="业务日期" showSteps={false} placeholder="最新可用"
        value={{start:date || day?.date || "", end:date || day?.date || ""}}
        onChange={({start})=>selectDate(start)}/>
      <button className="btn day-step" type="button" aria-label="后一结算日" disabled={!day || !shiftDay(day.date,1)}
        onClick={()=>day && selectDate(shiftDay(day.date,1))}>›</button>
      {date && <button className="btn" onClick={()=>selectDate("")}>返回最新</button>}
      {!readOnly && day && <button type="button" className="btn" disabled={syncing} onClick={()=>sync()}>{syncing?"同步中…":"同步结算"}</button>}
      <button type="button" className="btn primary board-refresh" aria-label={result.checking?"检查中…":"刷新看板"} disabled={result.checking} onClick={()=>setRefreshKey(key=>key+1)}>
        <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" strokeWidth="1.8" aria-hidden="true">
          <path d="M20 10a8 8 0 1 0-.7 6M20 4v6h-6"/></svg><span>{result.checking?"检查中…":"刷新看板"}</span></button></div></div>
    <div id="board-load">
    <div className="mon-context">{day && <><span>结算日 <b>{day.date}</b></span>
      <span title="一、工、六、日、法分别表示周一、普通工作日、周六、周日、法定节假日">日型 <b>{day.day_type ?? "待核"}</b></span>
      {lag>0 && <span>距今天 {lag} 天</span>}
      <span>{day.user_hourly_batch?"逐户台账":"结算文件"} · 修订 {day.revision}{day.actuals_at && " · 截止 "+prettyDateTime(day.actuals_at)}{data?.trial && " · 试算"}</span>
      <a href={marketLink(market,{view:"monitor",date:day.date,revision:String(day.revision),...cutoff(day),hour:String(hour)})}>结算明细</a>
      <a href={marketLink(market,{view:"delivery",day:day.date,hour:String(hour)})}>交付总览</a></>}
      <span role="status" title="每 5 分钟自动检查结算" className={"board-check"+(result.error || syncError ? " failed" : result.checking ? " busy" : "")}>{result.checking ? "正在检查结算" : result.checkedAt ?
        "上次检查 "+new Date(result.checkedAt).toLocaleTimeString("zh-CN",{timeZone:"Asia/Shanghai",hour12:false}) :
        result.error ? "结算未载入" : "正在检查结算"}</span></div>
    {syncError && <p role="alert" className="notice error">{syncError}</p>}
    {receipt && <p role="status" className="notice">{receipt}</p>}
    {result.error && data && <p className="notice error" role="alert">结算更新失败，保留上次读数。{result.error}</p>}
    {data?.sync && <p className="notice">资料接收 · {data.sync.failed?"最近接收失败":"已接收"} {data.sync.received_at && prettyDateTime(data.sync.received_at)}</p>}
    {data?.forecast_issue && <p role="alert" className="notice error">{data.forecast_issue}</p>}
    {data?.scheduled?.map(item=><div className="mon-context" key={item.portfolio}>
      <b>{item.date} 日前 · {portfolioName(item.portfolio)}</b>
      <span>资料截止 {prettyDateTime(item.cutoff)}</span>
      {item.candidate_id ? <a href={marketLink(market,{view:"forecast",candidate:item.candidate_id,portfolio:item.portfolio})}>
        查看定时版本 · {mwh(item.total_mwh ?? null)} MWh</a> : <span>尚无定时回执</span>}
      {item.candidate_id && <a href={marketLink(market,{view:"reports",report:"forecast",scheduled:"1",portfolio:item.portfolio,delivery_date:item.date})}>预测日报</a>}
      {day && <a href={marketLink(market,{view:"reports",report:"review",scheduled:"1",portfolio:item.portfolio,delivery_date:day.date})}>{day.date} 复盘日报</a>}
      {item.period_id ? <a href={marketLink(market,{view:"forecast",horizon:"multi_day",period:item.period_id,portfolio:item.portfolio})}>查看七日归档</a> : item.period_issue}
    </div>)}
    {!data ? <QueryStatus loading="读取市场状态…" error={result.error} retry={result.retry}/> :
      day ? <>
        <SettlementSummary data={day} hour={hour}/>
        <div className="board-inspection">
          <div className="load-deck">
            <BoardCurve data={day} hour={hour} choose={choose} refreshKey={refreshKey}/>
          </div>
          <div className="board-ledger">
            <HourAnomalies key={[day.market,day.date,day.revision].join("/")} data={day} hour={hour} choose={choose} checkedAt={result.checkedAt}/>
            <DayFlags data={day} hour={hour}/>
            {live && <DeliveryStatus market={market} revision={day.revision} weather={data.weather} status={data.forward}/>}
          </div>
        </div>
      </> : <section className="panel empty-state">
        <h2>{marketName(market)} · 暂无可展示的结算数据</h2>
        <p>{data.settlement_issue}</p>
        {!readOnly && <div className="first-import">
          <article><h3>代理名单</h3><p>创建自己的业务盘，从 Excel 粘贴名单或导入名单文件。核对后再保存。</p>
            <a className="btn primary" href={marketLink(market,{view:"rosters"})}>管理业务盘与名单</a></article>
          <article><h3>结算档案</h3><p>把授权档案放入安装目录下的 <code>private-data/{market}</code>，保留清单和目录结构。</p>
            <button className="btn" disabled={syncing} onClick={()=>sync(true)}>{syncing?"正在核对…":"导入本机结算档案"}</button>
            {marketInfo(market)?.upstream && <a className="btn" href={marketLink(market,{view:"upstream"})}>查看上游数据</a>}</article>
        </div>}
      </section>}
    </div>
    <div className="board-details">
      <div id="board-weather"><MarketWeather key={market} market={market} date={date} refreshKey={refreshKey}/></div>
      {day && !day.user_hourly_batch && <div id="board-meter"><SettlementInvestigation key={day.market+"/"+day.date+"/"+day.revision} context={{...day,trial:data?.trial}}
        checkedAt={result.checkedAt}/></div>}
    </div>
  </div>;
}
