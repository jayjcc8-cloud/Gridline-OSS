"""Public Agent contract. No production services or local market settings required."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from src import __main__ as entry, cli, local_db


class AgentCLI(TestCase):
    def call(self, *args, code=0):
        out, err = StringIO(), StringIO()
        with (patch("sys.argv", ["gridline", "--json", *args]), patch("os.umask"),
              redirect_stdout(out), redirect_stderr(err)):
            self.assertEqual(entry.main(), code)
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(len(out.getvalue().splitlines()), 1)
        self.assertNotIn("private-example", out.getvalue())
        result = json.loads(out.getvalue())
        self.assertEqual(set(result), {"schema_version", "command", "status", "errors", "data"})
        self.assertEqual(result["schema_version"], 1)
        self.assertEqual(result["status"], {0: "ok", 1: "failed", 2: "blocked", 64: "invalid_arguments"}[code])
        self.assertEqual(bool(result["errors"]), bool(code))
        return result

    def test_no_interactive_fallback_or_argument_echo(self):
        with patch.object(entry, "windows_install", return_value=True), patch.object(entry, "_welcome") as welcome:
            for args in ([], ["private-example"], ["--private-example", "--help"],
                         ["doctor", "--invalid", "private-example"], ["forecast-list", "--mark", "private-example"],
                         ["monitor", "--market", "private-example"], ["daily", "run", "--market", "private-example"],
                         ["schedule", "--enable"], ["sync"], ["init"], ["stop"]):
                with self.subTest(args=args):
                    self.call(*args, code=0 if "--help" in args else 64)
            welcome.assert_not_called()

    def test_skill_is_self_contained_and_works_outside_checkout_without_site_packages(self):
        import subprocess
        import sys

        path = entry.ROOT / "src/skills/gridline/SKILL.md"
        expected = path.read_text(encoding="utf-8")
        self.assertEqual(self.call("--read-only", "skill")["data"]["content"], expected)
        with TemporaryDirectory() as tmp:
            result = subprocess.run([sys.executable, "-B", "-S", "-m", "src", "skill"], cwd=tmp,
                                    env={**os.environ, "PYTHONPATH": str(entry.ROOT)},
                                    check=True, capture_output=True)
        self.assertEqual(result.stdout.decode().replace("\r\n", "\n"), expected)

    def test_help_and_version(self):
        self.assertIn("version", self.call("--version")["data"])
        for cmd in ("daily", "monitor", "doctor", "forecast-list"):
            self.assertIn("usage:", self.call(cmd, "--help")["data"]["help"])

    def test_doctor_does_not_start_database_or_expose_diagnostics(self):
        with (patch("src.local_db.local_connection", side_effect=FileNotFoundError("private-example")) as db,
              patch("src.local_db.start_database") as start):
            result = self.call("doctor", code=2)
            db.assert_called_once_with(autostart=False)
            start.assert_not_called()
        self.assertEqual(result["errors"], ["database_unavailable_or_outdated"])
        self.assertEqual(result["data"]["status"], "blocked")

    def test_query_results_are_not_reparsed_or_replaced_by_progress(self):
        def query(*args):
            print("private-example")
            return {"source": None, "portfolios": []}

        with patch("src.operations.context", side_effect=query):
            self.assertEqual(self.call("context", "--market", "hainan")["data"], {"source": None, "portfolios": []})
        with patch("src.workbench.execute", return_value=[{"candidate_id": "fixture", "shutdown_users": ["private-example"],
                                                           "roster_evidence": "private-example"}]):
            result = self.call("forecast-list", "--market", "hainan", "--portfolio", "sample", "--date", "2026-01-01")
            self.assertEqual(result["data"], [{"candidate_id": "fixture"}])
        with patch("src.workbench.execute", side_effect=Exception("private-example")):
            self.assertEqual(self.call("forecast-show", "private-example", code=1)["errors"], ["operation_failed"])

    def test_day_issues_surface_without_changing_original_receipt(self):
        original = {"status": "blocked", "errors": [], "days": [{"issues": ["schedule_unavailable"]}] * 2}
        with patch.object(cli, "_daily", return_value=original):
            receipt = self.call("daily", "plan", "--market", "hainan", code=2)
        self.assertEqual(receipt["errors"], ["schedule_unavailable"])
        self.assertEqual(receipt["data"], original)

    def test_both_preview_formats_preserve_validation_and_conflict_checks(self):
        with TemporaryDirectory() as tmp:
            file = Path(tmp) / "preview.json"
            preview = {"status": "preview", "token": "a" * 64}
            scope = ["--market", "hainan", "--portfolio", "sample", "--date", "2026-01-01", "--file", str(file)]
            file.write_text("{}")
            with (patch("src.local_db.local_connection", return_value="fixture"),
                  patch("src.portfolio.management.import_packet", return_value=preview) as save):
                result = self.call("roster-preview", *scope)
                for doc in (preview, result):
                    file.write_text(json.dumps(doc))
                    self.call("roster-confirm", *scope, "--preview-file", str(file))
                    self.assertEqual(save.call_args.kwargs["expected"], preview["token"])
                for doc in (result | {"status": "failed"}, result | {"command": "other"},
                            result | {"data": {"status": "preview", "token": "invalid"}}):
                    file.write_text(json.dumps(doc))
                    save.reset_mock()
                    self.call("roster-confirm", *scope, "--preview-file", str(file), code=64)
                    save.assert_not_called()

    def test_discovery_matches_parsers_without_opening_the_database(self):
        with patch.object(local_db, "local_connection", side_effect=AssertionError):
            manifest = self.call("--help")["data"]
            reads, writes = map(set, (manifest["read_only"], manifest["writes"]))
            self.assertFalse(reads & writes)
            self.assertIn("daily plan", reads)
            self.assertIn("report preview", writes)
            self.assertIn("adoption confirm", writes)
            groups = {cmd.split()[0] for cmd in reads | writes}
            for group in groups:
                with self.subTest(group=group):
                    self.assertIn("usage:", self.call(group, "--help")["data"]["help"])
            parser = cli.parser()
            commands = next(a.choices for a in parser._actions if a.dest == "group")
            self.assertEqual(groups, set(commands) | set(entry._VERSIONS) | {"doctor", "monitor", "compare-cutoff", "skill"})
            for group in ("daily", "forecast", "adoption", "report"):
                choices = next(a.choices for a in commands[group]._actions if a.dest in ("action", "copy_action"))
                self.assertEqual({f"{group} {action}" for action in choices},
                                 {cmd for cmd in reads | writes if cmd.startswith(group + " ")})

    def test_read_only_checks_parsed_action_before_opening_files_or_running_handlers(self):
        scope = ["--market", "hainan", "--portfolio", "sample", "--date", "2026-01-01"]
        cases = {
            "daily run": ["daily", "--market", "hainan", "run"],
            "daily pilot": ["daily", "pilot", "--market", "hainan"],
            "daily snapshot": ["daily", "snapshot", "--market", "hainan"],
            "period-adjust": ["period-adjust", "--period-id", "x", "--file", "x", "--date", "2026-01-01"],
            "position-register": ["position-register", *scope, "--file", "x"],
            "roster-confirm": ["roster-confirm", *scope, "--file", "x", "--preview-file", "y"],
            "forecast-generate": ["forecast-generate"],
            "roster-resolve": ["roster-resolve"],
            "adoption confirm": ["adoption", "--preview-file", "x", "confirm"],
            "report confirm": ["report", *scope, "--kind", "review", "confirm"],
            "report draft": ["report", "draft", "archive"],
            "report render": ["report", "render", "archive"],
            "report preview": ["report", "preview", "archive"],
        }
        self.assertEqual(set(cases), set(cli.WRITES))
        with (patch.object(cli, "_daily") as daily, patch.object(cli, "_snapshot") as snapshot,
              patch.object(cli, "_delivery_command") as delivery, patch.object(cli, "_run_operation") as run,
              patch("src.workbench.execute") as workbench):
            for name, args in cases.items():
                with self.subTest(name=name):
                    self.assertEqual(self.call("--read-only", *args, code=2)["errors"], ["read_only_violation"])
            for handler in (daily, snapshot, delivery, run, workbench):
                handler.assert_not_called()
        self.assertFalse(entry.READ_ONLY.get())

    def test_read_only_connection_disables_windows_autostart_and_sets_postgres_default(self):
        from psycopg.conninfo import conninfo_to_dict
        def inspect_connection(*args):
            info = conninfo_to_dict(local_db.local_connection())
            return {"options": info.get("options")}

        with (patch.object(local_db, "windows_install", return_value=True),
              patch.object(local_db.primary, "CONFIG", None), patch("src.windows_db.resume") as resume,
              patch.object(local_db, "development_connection", return_value="dbname=fixture"),
              patch("src.operations.context", side_effect=inspect_connection)):
            result = self.call("--read-only", "context", "--market", "hainan")
            self.assertEqual(result["data"]["options"], "-c default_transaction_read_only=on")
            resume.assert_not_called()
            self.assertIsNone(inspect_connection()["options"])
            self.assertTrue(resume.called)

    def test_overview_does_not_expose_private_source_metadata(self):
        with (patch.object(local_db.primary, "replication_status", return_value=None),
              patch("src.markets.inspection.local_connection", return_value="fixture"),
              patch("src.markets.inspection.get_day") as day):
            day.return_value = {"users": [{"user_code": "private-example"}], "semantics_details": "private-example",
                                "revision": 1, "hours": [None, "0"], "summary": {"status": "partial"}}
            args = ["--read-only", "monitor", "--market", "hainan", "--revision", "1"]
            data = self.call(*args)["data"]
            self.assertEqual(data["hours"], [None, "0"])
            self.assertEqual(data["summary"]["status"], "partial")
            day.side_effect = ValueError("private-example")
            self.assertEqual(self.call(*args)["data"]["settlement_issue"], "settlement_unavailable")

    def test_read_only_archive_status_leaves_no_lock_or_generated_files(self):
        from src import daily_png
        with TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            archive = home / "fixture"
            archive.mkdir()
            draft = daily_png.make_draft(archive.name, {"forecast": "试算", "review": "复核"})
            path = archive / "analysis.json"
            path.write_text(json.dumps(draft))
            before = path.read_bytes()
            with (patch.object(daily_png, "HOME", home), patch.object(daily_png, "_sources"),
                  patch.object(daily_png.daily, "hainan_output", return_value=home)):
                data = self.call("--read-only", "report", "status", archive.name)["data"]
                self.assertEqual(set(data["pending"]), {"forecast", "review"})
            self.assertEqual(list(archive.iterdir()), [path])
            self.assertEqual(path.read_bytes(), before)
