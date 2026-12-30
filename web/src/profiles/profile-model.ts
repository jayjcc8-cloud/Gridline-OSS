// Pure profile, weight-scope and region-map presentation rules.
// No DOM, storage, network or market-name branches: callers pass the validated
// static presentation for the current market and portfolio.
import type {
  MapPresentation,
  ProfileEvidenceMode,
  ProfilePresentation,
  ProfileWeightScope,
} from "../app/market-presentation";

export type { ProfileEvidenceMode, ProfileWeightScope } from "../app/market-presentation";

// Source and confidence vocabulary is backend evidence wording, shared by the
// initial-judgment evidence block only.
const basisLabels: Readonly<Record<string, string>> = Object.freeze({
  THIRD_PARTY_REGISTERED_ADDRESS: "第三方注册地址",
  NAME_PREFIX_HINT: "企业名称前缀",
  NAME_COUNTY: "名称中的区县",
  NAME_PREFECTURE: "名称中的地市",
  WEB_QUERY_20261119: "旧库公开资料查询",
  WEB_QUERY_20261119_WEAK: "旧库公开资料弱匹配",
  OFFICIAL_ROSTER_EXACT_NAME: "官方名录同名记录",
  HISTORICAL_OFFICIAL_SITE: "历史场所记录",
  NO_EVIDENCE: "缺少依据",
  NAME_KEYWORD: "名称关键词",
  NAME_KEYWORD_HINT: "名称关键词线索",
  NAME_PUBLIC_INSTITUTION: "事业单位名称",
  THIRD_PARTY_CLASSIFICATION: "第三方行业分类",
  FALLBACK: "旧库默认分类",
  THIRD_PARTY_REGISTERED_CREDIT_CODE: "第三方登记记录",
  NO_VERIFIED_CREDIT_CODE: "缺少核实记录",
});
const confidenceLabels: Readonly<Record<string, string>> = Object.freeze({
  HIGH: "高", MEDIUM: "中", LOW: "低", NONE: "待核",
});

export function sourceLabel(value?: string | null): string {
  return value ? basisLabels[value] ?? value : "待核";
}

export type EvidenceUser = {
  readonly user_code: string;
  readonly company_name?: string | null;
  readonly city?: string | null;
  readonly city_basis?: string | null;
  readonly city_confidence?: string | null;
  readonly listed?: boolean;
  readonly source_names?: readonly string[];
  readonly source_row?: string | null;
  readonly valid_from?: string | null;
  readonly valid_to?: string | null;
  readonly industry?: string | null;
  readonly industry_basis?: string | null;
  readonly district?: string | null;
  readonly credit_code?: string | null;
  readonly credit_code_basis?: string | null;
};

export type EvidenceField = {
  readonly key: string;
  readonly label: string;
  readonly value: string;
};

export type EvidenceView = {
  readonly mode: ProfileEvidenceMode;
  readonly summary: string;
  readonly fields: readonly EvidenceField[];
  readonly message: string | null;
};

function actualText(value: string | null | undefined): value is string {
  return typeof value === "string" && value.trim() !== "";
}

// Evidence rows follow the configured archive type, never the market code.
// - initial-judgment: first-pass city/industry/credit clues with basis/confidence;
// - roster: listed member city/industry/validity/source row of the dated roster;
// - known-fields-and-lists: only fields actually returned by the directory.
export function profileEvidence(
  evidence: ProfileEvidenceMode,
  user: EvidenceUser,
  options: { readonly hasRelease?: boolean } = {},
): EvidenceView {
  if (evidence === "initial-judgment") {
    const city = (user.city || "待核")
      + (user.district ? " · " + user.district : "")
      + "　" + sourceLabel(user.city_basis)
      + (user.city ? " · 置信度" + (confidenceLabels[user.city_confidence ?? ""] ?? "待核") : "");
    const industry = (user.industry || "待核")
      + (user.industry_basis ? " · " + sourceLabel(user.industry_basis) : "");
    const credit = (user.credit_code || "待核")
      + (user.credit_code ? " · " + sourceLabel(user.credit_code_basis) : "");
    return {
      mode: evidence, summary: "档案依据", message: null,
      fields: [
        { key: "city", label: "初判城市", value: city },
        { key: "industry", label: "初判行业", value: industry },
        { key: "credit_code", label: "信用代码线索", value: credit },
      ],
    };
  }
  if (evidence === "roster") {
    if (!user.listed) {
      return {
        mode: evidence, summary: "档案依据", fields: [],
        message: options.hasRelease
          ? "该户有结算记录，未列入所选日期名单。"
          : "所选日期暂无已登记的有效名单，显示历史结算用户。",
      };
    }
    return {
      mode: evidence, summary: "档案依据", message: null,
      fields: [
        { key: "city", label: "名单所在城市", value: user.city || "待核（原表缺值）" },
        { key: "industry", label: "名单行业", value: user.industry || "待核（原表缺值）" },
        { key: "validity", label: "名单有效期", value: `${user.valid_from ?? ""} 至 ${user.valid_to ?? ""} 前` },
        { key: "source_row", label: "原件行号", value: `${user.source_row ?? ""} · ${user.source_names?.join(" / ") ?? ""}` },
      ],
    };
  }
  const fields: EvidenceField[] = [
    { key: "user_code", label: "用户编码", value: user.user_code },
  ];
  if (actualText(user.company_name)) fields.push({ key: "company_name", label: "名称", value: user.company_name });
  if (actualText(user.city)) fields.push({ key: "city", label: "城市", value: user.city });
  if (actualText(user.industry)) fields.push({ key: "industry", label: "行业", value: user.industry });
  return { mode: "known-fields-and-lists", summary: "已知字段", fields, message: null };
}

