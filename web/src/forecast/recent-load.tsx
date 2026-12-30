import { useEffect, useRef, useState } from "react";
import { clock, mwh, useQuery, type Value } from "../shared/api";
import { Dialog, useFormAction, useUnsavedChanges } from "../shared/forms";
import { settlementLink } from "../app/navigation";
import { UserHistory } from "./user-history";
import { UserIdentity } from "../shared/user-identity";
import { mwhInputPattern, readHourlyPaste, sameMwh } from "../shared/hourly-paste";
import "./recent-load.css";

type FlagKind = "recent_zero" | "deviation";
export type Flag = {user_code: string; kind: FlagKind; dates: string[]; daily_mwh: string[]; reference_mwh: Value;
  mean_mwh: string; deviation_pct: Value; suggested_hours: string[]};
export const gaps = {insufficient_days:"不足三个完整结算日",no_comparable_reference:"参考日预测缺失或百分比基数为零",scope_unresolved:"计量范围待核"};
export type Evidence = {month_absent?:string[]; settlement_revision: number; latest_date: string | null; reason: string | null; flags: Flag[];
  unassessed: {user_code:string;reason:keyof typeof gaps}[]; counts: Record<FlagKind | keyof typeof gaps, number>};
type User = {user_code: string; values: Value[]; final?: Value[]; shutdown?: {revision:number}; zeroed?: boolean};
export type RecentChange = {user_code: string; values: string[]; actor: string; reason: string; source: string};
export const recentSource = "近期用电复核";
export const labels = {recent_zero: "近期零电量", deviation: "日均偏离"};
const pageSize = 5;
const decimalMwh = new RegExp("^" + mwhInputPattern + "$");

type Props = {endpoint: string; day: string; market: string; users: User[]; names?: Record<string, string>;
  actor: string; confirmed: Set<string>; save: (change: RecentChange) => Promise<void>; period?: boolean};

type DayReview = {candidateId: string; initialHour: number; remaining: number};
type ReviewProps = {
  flag?: Flag; user: User; names?: Record<string, string>; revision: number; close: () => void; dayReview?: DayReview;
} & Pick<Props, "day" | "market" | "actor" | "save" | "period" | "confirmed">;

export function ReviewUser(props: ReviewProps) {
  const {user, names, dayReview, close} = props;
  const [saving, setSaving] = useState(false);
  async function save(change: RecentChange) {
    setSaving(true);
    try {
      await props.save(change);
      if (!dayReview) close();
    } finally {
      setSaving(false);
    }
  }
  return <Dialog title={"复核用户 · " + (names?.[user.user_code] || user.user_code)} close={close} busy={saving}
    className={dayReview ? "day-review-dialog" : "recent-dialog"}>
    <ReviewForm key={user.user_code} {...props} save={save}/>
  </Dialog>;
}

