import { desktop, Setup } from "./app/desktop";
import { lazy, Suspense, useEffect } from "react";
import { createRoot } from "react-dom/client";
import { loadMarkets, marketInfo, workbenchMarkets, type Market } from "./app/markets";
import { mirror, settlementFileUrl, useQuery } from "./shared/api";
import "./style.css";
import { MarketBoard, Monitor } from "./monitor/monitor";
import "./workspace.css";
import { isMarket, marketLink, replacePageUrl, usePageQuery } from "./app/navigation";
import { WorkbenchNav } from "./app/sidebar";
import { PortfolioArea } from "./app/portfolio";
import { isOperation, matchesScope, portfolioMode, readRoute, switchScope } from "./app/route";
import { readReportEntry } from "./app/report-entry";
import { navigationGroups } from "./app/links";

const Scheduled = lazy(() => import("./reports/scheduled"));
const ReportsPage = lazy(() => import("./reports/page"));
const SettlementPage = lazy(() => import("./settlements/page"));
const Operations = lazy(() => import("./operations"));
const ForecastArchive = lazy(() => import("./forecast/forecast-archive").then(m => ({default:m.ForecastArchive})));
const UserProfiles = lazy(() => import("./profiles/user-profiles").then(m => ({default:m.UserProfiles})));
const ProcessedSamples = lazy(() => import("./settlements/source-samples").then(m => ({default:m.ProcessedSamples})));
const ForecastWorkbench = lazy(() => import("./forecast/workspace").then(m => ({ default: m.ForecastWorkbench })));
const PeriodWorkspace = lazy(() => import("./forecast/periods").then(m => ({ default: m.PeriodWorkspace })));
const ModelDatasets = lazy(() => import("./modeling/model-datasets").then(m => ({ default: m.ModelDatasets })));
const UpstreamData = lazy(() => import("./upstream/upstream-data").then(m => ({ default: m.UpstreamData })));

function BusinessPage({market, route, query}: {
  market: Market; route: ReturnType<typeof readRoute>; query: URLSearchParams;
}) {
  const {view, horizon, sampleTab, monitorUsers, requestedTab, review} = route;
  if (isOperation(view)) return <Operations market={market} view={view}/>;
  switch (view) {
    case "profiles": return <UserProfiles market={market}/>;
    case "settlements": return <SettlementPage market={market}/>;
    case "upstream": return marketInfo(market)?.upstream ? <UpstreamData market={market}/> : <main><p className="notice">该市场尚未接入团队数据平台。</p></main>;
    case "archive": return <ForecastArchive market={market}/>;
    case "monitor":
      return <main>{monitorUsers || (query.has("revision") && requestedTab !== "records")
        ? <Monitor market={market} users={monitorUsers}/> : <MarketBoard market={market}/>}</main>;
    case "reports":
      if (query.get("scheduled")==="1" && query.get("delivery_date") && query.get("portfolio")) {
        return <Scheduled market={market} portfolio={query.get("portfolio")!} date={query.get("delivery_date")!}
          kind={review ? "review" : "forecast"}/>;
      }
      return <ReportsPage market={market} kind={review ? "review" : "forecast"}/>;
    case "samples":
      if (sampleTab === "processing") return <ProcessedSamples market={market}/>;
      if (sampleTab === "datasets") return <ModelDatasets market={market}/>;
      return <ForecastWorkbench market={market} view="samples"/>;
    case "forecast":
      return horizon === "day_ahead" ? <ForecastWorkbench market={market}/> :
        <PeriodWorkspace market={market} horizon={horizon}/>;
  }
}

