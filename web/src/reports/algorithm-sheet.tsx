import { useEffect, useState } from "react";
import { clock, mwh, useQuery } from "../shared/api";
import { ArchiveDatePicker } from "../shared/archive-date-picker";
import { currentPortfolio, marketLink, pinnedReportUrl, replacePageUrl, reportLink, traderReportPreference,
  usePageQuery, type Market, type ReportKind } from "../app/navigation";
import { marketPresentation } from "../app/markets";
import { canonicalAlgorithmFields, traderReportContext, type AlgorithmReportIntent } from "../app/report-entry";
import { weatherEligibility } from "../app/weather-eligibility";
import { algorithmReportStateLabel } from "../app/report-notices";
import { alternateMethodId, isMainSchemeReport, type Batch, type Method, type NormalizedCatalog, type RawBatchResponse } from "../forward/catalog";
import { selectBatch, type Selection, type SelectionIntent } from "../forward/selection";
import { QueryStatus } from "../shared/query-status";
import { ReportNote, type ReportNoteModel } from "./report-note";
import { DailySheet, deviationTone, HourlyLedger, ReportChart, signedMwh, useLedgerCursor, type Series } from "./report-sheet";
import { DeviationLegend, errorRate, HourlyDeviationCells, signedRate, type Band, type ReviewWeather } from "./review-sheet";
import { WeatherTable } from "./report-weather";
import { prettyDateTime } from "../shared/time";

type Settlement = {
  users:number; total_forecast_mwh:string; total_actual_mwh:string; total_error_mwh:string;
  total_error_rate_pct:string|null; wape_pct:string|null;
  hours:{predicted_mwh:string;actual_mwh:string;error_mwh:string}[];
  rates:(string|null)[]; bands:(Band|null)[];
};
type Report = {
  ml_zero?:{applied:number;fallback:string|null;bands:Record<string,{users:number;samples:number;continued:number}>}|null;
  algorithm_id:string; method:string; month_absent?:number|null; recent_zero?:number|null; roster_rule?:string|null; zeroed:number|null; report_type:ReportKind; name:string; method_version:string|null;
  market:Market; portfolio:string; delivery_date:string; frozen_at:string; cutoff:string; input_revision:number;
  through:string; common:number; roster:number; coverage:number; branch:string|null; status:string;
  settlement_revision:number|null; settled:Settlement|null; forecast:string[]; total_mwh:string;
  peers:Record<string,{name:string; hours:string[]; total_mwh:string}>;
  weather:ReviewWeather; note:string|null; note_model:ReportNoteModel;
  source?:string|null;
};
type Scope = {market:Market;kind:ReportKind};
export type CatalogQuery = {data?:RawBatchResponse;error?:string;retry:()=>void};

export function ReportSource({market,kind,day,algorithm=false,portfolio}:Scope & {day?:string;algorithm?:boolean;portfolio?:string}) {
  const fields={view:"reports",report:kind};
  const scopePortfolio=portfolio ?? currentPortfolio(market);
  const weatherBasis=weatherEligibility({
    support:marketPresentation(market,scopePortfolio).publicWeatherWeight,
    requested:new URLSearchParams(location.search).get("weather_basis"), kind,
  }).linkBasis;
  const weather:Record<string,string>=weatherBasis ? {weather_basis:weatherBasis} : {};
  // Returning to the trader restores the last located trader target for this
  // report kind, falling back to the legacy shared target when migrating.
  const previous=algorithm && traderReportPreference(market, scopePortfolio, kind);
  const traderUrl=previous?reportLink(kind,new URLSearchParams(previous),market):marketLink(market,fields);
  return <nav className="report-source" aria-label="预测来源">
    <a aria-current={!algorithm?"page":undefined} href={algorithm?traderUrl:location.href}>交易员</a>
    <a aria-current={algorithm?"page":undefined} href={algorithm?location.href:marketLink(market,{...fields,algorithm:"latest",...weather,...(day&&{delivery_date:day})})}>算法预测</a>
  </nav>;
}

