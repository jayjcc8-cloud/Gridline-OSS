import { marketInfo } from "../app/markets";
import { useState } from "react";
import { mirror, send, useQuery, useUserNames } from "../shared/api";
import { ArchiveDatePicker } from "../shared/archive-date-picker";
import { Dialog, useFormAction, useUnsavedChanges } from "../shared/forms";
import { updatePageQuery, usePageQuery } from "../app/navigation";
import { QueryStatus } from "../shared/query-status";
import { baselinePacket } from "./roster-paste";
import { beijingInput, prettyDateTime } from "../shared/time";
import { Ledger } from "../operations/ledger";
import { endpoint } from "../operations/routes";
import type { Scope } from "../operations/routes";

const labels = { added: "新增覆盖", removed: "不再覆盖", changed: "关系变更", same: "无变化" };
type Relation = {
  relation_id: string;
  scope: string;
  valid_from: string;
  valid_to: string | null;
  version: number;
  batch_id: string;
};
type Member = {
  user_code: string;
  status: keyof typeof labels;
  before: Relation[];
  after: Relation[];
  issue: string | null;
};
type Comparison = { before: number | null; after: number | null; issues: number; rows: Member[] };
type Overview = Comparison & {
  baseline: string | null;
  cutoff: string;
  sources: { batch_id: string; evidence: string; known_at: string }[];
};
type Preview = Comparison & {
  status: "preview";
  token: string;
  batch_id: string;
  records: number;
  evidence: string;
  known_at: string;
};
type Receipt = { status: "unchanged" | "imported"; batch_id: string; records: number };

function Relations({ items }: { items: Relation[] }) {
  return items.length ? (
    <details>
      <summary>{items.map((r) => r.valid_from + " 至 " + (r.valid_to || "未定")).join("、")}</summary>
      {items.map((r, i) => (
        <p key={i}>
          {r.relation_id} · 修订 {r.version}
          <br />
          {r.scope} · {r.batch_id}
        </p>
      ))}
    </details>
  ) : (
    <>—</>
  );
}

function Changes({ data, names }: { data: Comparison; names?: Record<string, string> }) {
  const [search, setSearch] = useState("");
  const [filter, setFilter] = useState("");
  const rows = data.rows.filter(
    (r) =>
      (!filter || (filter === "issues" ? r.issue : r.status === filter)) &&
      (r.user_code + " " + (names?.[r.user_code] || "")).toLowerCase().includes(search.trim().toLowerCase()),
  );
  return (
    <>
      <div className="ops-summary">
        <div>
          原名单<strong>{data.before ?? "无基准"}</strong>
        </div>
        <div>
          核对日名单<strong>{data.after ?? "无基准"}</strong>
        </div>
        <div>
          新增覆盖<strong>{data.rows.filter((r) => r.status === "added").length}</strong>
        </div>
        <div>
          不再覆盖<strong className="ops-warn">{data.rows.filter((r) => r.status === "removed").length}</strong>
        </div>
        <div>
          计量待核<strong>{data.issues}</strong>
        </div>
      </div>
      {data.after === 0 && (
        <p className="ops-alert">核对日没有有效关系。请核对到期、续签及新基准，不能据此认定用户已退出。</p>
      )}
      {data.before === null && (
        <p className="ops-alert">原名单无可用基准。新增覆盖仅表示此次可见，不能据此认定新签。</p>
      )}
      <div className="ops-tools">
        <input
          type="search"
          aria-label="搜索用户"
          placeholder="用户编号或名称"
          value={search}
          onChange={(e) => setSearch(e.target.value)}
        />
        <select aria-label="名单变化" value={filter} onChange={(e) => setFilter(e.target.value)}>
          <option value="">全部关系</option>
          {Object.entries(labels).map(([key, text]) => (
            <option key={key} value={key}>
              {text}
            </option>
          ))}
          <option value="issues">计量待核</option>
        </select>
        <small>生效日含当日，结束日不含当日</small>
      </div>
      <Ledger
        key={search + ":" + filter}
        headers={["用户", "变化", "原有效期", "核对日有效期", "计量检查"]}
        rows={rows}
        render={(r) => (
          <tr key={r.user_code}>
            <td>
              {names?.[r.user_code]}
              <small>{r.user_code}</small>
            </td>
            <td className={r.status === "removed" ? "ops-warn" : ""}>{labels[r.status]}</td>
            <td>
              <Relations items={r.before} />
            </td>
            <td>
              <Relations items={r.after} />
            </td>
            <td>{r.issue || (r.after.length ? "已对齐" : "—")}</td>
          </tr>
        )}
      />
    </>
  );
}

