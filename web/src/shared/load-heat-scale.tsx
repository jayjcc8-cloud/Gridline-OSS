import { mwh, type Value } from "./api";
import "./load-heat-scale.css";

// The same swatches color both cells and the legend. Dark endpoints need light text.
const bands = [
  {backgroundColor:"#087557", color:"#fff"}, {backgroundColor:"#54ad6d", color:"#14241b"},
  {backgroundColor:"#a3d477", color:"#14241b"}, {backgroundColor:"#dce992", color:"#14241b"},
  {backgroundColor:"#ffe367", color:"#27200d"}, {backgroundColor:"#ffbc52", color:"#27200d"},
  {backgroundColor:"#f58b40", color:"#27200d"}, {backgroundColor:"#df5537", color:"#21120e"},
  {backgroundColor:"#a72237", color:"#fff"},
];
const centerBand = (bands.length - 1) / 2;
type Scale = { low:number; high:number; center:number; centerLabel:string };

export function loadHeatScale(days: {values:Value[]}[]): Scale | null {
  const values = days.flatMap(day => day.values.filter(v => v !== null).map(Number)).sort((a,b) => a-b);
  if (!values.length) return null;
  const low = values[0], high = values[values.length-1];
  const median = (values[Math.floor((values.length-1)/2)] + values[Math.floor(values.length/2)]) / 2;
  if (median > low && median < high) return {low, high, center:median, centerLabel:"中位"};
  return {low, high, center:(low+high)/2, centerLabel:"中点"};
}

export function loadHeatColor(value: Value, scale: Scale | null) {
  if (value === null || !scale) return undefined;
  const n = Number(value), {low, center, high} = scale;
  if (low === high) return bands[n === 0 ? 0 : centerBand];
  const offset = n < center ? (n-center)/(center-low) : (n-center)/(high-center);
  return bands[Math.round(centerBand * (1+offset))];
}

export function LoadHeatLegend({scale, corrections=false}: {scale:Scale|null; corrections?:boolean}) {
  return <div className="load-heat-legend" role="group" aria-label="结算电量色阶">
    <div className="load-heat-key"><span>结算电量 · MWh</span>
      <span><i className="heat-missing"/> 缺失</span>{corrections && <span>◆ 已修正</span>}</div>
    {!scale ? <span>无有效读数</span> : scale.low === scale.high
      ? <span><i style={loadHeatColor(String(scale.low),scale)}/> 全部有效时段 {mwh(scale.low)}</span>
      : <div className="load-heat-ramp">
          <div aria-hidden="true">{bands.map(style => <i key={style.backgroundColor} style={style}/>)}</div>
          <div><span>低 {mwh(scale.low)}</span><span>{scale.centerLabel} {mwh(scale.center)}</span><span>高 {mwh(scale.high)}</span></div>
        </div>}
  </div>;
}
