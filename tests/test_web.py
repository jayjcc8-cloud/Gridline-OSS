"""Local browser contracts. The standalone CLI has no web dependencies."""

import asyncio
from importlib.util import find_spec
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from src import web

HAS_WEB = find_spec("fastapi") is not None
HOST = "127.0.0.1:42501"


def request(app, path, body=None, *, host=HOST, origin="http://" + HOST, media="application/json"):
    route, _, query = path.partition("?")
    headers = [(b"host", host.encode()), (b"content-type", media.encode())]
    if origin:
        headers.append((b"origin", origin.encode()))
    scope = dict(type="http", scheme="http", path=route, query_string=query.encode(), headers=headers,
                 method="GET" if body is None else "POST", server=("127.0.0.1", 42501), http_version="1.1")
    messages = []

    async def receive():
        return {"type": "http.request", "body": json.dumps(body).encode(), "more_body": False}

    async def send(message):
        messages.append(message)

    asyncio.run(app(scope, receive, send))
    response, *parts = messages
    raw = b"".join(part["body"] for part in parts)
    return response["status"], json.loads(raw) if route.startswith("/api/") else raw.decode()


@unittest.skipUnless(HAS_WEB, "uv sync --locked --extra web")
class LocalAPI(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(web, "protected_workspace", return_value=False))
        self.app = web.create_app()

    def test_local_origin_and_read_only(self):
        target = "/api/monitor/refresh?market=hainan"
        with patch("src.markets.monitor_api.sync_settlements") as update:
            for bad in [{"host": "other"}, {"origin": None}, {"origin": "http://127.0.0.1:42502"}, {"media": "text/plain"}]:
                self.assertEqual(request(self.app, target, {}, **bad)[0], 403)
            with patch.object(web, "protected_workspace", return_value=True):
                locked = web.create_app()
            for app in [locked, web.create_app(read_only=True)]:
                for path in [target, "/api/forecasts", "/api/monitor/load?market=hainan", "/api/operations/rosters/confirm"]:
                    self.assertEqual(request(app, path, {})[0], 403)
                if (web.DIST / "index.html").exists():
                    self.assertIn('data-mirror="true"', request(app, "/")[1])
            update.assert_not_called()

    def test_markets_and_read_only_poll(self):
        from src.markets import registry
        status, entries = request(self.app, "/api/markets")
        self.assertEqual(status, 200)
        self.assertEqual([m["code"] for m in entries if m["workbench"]], list(registry.ENABLED_MARKETS))
        with patch.object(registry, "enabled_markets", return_value=()):
            self.assertEqual(request(self.app, "/api/markets")[0], 409)
        path = "/api/monitor/day?view=overview&market="
        with patch("src.markets.monitor_api.inspect", return_value={"scheduled": []}) as inspect, \
                patch("src.markets.monitor_api.sync_settlements") as sync:
            self.assertEqual(request(self.app, path + "unavailable")[0], 422)
            self.assertEqual(request(self.app, path + registry.ENABLED_MARKETS[0]), (200, {"scheduled": []}))
            inspect.assert_called_once()
            sync.assert_not_called()

    def test_daily_revision_and_read_only_mode(self):
        from src.forecast import board_reports
        from src.markets.registry import ENABLED_MARKETS

        market = ENABLED_MARKETS[0]
        with patch.object(board_reports, "read", return_value={"expected": "a"*64}) as read, \
                patch.object(board_reports, "edit", return_value={"confirmed": True}) as edit:
            path = "/api/reports/daily"
            status, draft = request(self.app, path + f"?market={market}&kind=review&date=2026-12-01&portfolio=group")
            self.assertEqual(status, 200)
            self.assertEqual(read.call_args.args[3], "group")
            command = dict(kind="review", day="2026-12-01", market=market, portfolio="group",
                           expected=draft["expected"], text="核对完成", confirm=True)
            self.assertEqual(request(web.create_app(read_only=True), path, command)[0], 403)
            self.assertEqual(request(self.app, path, command)[0], 200)
            edit.assert_called_once()
            self.assertTrue(edit.call_args.args[0].confirm)

    def test_request_reaches_current_forecast_and_confirmation(self):
        from src.forecast import candidates, decisions
        from src.markets.registry import ENABLED_MARKETS
        command = dict(market=ENABLED_MARKETS[0], portfolio="自选业务盘", delivery_date="2027-01-01",
                       cutoff="2026-12-31T11:00:00+08:00", method=candidates.SIMILAR_METHOD)
        with patch("src.forecast.entry_api.local_connection", return_value="fixture"), \
                patch.object(candidates, "generate", return_value={"ok": True}) as generate:
            self.assertEqual(request(self.app, "/api/forecasts", command), (200, {"ok": True}))
            self.assertEqual(generate.call_args.kwargs["method"], candidates.SIMILAR_METHOD)
            self.assertEqual(generate.call_args.kwargs["portfolio"], command["portfolio"])
        with patch("src.forecast.workbench_api.local_connection", return_value="fixture"), \
                patch.object(decisions, "confirm", side_effect=ValueError("交付日已开始")) as confirm:
            payload = dict(request_id="request", expected_revision=0, expected_current=None, actor="联验")
            self.assertEqual(request(self.app, "/api/workbench/test/confirm", payload)[0], 422)
            self.assertIs(confirm.call_args.kwargs["require_before_delivery"], True)


