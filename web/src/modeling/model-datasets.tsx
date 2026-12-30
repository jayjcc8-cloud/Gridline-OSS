import { ArchiveDatePicker } from "../shared/archive-date-picker";
import { useCreationPanel, useFormAction } from "../shared/forms";
import { QueryStatus } from "../shared/query-status";
import { beijingInput } from "../shared/time";
import { useState } from "react";
import { mirror, intervalLabel, useQuery, mwh, send, shortId } from "../shared/api";
import { marketName, marketPresentation } from "../app/markets";
import { businessNotices } from "../app/report-notices";
import { ReportNotices } from "../app/report-notice-list";
import "./model-datasets.css";
import { marketLink, settlementLink, updatePageQuery, usePageQuery } from "../app/navigation";
import type { Market } from "../app/navigation";

type Scope = "observed" | "roster";
type Source = {
  revision: number; snapshot_id: string; available_at: string; semantics_id: string; semantics_version: string;
};
const statusNames: Record<string,string> = {
  valid:"有效", missing:"缺数", invalid:"原件无效", scope_conflict:"计量范围待核", not_ended:"交付日尚未完整结束",
};
const count = (value: number) => value.toLocaleString("zh-CN");
const stamp = (iso: string) => beijingInput(iso).replace("T"," ");

const endpoint = "/api/model-datasets";
type Split = "train" | "backtest";
type Value = string | null;
type Dates = { start_date: string; end_date: string; backtest_start: string; label_cutoff: string };
type Day = {
  date: string; split: Split; users: number; rows: number; labeled_rows: number; feature_rows: number;
  feature_cutoff: string; feature_source: Source | null; label_cutoff: string; label_source: Source | null;
  roster_version: string | null;
};
type Header = Dates & {
  dataset_id: string; recipe_version: string; market: string; scope: Scope; portfolio: string | null;
  generated_at: string; summary: { rows: number; users: number; train_rows: number; backtest_rows: number;
    labeled_rows: number; feature_rows: number; train_usable_rows: number; backtest_usable_rows: number };
};
type Manifest = Header & { days: Day[] };
type Row = {
  date: string; user_code: string; hour: number; weekday: number; split: Split;
  lag7_mwh: Value; mean4_mwh: Value; reference_count: number; label_mwh: Value;
  label_status: string; scope_issue: string | null;
  references: {date: string; value_mwh: Value; status: string}[];
};
type Page = { dataset_id: string; rows: Row[]; next_cursor: string | null };
type Filters = { split: Split | ""; delivery_date: string; user_code: string; hour: string };
const allRows: Filters = { split: "", delivery_date: "", user_code: "", hour: "" };
const splitTitle = { train: "训练", backtest: "回测" };
const week = ["周一","周二","周三","周四","周五","周六","周日"];
const scopeName = (d: Pick<Header,"scope"|"portfolio">) => d.scope === "roster" ? d.portfolio : "历史到件用户";