// A method fallback is only known while choosing the next day/batch. Carry the
// explanation across the navigation without putting presentation state in the
// canonical report URL.
function fallbackNoticeKey(market:string,kind:ReportKind,portfolio:string,algorithm:string) {
  return "workbench.report.notice." + JSON.stringify([market,kind,portfolio,algorithm]);
}

export function AlgorithmReports({market,kind,portfolio,intent,catalog,normalized,preferredWeather}:Scope & {
  portfolio:string;intent:AlgorithmReportIntent;catalog:CatalogQuery;normalized:NormalizedCatalog|null;
  preferredWeather?:string|null;
}) {
  const params=usePageQuery();
  const selectionIntent:SelectionIntent=intent.kind==="id"
    ? {kind:"id",id:intent.id,day:intent.day}
    : {kind:"latest",day:intent.day,source:intent.source};
  const selection=normalized?selectBatch(normalized,selectionIntent):null;
  const batch=selection?.batch??null;
  const method=selection?.method??null;
  const active=selection?.algorithmId??null;
  const requestedWeather=preferredWeather ?? params.get("weather_basis");
  const weather=weatherEligibility({
    support:marketPresentation(market,portfolio).publicWeatherWeight,
    requested:requestedWeather, kind, reviewFocus:true,
  }).requestBasis;
  const link=(algorithm:string,day?:string|null,extra:Record<string,string>={})=>marketLink(market,{
    ...canonicalAlgorithmFields({kind,market,portfolio,algorithmId:algorithm,day,weatherBasis:weather}),...extra});
  const [dayNotice,setDayNotice]=useState<{selection:Selection;day:string}|null>(null);
  const [fallbackNotice,setFallbackNotice]=useState<string|null>(null);
  const batchKey=batch?.key??null;
  useEffect(()=>{setDayNotice(null)},[batchKey]);
  useEffect(()=>{
    if(!selection||selection.status!=="ok"||!selection.algorithmId)return;
    // Normalize legacy v4 / latest links only after the catalog selected the
    // concrete batch. The canonical ID is stable, so refresh does not loop.
    const target=new URL(link(selection.algorithmId,selection.batch!.day),location.origin);
    // Weather normalization may remove an unsupported override, but page-only
    // reference-day / drill-down context remains valid for the selected report.
    for(const [key,value] of Object.entries(traderReportContext(params))) target.searchParams.set(key,value);
    replacePageUrl(target);
  },[selection?.algorithmId,selection?.status,batchKey,market,kind,portfolio,weather]);
  useEffect(()=>{
    if(!selection||selection.status!=="ok"||!selection.algorithmId)return;
    let saved:string|null=null;
    try {
      const key=fallbackNoticeKey(market,kind,portfolio,selection.algorithmId);
      saved=sessionStorage.getItem(key);
      if(saved)sessionStorage.removeItem(key);
    } catch { /* Notice only. */ }
    if(saved)setFallbackNotice(saved);
  },[selection?.algorithmId,selection?.status,market,kind,portfolio]);
  const query=new URLSearchParams({algorithm_id:active??""});
  if(weather) query.set("weather_basis",weather);
  const url="/api/reports/"+kind+"?"+query;
  const sheet=useQuery<Report>(batch&&active?url:null);
  const forward=marketLink(market,{view:"benchmarks",comparison:"forward",portfolio});
  const source=<ReportSource kind={kind} market={market} portfolio={portfolio} algorithm day={batch?.day}/>;
  if(!catalog.data||!normalized||!selection) return <><div className="report-filters">{source}</div>
    <QueryStatus error={catalog.error} retry={catalog.retry} loading="正在读取算法留样…"/></>;
  if(selection.status!=="ok"||!batch||!active){
    const status=selection.status;
    const other=intent.day&&status==="source-missing"?link("latest",intent.day):null;
    return <><div className="report-filters">{source}</div>
      <p role="status" className="notice">{selection.reason.text}
        {other&&<> <a href={other}>查看当天另一来源</a></>}
        {status!=="empty-catalog"&&<> <a href={link("latest")}>查看最新批次</a></>}
        {status==="empty-catalog"&&<> <a href={forward}>查看前瞻验证</a></>}
      </p></>;
  }
  const batches=normalized.batches;
  const dayBatches=batches.filter(b=>b.day===batch.day);
  const go=(algorithm:string,day=batch.day)=>location.assign(link(algorithm,day));
  function rememberFallback(next:Selection) {
    if(!next.algorithmId||!next.reason.methodFallback)return;
    try { sessionStorage.setItem(fallbackNoticeKey(market,kind,portfolio,next.algorithmId),next.reason.text); } catch { /* Notice only. */ }
  }
  const changeDay=(start:string)=>{
    const next=selectBatch(normalized,{kind:"day",day:start,source:batch.source,method:method?.key??null});
    if(next.status==="ok"&&next.algorithmId){ rememberFallback(next); go(next.algorithmId,next.batch!.day); }
    else setDayNotice({selection:next,day:start});
  };
  const changeBatch=(key:string)=>{
    const next=selectBatch(normalized,{kind:"batch",batchKey:key,method:method?.key??null});
    if(next.status==="ok"&&next.algorithmId){ rememberFallback(next); go(next.algorithmId,next.batch!.day); }
    else setDayNotice({selection:next,day:batch.day});
  };
  const options:Method[]=[];
  const seenIds=new Set<string>();
  for(const m of batch.methods){
    if(!m.selectable||seenIds.has(m.algorithmId))continue;
    seenIds.add(m.algorithmId);
    options.push(m);
  }
  const highlighted=selection.highlightId??active;
  return <>
    <div className="report-filters algorithm-filters">
      {source}
      <ArchiveDatePicker label="交付日" dates={[...new Set(batches.map(b=>b.day))]} value={{start:batch.day,end:batch.day}} placeholder="选择交付日"
        onChange={({start})=>changeDay(start)}/>
      <label>批次<select value={batch.key} onChange={e=>changeBatch(e.target.value)}>
        {dayBatches.map(b=><option key={b.key} value={b.key}>{b.label} · {prettyDateTime(b.cutoff??"")}</option>)}
      </select></label>
      {options.length>1&&<label>算法<select value={highlighted} onChange={e=>go(e.target.value)}>
        {options.map(m=><option key={m.algorithmId} value={m.algorithmId}>{m.name}</option>)}
      </select></label>}
      <a className="btn" href={forward}>前瞻验证</a>
    </div>
    {fallbackNotice&&<p role="status" className="notice">{fallbackNotice}</p>}
    {dayNotice&&<div className="report-filters" role="status">{dayNotice.selection.reason.text}
      {dayNotice.selection.status==="source-missing"&&<> <a href={link("latest",dayNotice.day)}>查看当天另一来源</a></>}</div>}
    {sheet.data?!matchesSelectedReport(sheet.data,{market,kind,portfolio,batch,active})?
      <p role="alert" className="notice error">返回的日报与所选市场、业务盘、算法版本或交付日不一致，未显示正文与导出。
        <button type="button" onClick={sheet.retry}>重新读取</button></p>:
      <AlgorithmSheet key={url} r={sheet.data} url={url} batch={batch}/>:
      <QueryStatus error={sheet.error} retry={sheet.retry} loading="正在核对分时预测…"/>}
  </>;
}

