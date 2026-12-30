import { useId, useMemo, useState } from "react";
import { shiftDay } from "../shared/time";
import { mirror, monitorPollMs, send, useQuery } from "../shared/api";
import { QueryStatus } from "../shared/query-status";
import type { Market } from "../app/markets";
import "./upstream-data.css";

const checkLabels = {
  created: "首次入库", updated: "已更新", unchanged: "内容未变",
  no_data: "平台暂无数据，沿用原批次", failed: "检查失败，沿用原批次",
} as const;

type DatasetMeta = {
  last_check?: {
    checked_at: string; platform_updated_at: string | null;
    batch_id: number | null; status: keyof typeof checkLabels;
  } | null;
  batch_id: number;
  key: string;
  name: string;
  endpoint: string;
  fetched_at: string;
  rows: number;
  date_from: string | null;
  date_to: string | null;
  raw_sha256: string;
  content_sha256: string;
  checks: Record<string, unknown>;
};
type CustomerRow = { date: string; total: number; hours: number[] };
type Ledger = {
  date: string;
  total: number;
  rows: { user_code: string; user_name: string; total: number; hours: number[] }[];
};
type MarketRow = { date: string; prices: number[]; energy: number[] };
type Contract = {
  contract_no: string;
  user_name: string;
  user_code: string;
  start_date: string;
  end_date: string;
  status: string;
  contract_energy: number;
  fixed_price?: number;
  fixed_average_price?: number;
  change_count: number;
  linked_benchmark?: string | null;
  spot_link_mode?: string | null;
};
type Snapshot = {
  market: "hainan";
  datasets: DatasetMeta[];
  customer_hourly: CustomerRow[];
  user_hourly?: Ledger | null;
  ledger_check?: DatasetMeta["last_check"];
  market_hourly: MarketRow[];
  retail_contracts: { "2026": Contract[]; "2027": Contract[] };
};
type Range = 30 | 90 | 365;

const compact = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 1 });
const precise = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 3 });
const integer = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 0 });
const priceText = (value?: number) => value == null ? "—" : precise.format(value);
const hourText = (hour: number) => `${String(hour).padStart(2, "0")}:00`;

function stamp(value: string) {
  return new Date(value).toLocaleString("zh-CN", {
    timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false,
  });
}

function mean(values: number[]) {
  return values.length ? values.reduce((total, value) => total + value, 0) / values.length : 0;
}

type PlotPoint = { label: string; value: number };

function LinePlot({ points, title, format = compact.format, includeZero = false, color = "var(--primary)" }: {
  points: PlotPoint[];
  title: string;
  format?: (value: number) => string;
  includeZero?: boolean;
  color?: string;
}) {
  const gradientId = useId();
  if (points.length === 0) return <p className="upstream-empty">所选区间没有可绘制的数据。</p>;
  const width = 760, height = 190, left = 52, right = 14, top = 14, bottom = 30;
  const values = points.map(point => point.value);
  const rawLow = Math.min(...values), rawHigh = Math.max(...values);
  let low = includeZero ? Math.min(0, rawLow) : rawLow;
  let high = includeZero ? Math.max(0, rawHigh) : rawHigh;
  if (low === high) { const padding = Math.abs(high) * 0.08 || 1; low -= padding; high += padding; }
  const pad = (high - low) * 0.06;
  if (!includeZero || low < 0) low -= pad;
  high += pad;
  const span = high - low;
  const plotWidth = width - left - right, plotHeight = height - top - bottom;
  const x = (index: number) => left + (points.length === 1 ? plotWidth / 2 : index / (points.length - 1) * plotWidth);
  const y = (value: number) => top + (high - value) / span * plotHeight;
  const line = points.map((point, index) => `${index ? "L" : "M"}${x(index).toFixed(2)},${y(point.value).toFixed(2)}`).join(" ");
  const area = `${line} L${x(points.length - 1).toFixed(2)},${top + plotHeight} L${x(0).toFixed(2)},${top + plotHeight} Z`;
  const ticks = [low, low + span / 2, high];
  const tickIndices = Array.from(new Set([0, Math.floor((points.length - 1) / 3),
    Math.floor((points.length - 1) * 2 / 3), points.length - 1]));
  return <svg className="upstream-plot" viewBox={`0 0 ${width} ${height}`} role="img" aria-label={title}>
    <defs><linearGradient id={gradientId} x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stopColor={color} stopOpacity=".14"/><stop offset="1" stopColor={color} stopOpacity=".015"/>
    </linearGradient></defs>
    {ticks.map((tick, index) => <g key={index}>
      <line x1={left} x2={width - right} y1={y(tick)} y2={y(tick)} className="upstream-grid" />
      <text x={left - 8} y={y(tick) + 4} textAnchor="end" className="upstream-axis">{format(tick)}</text>
    </g>)}
    {low < 0 && high > 0 && <line x1={left} x2={width - right} y1={y(0)} y2={y(0)} className="upstream-zero" />}
    {points.length > 1 && <>
      <path d={area} fill={`url(#${gradientId})`} />
      <path d={line} fill="none" stroke={color} strokeWidth="2" strokeLinejoin="round" strokeLinecap="round" vectorEffect="non-scaling-stroke" />
    </>}
    {points.length === 1 && <circle cx={x(0)} cy={y(points[0].value)} r="4" fill={color}/>}
    {tickIndices.map(index => <text key={index} x={x(index)} y={height - 8} textAnchor={
      index === 0 ? "start" : index === points.length - 1 ? "end" : "middle"} className="upstream-axis">
      {points[index].label}
    </text>)}
  </svg>;
}

