import { ArchiveDatePicker } from "../shared/archive-date-picker";
import { matchesScope } from "../app/route";
import { useCreationPanel, useFormAction } from "../shared/forms";
import { QueryStatus } from "../shared/query-status";
import { beijingInput, prettyDateTime } from "../shared/time";
import { useEffect, useState } from "react";
import { archiveLink, forecastHorizons as titles, marketLink, portfolioParams, settlementLink, saveNavigationPreference, updatePageQuery, usePageQuery } from "../app/navigation";
import type { ForecastHorizon, Market } from "../app/navigation";
import { mirror, intervalLabel, useQuery, mwh, useUserNames, send, shortId, type Value } from "../shared/api";
import { marketName, marketPresentation } from "../app/markets";
import { businessNotices } from "../app/report-notices";
import { ReportNotices } from "../app/report-notice-list";
import { forecastMethodName, portfolioName, similarDayBaseline, similarDayMethod } from "./forecast-api";
import type { Calculation } from "./samples";
import { RecentLoad } from "./recent-load";
import { UserIdentity } from "../shared/user-identity";
import "./periods.css";

export type Horizon = Exclude<ForecastHorizon, "day_ahead">;
const endpoint = "/api/period-forecasts";

type Params = {lookback_days: number; max_days: number; min_days: number; max_gap_days?: number};
type Defaults = Params & {
  method: string;
  start_date: string; end_date: string; cutoff: string; latest_reading_date: string | null; latest_available_at: string | null;
};
type Totals = {day_count: number; complete_days: number; member_days: number; covered_member_days: number; observed_mwh: Value; total_mwh: Value};
type SettlementInput = {
  snapshot_id: string; revision: number; semantics_id: string; semantics_version: string;
  unit: string; meter_scope: string; display_timezone: string; source_timezone_status: string | null;
  unit_status?: string | null; interval_status?: string | null; availability_status?: string | null;
  semantics_status?: string | null; interval_semantics?: string | null;
};
type SampleEdit = {id:string; hour:number; value:string};
type ProcessedSamples = {
  source: SettlementInput;
  rows: {date: string; user_code: string; status: string; values: Value[]; sample_changes?:SampleEdit[]}[];
};
export type PeriodHeader = {
  parent_period_id?: string;
  period_id: string; horizon: Horizon; start_date: string; end_date: string; cutoff: string; generated_at: string;
  market: string; portfolio: string; scope: "roster"; summary: Totals; method: string; unit: string;
  settlement_revision: number; reference_start:string; reference_end:string; input: SettlementInput; params: Partial<Params>;
};
type Day = {date: string; roster_version:string|null; roster_effective_from:string; weekday: number; members: number; covered: number; observed_mwh: Value; total_mwh: Value;
  day_type?: string; reference_start?: string; load_through?: string; stale?: boolean; month_absent?: number; zeroed?: number; fallback?: number; subtotal_hours?: Value[]};
type GapUser = {user_code:string; days:number; first:string; reasons:string[]};
type GapSummary = {users:GapUser[]; empty_dates:string[]};
type Report = PeriodHeader & {coverage_gaps:GapSummary; days: Day[]; months: (Totals & {month: string})[]};
type DayUser = {user_code: string; meter_scope: string | null; values: Value[]; final?: string[]; zeroed?: boolean; month_absent?: boolean;
  sample_changes?:Record<string,SampleEdit[]>; adjustment?: {actor:string;reason:string;source:string}; reference_dates: string[]; rejected_dates: {date: string; reason: string}[]; gap: string | null};
type Detail = Day & {
  reference_window_dates: string[]; roster_version: string; hours: {hour: number; observed_mwh: Value; total_mwh: Value}[]; users: DayUser[];
};

const week = ["周一","周二","周三","周四","周五","周六","周日"];
// Older period snapshots used the day-ahead limit and did not store it.
function gapLimit(params: Partial<Params>) { return params.max_gap_days ?? 7; }
function cnDisplay(iso: string) { return beijingInput(iso).replace("T"," "); }
function bounds(horizon: Horizon, period: string) {
  const month = horizon === "annual" ? period+"-01" : period;
  const first = month+"-01";
  if (!/^\d{4}-(0[1-9]|1[0-2])-01$/.test(first)) return null;
  const last = horizon === "annual" ? period+"-12-31" : month+"-"+String(new Date(Date.UTC(+month.slice(0,4),+month.slice(5,7),0)).getUTCDate());
  return {first,last};
}
function clampCutoff(cutoff: string, start: string) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(start)) return cutoff;
  const max = beijingInput(Math.min(Date.now(),Date.parse(start+"T00:00:00+08:00")-1000));
  return cutoff && cutoff <= max ? cutoff : max;
}
function fullAmount(value: Value) {
  return value !== null ? mwh(value) : "范围或覆盖待核";
}

