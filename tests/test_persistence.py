import gzip
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from src.modeling import persistence_forward as archive


class FrozenSnapshotTests(unittest.TestCase):
    def test_cannot_overwrite_and_tampering_is_detected(self):
        with TemporaryDirectory() as root:
            p = Path(root)/"sample.gz"
            archive.save(p, {"origin": "test"})
            with self.assertRaises(FileExistsError):
                archive.save(p, {"origin": "test"})
            with gzip.open(p, "wt") as stream:
                json.dump({"record": {"origin": "test"}, "stamp": "bad"}, stream)
            with self.assertRaisesRegex(ValueError, "指纹"):
                archive.load(p)
