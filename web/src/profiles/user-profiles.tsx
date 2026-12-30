import { Fragment, useEffect, useRef, useState } from "react";
import { RegionMap } from "./region-map";
import { ArchiveDatePicker } from "../shared/archive-date-picker";
import { beijingInput, prettyDateTime } from "../shared/time";
import { intervalLabel, mwh, useQuery } from "../shared/api";
import { marketName, marketPresentation } from "../app/markets";
import type { MarketPresentation } from "../app/market-presentation";
import { ProfileBrowser } from "./profile-browser";
import { ProfileWindow } from "../monitor/monitor";
import { HourlyCurve } from "../shared/hourly-curve";
import { marketLink, pushPageUrl, replacePageUrl, settlementLink, updatePageQuery, usePageQuery } from "../app/navigation";
import type { Market } from "../app/navigation";
import {
  activeWeightScope, chooseWeightScope, cityWeightRows, initialWeightScopeState, profileCategoryLabels, profileEvidence,
  profileWeightsUrl, regionAxisLabel, resetWeightScope, showsRosterDate, weightScopeOptions,
  type ProfileEvidenceMode, type ProfileWeightScope, type WeightScopeState,
} from "./profile-model";
import "./user-profiles.css";

type User = {user_code:string; company_name:string|null; rank_mwh:string|null; complete_days:number; city?:string; city_basis?:string; city_confidence?:string;
  listed?:boolean; source_names?:string[]; source_row?:string; valid_from?:string; valid_to?:string;
  industry?:string; industry_basis?:string; district?:string; credit_code?:string; credit_code_basis?:string};
type Directory = {users:User[]; cutoff:string; revision:number; unit_status:string|null; window_end?:string;
  release:{release_id:string; published_at:string; entry_count:number; portfolio?:string}|null};
type Curve = {day_type:string; dates:string[]; count:number; hours:string[]; daily_mean:string};
type Curves = {revision:number;start:string; end:string; observed_days:number; excluded:{incomplete?:number; calendar?:number}; curves:Curve[]};
type Weights = {source:string; reason?:string; cities?:Record<string,string>; city_names:Record<string,string>;
  roster_members?:number; profile_city_users?:number; missing_roster_users?:string[]; scope_conflict_users?:string[];
  outside_users?:number; city_users?:Record<string,number>; observation_date?:string; unit:string; profile_release?:string;
  coverage?:{mapped_users:number; expected_users:number; mapped_mwh:string; unmapped_mwh:string;
    missing_city_users:string[]; missing_actual_users:string[]; negative_users:Record<string,string>; negative_mwh:string}};

function CityDistribution({market,weights:w,rosterDate,map}: {market:Market; weights:Weights; rosterDate:string; map:MarketPresentation["map"]}) {
  const [selected,select]=useState("");
  const [hover,preview]=useState("");
  const [byUsers,changeMetric]=useState(false);
  const cities=cityWeightRows(w,byUsers);
  const total=cities.reduce((sum,c)=>sum+c.value,0);
  const top=cities[0];
  if (!top || total<=0) return <p className="notice">暂无可分配的城市权重。</p>;
  const current=cities.find(c=>c.id===(hover || selected)) ?? top;
  const metric=byUsers?"户数占比":"电量占比";
  const share=(n:number,places=2)=>{
    const pct=100*n/total;
    return pct>0 && pct<10**-places ? "<"+(10**-places).toFixed(places)+"%" : pct.toFixed(places)+"%";
  };
  const target=marketLink(market,{view:"profiles", city:current.name, listed:rosterDate?"1":"0",
    ...(rosterDate && {roster_date:rosterDate}),...(w.observation_date && {window_end:w.observation_date})});
  return <div className="city-distribution">
    <section aria-label={map ? "城市分布地图" : "城市权重区域分布"}>
      <header><h3>区域分布</h3>
        {w.city_users && <div className="city-switch" role="group" aria-label="分布指标">
          {["电量占比","户数占比"].map((item,i)=><button key={item} type="button" aria-pressed={item===metric}
            onClick={()=>changeMetric(i===1)}>{item}</button>)}
        </div>}
      </header>
      {map && <RegionMap map={map} regions={cities} active={current.id} selected={selected || top.id}
        select={select} preview={preview} metric={metric} share={share}/>}
      {map && <div className="city-axis"><span>{regionAxisLabel(map)} · <a href="https://datav.aliyun.com/portal/school/atlas/area_selector" target="_blank" rel="noreferrer">DataV 边界</a></span><span>0%</span><i/><span>{share(top.value)}</span></div>}
      <div className="city-focus"><strong>{current.name}</strong><span>{metric} <b>{share(current.value)}</b></span>
        {w.coverage && <><span>{current.users ?? "—"} 户</span><span>{mwh(current.amount)} MWh</span>
          <a href={target}>查看本市档案 →</a></>}</div>
      <p>城市取自档案或名单，仅供试算，实际用电地点待核。</p>
    </section>
    <div className="city-ranking">
      <table aria-label="城市权重明细"><thead><tr><th>城市</th>{w.coverage && <><th>参与户数</th><th>实绩 MWh</th></>}<th>{metric}</th></tr></thead>
        <tbody onPointerLeave={()=>preview("")}>{cities.map(c=><tr key={c.id} data-active={c===current}
          onPointerEnter={e=>{if(e.pointerType==="mouse") preview(c.id);}} onClick={()=>{select(c.id);preview("");}}>
          <th scope="row"><button type="button" aria-label={"定位"+c.name}>{c.name}</button></th>
          {w.coverage && <><td>{c.users ?? "—"}</td><td>{mwh(c.amount)}</td></>}
          <td><div><span><i style={{width:100*c.value/top.value+"%"}}/></span>{share(c.value)}</div></td>
        </tr>)}</tbody>
      </table>
    </div>
  </div>;
}

