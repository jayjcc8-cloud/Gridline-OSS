import { useState } from "react";
import { intervalLabel, mwh, useQuery } from "../shared/api";
import { Dialog } from "../shared/forms";
import { HourlyCurve } from "../shared/hourly-curve";
import { marketLink, updatePageQuery, usePageQuery } from "../app/navigation";
import { QueryStatus } from "../shared/query-status";
import { beijingInput, isDay, prettyDateTime } from "../shared/time";
import { flags, Preparation, type Audit } from "./preparation";
import { Ledger } from "../operations/ledger";
import { endpoint, type Scope } from "../operations/routes";
import "./load-patterns.css";

const kinds = ["一", "工", "六", "日", "法"] as const;
const kindTitle = { 一: "周一", 工: "工作日", 六: "周六", 日: "周日", 法: "节假日" };
type Kind = (typeof kinds)[number];
const levels = {
  lower: "偏低", higher: "偏高", similar: "分时接近", shape_differs: "时段待核",
  level_only: "总量接近", mixed: "不固定", insufficient: "样本不足",
};
const shifts = {
  up: "日量偏高", down: "日量偏低", evening_up: "晚间偏高", evening_down: "晚间偏低",
  zero: "连续全零", steady: "未见持续偏移", missing: "近期缺数", insufficient: "基准不足", scope: "计量待核",
};
const weather = { gain: "有改善", no_gain: "未改善", insufficient: "证据不足" };
const thermal = {
  day_type:"假期单列", state:"近期状态需核实", incomplete:"参考天气不完整", unavailable:"缺截止前完整预报",
  insufficient:"可比周差不足", weak:"未达到修正条件", applied:"已修正",
};
type Selection = {
  reason?:string; hours?:string[]; weather_hours?:string[]; borrowed?:boolean;
  shift?:string; factor?:number; weather?:keyof typeof thermal;
  references?:{day:string; label:string; base:number; changed:number; quality?:number}[];
  thermal?:{start:number; target:number; effective:number; reference:number; slope:number; factor:number; gain_pct:number|null}[];
};
type DayType = {
  status: keyof typeof levels; periods: number; days: number; daily_mwh: number | null; hours: string[]; ratio_pct: number | null; shape_pct: number | null;
  shape_count: number; latest: string | null; votes: {lower?: number; higher?: number; similar?: number};
};
type Row = {
  audit?:Audit;
  selection: Selection; forecast:{available_at:string;source_version:string}|null;
  user_code: string; name: string | null; city: string | null; scope_issue: string | null;
  quarantined: string[]; sample_changes: string[]; days: number; latest: string | null;
  daily_mwh: number | null; dispersion_pct: number | null; day_types: Record<Kind, DayType>;
  holidays: { day: string; label: string; mwh: number | null }[];
  recent: { status: keyof typeof shifts; actual?: string[]; reference?: string[]; delta_mwh?: number; evening?: number };
  temperature: { status: keyof typeof weather; days: number; tests: number; gain_pct: number | null;
    recent_mae?: number; weather_mae?: number };
};
type Result = {
  preprocessing?:string;
  market:string; portfolio:string; selection_version:string; preview:{covered:number; hours:string[]; subtotal_mwh:string|null};
  start: string; end: string; day: string; cutoff: string; target_kind: string | null;
  version: string; roster_version: string; profile_release: string | null; revision: number;
  availability_basis: string; snapshot_id: string; rows: Row[];
};

const pct = (n: number | null) => n == null ? "—" : n.toFixed(1) + "%";
const state = (r: Row) => r.scope_issue ? "scope" : r.recent.status;
const flagged = (r: Row) => ["up", "down", "evening_up", "evening_down"].includes(state(r));
const gap = (a: string, b: string) => (Date.parse(a) - Date.parse(b)) / 86400000;

