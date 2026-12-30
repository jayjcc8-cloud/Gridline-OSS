import { useSyncExternalStore } from "react";
import { marketInfo, marketPresentation, workbenchMarkets, type Market } from "./markets";
import {
  canonicalAlgorithmFields, canonicalTraderFields, clearReportPreference as clearStoredReportPreference,
  loadReportPreference as loadStoredReportPreference, loadTraderPreference as loadStoredTraderPreference,
  reportFields, searchString, storeReportPreference as storeStoredReportPreference, traderReportContext,
  type ReportKind,
} from "./report-entry";
import { switchScope, type ForecastHorizon } from "./route";
import { weatherEligibility } from "./weather-eligibility";

export { forecastHorizons, type ForecastHorizon } from "./route";
export type { ReportKind, ReportPreference } from "./report-entry";

export type { Market };

export function isMarket(value: string | null): value is Market {
  return value !== null && marketInfo(value)?.workbench === true;
}

export function marketLink(market: string, fields: Record<string, string> | URLSearchParams = {}) {
  const params = new URLSearchParams(fields);
  params.set("market", market);
  const portfolio = currentPortfolio(market);
  if (portfolio && !params.has("portfolio")) params.set("portfolio", portfolio);
  if (!params.get("portfolio")) params.delete("portfolio");
  return "/?" + params;
}

export function currentPortfolio(market: string) {
  const q = new URLSearchParams(location.search);
  return (q.get("market") ?? workbenchMarkets()[0].code) === market ? q.get("portfolio") || "" : "";
}

export function portfolioParams(market: string) {
  const portfolio = currentPortfolio(market);
  return new URLSearchParams({market, ...(portfolio && {portfolio})});
}

export function changePortfolio(portfolio: string) {
  const current = new URLSearchParams(location.search);
  location.assign(switchScope(current, current.get("market") ?? workbenchMarkets()[0].code, portfolio));
}

export function reportLink(kind: ReportKind, current: URLSearchParams, market: string) {
  const portfolio = current.get("portfolio") || currentPortfolio(market);
  const weatherAllowed = weatherEligibility({
    support: marketPresentation(market, portfolio).publicWeatherWeight,
    requested: current.get("weather_basis"),
  }).linkBasis !== null;
  return marketLink(market, reportFields(kind, current, {weatherAllowed}));
}

type Preference = "candidate" | "archive" | `period.${ForecastHorizon}`;

function preferenceKey(market: string, key: Preference, portfolio = currentPortfolio(market)) {
  return "workbench.nav." + JSON.stringify([market, portfolio, key]);
}

export function navigationPreference(market: string, key: Preference) {
  try {
    const saved = sessionStorage.getItem(preferenceKey(market, key));
    // The all-portfolios archive keeps only date filters and group coordinates.
    return saved ?? (key === "archive" ? sessionStorage.getItem(preferenceKey(market, key, "")) : null);
  } catch { return null; }
}

export function saveNavigationPreference(market: string, key: Preference, value: string) {
  try {
    sessionStorage.setItem(preferenceKey(market, key), value);
  } catch { /* The URL remains usable without storage. */ }
}

// Report preferences are scoped by market, portfolio and report kind. Only a
// report that was actually located is stored; clearing one kind never touches
// the other kind or a saved trader target.
export function readReportPreference(market: string, portfolio: string, kind: ReportKind) {
  try { return loadStoredReportPreference(sessionStorage, {market, portfolio, kind}); } catch { return null; }
}

export function writeReportPreference(market: string, portfolio: string, kind: ReportKind, canonicalSearch: string) {
  try { return storeStoredReportPreference(sessionStorage, {market, portfolio, kind}, canonicalSearch); } catch { return null; }
}

export function forgetReportPreference(market: string, portfolio: string, kind: ReportKind) {
  try { clearStoredReportPreference(sessionStorage, {market, portfolio, kind}); } catch { /* no storage */ }
}

/** Explicit trader switch target: same kind first, then the legacy shared key. */
export function traderReportPreference(market: string, portfolio: string, kind: ReportKind): string | null {
  try { return loadStoredTraderPreference(sessionStorage, {market, portfolio, kind}); } catch { return null; }
}

export function archiveGroupKey(horizon: ForecastHorizon, start: string, end = start) {
  return [horizon, start, end].join("/");
}

