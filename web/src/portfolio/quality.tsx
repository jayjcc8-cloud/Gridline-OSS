import { useLayoutEffect, useRef, useState } from "react";
import { clock, useQuery } from "../shared/api";
import { marketLink, settlementLink, updatePageQuery, usePageQuery } from "../app/navigation";
import { QueryStatus } from "../shared/query-status";
import { prettyDateTime } from "../shared/time";
import { Ledger } from "../operations/ledger";
import { NegativeNotice, type Negative } from "../operations/negative";
import { endpoint, type Scope } from "../operations/routes";
import { useWindowDays } from "../operations/window";

const reasons = {
  scope: "计量待核",
  absent: "未到件",
  partial: "曲线异常",
  zero: "全天为零",
  outside: "名单外到件",
  unknown: "归属未知",
};
type Issue = {
  user_code: string;
  name: string | null;
  status: keyof typeof reasons;
  missing: number[];
  issue: string | null;
  dates: string[];
};
type Day = {
  day: string;
  members: number | null;
  received: number;
  negative_users: number;
  counts: Record<string, number>;
};
type Assessment = Day & { revision: number; negative: Negative | null; exceptions: Issue[]; cutoff: string; trend: Day[] };

function hasRosterAssessment(day: Day) {
  return day.received > 0 && day.members !== null && day.members > 0;
}

