import { useMemo, useState } from "react";
import type { ReactNode } from "react";
import { marketPresentation } from "../app/markets";
import { intervalLabel, useQuery } from "../shared/api";
import { QueryStatus } from "../shared/query-status";
import { prettyDateTime } from "../shared/time";
import { Ledger } from "../operations/ledger";
import type { Scope } from "../operations/routes";
import {
  additionalCatalogRequested,
  mergeValidation,
  validationRequestPlan,
  validationSourceInput,
  type MergedValidation,
  type RawBatchResponse,
  type RawBatchRow,
  type ValidationBatch,
  type ValidationMethod,
} from "./catalog";
import {
  filterValidationBatches,
  formatMwh,
  formatWape,
  methodRoleLabel,
  metricStatusLabel,
  rawStatusLabel,
  resolveValidationFilter,
  validationComparison,
  validationFilterOptions,
  validationReportHref,
  validationSourceLabel,
  validationSummaryStatus,
} from "./validation-view";

type Counts = Record<string, number>;
const block = (h: number) => String(h).padStart(2, "0") + "–" + String(h+6).padStart(2, "0") + " 时";
const reasons: Record<string, string> = {
  override: "人工干预", both_missing: "两组缺样", manual_missing: "人工缺样", auto_missing: "自动缺样", scope: "计量范围不同",
};
const counts = (items: Counts) => Object.entries(items).map(([k,n]) => (reasons[k] || k) + " " + n + " 户").join("，");

function Details({ row, names }: { row: RawBatchRow; names: Readonly<Record<string, string>> }) {
  const coverage = row.coverage ?? {};
  const totals = row.totals ?? {};
  const scores = row.scores ?? {};
  const excluded = row.excluded ?? {};
  const fallbacks = row.fallbacks ?? {};
  return <details>
    <summary>{row.common ?? "—"} / {row.roster ?? "—"} 户 · 查看明细</summary>
    <p>冻结于 {row.frozen_at ? prettyDateTime(row.frozen_at, true) : "—"}，预测用实绩截至 {row.through ?? "—"}，相距 {row.gap ?? "—"} 天。</p>
    {row.reason && <p>{row.reason}</p>}
    {row.branch === "回退" && <p>机器学习采用区域预报回退，缺少独立三源，逐户按多日各半分配。</p>}
    {Object.keys(excluded).length > 0 && <p>排除 {counts(excluded)}</p>}
    {!!row.month_absent && <p>交付月无实绩，自动预测将 {row.month_absent} 户按零计入覆盖。</p>}
    {coverage.workbench != null && <p>连续三天实绩全零 {row.zeroed ?? "—"} 户，分时多日加权按零预测。{counts(fallbacks)}</p>}
    {row.ml_zero && <p>机器学习根据历史全零延续情况，按零预测 {row.ml_zero.applied} 户，组合逐时总量保持不变。{row.ml_zero.fallback}</p>}
    {row.issues && <p>实绩有效 {row.covered ?? "—"} 户，结算修订 {row.revision ?? "—"}，已留存 {row.revisions ?? "—"} 版评分。{counts(row.issues)}</p>}
    {Object.entries(coverage).map(([key,n]) => {
      const s = scores[key];
      return <p key={key}><b>{names[key] ?? key}</b>　覆盖 {n ?? "—"} 户，预测 {formatMwh(totals[key])} MWh
        {s && <><br/>WAPE {formatWape(s.wape)}，逐户绝差 {formatMwh(s.gross)} MWh，组合绝差节省 {formatMwh(s.saved)} MWh
          <br/>超线 {s.over?.length ?? "—"} 段，新增 {(s.added ?? []).map(block).join("、") || "无"}，消除 {(s.resolved ?? []).map(block).join("、") || "无"}
          <br/>最差时段 {s.worst ? block(s.worst.start) + " " + formatWape(s.worst.wape) : "—"}，最大偏差 {s.worst_hour ? intervalLabel(s.worst_hour.hour) + " " + formatMwh(s.worst_hour.error_mwh) + " MWh" : "—"}</>}
      </p>;
    })}
  </details>;
}

/** One aligned line per method, in the batch's normalized method order. */
function MethodLines({ entry, fallback = "—", children }: {
  entry: ValidationBatch;
  fallback?: ReactNode;
  children: (item: ValidationMethod) => ReactNode;
}) {
  if (!entry.methods.length) return <>{fallback}</>;
  return <>{entry.methods.map((item) => <div key={item.method.key}>{children(item)}</div>)}</>;
}

