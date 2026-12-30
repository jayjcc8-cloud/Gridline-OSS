import { useState, type ReactNode } from "react";
import { intervalLabel, mwh } from "../shared/api";
import { Dialog } from "../shared/forms";
import { HourBars } from "../operations/hour-bars";
import { Ledger } from "../operations/ledger";

type Hour = { hour: number; actual_mwh: string; predicted_mwh: string; error_mwh: string };
type HourScore = { hour: number; mae: string; bias: string; median: string; high: number; low: number };
export type Profile = {
  hours: HourScore[];
  mae: string;
  error_mwh: string;
  wape_pct: string | null;
  high: number;
  low: number;
};
type Series = { name: string; profile: Profile };
export type DailyCurve = Hour[];

function percent(value: string | null) {
  return value === null ? "—" : Number(value).toFixed(2) + "%";
}

function HourChart({ series }: { series: Series[] }) {
  const [metric, setMetric] = useState<"bias" | "mae" | "median">("bias");
  return (
    <>
      <div className="ops-tools">
        <h2>
          24 小时偏差分布<small>MWh</small>
        </h2>
        <select
          aria-label="分时指标"
          value={metric}
          onChange={(e) => {
            const value = e.target.value;
            setMetric(value === "bias" || value === "median" ? value : "mae");
          }}
        >
          <option value="bias">平均偏差</option>
          <option value="median">偏差中位数</option>
          <option value="mae">平均绝对误差</option>
        </select>
      </div>
      <HourBars
        key={metric}
        label="分时偏差，单位 MWh"
        signed={metric !== "mae"}
        series={series.map(({ name, profile }) => ({ name, values: profile.hours.map((h) => h[metric]) }))}
      >
        {(active) =>
          series.map(({ profile, name }, i) => {
            const h = profile.hours[active];
            return (
              <span key={name} className="ops-key" data-index={i}>
                {name}　平均偏差 <b>{mwh(h.bias)}</b>　中位数 {mwh(h.median)}　MAE {mwh(h.mae)}　高估 {h.high}{" "}
                天 / 低估 {h.low} 天
              </span>
            );
          })
        }
      </HourBars>
    </>
  );
}

export function Diagnostics({
  series,
  days,
  children,
}: {
  series: Series[];
  days: number;
  children?: ReactNode;
}) {
  return (
    <section className="ops-paper ops-scores">
      <Ledger
        headers={["可评 " + days + " 天", "逐时 MAE · MWh", "累计偏差 · MWh", "WAPE", "高估时段", "低估时段"]}
        rows={series.map((s, index) => ({ ...s, index }))}
        render={({ name, profile: p, index }) => (
          <tr key={name}>
            <td>
              <strong className="ops-key" data-index={index}>
                {name}
              </strong>
            </td>
            <td>
              <b>{mwh(p.mae)}</b>
            </td>
            <td>{mwh(p.error_mwh)}</td>
            <td>{percent(p.wape_pct)}</td>
            <td>{p.high}</td>
            <td>{p.low}</td>
          </tr>
        )}
      />
      <HourChart series={series} />
      <details className="ops-method">
        <summary>统计口径与指标</summary>
        {children}
        正偏差为高估，负偏差为低估。逐时 MAE 为各时段绝对误差的均值，零实绩时段也计入。 WAPE
        为逐时绝对误差之和除以逐时实绩绝对值之和，分母为零时显示「—」。
      </details>
    </section>
  );
}

export function DayDetail({
  day,
  curves,
  labels,
  children,
}: {
  day: string;
  curves?: DailyCurve[];
  labels: string[];
  children?: ReactNode;
}) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <button className="ops-link" onClick={() => setOpen(true)}>
        {curves ? "逐时明细" : "查看原因"}
      </button>
      {open && (
        <Dialog className="ops ops-dialog" title={day + " · 同户复核"} close={() => setOpen(false)}>
          <div className="dialog-body">
            {children}
            {curves && (
              <>
                <p>单位为 MWh，偏差为预测或采用量减同户实绩。</p>
                <Ledger
                  rows={curves[0]}
                  headers={["时段", "同户实绩", ...labels.flatMap((label) => [label, label + "偏差"])]}
                  render={(h) => (
                    <tr key={h.hour}>
                      <td>{intervalLabel(h.hour)}</td>
                      <td>{mwh(h.actual_mwh)}</td>
                      {curves.flatMap((curve, i) => [
                        <td key={labels[i]}>{mwh(curve[h.hour].predicted_mwh)}</td>,
                        <td key={labels[i] + "偏差"}>{mwh(curve[h.hour].error_mwh)}</td>,
                      ])}
                    </tr>
                  )}
                />
              </>
            )}
          </div>
        </Dialog>
      )}
    </>
  );
}
