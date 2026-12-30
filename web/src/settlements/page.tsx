import { lazy, useEffect, useState } from "react";
import { intervalLabel, mwh, useQuery, type Day, type Hour } from "../shared/api";
import { ArchiveDatePicker } from "../shared/archive-date-picker";
import { UserDetail } from "./detail";
import { marketName, marketPresentation } from "../app/markets";
import { marketLink, updatePageQuery, usePageQuery, type Market } from "../app/navigation";
import { QueryStatus } from "../shared/query-status";
import { catalogAvailability, dayMetrics, dayStatus, semanticsPresentation, type DayStatusKind } from "./presentation";
import {
  defaultStandardPatch, latestCatalogRevision, originalExtensionPlan, parseSettlementState, patchForAction,
  rawIntentAfterAction, resolveStandard, settlementCatalogUrl, settlementDayUrl, withRawIntent,
  type SettlementCatalog, type SettlementState, type SettlementUpdate, type StandardResolution,
} from "./state";
import "./settlement-audit.css";

const HainanArchive = lazy(() => import("./hainan-archive").then(m => ({default:m.HainanArchive})));
const SettlementSamples = lazy(() => import("./source-samples").then(m => ({default:m.SettlementSamples})));

type SettlementDay = Day & {
  unit?: string | null;
  unit_status?: string | null;
  interval_status?: string | null;
  interval_semantics?: string | null;
  display_timezone?: string | null;
  source_timezone_status?: string | null;
  availability_status?: string | null;
  meter_scope?: string | null;
  semantics_version?: string | null;
  semantics_status?: string | null;
  semantics_statement?: string | null;
};

function countText(value: unknown) {
  if (typeof value === "number" && Number.isFinite(value)) return value.toLocaleString("zh-CN");
  if (typeof value === "string" && value.trim() !== "" && Number.isFinite(Number(value))) {
    return Number(value).toLocaleString("zh-CN");
  }
  return "—";
}

function HourProfile({hours, selected, onSelect, statusKind, unitText}: {
  hours: Hour[]; selected: number; onSelect: (hour: number) => void; statusKind: DayStatusKind; unitText: string;
}) {
  const values = hours.flatMap(point => {
    if (point.mwh === null) return [];
    const value = Number(point.mwh);
    return Number.isFinite(value) ? [value] : [];
  });
  const max = Math.max(0, ...values);
  const min = Math.min(0, ...values);
  const range = max - min || 1;
  const zero = -min / range * 100;
  const current = hours.find(point => point.hour === selected);
  const ticks = [max, (max + min) / 2, min];
  const readingLabel = statusKind === "observed" ? "本段标准化实绩" : "本段有效观测小计";
  return <section className="panel profile" aria-labelledby="profile-title">
    <div className="panel-head"><h2 id="profile-title">分时电量</h2>
      <label className="hour-select">定位时段<select value={selected} onChange={e => onSelect(Number(e.target.value))}>
        {hours.map(point => <option value={point.hour} key={point.hour}>{intervalLabel(point.hour)}</option>)}
      </select></label></div>
    <div className="plot" aria-label="按小时选择实绩">
      <div className="axis" aria-hidden="true">{ticks.map((tick, i) => <span key={i}>{mwh(tick)}</span>)}</div>
      <div className="hour-grid" onKeyDown={e => {
        const direction = { ArrowLeft: selected - 1, ArrowRight: selected + 1, Home: 0, End: 23 }[e.key];
        if (direction === undefined) return;
        e.preventDefault();
        const next = Math.max(0, Math.min(23, direction));
        onSelect(next);
        e.currentTarget.querySelector<HTMLButtonElement>(`[data-hour="${next}"]`)?.focus();
      }}>
        {hours.map(point => {
          const value = Number(point.mwh);
          const observed = point.mwh !== null && Number.isFinite(value);
          return <button key={point.hour} data-hour={point.hour} type="button" className="bucket"
            aria-pressed={point.hour === selected} tabIndex={point.hour === selected ? 0 : -1}
            aria-label={`${intervalLabel(point.hour)}，${observed ? mwh(point.mwh) + " " + unitText : "未观测"}`}
            title={`${intervalLabel(point.hour)}　${observed ? mwh(point.mwh) + " " + unitText : "未观测"}`}
            onClick={() => onSelect(point.hour)}>
            <span aria-hidden="true" className={observed ? "bar" : "bar missing"}
              style={{ bottom: `${zero + Math.min(observed ? value : 0, 0) / range * 100}%`,
                height: `${observed ? Math.abs(value) / range * 100 : 0}%` }} />
            <span className="x-tick" aria-hidden="true">{String(point.hour).padStart(2, "0")}</span>
          </button>;
        })}
      </div>
    </div>
    {current && <div className="selected-reading" aria-live="polite">
      <strong>{intervalLabel(selected)}</strong>
      <span>{readingLabel} <b className="num">{mwh(current.mwh)}</b> <span className="settlement-unit">{unitText}</span></span>
      <span>{current.mwh === null ? "本段无有效观测" : `本段有效观测 ${countText(current.users)} 户`}</span>
    </div>}
  </section>;
}