function libraryLink(market:string, portfolio:string, rosterDate:string, cutoff:string, start:string, end:string,
                     pinned?:{roster_version:string;expected_snapshot:string}) {
  return marketLink(market,{view:"samples",tab:"processing",scope:"roster",portfolio,roster_date:rosterDate,
    cutoff,start_date:start,end_date:end,...pinned});
}

function Generation({horizon, market, defaults, generated}: {horizon: Horizon; market: Market; defaults: Defaults; generated: (result: Report) => void}) {
  const [start,setStart] = useState(defaults.start_date), [end,setEnd] = useState(defaults.end_date);
  const [period,setPeriod] = useState(defaults.start_date.slice(0,horizon === "annual" ? 4 : 7));
  const [method,setMethod] = useState(defaults.method);
  const similar = method === similarDayMethod;
  const [cutoff,setCutoff] = useState(beijingInput(defaults.cutoff));
  const stamp = cutoff + "+08:00";
  const group = usePageQuery().get("portfolio") || "";
  const [lookback,setLookback] = useState(String(defaults.lookback_days)), [maximum,setMaximum] = useState(String(defaults.max_days));
  const [minimum,setMinimum] = useState(String(defaults.min_days));
  function changeStart(value: string) { setStart(value); setCutoff(old=>clampCutoff(old,value)); }
  function changePeriod(value: string) {
    setPeriod(value); const valueBounds = bounds(horizon,value);
    if (valueBounds) { changeStart(valueBounds.first); setEnd(valueBounds.last); }
  }
  const {busy, error, submit} = useFormAction("预测生成失败。", async () => {
    const range = horizon === "multi_day" ? {first:start,last:end} : bounds(horizon,period);
    if (!range || range.last < range.first) { throw new Error("请选择有效的交付起止日期。"); }
    const dayCount = (Date.parse(range.last)-Date.parse(range.first))/86400000+1;
    if (horizon === "multi_day" && (dayCount<2 || dayCount>366)) {throw new Error("多日预测须选择连续 2 至 366 个交付日。");}
    if (similar && cutoff.slice(0,10) >= range.first) throw new Error("相似日预测的资料截止须早于首个交付日开始。");
    if (Date.parse(stamp) > Date.parse(range.first+"T00:00:00+08:00") || Date.parse(stamp) > Date.now()) {
      throw new Error("资料截止最晚可取首个交付日 00:00，并且须已到该时刻。");
    }
    if (!similar && (+minimum > +maximum || +maximum > +lookback || +lookback > 366)) {
      throw new Error("回看范围为 1 至 366 天。最少合格日数、最多参考日数和回看天数须依次递增或相等。");
    }
    const result = await send<Report>(endpoint,{horizon,market,portfolio:group.trim(),method,
      scope:"roster",start_date:range.first,end_date:range.last,cutoff:stamp,
      ...(!similar && {lookback_days:+lookback,max_days:+maximum,min_days:+minimum})});
    generated(result);
  });
  const cutoffDay = Date.parse(cutoff.slice(0,10)+"T00:00:00Z");
  const inspectStart = similar ? Date.parse(start)-56*86400000 : cutoffDay-(+lookback)*86400000;
  const canInspect = inspectStart < cutoffDay && group.trim() && start && (similar || (+lookback>=1 && +lookback<=366));
  const generationNotices = businessNotices({
    defaultNoticeKind: marketPresentation(market, group.trim() || null).noticeKind,
  });
  return <form className="panel pd-form" onSubmit={submit}>
    <div className="panel-head"><h2>生成预测版本</h2><span>{marketName(market)} · MWh</span></div>
    <ReportNotices notices={generationNotices}/>
    <div className="field-row pd-fields">
      {horizon === "multi_day" ? <ArchiveDatePicker label="交付区间" range value={{start,end}}
        onChange={range=>{changeStart(range.start);setEnd(range.end);}}/> : horizon === "monthly" ? <label>交付月<input type="month" value={period} onChange={e=>changePeriod(e.target.value)} required/></label> :
        <label>交付年<input type="number" min="1000" max="9999" value={period} onChange={e=>changePeriod(e.target.value)} required/></label>}
      {horizon==="multi_day" && <label>预测方法<select value={method} onChange={e=>setMethod(e.target.value)}>
        <option value={similarDayMethod}>日前相似日自动预测</option>
        <option value="weekday_period_mean_v1">同星期逐户均值</option>
      </select></label>}
      <label>资料截止（北京时间）<input type="datetime-local" step="1" value={cutoff} onChange={e=>setCutoff(e.target.value)} required/></label>
      <label>代理组合标识<input readOnly value={group} placeholder="请先选择业务盘"/></label>
      <button className="btn primary" disabled={busy || !group.trim()}>{busy ? "正在生成…" : "生成"+titles[horizon]}</button>
    </div>
    <div className="pd-config">{similar ? <span>统一资料截止，按各交付日名单和天气从前 56 天同日型中选样。实绩距交付超过 {gapLimit(defaults)} 天时，沿用{similarDayBaseline}，暂停自动置零。缺样留空。</span> :
      <details><summary>参考日设置 · 回看 {lookback} 天，每户取 {minimum} 至 {maximum} 天</summary>
      <div className="field-row pd-fields">
        <label>回看天数<input type="number" min="1" required value={lookback} onChange={e=>setLookback(e.target.value)}/></label>
        <label>最少合格日数<input type="number" min="1" required value={minimum} onChange={e=>setMinimum(e.target.value)}/></label>
        <label>最多参考日数<input type="number" min="1" required value={maximum} onChange={e=>setMaximum(e.target.value)}/></label>
      </div></details>}
      <span>{defaults.latest_reading_date ? "最近结算实绩 "+defaults.latest_reading_date : "暂无最近实绩日期"}</span>
      {canInspect && <a href={libraryLink(market,group.trim(),start,stamp,new Date(inspectStart).toISOString().slice(0,10),
        new Date(cutoffDay-86400000).toISOString().slice(0,10))}>核查首日样本覆盖</a>}
    </div>
    {error && <p className="notice error" role="alert">{error}</p>}
  </form>;
}

