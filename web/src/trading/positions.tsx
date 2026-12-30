import { DeliverySchedule, type Delivery } from "./delivery";
import { useState } from "react";
import { mirror, clock, intervalLabel, mwh, send, useQuery, shortId } from "../shared/api";
import { Dialog, useFormAction, useUnsavedChanges } from "../shared/forms";
import { readHourlyPaste, sameMwh } from "../shared/hourly-paste";
import { archiveLink, marketLink, updatePageQuery, usePageQuery } from "../app/navigation";
import { QueryStatus } from "../shared/query-status";
import { prettyDateTime } from "../shared/time";
import { Ledger } from "../operations/ledger";
import { HourBars } from "../operations/hour-bars";
import { endpoint } from "../operations/routes";
import type { Scope } from "../operations/routes";

type Version = {
  revision: number;
  source: string;
  actor: string;
  values: string[];
  total_mwh: string;
  saved_at: string;
  adoption_id: string | null;
  change_to_latest?: { hours: string[]; total_mwh: string };
};
type Plan = {
  schedule?: Delivery[];
  versions: Version[];
  official: { id: string; values: string[] } | null;
  gaps: string[] | null;
  short_mwh: string | null;
  excess_mwh: string | null;
  peak_short_hour: number | null;
  peak_excess_hour: number | null;
};
const hours = Array.from({ length: 24 }, (_, i) => i);

function PositionForm({
  scope,
  plan,
  close,
  saved,
}: {
  scope: Scope;
  plan: Plan;
  close: () => void;
  saved: (revision: number) => void;
}) {
  const [verified, setVerified] = useState(false);
  const [text, setText] = useState("");
  const [values, setValues] = useState<string[]>();
  const [actor, setActor] = useState("");
  const [source, setSource] = useState("");
  useUnsavedChanges(!!(text || actor || source));
  const [requestId] = useState(() => crypto.randomUUID());
  const prior = plan.versions[0];
  const revision = prior?.revision || 0;
  const changed = values && prior ? hours.filter((i) => !sameMwh(values[i], prior.values[i])) : [];
  const { busy, error, submit } = useFormAction("登记失败", async () => {
    if (!values) {
      const curve = readHourlyPaste(text, 0);
      if (curve.length !== 24 || curve.some((v) => v.length > 48))
        throw Error("请从 00:00 起提供完整 24 段，每段最多 48 个字符。");
      setVerified(false);
      setValues(curve);
      return;
    }
    if (!verified) throw Error("请先核对分时电量");
    const result = await send<{ revision: number }>("/api/operations/positions", {
      ...scope,
      actor,
      source,
      values,
      expected_revision: revision,
      adoption_id: plan.official?.id ?? null,
      request_id: requestId,
    });
    saved(result.revision);
  });
  return (
    <Dialog title="登记净持仓" className="ops ops-dialog" close={close} busy={busy}>
      <form className="dialog-body" onSubmit={submit}>
        <p>
          {scope.portfolio} · {scope.day} · 北京时间 · MWh
        </p>
        <p>净购为正，净售为负。登记后替换当日 24 段净持仓，仅保存到本地。</p>
        {!values ? (
          <>
            <label>
              分时净电量
              <textarea
                required
                rows={5}
                value={text}
                onChange={(e) => setText(e.target.value)}
                placeholder="00:00 起，24 段，单行或单列，无表头"
              />
            </label>
            <label>
              来源凭据
              <input
                required
                maxLength={500}
                value={source}
                onChange={(e) => setSource(e.target.value)}
                placeholder="成交单号或汇总文件版本"
              />
            </label>
            <label>
              登记人
              <input required maxLength={120} value={actor} onChange={(e) => setActor(e.target.value)} />
            </label>
          </>
        ) : (
          <>
            <p>
              {actor} · {source} · 保存为修订 {revision + 1}
            </p>
            {prior && (
              <p className="ops-alert">
                {changed.length
                  ? "与修订 " + revision + " 相比有 " + changed.length + " 段变化，已列出变更前的数值。"
                  : "与当前修订的 24 段电量完全相同，确认仍会新增一版记录。"}
              </p>
            )}
            <HourBars label="待登记净持仓，单位 MWh" series={[{name:"净持仓",values}]} signed bySign>
              {i => <span>待登记 {values[i]} MWh{prior && "　最新修订 "+prior.values[i]+" MWh"}</span>}
            </HourBars>
            <div className="ops-values">
              {values.map((v, i) => (
                <div key={i} data-changed={changed.includes(i)}>
                  <small>{clock(i)}</small>
                  <b>{v}</b>
                  {changed.includes(i) && <small>原 {prior.values[i]}</small>}
                </div>
              ))}
            </div>
            <label>
              <input
                type="checkbox"
                required
                checked={verified}
                onChange={(e) => setVerified(e.target.checked)}
              />{" "}
              已按时段核对全部净电量
            </label>
          </>
        )}
        {error && (
          <p role="alert" className="notice error">
            {error}
          </p>
        )}
        <footer>
          {values && (
            <button type="button" className="btn" disabled={busy} onClick={() => setValues(undefined)}>
              返回修改
            </button>
          )}
          <button
            className="btn primary"
            disabled={busy || !source.trim() || !actor.trim() || (!!values && !verified)}
          >
            {values ? "确认登记" : "核对 24 段"}
          </button>
        </footer>
      </form>
    </Dialog>
  );
}

