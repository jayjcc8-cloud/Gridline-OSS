import type { PublicWeatherWeightSupport } from "./market-presentation";

// One policy for every weather entry point: URL/link forwarding, API requests
// and the weather selector in a rendered sheet. The static capability only says
// whether a market supports the public weight at all; this never grants an
// override by itself. Must remain in sync with WEATHER_BASIS_PARAM in
// report-entry.ts (kept dependency-free so Node tests can load this module).
export const PUBLIC_WEATHER_OVERRIDE = "published_city_consumption";

export type WeatherReportKind = "forecast" | "review";

export type WeatherEligibilityInput = {
  /** Static market capability from marketPresentation().publicWeatherWeight. */
  readonly support?: PublicWeatherWeightSupport | null;
  /** Requested weather_basis carried by the current URL or link context. */
  readonly requested?: string | null;
  /** Actual weight basis returned for the selected report, when rendering it. */
  readonly weightBasis?: string | null;
  /** Actual weight gap returned for the selected report, when rendering it. */
  readonly weightGap?: string | null;
  /** Report kind; candidate review needs the focused request shape for weather. */
  readonly kind?: WeatherReportKind;
  /**
   * Whether a trader/candidate review request uses the focused shape. Algorithm
   * review endpoints accept weather directly, so those callers leave this true.
   */
  readonly reviewFocus?: boolean;
};

export type WeatherEligibility = {
  readonly supported: boolean;
  /** Legal, supported override that may be kept in URLs, links and preferences. */
  readonly linkBasis: string | null;
  /** Legal override safe to send to the selected report endpoint. */
  readonly requestBasis: string | null;
  /** Whether the weather selector may be displayed for the rendered report. */
  readonly canSwitch: boolean;
  readonly reason:
    | "supported-override"
    | "supported-base"
    | "unsupported"
    | "invalid-override"
    | "review-requires-focus"
    | "not-eligible";
};

function nonEmpty(value: string | null | undefined): boolean {
  return typeof value === "string" && value.trim() !== "";
}

function legalOverride(value: string | null | undefined): string | null {
  return value === PUBLIC_WEATHER_OVERRIDE ? PUBLIC_WEATHER_OVERRIDE : null;
}

export function weatherEligibility(input: WeatherEligibilityInput): WeatherEligibility {
  const supported = input.support === "supported";
  if (!supported) {
    return Object.freeze({
      supported: false, linkBasis: null, requestBasis: null, canSwitch: false, reason: "unsupported",
    });
  }
  const requested = legalOverride(input.requested);
  const invalidOverride = nonEmpty(input.requested) && requested === null;
  // A trader/candidate review only accepts weather_basis in its focused
  // response shape (a valid settlement revision is selected by the caller).
  // Forecasts and algorithm reports do not have that extra prerequisite.
  const shapeAllowed = input.kind !== "review" || input.reviewFocus !== false;
  const linkBasis = requested;
  const requestBasis = requested !== null && shapeAllowed ? requested : null;
  const baselineAllowed = nonEmpty(input.weightGap) && input.weightBasis === "portfolio_actuals";
  const canSwitch = shapeAllowed && (requested !== null || baselineAllowed);
  const reason: WeatherEligibility["reason"] = requested !== null
    ? shapeAllowed ? "supported-override" : "review-requires-focus"
    : invalidOverride ? "invalid-override"
      : baselineAllowed ? "supported-base" : "not-eligible";
  return Object.freeze({ supported: true, linkBasis, requestBasis, canSwitch, reason });
}