function SampleValues({dates, report, user, hour}: {
  dates: string[]; report: Report; user: DayUser; hour: number;
}) {
  const [page,setPage] = useState(0);
  const first = dates[dates.length-1], last = dates[0];
  const span = Math.round((Date.parse(last)-Date.parse(first))/86400000)+1;
  const args = new URLSearchParams({market:report.market, scope:"user", user_code:user.user_code,
    start_date:first, end_date:last, cutoff:report.cutoff, limit:String(span), processed:"true"});
  const query = useQuery<ProcessedSamples>("/api/load-samples?"+args);
  if (!query.data) return <QueryStatus error={query.error && "无法复算。"+query.error} retry={query.retry}/>;
  const source = query.data.source, frozen = report.input;
  if (!source?.snapshot_id || source.snapshot_id!==frozen.snapshot_id ||
      source.revision!==frozen.revision || source.revision!==report.settlement_revision) {
    return <p className="notice error" role="alert">无法复算。样本来源与冻结结算快照不符。本版要求修订 {report.settlement_revision}（{frozen.snapshot_id}）。</p>;
  }
  if (!source.semantics_id || !source.semantics_version || source.semantics_id!==frozen.semantics_id ||
      source.semantics_version!==frozen.semantics_version || !source.unit || source.unit!==frozen.unit ||
      source.unit!==report.unit || !source.meter_scope || !source.display_timezone ||
      source.meter_scope!==frozen.meter_scope || source.display_timezone!==frozen.display_timezone ||
      source.source_timezone_status!==frozen.source_timezone_status) {
    return <p className="notice error" role="alert">无法复算。样本的计量口径与冻结版本不符，请核对口径编号、版本、单位、计量范围和时区。</p>;
  }
  const rows = query.data.rows.filter(row=>row.user_code===user.user_code && dates.includes(row.date));
  const matchesTrace = rows.every(row=>{
    const expected = user.sample_changes?.[row.date] ?? [];
    const actual = row.sample_changes ?? [];
    return expected.length===actual.length && expected.every(e=>actual.some(a=>a.id===e.id && a.hour===e.hour && a.value===e.value));
  });
  if (!matchesTrace) return <p role="alert" className="notice error">截止时样本的处理记录与冻结选样不一致，无法复算此版本。</p>;
  const byDate = new Map(rows.map(row=>[row.date, row.status==="complete" && row.values.length===24 && !row.values.includes(null) ? row.values[hour] ?? null : null]));
  const values = dates.map(date=>byDate.get(date) ?? null), missing = dates.filter((_,i)=>values[i]===null);
  const pages = Math.ceil(dates.length/8);
  return <><ul>{dates.slice(page*8,(page+1)*8).map(date=><li key={date}>
    <a href={settlementLink(report.market,date,report.settlement_revision,user.user_code,hour)}>{date}</a>
    <span>{byDate.get(date)==null ? "样本待核" : mwh(byDate.get(date)!)+" MWh"}{user.sample_changes?.[date]?.some(e=>e.hour===hour) && " · 已修正"}</span></li>)}</ul>
    {pages>1 && <div className="pagination"><span>参考日 {page+1}/{pages} 页</span>
      <button onClick={()=>setPage(page-1)} disabled={!page}>上一页参考日</button>
      <button onClick={()=>setPage(page+1)} disabled={page+1>=pages}>下一页参考日</button></div>}
    {missing.length>0 ? <p className="notice error" role="alert">无法复算。以下参考日缺少合格样本　{missing.join("、")}。</p> :
      !user.gap && <div className="pd-sum"><span>本段逐户均值</span><b>{pages===1 ? "("+values.map(mwh).join(" + ")+")" : "全部参考值之和"} ÷ {dates.length}</b>
        <span>冻结预测值　{mwh(user.values[hour])} MWh</span></div>}
  </>;
}

