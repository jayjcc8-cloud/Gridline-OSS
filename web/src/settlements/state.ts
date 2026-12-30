// Pure settlement navigation and original-source state. No DOM, storage or network.

export const settlementView = "settlements";

export type CatalogRevision = {
  revision: number;
  snapshot_id: string;
  available_at: string | null;
  date_to: string;
  available_for_reports: boolean;
  available_for_monitor: boolean;
  availability_basis?: string | null;
  date_from?: string | null;
  row_count?: number | null;
  source_count?: number | null;
  unit?: string | null;
  unit_status?: string | null;
  semantics_status?: string | null;
  interval_semantics?: string | null;
  time_zone_status?: string | null;
};

export type SettlementCatalog = {
  revisions: CatalogRevision[];
  latest_date: string | null;
};

export type SettlementMode = "standard" | "raw-only" | "unset" | "invalid-revision";

export type SettlementState = {
  readonly date: string | null;
  readonly invalidDate: string | null;
  readonly revision: number | null;
  readonly invalidRevision: string | null;
  readonly revisionPresent: boolean;
  readonly hour: number;
  readonly user: string | null;
  readonly source: string | null;
  readonly sourceRow: number | null;
  readonly mode: SettlementMode;
};

export type SettlementPatch = Record<string, string>;

export function isCalendarDay(value: string): boolean {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value);
  if (!match) return false;
  const year = Number(match[1]), month = Number(match[2]), day = Number(match[3]);
  if (year < 1 || month < 1 || month > 12 || day < 1) return false;
  const leap = year % 4 === 0 && (year % 100 !== 0 || year % 400 === 0);
  const days = [31, leap ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][month - 1];
  return day <= days;
}

function present(value: string | null | undefined): string | null {
  return value !== null && value !== undefined && value !== "" ? value : null;
}

function positiveInteger(value: string): number | null {
  if (!/^[1-9]\d*$/.test(value)) return null;
  const number = Number(value);
  return Number.isSafeInteger(number) ? number : null;
}

export function parseSettlementState(input: URLSearchParams | string): SettlementState {
  const params = typeof input === "string" ? new URLSearchParams(input.startsWith("?") ? input.slice(1) : input) : input;
  const rawDate = present(params.get("date"));
  const date = rawDate !== null && isCalendarDay(rawDate) ? rawDate : null;
  const invalidDate = rawDate !== null && date === null ? rawDate : null;

  const rawRevision = present(params.get("revision"));
  const revisionPresent = rawRevision !== null;
  const revision = rawRevision === null ? null : positiveInteger(rawRevision);
  const invalidRevision = revisionPresent && revision === null ? rawRevision : null;
  const source = present(params.get("source"));

  const rawHour = params.get("hour");
  const parsedHour = rawHour !== null && /^\d{1,2}$/.test(rawHour) ? Number(rawHour) : NaN;
  const hour = Number.isInteger(parsedHour) && parsedHour >= 0 && parsedHour <= 23 ? parsedHour : 0;
  const user = present(params.get("user"));

  const rawRow = params.get("source_row");
  const row = rawRow !== null && /^[1-9]\d*$/.test(rawRow) ? Number(rawRow) : null;
  const sourceRow = source !== null && row !== null && Number.isSafeInteger(row) && row >= 2 ? row : null;

  const mode: SettlementMode = revisionPresent
    ? revision !== null ? "standard" : "invalid-revision"
    : source !== null ? "raw-only" : "unset";
  return Object.freeze({ date, invalidDate, revision, invalidRevision, revisionPresent, hour, user, source, sourceRow, mode });
}

export function latestCatalogRevision(catalog: SettlementCatalog | null | undefined): CatalogRevision | null {
  if (!catalog) return null;
  let latest: CatalogRevision | null = null;
  for (const item of catalog.revisions) {
    if (Number.isSafeInteger(item.revision) && item.revision > 0 && (!latest || item.revision > latest.revision)) latest = item;
  }
  return latest;
}

export type StandardResolution =
  | { kind: "raw-only" }
  | { kind: "invalid-revision"; value: string }
  | { kind: "invalid-date"; value: string }
  | { kind: "empty-catalog" }
  | { kind: "missing-date" }
  | { kind: "missing-revision"; revision: number }
  | { kind: "ready"; date: string; revision: number; active: CatalogRevision };

