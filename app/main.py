"""Web application: JSON API, plain-text picks, admin API and the static pages."""

import asyncio
import contextlib
import logging
import time
from typing import Literal

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from . import admin
from .collector import Collector
from .config import ROOT, Settings
from .db import Database
from .scores import BUNDLED_DATE
from .visitors import Visitors
from .zulip import Zulip


def create_app(settings: Settings | None = None, transport=None, zulip_transport=None) -> FastAPI:
    """`transport` and `zulip_transport` let tests replace the network."""
    settings = settings or Settings()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        db = Database(settings.db_path)
        if settings.gateway_verify() is False:
            logging.getLogger(__name__).warning(
                "MH_TLS_VERIFY=false: the gateway's HTTPS certificate is not checked"
            )
        base_url = settings.base_url.rstrip("/") + "/"
        async with httpx.AsyncClient(
            base_url=base_url,
            timeout=settings.timeout,
            transport=transport,
            verify=settings.gateway_verify(),
        ) as client:
            app.state.settings = settings
            app.state.db = db
            app.state.visitors = Visitors(db)
            app.state.collector = Collector(settings, db, client)
            app.state.zulip = Zulip(settings, db, zulip_transport)
            app.state.collector.on_changes = app.state.zulip.notify
            task = asyncio.create_task(app.state.collector.run_forever())
            yield
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        db.close()

    app = FastAPI(title="Model Health", lifespan=lifespan)

    @app.middleware("http")
    async def no_stale_data(request: Request, call_next):
        response = await call_next(request)
        api = request.url.path.startswith("/api/")
        response.headers["Cache-Control"] = "no-store" if api else "no-cache"
        request.app.state.visitors.record(request, response)
        return response

    @app.get("/api/status")
    async def status():
        return app.state.collector.status()

    @app.get("/api/history")
    async def history(hours: float = Query(24, gt=0, le=24 * 30)):
        return {
            "generated_at": time.time(),
            "window_hours": hours,
            **app.state.collector.history(time.time() - hours * 3600),
        }

    @app.get("/api/scores")
    async def scores():
        updated = app.state.db.get_setting("scores_updated_at")
        return {
            "downloaded": time.strftime("%Y-%m-%d", time.localtime(updated)) if updated else BUNDLED_DATE,
            "models": app.state.collector.score_list(),
        }

    @app.get("/api/pick/{kind}", response_class=PlainTextResponse)
    async def pick(kind: Literal["best", "fastest", "smartest"]):
        model = app.state.collector.pick(kind)
        if model is None:
            raise HTTPException(503, "No suitable model right now")
        return model

    # Not linked from any page or listed in /docs. The password is what protects it.
    app.include_router(admin.router, include_in_schema=False)

    @app.get("/admin", include_in_schema=False)
    async def admin_page():
        return FileResponse(ROOT / "app" / "admin.html")

    @app.get("/healthz")
    async def healthz():
        return {"ok": True}

    app.mount("/", StaticFiles(directory=ROOT / "web", html=True))
    return app
