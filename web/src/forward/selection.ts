// Pure selection over a normalized catalog. Inputs are the normalized catalog and
// an explicit intent; outputs are the chosen batch, method, exact algorithm ID and
// the reason. Selection never depends on market names or codes: the scope is only
// part of batch identity. It never fetches, writes, or invents a fallback batch on
// error.

import {
  canonicalMethodKey,
  defaultMethod,
  type Batch,
  type BatchSource,
  type Method,
  type NormalizedCatalog,
} from "./catalog.ts";

export type SelectionStatus =
  | "ok"
  | "empty-catalog"
  | "day-empty"
  | "version-missing"
  | "source-missing"
  | "id-conflict"
  | "batch-missing";

export type SelectionReasonCode =
  | "exact-id"
  | "exact-research-id"
  | "latest-research-main-primary"
  | "latest-general-primary"
  | "latest-research-primary"
  | "latest-first-readable"
  | "same-day-main-primary"
  | "same-day-method-batch"
  | "same-day-recommended-method"
  | "same-day-recommended"
  | "same-day-first-readable"
  | "manual-batch"
  | "empty-catalog"
  | "day-empty"
  | "version-missing"
  | "source-missing"
  | "id-conflict"
  | "batch-missing";

export type SelectionReason = {
  readonly code: SelectionReasonCode;
  readonly text: string;
  /** True when a requested method was absent and another method of the same batch was chosen. */
  readonly methodFallback: boolean;
};

export type Selection = {
  readonly status: SelectionStatus;
  readonly batch: Batch | null;
  readonly method: Method | null;
  /** Exact algorithm ID used for the report body, notes and export links. */
  readonly algorithmId: string | null;
  /** ID highlighted in the method picker (general workbench when the old pool draft is open). */
  readonly highlightId: string | null;
  readonly reason: SelectionReason;
};

export type SelectionIntent =
  | { readonly kind: "id"; readonly id: string; readonly day?: string | null }
  | { readonly kind: "latest"; readonly day?: string | null; readonly source?: BatchSource | null }
  | { readonly kind: "day"; readonly day: string; readonly source?: BatchSource | null; readonly method?: string | null }
  | { readonly kind: "batch"; readonly batchKey: string; readonly method?: string | null };

type FailureStatus = Exclude<SelectionStatus, "ok">;

function failed(status: FailureStatus, text: string): Selection {
  return Object.freeze({
    status,
    batch: null,
    method: null,
    algorithmId: null,
    highlightId: null,
    reason: Object.freeze({code: status, text, methodFallback: false}),
  });
}

function chosen(batch: Batch, method: Method, code: SelectionReasonCode, text: string,
  options: {algorithmId?: string; highlightId?: string | null; methodFallback?: boolean} = {}): Selection {
  // A non-selectable old pool method stays the exact report ID while the picker
  // highlights its real general workbench entry.
  const defaultHighlight = method.selectable ? method.algorithmId : (method.alternateId ?? method.algorithmId);
  return Object.freeze({
    status: "ok",
    batch,
    method,
    algorithmId: options.algorithmId ?? method.algorithmId,
    highlightId: options.highlightId === undefined ? defaultHighlight : options.highlightId,
    reason: Object.freeze({code, text, methodFallback: options.methodFallback === true}),
  });
}

function readable(batch: Batch): boolean {
  return batch.methods.length > 0;
}

// Match a preferred method inside one batch. Method keys are source-local:
// general `workbench` never matches research `v4.workbench`; only legacy
// unprefixed research aliases (weekend_state, layered, ...) are resolved.
function matchPreferred(batch: Batch, wanted: string): Method | null {
  const direct = batch.methods.find(m => m.key === wanted);
  if (direct) return direct;
  const alias = canonicalMethodKey(wanted, false);
  return alias === wanted ? null : batch.methods.find(m => m.key === alias) ?? null;
}

function sourceName(source: BatchSource): string {
  return source === "research" ? "研究留样" : "通用留样";
}

function recommendedFirst(batches: readonly Batch[]): Batch[] {
  return [...batches.filter(b => b.primary), ...batches.filter(b => !b.primary)];
}

