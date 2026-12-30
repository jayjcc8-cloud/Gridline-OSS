// Static, read-only presentation capabilities for a validated market and portfolio.
// This module is pure: it does not fetch, render pages, or infer adoption, report
// eligibility, confirmed semantics or the existence of any data.

// Mirrors one /api/markets row so callers can pass the directory entry unchanged.
// The resolver requires the workbench flag plus a configured code/scope match;
// the display name and forward/machine_learning flags never change it.
export type MarketDirectoryFacts = {
  readonly code: string;
  readonly name: string;
  readonly workbench: boolean;
  readonly meter_scope: string | null;
  readonly forward: boolean;
  readonly machine_learning: boolean;
};

export type CommonSettlementAuditMode = "retained" | "enabled" | "requires-generic-api";
export type OriginalExtensionMode = "cells-and-rebuilds" | "file-versions-and-meters" | "none";
export type ProfileEvidenceMode = "initial-judgment" | "roster" | "known-fields-and-lists";
export type ProfileWeightScope = "roster" | "sample";
export type PublicWeatherWeightSupport = "supported" | "unsupported";
export type MarketNoticeKind = "none" | "provisional";
export type AdditionalAlgorithmCatalog = "none" | "from-directory";

export type MapPresentation = {
  readonly regionCode: string;
  readonly boundaryFile: string;
  readonly regionPrefix: string;
  readonly title: string;
  /** 地图轴线与图例左端的区域名称，避免组件按市场名称拼接。 */
  readonly axisLabel: string;
  readonly excludeAdcodes: readonly number[];
};

export type ProfilePresentation = {
  readonly evidence: ProfileEvidenceMode;
  readonly weightScopes: readonly ProfileWeightScope[];
};

export type MarketPresentation = {
  readonly marketName: string;
  /** 通用结算核查：保留、开启，或仅在通用接口存在时显示。 */
  readonly commonSettlementAudit: CommonSettlementAuditMode;
  /** 原件扩展：原单元格与重建件、文件版本与计量点，或不加载专用原件接口。 */
  readonly originalExtension: OriginalExtensionMode;
  /** 用户档案的证据模式与可选权重范围。 */
  readonly profile: ProfilePresentation;
  /** 地图边界配置；null 表示不加载也不请求地图。 */
  readonly map: MapPresentation | null;
  /** 只声明是否支持公开气象权重切换；supported 仍须叠加原有业务条件。 */
  readonly publicWeatherWeight: PublicWeatherWeightSupport;
  /** 默认提示类别；实际接口字段的证据优先，此值不代表已核定或未核定。 */
  readonly noticeKind: MarketNoticeKind;
  /** from-directory 仅表示可按目录查询附加数据，不表示目录一定有附加行。 */
  readonly additionalAlgorithmCatalog: AdditionalAlgorithmCatalog;
};

export type MarketPresentationCapabilities = Omit<MarketPresentation, "marketName">;

export type MarketPresentationConfig = {
  /** Directory capability that must still match before this configuration applies. */
  readonly meterScope: string;
  /** Presentation used for every portfolio that has no named entry below. */
  readonly capabilities: MarketPresentationCapabilities;
  /** Explicit portfolio labels with distinct configured capabilities. */
  readonly portfolioCapabilities?: Readonly<Record<string, MarketPresentationCapabilities>>;
};

const guangdongMap: MapPresentation = Object.freeze({
  regionCode: "440000",
  boundaryFile: "/maps/440000.json",
  regionPrefix: "GD_",
  title: "广东地市",
  axisLabel: "广东省",
  excludeAdcodes: Object.freeze([] as number[]),
});

const hainanIslandMap: MapPresentation = Object.freeze({
  regionCode: "460000",
  boundaryFile: "/maps/460000.json",
  regionPrefix: "HN_",
  title: "海南本岛",
  axisLabel: "海南本岛",
  excludeAdcodes: Object.freeze([460300]),
});

