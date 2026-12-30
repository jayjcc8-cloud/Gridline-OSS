import { useId, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { KeyboardEvent } from "react";
import { beijingInput, isDay } from "./time";
import "./archive-date-picker.css";

export type DateSelection = {start:string; end:string};
type Props = {
  label: string;
  dates?: readonly string[];
  min?: string;
  max?: string;
  dayInfo?: (date: string) => string | {label:string; lines:string[]} | undefined;
  legend?: string;
  placeholder?: string;
  disabled?: boolean;
  showSteps?: boolean;
  range?: boolean;
  allowClear?: boolean;
  clearLabel?: string;
  value: DateSelection;
  onChange: (value: DateSelection) => void;
};
const weekdays = ["一", "二", "三", "四", "五", "六", "日"];
const dayMs = 86_400_000;
const isoDay = (time:number) => new Date(time).toISOString().slice(0,10);
function daysInMonth(month:string) {
  if (!month) return 0;
  const last = new Date(month+"-01T00:00:00Z");
  last.setUTCMonth(last.getUTCMonth()+1,0);
  return last.getUTCDate();
}
function selectionText({start,end}:DateSelection) {
  if (!start || !end || start === end) return start || end;
  return start + " 至 " + end;
}

export function ArchiveDatePicker(props:Props) {
  const {label, dates, min = "0001-01-01", max = "9999-12-31", dayInfo, legend,
    placeholder = "选择日期", disabled = false, showSteps = true, range = false, allowClear = false, clearLabel = "全部日期",
    value: current, onChange} = props;
  const id = useId();
  const popup = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const openedWith = useRef("");
  const day = current.start || current.end;
  const selection = range ? current : {start:day,end:day};
  const valueKey = [selection.start,selection.end].join("/");
  const [open, setOpen] = useState(false);
  const [cursor, setCursor] = useState("");
  const [pendingStart, setPendingStart] = useState("");
  const [hoveredDate, setHoveredDate] = useState("");
  const archive = useMemo(() => dates && [...new Set(dates.filter(d => d >= min && d <= max))].sort(), [dates,min,max]);
  const months = useMemo(() => archive && [...new Set(archive.map(d => d.slice(0,7)))], [archive]);
  const first = archive ? archive[0] ?? "" : min;
  const last = archive ? archive.at(-1) ?? "" : max;
  const hasDays = !!first && !!last && first <= last;
  const allowed = (date:string) => hasDays && date >= first && date <= last && (archive ? archive.includes(date) : isDay(date));
  function nearest(date: string, back = false) {
    if (!hasDays) return "";
    if (archive) return back ? archive.filter(d => d <= date).at(-1) ?? first : archive.find(d => d >= date) ?? last;
    return date < first ? first : date > last ? last : date;
  }
  const initial = nearest(isDay(selection.start) ? selection.start : archive ? last : beijingInput().slice(0,10));
  const active = allowed(cursor) ? cursor : initial;
  const month = active.slice(0,7);
  const firstOfMonth = Date.parse(month+"-01");
  const monthLength = daysInMonth(month);
  const firstColumn = (new Date(firstOfMonth).getUTCDay()+6)%7+1;
  const monthDates = Array.from({length:monthLength}, (_,i) => month+"-"+String(i+1).padStart(2,"0"));
  const availableDays = monthDates.filter(allowed);
  const monthIndex = months?.indexOf(month) ?? -1;
  function adjacent(date:string, steps:number) {
    if (!date) return steps>0 && archive ? first : "";
    if (!isDay(date)) return "";
    const time = Date.parse(date) + steps*dayMs;
    const lower = Date.parse(first), upper = Date.parse(last);
    if (!hasDays || (steps<0 ? time<lower : time>upper)) return "";
    return nearest(isoDay(Math.max(lower,Math.min(upper,time))),steps<0);
  }
  const priorStart = adjacent(selection.start,-1), priorEnd = adjacent(selection.end,-1);
  const nextStart = adjacent(selection.start,1), nextEnd = adjacent(selection.end,1);
  const prior = priorStart && priorEnd ? {start:priorStart,end:priorEnd} : null;
  const next = nextStart && nextEnd ? {start:nextStart,end:nextEnd} : null;
  const selectingStart = range && allowed(pendingStart) ? pendingStart : "";
  const previewEnd = selectingStart && allowed(hoveredDate) ? hoveredDate : "";
  const covered = selectingStart
    ? previewEnd
      ? previewEnd < selectingStart ? {start:previewEnd,end:selectingStart} : {start:selectingStart,end:previewEnd}
      : null
    : range && selection.start && selection.end
      ? selection.end < selection.start ? {start:selection.end,end:selection.start} : selection
      : null;
  const shownStart = selectingStart ? covered?.start || selectingStart : selection.start;
  const shownEnd = selectingStart ? covered?.end || "" : selection.end;
  const coveredDays = covered ? Math.round((Date.parse(covered.end)-Date.parse(covered.start))/dayMs)+1 : null;
  useLayoutEffect(() => {
    const panel = popup.current, button = trigger.current;
    if (!open || !panel || !button) return;
    function position() {
      if (!panel || !button) return;
      const anchor = button.getBoundingClientRect();
      const left = Math.max(8, Math.min(anchor.left, window.innerWidth - panel.offsetWidth - 8));
      const below = anchor.bottom + 5;
      const top = below + panel.offsetHeight <= window.innerHeight - 8 ? below :
        Math.max(8, Math.min(anchor.top - 5 - panel.offsetHeight, window.innerHeight - panel.offsetHeight - 8));
      panel.style.left = left+"px";
      panel.style.top = top+"px";
    }
    position();
    const resize = new ResizeObserver(position);
    resize.observe(panel);
    window.addEventListener("resize", position);
    window.addEventListener("scroll", position, true);
    return () => {
      resize.disconnect();
      window.removeEventListener("resize", position);
      window.removeEventListener("scroll", position, true);
    };
  }, [open]);
  useLayoutEffect(() => {
    const panel = popup.current, focused = document.activeElement;
    if (!open || !panel?.matches(":popover-open")) return;
    if (disabled || valueKey !== openedWith.current) panel.hidePopover();
    else if (!panel.contains(focused) || focused?.closest(".archive-day-grid")) {
      panel.querySelector<HTMLButtonElement>('[data-cursor="true"]')?.focus({preventScroll:true});
    }
  }, [open,active,disabled,valueKey]);

  function close() {
    if (popup.current?.matches(":popover-open")) popup.current.hidePopover();
    trigger.current?.focus({preventScroll:true});
  }
  function commit(value:DateSelection) {
    close();
    onChange(value);
  }
  function pick(day:string) {
    setCursor(day);
    if (!range) {
      commit({start:day,end:day});
      return;
    }
    if (!allowed(pendingStart)) {
      setPendingStart(day);
      setHoveredDate("");
      return;
    }
    commit(day < pendingStart ? {start:day,end:pendingStart} : {start:pendingStart,end:day});
  }
  function moveMonth(target:string) {
    if (!target || target < first.slice(0,7) || target > last.slice(0,7)) return;
    const ordinal = Math.min(Number(active.slice(8)),daysInMonth(target));
    const desired = target+"-"+String(ordinal).padStart(2,"0");
    const found = nearest(desired);
    setCursor(found.startsWith(target) ? found : nearest(target+"-31",true));
  }
  function stepMonth(delta:number) {
    if (!month || (delta<0 ? month===first.slice(0,7) : month===last.slice(0,7))) return;
    if (months) moveMonth(months[monthIndex+delta]);
    else {
      const date = new Date(firstOfMonth);
      date.setUTCMonth(date.getUTCMonth()+delta);
      moveMonth(isoDay(date.getTime()).slice(0,7));
    }
  }
  function navigate(e:KeyboardEvent<HTMLButtonElement>, date:string) {
    switch (e.key) {
      case "ArrowLeft": setCursor(adjacent(date,-1) || first); break;
      case "ArrowRight": setCursor(adjacent(date,1) || last); break;
      case "ArrowUp": setCursor(adjacent(date,-7) || first); break;
      case "ArrowDown": setCursor(adjacent(date,7) || last); break;
      case "Home": setCursor(availableDays[0]); break;
      case "End": setCursor(availableDays[availableDays.length-1]); break;
      case "PageUp": stepMonth(-1); break;
      case "PageDown": stepMonth(1); break;
      default: return;
    }
    e.preventDefault();
  }
  return <div className="archive-date" role="group" aria-label={label+"选择"}>
    <span className="archive-date-label">{label}</span>
    <div className="archive-date-input">
      <button className="archive-date-value" type="button" ref={trigger} popoverTarget={id}
        aria-label={label} aria-haspopup="dialog" aria-expanded={open} disabled={disabled || (!hasDays && !(allowClear && current.start))}>
        <svg aria-hidden="true" width="15" height="15" viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth="1.5">
          <rect x="2.5" y="4.5" width="15" height="13" rx="2"/><path d="M2.5 8.5h15M6.5 2v5m7-5v5"/>
        </svg>{selectionText(selection) || placeholder}</button>
      {showSteps && <>
        <button type="button" className="archive-date-step" aria-label={archive ? "前一归档日":"前一天"} disabled={disabled || !prior}
          onClick={() => {if (prior) commit(prior);}}>‹</button>
        <button type="button" className="archive-date-step" aria-label={archive ? "后一归档日":"后一天"} disabled={disabled || !next}
          onClick={() => {if (next) commit(next);}}>›</button>
      </>}
    </div>
    <div id={id} ref={popup} popover="auto" role="dialog" aria-label={label+(archive?" · 归档日历":" · 日期选择")} className="archive-date-popup"
      onToggle={e => {
        const shown = e.newState === "open";
        if (shown) openedWith.current=valueKey;
        if (shown) setCursor(initial);
        setPendingStart("");
        setHoveredDate("");
        setOpen(shown);
      }}>
      {open && <>
        <header><strong>{label}</strong>{archive && <span>{availableDays.length} 天有记录</span>}</header>
        {legend && <p className="archive-day-legend">{legend}</p>}
        {hasDays && <>
          <div className="archive-month-tools">
            <button type="button" aria-label={archive?"上一归档月":"上个月"} disabled={month===first.slice(0,7)} onClick={() => stepMonth(-1)}>‹</button>
            {months ? <select aria-label="归档月份" value={month} onChange={e => moveMonth(e.target.value)}>
              {months.map(m => <option key={m} value={m}>{m.slice(0,4)} 年 {Number(m.slice(5))} 月</option>)}
            </select> : <input type="month" aria-label="选择月份" value={month} min={first.slice(0,7)} max={last.slice(0,7)}
              onChange={e=>moveMonth(e.target.value)}/>}
            <button type="button" aria-label={archive?"下一归档月":"下个月"} disabled={month===last.slice(0,7)} onClick={() => stepMonth(1)}>›</button>
          </div>
          <div className="archive-day-grid" role="group" aria-label={month+(archive?" 归档日":" 日期")}
            onMouseLeave={() => setHoveredDate("")}>
            {weekdays.map(w => <span key={w} aria-hidden="true">{w}</span>)}
            {monthDates.map((date,i) => {
              const available = allowed(date);
              const info = available ? dayInfo?.(date) : undefined;
              const description = typeof info === "string" ? info : info?.label;
              const lines = typeof info === "string" ? [info] : info?.lines;
              const name = date + (description ? " · "+description : available ? "" : archive ? " · 无记录" : " · 超出范围");
              const side = range && covered && date >= covered.start && date <= covered.end
                ? covered.start === covered.end ? "single" : date === covered.start ? "start" : date === covered.end ? "end" : "middle"
                : undefined;
              const previewing = !!previewEnd && !!side;
              const endpoint = range
                ? selectingStart ? date === selectingStart : date === selection.start || date === selection.end
                : date === selection.start;
              return <button key={date} type="button" disabled={!available} title={name} aria-label={name}
                style={i===0 ? {gridColumnStart:firstColumn} : undefined} aria-pressed={endpoint}
                data-in-range={side === "middle" || undefined} data-range-side={side}
                data-range-preview={previewing || undefined}
                tabIndex={date===active ? 0 : -1} data-cursor={date===active}
                onKeyDown={e => navigate(e,date)}
                onFocus={() => {if (available && selectingStart) setHoveredDate(date);}}
                onMouseEnter={() => {if (available && selectingStart) setHoveredDate(date);}}
                onClick={() => pick(date)}>
                <span className="archive-day-content">{i+1}{lines?.map((line,n) => <small key={n}>{line}</small>)}</span>
              </button>;
            })}
          </div>
        </>}
        {range && <p className={"archive-selection"+(selectingStart?" is-picking":"")} role="status">
          <span className="archive-selection-point"><small>起点</small><b>{shownStart || "待选"}</b></span>
          <span className="archive-selection-count" aria-hidden="true">{coveredDays ? coveredDays+" 天" : "—"}</span>
          <span className="archive-selection-point"><small>{selectingStart && previewEnd ? "预览终点" : "终点"}</small><b>{shownEnd || "待选"}</b></span>
        </p>}
        <footer>
          {allowClear && <button type="button" onClick={() => commit({start:"",end:""})}>{clearLabel}</button>}
          <button type="button" className="archive-cancel" onClick={close}>取消</button>
        </footer>
      </>}
    </div>
  </div>;
}