function BatchComparison({ rows, names, scope }: {
  rows: readonly ValidationBatch[];
  names: Readonly<Record<string, string>>;
  scope: Scope;
}) {
  const [picked, select] = useState("");
  const row = rows.find((entry) => entry.key === picked)
    ?? rows.find((entry) => entry.batch.validationPrimary)
    ?? rows[0];
  if (!row) return null;
  const comparison = validationComparison(row, names);
  return <section className="batch-comparison" aria-label="同批预测差异">
    <header>
      <div><b>同批预测差异</b><span>{row.raw.common ?? "—"} 户可比 · 相对{names.similar ?? "基准"} · MWh</span></div>
      <select aria-label="对比留样批次" value={row.key} onChange={(e) => select(e.target.value)}>
        {rows.map((entry) => <option value={entry.key} key={entry.key}>
          {entry.batch.day} · {entry.batch.label} · {prettyDateTime(entry.batch.cutoff ?? "")}
        </option>)}
      </select>
    </header>
    {comparison.comparable ? <>
      {comparison.methods.map((item) => <div key={item.key} className="batch-method">
        <span>{item.name}{item.algorithmId && <span className="batch-reports">
          {(["forecast", "review"] as const).map((report) => <a key={report}
            aria-label={item.name + (report === "forecast" ? "预测日报" : "复盘日报")}
            href={validationReportHref(scope, report, item.algorithmId ?? "")}>
            {report === "forecast" ? "预测" : "复盘"}</a>)}
        </span>}{item.note && <small>{item.note}</small>}</span>
        <b>{item.total}</b>
        <div className="batch-track" aria-hidden="true">
          <i className={item.direction} style={{width: item.width}}/>
        </div>
        <strong>{item.delta}</strong>
      </div>)}
      <p>{comparison.footer}</p>
    </> : <p>{comparison.message}</p>}
  </section>;
}

type RetryHandle = { readonly retry: () => void };

function ValidationNotices({ validation, ordinary, catalog }: {
  validation: MergedValidation;
  ordinary: RetryHandle;
  catalog: RetryHandle;
}) {
  const { ordinary: ordinaryState, catalog: catalogState } = validation.sources;
  return <>
    {ordinaryState.status === "loading" && catalogState.readable && <p className="notice" role="status">
      正在读取通用验证留样…
    </p>}
    {catalogState.status === "loading" && ordinaryState.readable && <p className="notice" role="status">
      正在读取附加研究目录…
    </p>}
    {(ordinaryState.status === "error" || ordinaryState.status === "stale") && <p className="notice error" role="alert">
      通用验证留样读取失败：{ordinaryState.error ?? "未知错误"}
      {ordinaryState.status === "stale" ? "（正在显示上次成功读取的内容）" : ""}
      {catalogState.readable ? "；下方仅显示已读取的可用内容，通用汇总不可用。" : ""}
      {" "}
      <button type="button" onClick={ordinary.retry}>重新读取通用验证</button>
    </p>}
    {(catalogState.status === "error" || catalogState.status === "stale") && <p className="notice error" role="alert">
      附加研究目录读取失败：{catalogState.error ?? "未知错误"}
      {catalogState.status === "stale" ? "（正在显示上次成功读取的研究留样）" : ""}
      {ordinaryState.readable ? "；通用验证内容不受影响。" : ""}
      {" "}
      <button type="button" onClick={catalog.retry}>重新读取研究目录</button>
    </p>}
  </>;
}

function useValidation(scope: Scope) {
  const { market, portfolio } = scope;
  const additionalCatalog = additionalCatalogRequested(
    { market, portfolio },
    marketPresentation(market, portfolio),
  );
  const plan = validationRequestPlan({ market, portfolio }, additionalCatalog);
  const catalogRequested = plan.catalog !== null;
  const ordinary = useQuery<RawBatchResponse>(plan.ordinary.url, undefined, plan.ordinary.pollMs);
  const catalog = useQuery<RawBatchResponse>(plan.catalog?.url ?? null, undefined, plan.catalog?.pollMs);
  const model = useMemo(() => mergeValidation({
    scope: { market, portfolio },
    ordinary: validationSourceInput({ data: ordinary.data, error: ordinary.error }),
    catalog: validationSourceInput({ data: catalog.data, error: catalog.error }, catalogRequested),
  }), [market, portfolio, catalogRequested, ordinary.data, ordinary.error, catalog.data, catalog.error]);
  return { model, ordinary, catalog };
}

