const beijingTime: Intl.DateTimeFormatOptions = {timeZone: "Asia/Shanghai", hour12: false,
  month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit"};
const shortTime = new Intl.DateTimeFormat("zh-CN", beijingTime);
const fullTime = new Intl.DateTimeFormat("zh-CN", {...beijingTime, year: "numeric"});
export function prettyDateTime(time: string, withYear = false) {
  const value = new Date(time);
  return Number.isFinite(value.getTime()) ? (withYear ? fullTime : shortTime).format(value) : "—";
}

const formTime = new Intl.DateTimeFormat("sv-SE", {timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit",
  day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23"});

export function beijingInput(value: string | number | Date = Date.now(), precision: "minute" | "second" = "second") {
  const time = formTime.format(new Date(value)).replace(" ", "T");
  return precision === "minute" ? time.slice(0, 16) : time;
}

export function isDay(date: string) {
  const time = Date.parse(date);
  return Number.isFinite(time) && new Date(time).toISOString().slice(0, 10) === date;
}

// Calendar arithmetic on an ISO date stays independent of the browser's time zone.
export function shiftDay(day: string, offset: number) {
  if (!isDay(day) || !Number.isInteger(offset)) return "";
  const result = new Date(Date.parse(day) + offset * 86_400_000);
  return result.getUTCFullYear() >= 1 && result.getUTCFullYear() <= 9999 ? result.toISOString().slice(0,10) : "";
}
