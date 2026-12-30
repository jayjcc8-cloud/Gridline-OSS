import type { Market } from "./markets";
import { marketInfo, marketPresentation } from "./markets";
import { archiveLink, currentPortfolio, forecastHorizons, marketLink, navigationPreference, type ForecastHorizon } from "./navigation";
import { sidebarReportFields } from "./report-entry";
import { operationTitles, sampleTitles, type Operation, type readRoute } from "./route";
import type { NavigationGroup, NavigationLink } from "./sidebar";
import { weatherEligibility } from "./weather-eligibility";

export function navigationGroups(market: Market, query: URLSearchParams, route: ReturnType<typeof readRoute>): NavigationGroup[] {
  const {view, selectedDate, candidate, monitorUsers, sampleTab, review} = route;
  const revision = (view === "monitor" || view === "settlements") && query.get("revision");
  const settlementContext = {...selectedDate, ...(revision && {revision})};
  const userContext: Record<string,string> = {};
  if (view === "settlements" || view === "monitor") {
    for (const key of ["user","hour"]) {
      const value = query.get(key);
      if (value) userContext[key] = value;
    }
  }
  const forecastContext: Record<string,string> = {};
  if (candidate) {
    forecastContext.candidate = candidate;
    for (const key of ["adoption_id", "version"]) {
      const value = query.get(key);
      if (value) forecastContext[key] = value;
    }
  }
  const pageLink = (fields: Record<string,string>) => marketLink(market, {...fields, ...forecastContext});
  function navigationReport(kind: "forecast" | "review") {
    // Every market uses the same entry: existing report context, or the
    // report container's unified preference/first-time automatic selection.
    const portfolio = query.get("portfolio") || currentPortfolio(market);
    const weatherAllowed = weatherEligibility({
      support: marketPresentation(market, portfolio).publicWeatherWeight,
      requested: query.get("weather_basis"),
    }).linkBasis !== null;
    return marketLink(market, sidebarReportFields(kind, query, {weatherAllowed}));
  }
  function operation(key: Operation) {
    const fields: Record<string,string> = {view:key};
    if (key === "load-patterns") Object.assign(fields, forecastContext);
    const deliveryViews = ["delivery", "positions", "exposure"];
    if (deliveryViews.includes(key)) {
      const day = deliveryViews.includes(view) ? query.get("day") :
        view === "reports" ? query.get("delivery_date") : selectedDate.date;
      if (day) fields.day = day;
    }
    return {label:operationTitles[key], href:marketLink(market,view === key ? query : fields), active:view===key};
  }
  function forecastLink(horizon: ForecastHorizon) {
    const fields: Record<string, string> = {view: "forecast", horizon};
    if (horizon === "day_ahead") {
      const last = candidate || navigationPreference(market, "candidate");
      if (last) fields.candidate = last;
    } else {
      const saved = new URLSearchParams(navigationPreference(market, `period.${horizon}`) ?? "");
      const period = saved.get("period"), date = saved.get("date");
      if (period) {
        fields.period = period;
        if (date) fields.date = date;
      }
    }
    return {label: forecastHorizons[horizon], href: pageLink(fields), active: view === "forecast" && route.horizon === horizon};
  }
  function section(label: string, tabs: NavigationLink[]) {
    const current = tabs.find(tab => tab.active);
    return {label, href:current ? marketLink(market, query) : tabs[0].href, active:!!current, tabs};
  }
  return [
    {title: "市场监控", links: [
      {label:"市场看板", href:marketLink(market,{view:"monitor", ...selectedDate}), active:view==="monitor" && !monitorUsers},
      {label:"用户档案与监控", href:pageLink({view:"profiles", ...settlementContext, ...userContext}), active:view==="profiles" || (view==="monitor" && monitorUsers)},
      operation("actuals"),
    ]},
    {title: "预测中心", links: [section("预测工作流", [
      ...(Object.keys(forecastHorizons) as ForecastHorizon[]).map(forecastLink),
      {label: "预测档案", href: archiveLink(market), active: view === "archive"},
    ])]},
    {title: "交付工作台", links: [operation("delivery"), operation("positions"), operation("exposure")]},
    {title: "复盘分析", links: [
      {label:"预测日报", href:navigationReport("forecast"), active:view==="reports" && !review},
      {label:"复盘日报", href:navigationReport("review"), active:view==="reports" && review},
      operation("performance"),
    ]},
    {title: "客户与数据", links: [
      operation("rosters"), operation("quality"),
      {label:"结算实绩", href:pageLink({view:"settlements", ...settlementContext}), active:view==="settlements"},
      ...(marketInfo(market)?.upstream ? [{label:"上游数据", href:pageLink({view:"upstream"}), active:view==="upstream"}] : []),
      operation("audit"),
    ]},
    {title: "研究中心", links: [
      section("样本与建模", [...Object.entries(sampleTitles).map(([key,label]) => ({
        label, href:pageLink({view:"samples", tab:key}), active:view==="samples" && sampleTab===key,
      })), operation("load-patterns")]),
      operation("benchmarks"),
    ]},
  ];
}
