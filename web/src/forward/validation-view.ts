// Pure view model for the single merged forward-validation ledger (T5).
// No React, DOM, URL or network access: the page consumes these helpers so the
// filter classification, exact report links, metric rendering and the general
// only comparison can be tested without a browser. Recognising research keys
// stays in catalog.ts; nothing here decides adoption or scoring.

import type {
  BatchKind,
  MergedValidation,
  MetricStatus,
  Method,
  RawBatchRow,
  ValidationBatch,
} from "./catalog";

export type ValidationFilterId =
  | "all" | "daily" | "advance" | "ml" | "manual" | "prior" | "day_ahead" | "preview";

export type ValidationFilterOption = {
  readonly id: ValidationFilterId;
  readonly label: string;
  readonly count: number;
};

type FilterDefinition = {
  readonly id: Exclude<ValidationFilterId, "all">;
  readonly label: string;
  readonly matches: (entry: ValidationBatch) => boolean;
};

// One group for every market and source. The old filters are kept with their
// original labels; the two newer kinds join them. "当日主批" is the ordinary
// source's validation main batch only: a research primary or preview is never
// folded into it even when its own source marks it primary.
const kindFilter = (kind: BatchKind) => (entry: ValidationBatch) => entry.batch.kind === kind;
const hasGeneralMethod = (entry: ValidationBatch, key: string) =>
  entry.methods.some((item) => item.method.family === "general" && item.method.key === key);

const FILTERS: readonly FilterDefinition[] = Object.freeze([
  { id: "daily", label: "当日主批", matches: (entry) => entry.batch.validationPrimary },
  { id: "advance", label: "提前批次", matches: kindFilter("advance") },
  { id: "ml", label: "机器学习组合", matches: (entry) => hasGeneralMethod(entry, "ml") },
  { id: "manual", label: "人工配对", matches: kindFilter("manual") },
  { id: "prior", label: "定版前", matches: kindFilter("prior") },
  { id: "day_ahead", label: "日前留样", matches: kindFilter("day_ahead") },
  { id: "preview", label: "即时试算", matches: kindFilter("preview") },
]);

/**
 * "全部" is always present; every other entry exists only when the merged
 * batches actually carry that kind or general method. Counts cover ordinary
 * and research batches together because the ledger shows both.
 */
export function validationFilterOptions(
  model: Pick<MergedValidation, "batches">,
): ValidationFilterOption[] {
  const options: ValidationFilterOption[] = [
    { id: "all", label: "全部", count: model.batches.length },
  ];
  for (const filter of FILTERS) {
    const count = model.batches.filter(filter.matches).length;
    if (count > 0) options.push({ id: filter.id, label: filter.label, count });
  }
  return options;
}

/** Keep an active filter valid across refreshes; a vanished filter falls back to all. */
export function resolveValidationFilter(
  options: readonly ValidationFilterOption[],
  candidate: string,
): ValidationFilterId {
  return options.find((option) => option.id === candidate)?.id ?? "all";
}

export function filterValidationBatches(
  model: Pick<MergedValidation, "batches">,
  filter: string,
): ValidationBatch[] {
  if (filter === "all") return [...model.batches];
  const definition = FILTERS.find((item) => item.id === filter);
  return definition ? model.batches.filter(definition.matches) : [];
}

/** Whether the general-only independent summary is readable, stale or missing. */
export type ValidationSummaryStatus = "available" | "stale" | "loading" | "unavailable";

export function validationSummaryStatus(
  model: Pick<MergedValidation, "sources">,
): ValidationSummaryStatus {
  const ordinary = model.sources.ordinary;
  if (ordinary.readable) return ordinary.fresh ? "available" : "stale";
  return ordinary.status === "loading" ? "loading" : "unavailable";
}

/** Source label shown on each ledger row. The model carries only these two origins. */
export function validationSourceLabel(entry: Pick<ValidationBatch, "batch">): string {
  return entry.batch.source === "research" ? "研究目录" : "通用";
}

/** Display role only: never an adoption record. */
export function methodRoleLabel(method: Pick<Method, "mainScheme">): string | null {
  return method.mainScheme ? "主方案" : null;
}

/**
 * Exact report link for one method of one batch. The algorithm ID is the
 * method's own ID from the source row; no other method or batch is consulted.
 * Link shape matches marketLink(view=reports) including the explicit portfolio.
 */
export function validationReportHref(
  scope: { readonly market: string; readonly portfolio: string },
  report: "forecast" | "review",
  algorithmId: string,
): string {
  const params = new URLSearchParams();
  params.set("view", "reports");
  params.set("report", report);
  params.set("market", scope.market);
  params.set("portfolio", scope.portfolio);
  params.set("algorithm", algorithmId);
  return "/?" + params;
}

const energyFormat = new Intl.NumberFormat("zh-CN", { minimumFractionDigits: 3, maximumFractionDigits: 3 });

function isFiniteValue(value: string | number | null | undefined): value is string | number {
  if (value == null) return false;
  if (typeof value === "string" && value.trim() === "") return false;
  return Number.isFinite(Number(value));
}

/** Same three-decimal format as shared/api mwh, with missing or NaN values rendered as a dash. */
export function formatMwh(value: string | number | null | undefined): string {
  if (!isFiniteValue(value)) return "—";
  const result = energyFormat.format(typeof value === "number" ? value : (value as `${number}`));
  return result === "-0.000" ? "0.000" : result;
}

