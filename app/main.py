"""Nathavaram voter list application."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.orm import Session

from app import __version__
from app.config import ROOT, load_settings
from app import database
from app.database import dispose_db, ensure_sqlite_parent, get_db, init_db
from app.deps import csrf_guard
from app.migrate import run_migrations
from app.routers import approvals, auth, campaigns, issues, master_data, reports, sync, users, voters
from app.services.bootstrap import seed_admin
from app.services.campaign_scheduler import scheduler_loop
from app.services.throttle import LoginThrottle
from app.web.approval_routes import router as approval_web_router
from app.web.campaign_routes import router as campaign_web_router
from app.web.import_routes import router as import_web_router
from app.web.issue_routes import router as issue_web_router
from app.web.routes import LoginRequired, PasswordChangeRequired
from app.web.routes import router as web_router
from app.web.templates import render

logger = logging.getLogger("nathavaram")

# Interval between retention scrubs after the startup pass. Tests patch this down.
RETENTION_INTERVAL_SECONDS = 24 * 3600


async def run_retention_loop(
    stop_event: asyncio.Event,
    scrub_fn,
    interval: float,
) -> None:
    """Startup scrub, then periodic scrub until ``stop_event`` is set.

    Lifespan and tests share this function so the scheduler behaviour is covered for real.
    ``scrub_fn`` is a sync callable run via ``asyncio.to_thread`` (no args).
    ``interval`` is the seconds between scrubs (injectable for tests).
    """
    try:
        await asyncio.to_thread(scrub_fn)
    except Exception as exc:
        logger.error(
            "Change-request retention scrub failed operation=retention_scrub "
            "exc_type=%s",
            type(exc).__name__,
        )
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
            break
        except asyncio.TimeoutError:
            try:
                await asyncio.to_thread(scrub_fn)
            except Exception as exc:
                logger.error(
                    "Change-request retention scrub failed operation=retention_scrub "
                    "exc_type=%s",
                    type(exc).__name__,
                )


def create_app() -> FastAPI:
    settings = load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logging.basicConfig(level=logging.INFO)
        # Migrations open the SQLite file before init_db runs, so create its directory first.
        ensure_sqlite_parent(settings.database_url)
        run_migrations(settings.database_url)
        init_db(settings.database_url)
        # Create the photo root so a fresh service-owned directory appears without a host change.
        Path(settings.issue_photo_dir).mkdir(parents=True, exist_ok=True)
        Path(settings.campaign_photo_dir).mkdir(parents=True, exist_ok=True)
        if database.SessionLocal is None:
            raise RuntimeError("Database session factory was not created")
        db = database.SessionLocal()
        try:
            seed_admin(db, settings)
        finally:
            db.close()
        stop_event = asyncio.Event()
        scheduler_task = asyncio.create_task(scheduler_loop(app, stop_event))
        retention_stop = asyncio.Event()
        # Cooperative stop for in-flight to_thread scrub batches (lifespan finally sets this).
        retention_scrub_stop = asyncio.Event()
        app.state.retention_scrub_stop = retention_scrub_stop

        def _run_scrub() -> None:
            from app.services.approvals import scrub_expired_decided_requests

            if database.SessionLocal is None:
                return
            session = database.SessionLocal()
            try:
                scrub_expired_decided_requests(
                    session,
                    settings.request_retention_days,
                    should_stop=retention_scrub_stop.is_set,
                )
            finally:
                session.close()

        retention_task = asyncio.create_task(
            run_retention_loop(retention_stop, _run_scrub, RETENTION_INTERVAL_SECONDS)
        )
        app.state.campaign_scheduler_stop = stop_event
        app.state.campaign_scheduler_task = scheduler_task
        try:
            yield
        finally:
            retention_scrub_stop.set()
            retention_stop.set()
            try:
                await asyncio.wait_for(retention_task, timeout=2)
            except asyncio.TimeoutError:
                retention_task.cancel()
                try:
                    await retention_task
                except asyncio.CancelledError:
                    pass
            except asyncio.CancelledError:
                retention_task.cancel()
                try:
                    await retention_task
                except asyncio.CancelledError:
                    pass
                raise
            except Exception:
                retention_task.cancel()
                try:
                    await retention_task
                except (asyncio.CancelledError, Exception):
                    pass
            stop_event.set()
            try:
                await asyncio.wait_for(scheduler_task, timeout=5)
            except asyncio.TimeoutError:
                scheduler_task.cancel()
                try:
                    await scheduler_task
                except asyncio.CancelledError:
                    pass
            except asyncio.CancelledError:
                scheduler_task.cancel()
                try:
                    await scheduler_task
                except asyncio.CancelledError:
                    pass
                raise
            except Exception:
                scheduler_task.cancel()
                try:
                    await scheduler_task
                except (asyncio.CancelledError, Exception):
                    pass
            dispose_db()

    app = FastAPI(
        title=settings.app_name,
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        dependencies=[Depends(csrf_guard)],
    )
    app.state.settings = settings
    # In-memory, per-process login limiter; see docs/SECURITY.md for the caveats.
    app.state.login_throttle = LoginThrottle()

    @app.middleware("http")
    async def limit_import_upload_body(request: Request, call_next):
        """Reject oversize import uploads before Starlette buffers the multipart body."""
        from app.constants import IMPORT_BYTE_LIMIT
        from app.deps import IMPORT_UPLOAD_PATHS, import_body_too_large
        from app.services.voter_imports.constants import MULTIPART_OVERHEAD

        if request.method == "POST" and request.url.path in IMPORT_UPLOAD_PATHS:
            if import_body_too_large(request):
                return JSONResponse({"detail": "Upload larger than 5 MB"}, status_code=413)
            # Streamed byte counter when Content-Length is absent or understated.
            limit = IMPORT_BYTE_LIMIT + MULTIPART_OVERHEAD
            received = {"n": 0, "over": False}
            inner = request._receive

            async def receive():  # noqa: ANN202
                message = await inner()
                if message["type"] == "http.request":
                    body = message.get("body", b"") or b""
                    received["n"] += len(body)
                    if received["n"] > limit:
                        received["over"] = True
                        raise RuntimeError("import_upload_too_large")
                return message

            request._receive = receive  # type: ignore[method-assign]
            try:
                return await call_next(request)
            except RuntimeError as exc:
                if "import_upload_too_large" in str(exc) or received["over"]:
                    return JSONResponse({"detail": "Upload larger than 5 MB"}, status_code=413)
                raise
        return await call_next(request)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self'; style-src 'self'; "
            "font-src 'self'; script-src 'self'; form-action 'self'; "
            "frame-ancestors 'none'; base-uri 'self'"
        )
        return response

    @app.exception_handler(LoginRequired)
    async def need_login(request: Request, exc: LoginRequired):
        return RedirectResponse(f"/login?next={quote(exc.next_path)}", status_code=303)

    @app.exception_handler(PasswordChangeRequired)
    async def need_password_change(request: Request, exc: PasswordChangeRequired):
        return RedirectResponse("/change-password", status_code=303)

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        # A dict detail {"code", "message"} becomes {"detail": message, "code": code}.
        body: dict = {"detail": exc.detail}
        if isinstance(exc.detail, dict) and "code" in exc.detail:
            body = {"detail": exc.detail.get("message", ""), "code": exc.detail["code"]}
        if request.url.path.startswith("/api") or request.url.path == "/healthz":
            return JSONResponse(body, status_code=exc.status_code, headers=exc.headers)
        if exc.status_code == 404:
            return render(request, "404.html", {"user": None}, status_code=404)
        return JSONResponse(body, status_code=exc.status_code, headers=exc.headers)

    @app.get("/healthz")
    def healthz(db: Session = Depends(get_db)) -> dict:
        db.execute(text("SELECT 1"))
        return {"status": "ok"}

    app.include_router(auth.router)
    app.include_router(users.router)
    app.include_router(voters.router)
    app.include_router(approvals.router)
    app.include_router(reports.router)
    app.include_router(master_data.router)
    app.include_router(sync.router)
    app.include_router(issues.router)
    app.include_router(campaigns.router)
    app.include_router(web_router)
    app.include_router(approval_web_router)
    app.include_router(import_web_router)
    app.include_router(issue_web_router)
    app.include_router(campaign_web_router)
    app.mount("/static", StaticFiles(directory=str(ROOT / "app" / "static")), name="static")
    logger.info("Nathavaram voter list %s ready", __version__)
    return app