function selectById(catalog: NormalizedCatalog, id: string, day: string | null): Selection {
  if (catalog.batches.length === 0) return failed("empty-catalog", "本盘尚无可用的算法留样。");
  if (!id) return failed("version-missing", "未指定算法版本。");

  type Match = {batch: Batch; method: Method | null; algorithmId: string; highlightId: string | null; code: SelectionReasonCode};
  const matches: Match[] = [];
  for (const batch of catalog.batches) {
    let methodMatches = batch.methods.filter(m => m.algorithmId === id);
    const researchMatch = batch.researchId === id;
    const workbench = batch.methods.find(m => m.family === "general" && m.key === "workbench") ?? null;
    const poolMethod = batch.methods.find(m => m.family === "general" && m.key === "pool") ?? null;
    if (researchMatch) {
      // The old pool report ID and the general pool method are one logical report.
      methodMatches = methodMatches.filter(m => m !== poolMethod);
      matches.push({
        batch,
        method: workbench ?? poolMethod ?? null,
        algorithmId: id,
        highlightId: workbench?.algorithmId ?? poolMethod?.algorithmId ?? null,
        code: "exact-research-id",
      });
    }
    for (const method of methodMatches) {
      matches.push({
        batch,
        method,
        algorithmId: id,
        highlightId: method.selectable ? method.algorithmId : (method.alternateId ?? method.algorithmId),
        code: "exact-id",
      });
    }
  }

  if (matches.length === 0 || (matches.length === 1 && day && matches[0].batch.day !== day)) {
    return failed("version-missing", day
      ? `交付日 ${day} 没有算法版本 ${id}，或该版本不属于当前市场和业务盘。`
      : `当前目录没有算法版本 ${id}，或该版本不属于当前市场和业务盘。`);
  }
  if (matches.length > 1) {
    return failed("id-conflict", `算法 ID ${id} 对应 ${matches.length} 个批次或方法，无法确定要打开的版本。`);
  }
  const match = matches[0];
  const fromPool = match.code === "exact-research-id";
  const text = fromPool ? "按旧 pool 稿的真实算法 ID 打开对应批次。" : "按指定算法 ID 打开。";
  if (!match.method) {
    return Object.freeze({
      status: "ok",
      batch: match.batch,
      method: null,
      algorithmId: match.algorithmId,
      highlightId: match.highlightId,
      reason: Object.freeze({code: match.code, text, methodFallback: false}),
    });
  }
  return chosen(match.batch, match.method, match.code, text, {
    algorithmId: match.algorithmId,
    highlightId: match.highlightId,
  });
}

function selectLatest(catalog: NormalizedCatalog, day: string | null, source: BatchSource | null): Selection {
  const readableBatches = catalog.batches.filter(readable);
  if (catalog.batches.length === 0 || readableBatches.length === 0) {
    return failed("empty-catalog", "本盘尚无可用的算法留样。");
  }
  let pool = readableBatches;
  if (day) {
    pool = pool.filter(b => b.day === day);
    if (pool.length === 0) return failed("day-empty", `交付日 ${day} 没有算法留样。`);
  }
  if (source) {
    pool = pool.filter(b => b.source === source);
    if (pool.length === 0) {
      return failed("source-missing", `${sourceName(source)}${day ? `在交付日 ${day} ` : "在当前目录"}没有留样。`);
    }
  }
  const tiers: {code: SelectionReasonCode; text: string; match: (b: Batch) => boolean}[] = [
    {code: "latest-research-main-primary", text: "选择含主方案的研究推荐批。",
      match: b => b.source === "research" && b.primary && b.hasMainScheme},
    {code: "latest-general-primary", text: "选择通用推荐批。",
      match: b => b.source === "general" && b.primary},
    {code: "latest-research-primary", text: "选择其他研究推荐批。",
      match: b => b.source === "research" && b.primary},
  ];
  for (const tier of tiers) {
    const batch = pool.find(tier.match);
    if (batch) return chosen(batch, defaultMethod(batch)!, tier.code, tier.text);
  }
  return chosen(pool[0], defaultMethod(pool[0])!, "latest-first-readable", "选择目录首个可读批。");
}

function recommendedMethodWithin(pool: readonly Batch[]): {batch: Batch; method: Method} | null {
  for (const batch of recommendedFirst(pool)) {
    const method = batch.methods.find(m => m.recommended && m.selectable);
    if (method) return {batch, method};
  }
  return null;
}

