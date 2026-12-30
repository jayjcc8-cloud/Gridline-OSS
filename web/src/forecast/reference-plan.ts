import { clock } from "../shared/api";
import type { ReferenceSegment } from "./forecast-api";

export function segmentAt<T extends ReferenceSegment>(segments: readonly T[] | null | undefined, hour: number) {
  return segments?.find(segment => segment.start_hour <= hour && hour < segment.end_hour);
}

export function referencePlanText(segments: readonly (ReferenceSegment & {gap?: string | null})[]) {
  return segments.map(({start_hour, end_hour, reference_dates, gap}) =>
    `${clock(start_hour)}–${clock(end_hour)} ${reference_dates.join("、") || "无合格参考日"}${gap ? `（${gap}）` : ""}`
  ).join(" / ");
}
