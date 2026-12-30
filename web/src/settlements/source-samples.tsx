import { ArchiveDatePicker } from "../shared/archive-date-picker";
import { QueryStatus } from "../shared/query-status";
import { SampleEditor } from "./sample-editor";
import { beijingInput } from "../shared/time";
import { useState } from "react";
import type { FormEvent } from "react";
import { intervalLabel, mwh, useQuery, useUserNames } from "../shared/api";
import type { Catalog, Revision } from "../shared/api";
import { switchScope } from "../app/route";
import { currentPortfolio, replacePageUrl, settlementLink } from "../app/navigation";
import type { Market } from "../app/navigation";
import { marketPresentation } from "../app/markets";
import { businessNotices } from "../app/report-notices";
import { ReportNotices } from "../app/report-notice-list";
import "./source-samples.css";

const labels = {
  complete: "分时完整", partial: "部分缺段", invalid: "原始记录无效", missing: "未到件", scope_conflict: "计量范围待核",
};
type Row = {
  date: string; user_code: string; status: keyof typeof labels; record_status: string | null;
  source_record_status?:string; sample_changes?: {hour:number}[]; scope_issue: string | null; values: (string | null)[];
};
type SampleSource = {
  revision: number; snapshot_id: string; unit: string; available_at: string; display_timezone: string;
  unit_status?: string | null; availability_status?: string | null; interval_status?: string | null;
  semantics_status?: string | null; source_timezone_status?: string | null;
};
type Page = {
  processed?:boolean; sample_version: string; scope: string; market: Market; portfolio?: string | null;
  source: SampleSource;
  rows: Row[]; next_cursor: string | null;
};
type Scope = "observed" | "user" | "roster";
type Selection = { market: Market; cutoff: string; exactCutoff?:string; rosterVersion?:string; snapshot?:string; start: string; end: string; scope: Scope; user: string; portfolio: string; rosterDate: string };

function defaultSelection(market: Market, revision: Revision): Selection {
  // The source uses microseconds and the clock input uses seconds. Round up so the displayed
  // cutoff includes the last batch even when its availability lies just after a whole second.
  const at = revision.available_at!;
  const fraction = at.match(/:\d{2}\.(\d+)(?:Z|[+-])/i)?.[1] ?? "";
  const includedAt = Math.floor(Date.parse(at) / 1000) * 1000 + (/[1-9]/.test(fraction) ? 1000 : 0);
  const cutoff = beijingInput(includedAt);
  const lastComplete = beijingInput(includedAt - 86_400_000).slice(0, 10);
  const day = revision.date_to < lastComplete ? revision.date_to : lastComplete;
  return {market, cutoff, start:day, end:day, scope:"observed", user:"", portfolio:currentPortfolio(market), rosterDate:day};
}
function apiPath(selection: Selection, processed:boolean) {
  const query = new URLSearchParams({ market: selection.market, scope: selection.scope, cutoff: selection.exactCutoff ?? selection.cutoff + "+08:00",
    start_date: selection.start, end_date: selection.end, limit: "50" });
  if (selection.snapshot) query.set("expected_snapshot",selection.snapshot);
  if (selection.rosterVersion) query.set("roster_version",selection.rosterVersion);
  if (processed) query.set("processed","true");
  if (selection.scope === "user") query.set("user_code", selection.user.trim());
  if (selection.scope === "roster") {
    query.set("portfolio", selection.portfolio.trim());
    query.set("roster_date", selection.rosterDate);
  }
  return "/api/load-samples?" + query;
}
function restoredSelection(initial: Selection): Selection {
  const q = new URLSearchParams(location.search);
  const scope = q.get("scope"), cutoff = q.get("cutoff");
  const start = q.get("start_date"), end = q.get("end_date");
  if (!(scope === "user" || scope === "observed" || scope === "roster") || !start || !end ||
      !cutoff || !Number.isFinite(Date.parse(cutoff))) return initial;
  return {...initial, scope, cutoff:beijingInput(cutoff), exactCutoff:cutoff, start, end, user:q.get("user_code") ?? "",
    portfolio:q.get("portfolio") ?? "", rosterDate:q.get("roster_date") ?? start,
    snapshot:q.get("expected_snapshot") ?? undefined, rosterVersion:q.get("roster_version") ?? undefined};
}
function UserChoices({revision, market}: {revision: number; market: Market}) {
  const {names} = useUserNames(market, revision);
  return <datalist id="source-user-codes">{Object.entries(names ?? {}).map(([code,name]) =>
    <option key={code} value={code}>{name}</option>)}</datalist>;
}

