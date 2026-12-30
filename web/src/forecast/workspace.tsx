import { QueryStatus } from "../shared/query-status";
import { useMemo, useRef, useState } from "react";
import { mirror, intervalLabel, mwh, useQuery, useUserNames, ApiError, send, shortId } from "../shared/api";
import { prettyDateTime } from "../shared/time";
import { forecastDraftModeLabel, forecastMethodName, labelMode, manualReferenceMethod, provinceWeatherMethod } from "./forecast-api";
import type { Adoption, Candidate, HistoryEntry, Customer, Draft, EditRequest, Header } from "./forecast-api";
import { ForecastWeights } from "./weather-selection";
import { segmentAt, referencePlanText } from "./reference-plan";
import { DeliveryRoster } from "./forecast-roster";
import { Confirm, Editor, Generate } from "./forecast-edit";
import { CustomerReview, initialReview, needsEstimate } from "./customer-review";
import type { ReviewSelection } from "./customer-review";
import { useCandidateCatalog, versionTitle } from "./candidate-catalog";
import { CandidateSamples } from "./samples";
import { reportLink, sampleLink, replacePageUrl, updatePageQuery, usePageQuery } from "../app/navigation";
import type { Market } from "../app/navigation";
import { UserIdentity } from "../shared/user-identity";
import { marketPresentation } from "../app/markets";
import { draftNotices } from "../app/report-notices";
import { ReportNotices } from "../app/report-notice-list";
import "./contributions.css";

