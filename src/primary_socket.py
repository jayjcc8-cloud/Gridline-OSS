"""macOS OpenSSH fd-pass helper for a single explicitly paired Gridline endpoint."""

from ipaddress import IPv4Address
from pathlib import Path
import re
import socket
import sys


def open_socket(config, host, port):
    if (sys.platform != "darwin" or not config or port != "22" or host != config["host"].split("@")[-1]
            or not re.fullmatch(r"en[0-9]+", str(config.get("ssh_fallback_interface")))):
        raise ValueError("未授权的 SSH 目标或网卡")
    target = (str(IPv4Address(host)), 22)
    try:
        link = socket.create_connection(target, timeout=4)
    except OSError:
        # Only the socket to this peer changes route. Authentication, host-key
        # checks and command execution all stay in the original SSH process.
        link = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            index = socket.if_nametoindex(config["ssh_fallback_interface"])
            bound_if = getattr(socket, "IP_BOUND_IF", 25)  # Darwin netinet/in.h
            link.setsockopt(socket.IPPROTO_IP, bound_if, index)
            if link.getsockopt(socket.IPPROTO_IP, bound_if) != index:
                raise OSError
            link.settimeout(5)
            link.connect(target)
        except Exception:
            link.close()
            raise
    link.setblocking(True)
    return link


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from src import primary

    try:
        with open_socket(primary.CONFIG, *sys.argv[1:]) as connection, socket.socket(fileno=1) as control:
            socket.send_fds(control, [b"x"], [connection.fileno()])
    except (OSError, ValueError, TypeError):
        sys.exit("Gridline SSH 连接未建立，请检查配对目标与两条网络路径")
