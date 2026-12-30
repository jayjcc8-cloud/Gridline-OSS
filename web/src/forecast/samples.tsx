import { useMemo, useState } from "react";
import { intervalLabel, mwh, useQuery, useUserNames, type Value } from "../shared/api";
import { prettyDateTime } from "../shared/time";
import { marketName, marketPresentation } from "../app/markets";
import { businessNotices } from "../app/report-notices";
import { ReportNotices } from "../app/report-notice-list";
import { manualReferenceMethod, provinceWeatherMethod, similarDayBaseline, similarDayMethod } from "./forecast-api";
import type { Candidate } from "./forecast-api";
import { SimilarScores } from "./similar-scores";
import { WeatherSelectionPanel } from "./weather-selection";
import { referencePlanText, segmentAt } from "./reference-plan";
import { UserIdentity } from "../shared/user-identity";
import "./samples.css";
import { marketLink, settlementLink, replacePageUrl } from "../app/navigation";

const statusNames = {
  used: "已入模", qualified_only: "合格但未成模", rejected: "已排除",
  limit: "已够样本未评估", scope: "计量范围待核", weather_out: "省级天气未入选",
  unused: "仅用于其他缺样户",
};
type Status = keyof typeof statusNames;
type SampleUser = { user_code: string; status: Status; reason: string };
type Library = {
  dates: ({date: string} & Record<Status, number>)[];
  selected_date: string | null; users: SampleUser[]; snapshot_id: string;
};
type Sample = {sample_changes?:{id:string; hour:number; actor:string; reason:string; applied_at:string}[]; date: string; status: Status; reason: string; record_status: string | null; values: Value[]};
type HourMath = {
  hour: number; terms: {date: string; mwh: string; weight?:number}[]; divisor: number; calculated_mwh: Value;
  model_mwh: Value; matches: boolean; covered_users: number; group_sum_mwh: Value;
  group_model_mwh: Value; group_matches: boolean; qualified_dates?: string[]; gap?: string | null;
};
export type Calculation = {reference_fallback?: string; user_code: string; settlement_revision: number; gap: string | null;
  zeroed?: boolean; zero_basis?: string | null; samples: Sample[]; hours: HourMath[]};
const pageSize = 8;
function Steps({candidate}: {candidate: Candidate}) {
  if (candidate.similar_days) return <section className="panel sample-method">
    <div className="panel-head"><h2>相似日分时加权</h2><span>负荷截至 {candidate.similar_days.load_through}</span></div>
    <p className="sample-foot">{candidate.calendar_basis}。每段最多四天，换段前后各一小时合并两组同小时预测。逐户计算过程可查各小时实际使用的日期和权重。</p>
    <SimilarScores plan={candidate.similar_days}/>
  </section>;
  if (candidate.method === provinceWeatherMethod) return <WeatherSelectionPanel candidate={candidate}/>;
  if (candidate.method === manualReferenceMethod) return <section className="panel sample-method">
    <div className="panel-head"><h2>人工选择的参考日</h2><span>结算修订 {candidate.settlement_revision}</span></div>
    <p className="sample-foot">{candidate.params.reference_segments ? referencePlanText(candidate.params.reference_segments) :
      candidate.shared_reference_dates?.join("、")} · 各户按所选日期逐时取均值</p>
    {candidate.params.reference_basis && <p className="sample-foot">选日备注 · {candidate.params.reference_basis}</p>}
    {candidate.params.sample_fallbacks && <p className="sample-foot">缺样户补全 · {Object.entries(candidate.params.sample_fallbacks)
      .map(([code, days]) => `${code} ${days.join("、")}`).join("；")}</p>}
  </section>;
  const {lookback_days, min_days, max_days} = candidate.params;
  const manual = candidate.method === "selected_days_mean_v1";
  return <section className="panel sample-method">
    <div className="panel-head"><h2>逐时均值口径</h2><span>{manual ? "指定参考日逐时均值" : "同星期逐时均值"}</span></div>
    <p className="sample-foot">回看 {lookback_days} 天 · 每户取最近 {min_days} 至 {max_days} 个完整日 · 结算修订 {candidate.settlement_revision}</p>
    <details className="sample-foot"><summary>{manual ? "选日依据" : "日历口径"}</summary>{candidate.calendar_basis}</details>
  </section>;
}