export function profileCategoryLabels(evidence: ProfileEvidenceMode): { readonly city: string; readonly industry: string } {
  if (evidence === "initial-judgment") return { city: "初判城市", industry: "初判行业" };
  if (evidence === "roster") return { city: "名单城市", industry: "名单行业" };
  return { city: "城市", industry: "行业" };
}

export const weightScopeLabels: Readonly<Record<ProfileWeightScope, string>> = Object.freeze({
  roster: "交付日代理名单",
  sample: "历史到件样本",
});

export type WeightScopeOption = {
  readonly value: ProfileWeightScope;
  readonly label: string;
};

// Options are exactly the configured scopes, in configuration order and
// de-duplicated; a market with no configured scopes gets no options at all.
export function weightScopeOptions(
  scopes: readonly ProfileWeightScope[] | null | undefined,
): readonly WeightScopeOption[] {
  const options: WeightScopeOption[] = [];
  for (const scope of scopes ?? []) {
    if (!Object.hasOwn(weightScopeLabels, scope)) continue;
    if (options.some(option => option.value === scope)) continue;
    options.push(Object.freeze({ value: scope, label: weightScopeLabels[scope] }));
  }
  return Object.freeze(options);
}

// Resolve one selected scope against the allowed options. Missing, disallowed or
// stale values fall back to roster when available, otherwise to the first
// configured scope; no configured scopes means there is no active scope.
export function resolveWeightScope(
  requested: string | null | undefined,
  scopes: readonly ProfileWeightScope[] | null | undefined,
): ProfileWeightScope | null {
  const allowed = weightScopeOptions(scopes).map(option => option.value);
  if (allowed.length === 0) return null;
  if (requested && (allowed as readonly string[]).includes(requested)) return requested as ProfileWeightScope;
  return allowed.includes("roster") ? "roster" : allowed[0];
}

export type WeightScopeState = {
  readonly market: string;
  readonly portfolio: string | null;
  readonly scope: ProfileWeightScope;
};

export function initialWeightScopeState(market: string, portfolio: string | null = null): WeightScopeState {
  return Object.freeze({ market, portfolio: portfolio ?? null, scope: "roster" as const });
}

// Selection state belongs to one market and portfolio. Reading it for another
// scope behaves as the reset roster default on that very render, before any
// effect runs, so a stale sample choice cannot issue a request for the new scope.
export function activeWeightScope(
  state: WeightScopeState | null | undefined,
  market: string,
  scopes: readonly ProfileWeightScope[] | null | undefined,
  portfolio: string | null = null,
): ProfileWeightScope | null {
  const portfolioKey = portfolio ?? null;
  const requested = state && state.market === market && state.portfolio === portfolioKey ? state.scope : "roster";
  return resolveWeightScope(requested, scopes);
}

export function chooseWeightScope(
  market: string,
  value: string,
  scopes: readonly ProfileWeightScope[] | null | undefined,
  portfolio: string | null = null,
): WeightScopeState {
  return Object.freeze({ market, portfolio: portfolio ?? null, scope: resolveWeightScope(value, scopes) ?? "roster" });
}

// Normalize stored selection after a market or portfolio change; an unchanged
// scope keeps the caller's own object so React can skip a redundant update.
export function resetWeightScope(
  state: WeightScopeState | null | undefined,
  market: string,
  portfolio: string | null = null,
): WeightScopeState {
  const portfolioKey = portfolio ?? null;
  return state && state.market === market && state.portfolio === portfolioKey
    ? state
    : initialWeightScopeState(market, portfolioKey);
}

export type RosterDateContext = {
  readonly weightsTab: boolean;
  readonly portfolio: string | null | undefined;
  readonly scope: ProfileWeightScope | null;
};

