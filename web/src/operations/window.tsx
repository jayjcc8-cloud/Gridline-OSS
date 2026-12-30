import { updatePageQuery, usePageQuery } from "../app/navigation";

export function useWindowDays(options: string[], fallback: string) {
  const selected = usePageQuery().get("days") ?? "";
  const days = options.includes(selected) ? selected : fallback;
  const picker = (
    <label>
      统计窗口
      <select value={days} onChange={(e) => updatePageQuery({ days: e.target.value, focus: "" })}>
        {options.map((n) => (
          <option key={n} value={n}>
            近 {n} 天
          </option>
        ))}
      </select>
    </label>
  );
  return { days, picker };
}
