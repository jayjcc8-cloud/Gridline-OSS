import { useState } from "react";
import { clock, mirror, mwh, send, useQuery, type Value } from "../shared/api";
import { QueryStatus } from "../shared/query-status";
import { useUnsavedChanges } from "../shared/forms";
import { marketLink } from "../app/navigation";
import { HourlyLedger, ReportChart, useLedgerCursor, type Series } from "./report-sheet";

type Sheet={date:string;portfolio:string;kind:"forecast"|"review";source:string;
  forecast:Value[];forecast_total:Value;actual?:Value[];actual_total?:Value};

type Report=Sheet & {market:string;text:string;expected:string;confirmed_at:string|null;historical?:boolean;revised:boolean};

function Editor({data,replace}:{data:Report;replace:(data:Report)=>void}) {
  const [edit,setEdit]=useState(false), [text,setText]=useState(data.text);
  const [busy,setBusy]=useState(false), [error,setError]=useState("");
  const original=data.historical && !data.revised;
  useUnsavedChanges(edit && text!==data.text);
  async function save(confirm:boolean) {
    if (busy || !text.trim()) return;
    setBusy(true);setError("");
    try {
      const saved=await send<Report>("/api/reports/daily",{market:data.market,kind:data.kind,day:data.date,
        portfolio:data.portfolio,expected:data.expected,text,confirm});
      replace(saved);setText(saved.text);setEdit(false);
    } catch (e) { setError((e as Error).message); }
    finally {setBusy(false);}
  }
  const cursor=useLedgerCursor();
  const series:Series[]=[{label:"预测",points:data.forecast,tone:"prediction"}];
  if (data.actual) series.push({label:"实绩",points:data.actual,tone:"actual"});
  const status=edit?"修改中":original?"历史定稿":data.confirmed_at?"已确认":data.revised?"草稿待确认":"待确认";
  return <article className="daily-sheet">
    <div className="mon-context"><b>{data.portfolio} · {data.date}</b><span>{data.source}</span><strong>{status}</strong></div>
    <div className="sheet-layout"><div className="sheet-column">
      <ReportChart cursor={cursor} title="分时负荷" series={series}/>
      <p style={{whiteSpace:"pre-wrap"}}>{text}</p>
    <div className="filters sheet-actions">
      {!mirror && !data.confirmed_at && (edit ? <>
        <label>修改{data.kind==="review"?"复盘":"预测"}分析<textarea autoFocus rows={4} maxLength={800} disabled={busy} value={text}
          onChange={e=>setText(e.target.value)}/></label>
        <button className="btn" disabled={busy} onClick={()=>{setEdit(false);setText(data.text);setError("");}}>取消</button>
        <button className="btn primary" disabled={busy || !text.trim() || text.trim()===data.text} onClick={()=>save(false)}>保存草稿</button>
      </> : <>
        <button className="btn" disabled={busy} onClick={()=>setEdit(true)}>{original?"另起修订":"修改分析"}</button>
        {!original && <button className="btn primary" disabled={busy} onClick={()=>save(true)}>确认本日定稿</button>}
      </>)}
      {!edit && <button className="btn" onClick={()=>window.print()}>打印 / 存为 PDF</button>}
      {error && <p role="alert">{error}</p>}
    </div>
    </div>
    <HourlyLedger title="24 段电量">
      <thead><tr><th>时段</th>{series.map(s=><th key={s.tone}>{s.label}</th>)}</tr></thead>
      <tbody>{data.forecast.map((_,i)=><tr key={i}><th>{clock(i)}</th>
        {series.map(s=><td key={s.tone}>{mwh(s.points[i])}</td>)}</tr>)}</tbody>
      <tfoot><tr><th>合计</th><td>{mwh(data.forecast_total)}</td>{data.actual && <td>{mwh(data.actual_total)}</td>}</tr></tfoot>
    </HourlyLedger></div>
  </article>;
}

export default function Scheduled({market,date,kind,portfolio}:{market:string;date:string;kind:Sheet["kind"];portfolio:string}) {
  const result=useQuery<Report>("/api/reports/daily?"+new URLSearchParams({market,kind,date,portfolio}));
  return <main>
    <div className="heading"><h1>定时{kind==="forecast"?"预测":"复盘"}日报</h1>
      <a href={marketLink(market)}>返回看板</a></div>
    {!result.data ? <QueryStatus {...result} loading="读取日报…"/> :
      <Editor key={result.data.expected} data={result.data} replace={result.replace}/>}
  </main>;
}