function ReferenceEvidence({row}:{row:Row}) {
  const s = row.selection;
  if (!s.references) return <p>{row.scope_issue || s.reason}</p>;
  return <>
    <p>{s.borrowed ? "该户目标日型与普通工作日的电量及分时接近，允许借用近期工作日。" : "仅选相同日型。"}
      {s.references.length === 1 && " 仅一份近期样本。"}
      {s.shift && <> 从 {s.shift} 起连续偏移，{row.recent.status.startsWith("evening_")?"仅修正晚间 18 至 24 时":"修正全天"}，水平系数 {s.factor?.toFixed(3)}。</>}</p>
    <div className="ops-scroll"><table aria-label="参考日权重">
      <thead><tr><th>参考日</th><th>日型</th>{row.audit && <th>样本与状态系数</th>}<th>基础权重</th><th>修正时段权重</th></tr></thead>
      <tbody>{s.references.map(r=><tr key={r.day}><td>{r.day}</td><td>{r.label}</td>{row.audit && <td>{r.quality}</td>}
        <td>{pct(r.base*100)}</td><td>{s.shift ? pct(r.changed*100) : "同基础"}</td></tr>)}</tbody>
    </table></div>
    <details><summary>气温实验 · {s.weather && thermal[s.weather]}</summary>
      {row.forecast && <p>预报可用时间 {prettyDateTime(row.forecast.available_at,true)} · {row.forecast.source_version}</p>}
      {!!s.thermal?.length && <div className="ops-scroll"><table>
        <thead><tr><th>时段</th><th>参考 °C</th><th>预报 °C</th><th>采用 °C</th><th>MWh / °C</th><th>历史降幅</th><th>系数</th></tr></thead>
        <tbody>{s.thermal.map(b=><tr key={b.start}><td>{b.start}–{b.start+6} 时</td>
          <td>{b.reference.toFixed(1)}</td><td>{b.target.toFixed(1)}</td><td>{b.effective.toFixed(1)}</td>
          <td>{mwh(b.slope)}</td><td>{pct(b.gain_pct)}</td><td>{b.factor.toFixed(3)}</td></tr>)}</tbody>
      </table></div>}
    </details>
  </>;
}

function Evidence({ row, data, close }: {row: Row; data: Result; close: () => void}) {
  const [hour, choose] = useState(18);
  const [plot, setPlot] = useState<Kind | "recent" | "baseline">("baseline");
  const {recent, temperature: temp, day_types: types} = row;
  const primary = plot === "baseline" ? row.selection.hours : plot === "recent" ? recent.actual : types[plot].hours;
  const reference = plot === "baseline" ? (row.selection.weather==="applied" ? row.selection.weather_hours : undefined)
    : plot === "recent" ? recent.reference : plot === "工" ? undefined : types.工.hours;
  const label = plot === "baseline" ? (row.audit ? "基准加预处理" : "选日基准") : plot === "recent" ? "近三日均值" : kindTitle[plot] + "均值";
  const comparison = plot === "baseline" ? (row.audit ? "预处理后加气温" : "基准加气温") : plot === "recent" ? "历史对照" : "工作日均值";
  return <Dialog title={row.name || row.user_code} className="ops-dialog pattern-detail" close={close}>
    <div className="dialog-body">
      <p>{row.user_code} · {row.city || "城市待核"} · {row.days} 个可用日 · 最近可用日 {row.latest ?? "—"}</p>
      {row.scope_issue && <p className="ops-alert">{row.scope_issue}，未参与画像。</p>}
      {row.quarantined.map(d => <p key={d} className="ops-alert">{d} 15 时有已确认的导出错误，该户当天未用于画像。</p>)}
      {row.sample_changes.length > 0 && <p>包含 {row.sample_changes.length} 个截止前已修正的小时。</p>}
      {row.audit && <Preparation audit={row.audit}/>}
      <h3>最近三天 · {shifts[state(row)]}</h3>
      {recent.actual && <p>截至 {data.end} 的连续三天
        {recent.reference && <>，与各自日型的历史日电量中位数相比，日均相差 <b>{mwh(recent.delta_mwh)} MWh</b></>}
        {!!recent.evening && <>，18 至 24 时持续{recent.evening > 0 ? "偏高" : "偏低"}</>}。</p>}
      <div role="group" aria-label="分时曲线" className="pattern-switch">
        <button aria-pressed={plot === "baseline"} onClick={()=>setPlot("baseline")}>选日基准</button>
        <button aria-pressed={plot === "recent"} onClick={()=>setPlot("recent")}>近三日</button>
        {kinds.map(k=><button key={k} aria-pressed={plot === k} onClick={()=>setPlot(k)}>{kindTitle[k]}</button>)}
      </div>
      {primary?.length ? <>
        <HourlyCurve series={[
          {label, points: primary, tone: "actual"},
          ...(reference?.length ? [{label: comparison, points: reference, tone: "benchmark" as const}] : []),
        ]} selection={{hour, choose, label:"核对画像分时电量"}}/>
        <div className="pattern-legend">{intervalLabel(hour)}
          <span>{label} {mwh(primary[hour])} MWh</span>
          {!!reference?.length && <span>{comparison} {mwh(reference[hour])} MWh</span>}
        </div>
      </> : plot !== "baseline" && <p>{plot === "recent" ? "近三天未取得连续完整曲线，未用更早的日期填补。" : "该日型没有可用完整曲线。"}</p>}
      {plot === "baseline" && <ReferenceEvidence row={row}/>}
      <h3>日型对照 · 一、工、六、日、法</h3>
      <div className="ops-scroll"><table aria-label="逐户日型证据">
        <thead><tr><th>日型</th><th>判断</th><th>天数</th><th>日中位 MWh</th><th>电量比</th>
          <th>低 / 近 / 高</th><th>分时差异</th><th>最后配对日</th></tr></thead>
        <tbody>{kinds.map(k => {
          const w = types[k];
          return <tr key={k}><td>{k} · {kindTitle[k]}</td><td>{levels[w.status]}</td>
            <td>{w.days}</td><td>{mwh(w.daily_mwh)}</td><td>{pct(w.ratio_pct)}</td>
            <td>{w.votes.lower ?? 0} / {w.votes.similar ?? 0} / {w.votes.higher ?? 0}</td>
            <td>{pct(w.shape_pct)}<small>{w.shape_count} 次</small></td><td>{w.latest ?? "—"}</td></tr>;
        })}</tbody>
      </table></div>
      <p>电量比 100% 表示与基准相当。分时差异越接近零，24 小时用电分布越接近。低、近、高按配对日计，假期按段计。</p>
      <details open={plot === "法" || undefined}><summary>假期明细 · {types.法.days} 个完整日，{types.法.periods} 段可比假期</summary>
        <div className="ops-values">{row.holidays.map(h=><div key={h.day}>
          <small>{h.day} · {h.label}</small>{mwh(h.mwh)} MWh</div>)}</div>
        {!row.holidays.length && <p>本窗口没有已登记假期。</p>}
      </details>
      <h3>午后气温取样 · {weather[temp.status]}</h3>
      <p>{temp.days} 个负荷与城市实况齐全的普通工作日，完成 {temp.tests} 次历史对照。
        {temp.recent_mae != null && <>按日期选日平均绝对误差 {mwh(temp.recent_mae)} MWh，按气温选日 {mwh(temp.weather_mae)} MWh。</>}
        {temp.gain_pct != null && <>误差降幅 {pct(temp.gain_pct)}。</>}</p>
      <small>资料截止 {prettyDateTime(data.cutoff, true)} · 已到件数据距交付日 {gap(data.day,data.end)} 天。曲线变化需结合排产核实。</small>
    </div>
  </Dialog>;
}

