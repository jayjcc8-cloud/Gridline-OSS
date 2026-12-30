import { marketInfo } from "../app/markets";
import { currentPortfolio, marketLink, type Market } from "../app/navigation";
import { prettyDateTime } from "../shared/time";

export type ForwardStatus = {portfolios: PortfolioStatus[]} | PortfolioStatus;

type PortfolioStatus = {
  day: string;
  portfolio: string;
  checked_at: string;
  batch?: {
    through: string;
    input_revision: number;
    frozen_at: string;
    common: number;
    roster: number;
    coverage: Record<string,number>;
  };
} | {error: string};

function Coverage({count, total}: {count:number; total:number}) {
  return <span className="coverage-rate" title={"可比 "+count+" 户 / 名单 "+total+" 户"}>
    {(count / total * 100).toFixed(1)}%
  </span>;
}

export function DeliveryStatus({market, revision, status, weather}: {
  market: Market; revision: number; status?:ForwardStatus | null; weather?:{observations?:string;forecasts?:string};
}) {
  const selected = currentPortfolio(market);
  const statuses = status && "portfolios" in status ? status.portfolios : status ? [status] : [];
  const visible = selected
    ? [statuses.find(s => "portfolio" in s && s.portfolio === selected) ?? statuses.find(s => "error" in s)]
    : statuses.length ? statuses : [undefined];
  return <section className="delivery-status" aria-label="次日预测准备">
    <a href="#board-weather" className="forecast-weather">
      <span><b>气象资料 <i>↓</i></b>
        <small>实况至 {weather?.observations ?? "待到件"}　预报 {weather?.forecasts ? prettyDateTime(weather.forecasts) : "待到件"}</small>
      </span>
    </a>
    {visible.map(item => <PortfolioDelivery
      key={item && "portfolio" in item ? "portfolio:" + item.portfolio : "unavailable"}
      market={market} revision={revision} selected={selected} status={item}/>)}
  </section>;
}

function PortfolioDelivery({market, revision, selected, status}: {
  market: Market; revision: number; selected: string; status?: PortfolioStatus;
}) {
  const report = status && "portfolio" in status ? status : null;
  const issue = status && "error" in status ? status.error : "暂无留样记录";
  const batch = report?.batch;
  const portfolio = selected || report?.portfolio || "";
  const link = marketLink(market, {view:"benchmarks", comparison:"forward", portfolio});
  const stale = batch && batch.input_revision !== revision;
  return <>
    <a className="delivery-validation" href={link}>
      <span><b>{report && report.day.slice(5)+" 交付　"}前瞻验证 <i>↗</i></b>
        {report ? <small>{report.portfolio}　{batch ?
          <>可比 {batch.common} / {batch.roster} 户 {batch.roster>0 && <Coverage count={batch.common} total={batch.roster}/>}</> : "待留样　检查于 "+prettyDateTime(report.checked_at)}</small> :
          <small>{issue}</small>}
      </span>
      {batch && <span className="delivery-batch">
        <b className={stale ? "delivery-warning" : ""}>{stale ? "新修订待留样" : Object.keys(batch.coverage).length+" 种算法已留样"}</b>
        <small>{marketInfo(market)?.machine_learning && !("ml" in batch.coverage) ?
          "机器学习未留样" : "实绩至 "+batch.through+" · 修订 "+batch.input_revision}</small>
      </span>}
    </a>
    <a className="delivery-action" href={marketLink(market,{view:"forecast", horizon:"day_ahead",portfolio})}>
      日前预测 <span aria-hidden="true">→</span>
    </a>
  </>;
}
