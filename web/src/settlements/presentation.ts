// Interpret only fields supplied by the settlement APIs. Missing evidence is never promoted to confirmed.

export type EvidenceState = "confirmed" | "inferred" | "unconfirmed" | "missing" | "unknown";

export type DayStatusKind = "observed" | "partial" | "no_data" | "unknown";
export type DayStatusView = {
  kind: DayStatusKind;
  label: string;
  complete: boolean;
  hasObservedSubtotal: boolean;
  description: string;
};

export function dayStatus(status: unknown): DayStatusView {
  if (status === "observed") return {
    kind: "observed", label: "完整实绩", complete: true, hasObservedSubtotal: true,
    description: "所选修订当日的到件记录均已完整观测，展示标准化日汇总。",
  };
  if (status === "partial") return {
    kind: "partial", label: "部分到件", complete: false, hasObservedSubtotal: true,
    description: "部分到件：只展示有效观测小计，缺失户段不按 0 补齐，也不视为完整日实绩。",
  };
  if (status === "no_data") return {
    kind: "no_data", label: "无到件", complete: false, hasObservedSubtotal: false,
    description: "该修订当日尚无到件记录，不显示为 0 电量。",
  };
  return {
    kind: "unknown", label: "到件状态待核", complete: false, hasObservedSubtotal: false,
    description: "接口缺少可识别的到件状态，不推断为完整实绩，也不显示完整日合计。",
  };
}

function usable(value: unknown): boolean {
  if (typeof value === "string") return value.trim() !== "" && Number.isFinite(Number(value));
  return typeof value === "number" && Number.isFinite(value);
}

export type DayMetric = {
  key: "energy" | "users" | "complete";
  label: string;
  value: unknown;
};

export function dayMetrics(data: unknown): DayMetric[] {
  if (!data || typeof data !== "object") return [];
  const record = data as Record<string, unknown>;
  const status = dayStatus(record.status).kind;
  if (status !== "observed" && status !== "partial") return [];
  const observed = usable(record.observed_mwh) ? record.observed_mwh
    : status === "observed" && usable(record.total_mwh) ? record.total_mwh : null;
  return [
    {
      key: "energy",
      label: status === "observed" ? "标准化日电量（完整实绩）" : "有效观测小计（非完整日合计）",
      value: observed,
    },
    { key: "users", label: "到件用户", value: record.users ?? null },
    { key: "complete", label: "24 段完整户", value: record.valid_users ?? null },
  ];
}

export function statusEvidence(status: unknown): { state: EvidenceState; label: string } {
  if (typeof status !== "string" || status.trim() === "") return { state: "missing", label: "状态未提供" };
  const normalized = status.trim().toUpperCase();
  if (normalized === "CONFIRMED") return { state: "confirmed", label: "已核定" };
  if (normalized === "INFERRED") return { state: "inferred", label: "推定（未核定）" };
  if (normalized === "NOT_CONFIRMED" || normalized === "UNCONFIRMED" || normalized === "PENDING") {
    return { state: "unconfirmed", label: "未核定" };
  }
  return { state: "unknown", label: "状态未识别，不能视为已核定" };
}

export type UnitPresentation = {
  value: string | null;
  text: string;
  state: EvidenceState;
  confirmed: boolean;
};

export function unitPresentation(unit: unknown, unitStatus: unknown): UnitPresentation {
  const value = typeof unit === "string" && unit.trim() !== "" ? unit.trim() : null;
  const evidence = statusEvidence(unitStatus);
  if (value === null) {
    return { value: null, text: "单位缺失", state: "missing", confirmed: false };
  }
  const suffix: Record<EvidenceState, string> = {
    confirmed: "已核定",
    inferred: "推定，未核定",
    unconfirmed: "未核定",
    missing: "核定状态未提供",
    unknown: "状态未识别，不能视为已核定",
  };
  return {
    value,
    text: `${value}（${suffix[evidence.state]}）`,
    state: evidence.state,
    confirmed: evidence.state === "confirmed",
  };
}

export type SemanticsFact = {
  key: "scope" | "unit" | "interval" | "timezone" | "availability" | "version";
  label: string;
  value: string;
  state: EvidenceState | "provided";
};