function Patterns({data}: {data: Result}) {
  const [hour, choose] = useState(18);
  const [issue, setIssue] = useState<keyof typeof flags | "">("");
  const [coverage, setCoverage] = useState("");
  const [search, setSearch] = useState("");
  const [shift, setShift] = useState("");
  const [kind, setKind] = useState<Kind>(kinds.find(k => data.target_kind?.startsWith(k)) ?? "工");
  const [level, setLevel] = useState("");
  const [temperature, setTemperature] = useState("");
  const [selected, select] = useState<Row | null>(null);
  const q = search.trim().toLowerCase();
  const rows = data.rows.filter(r =>
    (!issue || !!r.audit?.counts[issue]) &&
    (!coverage || (coverage==="gap" ? !r.selection.hours : coverage==="borrowed" ? r.selection.borrowed :
      coverage==="weather" ? r.selection.weather==="applied" : !!r.selection.hours)) &&
    (!q || [r.user_code,r.name,r.city].some(field => field?.toLowerCase().includes(q))) &&
    (!shift || (shift === "flagged" ? flagged(r) : state(r) === shift)) &&
    (!level || r.day_types[kind].status === level) && (!temperature || r.temperature.status === temperature)
  ).sort((a,b) => (b.daily_mwh ?? -Infinity) - (a.daily_mwh ?? -Infinity));
  const isolated = data.rows.filter(r => r.quarantined.length);
  return <>
    <div className="ops-summary">
      <div>交付日名单<strong>{data.rows.length} 户</strong></div>
      <div>近期持续偏移<strong>{data.rows.filter(flagged).length} 户</strong></div>
      <div>连续三天全零<strong>{data.rows.filter(r => state(r) === "zero").length} 户</strong></div>
      <div>近三日缺数或计量待核<strong>{data.rows.filter(r => ["missing","scope"].includes(state(r))).length} 户</strong></div>
    </div>
    <p className="pattern-period">交付日型 <b>{data.target_kind ?? "待核"}</b> · 结算修订 {data.revision} · {data.start} 至 {data.end} · 实绩末日距交付日 <b>{gap(data.day, data.end)} 天</b>
      {isolated.length > 0 && <> · <button className="link-btn" onClick={() => select(isolated[0])}>已隔离导出错误 {isolated.length} 户</button></>}
    </p>
    {data.preprocessing && <details className="pattern-method">
      <summary>样本预处理 · {data.rows.filter(r=>r.audit?.counts.filled).length} 户有补值 · {data.rows.filter(r=>r.audit?.counts.spike || r.audit?.counts.dip).length} 户有疑似尖峰或跌落</summary>
      <p>{data.preprocessing} · 仅用更早的同日型完整样本补内部一至两个小时，补值日系数 0.5。疑似孤立尖峰或跌落保留原读数，日系数 0.25。整日形状和水平变化只作标记。</p>
      <p>最近至少三天连续全零且入选日含全零样本时，非零参考日系数再乘 0.25。系数与时间权重相乘后归一化。选择「样本标记」可筛选用户，点企业名查看具体日期。</p>
    </details>}
    <details className="pattern-method">
      <summary>选日基准{data.preprocessing ? "（预处理试算）" : ""} · 覆盖 {data.preview.covered} / {data.rows.length} 户 · 覆盖户小计 {mwh(data.preview.subtotal_mwh)} MWh</summary>
      <p>版本 {data.selection_version}。仅展示已覆盖用户，未覆盖户不填零。点企业名查看各参考日权重。
        <a href={marketLink(data.market,{view:"benchmarks",comparison:"manual",processed:data.preprocessing?"1":"0",portfolio:data.portfolio,day:data.end,revision:String(data.revision)})}>与人工原选回放对照</a></p>
      <p>取实绩末日起近 14 天、距交付不超过 21 天的最近四个可比日。每隔七天权重减半。周一、六、日仅在分时接近时借用普通工作日。工况持续偏移时优先用偏移后的样本。额外气温修正单独对照。</p>
      {!!data.preview.hours.length && <><HourlyCurve series={[{label:"覆盖户小计",points:data.preview.hours,tone:"prediction"}]}
        selection={{hour,choose,label:"选日基准覆盖户小计"}}/><p>{intervalLabel(hour)}　{mwh(data.preview.hours[hour])} MWh</p></>}
    </details>
    <details className="pattern-method"><summary>查看计算口径和资料版本</summary>
      <p>仅供研究，不改变正式预测。按档案可用时间回看，排除仍不完整的户日。真实零值保留，全零不能确认停产。</p>
      <p>一、六、日分别是常规周一、周六、周日。工含周二至周五和调休上班日。法含法定放假区间，逐日标签保留在假期明细。</p>
      <p>同周取至少三个普通周二至周五作基准，排除被比较的当天。每段完整假期只算一次，与假期前 14 天内最近三个或四个普通工作日比较。至少四周或四段假期、同一方向占 75% 才归类。</p>
      <p>日电量与基准中位数之比在 90% 至 110% 为接近。分时差异为两条曲线各小时电量占比之差的绝对值之和的一半。电量接近且分时差异不超过 10% 的配对占 75% 才标为分时接近。</p>
      <p>近期比较末日及前两天与此前各自日型的历史数据。日总量和晚间分别检查，连续三天同向超出波动范围才提示。遇假期不套用常规基准。常规日离散度为普通周二至周五日电量的中位绝对偏差除以中位数。</p>
      <p>气温对照用各户所在城市 12 至 18 时平均实况温度。每次从此前 16 个普通周二至周五中，分别取最近五天和气温最接近的五天，用午后电量中位数比较绝对误差。历史温差至少 4°C，比较至少 10 次。结果仅说明历史关联，不能代替日前天气预报回测。</p>
      <p>{data.version} · {data.availability_basis} · {data.snapshot_id}<br/>名单 {data.roster_version} · 城市档案 {data.profile_release ?? "待核"}</p>
    </details>
    <section className="ops-paper pattern-table">
      <div className="ops-tools">
        <h2>逐户画像 <small>{rows.length} 户</small></h2>
        <label>查找<input type="search" placeholder="户号、企业或城市" value={search} onChange={e=>setSearch(e.target.value)}/></label>
        <label>近期<select value={shift} onChange={e=>setShift(e.target.value)}>
          <option value="">全部</option><option value="flagged">持续偏移</option>
          {Object.entries(shifts).map(([v,s])=><option value={v} key={v}>{s}</option>)}</select></label>
        <label>日型<select value={kind} onChange={e=>setKind(e.target.value as Kind)}>
          {kinds.map(k=><option key={k} value={k}>{k} · {kindTitle[k]}</option>)}</select></label>
        <label>规律<select value={level} onChange={e=>setLevel(e.target.value)}>
          <option value="">全部</option>{Object.entries(levels).map(([v,s])=><option value={v} key={v}>{s}</option>)}</select></label>
        <label>气温取样<select value={temperature} onChange={e=>setTemperature(e.target.value)}>
          <option value="">全部</option>{Object.entries(weather).map(([v,s])=><option value={v} key={v}>{s}</option>)}</select></label>
        {data.preprocessing && <label>样本标记<select value={issue} onChange={e=>setIssue(e.target.value as typeof issue)}>
          <option value="">全部</option>{Object.entries(flags).map(([v,label])=><option key={v} value={v}>{label}</option>)}
        </select></label>}
        <label>选日<select value={coverage} onChange={e=>setCoverage(e.target.value)}>
          <option value="">全部</option><option value="covered">有基准</option><option value="gap">未覆盖</option>
          <option value="borrowed">跨日型</option><option value="weather">气温已修正</option></select></label>
        <button className="btn" onClick={()=>{setIssue("");setSearch("");setLevel("");setShift("");setTemperature("");setCoverage("");}}>清除筛选</button>
      </div>
      <p className="ops-note">按日电量中位数排序 · 日型列为电量比中位数及可比周数或假期段数 · 气温仅对照历史实况</p>
      <Ledger key={JSON.stringify([q,shift,kind,level,temperature,coverage,issue])} rows={rows}
        headers={["用户 / 户号","日中位 MWh","近三日",...kinds,"气温取样","常规日离散度","可用天数"]}
        render={r=><tr key={r.user_code}>
          <td><button className="link-btn" onClick={()=>select(r)}>{r.name || r.user_code}</button>
            <small>{r.user_code}　{r.city ?? ""}　{r.selection.references ? "选 "+r.selection.references.length+" 天" : "未覆盖"}</small></td>
          <td>{mwh(r.daily_mwh)}</td>
          <td data-changed={flagged(r) || state(r) === "zero"}>{shifts[state(r)]}
            {r.recent.delta_mwh != null && <small>{mwh(r.recent.delta_mwh)} MWh</small>}</td>
          {kinds.map(k => <td key={k} className={kind === k ? "pattern-active" : ""}>{levels[r.day_types[k].status]}
            <small>{pct(r.day_types[k].ratio_pct)} · {r.day_types[k].periods} {k === "法" ? "段" : "周"}</small></td>)}
          <td>{weather[r.temperature.status]}<small>{r.temperature.tests} 次</small></td>
          <td>{pct(r.dispersion_pct)}</td><td>{r.days}</td>
        </tr>}/>
    </section>
    {selected && <Evidence data={data} row={selected} close={()=>select(null)}/>}
  </>;
}

