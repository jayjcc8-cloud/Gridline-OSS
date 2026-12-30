export type ActualMatrixDay = {
  date: string;
  observed_mwh: string | null;
  values: readonly (string | null | undefined)[];
};

export const actualHours = Array.from(
  { length: 24 },
  (_, hour) => String(hour).padStart(2, "0") + ":00",
);

const copyNumber = new Intl.NumberFormat("en-US", {
  useGrouping: false,
  minimumFractionDigits: 3,
  maximumFractionDigits: 3,
});

export function clipboardMwh(value: string | null | undefined) {
  if (value == null || !value.trim()) return "";
  if (!Number.isFinite(Number(value))) return value;
  const formatted = copyNumber.format(value as `${number}`);
  return formatted === "-0.000" ? "0.000" : formatted;
}

export function orderActualDays<T extends { date: string }>(days: readonly T[]) {
  return [...days].sort((left, right) => left.date.localeCompare(right.date));
}

export function actualsTsv(days: readonly ActualMatrixDay[]) {
  const ordered = orderActualDays(days);
  const rows = [
    ["时段", ...ordered.map((day) => day.date)],
    ...actualHours.map((hour, index) => [
      hour,
      ...ordered.map((day) => clipboardMwh(day.values[index])),
    ]),
    ["到件日总量", ...ordered.map((day) => clipboardMwh(day.observed_mwh))],
  ];
  return rows.map((row) => row.join("\t")).join("\n");
}
