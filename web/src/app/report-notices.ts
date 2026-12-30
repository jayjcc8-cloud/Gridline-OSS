import type { MarketNoticeKind } from "./market-presentation";

// Thin, fact-first conversion for business notices. This module does not fetch,
// render or infer adoption. Missing fields never prove confirmation; configured
// noticeKind is only a default category when a live response lacks the facts.

export type NoticeReason =
  | "trial"
  | "archive-inferred"
  | "unconfirmed"
  | "formal-prerequisite"
  | "preview"
  | "status-missing"
  | "status-unknown"
  | "historical-revision";

export type NoticeTone = "info" | "caution";

export type ReportNotice = {
  readonly key: string;
  readonly reason: NoticeReason;
  readonly text: string;
  readonly tone: NoticeTone;
};

export type SemanticsFields = {
  readonly hainan_semantics_confirmed?: boolean | null;
  readonly unit_status?: string | null;
  readonly interval_status?: string | null;
  readonly availability_status?: string | null;
  readonly semantics_status?: string | null;
  readonly forecast_input?: SemanticsFields | null;
};

export type SemanticsState = "confirmed" | "inferred" | "unconfirmed" | "unknown" | "missing";

export type SemanticsAssessment = {
  readonly state: SemanticsState;
  readonly archiveInferred: boolean;
  /** true only with explicit confirmation facts; null when facts are missing. */
  readonly confirmed: boolean | null;
};

export type BusinessNoticeInput = {
  /** Actual response/input object, or already extracted semantic fields. */
  readonly semantics?: SemanticsFields | null;
  /** Actual draft/adoption/report mode: trial or official. */
  readonly mode?: string | null;
  /** Actual API batch kind (for example preview). */
  readonly batchKind?: string | null;
  /** Actual report_status (for example candidate_preview). */
  readonly reportStatus?: string | null;
  /** True only when the caller verified this is a historical adoption/revision. */
  readonly historical?: boolean;
  /** Static presentation default. Never overrides an explicit negative fact. */
  readonly defaultNoticeKind?: MarketNoticeKind | null;
};

export type DraftNoticeInput = BusinessNoticeInput & {
  /** Raw backend reasons; preserved as facts rather than reworded. */
  readonly trialReasons?: readonly string[] | null;
  readonly confirmationIssues?: readonly string[] | null;
};

type Token = "confirmed" | "inferred" | "unconfirmed" | "unknown" | "missing" | "neutral";

function text(value: string | null | undefined): string {
  return typeof value === "string" ? value.trim() : "";
}

function statusToken(value: string | null | undefined): Token {
  const normalized = text(value).toUpperCase();
  if (!normalized) return "missing";
  if (normalized === "CONFIRMED") return "confirmed";
  if (normalized === "INFERRED" || normalized === "INFERRED_FROM_ARCHIVE") return "inferred";
  if (["NOT_CONFIRMED", "UNCONFIRMED", "PENDING", "PROVISIONAL", "UNVERIFIED"].includes(normalized)) {
    return "unconfirmed";
  }
  return "unknown";
}

function semanticStatusToken(value: string | null | undefined): Token {
  const normalized = text(value).toUpperCase();
  if (!normalized) return "missing";
  if (["APPLIED", "SUPERSEDED"].includes(normalized)) return "neutral";
  return statusToken(normalized);
}

function pick(fields: SemanticsFields | null | undefined,
  nested: SemanticsFields | null | undefined, key: keyof SemanticsFields): string | null {
  const direct = fields?.[key];
  if (direct !== null && direct !== undefined && direct !== "") return direct as string;
  const fromInput = nested?.[key];
  return fromInput !== null && fromInput !== undefined && fromInput !== "" ? fromInput as string : null;
}

/** Pure assessment of actual semantic status fields (never returns confirmed for missing data). */
export function semanticsAssessment(source: SemanticsFields | null | undefined): SemanticsAssessment {
  const nested = source?.forecast_input ?? null;
  const explicit = typeof source?.hainan_semantics_confirmed === "boolean"
    ? source.hainan_semantics_confirmed
    : typeof nested?.hainan_semantics_confirmed === "boolean" ? nested.hainan_semantics_confirmed : null;
  const availabilityRaw = pick(source, nested, "availability_status");
  const unit = statusToken(pick(source, nested, "unit_status"));
  const interval = statusToken(pick(source, nested, "interval_status"));
  const availability = statusToken(availabilityRaw);
  const semanticsStatus = semanticStatusToken(pick(source, nested, "semantics_status"));
  const statuses = [unit, interval, availability];
  const inferred = statuses.includes("inferred") || semanticsStatus === "inferred";
  const unconfirmed = explicit === false || statuses.includes("unconfirmed") || semanticsStatus === "unconfirmed";
  const unknown = statuses.includes("unknown");
  const archiveInferred = text(availabilityRaw).toUpperCase() === "INFERRED_FROM_ARCHIVE" ||
    text(pick(source, nested, "semantics_status")).toUpperCase() === "INFERRED_FROM_ARCHIVE";
  let state: SemanticsState;
  if (inferred) state = "inferred";
  else if (unconfirmed) state = "unconfirmed";
  else if (unknown) state = "unknown";
  else if (explicit === true) state = "confirmed";
  else if (statuses.every(token => token === "confirmed")) state = "confirmed";
  else state = "missing";
  return Object.freeze({
    state,
    archiveInferred,
    confirmed: state === "confirmed" ? true : state === "missing" ? null : false,
  });
}

