"""Send a complete recovery point to a private staging directory on the collector."""

import json
import os
import re
import shlex
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory, TemporaryFile

from . import primary, recovery
from .local_db import local_connection
from .runtime import ROOT, exclusive_lock, runtime

REMOTE = "/opt/gridline-db/mac-backups"
STATUS = primary.DIRECTORY / "backup.json"
_IDENTIFIER = re.compile("[0-9a-f]{64}")


def _recent_backup(now):
    # A missing or invalid local receipt must not block the next backup.
    try:
        receipt = json.loads(STATUS.read_text(encoding="utf-8"))
        captured = datetime.fromisoformat(receipt["captured_at"])
        verified = datetime.fromisoformat(receipt["verified_at"])
        return (_IDENTIFIER.fullmatch(receipt["identifier"]) is not None
                and now - timedelta(hours=6) < captured <= verified <= now)
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _interrupted(stderr):
    detail = stderr.lower()
    return any(message in detail for message in
               (b"timed out", b"not responding", b"connection reset", b"broken pipe"))


def _retry(attempt):
    print(f"备份连接中断，稍后重试同一快照（{attempt}/2）", file=sys.stderr, flush=True)
    time.sleep(10 * attempt)


def _previous(helper):
    for attempt in range(1, 4):
        with TemporaryFile() as result, TemporaryFile() as error:
            try:
                primary.run("python3", "-c", helper, stdout=result, stderr=error)
            except RuntimeError:
                error.seek(0)
                if attempt == 3 or not _interrupted(error.read()):
                    raise
                _retry(attempt)
                continue
            result.seek(0)
            return result.read().decode().strip()


def _transfer(command):
    # Retry only a transport interruption. SSH auth and publication each fail closed.
    for attempt in range(1, 4):
        result = subprocess.run(command, stdin=subprocess.DEVNULL, stderr=subprocess.PIPE)
        if not result.returncode:
            return
        interrupted = result.returncode in (30, 35) or (
            result.returncode in (10, 12, 255) and _interrupted(result.stderr)
        )
        # Both argv and SSH diagnostics can contain private pairing details.
        if not interrupted or attempt == 3:
            reason = "网络中断" if interrupted else "请检查 SSH 身份、权限与备份目录"
            raise RuntimeError(f"备份传输失败（rsync 退出码 {result.returncode}，{reason}）")
        _retry(attempt)


def upload(archive):
    if not primary.local_business() or not _IDENTIFIER.fullmatch(archive.name):
        raise ValueError("请核对本机主库与备份编号")
    helper = (ROOT / "deploy/verify_mac_backup.py").read_text(encoding="utf-8")
    previous = _previous(helper)
    args = ["rsync", "-r", "--checksum", "--delete-after", "--timeout=180",
            "-e", shlex.join([*primary.ssh_args(), "-C"]),
            "--rsync-path=" + primary.identity_guard() + " && umask 077 && rsync"]
    if previous:
        if not _IDENTIFIER.fullmatch(previous):
            raise ValueError("云端恢复点编号不正确")
        args.append("--link-dest=" + REMOTE + "/" + previous)
    # No --inplace. Changed files must never mutate an earlier hard-linked snapshot.
    _transfer([*args, str(archive) + "/", primary.CONFIG["host"] + ":" + REMOTE + "/.incoming/"])
    primary.run("python3", "-c", helper, archive.name)
    info = json.loads((archive / "manifest.json").read_text(encoding="utf-8"))
    with NamedTemporaryFile(mode="w", dir=STATUS.parent, delete=False) as f:
        json.dump({"identifier": archive.name, "captured_at": info["captured_at"],
                   "verified_at": datetime.now(UTC).isoformat()}, f)
    Path(f.name).replace(STATUS)


def main():
    runtime.require_automation(ROOT)
    if not primary.local_business():
        raise RuntimeError("尚未切换至本机业务库")
    os.umask(0o077)
    with exclusive_lock(primary.DIRECTORY / "backup.lock"):
        if _recent_backup(datetime.now(UTC)):
            return
        with TemporaryDirectory(dir=primary.DIRECTORY) as temp:
            identifier = recovery.create(ROOT, local_connection(), directory=Path(temp))
            upload(Path(temp) / identifier)
            print(identifier)


if __name__ == "__main__":
    main()
