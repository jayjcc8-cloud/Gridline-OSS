import { desktop, DesktopPanel } from "./desktop";
import { Fragment, useEffect, useRef, useState, type ReactNode } from "react";
import { QuickJump, SearchIcon } from "./quick-jump";
import { markets } from "./markets";
import { marketLink, type Market } from "./navigation";
import "./sidebar.css";

export type NavigationLink = {label:string; href:string; active:boolean};
export type NavigationGroup = {title:string; links:(NavigationLink & {tabs?:NavigationLink[]})[]};

const pinKey="workbench.pinnedPages";
function readPins():string[] {
  try {
    const saved:unknown=JSON.parse(localStorage.getItem(pinKey) ?? "[]");
    return Array.isArray(saved)?saved.filter(item=>typeof item==="string"):[];
  } catch { return []; }
}

export function WorkbenchNav({market,groups,changeMarket,portfolio}: {
  market:Market; groups:NavigationGroup[]; changeMarket:(market:string)=>void; portfolio:ReactNode;
}) {
  const drawer=useRef<HTMLDialogElement>(null);
  const nav=useRef<HTMLElement>(null);
  const [open,setOpen]=useState(false);
  const [pins,setPins]=useState(readPins);
  const pages=groups.flatMap(g=>g.links);
  const pinned=pins.map(label=>pages.find(page=>page.label===label)).filter(page=>!!page);
  function pin(label:string) {
    // Retain page names only. Resolve dates, market and portfolio from the current workspace.
    const next=pins.includes(label)?pins.filter(item=>item!==label):[...pins,label];
    setPins(next);
    try { localStorage.setItem(pinKey,JSON.stringify(next)); } catch { /* Session-only when storage is blocked. */ }
  }
  const [search,setSearch]=useState(false);
  const current=groups.find(g=>g.links.some(link=>link.active)) ?? groups[0];
  const [browse,setBrowse]=useState(false);
  const toggle=useRef<HTMLButtonElement>(null);
  function dismiss() {
    setBrowse(false);
    toggle.current?.focus();
  }
  useEffect(()=>{
    function shortcut(event:KeyboardEvent) {
      if (event.defaultPrevented || event.isComposing || event.altKey || event.shiftKey ||
          !(event.metaKey || event.ctrlKey) || event.key.toLowerCase()!=="k" || document.querySelector("dialog[open]")) return;
      event.preventDefault();
      if (nav.current?.querySelector(".app-switch")?.contains(document.activeElement)) dismiss();
      setSearch(true);
    }
    const desktop=matchMedia("(min-width:801px)");
    function resize() {
      if (desktop.matches) drawer.current?.close();
      setBrowse(false);
    }
    function leave(event:PointerEvent) {
      if (!nav.current?.querySelector(".app-switch")?.contains(event.target as Node)) setBrowse(false);
    }
    document.addEventListener("pointerdown",leave);
    desktop.addEventListener("change",resize);
    document.addEventListener("keydown",shortcut);
    return ()=>{
      document.removeEventListener("pointerdown",leave);
      desktop.removeEventListener("change",resize);
      document.removeEventListener("keydown",shortcut);
    };
  },[]);
  function section(group:NavigationGroup) {
    return <section key={group.title} data-current={group===current}>
      <h2>{group.title}</h2>
      {group.links.map(link=>{
        const saved=pins.includes(link.label);
        const title=(saved?"取消固定":"固定到常用")+" · "+link.label;
        return <Fragment key={link.label}>
          <a href={link.href} aria-current={link.active?"page":undefined} onClick={()=>drawer.current?.close()}>{link.label}</a>
          <button className="pin-page" type="button" title={title} aria-label={title} aria-pressed={saved} onClick={()=>pin(link.label)}>
            <svg width="15" height="15" viewBox="0 0 24 24" stroke="currentColor" strokeWidth="1.7" strokeLinejoin="round"
              fill={saved?"currentColor":"none"} aria-hidden="true"><path d="m12 2.8 2.8 5.8 6.4.9-4.6 4.5 1.1 6.3-5.7-3-5.7 3 1.1-6.3-4.6-4.5 6.4-.9z"/></svg>
          </button>
        </Fragment>;
      })}
    </section>;
  }
  const shortcuts=pinned.length>0 && <div className="pinned-pages">
    <b>常用</b>{pinned.map(link=><a key={link.label} href={link.href} aria-label={"常用 · "+link.label}
      onClick={()=>drawer.current?.close()}>{link.label}</a>)}
  </div>;
  return <>
    <header className="workbench-mast">
      <nav className="desk-navigation" aria-label="工作台导航" ref={nav}>
        <div className="mast-line">
          <button type="button" className="drawer-trigger" aria-expanded={open} aria-label="导航" aria-controls="workspace-drawer"
            onClick={()=>{drawer.current?.showModal();setOpen(true);}}>
            <svg width="19" height="19" viewBox="0 0 24 24" stroke="currentColor" strokeWidth="1.8" aria-hidden="true">
              <path d="M3 5h18M3 12h18M3 19h18"/></svg>
          </button>
          <a href={marketLink(market,{view:"monitor"})} className="desk-brand" aria-label="Gridline"><img width="26" height="26" src="/mark.svg" alt=""/><span>Gridline</span></a>
          <div className="app-switch" onBlur={e=>{if(e.relatedTarget && !e.currentTarget.contains(e.relatedTarget)) setBrowse(false);}}
            onKeyDown={e=>{if(e.key==="Escape" && browse){e.preventDefault();dismiss();}}}>
            <button ref={toggle} type="button" aria-label={"切换工作区，当前"+current.title}
              aria-expanded={browse} aria-controls="workspace-list" onClick={()=>setBrowse(!browse)}
              onKeyDown={e=>{
                if(e.key!=="ArrowDown") return;
                e.preventDefault();
                setBrowse(true);
                requestAnimationFrame(()=>nav.current?.querySelector<HTMLAnchorElement>("#workspace-list a[aria-current], #workspace-list section[data-current=true] a")?.focus());
              }}>
              <svg width="16" height="16" fill="none" stroke="currentColor" strokeWidth="1.4" aria-hidden="true">
                {[1,9].flatMap(x=>[1,9].map(y=><rect key={x+"-"+y} x={x} y={y} width="5.5" height="5.5" rx=".8"/>))}
              </svg>{current.title}
              <svg width="12" height="12" viewBox="0 0 12 12" aria-hidden="true"><path stroke="currentColor" fill="none" d="m2 4 4 4 4-4"/></svg>
            </button>
            <div id="workspace-list" hidden={!browse} onKeyDown={e=>{
              const direction=({ArrowDown:1,ArrowUp:-1,ArrowRight:1,ArrowLeft:-1} as Record<string,number>)[e.key];
              if(!direction) return;
              e.preventDefault();
              const vertical=e.key==="ArrowDown" || e.key==="ArrowUp";
              const items=Array.from(e.currentTarget.querySelectorAll<HTMLAnchorElement>(vertical?"a":"section a:first-of-type"));
              const target=e.target as HTMLElement;
              const link=target.matches("button")?target.previousElementSibling:target;
              const index=items.findIndex(item=>item===link || (!vertical && item.parentElement===link?.parentElement));
              items[(index+direction+items.length)%items.length].focus();
            }}>
              {shortcuts}{groups.map(section)}
            </div>
          </div>
          <div id="domain-links" aria-hidden={browse} inert={browse}>{current.links.map(link=>
            <a key={link.label} href={link.href} aria-current={link.active?"page":undefined}>{link.label}</a>)}</div>
          <button type="button" className="jump-trigger" aria-label="快速前往" aria-haspopup="dialog"
            aria-keyshortcuts="Meta+k Control+k" onClick={()=>setSearch(true)}>
            <SearchIcon/><span>快速前往</span><kbd>{navigator.platform.includes("Mac")?"⌘ K":"Ctrl K"}</kbd></button>
          <select aria-label="工作市场" className="desk-market" value={market} onChange={e=>changeMarket(e.target.value)}>
            {markets().map(m => <option key={m.code} value={m.code}>{m.name}市场</option>)}
          </select>
          {portfolio}
          {desktop==="ready" && <DesktopPanel market={market}/>}
        </div>
      </nav>
    </header>
    {search && <QuickJump groups={groups} market={market} close={()=>setSearch(false)}/>}
    <dialog id="workspace-drawer" ref={drawer} aria-label="工作区导航" className="workspace-drawer"
      onClose={()=>setOpen(false)} onClick={e=>{if(e.target===e.currentTarget) drawer.current?.close();}}>
      {open && <div>
        <header><b>Gridline</b><button type="button" aria-label="关闭导航" onClick={()=>drawer.current?.close()}>×</button></header>
        <nav aria-label="工作台导航">{shortcuts}{groups.map(section)}</nav>
      </div>}
    </dialog>
  </>;
}
