import { reportLink, type ReportKind } from "../app/navigation";
import { QueryStatus } from "../shared/query-status";
import type { ReactNode } from "react";
import { useQuery, shortId } from "../shared/api";
import { prettyDateTime } from "../shared/time";
import { labelMode } from "../forecast/forecast-api";
import type { HistoryEntry, Catalog } from "../forecast/forecast-api";
import { marketPresentation } from "../app/markets";
import { weatherEligibility } from "../app/weather-eligibility";
import { ForecastSheet } from "./report-sheet";
import type { DailyForecast } from "./report-sheet";
import { ReviewSheet } from "./review-sheet";
import type { DailyReview } from "./review-sheet";

function ForecastReport({url, historical=false}: {url: string; historical?: boolean}) {
  const query = useQuery<DailyForecast>(url);
  return query.data ? <ForecastSheet report={query.data} url={url} historical={historical}/> :
    <QueryStatus loading="正在读取日报…" title="预测日报" error={query.error} retry={query.retry}/>;
}

function Comparison({url, historical=false}: {url: string; historical?: boolean}) {
  const query = useQuery<DailyReview>(url);
  return query.data ? <ReviewSheet review={query.data} url={url} historical={historical}/> :
    <QueryStatus loading="正在读取日报…" title="复盘日报" error={query.error} retry={query.retry}/>;
}

const previewVersion = "candidate";
type ReportScope = {candidateId: string; revisions: Catalog["settlement_revisions"]};

export function CandidateReports({candidateId, revisions, kind, picker, market}: ReportScope & {kind: ReportKind; picker: ReactNode; market: string}) {
  const history = useQuery<HistoryEntry[]>("/api/workbench/" + encodeURIComponent(candidateId) + "/history");
  const params = new URLSearchParams(location.search);
  const ordered = revisions.filter(r => r.available_for_reports).sort((a,b) => b.revision-a.revision);
  const rev = params.get("revision") ?? String(ordered[0]?.revision ?? "");
  const valid = ordered.some(r => String(r.revision) === rev);
  const actualScope = params.get("actual_scope") === "file" ? "file" : "portfolio";
  if (!history.data) return <QueryStatus loading="正在读取日报…" error={history.error} retry={history.retry}/>;
  const options = history.data.filter(h => h.candidate_id === candidateId);
  const version = params.get("adoption_id") ?? params.get("version") ?? options.find(h=>h.is_current)?.adoption_id ?? options[0]?.adoption_id ?? previewVersion;
  const adoption = options.find(h=>h.adoption_id === version);
  const historical = (!!adoption && !adoption.is_current) ||
    (kind === "review" && valid && ordered.length > 0 && String(ordered[0].revision) !== rev);
  const requestWeather = weatherEligibility({
    support: marketPresentation(market, params.get("portfolio") ?? "").publicWeatherWeight,
    requested: params.get("weather_basis"),
    kind,
    reviewFocus: kind === "forecast" || valid,
  }).requestBasis;
  function pinVersion(id: string, revision: string) {
    const url = new URL(location.href);
    url.searchParams.set("report", kind);
    url.searchParams.set("market", market);
    url.searchParams.set("candidate", candidateId);
    url.searchParams.delete("version");
    url.searchParams.delete("adoption_id");
    url.searchParams.delete("user");
    url.searchParams.delete("hour");
    if (id !== version) {
      url.searchParams.delete("weather_basis");
      url.searchParams.delete("reference_date");
    }
    url.searchParams.set(id === previewVersion ? "version" : "adoption_id", id);
    if (kind === "review" && revision) url.searchParams.set("revision", revision);
    else url.searchParams.delete("revision");
    // A full navigation also refreshes global date/version links and browser history.
    window.location.assign(url);
  }
  const request = new URLSearchParams(adoption ? {adoption_id:adoption.adoption_id} : {candidate_id:candidateId});
  if (kind === "review" && valid) {
    request.set("revision", rev);
    request.set("view", "focus");
    request.set("actual_scope", actualScope);
  }
  if (requestWeather) request.set("weather_basis", requestWeather);
  const url = "/api/reports/" + kind + "?" + request;
  return <>
    <div className="report-filters">
      <div className="report-record">{picker}</div>
      {kind==="review" && <label>实绩范围<select value={actualScope} onChange={e=>{
        const next = new URL(location.href);
        next.searchParams.set("actual_scope",e.target.value);
        next.searchParams.set("candidate",candidateId);
        location.assign(next);
      }}>
        <option value="portfolio">本盘冻结名单</option>
        <option value="file">结算文件全量</option>
      </select></label>}
      {options.length>0 && <label>报告版本<select value={version} onChange={e=>pinVersion(e.target.value,rev)}>
        {!adoption && version!==previewVersion && <option value={version}>未找到该采用版本</option>}
        {options.map(h=><option key={h.adoption_id} value={h.adoption_id}>{h.is_current?"当前":"历史"}{labelMode(h.mode)}采用 · {prettyDateTime(h.confirmed_at)} · {shortId(h.adoption_id)}</option>)}
        <option value={previewVersion}>候选模型稿</option></select></label>}
      {kind==="review" && ordered.length>0 && <label>结算修订<select value={rev} onChange={e=>pinVersion(version,e.target.value)}>
        {!valid && <option value={rev}>不可用于复盘的修订</option>}
        {ordered.map(r=><option key={r.revision} value={String(r.revision)}>修订 {r.revision}</option>)}</select></label>}
      {adoption && <span className="report-confirmed">确认人 {adoption.actor}</span>}
    </div>
    {!adoption && version!==previewVersion ? <p className="notice error" role="alert">当前候选没有这条采用记录。<a href={reportLink(kind,new URLSearchParams({candidate:candidateId}),market)}>打开当前版本</a></p>
      : kind==="forecast" ? <ForecastReport key={url} url={url} historical={historical}/>
      : valid ? <Comparison key={url} url={url} historical={historical}/>
      : <p className="notice" role="status">{ordered.length?"请选择已到件的结算修订。":"尚无可复盘的结算修订。"}</p>}
  </>;
}
