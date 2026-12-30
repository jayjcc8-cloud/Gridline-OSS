"""The trader's daytime reference override within a shared daily baseline."""

from datetime import date

from pydantic import BaseModel, ConfigDict, Field


class ReferenceSegment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start_hour: int = Field(strict=True, ge=0, lt=24)
    end_hour: int = Field(strict=True, gt=0, le=24)
    reference_dates: list[date] = Field(min_length=1)


def normalize_segments(segments, shared_dates):
    if not isinstance(segments, list) or len(segments) != 3:
        raise ValueError("分段选日需要早段、午间和晚段三段")
    normalized = []
    boundary = 0
    for item in segments:
        segment = ReferenceSegment.model_validate(item)
        if segment.start_hour != boundary or segment.end_hour <= boundary:
            raise ValueError("三个时段须按起止小时连续覆盖 00:00 至 24:00")
        if len(set(segment.reference_dates)) != len(segment.reference_dates):
            raise ValueError("同一时段内的参考日不能重复")
        normalized.append({"start_hour": boundary, "end_hour": segment.end_hour,
                           "reference_dates": sorted((d.isoformat() for d in segment.reference_dates), reverse=True)})
        boundary = segment.end_hour
    if boundary != 24:
        raise ValueError("晚段须结束于 24:00")
    baseline = normalized[0]["reference_dates"]
    if normalized[-1]["reference_dates"] != baseline:
        raise ValueError("早段和晚段须使用同一组共用参考日")
    if shared_dates is not None and sorted((d.isoformat() for d in shared_dates), reverse=True) != baseline:
        raise ValueError("全天共用参考日与早晚选日不一致")
    return normalized


def segment_values(segments, curves, rejected, replacements, scope_issue):
    """Pair missing requested days with distinct qualified substitutes, consistently across hours."""
    substitutes = dict(zip((r["date"] for r in rejected), (d.isoformat() for d in sorted(replacements, reverse=True))))
    frozen = []
    values = []
    reasons = []
    for segment in segments:
        requested = segment["reference_dates"]
        days = [substitutes.get(day, day) for day in requested]
        used = [day for day in days if day in curves]
        start, end = segment["start_hour"], segment["end_hour"]
        gap = scope_issue
        if not gap and len(used) < len(requested):
            gap = f"合格参考日 {len(used)}/{len(requested)}"
        frozen.append({"start_hour": start, "end_hour": end, "reference_dates": used, "gap": gap})
        if gap:
            values.extend([None] * (end - start))
            reasons.append(f"{start:02}:00–{end:02}:00 {gap}")
        else:
            values.extend(format(sum(curves[day][i] for day in used) / len(used), "f") for i in range(start, end))
    return values, scope_issue or "、".join(reasons) or None, frozen


def segment_at(segments, hour):
    if segments:
        for segment in segments:
            if segment["start_hour"] <= hour < segment["end_hour"]:
                return segment
        raise ValueError(f"冻结参考方案缺少 {hour:02d}:00 时段")
    return None


def segment_dates(segments):
    return {day for segment in segments for day in segment["reference_dates"]}


def format_segment_span(segment):
    return f"{segment['start_hour']:02d}:00–{segment['end_hour']:02d}:00"


def format_segment_dates(segments, separator="；"):
    return separator.join(
        f"{format_segment_span(segment)} {'、'.join(segment['reference_dates']) or '无合格日'}"
        + (f"（{segment['gap']}）" if segment.get("gap") else "") for segment in segments
    )
