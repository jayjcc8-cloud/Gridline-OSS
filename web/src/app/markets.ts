import { requestJson } from "../shared/api.ts";
import { presentationForMarket, type MarketDirectoryFacts, type MarketPresentation } from "./market-presentation.ts";

export type { MarketPresentation };

// Only a code verified against the loaded workbench directory can open business pages.
export type Market = string & {readonly __workbenchMarket: unique symbol};

type MarketInfo = MarketDirectoryFacts & {readonly upstream: boolean};

// The directory is fixed for the lifetime of the loaded application.
let directory: readonly MarketInfo[] = [];

export async function loadMarkets() {
  const entries = await requestJson<MarketInfo[]>("/api/markets", "查询");
  if (!entries.some(m => m.workbench) || new Set(entries.map(m => m.code)).size !== entries.length ||
      entries.some(m => !m.code || !m.name || (m.workbench && !m.meter_scope))) {
    throw Error("市场目录缺少业务口径或存在重复标识");
  }
  directory = entries;
}

export function markets() {
  return directory;
}

export function workbenchMarkets() {
  return directory.filter((m): m is MarketInfo & {code: Market} => m.workbench);
}

export function marketInfo(code: string) {
  return directory.find(m => m.code === code);
}

export function marketName(code: string) {
  return marketInfo(code)?.name ?? code;
}

// Static presentation for a directory market and validated portfolio. Unknown or
// non-workbench codes get the safe unconfigured profile; configuration never
// admits a market that the directory does not expose as a workbench.
export function marketPresentation(code: string, portfolio: string | null = null): MarketPresentation {
  return presentationForMarket(marketInfo(code), portfolio, marketName(code));
}
