import { useState } from "react";
import { ReportNote, type ReportNoteModel } from "./report-note";
import { clock, intervalLabel, mwh, useUserNames, type Value } from "../shared/api";
import { labelMode } from "../forecast/forecast-api";
import type { Adoption, ReferenceSegment } from "../forecast/forecast-api";
import { referencePlanText } from "../forecast/reference-plan";
import { marketLink, pinnedReportUrl, replacePageUrl, sampleLink, settlementLink } from "../app/navigation";
import { Dialog } from "../shared/forms";
import { DailySheet, HourlyLedger, ReportChart, deviationTone, signedMwh, useLedgerCursor } from "./report-sheet";
import type { Series } from "./report-sheet";
import { WeatherTable } from "./report-weather";
import type { Weather } from "./report-weather";
import type { WeightEvidence } from "../forecast/forecast-api";
import type { SemanticsFields } from "../app/report-notices";
import { ForecastWeights } from "../forecast/weather-selection";
import { UserIdentity } from "../shared/user-identity";

type ScopeEntry = {user_code: string; hours: number; mwh: Value};
type Participants = {forecast_users: number; forecast_complete_users: number; settlement_users: number | null;
  settlement_complete_users: number; shared_users: number | null; only_forecast: ScopeEntry[]; only_settlement: ScopeEntry[];
  only_forecast_mwh: Value; only_settlement_mwh: Value};
export type ReviewWeather = {target: Weather | null; observed: Weather | null; observed_cutoff: string | null;
  observed_backfilled?: boolean; weight_basis: string | null; weight_gap: string | null; weight_evidence?: WeightEvidence | null;
  retrospective_weight_at?: string | null; references: {date: string; weather: Weather | null}[]};
export type DailyReview = {note:string|null;note_model:ReportNoteModel;market: string; scope:string; portfolio: string; delivery_date: string; candidate_id: string; adoption_id: string | null;
  hainan_semantics_confirmed?: boolean; reference_segments?: ReferenceSegment[];
  forecast_input?: SemanticsFields; kind?: string | null; source?: string | null;
  unit_status?: string | null; interval_status?: string | null; availability_status?: string | null; semantics_status?: string | null;
  report_status: "candidate_preview" | "adopted"; mode: Adoption["mode"] | null; settlement_revision: number;
  comparable_users:number; threshold_pct:number;
  users:{user_code:string;user_name:string;hour:number;forecast_mwh:Value;actual_mwh:Value;error_mwh:Value}[];
  participants: Participants; weather: ReviewWeather; actual_scope: "portfolio" | "file";
  curve: {forecast: Value[]; actual: Value[]; error: Value[]; total_forecast_mwh: Value; total_actual_mwh: Value; total_error_mwh: Value;
    provisional_error: Value[]; provisional_total_error_mwh: Value;
    provisional_error_rates_pct: Value[]; provisional_total_error_rate_pct: Value; provisional_bands: (Band | null)[];
    total_error_rate_pct: Value; actual_users: number[]; observed_actual_mwh: Value;
    accuracy: {hourly_error_rates_pct: Value[]; hourly_bands: (Band | null)[]};
    reference_days: {date: string; hours: Value[]; total_mwh: Value; reason: string | null}[]}};

export type Band = "within_5" | "within_10" | "over_10";
const alertLabels = {within_10:">5% 且 ≤10%", over_10:">10%"};
const percent = new Intl.NumberFormat("zh-CN", {minimumFractionDigits:2, maximumFractionDigits:2});
export function errorRate(value: Value, sign = "", band?: Band | null) {
  if (value == null) return "—";
  const text = percent.format(typeof value === "number" ? value : value as `${number}`);
  // Keep tiny threshold crossings visible when rounding the printed percentage.
  const above = (band==="within_10" && text==="5.00") || (band==="over_10" && text==="10.00");
  const limit = above ? (sign === "-" ? "<" : ">") : "";
  return limit + (text === "0.00" ? "" : sign) + text + "%";
}

type Deviation = {delta: Value; rate: Value; band: Band | null};
export function signedRate({delta,rate,band}: Deviation) {
  return errorRate(rate,Number(delta)>0?"+":Number(delta)<0?"-":"",band);
}

