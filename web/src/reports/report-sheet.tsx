import { useEffect, useState } from "react";
import type { ReactNode } from "react";
import { ReportNote, type NoteVersion, type ReportNoteModel } from "./report-note";
import { clock, intervalLabel, mwh, type Value } from "../shared/api";
import { prettyDateTime } from "../shared/time";
import { marketName, marketPresentation } from "../app/markets";
import { businessNotices, type SemanticsFields } from "../app/report-notices";
import { ReportNotices } from "../app/report-notice-list";
import { forecastMethodName, labelMode, portfolioName, provinceWeatherMethod } from "../forecast/forecast-api";
import type { Adoption, ReferenceSegment, WeatherSelection, WeightEvidence } from "../forecast/forecast-api";
import { pinnedReportUrl, replacePageUrl, sampleLink, writeReportPreference } from "../app/navigation";
import { ForecastWeights } from "../forecast/weather-selection";
import { WeatherTable } from "./report-weather";
import type { Weather } from "./report-weather";
import { sameMwh } from "../shared/hourly-paste";
import { HourlyCurve } from "../shared/hourly-curve";
import type { Series } from "../shared/hourly-curve";
export type { Series } from "../shared/hourly-curve";
import "./report-sheet.css";

type Day = {hours: Value[]; total_mwh: Value; covered_users: number; expected_users: number; status: string; reason: string | null; weather?: Weather | null};
type Context = {day_type: string | null;
  reference_days: (Day & {date: string})[]; weather?: Weather | null;
  weather_weight_basis: string | null; weather_weight_gap: string | null; retrospective_weight_at?: string | null;
  weight_evidence?: WeightEvidence | null};
type DailyHeader = {note:string|null;note_model:ReportNoteModel;market: string; portfolio: string; scope: string; method: string; delivery_date: string;
  candidate_id: string; adoption_id: string | null; expected_users: number; forecast_settlement_revision: number; cutoff: string;
  day_type?: string | null; shared_reference_dates?: string[]; reference_segments?: ReferenceSegment[]; reference_basis?: string | null;
  hainan_semantics_confirmed?: boolean; reference_weather?: WeightEvidence; weather_selection?: WeatherSelection; report_context: Context;
  forecast_input?: SemanticsFields; kind?: string | null; unit_status?: string | null; interval_status?: string | null;
  availability_status?: string | null; semantics_status?: string | null};
type ForecastValues = {model_subtotal_mwh: Value; adopted_mwh: Value};
export type DailyForecast = DailyHeader & ({report_status: "adopted"; mode: Adoption["mode"]} |
  {report_status: "candidate_preview"; mode: null}) & {
  calendar_basis: string | null; reference_window_dates: string[] | null;
  summary: ForecastValues & {model_cells: number; expected_cells: number; estimated_cells: number | null; group_delta_mwh: Value};
  hours: (ForecastValues & {hour: number; model_count: number})[];
  adjustments: {actor: string; reason: string; revision: number; shutdown?: {user_codes:string[]}}[];
};
const weekday = (date: string) => new Intl.DateTimeFormat("zh-CN", {weekday:"long",timeZone:"UTC"}).format(new Date(date+"T00:00:00Z"));
type Metric = {label: string; value: Value; tone: Series["tone"] | "difference" | "rate"; missing?:string};

export function deviationTone(value: Value) {
  return Number(value) > 0 ? "positive" : Number(value) < 0 ? "negative" : "";
}

export function signedMwh(value: Value) {
  const amount = mwh(value);
  return Number(value) > 0 && amount !== "0.000" ? "+" + amount : amount;
}

