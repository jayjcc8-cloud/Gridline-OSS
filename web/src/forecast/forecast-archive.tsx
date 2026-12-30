import { useEffect, useMemo } from "react";
import { mwh, useQuery, type Value } from "../shared/api";
import { ArchiveDatePicker } from "../shared/archive-date-picker";
import { prettyDateTime } from "../shared/time";
import { forecastMethodName, forecastWeightName, labelMode, portfolioName } from "./forecast-api";
import type { Header, HistoryEntry } from "./forecast-api";
import { referencePlanText } from "./reference-plan";
import { archiveGroupKey, forecastHorizons, marketLink, portfolioParams, reportLink, updatePageQuery, saveNavigationPreference, usePageQuery } from "../app/navigation";
import type { ForecastHorizon, Market } from "../app/navigation";
import type { PeriodHeader } from "./periods";
import "./forecast-archive.css";

type DailyRecord = Header & {observed_mwh: Value; total_mwh: Value; settlement_revision: number};
type DailyArchive = {candidates: DailyRecord[]; adoptions: HistoryEntry[]};
type Version = {id: string; saved: string} & (
  {kind: "daily"; source: DailyRecord; number: number; adoption?: HistoryEntry} | {kind: "period"; source: PeriodHeader}
);
type DeliveryGroup = {key: string; horizon: ForecastHorizon; start: string; end: string; versions: Version[]};
const pageSize = 10;

function deliveryGroups(daily: DailyArchive | undefined, periods: PeriodHeader[] | undefined,
  horizon: string, adopted: boolean) {
  const groups = new Map<string, DeliveryGroup>();
  function add(type: ForecastHorizon, start: string, end: string, version: Version) {
    if (horizon && horizon !== type) return;
    if (adopted && !(version.kind === "daily" && version.adoption)) return;
    const key = archiveGroupKey(type, start, end);
    const group: DeliveryGroup = groups.get(key) ?? {key, horizon: type, start, end, versions: []};
    group.versions.push(version);
    groups.set(key, group);
  }
  const candidateRows = new Map<string, Extract<Version, {kind: "daily"}>>();
  const numbers = new Map<string, number>();
  for (const source of [...(daily?.candidates ?? [])].reverse()) {
    const key = JSON.stringify([source.portfolio, source.delivery_date]);
    const number = (numbers.get(key) ?? 0) + 1;
    numbers.set(key, number);
    const row = {kind: "daily" as const, source, number, id: source.candidate_id, saved: source.generated_at};
    candidateRows.set(row.id, row);
    add("day_ahead", source.delivery_date, source.delivery_date, row);
  }
  for (const adoption of daily?.adoptions ?? []) {
    const row = candidateRows.get(adoption.candidate_id);
    if (row) add("day_ahead", row.source.delivery_date, row.source.delivery_date,
      {...row, adoption, id: adoption.adoption_id, saved: adoption.confirmed_at});
  }
  for (const source of periods ?? []) {
    add(source.horizon, source.start_date, source.end_date, {kind: "period", source, id: source.period_id, saved: source.generated_at});
  }
  const newestFirst = (a: Version, b: Version) => Date.parse(b.saved) - Date.parse(a.saved);
  for (const group of groups.values()) group.versions.sort(newestFirst);
  return [...groups.values()].sort((a,b) => newestFirst(a.versions[0], b.versions[0]) || a.key.localeCompare(b.key));
}