// Roster-evidence archives always show the roster date. Other archives show it
// when a portfolio is explicit, or on the weights tab while roster scope is the
// active scope. A market without roster scope never gets it from the weights tab.
export function showsRosterDate(
  profile: Pick<ProfilePresentation, "evidence">,
  context: RosterDateContext,
): boolean {
  if (profile.evidence === "roster") return true;
  if (context.portfolio) return true;
  return context.weightsTab && context.scope === "roster";
}

export type WeightsRequestInput = {
  readonly cutoff: string;
  readonly portfolio?: string | null;
  readonly rosterDate?: string | null;
  readonly scope: ProfileWeightScope | null;
};

// URL query for GET /api/markets/{market}/profiles/weights. roster_date is sent
// only when roster scope is actually active and a date is available; the cutoff
// remains the sample/time anchor in every other case.
export function weightsRequestParams(input: WeightsRequestInput): URLSearchParams {
  const params = new URLSearchParams({ cutoff: input.cutoff });
  if (input.portfolio) params.set("portfolio", input.portfolio);
  if (input.scope === "roster" && input.rosterDate) params.set("roster_date", input.rosterDate);
  return params;
}

export function profileWeightsUrl(market: string, input: WeightsRequestInput): string {
  return `/api/markets/${market}/profiles/weights?` + weightsRequestParams(input);
}

export type CityWeightFacts = {
  readonly cities?: unknown;
  readonly city_names?: unknown;
  readonly city_users?: unknown;
};

export type CityWeightRow = {
  readonly id: string;
  readonly name: string;
  readonly users: number | undefined;
  readonly amount: string;
  readonly value: number;
};

function plainRecord(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? value as Record<string, unknown>
    : null;
}

export function cityName(name: string): string {
  return name.replace(/(?:黎族苗族|黎族)?自治县$|[市县]$/, "");
}

// Normalize optional city-weight maps defensively before ranking them. Missing,
// null, array or otherwise non-record maps mean no allocatable cities; invalid
// city amounts are skipped rather than becoming NaN rows or percentages.
export function cityWeightRows(weights: CityWeightFacts | null | undefined, byUsers: boolean): CityWeightRow[] {
  const cities = plainRecord(weights?.cities);
  if (!cities) return [];
  const names = plainRecord(weights?.city_names) ?? {};
  const members = plainRecord(weights?.city_users) ?? {};
  const rows: CityWeightRow[] = [];
  for (const [id, rawAmount] of Object.entries(cities)) {
    let amount: string;
    if (typeof rawAmount === "string") amount = rawAmount.trim();
    else if (typeof rawAmount === "number" && Number.isFinite(rawAmount)) amount = String(rawAmount);
    else continue;
    if (!amount) continue;
    const numeric = Number(amount);
    if (!Number.isFinite(numeric)) continue;
    const rawName = names[id];
    const label = typeof rawName === "string" && rawName.trim() !== "" ? rawName.trim() : id;
    const rawUsers = members[id];
    const users = typeof rawUsers === "number" && Number.isFinite(rawUsers) ? rawUsers : undefined;
    rows.push({ id, name: cityName(label), users, amount, value: byUsers ? users ?? 0 : numeric });
  }
  rows.sort((a, b) => b.value - a.value);
  return rows;
}

// Label offsets near the two tightly grouped estuaries in viewBox units.
// Keys are complete configured region ids, so they apply only when the region
// prefix actually produces GD_ ids; other configured prefixes get no offset.
const labelOffsets: Readonly<Record<string, readonly [number, number]>> = Object.freeze({
  GD_440500: Object.freeze([15, 10] as const),
  GD_445200: Object.freeze([-5, -3] as const),
  GD_440300: Object.freeze([10, 5] as const),
  GD_440400: Object.freeze([-4, 7] as const),
  GD_441900: Object.freeze([2, -2] as const),
  GD_442000: Object.freeze([-2, -2] as const),
  GD_440100: Object.freeze([0, -5] as const),
});

export function mapLabelOffset(id: string): readonly [number, number] | undefined {
  return Object.hasOwn(labelOffsets, id) ? labelOffsets[id] : undefined;
}

export function regionShapeId(map: Pick<MapPresentation, "regionPrefix">, adcode: number): string {
  return map.regionPrefix + adcode;
}

export function regionIncluded(map: Pick<MapPresentation, "excludeAdcodes">, adcode: number): boolean {
  return !map.excludeAdcodes.includes(adcode);
}

export function regionAxisLabel(map: MapPresentation | null | undefined): string | null {
  return map ? map.axisLabel || map.title : null;
}

export function regionMapAriaLabel(map: MapPresentation | null | undefined): string | null {
  return map ? `${map.title}分布` : null;
}
