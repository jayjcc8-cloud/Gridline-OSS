import { useEffect, useState } from "react";
import { mwh, useQuery } from "../shared/api";
import { ArchiveDatePicker, type DateSelection } from "../shared/archive-date-picker";
import { updatePageQuery, usePageQuery } from "../app/navigation";
import { QueryStatus } from "../shared/query-status";
import { isDay, prettyDateTime, shiftDay } from "../shared/time";
import { actualHours, actualsTsv, orderActualDays } from "./actuals-matrix";
import "./actuals.css";
import { endpoint, type Scope } from "../operations/routes";

export type ActualDay = {
  date: string;
  day_type: string | null;
  members: number | null;
  eligible: number | null;
  scope_excluded: number;
  received: number;
  complete: number;
  observed_mwh: string | null;
  values: (string | null)[];
};

export type ActualsData = {
  market: string;
  portfolio: string;
  revision: number;
  start: string;
  end: string;
  cutoff: string;
  days: ActualDay[];
};

export function coverage(day: ActualDay) {
  if (day.eligible == null) return "无名单";
  if (!day.eligible) {
    return day.scope_excluded ? `待核 ${day.scope_excluded} 户` : "名单为空";
  }
  const base = `${day.received}/${day.eligible} 户`;
  return day.scope_excluded ? `${base} · 待核 ${day.scope_excluded}` : base;
}

export function coverageDetail(day: ActualDay) {
  if (day.members == null || day.eligible == null) return "无当日名单基准";
  const parts = [
    `名单 ${day.members} 户`,
    `应汇总 ${day.eligible} 户`,
    `到件 ${day.received} 户`,
    `完整 ${day.complete} 户`,
  ];
  if (day.scope_excluded) parts.push(`口径待核 ${day.scope_excluded} 户`);
  return parts.join("，");
}

export function Actuals({
  scope,
  revision,
  latestDay,
}: {
  scope: Scope;
  revision: number;
  latestDay?: string | null;
}) {
  const requestedDays = Number(usePageQuery().get("days"));
  const days = Number.isInteger(requestedDays) && requestedDays >= 1 && requestedDays <= 366 ? requestedDays : 14;
  const start = shiftDay(scope.day, -(days - 1)) || scope.day;
  const maxDay = latestDay && isDay(latestDay) && latestDay > scope.day ? latestDay : scope.day;
  const query = useQuery<ActualsData>(
    endpoint("actuals", { ...scope, revision: String(revision), days: String(days) }),
  );
  const [copied, setCopied] = useState<"done" | "manual" | null>(null);
  const [windowError, setWindowError] = useState("");
  const data = query.data;
  const orderedDays = data ? orderActualDays(data.days) : [];
  const tsv = data ? actualsTsv(data.days) : "";

  useEffect(() => setCopied(null), [tsv]);
  useEffect(() => setWindowError(""), [scope.day, days]);

  function changeWindow(value: DateSelection) {
    const span = Math.round((Date.parse(value.end) - Date.parse(value.start)) / 86_400_000) + 1;
    if (!Number.isInteger(span) || span < 1 || span > 366) {
      setWindowError("统计窗口最多可查 366 天，请缩小起止范围。");
      return;
    }
    setWindowError("");
    updatePageQuery({ day: value.end, days: String(span), focus: "" });
  }

  async function copyTable() {
    try {
      await navigator.clipboard.writeText(tsv);
      setCopied("done");
    } catch {
      setCopied("manual");
    }
  }

  return (
    <>
      <section className="ops-paper actuals-table">
        <div className="ops-tools actuals-tools">
          <h2>逐日 24 段实绩</h2>
          <ArchiveDatePicker
            label="统计窗口"
            range
            value={{ start, end: scope.day }}
            max={maxDay}
            onChange={changeWindow}
          />
          <button type="button" className="btn primary" disabled={!orderedDays.length} onClick={copyTable}>
            复制表格
          </button>
        </div>
        <p className="ops-note actuals-scope">
          日总量仅汇总名单内已到电量（MWh） · 计量待核户除外 · 缺数留空，实测零保留
          {data && <> · 名单截止 {prettyDateTime(data.cutoff, true)}</>}
        </p>
        {windowError && (
          <p className="ops-alert actuals-window-error" role="alert">
            {windowError}
          </p>
        )}
        {copied === "done" && (
          <p className="ops-success actuals-feedback" role="status">
            已复制 {orderedDays.length} 天的 24 段实绩和到件日总量。
          </p>
        )}
        {copied === "manual" && (
          <div className="actuals-copy-fallback">
            <p className="ops-alert">浏览器未允许写入剪贴板，请全选下方内容后复制。</p>
            <textarea
              aria-label="实绩表格，行是 24 个时段和到件日总量、列是日期"
              readOnly
              autoFocus
              value={tsv}
              onFocus={(event) => event.target.select()}
            />
          </div>
        )}
        {!data ? (
          <QueryStatus {...query} loading="正在汇总逐日实绩…" />
        ) : !orderedDays.length ? (
          <p className="ops-empty">当前窗口没有实绩日期。</p>
        ) : (
          <div className="ops-scroll">
            <table aria-label="逐日分时实绩">
              <thead>
                <tr>
                  <th scope="col">时段</th>
                  {orderedDays.map((day) => (
                    <th
                      scope="col"
                      key={day.date}
                      title={coverageDetail(day)}
                      data-incomplete={day.eligible != null && day.received < day.eligible}
                    >
                      <span>{day.date}</span>
                      <small>
                        {day.day_type ?? "—"} {coverage(day)}
                      </small>
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {actualHours.map((hour, index) => (
                  <tr key={hour}>
                    <th scope="row">{hour}</th>
                    {orderedDays.map((day) => {
                      const value = day.values[index];
                      return (
                        <td key={day.date} data-missing={value == null}>
                          {mwh(value)}
                        </td>
                      );
                    })}
                  </tr>
                ))}
              </tbody>
              <tfoot>
                <tr>
                  <th scope="row">到件日总量</th>
                  {orderedDays.map((day) => (
                    <td key={day.date} data-missing={day.observed_mwh == null}>
                      {mwh(day.observed_mwh)}
                    </td>
                  ))}
                </tr>
              </tfoot>
            </table>
          </div>
        )}
      </section>
    </>
  );
}