function App({market, query}: {market: Market; query: URLSearchParams}) {
  const route = readRoute(query);
  const {view, title, horizon, oldSampleLink} = route;
  const groups = navigationGroups(market, query, route);
  const currentSection = groups.flatMap(group => group.links).find(link => link.active && link.tabs);
  useEffect(() => {
    if (oldSampleLink) {
      const url = new URL(location.href);
      url.searchParams.set("view","settlements");
      url.searchParams.set("market",market);
      url.searchParams.delete("tab");
      replacePageUrl(url);
    }
  }, [oldSampleLink,market]);
  useEffect(() => { document.title = title + " · Gridline"; }, [title]);
  function changeMarket(next: string) {
    location.assign(isMarket(next) ? switchScope(query, next) : marketLink(next));
  }
  // Operations keeps its market directory mounted and keys its desk by portfolio, date and revision.
  const pageKey = isOperation(view) ? view : JSON.stringify([view, query.get("portfolio"), horizon]);
  return <div className="workbench-layout">
    <PortfolioArea market={market} navigation={portfolio=><WorkbenchNav market={market} groups={groups} changeMarket={changeMarket} portfolio={portfolio}/>}
      mode={isOperation(view) ? null : portfolioMode(view, route.pinned, route.sampleTab)}>
      <div className="workbench-content">
        {mirror && <aside className="mirror-notice"><strong>只读工作台</strong>
          <span>可查看已保存的资料与预测。同步、生成、修改和采用已关闭。</span>
        </aside>}
        {currentSection && <nav className="section-tabs" aria-label={currentSection.label}>
          {currentSection.tabs?.map(tab => <a key={tab.label} href={tab.active ? currentSection.href : tab.href}
            aria-current={tab.active ? "page" : undefined}>{tab.label}</a>)}
        </nav>}
        <Suspense key={pageKey} fallback={<p className="notice" role="status">正在加载{title}…</p>}>
          <BusinessPage market={market} route={route} query={query}/>
        </Suspense>
      </div>
    </PortfolioArea>
  </div>;
}

function VersionMarket({path, adoption, requested}: {path: string; adoption: boolean; requested: string | null}) {
  const version = useQuery<{market: string; portfolio?: string; candidate_id?: string}>(path);
  const market = version.data?.market;
  const candidate = version.data?.candidate_id;
  const portfolio = usePageQuery().get("portfolio");
  const mismatch = version.data && !matchesScope(version.data, requested, portfolio);
  useEffect(() => {
    if (!market || !isMarket(market) || mismatch || (adoption && !candidate)) return;
    const url = new URL(location.href);
    url.searchParams.set("market", market);
    if (version.data?.portfolio && !url.searchParams.get("portfolio")) url.searchParams.set("portfolio", version.data.portfolio);
    if (adoption && candidate) url.searchParams.set("candidate", candidate);
    location.replace(url);
  }, [market, candidate, adoption, mismatch, version.data]);
  if (version.error || mismatch || (version.data && (!isMarket(market ?? null) || (adoption && !candidate)))) {
    return <main><p className="notice error" role="alert">{version.error || "指定版本与工作市场或业务盘不匹配。"}
      {" "}<a href={marketLink(isMarket(requested) ? requested : workbenchMarkets()[0].code,{view:"forecast"})}>返回预测工作台</a></p></main>;
  }
  return <main><p className="notice" role="status">正在定位版本所属市场…</p></main>;
}

function WorkbenchRoute() {
  const query = usePageQuery();
  const market = query.get("market");
  if (market !== null && !isMarket(market)) {
    const info = marketInfo(market);
    return <main><section className="notice">
      {info ? <form method="get">
        <h1>{info.name}市场 · 原件核查</h1>
        <input type="hidden" name="market" value={info.code}/>
        <label>原件指纹 <input name="source" required pattern="[0-9a-f]{64}" defaultValue={query.get("source") ?? ""}/></label>
        <button className="btn">定位原件</button>
        {/^[0-9a-f]{64}$/.test(query.get("source") ?? "") &&
          <a href={settlementFileUrl(info.code, query.get("source")!)}>下载并核对原件</a>}
      </form> : <p role="alert">当前市场尚未接入。</p>}
      {workbenchMarkets().map(m => <a key={m.code} href={marketLink(m.code)}>打开{m.name}工作台 </a>)}
    </section></main>;
  }
  const adoption = query.get("adoption_id");
  if (query.get("view") === "reports" && readReportEntry(query).mode === "trader" && adoption && !query.get("candidate"))
    return <VersionMarket path={"/api/adoptions/" + encodeURIComponent(adoption)} adoption requested={market}/>;
  if (!market) {
    for (const [param, prefix] of [["period","/api/period-forecasts/"], ["dataset","/api/model-datasets/"], ["candidate","/api/forecasts/"]]) {
      const id = query.get(param);
      if (id) return <VersionMarket path={prefix + encodeURIComponent(id)} adoption={false} requested={null}/>;
    }
  }
  const active = market ?? workbenchMarkets()[0].code;
  return <App key={active} market={active} query={query}/>;
}

const root = createRoot(document.getElementById("root")!);
if (desktop === "setup") root.render(<Setup/>);
else {
  root.render(<main><p className="notice" role="status">正在读取市场目录…</p></main>);
  loadMarkets().then(() => root.render(<WorkbenchRoute />)).catch(error => {
    root.render(<main><p className="notice error" role="alert">市场目录加载失败。{error.message}
      <button className="btn" onClick={() => location.reload()}>重新加载</button></p></main>);
  });
}
