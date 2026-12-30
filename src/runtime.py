"""Bind local resources to this source checkout."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import json
from tempfile import NamedTemporaryFile
from hashlib import sha256
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
READ_ONLY = ContextVar("gridline_read_only", default=False)


def windows_install():
    """An installed runtime cannot select a source checkout's database."""
    return os.name == "nt" and Path(sys.executable).resolve() == ROOT / "python/python.exe"


@dataclass(frozen=True)
class Runtime:
    project: str
    db_port: int
    mirror: bool = False

    @classmethod
    def for_root(cls, root, *, mirror=False):
        if mirror:
            return cls("power-trading-workbench", 55439, mirror=True)
        identity = sha256(os.fsencode(root.resolve())).hexdigest()[:12]
        return cls(f"gridline-{identity}", 20000 + int(identity[:6], 16) % 20000)

    def compose(self, *args):
        if self.mirror:
            raise RuntimeError("只读副本不能管理本机数据库")
        return ["docker", "compose", "--project-name", self.project, "--file", "compose.yaml", *args]

    def require_automation(self, root):
        marker = root / ".local/automation-root"
        if (self.mirror or not marker.is_file() or marker.is_symlink()
                or marker.read_text(encoding="utf-8").strip() != str(root.resolve())):
            raise RuntimeError("当前目录未启用定时更新，请核对 .local/automation-root")


runtime = Runtime.for_root(ROOT, mirror=os.environ.get("WORKBENCH_MIRROR") == "1")


@contextmanager
def exclusive_lock(path):
    if path.is_symlink():
        raise ValueError(f"锁文件不能指向其他位置 {path}")
    with path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            # Byte-range locks may extend past EOF. Always lock the same byte.
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield


def research_packages(root):
    return root / ".local/load-ml/cpu" / ("Lib/site-packages" if os.name == "nt" else "lib/python3.12/site-packages")


def check_write_paths(root):
    if runtime.mirror:
        raise RuntimeError("只读副本不可执行本机写入任务")
    for name in (".local", ".local/db-password", "private-data"):
        path = root.resolve() / name
        if path.resolve() != path:
            raise RuntimeError(f"写入目录或凭据指向其他位置，请核对 {path}")


@contextmanager
def data_sync_lock(root):
    check_write_paths(root)
    with exclusive_lock(root / ".local/data-sync.lock"):
        yield


def save_json(path, data):
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete_on_close=False) as tmp:
        json.dump(data, tmp, ensure_ascii=False, allow_nan=False, indent=2)
        tmp.flush()
        os.fsync(tmp.fileno())
        tmp.close()  # Windows cannot replace an open file.
        os.replace(tmp.name, path)