function ReviewForm({flag, user, names, revision, close, day, market, actor, save, period, confirmed, dayReview}: ReviewProps) {
  const form = useRef<HTMLFormElement>(null);
  const [hour, setHour] = useState(dayReview?.initialHour ?? 0);
  useEffect(() => {
    const element = form.current;
    if (!element || !dayReview) return;
    element.closest("dialog")?.scrollTo(0, 0);
    element.focus({preventScroll:true});
  }, [user.user_code]);
  const current = user.final ?? user.values;
  const currentValues = current.map(value => value ?? "");
  type Mode = "recent" | "keep" | "edit";
  const [mode, setMode] = useState<Mode>(() => !flag ? "edit" : confirmed.has(user.user_code) && !current.includes(null) ? "keep" : "recent");
  const [values, setValues] = useState(currentValues);
  const [pasteError, setPasteError] = useState("");
  const [pasteNotice, setPasteNotice] = useState("");
  const displayed = mode === "keep" ? currentValues : mode === "recent" && flag ? flag.suggested_hours : values;
  const unchanged = !flag && displayed.every((value, hour) => sameMwh(value, current[hour]));
  const [name,setName] = useState(actor);
  const initialReason = !flag ? "" : flag.kind === "recent_zero" ? "近期连续三天分时实绩全零" : "近期三天日均与参考日预测偏离超过 10%";
  const [reason, setReason] = useState(initialReason);
  useUnsavedChanges(values.some((value, i) => value !== currentValues[i]) || name !== actor || reason !== initialReason);
  const source = flag ? `${recentSource} · 结算修订 ${revision} · ${flag.dates.join("、")}` : "逐户电量调整";
  const {busy, error, submit} = useFormAction("保存失败，请重试", async () => {
    if (pasteError || unchanged) return;
    await save({user_code: user.user_code, values: displayed, actor: name.trim(),
      reason: mode === "keep" ? "保留当前预测 · " + reason.trim() : reason.trim(), source});
  });
  function replaceHours(hour: number, next: string[]) {
    setValues(displayed.map((v, i) => i >= hour && i < hour + next.length ? next[i - hour] : v));
    setMode("edit");
    setPasteError("");
  }
  function pasteHours(hour: number, text: string) {
    try {
      const next = readHourlyPaste(text, hour);
      replaceHours(hour, next);
      setPasteNotice(`已填入 ${clock(hour)} 起的 ${next.length} 段，确认后保存。`);
    } catch (cause) {
      setPasteNotice("");
      setPasteError(cause instanceof Error ? cause.message : "无法读取粘贴的电量。");
    }
  }
  const displayName = names?.[user.user_code];
  return <form className="dialog-body" ref={form} tabIndex={-1} onSubmit={submit}>
      <div className="review-context">
        {dayReview ? <b>{user.user_code}</b> : <UserIdentity code={user.user_code} name={displayName}/>}
        <span>{day} 交付{flag && ` · ${labels[flag.kind]}`} · 结算修订 {revision}</span>
        {dayReview && <span className="review-remaining">其余待复核 {dayReview.remaining} 户</span>}
      </div>
      {flag && <><div className="recent-days">{flag.dates.map((date,i)=><a key={date} href={settlementLink(market, date, revision, user.user_code, 0)} target="_blank" rel="noreferrer">
        {date}<b>{mwh(flag.daily_mwh[i])} MWh</b></a>)}</div>
      <p>参考日预测 {mwh(flag.reference_mwh)} MWh，近三日日均 {mwh(flag.mean_mwh)} MWh。</p>
      </>}
      <div className={dayReview ? "day-review-workarea" : undefined}>
        {dayReview && <UserHistory candidateId={dayReview.candidateId} userCode={user.user_code}
          hour={hour} chooseHour={next => {
            setHour(next);
            const input = form.current?.elements.namedItem("target-" + next);
            if (input instanceof HTMLInputElement) input.focus({preventScroll:true});
          }} targets={displayed.map(value => decimalMwh.test(value) ? value : null)}/>}
        <div className="review-editor">
          {flag && <label>确认方式<select disabled={busy} value={mode} onChange={e=>{
            setMode(e.target.value as Mode);
            setPasteNotice(""); setPasteError("");
          }}>
            <option value="recent">按近三日逐时均值调整，可修改各段</option>
            <option value="keep" disabled={current.includes(null)}>保留当前 24 段预测</option>
            <option value="edit">手工调整分时电量</option></select></label>}
          <small>从起始时段粘贴 Excel 的一行或一列电量。全天 24 段从 00:00 开始。</small>
          <fieldset disabled={busy} className="recent-targets"><legend>目标电量 · MWh</legend>
            {displayed.map((value,i)=><label key={i} className={dayReview && i===hour ? "target-hour" : undefined}>{clock(i)} <small>当前 {mwh(current[i])}</small>
              <input name={`target-${i}`} onFocus={()=>setHour(i)} aria-label={`${i} 时目标电量`} inputMode="decimal" pattern={mwhInputPattern} required={!!flag || current[i] != null} value={value}
                onChange={e=>{replaceHours(i, [e.target.value]); setPasteNotice("");}}
                onPaste={e=>{e.preventDefault(); pasteHours(i, e.clipboardData.getData("text/plain"));}}/></label>)}
          </fieldset>
          {pasteNotice && <small role="status">{pasteNotice}</small>}
          {pasteError && <div role="alert" className="notice error">{pasteError} <button type="button" className="link-btn" onClick={()=>setPasteError("")}>放弃此次粘贴</button></div>}
        </div>
      </div>
      <div className="review-signoff"><label>确认人<input required value={name} maxLength={120} onChange={e=>setName(e.target.value)}/></label>
      <label>调整理由<input required value={reason} onChange={e=>setReason(e.target.value)}/></label></div>
      {error && <p role="alert" className="notice error">{error}</p>}
      <footer><button type="button" className="btn" disabled={busy} onClick={close}>取消</button>
        <button className="btn primary" disabled={busy || unchanged || !!pasteError || !name.trim() || !reason.trim()}>{busy ? "正在保存…" : period ? "确认此户并另存版本" : dayReview?.remaining ? "确认并复核下一户" : "确认并完成"}</button></footer>
    </form>;
}