function SimilarSamples({report, day, user, hour}: {report:Report; day:string; user:DayUser; hour:number}) {
  const query = useQuery<Calculation>(endpoint+"/"+encodeURIComponent(report.period_id)+"/days/"+day+
    "/calculation?"+new URLSearchParams({user_code:user.user_code}));
  const calc = query.data;
  if (!calc) return <QueryStatus error={query.error} retry={query.retry}/>;
  const line = calc.hours[hour];
  if (!line?.matches || !line.group_matches || line.model_mwh !== user.values[hour]) {
    return <p className="notice error" role="alert">复算与冻结模型不符，请核对本日样本。</p>;
  }
  const dates = calc.zeroed ? calc.samples.map(s=>s.date) : line.terms.map(t=>t.date);
  return <>
    <p>{calc.zero_basis ?? (calc.reference_fallback ? calc.reference_fallback+"，沿用"+similarDayBaseline+"。" : "本时段使用以下相似日分时加权。")}</p>
    <ul>{dates.map(date=>{
      const sample = calc.samples.find(s=>s.date===date);
      return <li key={date}><a href={settlementLink(report.market,date,report.settlement_revision,user.user_code,hour)}>{date}</a>
        <span>{mwh(sample?.values[hour])} MWh{sample?.sample_changes?.some(s=>s.hour===hour) && " · 已修正"}</span></li>;
    })}</ul>
    <div className="pd-sum"><span>调整前模型值 · 已核对冻结实绩</span><b>{mwh(line.model_mwh)} MWh</b></div>
  </>;
}

function UserSamples({user, report, day, hour}: {user:DayUser; report:Report; day:string; hour:number}) {
  if (report.method===similarDayMethod) return user.gap ? <div className="pd-sum"><b>本户未成模</b><p>{user.gap}</p></div> :
    <SimilarSamples report={report} day={day} user={user} hour={hour}/>;
  const dates = [...user.reference_dates].sort().reverse();
  return <>{dates.length>0 && <SampleValues dates={dates} user={user} report={report} hour={hour}/>}
    {user.gap ? <div className="pd-sum"><b>本户未成模</b><p>{user.gap}</p></div> :
      !dates.length && <p className="notice error" role="alert">无法复算。本版没有登记该户的参考日。</p>}</>;
}

