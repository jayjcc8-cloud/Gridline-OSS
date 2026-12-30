// Unified Batch / Method / Metrics model for the two forward-validation shapes:
// the ordinary response (full general validation rows) and catalog=true (compact
// rows plus optional research rows). Pure: no URL, storage, DOM or network access,
// inputs are never mutated, and metrics are never recomputed or borrowed across
// methods. This is the only module that recognises `v4.*`, the legacy
// `weekend_state` / research method aliases, the main research scheme and batch
// labels.

export const RESEARCH_PREFIX = "v4.";
export const MAIN_METHOD_KEY = "v4.weekend_state";
export const REPORT_MAIN_METHOD = "weekend_state";

export type BatchSource = "general" | "research";
export type BatchKind = "daily" | "manual" | "prior" | "advance" | "day_ahead" | "preview";
export type MetricStatus = "none" | "pending" | "incomplete" | "scored";

export type RawValidation = {
  through?: string | null;
  total?: string | number | null;
  common?: number | null;
  covered?: number | null;
  roster?: number | null;
  status?: string | null;
  wape?: string | number | null;
  user_wape?: string | number | null;
};

export type RawScore = {
  wape?: string | number | null;
  gross?: string | number | null;
  saved?: string | number | null;
  over?: number[];
  added?: number[];
  resolved?: number[];
  worst?: { start: number; wape: string } | null;
  worst_hour?: { hour: number; error_mwh: string } | null;
};

export type RawBatchRow = {
  day?: string | null;
  kind?: string | null;
  primary?: boolean | null;
  lead?: number | null;
  cutoff?: string | null;
  frozen_at?: string | null;
  algorithm_ids?: Record<string, string | null | undefined> | null;
  research_id?: string | null;
  source?: string | null;
  validation?: RawValidation | null;
  // General validation metrics only exist on the ordinary response rows.
  status?: string | null;
  through?: string | null;
  common?: number | null;
  roster?: number | null;
  covered?: number | null;
  totals?: Record<string, string | number | null | undefined> | null;
  scores?: Record<string, RawScore | null | undefined> | null;
  coverage?: Record<string, number | null | undefined> | null;
  report_methods?: readonly string[] | null;
  input_revision?: number | null;
  gap?: number | null;
  branch?: string | null;
  reason?: string | null;
  excluded?: Record<string, number> | null;
  fallbacks?: Record<string, number> | null;
  zeroed?: number | null;
  month_absent?: number | null;
  issues?: Record<string, number> | null;
  revision?: number | null;
  revisions?: number | null;
  methods?: Record<string, string | null | undefined> | null;
  period?: string | null;
  roster_rule?: string | null;
  ml_version?: string | null;
  ml_frozen_at?: string | null;
  manual_dates?: unknown;
  pool_dates?: unknown;
  reference_dates?: unknown;
  ml_zero?: { applied?: number | null; fallback?: string | null } | null;
};

export type RawSummaryRow = {
  lead?: number | null;
  gap?: string | null;
  period?: string | null;
  branch?: string | null;
  method?: string | null;
  days?: number | null;
  status?: string | null;
  methods?: readonly string[] | null;
  roster_rule?: string | null;
  ml_version?: string | null;
  wape?: string | number | null;
  gross?: string | number | null;
  saved?: string | number | null;
  over?: number | null;
  added?: number | null;
  resolved?: number | null;
  [key: string]: unknown;
};

export type RawBatchResponse = {
  names?: Record<string, string> | null;
  rows?: readonly RawBatchRow[] | null;
  checked_at?: string | null;
  days?: number | null;
  scored?: number | null;
  partial?: number | null;
  notes?: readonly string[] | null;
  missing?: readonly string[] | null;
  summary?: readonly RawSummaryRow[] | null;
};

export type CatalogScope = { readonly market: string; readonly portfolio: string };

export type Metrics = {
  readonly status: MetricStatus;
  readonly predictedMwh: string | null;
  readonly comparableUsers: number | null;
  readonly scoredUsers: number | null;
  readonly rosterUsers: number | null;
  readonly portfolioWape: string | null;
  readonly userWape: string | null;
};