function CityWeights({market, cutoff, rosterDate, scope, portfolio, map}: {
  market:Market; cutoff:string; rosterDate:string; scope:ProfileWeightScope | null; portfolio:string | null; map:MarketPresentation["map"];
}) {
  const query = useQuery<{weights:Weights; gap:string|null}>(profileWeightsUrl(market,{cutoff,portfolio,rosterDate,scope}));
  if (!query.data) return <p className="notice" role="status">{query.error ?? "正在读取城市权重…"}</p>;
  const {weights:w, gap} = query.data, coverage=w.coverage;
  const exceptions = [
    {label:"名单内未到件", codes:w.missing_roster_users ?? []},
    {label:"计量范围待核", codes:w.scope_conflict_users ?? []},
    {label:"城市待核", codes:coverage?.missing_city_users ?? []},
    {label:"曲线不完整", codes:coverage?.missing_actual_users ?? []},
    {label:"净负电量", codes:Object.keys(coverage?.negative_users ?? {})},
  ].filter(group=>group.codes.length);
  return <section className="panel profile-weights"><div className="panel-head"><h2>{w.source}</h2><span>实绩日 {w.observation_date ?? "待核"}</span></div>
    <div className="profile-pad">{w.reason && <p>{w.reason}</p>}
      {gap && <p className="notice" role="status">{gap}</p>}
      <details className="weight-basis"><summary>核算范围{coverage && <>　已分市 <b>{coverage.mapped_users} 户</b> · {mwh(coverage.mapped_mwh)} MWh　城市待核 {coverage.missing_city_users.length} 户</>}
        {w.missing_roster_users && <>　未到件 {w.missing_roster_users.length} 户</>}</summary>
      {w.roster_members !== undefined && <p>名单 {w.roster_members} 户{w.profile_city_users != null && `，其中 ${w.profile_city_users} 户已匹配档案城市`}。
        {w.missing_roster_users && `当日 ${w.missing_roster_users.length} 户未到件。`}{w.outside_users != null && `另有 ${w.outside_users} 户到件未列入名单。`}</p>}
      {coverage && <><p>参与核对的到件用户 {coverage.expected_users} 户，已分市 {coverage.mapped_users} 户，共 {mwh(coverage.mapped_mwh)} MWh。占比按已分市范围计算。</p>
        <p>城市待核 {coverage.missing_city_users.length} 户（{mwh(coverage.unmapped_mwh)} MWh），曲线不完整 {coverage.missing_actual_users.length} 户，
          净负电量 {Object.keys(coverage.negative_users).length} 户（{coverage.negative_mwh} MWh）。</p></>}
      {exceptions.length>0 && <details><summary>查看未参与计算的用户</summary>{exceptions.map(({label,codes})=>
        <div key={label}><b>{label}</b><div className="profile-dates">{codes.map(code=>
          <a key={code} href={marketLink(market,{view:"profiles",user:code,...(rosterDate && {roster_date:rosterDate})})}>{code}</a>)}</div></div>)}</details>}
      </details>
      <CityDistribution key={market} market={market} weights={w} rosterDate={rosterDate} map={map}/>
      {w.profile_release && <small>档案版本 {w.profile_release}</small>}
    </div></section>;
}