function ExposureChart({ plan }: { plan: Plan }) {
  const { gaps, official, peak_short_hour: shortage, peak_excess_hour: surplus } = plan;
  if (!gaps || !official) return null;
  const peak = (hour: number | null) =>
    hour === null ? "无" : intervalLabel(hour) + " · " + mwh(gaps[hour].replace(/^-/, "")) + " MWh";
  return (
    <>
      <div className="ops-tools">
        <h2>分时敞口</h2>
        <span className="ops-key" data-index={1}>
          最大缺口　{peak(shortage)}
        </span>
        <span className="ops-key" data-index={0}>
          最大富余　{peak(surplus)}
        </span>
      </div>
      <HourBars label="分时敞口，单位 MWh" series={[{ name: "敞口", values: gaps }]} signed bySign>
        {(i) => (
          <span>
            正式采用 {mwh(official.values[i])}　净持仓 {mwh(plan.versions[0].values[i])}　敞口 {mwh(gaps[i])}{" "}
            MWh　{Number(gaps[i]) > 0 ? "缺口" : Number(gaps[i]) < 0 ? "富余" : "平衡"}
          </span>
        )}
      </HourBars>
    </>
  );
}

export function Positions({ scope, exposure }: { scope: Scope; exposure: boolean }) {
  const query = useQuery<Plan>(endpoint("positions", { ...scope, include_schedule: "true", ...(exposure && { latest_only: "true" }) }));
  const [open, setOpen] = useState(false);
  const [receipt, setReceipt] = useState(0);
  const pinned = usePageQuery().get("position_revision");
  const [filter, setFilter] = useState("all");
  const data = query.data;
  if (!data) return <QueryStatus {...query} />;
  const { versions, official, gaps } = data;
  const current = versions[0];
  const version = !exposure && pinned ? versions.find((v) => String(v.revision) === pinned) : current;
  if (!exposure && pinned && !version) {
    return (
      <p role="alert" className="ops-alert">
        当日没有这版持仓记录。
        <button className="ops-link" onClick={() => updatePageQuery({ position_revision: "" })}>
          返回最新持仓
        </button>
      </p>
    );
  }
  const change = !exposure ? version?.change_to_latest : undefined;
  const changed = change ? hours.filter((i) => !sameMwh(change.hours[i], "0")) : [];
  const short = gaps ? hours.filter((i) => Number(gaps[i]) > 0) : [];
  const excess = gaps ? hours.filter((i) => Number(gaps[i]) < 0) : [];
  const rows =
    filter === "changed" && change
      ? changed
      : filter === "short"
        ? short
        : filter === "excess"
          ? excess
          : hours;
  const link = (view: string) =>
    marketLink(scope.market, { view, portfolio: scope.portfolio, day: scope.day });
  return (
    <>
      <div className="ops-tools">
        {exposure ? (
          <a className="btn" href={link("positions")}>
            核对电量持仓
          </a>
        ) : (
          <>
            <button className="btn primary" disabled={mirror} onClick={() => setOpen(true)}>
              登记净持仓
            </button>
            <a className="btn" href={link("exposure")}>
              查看分时敞口
            </a>
          </>
        )}
        {official ? (
          <a
            href={marketLink(scope.market, { view: "reports", report: "forecast", adoption_id: official.id })}
          >
            正式采用 {shortId(official.id)}
          </a>
        ) : (
          <a href={archiveLink(scope.market, "day_ahead", scope.day)}>查当日预测档案</a>
        )}
      </div>
      {!!receipt && (
        <p className="ops-success" role="status">
          已登记持仓修订 {receipt}
        </p>
      )}
      {(!official || !current) && (
        <p className="ops-alert">
          敞口暂不可用 · {!official && "缺正式采用版（试算不计入）"}
          {!official && !current && " · "}{!current && "净持仓未登记"}
        </p>
      )}
      {current && current.adoption_id !== (official?.id ?? null) && (
        <p className="ops-alert">登记后正式采用版本已变化，请核对最新曲线。当前敞口按最新正式采用计算。</p>
      )}
      {!official && !current && data.schedule && <DeliverySchedule scope={scope} schedule={data.schedule}/>}
      {(official || current) && <section className="ops-paper ops-position">
        {gaps && <div className="ops-summary">
          <div>
            最新净持仓 · MWh<strong>{mwh(current?.total_mwh)}</strong>
          </div>
          <div>
            缺口合计 · MWh<strong className="ops-warn">{mwh(data.short_mwh)}</strong>
          </div>
          <div>
            富余合计 · MWh<strong>{mwh(data.excess_mwh)}</strong>
          </div>
        </div>}
        <ExposureChart plan={data} />
        <p className="ops-note">
          敞口 = 正式采用 − 最新净持仓 · 正值为缺口，负值为富余，分向累计。
        </p>
        {!exposure && version && (
          <div className="ops-tools">
            <label>
              查看持仓{" "}
              <select
                value={version.revision}
                onChange={(e) => {
                  updatePageQuery({ ...scope, position_revision: e.target.value });
                  setFilter("all");
                }}
              >
                {versions.map((v) => (
                  <option key={v.revision} value={v.revision}>
                    修订 {v.revision} · {prettyDateTime(v.saved_at, true)}
                  </option>
                ))}
              </select>
            </label>
            <span>
              {version.actor} · {version.source}
            </span>
            {version.adoption_id ? (
              <a
                href={marketLink(scope.market, {
                  view: "reports",
                  report: "forecast",
                  adoption_id: version.adoption_id,
                })}
              >
                查看登记时采用版
              </a>
            ) : (
              <small>登记时无正式采用</small>
            )}
          </div>
        )}
        {change && version && (
          <p className="ops-note">
            从修订 {version.revision} 到最新修订 {current.revision}，共 {changed.length} 段变化。净持仓从{" "}
            {version.total_mwh} 变为 {current.total_mwh} MWh，净变化 {change.total_mwh}{" "}
            MWh。敞口按最新修订计算。
          </p>
        )}
        {(gaps || change) && (
          <div className="ops-tools">
            <label>
              时段筛选
              <select value={filter} onChange={(e) => setFilter(e.target.value)}>
                <option value="all">全部 24 段</option>
                {gaps && <option value="short">缺口 · {short.length} 段</option>}
                {gaps && <option value="excess">富余 · {excess.length} 段</option>}
                {change && <option value="changed">持仓变化 · {changed.length} 段</option>}
              </select>
            </label>
          </div>
        )}
        <Ledger
            rows={rows}
            empty="无符合筛选条件的时段"
            headers={[
              "交付区间",
              "正式采用 / MWh",
              "最新净持仓 / MWh",
              "敞口 / MWh",
              ...(change && version ? ["修订 " + version.revision + " / MWh", "最新减历史 / MWh"] : []),
            ]}
            render={(i) => (
              <tr key={i}>
                <td>{intervalLabel(i)}</td>
                <td>{mwh(official?.values[i])}</td>
                <td>{change ? current.values[i] : mwh(current?.values[i])}</td>
                <td className={Number(gaps?.[i]) > 0 ? "ops-warn" : ""}>{mwh(gaps?.[i])}</td>
                {change && version && (
                  <>
                    <td>{version.values[i]}</td>
                    <td data-changed={changed.includes(i)}>{change.hours[i]}</td>
                  </>
                )}
              </tr>
            )}
          />
      </section>}
      {(official || current) && data.schedule && <DeliverySchedule scope={scope} schedule={data.schedule}/>}
      {open && (
        <PositionForm
          scope={scope}
          plan={data}
          close={() => setOpen(false)}
          saved={(rev) => {
            if (!query.isCurrent()) return;
            setReceipt(rev);
            setOpen(false);
            updatePageQuery({ position_revision: "" });
            setFilter("all");
            query.retry();
          }}
        />
      )}
    </>
  );
}