export function RecentLoad(props: Props) {
  const {endpoint, day, users, names, confirmed, period} = props;
  const query = useQuery<Evidence>(endpoint+"/recent-load");
  const [kind,setKind] = useState("all"), [search,setSearch] = useState(""), [page,setPage] = useState(0);
  const [pending,setPending] = useState(false);
  const [review,setReview] = useState("");
  const data = query.data, counts = data?.counts;
  const term = search.trim().toLowerCase();
  const flags = data?.flags.filter(f=>(kind==="all" || f.kind===kind) && (!term ||
    f.user_code.toLowerCase().includes(term) || names?.[f.user_code]?.toLowerCase().includes(term))
    && (!pending || !confirmed.has(f.user_code))) ?? [];
  const pages = Math.ceil(flags.length/pageSize), currentPage = Math.min(page,Math.max(0,pages-1));
  const selected = data?.flags.find(f=>f.user_code===review), user = users.find(u=>u.user_code===review);
  const usable = users.map(u=>u.final ?? u.values).filter(v=>v.length===24 && !v.includes(null));
  const active = usable.filter(v=>v.some(n=>Number(n)!==0)).length;
  return <section id="recent-load" className="panel recent-load" aria-label="近期用电复核">
    <div className="panel-head"><h2>近期用电复核</h2><span>{day} · 预计有电量 {active} 户{users.length>usable.length && ` · 待补 ${users.length-usable.length} 户`}</span></div>
    {!data && <p role="status">{query.error ? <>{query.error} <button className="btn" onClick={query.retry}>重试</button></> : "正在核对截止前的结算曲线…"}</p>}
    {data && (data.reason ? <p role="status">{data.reason}</p> : counts && <>
      <p>最近结算日 {data.latest_date} · 修订 {data.settlement_revision}。连续 3 天共 72 段全零，或最近 3 个完整日的日均相对参考日预测偏离超过 10%，列入复核。</p>
      {!!data.month_absent?.length && <details><summary>交付月无实绩 · {data.month_absent.length} 户按零预测</summary>
        <ul>{data.month_absent.map(code=><li key={code}><UserIdentity code={code} name={names?.[code]}/></li>)}</ul></details>}
      <div className="recent-filters"><label>提示类型<select value={kind} onChange={e=>{setKind(e.target.value);setPage(0);}}>
        <option value="all">全部（{data.flags.length} 户）</option><option value="recent_zero">近期零电量（{counts.recent_zero} 户）</option>
        <option value="deviation">日均偏离（{counts.deviation} 户）</option></select></label>
        <label>企业 / 户号<input type="search" value={search} onChange={e=>{setSearch(e.target.value);setPage(0);}}/></label>
        <label className="recent-pending"><input type="checkbox" checked={pending} onChange={e=>{setPending(e.target.checked);setPage(0);}}/>只看未确认</label>
        {!!data.unassessed.length && <details><summary>{data.unassessed.length} 户资料待核</summary>
          <ul>{data.unassessed.map(u=><li key={u.user_code}>
            <UserIdentity code={u.user_code} name={names?.[u.user_code]}/> · {gaps[u.reason]}</li>)}</ul></details>}</div>
      {flags.length ? <><div className="scroll-table"><table><thead><tr><th>企业 / 用户编号</th><th>提示</th><th>参考日预测 · MWh</th><th>近三日日均 · MWh</th><th>偏离</th><th>操作</th></tr></thead>
        <tbody>{flags.slice(currentPage*pageSize,(currentPage+1)*pageSize).map(f=>{
          const model = users.find(u=>u.user_code===f.user_code);
          const stopped = !!model?.shutdown;
          return <tr key={f.user_code}>
          <td>{stopped ? <UserIdentity code={f.user_code} name={names?.[f.user_code]}/> :
            <button type="button" className="user-link" onClick={()=>setReview(f.user_code)}>
              <UserIdentity code={f.user_code} name={names?.[f.user_code]}/></button>}</td>
          <td>{labels[f.kind]}</td><td>{mwh(f.reference_mwh)}</td><td>{mwh(f.mean_mwh)}</td>
          <td>{f.deviation_pct===null ? "—" : Number(f.deviation_pct).toLocaleString("zh-CN",{maximumFractionDigits:2})+"%"}</td>
          <td><button className="link-btn" disabled={stopped} onClick={()=>setReview(f.user_code)}>{stopped ? "当日停产" : confirmed.has(f.user_code) ? "已确认 · 查看" : period && model?.zeroed ? "已自动置零 · 查看" : "逐户复核"}</button></td></tr>;})}</tbody>
      </table></div><div className="pagination"><span>{currentPage+1} / {pages} 页</span>
        <button disabled={!currentPage} onClick={()=>setPage(currentPage-1)}>上一页</button>
        <button disabled={currentPage+1>=pages} onClick={()=>setPage(currentPage+1)}>下一页</button></div></> : <p>当前条件下没有待复核用户。</p>}
    </>)}
    {selected && user && data && <ReviewUser key={review} {...props} names={names} revision={data.settlement_revision} flag={selected} user={user} close={()=>setReview("")}/>}
  </section>;
}
