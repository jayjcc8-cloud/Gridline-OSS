import { workbenchMarkets, marketName } from "../app/markets";
import { marketPresentation } from "../app/markets";
import { businessNotices, draftNotices, type ReportNotice } from "../app/report-notices";
import { ReportNotices } from "../app/report-notice-list";
import { beijingInput } from "../shared/time";
import { ArchiveDatePicker } from "../shared/archive-date-picker";
import { segmentAt } from "./reference-plan";
import { Dialog, useFormAction, useUnsavedChanges } from "../shared/forms";
export { Dialog } from "../shared/forms";
import { useRef, useState } from "react";
import type { FormEvent } from "react";
import { mirror, clock, intervalLabel, mwh, useQuery, ApiError, send } from "../shared/api";
import { labelMode, manualReferenceMethod, portfolioName } from "./forecast-api";
import type { Candidate, Customer, Draft, EditKind, EditRequest, Header, Item, Reference, ReferenceSegment, RosterPreview } from "./forecast-api";
import type { Calculation } from "./samples";
import { DeliveryRoster } from "./forecast-roster";
import { ReferenceComparison, type ComparisonView } from "./manual-weather";

export type EditMode = EditKind | "reference";
type EditorProps = {
  candidateId: string; customer: Customer | undefined; hour: number; mode: EditMode; draft: Draft;
  actor: string; setActor: (s: string) => void; save: (request: EditRequest) => Promise<void>; close: () => void;
};
function EditForm({ customer, hour, mode, draft, actor, setActor, save, close, reference }:
  EditorProps & { reference?: Reference }) {
  const chosenUser = customer?.user_code;
  const segment = segmentAt(customer?.reference_segments, hour);
  const groupEntry = draft.adjustments.flatMap(a => a.items).reverse().find(item =>
    item.kind === "group_delta" && item.hour === hour && (item.adjustment_key ?? "default") === "default");
  const original = mode === "group_delta" ? groupEntry?.value ?? "0"
    : mode === "user_target" ? customer?.final[hour] : customer?.estimates[hour];
  const [editedValue, setValue] = useState<string | null>(null);
  const value = editedValue ?? (original == null ? "" : mwh(original).replaceAll(",", ""));
  const initialReason = reference ? "模型参考日不足，沿用所列参考日的逐时实绩作人工补估。" : "";
  const [reason, setReason] = useState(initialReason);
  const [source, setSource] = useState(reference?.source ?? "");
  useUnsavedChanges(editedValue !== null || reason !== initialReason || source !== (reference?.source ?? ""));
  const items: Item[] = reference
    ? reference.values.flatMap((v, h) => v != null && customer?.final[h] == null && (!segment || (segment.start_hour <= h && h < segment.end_hour))
      ? [{ kind: "estimate" as const, hour: h, user_code: chosenUser, value: v }] : [])
    : [{ kind: mode === "reference" ? "estimate" : mode, hour, ...(mode === "group_delta" ? {} : { user_code: chosenUser }), value: editedValue ?? original ?? "" }];
  const title = reference ? "核对参考日补估" : { estimate: "补估用户电量", user_target: "调整用户目标电量", group_delta: "调整组合增减量", reference: "" }[mode];
  const {busy, error, submit} = useFormAction("操作未保存，可重试。", async () => {
    if (!items.length) return;
    await save({items, actor: actor.trim(), reason: reason.trim(), source: source.trim()});
    close();
  });
  return <Dialog title={title} close={close} busy={busy}>
    <form onSubmit={submit} className="dialog-body">
      <p className="context-line">{chosenUser && mode !== "group_delta" ? chosenUser : "组合 · 未分摊"}　{reference ? `参考日 ${reference.reference_date} · 结算修订 ${reference.settlement_revision}` : intervalLabel(hour)}</p>
      {reference ? <>
        <p>将下列参考实绩填入仍缺值的 {items.length} 个户段。模型原值保留为空。</p>
        <div className="ref-grid">{items.map(i => <span key={i.hour}>{String(i.hour).padStart(2, "0")}:00 <b>{mwh(i.value)}</b></span>)}</div>
      </> : <><div className="readout"><span>{mode === "group_delta" ? "当前工作台组合增减项" : "当前用户贡献"}</span><b>{mwh(original)} MWh</b></div>
        <label>{mode === "group_delta" ? "组合增减项的改后值" : mode === "estimate" ? "本段估算电量" : "改后用户目标值"}（MWh）
          <input required autoFocus type="number" step="any" min={mode === "group_delta" ? undefined : "0"} value={value} onChange={e => setValue(e.target.value)} /></label></>}
      <label>操作人<input required maxLength={120} value={actor} onChange={e => setActor(e.target.value)} /></label>
      <label>理由<input required maxLength={500} value={reason} onChange={e => setReason(e.target.value)} /></label>
      <label>依据来源<input required maxLength={1000} value={source} onChange={e => setSource(e.target.value)} /></label>
      {error && <p role="alert" className="notice error">{error}</p>}
      <footer><button type="button" className="btn" onClick={close} disabled={busy}>取消</button>
        <button className="btn primary" disabled={mirror || busy || items.length === 0 || !actor.trim() || !reason.trim() || !source.trim()}>{busy ? "正在保存…" : reference ? `确认补估 ${items.length} 段` : "保存调整"}</button></footer>
    </form>
  </Dialog>;
}
function ReferenceForm(props: EditorProps) {
  const code = props.customer?.user_code ?? "";
  const result = useQuery<Calculation>(`/api/forecasts/${encodeURIComponent(props.candidateId)}/calculation?user_code=${encodeURIComponent(code)}`);
  const segment = segmentAt(props.customer?.reference_segments, props.hour);
  const latest = result.data?.samples.filter(s => (s.status === "used" || s.status === "qualified_only") &&
    (!segment || segment.reference_dates.includes(s.date)))
    .sort((a,b) => b.date.localeCompare(a.date))[0];
  if (result.data && latest) {
    const revision = result.data.settlement_revision;
    return <EditForm {...props} reference={{user_code:code, reference_date:latest.date, settlement_revision:revision,
      values:latest.values, source:`${marketName(props.draft.market)}结算修订 ${revision}，${latest.date}，用户 ${code}，参考日有效分时样本`}}/>;
  }
  const error = result.error || (result.data && "这户在该候选版本中没有可供核对的合格参考日");
  return <Dialog title="核对参考日补估" close={props.close}>
    <div className="dialog-body">{error ? <p role="alert" className="notice error">{error}</p> : <p role="status">正在读取截止前可用的参考实绩…</p>}</div></Dialog>;
}
export function Editor(props: EditorProps) { return props.mode === "reference" ? <ReferenceForm {...props}/> : <EditForm {...props}/>; }

