"""Guard the distribution boundary without embedding private search terms."""

from datetime import date
from pathlib import Path
import re
from unittest import TestCase
from unittest.mock import patch

from src import recovery_files
from src.forecast import gd_inference, gd_metering
from src.modeling import guangdong_portfolio, hainan_focus
from src.upstream import login


class PublicSource(TestCase):
    def test_focus_uses_only_example_keys(self):
        self.assertTrue(hainan_focus.NAMES == tuple("样本户" + key for key in "ABCDEFGHI"))

    def test_unconfigured_platform_never_prompts_or_connects(self):
        self.assertTrue(login.ORIGIN is None)
        with patch.object(login, "build_opener") as opener:
            for operation in (login.challenge, lambda: login.interactive(None)):
                with self.assertRaisesRegex(login.UpstreamError, "未配置"):
                    operation()
            opener.assert_not_called()

    def test_missing_approval_stops_before_reading_local_files(self):
        self.assertTrue(all(value is None for value in (
            gd_inference.RELEASE, gd_metering.PLAN, gd_metering.START_DIGEST,
            recovery_files.GD_RUNTIME, guangdong_portfolio.ISSUED,
        )))
        with patch.object(Path, "read_bytes", side_effect=AssertionError) as read:
            for operation in (gd_inference.load_model, gd_metering.Metering,
                              lambda: gd_metering.starting_profiles(date(2026, 12, 31), None)):
                with self.assertRaisesRegex(ValueError, "未提供"):
                    operation()
            read.assert_not_called()

    def test_research_snapshot_contains_source_only(self):
        root = Path(__file__).resolve().parents[1]
        research = root / "research"
        scripts = list(research.glob("gd-*/**/*.py"))
        self.assertEqual(len(scripts), 95)
        for script in scripts:
            with self.subTest(path=script.relative_to(root)):
                self.assertFalse(script.is_symlink())
                text = script.read_text(encoding="utf-8")
                compile(text, str(script), "exec")
                # Do not put the matching value in a test failure or log.
                self.assertFalse(re.search(r"(?i)(?<![a-f0-9])[a-f0-9]{64}(?![a-f0-9])", text))
                self.assertFalse(re.search(r"(?<![0-9])[0-9]{12,20}(?![0-9])", text))
        self.assertFalse(any(research.rglob("trained.bin")))
        self.assertFalse(any(research.rglob("metering.json")))
        self.assertFalse(any(research.rglob("roster.json")))
        self.assertFalse(any(research.rglob("release.json")))

    def test_review_uses_synthetic_examples(self):
        import json

        root = Path(__file__).resolve().parents[1]
        manifest = root / "src/forecast/hainan_replays.json"
        if manifest.exists():
            self.assertEqual(json.loads(manifest.read_text(encoding="utf-8")), {})
        dates = json.loads((root / "tests/hainan_review.json").read_text(encoding="utf-8"))
        self.assertEqual(list(dates), [f"2035-07-{n:02}" for n in range(1, 6)])

    def test_desktop_examples_match_backend_aliases(self):
        root = Path(__file__).resolve().parents[1]
        if not (root / "web").is_dir():
            return
        from src.modeling.hainan_forward_reports import NAMES
        catalog = (root / "web/src/forward/catalog.ts").read_text(encoding="utf-8")
        self.assertEqual(set(re.findall(r"v4[.](priority_[a-z_]+)", catalog)), {"priority_site_g"})
        self.assertIn("priority_site_g", NAMES)
        for p in (root / "web/tests").glob("*.mjs"):
            self.assertFalse(re.search(r"[a-f0-9]{64}", p.read_text(encoding="utf-8")), p.name)
