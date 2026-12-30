import json
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from deploy.rotate_upstream_auth import install
from src import primary
from src.upstream import login
from src.upstream.__main__ import authorize, main
from src.upstream.client import Target, UpstreamError, load_target
from tests.test_platform_sync import rows


class Authorization(TestCase):
    def setUp(self):
        self.enterContext(patch.object(login, "ORIGIN", "https://upstream.example.invalid"))
        folder = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.path = folder / "auth"
        self.previous = self.payload("expired")
        self.path.write_text(self.previous)
        self.path.chmod(0o600)

    @staticmethod
    def payload(token, origin="https://upstream.example.invalid"):
        return json.dumps({"target": {"base_url": origin, "headers": {"Authorization": "Bearer " + token}}})

    def test_authorize_uses_existing_target_without_opening_login_even_on_failure(self):
        target = Target(login.ORIGIN, (("Authorization", "Bearer test"),))
        with (patch.object(primary, "CONFIG", {"port": 45432}),
              patch("src.upstream.__main__.check_write_paths"),
              patch("src.upstream.__main__.load_target", return_value=target) as load,
              patch("src.upstream.__main__.authorize") as send,
              patch.object(login, "interactive") as window):
            for args in (["authorize"], ["authorize", "--from-local"]):
                main(args)
                send.assert_called_once_with(target)
                send.reset_mock()
            send.side_effect = RuntimeError("授权无效")
            with self.assertRaisesRegex(RuntimeError, "授权无效"):
                main(["authorize"])
            send.assert_called_once_with(target)
            load.side_effect = UpstreamError("本机授权不可读")
            with self.assertRaisesRegex(UpstreamError, "本机授权不可读"):
                main(["authorize"])
            send.assert_called_once_with(target)
            window.assert_not_called()
            main(["authorize", "--interactive"])
            window.assert_called_once_with(send)
            send.assert_called_once_with(target)

    def test_captcha_requires_a_matching_image_and_challenge(self):
        with patch.object(login, "_request") as request:
            request.return_value = dict(code=200, img="R0lGODlh", uuid="id")
            self.assertEqual(login.challenge(), ("id", b"GIF89a"))
            for response in (dict(code=401), dict(code=200, img="R0lGODlh"),
                             dict(code=200, img="***", uuid="id")):
                request.return_value = response
                with self.assertRaises(UpstreamError):
                    login.challenge()

    def test_only_interactive_login_posts_completed_challenge_once(self):
        with patch("src.upstream.login.build_opener") as opener:
            response = opener.return_value.open.return_value.__enter__.return_value
            response.read.return_value = b'{"code":200,"token":"new"}'
            with self.assertRaises(UpstreamError):
                login.login(" user ", "secret", "", "challenge")
            opener.assert_not_called()
            target = login.login(" user ", "secret", "answer", "challenge")
            opener.return_value.open.assert_called_once()
            request = opener.return_value.open.call_args.args[0]
            self.assertEqual(request.full_url, login.ORIGIN + "/prod-api/login")
            self.assertEqual(request.get_method(), "POST")
            self.assertEqual(json.loads(request.data), dict(username="user", password="secret",
                                                            code="answer", uuid="challenge"))
            self.assertEqual(target.headers, (("Authorization", "Bearer new"),))
            response.read.return_value = b'{"code":401,"msg":"secret"}'
            with self.assertRaises(UpstreamError) as caught:
                login.login("user", "secret", "answer", "challenge")
            self.assertNotIn("secret", str(caught.exception))
            self.assertEqual(opener.return_value.open.call_count, 2)

    def test_expired_wrong_scope_wrong_host_and_partial_write_leave_previous_intact(self):
        with patch("deploy.rotate_upstream_auth.UpstreamClient.job_status") as status:
            with self.assertRaises(ValueError):
                install(self.path, self.payload("x", "https://other.invalid"))
            status.assert_not_called()
            status.side_effect = UpstreamError("401")
            with self.assertRaises(UpstreamError):
                install(self.path, self.payload("expired"))
            status.side_effect = None
            status.return_value = rows(datetime(2026, 12, 26))[:-1]
            with self.assertRaises(UpstreamError):
                install(self.path, self.payload("wrong-scope"))
            status.return_value = rows(datetime(2026, 12, 26))
            with patch("deploy.rotate_upstream_auth.os.replace", side_effect=OSError):
                with self.assertRaises(OSError):
                    install(self.path, self.payload("new"))
            self.assertEqual(self.path.read_text(), self.previous)
            install(self.path, self.payload("new"))
            self.assertEqual(load_target(self.path).headers, (("Authorization", "Bearer new"),))
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
            self.assertEqual({p.name for p in self.path.parent.iterdir()}, {"auth", ".auth.lock"})

    def test_only_target_authorization_on_stdin_and_no_sync_after_failure(self):
        config = dict(key="/unused", host="test.invalid", machine_sha256="a"*64)
        target = Target(login.ORIGIN, (("Authorization", "Bearer test-new"), ("Cookie", "private")))
        with (patch.object(primary, "CONFIG", config), patch("src.primary.subprocess.run") as run,
              patch("src.update_data.sync_upstream") as sync, patch("builtins.print")):
            run.return_value.returncode = 1
            with self.assertRaises(RuntimeError):
                authorize(target)
            sync.assert_not_called()
            self.assertNotIn("test-new", str(run.call_args.args))
            self.assertEqual(json.loads(run.call_args.kwargs["input"]), json.loads(self.payload("test-new")))
            run.return_value.returncode = 0
            authorize(target)
            sync.assert_called_once_with()
            sync.side_effect = RuntimeError("service interrupted")
            with self.assertRaisesRegex(RuntimeError, "授权已更新"):
                authorize(target)
            self.assertEqual(run.call_count, 3)