export function archiveLink(market: Market, horizon?: ForecastHorizon, start?: string, end = start) {
  const params = new URLSearchParams({view: "archive"});
  if (horizon) {
    params.set("horizon", horizon);
    if (start) params.set("group", archiveGroupKey(horizon, start, end));
  } else {
    const last = new URLSearchParams(navigationPreference(market, "archive") ?? "");
    for (const key of ["horizon", "date", "date_end", "adopted", "group", "page"]) {
      const value = last.get(key);
      if (value) params.set(key, value);
    }
  }
  return marketLink(market, params);
}

function subscribe(notify: () => void) {
  window.addEventListener("popstate", notify);
  window.addEventListener("workbench-location", notify);
  return () => {
    window.removeEventListener("popstate", notify);
    window.removeEventListener("workbench-location", notify);
  };
}

export function usePageQuery() {
  return new URLSearchParams(useSyncExternalStore(subscribe, () => location.search));
}

export function pushPageUrl(next: string) {
  history.pushState(null, "", next);
  window.dispatchEvent(new Event("workbench-location"));
}

export function replacePageUrl(next: string | URL) {
  const target = new URL(next, location.href);
  if (target.href === location.href) return;
  const current = new URLSearchParams(location.search);
  const sameScope = ["market", "portfolio"].every(key => current.get(key) === target.searchParams.get(key));
  history.replaceState(sameScope ? history.state : null, "", next);
  window.dispatchEvent(new Event("workbench-location"));
}

export function updatePageQuery(fields: Record<string, string>, url = new URL(location.href)) {
  for (const [key, value] of Object.entries(fields)) {
    if (value) url.searchParams.set(key, value);
    else url.searchParams.delete(key);
  }
  replacePageUrl(url);
}

type PinnedReport =
  | {market:string; algorithm_id:string; portfolio?:string; delivery_date?:string; report_type?:ReportKind}
  | {market:string; candidate_id:string; adoption_id:string|null; settlement_revision?:number|null;
      portfolio?:string; delivery_date?:string; report_type?:ReportKind; actual_scope?:string};

export function pinnedReportUrl(report: PinnedReport, kind?: ReportKind) {
  const current = new URL(location.href);
  const params = current.searchParams;
  const requested = params.get("report");
  const inferred: ReportKind = requested === "review" ||
    (requested === null && params.get("view") === "reports" && params.has("revision") && !params.has("algorithm"))
    ? "review" : "forecast";
  const reportKind: ReportKind = kind ?? report.report_type ?? inferred;
  const portfolio = report.portfolio ?? params.get("portfolio") ?? "";
  const weatherBasis = weatherEligibility({
    support: marketPresentation(report.market, portfolio).publicWeatherWeight,
    requested: params.get("weather_basis"),
  }).linkBasis;
  let fields: Record<string, string>;
  if ("algorithm_id" in report) {
    fields = canonicalAlgorithmFields({
      kind: reportKind, market: report.market, portfolio, algorithmId: report.algorithm_id,
      day: report.delivery_date, weatherBasis,
    });
  } else {
    fields = canonicalTraderFields({
      kind: reportKind, market: report.market, portfolio, candidate: report.candidate_id, day: report.delivery_date,
      adoptionId: report.adoption_id, version: report.adoption_id ? null : "candidate",
      revision: report.settlement_revision ?? null,
      actualScope: report.actual_scope ?? params.get("actual_scope"),
      weatherBasis,
    });
  }
  // Reference-day selection, settlement drill-down user/hour and similar
  // page context are not report identity. Keep the legal context for both
  // trader and algorithm targets; weather normalization above only drops an
  // unsupported or illegal weather_basis.
  Object.assign(fields, traderReportContext(params));
  return new URL("/" + searchString(fields), current.origin);
}

export function sampleLink(candidate: {candidate_id: string; market: string; portfolio?: string}, hour: number, user?: string) {
  return marketLink(candidate.market, {view: "samples", tab: "selection", candidate: candidate.candidate_id,
    ...(candidate.portfolio && {portfolio: candidate.portfolio}), hour: String(hour), ...(user && {user})});
}

export function settlementLink(market: string, date: string, revision: number, user: string, hour: number, candidate?: string) {
  const current = new URLSearchParams(location.search);
  const pinned = candidate ?? (current.get("market") === market && current.get("candidate"));
  return marketLink(market, {view: "settlements", date, user, revision: String(revision), hour: String(hour),
    ...(pinned && {candidate:pinned})});
}
