"""Browser-only deployment and portable Guangdong fitting."""

from datetime import date, timedelta
from hashlib import sha256
from importlib.util import find_spec
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from src import local_db
from tests.test_web import request

HAS_TRAINING = find_spec("sklearn") is not None


@unittest.skipUnless(find_spec("fastapi"), "Requires the web extra")
class DesktopTest(unittest.TestCase):
    def test_first_launch_selects_once_and_mounts_business_api(self):
        from src import desktop
        with TemporaryDirectory() as tmp, patch.object(desktop, "ROOT", Path(tmp)), \
                patch.object(local_db, "PASSWORD_FILE", Path(tmp) / ".local/db-password"), \
                patch.object(desktop.windows_db, "start") as db, patch("src.migrations.migrate"), \
                patch.object(local_db, "development_connection", return_value="test"):
            close = Mock()
            app = desktop.Desktop(close)
            url = "/api/desktop/start"
            self.assertEqual(request(app, url, {"market": "unknown"})[0], 422)
            self.assertEqual(request(app, url, {"market": "all"}, origin=None)[0], 403)
            db.assert_not_called()
            self.assertEqual(request(app, url, {"market": "all"})[0], 200)
            db.assert_called_once_with(initialize=True)
            self.assertEqual(json.loads((Path(tmp) / ".local/market.json").read_text()), "all")
            self.assertEqual(request(app, "/api/markets")[0], 200)
            self.assertEqual(request(app, "/api/desktop/exit", {}, origin=None)[0], 403)
            close.assert_not_called()
            self.assertEqual(request(app, "/api/desktop/exit", {})[0], 200)
            close.assert_called_once()

    @unittest.skipUnless(HAS_TRAINING, "Requires training")
    def test_training_is_explicit_and_scoped(self):
        from src import desktop
        with patch.object(local_db, "PASSWORD_FILE") as path, patch.object(desktop.windows_db, "start"), \
                patch("src.migrations.migrate"), patch.object(local_db, "development_connection", return_value="test"), \
                patch("src.modeling.gd_local.train_local", return_value={"id": "local"}) as train:
            path.exists.return_value = True
            app = desktop.Desktop(Mock())
            url = "/api/desktop/train"
            data = dict(market="hainan", portfolio="一组", start="2026-01-01", end="2026-04-01")
            self.assertEqual(request(app, url, data)[0], 422)
            train.assert_not_called()
            self.assertEqual(request(app, url, dict(data, market="guangdong")), (200, {"id": "local"}))
            train.assert_called_once_with("一组", date(2026, 1, 1), date(2026, 4, 1))


def sample():
    import numpy as np
    n, users = 105, 108
    rng = np.random.default_rng(20261230)
    met = rng.uniform([15, 40, 0, 0], [30, 90, 600, 1], (n, 24, 4))
    loads = rng.uniform(0.4, 0.8, (n, users, 24)) + met[:, None, :, 0] * 0.02
    loads[2, 0] = np.nan
    loads[3, 0] = 0
    return dict(ids=np.arange(users).astype(str), loads=loads, weather=met), date(2026, 4, 15)


@unittest.skipUnless(HAS_TRAINING, "Requires training")
class ModelTest(unittest.TestCase):
    def test_fit_three_lags_and_save_in_isolation(self):
        from src.modeling import gd_local
        bank, end = sample()
        trained = gd_local.fit(bank, end)
        self.assertEqual(set(trained[1]), {5, 6, 7})
        self.assertTrue(all(v.model.last <= end for v in trained[1].values()))
        with TemporaryDirectory() as tmp:
            directory = Path(tmp).resolve() / "models"
            result = gd_local.save(directory, trained, {"portfolio": "test"})
            self.assertGreater(result["pairs"], 0)
            folder = directory / result["id"]
            meta = json.loads((folder / "training.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["sha256"], sha256((folder / "trained.bin").read_bytes()).hexdigest())

    def test_missing_history_is_not_zero(self):
        from src.modeling import gd_local
        bank, end = sample()
        bank["loads"][:] = float("nan")
        with self.assertRaises(gd_local.TrainingError):
            gd_local.fit(bank, end)
        with self.assertRaises(gd_local.TrainingError):
            gd_local.train_local("test", end - timedelta(days=20), end)