/** The ordinary response's independent summary. It never includes research rows. */
function GeneralSummary({ validation }: { validation: MergedValidation }) {
  const d = validation.summary;
  const state = validationSummaryStatus(validation);
  const heading = <h2>独立验证汇总 <small>{state === "available" || state === "stale"
    ? <>仅覆盖通用主批 / 通用验证明细 · 共 {d.days ?? "—"} 天 · 已评分 {d.scored ?? "—"} 天 · 暂评 {d.partial ?? "—"} 天　最近检查 {d.checkedAt ? prettyDateTime(d.checkedAt, true) : "—"}</>
    : "仅覆盖通用主批 / 通用验证明细"}</small></h2>;
  if (state === "loading") {
    return <section className="ops-paper">
      {heading}
      <p className="ops-empty">正在读取通用验证留样…</p>
    </section>;
  }
  if (state === "unavailable") {
    return <section className="ops-paper">
      {heading}
      <p className="ops-empty">通用验证留样当前不可读，独立验证汇总不可用；上方仅显示已读取的附加研究目录内容。</p>
    </section>;
  }
  return <section className="ops-paper">
    {heading}
    {state === "stale" && <p className="ops-alert">正在显示上次成功读取的通用验证留样，独立验证汇总可能不是最新。</p>}
    <p className="ops-note">仅汇总交付前一天的自动末批，验证结果不影响采用或申报。本表只统计通用主批与通用验证明细，不含研究目录的即时试算、日前留样等附加批次。</p>
    <p className="ops-note">缺户时仅暂评 24 段实绩齐全的共同户。相对{validation.names.similar ?? "基准"}，节省为负表示误差增加。</p>
    <details className="ops-method"><summary>留样与评分口径</summary>
      <p>用最新到件实绩预测次日。结算或名单更新后追加留样，提前批次、人工配对及定版前样本单列。</p>
      <p>主批次按实绩完整性分组。组合 WAPE 为逐时绝差之和除以实绩绝对值之和。每六小时 WAPE 超过 10% 记一次超线，新增和消除均相对{validation.names.similar ?? "基准"}。</p>
    </details>
    {d.missing.length > 0 && <p className="ops-alert">未留样的交付日　{d.missing.join("、")}</p>}
    <Ledger rows={d.rows} empty="尚无可评分的交付日。" headers={["实绩", "提前量 / 实绩间隔", "日期 / 气象", "算法", "天数", "组合 WAPE", "组合绝差节省 MWh", "逐户绝差 MWh", "超线 / 新增 / 消除"]}
      render={(s) => <tr key={JSON.stringify(s)}>
        <td title={(s.methods ?? []).map(k => validation.names[k] ?? k).join("、")}>{s.status === "scored" ? "完整" : s.status === "incomplete" ? "暂评" : s.status ?? "—"} · {(s.methods ?? []).length} 组<br/>{s.roster_rule ? "交付月无实绩按零" : "原名单规则"}{s.ml_version && <><br/>{s.ml_version}</>}</td>
        <td>{s.lead ?? "—"} 天 / {s.gap ?? "—"}</td><td>{s.period ?? "—"} · {s.branch || "单源"}</td>
        <td>{validation.names[s.method ?? ""] ?? s.method ?? "—"}</td><td>{s.days ?? "—"}</td><td>{formatWape(s.wape)}</td>
        <td>{formatMwh(s.saved)}</td><td>{formatMwh(s.gross)}</td><td>{s.over ?? "—"} / {s.added ?? "—"} / {s.resolved ?? "—"}</td>
      </tr>} />
  </section>;
}

