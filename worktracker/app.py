"""Standalone tracker application (``APP_MODE=tracker``)."""
from __future__ import annotations

import asyncio
import logging
import os
import pathlib
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import builtin_skills
from .api import page, router, waka
from .budgets import BudgetGate
from .config import Settings
from .pr_review import start_pr_review_worker, stop_pr_review_worker
from .pr_review_api import router as pr_review_router
from .refresh_scheduler import start_alerts
from .security_headers import install_security_headers
from .skills_api import router as skills_router
from .skills_catalog import router as skills_catalog
from .store import TrackerStore

ROOT = pathlib.Path(__file__).resolve().parents[1]


def create_tracker_app(settings: Settings | None = None,
                       store: TrackerStore | None = None,
                       config_dir: str | pathlib.Path | None = None,
                       state_dir: str | pathlib.Path | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    config_dir = pathlib.Path(config_dir or os.environ.get("ROUTER_CONFIG_DIR") or ROOT)
    state_dir = pathlib.Path(state_dir or os.environ.get("ROUTER_STATE_DIR") or config_dir / "state")
    owns_store = store is None
    store = store or (TrackerStore(settings.database_url, settings)
                      if settings.database_url else None)

    alert_task: asyncio.Task | None = None
    pr_review_task: asyncio.Task | None = None

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        nonlocal alert_task, pr_review_task
        if not settings.trusted_proxies.strip() and settings.public_url.startswith("https://"):
            logging.getLogger("uvicorn.error").warning(
                "TRACKER_PUBLIC_URL is https but TRACKER_TRUSTED_PROXIES is empty; "
                "X-Forwarded-For/Proto are ignored, so login throttling will key every "
                "client to the proxy address and HTTPS cookies may downgrade")
        if settings.require_https and not settings.public_url:
            logging.getLogger("uvicorn.error").warning(
                "TRACKER_REQUIRE_HTTPS is set without TRACKER_PUBLIC_URL; passkey "
                "origins rely on the request scheme")
        if app.state.wt_store is not None:
            # The builtin skills ship in the image; seeding is idempotent and
            # must never keep the app from starting.
            try:
                await asyncio.to_thread(builtin_skills.seed, app.state.wt_store)
            except Exception as exc:
                logging.getLogger("uvicorn.error").warning(
                    "builtin skills could not be seeded: %s", exc)
        alert_task = start_alerts(app)
        pr_review_task = start_pr_review_worker(app)
        yield
        if alert_task:
            alert_task.cancel()
        drained = await stop_pr_review_worker(pr_review_task)
        if not drained:
            logging.getLogger("uvicorn.error").warning(
                "PR review worker did not drain within the shutdown grace period; "
                "leaving the tracker store open for its background thread")
        if owns_store and app.state.wt_store is not None and drained:
            app.state.wt_store.close()

    app = FastAPI(title="NikTrack", version="2.0.0", lifespan=lifespan,
                  docs_url="/worktracker/docs", openapi_url="/worktracker/openapi.json")
    install_security_headers(app)
    allowed_hosts = [item.strip() for item in settings.allowed_hosts.split(",") if item.strip()]
    if allowed_hosts:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts)
    app.state.wt_settings = settings
    app.state.wt_store = store
    app.state.wt_budget_gate = BudgetGate(store, settings) if store else None
    app.state.wt_config_dir = config_dir
    app.state.wt_state_dir = state_dir
    app.state.wt_runtime = None
    app.state.wt_app_mode = os.environ.get("APP_MODE", "tracker")
    app.state.wt_remote_url = ""

    app.include_router(page)
    app.include_router(router, prefix="/worktracker/api")
    app.include_router(pr_review_router, prefix="/worktracker/api")
    app.include_router(skills_router, prefix="/worktracker/api")
    app.include_router(waka, prefix="/api/v1")
    app.include_router(skills_catalog)

    @app.get("/healthz")
    async def healthz():
        if app.state.wt_store is None:
            return JSONResponse({"status": "degraded", "database": False}, status_code=503)
        try:
            status = app.state.wt_store.status()
        except Exception as exc:
            return JSONResponse({"status": "error", "database": True, "error": str(exc)},
                                status_code=503)
        return {"status": "ok", "mode": app.state.wt_app_mode, "database": True, **status}

    return app


app = create_tracker_app()