function VersionRow({version, market, date}: {version: Version; market: Market; date: string}) {
  const source = version.source;
  const adoption = version.kind === "daily" ? version.adoption : undefined;
  const corrected = version.kind === "daily" && !!version.source.correction_of;
  const status = adoption ? (adoption.is_current ? "当前" : "历史") + labelMode(adoption.mode) + "采用" :
    version.kind === "daily" ? (corrected ? "名单修正 · " : "") + "第 " + version.number + " 版候选稿" :
    version.source.parent_period_id ? "逐户调量版" : "基础预测";
  const totals = version.kind === "period" ? version.source.summary : version.source;
  const amount = adoption ? adoption.total_mwh : totals.total_mwh ?? totals.observed_mwh;
  const references = version.kind === "daily" ? version.source.reference_dates : null;
  const ids = version.kind === "daily" ? new URLSearchParams({portfolio: source.portfolio, candidate: version.source.candidate_id,
    ...(adoption ? {adoption_id: adoption.adoption_id} : {version: "candidate"})}) : null;
  return <li className="archive-version">
    <div className="archive-version-body">
      <div className="archive-version-title"><strong data-current={adoption?.is_current}>{status}</strong>
        <span>{portfolioName(source.portfolio)}</span><span>{forecastMethodName(source.method)}</span>
        {adoption && version.kind === "daily" && <span>来自第 {version.number} 版候选稿</span>}</div>
      <div className="archive-version-meta">
        <span>{adoption ? adoption.actor + " 确认" : "保存"} {prettyDateTime(version.saved, true)}</span>
        <span>资料截止 {prettyDateTime(source.cutoff, true)}</span><span>样本结算修订 {source.settlement_revision}</span>
        {corrected && <span>剔除 {version.source.correction_excluded ?? 0} 户 · 补入名单 {version.source.correction_added ?? 0} 户{version.source.zeroed ? ` · 置零 ${version.source.zeroed} 户` : ""}{version.source.roster_evidence?.retrospective ? " · 事后名单修正" : ""}</span>}
        {version.kind === "daily" && forecastWeightName(version.source) && <span>{forecastWeightName(version.source)}</span>}
      </div>
      {version.kind === "daily" && version.source.reference_segments?.length
        ? <p className="archive-references">分段参考日 {referencePlanText(version.source.reference_segments)}</p>
        : !!references?.length && (references.length <= 4
        ? <p className="archive-references">参考日 {references.join("、")}</p>
        : <details className="archive-references"><summary>参考日（{references.length} 天）</summary>{references.join("、")}</details>)}
    </div>
    <div className="archive-version-tail">
      <div><span>{adoption ? "采用电量" : totals.total_mwh == null ? "已覆盖电量" : "预测电量"}</span> <b>{mwh(amount)}</b> MWh</div>
      <div className="archive-actions">{version.kind === "daily" && ids ? <>
        <a href={reportLink("forecast", ids, market)}>预测日报</a><a href={reportLink("review", ids, market)}>复盘日报</a>
        {!adoption && <a href={marketLink(market, {view: "forecast", horizon: "day_ahead", portfolio: source.portfolio, candidate: version.source.candidate_id})}>打开工作台</a>}
      </> : version.kind === "period" && <a href={marketLink(market, {view: "forecast", horizon: version.source.horizon,
        portfolio: source.portfolio, period: version.id, ...(date && {date})})}>查看分日明细</a>}</div>
    </div>
  </li>;
}

