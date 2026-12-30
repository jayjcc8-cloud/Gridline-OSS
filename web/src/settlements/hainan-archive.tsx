import { useEffect, useRef, useState } from "react";
import { QueryStatus } from "../shared/query-status";
import { intervalLabel, mwh, settlementFileUrl, useQuery } from "../shared/api";
import type { Market } from "../app/navigation";
import {
  marketArchiveCatalogUrl, rawReadingsUrl, resolveRawArchive, settlementIntervalUrl,
  type RawArchiveMonths, type SettlementState, type SettlementUpdate,
} from "./state";
import { unitPresentation } from "./presentation";
import "./hainan-archive.css";

const kinds: Record<string, string> = {
  "daily-export": "逐日导出", "monthly-export": "整月导出", "monthly-workbook": "整月加工工作簿",
};
type Source = { sha256: string; filename: string; kind: string; primary_sheet: string; date_count: number };
type Month = { dates: { count: number; ranges: [string, string][] } };
type Catalog = {
  date: string | null; latest_date: string | null; months: Record<string, Month>;
  counts?: { unique_settlement_dates?: number; unique_sha256?: number };
  sources: Source[]; has_differences: boolean; effective_source?: string | null;
};
type Reading = {
  source_row: number; user_code: string; user_name: string; account: string; meter: string;
  meter_name: string; batch: string; status: string; daily_raw: string | null; hours: (string | null)[];
};
type Results = { rows: Reading[]; date_rows: number; matching_rows: number; hour_labels: string[] };
type UserIntervalResult = {
  rows: { user_code: string; meter_count?: number; mwh: string | null }[];
  unit?: string | null; unit_status?: string | null;
};
const pageSize = 8;

function UserInterval({ market, code, day, revision, hour }: {
  market: Market; code: string; day: string; revision: number; hour: number;
}) {
  const query = useQuery<UserIntervalResult>(settlementIntervalUrl(market, day, revision, hour, code));
  if (!query.data) return <QueryStatus loading="正在读取标准化本户时段合计…" error={query.error} retry={query.retry} />;
  const row = query.data.rows.find(item => item.user_code === code) ?? query.data.rows[0];
  const unitLabel = unitPresentation(query.data.unit, query.data.unit_status).text;
  return <section className="hn-user-total" aria-label="标准化本户时段合计">
    <div><b>标准化本户时段合计</b><span>{intervalLabel(hour)} · {code} · 修订 {revision}</span></div>
    <div><strong>{row?.mwh != null ? mwh(row.mwh) : "—"}</strong> <span className="hn-unit">{unitLabel}</span>
      <span>{row
        ? `${row.meter_count != null ? row.meter_count + " 条" : "计量"}标准化汇总 · 非原件读数自行求和`
        : "此修订该户本段没有标准化观测"}</span></div>
  </section>;
}

