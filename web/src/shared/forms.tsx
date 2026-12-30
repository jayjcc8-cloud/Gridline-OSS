import { useId, useLayoutEffect, useRef, useState } from "react";
import type { FormEvent, ReactNode } from "react";

// Load settings on first use. Collapsing the panel keeps edits and pending submissions alive.
export function useCreationPanel(empty: boolean) {
  const [choice, setChoice] = useState<boolean | null>(null);
  const open = choice ?? empty;
  return {open, mounted: open || choice !== null, toggle: () => setChoice(!open), reset: () => setChoice(null)};
}

export function useFormAction(failure: string, action: () => Promise<void>) {
  const [busy, setBusy] = useState(false), [error, setError] = useState("");
  const pending = useRef(false);
  async function submit(event: FormEvent) {
    event.preventDefault();
    if (pending.current) return;
    pending.current = true;
    setBusy(true);
    setError("");
    try { await action(); }
    catch (cause) { setError(cause instanceof Error ? cause.message : failure); }
    finally { pending.current = false; setBusy(false); }
  }
  return {busy, error, submit};
}

export function Dialog({ title, children, close, busy = false, className = "" }: { title: string; children: ReactNode; close: () => void; busy?: boolean; className?: string }) {
  const node = useRef<HTMLDialogElement>(null);
  const heading = useId();
  // Close before React removes the dialog so the browser restores focus to its opener.
  useLayoutEffect(() => {
    const modal = node.current;
    modal?.showModal();
    return () => modal?.close();
  }, []);
  return <dialog ref={node} className={`work-dialog ${className}`} aria-labelledby={heading}
    onCancel={e => { e.preventDefault(); if (!busy) close(); }}>
    <header><h2 id={heading}>{title}</h2><button className="icon-close" aria-label="关闭" disabled={busy} onClick={close}>×</button></header>
    {children}
  </dialog>;
}

export function useUnsavedChanges(dirty: boolean) {
  useLayoutEffect(() => {
    if (!dirty) return;
    function warn(event: BeforeUnloadEvent) {
      event.preventDefault();
      event.returnValue = true;
    }
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [dirty]);
}