function BuildForm({defaults, market, saved}: {defaults: Dates; market: Market; saved: (dataset: Manifest) => void}) {
  const [dates,setDates] = useState({...defaults, label_cutoff:beijingInput(defaults.label_cutoff)});
  const [scope,setScope] = useState<Scope>("observed"), [portfolio,setPortfolio] = useState("");
  function change(key: keyof Dates, value: string) { setDates({...dates,[key]:value}); }
  const {busy, error, submit} = useFormAction("创建失败，请重试。", async () => {
    if (dates.backtest_start <= dates.start_date || dates.backtest_start > dates.end_date) {
      throw new Error("回测起始日须晚于交付开始日，且位于所选范围内。");
    }
    const labelCutoff = dates.label_cutoff === beijingInput(defaults.label_cutoff) ? defaults.label_cutoff : dates.label_cutoff + "+08:00";
    const manifest = await send<Manifest>(endpoint,{...dates, label_cutoff:labelCutoff, market, scope,
      ...(scope === "roster" && {portfolio:portfolio.trim()})});
    saved(manifest);
  });
  const buildNotices = businessNotices({
    defaultNoticeKind: marketPresentation(market, scope === "roster" ? portfolio.trim() || null : null).noticeKind,
  });
  return <form onSubmit={submit} className="ds-build">
    <ReportNotices notices={buildNotices}/>
    <div className="field-row ds-fields">
      <label>用户范围<select value={scope} onChange={e=>setScope(e.target.value as Scope)}>
        <option value="observed">{marketName(market)}历史到件用户</option><option value="roster">{marketName(market)}代理名单</option></select></label>
      {scope==="roster" && <label>代理组标识<input required value={portfolio} onChange={e=>setPortfolio(e.target.value)}/></label>}
      <ArchiveDatePicker label="交付区间" range value={{start:dates.start_date,end:dates.end_date}}
        onChange={({start,end})=>setDates({...dates,start_date:start,end_date:end})}/>
      <ArchiveDatePicker label="回测起始日" min={dates.start_date} max={dates.end_date}
        value={{start:dates.backtest_start,end:dates.backtest_start}}
        onChange={({start})=>change("backtest_start",start)}/>
      <label>回测标签截止（北京时间）<input required step="1" type="datetime-local" value={dates.label_cutoff} onChange={e=>change("label_cutoff",e.target.value)}/></label>
    </div>
    <p>{scope==="roster" ? "逐日使用预测时已知、在交付日生效的代理名单。" : "从预测截止前 28 个完整自然日的到件记录中取用户。"} 特征截止为每个交付日前一天 10:00。训练标签在首个回测日的预测时刻冻结。</p>
    <button className="btn primary" disabled={busy || (scope==="roster" && !portfolio.trim())}>{busy ? "正在生成数据集…" : "生成并保存数据集"}</button>
    {error && <p role="alert" className="notice error">{error}</p>}
  </form>;
}

function FieldGuide() {
  return <details className="ds-guide"><summary>字段与缺数处理</summary><dl>
    <dt>lag7_mwh</dt><dd>七天前同一户、同一时段的有效结算电量。</dd>
    <dt>mean4_mwh</dt><dd>前 7、14、21、28 天同一时段的有效电量均值。</dd>
    <dt>reference_count</dt><dd>进入均值计算的参考值个数，取值 0 至 4。</dd>
    <dt>weekday / hour</dt><dd>交付日的星期（周一为 1）和小时（0 至 23）。</dd>
    <dt>label_mwh</dt><dd>相应标签截止时已到件的目标时段实绩。用于训练或回测评分。</dd>
  </dl><p>零值参与计算。缺数显示「—」，接口返回 null，CSV 留空。</p></details>;
}

function DayCoverage({data, choose}: {data: Manifest; choose: (day: Day) => void}) {
  return <details className="ds-calendar"><summary>逐日覆盖与资料版本（{data.days.length} 天）</summary>
    <div className="ds-overflow" tabIndex={0} role="region" aria-label="逐日覆盖"><table>
      <thead><tr><th>交付日</th><th>用途</th><th>用户数</th><th>样本行</th><th>有参考值</th><th>有标签</th><th>特征 / 标签修订</th></tr></thead>
      <tbody>{data.days.map(d=><tr key={d.date}><td><button className="link-btn" onClick={()=>choose(d)}>{d.date}</button></td>
        <td>{splitTitle[d.split]}</td><td>{count(d.users)}</td><td>{count(d.rows)}</td><td>{count(d.feature_rows)}</td><td>{count(d.labeled_rows)}</td>
        <td>{d.feature_source?.revision ?? "—"} / {d.label_source?.revision ?? "—"}</td></tr>)}</tbody>
    </table></div></details>;
}

