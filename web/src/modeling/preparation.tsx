import { mwh } from "../shared/api";

export const flags = {
  absent:"无记录", scope:"计量待核", invalid:"记录无效", partial:"缺段未补", export:"导出错误",
  calendar:"日历待核", manual:"人工修正", filled:"短缺口补值", zero:"全天全零", negative:"负电量",
  spike:"疑似尖峰", dip:"疑似跌落", shape:"曲线形状变化", level:"日电量变化",
};
type Flag = keyof typeof flags;
type Event = {
  day:string; flags:Flag[]; weight:number; missing?:number[]; negative?:number[]; donors?:string[];
  fills?:Record<string,number>; edits?:Record<string,string>; level_ratio?:number; shape_distance?:number;
  points?:{hour:number; value:number; median:number; limit:number}[];
};
export type Audit = {
  state:"active"|"zero"|"unknown"; run:number; events:Event[]; usable:number; scale_mwh:number|null;
  counts:Partial<Record<Flag,number>>;
};
const state = {active:"连续有电量",zero:"连续全零",unknown:"连续证据不足"};
const hours = (items:number[]) => items.join("、")+" 时";

export function Preparation({audit}:{audit:Audit}) {
  return <details className="pattern-method">
    <summary>样本处理记录 · {audit.usable} 个可用日 · {audit.events.length} 天有标记</summary>
    <p>{state[audit.state]}，截至实绩末日连续 {audit.run} 天（最多追溯 14 天）。归一化尺度 {audit.scale_mwh == null ? "待核" : mwh(audit.scale_mwh)+" MWh"}。</p>
    <p>系数为 0 的日期未进入画像。标记反映观测特征，不能直接判定停产或数据错误。分时电量单位 MWh。</p>
    {!!audit.events.length && <div className="ops-scroll"><table aria-label="样本处理记录">
      <thead><tr><th>日期</th><th>标记</th><th>样本系数</th><th>复核依据</th></tr></thead>
      <tbody>{[...audit.events].reverse().map(e=><tr key={e.day}>
        <td>{e.day}</td><td>{e.flags.map(f=>flags[f]).join("、")}</td><td>{e.weight}</td><td>
          {e.edits && <div>手动修正 {hours(Object.keys(e.edits).map(Number))}</div>}
          {e.negative && <div>负值 {hours(e.negative)}</div>}
          {e.missing && <div>缺 {hours(e.missing)}</div>}
          {e.fills && Object.entries(e.fills).map(([h,v])=><div key={h}>{h} 时补 {mwh(v)}</div>)}
          {e.donors && <div>取自 {e.donors.join("、")}</div>}
          {e.points?.map(p=><div key={p.hour}>{p.hour} 时 {mwh(p.value)}，历史中位 {mwh(p.median)}，偏离阈值 {mwh(p.limit)}</div>)}
          {e.level_ratio != null && <div>电量比 {(100*e.level_ratio).toFixed(1)}%</div>}
          {e.shape_distance != null && <div>分时差异 {(100*e.shape_distance).toFixed(1)}%</div>}
          {e.weight===0 && "排除"}{e.flags.length===1 && e.flags[0]==="zero" && "保留零值"}
        </td></tr>)}</tbody>
    </table></div>}
  </details>;
}
