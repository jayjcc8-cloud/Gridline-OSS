import { readReportEntry } from "./report-entry.ts";

export const operationTitles = {
  rosters: "代理名单",
  quality: "数据质量",
  "load-patterns": "用电画像",
  benchmarks: "自动预测与回测",
  delivery: "交付总览",
  positions: "电量持仓",
  exposure: "分时敞口",
  actuals: "实绩展示",
  performance: "预测表现",
  audit: "资料与操作记录",
};
export type Operation = keyof typeof operationTitles;
export function isOperation(view: string): view is Operation {
  return Object.hasOwn(operationTitles, view);
}

export const forecastHorizons = {day_ahead: "日前预测", multi_day: "多日预测", monthly: "月度预测", annual: "年度预测"};
export type ForecastHorizon = keyof typeof forecastHorizons;

const pages = {...operationTitles, profiles:"用户档案", forecast:"负荷预测", archive:"预测档案", monitor:"日常监控", samples:"样本库", settlements:"结算实绩", reports:"日报", upstream:"上游数据"};
export const sampleTitles = {processing:"预测样本库", datasets:"建模数据集", selection:"预测选样记录"};

export function readRoute(query: URLSearchParams) {
  const hasForecast = ["candidate", "horizon", "action", "period"].some(key=>query.has(key));
  const defaultView = query.has("date") && query.has("revision") ? "settlements" : hasForecast ? "forecast" : "monitor";
  const requested = query.get("view") ?? defaultView;
  const requestedTab = query.get("tab") ?? "";
  const sampleTab = Object.hasOwn(sampleTitles, requestedTab) ? requestedTab as keyof typeof sampleTitles : "selection";
  const oldSampleLink = requested === "samples" && !Object.hasOwn(sampleTitles,requestedTab) && (!!requestedTab || !query.has("candidate"));
  const view = oldSampleLink ? "settlements" : Object.hasOwn(pages, requested) ? requested as keyof typeof pages : "forecast";
  const key = query.get("horizon") ?? "";
  const horizon = Object.hasOwn(forecastHorizons, key) ? key as keyof typeof forecastHorizons : "day_ahead";
  const review = query.get("report") === "review" || (!query.has("report") && query.has("revision") && view === "reports");
  const monitorUsers = requestedTab === "users" || (!requestedTab && query.has("user"));
  const candidate = query.get("candidate");
  const pinned = view === "forecast" && horizon !== "day_ahead" ? !!query.get("period") :
    !!candidate && (view === "forecast" || (view === "reports" && readReportEntry(query).mode === "trader") || (view === "samples" && sampleTab === "selection"));
  const day = (view === "monitor" || view === "settlements") && query.get("date");
  const selectedDate: Record<string,string> = day ? {date: day} : {};
  const title = view === "reports" ? (review ? "复盘日报" : "预测日报") : view === "forecast" ? forecastHorizons[horizon] :
    view === "monitor" ? (monitorUsers ? "用户监控" : "市场看板") :
    view === "samples" ? sampleTitles[sampleTab] : pages[view];
  return {view, requestedTab, sampleTab, oldSampleLink, horizon, review, monitorUsers, candidate, pinned, selectedDate, title};
}

// Only carry filters that have the same meaning in the destination. All IDs belong to their original scope.
export function switchScope(query: URLSearchParams, market: string, portfolio = "") {
  const {view, selectedDate, horizon, requestedTab, sampleTab, monitorUsers, review} = readRoute(query);
  const fields: Record<string, string> = {view, market, ...selectedDate};
  if (portfolio) fields.portfolio = portfolio;
  function keep(...keys: string[]) {
    for (const key of keys) {
      const value = query.get(key);
      if (value) fields[key] = value;
    }
  }
  if (isOperation(view) && view !== "audit") keep("day");
  switch (view) {
    case "load-patterns": keep("processed", "cutoff"); break;
    case "benchmarks": keep("processed", "comparison", "days", "delivery"); break;
    case "rosters": keep("target"); break;
    case "quality":
    case "performance":
    case "actuals": keep("days"); break;
    case "forecast": fields.horizon = horizon; break;
    case "archive": keep("horizon", "date", "date_end", "adopted"); break;
    case "profiles":
      if (requestedTab === "weights") fields.tab = "weights";
      break;
    case "samples":
      fields.tab = sampleTab;
      if (sampleTab === "processing") {
        keep("start_date", "end_date", "roster_date", "cutoff");
        fields.scope = query.get("scope") === "observed" ? "observed" : "roster";
      }
      break;
    case "monitor":
      if (monitorUsers) fields.tab = "users";
      break;
    case "reports":
      fields.report = review ? "review" : "forecast";
      keep("delivery_date");
      break;
  }
  return "/?" + new URLSearchParams(fields);
}

export type PortfolioMode = "required" | "archive" | "history" | "rosters" | "audit";

export function portfolioMode(view: keyof typeof pages, pinned = false, sampleTab?: keyof typeof sampleTitles): PortfolioMode | null {
  if (view === "monitor" || view === "settlements" || view === "upstream" || (view === "samples" && sampleTab === "datasets")) return null;
  if (view === "archive" || view === "audit" || view === "rosters") return view;
  return pinned ? "history" : "required";
}

export function resolvePortfolio(mode: PortfolioMode | null, requested: string, portfolios: string[]) {
  // Archived versions may predate the directory. Their catalog verifies ownership.
  if (!mode || mode === "audit" || mode === "archive" || mode === "history") return {};
  if (requested) {
    if (mode !== "rosters" && !portfolios.includes(requested)) return {error: "本省尚未登记该业务盘，请核对名单或重新选择。"};
    return {};
  }
  if (portfolios.length === 1) return {auto: portfolios[0]};
  return {notice: portfolios.length ? "本省有多个业务盘，请先选择。" : "请在「代理名单」新增业务盘并导入首份全量名单。"};
}

export function matchesScope(owner: {market: string; portfolio?: string | null}, market: string | null, portfolio: string | null) {
  return (!market || owner.market === market) && (!portfolio || owner.portfolio === portfolio);
}