function RangeSwitch({range, setRange}: { range: Range; setRange: (range: Range) => void }) {
  return <div className="upstream-range" role="group" aria-label="图表观察区间">
    {([[30, "近 30 日"], [90, "近 90 日"], [365, "近一年"]] as const).map(([value, label]) =>
      <button key={value} type="button" aria-pressed={range === value} onClick={() => setRange(value)}>{label}</button>)}
  </div>;
}

function recentDays<T extends {date: string}>(rows: T[], range: Range) {
  const start = shiftDay(rows.at(-1)?.date ?? "", 1 - range);
  return rows.filter(row => row.date >= start);
}

function CustomerPanel({rows, range, checks}: {
  rows: CustomerRow[]; range: Range; checks?: Record<string, unknown>;
}) {
  const selected = recentDays(rows, range);
  const latest = selected.at(-1);
  const peak = latest ? latest.hours.indexOf(Math.max(...latest.hours)) : 0;
  const missing = Array.isArray(checks?.missing_dates) ? checks.missing_dates as string[] : [];
  const points = selected.map(row => ({ label: row.date.slice(5), value: row.total }));
  return <section className="panel upstream-section" aria-labelledby="upstream-customer-title">
    <div className="panel-head">
      <div><h2 id="upstream-customer-title">客户分时负荷</h2>
        <p>日总电量走势 · 每个点对应一个完整 24 时段记录</p></div>
      <span>{selected[0]?.date} 至 {latest?.date}</span>
    </div>
    <div className="upstream-section-body">
      <div className="upstream-facts">
        <div><span>最新日总电量</span><strong>{latest ? precise.format(latest.total) : "—"}</strong>
          <small>原始单位 · {latest?.date}</small></div>
        <div><span>最新高峰时段</span><strong>{latest ? hourText(peak) : "—"}</strong>
          <small>{latest ? precise.format(latest.hours[peak]) + " · 原始时段值" : ""}</small></div>
        <div><span>区间日均</span><strong>{selected.length ? precise.format(mean(selected.map(row => row.total))) : "—"}</strong>
          <small>{selected.length} 个有效日期</small></div>
      </div>
      <LinePlot points={points} title={`客户日总电量，${selected[0]?.date ?? ""} 至 ${latest?.date ?? ""}`} includeZero />
      {missing.length > 0 && <p className="upstream-caveat">
        <b>缺日不补零</b> 原始汇总缺 {missing.length} 天：{missing.join("、")}。走势在缺口两侧直接以相邻有效日期连接。
      </p>}
      <details className="upstream-recent">
        <summary>查看最新 7 个有效日期</summary>
        <div className="upstream-table-wrap"><table>
          <thead><tr><th>日期</th><th>日总电量</th><th>日均时段值</th><th>峰段</th></tr></thead>
          <tbody>{selected.slice(-7).reverse().map(row => {
            const top = row.hours.indexOf(Math.max(...row.hours));
            return <tr key={row.date}><td>{row.date}</td><td>{precise.format(row.total)}</td>
              <td>{precise.format(mean(row.hours))}</td><td>{hourText(top)}</td></tr>;
          })}</tbody>
        </table></div>
      </details>
    </div>
  </section>;
}