export function resolveStandard(state: SettlementState, catalog: SettlementCatalog | null | undefined): StandardResolution {
  if (state.mode === "raw-only") return { kind: "raw-only" };
  if (state.mode === "invalid-revision" && state.invalidRevision !== null) {
    return { kind: "invalid-revision", value: state.invalidRevision };
  }
  if (state.invalidDate !== null) return { kind: "invalid-date", value: state.invalidDate };
  if (!catalog) return { kind: "empty-catalog" };

  const date = state.date ?? (catalog.latest_date && isCalendarDay(catalog.latest_date) ? catalog.latest_date : null);
  if (state.revision !== null) {
    const active = catalog.revisions.find(item => item.revision === state.revision);
    if (!active) return { kind: "missing-revision", revision: state.revision };
    if (date === null) return { kind: "missing-date" };
    return { kind: "ready", date, revision: state.revision, active };
  }
  const latest = latestCatalogRevision(catalog);
  if (!latest) return { kind: "empty-catalog" };
  if (date === null) return { kind: "missing-date" };
  return { kind: "ready", date, revision: latest.revision, active: latest };
}

export function defaultStandardPatch(state: SettlementState, catalog: SettlementCatalog | null | undefined): SettlementPatch | null {
  if (!catalog || state.mode === "raw-only" || state.mode === "invalid-revision" || state.invalidDate !== null) return null;
  const date = state.date ?? (catalog.latest_date && isCalendarDay(catalog.latest_date) ? catalog.latest_date : null);
  if (!date) return null;
  const revision = state.revision ?? latestCatalogRevision(catalog)?.revision;
  if (revision === undefined) return null;
  return { date, revision: String(revision), hour: String(state.hour) };
}

export type RawSourceFacts = { sha256: string };
export type RawArchiveFacts<S extends RawSourceFacts = RawSourceFacts> = {
  date?: string | null;
  effective_source?: string | null;
  sources: readonly S[];
};

export type RawArchiveResolution<S extends RawSourceFacts = RawSourceFacts> = {
  pinned: boolean;
  conflict: boolean;
  requested: S | null;
  effective: S | null;
  effectiveSourceId: string | null;
  selected: S | null;
};

export function resolveRawArchive<S extends RawSourceFacts>(
  state: SettlementState,
  data: RawArchiveFacts<S> | null | undefined,
): RawArchiveResolution<S> {
  const sources = data?.sources ?? [];
  const pinned = state.revision !== null && state.date !== null;
  const requested = state.source ? sources.find(item => item.sha256 === state.source) ?? null : null;
  const recordedEffective = present(data?.effective_source);
  const effective = pinned && recordedEffective ? sources.find(item => item.sha256 === recordedEffective) ?? null : null;
  const conflict = !!(pinned && data && state.source && state.source !== recordedEffective);
  let selected: S | null = null;
  if (data) {
    if (state.revision !== null) {
      selected = pinned && !conflict ? effective : null;
    } else {
      selected = requested ?? (!state.source && sources.length === 1 ? sources[0] : null);
    }
  }
  return { pinned, conflict, requested, effective, effectiveSourceId: recordedEffective, selected };
}

export function patchForDateChange(state: SettlementState, nextDate: string): SettlementPatch {
  if (!isCalendarDay(nextDate)) return {};
  if (state.date === nextDate) return { view: settlementView };
  return { view: settlementView, date: nextDate, source: "", source_row: "", user: "", hour: "" };
}

export type RawArchiveMonths = {
  months?: Readonly<Record<string, { dates?: { ranges?: readonly (readonly [string, string])[] } }>>;
};

export function monthTargetDate(archive: RawArchiveMonths | null | undefined, month: string): string | null {
  const ranges = archive?.months?.[month]?.dates?.ranges;
  const target = ranges?.at(-1)?.[1];
  return target && isCalendarDay(target) ? target : null;
}

export function patchForMonthChange(state: SettlementState, archive: RawArchiveMonths | null | undefined, month: string): SettlementPatch {
  const target = monthTargetDate(archive, month);
  return target ? patchForDateChange(state, target) : {};
}

export function patchForRevisionChoice(_state: SettlementState, choice: string): SettlementPatch {
  const revision = positiveInteger(choice);
  if (revision === null) return {};
  return { view: settlementView, revision: String(revision), source: "", source_row: "" };
}

export function patchForHourChoice(_state: SettlementState, hour: number): SettlementPatch {
  if (!Number.isInteger(hour) || hour < 0 || hour > 23) return {};
  return { view: settlementView, hour: String(hour) };
}

export function patchForUserChoice(state: SettlementState, user: string): SettlementPatch {
  const code = user.trim();
  if (!code) return {};
  return { view: settlementView, user: code, ...(state.user !== code && { source_row: "" }) };
}

export function patchForClearSourceRow(state: SettlementState): SettlementPatch {
  return { view: settlementView, ...(state.sourceRow !== null && { source_row: "" }) };
}

