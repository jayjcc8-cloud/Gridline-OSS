import { mwh, useQuery } from "../shared/api";
import { marketLink, updatePageQuery, usePageQuery } from "../app/navigation";
import { QueryStatus } from "../shared/query-status";
import { prettyDateTime } from "../shared/time";
import { Automatic } from "./automatic";
import { ForwardValidation } from "../forward/forward-validation";
import { SelectionReplay } from "./selection-replay";
import { Diagnostics, DayDetail, type Profile, type DailyCurve } from "./diagnostics";
import { Ledger } from "../operations/ledger";
import { NegativeNotice, type Negative } from "../operations/negative";
import { endpoint, type Scope } from "../operations/routes";
import { useWindowDays } from "../operations/window";

type Benchmark = {
  day: string;
  members?: number;
  covered?: number;
  input_revision?: number;
  reason?: string;
  negative?: Negative | null;
  absolute?: string[];
  cutoff?: string;
  excluded?: Record<string, number>;
  references?: { day: string; users: number }[];
  hours?: DailyCurve[];
};
type Result = { rows: Benchmark[]; eligible: number; profiles: Profile[] };
type Review = {
  delivery_date: string;
  candidate_id: string;
  adoption_id: string;
  total_mwh: string;
  complete_hours: number;
  arrived_cells: number;
  expected_cells: number;
  actual_mwh: string | null;
  error_mwh?: string;
  mae?: string;
  hours?: DailyCurve;
  reason?: string;
  negative?: Negative | null;
};
type Summary = { rows: Review[]; complete_days: number; profile: Profile | null };
const methods = ["最近 1 天", "最多 4 天均值"];
const reasons: Record<string, string> = {
  scope: "计量待核",
  absent: "未到件",
  partial: "实绩异常",
  history: "缺合格参考日",
};

function BacktestDay({ row, revision }: { row: Benchmark; revision: number }) {
  if (!row.cutoff) return null;
  const excluded = Object.entries(row.excluded ?? {}).map(([k, n]) => reasons[k] + " " + n + " 户");
  return (
    <DayDetail day={row.day} curves={row.hours} labels={methods}>
      <p>
        资料截止 {prettyDateTime(row.cutoff, true)} · 回放修订 {row.input_revision} · 实绩修订 {revision}
      </p>
      <p>
        可比 {row.covered} / {row.members} 户。
        {excluded.length ? "排除原因按计量、实绩、参考日依次统计，" + excluded.join("，") + "。" : ""}
      </p>
      <p>
        可比户在最多 4 天均值中使用的日期及户数　
        {row.references
          ?.filter((r) => r.users)
          .map((r) => r.day + "（" + r.users + " 户）")
          .join("　") || "无"}
      </p>
    </DayDetail>
  );
}

export function Benchmarks({ scope, revision }: { scope: Scope; revision: number }) {
  const { days, picker } = useWindowDays(["3", "7", "14"], "7");
  const params = usePageQuery();
  const mode = params.get("comparison");
  const processed = params.get("processed")==="1";
  const comparison = mode === "manual" || mode === "rolling" || mode === "forward" ? mode : "weekday";
  const forward = comparison === "forward";
  const query = useQuery<Result>(comparison === "weekday" ? endpoint("benchmarks", { ...scope, days, revision: String(revision) }) : null);
  const data = query.data;
  return (
    <>
      <div className="ops-tools">
        <h2>
          {forward ? "前瞻验证" : comparison === "weekday" ? "同星期滚动回测" : "逐户选日基准"}
          {data && (
            <small>
              可评 {data.eligible} / {days} 天
            </small>
          )}
        </h2>
        <label>验证方式<select value={comparison} onChange={e=>updatePageQuery({comparison:e.target.value})}>
          <option value="forward">前瞻验证</option>
          <option value="weekday">同星期基线</option>
          <option value="manual">逐户选日与人工</option>
          <option value="rolling">逐户选日滚动回测</option>
        </select></label>
        {!forward && comparison !== "weekday" && <label>样本处理<select value={processed?"1":"0"} onChange={e=>updatePageQuery({processed:e.target.value})}>
          <option value="0">原始基准 V1</option><option value="1">加预处理对照</option>
        </select></label>}
        {!forward && picker}
        {!forward && <button className="btn" onClick={() => updatePageQuery({comparison:"forward"})}>前瞻验证</button>}
        {comparison === "weekday" && <Automatic scope={scope} />}
        <Automatic scope={scope} similar />
      </div>
      {forward ? <ForwardValidation scope={scope} /> : comparison !== "weekday" ? <SelectionReplay scope={scope} days={days} revision={revision} mode={comparison} processed={processed}/> : !data ? (
        <QueryStatus {...query} loading="正在逐日回放名单和结算修订…" />
      ) : (
        <>
          <NegativeNotice market={scope.market} revision={revision} dates={data.rows} />
          {data.eligible ? (
            <Diagnostics
              days={data.eligible}
              series={data.profiles.map((profile, i) => ({ name: methods[i], profile }))}
            >
              <p>
                前一日 21:00 冻结名单与结算，向前取 28
                天同星期。仅比较两种方法均有预测且实绩完整的同一批用户。 逐时先汇总再算偏差，日误差为 24
                段偏差绝对值之和。核查实绩使用当前已知名单。
              </p>
            </Diagnostics>
          ) : (
            <p className="ops-alert">所选日期均无法回测，原因见逐日明细。</p>
          )}
          <section className="ops-paper">
            <h2>逐日绝对误差合计 · MWh</h2>
            <Ledger
              rows={data.rows}
              headers={["交付日", "当时修订", "可比户 / 名单", ...methods, "取样与偏差", "实绩"]}
              render={(r) => (
                <tr key={r.day}>
                  <td>{r.day}</td>
                  <td>{r.input_revision ?? "—"}</td>
                  <td>{r.members === undefined ? "—" : r.covered + " / " + r.members}</td>
                  {r.reason ? (
                    <td colSpan={2}>{r.reason}</td>
                  ) : (
                    r.absolute?.map((v, i) => <td key={methods[i]}>{mwh(v)}</td>)
                  )}
                  <td>
                    <BacktestDay row={r} revision={revision} />
                  </td>
                  <td>
                    <a
                      href={marketLink(scope.market, {
                        view: "quality",
                        day: r.day,
                        portfolio: scope.portfolio,
                        revision: String(revision),
                      })}
                    >
                      核查实绩
                    </a>
                  </td>
                </tr>
              )}
            />
          </section>
        </>
      )}
    </>
  );
}

