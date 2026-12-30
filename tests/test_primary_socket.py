"""No network I/O. Only the paired SSH transport may use the macOS fallback."""

from unittest import TestCase
from unittest.mock import patch

from src import primary, primary_socket


HOST = "192.0.2.1"
PAIR = dict(host="example@" + HOST, key="/unused", ssh_fallback_interface="en0")


class PairedTransport(TestCase):
    def setUp(self):
        self.enterContext(patch.object(primary_socket.sys, "platform", "darwin"))
        self.normal = self.enterContext(patch.object(primary_socket.socket, "create_connection"))
        self.interface = self.enterContext(patch.object(primary_socket.socket, "if_nametoindex", return_value=4))
        self.socket = self.enterContext(patch.object(primary_socket.socket, "socket"))
        self.direct = self.socket.return_value
        self.direct.getsockopt.return_value = 4

    def test_default_path_wins_and_no_other_destinations_or_interfaces_are_allowed(self):
        for host, port, interface in ((HOST, "23", "en0"), ("192.0.2.2", "22", "en0"),
                                      (HOST, "22", "utun4"), (HOST, "22", None)):
            with self.assertRaises(ValueError):
                primary_socket.open_socket(dict(PAIR, ssh_fallback_interface=interface), host, port)
        self.normal.assert_not_called()
        self.assertIs(primary_socket.open_socket(PAIR, HOST, "22"), self.normal.return_value)
        self.normal.assert_called_once_with((HOST, 22), timeout=4)
        self.interface.assert_not_called()
        self.socket.assert_not_called()

    def test_only_tcp_connect_is_retried_and_the_interface_must_be_bound(self):
        self.normal.side_effect = TimeoutError()
        self.assertIs(primary_socket.open_socket(PAIR, HOST, "22"), self.direct)
        self.interface.assert_called_once_with("en0")
        self.direct.connect.assert_called_once_with((HOST, 22))
        self.direct.setblocking.assert_called_once_with(True)
        self.direct.getsockopt.return_value = 5
        with self.assertRaises(OSError):
            primary_socket.open_socket(PAIR, HOST, "22")
        self.direct.close.assert_called_once()
        self.direct.connect.assert_called_once()

    def test_both_transports_use_strict_host_keys_and_opt_in_is_local(self):
        for tunnel in (True, False):
            default = primary.ssh_args({"key": "/unused"}, tunnel=tunnel)
            self.assertFalse(any("Proxy" in x for x in default))
            args = primary.ssh_args(PAIR, tunnel=tunnel)
            for flag in ("-oStrictHostKeyChecking=yes", "-oIdentitiesOnly=yes", "-oProxyUseFdpass=yes"):
                self.assertIn(flag, args)
            self.assertEqual("-oExitOnForwardFailure=yes" in args, tunnel)
            self.assertTrue(args[-1].endswith("primary_socket.py %h %p"))