export function HourlyDeviationCells(point: Deviation) {
  const {delta,rate,band}=point;
  const direction=deviationTone(delta);
  const hint=rate==null ? "缺少预测、实绩或实绩为零"
    : band && band!=="within_5" ? "偏差幅度 "+alertLabels[band] : undefined;
  return <>
    <td className={"error-amount "+direction}>{signedMwh(delta)}</td>
    <td className={`error-band ${direction} ${band??""}`} title={hint}>{signedRate(point)}</td>
  </>;
}

export function DeviationLegend() {
  return <div className="error-legend" aria-label="偏差方向与超限幅度">
      <span className="positive">+ 高估</span><span className="negative">− 低估</span>
      <span className="within_10">幅度 &gt;5%</span><span className="over_10">幅度 &gt;10%</span></div>;
}

export function ReviewSheet({review:r,url,historical=false}: {review: DailyReview; url: string; historical?: boolean}) {
  const version = r.mode ? labelMode(r.mode)+"采用版" : "候选试算";
  const curve = r.curve, p = r.participants, adopted = r.report_status==="adopted";
  const filePresent = p.settlement_users !== null;
  const scoped = r.actual_scope === "portfolio";
  const actualLabel = scoped ? "本盘结算实绩" : "结算文件实绩";
  const expected = scoped ? p.forecast_users : p.settlement_users;
  const partial = filePresent && p.settlement_complete_users !== expected;
  const forecastLabel = adopted ? "采用预测" : p.forecast_complete_users < p.forecast_users ? "模型已覆盖小计" : "模型预测";
  const fileLink = marketLink(r.market, {view:"settlements", date:r.delivery_date, revision:String(r.settlement_revision), candidate:r.candidate_id});
  const accuracy = curve.accuracy;
  const pinned = new URLSearchParams(location.search);
  const [referenceDate, setReferenceDate] = useState(() =>
    curve.reference_days.find(d=>d.date===pinned.get("reference_date"))?.date ?? "");
  const [showRoster, setShowRoster] = useState(false);
  const {names} = useUserNames(r.market, r.settlement_revision);
  function chooseReference(day: string) {
    setReferenceDate(day);
    const link = pinnedReportUrl(r);
    if (day) link.searchParams.set("reference_date",day);
    else link.searchParams.delete("reference_date");
    replacePageUrl(link);
  }
  const reference = curve.reference_days.find(day=>day.date === referenceDate);
  const series: Series[] = [{label:forecastLabel, tone:"prediction", points:curve.forecast},
    {label:actualLabel, tone:"actual", points:curve.actual}];
  if (reference && !reference.reason) series.push({label:"参考日 "+reference.date.slice(5), tone:"benchmark", points:reference.hours});
  const user = pinned.get("user"), hour = pinned.get("hour");
  const source = (code: string, h: number) => settlementLink(r.market,r.delivery_date,r.settlement_revision,code,h,r.candidate_id);
  const ranked=curve.error.flatMap((value,h)=>value==null?[]:[{value,h,size:Math.abs(Number(value))}])
    .sort((a,b)=>b.size-a.size);
  const max=ranked[0]?.size;
  const tracks=ranked.length?{
    height:60,
    describe:(hour:number)=>"偏差 "+signedMwh(curve.error[hour])+" MWh",
    draw:(x:(hour:number)=>number,step:number)=><g>
      <line x1={x(-.5)} x2={x(23.5)} y1={30} y2={30} stroke="var(--edge)"/>
      <text x={x(-.5)-6} y={34} textAnchor="end">偏差</text>
      {curve.error.map((value,h)=>{
        if(value==null) return <text x={x(h)} y={26} textAnchor="middle" key={h}>—</text>;
        const height=max?Math.abs(Number(value))/max*25:0;
        return <rect key={h} x={x(h)-step*.34} width={step*.68} y={Number(value)>0?30-height:30}
          height={height} fill={Number(value)>0?"var(--overestimate)":"var(--underestimate)"}/>;
      })}
    </g>
  }:undefined;
  const cursor=useLedgerCursor(hour && /^(?:[0-9]|1[0-9]|2[0-3])$/.test(hour) ? Number(hour) : ranked[0]?.h);
  const h=cursor.focus;
  const pending=!ranked.length && (!filePresent||partial);
  const actualTotal=curve.total_actual_mwh ?? curve.observed_actual_mwh;
  const totalDelta=curve.total_error_mwh ?? curve.provisional_total_error_mwh;
  const totalRate=curve.total_error_rate_pct ?? curve.provisional_total_error_rate_pct;
  const provisional=curve.provisional_total_error_mwh!=null;
  const totalLabel=provisional ? "全天偏差（暂计）" : "全天偏差";
  const deviations=curve.error.map((value,i)=>({
    delta:value ?? curve.provisional_error[i],
    rate:accuracy.hourly_error_rates_pct[i] ?? curve.provisional_error_rates_pct[i],
    band:accuracy.hourly_bands[i] ?? curve.provisional_bands[i],
  }));
  const selected=deviations[h];
  const ledger = <HourlyLedger
    legend={!filePresent?<p className="sheet-caption">等待结算实绩</p>:<DeviationLegend/>}>
    <thead><tr><th scope="col">时段</th><th scope="col" className="prediction">预测</th>
      <th scope="col" className="actual">实绩</th><th scope="col">偏差</th><th scope="col" title="分时偏差 ÷ 实绩绝对值">偏差率</th>
      {reference && <th scope="col" className="benchmark">参考 {reference.date.slice(5)}</th>}</tr></thead>
    <tbody>{curve.forecast.map((value,h)=><tr key={h} {...cursor.row(h)}>{cursor.heading(h)}
      <td>{mwh(value)}</td><td title={filePresent ? `${actualLabel}有量 ${curve.actual_users[h]} / ${expected} 户` : undefined}>
        {mwh(curve.actual[h])}{!pending && partial && curve.actual[h]!=null && curve.actual_users[h]!==expected && <sup>*</sup>}</td>
      <HourlyDeviationCells {...deviations[h]}/>
      {reference && <td>{mwh(reference.hours[h])}</td>}</tr>)}</tbody>
    <tfoot><tr><th scope="row">全天</th><td>{mwh(curve.total_forecast_mwh)}</td><td>{mwh(actualTotal)}{partial&&actualTotal!=null&&"*"}</td>
      <td className={deviationTone(totalDelta)} title={totalLabel}>{signedMwh(totalDelta)}</td>
      <td title="24 个分时绝对偏差率的算术平均">{errorRate(totalRate)}</td>{reference && <td>{mwh(reference.total_mwh)}</td>}</tr></tfoot>
  </HourlyLedger>;
  const arrival = filePresent ? `结算 ${p.settlement_users} 户` : scoped ? "本盘暂无匹配实绩" : "结算待到件";
  return <DailySheet kind="review" report={r} url={url} historical={historical} coverage={`预计 ${p.forecast_users} 户 · ${arrival}`}
    version={version} status={[...(p.forecast_complete_users===p.forecast_users ? [] : [`有全天预测量 ${p.forecast_complete_users} 户`]),
      `结算修订 ${r.settlement_revision}`,
      ...(partial ? ["* 暂计偏差 = 预测 − 已到实绩小计，不计入考核"] : [])]}
    metrics={[{label:forecastLabel,value:curve.total_forecast_mwh,tone:"prediction"},
      {label:partial?"已到实绩小计":actualLabel,value:actualTotal,tone:"actual",missing:filePresent?"暂无实绩":"待到件"},
      {label:totalLabel,value:totalDelta,tone:"difference",missing:pending?"实绩未齐":"不可计算"},
      {label:provisional?"平均绝对偏差率*":"平均绝对偏差率",value:totalRate==null?null:errorRate(totalRate),tone:"rate",missing:"—"}]} ledger={ledger} evidence={<>
    <WeatherTable date={r.delivery_date} cursor={cursor} selected={referenceDate} onSelect={chooseReference}
      backfilled={r.weather.observed_backfilled} target={r.weather.target} observed={r.weather.observed} weightBasis={r.weather.weight_basis}
      weightGap={r.weather.weight_gap} retrospectiveWeightAt={r.weather.retrospective_weight_at}
      references={r.weather.references} url={pinnedReportUrl(r)} kind="review"/>
    {r.weather.weight_evidence && <ForecastWeights evidence={r.weather.weight_evidence}/>}
    </>}>
    <ReportChart cursor={cursor} title="预测与实绩" tracks={tracks} series={series}
      detail={<span title={filePresent ? `到件 ${curve.actual_users[h]}/${expected} 户` : undefined}>
        {curve.provisional_error[h]!=null?"暂计偏差":"偏差"} <b className={deviationTone(selected.delta)}>{signedMwh(selected.delta)} · {signedRate(selected)}</b></span>}
      caption={<>{filePresent || scoped ? <>
        {scoped ? "冻结名单未匹配实绩 " : `仅结算 ${p.only_settlement.length} 户（${mwh(p.only_settlement_mwh)} MWh），仅预测名单 `}{p.only_forecast.length} 户（{mwh(p.only_forecast_mwh)} MWh）。
        </> : "等待该交付日的结算文件。"}
        {user && hour !== null && /^(?:[0-9]|1[0-9]|2[0-3])$/.test(hour) &&
          <a className="sheet-weather-link" href={source(user, Number(hour))}>核对原链接所选用户在 {intervalLabel(Number(hour))} 的实绩</a>}
        {reference && (reference.reason ? ` ${reference.date} · ${reference.reason}` : " 参考范围：本版有预测量的用户。")}
        {r.reference_segments && <><br/>分段参考日 · {referencePlanText(r.reference_segments)}</>}</>}
      action={<div className="sheet-review-tools">
        {(filePresent || scoped) && <a className="sheet-weather-link" href={fileLink}>核对结算文件</a>}
        {(filePresent || scoped) && (p.only_forecast.length>0 || p.only_settlement.length>0) &&
          <button type="button" className="review-scope-link" onClick={()=>setShowRoster(true)}>查看名单差异</button>}
        {curve.reference_days.length>0 && <label className="sheet-reference">参考日对照
        <select value={referenceDate} onChange={e=>chooseReference(e.target.value)}>
          <option value="">只看交付日</option>{curve.reference_days.map(day=><option key={day.date} value={day.date}>{day.date}</option>)}
        </select></label>}
      </div>}/>
    <ReportNote report={r}>
      {(!!max || r.users.length>0) && <details className="sheet-audit error-focus">
        <summary>查看偏差明细</summary>
        {!!max && <>
          <p>按绝对偏差取前 3 个时段</p>
          {ranked.slice(0,3).filter(row=>row.size>0).map(({h,value})=>
            <button key={h} onClick={()=>cursor.choose(h)} aria-pressed={cursor.hour===h}>
              <strong>{clock(h)}</strong><span className={deviationTone(value)}>{Number(value)>0?"高估":"低估"} {signedMwh(value)} MWh</span>
              <span className={deviationTone(value)}>{signedRate(deviations[h])}</span>
            </button>)}
        </>}
        {r.users.length>0 && <>
          <p>可比 {r.comparable_users} 户 · 偏差幅度 &gt;{r.threshold_pct}% · 每户取最大超限时段</p>
          <div className="sheet-scroll"><table aria-label="用户最大偏差时段">
            <thead><tr><th>用户</th><th>时段</th><th>预测</th><th>实绩</th><th>偏差 MWh</th></tr></thead>
            <tbody>{r.users.map(row=><tr key={row.user_code}><th><a title={row.user_name} href={source(row.user_code,row.hour)}>{row.user_name||row.user_code}</a></th>
              <td><button aria-pressed={cursor.hour===row.hour} onClick={()=>cursor.choose(row.hour)}>{clock(row.hour)}</button></td>
              <td>{mwh(row.forecast_mwh)}</td><td>{mwh(row.actual_mwh)}</td><td className={deviationTone(row.error_mwh)}>{signedMwh(row.error_mwh)}</td></tr>)}</tbody>
          </table></div>
        </>}
      </details>}
    </ReportNote>
    {showRoster && <Dialog title="预测与结算名单差异" close={()=>setShowRoster(false)}><div className="dialog-body">
      <p>预计 {p.forecast_users} 户，{arrival}{filePresent && `，两边均有 ${p.shared_users} 户`}。电量按各自有值的时段累计。</p>
      {(["only_settlement","only_forecast"] as const).map(key=>p[key].length>0 && <section key={key}>
        <h3>{key==="only_settlement" ? "仅结算文件" : "仅预测名单"} · {p[key].length} 户</h3>
        <table><thead><tr><th scope="col">企业 / 用户编号</th><th scope="col">有量时段</th><th scope="col">已知电量（MWh）</th></tr></thead>
          <tbody>{p[key].map(row=><tr key={row.user_code}><th scope="row"><a href={key==="only_settlement"
            ? source(row.user_code,0) : sampleLink(r,0,row.user_code)}>
            <UserIdentity code={row.user_code} name={names?.[row.user_code]}/></a></th>
            <td>{row.hours} / 24</td><td>{mwh(row.mwh)}</td></tr>)}</tbody></table>
      </section>)}
    </div></Dialog>}
  </DailySheet>;
}
