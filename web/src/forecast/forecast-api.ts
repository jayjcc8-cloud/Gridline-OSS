import type { Value } from "../shared/api";

export const similarDayBaseline = "全天相似日等权";
export const similarDayMethod = "reference_pool_v1";
type WeatherFactor = "solar" | "humidity" | "rain";
export type SimilarPlan = {
  load_through: string;
  zeroed?: number;
  month_absent?: string[];
  fields: WeatherFactor[];
  scores: Record<string, {
    temperature: number; age: number; profile: number;
    weather: Partial<Record<WeatherFactor, number>>[]; total: number[];
  }>;
  fallbacks: Record<string,number>;
  segments: {start:number; end:number; fallback:number; mean_weights:Record<string,number>}[];
};
export const provinceWeatherMethod = "province_weather_analog_v1";
export const manualReferenceMethod = "manual_reference_days_v1";
export type ReferenceSegment = {start_hour:number; end_hour:number; reference_dates:string[]};
export type UserReferenceSegment = ReferenceSegment & {gap:string|null};
export function forecastMethodName(method: string) {
  if (method === "portfolio_similar_days_v3") return similarDayBaseline;
  if (method === similarDayMethod) return "相似日分时加权";
  if (method === manualReferenceMethod) return "人工选日逐时均值";
  if (method === provinceWeatherMethod) return "广东全省气象相似日";
  if (method === "weekday_replay_v1") return "同星期均值";
  if (method === "selected_days_mean_v1") return "指定参考日均值";
  if (method === "weekday_period_mean_v1") return "分日同星期均值";
  return method;
}
export type Header = {
  candidate_id: string; market: string; portfolio: string; delivery_date: string;
  scope: string; method: string; weight_basis?: string | null; generated_at: string; cutoff: string; coverage: { members: number; covered: number };
  shutdown_users?: string[] | null; reference_dates?: string[] | null; reference_segments?: ReferenceSegment[] | null;
  correction_of?: string | null; roster_evidence?: {retrospective?: boolean} | null;
  correction_excluded?: number | null; correction_added?: number | null; zeroed?: number | null;
};
export function forecastWeightName(record: Pick<Header, "weight_basis"> & {
  readonly weather_selection?: { readonly weights?: { readonly basis?: string | null } | null } | null;
}) {
  const basis = record.weather_selection?.weights?.basis || record.weight_basis;
  if (basis === "roster_city_actuals") return "名单城市实绩试算";
  if (basis === "equal_city_average") return "地市等权试算";
  if (basis === "portfolio_actuals") return "组合实绩权重";
  if (basis === "published_city_consumption") return "公开权重试算";
  return basis || "";
}
export function forecastDraftModeLabel(draft: Pick<Draft, "mode" | "similar_days" | "params" | "weather_selection">) {
  if (draft.mode !== "trial") return "正式代理组";
  if (draft.similar_days) return "相似日试算";
  const basis = draft.params.weight_basis ?? draft.weather_selection?.weights?.basis;
  if (basis === "published_city_consumption") return "公开权重试算";
  if (basis === "roster_city_actuals") return "名单城市权重试算";
  if (basis === "equal_city_average") return "地市等权试算";
  return "试算稿";
}
export type Catalog = {
  candidates: Header[]; default_candidate_id: string | null; default_review_candidate_id?: string | null;
  settlement_revisions: { revision: number; snapshot_id: string; available_for_reports: boolean }[];
};
export type RosterPreview = {
  market: string; portfolio: string; delivery_date: string; roster_version: string; baseline_id: string;
  settlement_revision: number | null; members: string[]; names: Record<string,string>;
  days: { date: string; covered: number; missing: number; excluded: number }[];
  excluded: Record<string,string[]>; gaps: Record<string,Record<string,string>>;
};

export type SampleFallbackOption = {date: string; day_type: string | null; daily_mwh: Value; values: Value[]};
export type SampleFallbackUser = {
  user_code: string; user_name: string | null; qualified_dates: string[]; missing_days: number;
  options: SampleFallbackOption[];
};
export type SampleFallbackCatalog = {
  market: string; portfolio: string; delivery_date: string; cutoff: string; settlement_revision: number;
  shared_reference_dates: string[]; users: SampleFallbackUser[];
};

