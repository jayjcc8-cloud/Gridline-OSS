"""Inspect or synchronize the team data platform snapshot manually."""

import argparse
from datetime import datetime
import json

from .. import cloud_sync, primary
from ..local_db import local_connection
from ..portfolio import hainan_contracts
from ..runtime import ROOT, check_write_paths, exclusive_lock, runtime
from .client import DEFAULT_AUTH, load_target
from .datasets import SPECS
from .store import snapshot
from .sync import import_file, sync_all


def authorize(target):
    """Send the target header only, over the verified administrative channel."""
    headers = {k: v for k, v in target.headers if k.lower() == "authorization"}
    if len(headers) != 1:
        raise ValueError("需要唯一的平台 Authorization")
    payload = json.dumps(dict(target=dict(base_url=target.base_url, headers=headers))).encode()
    helper = (ROOT / "deploy/rotate_upstream_auth.py").read_text(encoding="utf-8")
    primary.run("/opt/gridline-collector/.venv/bin/python", "-B", "-c", helper, input_bytes=payload)
    print("服务器授权校验通过，开始同步海南上游", flush=True)
    from ..update_data import sync_upstream
    try:
        print(sync_upstream())
    except RuntimeError:
        raise RuntimeError("授权已更新，补采结果待核对。请先检查采集记录。") from None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    auth = commands.add_parser("authorize", help="校验新授权、更新服务器并同步海南上游")
    source = auth.add_mutually_exclusive_group()
    source.add_argument("--from-local", dest="interactive", action="store_false",
                        help="使用本机已配置的目标平台授权（默认）")
    source.add_argument("--interactive", action="store_true", help="仅在明确要求手动登录时打开授权窗口")
    auth.set_defaults(interactive=False)
    sync = commands.add_parser("sync", help="低频读取上游并写入不可变快照")
    sync.add_argument("--only", nargs="+", choices=[spec.key for spec in SPECS])
    sync.add_argument("--interval", type=float, default=3.0, help="相邻上游请求的间隔秒数，默认 3")
    sync.add_argument("--auth", default=DEFAULT_AUTH, help="认证文件路径")
    backfill = commands.add_parser("import-file", help="从已取得的上游原文件补录/恢复快照，不联网")
    backfill.add_argument("dataset", choices=[spec.key for spec in SPECS])
    backfill.add_argument("path")
    backfill.add_argument("--fetched-at", help="原始获取时间（ISO 8601）；省略时使用文件修改时间")
    commands.add_parser("status", help="只读查看当前快照")
    commands.add_parser("roster", help="从本机已接收的两年合同增量登记海南预测名单，不联网")
    args = parser.parse_args(argv)
    if args.action == "status":
        snap = snapshot(local_connection())
        relay = cloud_sync.status()
        print(json.dumps({"datasets": snap["datasets"], "customer_days": len(snap["customer_hourly"]),
                          "market_days": len(snap["market_hourly"]),
                          **({"replication": {k: relay.get(k) for k in ("received_at", "failed", "hainan_roster")}}
                             if relay else {}),
                          "contracts": {year: len(rows) for year, rows in snap["retail_contracts"].items()}},
                         ensure_ascii=False, indent=2))
        return
    check_write_paths(ROOT)
    if args.action == "roster":
        if runtime.mirror or (primary.CONFIG and not primary.local_business()):
            parser.error("仅可在本机业务库登记预测名单")
        result = hainan_contracts.refresh(local_connection())
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if result["status"] == "held":
            raise SystemExit(1)
        return
    if args.action == "authorize":
        if runtime.mirror or not primary.CONFIG:
            raise RuntimeError("仅主库管理端可以更新服务器授权")
        if args.interactive:
            from .login import interactive
            interactive(authorize)
        else:
            authorize(load_target())
        return
    if primary.local_business() and args.action == "import-file":
        parser.error("上游批次由云端统一编号，请在采集端导入")
    if primary.CONFIG and args.action == "sync":
        if args.only or args.auth != DEFAULT_AUTH or args.interval != 3.0:
            parser.error("主库模式由服务器统一采集，不支持本机覆盖下载参数")
        from ..update_data import sync_upstream
        print(sync_upstream())
        return
    if runtime.mirror:
        raise SystemExit("只读副本不可执行上游同步")
    with exclusive_lock(ROOT / ".local/data-sync.lock"), exclusive_lock(
        ROOT / ".local/upstream-sync.lock"
    ):
        if args.action == "import-file":
            fetched_at = datetime.fromisoformat(args.fetched_at) if args.fetched_at else None
            if fetched_at is not None and fetched_at.utcoffset() is None:
                raise SystemExit("--fetched-at 必须带时区")
            results = [import_file(local_connection(), args.dataset, args.path, fetched_at=fetched_at)]
        else:
            results = sync_all(local_connection(), auth_path=args.auth, only=args.only, min_interval=args.interval)
        roster = hainan_contracts.after_download(local_connection(), results)
    print(json.dumps({"synced_at": datetime.now().astimezone().isoformat(), "results": results,
                      **({"hainan_roster": roster} if roster else {})},
                     ensure_ascii=False, indent=2))
    if any(item["status"] == "failed" for item in results):
        raise SystemExit(1)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, ValueError, OSError) as error:
        raise SystemExit(f"上游同步失败：{error}") from error
