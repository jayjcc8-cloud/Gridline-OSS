import { mwh, useQuery } from "../shared/api";
import { marketLink } from "../app/navigation";
import { QueryStatus } from "../shared/query-status";
import { prettyDateTime } from "../shared/time";
import { DayDetail, type Profile, type DailyCurve } from "./diagnostics";
import { Ledger } from "../operations/ledger";
import { endpoint, type Scope } from "../operations/routes";

const labels = {manual:"人工原选", profile:"仅按画像", shift:"选日基准", weather:"基准加气温", processed:"基准加预处理"};
const reasons: Record<string, string> = {
  scope:"计量待核", actual:"实绩缺失或不完整", export:"已知导出错误", override:"人工停产或置零",
  manual:"人工缺样", selection:"算法缺样",
};
type Score = {
  method: keyof typeof labels; profile: Profile & {absolute_mwh:string}; gross: string; wins:number; ties:number;
};
type Day = {
  day:string; target_kind?:string; last?:string; generated_at?:string; cutoff?:string; candidate_id?:string;
  input_revision?:number; covered?:number; members?:number; manual_dates?:string[]; excluded?:Record<string,number>;
  hours?:DailyCurve[]; absolute?:string[]; reason?:string; borrowed?:number; shifted?:number; adjusted?:number;
};
type Result = {
  version:string; common:number; eligible:number; scores:Score[]; clean_scores:Score[]; clean_days:number; rows:Day[];
};
const pct = (value:string|null) => value === null ? "—" : Number(value).toFixed(2) + "%";

export function SelectionReplay({scope,days,revision,mode,processed}:{processed:boolean;scope:Scope;days:string;revision:number;mode:"manual"|"rolling"}) {
  const query = useQuery<Result>(endpoint("benchmarks", {...scope,days,revision:String(revision),comparison:mode,processed:processed?"1":"0"}));
  const manual = mode === "manual";
  const data = query.data;
  if (!data) return <QueryStatus {...query} loading="正在按每日资料截止时间回放负荷与预报…"/>;
  const names = data.scores.map(s=>labels[s.method]);
  return <>
    <p className="ops-note">{manual ? "交付前最后一份人工原始候选" : "交付前一日 21 时"} · 同名单、同截止、同输入修订 · 实绩修订 {revision} · 仅试算</p>
    {data.eligible > 0 ? <section className="ops-paper selection-replay">
      <h2>固定 {data.common} 户 · 可评 {data.eligible} / {days} 天</h2>
      <Ledger rows={data.scores}
        headers={["方法","组合 WAPE","组合逐时 MAE","组合绝对误差","逐户绝对误差","组合净偏差",(manual?"对人工":"对基准")+"胜 / 平 / 负"]}
        render={s=><tr key={s.method}>
          <td>{labels[s.method]}</td><td><b>{pct(s.profile.wape_pct)}</b></td>
          <td>{mwh(s.profile.mae)}</td><td>{mwh(s.profile.absolute_mwh)}</td><td>{mwh(s.gross)}</td>
          <td>{mwh(s.profile.error_mwh)}</td>
          <td>{s === data.scores[0] ? "—" : [s.wins,s.ties,data.eligible-s.wins-s.ties].join(" / ")}</td>
        </tr>}/>
      <p className="ops-note">电量单位 MWh · 小样本回放仅供研究</p>
      {data.clean_scores.length>0 && <p className="ops-note">剔除出现导出错误的整日，保持同一户组。余下 {data.clean_days} 天组合 WAPE{"　"}
        {data.clean_scores.map(s=>labels[s.method]+" "+pct(s.profile.wape_pct)).join("　")}</p>}
      <details className="ops-method"><summary>比较口径与误差抵消</summary>
        <p>选日基准按画像取样并修正工况。气温修正单独对照。</p>
        {processed && <p>「基准加预处理」与「选日基准」逐户配对，仅改变历史样本处理和权重。两者均不加气温，评分实绩不补值。</p>}
        <p>{manual ? "每个交付日取当天零时前生成的最后一份原始手选候选，排除人工停产或置零户，不含事后名单修正和后续人工调量。" :
          "按前一天 21 时已知的交付日名单与最新可用结算回放。"}仅在可评日取各方法和实绩都完整、计量口径一致的共同用户。</p>
        <p>组合逐小时先加总各户再取绝对误差，逐户口径先取绝对误差再加总。两者之差是同小时户间误差抵消量。
          组合 WAPE 为组合绝对误差除以各小时组合实绩绝对值总和，分母为零时留空。胜负按单日组合绝对误差判定。</p>
        <p>{data.version} · 工况修正只调整持续偏移的时段。气温修正只用资料截止前到件的目标日预报。</p>
      </details>
    </section> : <p className="ops-alert">没有可评的共同用户，见下方逐日原因。</p>}
    <section className="ops-paper selection-replay">
      <h2>逐日复核 · 组合绝对误差 MWh</h2>
      <Ledger rows={data.rows} headers={["交付日","当日可比 / 名单",...(names.length ? names : ["原因"]),"核查"]}
        render={r=><tr key={r.day}>
          <td>{r.day} {r.target_kind}<small>{r.cutoff && "截止 "+prettyDateTime(r.cutoff)}</small></td>
          <td>{r.members == null ? "—" : (r.covered ?? "—")+" / "+r.members}
            {!!r.excluded?.export && <small>已隔离导出错误 {r.excluded.export} 户</small>}</td>
          {r.reason ? <td colSpan={Math.max(1,names.length)}>{r.reason}</td>
            : r.absolute?.map((v,i)=><td key={i}>{mwh(v)}</td>)}
          <td>{r.cutoff && <DayDetail day={r.day} curves={r.hours} labels={names}>
            <p>资料截止 {prettyDateTime(r.cutoff,true)} · 输入修订 {r.input_revision ?? "—"} · 实绩修订 {revision}</p>
            {r.candidate_id && <p><a href={marketLink(scope.market,{view:"samples",tab:"selection",candidate:r.candidate_id})}>人工选样记录</a>　{r.manual_dates?.join("、")}</p>}
            {r.reason && <p>{r.reason}</p>}
            {r.hours && <p>实绩可用至 {r.last}。固定 {data.common} 户中，跨日型取样 {r.borrowed} 户，持续偏移 {r.shifted} 户，气温修正 {r.adjusted} 户。</p>}
            {r.excluded && <p>当日排除　{Object.entries(r.excluded).map(([k,n])=>reasons[k]+" "+n+" 户").join("　") || "无"}</p>}
          </DayDetail>}</td>
        </tr>}/>
    </section>
  </>;
}