export function ForwardValidation({ scope }: { scope: Scope }) {
  const { model, ordinary, catalog } = useValidation(scope);
  const [filter, setFilter] = useState("all");
  const readable = model.sources.ordinary.readable || model.sources.catalog.readable;
  const loading = model.sources.ordinary.status === "loading" || model.sources.catalog.status === "loading";
  const options = validationFilterOptions(model);
  const active = resolveValidationFilter(options, filter);
  const rows = filterValidationBatches(model, active);
  const ordinaryRows = rows.filter((entry) => entry.origin === "ordinary");
  const catalogRequested = model.sources.catalog.requested;
  return <>
    <ValidationNotices validation={model} ordinary={ordinary} catalog={catalog} />
    {!readable
      ? loading
        ? <QueryStatus retry={() => { ordinary.retry(); catalog.retry(); }} loading="正在读取前瞻留样…" />
        : <p className="ops-empty">
          {model.unreadable.includes("ordinary") && model.unreadable.includes("catalog")
            ? "前瞻留样当前不可读；通用验证与附加研究目录均未能读取，请分别重试上方读取。"
            : model.unreadable.includes("ordinary")
              ? "通用验证留样当前不可读，无法显示通用批次与独立验证汇总；请重试上方读取。"
              : "附加研究目录当前不可读，请重试上方读取。"}
        </p>
      : <>
        {model.summary.notes.map(note => <p className="ops-alert" key={note}>{note}</p>)}
        <section className="ops-paper">
          <h2>逐日留样 <small>共 {model.batches.length} 批{catalogRequested
            ? `（通用 ${model.ordinaryBatches.length} · 研究目录 ${model.researchBatches.length}）` : ""}{!model.complete ? " · 来源未全部读取，当前仅为已读取部分" : ""}</small></h2>
          <p className="ops-note">统一列出通用验证批次与附加研究目录批次；通用明细与独立验证汇总只来自通用响应。研究批次只显示该行自身的验证字段，同批其他方法不借用评分；两类样本分别计分、不相加，也不代表采用或可申报。</p>
          <div className="batch-filters" role="group" aria-label="筛选留样批次">
            {options.map((option) => <button type="button" key={option.id} aria-pressed={active === option.id} onClick={() => setFilter(option.id)}>
              {option.label} <b>{option.count}</b>
            </button>)}
          </div>
          {ordinaryRows.length > 0
            ? <BatchComparison scope={scope} key={"compare-" + active} rows={ordinaryRows} names={model.names} />
            : <p className="ops-note">当前筛选没有通用验证批次，同批预测差异不适用。</p>}
          <Ledger key={active} rows={rows} empty={active === "all" ? "暂无留样批次。" : "当前筛选还没有批次，可切换到全部查看。"}
            headers={["交付日", "提前量", "资料截止", "实绩截至", "覆盖（评分 / 可比 / 名单）", "预测量 MWh", "组合 WAPE", "逐户 WAPE", "状态", "方法 / 日报", "通用明细"]}
            render={(entry) => {
              const raw = entry.raw;
              const batch = entry.batch;
              return <tr key={entry.key}>
                <td>
                  <b>{batch.day || "—"}</b>
                  <small>{batch.label} · {validationSourceLabel(entry)}</small>
                  {batch.frozenAt && <small style={{color:"var(--muted)"}}>冻结 {prettyDateTime(batch.frozenAt, true)}</small>}
                </td>
                <td>{batch.lead == null ? "—" : "D+" + batch.lead}</td>
                <td>{batch.cutoff ? prettyDateTime(batch.cutoff) : "—"}<br/>修订 {raw.input_revision ?? "—"}</td>
                <td><MethodLines entry={entry} fallback={raw.through ?? "—"}>{item => item.through ?? "—"}</MethodLines></td>
                <td><MethodLines entry={entry} fallback={<>{raw.covered ?? "—"} / {raw.common ?? "—"} / {raw.roster ?? "—"}</>}>
                  {item => <>{item.metrics.scoredUsers ?? "—"} / {item.metrics.comparableUsers ?? "—"} / {item.metrics.rosterUsers ?? "—"}</>}
                </MethodLines></td>
                <td><MethodLines entry={entry}>{item => formatMwh(item.metrics.predictedMwh)}</MethodLines></td>
                <td><MethodLines entry={entry}>{item => formatWape(item.metrics.portfolioWape)}</MethodLines></td>
                <td><MethodLines entry={entry}>{item => formatWape(item.metrics.userWape)}</MethodLines></td>
                <td><MethodLines entry={entry} fallback={rawStatusLabel(raw.status)}>{item => metricStatusLabel(item.metrics.status)}</MethodLines></td>
                <td style={{textAlign:"left"}}>
                  <MethodLines entry={entry}>{item => <>
                    <span>{item.method.name}{methodRoleLabel(item.method) && <span style={{marginLeft:4, fontSize:11, color:"var(--muted)"}}>{methodRoleLabel(item.method)}</span>}</span>
                    <span style={{marginLeft:8}}>
                      {(["forecast", "review"] as const).map((report) => <a key={report}
                        aria-label={item.method.name + (report === "forecast" ? "预测日报" : "复盘日报")}
                        href={validationReportHref(scope, report, item.method.algorithmId)}
                        style={{marginRight: report === "forecast" ? 8 : 0}}>
                        {report === "forecast" ? "预测" : "复盘"}
                      </a>)}
                    </span>
                  </>}</MethodLines>
                </td>
                <td style={{whiteSpace:"normal"}}>{entry.origin === "ordinary"
                  ? <Details row={raw} names={model.names} />
                  : "—"}</td>
              </tr>;
            }} />
        </section>
        <GeneralSummary validation={model} />
      </>}
  </>;
}
