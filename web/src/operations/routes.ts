import type { Market } from "../app/navigation";
import type { Operation } from "../app/route";
export type { Operation } from "../app/route";

export type Scope = { market: Market; portfolio: string; day: string };

export function endpoint(view: Operation | "weekday-preview" | "similar-preview" | "forward-validation", params: Record<string, string>) {
  return "/api/operations/" + view + "?" + new URLSearchParams(params);
}
