import { useQuery, shortId } from "../shared/api";
import { marketLink, type Market } from "../app/navigation";
import { QueryStatus } from "../shared/query-status";
import { prettyDateTime } from "../shared/time";
import { Ledger } from "./ledger";
import type { Source } from "../app/portfolio";
import { endpoint } from "./routes";

type AuditData = {
  positions: {
    portfolio: string;
    delivery_date: string;
    revision: number;
    actor: string;
    source: string;
    saved_at: string;
  }[];
  batches: {
    batch_id: string;
    portfolio: string;
    kind: string;
    known_at: string;
    imported_at: string;
    records: number;
  }[];
  receipts: {
    portfolio: string;
    delivery_date: string;
    actor: string;
    confirmed_at: string;
    mode: string;
    candidate_id: string;
    adoption_id: string;
  }[];
  broken: { day: string; original: string; candidate_id: string }[];
};

export function Audit({ market, source }: { market: Market; source: Source | null }) {
  const query = useQuery<AuditData>(endpoint("audit", { market }));
  const data = query.data;
  if (!data) return <QueryStatus {...query} />;
  const fields = [
    ["单位", source?.unit_status],
    ["时段", source?.interval_status],
    ["源时区", source?.source_timezone_status],
    ["到件时间", source?.availability_status],
  ];
  const pending = fields.filter(([, value]) => value && value !== "CONFIRMED").map(([name]) => name);
  const missing = new Set(data.broken.map((r) => r.original)).size;
  return (
    <>
      {source && (
        <section className="ops-paper">
          <div className="ops-tools">
            <h2>结算资料</h2>
            <a
              href={marketLink(market, {
                view: "settlements",
                revision: String(source.revision),
                date: source.date_to || "",
              })}
            >
              核对修订 {source.revision}
            </a>
          </div>
          <p className="ops-note">
            可用时间 {prettyDateTime(source.available_at, true)} · {source.availability_basis}
          </p>
          {!!pending.length && <p className="ops-alert">待核定字段包括{pending.join("、")}。</p>}
        </section>
      )}
      <section className="ops-paper">
        <h2>代理名单登记 · 最近 50 批</h2>
        <Ledger
          headers={["代理组", "来源批次", "类型", "关系数", "获知时间", "登记时间"]}
          rows={data.batches}
          render={(r) => (
            <tr key={r.portfolio + r.batch_id}>
              <td>{r.portfolio}</td>
              <td>{r.batch_id}</td>
              <td>{r.kind === "baseline" ? "全量" : "变更"}</td>
              <td>{r.records}</td>
              <td>{prettyDateTime(r.known_at, true)}</td>
              <td>{prettyDateTime(r.imported_at, true)}</td>
            </tr>
          )}
        />
      </section>
      <section className="ops-paper">
        <h2>采用记录 · 最近 50 次</h2>
        <Ledger
          headers={["交付日", "代理组", "用途", "确认人", "确认时间", "采用版本"]}
          rows={data.receipts}
          render={(r) => (
            <tr key={r.adoption_id}>
              <td>{r.delivery_date}</td>
              <td>{r.portfolio}</td>
              <td>{r.mode === "official" ? "正式" : "试算"}</td>
              <td>{r.actor}</td>
              <td>{prettyDateTime(r.confirmed_at, true)}</td>
              <td>
                <a
                  href={marketLink(market, {
                    view: "reports",
                    report: "forecast",
                    portfolio: r.portfolio,
                    candidate: r.candidate_id,
                    adoption_id: r.adoption_id,
                  })}
                >
                  {shortId(r.adoption_id)}
                </a>
              </td>
            </tr>
          )}
        />
      </section>
      <section className="ops-paper">
        <h2>净持仓登记 · 最近 50 次</h2>
        <Ledger
          headers={["交付日", "代理组", "持仓修订", "登记人", "登记时间", "来源凭据"]}
          rows={data.positions}
          empty="当前市场尚无净持仓登记"
          render={(r) => (
            <tr key={JSON.stringify([r.portfolio, r.delivery_date, r.revision])}>
              <td>{r.delivery_date}</td>
              <td>{r.portfolio}</td>
              <td>
                <a
                  href={marketLink(market, {
                    view: "positions",
                    portfolio: r.portfolio,
                    day: r.delivery_date,
                    position_revision: String(r.revision),
                  })}
                >
                  修订 {r.revision}
                </a>
              </td>
              <td>{r.actor}</td>
              <td>{prettyDateTime(r.saved_at, true)}</td>
              <td>{r.source}</td>
            </tr>
          )}
        />
      </section>
      <details className="ops-paper">
        <summary>
          预测修订追溯 · {data.broken.length} 条关联缺少 {missing} 个原始版本
        </summary>
        <Ledger
          headers={["交付日", "修订候选", "缺少的原始版本"]}
          rows={data.broken}
          empty="未发现失效的修订关联"
          render={(r) => (
            <tr key={r.candidate_id}>
              <td>{r.day}</td>
              <td>
                <a href={marketLink(market, { view: "forecast", portfolio: "", candidate: r.candidate_id })}>
                  {shortId(r.candidate_id)}
                </a>
              </td>
              <td>{r.original}</td>
            </tr>
          )}
        />
      </details>
    </>
  );
}
