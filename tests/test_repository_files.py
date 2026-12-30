"""Check working-tree handoffs, private exclusions and backend version inputs."""

from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from src import versions


ROOT = Path(__file__).resolve().parents[1]


class BackendVersion(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(versions, "ROOT", self.root))
        self.package = self.root / "src/forecast"
        self.package.mkdir(parents=True)

    def test_runtime_inputs_change_the_version_without_a_git_checkout(self):
        for name in ("report_narrative.py", "candidates.sql", "method_names.json", "hainan_replays.json"):
            with self.subTest(name=name):
                path = self.package / name
                path.write_text("{}")
                before = versions.backend_version()
                path.write_text('{"method":"another label"}')
                self.assertNotEqual(before, versions.backend_version())

    def test_private_annual_studies_do_not_change_the_shipped_version(self):
        src = self.root / "src/markets/jiangsu"
        src.mkdir(parents=True)
        before = versions.backend_version()
        (src / "annual_local.py").write_text("pass")
        self.assertEqual(before, versions.backend_version())
        (src / "common.py").write_text("pass")
        self.assertNotEqual(before, versions.backend_version())


@unittest.skipUnless((ROOT / ".git").exists(), "发布包不含 Git 索引")
class RepositoryFiles(unittest.TestCase):
    def test_new_runtime_and_test_files_are_visible_to_git_diff(self):
        missing = subprocess.check_output(
            ["git", "ls-files", "--others", "--exclude-standard", "-z", "--", "src", "scripts",
             "deploy", "integrations", "tests", ".github/workflows"],
            cwd=ROOT,
        )
        count = missing.count(b"\0")
        self.assertEqual(count, 0, f"有 {count} 个项目文件尚未纳入 Git 差异。"
                         "请用 git ls-files --others --exclude-standard 核查，"
                         "对需要移交的源码逐项执行 git add -N -- <路径>，本机资料请移出源码目录。")

    def test_no_hainan_customer_codes_in_index(self):
        # Only report file names. Even a failed check must not log customer IDs.
        result = subprocess.run(
            ["git", "grep", "--cached", "-lE", r"(^|[^0-9])([0-9]{14}|[0-9]{16})([^0-9]|$)",
             "--", "src/modeling/hainan_*.py", "tests/*hainan*.py", "scripts/hainan-*"],
            cwd=ROOT, capture_output=True, text=True,
        )
        self.assertIn(result.returncode, (0, 1), result.stderr)
        self.assertFalse(result.stdout, "海南研究代码含疑似客户编号，请移至本机私有资料后再提交：\n" + result.stdout)

    def test_no_local_artifacts_in_index(self):
        paths = subprocess.check_output(
            ["git", "ls-files", "--cached", "--ignored", "--exclude-from=.gitignore", "-z"],
            cwd=ROOT,
        ).split(b"\0")
        self.assertFalse(any(paths), "检测到本机资料已进入 Git 索引，请先用 git rm --cached 移出并检查暂存内容")
