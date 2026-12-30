import { useEffect, useMemo, useRef, useState } from "react";
import { geoMercator, geoPath } from "d3-geo";
import { useQuery } from "../shared/api";
import type { MapPresentation } from "../app/market-presentation";
import { mapLabelOffset, regionIncluded, regionMapAriaLabel, regionShapeId } from "./profile-model";

type Boundaries = GeoJSON.FeatureCollection<GeoJSON.MultiPolygon|GeoJSON.Polygon,{
  adcode:number; centroid:[number,number]; center:[number,number];
}>;
type Region = {id:string; name:string; value:number};
const width=640, height=460;
const origin={scale:1,x:0,y:0};

function project(data:Boundaries,map:MapPresentation) {
  // DataV uses counterclockwise outer rings. D3 spherical polygons use clockwise rings.
  // Exclusions and region ids come only from the validated static map configuration.
  const features=data.features.filter(f=>regionIncluded(map,f.properties.adcode)).map(f=>{
    const {geometry}=f;
    const polygons=geometry.type==="Polygon"?[geometry.coordinates]:geometry.coordinates;
    return {...f,geometry:{type:"MultiPolygon" as const,
      coordinates:polygons.map(poly=>poly.map(ring=>ring.slice().reverse()))}};
  });
  const projection=geoMercator().fitExtent([[14,14],[width-14,height-14]],{type:"FeatureCollection",features});
  const path=geoPath(projection);
  return features.map(f=>{
    const {adcode,centroid,center}=f.properties;
    const [x,y]=projection(centroid ?? center)!;
    return {id:regionShapeId(map,adcode),d:path(f)!,x,y};
  });
}

function position(scale:number,x:number,y:number){
  const clamp=(v:number,size:number)=>Math.max((1-scale)*size,Math.min(0,v));
  return {scale,x:clamp(x,width),y:clamp(y,height)};
}

type MapCanvasProps = {
  map: MapPresentation; regions:Region[]; active:string; selected:string; select:(id:string)=>void;
  preview:(id:string)=>void; metric:string; share:(value:number)=>string;
};

function MapCanvas({map,regions,active,selected,select,preview,metric,share}:MapCanvasProps) {
  // The boundary address is exactly the configured asset; without a map
  // configuration this component is not mounted and no map URL is requested.
  const {data,error,retry}=useQuery<Boundaries>(map.boundaryFile);
  const shapes=useMemo(()=>data?project(data,map):[],[data,map]);
  const [{scale,x,y},move]=useState(origin);
  const drag=useRef<{x:number;y:number;startX:number;startY:number;moved:boolean}|null>(null);
  const target=shapes.find(s=>s.id===active);
  useEffect(()=>{
    const next=shapes.find(s=>s.id===selected);
    if(next) move(view=>view.scale===1?view:position(view.scale,width/2-next.x*view.scale,height/2-next.y*view.scale));
  },[selected,shapes]);
  function zoom(next:number) {
    const cx=next>scale && target?target.x:(width/2-x)/scale;
    const cy=next>scale && target?target.y:(height/2-y)/scale;
    move(position(next,width/2-next*cx,height/2-next*cy));
  }
  const scores=new Map(regions.map(r=>[r.id,r]));
  return <div className="region-map">
    {error ? <button type="button" onClick={retry}>边界加载失败，重新加载</button> : !data ? <span role="status">正在读取行政区边界…</span> :
      <svg viewBox="0 0 640 460" aria-label={regionMapAriaLabel(map) ?? map.title}
        style={{touchAction:scale>1?"none":"pan-y"}} onPointerLeave={()=>preview("")}
        onPointerDown={e=>{
          drag.current=null;
          if(scale>1 && e.isPrimary) drag.current={x,y,startX:e.clientX,startY:e.clientY,moved:false};
        }}
        onPointerMove={e=>{
          const p=drag.current;
          if(!p || !e.isPrimary || !e.buttons) return;
          const dx=e.clientX-p.startX,dy=e.clientY-p.startY;
          if(!p.moved && Math.hypot(dx,dy)<4) return;
          p.moved=true;
          e.currentTarget.setPointerCapture(e.pointerId);
          const k=width/e.currentTarget.getBoundingClientRect().width;
          move(position(scale,p.x+k*dx,p.y+k*dy));
        }} onPointerUp={()=>{drag.current=null;}} onPointerCancel={()=>{drag.current=null;}}>
        <g transform={`translate(${x} ${y}) scale(${scale})`}>
          {shapes.map(s=>{
            const r=scores.get(s.id);
            if(!r) return <path key={s.id} d={s.d} fill="var(--panel)"/>;
            const intensity=r.value/regions[0].value;
            return <path key={s.id} d={s.d} data-region={s.id} data-name={r.name} role="button" tabIndex={0}
              aria-pressed={s.id===selected} aria-label={r.name+" "+metric+" "+share(r.value)}
              fill={`color-mix(in srgb,var(--strong) ${100*intensity}%,var(--wash))`}
              onPointerEnter={e=>{if(e.pointerType==="mouse" && !e.buttons) preview(s.id);}}
              onFocus={e=>{if(!e.currentTarget.matches(":focus-visible")) return;preview(s.id);if(scale>1) move(position(scale,width/2-s.x*scale,height/2-s.y*scale));}}
              onBlur={()=>preview("")} onClick={()=>{select(s.id);preview("");}}
              onKeyDown={e=>{if(e.key==="Enter" || e.key===" "){e.preventDefault();select(s.id);}}}/>;
          })}
          <path d={target?.d} className="region-outline"/>
          {shapes.map(s=>{
            const r=scores.get(s.id);
            const offset=mapLabelOffset(s.id);
            return r && <text key={s.id} x={s.x+(offset?.[0] ?? 0)/scale} y={s.y+(offset?.[1] ?? 0)/scale} fontSize={17/Math.sqrt(scale)}
              fill={r.value/regions[0].value>.58?"white":"var(--ink)"}>{r.name}</text>;
          })}
        </g>
      </svg>}
    <div className="map-tools">
      <button type="button" aria-label="放大地图" disabled={scale>=3} onClick={()=>zoom(scale+1)}>+</button>
      <button type="button" aria-label="缩小地图" disabled={scale===1} onClick={()=>zoom(scale-1)}>−</button>
      <button type="button" aria-label="复位地图" disabled={scale===1} onClick={()=>move(origin)}>复位</button>
    </div>
  </div>;
}

// A missing map configuration renders nothing: no container, no tools and no
// boundary request. A changed configuration gets a fresh canvas, query and zoom.
export function RegionMap({map,...props}: Omit<MapCanvasProps,"map"> & {map:MapPresentation | null}) {
  if (!map) return null;
  return <MapCanvas key={JSON.stringify(map)} map={map} {...props}/>;
}
