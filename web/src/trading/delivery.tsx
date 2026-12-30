import { useState } from "react";
import { archiveLink, marketLink, updatePageQuery, usePageQuery } from "../app/navigation";
import type { Source } from "../app/portfolio";
import { endpoint, type Scope } from "../operations/routes";
import { coverage, coverageDetail, type ActualsData } from "../portfolio/actuals";
import { clock, intervalLabel, mwh, useQuery } from "../shared/api";
import { QueryStatus } from "../shared/query-status";
import "./delivery.css";

const hours = Array.from({length: 24}, (_, i) => i);

function useDeliveryHour() {
  const selected = Number(usePageQuery().get("hour"));
  return hours.includes(selected) ? selected : 0;
}

function actualsLink(scope: Scope, day: string, revision: number) {
  return marketLink(scope.market, {view:"actuals", portfolio:scope.portfolio, day, revision:String(revision)});
}

export type Delivery = {
  day: string;
  candidate: null | {
    id: string;
    coverage: { covered: number; members: number } | null;
    subtotal: string | null;
    hours: (string | null)[];
  };
  official_id: string | null;
  position: { revision: number; adoption_id: string | null } | null;
};

export function DeliverySchedule({ scope, schedule, actuals }: {
  scope: Scope; schedule: Delivery[]; actuals?: ActualsData;
}) {
  const hour = useDeliveryHour();
  const setHour = (h: number) => updatePageQuery({hour:String(h)});
  const [preview, setPreview] = useState<number | null>(null);
  const filter = usePageQuery().get("schedule") || "all";
  const rows = schedule.filter(row => {
    const model = row.candidate?.coverage;
    if (filter === "coverage") return model && model.covered < model.members;
    if (filter === "official") return !row.official_id;
    if (filter === "position") return !row.position;
    return true;
  });
  const focus = preview ?? hour;
  const values = schedule.flatMap(row => row.candidate?.hours.filter(v => v !== null).map(Number) ?? []);
  const min = Math.min(...values), max = Math.max(...values);
  const y = (n: string) => max === min ? 16 : 30 - ((Number(n) - min) / (max - min)) * 28;
  return (
    <section className="ops-paper delivery-list" aria-label="交付日核对">
      <div className="ops-tools">
        <h2>交付日核对</h2>
        <label>筛选
          <select value={filter} onChange={e => updatePageQuery({schedule:e.target.value === "all" ? "" : e.target.value})}>
            <option value="all">全部交付日</option>
            <option value="coverage">模型覆盖不足</option>
            <option value="official">无正式采用</option>
            <option value="position">未登记持仓</option>
          </select>
        </label>
        {values.length > 0 && <label>对比时段
          <select value={hour} onChange={e => setHour(Number(e.target.value))}>
            {hours.map(h => <option key={h} value={h}>{intervalLabel(h)}</option>)}
          </select>
        </label>}
      </div>
      <div className="ops-scroll">
        <table>
          <thead><tr>
            <th>交付日</th><th>模型覆盖 / 户</th><th>候选小计 / MWh</th>
            <th>24 段候选曲线</th><th>{clock(focus)} / MWh</th>
            <th>正式采用</th><th>净持仓</th><th>敞口核查</th>{actuals && <th>到件 / 应汇总</th>}
          </tr></thead>
          <tbody>{!rows.length && <tr><td colSpan={actuals ? 9 : 8}>当前区间没有符合筛选条件的交付日</td></tr>}
          {rows.map(({ day, candidate, official_id, position }) => {
            const model = candidate?.coverage;
            const actual = actuals?.days.find(row => row.date === day);
            const points = candidate?.hours;
            const path = points?.map((v, h) => v === null ? "" :
              (h === 0 || points[h-1] === null ? "M" : "L") + (h*10+5) + " " + y(v)).join(" ");
            const value = points?.[focus];
            const changed = position && position.adoption_id !== official_id;
            const target = (view: string) => marketLink(scope.market, { view, portfolio: scope.portfolio, day });
            return (
              <tr key={day} aria-current={day === scope.day ? "date" : undefined}>
                <td><button type="button" className="ops-link" onClick={() => updatePageQuery({day, position_revision:""})}>
                  {day}　周{"日一二三四五六"[new Date(day).getUTCDay()]}
                </button></td>
                <td>{model ? model.covered+" / "+model.members : "—"}</td>
                <td>{candidate ? <a href={marketLink(scope.market,{view:"forecast",portfolio:scope.portfolio,candidate:candidate.id,hour:String(hour)})}>
                  {candidate.subtotal === null ? "查看候选" : mwh(candidate.subtotal)}
                </a> : "无候选"}</td>
                <td>{path?.trim() ? <svg className="delivery-line" viewBox="0 0 240 32" preserveAspectRatio="none"
                  aria-label={day+" 候选分时电量"} role="img" onPointerLeave={() => setPreview(null)}>
                  <rect x={focus*10} width="10" height="32" fill="currentColor" opacity=".09"/>
                  <path d={path} stroke="currentColor" strokeWidth="1.6" fill="none" vectorEffect="non-scaling-stroke"/>
                  {value != null && <circle cx={focus*10+5} cy={y(value)} r="2.5" fill="currentColor"/>}
                  {hours.map(h => <rect key={h} width="10" x={h*10} height="32" fill="transparent"
                    onPointerEnter={e => {if (e.pointerType==="mouse") setPreview(h);}} onClick={() => setHour(h)}/>)}
                </svg> : "—"}</td>
                <td>{mwh(value)}</td>
                <td>{official_id ? <a href={marketLink(scope.market,{view:"reports",report:"forecast",adoption_id:official_id})}>
                  已采用</a> : "未采用"}</td>
                <td><a href={target("positions")}>{position ? "修订 "+position.revision : "未登记"}</a></td>
                <td>{changed ? <a className="ops-warn" href={target("exposure")}>版本有变</a> :
                  official_id && position ? <a href={target("exposure")}>核对敞口</a> : "资料未齐"}</td>
                {actuals && <td>{actual ? <a title={coverageDetail(actual)} href={actualsLink(scope, day, actuals.revision)}>
                  {coverage(actual)}
                </a> : "—"}</td>}
              </tr>
            );
          })}</tbody>
        </table>
      </div>
      <details className="delivery-foot"><summary>核对口径</summary>最新候选仅汇总模型覆盖户，敞口采用正式版与最新净持仓。
        {values.length > 0 && <>各日曲线共用纵轴 {mwh(min)} 至 {mwh(max)} MWh。</>}
      </details>
    </section>
  );
}

