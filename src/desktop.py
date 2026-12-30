"""Windows desktop entry. The browser and the local API share a loopback origin."""

from datetime import date
from http.client import HTTPConnection
import os
import socket
import subprocess
import threading

from fastapi import HTTPException
from pydantic import BaseModel, Field
import uvicorn

from . import local_db, web, windows_db
from .market_config import MARKETS, WORKBENCH_MARKETS, select_market
from .runtime import ROOT, check_write_paths, runtime, windows_install

PORT = runtime.db_port + 20000
URL = f"http://{web.HOST}:{PORT}/"


class Selection(BaseModel):
    market: str


class Training(Selection):
    portfolio: str = Field(min_length=1, max_length=256)
    start: date
    end: date


class Desktop:
    """Bind the business API only after the user has selected a local market."""

    def __init__(self, shutdown):
        self.shutdown = shutdown
        self.busy = threading.Lock()
        self.app = self.setup() if not local_db.PASSWORD_FILE.exists() else self.ready()

    async def __call__(self, scope, receive, send):
        await self.app(scope, receive, send)

    def controls(self, app):
        @app.get("/api/desktop")
        def status():
            return {"app": "Gridline", "markets": [
                {"code": m, "name": MARKETS[m].name} for m in WORKBENCH_MARKETS]}

        @app.post("/api/desktop/exit")
        def stop():
            if self.busy.locked():
                raise HTTPException(409, "本机仍在初始化或训练，请稍后再退出。")
            self.shutdown()
            return {"stopping": True}

    def setup(self):
        app = web.local_app()
        self.controls(app)

        @app.post("/api/desktop/start")
        def start(choice: Selection):
            if not self.busy.acquire(blocking=False):
                raise HTTPException(409, "正在初始化，请稍候。")
            try:
                if self.app is not app or local_db.PASSWORD_FILE.exists():
                    raise HTTPException(409, "请关闭工作台并重新打开，已有配置已保留。")
                select_market(ROOT, choice.market)
                self.app = self.ready()
                return {"ready": True}
            except (RuntimeError, OSError, subprocess.CalledProcessError) as exc:
                raise HTTPException(503, "初始化失败。请检查磁盘空间、目录权限和数据库端口后重试。") from exc
            finally:
                self.busy.release()

        web.frontend(app, desktop="setup")
        return app

    def ready(self):
        from .migrations import migrate
        windows_db.start(initialize=True)
        migrate(local_db.development_connection())
        return web.create_app(desktop=self)

    def routes(self, app):
        from .markets.registry import Market, registered

        self.controls(app)

        @app.post("/api/desktop/folder")
        def folder(market: Market):
            path = ROOT / "private-data" / market
            if path.resolve() != path:
                raise ValueError("非法目录")
            path.mkdir(parents=True, exist_ok=True)
            os.startfile(path)
            return {"opened": True}

        @app.post("/api/desktop/train")
        def train(request: Training):
            from .markets.registry import require_enabled
            require_enabled(request.market)
            if not registered(request.market).province_weather:
                raise HTTPException(422, "本市场不适用温区模型。")
            if not self.busy.acquire(blocking=False):
                raise HTTPException(409, "已有训练正在进行，请稍候。")
            try:
                from .modeling.gd_local import train_local, TrainingError
                try:
                    return train_local(request.portfolio.strip(), request.start, request.end)
                except TrainingError as exc:
                    raise HTTPException(422, str(exc)) from exc
            finally:
                self.busy.release()


def open_window():
    if os.environ.get("GITHUB_ACTIONS") != "true":
        os.startfile(URL)


def launch():
    if not windows_install() or web.protected_workspace():
        raise RuntimeError("工作台必须使用独立安装目录和本机数据库。")
    check_write_paths(ROOT)
    # Reserve the port before starting PostgreSQL, including on simultaneous double-clicks.
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            listener.bind((web.HOST, PORT))
        except OSError:
            connection = HTTPConnection(web.HOST, PORT, timeout=3)
            try:
                connection.request("GET", "/api/desktop")
                response = connection.getresponse()
                if response.status == 200 and b'"app":"Gridline"' in response.read(4096):
                    open_window()
                    return
            finally:
                connection.close()
            raise

        class BrowserServer(uvicorn.Server):
            async def startup(self, sockets=None):
                await super().startup(sockets)
                if self.started:
                    open_window()

        def shutdown():
            server.should_exit = True

        try:
            desktop = Desktop(shutdown)
            server = BrowserServer(uvicorn.Config(desktop, host=web.HOST, port=PORT, lifespan="off",
                                                   interface="asgi3", access_log=False, proxy_headers=False,
                                                   use_colors=False, log_level="warning"))
            server.run(sockets=[listener])
        finally:
            if windows_db.VERSION.exists():
                windows_db.stop()


if __name__ == "__main__":
    try:
        launch()
    except Exception:
        if os.environ.get("GITHUB_ACTIONS") != "true":
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, "请检查工作台是否已打开、本机端口、磁盘空间和安装目录权限。"
                                             "如需帮助，请联系管理员。", "Gridline 启动失败", 16)
        raise
