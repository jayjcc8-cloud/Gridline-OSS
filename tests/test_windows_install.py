"""Exercise Windows setup boundaries without calling PostgreSQL or touching user files."""

from contextlib import redirect_stdout
from io import StringIO
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from src import __main__ as entry, local_db, primary, runtime, windows_db as db
from src.markets.registry import WORKBENCH_MARKETS


class WindowsPackage(TestCase):
    def test_desktop_rejects_cli_entry_points_and_skills_before_copying_assets(self):
        from deploy.windows.build import prepare_team_files

        home = Path(self.enterContext(TemporaryDirectory())).resolve()
        for index, name in enumerate(("src/__main__.py", "src/cli.py", "src/workbench.py",
                                      "src/new_tool/__main__.py", "src/skills/gridline/SKILL.md")):
            with self.subTest(name=name):
                stage = home / str(index)
                leaked = stage / name
                leaked.parent.mkdir(parents=True)
                leaked.touch()
                with self.assertRaisesRegex(ValueError, "Desktop must not include CLI"):
                    prepare_team_files(stage, home / "dist")
                self.assertFalse((stage / "web").exists())

    def test_team_files_have_neutral_roles_and_no_business_inputs(self):
        import ast
        import shutil
        from deploy.windows.build import prepare_team_files
        from src.modeling.hainan_focus import NAMES

        home = Path(self.enterContext(TemporaryDirectory())).resolve()
        stage = home / "package"
        models = stage / "src/modeling"
        models.mkdir(parents=True)
        for module in ("hainan_focus", "hainan_watch", "hainan_run_hours", "hainan_forward_reports"):
            shutil.copyfile(runtime.ROOT / f"src/modeling/{module}.py", models / f"{module}.py")
        dist = home / "dist"
        dist.mkdir()
        (dist / "index.html").write_text("<html></html>")
        prepare_team_files(stage, dist)
        self.assertTrue((stage / "web/dist/index.html").exists())
        self.assertFalse((stage / "private-data").exists())
        tree = ast.parse((models / "hainan_focus.py").read_text(encoding="utf-8"))
        roles = next(ast.literal_eval(node.value) for node in tree.body
                     if isinstance(node, ast.Assign) and node.targets[0].id == "NAMES")
        self.assertIn("FOCUS_07", (models / "hainan_forward_reports.py").read_text(encoding="utf-8"))
        self.assertEqual(roles, tuple(f"FOCUS_{i:02d}" for i in range(1, len(NAMES)+1)))
        for source in models.glob("*.py"):
            text = source.read_text(encoding="utf-8")
            self.assertFalse(any(name in text for name in NAMES))


    def test_public_installer_rejects_unknown_roles(self):
        from deploy.windows.build import prepare_team_files
        home = Path(self.enterContext(TemporaryDirectory())).resolve()
        dist = home / "dist"
        dist.mkdir()
        (dist / "index.html").touch()
        with patch("src.modeling.hainan_focus.NAMES", ("unreviewed",)):
            with self.assertRaisesRegex(ValueError, "Only example roles"):
                prepare_team_files(home / "package", dist)


class WindowsInstall(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.data = self.root / ".local/postgres"
        self.data.parent.mkdir()
        self.password = self.data.parent / "db-password"
        self.enterContext(patch.object(entry, "ROOT", self.root))
        self.enterContext(patch.object(local_db, "PASSWORD_FILE", self.password))
        self.enterContext(patch.object(primary, "CONFIG", None))
        self.enterContext(patch.object(runtime, "windows_install", return_value=True))
        self.enterContext(patch.multiple(db, ROOT=self.root, DATA=self.data, VERSION=self.data / "PG_VERSION",
                                         BIN=self.root / "pgsql/bin"))
        self.run_program = self.enterContext(patch.object(db, "_run"))

    def test_welcome_requires_an_explicit_choice_and_keeps_the_previous_one(self):
        with redirect_stdout(StringIO()), patch.object(entry, "_setup", return_value=0) as setup:
            with patch("builtins.input", return_value=""):
                self.assertEqual(entry._welcome(), 0)
                setup.assert_not_called()
            with patch("builtins.input", return_value="1"):
                self.assertEqual(entry._welcome(), 0)
                setup.assert_called_once_with("init", ["--market", WORKBENCH_MARKETS[0]])
            (self.data.parent / "market.json").write_text('"hainan"')
            with patch("builtins.input", side_effect=AssertionError):
                self.assertEqual(entry._welcome(), 0)
                setup.assert_called_with("init", [])

    def test_refuse_missing_database_or_credentials_and_incompatible_version(self):
        self.password.write_text("fixture")
        with self.assertRaises(ValueError):
            db.start(initialize=True)
        self.assertEqual(self.password.read_text(), "fixture")
        self.data.mkdir()
        db.VERSION.write_text("16")
        with self.assertRaises(ValueError):
            db.start(initialize=True)
        db.VERSION.write_text("17")
        self.password.unlink()
        with self.assertRaises(ValueError):
            db.start(initialize=True)
        self.assertFalse(self.password.exists())
        self.run_program.assert_not_called()

    def test_failed_initdb_allows_retry_without_overwriting_an_existing_cluster(self):
        self.run_program.side_effect = [0, OSError("initdb failed")]
        with (patch("os.getlogin", return_value="user"), patch.dict(os.environ, SystemRoot=str(self.root)),
              self.assertRaisesRegex(OSError, "initdb failed")):
            db.start(initialize=True)
        self.assertFalse(self.data.exists())
        self.assertFalse(self.password.exists())
        self.assertEqual([f.name for f in self.data.parent.iterdir()], ["postgres.lock"])

    def test_production_and_scheduler_are_never_managed_by_the_installer(self):
        with patch.object(primary, "CONFIG", {"business_database": "gridline_business"}):
            with self.assertRaises(RuntimeError):
                db.stop()
        (self.data.parent / "automation-root").write_text(str(self.root))
        with self.assertRaises(RuntimeError):
            db.start(initialize=True)
        self.run_program.assert_not_called()