function Import({
  scope,
  target,
  close,
  saved,
}: {
  scope: Scope;
  target: string;
  close: () => void;
  saved: (receipt: Receipt) => void;
}) {
  const [paste,setPaste]=useState(true);
  const [batch,setBatch]=useState(""), [evidence,setEvidence]=useState(""), [text,setText]=useState("");
  const [known,setKnown]=useState("");
  const [verified, setVerified] = useState(false);
  const [file, setFile] = useState<File>();
  const [preview, setPreview] = useState<Preview>();
  const { market, portfolio } = scope;
  function downloadTemplate(change: boolean) {
    const meterScope = marketInfo(market)?.meter_scope;
    if (!meterScope) throw Error("当前市场尚未配置计量范围");
    const packet = {
      market,
      portfolio,
      batch_id: "",
      kind: change ? "change" : "baseline",
      ...(change ? { baseline_id: "" } : { baseline_date: target }),
      known_at: "",
      known_at_evidence: "",
      evidence: "",
      records: [
        {
          relation_id: "",
          version: 1,
          user_code: "",
          scope: meterScope,
          valid_from: target,
          valid_to: null,
          source_row: "",
          cancelled: false,
        },
      ],
    };
    const url = URL.createObjectURL(new Blob([JSON.stringify(packet, null, 2)], { type: "application/json" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = change ? "roster-change.json" : "roster.json";
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
  useUnsavedChanges(!!file || !!text);
  const { busy, error, submit } = useFormAction("导入失败", async () => {
    if (!paste && (!file || file.size > 5_000_000)) throw Error("请选择 5 MB 以内的名单 JSON 文件");
    const packet=paste ? baselinePacket(market,portfolio,marketInfo(market)?.meter_scope ?? "",target,batch,evidence,known,text)
      : await file!.text();
    const payload = { market, portfolio, target, packet };
    const result = preview
      ? await send<Receipt>("/api/operations/rosters/confirm", { ...payload, token: preview.token })
      : await send<Preview | Receipt>("/api/operations/rosters/preview", payload);
    if (result.status === "preview") {
      setVerified(false);
      setPreview(result);
    } else saved(result);
  });
  return (
    <Dialog title="导入代理名单" close={close} busy={busy} className="ops ops-dialog">
      <form className="dialog-body" onSubmit={submit}>
        <p>
          {portfolio} · 核对 {target} 当天导入前后的关系
        </p>
        <fieldset disabled={busy || !!preview} className="roster-input">
          <div className="ops-tools">
            <label><input type="radio" name="source" checked={paste} onChange={()=>setPaste(true)}/> 从 Excel 粘贴全量名单</label>
            <label><input type="radio" name="source" checked={!paste} onChange={()=>setPaste(false)}/> 导入 JSON 文件</label>
          </div>
          {paste ? <>
            <p>基准日为 {target}。请复制四列，不含表头。编号请保留为文本，日期用 YYYY-MM-DD。结束日是首个无效日，可留空。</p>
            <div className="ops-tools">
              <label>批次号<input required value={batch} onChange={e=>setBatch(e.target.value)}/></label>
              <label>获知时间（北京时间）<input required type="datetime-local" step="1" value={known} onChange={e=>setKnown(e.target.value)}/></label>
              <button type="button" className="btn" onClick={()=>setKnown(beijingInput())}>填入当前时间</button>
            </div>
            <label>名单原件与获知时间依据<input required value={evidence} onChange={e=>setEvidence(e.target.value)}/></label>
            <label>关系编号　用户编号　生效日　结束日
              <textarea required rows={5} value={text} placeholder="从 Excel 复制后粘贴到这里" onChange={e=>setText(e.target.value)}/>
            </label>
          </> : <>
        <details>
          <summary>下载模板与填写说明</summary>
          <div className="ops-tools">
            <button className="btn" type="button" onClick={() => downloadTemplate(false)}>
              全量基准模板
            </button>
            <button className="btn" type="button" onClick={() => downloadTemplate(true)}>
              变更批次模板
            </button>
          </div>
          <p>
            填写批次号、带时区的获知时间、凭据和原件行号。变更引用全量批次号，同一关系更新时沿用关系编号并提高修订号。结束日为第一个无效日。
          </p>
        </details>
        <label>
          全量基准或变更批次（roster.json）
          <input
            type="file"
            accept=".json"
            required
            disabled={busy}
            onChange={(e) => {
              setFile(e.target.files?.[0]);
              setPreview(undefined);
            }}
          />
        </label>
          </>}
        </fieldset>
        {preview && (
          <>
            <p>
              批次 {preview.batch_id} · 共 {preview.records} 条关系 · 获知于{" "}
              {prettyDateTime(preview.known_at, true)}
            </p>
            <p>依据为 {preview.evidence}</p>
            <Changes data={preview} />
            <label>
              <input type="checkbox" required checked={verified} onChange={(e) => setVerified(e.target.checked)} />{" "}
              已核对原件及生效区间，确认登记整批关系。上表仅比较所选日期。
            </label>
          </>
        )}
        {error && (
          <p role="alert" className="notice error">
            {error}
          </p>
        )}
        <footer>
          {preview && (
            <button type="button" className="btn" disabled={busy} onClick={() => setPreview(undefined)}>
              重新核对
            </button>
          )}
          <button
            className="btn primary"
            disabled={busy || (!paste && !file) || !!preview?.issues || (!!preview && !verified)}
          >
            {preview ? "确认导入" : "预览名单变化"}
          </button>
        </footer>
      </form>
    </Dialog>
  );
}

function nextMonth(day: string) {
  const date = new Date(day + "T00:00:00Z");
  if (Number.isNaN(date.getTime()) || day.startsWith("9999-12")) return day;
  date.setUTCMonth(date.getUTCMonth() + 1, 1);
  return date.toISOString().slice(0, 10);
}

export function Rosters({ scope, revision, refresh }: { scope: Scope; revision?: number; refresh: () => void }) {
  const target = usePageQuery().get("target") || nextMonth(scope.day);
  const query = useQuery<Overview>(endpoint("rosters", { ...scope, target }));
  const { names } = useUserNames(scope.market, revision);
  const [open, setOpen] = useState(false);
  const [receipt, setReceipt] = useState<Receipt>();
  const data = query.data;
  return (
    <>
      <div className="ops-tools">
        <ArchiveDatePicker label="核对日" value={{ start: target, end: target }}
          onChange={({ start: value }) => updatePageQuery({ target: value })} />
        <button className="btn" onClick={() => updatePageQuery({ target: nextMonth(scope.day) })}>
          下月首日
        </button>
        <button className="btn primary" disabled={mirror} onClick={() => setOpen(true)}>
          导入名单
        </button>
      </div>
      {receipt && (
        <p className="ops-success" role="status">
          {receipt.batch_id} · {receipt.records} 条关系 ·{" "}
          {receipt.status === "imported" ? "已导入" : "批次已存在，未重复写入"}
        </p>
      )}
      {!data ? (
        <QueryStatus {...query} />
      ) : (
        <>
          <section className="ops-paper">
            <Changes key={target} data={data} names={names} />
          </section>
          <details className="batch">
            <summary>
              核对依据 · {data.baseline || "无基准"} · 截至 {prettyDateTime(data.cutoff, true)}
            </summary>
            {data.sources.map((s) => (
              <p key={s.batch_id}>
                {s.batch_id} · {prettyDateTime(s.known_at, true)} 获知 · {s.evidence}
              </p>
            ))}
          </details>
        </>
      )}
      {open && (
        <Import key={target}
          scope={scope}
          target={target}
          close={() => setOpen(false)}
          saved={(r) => {
            setOpen(false);
            setReceipt(r);
            refresh();
            query.retry();
          }}
        />
      )}
    </>
  );
}