function selectDay(catalog: NormalizedCatalog, day: string, source: BatchSource | null, preferred: string | null): Selection {
  const readableBatches = catalog.batches.filter(readable);
  if (catalog.batches.length === 0 || readableBatches.length === 0) {
    return failed("empty-catalog", "本盘尚无可用的算法留样。");
  }
  const dayReadable = readableBatches.filter(b => b.day === day);
  if (dayReadable.length === 0) return failed("day-empty", `交付日 ${day} 没有算法留样。`);
  let pool = dayReadable;
  if (source) {
    pool = dayReadable.filter(b => b.source === source);
    if (pool.length === 0) {
      return failed("source-missing", `${sourceName(source)}在交付日 ${day} 没有批次。`);
    }
  }
  const wanted = preferred ? canonicalMethodKey(preferred, false) : null;
  const fallbackText = (method: Method) => `当日没有 ${wanted}，回退到 ${method.name}。`;

  const mainRecommended = pool.find(b => b.source === "research" && b.primary && b.hasMainScheme) ?? null;
  if (mainRecommended) {
    if (wanted) {
      const exact = matchPreferred(mainRecommended, wanted);
      if (exact) return chosen(mainRecommended, exact, "same-day-main-primary", "选择含主方案的推荐批并保持当前方法。");
      const others = recommendedFirst(pool.filter(b => b !== mainRecommended && matchPreferred(b, wanted) !== null));
      if (others.length > 0) {
        const target = others[0];
        return chosen(target, matchPreferred(target, wanted)!, "same-day-method-batch", `同日另一批保留当前方法 ${wanted}。`);
      }
    }
    const method = defaultMethod(mainRecommended)!;
    return chosen(mainRecommended, method, "same-day-main-primary",
      wanted ? fallbackText(method) : "选择含主方案的推荐批。",
      {methodFallback: wanted !== null && method.key !== wanted});
  }

  if (wanted) {
    const containing = recommendedFirst(pool.filter(b => matchPreferred(b, wanted) !== null));
    if (containing.length > 0) {
      const target = containing[0];
      return chosen(target, matchPreferred(target, wanted)!, "same-day-method-batch", `选择同日含当前方法 ${wanted} 的批次。`);
    }
    const recommended = recommendedMethodWithin(pool);
    if (recommended) {
      return chosen(recommended.batch, recommended.method, "same-day-recommended-method",
        `当日没有 ${wanted}，回退到同来源推荐方法 ${recommended.method.name}。`, {methodFallback: true});
    }
  }

  const firstRecommended = pool.find(b => b.primary);
  if (firstRecommended) {
    const method = defaultMethod(firstRecommended)!;
    return chosen(firstRecommended, method, "same-day-recommended",
      wanted ? fallbackText(method) : "选择目录首个推荐批。",
      {methodFallback: wanted !== null && method.key !== wanted});
  }
  const first = pool[0];
  const method = defaultMethod(first)!;
  return chosen(first, method, "same-day-first-readable",
    wanted ? fallbackText(method) : "选择目录首个可读批。",
    {methodFallback: wanted !== null && method.key !== wanted});
}

function selectManualBatch(catalog: NormalizedCatalog, batchKey: string, preferred: string | null): Selection {
  if (catalog.batches.length === 0) return failed("empty-catalog", "本盘尚无可用的算法留样。");
  const batch = catalog.batches.find(b => b.key === batchKey);
  if (!batch) return failed("batch-missing", "所选批次已不在当前目录中。");
  if (!readable(batch)) return failed("version-missing", "所选批次没有可读的算法版本。");
  const wanted = preferred ? canonicalMethodKey(preferred, false) : null;
  const exact = wanted ? matchPreferred(batch, wanted) : null;
  if (exact) return chosen(batch, exact, "manual-batch", "保留用户手选批次。");
  const method = defaultMethod(batch)!;
  return chosen(batch, method, "manual-batch",
    wanted ? `所选批次没有 ${wanted}，保留该批并回退到 ${method.name}。` : "保留用户手选批次。",
    {methodFallback: wanted !== null});
}

export function selectBatch(catalog: NormalizedCatalog, intent: SelectionIntent): Selection {
  if (intent.kind === "id") return selectById(catalog, intent.id, intent.day ?? null);
  const result = intent.kind === "latest" ? selectLatest(catalog, intent.day ?? null, intent.source ?? null)
    : intent.kind === "day" ? selectDay(catalog, intent.day, intent.source ?? null, intent.method ?? null)
    : selectManualBatch(catalog, intent.batchKey, intent.method ?? null);
  // Report, export and note requests carry the ID alone, even after a day or batch change.
  if (!result.algorithmId) return result;
  const exact = selectById(catalog, result.algorithmId, result.batch?.day ?? null);
  return exact.status === "ok" ? result : exact;
}