export function DailySheet({kind, report, coverage, metrics, signals, version, status, children, ledger, evidence, url, historical = false}: {
  kind: "forecast" | "review";
  report: NoteVersion & Pick<DailyHeader,"market" | "portfolio" | "delivery_date" | "hainan_semantics_confirmed" | "forecast_input"
    | "kind" | "unit_status" | "interval_status" | "availability_status" | "semantics_status"> &
    {report_status?: string | null; mode?: string | null};
  coverage: string; metrics: Metric[]; signals?:ReactNode; version: string; status: string[]; children: ReactNode; ledger: ReactNode; evidence: ReactNode; url: string;
  historical?: boolean;
}) {
  const title = kind === "forecast" ? "预测日报" : "复盘日报";
  const assessmentNotices = businessNotices({
    semantics: report,
    mode: report.mode ?? null,
    batchKind: report.kind ?? null,
    reportStatus: report.report_status ?? null,
    historical,
    defaultNoticeKind: marketPresentation(report.market, report.portfolio).noticeKind,
  });
  useEffect(() => {
    // Store only the canonical target of a report body that actually loaded.
    // This effect runs from the rendered sheet, never from a pending or failed
    // request; a saved trader target is remembered separately from algorithms.
    const target = pinnedReportUrl(report, kind);
    // Market switches carry only the delivery date, never this market's IDs.
    if (report.candidate_id) replacePageUrl(target);
    // Page-only context stays in the visible URL, not in the saved target.
    for (const key of ["reference_date", "user", "hour"]) target.searchParams.delete(key);
    writeReportPreference(report.market, report.portfolio, kind, target.search);
  }, [kind, report]);
  return <article className={`daily-sheet ${kind}-sheet`}>
    <header className="sheet-banner">
      <div className="sheet-banner-top">
        <h2>{title}</h2>
        <span className="sheet-version" data-draft={!report.adoption_id}>{version}</span>
        <SheetActions url={url} title={title}/>
      </div>
      <div className="sheet-context">
        <span><span className="print-only">{marketName(report.market)} · {portfolioName(report.portfolio)}　<time dateTime={report.delivery_date}>{report.delivery_date}</time>　</span>{weekday(report.delivery_date)} · {coverage}</span>
        {status.map(item=><span key={item}>{item}</span>)}
      </div>
      <ReportNotices notices={assessmentNotices}/>
    </header>
    <div className="sheet-layout">
      <div className="sheet-column">
        <div className="sheet-summary">
          <dl className="sheet-metrics" aria-label="全天汇总">{metrics.map(metric=><div key={metric.tone}>
            <dt>{metric.label}</dt>
            <dd className={metric.tone==="difference" ? deviationTone(metric.value) : undefined}>{metric.value==null ? <span className="metric-missing">{metric.missing ?? "暂无数据"}</span>
              : metric.tone==="rate" ? metric.value
              : <>{metric.tone==="difference" ? signedMwh(metric.value) : mwh(metric.value)} <small>MWh</small></>}</dd>
          </div>)}</dl>
          {signals}
        </div>
        {children}
      </div>
      <div className="sheet-column">{ledger}</div>
    </div>
    {evidence}
  </article>;
}

export function useLedgerCursor(initial=0) {
  const [hour,choose]=useState(initial);
  const [hover,preview]=useState<number|null>(null);
  const focus=hover ?? hour;
  function row(h:number) {
    return {
      className:focus===h ? "reading-hour" : undefined,
      onPointerEnter:(event:React.PointerEvent)=>{if (event.pointerType==="mouse") preview(h);},
      onPointerLeave:()=>preview(null),
      onClick:()=>choose(h)
    };
  }
  function heading(h:number) {
    return <th scope="row"><button type="button" className="ledger-clock" aria-label={"定位 "+intervalLabel(h)}
      aria-pressed={hour===h} tabIndex={hour===h?0:-1}
      onKeyDown={e=>{
        const next=({ArrowUp:Math.max(0,h-1),ArrowDown:Math.min(23,h+1),Home:0,End:23} as Record<string,number>)[e.key];
        if(next===undefined) return;
        e.preventDefault();
        preview(null);
        choose(next);
        e.currentTarget.closest("tbody")?.querySelectorAll<HTMLButtonElement>(".ledger-clock")[next]?.focus();
      }}>{clock(h)}</button></th>;
  }
  return {hour,choose,focus,preview,row,heading};
}

export function ReportChart({title,series,caption,action,cursor,detail,tracks}: {
  cursor:ReturnType<typeof useLedgerCursor>; detail?:ReactNode; tracks?:React.ComponentProps<typeof HourlyCurve>["tracks"];
  title: string; series: Series[]; caption?: ReactNode; action?: ReactNode;
}) {
  return <section className="sheet-chart">
    <div className="sheet-section-head">
      <h3>{title} <small>MWh</small></h3>
      <div className="sheet-reading">
        <strong>{clock(cursor.focus)}</strong>
        {series.map(s=><span key={s.tone} className={s.tone}><i className={"sheet-swatch "+s.tone}/>{s.label} <b>{mwh(s.points[cursor.focus])}</b></span>)}
        {detail}
      </div>
    </div>
    <HourlyCurve reportPlot series={series} tracks={tracks} format={v=>Number(v.toFixed(3)).toString()}
      selection={{hour:cursor.focus,choose:cursor.choose,label:title}} onPreview={cursor.preview}/>
    <div className="sheet-chart-foot">{caption&&<p className="sheet-caption">{caption}</p>}{action}</div>
  </section>;
}