function MarketPanel({rows, range}: { rows: MarketRow[]; range: Range }) {
  const selected = recentDays(rows, range);
  const prices = selected.flatMap(row => row.prices);
  const negative = prices.filter(value => value < 0).length;
  const pricePoints = selected.map(row => ({ label: row.date.slice(5), value: mean(row.prices) }));
  const energyPoints = selected.map(row => ({ label: row.date.slice(5), value: row.energy.reduce((total, value) => total + value, 0) }));
  const hourly = Array.from({ length: 24 }, (_, hour) => mean(selected.map(row => row.prices[hour])));
  const peakHour = hourly.indexOf(Math.max(...hourly));
  const barMax = Math.max(...hourly.map(Math.abs), 1);
  const latest = selected.at(-1);
  return <section className="panel upstream-section" aria-labelledby="upstream-market-title">
    <div className="panel-head">
      <div><h2 id="upstream-market-title">全市场电价与电量</h2>
        <p>负电价保留为有效观测 · 其余数列为全市场同时段背景</p></div>
      <span>{selected[0]?.date} 至 {latest?.date}</span>
    </div>
    <div className="upstream-section-body">
      <div className="upstream-facts">
        <div><span>负电价小时占比</span><strong className="is-warning">{(negative / Math.max(prices.length, 1) * 100).toFixed(1)}%</strong>
          <small>{integer.format(negative)} / {integer.format(prices.length)} 个小时</small></div>
        <div><span>区间平均电价（原值）</span><strong>{precise.format(mean(prices))}</strong>
          <small>最低 {precise.format(Math.min(...prices))} · 最高 {precise.format(Math.max(...prices))}</small></div>
        <div><span>均价最高时段</span><strong>{hourText(peakHour)}</strong>
          <small>区间内该时段均价 {precise.format(hourly[peakHour])}</small></div>
      </div>
      <div className="upstream-market-grid">
        <div>
          <h3>全市场分时均价 · 24 时段</h3>
          <div className="upstream-hours" role="img" aria-label="24 个时段的平均市场电价柱形图">
            {hourly.map((value, hour) => <div className="upstream-hour" key={hour}
              title={`${hourText(hour)}　均价 ${precise.format(value)}`}
              aria-label={`${hourText(hour)}，均价 ${precise.format(value)}`}>
              <div className="upstream-hour-track"><i className={value < 0 ? "is-negative" : "is-positive"}
                style={{ height: `${Math.max(2, Math.abs(value) / barMax * 100)}%` }}/></div>
              <span>{hour % 3 === 0 ? String(hour).padStart(2, "0") : ""}</span>
            </div>)}
          </div>
        </div>
        <div className="upstream-market-line">
          <h3>日电价均值</h3>
          <LinePlot points={pricePoints} title="全市场每日 24 时段平均电价" format={value => value.toFixed(0)} includeZero />
        </div>
        <div className="upstream-market-line">
          <h3>日市场电量合计</h3>
          <LinePlot points={energyPoints} title="全市场每日 24 时段电量合计" format={value => compact.format(value)}
            includeZero color="var(--benchmark)" />
        </div>
      </div>
      <p className="upstream-caveat"><b>口径边界</b> 接口文件未声明电价和电量的单位；本页只展示原始数值，不换算为元/MWh 或 MWh。负电价不截断、不按零处理。</p>
    </div>
  </section>;
}