export function Performance({ scope, revision }: { scope: Scope; revision: number }) {
  const mode = usePageQuery().get("mode") === "trial" ? "trial" : "official";
  const { days, picker } = useWindowDays(["7", "14", "30"], "30");
  const query = useQuery<Summary>(
    endpoint("performance", { ...scope, days, mode, revision: String(revision) }),
  );
  const data = query.data;
  return (
    <>
      <div className="ops-tools">
        <h2>逐日采用偏差</h2>
        <select
          aria-label="采用类型"
          value={mode}
          onChange={(e) => updatePageQuery({ mode: e.target.value })}
        >
          <option value="official">正式采用</option>
          <option value="trial">试算采用</option>
        </select>
        {picker}
      </div>
      {!!data?.rows.length && <p className="ops-note">每日末次采用 · 仅评冻结名单 24 段实绩齐全日 · 偏差 = 采用量 − 同户实绩（MWh）</p>}
      {!data ? (
        <QueryStatus {...query} />
      ) : (
        <>
          <NegativeNotice
            market={scope.market}
            revision={revision}
            dates={data.rows.map((r) => ({ day: r.delivery_date, negative: r.negative }))}
          />
          {data.profile && (
            <Diagnostics
              days={data.complete_days}
              series={[{ name: mode === "trial" ? "试算采用" : "正式采用", profile: data.profile }]}
            />
          )}
          {data.rows.length > data.complete_days && (
            <p className="ops-alert">
              共 {data.rows.length} 个采用日，{data.complete_days} 天可评，另有{" "}
              {data.rows.length - data.complete_days} 天待核对或待到件，未计入误差。
            </p>
          )}
          <section className="ops-paper">
            <Ledger
              rows={data.rows}
              headers={[
                "交付日",
                "到件户段 / 应到",
                "完整时段",
                "采用量",
                "同户实绩",
                "偏差",
                "逐时 MAE",
                "明细",
              ]}
              empty={`截至 ${scope.day} 的近 ${days} 天没有${mode === "official" ? "正式" : "试算"}采用记录。可切换采用类型或调整统计截至日。`}
              render={(r) => (
                <tr key={r.adoption_id}>
                  <td>{r.delivery_date}</td>
                  {r.reason ? (
                    <td colSpan={2}>{r.reason}</td>
                  ) : (
                    <>
                      <td>
                        {r.arrived_cells} / {r.expected_cells}
                      </td>
                      <td>{r.complete_hours} / 24</td>
                    </>
                  )}
                  <td>{mwh(r.total_mwh)}</td>
                  <td>{mwh(r.actual_mwh)}</td>
                  <td>{mwh(r.error_mwh)}</td>
                  <td>{mwh(r.mae)}</td>
                  <td>
                    {r.hours && <DayDetail day={r.delivery_date} curves={[r.hours]} labels={["采用量"]} />}{" "}
                    <a
                      href={marketLink(scope.market, {
                        view: "reports",
                        report: "review",
                        candidate: r.candidate_id,
                        adoption_id: r.adoption_id,
                        revision: String(revision),
                      })}
                    >
                      复盘日报
                    </a>
                  </td>
                </tr>
              )}
            />
          </section>
        </>
      )}
    </>
  );
}
