"""Pin the business writer independently from the paired cloud collector."""

import json
import os
import re
import shlex
import subprocess
import sys
from ipaddress import IPv4Address

from psycopg.conninfo import make_conninfo

from .runtime import ROOT, runtime

DIRECTORY = ROOT / ".local/primary-db"
ACTIVE = DIRECTORY / "active.json"


def _read(path):
    if path.resolve() != path or path.stat().st_mode & 0o077:
        raise ValueError("请使用本目录的主库配置和凭据，文件权限须为 0600")
    return path.read_text(encoding="utf-8").strip()


def settings(path):
    if runtime.mirror:
        return None
    try:
        path.lstat()
    except FileNotFoundError:
        return None
    data = json.loads(_read(path))
    if (not isinstance(data, dict) or type(data.get("port")) is not int or not 1024 <= data["port"] <= 65535
            or data["port"] == runtime.db_port or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.@-]*", data.get("host", ""))
            or not data.get("key", "").startswith("/") or not re.fullmatch("[a-f0-9]{64}", data.get("machine_sha256", ""))):
        raise ValueError("主库配置无效，请核对隧道和服务器身份")
    if data.get("business_database", "cloud") not in ("cloud", "gridline_business"):
        raise ValueError("未知业务库，请核对主库切换配置")
    if "ssh_fallback_interface" in data:
        if sys.platform != "darwin" or not re.fullmatch(r"en[0-9]+", str(data["ssh_fallback_interface"])):
            raise ValueError("SSH 备用接口仅支持本机物理网卡")
        try:
            IPv4Address(data["host"].split("@")[-1])
        except ValueError:
            raise ValueError("SSH 备用接口需要固定的已配对 IPv4 地址") from None
    return data


# Switching the target requires a process restart, including the connection pool.
CONFIG = settings(ACTIVE)


def local_business():
    return bool(CONFIG and CONFIG.get("business_database") == "gridline_business")


def replication_status(path=None):
    """Read the last committed receive without importing sync or schedule writers."""
    if not local_business():
        return None
    try:
        record = json.loads((path or DIRECTORY / "replication.json").read_text(encoding="utf-8"))
        if isinstance(record, dict) and "received_at" in record and isinstance(record.get("failed"), bool):
            return record
    except (OSError, ValueError):
        pass
    return {"received_at": None, "failed": True}


def connection():
    """Cloud only. After cutover this connection must never write business data."""
    password = _read(DIRECTORY / "password")
    if not password:
        raise ValueError("未设置主库凭据")
    # Manual and scheduled collector reads use the same tunnel. Only the
    # background receiver retries a dropped handshake, never a transaction.
    timeout = 30 if local_business() or os.environ.get("GRIDLINE_BACKGROUND_SYNC") == "1" else 8
    return make_conninfo(host="127.0.0.1", port=CONFIG["port"], dbname="workbench", user="workbench",
                         password=password, connect_timeout=timeout,
                         options="-c default_transaction_read_only=on -c statement_timeout=60000" if local_business() else None,
                         application_name="gridline-mac", sslmode="disable")


def ssh_args(config=None, *, tunnel=False):
    config = config or CONFIG
    args = ["/usr/bin/ssh" if tunnel else "ssh", "-T", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes",
            "-oIdentitiesOnly=yes", "-oConnectTimeout=10", "-oServerAliveCountMax=3", "-i", config["key"]]
    if tunnel:
        args += ["-C", "-oExitOnForwardFailure=yes", "-oServerAliveInterval=10"]
    else:
        args.append("-oServerAliveInterval=20")
    if config.get("ssh_fallback_interface"):
        proxy = shlex.join([str(ROOT / ".venv/bin/python"), "-IB", str(ROOT / "src/primary_socket.py")])
        args += ["-oProxyUseFdpass=yes", "-oProxyCommand=" + proxy.replace("%", "%%") + " %h %p"]
    return args


def identity_guard():
    return "test $(sha256sum /etc/machine-id | cut -c1-64) = " + CONFIG["machine_sha256"]


def run(*command, input_bytes=None, **streams):
    """Run on the verified collector host, isolated from the data tunnel."""
    args = [*ssh_args(), CONFIG["host"], identity_guard() + " && " + shlex.join(command)]
    # Credentials for an administrative operation must never appear in argv.
    stdin = subprocess.DEVNULL if input_bytes is None else None
    if subprocess.run(args, stdin=stdin, input=input_bytes, **streams).returncode:
        raise RuntimeError("主库远程任务失败，请检查 SSH、服务器身份和服务日志")