function DayView({market, date, revision, hour, user, onAction}: {
  market: Market; date: string; revision: number; hour: number; user: string | null; onAction: SettlementUpdate;
}) {
  const { data, error, retry } = useQuery<SettlementDay>(settlementDayUrl(market, date, revision));
  if (error) return <p className="notice error" role="alert">{error}。请核对交付日和修订号。 <button type="button" onClick={retry}>重新查询</button></p>;
  if (!data) return <p className="notice" role="status">正在查询标准化结算实绩…</p>;
  const status = dayStatus(data.status);
  if (status.kind === "no_data") return <section className="panel empty-state" role="status">
    <h2>该修订下，当日尚无到件记录</h2>
    <p>{date} 在修订 {revision} 中没有到件记录，不显示为 0 电量。可切换修订查看后续补到的数据，或另选交付日。</p>
  </section>;
  if (status.kind === "unknown") return <section className="panel empty-state" role="status">
    <h2>该修订的标准化日状态待核</h2>
    <p>{status.description}</p>
  </section>;
  const semantics = semanticsPresentation(data);
  const metrics = dayMetrics(data);
  const hours = Array.isArray(data.hours) ? data.hours : [];
  return <>
    <div className={`settlement-state-bar is-${status.kind}`} role="status">
      <strong>{status.label}</strong><span>{status.description}</span>
    </div>
    <section className="summary settlement-summary" aria-label="标准化日汇总">
      {metrics.map(metric => <div key={metric.key}>
        <span>{metric.label}</span>
        <strong className="num">
          {metric.key === "energy"
            ? mwh(metric.value as string | number | null | undefined)
            : countText(metric.value)} <small>{metric.key === "energy" ? semantics.unit.text : "户"}</small>
        </strong>
      </div>)}
    </section>
    {status.kind === "partial" && <p className="notice warning" role="status">
      部分到件：有效观测小计只汇总本修订已观测到的有效户段；缺失读数保持缺失，不按 0 计，不能当作全天完整实绩或用于补零合计。
    </p>}
    <section className="panel settlement-semantics" aria-label="口径、单位与到件依据">
      <div className="panel-head"><h3>口径、单位与到件依据</h3><span>{semantics.overall.label}</span></div>
      <dl>
        {semantics.facts.map(fact => <div key={fact.key} className={`is-${fact.state}`}>
          <dt>{fact.label}</dt><dd>{fact.value}</dd>
        </div>)}
        <div className="is-provided"><dt>接口口径说明</dt><dd>{semantics.statement ?? "未提供"}</dd></div>
      </dl>
      <p className="settlement-semantics-note">以上按本次接口实际字段标注；缺失、推定或未核定字段不作已确认展示。</p>
    </section>
    <HourProfile hours={hours} selected={hour} statusKind={status.kind} unitText={semantics.unit.text}
      onSelect={next => onAction({type:"hour", hour:next})} />
    <UserDetail market={market} date={date} revision={revision} hour={hour} user={user}
      unitText={semantics.unit.text} statusKind={status.kind} onAction={onAction} />
  </>;
}

function ErrorPanel({title, children, childrenAfter}: {title:string; children:React.ReactNode; childrenAfter?:React.ReactNode}) {
  return <section className="panel empty-state settlement-state" role="alert">
    <h2>{title}</h2>{children}{childrenAfter ? <div className="settlement-actions">{childrenAfter}</div> : null}
  </section>;
}

