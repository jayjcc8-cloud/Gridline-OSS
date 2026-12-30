import { useEffect, useRef, useState } from "react";
import { Dialog } from "../shared/forms";
import { marketLink, type Market } from "./navigation";
import type { NavigationGroup } from "./sidebar";

export function SearchIcon() {
  return <svg width="17" height="17" viewBox="0 0 24 24" aria-hidden="true" stroke="currentColor" fill="none" strokeWidth="2">
    <circle cx="10" cy="10" r="7"/><path d="m15 15 6 6"/>
  </svg>;
}

export function QuickJump({ groups, market, close }: {
  groups: NavigationGroup[]; market: Market; close: () => void;
}) {
  const [query, setQuery] = useState("");
  const [index, setIndex] = useState(0);
  const list = useRef<HTMLDivElement>(null);
  const search = useRef<HTMLInputElement>(null);
  useEffect(()=>{ search.current?.focus(); },[]);
  const links = groups.flatMap(group => group.links.flatMap(page =>
    (page.tabs ?? [page]).map(link => ({
      label: link.label, href: link.href, section: page.tabs ? page.label : group.title
    }))));
  links.push({ label: "前瞻验证", section: "自动预测与回测",
    href: marketLink(market, {view:"benchmarks", comparison:"forward"}) });
  const matches = links.filter(link => query.trim().split(/\s+/).every(
    term => (link.section + link.label).includes(term)));
  const active = matches[index];
  useEffect(() => {
    list.current?.children[index]?.scrollIntoView({block: "nearest"});
  }, [index, query]);
  return <Dialog title="快速前往" close={close} className="quick-jump">
    <label className="jump-input"><SearchIcon/>
      <input role="combobox" ref={search} value={query} placeholder="搜索页面，如「持仓」「复盘」" aria-label="搜索工作台页面"
        aria-expanded="true" aria-controls="jump-pages" aria-autocomplete="list"
        aria-activedescendant={active ? "jump-" + index : undefined}
        onChange={e => {setQuery(e.target.value); setIndex(0);}}
        onKeyDown={e => {
          if (e.nativeEvent.isComposing || !matches.length) return;
          if (e.key === "Enter" && active) {
            e.preventDefault();
            location.assign(active.href);
          }
          if (e.key === "ArrowUp" || e.key === "ArrowDown") {
            e.preventDefault();
            setIndex(i => (i + (e.key === "ArrowUp" ? -1 : 1) + matches.length) % matches.length);
          }
        }}/>
    </label>
    <div role="listbox" id="jump-pages" aria-label="匹配页面" ref={list}>
      {matches.map((link,i) => <a key={link.label} role="option" id={"jump-"+i} tabIndex={-1}
          aria-selected={i === index} href={link.href}>
        <span>{link.label}</span><small>{link.section}</small>
      </a>)}
    </div>
    {!matches.length && <p role="status">未找到相关页面，请换个关键词。</p>}
    <footer><span>↑ ↓ 选择</span><span>回车打开</span><span>Esc 关闭</span></footer>
  </Dialog>;
}
