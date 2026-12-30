import { useState } from "react";
import { similarDayBaseline, type SimilarPlan } from "./forecast-api";

export const weatherNames = { solar: "辐照", humidity: "湿度", rain: "降水覆盖" };

export function SimilarScores({ plan }: { plan: SimilarPlan }) {
  const [index, setIndex] = useState(0);
  const rows = Object.entries(plan.scores).sort(([a, x], [b, y]) =>
    x.total[index] - y.total[index] || b.localeCompare(a));
  return <details className="sample-foot">
    <summary>查看 {rows.length} 个候选日的分项得分</summary>
    <label className="hour-select">选日时段
      <select value={index} onChange={e => setIndex(Number(e.target.value))}>
        {plan.segments.map(({start, end}, i) =>
          <option key={start} value={i}>{start}:00–{end}:00</option>)}
      </select>
    </label>
    <p>总分越低越相似，同分时优先近期。逐户只从该户有完整原始曲线的日期中选取，分数每高一分，相对权重减半。沿用{similarDayBaseline}的用户单独计算。</p>
    <div className="sample-scroll"><table aria-label="相似日分项得分">
      <thead><tr><th>候选日</th><th>总分</th><th>气温</th><th>时间间隔</th><th>用电特征</th>
        {plan.fields.map(k => <th key={k}>{weatherNames[k]}</th>)}</tr></thead>
      <tbody>{rows.map(([day, row]) => <tr key={day}>
        <td>{day}</td><td><b>{row.total[index].toFixed(3)}</b></td>
        <td>{row.temperature.toFixed(3)}</td><td>{row.age.toFixed(3)}</td><td>{row.profile.toFixed(3)}</td>
        {plan.fields.map(k => <td key={k}>{row.weather[index][k]?.toFixed(3)}</td>)}
      </tr>)}</tbody>
    </table></div>
  </details>;
}