function Formula({candidate, code, name, hour, onHour}: {
  candidate: Candidate; code: string; name?: string; hour: number; onHour: (h: number) => void;
}) {
  const query = useQuery<Calculation>("/api/forecasts/" + encodeURIComponent(candidate.candidate_id) +
    "/calculation?" + new URLSearchParams({user_code: code}));
  const calc = query.data;
  const line = calc?.hours.find(h => h.hour === hour);
  const selected = segmentAt(candidate.params.reference_segments, hour);
  function sampleOutcome(sample: Sample) {
    if (candidate.method === similarDayMethod && sample.status === "used") {
      const term = line?.terms.find(t => t.date === sample.date);
      return !term ? "本时段未选用" : term.weight == null ? similarDayBaseline : (term.weight * 100).toFixed(2) + "%";
    }
    if (line?.qualified_dates && selected) {
      if (line.terms.some(term => term.date === sample.date)) return statusNames.used;
      if (line.qualified_dates.includes(sample.date)) return <>{statusNames.qualified_only}<small>{calc?.zeroed ? "按零预测" : line.gap}</small></>;
      if (!selected.reference_dates.includes(sample.date)) return "本时段未选用";
    }
    if (candidate.method === similarDayMethod && sample.status === "unused") return "该户未选用";
    return <>{statusNames[sample.status]}{sample.status !== "used" && <small>{sample.reason}</small>}</>;
  }
  return <section className="panel sample-formula" id="hourly-calculation" tabIndex={-1}>
    <div className="panel-head"><h2>逐户计算过程</h2>
      <label className="hour-select">计算时段<select value={hour} onChange={e => onHour(+e.target.value)}>
        {candidate.hours.map(h => <option key={h.hour} value={h.hour}>{intervalLabel(h.hour)}</option>)}
      </select></label></div>
    <div className="formula-body">
      <h3>{name || code}</h3>{name && <small>{code}</small>}
      {!calc || !line ? <p role="status">{query.error || "正在读取冻结样本…"} {query.error && <button onClick={query.retry}>重试</button>}</p> : <>
        {calc.reference_fallback && <p>{calc.reference_fallback}，沿用{similarDayBaseline}。</p>}
        <div className="sample-equation"><span>{intervalLabel(hour)} · 模型预测</span>
          {calc.zeroed ? <><strong>按零预测 · 0.000 MWh</strong><p>{calc.zero_basis}</p></> :
           line.calculated_mwh === null ? <><strong>本时段未生成模型值</strong><p>{line.gap || calc.gap || "本段没有合格的入模实绩"}</p></> :
           line.terms.some(t => t.weight != null) ?
            <strong>{line.terms.map(t => mwh(t.mwh) + " × " + ((t.weight ?? 0)*100).toFixed(2) + "%").join(" + ")} ≈ {mwh(line.calculated_mwh)} MWh</strong> :
            <strong>({line.terms.map(t => mwh(t.mwh)).join(" + ")}) ÷ {line.divisor} ≈ {mwh(line.calculated_mwh)} MWh</strong>}
        </div>
        <div className="sample-scroll"><table aria-label="该户各参考日的分时样本"><thead><tr>
          <th>参考日期</th><th>本段实绩 · MWh</th><th>选样结果</th></tr></thead><tbody>
          {calc.samples.map(s => <tr key={s.date}>
            <td>{s.record_status ? <a href={settlementLink(candidate.market, s.date, candidate.settlement_revision, code, hour, candidate.candidate_id)}
              title="查看该户这段结算实绩的原件位置">{s.date}</a> : s.date}</td>
            <td>{mwh(s.values[hour] ?? null)}{s.sample_changes?.filter(c=>c.hour===hour).map(c=>
              <details key={c.id}><summary>修正样本</summary>{prettyDateTime(c.applied_at,true)} · {c.actor} · {c.reason}</details>)}</td><td>{sampleOutcome(s)}</td>
          </tr>)}</tbody></table></div>
        <div className="group-math"><b>本段组合小计</b>{line.covered_users > 0 ?
          <p>{line.covered_users} 户有模型值，逐户相加为 <strong>{mwh(line.group_sum_mwh)} MWh</strong>。</p> :
          <p>本时段暂无可汇总的用户模型值。</p>}
          <p>{!line.matches || !line.group_matches
            ? "复算与冻结版本有差异，请核对冻结样本。保存的用户值为 " + mwh(line.model_mwh) + "，组合小计为 " + mwh(line.group_model_mwh) + " MWh。"
            : calc.zeroed ? "该户按零电量计入本段组合。"
            : line.terms.length ? "冻结样本复算一致（逐户及组合）。" : "该户没有进入本段模型小计。"}</p>
        </div></>}
    </div></section>;
}

