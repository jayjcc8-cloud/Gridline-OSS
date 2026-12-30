type Props = { error?: string; retry: () => void; loading?: string; retryLabel?: string; title?: string };

export function QueryStatus({error, retry, loading = "正在读取预测资料…", retryLabel = "重新读取", title}: Props) {
  return <>{title && <div className="panel-head"><h2>{title}</h2></div>}
    <p className={error ? "notice error" : "notice"} role={error ? "alert" : "status"}>
      {error || loading} {error && <button type="button" onClick={retry}>{retryLabel}</button>}
    </p></>;
}