function matchesSelectedReport(r:Report, selected:{market:Market;kind:ReportKind;portfolio:string;batch:Batch;active:string}) {
  return r.market===selected.market && r.portfolio===selected.portfolio && r.report_type===selected.kind &&
    r.algorithm_id===selected.active && r.delivery_date===selected.batch.day;
}

function AlgorithmSheet({r,url,batch}:{r:Report;url:string;batch:Batch}) {
  const alternate=alternateMethodId(batch,r);
  const alternateUrl=pinnedReportUrl(r);
  if(alternate) alternateUrl.searchParams.set("algorithm",alternate);
  const review=r.report_type==="review", s=r.settled, w=r.weather;
  const [reference,selectReference]=useState(review?"":w.references[0]?.date??"");
  const [compare,setCompare]=useState(r.peers.similar?"similar":"");
  const peer=r.peers[compare];
  const prediction=s?s.hours.map(p=>p.predicted_mwh):r.forecast;
  const main=isMainSchemeReport(r);
  const label=s?"同户预测":main&&batch.kind==="preview"?"即时预测":"冻结预测";
  const high=prediction.indexOf(prediction.reduce((a,b)=>Number(a)>=Number(b)?a:b));
  const low=prediction.indexOf(prediction.reduce((a,b)=>Number(a)<=Number(b)?a:b));
  const delta=s?.hours.map((p,h)=>({delta:p.error_mwh,rate:s.rates[h],band:s.bands[h]}));
  const peak=delta?.reduce((a,p,h)=>Math.abs(Number(p.delta))>Math.abs(Number(delta[a].delta))?h:a,0);
  const cursor=useLedgerCursor(peak??high);
  const point=delta?.[cursor.focus];
  const series:Series[]=[{label,tone:"prediction",points:prediction}];
  if(s) series.push({label:"同户实绩",tone:"actual",points:s.hours.map(p=>p.actual_mwh)});
  if(peer) series.push({label:peer.name,tone:"benchmark",points:peer.hours});
  const partial=r.status==="incomplete";
  const state=algorithmReportStateLabel({review, main, status:r.status, hasSettled:!!s});
  const covered="同批可比 "+r.common+" / "+r.roster+" 户";
  const status=[batch.label,"截止 "+prettyDateTime(r.cutoff),"输入修订 "+r.input_revision,
    "输入实绩至 "+r.through,
    ...(r.roster_rule?["交付月无实绩 "+r.month_absent+" 户",...(r.recent_zero!=null?["连续三天实绩全零 "+r.recent_zero+" 户"]:[])]:[]),
    ...(r.branch?[r.branch==="回退"?"区域预报回退":r.branch]:[]),
    ...(r.settlement_revision!=null?["结算修订 "+r.settlement_revision]:[])];
  const pending=partial?"尚无同批可比户到齐 24 段实绩":"等待交付日结算实绩";
  const ledger=<HourlyLedger title={review||peer?"分时电量对比":"分时预测"}
    legend={s?<DeviationLegend/>:review?<p className="sheet-caption">{pending}</p>:undefined}>
    <thead><tr><th>时段</th><th className="prediction">预测</th>
      {review&&<><th className="actual">实绩</th><th>偏差</th><th>偏差率</th></>}
      {peer&&<th className="benchmark">对照</th>}</tr></thead>
    <tbody className={review&&!s?"awaiting-actuals":undefined}>{prediction.map((v,h)=><tr key={h} {...cursor.row(h)}>{cursor.heading(h)}<td>{mwh(v)}</td>
      {review&&<><td>{mwh(s?.hours[h].actual_mwh)}</td><HourlyDeviationCells {...(delta?.[h]??{delta:null,band:null,rate:null})}/></>}
      {peer&&<td>{mwh(peer.hours[h])}</td>}</tr>)}</tbody>
    <tfoot><tr><th>全天</th><td>{mwh(s?.total_forecast_mwh??r.total_mwh)}</td>
      {review&&<><td>{mwh(s?.total_actual_mwh)}</td><td className={deviationTone(s?.total_error_mwh??null)}>{signedMwh(s?.total_error_mwh??null)}</td>
        <td title="24 段绝对偏差率均值">{errorRate(s?.total_error_rate_pct??null)}</td></>}
      {peer&&<td>{mwh(peer.total_mwh)}</td>}</tr></tfoot>
  </HourlyLedger>;
  return <DailySheet report={r} kind={r.report_type} url={url} ledger={ledger} version={r.name+" · "+state}
    coverage={covered} status={status}
    signals={!review&&<div className="sheet-peaks">{[high,low].map((h,i)=><button key={i} onClick={()=>cursor.choose(h)} aria-pressed={cursor.hour===h}>
      <span>{i?"谷值":"峰值"} <time>{clock(h)}</time></span><b>{mwh(prediction[h])} <small>MWh</small></b></button>)}</div>}
    metrics={review?[
      {label,value:s?.total_forecast_mwh??r.total_mwh,tone:"prediction"},
      {label:"同户实绩",value:s?.total_actual_mwh??null,tone:"actual",missing:"待到件"},
      {label:"全天偏差",value:s?.total_error_mwh??null,tone:"difference",missing:"—"},
      {label:"平均绝对偏差率",value:s?errorRate(s.total_error_rate_pct):null,tone:"rate",missing:"—"}
    ]:[{label,value:r.total_mwh,tone:"prediction"}]}
    evidence={<WeatherTable date={r.delivery_date} cursor={cursor} target={w.target} observed={review?w.observed:undefined}
      selected={reference} onSelect={selectReference} references={w.references} weightBasis={w.weight_basis}
      weightGap={w.weight_gap} backfilled={w.observed_backfilled} url={pinnedReportUrl(r)} kind={r.report_type}/>}>
    <ReportChart title={review?"预测与实绩":"分时负荷"} series={series} cursor={cursor}
      detail={point&&<span>偏差 <b className={deviationTone(point.delta)}>{signedMwh(point.delta)} · {signedRate(point)}</b></span>}
      caption={s?"按实绩完整的 "+s.users+" 户复盘，原 "+r.common+" 户冻结预测 "+mwh(r.total_mwh)+" MWh。":
        review?"实绩到件后按同批完整户复盘，缺失电量不补零。":peer?"同批次、同范围对照 · "+r.common+" 户":covered}
      action={!review&&Object.keys(r.peers).length>0&&<label className="sheet-reference">对照算法<select value={compare} onChange={e=>setCompare(e.target.value)}>
        <option value="">不对照</option>{Object.entries(r.peers).map(([k,p])=><option key={k} value={k}>{p.name}</option>)}
      </select></label>}/>
    <ReportNote report={r}>
      <details className="sheet-audit"><summary>留样依据与范围</summary>
        <dl><dt>算法版本</dt><dd>{r.method_version||r.name}</dd><dt>留样时间</dt><dd>{prettyDateTime(r.frozen_at,true)}（北京）</dd>
        {!!r.roster_rule&&<><dt>交付月无实绩</dt><dd>{r.month_absent} 户没有结算记录，预测 24 段填零并计入覆盖。</dd></>}
        {r.recent_zero!=null&&<><dt>连续三天实绩全零</dt><dd>{r.recent_zero} 户有完整的 72 段零读数，分时多日加权按零预测。{r.method!=="workbench"&&!r.ml_zero&&"本页所选算法保留模型输出。"}</dd></>}
        {r.ml_zero&&<><dt>全零延续判断</dt><dd>机器学习按零预测 {r.ml_zero.applied} 户，组合逐时总量保持不变。
          {r.ml_zero.fallback&&<>本批保留原预测，{r.ml_zero.fallback}。</>}
          {Object.entries(r.ml_zero.bands).map(([k,b])=><div key={k}>{k==="7+"?"至少 7":"3 至 6"} 天全零 {b.users} 户，历史 {b.samples} 户日中有 {b.continued} 户日到交付日仍全零{b.samples>0&&"（"+(100*b.continued/b.samples).toFixed(1)+"%）"}。</div>)}
        </dd></>}
          {alternate&&<><dt>同批核对</dt><dd><a href={alternateUrl.href}>{r.method==="workbench"?"查看置零前的研究留样":"返回工作台结果"}</a></dd></>}
          <dt>计算范围</dt><dd>方法覆盖 {r.coverage} 户，按 {r.common} 户汇总。{main?"平台提供预测，申报由交易员完成。":"仅供前瞻验证，不参与采用或申报。"}</dd></dl>
      </details>
    </ReportNote>
  </DailySheet>;
}