/** Missing WAPE is a dash; a real zero stays 0.00%. Never derived from gross MWh. */
export function formatWape(value: string | number | null | undefined): string {
  if (!isFiniteValue(value)) return "—";
  return Number(value).toFixed(2) + "%";
}

const METRIC_STATUS_LABELS: Readonly<Record<MetricStatus, string>> = Object.freeze({
  none: "无指标",
  pending: "待实绩",
  incomplete: "实绩不全 · 暂评",
  scored: "已评分",
});

export function metricStatusLabel(status: MetricStatus): string {
  return METRIC_STATUS_LABELS[status] ?? "无指标";
}

/** Row-level status text for legacy batches that have no method entries. */
export function rawStatusLabel(status: string | null | undefined): string {
  if (status === "scored") return METRIC_STATUS_LABELS.scored;
  if (status === "incomplete") return METRIC_STATUS_LABELS.incomplete;
  if (status === "pending") return METRIC_STATUS_LABELS.pending;
  return "—";
}

export type ValidationComparisonMethod = {
  readonly key: string;
  readonly name: string;
  /** Already formatted prediction total in MWh. */
  readonly total: string;
  /** "基准" for similar, otherwise the signed difference to the baseline. */
  readonly delta: string;
  readonly baseline: boolean;
  readonly direction: "lower" | "higher";
  readonly width: string;
  readonly algorithmId: string | null;
  readonly note: string | null;
};

export type ValidationComparison =
  | {
      readonly comparable: true;
      readonly common: number;
      readonly baselineName: string;
      readonly methods: readonly ValidationComparisonMethod[];
      readonly footer: string;
    }
  | { readonly comparable: false; readonly message: string };

/** Report methods shown by the original general comparison; pool is not a report baseline. */
export function comparisonMethodKeys(raw: RawBatchRow): string[] {
  const rawKeys = raw.report_methods;
  const keys = Array.isArray(rawKeys) ? rawKeys : Object.keys(raw.coverage ?? {});
  return keys.filter((key, index) => typeof key === "string" && key.length > 0 && keys.indexOf(key) === index);
}

function totalNumber(raw: RawBatchRow, key: string): number | null {
  const value = raw.totals?.[key];
  if (value == null) return null;
  if (typeof value === "number") return Number.isFinite(value) ? value : null;
  if (value.trim() === "") return null;
  const number = Number(value);
  return Number.isFinite(number) ? number : null;
}

/**
 * General same-batch prediction difference, relative to the similar totals.
 * The ordinary response is the only input: a missing similar total/coverage,
 * no common users, missing report totals or zero report methods make the
 * batch explicitly "无法比较" instead of producing NaN or borrowing a value.
 */
export function validationComparison(
  entry: ValidationBatch,
  names: Readonly<Record<string, string>>,
): ValidationComparison {
  const raw = entry.raw;
  const baselineName = names.similar ?? "基准";
  if (entry.batch.source !== "general") {
    return { comparable: false, message: "无法比较：研究目录批次没有通用同批基准。" };
  }
  const coverage = raw.coverage ?? {};
  const common = typeof raw.common === "number" && Number.isFinite(raw.common) ? raw.common : null;
  const baseline = totalNumber(raw, "similar");
  if (baseline === null || coverage.similar == null) {
    return { comparable: false, message: "无法比较：本批缺少同批基准（similar）的预测总量或覆盖。" };
  }
  if (common === null || common <= 0) {
    return { comparable: false, message: "无法比较：本批缺少共同可比用户。" };
  }
  const keys = comparisonMethodKeys(raw);
  if (!keys.length) {
    return { comparable: false, message: "无法比较：本批没有可比较的报告方法。" };
  }
  const missing = keys.filter((key) => totalNumber(raw, key) === null);
  if (missing.length) {
    return {
      comparable: false,
      message: "无法比较：缺少 " + missing.map((key) => names[key] ?? key).join("、") + " 的预测量。",
    };
  }

  const algorithms = raw.algorithm_ids ?? {};
  const deltas = keys.map((key) => totalNumber(raw, key)! - baseline);
  const spread = Math.max(0, ...deltas.map((delta) => Math.abs(delta)));
  const methods = keys.map((key, index): ValidationComparisonMethod => {
    const delta = deltas[index];
    const algorithmId = algorithms[key];
    return {
      key,
      name: names[key] ?? key,
      total: formatMwh(raw.totals?.[key]),
      delta: key === "similar" ? "基准" : (delta >= 0.0005 ? "+" : "") + formatMwh(delta),
      baseline: key === "similar",
      direction: delta < 0 ? "lower" : "higher",
      width: (spread ? (48 * Math.abs(delta)) / spread : 0) + "%",
      algorithmId: typeof algorithmId === "string" && algorithmId.length > 0 ? algorithmId : null,
      note: key === "ml" && raw.branch === "回退" ? "区域回退" : null,
    };
  });
  return {
    comparable: true,
    common,
    baselineName,
    methods,
    footer: (raw.status === "pending" ? "等待实绩 · " : "") + "条形表示预测量之差，正负不代表准确率。",
  };
}