export type SemanticsPresentation = {
  confirmed: boolean;
  overall: { state: EvidenceState; label: string };
  unit: UnitPresentation;
  facts: readonly SemanticsFact[];
  statement: string | null;
};

function text(value: unknown): string | null {
  return typeof value === "string" && value.trim() !== "" ? value.trim() : null;
}

export function semanticsPresentation(input: unknown): SemanticsPresentation {
  const data = input && typeof input === "object" ? input as Record<string, unknown> : {};
  const unit = unitPresentation(data.unit, data.unit_status);

  const intervalValue = text(data.interval_semantics);
  const intervalStatus = statusEvidence(data.interval_status);
  const intervalState: EvidenceState = intervalValue === null ? "missing" : intervalStatus.state;
  const intervalText = (intervalValue ?? "时段定义缺失") + " · " + intervalStatus.label;

  const displayTimezone = text(data.display_timezone);
  const sourceTimezoneStatus = statusEvidence(data.source_timezone_status);
  const timezoneState: EvidenceState = displayTimezone === null ? "missing" : sourceTimezoneStatus.state;
  const timezoneText = (displayTimezone ?? "展示时区缺失") + " · 源时区：" + sourceTimezoneStatus.label;

  const rawAvailability = text(data.availability_status);
  let availabilityState: EvidenceState = "missing";
  let availabilityText = "状态未提供";
  if (rawAvailability === "CONFIRMED") {
    availabilityState = "confirmed";
    availabilityText = "已核定";
  } else if (rawAvailability === "INFERRED_FROM_ARCHIVE" || rawAvailability === "INFERRED") {
    availabilityState = "inferred";
    availabilityText = "按归档推定（未核定）";
  } else if (rawAvailability === "NOT_CONFIRMED" || rawAvailability === "UNCONFIRMED") {
    availabilityState = "unconfirmed";
    availabilityText = "未核定";
  } else if (rawAvailability !== null) {
    availabilityState = "unknown";
    availabilityText = `${rawAvailability}（状态未识别）`;
  }

  const version = text(data.semantics_version);
  const semanticsStatus = text(data.semantics_status);
  const facts: SemanticsFact[] = [
    { key: "scope", label: "计量范围", value: text(data.meter_scope) ?? "缺失", state: "provided" },
    { key: "unit", label: "单位", value: unit.text, state: unit.state },
    { key: "interval", label: "时段定义", value: intervalText, state: intervalState },
    { key: "timezone", label: "展示时区与源时区", value: timezoneText, state: timezoneState },
    { key: "availability", label: "到件可用性口径", value: availabilityText, state: availabilityState },
    {
      key: "version", label: "口径版本与应用状态",
      value: `${version ?? "版本缺失"} · 应用状态 ${semanticsStatus ?? "未提供"}`,
      state: "provided",
    },
  ];

  const evidenceStates = [unit.state, intervalState, timezoneState, availabilityState];
  let overall: SemanticsPresentation["overall"];
  if (evidenceStates.some(state => state === "inferred")) {
    overall = { state: "inferred", label: "口径含推定字段（未核定）" };
  } else if (evidenceStates.some(state => state === "missing")) {
    overall = { state: "missing", label: "接口未提供完整核定状态（不能视为已核定）" };
  } else if (evidenceStates.some(state => state === "unconfirmed" || state === "unknown")) {
    overall = { state: "unconfirmed", label: "存在未核定字段（未全部核定）" };
  } else {
    overall = { state: "confirmed", label: "口径字段均已核定" };
  }
  return {
    confirmed: overall.state === "confirmed",
    overall,
    unit,
    facts,
    statement: text(data.semantics_statement),
  };
}

export type CatalogAvailability = { time: string; basis: string; coverage: string };

export function catalogAvailability(input: unknown): CatalogAvailability {
  const data = input && typeof input === "object" ? input as Record<string, unknown> : {};
  const time = text(data.available_at) ?? "未提供";
  const basis = text(data.availability_basis) ?? "接口未提供";
  const from = text(data.date_from), to = text(data.date_to);
  const coverage = from && to ? `${from} 至 ${to}` : to ?? from ?? "未提供";
  return { time, basis, coverage };
}