function TypicalCurves({market, user, directory, revision, end}: {market:Market; user:User; directory:Directory; revision:number; end?:string}) {
  const [window,setWindow]=useState(""), [kind,setKind]=useState("工"), [hour,setHour]=useState(0);
  const at=usePageQuery().get("actuals_at");
  const params=new URLSearchParams({cutoff:directory.cutoff,user_code:user.user_code,revision:String(revision),...(at && {actuals_at:at})});
  if (end) params.set("end_date",end);
  if (window) params.set("window_days",window);
  const query=useQuery<Curves>(`/api/markets/${market}/profiles/curves?`+params);
  const data=query.data, curve=data?.curves.find(c=>c.day_type===kind) ?? data?.curves[0];
  return <section className="profile-curves"><div className="panel-head"><h3>典型日类型曲线</h3>
    <label>样本范围 <select value={window} onChange={e=>setWindow(e.target.value)}><option value="">全部历史</option>
      <option value="30">近 30 天</option><option value="90">近 90 天</option><option value="365">近 365 天</option></select></label></div>
    <div className="profile-pad">{!data ? <p role="status">{query.error ?? "正在计算各日型的分时均值…"}</p> : <>
      <p>结算修订 {data.revision} · 同日型完整日均值 · {data.start} 至 {data.end} · 到件 {data.observed_days} 天 · 排除不完整 {data.excluded.incomplete ?? 0} 天、日历缺失 {data.excluded.calendar ?? 0} 天</p>
      {curve ? <><div className="profile-curve-tools"><label>日型 <select value={curve.day_type} onChange={e=>setKind(e.target.value)}>
        {data.curves.map(c=><option value={c.day_type} key={c.day_type}>{c.day_type} · {c.count} 天</option>)}</select></label>
        <span>日均 <b>{mwh(curve.daily_mean)}</b> MWh</span></div>
        <HourlyCurve series={[{label:curve.day_type,points:curve.hours,tone:"actual"}]}
          selection={{hour,choose:setHour,label:"典型日逐时平均电量"}}/>
        <p className="profile-hour">{intervalLabel(hour)}　<b>{mwh(curve.hours[hour])}</b> MWh</p>
        <details><summary>核对 {curve.count} 个样本日</summary><div className="profile-dates">{curve.dates.map(d=>
          <a key={d} href={settlementLink(market,d,data.revision,user.user_code,hour)}>{d}</a>)}</div></details>
      </> : <p className="notice">该范围暂无完整且可判定日型的户日曲线。</p>}</>}</div></section>;
}

function EvidenceDetails({mode, user, hasRelease}: {mode:ProfileEvidenceMode; user:User; hasRelease:boolean}) {
  const view=profileEvidence(mode,user,{hasRelease});
  return <details className="profile-meta" data-evidence={view.mode}><summary>{view.summary}</summary>
    {view.fields.length>0 && <dl>{view.fields.map(field=><Fragment key={field.key}>
      <dt>{field.label}</dt><dd>{field.value}</dd></Fragment>)}</dl>}
    {view.message && <p>{view.message}</p>}
  </details>;
}