function Summary({data,chooseDay}: {data: Manifest; chooseDay: (d: Day) => void}) {
  return <section className="panel ds-overview"><div className="panel-head"><h2>训练与回测范围</h2>
    <span>{marketName(data.market)}　{scopeName(data)}</span></div>
    <div className="ds-periods">{(["train","backtest"] as const).map(split=>{
      const days=data.days.filter(d=>d.split===split);
      const labelRows=days.reduce((sum,d)=>sum+d.labeled_rows,0);
      const featureRows=days.reduce((sum,d)=>sum+d.feature_rows,0);
      const usableRows=split === "train" ? data.summary.train_usable_rows : data.summary.backtest_usable_rows;
      const rows = split === "train" ? data.summary.train_rows : data.summary.backtest_rows;
      return <div key={split} className={"ds-period "+split}><h3>{splitTitle[split]}集</h3>
        <p>{days.length ? days[0].date+" 至 "+days[days.length-1].date : "无交付日"}</p>
        <div><strong>{count(usableRows)}</strong> 行有参考值且有标签</div>
        <p className="ds-counts"><span>全部 {count(rows)} 行</span><span>有参考值 {count(featureRows)} 行</span><span>有标签 {count(labelRows)} 行</span></p>
      </div>;
    })}</div>
    <div className="ds-record">
      <p>共 {count(data.summary.users)} 户 · {count(data.summary.rows)} 个用户时段 · 生成于 {stamp(data.generated_at)}（北京）</p>
      <details><summary>版本与构建规则</summary><dl><dt>数据集版本</dt><dd>{data.dataset_id}</dd>
        <dt>处理规则版本</dt><dd>{data.recipe_version}</dd><dt>回测标签截止</dt><dd>{stamp(data.label_cutoff)}（北京）</dd>
      </dl></details>
    </div>
    <DayCoverage data={data} choose={chooseDay}/>
    <FieldGuide/>
  </section>;
}

function RowDetail({row,day,market}: {row: Row; day: Day; market: string}) {
  return <section className="ds-detail" id="ds-detail" tabIndex={-1} aria-labelledby="ds-detail-title">
    <h3 id="ds-detail-title">样本计算依据</h3>
    <p className="ds-identity"><b>{row.user_code}</b>　{row.date} {week[row.weekday-1]}　{intervalLabel(row.hour)}</p>
    {row.scope_issue && <p className="notice">{row.scope_issue}</p>}
    <h4>同小时的历史电量</h4>
    <p>截至 {stamp(day.feature_cutoff)}（北京） · 结算修订 {day.feature_source?.revision ?? "—"}</p>
    <table aria-label="计算特征的四个同小时参考值"><thead><tr><th>参考日</th><th>状态</th><th>电量 / MWh</th></tr></thead>
      <tbody>{row.references.map(r=><tr key={r.date}><td>{day.feature_source && r.value_mwh!==null ?
        <a href={settlementLink(market,r.date,day.feature_source.revision,row.user_code,row.hour)}>{r.date}</a> : r.date}</td>
        <td>{statusNames[r.status] ?? r.status}</td><td>{mwh(r.value_mwh)}</td></tr>)}</tbody></table>
    <p>上周同小时 <b>{mwh(row.lag7_mwh)}</b> MWh</p>
    <p>{row.reference_count ?
      <>四周均值　({row.references.filter(r=>r.value_mwh !== null).map(r=>mwh(r.value_mwh)).join(" + ")}) ÷ {row.reference_count}
       　≈ <b>{mwh(row.mean4_mwh)}</b> MWh</> :
      "四周内没有可用的同小时参考值，均值留空。"} </p>
    <h4>{splitTitle[row.split]}标签</h4>
    <p>截至 {stamp(day.label_cutoff)}（北京） · 结算修订 {day.label_source?.revision ?? "—"}</p>
    <p>{day.label_source && row.label_mwh!==null ? <a href={settlementLink(market,row.date,day.label_source.revision,row.user_code,row.hour)}>
      查看目标时段实绩　{mwh(row.label_mwh)} MWh</a> : "目标时段实绩　—"}　{statusNames[row.label_status] ?? row.label_status}</p>
    <details><summary>来源快照与名单</summary><dl>
      <dt>特征快照</dt><dd>{day.feature_source?.snapshot_id ?? "无"}</dd><dt>标签快照</dt><dd>{day.label_source?.snapshot_id ?? "无"}</dd>
      {day.roster_version && <><dt>成员版本</dt><dd>{day.roster_version}</dd></>}
    </dl></details>
  </section>;
}

