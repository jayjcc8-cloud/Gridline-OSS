"""A single board image cannot grant approval, edit a curve or reuse an archive approval."""

from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from src import cli, runtime
from src.forecast import board_reports
from tests.test_hainan_review import BASELINE


class BoardImages(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        home = root / ".local/board"
        (home / "hainan").mkdir(parents=True)
        self.enterContext(patch.object(board_reports, "ROOT", root))
        self.enterContext(patch.object(board_reports, "HOME", home))
        self.enterContext(patch.object(board_reports, "local_connection", side_effect=AssertionError("unexpected DB")))
        day, row = next(iter(BASELINE.items()))
        self.original = home / "hainan" / f"{day}.json"
        self.raw = dict(market="hainan", portfolio="海南零售", date=day, source="测试原表", text="原文",
                        forecast=row["forecast"], actual=row["actual"])
        self.original.write_text(json.dumps(self.raw))
        self.args = ["--market", "hainan", "--portfolio", "海南零售", "--date", day, "--kind", "review"]
        self.start = self.call("status")["sheet"]["expected"]

    def call(self, action, expected=None, *, data=None, code=0):
        args = ["report", action, *self.args]
        if expected is not None:
            args.extend(["--expected", expected])
        with patch("sys.stdin", StringIO(json.dumps(data))):
            rc, result = cli.execute(args)
        self.assertEqual(rc, code)
        return result

    def test_versions_and_image_integrity(self):
        def draw(path, sheet, report, sections, title, *, preview):
            self.assertEqual(sheet["forecast"], self.raw["forecast"])
            self.assertEqual(sections[0]["text"], sheet["text"])
            path.write_bytes(b"preview" if preview else b"approved")

        paint = self.enterContext(patch("src.report_image.render", side_effect=draw))
        self.assertEqual(self.call("render", self.start, code=2)["errors"], ["board_confirmation_required"])
        self.call("draft", data=dict(expected=self.start, text="修订", actual=["0"] * 24), code=2)
        version = self.call("draft", data=dict(expected=self.start, text="修订"))["sheet"]["expected"]
        self.assertEqual(self.call("preview", self.start, code=2)["errors"], ["refresh_board_sheet"])
        preview = self.call("preview", version)
        self.assertIsNone(preview["confirmed_at"])
        self.assertEqual(self.call("preview", version), preview)
        paint.assert_called_once()
        self.assertEqual(self.call("render", version, code=2)["errors"], ["board_confirmation_required"])
        approved = self.call("confirm", data=dict(expected=version, text="修订"))["sheet"]["expected"]
        self.call("render", version, code=2)
        final = self.call("render", approved)
        self.assertEqual(self.call("render", approved), final)
        self.assertEqual(paint.call_count, 2)
        self.assertEqual(Path(preview["preview_png"][0]).read_bytes(), b"preview")
        path = Path(final["png"][0])
        self.assertEqual(path.read_bytes(), b"approved")
        path.write_bytes(b"changed")
        self.call("render", approved, code=2)
        self.assertEqual(path.read_bytes(), b"changed")
        self.assertEqual(json.loads(self.original.read_text()), self.raw)
        self.assertEqual(self.call("status")["sheet"]["expected"], approved)

    def test_original_changed_while_rendering(self):
        def change(path, *args, **kwargs):
            path.write_bytes(b"partial")
            self.original.write_text(json.dumps(self.raw | {"actual": ["2"] * 24}))

        with patch("src.report_image.render", side_effect=change):
            self.assertEqual(self.call("preview", self.start, code=2)["errors"], ["refresh_board_sheet"])
        self.assertFalse(list(self.original.parent.rglob("*.png")))

    def test_scope_and_read_only(self):
        for action in ("preview", "render"):
            self.call(action, code=64)
            self.call(action, "invalid", code=64)
            self.assertEqual(cli.execute(["report", action, "archive", "--expected", self.start])[0], 64)
        self.call("status", self.start, code=64)
        token = runtime.READ_ONLY.set(True)
        self.addCleanup(runtime.READ_ONLY.reset, token)
        for action in ("preview", "render"):
            self.assertEqual(self.call(action, self.start, code=2)["errors"], ["read_only_violation"])
        self.assertFalse((self.original.parent / "images").exists())
