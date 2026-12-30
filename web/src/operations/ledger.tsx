import { useState } from "react";
import type { ReactNode } from "react";

export function Ledger<T>({
  headers,
  rows,
  render,
  empty = "当前条件下没有记录",
}: {
  headers: string[];
  rows: readonly T[];
  render: (row: T) => ReactNode;
  empty?: string;
}) {
  const [index, setIndex] = useState(0);
  const size = 40;
  const last = Math.max(0, Math.ceil(rows.length / size) - 1);
  const page = Math.min(index, last);
  if (!rows.length) return <p className="ops-empty">{empty}</p>;
  return (
    <>
      <div className="ops-scroll">
        <table>
          <thead>
            <tr>
              {headers.map((h) => (
                <th key={h} scope="col">
                  {h}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>{rows.slice(page * size, page * size + size).map(render)}</tbody>
        </table>
      </div>
      {last > 0 && (
        <div className="ops-pagination">
          <span>共 {rows.length} 条</span>
          <button className="btn" disabled={!page} onClick={() => setIndex(page - 1)}>
            上一页
          </button>
          <span>
            {page + 1} / {last + 1}
          </span>
          <button className="btn" disabled={page === last} onClick={() => setIndex(page + 1)}>
            下一页
          </button>
        </div>
      )}
    </>
  );
}
