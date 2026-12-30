import { useState } from "react";
import { intervalLabel, mwh } from "../shared/api";
import { prettyDateTime } from "../shared/time";
import type { Candidate, WeatherGap, WeatherSelection, WeightEvidence } from "./forecast-api";

export function ForecastWeights({evidence}: {evidence: WeightEvidence}) {
  return <div>{evidence.shutdown_users?.length ? <p>城市天气权重已剔除当日停产的 {evidence.shutdown_users.length} 户。</p> : null}
    {evidence.weight_gap && <p className="weather-gap">{evidence.weight_gap}</p>}
    <WeatherWeights weights={evidence.weights}/></div>;
}

function WeatherWeights({ weights }: {weights: WeatherSelection["weights"]}) {
  if (!weights) return <p className="sample-foot">本版缺少可用的城市权重。</p>;
  const cities = Object.entries(weights.cities ?? {});
  const total = cities.reduce((sum, [,value]) => sum + Number(value), 0);
  const coverage = weights.coverage;
  const negative = Object.entries(coverage?.negative_users ?? {});
  const missingCities = coverage?.missing_city_users ?? [], missingActuals = coverage?.missing_actual_users ?? [];
  return <details className="audit weather-audit"><summary>核对城市权重与来源</summary>
    <dl><dt>权重口径</dt><dd>{({"published_city_consumption":"公开各市用电量 · 试算", "roster_city_actuals":"名单城市实绩占比（试算）",
      "equal_city_average":"地市等权（试算）", "portfolio_actuals":"组合最近完整实绩"})[weights.basis] ?? weights.basis}</dd>
      {weights.source && <><dt>来源</dt><dd>{weights.source_url && /^https?:\/\//.test(weights.source_url)
        ? <a href={weights.source_url} target="_blank" rel="noreferrer">{weights.source}</a> : weights.source}</dd></>}
      {weights.observation_date && <><dt>电量日期</dt><dd>{weights.observation_date}</dd></>}
      {weights.available_at && <><dt>资料可用时间</dt><dd>{prettyDateTime(weights.available_at)}（北京）</dd></>}
      {weights.roster_members != null && <><dt>交付日名单</dt><dd>{weights.roster_members} 户
        {weights.profile_city_users != null && ` · 参与预测的 ${weights.active_members} 户中，${weights.profile_city_users} 户有档案城市`}</dd></>}
      {coverage?.expected_users != null && <><dt>{coverage.mapped_mwh != null ? "参与加权" : "可归属用电城市的户数"}</dt>
        <dd>{coverage.mapped_mwh != null
          ? `${coverage.expected_users} 户到件，其中 ${coverage.mapped_users} 户参与 · ${mwh(coverage.mapped_mwh)} MWh`
          : `${coverage.mapped_users} / ${coverage.expected_users} 户`}</dd></>}
      {weights.outside_users != null && <><dt>名单外到件</dt><dd>{weights.outside_users} 户已剔除</dd></>}
      <dt>权重版本</dt><dd>{weights.version || "尚无可用权重版本"}</dd></dl>
    {!!weights.missing_roster_users?.length && <details><summary>名单内当日未到件（{weights.missing_roster_users.length} 户）</summary>
      <p>{weights.missing_roster_users.join("、")}</p></details>}
    {!!weights.scope_conflict_users?.length && <details><summary>计量范围待核（{weights.scope_conflict_users.length} 户）</summary>
      <p>{weights.scope_conflict_users.join("、")}</p></details>}
    {negative.length > 0 && <details><summary>当日净电量为负（{negative.length} 户）</summary>
      <p>{negative.map(([code,amount])=>`${code}（${amount} MWh）`).join("、")}</p></details>}
    {missingCities.length > 0 && <details><summary>查看缺少城市依据的户号（{missingCities.length}）</summary>
      <p>{missingCities.join("、")}</p></details>}
    {missingActuals.length > 0 && <details><summary>查看缺少完整用电实绩的户号（{missingActuals.length}）</summary>
      <p>{missingActuals.join("、")}</p></details>}
    {cities.length > 0 && <div className="sample-scroll"><table aria-label="城市天气权重"><thead><tr>
      <th>用电城市</th><th>权重原值 · {weights.unit}</th><th>占比</th></tr></thead>
      <tbody>{cities.map(([city,value]) => <tr key={city}><td>{weights.city_names?.[city] ?? city}</td>
        <td>{weights.unit==="MWh" || weights.unit==="亿千瓦时" ? mwh(value) : value}</td>
        <td>{total > 0 ? (Number(value) / total * 100).toFixed(2) + "%" : "—"}</td></tr>)}</tbody>
    </table></div>}</details>;
}

function WeatherGapDetail({gap, names}: {gap: WeatherGap; names?: Record<string,string>}) {
  const missing = Object.entries(gap.missing_city_hours ?? {});
  return <><p>{gap.reason}{gap.valid_city_hours != null && `（完整城市时段 ${gap.valid_city_hours} / ${gap.expected_city_hours}）`}</p>
    {gap.source_version && <p>批次 {gap.source_version}{gap.available_at && ` · ${prettyDateTime(gap.available_at)}（北京）可用`}</p>}
    {missing.length > 0 && <details><summary>核对缺失的城市和时段</summary><dl>{missing.map(([city, hours])=>
      <div key={city}><dt>{names?.[city] ?? city}</dt><dd>{hours.map(intervalLabel).join("、")}</dd></div>)}</dl></details>}</>;
}