function SampleRows({data, page}: {data: Manifest; page: Page}) {
  const [index,setIndex]=useState(0);
  const row=page.rows[index];
  const day=data.days.find(d=>d.date===row?.date);
  function choose(index: number) {
    setIndex(index);
    if(matchMedia("(max-width: 800px)").matches) document.getElementById("ds-detail")?.focus();
  }
  return row ? <div className="ds-inspect"><div className="ds-overflow ds-ledger" role="region" aria-label="样本行" tabIndex={0}>
    <table><thead><tr><th>交付日 / 用途</th><th>户号 / 时段</th><th>上周同小时</th><th>四周均值</th><th>有效日数</th><th>目标实绩</th></tr></thead>
      <tbody>{page.rows.map((r,i)=><tr key={r.date+r.user_code+":"+r.hour} className={i===index ? "selected" : ""}>
        <td>{r.date}<small>{splitTitle[r.split]}</small></td>
        <td><button className="link-btn" aria-pressed={i===index} onClick={()=>choose(i)}>{r.user_code}<small>{intervalLabel(r.hour)}</small></button></td>
        <td>{mwh(r.lag7_mwh)}</td><td>{mwh(r.mean4_mwh)}</td>
        <td>{r.reference_count}</td><td>{mwh(r.label_mwh)}</td></tr>)}</tbody>
    </table></div>{day && <RowDetail row={row} day={day} market={data.market}/>}</div> :
    <p role="status" className="ds-empty">当前筛选没有样本。可清除筛选，或查看逐日覆盖确认用户和日期范围。</p>;
}

function RowsView({data, filters}: {data: Manifest; filters: Filters}) {
  const [history,setHistory]=useState<string[]>([]);
  const path=endpoint+"/"+encodeURIComponent(data.dataset_id);
  const params=new URLSearchParams();
  for(const [k,v] of Object.entries(filters)) if(v) params.set(k,v);
  const download=path+"/export.csv?"+params;
  params.set("limit","24");
  const firstPage=path+"/rows?"+params;
  if(history.length) params.set("cursor",history[history.length-1]);
  const url=path+"/rows?"+params;
  const query=useQuery<Page>(url);
  return <>
    <div className="ds-export"><span>每行一户一小时 · MWh</span><div>
      <a href={firstPage} target="_blank" rel="noreferrer">JSON 分页接口</a><a href={download} download>导出当前范围 CSV</a></div></div>
    {!query.data ? <QueryStatus loading="正在读取数据集…" error={query.error} retry={query.retry}/> :
      <><SampleRows key={url} page={query.data} data={data}/><div className="pagination"><span>第 {history.length+1} 页 · 本页 {query.data.rows.length} 行</span>
        <button disabled={!history.length} onClick={()=>setHistory(history.slice(0,-1))}>上一页</button>
        <button disabled={!query.data.next_cursor} onClick={()=>{if(query.data?.next_cursor) setHistory([...history,query.data.next_cursor]);}}>下一页</button>
      </div></>}
  </>;
}