export function ForecastArchive({market}: {market: Market}) {
  const query = usePageQuery();
  const search = query.toString();
  useEffect(() => { saveNavigationPreference(market, "archive", search); }, [market, search]);
  const params = portfolioParams(market);
  const daily = useQuery<DailyArchive>("/api/forecasts?" + params + "&view=archive");
  const periods = useQuery<PeriodHeader[]>("/api/period-forecasts?" + params);
  const selectedType = query.get("horizon") ?? "";
  const horizon = Object.hasOwn(forecastHorizons, selectedType) ? selectedType : "";
  const date = query.get("date") ?? "";
  const end = date ? query.get("date_end") || date : "";
  const showDaily = !horizon || horizon === "day_ahead";
  const adopted = showDaily && query.get("adopted") === "1";
  const showPeriods = !adopted && horizon !== "day_ahead";
  const filteredGroups = useMemo(() => deliveryGroups(daily.data, periods.data, horizon, adopted),
    [daily.data, periods.data, horizon, adopted]);
  const dateCounts = useMemo(() => {
    const counts = new Map<string, number>();
    for (const {start, end, versions} of filteredGroups) {
      const last = Date.parse(end);
      for (let t = Date.parse(start); t <= last; t += 86_400_000) {
        const day = new Date(t).toISOString().slice(0,10);
        counts.set(day, (counts.get(day) ?? 0) + versions.length);
      }
    }
    return counts;
  }, [filteredGroups]);
  const groups = date ? filteredGroups.filter(group => group.start <= end && date <= group.end) : filteredGroups;
  const openKey = query.get("group");
  const pages = Math.max(1, Math.ceil(groups.length / pageSize));
  const containingPage = Math.floor(groups.findIndex(group => group.key === openKey) / pageSize) + 1;
  const page = Math.max(1, Math.min(pages, Number.parseInt(query.get("page") ?? "", 10) || containingPage));
  const pending = (showDaily && !daily.data && !daily.error) || (showPeriods && !periods.data && !periods.error);
  const failed = (showDaily && daily.error) || (showPeriods && periods.error);
  function filter(fields: Record<string, string>) { updatePageQuery({page: "", group: "", ...fields}); }
  const hasFilter = !!(horizon || date || adopted);
  return <main className="forecast-archive">
    <div className="workspace-head"><h1>预测档案</h1></div>
    <div className="archive-toolbar">
      <div className="archive-types" role="group" aria-label="预测类型">
        {Object.entries({"": "全部", ...forecastHorizons}).map(([key,label]) =>
          <button key={key} type="button" aria-pressed={key === horizon} onClick={() => filter({horizon: key,
            adopted: (!key || key === "day_ahead") && adopted ? "1" : ""})}>{label}</button>)}
      </div>
      <div className="archive-filters">
        <ArchiveDatePicker label="交付日" range value={{start:date,end}} dates={[...dateCounts.keys()]} placeholder="全部日期"
          allowClear disabled={pending} dayInfo={day => dateCounts.get(day) + " 版"}
          legend={failed ? "当前仅计入已读取的档案。" : undefined}
          onChange={({start,end}) => filter({date:start,date_end:start===end ? "" : end})}/>
        {showDaily && <label className="archive-check"><input type="checkbox" checked={adopted}
          onChange={e => filter({adopted: e.target.checked ? "1" : ""})}/>只看已采用</label>}
        {hasFilter && <button type="button" className="link-btn" onClick={() => filter({horizon: "", date: "", date_end: "", adopted: ""})}>清除筛选</button>}
      </div>
    </div>
    {[{visible: showDaily, result: daily, label: "日前档案"}, {visible: showPeriods, result: periods, label: "期间档案"}].map(({visible,result,label}) =>
      visible && result.error && <p key={label} role="alert" className="notice error">{label}读取失败，{result.error} <button onClick={result.retry}>重试</button></p>)}
    {pending ? <p role="status" className="notice">正在读取预测档案…</p> : groups.length ? <>
      <p className="archive-count" role="status">{groups.length} 个交付日或区间，{groups.reduce((count, group) => count + group.versions.length, 0)} 个版本</p>
      <div className="archive-list">
        <div className="archive-list-head" aria-hidden="true"><span>交付日 / 区间</span><span>预测类型</span><span>版本数</span><span>最近保存</span></div>
        {groups.slice((page-1)*pageSize, page*pageSize).map((group,index) => {
          const expanded = group.key === openKey, id = "archive-versions-" + index;
          return <section className="archive-group" key={group.key}><h2>
            <button className="archive-delivery" type="button" aria-expanded={expanded} aria-controls={id}
              onClick={() => updatePageQuery({group: expanded ? "" : group.key, page: String(page)})}>
              <strong><i className="nav-chevron" aria-hidden="true"/>{group.start}{group.start !== group.end && " 至 " + group.end}</strong>
              <span>{forecastHorizons[group.horizon]}</span><span>{group.versions.length} 版</span>
              <time dateTime={group.versions[0].saved}>{prettyDateTime(group.versions[0].saved, true)}</time>
            </button></h2>
            <ul id={id} className="archive-versions" hidden={!expanded}>{expanded && group.versions.map(version =>
              <VersionRow key={version.id} version={version} market={market} date={date && date < group.start ? group.start : date}/>)}</ul>
          </section>;
        })}
      </div>
      {pages > 1 && <div className="pagination archive-pagination"><span>第 {page} / {pages} 页</span>
        <button disabled={page === 1} onClick={() => updatePageQuery({page: String(page-1), group: ""})}>上一页</button>
        <button disabled={page === pages} onClick={() => updatePageQuery({page: String(page+1), group: ""})}>下一页</button></div>}
    </> : !failed && <p className="archive-empty" role="status">{hasFilter ? "没有符合条件的预测版本。" : "当前市场还没有保存的预测版本。"}
      {!hasFilter && <a href={marketLink(market,{view:"forecast", horizon:"day_ahead", action:"reference-days"})}>生成日前预测</a>}</p>}
  </main>;
}