function Profile({ draft, records, hour, select }: {draft:Draft; records:Header[]; hour:number;select:(v:number)=>void}) {
  const [previewHour, setPreviewHour] = useState<number | null>(null);
  const comparison=usePageQuery().get("compare_version") ?? "";
  const versions=records.filter(row=>row.delivery_date===draft.delivery_date);
  const options=versions.map((row,i)=>({row,number:versions.length-i})).filter(({row})=>
    row.market===draft.market && row.portfolio===draft.portfolio && row.candidate_id!==draft.candidate_id);
  const selected=options.find(({row})=>row.candidate_id===comparison);
  const query=useQuery<Candidate>(selected ? "/api/forecasts/"+encodeURIComponent(comparison) : null);
  const other=query.data;
  const reference=other && other.candidate_id===comparison && other.delivery_date===draft.delivery_date &&
    other.market===draft.market && other.portfolio===draft.portfolio && other.unit===draft.unit ? other : undefined;
  const baseline=new Map(reference?.hours.map(h=>[h.hour,h.observed_mwh]));
  const showSubtotal = draft.missing_cells > 0 && draft.users.some(user => user.shutdown);
  const decisionLabel = showSubtotal ? "分户调整后小计" : "拟采用量";
  const points=draft.hours.map(p=>({hour:p.hour, model:p.observed_mwh, missing:p.missing, prior:baseline.get(p.hour) ?? null, draft:showSubtotal ? p.user_mwh : p.adopted_mwh}));
  const amounts=points.flatMap(p=>[p.model,p.draft,p.prior].filter(v=>v!=null).map(Number));
  const max=Math.ceil(Math.max(1,...amounts)), min=Math.floor(Math.min(0,...amounts));
  const pct=(value:string)=>100*(Number(value)-min)/(max-min);
  const line=points.map((point,index)=>point.prior===null ? "" :
    (index===0 || points[index-1].prior===null ? "M" : "L")+(index+.5)+" "+(100-pct(point.prior))).join(" ");
  const reading=points.find(p=>p.hour===(previewHour ?? hour))!;
  return <section className="panel curve-panel"><div className="panel-head"><h2>组合分时电量 <small>MWh</small></h2>
      {!!options.length && <label>对照版本<select value={selected ? comparison : ""} title={selected && versionTitle(selected.row,selected.number)} onChange={e=>updatePageQuery({compare_version:e.target.value})}>
        <option value="">无对照</option>
        {options.map(({row,number})=><option key={row.candidate_id} value={row.candidate_id}>{versionTitle(row,number)}</option>)}
      </select></label>}</div>
    {selected && !other && <QueryStatus {...query} loading="正在读取对照版本…"/>}
    {other && !reference && <p className="notice error" role="alert">对照版本的日期、范围或单位不匹配。</p>}
    <div className="curve-legend"><i/>模型已覆盖小计 <i/>{decisionLabel}
      {reference && <><i className="prior-key"/>第 {selected?.number} 版模型小计</>}</div>
    {reference && <div className="version-basis">模型覆盖　当前 {draft.coverage.covered} / {draft.coverage.members} 户　对照 {reference.coverage.covered} / {reference.coverage.members} 户
      {reference.roster_version!==draft.roster_version || reference.scope!==draft.scope ?
        <strong>名单版本或范围不同，按各版统计</strong> : "　同一名单版本"}</div>}
    <div className="curve-plot"><div className="axis"><span>{max}</span><span>{(max+min)/2}</span><span>{min}</span></div>
      <div className="curve-grid" style={{gridTemplateColumns:`repeat(${points.length}, minmax(0, 1fr))`}}>
        {points.map((p,i)=><button type="button" key={p.hour} className="curve-slot" aria-pressed={p.hour===hour}
          aria-label={`${intervalLabel(p.hour)}，模型已覆盖小计 ${mwh(p.model)} MWh${reference?"，对照 "+mwh(p.prior)+" MWh":""}`} onClick={()=>select(p.hour)}
          onPointerEnter={e=>{if (e.pointerType === "mouse") setPreviewHour(p.hour);}}
          onPointerLeave={()=>setPreviewHour(null)} onFocus={()=>setPreviewHour(p.hour)} onBlur={()=>setPreviewHour(null)}
          tabIndex={p.hour===hour?0:-1}
          onKeyDown={e=>{const index=({ArrowLeft:i-1,ArrowRight:i+1,Home:0,End:points.length-1})[e.key]; if(index===undefined)return;
            e.preventDefault();const next=Math.max(0,Math.min(points.length-1,index)); select(points[next].hour);
            e.currentTarget.parentElement?.querySelectorAll("button")[next]?.focus();}}>
          {p.model!==null && <span className="model-stick" style={{bottom:`${Math.min(pct(p.model),pct("0"))}%`,height:`${Math.abs(pct(p.model)-pct("0"))}%`}}/>}
          {p.draft!==null && <span className="decision-tick" style={{bottom:`${pct(p.draft)}%`}}/>}
          <span className="x-tick">{String(p.hour).padStart(2,"0")}</span>
          {reference && p.prior!==null && <span className="prior-dot" style={{bottom:pct(p.prior)+"%"}}/>}
        </button>)}
        {reference && <svg className="version-line" viewBox={"0 0 "+points.length+" 100"} preserveAspectRatio="none" aria-hidden="true">
          <path d={line} fill="none" stroke="currentColor" strokeWidth="1.8" vectorEffect="non-scaling-stroke"/>
        </svg>}
      </div></div>
    <div className="selected-reading"><label>时段 <select value={hour} onChange={e=>{setPreviewHour(null);select(+e.target.value);}}>{points.map(p=><option key={p.hour} value={p.hour}>{intervalLabel(p.hour)}</option>)}</select></label>
      {reading.hour !== hour && <span className="preview-label">预览 {intervalLabel(reading.hour)}</span>}
      <span>预测小计 <b>{mwh(reading.model)}</b></span>{reference && <span className="prior-reading">对照小计 <b>{mwh(reading.prior)}</b></span>}
      {reading.missing>0 && <span>待补 {reading.missing} 户</span>}
      <span>{decisionLabel} <b>{mwh(reading.draft)}</b></span></div>
  </section>;
}