function SampleBrowser({candidate}: {candidate: Candidate}) {
  const initial = new URLSearchParams(location.search);
  const [date, setDate] = useState(() => {
    const linked = initial.get("sampleDate") ?? "";
    return candidate.reference_window_dates?.includes(linked) ? linked : "";
  });
  const [filter, setFilter] = useState<Status | "">("");
  const [search, setSearch] = useState(initial.get("user") ?? "");
  const [selected, setSelected] = useState(initial.get("user") ?? "");
  const [page, setPage] = useState(0);
  const [hour, setSelectedHour] = useState(() => {
    const requested = Number(initial.get("hour"));
    return candidate.hours.some(h => h.hour === requested) ? requested : candidate.hours[0].hour;
  });
  const endpoint = "/api/forecasts/" + encodeURIComponent(candidate.candidate_id) + "/samples";
  const query = useQuery<Library>(endpoint + (date ? "?date=" + encodeURIComponent(date) : ""));
  const {names} = useUserNames(candidate.market, candidate.settlement_revision);
  const model = useMemo(() => new Map(candidate.users.map(u => [u.user_code, u.values])), [candidate]);
  const data = query.data;
  const statuses: Status[] = candidate.method === similarDayMethod ? ["used","unused","rejected"] : (Object.keys(statusNames) as Status[]).filter(s =>
    (s !== "weather_out" || candidate.method === provinceWeatherMethod) &&
    (s !== "unused" || !!candidate.params.sample_fallbacks) &&
    (s !== "limit" || (candidate.method !== provinceWeatherMethod && candidate.method !== manualReferenceMethod)));
  const statusLabel = (s:Status) => s==="unused" && candidate.method===similarDayMethod ? "该户未选用" : statusNames[s];
  const matches = useMemo(() => {
    const needle = search.trim().toLowerCase();
    return (data?.users ?? []).filter(u => (!filter || u.status === filter) && (!needle ||
      u.user_code.toLowerCase().includes(needle) || names?.[u.user_code]?.toLowerCase().includes(needle)));
  }, [data, filter, names, search]);
  const pages = Math.ceil(matches.length / pageSize);
  const safePage = Math.max(0, Math.min(page, pages - 1));
  const rows = matches.slice(safePage * pageSize, (safePage + 1) * pageSize);
  const chosen = rows.find(u => u.user_code === selected) ?? rows[0];
  function rememberSelection(changes: Record<string, string>) {
    const url = new URL(location.href);
    url.searchParams.set("candidate", candidate.candidate_id);
    for (const [key, value] of Object.entries(changes)) url.searchParams.set(key, value);
    replacePageUrl(url);
  }
  function chooseUser(code: string) {
    setSelected(code);
    rememberSelection({user: code});
    if (matchMedia("(max-width: 850px)").matches) {
      document.getElementById("hourly-calculation")?.focus();
    }
  }
  function setHour(h: number) {
    setSelectedHour(h);
    rememberSelection({hour: String(h), ...(chosen && {user: chosen.user_code})});
  }
  function changeDate(day: string) {
    setDate(day); setPage(0);
    rememberSelection({sampleDate: day});
  }
  const sampleNotices = businessNotices({
    semantics:candidate.input,
    defaultNoticeKind:marketPresentation(candidate.market, candidate.portfolio).noticeKind,
  });
  return <>
    <div className="context-strip"><b>{candidate.delivery_date} 交付</b><span>{marketName(candidate.market)} · {candidate.portfolio}</span>
      <span>资料截止 {prettyDateTime(candidate.cutoff)}（北京时间）</span><span>结算修订 {candidate.settlement_revision}</span>
      <a href={marketLink(candidate.market,{candidate:candidate.candidate_id})}>打开这版预测</a></div>
    <ReportNotices notices={sampleNotices}/>
    <Steps candidate={candidate}/>
    {data ? <>
      <section className="panel sample-days"><div className="panel-head"><h2>参考日期与入模户数</h2><span>冻结范围 {candidate.coverage.members} 户</span></div>
        {data.dates.length ? <div className="sample-scroll"><table aria-label="各参考日入模户数"><thead><tr><th>参考日期</th>
          {statuses.map(s=><th key={s}>{statusLabel(s)}</th>)}</tr></thead>
          <tbody>{data.dates.map(day => <tr key={day.date} className={day.date === data.selected_date ? "selected" : ""}>
            <td><button className="link-btn" aria-pressed={day.date === data.selected_date} onClick={() => changeDate(day.date)}>{day.date}</button></td>
            {statuses.map(key => <td key={key}>{day[key]}</td>)}
          </tr>)}</tbody></table></div> : <p className="sample-foot">该候选的回看窗口没有参考日期。</p>}
      </section>
      {data.selected_date && <div className="sample-columns">
        <section className="panel sample-list"><div className="panel-head"><h2>按户查样本</h2><span>{data.selected_date}</span></div>
          <div className="field-row sample-filters"><label>查找用户<input type="search" value={search}
            onChange={e => {setSearch(e.target.value); setPage(0);}}/></label>
            <label>选样结果<select value={filter} onChange={e => {setFilter(e.target.value as Status | ""); setPage(0);}}>
              <option value="">全部结果</option>{statuses.map(key => <option key={key} value={key}>{statusLabel(key)}</option>)}</select></label></div>
          <div className="sample-scroll"><table aria-label="样本用户名单"><thead><tr><th>企业 / 户号</th><th>选样结果</th><th>{String(hour).padStart(2,"0")}:00 模型量</th></tr></thead>
            <tbody>{rows.map(u => <tr key={u.user_code} className={u.user_code === chosen?.user_code ? "selected" : ""}>
              <td><button className="sample-customer" aria-pressed={u.user_code === chosen?.user_code} onClick={() => chooseUser(u.user_code)}>
                <UserIdentity code={u.user_code} name={names?.[u.user_code]}/></button></td>
              <td>{statusLabel(u.status)}{(u.status !== "used" || candidate.params.reference_segments) && <small>{u.reason}</small>}</td>
              <td>{mwh(model.get(u.user_code)?.[hour] ?? null)}</td></tr>)}</tbody></table></div>
          {!rows.length && <p className="sample-foot">当前日期和筛选条件下没有匹配的户。</p>}
          <div className="pagination"><span>{matches.length} 户 · 第 {pages ? safePage+1 : 0}/{pages} 页</span>
            <button disabled={!safePage} onClick={() => setPage(safePage-1)}>上一页</button>
            <button disabled={safePage+1 >= pages} onClick={() => setPage(safePage+1)}>下一页</button></div>
        </section>
        {chosen && <Formula candidate={candidate} code={chosen.user_code} name={names?.[chosen.user_code]} hour={hour} onHour={setHour}/>}
      </div>}
      <details className="batch"><summary>冻结的输入版本</summary><dl><dt>候选</dt><dd>{candidate.candidate_id}</dd>
        <dt>结算快照</dt><dd>{data.snapshot_id}</dd><dt>资料可用时间</dt><dd>{prettyDateTime(candidate.input.available_at)}（北京时间，{candidate.input.availability_basis}）</dd>
        <dt>模型版本</dt><dd>{candidate.method}</dd></dl></details>
    </> : <p role="status" className="notice">{query.error || "正在读取样本库…"} {query.error && <button onClick={query.retry}>重新读取</button>}</p>}
  </>;
}

export function CandidateSamples({id}: {id: string}) {
  const query = useQuery<Candidate>("/api/forecasts/" + encodeURIComponent(id));
  return query.data ? <SampleBrowser candidate={query.data}/> :
    <p className="notice" role="status">{query.error || "正在读取预测版本…"} {query.error && <button onClick={query.retry}>重试</button>}</p>;
}
