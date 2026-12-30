import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";

export const mirror = typeof document !== "undefined" && document.documentElement.dataset.mirror === "true";

export function settlementFileUrl(market: string, fingerprint: string) {
  return "/api/source/" + encodeURIComponent(fingerprint) + "?" + new URLSearchParams({market});
}

export type Value = string | null;
export function shortId(id: string) { return id.slice(0, 13); }

export type Revision = { revision: number; snapshot_id: string; available_at: string | null; date_to: string;
  available_for_reports: boolean; available_for_monitor: boolean };
export type Catalog = { revisions: Revision[]; latest_date: string | null };
export type Hour = { hour: number; mwh: string | null; users: number };
export type Day = {
  date: string;
  revision: number;
  users: number;
  valid_users: number;
  total_mwh: string | null;
  observed_mwh: string | null;
  hours: Hour[];
  status: "no_data" | "observed" | "partial";
};
export type Source = {
  file: string | null;
  row: number | null;
  column: string;
  excel_column: string | null;
  sheet: string | null;
  retained_file: string | null;
  recorded_row: number | null;
  evidence: "original" | "reconstructed" | "unlocated";
  registered_sha256: string | null;
  retained_sha256: string | null;
  recovery_record?: string | null;
  reconciled_hourly_rows?: number | null;
};
export type UserReading = {
  user_code: string;
  mwh: string | null;
  status: string;
  record_status: string;
  sources: Source[];
};
export type Interval = { date: string; revision: number; hour: number; rows: UserReading[] };

export class ApiError extends Error {
  readonly status: number;
  constructor(message: string, status: number) {
    super(message);
    this.status = status;
  }
}

export async function requestJson<T>(url: string, action: "查询" | "提交", body?: string, signal?: AbortSignal): Promise<T> {
  const response = await fetch(url, {signal, ...(body !== undefined && {
    method: "POST", headers: {"Content-Type": "application/json"}, body,
  })});
  if (!response.ok) {
    const {detail} = await response.json().catch(() => ({}));
    const message = typeof detail === "string" ? detail : detail?.message;
    throw new ApiError(message || `${action}失败（HTTP ${response.status}）`, response.status);
  }
  return response.json();
}

export function send<T>(url: string, payload: object) {
  if (mirror) return Promise.reject<T>(new ApiError("当前工作台只读，无法保存修改。", 403));
  return requestJson<T>(url, "提交", JSON.stringify(payload));
}

type Result<T> = { key: object; data?: T; error?: string; checking?: boolean; checkedAt?: number };

export const monitorPollMs = 5 * 60_000;

export function useQuery<T>(address: string | null, body?: string, pollMs?: number, refreshKey?: number) {
  // Returning A → B → A creates a new owner. A late mutation cannot replace the new page's result.
  const key = useMemo(() => ({address, body}), [address, body]);
  const active = useRef<typeof key | null>(null);
  useLayoutEffect(() => {
    active.current = key;
    return () => { active.current = null; };
  }, [key]);
  const [result, setResult] = useState<Result<T>>({ key });
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    if (!address) return;
    const endpoint = address;
    const controller = new AbortController();
    let timer: number | undefined;
    let pending = false;
    async function load() {
      if (pending) return;
      pending = true;
      if (pollMs) setResult(previous => previous.key === key ? {...previous, checking:true} : {key, checking:true});
      window.clearTimeout(timer);
      try {
        const data = await requestJson<T>(endpoint, "查询", body, controller.signal);
        if (!controller.signal.aborted) setResult({ key, data, checkedAt: Date.now() });
      } catch (error) {
        if (!controller.signal.aborted) {
          setResult(previous => ({...((pollMs || refreshKey !== undefined) && previous.key === key && previous), key,
            checking:false, error: error instanceof Error ? error.message : "连接失败"}));
        }
      } finally {
        pending = false;
        if (pollMs && !document.hidden && !controller.signal.aborted) timer = window.setTimeout(load, pollMs);
      }
    }
    function onVisibility() {
      if (document.hidden) window.clearTimeout(timer);
      else void load();
    }
    if (pollMs) document.addEventListener("visibilitychange", onVisibility);
    if (!pollMs || !document.hidden) void load();
    return () => {
      controller.abort();
      window.clearTimeout(timer);
      if (pollMs) document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [address, key, body, attempt, pollMs, refreshKey]);
  const isCurrent = () => active.current === key;
  const {key: owner, ...current} = result;
  return {
    ...(owner === key ? current : {}),
    isCurrent,
    replace: (data: T) => {
      if (isCurrent()) setResult({ key, data });
    },
    refresh: () => {
      if (isCurrent()) setAttempt(n => n + 1);
    },
    retry: () => {
      if (!isCurrent()) return;
      setResult({ key });
      setAttempt(n => n + 1);
    },
  };
}

export function useUserNames(market: string, revision: number | null | undefined) {
  const path = revision == null ? null : `/api/markets/${encodeURIComponent(market)}/user-names?revision=${revision}`;
  const {data, error, retry} = useQuery<{names: Record<string, string>}>(path);
  return {names: data?.names, error, retry};
}

const energyFormat = new Intl.NumberFormat("zh-CN", {minimumFractionDigits: 3, maximumFractionDigits: 3});

export function mwh(value: string | number | null | undefined) {
  if (value == null || (typeof value === "string" && !value.trim())) return "—";
  // Pass decimal strings directly to Intl so ties are rounded before any binary float conversion.
  if (typeof value === "string" && !Number.isFinite(Number(value))) return value;
  const result = energyFormat.format(typeof value === "number" ? value : value as `${number}`);
  return result === "-0.000" ? "0.000" : result;
}

export function clock(hour: number) {
  return String(hour).padStart(2, "0") + ":00";
}

export function intervalLabel(hour: number) {
  return clock(hour) + "–" + (hour === 23 ? "次日 00:00" : clock(hour + 1));
}
