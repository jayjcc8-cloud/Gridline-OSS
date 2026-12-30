const decimal = /^(?:\+|-)?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)$/;
const grouped = /^(?:\+|-)?[0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]*)?$/;

// Match the API's decimal format without converting metered values to binary floats.
export const mwhInputPattern = decimal.source.slice(1, -1);

function canonicalMwh(value: string | null) {
  if (value === null || value === "") return null;
  if (!decimal.test(value)) return value;
  const [integral, fraction = ""] = value.replace(/^[+-]/, "").split(".");
  const whole = integral.replace(/^0+/, "") || "0";
  const tail = fraction.replace(/0+$/, "");
  const magnitude = tail ? `${whole}.${tail}` : whole;
  return value.startsWith("-") && magnitude !== "0" ? "-" + magnitude : magnitude;
}

export function sameMwh(a: string | null, b: string | null) {
  return a === b || canonicalMwh(a) === canonicalMwh(b);
}

export function readHourlyPaste(text: string, startHour: number): string[] {
  // Excel appends a record terminator. Preserve blank cells at either end of a selection.
  const rows = text.replace(/\r\n?/g, "\n").replace(/\n$/, "").split("\n");
  if (rows.length > 1 && rows.some(row => row.includes("\t"))) {
    throw new Error("请复制单行或单列电量，移除日期、时段和表头。");
  }
  const cells = rows.length === 1 ? rows[0].split("\t") : rows;
  if (startHour + cells.length > 24) {
    throw new Error(`粘贴的 ${cells.length} 段超出当天范围。全天 24 段请从 00:00 开始。`);
  }
  return cells.map((cell, index) => {
    const raw = cell.trim();
    const hour = String(startHour + index).padStart(2, "0") + ":00";
    if (!raw) throw new Error(`${hour} 的单元格为空，请补齐后重新粘贴。`);
    const value = grouped.test(raw) ? raw.replaceAll(",", "") : raw;
    if (!decimal.test(value)) throw new Error(`${hour} 的电量格式无效，请粘贴十进制数值。`);
    return value;
  });
}