type SavedRow = {index: number; name?: string};

function SampleTable({page, saved, remember}: {page: Page; saved?: SavedRow; remember: (row: SavedRow) => void}) {
  const [index, setIndex] = useState(saved?.index ?? 0);
  const row = page.rows[index];
  const [hour,setHour] = useState(0);
  const {names} = useUserNames(page.market, page.source.revision);
  const savedCode = saved && page.rows[saved.index]?.user_code;
  const name = (code: string) => names?.[code] || (code === savedCode && saved?.name) || code;
  const choose = (i: number) => {
    setIndex(i);
    if (matchMedia("(max-width: 800px)").matches) document.getElementById("source-hourly")?.focus();
  };
  if (!row) return <p className="notice" role="status">这一范围在所选截止时间没有可列出的户日。</p>;
  return <div className="source-bank-columns">
    <div className="source-ledger" role="region" aria-label="本页用户日记录" tabIndex={0}>
      <table><thead><tr><th>用电日期</th><th>企业 / 户号</th><th>资料状态</th></tr></thead><tbody>
        {page.rows.map((item, i) => <tr key={item.date + ":" + item.user_code} className={i === index ? "selected" : ""}>
          <td>{item.date}</td><td><button className="source-select" aria-pressed={i === index} onClick={() => choose(i)}>
            {name(item.user_code)}{name(item.user_code) !== item.user_code && <small>{item.user_code}</small>}</button></td>
          <td>{labels[item.status]}</td></tr>)}</tbody></table>
    </div>
    <section className="source-hourly" id="source-hourly" tabIndex={-1} aria-labelledby="source-hour-title">
      <h3 id="source-hour-title">{name(row.user_code)}</h3>
      <p>{row.date} · {row.user_code} · {labels[row.status]}{row.record_status ? "（原始 " + (row.source_record_status ?? row.record_status) + "）" : ""}</p>
      {row.scope_issue && <p className="notice">{row.scope_issue}</p>}
      <p>{page.processed ? "截止时样本" : "结算实绩"} · {page.source.unit ?? "单位待核"}{row.sample_changes?.length ? " · 已处理 "+row.sample_changes.length+" 段" : ""}</p>
      {page.processed && (row.record_status==="VALID" || row.record_status==="PARTIAL") && !row.scope_issue &&
        <div className="filters"><label>处理时段<select value={hour} onChange={e=>setHour(Number(e.target.value))}>
          {Array.from({length:24},(_,i)=><option key={i} value={i}>{intervalLabel(i)}</option>)}</select></label>
          <SampleEditor cell={{market:page.market,revision:page.source.revision,day:row.date,user_code:row.user_code,hour}}/></div>}
      <div className="source-intervals">
        {Array.from({length: 24}, (_, hour) => {
          const at = String(hour).padStart(2, "0") + ":00";
          const link = settlementLink(page.market, row.date, page.source.revision, row.user_code, hour);
          const canTrace = row.record_status !== null && row.status !== "scope_conflict" && row.status !== "missing";
          return <div key={hour}>{canTrace
            ? <a href={link} onClick={() => remember({index, name: name(row.user_code)})} aria-label={intervalLabel(hour) + " 结算来源"}>{at}</a> : <span>{at}</span>}
            <b>{mwh(row.values[hour] ?? null)}</b>{row.sample_changes?.some(c=>c.hour===hour) && <small>修正</small>}</div>;
        })}
      </div>
    </section></div>;
}
function QueryResults({path, portfolio = null, showNotices = true}: {
  path: string; portfolio?: string | null; showNotices?: boolean;
}) {
  const [bookmark] = useState(() => {
    const saved = history.state?.settlementSamples;
    return saved?.path === path ? saved as SavedRow & {cursors:string[]; version:string} : undefined;
  });
  const [cursors, setCursors] = useState<string[]>(bookmark?.cursors ?? []);
  const [copyStatus, setCopyStatus] = useState("");
  const cursor = cursors.at(-1);
  const address = new URL(path, location.origin);
  if (cursor) address.searchParams.set("cursor", cursor);
  if (bookmark) address.searchParams.set("expected_version",bookmark.version);
  const request = address.pathname + address.search;
  const query = useQuery<Page>(request);
  const result = query.data;
  if (result) address.searchParams.set("expected_version", result.sample_version);
  const absolute = result ? address.href : "";
  const resultNotices = result ? businessNotices({
    semantics: result.source,
    defaultNoticeKind: marketPresentation(result.market, result.portfolio || portfolio).noticeKind,
  }) : [];
  const changePage = (next: string[]) => {setCursors(next); setCopyStatus("");};
  function remember(row: SavedRow) {
    if (result) history.replaceState({...history.state, settlementSamples:{path,cursors,...row,version:result.sample_version}}, "");
  }
  async function copy() {
    try {
      await navigator.clipboard.writeText(absolute);
      setCopyStatus("已复制请求地址。");
    } catch {
      document.querySelector<HTMLInputElement>("#load-sample-request")?.select();
      setCopyStatus("已选中请求地址，可用系统复制快捷键。");
    }
  }
  return <>
    <details className="source-api"><summary>复制查询地址</summary>
      <label htmlFor="load-sample-request">样本接口地址</label>
      <div><input id="load-sample-request" type="text" value={absolute} readOnly onFocus={e => e.target.select()}/>
        <button className="btn" onClick={copy} disabled={!result}>复制地址</button></div>
      {copyStatus && <p role="status">{copyStatus}</p>}
    </details>
    {query.error ? <p role="alert" className="notice error">{query.error} <button onClick={query.retry}>重新读取</button>
      {cursor && <button onClick={() => changePage(cursors.slice(0,-1))}>返回上一页</button>}</p> :
      !result ? <p className="notice" role="status">正在读取用电样本…</p> : <section className="panel source-bank-result">
        {showNotices && <ReportNotices notices={resultNotices}/>}
        <div className="panel-head"><h2>户日样本</h2><span>结算修订 {result.source.revision} · 本页 {result.rows.length} 条</span></div>
        <div className="source-version"><strong>样本版本</strong><code>{result.sample_version}</code>
          <details><summary>结算快照与到件时间</summary><p>{result.source.snapshot_id} · {beijingInput(result.source.available_at).replace("T"," ")}（北京）</p></details></div>
        <SampleTable key={request} page={result} remember={remember}
          saved={bookmark && cursor === bookmark.cursors.at(-1) ? bookmark : undefined}/>
        <div className="pagination"><span>第 {cursors.length + 1} 页</span>
          <button disabled={!cursors.length} onClick={() => changePage(cursors.slice(0,-1))}>上一页</button>
          <button disabled={!result.next_cursor} onClick={() => result.next_cursor && changePage([...cursors,result.next_cursor])}>下一页</button></div>
      </section>}
  </>;
}