function Contributors({ users, names, hour, choose }: {
  users: Customer[]; names?: Record<string, string>; hour: number; choose: (code: string) => void;
}) {
  const leaders = users.slice(0, 3).filter(user => user.final[hour] !== null);
  const largest=Math.max(...leaders.map(u=>Math.abs(Number(u.final[hour]))));
  return <>
    <div className="panel-head"><h2>本段贡献户</h2><span>{intervalLabel(hour)} · MWh</span></div>
    {leaders.length ? <ul className="period-leaders" aria-label="按本段当前贡献降序排列的前三户">
      {leaders.map(user => <li key={user.user_code}><button type="button" onClick={()=>choose(user.user_code)}>
        <span className="leader-name"><UserIdentity code={user.user_code} name={names?.[user.user_code]}/></span>
        <b>{mwh(user.final[hour])}<i aria-hidden="true" style={{width:100*Math.abs(Number(user.final[hour]))/(largest || 1)+"%"}}/></b></button></li>)}
    </ul> : <p className="period-leaders-empty">本段暂无有值的用户。</p>}
  </>;
}

type WorkflowHistory = {adoptions:HistoryEntry[]; generations:{request_id:string; actor:string|null; created_at:string}[]};

function Desk({ draft, records, workflow, refresh, replace }: {
  records:Header[];
  draft:Draft; workflow:WorkflowHistory;refresh:()=>void;replace:(d:Draft)=>void;
}) {
  const candidate = draft;
  const history = workflow.adoptions;
  const [savingShutdown,setSavingShutdown]=useState(false), [workError,setWorkError]=useState("");
  const stopped = useMemo(()=>new Set(draft.users.filter(u=>u.shutdown).map(u=>u.user_code)),[draft.users]);
  const page=usePageQuery();
  const stage=page.get("stage");
  const tab=stage==="inputs" || stage==="adopt" || stage==="review" ? stage : "work";
  const setTab=(next:string)=>updatePageQuery({stage:next==="work" ? "" : next});
  const rawHour=Number(page.get("hour"));
  const hour=Number.isInteger(rawHour) && rawHour>=0 && rawHour<24 ? rawHour : 0;
  const setHour=(next:number)=>updatePageQuery({hour:String(next)});
  const [selection, setSelection] = useState<ReviewSelection>({...initialReview, code: page.get("user") ?? ""});
  const [actor,setActor]=useState(draft.mode==="trial"?"试算交易员":"");
  const [groupEdit,setGroupEdit]=useState(false),[message,setMessage]=useState("");
  const {names: userNames} = useUserNames(candidate.market, candidate.settlement_revision);
  const previousRequest=useRef({body:"",id:""});
  const modeLabel=labelMode(draft.mode);
  const firstGap=draft.users.find(u=>u.estimate_allowed && needsEstimate(u)) ?? draft.users.find(needsEstimate);
  const weatherGap = candidate.method === provinceWeatherMethod && !candidate.shared_reference_dates?.length;
  const trialLabel = forecastDraftModeLabel(draft);
  const rankedUsers=useMemo(()=>[...draft.users].sort((a,b)=>
    Number(b.final[hour]??-Infinity)-Number(a.final[hour]??-Infinity)||a.user_code.localeCompare(b.user_code)),[draft.users,hour]);
  const selectedPeriod=draft.hours.find(p=>p.hour===hour)!;
  function reopenReferences() {
    const url=new URL(location.href);
    url.searchParams.set("candidate",candidate.candidate_id);
    url.searchParams.set("action","reference-days");
    url.searchParams.delete("reference_date");
    for (const day of candidate.shared_reference_dates ?? candidate.params.reference_dates ?? []) url.searchParams.append("reference_date",day);
    replacePageUrl(url);
  }
  function showGap() {
    if (!firstGap) return;
    const gapHour = firstGap.final.findIndex(value => value === null);
    const dates = segmentAt(firstGap.reference_segments, gapHour)?.reference_dates ?? firstGap.reference_dates;
    setSelection({...initialReview, scope:"gaps", code:firstGap.user_code,
      action:firstGap.estimate_allowed ? (dates.length ? "reference" : "complete") : null});
    updatePageQuery({stage:"", hour:String(gapHour)});
    if (!firstGap.estimate_allowed) requestAnimationFrame(() => document.getElementById("customer-evidence")?.scrollIntoView({block:"center"}));
  }
  const base="/api/workbench/"+encodeURIComponent(candidate.candidate_id);
  async function mutate<T>(suffix:string, body:object) {
    setWorkError("");
    const signature=JSON.stringify([candidate.candidate_id,suffix,body]);
    if(previousRequest.current.body!==signature) previousRequest.current={body:signature,id:crypto.randomUUID()};
    try {
      const result=await send<T>(base+"/"+suffix,{...body,request_id:previousRequest.current.id});
      previousRequest.current={body:"",id:""};return result;
    } catch(e) {
      if (e instanceof ApiError && e.status === 409) {
        const notice = e.message + "。请核对最新版本后重新提交。";
        if (selection.action === "day") {
          setSelection(prev => ({...prev, action:null}));
          setWorkError(notice);
        }
        refresh();
        throw new Error(notice);
      }
      throw e;
    }
  }
  async function save(req:EditRequest) {
    const updated=await mutate<Draft>("edits",{expected_revision:draft.revision,...req});
    replace(updated);setMessage(`已保存 ${req.items.length} 个时段，当前调整修订 ${updated.revision}。`);
    if (!updated.missing_cells) setSelection(prev => prev.scope === "gaps" ? {...prev, scope:"all"} : prev);
  }
  async function toggleShutdown(code:string) {
    if (savingShutdown) return;
    setSavingShutdown(true); setWorkError("");
    const stop = !stopped.has(code);
    try {
      const updated = await mutate<Draft>("shutdowns", {expected_revision:draft.revision, actor:actor.trim() || "交易员",
        user_codes:[code], stopped:stop});
      replace(updated);
      setMessage(code + " · " + candidate.delivery_date + (stop ? " 已按停产计为全天 0 MWh。" : " 已恢复剔除前的预测。"));
      if (!updated.missing_cells) setSelection(prev => prev.scope === "gaps" ? {...prev, scope:"all"} : prev);
    } catch (e) { setWorkError(e instanceof Error ? e.message : "停产标记保存失败，请重试。"); }
    finally { setSavingShutdown(false); }
  }
  async function confirm(name:string) {
    const address=location.href;
    const result=await mutate<Adoption>("confirm",{expected_revision:draft.revision,expected_current:draft.current_adoption_id,actor:name});
    if (location.href===address) location.assign(reportLink("forecast",new URLSearchParams({candidate:candidate.candidate_id,adoption_id:result.adoption_id}),candidate.market));
  }
  const blocker=draft.confirmation_issues?.[0];
  const canAdopt=!mirror && !blocker && !!draft.users.length && !draft.missing_cells && draft.total_mwh!==null;
  const adoptedDraft=history.find(h=>h.adoption_id===draft.current_adoption_id && h.candidate_id===candidate.candidate_id &&
    h.revision===draft.revision && h.mode===draft.mode);
  const assessmentNotices=draftNotices({
    mode:draft.mode, semantics:draft.input,
    trialReasons:draft.trial_reasons, confirmationIssues:draft.confirmation_issues,
    defaultNoticeKind:marketPresentation(candidate.market, candidate.portfolio).noticeKind,
  });
  const inlineConfirm=tab==="adopt" && canAdopt && !adoptedDraft;
  return <>
    <div className="context-strip"><span className={draft.mode==="trial"?"trial-tag":"official-tag"}>{trialLabel}</span>
      <span>资料截止 {prettyDateTime(candidate.cutoff)}（北京时间）</span>
      {!inlineConfirm && <ReportNotices notices={assessmentNotices} className="batch"
        details={{summary:blocker ? "采用受限" : "试算依据", open:tab==="adopt"}}/>}
    </div>
    <nav className="forecast-stages" aria-label="日前预测流程">
      {([["inputs","选样与名单"],["work","核查与调整"],["adopt","采用与日报"],["review","操作记录"]] as const).map(([key,title])=>
        <button key={key} type="button" aria-current={tab===key ? "page" : undefined} onClick={()=>setTab(key)}>{title}</button>)}
    </nav>
    {message && <p className="receipt" role="status">{message}</p>}
    {workError && <p className="notice error" role="alert">{workError}</p>}
    {tab==="inputs" ? <section className="panel desk-inputs"><div className="panel-head"><h2>本版预测依据</h2>
      <a href={sampleLink(candidate,hour)}>{candidate.method===manualReferenceMethod ? "核对参考日实绩" : candidate.method===provinceWeatherMethod ? "核对省级天气选样" : "样本与计算依据"}</a></div><div className="profile-pad">
    {candidate.method === provinceWeatherMethod && <div className="context-strip">
      <b>全组共用参考日</b><span>{candidate.shared_reference_dates?.join("、") || candidate.weather_selection?.reason || "未选出参考日"}</span>
      </div>}
    {candidate.method === manualReferenceMethod && <div className="context-strip">
      <b>{candidate.params.reference_segments ? "人工分段参考日" : "人工选择的共用参考日"}</b>
      <span>{candidate.params.reference_segments ? referencePlanText(candidate.params.reference_segments) : candidate.shared_reference_dates?.join("、")}</span>
      {candidate.params.reference_basis && <span>选日备注 · {candidate.params.reference_basis}</span>}
      </div>}
    {candidate.roster_reconciliation && <DeliveryRoster preview={candidate.roster_reconciliation} segmented={!!candidate.params.reference_segments}
      stopped={stopped} busy={mirror || savingShutdown} onToggle={toggleShutdown}/>}
    {draft.reference_weather && <ForecastWeights evidence={draft.reference_weather}/>}
      <p className="desk-source">结算修订 {candidate.settlement_revision} · {candidate.calendar_basis || forecastMethodName(candidate.method)}</p>
      <div className="row-actions"><button className="btn primary" onClick={()=>setTab("work")}>核查分时预测</button>
        {candidate.scope==="roster" && candidate.method===manualReferenceMethod &&
          <button className="btn" disabled={mirror} onClick={reopenReferences}>修改参考日并生成新版</button>}</div></div></section> :
    tab==="adopt" ? <section className="panel adoption-check"><div className="panel-head"><h2>采用核对</h2>
      <span>{candidate.delivery_date} · 调整修订 {draft.revision}</span></div>
      {adoptedDraft ? <div className="adopted-receipt"><b>本修订已{modeLabel}采用</b>
        <span>{adoptedDraft.actor} · {prettyDateTime(adoptedDraft.confirmed_at,true)} · {mwh(adoptedDraft.total_mwh)} MWh</span>
        {(["forecast","review"] as const).map(kind=><a key={kind} className="btn" href={reportLink(kind,
          new URLSearchParams({candidate:candidate.candidate_id,adoption_id:adoptedDraft.adoption_id}),candidate.market)}>{kind==="forecast" ? "打开预测日报" : "打开复盘日报"}</a>)}</div>
      : canAdopt ? <Confirm key={draft.revision} candidate={candidate} draft={draft} actor={actor} setActor={setActor}
          close={()=>setTab("work")} confirm={confirm} notices={assessmentNotices}/> : <div className="adopted-receipt">
          <b>{draft.missing_cells ? `还有 ${draft.missing_cells} 个户段待核对` : blocker ?? "本版暂无可采用日电量"}</b>
          <button className="btn" onClick={firstGap ? showGap : ()=>setTab("inputs")}>{firstGap ? "处理首个缺口" : "核对预测范围"}</button></div>}
    </section> : tab==="review" ? <section className="panel adoption-history"><div className="panel-head"><h2>预测操作记录</h2>
      <a href={reportLink("review",new URLSearchParams({candidate:candidate.candidate_id,version:"candidate"}),candidate.market)}>查看候选试算复盘</a></div>
      <div className="profile-pad"><h3>本候选生成与调整</h3>
        <ul>{workflow.generations.length ? workflow.generations.map(g=><li key={g.request_id}>
          {prettyDateTime(g.created_at,true)} · {g.actor ?? "操作人未登记"} · 生成候选</li>) :
          <li>{prettyDateTime(candidate.generated_at,true)} · 旧版候选首次生成，操作人未登记</li>}
          {draft.adjustments.map(a=><li key={a.revision}><details><summary>修订 {a.revision} · {a.actor} · {a.reason}</summary>
            <p>{prettyDateTime(a.edited_at,true)} · {a.source}</p>{a.shutdown && <p>{a.shutdown.user_codes.join("、")}</p>}
            <ul>{a.items.map((item,i)=><li key={i}>{item.user_code ?? "组合"} · {intervalLabel(item.hour)} ·
              {({estimate:"人工补估",user_target:"目标电量",group_delta:"未分摊增减量"})[item.kind]} {mwh(item.value)} MWh</li>)}</ul>
          </details></li>)}</ul><h3>本组合交付日采用记录</h3></div>
      {history.length ? <div className="scroll-table"><table><thead><tr><th>确认时间（北京）</th><th>采用版本</th><th>确认人</th><th>日电量 MWh</th><th>日报</th></tr></thead>
        <tbody>{history.map(h => {
          const ids = new URLSearchParams({candidate:h.candidate_id, adoption_id:h.adoption_id});
          return <tr key={h.adoption_id}><td>{prettyDateTime(h.confirmed_at)}</td><td>{h.is_current ? "当前" : "历史"}{labelMode(h.mode)} · {shortId(h.adoption_id)}</td>
            <td>{h.actor}</td><td>{mwh(h.total_mwh)}</td><td><a href={reportLink("forecast",ids,candidate.market)}>预测</a> · <a href={reportLink("review",ids,candidate.market)}>复盘</a></td></tr>;
        })}</tbody></table></div> : <p className="notice">本交付日与代理组尚无采用记录。</p>}
      </section> : <>
    <section className="forecast-stats" aria-label="预测覆盖">
      <div><span>模型预测小计 <small>MWh</small></span><strong>{mwh(candidate.observed_mwh)}</strong></div>
      <div><span>模型覆盖 / {candidate.scope === "roster" ? "交付日名单" : "历史样本用户"}</span><strong>{candidate.coverage.covered} <em>/ {candidate.coverage.members} 户</em></strong></div>
      <div><span>待补户段</span><strong className={draft.missing_cells?"amber-number":""}>{draft.missing_cells}</strong></div>
      <div><span>拟采用日电量 <small>MWh</small></span><strong title={draft.total_mwh===null ? "尚有缺口" : undefined}>{mwh(draft.total_mwh)}</strong></div>
    </section>
      <div className={!adoptedDraft && !canAdopt ? "action-line needs" : "action-line ready"}><div>
        <b>{!draft.users.length ? "冻结范围内没有可预测用户" : draft.missing_cells?"核对缺口用户":adoptedDraft ? "当前修订已"+modeLabel+"采用" : blocker ?? "分时曲线已齐，可核对采用"}</b>
        <p>{weatherGap ? "气象选样资料不足" : !draft.users.length ? "核对预测范围和资料截止时间" :
          draft.missing_cells ? (firstGap?.gap || "待补估依据") : `调整修订 ${draft.revision} · 停产 ${stopped.size} 户`}</p></div>
        {weatherGap && (draft.missing_cells > 0 || !draft.users.length) ? <a className="btn primary" href={sampleLink(candidate, hour)}>查看选样资料缺口</a> :
          draft.missing_cells ? <button className="btn primary" onClick={showGap}>{firstGap?.estimate_allowed ? "查看补估依据" : "核对计量范围"}</button> :
          <button className="btn primary" disabled={!canAdopt && !adoptedDraft} onClick={()=>setTab("adopt")}>{adoptedDraft ? "查看采用与日报" : "核对并"+modeLabel+"采用"}</button>}</div>
      <div className="work-columns"><Profile draft={draft} records={records} hour={hour} select={setHour}/>
        <section className="panel side-panel">
          <Contributors users={rankedUsers} names={userNames} hour={hour} choose={code=>{
            setSelection({...initialReview, code});
            requestAnimationFrame(()=>{
              const evidence = document.getElementById("customer-evidence");
              evidence?.focus({preventScroll:true});
              evidence?.scrollIntoView({block:"center"});
            });
          }}/>
          <div className="period-actions"><details><summary>本段调整明细</summary>
            <dl className="period-values"><dt>分户调整后小计</dt><dd>{mwh(selectedPeriod.user_mwh)} MWh</dd>
            <dt>未分摊组合调整</dt><dd>{mwh(selectedPeriod.group_delta_mwh)} MWh</dd><dt>该段拟采用量</dt><dd>{mwh(selectedPeriod.adopted_mwh)} MWh</dd></dl>
          </details><button className="btn" disabled={mirror} onClick={()=>setGroupEdit(true)}>调整组合增减量</button></div>
          <details className="batch-meta"><summary>版本与资料依据</summary><dl>
            <dt>候选号</dt><dd>{candidate.candidate_id}</dd><dt>冻结名单号</dt><dd>{candidate.roster_version}</dd>
            <dt>输入资料</dt><dd>结算修订 {candidate.settlement_revision} · MWh</dd>
            <dt>预测方法</dt><dd>{forecastMethodName(candidate.method)}</dd>
            <dt>参考日口径</dt><dd>{candidate.calendar_basis}</dd>
            <dt>生成时间</dt><dd>{prettyDateTime(candidate.generated_at)}（北京时间）</dd></dl></details>
        </section></div>
      <CustomerReview draft={draft} rankedUsers={rankedUsers} endpoint={base} names={userNames ?? draft.roster_reconciliation?.names}
        selection={selection} setSelection={setSelection} hour={hour} setHour={setHour}
        actor={actor} setActor={setActor} save={save} toggleShutdown={toggleShutdown} busyShutdown={mirror || savingShutdown}/>
    </>}
    {groupEdit && <Editor candidateId={candidate.candidate_id} customer={undefined} hour={hour} mode="group_delta"
      draft={draft} actor={actor} setActor={setActor} save={save} close={()=>setGroupEdit(false)}/>}
  </>;
}

