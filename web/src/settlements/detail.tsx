import { useEffect, useMemo, useRef, useState } from "react";
import { intervalLabel, mwh as formatMwh, settlementFileUrl, useQuery, useUserNames } from "../shared/api";
import type { Interval, Source, UserReading } from "../shared/api";
import type { Market } from "../app/navigation";
import { UserIdentity } from "../shared/user-identity";
import { settlementIntervalUrl, type SettlementUpdate } from "./state";
import type { DayStatusKind } from "./presentation";
import "./settlement-audit.css";

const evidenceNames = { original: "原件", reconstructed: "重建件", unlocated: "原件未定位" };
const pageSize = 10;

type SourceRecord = Partial<Source> & {
  source_id?: string | number | null;
  meter_count?: number | null;
  account?: string | null;
  meter?: string | null;
  user_name?: string | null;
  meter_name?: string | null;
  status?: string | null;
  mwh?: string | null;
};
type UserRow = Omit<UserReading, "sources"> & {sources: SourceRecord[]; meter_count?: number | null};
type IntervalRecord = Omit<Interval, "rows"> & {rows: UserRow[]};

function SourceEntry({ market, source }: { market: Market; source: SourceRecord }) {
  const meterSource = source.evidence === undefined &&
    (source.meter != null || source.meter_name != null || source.account != null || source.mwh != null);
  if (meterSource) {
    const fileName = source.file?.split("/").at(-1);
    return <article className="source-entry">
      <div className="source-name"><span className="tag">原件计量点</span>
        <strong>{fileName || "原件文件名缺失"}</strong>
      </div>
      <dl className="source-values">
        <dt>原表位置</dt><dd>{source.row != null ? `第 ${source.row} 行` : "行号缺失"}{source.sheet ? ` · ${source.sheet}` : ""}</dd>
        {source.file && <><dt>原表文件路径</dt><dd className="path" dir="ltr">{source.file}</dd></>}
        <dt>户号</dt><dd>{source.account || "缺失"}</dd>
        <dt>计量点</dt><dd>{source.meter || "缺失"}</dd>
        {source.meter_name && <><dt>计量点名称</dt><dd>{source.meter_name}</dd></>}
        <dt>原件确认状态</dt><dd>{source.status || "未登记"}</dd>
        <dt>该时段原件原值</dt><dd>{source.mwh != null ? formatMwh(source.mwh) : "—"} <span>（原件口径，未核定）</span></dd>
      </dl>
      <p className="source-note">此为原件计量点的原始读数，仅作来源定位；不是标准化电量，单位与时段端点待核。</p>
    </article>;
  }
  const evidence = source.evidence;
  const address = source.row != null && source.excel_column ? `${source.excel_column}${source.row}` : null;
  return <article className="source-entry">
    <div className="source-name"><span className="tag">{evidence ? evidenceNames[evidence] ?? "来源状态待核" : "来源状态未登记"}</span>
      <strong>{source.file || source.retained_file?.split("/").at(-1) || "仅有来源登记"}</strong>
    </div>
    <dl className="source-values">
      <dt>工作表</dt><dd>{source.sheet ?? "待定位"}</dd>
      <dt>原表位置</dt><dd>{address
        ? `${address}（第 ${source.row} 行，${source.excel_column} 列）` : "保留件行列待核实"}</dd>
      <dt>原时段表头</dt><dd>{source.column || "待确认"}</dd>
      {evidence !== "original" && source.recorded_row != null &&
        <><dt>登记件行号</dt><dd>第 {source.recorded_row} 行</dd></>}
      {source.retained_file && <><dt>本地文件位置</dt>
        <dd className="path" dir="ltr">private-data/{market}/{source.retained_file}</dd></>}
      {evidence === "reconstructed" && source.recovery_record &&
        <><dt>恢复记录</dt><dd>{source.recovery_record}</dd></>}
      {evidence === "reconstructed" && source.reconciled_hourly_rows != null &&
        <><dt>已核对户段</dt><dd>{source.reconciled_hourly_rows}</dd></>}
    </dl>
    {evidence !== "unlocated" && source.retained_sha256 &&
      <a className="download" href={settlementFileUrl(market, source.retained_sha256)} download>
        {evidence === "reconstructed" ? "下载重建件" : "下载原件"}
      </a>}
    {(source.registered_sha256 || source.retained_sha256) &&
      <details className="hashes"><summary>核对 SHA-256 指纹</summary>
        <dl className="source-values">
          <dt>登记件</dt><dd>{source.registered_sha256 ?? "无登记"}</dd>
          <dt>保留件</dt><dd>{source.retained_sha256 ?? "待核实"}</dd>
        </dl>
      </details>}
  </article>;
}

