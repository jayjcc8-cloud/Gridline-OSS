"""Serve the local browser workspace without importing the web stack on CLI paths."""

import argparse
import subprocess
import sys
import webbrowser

from .runtime import ROOT, runtime, windows_install

DIST = ROOT / "web" / "dist"
HOST = "127.0.0.1"


def protected_workspace():
    from . import primary
    return runtime.mirror or primary.CONFIG is not None or (ROOT / ".local/automation-root").exists()


def local_app(*, read_only=False, registry=None):
    import psycopg
    from fastapi import FastAPI
    from fastapi.exceptions import RequestValidationError
    from fastapi.responses import JSONResponse

    app = FastAPI(title="Gridline 本机工作台", docs_url=None, redoc_url=None, openapi_url=None)

    def error(status, message):
        return JSONResponse({"detail": message}, status_code=status)

    @app.middleware("http")
    async def local_only(request, call_next):
        # Only our own browser origin. Do not trust forwarded host or port headers.
        server = request.scope["server"]
        host = f"{HOST}:{server[1]}"
        origin = request.headers.get("origin")
        if (request.headers.get("host") != host or origin not in (None, "http://" + host)
                or request.headers.get("sec-fetch-site") in ("cross-site", "same-site")):
            return error(403, "请从本机工作台打开此页面。")
        if request.method not in ("GET", "HEAD"):
            if (request.method != "POST" or not origin
                    or request.headers.get("content-type", "").split(";")[0] != "application/json"):
                return error(403, "请在本机页面确认操作。")
            if read_only and request.url.path != "/api/forecasts/reference-weather":
                return error(403, "此工作台只读。")
        if registry and request.url.path.startswith("/api/") and registry.enabled_markets() != registry.ENABLED_MARKETS:
            return error(409, "本机市场已改变，请重新打开工作台。")
        response = await call_next(request)
        response.headers.update({
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
                                       "object-src 'none'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'",
        })
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, exc):
        return error(422, "请检查所选市场、日期、版本和必填项目。")

    @app.exception_handler(psycopg.Error)
    async def database_error(request, exc):
        return error(503, "本地数据库暂不可用。请检查数据库状态，写入前先核对上次结果。")

    @app.exception_handler(FileNotFoundError)
    async def missing_file(request, exc):
        return error(404, "本机未找到所需原件，请检查授权资料是否已导入。")

    @app.exception_handler(ValueError)
    async def invalid_input(request, exc):
        return error(422, "当前资料或版本不适用于此操作，请换一个日期或核对市场配置。")

    @app.exception_handler(LookupError)
    async def missing_record(request, exc):
        return error(404, "未找到对应版本，请返回列表重新选择。")

    return app


def frontend(app, *, read_only=False, desktop=None):
    from fastapi.responses import HTMLResponse
    from fastapi.staticfiles import StaticFiles

    if DIST.is_dir():
        @app.get("/")
        @app.get("/index.html")
        def index():
            html = (DIST / "index.html").read_text(encoding="utf-8")
            if desktop:
                html = html.replace("<html ", f'<html data-desktop="{desktop}" ', 1)
            if read_only:
                html = html.replace("<html ", '<html data-mirror="true" ', 1)
            return HTMLResponse(html)

        app.mount("/", StaticFiles(directory=DIST), name="web")


def create_app(*, read_only=False, desktop=None):
    from . import operations, sample_api
    from .forecast import (entry_api, evidence_api, period_api, preview_api, reference_api,
                           report_api, workbench_api)
    from .markets import api as market_api, monitor_api, profiles_api, quality_api
    from .markets import registry
    from .modeling import api as modeling_api, diagnostics_api, forward_api
    from .portfolio import api as portfolio_api
    from .trading import api as trading_api
    from .upstream import api as upstream_api

    read_only = read_only or protected_workspace()
    app = local_app(read_only=read_only, registry=registry)
    app.get("/api/operations/context")(operations.context)
    app.get("/api/operations/audit")(operations.audit)
    for module in (reference_api, entry_api, workbench_api, report_api, monitor_api, profiles_api,
                   evidence_api, period_api, modeling_api, forward_api, portfolio_api, quality_api,
                   trading_api, preview_api, diagnostics_api, sample_api, market_api, upstream_api):
        app.include_router(module.router)
    if "hainan" in registry.ENABLED_MARKETS:
        from .markets.hainan import settlements_api
        app.include_router(settlements_api.router)

    if desktop:
        desktop.routes(app)
    frontend(app, read_only=read_only, desktop="ready" if desktop else None)
    return app


def main(argv):
    parser = argparse.ArgumentParser(prog="gridline web", description="打开本机工作台")
    parser.add_argument("--port", type=int, default=runtime.db_port + 20000, help="本机网页端口")
    parser.add_argument("--no-open", action="store_true", help="启动服务，不自动打开浏览器")
    parser.add_argument("--read-only", action="store_true", help="只允许查看")
    args = parser.parse_args(argv)
    if not 1024 <= args.port <= 65535 or args.port == runtime.db_port:
        parser.error("请选择未占用且不同于数据库的端口。")
    try:
        import fastapi  # noqa: F401
        import uvicorn
    except ImportError:
        parser.error("请先在项目目录执行 uv sync --locked --extra web")
    if not (DIST / "index.html").is_file():
        parser.error("网页尚未构建。请执行 pnpm --dir web install --frozen-lockfile 和 pnpm --dir web build")

    from . import local_db
    if not protected_workspace() and not args.read_only:
        # A fresh process binds the selected market before the API schemas are imported.
        if not local_db.PASSWORD_FILE.exists():
            if args.no_open or not sys.stdin.isatty():
                parser.error("请先运行 gridline init --market 选择的市场")
            subprocess.run([sys.executable, "-IB", "-c",
                            "from src.__main__ import _welcome; raise SystemExit(_welcome())"], check=True)
            if not local_db.PASSWORD_FILE.exists():
                return 0
        elif windows_install():
            from . import windows_db
            windows_db.resume()
        else:
            import psycopg
            try:
                with psycopg.connect(local_db.local_connection(autostart=False)):
                    pass
            except psycopg.OperationalError:
                local_db.start_database()

    url = f"http://{HOST}:{args.port}/"

    class BrowserServer(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets)
            if self.started:
                print(f"Gridline 工作台  {url}\n请保留此窗口。按 Ctrl+C 关闭工作台。", flush=True)
                if not args.no_open:
                    webbrowser.open(url)

    application = create_app(read_only=args.read_only)
    server = BrowserServer(uvicorn.Config(application, host=HOST, port=args.port, proxy_headers=False,
                                          access_log=False, log_level="warning"))
    server.run()
    return 0 if server.started else 1
