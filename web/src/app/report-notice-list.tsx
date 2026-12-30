import { dedupeNotices, type ReportNotice } from "./report-notices";
import "./report-notices.css";

type DetailsOptions = {
  readonly summary: string;
  readonly open?: boolean;
};

/**
 * Shared business-notice presentation. Callers provide already-converted facts;
 * this component never reads markets, responses or fields by itself.
 */
export function ReportNotices({ notices, label = "业务提示", details, className = "" }: {
  notices: readonly ReportNotice[];
  label?: string;
  details?: DetailsOptions;
  className?: string;
}) {
  const visible = dedupeNotices(notices);
  if (!visible.length) return null;
  const list = <ul className="report-notices" role="status" aria-label={label}>
    {visible.map(item => <li key={item.key} className="report-notice" data-reason={item.reason} data-tone={item.tone}>
      {item.text}
    </li>)}
  </ul>;
  if (details) {
    return <details className={("report-notice-details " + className).trim()} open={details.open}>
      <summary>{details.summary}（{visible.length}）</summary>{list}
    </details>;
  }
  return <div className={("report-notice-panel " + className).trim()}>{list}</div>;
}