function UserLedger({ market, rows, names, hour, user, unitText, onAction }: {
  market: Market; rows: UserRow[]; names?: Record<string, string>; hour: number;
  user: string | null; unitText: string; onAction: SettlementUpdate;
}) {
  const [search, setSearch] = useState(user ?? "");
  const [page, setPage] = useState(0);
  const [selected, setSelected] = useState<string | null>(user);
  const evidencePanel = useRef<HTMLElement>(null);
  useEffect(() => {
    setSearch(user ?? "");
    setSelected(user);
    setPage(0);
  }, [user]);
  const matches = useMemo(() => {
    const linkedUser = user ?? "";
    if (linkedUser && search === linkedUser) return rows.filter(row => row.user_code === linkedUser);
    const needle = search.trim().toLowerCase();
    return rows.filter(row => !needle || row.user_code.toLowerCase().includes(needle)
      || names?.[row.user_code]?.toLowerCase().includes(needle))
      .sort((a, b) => {
        if (a.mwh === null) return b.mwh === null ? a.user_code.localeCompare(b.user_code) : 1;
        if (b.mwh === null) return -1;
        return Number(b.mwh) - Number(a.mwh) || a.user_code.localeCompare(b.user_code);
      });
  }, [rows, names, search, user]);
  const count = Math.ceil(matches.length / pageSize);
  const visible = matches.slice(page * pageSize, (page + 1) * pageSize);
  const current = visible.find(row => row.user_code === selected) ?? visible[0];

  return <div className="ledger-grid">
    <div className="users">
      <div className="user-filter"><label htmlFor="user-search">按企业名称或用户编号查找</label>
        <input id="user-search" type="search" value={search} autoComplete="off"
          onChange={e => { setSearch(e.target.value); setPage(0); }} /></div>
      {visible.length === 0 ? <p className="empty-inline">{rows.length ? "没有匹配此名称或编号的用户。" : "该时段没有用户记录。"}</p>
        : <table className="user-table"><thead><tr><th>企业 / 用户编号</th><th>实绩（{unitText}）</th><th>来源</th></tr></thead>
          <tbody>{visible.map(row => <tr key={row.user_code} className={current?.user_code === row.user_code ? "selected" : ""}>
            <td><UserIdentity code={row.user_code} name={names?.[row.user_code]}/></td><td className="num">{formatMwh(row.mwh)}</td>
            <td><button type="button" className="trace-button" aria-label={`核对用户 ${row.user_code} 的来源`}
              aria-controls="user-evidence" aria-pressed={current?.user_code === row.user_code}
              onClick={() => {
                setSelected(row.user_code);
                onAction({type:"user", user:row.user_code});
                if (window.matchMedia("(max-width: 800px)").matches) evidencePanel.current?.focus();
              }}>核对</button></td>
          </tr>)}</tbody></table>}
      {count > 0 && <div className="pagination"><span>{matches.length} 户 · 第 {page + 1} / {count} 页</span>
        <button type="button" disabled={page === 0} onClick={() => setPage(page - 1)}>上页</button>
        <button type="button" disabled={page + 1 >= count} onClick={() => setPage(page + 1)}>下页</button>
      </div>}
    </div>
    <section id="user-evidence" ref={evidencePanel} tabIndex={-1} className="evidence" aria-label="当前用户来源">
      <h3>来源定位</h3>
      {current ? <><div className="reading-title"><b><UserIdentity code={current.user_code} name={names?.[current.user_code]}/></b>
        <span>{intervalLabel(hour)}　{formatMwh(current.mwh)} <span className="settlement-unit">{unitText}</span></span></div>
        {current.mwh === null && <p className="warning">本段未观测到有效电量。</p>}
        {current.sources.length > 0
          ? current.sources.map((source, i) => <SourceEntry market={market} source={source} key={current.user_code + i} />)
          : <p className="empty-inline">该户段暂无可定位的来源记录。</p>}
      </> : <p className="empty-inline">有匹配记录后可核对来源。</p>}
    </section>
  </div>;
}

export function UserDetail({ market, date, revision, hour, user, unitText, statusKind, onAction }: {
  market: Market; date: string; revision: number; hour: number; user: string | null;
  unitText: string; statusKind: DayStatusKind; onAction: SettlementUpdate;
}) {
  const { data, error, retry } = useQuery<IntervalRecord>(settlementIntervalUrl(market, date, revision, hour));
  const { names } = useUserNames(market, revision);
  return <section className="panel ledger" aria-labelledby="ledger-title" aria-busy={!data && !error}>
    <div className="panel-head"><h2 id="ledger-title">用户明细与来源</h2>
      <span>{intervalLabel(hour)} · {statusKind === "observed" ? "完整实绩" : "部分到件有效观测"} · {unitText}</span></div>
    {error ? <p className="notice error" role="alert">{error}。 <button type="button" onClick={retry}>重新查询</button></p>
      : data ? <UserLedger key={settlementIntervalUrl(market, date, revision, hour)} market={market}
        rows={data.rows} names={names} hour={hour} user={user} unitText={unitText} onAction={onAction} />
      : <p className="notice" role="status">正在读取该时段的用户明细…</p>}
  </section>;
}
