"""One-shot admin helper run over verified SSH. Only the candidate arrives on stdin."""

import json
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile

if __name__ == "__main__":
    os.chdir("/opt/gridline-collector")
    sys.path.insert(0, os.getcwd())

from src.runtime import exclusive_lock
from src.upstream.client import UpstreamClient, UpstreamError, load_target, parse_target
from src.upstream.platform import JOBS, completed_at


def install(path, candidate):
    if path.resolve() != path or path.parent.stat().st_mode & 0o077:
        raise ValueError("服务器认证目录权限异常")
    with exclusive_lock(path.parent / ".auth.lock"):
        previous = load_target(path)
        target = parse_target(candidate)
        if target.base_url != previous.base_url:
            raise ValueError("平台地址不一致")
        if len(target.headers) != 1 or target.headers[0][0].lower() != "authorization":
            raise ValueError("只接受平台授权")
        rows = UpstreamClient(target).job_status()
        for job in JOBS:
            completed_at(rows, job)
        if target == previous:
            return
        with NamedTemporaryFile(dir=path.parent, delete_on_close=False) as out:
            out.write(json.dumps(dict(target=dict(base_url=target.base_url, headers=dict(target.headers)))).encode())
            out.flush()
            os.fsync(out.fileno())
            if load_target(out.name) != target:
                raise ValueError("临时文件验证失败")
            os.replace(out.name, path)


if __name__ == "__main__":
    try:
        install(Path("/etc/gridline-collector/auth"), sys.stdin.read())
    except (OSError, ValueError, UpstreamError):
        raise SystemExit("新授权未通过平台或海南任务校验，或文件写入失败。请核对授权及服务器配置。") from None
