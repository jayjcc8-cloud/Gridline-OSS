import { useEffect, type ReactNode } from "react";
import { useQuery, type Revision } from "../shared/api";
import { resolvePortfolio, type PortfolioMode } from "./route";
import { changePortfolio, updatePageQuery, usePageQuery, type Market } from "./navigation";
import { QueryStatus } from "../shared/query-status";

export function PortfolioPicker({portfolios, value, all = false}: {
  portfolios: string[]; value: string; all?: boolean;
}) {
  return <label className="portfolio-picker">业务盘
    <select value={value} onChange={e => changePortfolio(e.target.value)}>
      {(all || !value) && <option value="" disabled={!all}>{all ? "全部业务盘" : "请选择业务盘"}</option>}
      {value && !portfolios.includes(value) && <option value={value}>{value}（未登记）</option>}
      {portfolios.map(name => <option key={name} value={name}>{name}</option>)}
    </select>
  </label>;
}

export type Source = {
  revision: number;
  date_to: string | null;
  available_at: string;
  availability_basis: string;
  unit_status: string | null;
  availability_status: string | null;
  interval_status: string | null;
  source_timezone_status: string;
};

type Context = {
  portfolios: string[];
  source: Source | null;
  reason?: string;
  revisions?: Pick<Revision, "revision" | "date_to">[];
};

export function usePortfolio(market: Market, mode: PortfolioMode | null, revisions = "") {
  const selected = usePageQuery().get("portfolio") || "";
  const params = new URLSearchParams({market});
  if (revisions) params.set("revisions", revisions);
  const context = useQuery<Context>(mode ? "/api/operations/context?" + params : null);
  const portfolios = context.data?.portfolios ?? [];
  const {auto, notice, error} = resolvePortfolio(mode, selected, portfolios);
  useEffect(() => {
    if (auto) updatePageQuery({portfolio: auto});
  }, [auto]);
  const pending = !!mode && (!context.data || !!auto);
  const message = pending ? <QueryStatus {...context} loading="正在核对业务盘…"/> :
    error ? <p className="notice error" role="alert">{error}</p> :
    notice ? <p className="notice" role="status">{notice}</p> : null;
  return {context, portfolios, selected, pending, message};
}

export function PortfolioArea({market, mode, navigation, children}: {
  market: Market; mode: PortfolioMode | null; navigation:(picker:ReactNode)=>ReactNode; children: ReactNode;
}) {
  const {portfolios, selected, pending, message} = usePortfolio(market, mode);
  return <>
    {navigation(mode && !pending && <div className="portfolio-bar">
      <PortfolioPicker portfolios={portfolios} value={selected} all={mode === "archive"}/>
    </div>)}
    {message ? <main>{message}</main> : children}
  </>;
}
