export const weatherMetrics = {
  temperature_c: {name:"气温", unit:"°C"},
  apparent_temperature_c: {name:"体感温度", unit:"°C"},
  relative_humidity_pct: {name:"相对湿度", unit:"%"},
  shortwave_radiation_w_m2: {name:"短波辐照", unit:"W/m²"},
  precipitation_mm: {name:"降水", unit:"mm"},
} as const;

export type WeatherMetric = keyof typeof weatherMetrics;
type WeatherHour = {hour:number; [field:string]:number|string|null|undefined};

export function weatherPoints(day:{hours:WeatherHour[]} | undefined, field:string) {
  const result:(string|null)[] = Array(24).fill(null);
  for (const hour of day?.hours ?? []) {
    const raw = hour[field];
    if (raw != null && String(raw).trim() && Number.isFinite(Number(raw))) result[hour.hour] = String(raw);
  }
  return result;
}

const decimal = new Intl.NumberFormat("zh-CN", {maximumFractionDigits:2});
export function weatherFormat(value:number|null) {
  return value == null ? "—" : decimal.format(value);
}