function Inspector({data}: {data: Manifest}) {
  const [input,setInput] = useState<Filters>(allRows), [filters,setFilters] = useState<Filters>(allRows);
  function apply(next: Filters) { setInput(next); setFilters(next); }
  function chooseDay(day: Day) {
    apply({...allRows,split:day.split,delivery_date:day.date});
    document.getElementById("ds-rows")?.focus();
  }
  return <><Summary data={data} chooseDay={chooseDay}/><section className="panel ds-rows" id="ds-rows" tabIndex={-1}>
    <div className="panel-head"><h2>建模样本明细</h2></div>
    <form className="field-row ds-fields ds-filters" onSubmit={e=>{e.preventDefault();apply({...input,user_code:input.user_code.trim()});}}>
      <label>用途<select value={input.split} onChange={e=>setInput({...input,split:e.target.value as Filters["split"],delivery_date:""})}>
        <option value="">全部数据</option><option value="train">训练</option><option value="backtest">回测</option></select></label>
      <label>交付日<select value={input.delivery_date} onChange={e=>setInput({...input,delivery_date:e.target.value})}>
        <option value="">全部日期</option>{data.days.filter(d=>!input.split || d.split===input.split).map(d=><option key={d.date}>{d.date}</option>)}</select></label>
      <label>户号<input value={input.user_code} onChange={e=>setInput({...input,user_code:e.target.value})}/></label>
      <label>时段<select value={input.hour} onChange={e=>setInput({...input,hour:e.target.value})}><option value="">全天</option>
        {Array.from({length:24},(_,h)=><option key={h} value={h}>{intervalLabel(h)}</option>)}</select></label>
      <button className="btn" type="submit">查询样本</button>
      <button className="link-btn" type="button" onClick={()=>apply(allRows)}>清除筛选</button>
    </form><RowsView key={JSON.stringify(filters)} data={data} filters={filters}/></section></>;
}

function OpenVersion({id}: {id: string}) {
  const query=useQuery<Manifest>(endpoint+"/"+encodeURIComponent(id));
  return query.data ? <Inspector key={id} data={query.data}/> : <QueryStatus loading="正在读取数据集…" error={query.error} retry={query.retry}/>;
}

export function ModelDatasets({market}: {market: Market}) {
  const versions=useQuery<Header[]>(endpoint+"?market="+market);
  const params = usePageQuery();
  const candidate = params.get("candidate");
  const chosen = params.get("dataset");
  const active=chosen || versions.data?.[0]?.dataset_id || "";
  const creation=useCreationPanel(!mirror && !!versions.data && !active);
  const defaults=useQuery<Dates>(creation.mounted ? endpoint+"/defaults?market="+market : null);
  function select(id: string) {
    updatePageQuery({dataset: id});
  }
  function saved(dataset: Manifest) {
    if (!versions.isCurrent()) return;
    select(dataset.dataset_id); versions.refresh(); creation.reset();
  }
  return <main className="ds-page"><div className="workspace-head"><h1>建模数据集</h1><div className="ds-actions">
    {active && <label>已保存版本<select value={active} onChange={e=>select(e.target.value)}>
      {!versions.data?.some(d=>d.dataset_id===active) && <option value={active}>{shortId(active)}</option>}
      {versions.data?.map(d=><option key={d.dataset_id} value={d.dataset_id}>
        {d.start_date} 至 {d.end_date} · {scopeName(d)} · {shortId(d.dataset_id)}</option>)}</select></label>}
    <a className="btn" href={marketLink(market,{view:"settlements",...(candidate && {candidate})})}>查结算实绩</a>
    <button className="btn" hidden={mirror} disabled={mirror} aria-expanded={creation.open} aria-controls="ds-create" onClick={creation.toggle}>
      {creation.open ? "收起设置" : "新建数据集"}</button></div></div>
    <section id="ds-create" className="panel" hidden={!creation.open}><div className="panel-head"><h2>构建数据集</h2></div>
      {creation.mounted && (defaults.data ? <BuildForm market={market} defaults={defaults.data} saved={saved}/> : <QueryStatus loading="正在读取数据集…" error={defaults.error} retry={defaults.retry}/>)}</section>
    {versions.error && <QueryStatus loading="正在读取数据集…" error={versions.error} retry={versions.retry}/>}
    {active && versions.data ? (versions.data.some(v=>v.dataset_id===active) ? <OpenVersion id={active}/> : <p className="notice error" role="alert">当前市场没有这个数据集版本。</p>) : !versions.data ? !versions.error && <QueryStatus loading="正在读取数据集…" retry={versions.retry}/> :
      <p className="ds-empty">暂无已保存的数据集。</p>}
  </main>;
}