function SettlementStandard({market, state, catalog, catalogError, catalogRetry, onAction}: {
  market: Market; state: SettlementState; catalog: SettlementCatalog | undefined;
  catalogError: string | undefined; catalogRetry: () => void; onAction: SettlementUpdate;
}) {
  const latest = latestCatalogRevision(catalog);
  const revisions = catalog ? [...catalog.revisions].sort((a, b) => b.revision - a.revision) : [];
  const resolution: StandardResolution | null = catalog ? resolveStandard(state, catalog) : null;
  const dateValue = state.date ?? (resolution?.kind === "ready" ? resolution.date : "");
  const revisionValue = state.mode === "standard" && state.revision !== null ? String(state.revision)
    : state.mode === "unset" && resolution?.kind === "ready" ? String(resolution.revision) : "";

  let body: React.ReactNode;
  if (state.mode === "raw-only") {
    body = <section className="notice settlement-bridge" role="status">
      <strong>仅看原件 · 未绑定标准化修订</strong>
      <p>当前只核对归档原件原值，不查询、不展示标准化日汇总；原件原值不是标准化电量，也不冠以任何修订汇总。</p>
      <p>点击下方按钮或在上方修订列表明确选择修订即可回到标准化；换交付日或归档月份会清除旧原件与行号，并按新日期进入共享结算视图。</p>
      {latest && <div className="settlement-actions">
        <button type="button" className="btn primary" onClick={() => onAction({type:"revision", revision:String(latest.revision)})}>
          查看标准化修订 {latest.revision}
        </button>
      </div>}
      {catalogError && <p className="notice error" role="alert">标准化结算目录读取失败：{catalogError}
        {" "}<button type="button" onClick={catalogRetry}>重新读取目录</button>。原件扩展仍可独立读取。</p>}
      {!catalog && !catalogError && <p role="status">正在读取可用的标准化修订，不阻塞原件读取。</p>}
    </section>;
  } else if (state.mode === "invalid-revision") {
    body = <ErrorPanel title="结算修订参数无效" childrenAfter={<>
      {latest && <button type="button" className="btn primary" onClick={() => onAction({type:"revision", revision:String(latest.revision)})}>
        改用最新修订 {latest.revision}
      </button>}
      {state.source && <button type="button" className="btn" onClick={() => onAction({type:"raw-only"})}>仅看原件，清除无效修订</button>}
    </>}>
      <p>链接中的 revision “{state.invalidRevision}” 不是有效的正整数修订号。未自动回退到最新修订，也未查询或展示任何标准化汇总。</p>
      {catalogError && <p className="notice error">标准化结算目录读取失败：{catalogError}
        {" "}<button type="button" onClick={catalogRetry}>重新读取目录</button></p>}
    </ErrorPanel>;
  } else if (!catalog) {
    body = catalogError
      ? <QueryStatus error={catalogError} retry={catalogRetry} loading="正在读取结算目录…" retryLabel="重新读取目录"/>
      : <p className="notice" role="status">正在读取结算目录…</p>;
  } else {
    const resolved = resolution!;
    switch (resolved.kind) {
      case "invalid-date":
        body = <ErrorPanel title="交付日参数无效"><p>链接中的 date “{resolved.value}” 不是有效日期。未改用其他日期或修订，请重新选择交付日。</p></ErrorPanel>;
        break;
      case "missing-date":
        body = <ErrorPanel title="尚未指定有效交付日"><p>请选择交付日；修订选择不会自动绑定到其他日期。</p></ErrorPanel>;
        break;
      case "empty-catalog":
        body = <ErrorPanel title="标准化结算目录尚无可用修订"><p>无法展示标准化日汇总；原件扩展仍可按其能力独立读取，不能用原件原值代替标准化汇总。</p></ErrorPanel>;
        break;
      case "missing-revision":
        body = <ErrorPanel title="该修订在标准化目录中不存在" childrenAfter={<>
          {latest && latest.revision !== resolved.revision && <button type="button" className="btn primary"
            onClick={() => onAction({type:"revision", revision:String(latest.revision)})}>
            显式改用目录最新修订 {latest.revision}
          </button>}
          {state.source && <button type="button" className="btn" onClick={() => onAction({type:"raw-only"})}>仅看原件，不绑定修订</button>}
        </>}>
          <p>修订 {resolved.revision} 未在标准化结算目录中登记。未自动回退到最新修订，也未查询或展示任何标准化汇总。</p>
        </ErrorPanel>;
        break;
      case "ready": {
        const active = resolved.active;
        const availability = catalogAvailability(active);
        body = <>
          <details className="batch"><summary>批次信息</summary><dl>
            <dt>结算快照</dt><dd>{active.snapshot_id || "未提供"}</dd>
            <dt>目录到件时间</dt><dd>{availability.time === "未提供" ? "未提供"
              : <time dateTime={availability.time}>{availability.time}</time>}</dd>
            <dt>到件时间依据</dt><dd>{availability.basis}</dd>
            <dt>目录覆盖范围</dt><dd>{availability.coverage}</dd>
          </dl></details>
          <DayView key={`${market}:${resolved.date}:${resolved.revision}`} market={market}
            date={resolved.date} revision={resolved.revision} hour={state.hour} user={state.user} onAction={onAction} />
        </>;
        break;
      }
      default:
        body = <p className="notice" role="status">当前状态没有可展示的标准化结算实绩。</p>;
    }
  }

  return <>
    <div className="heading"><h2>{marketName(market)}分时结算实绩</h2>
      <div className="filters">
        <ArchiveDatePicker label="交付日" value={{start:dateValue, end:dateValue}} placeholder="选择交付日"
          onChange={({start}) => { if (start) onAction({type:"date", date:start}); }} />
        <label>结算修订<select value={revisionValue}
          disabled={(state.mode === "standard" || state.mode === "unset") && !catalog}
          onChange={e => { if (e.target.value) onAction({type:"revision", revision:e.target.value}); }}>
          {state.mode === "raw-only" && <option value="">仅看原件（未绑定修订）</option>}
          {state.mode === "invalid-revision" && <option value="">参数无效（未绑定修订）</option>}
          {state.mode === "unset" && !catalog && <option value="">正在读取修订目录…</option>}
          {state.mode === "standard" && state.revision !== null && !revisions.some(item => item.revision === state.revision) &&
            <option value={String(state.revision)}>修订 {state.revision}（目录未登记）</option>}
          {revisions.map(item => <option key={item.revision} value={item.revision}>修订 {item.revision}</option>)}
        </select></label>
      </div>
    </div>
    {body}
  </>;
}

