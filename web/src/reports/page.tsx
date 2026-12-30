import { useEffect, useMemo, useRef, useState } from "react";
import { AlgorithmReports, ReportSource } from "./algorithm-sheet";
import { CandidateReports } from "./forecast-review";
import { useCandidateCatalog } from "../forecast/candidate-catalog";
import type { HistoryEntry } from "../forecast/forecast-api";
import { normalizeCatalog, type NormalizedCatalog, type RawBatchResponse } from "../forward/catalog";
import { selectBatch } from "../forward/selection";
import { endpoint } from "../operations/routes";
import { useQuery } from "../shared/api";
import { QueryStatus } from "../shared/query-status";
import { matchesScope } from "../app/route";
import { marketPresentation } from "../app/markets";
import { replacePageUrl, usePageQuery, readReportPreference, forgetReportPreference,
  type Market, type ReportKind } from "../app/navigation";
import { canonicalTraderFields, defaultEntryUsesAlgorithm, needsAlgorithmCatalog, readReportEntry,
  type TraderReportPreference } from "../app/report-entry";
import { weatherEligibility } from "../app/weather-eligibility";

type Props = {market: Market; kind: ReportKind};
type Notice = {scope: string; text: string; error?: boolean; retry?: string};

// A trader preference is only applied after the scoped candidate directory (and
// any adopted version it names) proved it still belongs to this scope.
type TraderReportsProps = Props & {
  autoPreference?: TraderReportPreference | null;
  onPreferenceExpired?: () => void;
};

function TraderReports({market, kind, autoPreference = null, onPreferenceExpired}: TraderReportsProps) {
  const params = usePageQuery();
  const portfolio = params.get("portfolio") ?? "";
  const weatherBasis = weatherEligibility({
    support: marketPresentation(market, portfolio).publicWeatherWeight,
    requested: autoPreference?.weatherBasis ?? null,
    kind,
  }).linkBasis;
  const preferred = autoPreference?.candidate ?? null;
  const {result, selectedHeader, active, picker, status} = useCandidateCatalog(market, "reports", kind, preferred);
  const candidateValid = autoPreference === null ? null :
    !!result && result.candidates.some(row => row.candidate_id === autoPreference.candidate && matchesScope(row, market, portfolio));
  const wantedVersion = autoPreference ? autoPreference.adoptionId ?? autoPreference.version : null;
  const checkHistory = !!autoPreference && candidateValid === true && wantedVersion !== null && wantedVersion !== "candidate";
  const history = useQuery<HistoryEntry[]>(checkHistory && autoPreference
    ? "/api/workbench/" + encodeURIComponent(autoPreference.candidate) + "/history" : null);
  const versionValid = !checkHistory ? null :
    history.data ? history.data.some(row => row.adoption_id === wantedVersion && row.candidate_id === autoPreference!.candidate) : null;
  const signature = autoPreference
    ? JSON.stringify([market, kind, portfolio, autoPreference.candidate, autoPreference.adoptionId, autoPreference.version]) : null;
  const handled = useRef<string | null>(null);
  useEffect(() => {
    if (!autoPreference || !signature) { handled.current = null; return; }
    if (!result || (checkHistory && (history.error || versionValid === null))) return;
    if (handled.current === signature) return;
    if (!candidateValid || (checkHistory && versionValid === false)) {
      handled.current = signature;
      onPreferenceExpired?.();
      return;
    }
    handled.current = signature;
    const fields = canonicalTraderFields({
      kind, market, portfolio, candidate: autoPreference.candidate,
      adoptionId: autoPreference.adoptionId, version: autoPreference.version,
      revision: autoPreference.revision, actualScope: autoPreference.actualScope,
      weatherBasis,
    });
    replacePageUrl(new URL("/?" + new URLSearchParams(fields), location.origin));
  }, [autoPreference, signature, result, candidateValid, checkHistory, versionValid, history.error, kind, market, portfolio, weatherBasis, onPreferenceExpired]);

  if (autoPreference) {
    // The saved target has not been applied yet: do not render another version
    // or let its response write this kind's preference.
    if (!result) return <>{status}</>;
    if (candidateValid === true && checkHistory && history.error) {
      return <p role="alert" className="notice error">核对上次采用的版本时读取失败：{history.error}
        <button type="button" onClick={history.retry}>重新核对</button></p>;
    }
    return <p role="status" className="notice">正在定位上次选择的交易员版本…</p>;
  }
  const controls = <>
    {!!result && <ReportSource kind={kind} market={market} portfolio={portfolio} day={selectedHeader?.delivery_date ?? params.get("delivery_date") ?? undefined}/>}
    {picker}
  </>;
  if (!result || status) return <>{controls}{status}</>;
  return <CandidateReports key={active} candidateId={active} market={market}
    revisions={result.settlement_revisions} kind={kind} picker={controls}/>;
}

