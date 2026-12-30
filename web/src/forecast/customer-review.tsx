import { useEffect, useMemo, useState } from "react";
import { mirror, intervalLabel, mwh, useQuery } from "../shared/api";
import { marketName } from "../app/markets";
import { manualReferenceMethod } from "./forecast-api";
import type { Candidate, Customer, Draft, EditRequest, SampleFallbackCatalog } from "./forecast-api";
import { Editor } from "./forecast-edit";
import type { EditMode } from "./forecast-edit";
import { Dialog, useFormAction } from "../shared/forms";
import { sameMwh } from "../shared/hourly-paste";
import { sampleLink, updatePageQuery } from "../app/navigation";
import { QueryStatus } from "../shared/query-status";
import { gaps, labels, recentSource, ReviewUser } from "./recent-load";
import type { Evidence, RecentChange } from "./recent-load";
import { segmentAt } from "./reference-plan";
import { UserHistoryDialog } from "./user-history";
import { UserIdentity } from "../shared/user-identity";

function ReferenceCompletion({candidate, user, hour, actor, setActor, save, close}: {
  candidate: Candidate; user: Customer; hour: number; actor: string; setActor: (value: string) => void;
  save: (request: EditRequest) => Promise<void>; close: () => void;
}) {
  const segment = segmentAt(candidate.params.reference_segments, hour);
  const shared = segment?.reference_dates ?? candidate.params.reference_dates ?? candidate.shared_reference_dates ?? [];
  const params = new URLSearchParams({market: candidate.market, portfolio: candidate.portfolio, scope: "roster",
    delivery_date: candidate.delivery_date, cutoff: candidate.cutoff, roster_version: candidate.roster_version});
  if (candidate.params.lookback_days) params.set("lookback_days", String(candidate.params.lookback_days));
  for (const day of shared) params.append("reference_dates", day);
  const query = useQuery<SampleFallbackCatalog>("/api/forecasts/sample-fallbacks?" + params);
  const entry = query.data?.users.find(item => item.user_code === user.user_code);
  const [date, setDate] = useState("");
  const option = entry?.options.find(item => item.date === date) ?? entry?.options[0];
  const [reason, setReason] = useState("模型参考日不足，选用该户完整实绩日补全缺失时段。");
  const [source, setSource] = useState("");
  useEffect(() => {
    if (option) setDate(option.date);
  }, [option?.date]);
  useEffect(() => {
    if (option) setSource(`${marketName(candidate.market)}结算修订 ${query.data?.settlement_revision}，${option.date}，用户 ${user.user_code}，参考日有效分时样本`);
  }, [option?.date, query.data?.settlement_revision, candidate.market, user.user_code]);
  const items = (option?.values ?? []).flatMap((value, index) => {
    const h = candidate.hours[index].hour;
    return value !== null && user.final[index] === null && (!segment || (segment.start_hour <= h && h < segment.end_hour))
      ? [{kind: "estimate" as const, hour: h, user_code: user.user_code, value}] : [];
  });
  const {busy, error, submit} = useFormAction("补全未保存，可重试。", async () => {
    if (!items.length) return;
    await save({items, actor: actor.trim(), reason: reason.trim(), source: source.trim()});
    close();
  });
  return <Dialog title="补全参考日" close={close} busy={busy}>
    <form className="dialog-body" onSubmit={submit}>
      <p className="context-line">{user.user_code}　{segmentAt(user.reference_segments, hour)?.gap || user.gap || "缺少合格参考日"}</p>
      {query.error ? <p className="notice error" role="alert">{query.error}
          <button type="button" onClick={query.retry}>重试</button></p>
        : !query.data ? <p role="status">正在读取该户可用的完整实绩日…</p>
        : !entry || !entry.options.length ? <p className="notice">该户在截止前没有完整 24 段实绩日。</p>
        : <>
          <label>补全参考日<select value={option?.date ?? ""} onChange={e => setDate(e.target.value)}>
            {entry.options.map(item => <option key={item.date} value={item.date}>
              {item.date} · {mwh(item.daily_mwh)} MWh</option>)}
          </select></label>
          {option && <div className="ref-grid">{items.map(({value, hour}) =>
            <span key={hour}>{String(hour).padStart(2, "0")}:00 <b>{mwh(value)}</b></span>)}</div>}
          <p className="muted">本次补估 {items.length} 个缺失户段。</p>
        </>}
      <label>操作人<input required maxLength={120} value={actor} onChange={e => setActor(e.target.value)}/></label>
      <label>理由<input required maxLength={500} value={reason} onChange={e => setReason(e.target.value)}/></label>
      <label>依据来源<input required maxLength={1000} value={source} onChange={e => setSource(e.target.value)}/></label>
      {error && <p className="notice error" role="alert">{error}</p>}
      <footer><button type="button" className="btn" onClick={close} disabled={busy}>取消</button>
        <button className="btn primary" disabled={busy || !items.length || !actor.trim() || !reason.trim() || !source.trim()}>
          {busy ? "正在保存…" : "保存补全"}</button></footer>
    </form>
  </Dialog>;
}

