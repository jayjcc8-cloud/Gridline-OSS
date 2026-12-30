// Pure daily-report entry rules: URL intent translation, sidebar targets and
// same-scope preference storage. This module never imports reports/forward,
// never picks an algorithm priority and never fetches data. Catalog selection
// stays in forward/selection.ts; the report containers only consume these
// intents.

export type ReportKind = "forecast" | "review";

/** Normalized algorithm intent handed to the report container. */
export type AlgorithmReportIntent =
  | { readonly kind: "id"; readonly id: string; readonly day: string | null }
  | { readonly kind: "latest"; readonly day: string | null; readonly source: "research" | null };

export type ReportEntry =
  | { readonly mode: "algorithm"; readonly intent: AlgorithmReportIntent }
  | { readonly mode: "trader"; readonly explicit: boolean }
  | { readonly mode: "auto" };

/** A stored report target. Only concrete IDs and trader targets are stored. */
export type ReportPreference =
  | {
    readonly mode: "algorithm";
    readonly id: string;
    readonly day: string | null;
    readonly weatherBasis: string | null;
  }
  | {
    readonly mode: "trader";
    readonly candidate: string;
    readonly adoptionId: string | null;
    readonly version: string | null;
    readonly revision: string | null;
    readonly actualScope: "portfolio" | "file" | null;
    readonly weatherBasis: string | null;
  };

export type ReportPreferenceScope = {
  readonly market: string;
  readonly portfolio: string;
  readonly kind: ReportKind;
};

export type ReportPreferenceStorage = Pick<Storage, "getItem" | "setItem" | "removeItem">;
export type TraderReportPreference = Extract<ReportPreference, {mode: "trader"}>;
export type ReportFieldOptions = {
  /** Resolved only from market-presentation publicWeatherWeight by the caller. */
  readonly weatherAllowed?: boolean;
};

export const WEATHER_BASIS_PARAM = "published_city_consumption";
export const AUTO_ENTRY_PARAM = "auto";

function nonEmpty(value: string | null | undefined): string | null {
  return value !== null && value !== undefined && value !== "" ? value : null;
}

function flag(value: string | null): boolean {
  return nonEmpty(value) !== null;
}

// Only fields with legal meaning in a report URL survive translation. Older
// links carrying unrelated page filters therefore cannot smuggle them into a
// report or into a saved preference.
export function readReportEntry(query: URLSearchParams): ReportEntry {
  const algorithm = nonEmpty(query.get("algorithm"));
  const v4 = nonEmpty(query.get("v4"));
  const day = nonEmpty(query.get("delivery_date"));
  if (algorithm) {
    if (algorithm === "latest") return {mode: "algorithm", intent: {kind: "latest", day, source: null}};
    if (algorithm === "v4-latest") return {mode: "algorithm", intent: {kind: "latest", day, source: "research"}};
    return {mode: "algorithm", intent: {kind: "id", id: algorithm, day}};
  }
  if (v4) {
    // Older names only ever addressed the research family.
    if (v4 === "latest") return {mode: "algorithm", intent: {kind: "latest", day, source: "research"}};
    return {mode: "algorithm", intent: {kind: "id", id: v4, day}};
  }
  const explicitTrader = ["candidate", "adoption_id", "version"].some(key => flag(query.get(key)));
  if (explicitTrader) return {mode: "trader", explicit: true};
  if (!day && query.get("entry") === AUTO_ENTRY_PARAM) return {mode: "auto"};
  return {mode: "trader", explicit: false};
}

/** Whether a report entry needs the scoped algorithm catalog before deciding. */
export function needsAlgorithmCatalog(entry: ReportEntry, preference: ReportPreference | null,
  additionalCatalog: boolean): boolean {
  if (entry.mode === "algorithm") return true;
  if (entry.mode !== "auto") return false;
  if (preference?.mode === "algorithm") return true;
  if (preference === null) return additionalCatalog;
  // A valid trader preference wins over the first-time default without a
  // catalog read. Expiry is decided by the candidate container instead.
  return false;
}

/** First-time default: only an allowed, actually listed source selects an algorithm. */
export function defaultEntryUsesAlgorithm(additionalCatalog: boolean, researchAvailable: boolean): boolean {
  return additionalCatalog && researchAvailable;
}