export function HourlyLedger({children, legend, title="分时电量对比"}: {children:ReactNode; title?:string; legend?:ReactNode}) {
  return <section className="sheet-ledger"><div className="sheet-section-head"><h3>{title}</h3><span>MWh</span></div>
    {legend}
    <div className="sheet-scroll"><table aria-label={title}>{children}</table></div>
  </section>;
}
function SheetActions({url,title}: {url:string;title:string}) {
  return <div className="sheet-actions" role="group" aria-label={title+"输出"}>
    <a href={url} target="_blank" rel="noreferrer" aria-label="查看数据 JSON" title="查看数据 JSON">
      <svg viewBox="0 0 16 16" aria-hidden="true"><path d="m5 4-4 4 4 4M11 4l4 4-4 4M9 2 7 14"/></svg>
      <span>源数据</span>
    </a>
    <a href={url+"&format=csv"} download title={"导出"+title+" CSV"} aria-label={"下载"+title+" CSV"}>
      <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M8 2v8m-3-3 3 3 3-3M2 10v3h12v-3"/></svg><span>导出 CSV</span>
    </a>
    <button type="button" title={"打印"+title} aria-label={"打印"+title} onClick={()=>window.print()}>
      <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M4 5V2h8v3M4 11H2V5h12v6h-2M4 9h8v5H4zM11 7h1"/></svg><span>打印</span>
    </button>
  </div>;
}