function UserValues({detail, report, names, hour}: {detail:Detail;report:Report;names?:Record<string,string>;hour:number}) {
  const requested = new URLSearchParams(location.search).get("gap_user") ?? "";
  const [search,setSearch] = useState(requested), [selected,setSelected] = useState(requested), [gaps,setGaps] = useState(false), [page,setPage] = useState(0);
  useEffect(()=>{
    if (requested) document.getElementById("period-user-evidence")?.focus();
  },[requested]);
  const term = search.trim().toLowerCase();
  const matches = detail.users.filter(u=>(!gaps || (!u.final && u.gap)) && (!term || u.user_code.toLowerCase().includes(term) || names?.[u.user_code]?.toLowerCase().includes(term)));
  const pageCount = Math.ceil(matches.length/6);
  const shownPage = Math.min(page,Math.max(0,pageCount-1));
  const visible = matches.slice(shownPage*6,shownPage*6+6);
  const user = visible.find(u=>u.user_code===selected) ?? visible[0];
  return <section className="panel pd-evidence" id="period-user-evidence" tabIndex={-1}>
    <div className="panel-head"><h2>逐户样本与计算</h2><span>{detail.date} · {intervalLabel(hour)}</span></div>
    <div className="pd-split">
      <div className="pd-customers"><div className="pd-search"><input aria-label="按企业名或户号查找" type="search" value={search} onChange={e=>{setSearch(e.target.value);setPage(0);}}/>
        <label><input type="checkbox" checked={gaps} onChange={e=>{setGaps(e.target.checked);setPage(0);}}/> 只看缺口户</label></div>
        <div className="pd-scroll"><table><thead><tr><th>企业 / 户号</th><th>合格日数</th><th>预测量 · MWh</th></tr></thead>
          <tbody>{visible.map(u=><tr key={u.user_code} className={u.user_code===user?.user_code ? "selected" : ""}>
            <td><button type="button" className="user-link" aria-pressed={u.user_code===user?.user_code} onClick={()=>setSelected(u.user_code)}>
              <UserIdentity code={u.user_code} name={names?.[u.user_code]}/></button></td>
            <td>{u.month_absent ? "交付月无实绩" : u.zeroed ? "连续三天实绩全零" : u.reference_dates.length}</td><td>{mwh((u.final ?? u.values)[hour])}</td></tr>)}</tbody></table></div>
        {!visible.length && <p className="pd-note">当前筛选没有匹配的用户。</p>}
        <div className="pagination"><span>{matches.length} 户 · {pageCount ? shownPage+1 : 0}/{pageCount} 页</span>
          <button disabled={!shownPage} onClick={()=>setPage(shownPage-1)}>上一页</button>
          <button disabled={shownPage+1>=pageCount} onClick={()=>setPage(shownPage+1)}>下一页</button></div>
      </div>
      {user && <div className="pd-user-formula"><h3><UserIdentity code={user.user_code} name={names?.[user.user_code]}/></h3><p>截止时同段样本 · 结算修订 {report.settlement_revision}</p>
        <UserSamples key={user.user_code} user={user} report={report} day={detail.date} hour={hour}/>
        {user.adjustment && <p>已确认 {mwh(user.final?.[hour])} MWh · {user.adjustment.actor} · {user.adjustment.reason}<br/>{user.adjustment.source}</p>}
        {user.rejected_dates.length>0 && <details><summary>未入选的日期及原因（{user.rejected_dates.length}）</summary>
          <ul>{user.rejected_dates.map(r=><li key={r.date}>{r.date} · {r.reason}</li>)}</ul></details>}
      </div>}
    </div>
  </section>;
}

type Saved = (report:Report, day?:string)=>void;

function DayDetail({report, day, saved}: {report:Report; day:string; saved:Saved}) {
  const base = endpoint+"/"+encodeURIComponent(report.period_id)+"/days/"+day;
  const query = useQuery<Detail>(base);
  const [hour,setHour] = useState(0);
  const {names} = useUserNames(report.market, report.settlement_revision);
  if (!query.data) return <QueryStatus error={query.error} retry={query.retry}/>;
  const d = query.data, current=d.hours.find(h=>h.hour===hour);
  return <>
    <section className="panel"><div className="panel-head"><h2>{day} 分时预测</h2>
      <label className="hour-select">定位时段<select value={hour} onChange={e=>setHour(+e.target.value)}>{d.hours.map(h=><option value={h.hour} key={h.hour}>{intervalLabel(h.hour)}</option>)}</select></label></div>
      {d.load_through && <div className="pd-config"><span>负荷截至 {d.load_through}，距交付 {(Date.parse(day)-Date.parse(d.load_through))/86400000} 天　·　{d.stale ?
        `已超过 ${gapLimit(report.params)} 天，沿用${similarDayBaseline}，暂停分时加权和连续三天全零判断。` :
        `沿用${similarDayBaseline} ${d.fallback} 户，连续三天实绩全零 ${d.zeroed} 户按零预测。`}{d.month_absent!=null&&`交付月无实绩 ${d.month_absent} 户按零预测。`}</span>
        <span>参考日及补样日　{d.reference_window_dates.join("、") || "无"}</span></div>}
      <div className="pd-hours">{d.hours.map(h=><button aria-pressed={h.hour===hour} key={h.hour} onClick={()=>setHour(h.hour)} title={intervalLabel(h.hour)+" · "+mwh(h.observed_mwh)+" MWh"}>
        <small>{String(h.hour).padStart(2,"0")}:00</small><span>{mwh(h.observed_mwh)}</span></button>)}</div>
      {current && <div className="selected-reading"><strong>{intervalLabel(hour)}</strong><span>已覆盖小计 <b>{mwh(current.observed_mwh)}</b> MWh</span><span>全组电量　{fullAmount(current.total_mwh)}</span></div>}
    </section>
    {report.horizon==="multi_day" && <RecentLoad endpoint={base} market={report.market} day={day} users={d.users} names={names}
      actor="" confirmed={new Set(d.users.filter(u=>u.adjustment).map(u=>u.user_code))}
      period save={async change=>saved(await send<Report>(base+"/adjustments",change),day)}/>}
    <UserValues key={new URLSearchParams(location.search).get("gap_user") ?? ""} detail={d} report={report} names={names} hour={hour}/>
  </>;
}