function copyPresent(target: Record<string, string>, source: URLSearchParams, keys: readonly string[]) {
  for (const key of keys) {
    const value = nonEmpty(source.get(key));
    if (value !== null) target[key] = value;
  }
}

function algorithmParameter(current: URLSearchParams): string | null {
  const algorithm = nonEmpty(current.get("algorithm"));
  if (algorithm) return algorithm;
  const v4 = nonEmpty(current.get("v4"));
  if (!v4) return null;
  return v4 === "latest" ? "v4-latest" : v4;
}

/**
 * Translate a report link or tab switch. Explicit algorithm (including a
 * legacy v4 bookmark) wins; otherwise the trader context (candidate, adoption,
 * version, revision and legal weather) is carried. Unsupported target
 * parameters are dropped.
 */
export function reportFields(kind: ReportKind, current: URLSearchParams,
  options: ReportFieldOptions = {}): Record<string, string> {
  const fields: Record<string, string> = {view: "reports", report: kind};
  const weather = options.weatherAllowed === true && current.get("weather_basis") === WEATHER_BASIS_PARAM
    ? WEATHER_BASIS_PARAM : null;
  const algorithm = algorithmParameter(current);
  if (algorithm) {
    copyPresent(fields, current, ["portfolio", "delivery_date"]);
    if (weather) fields.weather_basis = weather;
    fields.algorithm = algorithm;
    return fields;
  }
  copyPresent(fields, current, ["portfolio", "delivery_date", "candidate", "adoption_id", "version"]);
  if (kind === "review" && current.get("view") === "reports") copyPresent(fields, current, ["revision"]);
  if (kind === "review") copyPresent(fields, current, ["actual_scope"]);
  // T8 owns the full weather request/display unification; this only keeps a
  // known weight parameter when the current market presentation allows it.
  if (weather) fields.weather_basis = weather;
  return fields;
}

/**
 * Sidebar target. A context already present in the URL wins. Without one the
 * same entry=auto flow is used for every market; the report container then
 * resolves the same-scope preference or first-time default.
 */
export function sidebarReportFields(kind: ReportKind, current: URLSearchParams,
  options: ReportFieldOptions = {}): Record<string, string> {
  const scoped = current.get("view") === "reports" ||
    ["candidate", "adoption_id", "version", "delivery_date"].some(key => current.has(key));
  return scoped ? reportFields(kind, current, options) : {view: "reports", report: kind, entry: AUTO_ENTRY_PARAM};
}

export function canonicalAlgorithmFields(input: {
  kind: ReportKind; market: string; portfolio: string; algorithmId: string;
  day?: string | null; weatherBasis?: string | null;
}): Record<string, string> {
  const fields: Record<string, string> = {
    view: "reports", report: input.kind, market: input.market,
    ...(input.portfolio ? {portfolio: input.portfolio} : {}),
    algorithm: input.algorithmId,
  };
  if (input.day) fields.delivery_date = input.day;
  if (input.weatherBasis) fields.weather_basis = input.weatherBasis;
  return fields;
}

export function canonicalTraderFields(input: {
  kind: ReportKind; market: string; portfolio: string; candidate: string; day?: string;
  adoptionId?: string | null; version?: string | null; revision?: string | number | null;
  actualScope?: string | null; weatherBasis?: string | null;
}): Record<string, string> {
  const fields: Record<string, string> = {
    view: "reports", report: input.kind, market: input.market,
    ...(input.portfolio ? {portfolio: input.portfolio} : {}),
    candidate: input.candidate,
  };
  if (input.day) fields.delivery_date = input.day;
  if (input.adoptionId) fields.adoption_id = input.adoptionId;
  else fields.version = input.version || "candidate";
  if (input.kind === "review" && input.revision !== null && input.revision !== undefined && input.revision !== "") {
    fields.revision = String(input.revision);
  }
  if (input.kind === "review" && (input.actualScope === "portfolio" || input.actualScope === "file")) {
    fields.actual_scope = input.actualScope;
  }
  if (input.weatherBasis) fields.weather_basis = input.weatherBasis;
  return fields;
}