export function patchForRawFileChoice(_state: SettlementState, source: string): SettlementPatch {
  if (!source) return {};
  return { view: settlementView, revision: "", source, source_row: "" };
}

export function patchForRawOnly(_state: SettlementState): SettlementPatch {
  return { view: settlementView, revision: "" };
}

export function patchForEffectiveRaw(_state: SettlementState, source: string): SettlementPatch {
  if (!source) return {};
  return { view: settlementView, source, source_row: "" };
}

export type SettlementAction =
  | { type: "date"; date: string }
  | { type: "month"; month: string; archive: RawArchiveMonths | null | undefined }
  | { type: "revision"; revision: string }
  | { type: "hour"; hour: number }
  | { type: "user"; user: string }
  | { type: "clear-source-row" }
  | { type: "raw-file"; source: string }
  | { type: "raw-only" }
  | { type: "effective-raw"; source: string };

export type SettlementUpdate = (action: SettlementAction) => void;

export function withRawIntent(state: SettlementState, rawIntent: boolean): SettlementState {
  if (!rawIntent || state.mode !== "unset") return state;
  return Object.freeze({ ...state, mode: "raw-only" as const });
}

export function rawIntentAfterAction(current: boolean, state: SettlementState, action: SettlementAction): boolean {
  if (action.type === "raw-only" || action.type === "raw-file") return true;
  if (action.type === "revision" || action.type === "effective-raw") return false;
  if (action.type === "date" || action.type === "month") return state.mode === "raw-only";
  if (state.mode === "raw-only") return true;
  if (state.mode === "unset") return current;
  return false;
}

export function patchForAction(state: SettlementState, action: SettlementAction): SettlementPatch {
  switch (action.type) {
    case "date": return patchForDateChange(state, action.date);
    case "month": return patchForMonthChange(state, action.archive, action.month);
    case "revision": return patchForRevisionChoice(state, action.revision);
    case "hour": return patchForHourChoice(state, action.hour);
    case "user": return patchForUserChoice(state, action.user);
    case "clear-source-row": return patchForClearSourceRow(state);
    case "raw-file": return patchForRawFileChoice(state, action.source);
    case "raw-only": return patchForRawOnly(state);
    case "effective-raw": return patchForEffectiveRaw(state, action.source);
  }
}

export type OriginalExtensionPlan =
  | { kind: "none"; dedicated: false; strategy: "none" }
  | { kind: "generic-cells"; dedicated: false; strategy: "interval-sources" }
  | { kind: "file-versions"; dedicated: true; strategy: "market-archive" };

export function originalExtensionPlan(extension: string | null | undefined): OriginalExtensionPlan {
  if (extension === "file-versions-and-meters") {
    return { kind: "file-versions", dedicated: true, strategy: "market-archive" };
  }
  if (extension === "cells-and-rebuilds") {
    return { kind: "generic-cells", dedicated: false, strategy: "interval-sources" };
  }
  return { kind: "none", dedicated: false, strategy: "none" };
}

export function settlementCatalogUrl(market: string): string {
  return "/api/catalog?" + new URLSearchParams({ market });
}

export function settlementDayUrl(market: string, date: string, revision: number): string {
  return "/api/day?" + new URLSearchParams({ market, date, revision: String(revision) });
}

export function settlementIntervalUrl(market: string, date: string, revision: number, hour: number, userCode?: string): string {
  return "/api/interval?" + new URLSearchParams({
    market, date, revision: String(revision), hour: String(hour),
    ...(userCode ? { user_code: userCode } : {}),
  });
}

export function marketArchiveCatalogUrl(market: string, state: SettlementState): string {
  const params = new URLSearchParams();
  if (state.date) {
    params.set("date", state.date);
    if (state.revision !== null) params.set("revision", String(state.revision));
  }
  const query = params.toString();
  return `/api/markets/${encodeURIComponent(market)}/settlements` + (query ? "?" + query : "");
}

export type RawReadingsRequest = {
  date: string;
  q?: string;
  userCode?: string;
  sourceRow?: number;
  offset: number;
  limit: number;
};

export function rawReadingsUrl(market: string, sha256: string, request: RawReadingsRequest): string {
  const params = new URLSearchParams({ date: request.date });
  if (request.userCode) params.set("user_code", request.userCode);
  else if (request.q) params.set("q", request.q);
  if (request.sourceRow !== undefined && request.sourceRow >= 2) params.set("source_row", String(request.sourceRow));
  params.set("offset", String(request.offset));
  params.set("limit", String(request.limit));
  return `/api/markets/${encodeURIComponent(market)}/settlements/${encodeURIComponent(sha256)}/readings?${params}`;
}
