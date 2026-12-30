import { useEffect, useRef, useState, type ReactNode } from "react";
import { mirror, send } from "../shared/api";
import { useFormAction, useUnsavedChanges } from "../shared/forms";

export type ReportNoteSection = {
  key:string; label:string; draft:string; text:string; edited:boolean;
};
export type ReportNoteModel = {
  version:number; kind:"forecast"|"review"; title:string; action:string;
  saved:boolean; parsed:boolean; legacy:boolean; sections:ReportNoteSection[];
};
export type NoteVersion = {
  note:string|null; note_model:ReportNoteModel;
  settlement_revision?:number|null; actual_scope?:"portfolio"|"file";
} & (
  {candidate_id:string; adoption_id:string|null; algorithm_id?:never} |
  {algorithm_id:string; adoption_id?:never; candidate_id?:never}
);

// The archive and CSV store readable text. Indent continuation lines to keep headings unambiguous.
function serialize(fields:string[], labels:readonly string[]) {
  return fields.map((v,i)=>"【"+labels[i]+"】"+v.replaceAll("\n","\n  ")).join("\n");
}

export function ReportNote({report,children}:{
  report:NoteVersion; children?:ReactNode;
}) {
  const model=report.note_model;
  const labels=model.sections.map(section=>section.label);
  const drafts=model.sections.map(section=>section.draft);
  const [saved,setSaved]=useState(report.note??"");
  const [initial,setInitial]=useState(()=>model.sections.map(section=>section.text));
  const [legacy,setLegacy]=useState(model.legacy);
  const [editing,setEditing]=useState(false);
  const status=legacy?`原说明保留在${labels.at(-1)}栏，其他栏目为草稿`:saved?"已保存":"自动草稿 · 未保存";
  return <section className="sheet-note">
    <div className="sheet-section-head"><h3>{model.title}</h3>
      <span role="status" className={editing?"print-only":undefined}>{status}</span>
      {!editing&&!mirror&&<button className="note-edit" onClick={()=>setEditing(true)}>
        <svg viewBox="0 0 16 16" aria-hidden="true"><path d="m10.5 3.5 2 2M2 14l3.5-1L14 4.5 11.5 2 3 10.5Z"/></svg>
        编辑{model.action}</button>}
    </div>
    <div className={"note-copy"+(editing?" print-only":"")}>
      <dl>{initial.map((text,i)=><div key={i}><dt>{labels[i]}</dt><dd>{text||"—"}</dd></div>)}</dl>
    </div>
    {editing?<NoteForm report={report} action={model.action} saved={saved} initial={initial} drafts={drafts} labels={labels}
      close={()=>setEditing(false)}
      onSave={(note,fields)=>{setSaved(note);setInitial(fields);setLegacy(false);setEditing(false);}}/>:children}
  </section>;
}

function NoteForm({report,action,saved,initial,drafts,labels,close,onSave}:{labels:readonly string[];report:NoteVersion;action:string;
  saved:string;initial:string[];drafts:string[];close:()=>void;onSave:(text:string,fields:string[])=>void}) {
  const [fields,setFields]=useState(initial);
  const editor=useRef<HTMLFormElement>(null);
  useEffect(()=>{
    editor.current?.querySelector("textarea")?.focus({preventScroll:true});
    editor.current?.scrollIntoView({block:"nearest"});
  },[]);
  const draft=serialize(fields,labels);
  const changed=fields.some((v,i)=>v!==initial[i]);
  const length=Array.from(draft).length;
  useUnsavedChanges(changed);
  const form=useFormAction(action+"保存失败",async()=>{
    const version=report.algorithm_id ? {algorithm_id:report.algorithm_id,algorithm_report:report.note_model.kind} : report.adoption_id ? {adoption_id:report.adoption_id} : {candidate_id:report.candidate_id};
    const result=await send<{note:string}>("/api/reports/note",{...version,revision:report.settlement_revision,
      actual_scope:report.actual_scope,note:draft,expected:saved});
    onSave(result.note,fields);
  });
  return <form ref={editor} onSubmit={form.submit}>
      <p role="status">{changed?"尚未保存":"编辑中"} · {length} / 4000</p>
      {fields.map((value,i)=><label key={i}>{labels[i]}
        <textarea rows={2} aria-label={labels[i]} disabled={form.busy} value={value}
          onChange={e=>setFields(fields.map((prev,j)=>i===j?e.target.value:prev))}/></label>)}
      {form.error&&<p role="alert">{form.error}</p>}
      {length>4000&&<p role="alert">含栏目标题最多 4000 字，请缩短说明。</p>}
      <div><button type="button" className="note-reset" disabled={form.busy} onClick={()=>setFields(drafts)}>恢复自动草稿</button>
        <button type="button" className="btn" disabled={form.busy} onClick={close}>取消</button>
        <button className="btn primary" disabled={form.busy||length>4000||draft===saved}>{form.busy?"正在保存…":"保存"+action}</button></div>
      </form>;
}
