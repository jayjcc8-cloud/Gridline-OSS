import { useEffect, useState } from "react";
import { mirror } from "../shared/api";
import { ArchiveDatePicker } from "../shared/archive-date-picker";
import { Dialog } from "../shared/forms";
import { marketName, marketPresentation } from "../app/markets";
import { businessNotices } from "../app/report-notices";
import { ReportNotices } from "../app/report-notice-list";
import { replacePageUrl, updatePageQuery, usePageQuery } from "../app/navigation";
import type { Market } from "../app/navigation";
import { PortfolioPicker, usePortfolio, type Source } from "../app/portfolio";
import { beijingInput, isDay, shiftDay } from "../shared/time";
import { operationTitles, portfolioMode, switchScope } from "../app/route";
import type { Operation, Scope } from "./routes";
import { Rosters } from "../portfolio/rosters";
import { Quality } from "../portfolio/quality";
import { Actuals } from "../portfolio/actuals";
import { LoadPatterns } from "../modeling/load-patterns";
import { Audit } from "./audit";
import { DeliveryOverview } from "../trading/delivery";
import { Positions } from "../trading/positions";
import { Benchmarks, Performance } from "../evaluation/evaluation";
import "./operations.css";

function Desk({ view, scope, source, refresh }: { view: Operation; scope: Scope; source: Source | null; refresh: () => void }) {
  switch (view) {
    case "rosters":
      return <Rosters scope={scope} revision={source?.revision} refresh={refresh} />;
    case "delivery":
      return <DeliveryOverview scope={scope} source={source} />;
    case "exposure":
    case "positions":
      return <Positions scope={scope} exposure={view === "exposure"} />;
    case "audit":
      return <Audit market={scope.market} source={source} />;
    default:
      if (!source) return <p className="notice">尚未收到可用结算，请先导入原件。</p>;
      switch (view) {
        case "load-patterns":
          return <LoadPatterns scope={scope} />;
        case "quality":
          return <Quality scope={scope} revision={source.revision} />;
        case "actuals":
          return <Actuals scope={scope} revision={source.revision} latestDay={source.date_to} />;
        case "benchmarks":
          return <Benchmarks scope={scope} revision={source.revision} />;
        case "performance":
          return <Performance scope={scope} revision={source.revision} />;
      }
  }
}