export type Method = {
  /** Method key inside its own source: general `workbench` never equals `v4.workbench`. */
  readonly key: string;
  readonly name: string;
  readonly algorithmId: string;
  readonly family: BatchSource;
  /** Source-recommended method (research main scheme, or general report method). */
  readonly recommended: boolean;
  /** Whether the method is offered as a selectable method in the picker. */
  readonly selectable: boolean;
  /** The research main scheme (`v4.weekend_state`), a display role only. */
  readonly mainScheme: boolean;
  /** Other real algorithm ID for the same batch (old pool draft / general workbench). */
  readonly alternateId: string | null;
  readonly metrics: Metrics;
};

export type Batch = {
  /** Stable key: scope, source, day, kind, cutoff, frozen_at and sorted method IDs. */
  readonly key: string;
  readonly market: string;
  readonly portfolio: string;
  readonly source: BatchSource;
  readonly day: string;
  readonly kind: BatchKind;
  readonly lead: number | null;
  readonly cutoff: string | null;
  readonly frozenAt: string | null;
  readonly label: string;
  /** The source's own recommendation flag (`primary` in the response). */
  readonly primary: boolean;
  /** Research preview draft (即时试算), never an adoption record. */
  readonly instant: boolean;
  /** Only general daily primary batches qualify as the validation main batch. */
  readonly validationPrimary: boolean;
  readonly hasMainScheme: boolean;
  /** Real old pool report ID for a general batch; always null for research batches. */
  readonly researchId: string | null;
  readonly methods: readonly Method[];
};

export type NormalizedCatalog = {
  readonly scope: CatalogScope;
  readonly names: Readonly<Record<string, string>>;
  readonly batches: readonly Batch[];
};

export type BatchLabelFacts = {
  source?: string | null;
  kind: string;
  primary?: boolean | null;
  lead?: number | null;
};

// Keys produced by the main research scheme in older snapshots. `workbench` on a
// research row is the research workbench, never the general one.
const RESEARCH_ALIASES: Readonly<Record<string, string>> = Object.freeze({
  weekend_state: "v4.weekend_state",
  layered: "v4.layered",
  layered_no_state: "v4.layered_no_state",
  priority: "v4.priority",
  priority_site_g: "v4.priority_site_g",
});

// Original `version()` order inside one batch, followed by other entries in
// interface order.
const METHOD_ORDER: readonly string[] = Object.freeze([
  "v4.weekend_state",
  "v4.layered",
  "workbench",
  "pool",
  "similar",
]);

const EMPTY_METRICS: Metrics = Object.freeze({
  status: "none",
  predictedMwh: null,
  comparableUsers: null,
  scoredUsers: null,
  rosterUsers: null,
  portfolioWape: null,
  userWape: null,
});

function text(value: unknown): string | null {
  if (value === null || value === undefined) return null;
  if (typeof value === "string") return value;
  if (typeof value === "number" && Number.isFinite(value)) return String(value);
  return null;
}

// Empty strings in metric fields are missing values, never a scored zero.
// Numeric zeros (0 or "0") stay explicit strings.
function metricText(value: unknown): string | null {
  if (typeof value === "string" && value.trim().length === 0) return null;
  return text(value);
}