function readableResearch(normalized: NormalizedCatalog) {
  return normalized.batches.some(batch => batch.source === "research" && batch.methods.length > 0);
}

function removeAutoEntry() {
  const url = new URL(location.href);
  if (url.searchParams.has("entry")) {
    url.searchParams.delete("entry");
    replacePageUrl(url);
  }
}

export default function ReportsPage({market, kind}: Props) {
  const query = usePageQuery();
  const portfolio = query.get("portfolio") ?? "";
  const scopeKey = JSON.stringify([market, portfolio, kind]);
  const entry = readReportEntry(query);
  const [epoch, setEpoch] = useState(0);
  const [notice, setNotice] = useState<Notice | null>(null);
  const stored = useMemo(
    () => entry.mode === "auto" ? readReportPreference(market, portfolio, kind) : null,
    [entry.mode, market, portfolio, kind, epoch],
  );
  const preference = stored?.preference ?? null;
  const hadPreference = stored?.raw != null;
  const presentation = marketPresentation(market, portfolio);
  const additional = presentation.additionalAlgorithmCatalog === "from-directory";
  const preferredWeather = weatherEligibility({
    support: presentation.publicWeatherWeight,
    requested: preference?.weatherBasis ?? null,
    kind,
  }).requestBasis;
  const requestedWeather = query.get("weather_basis");
  useEffect(() => {
    if (requestedWeather === null) return;
    const legal = weatherEligibility({
      support: presentation.publicWeatherWeight, requested: requestedWeather,
    }).linkBasis;
    if (legal === requestedWeather) return;
    const next = new URL(location.href);
    next.searchParams.delete("weather_basis");
    replacePageUrl(next);
  }, [market, portfolio, requestedWeather, presentation.publicWeatherWeight]);
  const wantsCatalog = needsAlgorithmCatalog(entry, preference, additional);
  const catalogUrl = wantsCatalog ? endpoint("forward-validation", {market, portfolio, catalog: "true"}) : null;
  const catalog = useQuery<RawBatchResponse>(catalogUrl);
  const normalized = useMemo(
    () => catalog.data ? normalizeCatalog(catalog.data, {market, portfolio}) : null,
    [catalog.data, market, portfolio],
  );
  const setScopedNotice = (next: Omit<Notice, "scope">) => setNotice({scope: scopeKey, ...next});
  const expiredNotice = () => setScopedNotice({text: "上次保存的预测偏好已失效，已重新选择。"});

  let autoTraderFallback = false;
  let autoError: "catalog" | "empty" | "empty-preference" | null = null;
  let autoAlgorithm: "preference" | "default" | null = null;
  if (entry.mode === "auto") {
    if (preference?.mode === "trader") {
      // Delegated to TraderReports: it owns the candidate/history validation.
    } else if (preference?.mode === "algorithm") {
      if (catalog.error) {
        autoTraderFallback = true;
        autoError = "catalog";
      } else if (normalized) {
        const selected = selectBatch(normalized, {kind: "id", id: preference.id, day: preference.day});
        if (selected.status === "ok") autoAlgorithm = "preference";
        else if (!additional || !readableResearch(normalized)) autoTraderFallback = true;
        // Otherwise the expiry effect below clears only this preference and
        // the next render takes the unified first-time default.
      }
    } else if (preference === null) {
      if (additional) {
        if (catalog.error) {
          autoTraderFallback = true;
          autoError = "catalog";
        } else if (normalized) {
          if (defaultEntryUsesAlgorithm(additional, readableResearch(normalized))) autoAlgorithm = "default";
          else {
            autoTraderFallback = true;
            autoError = hadPreference ? "empty-preference" : "empty";
          }
        }
      } else {
        autoTraderFallback = true;
        if (hadPreference) autoError = "empty-preference";
      }
    }
  }

  // An unparsable stored value is an expired preference too: remove only this
  // report kind's item, tell the reader and continue with the first default.
  useEffect(() => {
    if (entry.mode === "auto" && preference === null && hadPreference) {
      forgetReportPreference(market, portfolio, kind);
      expiredNotice();
      setEpoch(value => value + 1);
    }
  }, [entry.mode, preference, hadPreference, market, portfolio, kind]);

  // Concrete algorithm preference: validate against the same catalog used for
  // the report body. A missing ID/dishonest date clears only this preference.
  useEffect(() => {
    if (entry.mode !== "auto" || preference?.mode !== "algorithm" || !normalized || catalog.error) return;
    const selected = selectBatch(normalized, {kind: "id", id: preference.id, day: preference.day});
    if (selected.status === "ok") return;
    forgetReportPreference(market, portfolio, kind);
    expiredNotice();
    setEpoch(value => value + 1);
  }, [entry.mode, preference, normalized, catalog.error, market, portfolio, kind]);

  // Distinct fallbacks for a failed catalog, an empty additional source, or a
  // preference that expired without another algorithm to choose.
  useEffect(() => {
    if (entry.mode !== "auto") return;
    if (autoError === "catalog") {
      setScopedNotice({
        text: preference?.mode === "algorithm"
          ? "算法目录读取失败，暂未恢复算法偏好，已先显示交易员预测。"
          : "算法目录读取失败，已先显示交易员预测。",
        error: true, retry: location.href,
      });
    } else if (autoError === "empty" || autoError === "empty-preference") {
      setNotice(current => current && current.scope === scopeKey && current.text.includes("偏好已失效") ? current : {
        scope: scopeKey,
        text: preference?.mode === "algorithm"
          ? "本盘没有可用于回退的附加算法留样，已重新选择交易员预测。"
          : "本盘目录没有附加算法留样，已显示交易员预测。",
      });
    }
    if (autoTraderFallback) removeAutoEntry();
  }, [entry.mode, autoTraderFallback, autoError, preference, scopeKey]);

  // Plain trader paths never keep the automatic-entry marker in history.
  useEffect(() => {
    if (entry.mode === "trader" && query.has("entry")) removeAutoEntry();
  }, [entry.mode, query]);

  const visibleNotice = notice?.scope === scopeKey ? notice : null;
  let content: React.ReactNode;
  if (entry.mode === "algorithm") {
    content = <AlgorithmReports market={market} kind={kind} portfolio={portfolio} intent={entry.intent}
      catalog={catalog} normalized={normalized}/>;
  } else if (entry.mode === "trader") {
    content = <TraderReports market={market} kind={kind}/>;
  } else if (preference?.mode === "trader") {
    content = <TraderReports market={market} kind={kind} autoPreference={preference}
      onPreferenceExpired={() => {
        forgetReportPreference(market, portfolio, kind);
        expiredNotice();
        setEpoch(value => value + 1);
      }}/>;
  } else if (autoAlgorithm === "preference" && preference?.mode === "algorithm") {
    content = <AlgorithmReports market={market} kind={kind} portfolio={portfolio}
      intent={{kind: "id", id: preference.id, day: preference.day}} catalog={catalog} normalized={normalized}
      preferredWeather={preferredWeather}/>;
  } else if (autoAlgorithm === "default") {
    content = <AlgorithmReports market={market} kind={kind} portfolio={portfolio}
      intent={{kind: "latest", day: null, source: "research"}} catalog={catalog} normalized={normalized}/>;
  } else if (autoTraderFallback) {
    content = <TraderReports market={market} kind={kind}/>;
  } else {
    content = <QueryStatus error={catalog.error} retry={catalog.retry} loading="正在读取算法留样…"/>;
  }
  return <main className="forecast-workspace report-workspace">
    <h1 className="visually-hidden">{kind === "review" ? "复盘日报" : "预测日报"}</h1>
    {visibleNotice && <p className={"notice" + (visibleNotice.error ? " error" : "")}
      role={visibleNotice.error ? "alert" : "status"}>{visibleNotice.text}
      {visibleNotice.retry && <> <a href={visibleNotice.retry}>重试自动选择</a></>}</p>}
    {content}
  </main>;
}