export function Confirm({ candidate, draft, actor, setActor, close, confirm, notices }: {
  candidate: Candidate; draft: Draft; actor: string; setActor: (v: string) => void; close: () => void;
  confirm: (actor: string) => Promise<void>; notices?: readonly ReportNotice[];
}) {
  const {busy, error, submit} = useFormAction("采用未完成，可重试。", () => confirm(actor.trim()));
  const assessmentNotices = notices ?? draftNotices({
    mode:draft.mode, semantics:candidate.input,
    trialReasons:draft.trial_reasons, confirmationIssues:draft.confirmation_issues,
    defaultNoticeKind:marketPresentation(candidate.market, candidate.portfolio).noticeKind,
  });
  return <><form className="dialog-body" onSubmit={submit}>
      <p>{marketName(candidate.market)} · {portfolioName(candidate.portfolio)} · {candidate.delivery_date}</p>
      <div className="readout"><span>{draft.hours.length} 段拟采用日电量</span><b>{mwh(draft.total_mwh)} MWh</b></div>
      <p>{draft.mode === "trial" ? "此次确认保存为试算采用版本，供演练日报和复盘。" : "此次确认将作为该代理组交付日的正式采用版本，须在交付开始前完成。"} {draft.current_adoption_id && "确认后替换当前指向，历史版本仍可查。"}</p>
      <ReportNotices notices={assessmentNotices}/>
      <p>模型小计 {mwh(candidate.observed_mwh)} MWh · 分户调整后 {mwh(draft.user_subtotal_mwh)} MWh · 完整时段 {draft.hours.filter(h=>h.adopted_mwh!==null).length} / {draft.hours.length} 段</p>
      <details><summary>逐段核对本次采用量</summary><div className="ref-grid">{draft.hours.map(p => <span key={p.hour}>{String(p.hour).padStart(2,"0")}:00 <b>{mwh(p.adopted_mwh)}</b></span>)}</div></details>
      <label>确认人<input required value={actor} onChange={e => setActor(e.target.value)} maxLength={120}/></label>
      {error && <p role="alert" className="notice error">{error}</p>}
      <footer><button type="button" className="btn" onClick={close} disabled={busy}>返回核对</button>
        <button className="btn primary" disabled={busy || !actor.trim()}>{busy ? "正在确认…" : `保存${labelMode(draft.mode)}采用版本`}</button></footer>
    </form>
    {busy && <Dialog title="正在保存采用版本" close={close} busy><p className="profile-pad" role="status">正在确认 {candidate.delivery_date} 的采用量…</p></Dialog>}</>;
}