function count(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function nonEmpty(value: unknown): string | null {
  return typeof value === "string" && value.length > 0 ? value : null;
}

function hasEntry(value: object | null | undefined, key: string): boolean {
  return value != null && typeof value === "object" && Object.hasOwn(value, key);
}

export function isResearchSource(source: string | null | undefined): boolean {
  return source === "v4" || source === "research";
}

/** Map a method key from any snapshot to its source-local canonical key. */
export function canonicalMethodKey(key: string, researchRow = false): string {
  if (key.startsWith(RESEARCH_PREFIX)) return key;
  if (Object.hasOwn(RESEARCH_ALIASES, key)) return RESEARCH_ALIASES[key];
  if (researchRow && key === "workbench") return "v4.workbench";
  return key;
}

export function batchLabel(batch: BatchLabelFacts): string {
  if (isResearchSource(batch.source)) {
    if (batch.kind === "preview") return "即时试算";
    if (batch.kind === "day_ahead") return "日前留样";
    return batch.primary ? "最新留样" : "更早留样";
  }
  if (batch.kind === "advance") return "提前 " + (batch.lead ?? "") + " 天";
  if (batch.kind === "daily") return batch.primary ? "当日主批" : "当日早批";
  return batch.kind === "manual" ? "人工配对" : "定版前";
}

function generalMetrics(row: RawBatchRow, lookup: string): Metrics {
  if (!hasEntry(row.totals ?? null, lookup) && !hasEntry(row.scores ?? null, lookup) && !hasEntry(row.coverage ?? null, lookup)) {
    return EMPTY_METRICS;
  }
  const score = row.scores?.[lookup] ?? null;
  const rowStatus = text(row.status);
  const scoreWape = metricText(score?.wape);
  let status: MetricStatus;
  if (rowStatus === "incomplete") status = "incomplete";
  else if (rowStatus === "scored") status = "scored";
  else if (scoreWape !== null) status = "scored";
  else status = "pending";
  return Object.freeze({
    status,
    predictedMwh: metricText(row.totals?.[lookup]),
    comparableUsers: count(row.common),
    scoredUsers: count(row.covered),
    rosterUsers: count(row.roster),
    portfolioWape: scoreWape,
    // The general response has no per-customer WAPE; `gross` is absolute error
    // in MWh and must never be reported as a rate.
    userWape: null,
  });
}

function researchMetrics(row: RawBatchRow, key: string, researchRow: boolean): Metrics {
  // Only a research row's own v4.weekend_state may use its validation block.
  if (!researchRow || key !== MAIN_METHOD_KEY) return EMPTY_METRICS;
  const v = row.validation;
  if (!v || typeof v !== "object") return EMPTY_METRICS;
  const raw = text(v.status);
  let status: MetricStatus;
  if (raw === "scored") status = "scored";
  else if (raw === "incomplete") status = "incomplete";
  else if (raw === "pending") status = "pending";
  else status = metricText(v.wape) !== null || metricText(v.user_wape) !== null ? "scored" : "pending";
  return Object.freeze({
    status,
    predictedMwh: metricText(v.total),
    comparableUsers: count(v.common),
    scoredUsers: count(v.covered),
    rosterUsers: count(v.roster),
    portfolioWape: metricText(v.wape),
    userWape: metricText(v.user_wape),
  });
}

function baseBatchKey(scope: CatalogScope, tag: "forward" | "v4", day: string, kind: string,
  cutoff: string | null, frozenAt: string | null, methodIds: readonly string[]): string {
  return JSON.stringify([scope.market, scope.portfolio, tag, day, kind, cutoff, frozenAt, [...methodIds].sort()]);
}

type NormalizedRow = { batch: Batch; tiebreak: string };

function normalizeRow(row: RawBatchRow, scope: CatalogScope, names: Record<string, string>): NormalizedRow {
  const rawIds = row.algorithm_ids && typeof row.algorithm_ids === "object" ? Object.entries(row.algorithm_ids) : [];
  const rawKeys = rawIds.map(([key]) => key);
  const explicitTag = isResearchSource(row.source);
  const research = explicitTag || (row.source == null && rawKeys.some(key =>
    key.startsWith(RESEARCH_PREFIX) || Object.hasOwn(RESEARCH_ALIASES, key))
    && !rawKeys.includes("workbench") && !rawKeys.includes("similar"));
  const tag = research ? "v4" : "forward";

  type Draft = {
    rawKey: string;
    key: string;
    algorithmId: string;
    family: BatchSource;
    index: number;
  };
  const drafts: Draft[] = [];
  const seen = new Set<string>();
  for (const [rawKey, rawId] of rawIds) {
    if (typeof rawId !== "string" || rawId.length === 0) continue;
    const key = canonicalMethodKey(rawKey, explicitTag);
    if (seen.has(key)) continue;
    seen.add(key);
    drafts.push({
      rawKey,
      key,
      algorithmId: rawId,
      family: key.startsWith(RESEARCH_PREFIX) ? "research" : "general",
      index: drafts.length,
    });
  }

  const researchId = research ? null : nonEmpty(row.research_id);
  const generalWorkbench = drafts.find(d => d.family === "general" && d.key === "workbench") ?? null;
  const reportMethods = Array.isArray(row.report_methods) ? row.report_methods : null;

  const methods: Method[] = drafts.map(draft => {
    const {rawKey, key, algorithmId, family} = draft;
    const selectable = !(family === "general" && key === "pool" && generalWorkbench !== null);
    let recommended: boolean;
    if (family === "research") recommended = key === MAIN_METHOD_KEY;
    else if (reportMethods && reportMethods.length > 0) recommended = reportMethods.includes(rawKey) || reportMethods.includes(key);
    else recommended = selectable;
    let alternateId: string | null = null;
    if (family === "general" && key === "workbench") alternateId = researchId;
    else if (family === "general" && key === "pool" && generalWorkbench) alternateId = generalWorkbench.algorithmId;
    const metrics = family === "research" ? researchMetrics(row, key, research) : generalMetrics(row, rawKey);
    return Object.freeze({
      key,
      name: names[key] ?? names[rawKey] ?? key,
      algorithmId,
      family,
      recommended,
      selectable,
      mainScheme: family === "research" && key === MAIN_METHOD_KEY,
      alternateId,
      metrics,
    });
  });

  methods.sort((a, b) => {
    const ai = METHOD_ORDER.indexOf(a.key);
    const bi = METHOD_ORDER.indexOf(b.key);
    const ar = ai >= 0 ? ai : METHOD_ORDER.length + drafts.find(d => d.key === a.key)!.index;
    const br = bi >= 0 ? bi : METHOD_ORDER.length + drafts.find(d => d.key === b.key)!.index;
    return ar - br;
  });

  const frozenMethods = Object.freeze(methods);
  const day = text(row.day) ?? "";
  const kind = (text(row.kind) ?? "") as BatchKind;
  const lead = count(row.lead);
  const cutoff = text(row.cutoff);
  const frozenAt = text(row.frozen_at);
  const primary = row.primary === true;
  const baseKey = baseBatchKey(scope, tag, day, kind, cutoff, frozenAt, frozenMethods.map(m => m.algorithmId));
  const source: BatchSource = research ? "research" : "general";
  const hasMainScheme = frozenMethods.some(m => m.mainScheme);
  const batch: Batch = Object.freeze({
    key: baseKey,
    market: scope.market,
    portfolio: scope.portfolio,
    source,
    day,
    kind,
    lead,
    cutoff,
    frozenAt,
    label: batchLabel({source: tag, kind, primary, lead}),
    primary,
    instant: kind === "preview",
    validationPrimary: source === "general" && kind === "daily" && primary,
    hasMainScheme,
    researchId,
    methods: frozenMethods,
  });
  // Disambiguates only rows that share the whole key tuple. Sorting on this
  // stable fingerprint keeps the `#2`, `#3` suffixes attached to the same row
  // even if the server returns those rows in a different order.
  const tiebreak = JSON.stringify([
    source, day, kind, lead, cutoff, frozenAt, primary, batch.instant, batch.validationPrimary,
    hasMainScheme, researchId, batch.label,
    frozenMethods.map(m => [m.key, m.name, m.algorithmId, m.family, m.recommended, m.selectable,
      m.mainScheme, m.alternateId, m.metrics.status, m.metrics.predictedMwh, m.metrics.comparableUsers,
      m.metrics.scoredUsers, m.metrics.rosterUsers, m.metrics.portfolioWape, m.metrics.userWape]),
  ]);
  return {batch, tiebreak};
}

type NormalizedEntry = { batch: Batch; tiebreak: string; raw: RawBatchRow };

function normalizeResponse(response: RawBatchResponse | null | undefined, scope: CatalogScope): {
  names: Record<string, string>;
  entries: NormalizedEntry[];
} {
  const rawNames = response?.names && typeof response.names === "object" ? response.names : {};
  const names: Record<string, string> = {};
  for (const [key, value] of Object.entries(rawNames)) {
    if (typeof value === "string") names[key] = value;
  }
  const rows = Array.isArray(response?.rows) ? response!.rows! : [];
  const normalized = rows
    .filter((row): row is RawBatchRow => row != null && typeof row === "object")
    .map(row => {
      const {batch, tiebreak} = normalizeRow(row, scope, names);
      return {batch, tiebreak, raw: row};
    });
  const groups = new Map<string, number[]>();
  normalized.forEach(({batch}, index) => {
    const group = groups.get(batch.key);
    if (group) group.push(index);
    else groups.set(batch.key, [index]);
  });
  const batches: Batch[] = normalized.map(({batch}) => batch);
  for (const [baseKey, indices] of groups) {
    if (indices.length < 2) continue;
    const ordered = [...indices].sort((a, b) =>
      (normalized[a].tiebreak < normalized[b].tiebreak ? -1 : normalized[a].tiebreak > normalized[b].tiebreak ? 1 : 0)
      || a - b);
    ordered.forEach((index, rank) => {
      if (rank > 0) batches[index] = Object.freeze({...batches[index], key: baseKey + "#" + (rank + 1)});
    });
  }
  return {names, entries: normalized.map((entry, index) => ({...entry, batch: batches[index]}))};
}

export function normalizeCatalog(response: RawBatchResponse | null | undefined, scope: CatalogScope): NormalizedCatalog {
  const {names, entries} = normalizeResponse(response, scope);
  return Object.freeze({
    scope: Object.freeze({market: scope.market, portfolio: scope.portfolio}),
    names: Object.freeze(names),
    batches: Object.freeze(entries.map(entry => entry.batch)),
  });
}

/** The batch's default method in the original `version()` priority order. */
export function defaultMethod(batch: Batch, preferred?: string | null): Method | null {
  if (preferred) {
    const match = findMethod(batch, preferred);
    if (match) return match;
  }
  return batch.methods[0] ?? null;
}

/** Find a method in one batch by method key or legacy report alias (never by ID). */
export function findMethod(batch: Batch, key: string | null | undefined): Method | null {
  if (!key) return null;
  const research = batch.source === "research";
  const canonical = canonicalMethodKey(key, research);
  return batch.methods.find(m => m.key === key)
    ?? batch.methods.find(m => m.key === canonical)
    ?? null;
}

/** Whether a report body belongs to the research main scheme (display role only). */
export function isMainSchemeReport(report: {method?: string | null; source?: string | null}): boolean {
  return report.method === REPORT_MAIN_METHOD
    && (report.source == null || report.source === "v4" || report.source === "research");
}

/**
 * Old-draft cross-link for a fetched report. General workbench points at the
 * real old pool `research_id`; the general pool report points back at general
 * workbench. Research workbench never cross-links into the general workbench.
 */
export function alternateMethodId(batch: Batch, report: {method?: string | null; source?: string | null}): string | null {
  if (isResearchSource(report.source)) return null;
  const method = report.method ?? null;
  if (!method || method === REPORT_MAIN_METHOD || method.startsWith(RESEARCH_PREFIX)) return null;
  if (method === "pool") {
    const pool = batch.methods.find(m => m.family === "general" && m.key === "pool");
    if (pool) return pool.alternateId;
    // Compact catalog rows omit pool and carry its real ID only as research_id;
    // opening that old pool draft still links back to general workbench.
    const workbench = batch.methods.find(m => m.family === "general" && m.key === "workbench");
    return workbench?.algorithmId ?? null;
  }
  const entry = batch.methods.find(m => m.family === "general" && m.key === method);
  return entry?.alternateId ?? null;
}

// ---------------------------------------------------------------------------
// Forward-validation data layer (T4).
//
// The ordinary list response is the only source for general validation rows,
// scores, coverage, details and the independent summary. The catalog response
// is an optional second request; it contributes research-source rows only and
// never replaces or duplicates a general row. Everything below is pure and
// operates on response snapshots without touching URL, storage, DOM or network.

export const VALIDATION_POLL_MS = 60_000;
export const VALIDATION_PATH = "/api/operations/forward-validation";

export type ValidationSourceKey = "ordinary" | "catalog";
export type ValidationOrigin = "ordinary" | "catalog";
export type ValidationSourceStatus = "loading" | "ok" | "stale" | "error" | "skipped";

export type ValidationRequest = {
  readonly url: string;
  readonly pollMs: number;
};

export type ValidationRequestPlan = {
  readonly ordinary: ValidationRequest;
  readonly catalog: ValidationRequest | null;
};

export type CatalogCapability = {
  readonly additionalAlgorithmCatalog: "none" | "from-directory";
};

/**
 * Research data is requested only when a portfolio is selected and its static
 * presentation allows a directory-backed algorithm catalog. Planning the
 * request never claims that the catalog actually contains research rows.
 */
export function additionalCatalogRequested(scope: CatalogScope, presentation: CatalogCapability): boolean {
  return typeof scope.portfolio === "string" && scope.portfolio.length > 0
    && presentation.additionalAlgorithmCatalog === "from-directory";
}

/**
 * One ordinary request per refresh cycle, plus at most one catalog request for
 * an enabled portfolio. Both reuse the caller's normal polling interval.
 */
export function validationRequestPlan(
  scope: CatalogScope,
  additionalCatalog: boolean,
  basePath: string = VALIDATION_PATH,
): ValidationRequestPlan {
  const portfolio = typeof scope.portfolio === "string" ? scope.portfolio : "";
  const ordinary = Object.freeze({
    url: basePath + "?" + new URLSearchParams({market: scope.market, portfolio}),
    pollMs: VALIDATION_POLL_MS,
  });
  if (!additionalCatalog || portfolio.length === 0) {
    return Object.freeze({ordinary, catalog: null});
  }
  const catalog = Object.freeze({
    url: basePath + "?" + new URLSearchParams({market: scope.market, portfolio, catalog: "true"}),
    pollMs: VALIDATION_POLL_MS,
  });
  return Object.freeze({ordinary, catalog});
}

export type ValidationSourceInput =
  | { readonly status: "loading" }
  | { readonly status: "ok"; readonly response: RawBatchResponse }
  | { readonly status: "stale"; readonly response: RawBatchResponse; readonly error?: string | null }
  | { readonly status: "error"; readonly error?: string | null }
  | { readonly status: "skipped" };

export type ValidationQuerySnapshot = {
  readonly data?: RawBatchResponse | null;
  readonly error?: string | null;
};

/**
 * Translate a query snapshot into the source input consumed by mergeValidation.
 * A failed refresh with retained data stays readable but stale.
 */
export function validationSourceInput(query: ValidationQuerySnapshot, requested: boolean = true): ValidationSourceInput {
  if (!requested) return {status: "skipped"};
  if (query.data != null) {
    return query.error
      ? {status: "stale", response: query.data, error: query.error}
      : {status: "ok", response: query.data};
  }
  if (query.error) return {status: "error", error: query.error};
  return {status: "loading"};
}

export type ValidationSourceState = {
  readonly status: ValidationSourceStatus;
  readonly requested: boolean;
  /** A response is available to render (fresh or stale). */
  readonly readable: boolean;
  /** The response is fresh with no refresh error. */
  readonly fresh: boolean;
  readonly error: string | null;
};

export type ValidationMethod = {
  readonly method: Method;
  readonly origin: ValidationOrigin;
  readonly batchKey: string;
  readonly metrics: Metrics;
  /** Actuals-through of this method's own validation block, if any. */
  readonly through: string | null;
};

export type ValidationBatch = {
  readonly key: string;
  readonly origin: ValidationOrigin;
  readonly batch: Batch;
  /** The untouched original response row, including every general detail field. */
  readonly raw: RawBatchRow;
  readonly methods: readonly ValidationMethod[];
};

export type ValidationSummary = {
  readonly checkedAt: string | null;
  readonly days: number | null;
  readonly scored: number | null;
  readonly partial: number | null;
  readonly notes: readonly string[];
  readonly missing: readonly string[];
  /** Untouched `summary` entries from the ordinary response only. */
  readonly rows: readonly RawSummaryRow[];
};

export type MergedValidation = {
  readonly scope: CatalogScope;
  readonly names: Readonly<Record<string, string>>;
  /** All ordinary rows first (full payloads), then catalog-only research rows. */
  readonly batches: readonly ValidationBatch[];
  readonly ordinaryBatches: readonly ValidationBatch[];
  readonly researchBatches: readonly ValidationBatch[];
  readonly summary: ValidationSummary;
  readonly sources: {
    readonly ordinary: ValidationSourceState;
    readonly catalog: ValidationSourceState;
  };
  /** Requested sources without any readable response (loading or failed). */
  readonly unreadable: readonly ValidationSourceKey[];
  /** Sources whose latest read or refresh failed (error or stale). */
  readonly failed: readonly ValidationSourceKey[];
  /** Requested sources still waiting for their first response. */
  readonly pending: readonly ValidationSourceKey[];
  /** True only when the ordinary response is fresh and any requested catalog is fresh. */
  readonly complete: boolean;
};

export type MergeValidationInput = {
  readonly scope: CatalogScope;
  readonly ordinary: ValidationSourceInput;
  readonly catalog: ValidationSourceInput;
};

function sourceState(input: ValidationSourceInput): ValidationSourceState {
  const requested = input.status !== "skipped";
  const readable = input.status === "ok" || input.status === "stale";
  const error = "error" in input && typeof input.error === "string" && input.error.length > 0 ? input.error : null;
  return Object.freeze({
    status: input.status,
    requested,
    readable,
    fresh: input.status === "ok",
    error,
  });
}

function sourceResponse(input: ValidationSourceInput): RawBatchResponse | null {
  return input.status === "ok" || input.status === "stale" ? input.response : null;
}

function stringList(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((item): item is string => typeof item === "string") : [];
}

function methodThrough(raw: RawBatchRow, method: Method, batchSource: BatchSource): string | null {
  if (batchSource === "research") {
    // The validation block belongs to the row's own main scheme only.
    if (method.key !== MAIN_METHOD_KEY) return null;
    const validation = raw.validation;
    return validation && typeof validation === "object" ? metricText(validation.through) : null;
  }
  return metricText(raw.through);
}

function validationBatch(entry: NormalizedEntry, origin: ValidationOrigin): ValidationBatch {
  const {batch, raw} = entry;
  const methods: ValidationMethod[] = batch.methods.map(method => Object.freeze({
    method,
    origin,
    batchKey: batch.key,
    metrics: method.metrics,
    through: methodThrough(raw, method, batch.source),
  }));
  return Object.freeze({
    key: batch.key,
    origin,
    batch,
    raw,
    methods: Object.freeze(methods),
  });
}

function validationSummary(response: RawBatchResponse | null): ValidationSummary {
  const data = response ?? {};
  const rows = Array.isArray(data.summary)
    ? data.summary.filter((row): row is RawSummaryRow => row != null && typeof row === "object")
    : [];
  return Object.freeze({
    checkedAt: text(data.checked_at),
    days: count(data.days),
    scored: count(data.scored),
    partial: count(data.partial),
    notes: Object.freeze(stringList(data.notes)),
    missing: Object.freeze(stringList(data.missing)),
    rows: Object.freeze(rows),
  });
}

/**
 * Merge the ordinary validation response with the optional catalog response.
 * Every ordinary row is retained in order. From the catalog, only research
 * rows not already present are appended; compact general copies and catalog-
 * only general rows are ignored. A single unreadable side never becomes a
 * complete result, while the other side's readable content stays available.
 */
export function mergeValidation(input: MergeValidationInput): MergedValidation {
  const {scope, ordinary: ordinaryInput, catalog: catalogInput} = input;
  const ordinaryState = sourceState(ordinaryInput);
  const catalogState = sourceState(catalogInput);
  const ordinaryResponse = sourceResponse(ordinaryInput);
  const catalogResponse = sourceResponse(catalogInput);
  const ordinaryNormalized = normalizeResponse(ordinaryResponse, scope);
  const catalogNormalized = normalizeResponse(catalogResponse, scope);

  const ordinaryBatches = Object.freeze(ordinaryNormalized.entries.map(entry => validationBatch(entry, "ordinary")));
  const seen = new Set(ordinaryBatches.map(entry => entry.key));
  const research: ValidationBatch[] = [];
  for (const entry of catalogNormalized.entries) {
    if (entry.batch.source !== "research" || seen.has(entry.batch.key)) continue;
    seen.add(entry.batch.key);
    research.push(validationBatch(entry, "catalog"));
  }
  const researchBatches = Object.freeze(research);
  const batches = Object.freeze([...ordinaryBatches, ...researchBatches]);
  // Ordinary names win for shared general keys; catalog names add research keys.
  const names = Object.freeze({...catalogNormalized.names, ...ordinaryNormalized.names});
  const summary = validationSummary(ordinaryResponse);
  const sources = Object.freeze({ordinary: ordinaryState, catalog: catalogState});

  const unreadable: ValidationSourceKey[] = [];
  const failed: ValidationSourceKey[] = [];
  const pending: ValidationSourceKey[] = [];
  for (const key of ["ordinary", "catalog"] as const) {
    const state = sources[key];
    if (state.requested && !state.readable) unreadable.push(key);
    if (state.status === "error" || state.status === "stale") failed.push(key);
    if (state.status === "loading") pending.push(key);
  }

  return Object.freeze({
    scope: Object.freeze({market: scope.market, portfolio: scope.portfolio}),
    names,
    batches,
    ordinaryBatches,
    researchBatches,
    summary,
    sources,
    unreadable: Object.freeze(unreadable),
    failed: Object.freeze(failed),
    pending: Object.freeze(pending),
    complete: ordinaryState.fresh && (catalogState.status === "ok" || catalogState.status === "skipped"),
  });
}
