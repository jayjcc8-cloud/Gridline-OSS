import { useMemo, useState } from "react";
import { intervalLabel, mwh, useQuery, type Value } from "../shared/api";
import { Dialog } from "../shared/forms";
import type { UserReferenceSegment } from "./forecast-api";
import { referencePlanText } from "./reference-plan";
import { historicalSeries, HourlyCurve } from "../shared/hourly-curve";
import { LoadHeatLegend, loadHeatColor, loadHeatScale } from "../shared/load-heat-scale";
import type { Series } from "../shared/hourly-curve";
import { marketLink } from "../app/navigation";
import "./user-history.css";

type DayStatus = "complete" | "partial" | "invalid" | "missing";
type HistoryDay = {
  date: string; day_type: string | null; status: DayStatus; record_status: string | null;
  values: Value[]; total_mwh: Value; reference: boolean;
};
type History = {
  user_code: string; market: string; name: string | null; settlement_revision: number;
  latest_date: string | null; window_start: string | null; reason: string | null;
  reference_dates: string[]; reference_segments?: UserReferenceSegment[]; model_values: Value[] | null; days: HistoryDay[];
};
const statusNames: Record<DayStatus, string> = {
  complete: "完整", partial: "部分缺段", invalid: "记录无效", missing: "未到件",
};
function total(values: Value[] | null): number | null {
  if (values?.length !== 24) return null;
  const numbers = values.map(value => value == null ? null : Number(value));
  return numbers.some(value => value == null || !Number.isFinite(value))
    ? null : (numbers as number[]).reduce((sum, value) => sum + value, 0);
}
export function UserHistoryDialog({candidateId, userCode, name, close}: {
  candidateId: string; userCode: string; name?: string | null; close: () => void;
}) {
  const [hour, setHour] = useState(0);
  return <Dialog title={`近15日分时对照 · ${name || userCode}`} close={close} className="user-history-dialog">
    <div className="dialog-body"><UserHistory candidateId={candidateId} userCode={userCode} hour={hour} chooseHour={setHour}/></div>
  </Dialog>;
}

export function UserHistory({candidateId, userCode, hour, chooseHour, targets}: {
  candidateId: string; userCode: string; hour: number; chooseHour: (hour: number) => void; targets?: Value[];
}) {
  const query = useQuery<History>(`/api/workbench/${encodeURIComponent(candidateId)}/user-history?` +
    new URLSearchParams({user_code: userCode, days: "15"}));
  const [selected, setSelected] = useState("");
  const [detailsOpen, setDetailsOpen] = useState(!targets);
  const data = query.data;
  const days = data?.days ?? [];
  const chosen = days.find(day => day.date === selected) ?? [...days].reverse().find(day => day.values.some(v => v !== null)) ?? days.at(-1);
  const history = useMemo(() => chosen && data?.latest_date ? historicalSeries(days, data.latest_date, chosen.date) : [],
    [days, data?.latest_date, chosen?.date]);
  const scale = useMemo(() => detailsOpen ? loadHeatScale(days) : null, [detailsOpen, days]);
  const series: Series[] = data ? [
    {label: data.reference_segments ? "本版分段参考曲线" : data.reference_dates.length ? `本版参考日均值（${data.reference_dates.length} 天）` : "本版未生成模型值",
      points: data.model_values ?? [], tone: "prediction"},
  ] : [];
  if (targets) series.push({label: "拟确认电量", points: targets, tone: "cohort"});
  if (chosen) series.push({label: chosen.date, points: chosen.values, tone: "actual"});
  return <section className="review-history" aria-label="近15日分时对照">
    <div className="history-heading"><h3>近 15 日分时曲线</h3>
      {chosen && <label>结算日<select value={chosen.date} onChange={e => setSelected(e.target.value)}>
        {[...days].reverse().map(day => <option key={day.date} value={day.date}>{day.date} · {statusNames[day.status]}</option>)}
      </select></label>}
    </div>
      {query.error && <p className="notice error" role="alert">{query.error} <button type="button" onClick={query.retry}>重试</button></p>}
      {!data && !query.error && <p role="status">正在读取该户在候选截止前的结算曲线…</p>}
      {data && data.reason && <p role="status" className="notice">{data.reason}</p>}
      {data && !data.reason && <>
        <div className="history-legend">
          <b>{intervalLabel(hour)} · MWh</b>
          {history.length > 0 && <span className="daily-history-key">历史逐日</span>}
          {series.map(line => <span key={line.tone} className={line.tone}>{line.label} {mwh(line.points[hour])}</span>)}
        </div>
        <HourlyCurve series={[...history, ...series]} selection={{hour, choose: chooseHour, label: "近15日分时曲线对照"}}/>
        <details className="history-details" open={detailsOpen} onToggle={e => setDetailsOpen(e.currentTarget.open)}>
          <summary>逐日逐时电量与参考日</summary>
          {detailsOpen && <>
            <div className="history-summary">
              <span>结算修订 <b>{data.settlement_revision}</b></span>
              <span>截至 <b>{data.latest_date}</b></span>
              <span>参考日 <b>{data.reference_segments ? referencePlanText(data.reference_segments) : data.reference_dates.join("、") || "无"}</b></span>
              <span>选中日 <b>{chosen ? `${chosen.date} · ${mwh(chosen.total_mwh)} MWh` : "—"}</b></span>
              <span>本版模型电量 <b>{mwh(total(data.model_values))} MWh</b></span>
            </div>
            <LoadHeatLegend scale={scale}/>
            <div className="history-scroll">
              <table className="history-heatmap" aria-label={`${userCode} 近15日分时电量与参考日`}>
                <thead><tr><th scope="col">日期</th>
                  {Array.from({length: 24}, (_, hour) => <th scope="col" key={hour}>{String(hour).padStart(2, "0")}</th>)}
                  <th scope="col">合计</th></tr></thead>
                <tbody>{[...days].reverse().map(day => <tr key={day.date}
                  className={(day.reference ? "reference " : "") + (chosen?.date === day.date ? "selected" : "")}>
                  <th scope="row"><button type="button" className="history-date" aria-pressed={chosen?.date === day.date}
                    onClick={() => setSelected(day.date)}>
                    <b>{day.date.slice(5)}</b>{day.reference && <em>参考日</em>}
                    <small>{day.day_type ?? "—"} · {statusNames[day.status]}</small>
                  </button></th>
                  {day.values.map((value, index) => {
                    return <td key={index} title={`${day.date} ${String(index).padStart(2, "0")}:00 · ${mwh(value)} MWh`}
                      className={`${value === null ? "heat-missing" : ""} ${day.status === "partial" ? "partial" : ""}`}
                      style={loadHeatColor(value,scale)}
                      onClick={() => {setSelected(day.date); chooseHour(index);}}>
                      {value == null ? "—" : mwh(value)}
                    </td>;
                  })}
                  <td className="history-total" title="该日 24 段合计">{mwh(day.total_mwh)}</td>
                </tr>)}</tbody>
              </table>
            </div>
            <p className="history-note">窗口取本候选冻结的结算修订 {data.settlement_revision} 和资料截止；之后的修订不会自动补入。参考日已标出，点日期或单元格可切换曲线对照。</p>
            <div className="history-actions">
              <a className="btn" href={marketLink(data.market, {action: "reference-days", candidate: candidateId})}>
                调整参考日并重新生成
              </a>
            </div>
          </>}
        </details>
      </>}
  </section>;
}