export default function SettlementPage({market}: {market: Market}) {
  const query = usePageQuery();
  const parsedState = parseSettlementState(query);
  const rememberedRaw = parsedState.mode === "unset" && history.state?.settlementRawOnly === true;
  const state = withRawIntent(parsedState, rememberedRaw);
  const catalogQuery = useQuery<SettlementCatalog>(settlementCatalogUrl(market));
  const [linkedOriginal] = useState(() => {
    const params = new URLSearchParams(location.search);
    return !history.state?.settlementSamples &&
      (params.has("date") || params.has("revision") || params.has("source") || location.hash === "#originals");
  });
  const [originalOpen, setOriginalOpen] = useState(linkedOriginal);
  const [showSamples, setShowSamples] = useState(!linkedOriginal);
  const portfolio = query.get("portfolio");
  const plan = originalExtensionPlan(marketPresentation(market, portfolio || null).originalExtension);
  const catalog = catalogQuery.data;

  useEffect(() => {
    if (!originalOpen) return;
    const patch = defaultStandardPatch(state, catalog);
    if (patch) updatePageQuery(patch);
  }, [originalOpen, state.mode, state.date, state.revision, state.source, state.hour, catalog]);

  function act(action: Parameters<typeof patchForAction>[1]) {
    const patch = patchForAction(state, action);
    if (Object.keys(patch).length === 0) return;
    rememberRawIntent(rawIntentAfterAction(rememberedRaw, state, action));
    updatePageQuery(patch);
  }

  function rememberRawIntent(rawOnly: boolean) {
    const current = history.state;
    if (rawOnly) {
      if (current?.settlementRawOnly === true) return;
      history.replaceState({ ...current, settlementRawOnly: true }, "");
    } else {
      if (!current || current.settlementRawOnly !== true) return;
      const rest = { ...current };
      delete rest.settlementRawOnly;
      history.replaceState(rest, "");
    }
  }

  const loading = <QueryStatus error={catalogQuery.error} retry={catalogQuery.retry} loading="正在读取结算目录…"/>;
  const samples = catalog ? <SettlementSamples market={market} catalog={catalog}/> : loading;
  return <main className="source-bank"><div className="workspace-head"><h1>结算实绩</h1>
    <a className="btn" href={marketLink(market,{view:"samples",tab:"processing"})}>预测样本库</a></div>
    <details className="settlement-section" id="originals" open={originalOpen} onToggle={e => setOriginalOpen(e.currentTarget.open)}>
      <summary>核查结算原件与修订</summary>
      {originalOpen && <>
        <SettlementStandard market={market} state={state} catalog={catalog}
          catalogError={catalogQuery.error} catalogRetry={catalogQuery.retry} onAction={act} />
        {plan.kind === "file-versions" && <HainanArchive market={market} state={state} onAction={act} />}
      </>}
    </details>
    {linkedOriginal ? <details className="settlement-section" open={showSamples} onToggle={e => setShowSamples(e.currentTarget.open)}>
      <summary>按资料截止时间查询历史样本</summary>{showSamples && samples}
    </details> : samples}
  </main>;
}