const qualityLabels = {original:"原值可用", corrected:"修正后可用", exceptions:"待处理"};
type Quality = keyof typeof qualityLabels;
type CoverageDay = {date:string} & Record<Quality,number>;
type Coverage = {days:CoverageDay[]; source:SampleSource; scope:Scope};

function LibraryResults({path, market, portfolio = null}: {path:string; market:Market; portfolio?:string|null}) {
  const query = useQuery<Coverage>(path+"&coverage=true");
  const [selected, setSelected] = useState("");
  const [filter, setFilter] = useState<Quality | "">("");
  const [exceptionsOnly, setExceptionsOnly] = useState(false);
  if (!query.data) return <QueryStatus loading="读取样本覆盖…" error={query.error} retry={query.retry}/>;
  const coverage = query.data;
  const days = [...coverage.days].reverse();
  const dates = exceptionsOnly ? days.filter(d=>d.exceptions>0) : days;
  const day = dates.find(d=>d.date===selected) ?? dates.find(d=>d.exceptions>0) ?? dates[0];
  const buckets = Object.keys(qualityLabels) as Quality[];
  const totals = (key:Quality) => days.reduce((sum,d)=>sum+d[key],0);
  const pendingDays = days.filter(d=>d.exceptions>0).length;
  const quality = filter || (day?.exceptions ? "exceptions" : day?.corrected ? "corrected" : "original");
  const detail = new URL(path,location.origin);
  if (day) {
    detail.searchParams.set("start_date",day.date);
    detail.searchParams.set("end_date",day.date);
    detail.searchParams.set("quality",quality);
  }
  const coverageNotices = businessNotices({
    semantics: coverage.source,
    defaultNoticeKind: marketPresentation(market, portfolio).noticeKind,
  });
  return <>
    <section className="panel library-coverage">
      <div className="panel-head"><h2>取样覆盖</h2><span>{coverage.days.length} 天 · 结算修订 {coverage.source.revision}</span></div>
      <ReportNotices notices={coverageNotices}/>
      <dl>{buckets.map(key=><div key={key}><dt>{qualityLabels[key]}</dt><dd>{totals(key).toLocaleString()} <small>户日</small></dd></div>)}</dl>
      <p>{coverage.scope==="observed" ? "仅统计到件户日，未到件见代理名单。" : "待处理含未到件和计量范围冲突。"}</p>
      <div className="library-pick">
        <label>查看用电日 <select value={day?.date ?? ""} disabled={!dates.length} onChange={e=>{setSelected(e.target.value);setFilter("");}}>
          {dates.map(d=><option key={d.date} value={d.date}>{d.date}　可用 {d.original+d.corrected} · 待处理 {d.exceptions}</option>)}</select></label>
        <label><input type="checkbox" checked={exceptionsOnly} onChange={e=>{setExceptionsOnly(e.target.checked);setFilter("");}}/> 仅看待处理日期（{pendingDays} 天）</label>
      </div>
      {day && <div className="library-categories" aria-label="户日分类">{buckets.map(key=><button key={key}
        aria-pressed={quality===key} onClick={()=>setFilter(key)}>{qualityLabels[key]}　{day[key]}</button>)}</div>}
    </section>
    {day && day[quality]>0 ? <QueryResults key={detail.href} path={detail.pathname+detail.search} portfolio={portfolio} showNotices={false}/> :
      <p className="notice" role="status">{day ? day.date+" 没有"+qualityLabels[quality]+"的户日。" : "此范围没有待处理日期。"}</p>}
  </>;
}