/** Page-level context preserved by fixed trader URLs, not report identity. */
export function traderReportContext(current: URLSearchParams): Record<string, string> {
  const fields: Record<string, string> = {};
  copyPresent(fields, current, ["reference_date", "user", "hour"]);
  return fields;
}

export function searchString(fields: Record<string, string>): string {
  const params = new URLSearchParams(fields).toString();
  return params ? "?" + params : "";
}

// ---- Same-scope preference storage ----------------------------------------

export function reportPreferenceKey(market: string, portfolio: string, kind: ReportKind): string {
  return "workbench.nav." + JSON.stringify([market, portfolio, `report.${kind}`]);
}

export function traderPreferenceKey(market: string, portfolio: string, kind: ReportKind): string {
  return "workbench.nav." + JSON.stringify([market, portfolio, `trader.${kind}`]);
}

/** The kind-agnostic key written by older releases, read only as a fallback. */
export function legacyTraderPreferenceKey(market: string, portfolio: string): string {
  return "workbench.nav." + JSON.stringify([market, portfolio, "trader"]);
}

export function parseReportPreference(value: string | null | undefined): ReportPreference | null {
  if (!value) return null;
  const params = new URLSearchParams(value.startsWith("?") ? value.slice(1) : value);
  const algorithm = nonEmpty(params.get("algorithm"));
  if (algorithm) {
    // Preferences always hold a concrete version; aliases are resolved first.
    if (algorithm === "latest" || algorithm === "v4-latest") return null;
    return Object.freeze({
      mode: "algorithm", id: algorithm, day: nonEmpty(params.get("delivery_date")),
      weatherBasis: params.get("weather_basis") === WEATHER_BASIS_PARAM ? WEATHER_BASIS_PARAM : null,
    });
  }
  const candidate = nonEmpty(params.get("candidate"));
  if (!candidate) return null;
  const scope = params.get("actual_scope");
  return Object.freeze({
    mode: "trader",
    candidate,
    adoptionId: nonEmpty(params.get("adoption_id")),
    version: nonEmpty(params.get("version")),
    revision: nonEmpty(params.get("revision")),
    actualScope: scope === "portfolio" || scope === "file" ? scope : null,
    weatherBasis: params.get("weather_basis") === WEATHER_BASIS_PARAM ? WEATHER_BASIS_PARAM : null,
  });
}

export function loadReportPreference(storage: ReportPreferenceStorage, scope: ReportPreferenceScope) {
  let raw: string | null = null;
  try { raw = storage.getItem(reportPreferenceKey(scope.market, scope.portfolio, scope.kind)); } catch { return {raw: null, preference: null}; }
  return {raw, preference: parseReportPreference(raw)};
}

/** Save only a successfully located report. Returns the normalized target. */
export function storeReportPreference(storage: ReportPreferenceStorage, scope: ReportPreferenceScope,
  canonicalSearch: string): ReportPreference | null {
  const preference = parseReportPreference(canonicalSearch);
  if (!preference) return null;
  const value = canonicalSearch.startsWith("?") ? canonicalSearch : "?" + canonicalSearch;
  try {
    storage.setItem(reportPreferenceKey(scope.market, scope.portfolio, scope.kind), value);
    if (preference.mode === "trader") {
      storage.setItem(traderPreferenceKey(scope.market, scope.portfolio, scope.kind), value);
      storage.setItem(legacyTraderPreferenceKey(scope.market, scope.portfolio), value);
    }
  } catch { /* Without storage the URL remains the source of truth. */ }
  return preference;
}

/** Remove one report kind's preference only; other kinds and trader links stay. */
export function clearReportPreference(storage: ReportPreferenceStorage, scope: ReportPreferenceScope) {
  try { storage.removeItem(reportPreferenceKey(scope.market, scope.portfolio, scope.kind)); } catch { /* no storage */ }
}

/** Trader target for the explicit "交易员" switch, preferring the same kind. */
export function loadTraderPreference(storage: ReportPreferenceStorage, scope: ReportPreferenceScope): string | null {
  try {
    const own = storage.getItem(traderPreferenceKey(scope.market, scope.portfolio, scope.kind));
    if (own) return own;
    return storage.getItem(legacyTraderPreferenceKey(scope.market, scope.portfolio));
  } catch { return null; }
}