function DayList({days, selected, choose}: {days:Day[];selected:string;choose:(day:string)=>void}) {
  const daily = days.every(d=>d.subtotal_hours?.length===24);
  const [copied, setCopied] = useState<"done"|"manual"|null>(null);
  function matrix() {
    return [["时段",...days.map(d=>d.date)],...Array.from({length:24},(_,hour)=>
      [String(hour),...days.map(d=>d.subtotal_hours?.[hour] ?? "")])].map(row=>row.join("\t")).join("\n");
  }
  async function copyHours() {
    try { await navigator.clipboard.writeText(matrix()); setCopied("done"); }
    catch { setCopied("manual"); }
  }
  return <section className="panel pd-dates"><div className="panel-head"><h2>逐日预测</h2><span>{days.length} 个交付日</span>
    {daily && <button type="button" className="btn" onClick={copyHours}>复制分时小计</button>}</div>
    {copied==="done" && <p className="pd-note" role="status">已复制覆盖户小计（时段 × 交付日）</p>}
    {copied==="manual" && <textarea aria-label="分时小计，按日期分列" readOnly autoFocus value={matrix()} onFocus={e=>e.target.select()}/>}
    <div className="pd-scroll"><table><thead><tr><th>交付日</th>{daily && <><th>选日口径</th><th>交付月无实绩户</th><th>连续三天实绩全零户</th></>}<th>已覆盖 / 应覆盖户</th><th>已覆盖小计 · MWh</th><th>全组电量 · MWh</th></tr></thead>
      <tbody>{days.map(day=><tr className={day.date===selected ? "selected" : ""} key={day.date}>
        <td><button className="link-btn" aria-pressed={day.date===selected} onClick={()=>choose(day.date)}>{day.date}　{week[day.weekday]}</button></td>
        {daily && <><td>{day.stale ? "实绩超期 · "+similarDayBaseline : day.fallback===day.covered ? similarDayBaseline : "相似日分时"}</td><td>{day.month_absent ?? "—"}</td><td>{day.zeroed}</td></>}
        <td>{day.covered} / {day.members}</td><td>{mwh(day.observed_mwh)}</td><td>{fullAmount(day.total_mwh)}</td></tr>)}</tbody></table></div>
  </section>;
}

function PeriodGaps({summary, open}: {summary:GapSummary;open:(day:string,code:string)=>void}) {
  const [page,setPage]=useState(0);
  const {users,empty_dates:empty}=summary;
  const size=8, pages=Math.ceil(users.length/size);
  if (!users.length && !empty.length) return null;
  return <details className="panel pd-gap-list"><summary>期间缺口 · {users.length} 户{empty.length>0 && " · 无名单成员 "+empty.length+" 天"}</summary>
    {empty.length>0 && <p>无名单成员的交付日共 {empty.length} 天，首日为 {empty[0]}。</p>}
    {users.length>0 && <><div className="pd-scroll"><table><thead><tr><th>用户编号</th><th>缺口天数</th><th>原因</th><th>首个缺口日</th></tr></thead>
      <tbody>{users.slice(page*size,(page+1)*size).map(u=><tr key={u.user_code}><td>{u.user_code}</td><td>{u.days}</td>
        <td>{u.reasons.join("、")}</td><td><button type="button" className="link-btn" onClick={()=>open(u.first,u.user_code)}>{u.first}</button></td></tr>)}</tbody></table></div>
      {pages>1 && <div className="pagination"><span>{page+1} / {pages} 页</span><button disabled={!page} onClick={()=>setPage(page-1)}>上一页缺口户</button>
        <button disabled={page+1===pages} onClick={()=>setPage(page+1)}>下一页缺口户</button></div>}</>}
  </details>;
}