function Bank({market, initial, catalog, processed=false}: {market: Market; initial: Selection; catalog: Catalog; processed?:boolean}) {
  const [selection, setSelection] = useState(() => restoredSelection(initial));
  const [applied, setApplied] = useState(() => apiPath(selection,processed));
  const [generation, setGeneration] = useState(0);
  const [error, setError] = useState("");
  const update = (fields: Partial<Selection>) => setSelection({...selection,
    ...("cutoff" in fields && {exactCutoff:undefined,snapshot:undefined}),
    ...(["cutoff","scope","portfolio","rosterDate"].some(k=>k in fields) && {rosterVersion:undefined}), ...fields});
  const exactCutoff = selection.exactCutoff ?? selection.cutoff + "+08:00";
  const eligible = catalog.revisions.filter(r => r.available_at && Date.parse(r.available_at) <= Date.parse(exactCutoff));
  const latestEligible = eligible.length ? eligible.reduce((a,b) => a.revision>b.revision ? a:b) : null;
  function submit(event: FormEvent) {
    event.preventDefault();
    if (selection.end < selection.start) {setError("结束日期应在开始日期当天或之后。"); return;}
    setError("");
    const path = apiPath(selection,processed);
    const portfolio = selection.portfolio.trim();
    const switched = selection.scope === "roster" && portfolio !== currentPortfolio(market);
    const url = switched
      ? new URL(switchScope(new URLSearchParams(location.search), market, portfolio), location.href)
      : new URL(location.href);
    for (const key of ["user_code","roster_date","expected_snapshot","roster_version"]) url.searchParams.delete(key);
    new URL(path, url).searchParams.forEach((value,key) => {
      if (key !== "limit") url.searchParams.set(key,value);
    });
    if (history.state?.settlementSamples) {
      const {settlementSamples, ...state} = history.state;
      history.replaceState(state, "");
    }
    replacePageUrl(url);
    setApplied(path);
    setGeneration(v => v+1);
  }
  return <>
    <form onSubmit={submit} className="panel source-bank-form">
      <div className="field-row source-bank-fields">
        <ArchiveDatePicker label="样本日期" range value={{start:selection.start,end:selection.end}}
          onChange={({start,end})=>update({start,end})}/>
        <label>资料截止（北京时间）<input required type="datetime-local" step="1" value={selection.cutoff} onChange={e => update({cutoff:e.target.value})}/></label>
        <label>样本范围<select value={selection.scope} onChange={e => update({scope:e.target.value as Scope})}>
          <option value="observed">所有到件用户</option><option value="user">指定用户</option><option value="roster">指定日期的代理名单</option>
        </select></label>
        {selection.scope === "user" && <label>用户编号<input required list={latestEligible ? "source-user-codes" : undefined} value={selection.user} onChange={e => update({user:e.target.value})}/>
          {latestEligible && <UserChoices revision={latestEligible.revision} market={market}/>}</label>}
        {selection.scope === "roster" && <>
          <label>代理组标识<input required readOnly={processed && !!currentPortfolio(market)} value={selection.portfolio} onChange={e => update({portfolio:e.target.value})}/></label>
          <ArchiveDatePicker label="名单生效日" value={{start:selection.rosterDate,end:selection.rosterDate}}
            onChange={({start}) => update({rosterDate:start})}/></>}
        <button type="submit" className="btn primary">{processed ? "查询样本库" : "查询原始样本"}</button>
        {processed && <button type="button" className="btn" onClick={()=>update({cutoff:beijingInput(Date.now())})}>截止设为当前</button>}
      </div>{error && <p role="alert" className="notice error">{error}</p>}
    </form>{processed ? <LibraryResults key={generation} path={applied} market={market} portfolio={selection.portfolio.trim() || null}/> :
      <QueryResults key={generation} path={applied} portfolio={selection.portfolio.trim() || null}/>}
  </>;
}
export function ProcessedSamples({market}: {market:Market}) {
  const query=useQuery<Catalog>("/api/catalog?market="+market);
  return <main className="source-bank"><div className="workspace-head"><h1>预测样本库</h1></div>
    {query.data ? <SettlementSamples market={market} catalog={query.data} processed/> :
      <p className="notice">{query.error ?? "正在读取结算目录…"}</p>}</main>;
}

export function SettlementSamples({market, catalog, processed=false}: {market: Market; catalog: Catalog; processed?:boolean}) {
  const latest = catalog.revisions.filter(r => r.available_at && Date.parse(r.available_at) <= Date.now())
    .sort((a,b) => b.revision - a.revision)[0];
  const initial=latest && defaultSelection(market,latest);
  if (initial && processed) {
    initial.cutoff=beijingInput(Date.now());
    initial.end=catalog.latest_date && catalog.latest_date<initial.end ? catalog.latest_date : initial.end;
    initial.start=new Date(Date.parse(initial.end+"T00:00:00Z")-27*86400000).toISOString().slice(0,10);
    initial.scope="roster";
    initial.rosterDate=beijingInput(Date.now()+86400000).slice(0,10);
    if (!initial.portfolio) initial.scope="observed";
  }
  return initial ? <Bank market={market} initial={initial} processed={processed}
    catalog={catalog}/> : <p className="notice">尚无可用结算资料。</p>;
}