export function ForecastSheet({report:r,url,historical=false}: {report:DailyForecast;url:string;historical?:boolean}) {
  const ctx=r.report_context, draft=r.report_status==="candidate_preview";
  const compare=new URLSearchParams({market:r.market,action:"reference-days",candidate:r.candidate_id, reference_snapshot:r.adoption_id ?? "candidate"});
  for (const day of r.reference_segments?.[0].reference_dates ?? ctx.reference_days.map(d => d.date)) {
    compare.append("reference_date",day);
  }
  const totals=r.summary, partial=totals.model_cells<totals.expected_cells, manual=r.reference_basis!==undefined;
  const primary=r.hours.map(h=>draft?h.model_subtotal_mwh:h.adopted_mwh);
  const value=draft?totals.model_subtotal_mwh:totals.adopted_mwh;
  const primaryLabel=draft?(partial?"模型已覆盖小计":"模型预测"):"采用预测";
  const [selected,setSelected]=useState(()=>{
    const day=new URLSearchParams(location.search).get("reference_date");
    return ctx.reference_days.find(ref=>ref.date===day)?.date??ctx.reference_days[0]?.date;
  });
  function chooseReference(day:string) {
    setSelected(day);
    const link=pinnedReportUrl(r);
    link.searchParams.set("reference_date",day);
    replacePageUrl(link);
  }
  const ref=ctx.reference_days.find(d=>d.date===selected);
  const available=ref?.status==="available";
  const identical=available && primary.every((v,i)=>sameMwh(v,ref.hours[i]));
  const series:Series[]=[{label:primaryLabel,tone:"prediction",points:primary}];
  const showReference=available&&!identical;
  if(showReference) series.push({label:"参考日 "+ref.date.slice(5),tone:"benchmark",points:ref.hours});
  const type=ctx.day_type??r.day_type;
  const dayType=type==="工"?"工作日":type==="法"?"节假日":type?"日型 "+type:"日型待定";
  const ranked=primary.flatMap((v,h)=>v==null?[]:[{h,v}]).sort((a,b)=>Number(b.v)-Number(a.v));
  const high=ranked[0], low=ranked.at(-1);
  const cursor=useLedgerCursor(high?.h);
  const ledger = <HourlyLedger title={showReference?"分时电量对比":"分时预测"}>
    <thead><tr><th scope="col">时段</th><th scope="col" className="prediction">预测</th>
      {showReference&&<th scope="col" className="benchmark">参考日</th>}</tr></thead>
    <tbody>{r.hours.map((h,i)=><tr key={h.hour} {...cursor.row(h.hour)}>
      {cursor.heading(h.hour)}<td>{mwh(primary[i])}</td>
      {showReference&&<td>{mwh(ref.hours[i])}</td>}
    </tr>)}</tbody>
    <tfoot><tr><th scope="row">全天</th><td>{mwh(value)}</td>
      {showReference&&<td>{mwh(ref.total_mwh)}</td>}</tr></tfoot>
  </HourlyLedger>;
  const audit = <details className="sheet-audit"><summary>预测依据与覆盖明细</summary>
      <dl><dt>预测方法</dt><dd>{forecastMethodName(r.method)}</dd><dt>资料截止</dt><dd>{prettyDateTime(r.cutoff)}（北京） · 结算修订 {r.forecast_settlement_revision}</dd>
        {manual && !r.reference_segments && <><dt>人工选日</dt><dd>{r.shared_reference_dates?.join("、") || "未登记"}</dd></>}
        {r.reference_basis && <><dt>选日说明</dt><dd>{r.reference_basis}</dd></>}
        {r.adjustments.map(edit=><div className="sheet-audit-edit" key={edit.revision}><dt>{edit.actor} · 修订 {edit.revision}</dt><dd>{edit.reason}{edit.shutdown && " · " + edit.shutdown.user_codes.join("、")}</dd></div>)}
        {r.method===provinceWeatherMethod?<><dt>气象选日</dt><dd>{r.shared_reference_dates?.join("、")||r.weather_selection?.reason||"未选出参考日"}</dd>
          <dt>城市权重来源</dt><dd>{r.weather_selection?.weights?.source||"未取得可用权重"}</dd></>:!manual&&<><dt>选日依据</dt><dd>{r.calendar_basis||"未登记"}</dd>
          <dt>参考日期窗口</dt><dd>{r.reference_window_dates?.join("、")||"未登记"}</dd></>}
        <dt>天气来源</dt><dd>{ctx.weather?.source || "—"}</dd><dt>模型缺口</dt><dd>{totals.expected_cells-totals.model_cells} 户段</dd>
        {!draft&&<><dt>人工补估</dt><dd>{totals.estimated_cells} 户段</dd><dt>组合调整</dt><dd>{mwh(totals.group_delta_mwh)} MWh</dd></>}
        <dt>逐户依据</dt><dd><a href={sampleLink(r,0)}>打开本版预测选样记录</a></dd>
      </dl>
      <div className="sheet-scroll"><table><thead><tr><th>时段</th><th>模型覆盖户数</th><th>模型已覆盖小计 · MWh</th><th>采用量 · MWh</th></tr></thead><tbody>
        {r.hours.map(h=><tr key={h.hour}><th>{intervalLabel(h.hour)}</th><td>{h.model_count} / {r.expected_users}</td><td>{mwh(h.model_subtotal_mwh)}</td><td>{mwh(h.adopted_mwh)}</td></tr>)}</tbody></table></div>
    </details>;
  const status = [`资料截止 ${prettyDateTime(r.cutoff)}（北京）`,
    `结算修订 ${r.forecast_settlement_revision}`, `模型覆盖 ${totals.model_cells.toLocaleString()} / ${totals.expected_cells.toLocaleString()} 户段`];
  const dates=ctx.reference_days.map(d=>d.date);
  return <DailySheet kind="forecast" report={r} url={url} historical={historical} coverage={`${dayType} · 预计 ${r.expected_users} 户`} version={draft ? "候选模型稿（未采用）" : labelMode(r.mode)+"采用版"} status={status}
    signals={high&&low&&ranked.length===24&&<div className="sheet-peaks">
      {[high,low].map((point,i)=><button key={i} onClick={()=>cursor.choose(point.h)} aria-pressed={cursor.hour===point.h}>
        <span>{i===0?"峰值":"谷值"} <time>{clock(point.h)}</time></span>
        <b>{mwh(point.v)} <small>MWh</small></b>
      </button>)}
    </div>}
    metrics={[{label:primaryLabel,value,tone:"prediction"}]} ledger={ledger}
    evidence={<>
      <WeatherTable target={ctx.weather} references={ctx.reference_days} weightBasis={ctx.weather_weight_basis}
        date={r.delivery_date} cursor={cursor} selected={selected} onSelect={chooseReference}
        weightGap={ctx.weather_weight_gap} retrospectiveWeightAt={ctx.retrospective_weight_at} url={pinnedReportUrl(r)} kind="forecast"/>
      {ctx.weight_evidence ? <ForecastWeights evidence={ctx.weight_evidence}/>
        : r.reference_weather && r.reference_weather.weights.basis === ctx.weather_weight_basis && <ForecastWeights evidence={r.reference_weather}/>}
      {audit}
    </>}>
    <ReportChart cursor={cursor} title="分时负荷" series={series}
      action={<a href={"/?"+compare}>核对参考日</a>}
      caption={ref&&<>
        {dates.length>1?<select aria-label="负荷参考日" value={selected} onChange={e=>chooseReference(e.target.value)}>
          {dates.map(date=><option key={date} value={date}>{date}</option>)}</select>:ref.date}
        {available?` · 参考日实绩 ${ref.covered_users} / ${ref.expected_users} 户${identical?"，与预测逐时重合":""}`:" · "+(ref.reason||"暂无实绩")}
      </>}/>
    <ReportNote report={r}/>
  </DailySheet>;
}