function Results({report,saved}: {report:Report;saved:Saved}) {
  const requested = usePageQuery().get("date");
  const selected = report.days.find(day => day.date === requested)?.date ?? report.days[0]?.date ?? "";
  const month = selected.slice(0,7);
  function selectDay(day: string, code?:string) {
    updatePageQuery({date: day, period: report.period_id, gap_user: code ?? ""});
  }
  const s = report.summary;
  const days = report.horizon==="annual" ? report.days.filter(day=>day.date.startsWith(month+"-")) : report.days;
  const selectedDay = days.find(d=>d.date===selected) ?? days[0];
  const day = selectedDay?.date;
  const reportNotices = businessNotices({
    semantics: report.input,
    defaultNoticeKind: marketPresentation(report.market, report.portfolio).noticeKind,
  });
  return <>
    <div className="context-strip"><span className="trial-tag">{report.parent_period_id ? "逐户调量版" : "代理组合基准"}</span>
      <b>{marketName(report.market)} · {portfolioName(report.portfolio)}</b><span>{report.start_date} 至 {report.end_date}</span><span>截止 {cnDisplay(report.cutoff)}（北京时间）</span></div>
    <ReportNotices notices={reportNotices}/>
    <section className="forecast-stats pd-totals" aria-label="区间预测汇总">
      <div><span>已覆盖电量小计 · MWh</span><strong title={mwh(s.observed_mwh)}>{mwh(s.observed_mwh)}</strong></div>
      <div><span>完整组合电量 · MWh</span><strong className={s.total_mwh===null ? "pd-pending" : ""}>{s.total_mwh===null ? fullAmount(null) : mwh(s.total_mwh)}</strong></div>
      <div><span>已覆盖 / 应覆盖户日</span><strong>{s.covered_member_days.toLocaleString()} <em>/ {s.member_days.toLocaleString()}</em></strong></div>
      <div><span>交付天数</span><strong>{s.day_count} <em>天</em></strong></div>
    </section>
    <div className="pd-method">{report.method===similarDayMethod ?
      <details>
        <summary>日前相似日试算 · 取样与零值规则</summary>
        <p>实绩距交付不超过 {gapLimit(report.params)} 天时按户分时加权，连续 3 天逐时实绩全零的用户按零预测。超过期限沿用{similarDayBaseline}，暂停连续全零判断。</p>
        <p>{report.days[0]?.month_absent!=null && "交付月已有结算时，全月未到件的名单户单独按零预测。"}其他缺样留空。</p>
      </details> :
      <p><b>{report.horizon==="annual" ? "年度星期结构情景基准" : "同星期逐户分时均值"}</b>　近 {report.params.lookback_days} 天 · 每户最近 {report.params.min_days}–{report.params.max_days} 个同星期合格日</p>}
      {report.horizon==="annual" && <p>按各月星期分布展开，未调整季节、气温、节假日和增长。</p>}
      <details><summary>冻结版本与输入批次</summary><dl><dt>预测版本</dt><dd>{report.period_id}</dd><dt>生成时间</dt><dd>{cnDisplay(report.generated_at)}（北京时间）</dd>
        {report.parent_period_id && <><dt>调整前版本</dt><dd><a href={marketLink(report.market,{view:"forecast",horizon:report.horizon,period:report.parent_period_id, date:day ?? report.start_date})}>{shortId(report.parent_period_id)}</a></dd></>}
        <dt>结算资料</dt><dd>修订 {report.settlement_revision} · {report.input.snapshot_id}</dd><dt>方法版本</dt><dd>{report.method}</dd></dl></details>
    </div>
    {report.horizon==="annual" && <section className="panel pd-months"><div className="panel-head"><h2>分月预测</h2><span>选择月份查看交付日</span></div><div className="pd-scroll"><table>
      <thead><tr><th>交付月</th><th>交付天数</th><th>有模型 / 应覆盖户日</th><th>已覆盖小计 · MWh</th><th>全组电量 · MWh</th></tr></thead><tbody>
      {report.months.map(m=><tr key={m.month} className={m.month===month ? "selected" : ""}><td><button className="link-btn" aria-pressed={m.month===month} onClick={()=>selectDay(m.month+"-01")}>{m.month}</button></td>
        <td>{m.day_count}</td><td>{m.covered_member_days.toLocaleString()} / {m.member_days.toLocaleString()}</td>
        <td>{mwh(m.observed_mwh)}</td><td>{fullAmount(m.total_mwh)}</td></tr>)}</tbody></table></div></section>}
    <PeriodGaps summary={report.coverage_gaps} open={selectDay}/>
    {selectedDay?.roster_version && <a href={libraryLink(report.market,report.portfolio,selectedDay.roster_effective_from,report.cutoff,
      selectedDay.reference_start ?? report.reference_start,selectedDay.load_through ?? report.reference_end,
      {roster_version:selectedDay.roster_version,expected_snapshot:report.input.snapshot_id})}>按 {day} 冻结名单查看样本库</a>}
    <DayList days={days} selected={day ?? ""} choose={selectDay}/>
    {day && <DayDetail key={day} report={report} day={day} saved={saved}/>}
  </>;
}