function CandidateDesk({id,records}: {id:string;records:Header[]}) {
  const query=useQuery<Draft & {workflow:WorkflowHistory}>("/api/workbench/"+encodeURIComponent(id)+"?view=workflow");
  if (!query.data) return <QueryStatus retryLabel="重试" error={query.error} retry={query.retry}/>;
  const workflow=query.data.workflow;
  return <Desk draft={query.data} records={records} workflow={workflow} refresh={query.refresh}
    replace={draft=>query.replace({...draft,workflow})}/>;
}
export function ForecastWorkbench({market, view = "forecast"}: {market: Market; view?: "forecast" | "samples"}) {
  const params = usePageQuery();
  const {result, selectedHeader, pinned, active, portfolio, picker, status, selectCandidate, retry} = useCandidateCatalog(market, view);
  const generate=view==="forecast" && ["generate","reference-days"].includes(params.get("action") ?? "");
  function closeGenerator() {
    const url=new URL(location.href);
    if (url.searchParams.has("action")) {
      url.searchParams.delete("action");
      url.searchParams.delete("reference_date");
      url.searchParams.delete("reference_snapshot");
      replacePageUrl(url);
    }
  }
  return <main className="forecast-workspace day-desk"><div className="workspace-head"><h1>{view==="samples"?"预测选样记录":"日前负荷预测"}</h1>
    {!mirror && view==="forecast" && <button className="btn" onClick={()=>updatePageQuery({action:"generate"})}>手选参考日生成预测</button>}</div>
    {picker && <div className="head-actions forecast-record-actions">{picker}</div>}
    {!result || status ? status :
      view==="samples" ? <CandidateSamples key={active} id={active}/> : <CandidateDesk key={active} id={active} records={result.candidates}/>}
    {!mirror && generate && (!pinned || selectedHeader) && <Generate initialCandidate={params.get("action")==="reference-days" ? selectedHeader : undefined} initialMarket={market} initialPortfolio={portfolio}
      referenceSnapshot={params.get("reference_snapshot")}
      initialReferenceDates={selectedHeader && params.get("action")==="reference-days" ? (params.has("reference_date") ? params.getAll("reference_date") : selectedHeader.reference_dates ?? []) : undefined}
      close={closeGenerator} generated={(id,nextMarket,nextPortfolio)=>{
        if (nextMarket===market && nextPortfolio===portfolio) retry();
        selectCandidate(id,nextMarket,nextPortfolio);
      }}/>}
    </main>;
}