export function WeatherSelectionPanel({ candidate }: {candidate: Candidate}) {
  const weather = candidate.weather_selection;
  const dates = candidate.shared_reference_dates ?? [];
  const [chosen, setChosen] = useState(dates[0] ?? "");
  if (!weather) return <p className="notice" role="status">该候选缺少冻结的气象选样依据。</p>;
  const target = weather.target, reference = weather.ranked_days.find(d => d.date === chosen);
  return <section className="panel sample-method weather-evidence">
    <div className="panel-head"><h2>省级气象选样依据</h2><span>{candidate.day_type ? "日型 · " + candidate.day_type : "日型待核"}</span></div>
    <div className="weather-summary"><b>全组共用参考日</b>
      <p>{dates.length ? dates.join("、") : weather.reason || "没有可用的共用参考日"}</p></div>
    <p className="sample-foot">结算回看 {candidate.params.lookback_days} 天
      {candidate.input.window_start && candidate.input.window_end && `（${candidate.input.window_start} 至 ${candidate.input.window_end}）`}，比较同日型的逐时天气。
      {dates.length > 0 && " 相似度并列时采用全部并列日的分时均值。每户须有全部入选日的完整实绩。"}</p>
    <WeatherWeights weights={weather.weights}/>
    {weather.target_gap && <details className="audit weather-audit"><summary>核对目标日天气缺口</summary>
      <WeatherGapDetail gap={weather.target_gap} names={weather.weights?.city_names}/></details>}
    {target && <details className="audit weather-audit"><summary>查看目标日天气预报批次</summary><dl>
      <dt>预报模型</dt><dd>{target.model}</dd><dt>起报时间</dt><dd>{target.issued_at ? prettyDateTime(target.issued_at) : "未登记"}</dd>
      <dt>可用时间</dt><dd>{prettyDateTime(target.available_at)}（北京）· {target.availability_basis}</dd><dt>来源批次</dt><dd>{target.source_version}</dd>
    </dl></details>}
    {weather.ranked_days.length > 0 && <details className="audit weather-audit" open><summary>同日型气象距离排名</summary>
      {weather.distance_method && <p>{weather.distance_method.description}</p>}<div className="sample-scroll"><table aria-label="历史日气象距离排名"><thead><tr>
        <th>历史日</th><th>总距离</th><th>气温差分项</th><th>升降温差分项</th><th>降雨差分项</th><th>差异最大时段</th><th>结果</th></tr></thead>
        <tbody>{weather.ranked_days.map(d => <tr key={d.date}><td>{d.date}</td><td title={d.distance}>{reading(d.distance)}</td>
          <td title={d.temperature_level_distance}>{reading(d.temperature_level_distance)}</td><td title={d.temperature_change_distance}>{reading(d.temperature_change_distance)}</td>
          <td title={d.rain_distance}>{reading(d.rain_distance)}</td><td>{d.largest_hour_differences?.map(p=>intervalLabel(p.hour)).join("、") ?? "—"}
            {d.largest_hour_differences?.length === 0 && "逐时一致"}</td><td>{d.selected ? "入选" : "未入选"}</td></tr>)}</tbody></table></div></details>}
    {target?.hours && reference?.hours && <details className="audit weather-audit"><summary>核对入选日与目标日的 24 段天气</summary>
      <label>入选日期 <select value={chosen} onChange={e=>setChosen(e.target.value)}>
        {dates.map(d=><option key={d}>{d}</option>)}</select></label>
      <p>参考资料 {reference.model} · {reference.source_version} · {prettyDateTime(reference.available_at)}（北京）可用 · {reference.availability_basis}</p>
      <div className="sample-scroll"><table aria-label="逐小时天气对照"><thead><tr><th>时段</th><th>目标气温 °C</th><th>参考气温 °C</th>
        <th>目标雨量 mm</th><th>参考雨量 mm</th><th>目标降雨权重占比</th><th>参考降雨权重占比</th></tr></thead>
        <tbody>{target.hours.map(t=>{
          const r=reference.hours!.find(point=>point.hour===t.hour);
          return <tr key={t.hour}><td>{intervalLabel(t.hour)}</td><td>{reading(t.temperature_c)}</td><td>{reading(r?.temperature_c)}</td>
            <td>{reading(t.precipitation_mm)}</td><td>{reading(r?.precipitation_mm)}</td>
            <td>{(Number(t.wet_weight_share)*100).toFixed(1)}%</td><td>{r ? (Number(r.wet_weight_share)*100).toFixed(1)+"%" : "—"}</td></tr>;
        })}</tbody></table></div></details>}
    {weather.excluded_days.length > 0 && <details className="audit weather-audit"><summary>查看无法比较天气的日期（{weather.excluded_days.length}）</summary>
      <dl>{weather.excluded_days.map(d=><div key={d.date}><dt>{d.date}</dt><dd><WeatherGapDetail gap={d} names={weather.weights?.city_names}/></dd></div>)}</dl></details>}
  </section>;
}

function reading(value: string | undefined) {
  return value == null ? "—" : Number(value).toLocaleString("zh-CN", {maximumFractionDigits: 4});
}