/** True when a confirmation problem exists beyond availability's archive inference. */
function hasNonArchiveNegative(source: SemanticsFields | null | undefined): boolean {
  const nested = source?.forecast_input ?? null;
  const explicit = typeof source?.hainan_semantics_confirmed === "boolean"
    ? source.hainan_semantics_confirmed
    : typeof nested?.hainan_semantics_confirmed === "boolean" ? nested.hainan_semantics_confirmed : null;
  if (explicit === false) return true;
  const negative = (token: Token) => token === "inferred" || token === "unconfirmed" || token === "unknown";
  if (negative(statusToken(pick(source, nested, "unit_status"))) ||
      negative(statusToken(pick(source, nested, "interval_status")))) return true;
  const availabilityRaw = text(pick(source, nested, "availability_status")).toUpperCase();
  if (availabilityRaw && availabilityRaw !== "INFERRED_FROM_ARCHIVE" && negative(statusToken(availabilityRaw))) return true;
  return negative(semanticStatusToken(pick(source, nested, "semantics_status")));
}

function notice(reason: NoticeReason, textValue: string, tone: NoticeTone, key: string = reason): ReportNotice {
  return Object.freeze({ key, reason, text: textValue, tone });
}

/** Stable de-duplication by reason key and by reason + normalized text. */
export function dedupeNotices(notices: readonly ReportNotice[]): ReportNotice[] {
  const keys = new Set<string>();
  const contents = new Set<string>();
  const result: ReportNotice[] = [];
  for (const item of notices) {
    const content = item.text.trim().replace(/\s+/g, " ");
    if (!item.text.trim() || keys.has(item.key) || contents.has(content)) continue;
    keys.add(item.key);
    contents.add(content);
    result.push(item);
  }
  return result;
}

/**
 * Convert actual fields into notices. Explicit facts override defaults:
 * a configured provisional default produces a missing-status notice only when
 * no status facts were returned, and never survives an explicit confirmation.
 */
export function businessNotices(input: BusinessNoticeInput): ReportNotice[] {
  const result: ReportNotice[] = [];
  const assessment = semanticsAssessment(input.semantics);
  const archiveOnly = assessment.archiveInferred && !hasNonArchiveNegative(input.semantics);
  const mode = text(input.mode);
  if (mode === "trial") {
    result.push(notice("trial", "当前版本为试算版，试算记录不等同于正式采用。", "caution"));
  }
  if (assessment.archiveInferred) {
    result.push(notice("archive-inferred", "资料可用时间或口径按归档资料推定，尚未完成确认。", "caution"));
  }
  const negative = assessment.state === "inferred" || assessment.state === "unconfirmed" ||
    assessment.state === "unknown";
  if (mode === "official" && negative) {
    result.push(notice("formal-prerequisite", "正式采用前提不完整：结算口径尚未全部核定。", "caution"));
  } else if (assessment.state === "inferred" && !archiveOnly) {
    result.push(notice("unconfirmed", "结算口径含推定或未核定项，相关结果仅供核阅或试算。", "caution"));
  } else if (assessment.state === "unconfirmed") {
    result.push(notice("unconfirmed", "结算口径存在未核定项，相关结果仅供核阅或试算。", "caution"));
  } else if (assessment.state === "unknown") {
    result.push(notice("status-unknown", "返回的结算口径状态无法识别，相关结果不能视为正式核定。", "caution"));
  }
  if (assessment.state === "missing" && input.defaultNoticeKind === "provisional") {
    result.push(notice("status-missing", "接口未提供完整结算口径核定状态，相关结果不能视为正式核定。", "info"));
  }
  if (input.reportStatus === "candidate_preview" || text(input.batchKind) === "preview") {
    result.push(notice("preview", "当前为候选模型稿或即时预览稿，尚未形成采用记录。", "info"));
  }
  if (input.historical === true) {
    result.push(notice("historical-revision", "正在查看历史采用或历史结算修订，不代表最新结果。", "info"));
  }
  return dedupeNotices(result);
}

function recordedNotices(values: readonly string[] | null | undefined, reason: "trial" | "formal-prerequisite") {
  const result: ReportNotice[] = [];
  const seen = new Set<string>();
  for (const raw of values ?? []) {
    const message = raw.trim();
    if (!message || seen.has(message)) continue;
    seen.add(message);
    result.push(notice(reason, message, "caution", `${reason}:${message}`));
  }
  return result;
}

/**
 * Draft notices: backend-recorded trial reasons and confirmation issues are the
 * authoritative facts and keep their original wording. Only when the response
 * records none do we derive notices from structured mode/status fields.
 */
export function draftNotices(input: DraftNoticeInput): ReportNotice[] {
  const confirmedIssues = recordedNotices(input.confirmationIssues, "formal-prerequisite");
  const trialReasons = recordedNotices(input.trialReasons, "trial");
  if (confirmedIssues.length || trialReasons.length) {
    const result = dedupeNotices([...confirmedIssues, ...trialReasons]);
    if (input.mode === "trial" && !trialReasons.length) {
      result.push(notice("trial", "当前版本为试算版，试算记录不等同于正式采用。", "caution"));
    }
    return dedupeNotices(result);
  }
  return businessNotices(input);
}

/** Existing algorithm-report state wording, kept separate from trial/adoption state. */
export function algorithmReportStateLabel(input: {
  readonly review: boolean;
  readonly main: boolean;
  readonly status?: string | null;
  readonly hasSettled: boolean;
}): "主方案" | "未采用" | "待实绩" | "实绩不全 · 暂评" | "已评分" {
  if (!input.review) return input.main ? "主方案" : "未采用";
  if (input.status === "incomplete") return "实绩不全 · 暂评";
  if (input.hasSettled) return "已评分";
  return "待实绩";
}