export function UserProfiles({market}: {market: Market}) {
  const page=usePageQuery(), weights=page.get("tab")==="weights";
  const search=page.get("q") ?? "";
  const city=page.get("city") ?? "", industry=page.get("industry") ?? "";
  const portfolio=page.get("portfolio");
  const onlyListed=page.get("listed") ? page.get("listed")==="1" : !!portfolio;
  const order=page.get("order")==="mean_mwh" ? "mean_mwh" : "day_mwh";
  const origin=useRef<{code:string; scroll:number; end?:string} | null>(null);
  const requested=page.get("user");
  useEffect(()=>{
    if (!requested && !weights && origin.current) {
      const {code,scroll}=origin.current;
      document.querySelector<HTMLAnchorElement>(`[data-profile="${CSS.escape(code)}"]`)?.focus({preventScroll:true});
      window.scrollTo(0,scroll);
    }
  },[requested,weights]);
  const rosterDate=page.get("roster_date") ?? "";
  const context = Object.fromEntries(["date","revision","hour","window_end","actuals_at"].filter(k=>page.has(k)).map(k=>[k,page.get(k)!]));
  const browseEnd=requested && origin.current ? origin.current.end : context.window_end || context.date;
  const params=new URLSearchParams();
  if (portfolio) params.set("portfolio",portfolio);
  if (rosterDate) params.set("roster_date",rosterDate);
  if (!weights) {
    params.set("order",order);
    if (browseEnd) params.set("end_date",browseEnd);
    if (context.actuals_at) params.set("actuals_at",context.actuals_at);
    if (context.revision) params.set("revision",context.revision);
  }
  const query=useQuery<Directory>(`/api/markets/${market}/profiles?`+params);
  const data=query.data, needle=search.trim().toLowerCase();
  const effectiveDate=rosterDate || (data?.cutoff ? beijingInput(data.cutoff).slice(0,10) : "");
  const presentation=marketPresentation(market, portfolio);
  const profile=presentation.profile;
  const categories=profileCategoryLabels(profile.evidence);
  const scopeOptions=weightScopeOptions(profile.weightScopes);
  const [weightChoice,setWeightChoice]=useState<WeightScopeState>(()=>initialWeightScopeState(market,portfolio));
  const activeScope=activeWeightScope(weightChoice,market,profile.weightScopes,portfolio);
  const showRosterDate=showsRosterDate(profile,{weightsTab:weights,portfolio,scope:activeScope});
  useEffect(()=>{setWeightChoice(previous=>resetWeightScope(previous,market,portfolio));},[market,portfolio]);
  const weightRosterDate=activeScope==="roster" ? effectiveDate : "";
  const hasRosterFilter=!!(portfolio || data?.release?.portfolio);
  const matches=data?.users.filter(u=>(!onlyListed || !hasRosterFilter || u.listed) &&
    [u.user_code,u.company_name,u.city,u.industry,...(u.source_names ?? [])].some(v=>v?.toLowerCase().includes(needle))) ?? [];
  const inCity=(u:User)=>!city || (u.city || "待核")===city;
  const inIndustry=(u:User)=>!industry || (u.industry || "待核")===industry;
  const visible=matches.filter(u=>inCity(u) && inIndustry(u));
  function category(field:"city"|"industry",label:string) {
    const counts=new Map<string,number>();
    const selected=field==="city"?city:industry;
    for (const user of matches.filter(field==="city"?inIndustry:inCity)) {
      const key=user[field] || "待核";
      counts.set(key,(counts.get(key) ?? 0)+1);
    }
    if (selected && !counts.has(selected)) counts.set(selected,0);
    if (!selected && counts.size<2) return null;
    return <label>{label}<select value={selected} onChange={e=>updatePageQuery({[field]:e.target.value})}>
      <option value="">全部</option>
      {[...counts].sort((a,b)=>b[1]-a[1]).map(([k,n])=><option key={k} value={k}>{k}（{n} 户）</option>)}
    </select></label>;
  }
  const pickedHour = Number(context.hour || 0);
  const hour = Number.isInteger(pickedHour) && pickedHour>=0 && pickedHour<24 ? pickedHour : 0;
  const user=data?.users.find(u=>u.user_code===requested);
  const index=visible.findIndex(u=>u.user_code===requested);
  const revision=Number(context.revision || data?.revision);
  const link=(tab:string,code?:string)=>marketLink(market,{view:"profiles",...context,...(tab==="weights" && {tab}),...(code && {user:code}),
    ...(order==="mean_mwh" && {order}),
    ...(city && {city}),...(industry && {industry}),...(search && {q:search}),...(hasRosterFilter && {listed:onlyListed?"1":"0"}),...(rosterDate && {roster_date:rosterDate})});
  function openUser(code:string) {
    if (requested) replacePageUrl(link("users",code));
    else {
      origin.current={code,scroll:scrollY,end:context.window_end || context.date};
      pushPageUrl(link("users",code));
    }
    window.scrollTo(0,0);
  }
  return <main className="profiles"><div className="workspace-head"><h1>用户档案</h1>
    <div className="context-strip">{marketName(market)}市场{data && <> · {data.users.length} 户 · 结算修订 {data.revision}
      {data.release && <> · {data.release.portfolio ? "名单登记于" : "档案发布于"} {prettyDateTime(data.release.published_at)}（北京）{data.release.portfolio && " · "+data.release.portfolio+"名单 "+data.release.entry_count+" 户"}</>}
      {data.unit_status==="INFERRED" && <> · 结算单位及时段为推定口径</>}</>}</div>
    {weights && scopeOptions.length>1 && <label className="profile-asof">权重范围 <select value={activeScope ?? ""} onChange={e=>setWeightChoice(chooseWeightScope(market,e.target.value,profile.weightScopes,portfolio))}>
      {scopeOptions.map(option=><option key={option.value} value={option.value}>{option.label}</option>)}</select></label>}
    {showRosterDate && <div className="profile-asof">
      <ArchiveDatePicker label="名单有效日" value={{start:effectiveDate,end:effectiveDate}}
        onChange={({start})=>{const url=new URL(location.href);if(start) url.searchParams.set("roster_date",start);else url.searchParams.delete("roster_date");replacePageUrl(url);}}/>
    </div>}
    </div><div className="work-tabs">{[["users","分户档案"],["weights","城市权重"]].map(([k,title])=>
      <button key={k} className={weights===(k==="weights")?"active":""} aria-pressed={weights===(k==="weights")}
        onClick={()=>replacePageUrl(link(k,user?.user_code))}>{title}</button>)}</div>
    {!data ? <p className="notice" role="status">{query.error ?? "正在读取用户档案…"}</p> : weights ? <CityWeights key={market} market={market} cutoff={data.cutoff} rosterDate={weightRosterDate} scope={activeScope} portfolio={portfolio} map={null}/> :
    <div className="profile-layout">
      {!requested ? <div className="field-row panel profile-picker">
        <label>查找用户<input type="search" placeholder="企业名称、户号或城市" value={search} onChange={e=>updatePageQuery({q:e.target.value})}/></label>
        {category("city",categories.city)}
        {category("industry",categories.industry)}
        <ArchiveDatePicker label="窗口截止日" value={{start:browseEnd || data.window_end || "",end:browseEnd || data.window_end || ""}}
          onChange={({start})=>updatePageQuery({window_end:start,date:""})}/>
        <label>用电量排序<select value={order} onChange={e=>updatePageQuery({order:e.target.value})}>
          <option value="day_mwh">截止日完整电量 ↓</option><option value="mean_mwh">近 25 日完整日均 ↓</option></select></label>
        {hasRosterFilter && <label className="profile-check"><input type="checkbox" checked={onlyListed}
          onChange={e=>updatePageQuery({listed:e.target.checked?"1":"0"})}/>仅看名单内用户</label>}
        {(city || industry || search) && <button className="link-btn" onClick={()=>updatePageQuery({q:"",city:"",industry:""})}>清除筛选</button>}
        <span>{visible.length} 户</span>
      </div> : <nav className="profile-browse-nav" aria-label="浏览用户">
        <button className="btn" onClick={()=>{if(origin.current) history.back(); else replacePageUrl(link("users"));}}>返回曲线列表</button>
        <span>{index>=0 ? (index+1)+" / "+visible.length+" 户" : requested}</span>
        <button className="btn" disabled={index<=0} onClick={()=>openUser(visible[index-1].user_code)}>上一户</button>
        <button className="btn" disabled={index<0 || index+1>=visible.length} onClick={()=>openUser(visible[index+1].user_code)}>下一户</button>
      </nav>}
      {portfolio && !data.release?.portfolio && <p className="notice" role="status">所选日期没有该盘的有效名单。取消「仅看名单内用户」可查全省历史档案。</p>}
      {(!requested || origin.current) && <ProfileBrowser actuals_at={context.actuals_at} key={[search,city,industry,hasRosterFilter && onlyListed,revision,data.window_end,order].join("/")}
        active={!requested} hour={hour} users={visible} market={market} revision={revision} end={data.window_end} byMean={order==="mean_mwh"}
        open={openUser} href={code=>link("users",code)}/>}
      {!requested ? (!visible.length && <p className="notice">没有匹配的用户档案。</p>) : !user ? <p className="notice">该用户没有对应档案。</p> : <article key={user.user_code} className="panel profile-detail"><header className="profile-pad">
        <h2>{user.company_name || user.user_code}</h2><span>{user.user_code}{user.city && " · "+user.city}{user.industry && " · "+user.industry}</span>
        <EvidenceDetails mode={profile.evidence} user={user} hasRelease={!!data.release}/>
        </header>
      <ProfileWindow actuals_at={context.actuals_at} code={user.user_code} market={market} date={context.date} windowEnd={context.window_end}
        revision={revision} hour={hour} choose={h=>updatePageQuery({hour:String(h)})}/>
      <TypicalCurves revision={revision} end={context.window_end || context.date} market={market} user={user} directory={data}/></article>}</div>}
  </main>;
}
