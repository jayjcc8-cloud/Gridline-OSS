"""Verify a Mac recovery point before publishing it. Run on the paired server via SSH."""

import hashlib
import json
from pathlib import Path
import re
import shutil
import sys


def snapshots(root):
    return sorted((p for p in root.iterdir() if re.fullmatch("[0-9a-f]{64}", p.name)
                   and not p.is_symlink() and p.is_dir() and (p / "manifest.json").is_file()),
                  key=lambda p: p.stat().st_mtime_ns, reverse=True)


def verify(folder, identifier):
    if folder.is_symlink() or any(p.is_symlink() for p in folder.rglob("*")):
        raise ValueError("备份中不允许符号链接")
    manifest = json.loads((folder / "manifest.json").read_text())
    data = json.dumps(manifest, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    if hashlib.sha256(data.encode()).hexdigest() != identifier:
        raise ValueError("备份清单与编号不符")
    actual = {}
    for path in (folder / "payload").rglob("*"):
        if not path.is_dir():
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            actual[str(path.relative_to(folder / "payload"))] = digest
    if "database.dump" not in actual or actual != manifest["files"]:
        raise ValueError("备份文件缺失或指纹不符")


def publish(root, identifier):
    incoming = root / ".incoming"
    verify(incoming, identifier)
    target = root / identifier
    if target.exists():
        verify(target, identifier)
        return
    incoming.rename(target)
    # Only retire completed snapshots in this dedicated directory after a successful publish.
    for old in snapshots(root)[28:]:
        if old != target:
            shutil.rmtree(old)


if __name__ == "__main__":
    root = Path("/opt/gridline-db/mac-backups")
    root.mkdir(mode=0o700, exist_ok=True)
    if root.resolve() != root or (root / ".incoming").is_symlink():
        raise ValueError("备份目录不允许符号链接")
    if len(sys.argv) == 1:
        (root / ".incoming").mkdir(mode=0o700, exist_ok=True)
        recent = snapshots(root)
        print(recent[0].name if recent else "")
    else:
        publish(root, sys.argv[1])