function ContractsPanel({contracts}: { contracts: { "2026": Contract[]; "2027": Contract[] } }) {
  const [year, setYear] = useState<keyof typeof contracts>("2027");
  const [search, setSearch] = useState("");
  const [page, setPage] = useState(0);
  const rows = contracts[year];
  const filtered = useMemo(() => {
    const query = search.trim().toLowerCase();
    return rows.filter(row => !query || [row.user_name, row.user_code, row.contract_no, row.status]
      .some(value => String(value ?? "").toLowerCase().includes(query)))
      .slice().sort((left, right) => right.start_date.localeCompare(left.start_date) || right.contract_no.localeCompare(left.contract_no));
  }, [rows, search]);
  const pageSize = 10;
  const pages = Math.max(1, Math.ceil(filtered.length / pageSize));
  const current = Math.min(page, pages - 1);
  const visible = filtered.slice(current * pageSize, (current + 1) * pageSize);
  const statuses = rows.reduce<Record<string, number>>((counts, row) => {
    counts[row.status] = (counts[row.status] ?? 0) + 1;
    return counts;
  }, {});
  return <section className="panel upstream-section" aria-labelledby="upstream-contract-title">
    <div className="panel-head">
      <div><h2 id="upstream-contract-title">零售合同</h2><p>按合同编号识别 · 展示用户、期限与价格电量原值</p></div>
      <div className="upstream-range" role="tablist" aria-label="合同年份">
        {(["2027", "2026"] as const).map(value => <button key={value} role="tab" type="button"
          aria-selected={year === value} onClick={() => { setYear(value); setPage(0); }}>
          {value} 年 <small>{contracts[value].length}</small></button>)}
      </div>
    </div>
    <div className="upstream-section-body">
      <div className="upstream-contract-summary">
        <p><b>{rows.length}</b> 份合同</p>
        {Object.entries(statuses).map(([status, count]) => <p key={status}><span>{status}</span><b>{count}</b></p>)}
        <p className="upstream-contract-note">{year === "2026"
          ? "合同电量表头单位为 MWh；固定电价仅显示原始值。"
          : "交易总电量和价格的单位文件未声明，仅显示原始值。"}</p>
      </div>
      <label className="upstream-search">筛选用户或合同
        <input type="search" value={search} placeholder="用户名称、编码、合同编号或状态"
          onChange={event => { setSearch(event.target.value); setPage(0); }}/>
      </label>
      {visible.length === 0 ? <p className="upstream-empty">没有符合条件的合同。</p> :
        <div className="upstream-table-wrap"><table className="upstream-contract-table">
          <thead><tr><th>用户</th><th>合同期</th><th>状态</th><th>价格原值</th><th>{year === "2026" ? "合同电量 MWh" : "交易总电量"}</th><th>变更</th></tr></thead>
          <tbody>{visible.map(row => <tr key={row.contract_no}>
            <td><strong>{row.user_name}</strong><small>{row.user_code}</small></td>
            <td>{row.start_date}<small>至 {row.end_date}</small></td>
            <td><span className={`upstream-status is-${row.status === "已确认" ? "ok" : "changed"}`}>{row.status}</span></td>
            <td>{priceText(year === "2026" ? row.fixed_price : row.fixed_average_price)}
              <small>{year === "2026" ? (row.linked_benchmark ?? "未联动") : "固定价格均价"}</small></td>
            <td>{precise.format(row.contract_energy)}</td><td>{row.change_count} 次</td>
          </tr>)}</tbody>
        </table></div>}
      <div className="upstream-pager">
        <span>匹配 {integer.format(filtered.length)} 份 · 第 {current + 1} / {pages} 页</span>
        <button type="button" disabled={current === 0} onClick={() => setPage(current - 1)}>上一页</button>
        <button type="button" disabled={current >= pages - 1} onClick={() => setPage(current + 1)}>下一页</button>
      </div>
    </div>
  </section>;
}

const mwh = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 5 });

