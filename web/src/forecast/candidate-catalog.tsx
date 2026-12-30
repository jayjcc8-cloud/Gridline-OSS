import { useEffect, useMemo } from "react";
import { matchesScope } from "../app/route";
import { useQuery } from "../shared/api";
import { ArchiveDatePicker } from "../shared/archive-date-picker";
import { prettyDateTime } from "../shared/time";
import { forecastMethodName, forecastWeightName, portfolioName, type Catalog, type Header } from "./forecast-api";
import { archiveLink, marketLink, portfolioParams, replacePageUrl, saveNavigationPreference, updatePageQuery,
  usePageQuery, type Market, type ReportKind } from "../app/navigation";
import { QueryStatus } from "../shared/query-status";

export function versionTitle(row:Header, version:number) {
  return ["第 "+version+" 版",prettyDateTime(row.generated_at),forecastMethodName(row.method),
    forecastWeightName(row),portfolioName(row.portfolio)].filter(Boolean).join(" · ");
}

function RecordPicker({records, active, market, select}: {records: Header[]; active: string; market: Market; select: (id: string) => void}) {
  const byDay = useMemo(() => {
    const groups = new Map<string, Header[]>();
    for (const record of records) {
      const versions = groups.get(record.delivery_date);
      if (versions) versions.push(record);
      else groups.set(record.delivery_date, [record]);
    }
    return groups;
  }, [records]);
  const day = records.find(row => row.candidate_id === active)?.delivery_date ?? "";
  const versions = byDay.get(day) ?? [];
  return <>
    <ArchiveDatePicker label="交付日" value={{start:day,end:day}} dates={[...byDay.keys()]} placeholder="选择交付日"
      dayInfo={date => byDay.has(date) ? byDay.get(date)!.length + " 版" : undefined}
      onChange={({start}) => {
        const first = byDay.get(start)?.[0];
        if (first && start !== day) select(first.candidate_id);
      }}/>
    {versions.length > 0 && <label>预测版本<select value={active} onChange={e => select(e.target.value)}>
      {versions.map((row, index) => <option key={row.candidate_id} value={row.candidate_id}>
        {versionTitle(row,versions.length-index)}
      </option>)}
    </select></label>}
    <a className="btn" href={archiveLink(market, "day_ahead", day)}>查看档案</a>
  </>;
}

export function useCandidateCatalog(market: Market, view: "forecast" | "reports" | "samples", report?: ReportKind,
  preferredCandidate: string | null = null) {
  const params = usePageQuery();
  const chooseReview=view==="reports" && report==="review" && !params.get("candidate");
  const portfolio=params.get("portfolio");
  const filters=portfolioParams(market);
  filters.set("view",chooseReview ? "review_catalog" : "catalog");
  const catalog=useQuery<Catalog>("/api/forecasts?"+filters);
  const result = catalog.data;
  const pinned = params.get("candidate");
  // Only the daily-report branch may propose a saved candidate before the
  // canonical URL is applied. Forecast and sample defaults keep their order.
  const preferred = view === "reports" && !pinned ? preferredCandidate ?? null : null;
  const day = view === "reports" && !pinned ? params.get("delivery_date") : null;
  const active = pinned || (day
    ? result?.candidates.find(row => row.delivery_date === day && matchesScope(row, market, portfolio))?.candidate_id
    : preferred || result?.default_review_candidate_id || result?.default_candidate_id || result?.candidates[0]?.candidate_id) || "";
  const selectedHeader = result?.candidates.find(row => row.candidate_id === active &&
    matchesScope(row, market, portfolio));
  useEffect(() => {
    if (!pinned || !selectedHeader) return;
    if (!portfolio) updatePageQuery({portfolio: selectedHeader.portfolio});
    else saveNavigationPreference(market, "candidate", selectedHeader.candidate_id);
  }, [market, portfolio, pinned, selectedHeader]);
  function selectCandidate(id: string, candidateMarket?: string, nextPortfolio?: string) {
    const changed = candidateMarket && (candidateMarket !== market || nextPortfolio !== portfolio);
    const url = changed ? new URL("/?view=forecast", location.href) : new URL(location.href);
    url.searchParams.set("candidate",id);
    url.searchParams.set("market",candidateMarket ?? market);
    if (nextPortfolio) url.searchParams.set("portfolio",nextPortfolio);
    for (const key of ["user","hour","stage","compare_version","adoption_id","version","action","reference_date","reference_snapshot","weather_basis"]) url.searchParams.delete(key);
    if (view === "reports") url.searchParams.delete("delivery_date");
    if (view==="forecast" && !changed) {
      replacePageUrl(url);
    } else location.assign(url);
  }
  const picker=!result ? null : result.candidates.length>0 ? <RecordPicker records={result.candidates} active={active} market={market} select={selectCandidate}/>
    : <a className="btn" href={archiveLink(market, "day_ahead")}>查看档案</a>;
  const empty=<section className="panel empty-state"><h2>还没有预测候选</h2>
    <a className="btn" href={marketLink(market,{view:"forecast",horizon:"day_ahead",action:"generate"})}>手选参考日生成预测</a></section>;
  const locating = !!selectedHeader && !portfolio;
  const status = !result ? <QueryStatus retryLabel="重试" error={catalog.error} retry={catalog.retry}/> :
    locating ? <p role="status">正在定位预测所属业务盘…</p> :
    day && !active ? <p className="notice" role="status">{day} 没有交易员预测记录。
      <a href={marketLink(market,{view,...(report && {report})})}>查看本盘记录</a></p> :
    !active ? empty : !selectedHeader ? <p className="notice error" role="alert">当前市场和业务盘没有这条预测记录，请重新选择。
      <a href={marketLink(market,{view,...(report && {report})})}>查看本盘记录</a></p> : null;
  return {result, selectedHeader, pinned, active, portfolio, status, picker: locating ? null : picker,
    selectCandidate, retry: catalog.retry};
}
