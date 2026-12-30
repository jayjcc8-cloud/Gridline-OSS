import { useState, type CSSProperties, type ReactNode } from "react";
import { clock, intervalLabel, mwh } from "../shared/api";

type Props = {
  label: string;
  series: { name: string; values: string[] }[];
  signed: boolean;
  bySign?: boolean;
  children: (hour: number) => ReactNode;
};

export function HourBars({ label, series, signed, bySign, children }: Props) {
  const values = series.flatMap((s) => s.values.map(Number));
  const magnitudes = values.map(Math.abs);
  const peak = Math.max(...magnitudes);
  // One linear scale shared by both curves, with zero exactly on a grid line.
  const unit = 10 ** Math.floor(Math.log10((peak || 1) / 4));
  const tick = Math.ceil(peak / 4 / unit) * unit || 1;
  const upper = Math.ceil(Math.max(0, ...values) / tick);
  const lower = signed ? Math.ceil(-Math.min(0, ...values) / tick) : 0;
  const count = upper + lower || 1;
  const zero = (100 * lower) / count;
  const scale = { "--step": 100 / count + "%", "--zero": zero + "%" } as CSSProperties;
  const [picked, setPicked] = useState<number>();
  const active = picked ?? magnitudes.indexOf(peak) % 24;
  return (
    <>
      <div className="ops-plot" style={scale} role="group" aria-label={label}>
        <div className="ops-axis">
          {Array.from({ length: count + 1 }, (_, i) => {
            const value = (count - lower - i) * tick;
            return <span key={i}>{value ? mwh(value) : "0"}</span>;
          })}
        </div>
        {series[0].values.map((_, hour) => (
          <button
            style={{ gridColumn: hour + 2 }}
            type="button"
            key={hour}
            aria-pressed={hour === active}
            aria-label={clock(hour) + " " + series.map((s) => s.name + " " + mwh(s.values[hour])).join("，")}
            tabIndex={hour === active ? 0 : -1}
            onKeyDown={(e) => {
              const next = { ArrowLeft: hour - 1, ArrowRight: hour + 1, Home: 0, End: 23 }[e.key];
              if (next === undefined) return;
              e.preventDefault();
              e.currentTarget.parentElement
                ?.querySelectorAll("button")
                [Math.max(0, Math.min(23, next))].focus();
            }}
            onClick={() => setPicked(hour)}
            onFocus={() => setPicked(hour)}
          >
            {series.map(({ name, values }, index) => {
              const v = Number(values[hour]);
              const height = (Math.abs(v) / (tick * count)) * 100;
              return (
                <i
                  key={name}
                  data-index={bySign ? (v > 0 ? 1 : 0) : index}
                  style={{ height: height + "%", bottom: zero - (v < 0 ? height : 0) + "%" }}
                />
              );
            })}
            <small>{String(hour).padStart(2, "0")}</small>
          </button>
        ))}
      </div>
      <div className="ops-reading" aria-live="polite">
        <strong>{intervalLabel(active)}</strong>
        {children(active)}
      </div>
    </>
  );
}