export function LoadPatterns({scope}: {scope: Scope}) {
  const query = usePageQuery();
  const [initial] = useState(() => {
    const now = beijingInput();
    if (!isDay(scope.day) || scope.day > now.slice(0,10)) return now;
    return beijingInput(Date.parse(scope.day + "T00:00:00+08:00") - 3 * 3600000);
  });
  const cutoff = query.get("cutoff") || initial;
  const [draft,setDraft] = useState(cutoff);
  const processed = query.get("processed")==="1" ? "1" : "0";
  const result = useQuery<Result>(endpoint("load-patterns",{...scope, processed, cutoff:cutoff+"+08:00"}));
  return <>
    <form className="ops-tools pattern-cutoff" onSubmit={e=>{
      e.preventDefault();
      if (draft === cutoff) result.retry();
      else updatePageQuery({cutoff:draft});
    }}>
      <label>资料截止<input type="datetime-local" required step="1" value={draft} onChange={e=>setDraft(e.target.value)}/></label>
      <label>样本处理<select value={processed} onChange={e=>updatePageQuery({processed:e.target.value})}>
        <option value="1">预处理试算</option><option value="0">原始基准 V1</option></select></label>
      <button className="btn primary">重新计算</button>
      {draft !== cutoff && <span className="ops-warn">下方仍按 {cutoff.replace("T"," ")} 计算</span>}
    </form>
    {result.data ? <Patterns key={cutoff+processed} data={result.data}/> :
      <QueryStatus {...result} loading="正在核对名单、逐户负荷与历史气温…"/>}
  </>;
}
