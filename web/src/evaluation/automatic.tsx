import { useState } from "react";
import { mirror, intervalLabel, mwh, send, useQuery } from "../shared/api";
import { ArchiveDatePicker } from "../shared/archive-date-picker";
import { similarDayBaseline, similarDayMethod, type SimilarPlan } from "../forecast/forecast-api";
import { SimilarScores, weatherNames } from "../forecast/similar-scores";
import { Dialog, useFormAction } from "../shared/forms";
import { marketLink, updatePageQuery, usePageQuery } from "../app/navigation";
import { QueryStatus } from "../shared/query-status";
import { beijingInput, isDay } from "../shared/time";
import { Ledger } from "../operations/ledger";
import { NegativeNotice, type Negative } from "../operations/negative";
import { endpoint, type Scope } from "../operations/routes";

type Preview = {
  similar_days?: SimilarPlan;
  calendar_basis?: string;
  subtotal_hours?: string[];
  expected_candidate_id: string;
  settlement_revision: number;
  coverage: { members: number; covered: number; missing: number };
  total_mwh: string | null;
  observed_mwh: string | null;
  reference_days: { day: string; users: number; negative: Negative | null }[];
  negative_hours: { hour: number; mwh: string }[];
  gaps: { user_code: string; reason: string }[];
};

function SimilarSummary({ plan, hours }: { plan: SimilarPlan; hours: string[] }) {
  const fields = ["气温", ...plan.fields.map((key) => weatherNames[key])].join("、");
  const clock = (h: number) => String(h).padStart(2, "0") + ":00";
  return <>
    <p className="ops-note">负荷截至 {plan.load_through} · {fields} · 同日型按距离选取，每户每段最多四天，差一分权重减半。</p>
    <Ledger headers={["时段", "参考日与平均权重（参与加权户）"]} rows={plan.segments}
      render={(s) => <tr key={s.start}>
        <td>{clock(s.start)}–{clock(s.end)}</td>
        <td>{Object.entries(s.mean_weights).sort((a,b) => b[1]-a[1]).map(([d,w]) =>
          <span key={d} style={{ display: "inline-block", marginRight: 12 }}>{d.slice(5)}　{w < 0.0005 ? "<0.1" : (100*w).toFixed(1)}%</span>
        )}{!Object.keys(s.mean_weights).length && "本段无加权用户"}</td>
      </tr>} />
    <p className="ops-note">换段前后各一小时合并两段的同小时预测。
      {plan.zeroed != null && `${plan.zeroed} 户连续三天实绩全零，按零预测。`}{plan.segments[0].fallback} 户沿用{similarDayBaseline}。
      {Object.entries(plan.fallbacks).map(([reason,n]) => reason+" "+n+" 户").join("，")}</p>
    {!!plan.month_absent?.length && <details className="ops-note">
      <summary>交付月无实绩，{plan.month_absent.length} 户按零预测并计入覆盖</summary>
      <p>{plan.month_absent.join("、")}</p>
    </details>}
    <SimilarScores plan={plan}/>
    <details className="ops-note"><summary>查看 24 小时覆盖小计 · MWh</summary>
      <div className="ops-values">{hours.map((value,h) => <div key={h}><small>{intervalLabel(h)}</small>{mwh(value)}</div>)}</div>
    </details>
  </>;
}

export function Automatic({ scope, similar = false }: { scope: Scope; similar?: boolean }) {
  const [open, setOpen] = useState(false);
  const requested = usePageQuery().get("delivery") ?? "";
  const day =
    isDay(requested) && requested >= "0001-01-01"
      ? requested
      : beijingInput(Date.now() + 86400000).slice(0, 10);
  return (
    <>
      <button className={similar ? "btn primary" : "btn"} onClick={() => setOpen(true)}>
        <svg width="16" height="16" viewBox="0 0 16 16" aria-hidden="true">
          <path d="M8 2v12M2 8h12" stroke="currentColor" strokeWidth="1.6" />
        </svg>
        {similar ? "相似日自动预测" : "生成同星期试算候选"}
      </button>
      {open && <Trial key={scope.market + scope.portfolio} similar={similar} scope={scope} day={day} close={() => setOpen(false)} />}
    </>
  );
}