export function DeliveryOverview({scope, source}: {scope: Scope; source: Source | null}) {
  const hour = useDeliveryHour();
  const plan = useQuery<{schedule: Delivery[]}>(endpoint("positions", {
    ...scope, include_schedule:"true", latest_only:"true",
  }));
  const schedule = plan.data?.schedule ?? [];
  // The server owns the delivery window. Read only the part covered by this settlement revision.
  const settled = schedule.filter(row => source?.date_to && row.day <= source.date_to);
  const actuals = useQuery<ActualsData>(source && settled.length ? endpoint("actuals", {
    ...scope, day:settled[0].day, days:String(settled.length), revision:String(source.revision),
  }) : null);
  if (!plan.data) return <QueryStatus {...plan} loading="正在读取交付日…"/>;
  const selected = schedule.find(row => row.day === scope.day);
  if (!selected) return <p className="notice" role="alert">交付清单中没有所选日期，请核对交付日。</p>;
  const {candidate, official_id, position} = selected;
  const model = candidate?.coverage;
  const actual = actuals.data?.days.find(row => row.date === scope.day);
  const awaiting = !source?.date_to || scope.day > source.date_to;
  const link = (view: string) => marketLink(scope.market, {view, portfolio:scope.portfolio, day:scope.day});
  const report = (kind: "forecast" | "review", version: Record<string,string>) => marketLink(scope.market, {
    view:"reports", report:kind, portfolio:scope.portfolio, ...version,
    ...(kind === "review" && actuals.data && {revision:String(actuals.data.revision), actual_scope:"portfolio"}),
  });
  return <>
    <section className="delivery-focus" aria-label="所选交付日">
      <div>
        <h2>预测复核</h2>
        <p>{model ? <>模型覆盖 <b>{model.covered} / {model.members}</b> 户</> : candidate ? "未记录模型覆盖" : "暂无候选"}</p>
        <small>{candidate?.subtotal != null ? <>候选小计 {mwh(candidate.subtotal)} MWh</> : "无候选小计"}
          {model && model.covered < model.members && <>　原稿缺 {model.members - model.covered} 户</>}</small>
        <footer>
          {candidate && <a href={marketLink(scope.market, {view:"forecast", portfolio:scope.portfolio, candidate:candidate.id, hour:String(hour)})}>核对预测与调整</a>}
          <a href={archiveLink(scope.market,"day_ahead",scope.day)}>当日预测档案</a>
        </footer>
      </div>
      <div>
        <h2>持仓与敞口</h2>
        <p><b>{official_id && position ? "可核对敞口" : "敞口暂不可算"}</b></p>
        <small>{official_id ? <a href={report("forecast",{adoption_id:official_id})}>正式采用版</a> : "无正式采用版"}
          {"　"}{position ? "净持仓修订 "+position.revision : "净持仓未登记"}
          {position && position.adoption_id !== official_id && <span className="ops-warn">　登记依据已变</span>}</small>
        <footer><a href={link("positions")}>电量持仓</a><a href={link("exposure")}>分时敞口</a></footer>
      </div>
      <div>
        <h2>结算与复盘</h2>
        {awaiting ? <p>尚无当日结算</p> :
          !actuals.data ? <QueryStatus {...actuals} loading="正在读取到件…"/> :
          actual ? <>
            <p>到件 <b>{actual.eligible ? actual.received+" / "+actual.eligible+" 户" : coverage(actual)}</b></p>
            <small>{actual.eligible != null ? <>完整 {actual.complete} 户
              {actual.eligible > actual.received && <>　未到 {actual.eligible - actual.received} 户</>}
              {!!actual.scope_excluded && <>　口径待核 {actual.scope_excluded} 户</>}</> : "请核对当日名单"}</small>
          </> : <p>未取得当日到件记录</p>}
        <footer>
          {actual && actuals.data && <a href={actualsLink(scope, scope.day, actuals.data.revision)}>实绩明细</a>}
          {!!actual?.received && candidate && <a href={report("review",{candidate:candidate.id, version:"candidate"})}>原稿复盘</a>}
          {!!actual?.received && official_id && <a href={report("review",{adoption_id:official_id})}>正式版复盘</a>}
        </footer>
      </div>
    </section>
    {actuals.error && awaiting && <QueryStatus {...actuals}/>}
    <DeliverySchedule scope={scope} schedule={schedule} actuals={actuals.data}/>
  </>;
}
