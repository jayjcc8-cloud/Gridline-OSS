import { useRef, useState } from "react";
import { mirror, ApiError, intervalLabel, send, useQuery } from "../shared/api";
import { prettyDateTime } from "../shared/time";
import { Dialog, useFormAction, useUnsavedChanges } from "../shared/forms";
import type { Market } from "../app/navigation";

type Cell = {market: Market; revision: number; day: string; user_code: string; hour: number};
type History = {raw: string | null; history: {
  id: string; value: string | null; actor: string; reason: string; applied_at: string;
}[]};

function ChangeDialog({cell, close, onSaved}: {cell: Cell; close: () => void; onSaved?:()=>void}) {
  const params = new URLSearchParams({...cell, hour:String(cell.hour), revision:String(cell.revision)});
  const query = useQuery<History>("/api/load-samples/changes?" + params);
  const [value,setValue] = useState(""), [restore,setRestore] = useState(false);
  const [actor,setActor] = useState(""), [reason,setReason] = useState(""), [saved,setSaved] = useState(false);
  useUnsavedChanges(!saved && !!(value || restore || actor || reason));
  const request = useRef({body:"", id:""});
  const latest = query.data?.history[0];
  const form = useFormAction("样本处理失败", async () => {
    const command = {...cell, value:restore ? null : value.trim(), actor:actor.trim(), reason:reason.trim(), expected:latest?.id ?? null};
    const body = JSON.stringify(command);
    if (request.current.body !== body) request.current = {body, id:crypto.randomUUID()};
    try {
      await send("/api/load-samples/changes", {...command, request_id:request.current.id});
      setSaved(true); query.refresh(); onSaved?.();
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) query.retry();
      throw err;
    }
  });
  return <Dialog title="处理分时样本" busy={form.busy} close={close}><form className="dialog-body" onSubmit={form.submit}>
    <p>{cell.user_code} · {cell.day} · {intervalLabel(cell.hour)} · 结算修订 {cell.revision}</p>
    {query.data ? <>
      <div className="context-strip">原始实绩 {query.data.raw ?? "缺失"} MWh　当前样本 {latest?.value ?? query.data.raw ?? "缺失"} MWh</div>
      {!saved && <><label>处理方式<select value={restore ? "restore" : "replace"} onChange={e=>setRestore(e.target.value==="restore")}>
        <option value="replace">修正本时段</option><option value="restore" disabled={latest?.value == null}>恢复原始实绩</option></select></label>
        {!restore && <label>修正电量（MWh）<input required maxLength={64} inputMode="decimal" value={value} onChange={e=>setValue(e.target.value)}/></label>}
        <label>操作人<input required maxLength={120} value={actor} onChange={e=>setActor(e.target.value)}/></label>
        <label>处理依据<input required maxLength={2000} value={reason} onChange={e=>setReason(e.target.value)}/></label></>}
      <p>处理结果供此结算修订的后续预测取样。资料截止早于处理时间的预测沿用当时的样本。</p>
      {!!query.data.history.length && <details open={saved}><summary>处理记录（{query.data.history.length}）</summary><ul>
        {query.data.history.map(h=><li key={h.id}>{prettyDateTime(h.applied_at)} · {h.actor} · {h.value===null ? "恢复原值" : h.value+" MWh"} · {h.reason}</li>)}</ul></details>}
    </> : <p role="status">{query.error || "正在读取时段记录…"}</p>}
    {form.error && <p role="alert" className="notice error">{form.error}</p>}
    {saved && <p className="receipt" role="status">样本处理已保存</p>}
    <footer><button type="button" className="btn" disabled={form.busy} onClick={close}>{saved ? "完成" : "取消"}</button>
      {!saved && <button className="btn primary" disabled={mirror || !query.data || form.busy || !actor.trim() || !reason.trim() || (!restore && !value.trim())}>保存样本处理</button>}</footer>
  </form></Dialog>;
}

export function SampleEditor({cell,onSaved}: {cell: Cell; onSaved?:()=>void}) {
  const [open,setOpen] = useState(false);
  return <><button className="btn" onClick={()=>setOpen(true)}>处理本时段样本</button>
    {open && <ChangeDialog cell={cell} onSaved={onSaved} close={()=>setOpen(false)}/>}</>;
}