const initialJudgmentProfile: ProfilePresentation = Object.freeze({
  evidence: "initial-judgment",
  weightScopes: Object.freeze(["roster", "sample"] as const),
});

const rosterProfile: ProfilePresentation = Object.freeze({
  evidence: "roster",
  weightScopes: Object.freeze(["roster"] as const),
});

const knownFieldsProfile: ProfilePresentation = Object.freeze({
  evidence: "known-fields-and-lists",
  weightScopes: Object.freeze([] as ProfileWeightScope[]),
});

const settlementUserCapabilities: MarketPresentationCapabilities = Object.freeze({
  commonSettlementAudit: "retained",
  originalExtension: "cells-and-rebuilds",
  profile: initialJudgmentProfile,
  map: guangdongMap,
  publicWeatherWeight: "supported",
  noticeKind: "none",
  additionalAlgorithmCatalog: "none",
});

const hainanOtherPortfolioCapabilities: MarketPresentationCapabilities = Object.freeze({
  commonSettlementAudit: "enabled",
  originalExtension: "file-versions-and-meters",
  profile: rosterProfile,
  map: hainanIslandMap,
  publicWeatherWeight: "unsupported",
  noticeKind: "provisional",
  additionalAlgorithmCatalog: "none",
});

const hainanRetailCapabilities: MarketPresentationCapabilities = Object.freeze({
  ...hainanOtherPortfolioCapabilities,
  additionalAlgorithmCatalog: "from-directory",
});

const unconfiguredBuiltinCapabilities: MarketPresentationCapabilities = Object.freeze({
  commonSettlementAudit: "requires-generic-api",
  originalExtension: "none",
  profile: knownFieldsProfile,
  map: null,
  publicWeatherWeight: "unsupported",
  noticeKind: "none",
  additionalAlgorithmCatalog: "none",
});

// Static configuration keyed by the known market identity. A new ordinary market
// is onboarded by adding an entry that reuses an existing capability set; merely
// advertising another market's meter_scope never grants its presentation.
// Hainan's retail portfolio is named explicitly because the baseline directory
// carries no portfolio role; unselected, differently named or prototype-keyed
// labels take the ordinary rollup profile and do not inherit the research catalog.
export const marketPresentationConfig: Readonly<Record<string, MarketPresentationConfig>> = Object.freeze({
  guangdong: Object.freeze({
    meterScope: "settlement_user",
    capabilities: settlementUserCapabilities,
  }),
  hainan: Object.freeze({
    meterScope: "hainan_user_rollup",
    capabilities: hainanOtherPortfolioCapabilities,
    portfolioCapabilities: Object.freeze({
      "海南零售": hainanRetailCapabilities,
    }),
  }),
});

// Resolve a static configuration only when the loaded directory still exposes
// the same known code as a workbench market with the configured meter_scope.
// Absent, non-workbench, unknown-code or capability-mismatched entries receive
// the safe unconfigured profile. The display name never changes capabilities.
// `config` defaults to the static registry; injecting another map applies the
// same configured profile under another code without code branches.
export function presentationForMarket(
  facts: MarketDirectoryFacts | null | undefined,
  portfolio: string | null = null,
  displayName: string = facts?.name ?? "",
  config: Readonly<Record<string, MarketPresentationConfig>> = marketPresentationConfig,
): MarketPresentation {
  let configured: MarketPresentationConfig | undefined;
  if (facts && facts.workbench === true && Object.hasOwn(config, facts.code)) {
    const candidate = config[facts.code];
    if (candidate && candidate.meterScope === facts.meter_scope) configured = candidate;
  }
  const named = configured?.portfolioCapabilities && portfolio !== null &&
    Object.hasOwn(configured.portfolioCapabilities, portfolio)
    ? configured.portfolioCapabilities[portfolio]
    : undefined;
  const capabilities = named ?? configured?.capabilities ?? unconfiguredBuiltinCapabilities;
  return Object.freeze({marketName: displayName, ...capabilities});
}