function LedgerPanel({ledger, check}: {ledger: Snapshot["user_hourly"]; check: Snapshot["ledger_check"]}) {
  const [search, setSearch] = useState("");
  const [open, setOpen] = useState(false);
  const failure = check?.status === "failed";
  if (!ledger) return failure ? <p className="notice error">逐户台账检查失败，暂无有效数据。</p> : null;
  const visible = open ? ledger.rows.filter(row =>
    row.user_name.includes(search.trim()) || row.user_code.includes(search.trim())) : [];
  return <section className="panel upstream-section" aria-label="逐户分时台账">
    <div className="panel-head">
      <div><h2>逐户分时台账</h2><p>团队平台用户汇总 · 实绩以最新结算原件为准</p></div>
      <span>{ledger.date} · {ledger.rows.length} 户 · {mwh.format(ledger.total)} MWh</span>
    </div>
    <div className="upstream-section-body">
      {check && <p className={failure ? "notice error" : "upstream-synced"}>
        检查 {stamp(check.checked_at)} · {checkLabels[check.status]}
      </p>}
      <details className="upstream-recent" onToggle={e => setOpen(e.currentTarget.open)}>
        <summary>查看逐户 24 小时电量（MWh）</summary>
        {open && <>
          <label className="upstream-search">筛选用户
            <input type="search" placeholder="用户名称或编码" value={search} onChange={e => setSearch(e.target.value)}/>
          </label>
          {visible.length === 0 ? <p>没有符合条件的用户。</p> :
            <div className="upstream-table-wrap upstream-ledger"><table>
              <thead><tr><th>用户</th><th>日总量</th>
                {Array.from({length: 24}, (_, i) => <th key={i}>{hourText(i)}</th>)}</tr></thead>
              <tbody>{visible.map(row => <tr key={row.user_code}>
                <td>{row.user_name}<small>{row.user_code}</small></td><td>{mwh.format(row.total)}</td>
                {row.hours.map((v, i) => <td key={i}>{mwh.format(v)}</td>)}
              </tr>)}</tbody>
            </table></div>}
        </>}
      </details>
    </div>
  </section>;
}

function SyncButton({syncing, onClick}: {syncing: boolean; onClick: () => void}) {
  return <button type="button" className="btn primary upstream-sync" disabled={syncing} aria-busy={syncing}
    onClick={onClick}>
    <svg width="15" height="15" viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth="1.6"
      aria-hidden="true">
      <path d="M17 9a7 7 0 1 0-1.6 5.5M17 4v5h-5" />
    </svg>
    {syncing ? "同步中…" : "同步上游"}
  </button>;
}