@unittest.skipUnless(HAS_WEB, "uv sync --locked --extra web")
class EmptyWorkspace(unittest.TestCase):
    def test_automatic_preview_matches_core_hours_and_frozen_version(self):
        from src import local_db, migrations
        from src.forecast import candidates
        from src.markets import read_snapshot, registry
        from tests.db_fixture import temporary_database
        from tests.test_operations import Operations

        if "guangdong" not in registry.ENABLED_MARKETS:
            self.skipTest("当前市场不含广东")
        fixture = Operations()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.dsn = self.enterContext(temporary_database("web_forecast"))
        migrations.migrate(fixture.dsn)
        self.enterContext(patch.object(local_db, "development_connection", return_value=fixture.dsn))
        self.enterContext(patch("src.primary.CONFIG", None))
        self.enterContext(patch.object(web, "protected_workspace", return_value=False))
        app = web.create_app()
        query, *_ = fixture.similar_inputs()
        with read_snapshot(fixture.dsn, fixture.market) as conn:
            direct = candidates.preview_similar(conn, **query)
        wire = {name: val if isinstance(val, str) else val.isoformat() for name, val in query.items()}
        status, preview = request(app, "/api/operations/similar-preview?" + urlencode(wire))
        self.assertEqual(status, 200)
        self.assertEqual(preview["coverage"], {"members": 40, "covered": 39, "missing": 1})
        self.assertEqual(preview["subtotal_hours"], direct["subtotal_hours"])
        self.assertEqual(preview["calendar_basis"], direct["calendar_basis"])
        self.assertEqual(len(preview["subtotal_hours"]), 24)
        self.assertIsNone(preview["total_mwh"])
        command = dict(wire, method=candidates.SIMILAR_METHOD, request_id="same-forecast",
                       expected_candidate_id=direct["expected_candidate_id"])
        for _ in range(2):
            status, result = request(app, "/api/forecasts", command)
            self.assertEqual(status, 200)
            self.assertEqual(result["candidate_id"], direct["expected_candidate_id"])
        path = "/api/workbench/" + result["candidate_id"]
        self.assertEqual(request(app, path)[0], 200)
        self.assertEqual(request(app, path + "/history"), (200, []))

    def test_authorized_imports_are_scoped_and_retryable(self):
        from src import local_db, migrations
        from src.markets import registry, monitor_api
        from tests.db_fixture import temporary_database
        from tests.test_hainan_sync import HainanArchiveFixture

        if len(registry.ENABLED_MARKETS) != 2:
            self.skipTest("此集成用例需要双市场隔离工作树")
        home = Path(self.enterContext(TemporaryDirectory())).resolve()
        (home / ".local").mkdir()
        dsn = self.enterContext(temporary_database("web"))
        migrations.migrate(dsn)
        self.enterContext(patch.object(local_db, "development_connection", return_value=dsn))
        self.enterContext(patch("src.primary.CONFIG", None))
        self.enterContext(patch.object(monitor_api, "ROOT", home))
        self.enterContext(patch.object(web, "ROOT", home))
        app = web.create_app()
        context = "/api/operations/context?market="
        self.assertFalse(request(app, context+"hainan")[1]["portfolios"])
        load = "/api/monitor/load?market=hainan"
        self.assertEqual(request(app, load, {})[0], 404)
        from src.markets.hainan import settlements
        fixture = HainanArchiveFixture()
        fixture.write_archive(home)
        # The native workbook catalog needs the manifest's optional display fields.
        entry = fixture.original["entries"][0]
        entry.update(bytes=(fixture.root / entry["archive_path"]).stat().st_size, date_count=1,
                     confirmation_status=fixture.original["confirmation_status_all_files"])
        fixture.original["overlap"] = {}
        fixture.path.write_text(json.dumps(fixture.original), encoding="utf-8")
        self.enterContext(patch.object(settlements, "ARCHIVE", fixture.root))
        for _ in range(2):
            self.assertEqual(request(app, load, {}), (200, {"market": "hainan", "revisions": 1}))
        archive = "/api/markets/hainan/settlements"
        status, catalog = request(app, archive+"?date=2026-12-01&revision=1")
        self.assertEqual(status, 200)
        digest = catalog["sources"][0]["sha256"]
        self.assertEqual(request(app, f"{archive}/{digest}/readings?date=2026-12-01")[1]["date_rows"], 1)
        day = "/api/monitor/day?market=hainan&date=2026-12-01&revision=1"
        status, detail = request(app, day)
        self.assertEqual(status, 200)
        self.assertEqual(len(detail["hours"]), 24)
        self.assertEqual(detail["users"][0]["user_code"], "A")
        self.assertEqual(request(app, day + "&view=curves&user_codes=A")[0], 200)
        packet = dict(market="hainan", portfolio="自选业务盘", kind="baseline", batch_id="batch",
                      evidence="测试", known_at_evidence="登记", known_at="2026-11-01T11:00:00+08:00",
                      baseline_date="2026-12-01", records=[dict(user_code="A", relation_id="01", version=1,
                      valid_from="2026-12-01", scope=registry.meter_scope("hainan"), source_row="1")])
        payload = dict(market="hainan", portfolio=packet["portfolio"], target="2026-12-01", packet=json.dumps(packet))
        path = "/api/operations/rosters/"
        for wrong in [dict(market="guangdong"), dict(portfolio="其他")]:
            self.assertEqual(request(app, path+"preview", payload | wrong)[0], 422)
        status, preview = request(app, path+"preview", payload)
        self.assertEqual(status, 200)
        self.assertFalse(request(app, context+"hainan")[1]["portfolios"])
        self.assertEqual(request(app, path+"confirm", payload | {"token": "0"*64})[0], 409)
        for expected in ("imported", "unchanged"):
            result = request(app, path+"confirm", payload | {"token": preview["token"]})
            self.assertEqual(result[1]["status"], expected)
        self.assertEqual(request(app, context+"hainan")[1]["portfolios"], [packet["portfolio"]])
        self.assertFalse(request(app, context+"guangdong")[1]["portfolios"])
        self.assertFalse(request(app, "/api/catalog?market=guangdong")[1]["revisions"])