export default function Operations({ market, view }: { market: Market; view: Operation }) {
  const query = usePageQuery();
  const forward = view === "benchmarks" && query.get("comparison") === "forward";
  const evaluation = view === "quality" || view === "actuals" || view === "benchmarks" || view === "performance";
  const list = view === "performance" ? "reports" : evaluation && !forward ? "monitor" : "";
  const mode = portfolioMode(view);
  const {context, portfolios, selected: portfolio, pending, message} = usePortfolio(market, mode, list);
  const [adding, setAdding] = useState(false);
  const [name, setName] = useState("");
  const today = beijingInput().slice(0, 10);
  const [baseline,setBaseline] = useState(today);
  const { source, reason, revisions } = context.data ?? {};
  const duplicate = portfolios.includes(name.trim());
  const tomorrow = shiftDay(today, 1);
  const pinned = evaluation && !forward && query.get("revision");
  const selected = revisions?.find((r) => r.revision === (pinned ? Number(pinned) : source?.revision));
  const active =
    selected && source ? { ...source, revision: selected.revision, date_to: selected.date_to } : source;
  const latest = active?.date_to || today;
  const yesterday = shiftDay(today, -1);
  const defaultDay =
    view === "benchmarks"
      ? latest < today
        ? latest
        : yesterday
      : view === "quality" || view === "actuals" || view === "delivery"
        ? latest
        : view === "performance"
          ? today
          : tomorrow;
  const requested = query.get("day") || "";
  const backtest = view === "benchmarks";
  const delivery = query.get("delivery");
  // Old bookmarks used the same date for a future trial and a historical evaluation.
  const valid = isDay(requested) && requested >= "0001-01-01";
  const correctDay = backtest && !!requested && (!valid || requested > yesterday);
  const day = !requested || correctDay ? defaultDay : requested;
  useEffect(() => {
    if (view === "delivery" && !requested && !pending && !message) updatePageQuery({day});
    if (correctDay && context.data && (!pinned || selected)) {
      const fields: Record<string, string> = { day };
      if (valid && !delivery) fields.delivery = requested;
      updatePageQuery(fields);
    }
  }, [correctDay, context.data, pinned, selected, day, valid, requested, delivery, view, pending, message]);
  if (pending) return <main>{message}</main>;
  const scope = { market, portfolio, day };
  const label = view === "rosters" ? "起始日" : backtest ? "回测截至" : evaluation ? "统计截至" : "交付日";
  const semanticsView = evaluation || view === "load-patterns" || view === "delivery";
  const semanticNotices = active ? businessNotices({
    semantics: active,
    defaultNoticeKind: marketPresentation(market, portfolio).noticeKind,
  }) : [];
  return (
    <main className="ops">
      <div className="workspace-head">
        <h1>{operationTitles[view]}</h1>
        {view !== "audit" && (
          <div className="filters">
            {view === "rosters" && !mirror && (
              <button type="button" className="btn" onClick={() => setAdding(true)}>
                新增业务盘
              </button>
            )}
            <PortfolioPicker portfolios={portfolios} value={portfolio}/>
            {evaluation && !forward && (
              <label>
                结算修订
                <select
                  value={pinned || ""}
                  onChange={(e) => updatePageQuery({ revision: e.target.value, focus: "" })}
                >
                  <option value="">最新{source ? " · " + source.revision : ""}</option>
                  {pinned && !selected && <option value={pinned}>不可用</option>}
                  {revisions?.map((r) => (
                    <option value={r.revision} key={r.revision}>
                      {r.revision} · {r.date_to}
                    </option>
                  ))}
                </select>
              </label>
            )}
            {!forward && view !== "actuals" && <ArchiveDatePicker
              label={label}
              max={backtest ? yesterday : undefined}
              value={{ start: day, end: day }}
              onChange={({ start }) => {
                if (start)
                  updatePageQuery({ day: start, focus: "", position_revision: "", ...(view === "load-patterns" && { cutoff: "" }) });
              }}
            />}
          </div>
        )}
      </div>
      <div className="context-strip">
        <b>{marketName(market)}市场</b>
        {view !== "load-patterns" && active && (!pinned || selected) && (
          <span>
            结算修订 {active.revision} · 实绩截至 {active.date_to || "未登记"}
          </span>
        )}
        {reason && <span>{reason}</span>}
        <span>北京时间</span>
        <button className="ops-refresh" onClick={context.retry}>
          <svg
            width="15"
            height="15"
            aria-hidden="true"
            viewBox="0 0 20 20"
            fill="none"
            stroke="currentColor"
            strokeWidth="1.6"
          >
            <path d="M17 9a7 7 0 1 0-1.6 5.5M17 4v5h-5" />
          </svg>
          刷新资料
        </button>
      </div>
      {semanticsView && <ReportNotices notices={semanticNotices}/>}
      {adding && (
        <Dialog title="新增业务盘" close={() => setAdding(false)}>
          <form
            className="dialog-body"
            onSubmit={(event) => {
              event.preventDefault();
              if (!name.trim() || duplicate) return;
              const destination=new URL(switchScope(query,market,name.trim()),location.href);
              destination.searchParams.set("target",baseline);
              replacePageUrl(destination);
              setName("");
              setAdding(false);
            }}
          >
            <label>
              业务盘名称（代理组）
              <input required value={name} maxLength={256} onChange={(e) => setName(e.target.value)} />
            </label>
            <label>首份全量名单基准日<input type="date" required value={baseline} onChange={e=>setBaseline(e.target.value)}/></label>
            {duplicate ? <p role="alert">本省已有同名业务盘，请在业务盘列表中选择。</p> :
              <p>导入并确认第一份全量名单后登记业务盘。</p>}
            <footer>
              <button className="btn primary" disabled={!name.trim() || duplicate}>
                核对名单
              </button>
            </footer>
          </form>
        </Dialog>
      )}
      {message ?? (pinned && !selected ? (
        <p role="alert" className="notice error">
          该修订不可用于本页，请选择目录内的结算修订。
        </p>
      ) : (
        <Desk
          key={JSON.stringify([scope, active?.revision])}
          view={view}
          refresh={context.refresh}
          scope={scope}
          source={active ?? null}
        />
      ))}
    </main>
  );
}