function Readings({ market, source, day, revision, user, linkedSourceRow, hour, onAction }: {
  market: Market; source: Source; day: string; revision: number | null; user: string | null;
  linkedSourceRow: number | null; hour: number; onAction: SettlementUpdate;
}) {
  const [search, setSearch] = useState(user ?? "");
  const [query, setQuery] = useState(user ?? "");
  const [offset, setOffset] = useState(0);
  const [rowId, setRowId] = useState<number | null>(null);
  const previousRow = useRef(linkedSourceRow);
  useEffect(() => {
    if (linkedSourceRow !== null && linkedSourceRow !== previousRow.current) {
      setSearch(user ?? "");
      setQuery(user ?? "");
      setOffset(0);
      setRowId(null);
    }
    previousRow.current = linkedSourceRow;
  }, [linkedSourceRow, user]);

  const exact = !!user && query === user;
  const index = hour;
  const request = rawReadingsUrl(market, source.sha256, {
    date: day,
    ...(exact ? { userCode: query } : { q: query }),
    ...(linkedSourceRow !== null ? { sourceRow: linkedSourceRow } : {}),
    offset, limit: pageSize,
  });
  const { data, error, retry } = useQuery<Results>(request);
  const selected = data?.rows.find(row => row.source_row === rowId) ?? data?.rows[0];

  function clearRow() {
    if (linkedSourceRow !== null) onAction({type:"clear-source-row"});
  }
  function clearSearch() {
    clearRow();
    setSearch("");
    setQuery("");
    setOffset(0);
    setRowId(null);
  }

  return <section className="panel hn-readings" aria-label="原件计量点明细">
    <div className="panel-head"><h3>计量点分时明细</h3>
      <a className="hn-download" href={settlementFileUrl(market, source.sha256)} download>下载此版原件</a></div>
    <p className="hn-filename">{source.filename} · {source.primary_sheet}</p>
    {revision !== null && exact && <UserInterval market={market} code={user} day={day} revision={revision} hour={hour} />}
    <form className="hn-search" onSubmit={event => {
      event.preventDefault();
      clearRow();
      setQuery(search.trim());
      setOffset(0);
      setRowId(null);
    }}><label htmlFor="hn-search">查用户或计量点</label>
      <input id="hn-search" value={search} onChange={event => setSearch(event.target.value)} />
      <button className="btn" type="submit">查询</button>
      {query && <button className="trace-button" type="button" onClick={clearSearch}>清除筛选</button>}
    </form>
    {linkedSourceRow !== null && <p className="hn-filename" role="status">
      {error ? `未能核对原表第 ${linkedSourceRow} 行` : !data ? `正在定位原表第 ${linkedSourceRow} 行` :
        data.rows.some(row => row.source_row === linkedSourceRow) ? `已定位原表第 ${linkedSourceRow} 行`
          : `所选原件与日期中没有匹配原表第 ${linkedSourceRow} 行的记录`}
      {" · "}<button type="button" className="link-btn" onClick={clearRow}>展开本户计量点</button>
    </p>}
    {!data ? <QueryStatus loading="正在读取归档原件计量点…" error={error} retry={retry} /> : <>
      <div className="hn-readings-grid">
        <div className="hn-list">
          <p className="hn-subtitle">当日 {data.date_rows.toLocaleString()} 条计量记录{query && " · 命中 " + data.matching_rows + " 条"}</p>
          {data.rows.length > 0 ? <table><thead><tr><th>用户 / 计量点编码</th><th>{index}时原值</th><th>原表日电量</th></tr></thead>
            <tbody>{data.rows.map(row => <tr key={row.source_row} className={selected?.source_row === row.source_row ? "selected" : ""}>
              <td><button type="button" className="hn-point" onClick={() => setRowId(row.source_row)}
                aria-pressed={row.source_row === selected?.source_row}>
                {row.user_name || row.user_code}<small>{row.meter}</small></button></td>
              <td>{mwh(row.hours[index])}</td><td>{mwh(row.daily_raw)}</td></tr>)}</tbody></table>
            : <p className="empty-inline">没有符合本次查询的计量记录。</p>}
          {data.matching_rows > pageSize && <div className="pagination"><span>{offset + 1}–{Math.min(offset + pageSize, data.matching_rows)} / {data.matching_rows}</span>
            <button type="button" onClick={() => { setOffset(Math.max(0, offset - pageSize)); setRowId(null); }} disabled={!offset}>上一页</button>
            <button type="button" onClick={() => { setOffset(offset + pageSize); setRowId(null); }} disabled={offset + pageSize >= data.matching_rows}>下一页</button></div>}
        </div>
        {selected && <section className="hn-hourly" aria-label="所选计量点的 24 段原值">
          <h3>{selected.meter_name || selected.user_name}</h3>
          <p>{day} · 原表第 {selected.source_row} 行 · {selected.status || "确认状态未登记"}</p>
          <dl className="hn-identifiers"><dt>用户编码</dt><dd>{selected.user_code}</dd><dt>户号</dt><dd>{selected.account}</dd>
            <dt>计量点</dt><dd>{selected.meter}</dd><dt>结算批次</dt><dd>{selected.batch || "—"}</dd></dl>
          <dl className="hn-hours">{data.hour_labels.map((label, i) => <div key={label} data-hour={String(i)}
            aria-current={hour === i ? "true" : undefined}>
            <dt>{label}</dt><dd>{mwh(selected.hours[i])}</dd></div>)}</dl>
          <p>原件 0–23 时 · “—”为无读数 · 单位、时段端点和时区待核；不作为标准化电量或修订汇总。</p>
        </section>}
      </div>
    </>}
  </section>;
}

