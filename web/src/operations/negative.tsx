import { intervalLabel, mwh } from "../shared/api";
import { settlementLink, type Market } from "../app/navigation";
import { Ledger } from "./ledger";

export type Negative = {
  count: number;
  users: number;
  points: { user_code: string; hour: number; mwh: string }[];
};
type Day = { day: string; negative?: Negative | null };

export function NegativeNotice({
  market,
  revision,
  dates,
  detail = false,
  samples = false,
}: {
  market: Market;
  revision: number;
  dates: Day[];
  detail?: boolean;
  samples?: boolean;
}) {
  const rows = dates.flatMap(
    ({ day, negative }) => negative?.points.map((point) => ({ ...point, day })) ?? [],
  );
  if (!rows.length) return null;
  const count = dates.reduce((n, row) => n + (row.negative?.count ?? 0), 0);
  const min = rows.reduce((a, b) => (Number(a.mwh) < Number(b.mwh) ? a : b));
  const original = (r: typeof min) => settlementLink(market, r.day, revision, r.user_code, r.hour);
  return (
    <aside className="ops-alert" aria-label="负值核查">
      <div>
        <b>
          {samples ? "参考样本" : detail ? "当日到件" : "可评实绩"} · {count} 个负值户段
        </b>
        <span>
          最低 <strong>{mwh(min.mwh)} MWh</strong>（{min.day} {intervalLabel(min.hour)}）
        </span>
        <a href={original(min)}>{samples ? "核查参考日原件" : "核查负值原件"}</a>
      </div>
      {rows.length > 1 && (
        <details>
          <summary>{detail ? "查看全部负值户段" : "查看各日最低值"}</summary>
          <Ledger
            rows={rows}
            headers={["日期", "用户编号", "时段", "电量 · MWh", "原件"]}
            render={(r) => (
              <tr key={r.day + "/" + r.user_code + "/" + r.hour}>
                <td>{r.day}</td>
                <td>{r.user_code}</td>
                <td>{intervalLabel(r.hour)}</td>
                <td>{mwh(r.mwh)}</td>
                <td>
                  <a href={original(r)}>查结算原件</a>
                </td>
              </tr>
            )}
          />
        </details>
      )}
    </aside>
  );
}
