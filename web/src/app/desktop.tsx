import { useRef, useState } from "react";
import { send, useQuery } from "../shared/api";
import { marketInfo, marketName, type Market } from "./markets";
import "./desktop.css";

export const desktop = typeof document !== "undefined" && document.documentElement.dataset.desktop;

async function exitWorkspace() {
  if (!confirm("请先保存所有修改。退出后，本机所有工作台页面将停止服务。")) return;
  try {
    await send("/api/desktop/exit", {});
    const message = document.createElement("main");
    message.className = "desktop-home";
    message.textContent = "Gridline 已退出，可以关闭此页。双击桌面图标可重新打开。";
    document.body.replaceChildren(message);
  } catch (error) { alert((error as Error).message); }
}

export function Setup() {
  const choices = useQuery<{markets: {code:string; name:string}[]}>("/api/desktop");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  async function start(market:string) {
    setBusy(true);
    try {
      await send("/api/desktop/start", {market});
      location.replace("/");
    } catch (e) { setBusy(false); setError((e as Error).message); }
  }
  return <main className="desktop-home">
    <div className="desktop-brand"><img src="/mark.svg" width="32" height="32" alt=""/>Gridline</div>
    <h1>选择本机负责的市场</h1>
    <p>数据保存在这台电脑上。首次打开为空库，进入工作台后可创建业务盘、导入名单和结算资料。</p>
    <div className="desktop-markets">
      {choices.data && [...choices.data.markets, {code:"all",name:"全部市场"}].map(m=>
        <button key={m.code} disabled={busy} onClick={()=>start(m.code)}>{m.name}<span>→</span></button>)}
    </div>
    {busy && <p role="status">正在初始化本机数据库，请稍候…</p>}
    {(error || choices.error) && <p className="notice error" role="alert">{error || choices.error}</p>}
    <button className="btn" disabled={busy} onClick={exitWorkspace}>退出</button>
  </main>;
}

function Train({market}:{market:Market}) {
  const books = useQuery<{portfolios:string[]}>("/api/operations/context?market="+encodeURIComponent(market));
  const [busy,setBusy] = useState(false);
  const [error,setError] = useState("");
  const [result,setResult] = useState("");
  return <form onSubmit={async event=>{
    event.preventDefault();
    const form=new FormData(event.currentTarget);
    setBusy(true); setError(""); setResult("");
    try {
      const fit=await send<{id:string;pairs:number}>("/api/desktop/train",{market,portfolio:form.get("portfolio"),start:form.get("start"),end:form.get("end")});
      setResult("已保存 "+fit.id.slice(0,12)+" · "+fit.pairs+" 组配对样本。权重位于本机 .local/models 目录。");
    } catch(e){setError((e as Error).message);} finally {setBusy(false);}
  }}>
    <h3>温区模型 · 本机训练</h3>
    <p>选择历史区间，至少 100 户、90 天。需有逐户实绩和广州、东莞、深圳三市逐时气象观测。以本次训练时间为资料截止，结果独立保存，暂不切换正式预测。</p>
    <fieldset disabled={busy}>
      <label>业务盘<select name="portfolio" required>
        <option value="">请选择业务盘</option>
        {books.data?.portfolios.map(name=><option key={name}>{name}</option>)}
      </select></label>
      <label>起始日<input type="date" name="start" required/></label>
      <label>截止日<input type="date" name="end" required/></label>
      <button className="btn primary" disabled={!books.data?.portfolios.length}>{busy?"正在训练…":"开始训练"}</button>
    </fieldset>
    {books.data?.portfolios.length===0 && <p>请先在「代理名单」导入业务盘和历史名单。</p>}
    {result && <p role="status">{result}</p>}
    {(error || books.error) && <p className="notice error" role="alert">{error || books.error}</p>}
  </form>;
}

export function DesktopPanel({market}:{market:Market}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [shown,setShown]=useState(false);
  return <>
    <button type="button" className="btn desktop-trigger" onClick={()=>{setShown(true); dialog.current?.showModal();}}>本机</button>
    <dialog ref={dialog} className="desktop-panel" aria-label="本机设置">
      <div className="desktop-brand"><img src="/mark.svg" width="24" height="24" alt=""/>{marketName(market)} · 本机设置
        <button className="btn" onClick={()=>dialog.current?.close()}>关闭</button>
      </div>
      <h3>资料导入</h3>
      <p>将授权档案按目录放入本市场资料夹，再从看板导入。名单可在「代理名单」从 Excel 粘贴。</p>
      <button className="btn" onClick={()=>send("/api/desktop/folder",{market}).catch(e=>alert(e.message))}>打开市场资料夹</button>
      {shown && marketInfo(market)?.machine_learning && <Train key={market} market={market}/>}
      <footer><span>关闭浏览器后服务仍在本机运行。升级前请退出。</span>
        <button className="btn" onClick={exitWorkspace}>退出工作台</button></footer>
    </dialog>
  </>;
}