type ForecastContext = {market: string; portfolio: string; delivery_date: string; cutoff: string; scope: string};
type AvailableDays = {
  revision: number; year_month: string | null; months: string[];
  days: {date: string; covered_users: number; day_type: string | null}[];
};

function ReferenceCalendar({data, selected, focused, inspect}: {data: AvailableDays; selected: string[]; focused:string; inspect:(day:string)=>void}) {
  const month = data.year_month;
  if (!month || !data.days.length) return <p className="muted">这段时间没有已到件且 24 段完整的参考日。</p>;
  const readings = new Map(data.days.map(day => [day.date, day]));
  const [year, monthNumber] = month.split("-").map(Number);
  const startColumn = (new Date(Date.UTC(year, monthNumber - 1, 1)).getUTCDay() + 6) % 7 + 1;
  const monthLength = new Date(Date.UTC(year, monthNumber, 0)).getUTCDate();
  return <div className="reference-calendar" role="group" aria-label={month + " 参考日"}>
    {["一", "二", "三", "四", "五", "六", "日"].map(weekday => <span aria-hidden="true" key={weekday}>{weekday}</span>)}
    {Array.from({length: monthLength}, (_, offset) => {
      const number = offset + 1;
      const day = month + "-" + String(number).padStart(2, "0");
      const reading = readings.get(day);
      const users = reading?.covered_users;
      return <button key={day} type="button" disabled={!users} aria-pressed={focused===day} data-included={selected.includes(day) || undefined}
        aria-label={day + (reading?.day_type ? " · 日型 " + reading.day_type : "") + (users ? " · " + users + " 户实绩完整" : " · 无完整实绩") + (selected.includes(day) ? " · 已选入" : "")}
        style={offset === 0 ? {gridColumnStart: startColumn} : undefined} onClick={() => inspect(day)}>
        <b>{number}</b>{users != null && <small>{reading?.day_type && reading.day_type+" · "}{users}户</small>}
      </button>;
    })}
  </div>;
}