export function UpstreamData({market}: {market: Market}) {
  const [range, setRange] = useState<Range>(90);
  const [syncing, setSyncing] = useState(false);
  const [syncNotice, setSyncNotice] = useState("");
  const [syncError, setSyncError] = useState("");
  const { data, error, retry, replace } = useQuery<Snapshot>(
    "/api/upstream?" + new URLSearchParams({market}), undefined, mirror ? undefined : monitorPollMs,
  );
  async function refreshUpstream() {
    if (mirror || syncing) return;
    setSyncing(true);
    setSyncNotice("");
    setSyncError("");
    try {
      const result = await send<Snapshot & {sync_error: string | null; sync_summary: string | null}>(
        "/api/upstream/refresh?" + new URLSearchParams({market}),
        {},
      );
      replace(result);
      if (result.sync_error) setSyncError(result.sync_error);
      else setSyncNotice("已完成检查。平台同步时间和当前数据批次见下方各项记录。");
    } catch (caught) {
      setSyncError(caught instanceof Error ? caught.message : "无法连接本机工作台");
    } finally {
      setSyncing(false);
    }
  }
  const feedback = <>
    {syncNotice && <p className="notice upstream-feedback" role="status">{syncNotice}</p>}
    {syncError && <p className="notice error upstream-feedback" role="alert">
      上游同步未完成：{syncError}。失败的数据集保留上次有效快照。
    </p>}
  </>;
  if (!data) return <main className="upstream-page">
    <header className="heading upstream-heading"><div><h1>上游数据</h1>
      <p>团队数据平台 · 海南市场只读快照</p></div></header>
    {feedback}
    {error ? <QueryStatus error={error} retry={retry} retryLabel="重新读取"/>
      : <p className="notice" role="status">正在读取上游数据快照…</p>}
  </main>;
  const byKey = new Map(data.datasets.map(dataset => [dataset.key, dataset]));
  const customer = byKey.get("customer_hourly");
  if (data.datasets.length === 0) return <main className="upstream-page">
    <header className="heading upstream-heading">
      <div><h1>上游数据</h1><p>团队数据平台 · 海南市场只读快照</p></div>
      {!mirror && <SyncButton syncing={syncing} onClick={refreshUpstream}/>}
    </header>
    {feedback}
    <section className="panel upstream-empty-state">
      <h2>尚无已校验的上游快照</h2>
      <p>{mirror
        ? "服务器只读副本不发起外网请求；本机同步后会随发布副本提供。"
        : "点击“同步上游”读取团队数据平台。系统会保留原始工作簿和内容指纹。"}</p>
      <code>uv run --no-sync python -m src.upstream sync</code>
    </section>
  </main>;
  const checked = data.datasets.flatMap(item => item.last_check ? [item.last_check.checked_at] : []).sort().at(-1);
  return <main className="upstream-page">
    <header className="heading upstream-heading">
      <div><h1>上游数据</h1><p>团队数据平台 → Gridline · 海南市场 · 原始只读快照</p></div>
      <div className="upstream-actions">
        {checked && <span className="upstream-synced">最近检查 {stamp(checked)}</span>}
        {!mirror && <SyncButton syncing={syncing} onClick={refreshUpstream}/>}
      </div>
    </header>
    {feedback}
    {error && <p role="alert" className="notice error">刷新失败，当前显示上次读取的快照。{error}</p>}
    <section className="upstream-provenance" aria-label="已同步的数据集">
      {data.datasets.map(dataset => <div key={dataset.key} title={dataset.endpoint}>
        <span>{dataset.name}</span><strong>{integer.format(dataset.rows)} <small>{dataset.date_from ? "日" : "份"}</small></strong>
        <small>{dataset.date_from ? `${dataset.date_from} 至 ${dataset.date_to}` : "合同快照"}</small>
        <small>当前批次 {stamp(dataset.fetched_at)}</small>
        {dataset.last_check && <>
          {dataset.last_check.platform_updated_at && <small>平台同步 {stamp(dataset.last_check.platform_updated_at)}</small>}
          <small>检查 {stamp(dataset.last_check.checked_at)} · {dataset.last_check.batch_id != null &&
            dataset.last_check.batch_id !== dataset.batch_id ? "已切换历史批次" : checkLabels[dataset.last_check.status]}</small>
        </>}
      </div>)}
    </section>
    <div className="upstream-toolbar">
      <p>各图从对应数据的最新日期往前按自然日取数，缺日不补零。合同表保留完整快照。</p>
      <RangeSwitch range={range} setRange={setRange}/>
    </div>
    {data.customer_hourly.length > 0 && <CustomerPanel rows={data.customer_hourly} range={range} checks={customer?.checks}/>}
    <LedgerPanel ledger={data.user_hourly} check={data.ledger_check}/>
    {data.market_hourly.length > 0 && <MarketPanel rows={data.market_hourly} range={range}/>}
    {(data.retail_contracts["2026"].length > 0 || data.retail_contracts["2027"].length > 0) &&
      <ContractsPanel contracts={data.retail_contracts}/>}
    <section className="panel upstream-method">
      <h2>快照如何进入 Gridline</h2>
      <div>
        <p><b>受控同步</b> 云端每小时触发海南三项同步，校验四份工作簿和逐户台账。两个年度的合同共用一次同步。</p>
        <p><b>口径独立</b> 上游原始快照独立于内部结算实绩；刷新不会覆盖名单、结算修订或预测，数值相同时也不把未声明单位改写为 MWh。</p>
        <p><b>内容去重</b> 按规范化记录计算指纹；内容未变不新增版本，重新取回旧内容会形成新的有序批次并恢复为当前快照。</p>
      </div>
      <p className="upstream-command">原始工作簿保存在采集端。缺失日期不补零，负电价不截断。单独同步可执行 <code>uv run --no-sync python -m src.upstream sync</code></p>
    </section>
  </main>;
}