function SavedVersion({id,horizon,saved}: {id:string;horizon:Horizon;saved:Saved}) {
  const query = useQuery<Report>(endpoint+"/"+encodeURIComponent(id));
  if (!query.data) return <QueryStatus error={query.error} retry={query.retry}/>;
  if (query.data.horizon!==horizon) return <p className="notice error" role="alert">所选版本属于其他预测期限，请从本页版本列表重新选择。</p>;
  return <Results key={query.data.period_id} report={query.data} saved={saved}/>;
}

export function PeriodWorkspace({horizon,market}: {horizon:Horizon;market:Market}) {
  const params = portfolioParams(market);
  params.set("horizon",horizon);
  const versions = useQuery<PeriodHeader[]>(endpoint+"?"+params);
  const route = usePageQuery();
  const chosen = route.get("period") ?? "";
  const date = route.get("date");
  const [justSaved,setJustSaved] = useState<Report | null>(null);
  const portfolio = route.get("portfolio");
  const records = versions.data?.filter(row => row.horizon === horizon && matchesScope(row, market, portfolio));
  const active = chosen || records?.[0]?.period_id || "";
  const creation = useCreationPanel(!mirror && !!versions.data && !active);
  const defaults = useQuery<Defaults>(creation.mounted ? endpoint+"/defaults?"+new URLSearchParams({market,horizon}) : null);
  const entry = justSaved?.period_id === active ? justSaved : records?.find(v=>v.period_id===active);
  useEffect(() => {
    if (!chosen || !entry) return;
    if (!portfolio) { updatePageQuery({portfolio:entry.portfolio}); return; }
    const saved = new URLSearchParams({period: chosen});
    if (date && date >= entry.start_date && date <= entry.end_date) saved.set("date", date);
    saveNavigationPreference(market, `period.${horizon}`, saved.toString());
  }, [chosen, date, entry, market, horizon, portfolio]);
  function select(id:string, day?:string) {
    updatePageQuery({period: id, gap_user: "", date: day ?? ""});
  }
  function generated(result: Report, day?: string) {
    if (!versions.isCurrent() || !matchesScope(result, market, portfolio) || result.horizon !== horizon) return;
    setJustSaved(result);
    select(result.period_id, day);
    versions.refresh();
  }
  return <main className="forecast-workspace period-workspace">
    <div className="workspace-head"><h1>{titles[horizon]}</h1>
      <div className="head-actions">{!!active && <label>已保存版本<select value={active} onChange={e=>select(e.target.value)}>
        {!records?.some(v=>v.period_id===active) && <option value={active}>{shortId(active)}</option>}
        {records?.map(v=><option key={v.period_id} value={v.period_id}>{v.start_date} 至 {v.end_date} · {v.parent_period_id && "调量 · "}{portfolioName(v.portfolio)} · {forecastMethodName(v.method)} · {prettyDateTime(v.generated_at)}</option>)}</select></label>}
        {(entry || versions.data) && <a className="btn" href={archiveLink(market,horizon,entry?.start_date,entry?.end_date)}>查看档案</a>}
        <button className="btn" hidden={mirror} disabled={mirror} aria-expanded={creation.open} aria-controls="pd-create" onClick={creation.toggle}>
          {creation.open ? "收起设置" : "新建"+titles[horizon]}</button></div></div>
    <div id="pd-create" hidden={!creation.open}>
      {creation.mounted && (defaults.data ?
        <Generation key={market+"."+horizon} market={market} horizon={horizon} defaults={defaults.data}
          generated={result=>{generated(result); creation.reset();}}/> :
        <QueryStatus error={defaults.error} retry={defaults.retry}/>)}
    </div>
    {justSaved && justSaved.period_id===active && <p className="receipt" role="status">版本已保存。</p>}
    {versions.error && <QueryStatus error={versions.error} retry={versions.retry}/>}
    {justSaved && justSaved.period_id===active ? <Results key={active} report={justSaved} saved={generated}/> : entry && !portfolio ? <p role="status">正在定位预测所属业务盘…</p> : active && versions.data ? (entry ? <SavedVersion key={active} id={active} horizon={horizon} saved={generated}/> : <p className="notice error" role="alert">当前市场和期限没有这个预测版本。</p>) :
      versions.data ? <p className="pd-empty">{titles[horizon]}暂无已保存版本。</p> : !versions.error && <QueryStatus retry={versions.retry}/>}
  </main>;
}