function ManualSelection({context, busy, setBusy, close, generated, selected: shared, setSelected: setShared, midday, setMidday,
  enableMidday, shutdownCodes, setShutdownCodes, shutdownDecisionId, initialWeight, weightOptions, weightFromCandidate}: {
  context: ForecastContext; busy: boolean; setBusy: (busy: boolean) => void; close: () => void; generated: (id: string, market: string, portfolio: string) => void;
  midday:ReferenceSegment|null; setMidday:(value:ReferenceSegment)=>void; enableMidday:(on:boolean)=>void;
  shutdownDecisionId?: string; shutdownCodes: string[]; setShutdownCodes: (codes:string[]) => void; selected: string[]; setSelected: (dates: string[]) => void; initialWeight?: string | null; weightFromCandidate?: string;
  weightOptions:Record<string,string>;
}) {
  const [middayGroup,setMiddayGroup] = useState(false);
  const editingMidday = middayGroup && !!midday;
  const selected = editingMidday ? midday.reference_dates : shared;
  const groupName = editingMidday ? "午间参考日" : "共用参考日";
  const [month, setMonth] = useState(() => selected[0]?.slice(0,7) ?? "");
  const [focusedDate, setFocusedDate] = useState(selected[0] ?? "");
  const [pinned, setPinned] = useState("");
  const [view,setView] = useState<ComparisonView>(midday ? "segments" : selected.length ? "selected" : "browse");
  const [note, setNote] = useState("");
  const [reviewing,setReviewing] = useState(false);
  const [operator,setOperator] = useState("");
  const receipt = useRef({body:"",id:""});
  const [weight, setWeight] = useState(initialWeight ?? undefined);
  const [error, setError] = useState("");
  const plan = JSON.stringify([shared, midday, shutdownCodes, weight]);
  const [initialPlan] = useState(plan);
  useUnsavedChanges(!busy && (!!note || !!operator || plan !== initialPlan));
  const query = new URLSearchParams(context);
  if (month) query.set("year_month", month);
  const available = useQuery<AvailableDays>("/api/forecasts/reference-days?" + query);
  const data = available.data;
  const current = data?.days.find(d=>d.date === focusedDate) ?? data?.days[0];
  const focus = current?.date ?? "";
  const otherDays = data?.days.filter(d=>d.date !== focus) ?? [];
  const automatic = otherDays.find(d=>d.date < focus && current?.day_type && d.day_type === current.day_type)
    ?? otherDays.find(d=>d.date < focus) ?? otherDays[0];
  const baseline = pinned ? (pinned === focus ? "" : pinned) : automatic?.date ?? "";
  const choices = [...new Set([...otherDays.map(d=>d.date),...selected,...(pinned ? [pinned] : [])])]
    .filter(d=>d!==focus || d===pinned).sort().reverse();
  const rosterQuery = new URLSearchParams(context);
  const allDates = [...new Set([...shared,...(midday?.reference_dates ?? [])])].sort();
  allDates.forEach(day => rosterQuery.append("reference_dates", day));
  const preview = useQuery<RosterPreview>(reviewing ? "/api/forecasts/roster-preview?" + rosterQuery : null);
  const checked = preview.data;
  const stopped = new Set(checked?.members.filter(code => shutdownCodes.includes(code)));
  const canReview = shared.length > 0 && (!midday || midday.reference_dates.length>0) && !!data;
  const canGenerate = canReview && !!checked?.members.length && checked.days.length === allDates.length
    && checked.days.every(day => day.covered > 0);
  function toggle(day: string) {
    setError("");
    const dates = selected.includes(day) ? selected.filter(d => d !== day) : [...selected, day].sort();
    if (editingMidday) setMidday({...midday,reference_dates:dates}); else setShared(dates);
    setView(midday ? "segments" : "selected");
  }
  function inspect(day:string) {
    setView("browse");
    if (day===pinned && focus && focus!==day) setPinned(focus);
    setFocusedDate(day);
    if (day.slice(0,7)!==data?.year_month) setMonth(day.slice(0,7));
  }
  async function submit(event: FormEvent) {
    event.preventDefault();
    if (busy || !canReview) return;
    if (!reviewing) { setReviewing(true); return; }
    if (!canGenerate || !operator.trim()) return;
    setBusy(true); setError("");
    try {
      const command = {...context, method: manualReferenceMethod, actor:operator.trim(),
        reference_dates: shared, weight_basis: weight, weight_from_candidate: weightFromCandidate,
        ...(midday && {reference_segments:[
          {start_hour:0,end_hour:midday.start_hour,reference_dates:shared}, midday,
          {start_hour:midday.end_hour,end_hour:24,reference_dates:shared},
        ]}),
        ...(checked && shutdownDecisionId && {shutdown_users: [...stopped].sort(), shutdown_decision_id: shutdownDecisionId}),
        ...(checked && {expected_roster_version: checked.roster_version, expected_settlement_revision: checked.settlement_revision}),
        ...(note.trim() && {reference_basis: note.trim()})};
      const body = JSON.stringify(command);
      if (receipt.current.body !== body) receipt.current = {body, id:crypto.randomUUID()};
      const result = await send<Candidate>("/api/forecasts", {...command, request_id:receipt.current.id});
      if (!preview.isCurrent()) return;
      generated(result.candidate_id, context.market, context.portfolio);
      close();
    } catch (e) {
      setError(e instanceof Error ? e.message : "候选生成失败，请重试。");
      if (e instanceof ApiError && e.status === 409) { preview.retry(); available.retry(); }
    }
    finally { setBusy(false); }
  }
  const generationNotices = businessNotices({
    defaultNoticeKind:marketPresentation(context.market, context.portfolio).noticeKind,
  });
  function changeMode(on:boolean) {
    enableMidday(on);
    setMiddayGroup(on && shared.length>0);
    setView(on ? "segments" : shared.length ? "selected" : "browse");
  }
  function selectGroup(noon:boolean) {
    setMiddayGroup(noon);
    setView("selected");
  }
  function changeBound(key:"start_hour"|"end_hour",value:string) {
    if (midday) setMidday({...midday,[key]:Number(value)});
    setView("segments");
  }
  const limits = Array.from({length:23},(_,i)=>i+1);
  const middayLabel = midday && clock(midday.start_hour)+"–"+clock(midday.end_hour);
  const earlyLateLabel = midday && "00:00–"+clock(midday.start_hour)+"、"+clock(midday.end_hour)+"–24:00";
  function gapCount(days:string[]) {
    return Object.entries(checked?.gaps ?? {}).filter(([code,gaps])=>!stopped.has(code) && days.some(d=>d in gaps)).length;
  }
  return <form className="manual-selection" onSubmit={submit}>
    <nav className="work-tabs" aria-label="生成预测步骤">
      <button type="button" aria-current={!reviewing ? "step" : undefined} className={!reviewing ? "active" : ""} disabled={busy} onClick={()=>setReviewing(false)}>参考日对照</button>
      <button type="button" aria-current={reviewing ? "step" : undefined} className={reviewing ? "active" : ""} disabled={busy || !canReview} onClick={()=>setReviewing(true)}>核对名单并生成</button></nav>
    {!reviewing && <div className="reference-plan-tools"><div className="reference-switch" role="group" aria-label="选日方式">
      <button type="button" aria-pressed={!midday} onClick={()=>changeMode(false)}>全天共用</button>
      <button type="button" aria-pressed={!!midday} onClick={()=>changeMode(true)}>午间单独选日</button></div>
      {midday && <div className="reference-bounds"><label>午间开始<select value={midday.start_hour} onChange={e=>changeBound("start_hour",e.target.value)}>
        {limits.filter(h=>h<midday.end_hour).map(h=><option key={h} value={h}>{clock(h)}</option>)}</select></label>
        <label>午间结束<select value={midday.end_hour} onChange={e=>changeBound("end_hour",e.target.value)}>
          {limits.filter(h=>h>midday.start_hour).map(h=><option key={h} value={h}>{clock(h)}</option>)}</select></label>
        <small>北京时间 · 自 {clock(midday.end_hour)} 起恢复共用组</small></div>}</div>}
    {reviewing && <div className="context-strip">{context.delivery_date} · {context.portfolio}{!midday && " · 参考日 "+shared.join("、")}{checked && " · 停产 "+stopped.size+" 户"}</div>}
    {!reviewing && <ReportNotices notices={generationNotices}/>}
    {reviewing && midday && <div className="weather-table-scroll"><table className="reference-facts" aria-label="分段选日方案">
      <thead><tr><th>时段（北京时间）</th><th>参考日</th><th>待补样户数</th></tr></thead>
      <tbody><tr><th>早晚 {earlyLateLabel}</th><td>{shared.join("、")}</td><td>{checked ? gapCount(shared)+" 户" : "—"}</td></tr>
        <tr><th>午间 {middayLabel}</th><td>{midday.reference_dates.join("、")}</td><td>{checked ? gapCount(midday.reference_dates)+" 户" : "—"}</td></tr></tbody>
    </table></div>}
    {reviewing && (checked ? <DeliveryRoster preview={checked} stopped={stopped} busy={busy} segmented={!!midday} onToggle={code => {
      const next = new Set(stopped);
      if (next.has(code)) next.delete(code); else next.add(code);
      setShutdownCodes([...next]);
    }}/> : preview.error
      ? <p className="notice error" role="alert">{preview.error} <button type="button" onClick={preview.retry}>重查名单</button></p>
      : <p role="status">正在核对交付日名单…</p>)}
    {!reviewing && <div className="manual-pick-columns"><fieldset disabled={busy}>
    <legend>浏览结算日</legend>
    {midday && <div className="ref-calendar-group" role="group" aria-label="为哪组选择参考日">
      <button type="button" aria-pressed={!editingMidday} onClick={()=>selectGroup(false)}>早晚共用组 <strong>{shared.length} 天</strong></button>
      <button type="button" aria-pressed={editingMidday} onClick={()=>selectGroup(true)}>午间组 <strong>{midday.reference_dates.length} 天</strong></button>
    </div>}
    {data ? <>
      {data.months.length > 0 && <div className="reference-month"><select aria-label="参考月份" value={data.year_month ?? ""}
        onChange={e => {setMonth(e.target.value);setFocusedDate("");setView("browse");}}>
        {data.months.map(item => <option key={item} value={item}>{item}</option>)}
      </select><span>完整实绩户数 · 结算修订 {data.revision}</span></div>}
      <ReferenceCalendar data={data} selected={selected} focused={focus} inspect={inspect}/>
    </> : available.error ? <p className="notice error" role="alert">{available.error} <button type="button" onClick={available.retry}>重试</button></p>
      : <p className="muted" role="status">正在查询截止时已到件的参考日…</p>}
    <div className="reference-basket"><h4>{groupName} <span>{midday ? editingMidday ? middayLabel : earlyLateLabel : selected.length+" 天"}</span></h4>
      {focus && <button type="button" className="btn" onClick={()=>toggle(focus)}>
        {selected.includes(focus) ? "移出" : "加入"}{groupName} · {focus.slice(5)}</button>}
      {focus && <button type="button" className="ref-jump" onClick={()=>document.getElementById("ref-compare-heading")?.focus()}>查看负荷与气象对照 ↓</button>}
      {selected.length > 0 && <div className="selected-reference-days" aria-label="已选参考日">
        {selected.map(day=><span key={day}><button type="button" aria-label={"浏览 "+day} onClick={()=>inspect(day)}>{day}</button>
          <button type="button" aria-label={"移除 "+day} onClick={()=>toggle(day)}>×</button></span>)}
      </div>}</div>
  </fieldset>
    <div className="ref-inspector"><div className="ref-inspector-head"><h3 id="ref-compare-heading" tabIndex={-1}>{view==="segments" && midday ? "午间替换预览" : view==="selected" && selected.length ? (midday ? groupName+" · "+selected.length+" 天" : "已选 "+selected.length+" 个共同参考日") : focus || "参考日"} <small>负荷与气象对照</small></h3>
      {focus && <label>对照日 <select aria-label="对照日" value={pinned} onChange={e=>{setPinned(e.target.value);setView("browse");}}>
        <option value="">{automatic ? automatic.date+" · "+(current?.day_type && automatic.day_type===current.day_type ? "同日型" : "邻近日期") : "无其他日期"}</option>
        {choices.map(d=><option key={d}>{d}</option>)}</select></label>}</div>
    <ReferenceComparison view={view} setView={setView} shared={shared} midday={midday} shutdownCodes={shutdownCodes} context={context} focused={focus} baseline={baseline} selected={selected}
      weight={weight} weightOptions={weightOptions} setWeight={setWeight} weightFromCandidate={weightFromCandidate}/>
    </div>
  </div>}
    {reviewing && checked && !canGenerate && <p role="status" className="notice">选中日期或名单缺少合格样本，请返回选日核对。</p>}
    {reviewing && <><label>操作人<input required maxLength={120} disabled={busy} value={operator} onChange={e=>setOperator(e.target.value)}/></label>
    <label>选日备注（选填）<input disabled={busy} value={note} onChange={e => setNote(e.target.value)}/></label></>}
    {error && <p className="notice error" role="alert">{error}</p>}
    <footer><button type="button" className="btn" disabled={busy} onClick={close}>取消</button>
      {reviewing && <button type="button" className="btn" disabled={busy} onClick={()=>setReviewing(false)}>返回选日</button>}
      <button className="btn primary" disabled={mirror || busy || (reviewing ? !canGenerate || !operator.trim() : !canReview)}>{busy ? "正在计算…" : reviewing ? "确认名单并生成候选" : "下一步 · 核对名单"}</button></footer>
  </form>;
}