function Trial({ scope, day, close, similar }: { similar: boolean; scope: Scope; day: string; close: () => void }) {
  const [delivery, setDelivery] = useState(day);
  const [max, setMax] = useState("4");
  const [cutoff, setCutoff] = useState(() => beijingInput());
  const [actor, setActor] = useState("");
  const [requestId, setRequestId] = useState("");
  const input = {
    market: scope.market,
    portfolio: scope.portfolio,
    delivery_date: delivery,
    cutoff: cutoff + "+08:00",
  };
  const preview = useQuery<Preview>(
    !requestId ? null : similar ? endpoint("similar-preview", input) : endpoint("weekday-preview", { ...input, max_days: max }),
  );
  const data = requestId ? preview.data : null;
  const { busy, error, submit } = useFormAction("试算生成失败", async () => {
    if (cutoff.slice(0, 10) >= delivery || Date.parse(input.cutoff) > Date.now())
      throw Error("截止时间应已到达且早于交付日开始");
    if (!requestId) {
      updatePageQuery({ delivery });
      // A cancelled preview can have the same URL. Clear it before allowing another save.
      preview.retry();
      setRequestId(crypto.randomUUID());
      return;
    }
    if (!data || !actor.trim()) return;
    const result = await send<{ candidate_id: string }>("/api/forecasts", {
      ...input,
      ...(similar ? { method: similarDayMethod } :
        { method: "weekday_replay_v1", min_days: 1, max_days: Number(max), lookback_days: 28 }),
      expected_candidate_id: data.expected_candidate_id,
      actor: actor.trim(),
      request_id: requestId,
    });
    if (preview.isCurrent()) location.assign(marketLink(scope.market, { view: "forecast", portfolio: scope.portfolio, candidate: result.candidate_id }));
  });
  return (
    <Dialog className="ops trial-dialog" title={similar ? "相似日自动预测" : "同星期试算"} close={close} busy={busy}>
      <p className="ops-note">{scope.portfolio} · 交付日有效名单 · {similar ? "按当前业务盘和资料截止试算" : "前 28 天同星期 · 资料截止时可用修订"}</p>
      <form onSubmit={submit} className="ops-trial">
        <fieldset className="ops-tools" disabled={busy} onChange={() => setRequestId("")}>
          <ArchiveDatePicker label="交付日" disabled={busy} value={{ start: delivery, end: delivery }}
            onChange={({ start: value }) => { setDelivery(value); setRequestId(""); }} />
          <label>
            资料截止
            <input
              required
              type="datetime-local"
              step="1"
              value={cutoff}
              onChange={(e) => setCutoff(e.target.value)}
            />
          </label>
          {!similar && <label>
            参考日
            <select value={max} onChange={(e) => setMax(e.target.value)}>
              <option value="4">最多 4 天</option>
              <option value="1">最近 1 天</option>
            </select>
          </label>}
          {!requestId ? (
            <button key="preview" type="submit" className="btn primary">
              预览试算覆盖
            </button>
          ) : (
            <button key="cancel" type="button" className="btn" onClick={() => setRequestId("")}>
              取消预览
            </button>
          )}
        </fieldset>
        {requestId && !data && <QueryStatus {...preview} loading="正在试算名单覆盖和电量…" />}
        {data && (
          <>
            <div className="ops-summary">
              <div>
                覆盖户数 · 修订 {data.settlement_revision}
                <strong>
                  {data.coverage.covered} / {data.coverage.members}
                </strong>
              </div>
              <div>
                已覆盖电量 · MWh<strong>{mwh(data.observed_mwh)}</strong>
              </div>
              <div>
                全组电量 · MWh<strong>{mwh(data.total_mwh)}</strong>
              </div>
            </div>
            {data.calendar_basis && <p className="ops-note">{data.calendar_basis}</p>}
            {data.similar_days && data.subtotal_hours && <SimilarSummary plan={data.similar_days} hours={data.subtotal_hours} />}
            <div className="trial-references">
              <b>参考日</b>
              {data.reference_days.length
                ? data.reference_days.map((r) => (
                    <span key={r.day}>
                      {r.day}　{r.users} 户
                    </span>
                  ))
                : "无可用参考日"}
            </div>
            <NegativeNotice
              market={scope.market}
              revision={data.settlement_revision}
              dates={data.reference_days}
              samples
            />
            {!!data.negative_hours.length && (
              <p className="ops-alert">
                已覆盖用户的分时合计出现负值，请核查选样。
                {data.negative_hours
                  .map((h) => intervalLabel(h.hour) + "　" + mwh(h.mwh) + " MWh")
                  .join("，")}
              </p>
            )}
            {!!data.gaps.length && (
              <details className="ops-alert">
                <summary>{data.gaps.length} 户未覆盖，暂无全组电量 · 查看缺口用户</summary>
                <Ledger
                  headers={["用户编号", "原因"]}
                  rows={data.gaps}
                  render={(r) => (
                    <tr key={r.user_code}>
                      <td>{r.user_code}</td>
                      <td>{r.reason}</td>
                    </tr>
                  )}
                />
              </details>
            )}
            <div className="ops-tools">
              <label>
                操作人
                <input
                  required
                  disabled={busy}
                  maxLength={120}
                  value={actor}
                  onChange={(e) => {
                    setActor(e.target.value);
                    setRequestId(crypto.randomUUID());
                  }}
                />
              </label>
              <button className="btn primary" disabled={mirror || busy || !actor.trim()}>
                生成并打开试算
              </button>
            </div>
          </>
        )}
        {error && (
          <p role="alert" className="notice error">
            {error}
          </p>
        )}
      </form>
    </Dialog>
  );
}