function QualityCalendar({ data, select }: { data: Assessment; select: (value: string) => void }) {
  const calendar = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const el = calendar.current;
    const active = el?.querySelector("button[aria-pressed=true]");
    if (el && active) {
      el.scrollLeft =
        active.getBoundingClientRect().left - el.getBoundingClientRect().left - el.clientWidth / 2 + el.scrollLeft;
    }
  }, [data.day]);
  const fields = {
    名单户数: (r: Day) => r.members,
    市场归档到件: (r: Day) => r.received,
    未到件: (r: Day) => (hasRosterAssessment(r) ? r.counts.absent ?? 0 : null),
    全天为零: (r: Day) => (hasRosterAssessment(r) ? r.counts.zero ?? 0 : null),
    含负值: (r: Day) => (r.received ? r.negative_users : null),
    曲线异常: (r: Day) => (hasRosterAssessment(r) ? r.counts.partial ?? 0 : null),
    计量待核: (r: Day) => (hasRosterAssessment(r) ? r.counts.scope ?? 0 : null),
  };
  return (
    <div ref={calendar} className="ops-scroll ops-calendar">
      <table aria-label="逐日结算质量">
        <thead>
          <tr>
            <th scope="col">日期 · 户数</th>
            {data.trend.map((r) => (
              <th scope="col" key={r.day}>
                <button
                  aria-label={"核查 " + r.day}
                  aria-pressed={r.day === data.day}
                  onClick={() => select(r.day)}
                >
                  {r.day.slice(5).replace("-", "/")}
                </button>
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {Object.entries(fields).map(([field, fn], index) => (
            <tr key={field}>
              <th scope="row">{field}</th>
              {data.trend.map((r) => {
                const n = fn(r);
                return (
                  <td key={r.day} data-selected={r.day === data.day} className={index >= 2 && n ? "ops-warn" : ""}>
                    {n ?? (index === 0 ? "无基准" : "未评")}
                  </td>
                );
              })}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function Quality({ scope, revision }: { scope: Scope; revision: number }) {
  const { days, picker } = useWindowDays(["7", "14", "30"], "7");
  const params = usePageQuery();
  const focus = params.get("focus") || scope.day;
  const input = { ...scope, days, focus, revision: String(revision) };
  const query = useQuery<Assessment>(endpoint("quality", input));
  const [search, setSearch] = useState("");
  const [filter, setFilter] = useState("");
  const [repeat, setRepeat] = useState(false);
  const select = (value: string) => updatePageQuery({ ...input, focus: value });
  const data = query.data;
  const lookup = search.trim().toLowerCase();
  const rosterAssessment = !!data && hasRosterAssessment(data);
  const availableReasons = Object.entries(reasons).filter(([key]) => rosterAssessment ? key !== "unknown" : key === "unknown");
  const activeFilter = availableReasons.some(([key]) => key === filter) ? filter : "";
  const rows = data?.exceptions.filter(
    (r) =>
      (!activeFilter || r.status === activeFilter) &&
      (!repeat || r.dates.length > 1) &&
      (r.user_code + " " + (r.name || "")).toLowerCase().includes(lookup),
  );
  return (
    <>
      <section className="ops-paper">
        <div className="ops-tools">
          <h2>逐日到件与异常</h2>
          {picker}
        </div>
        {!data ? (
          <QueryStatus {...query} loading="正在核对逐日名单与原件…" />
        ) : (
          <>
            <QualityCalendar data={data} select={select} />
            <p className="ops-note">
              到件、负值按全市场统计，名单异常限本盘。缺到件或有效名单时标为「未评」。
            </p>
          </>
        )}
      </section>
      {data && rows && (
        <section className="ops-paper">
          <div className="ops-tools">
            <h2>{data.day} · 待核对明细</h2>
            <a
              href={marketLink(scope.market, {
                view: "rosters",
                portfolio: scope.portfolio,
                day: data.day,
                target: data.day,
              })}
            >
              查看当日名单
            </a>
          </div>
          <NegativeNotice market={scope.market} revision={data.revision} dates={[data]} detail />
          {!data.members && (
            <p className="ops-alert">
              {data.members === null
                ? "缺少当日名单基准。"
                : "当日没有已登记的有效代理关系，请核对续签或新年度名单。"}
              到件归属待核，不能据此认定用户已退出。
            </p>
          )}
          {!data.received ? (
            <p className="ops-alert">修订 {data.revision} 尚无当日结算记录，暂不统计单户缺数。</p>
          ) : (
            <>
              {rosterAssessment && (
                <p className="ops-note">
                  名单内完整非全零 {data.counts.complete || 0} 户，全天为零 {data.counts.zero || 0} 户。名单外到件{" "}
                  {data.counts.outside || 0} 户。
                </p>
              )}
              <div className="ops-tools">
                <input
                  type="search"
                  aria-label="搜索异常用户"
                  placeholder="用户编号或名称"
                  value={search}
                  onChange={(e) => setSearch(e.target.value)}
                />
                <select aria-label="异常类型" value={activeFilter} onChange={(e) => setFilter(e.target.value)}>
                  <option value="">全部 · {data.exceptions.length}</option>
                  {availableReasons.map(([key, label]) => (
                    <option key={key} value={key}>
                      {label} · {data.counts[key] || 0}
                    </option>
                  ))}
                </select>
                <label>
                  <input type="checkbox" checked={repeat} onChange={(e) => setRepeat(e.target.checked)} />
                  同类出现至少 2 天
                </label>
                <span>筛选结果 {rows.length} 户</span>
              </div>
              <Ledger
                key={JSON.stringify([activeFilter, search, repeat, focus])}
                rows={rows}
                empty="当前筛选下没有其他待核对记录"
                headers={["用户", "分类", "窗口内同类天数", "缺失时段或原因", "核对依据"]}
                render={(r) => (
                  <tr key={r.user_code}>
                    <td>
                      {r.name}
                      <small>{r.user_code}</small>
                    </td>
                    <td>{reasons[r.status]}</td>
                    <td>
                      <details>
                        <summary>{r.dates.length} 天</summary>
                        <div className="ops-date-list">
                          {r.dates.map((d) => (
                            <button key={d} disabled={d === data.day} onClick={() => select(d)}>
                              {d.slice(5)}
                            </button>
                          ))}
                        </div>
                      </details>
                    </td>
                    <td>
                      {r.issue || (r.missing.length === 24 ? "全天" : r.missing.map(clock).join("、") || "无")}
                    </td>
                    <td>
                      {r.status === "absent" || r.status === "scope" ? (
                        <a
                          href={marketLink(scope.market, {
                            view: "profiles",
                            user: r.user_code,
                            date: data.day,
                            roster_date: data.day,
                            revision: String(data.revision),
                            hour: String(r.missing[0] ?? 0),
                          })}
                        >
                          查用户档案
                        </a>
                      ) : (
                        <a href={settlementLink(scope.market, data.day, data.revision, r.user_code, r.missing[0] ?? 0)}>
                          查结算原件
                        </a>
                      )}
                    </td>
                  </tr>
                )}
              />
            </>
          )}
        </section>
      )}
      {data && (
        <p className="ops-note">
          逐日名单截止 {prettyDateTime(data.cutoff, true)} · 同类天数含窗口内核查日之后的日期 · 缺数不补零
        </p>
      )}
    </>
  );
}