export function HainanArchive({ market, state, onAction }: {
  market: Market; state: SettlementState; onAction: SettlementUpdate;
}) {
  const { data, error, retry } = useQuery<Catalog>(marketArchiveCatalogUrl(market, state));
  const day = state.date || data?.date || "";
  const month = day.slice(0, 7);
  const months = data?.months ?? {};
  const resolution = resolveRawArchive(state, data);
  const { requested, effective, selected, conflict, pinned } = resolution;
  const pinnedRevision = pinned && state.revision !== null ? state.revision : null;

  function followEffective() {
    if (effective) onAction({type:"effective-raw", source:effective.sha256});
  }
  function viewRequestedRaw() {
    onAction({type:"raw-only"});
  }
  const hint = state.mode === "raw-only" ? "仅看原件 · 未绑定标准化修订；下方展示的是原件原值，不是标准化电量。"
    : state.revision !== null ? !pinned ? `结算修订 ${state.revision} · 尚未指定结算日期，尚未锁定生效原件。`
      : data?.effective_source == null ? `结算修订 ${state.revision} · 该日在此修订尚无到件记录。`
        : !effective ? `结算修订 ${state.revision} · 未能在当日清单中定位此修订的生效原件。`
          : conflict ? `结算修订 ${state.revision} · 链接原件与生效原件不一致，等待明确选择。`
            : `结算修订 ${state.revision} · 已定位当时生效的原件。`
      : state.invalidRevision !== null ? `修订参数 ${state.invalidRevision} 无效 · 原件未绑定标准化修订，仅展示归档原值。`
        : "";

  return <section className="hn-archive hn-extension" aria-label="归档原件扩展">
    <div className="hn-extension-head">
      <h3 id="hn-archive-title">归档原件与计量点</h3>
      <p>文件版本级原件扩展 · 原始口径，与标准化日汇总分开</p>
    </div>
    {!data ? <QueryStatus loading="正在读取归档原件目录…" error={error} retry={retry} /> : <>
      <div className="hn-filterbar"><div className="filters"><label>归档月份<select value={months[month] ? month : ""} onChange={event => {
        if (event.target.value) onAction({type:"month", month:event.target.value, archive:data as RawArchiveMonths});
      }}>{!months[month] && <option value="" disabled>选择月份</option>}{Object.keys(months).sort().reverse().map(key =>
        <option key={key} value={key}>{key}（{months[key].dates.count} 天）</option>)}</select></label></div>
        <p>归档 {data.counts?.unique_settlement_dates ?? "—"} 天 · {data.counts?.unique_sha256 ?? "—"} 份原件<br/>最近结算日 {data.latest_date ?? "—"}</p></div>
      {hint && <p className="hn-hint" role="status">{hint}</p>}
      {conflict && <div className="hn-hint">
        <p role="alert">{!requested ? "链接指定的原件不在当日清单中。" :
          !effective ? "无法确认链接原件属于所选修订。" : "链接指定原件与所选修订的生效原件不一致。未自动替换文件或原表行。"}</p>
        <div className="settlement-actions">
          {effective && <button type="button" className="btn" onClick={followEffective}>查看此修订的生效原件</button>}
          {requested && <button type="button" className="btn" onClick={viewRequestedRaw}>仅看链接原件，不绑定修订</button>}
        </div>
      </div>}
      <section className="panel hn-versions"><div className="panel-head"><h3>当日原件版本</h3><span>{data.sources.length} 个版本</span></div>
        {data.sources.length > 0 ? <div className="hn-versions-list">{data.sources.map(source => <div key={source.sha256}><label>
          <input type="radio" name={`settlement-source-${market}`} value={source.sha256}
            checked={selected?.sha256 === source.sha256} onChange={() => {
              if (pinned && effective?.sha256 === source.sha256) onAction({type:"effective-raw", source:source.sha256});
              else onAction({type:"raw-file", source:source.sha256});
            }} />
          <span><b>{kinds[source.kind] ?? source.kind}</b><span>{source.filename}</span>
            {pinned && effective?.sha256 === source.sha256 && <b>此修订生效</b>}
            {conflict && requested?.sha256 === source.sha256 && <b>链接指定</b>}</span>
          </label><a aria-label={"下载" + (kinds[source.kind] ?? source.kind) + "原件"}
            href={settlementFileUrl(market, source.sha256)} download>下载原件</a></div>)}</div>
          : <p className="hn-hint">所选日期尚无归档原件。可切换归档月份查看已到资料。</p>}
        {data.has_differences && state.revision === null && <p className="hn-hint">逐日版与整月版的计量点或电量存在差异。请选择要核对的原件。</p>}
        {state.source && !requested && !conflict && <p className="hn-hint">链接中的原件未覆盖所选日期，请从当日版本中重新选择。</p>}
      </section>
      {selected && day && <Readings key={`${market}:${day}:${selected.sha256}:${state.user ?? ""}`}
        market={market} source={selected} day={day} revision={pinnedRevision}
        user={state.user} linkedSourceRow={state.sourceRow} hour={state.hour} onAction={onAction} />}
    </>}
  </section>;
}