const deviation = (value: string | null | undefined) => value == null ? "—" :
  Number(value).toLocaleString("zh-CN", {maximumFractionDigits:2}) + "%";

type Scope = "all" | "flags" | keyof typeof labels | "gaps" | "unassessed";
type Action = Exclude<EditMode, "group_delta"> | "complete" | "day" | "history";
export type ReviewSelection = {code: string; search: string; scope: Scope; pending: boolean; action: Action | null};
export const initialReview: ReviewSelection = {code:"", search:"", scope:"all", pending:false, action:null};
export const needsEstimate = (user: Customer) => user.final.includes(null);
const pageSize = 8;

export function CustomerReview({draft, rankedUsers, endpoint, names, selection, setSelection, hour, setHour,
  actor, setActor, save, toggleShutdown, busyShutdown}: {
  draft: Draft; rankedUsers: Customer[]; endpoint: string; names?: Record<string,string>;
  selection: ReviewSelection; setSelection: React.Dispatch<React.SetStateAction<ReviewSelection>>;
  hour: number; setHour: (hour:number)=>void; actor: string; setActor: (actor:string)=>void;
  save: (request:EditRequest)=>Promise<void>; toggleShutdown: (code:string)=>void; busyShutdown:boolean;
}) {
  const [completion, setCompletion] = useState("");
  const recent = useQuery<Evidence>(endpoint + "/recent-load");
  const data = recent.data;
  const flags = useMemo(() => new Map(data?.flags.map(f => [f.user_code, f])), [data]);
  const unassessed = useMemo(() => new Map(data?.unassessed.map(row => [row.user_code, gaps[row.reason]])), [data]);
  const confirmed = useMemo(() => new Set(draft.adjustments.filter(a => a.source.startsWith(recentSource + " · "))
    .flatMap(a => a.items.flatMap(item => item.user_code ? [item.user_code] : []))), [draft.adjustments]);
  const {scope, search, pending, action} = selection;
  const term = search.trim().toLowerCase();
  const recentFilter = scope === "flags" || scope === "recent_zero" || scope === "deviation";
  const flaggedUsers = useMemo(() => {
    const byCode = new Map(draft.users.map(user => [user.user_code, user]));
    return (data?.flags ?? []).flatMap(row => byCode.get(row.user_code) ?? []);
  }, [draft.users, data]);
  const results = (recentFilter ? flaggedUsers : rankedUsers).filter(u => {
    const code = u.user_code;
    if (term && !code.toLowerCase().includes(term) && !names?.[code]?.toLowerCase().includes(term)) return false;
    if (scope === "gaps") return needsEstimate(u);
    if (scope === "unassessed") return unassessed.has(code);
    if (recentFilter) {
      const flag = flags.get(code);
      return flag && (scope === "flags" || scope === flag.kind) && (!pending || (!confirmed.has(code) && !u.shutdown));
    }
    return true;
  });
  const chosen = (action === "day" ? draft.users : results).find(u => u.user_code === selection.code) ?? results[0];
  const index = chosen ? results.indexOf(chosen) : -1;
  function awaitsReview(u: Customer) {
    return u.estimate_allowed && !u.shutdown &&
      (scope === "gaps" ? needsEstimate(u) : flags.has(u.user_code) && !confirmed.has(u.user_code));
  }
  const awaiting = results.filter(awaitsReview);
  const remaining = awaiting.filter(u => u !== chosen);
  const next = results.slice(index + 1).find(awaitsReview) ?? remaining[0];
  const pinnedCode = chosen?.user_code === selection.code ? selection.code : "";
  useEffect(() => { updatePageQuery({user:pinnedCode}); }, [pinnedCode]);
  const page = Math.floor(Math.max(0, index) / pageSize);
  const flag = chosen && flags.get(chosen.user_code);
  const segment = segmentAt(chosen?.reference_segments, hour);
  const dates = segment?.reference_dates ?? chosen?.reference_dates ?? [];
  const gap = segment ? segment.gap : chosen?.gap;
  const canEdit = !mirror && chosen?.estimate_allowed && !chosen.shutdown;
  const canFill = chosen && (segment ? chosen.final[hour] === null : needsEstimate(chosen));
  const missing = rankedUsers.filter(needsEstimate).length;
  const active = rankedUsers.filter(u => !needsEstimate(u) && u.final.some(v => Number(v) !== 0)).length;
  const statuses = (u: Customer) => {
    const marker = flags.get(u.user_code);
    return [u.shutdown && "当日停产", needsEstimate(u) && "预测缺口", marker && labels[marker.kind],
      marker && confirmed.has(u.user_code) && "已确认", unassessed.has(u.user_code) && "资料待核"].filter(Boolean).join(" · ")
      || (data && !data.reason ? "阈值内" : "待评估");
  };
  const select = (code: string) => setSelection(prev => ({...prev, code, action:null}));
  function open(action: Action, code = chosen?.user_code) {
    if (!code) return;
    setCompletion("");
    setSelection(prev => ({...prev, code, action}));
  }
  const close = () => setSelection(prev => ({...prev, action:null}));
  async function saveDay(change: RecentChange) {
    if (!chosen || chosen.user_code !== change.user_code) throw new Error("当前复核用户已变更，请重新核对。");
    await save({actor:change.actor, reason:change.reason, source:change.source,
      items:change.values.flatMap((value,i) => !flag && sameMwh(chosen.final[i], value) ? [] : [{
        user_code:chosen.user_code, value, hour:draft.hours[i].hour, kind:chosen.final[i] === null ? "estimate" : "user_target"
      }])});
    setActor(change.actor);
    if (next) {
      setSelection(prev => ({...prev, code:next.user_code, action:"day"}));
    } else {
      setCompletion(`${names?.[change.user_code] || change.user_code} 的电量已保存。当前筛选下没有其他待复核用户。`);
      close();
    }
  }
  const goToPage = (next:number) => select(results[next * pageSize].user_code);
  return <section id="recent-load" className="panel customer-review" aria-labelledby="customer-review-title">
    <div className="panel-head"><h2 id="customer-review-title">用户用电复核</h2>
      <span>{draft.delivery_date} · 预计有电量 {active} 户</span></div>
    <div className="field-row review-tools" onChange={()=>setCompletion("")}>
      <label>复核范围<select value={scope} onChange={e=>setSelection({...initialReview, scope:e.target.value as Scope, search})}>
        <option value="all">全部用户（{draft.users.length}）</option>
        <option value="flags" disabled={!data || !!data.reason}>近期用电提示（{flags.size}）</option>
        <option value="recent_zero" disabled={!data || !!data.reason}>近期零电量（{data?.counts.recent_zero ?? "—"}）</option>
        <option value="deviation" disabled={!data || !!data.reason}>日均偏离（{data?.counts.deviation ?? "—"}）</option>
        <option value="gaps">预测有缺口（{missing}）</option>
        <option value="unassessed" disabled={!unassessed.size}>近期资料待核（{unassessed.size}）</option>
      </select></label>
      <label>企业 / 户号<input type="search" value={search} onChange={e=>setSelection({...selection, code:"", search:e.target.value, action:null})}/></label>
      {recentFilter && <label className="review-pending"><input type="checkbox" checked={pending}
        onChange={e=>setSelection({...selection, code:"", pending:e.target.checked, action:null})}/>只看未确认</label>}
      {!!awaiting.length && <button className="btn" disabled={!data} onClick={() => open("day", awaiting[0].user_code)}>
        开始连续复核（{awaiting.length} 户）</button>}
      {data?.latest_date && <details><summary>近期用电判定依据</summary><p>结算截至 {data.latest_date} · 修订 {data.settlement_revision}。
        连续 3 天共 72 段全零，或最近 3 个完整日的日均电量相对参考日预测偏离超过 10%，列入复核。</p></details>}
    </div>
    {completion && <p className="review-completion" role="status">{completion}</p>}
    {!data && <QueryStatus loading="正在核对近期用电…" retry={recent.retry} error={recent.error}/>}
    {data?.reason && <p className="notice" role="status">{data.reason}</p>}
    <div className="ledger-grid"><div className="users"><table className="data-table">
      <thead><tr><th>企业 / 用户编号</th><th>复核状态</th><th>{recentFilter ? "近三日日均" : String(hour).padStart(2,"0")+":00"} · MWh</th>{recentFilter && <th>偏离率</th>}</tr></thead>
      <tbody>{results.slice(page*pageSize,(page+1)*pageSize).map(u=><tr className={chosen===u ? "selected" : ""} key={u.user_code}>
        <td><button type="button" className="user-link" aria-pressed={chosen===u} onClick={()=>select(u.user_code)}>
          <UserIdentity code={u.user_code} name={names?.[u.user_code]}/></button></td>
        <td>{statuses(u)}</td><td>{mwh(recentFilter ? flags.get(u.user_code)?.mean_mwh : u.final[hour])}</td>
        {recentFilter && <td>{deviation(flags.get(u.user_code)?.deviation_pct)}</td>}</tr>)}</tbody></table>
      {!results.length && <p className="empty-inline">当前筛选下没有用户。</p>}
      <div className="pagination"><span>共 {results.length} 户 · 第 {results.length ? page+1 : 0} / {Math.ceil(results.length/pageSize)} 页</span>
        <button disabled={!page} onClick={()=>goToPage(page-1)}>上一页</button>
        <button disabled={(page+1)*pageSize>=results.length} onClick={()=>goToPage(page+1)}>下一页</button></div>
    </div><div className="evidence" id="customer-evidence" tabIndex={-1}>
      {chosen && <><h3><UserIdentity code={chosen.user_code} name={names?.[chosen.user_code]}/></h3>
        {flag && <div className="review-recent"><b>{labels[flag.kind]} · {confirmed.has(chosen.user_code) ? "已确认" : "未确认"}</b>
          <dl className="period-values"><dt>近三日日均 / 参考日预测</dt><dd>{mwh(flag.mean_mwh)} / {mwh(flag.reference_mwh)} MWh</dd>
            <dt>日均偏离</dt><dd>{deviation(flag.deviation_pct)}</dd></dl></div>}
        {unassessed.has(chosen.user_code) && <p className="review-recent">资料待核 · {unassessed.get(chosen.user_code)}</p>}
        <div className="review-hour"><label>核对时段 <select value={hour} onChange={e=>{select(chosen.user_code); setHour(Number(e.target.value));}}>
          {draft.hours.map(p=><option key={p.hour} value={p.hour}>{intervalLabel(p.hour)}</option>)}</select></label></div>
        <dl className="period-values"><dt>{segment ? "本时段合格参考日" : "参考日期"}</dt><dd>{dates.join("、") || "暂无合格参考日"}</dd>
          <dt>模型量</dt><dd>{mwh(chosen.values[hour])} MWh</dd><dt>人工补估</dt><dd>{mwh(chosen.estimates[hour])} MWh</dd>
          <dt>当前贡献</dt><dd>{mwh(chosen.final[hour])} MWh</dd></dl>
        {gap && <p className="muted">{gap}</p>}
        {!chosen.estimate_allowed && <p>需先核实该户的计量范围，再按更新的名单或结算依据重新生成候选。</p>}
        {chosen.shutdown && <p>当日停产 · 24 个时段的预测均为 0 MWh</p>}
        <div className="row-actions">
          {canEdit && data ? <button className="btn primary" onClick={()=>open("day")}>复核曲线与电量</button> :
            <button className="btn" onClick={()=>open("history")}>近15日分时对照</button>}
          {canEdit && draft.method===manualReferenceMethod && !dates.length && canFill && <button className="btn" onClick={()=>open("complete")}>补全参考日</button>}
          {canEdit && chosen.values[hour]===null && <button className="btn" onClick={()=>open("estimate")}>手工补估本段</button>}
          {canEdit && dates.length>0 && canFill && <button className="btn" onClick={()=>open("reference")}>参考日逐段补估</button>}
          {canEdit && chosen.final[hour]!==null && <button className="btn" onClick={()=>open("user_target")}>调整本段电量</button>}
          <a className="btn" href={sampleLink(draft, hour, chosen.user_code)}>查看该户计算过程</a>
          {!mirror && draft.scope==="roster" && chosen.estimate_allowed && <button className="btn" disabled={busyShutdown} onClick={()=>toggleShutdown(chosen.user_code)}>
            {chosen.shutdown ? "恢复该户全天预测" : "停产剔除该户全天电量"}</button>}
        </div></>}
    </div></div>
    {chosen && selection.code === chosen.user_code && action && (action==="history" ?
      <UserHistoryDialog candidateId={draft.candidate_id} userCode={chosen.user_code} name={names?.[chosen.user_code]} close={close}/> :
      action==="day" ? <ReviewUser user={chosen} flag={flag} confirmed={confirmed}
        dayReview={{candidateId:draft.candidate_id, initialHour:hour, remaining:remaining.length}}
        revision={draft.settlement_revision} day={draft.delivery_date} market={draft.market} names={names} actor={actor} save={saveDay} close={close}/> :
      action==="complete" ? <ReferenceCompletion candidate={draft} user={chosen} hour={hour} actor={actor} setActor={setActor} save={save} close={close}/> :
      <Editor candidateId={draft.candidate_id} customer={chosen} hour={hour} mode={action} draft={draft}
        actor={actor} setActor={setActor} save={save} close={close}/>)}
  </section>;
}