function tomorrow() {
  const today = new Date(beijingInput().slice(0,10)+"T00:00:00Z");
  today.setUTCDate(today.getUTCDate()+1);
  return today.toISOString().slice(0,10);
}
function standardCutoff(date: string) {
  const previous = new Date(Date.parse(date + "T00:00:00Z") - 86400000);
  if (Number.isNaN(previous.getTime())) return "";
  const usual = previous.toISOString().slice(0, 10) + "T10:00";
  const now = beijingInput(Date.now(), "minute");
  return previous.toISOString().slice(0, 10) === now.slice(0, 10) || usual > now ? now : usual;
}

export function Generate({ initialDate, initialCandidate, initialMarket, initialPortfolio, initialReferenceDates = [], referenceSnapshot, close, generated }: {
  referenceSnapshot?: string | null; initialDate?: string; initialCandidate?: Header; initialMarket: string; initialPortfolio: string | null; initialReferenceDates?: string[]; close: () => void; generated: (id: string, market: string, portfolio: string) => void;
}) {
  const [day, setDay] = useState(() => initialCandidate?.delivery_date ?? (initialDate || tomorrow()));
  const [market, setMarket] = useState(initialCandidate?.market ?? initialMarket);
  const [group, setGroup] = useState(initialCandidate?.scope === "roster" ? initialCandidate.portfolio : initialPortfolio ?? "");
  const [cutoff, setCutoff] = useState(() => initialCandidate
    ? beijingInput(initialCandidate.cutoff).replace(/:00$/, "") : standardCutoff(day));
  const [initialContext, setInitialContext] = useState(!!initialCandidate);
  const savedMidday = initialCandidate?.reference_segments?.[1];
  const [selected, setSelected] = useState(() => [...new Set(initialCandidate?.reference_segments?.[0]?.reference_dates ?? initialReferenceDates)].sort());
  const [useMidday, setUseMidday] = useState(!!savedMidday);
  const [midday, setMidday] = useState<ReferenceSegment|null>(savedMidday ?? null);
  const [busy, setBusy] = useState(false);
  const [decisionId] = useState(()=>crypto.randomUUID());
  const [shutdownPlan,setShutdownPlan] = useState<{key:string; codes:string[]} | null>(null);
  const asOf = initialContext && initialCandidate ? initialCandidate.cutoff : cutoff + "+08:00";
  const timing = {market, delivery_date: day, cutoff: asOf};
  const options = useQuery<{portfolios:string[]; weight_options:Record<string,string>}>(day && cutoff ?
    "/api/forecasts/roster-options?" + new URLSearchParams(timing) : null);
  const groups = options.data?.portfolios ?? [];
  const portfolio = groups.includes(group) ? group : !group && groups.length === 1 ? groups[0] : "";
  const context = {...timing, portfolio, scope: "roster"};
  const planKey = JSON.stringify([market, portfolio, day]);
  const reopenRoster = initialCandidate?.scope === "roster" && initialCandidate.market === market &&
    initialCandidate.portfolio === portfolio && initialCandidate.delivery_date === day;
  const needsSnapshot = reopenRoster && referenceSnapshot !== "candidate";
  const snapshot = useQuery<Draft>(needsSnapshot ?
    referenceSnapshot ? "/api/adoptions/"+encodeURIComponent(referenceSnapshot) : "/api/workbench/"+encodeURIComponent(initialCandidate.candidate_id) : null);
  const wrongSnapshot = needsSnapshot && snapshot.data && snapshot.data.candidate_id !== initialCandidate.candidate_id;
  const shutdownCodes = shutdownPlan?.key === planKey ? shutdownPlan.codes :
    reopenRoster && referenceSnapshot === "candidate" ? initialCandidate.shutdown_users ?? [] :
    snapshot.data?.users.filter(u=>u.shutdown).map(u=>u.user_code) ?? [];
  return <Dialog title="手选参考日生成预测" close={close} busy={busy} className="manual-pick-dialog"><div className="dialog-body">
    <div className="manual-pick-context" onChangeCapture={()=>setInitialContext(false)}><label>市场<select disabled={busy} value={market}
      onChange={e=>{setMarket(e.target.value); setGroup(""); setShutdownPlan(null); setSelected([]);setMidday(null);setUseMidday(false);}}>{workbenchMarkets().map(m => <option key={m.code} value={m.code}>{m.name}</option>)}</select></label>
    <ArchiveDatePicker label="交付日" disabled={busy} value={{start:day,end:day}}
      onChange={({start})=>{setDay(start);setCutoff(standardCutoff(start));setInitialContext(false);}}/>
    <label>资料截止（北京时间）<input disabled={busy} type="datetime-local" step="1" value={cutoff} required onChange={e=>setCutoff(e.target.value)}/></label>
    <label>代理组合<select disabled={busy || !groups.length} value={portfolio} onChange={e=>{
      setGroup(e.target.value); setSelected([]); setMidday(null); setUseMidday(false); setShutdownPlan(null);
    }}>
      {!portfolio && <option value="">请选择名单</option>}{groups.map(item=><option key={item}>{item}</option>)}</select></label></div>
    {wrongSnapshot ? <p role="alert">采用版与所选候选不匹配。</p> : needsSnapshot && !snapshot.data ? <p role="status">{snapshot.error || "正在读取该预测的停产记录…"}
      {snapshot.error && <button type="button" onClick={snapshot.retry}>重试</button>}</p>
      : options.data && portfolio && day && cutoff ? <ManualSelection key={new URLSearchParams(context).toString()} context={context} selected={selected} setSelected={setSelected}
      midday={useMidday ? midday : null} setMidday={setMidday} enableMidday={on=>{
        if (on && !midday) setMidday({start_hour:10,end_hour:15,reference_dates:[...selected]});
        setUseMidday(on);
      }}
      shutdownDecisionId={shutdownPlan?.key === planKey || shutdownCodes.length > 0 || (reopenRoster && initialCandidate.shutdown_users?.length) ? decisionId : undefined}
      shutdownCodes={shutdownCodes} setShutdownCodes={codes=>setShutdownPlan({key:planKey,codes})}
      initialWeight={initialContext ? initialCandidate?.weight_basis : null}
      weightOptions={options.data.weight_options}
      weightFromCandidate={initialContext ? initialCandidate?.candidate_id : undefined}
      busy={busy} setBusy={setBusy} generated={generated} close={close}/> :
      <>{options.error ? <p className="notice error" role="alert">{options.error} <button type="button" onClick={options.retry}>重试</button></p> :
        <p className="muted" role="status">{!day || !cutoff ? "请填写交付日和资料截止时间。" : !options.data ? "正在查询可用名单…" :
          group ? group+" 在该截止时刻没有可选的交付日名单，请核对日期、截止时间或业务盘。" :
          groups.length ? "请选择交付日使用的代理组合。" : "资料截止时还没有该交付日的代理名单。请核对日期、截止时间或导入对应名单。"}</p>}
        <footer><button className="btn" onClick={close}>取消</button><button className="btn primary" disabled>确认名单并生成候选</button></footer></>}
  </div></Dialog>;
}