export type Candidate = Header & {
  similar_days?: SimilarPlan;
  roster_reconciliation?: RosterPreview;
  settlement_revision: number; roster_version: string; observed_mwh: Value; unit: string;
  params: { min_days?: number; max_days?: number; lookback_days?: number; reference_dates?: string[]; reference_basis?: string | null;
    reference_segments?: ReferenceSegment[]; weight_basis?: string; fill_missing_samples?: boolean; sample_fallbacks?: Record<string, string[]> };
  reference_weather?: WeightEvidence;
  shared_reference_dates?: string[]; day_type?: string | null; weather_selection?: WeatherSelection;
  calendar_basis?: string; reference_window_dates?: string[]; hours: { hour:number; observed_mwh:Value }[];
  input: { available_at: string; availability_basis: string; window_start?: string | null; window_end?: string | null;
    unit?: string; unit_status?: string; interval_status?: string; semantics_status?: string; time_zone_status?: string };
  users: { user_code: string; values: Value[]; reference_segments?: UserReferenceSegment[] }[];
};
export type WeatherHour = {hour: number; temperature_c: string; precipitation_mm: string; wet_weight_share: string};
type WeatherSource = {
  date: string; model: string; source_version: string; issued_at: string | null; available_at: string;
  availability_basis: string; hours?: WeatherHour[];
};
export type WeatherGap = {
  reason: string; expected_city_hours?: number; valid_city_hours?: number;
  source_version?: string; available_at?: string; missing_city_hours?: Record<string,number[]>;
};
export type CityWeights = {
    version?: string; source?: string; source_url?: string; available_at?: string | null; cities?: Record<string,string>;
    city_names?: Record<string,string>; basis: string;
    unit?: string; observation_date?: string | null;
    roster_members?: number; active_members?: number; profile_city_users?: number; missing_roster_users?: string[];
    outside_users?: number; scope_conflict_users?: string[];
    coverage?: {expected_users: number; mapped_users: number; mapped_mwh?:string; missing_city_users?: string[]; missing_actual_users?: string[];
      negative_users?:Record<string,string>};
};
export type WeightEvidence = {weights: CityWeights; weight_gap: string | null; shutdown_users?: string[]};
export type WeatherSelection = {
  status: string; reason: string | null; weather_version: string | null; selected_dates: string[];
  weights: CityWeights | null;
  target: WeatherSource | null;
  target_gap?: WeatherGap | null;
  ranked_days: (WeatherSource & {distance: string; temperature_level_distance: string;
    temperature_change_distance: string; rain_distance: string; selected: boolean;
    largest_hour_differences?: {hour: number}[]})[];
  excluded_days: (WeatherGap & {date: string})[];
  distance_method: {version: string; description: string} | null;
};
export type Customer = {
  user_code: string; values: Value[]; estimates: Value[]; final: Value[];
  reference_dates: string[]; reference_segments?: UserReferenceSegment[]; gap: string | null; estimate_allowed: boolean; shutdown?: {revision:number};
};
export type Period = {
  hour: number; interval_start: string; interval_end: string; model_mwh: Value; observed_mwh: Value;
  user_mwh: Value; group_delta_mwh: Value; adopted_mwh: Value; missing: number;
};
export type Adjustment = { actor: string; reason: string; source: string; revision: number; edited_at: string; shutdown?: {stopped:boolean; user_codes:string[]}; items: Item[] };
export type Draft = Omit<Candidate, "users"|"hours"> & {
  mode: "trial" | "official"; revision: number; current_adoption_id: string | null;
  trial_reasons?: string[]; confirmation_issues?: string[];
  users: Customer[]; hours: Period[]; missing_cells: number; total_mwh: Value; user_subtotal_mwh: Value; adjustments: Adjustment[];
};
export type Adoption = Draft & { adoption_id: string; actor: string; confirmed_at: string };
export type HistoryEntry = Pick<Adoption, "adoption_id"|"confirmed_at"|"mode"|"actor"|"revision"|"total_mwh"|"candidate_id"> & {is_current: boolean};
export type Reference = {
  user_code: string; reference_date: string; settlement_revision: number; values: Value[]; source: string;
};
export type EditKind = "estimate" | "user_target" | "group_delta";
export type Item = { kind: EditKind; hour: number; user_code?: string; adjustment_key?: string; value: string };
export type EditRequest = { actor: string; reason: string; source: string; items: Item[] };
export function portfolioName(name: string) { return name; }
export function labelMode(mode: Draft["mode"]) { return mode === "trial" ? "试算" : "正式"; }
