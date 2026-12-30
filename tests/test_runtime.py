from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from src.runtime import Runtime, check_write_paths, save_json


class RuntimeIsolation(TestCase):
    def test_failed_json_write_preserves_previous_record_and_leaves_no_partial_copy(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        path = root / "receipt.json"
        save_json(path, {"revision": 1})
        original = path.read_bytes()
        with self.assertRaises(ValueError):
            save_json(path, {"revision": 2, "total": float("nan")})
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(list(root.iterdir()), [path])

    def test_two_checkouts_have_distinct_compose_resources_and_ports(self):
        # Port mapping is bounded. Relative names can collide depending on the CI checkout path.
        one, two = Mock(), Mock()
        one.resolve.return_value, two.resolve.return_value = "/fixtures/one", "/fixtures/two"
        first, second = Runtime.for_root(one), Runtime.for_root(two)
        self.assertEqual((first.db_port, second.db_port), (20648, 39364))
        mirror = Runtime.for_root(one, mirror=True)
        for key in ("project", "db_port"):
            self.assertEqual(len({getattr(r, key) for r in (first, second, mirror)}), 3)
        for runtime in (first, second):
            self.assertIn(runtime.project, runtime.compose("down", "-v"))
        with self.assertRaises(RuntimeError):
            mirror.compose("up")

    def test_automation_cannot_follow_a_copied_or_linked_checkout(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        runtime = Runtime.for_root(root)
        marker = root / ".local/automation-root"
        marker.parent.mkdir()
        for value in (None, str(root / "other")):
            if value:
                marker.write_text(value)
            with self.assertRaises(RuntimeError):
                runtime.require_automation(root)
        marker.write_text(str(root))
        runtime.require_automation(root)
        with self.assertRaises(RuntimeError):
            Runtime.for_root(root, mirror=True).require_automation(root)
        (root / "private-data").symlink_to(root.parent)
        with self.assertRaises(RuntimeError):
            check_write_paths(root)
