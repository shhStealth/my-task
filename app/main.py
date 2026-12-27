import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from . import clock
from .config import get_settings
from .db import Base, add_missing_columns, drop_legacy_unique, make_engine, make_sessionmaker
from .models import Partnership, User
from .notify import notify
from .points import sync_partnership
from .routers import auth, partnerships, tasks
from .storage import purge_expired_evidence
from .vault import Vault, is_initialized

log = logging.getLogger("mytask")
STATIC = Path(__file__).resolve().parent.parent / "static"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}

CSP = ("default-src 'self'; img-src 'self' blob: data:; media-src 'self' blob:; style-src 'self'; "
       "script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")


def background_tick(app: FastAPI) -> None:
    db = app.state.SessionLocal()
    try:
        today = clock.today()
        for p in db.scalars(select(Partnership).where(Partnership.status == "active")).all():
            sync_partnership(db, p, today)
        db.commit()
        n = purge_expired_evidence(db)
        if n:
            log.info("Retention: deleted %d evidence file(s)", n)
    except Exception:
        log.exception("Background sync failed")
        db.rollback()
    finally:
        db.close()


def create_app(run_background: bool = True) -> FastAPI:
    settings = get_settings()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    settings.media_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(settings.media_dir, 0o700)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        task = None
        db = app.state.SessionLocal()
        try:
            if is_initialized(db):
                log.info("Evidence vault is locked until a user logs in")
                for admin in db.scalars(select(User).where(User.is_admin.is_(True))).all():
                    notify(admin, "My Task restarted. Log in to unlock photos and videos.")
        finally:
            db.close()
        if run_background:
            async def loop():
                while True:
                    await run_in_threadpool(background_tick, app)
                    await asyncio.sleep(settings.background_interval_s)
            task = asyncio.create_task(loop())
        yield
        if task:
            task.cancel()

    app = FastAPI(title="My Task", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    engine = make_engine(settings.database_url)
    Base.metadata.create_all(engine)
    add_missing_columns(engine)
    if drop_legacy_unique(engine, "occurrences", ("task_id", "window_start")):
        log.info("Migrated occurrences table (allow repeat completions)")
    app.state.engine = engine
    app.state.SessionLocal = make_sessionmaker(engine)
    app.state.settings = settings
    app.state.vault = Vault()

    @app.middleware("http")
    async def security(request: Request, call_next):
        # CSRF: state-changing API calls must carry a custom header, which cross-site pages cannot set
        # without a CORS preflight (and we never answer preflights).
        if request.url.path.startswith("/api/") and request.method not in SAFE_METHODS:
            if request.headers.get("x-mytask") != "1":
                return JSONResponse({"detail": "Missing X-MyTask header"}, status_code=403)
        response = await call_next(request)
        response.headers.setdefault("Content-Security-Policy", CSP)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Permissions-Policy"] = "geolocation=(), microphone=(self), camera=(self)"
        if request.url.path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store")
        elif request.url.path.startswith("/static/"):
            response.headers.setdefault("Cache-Control", "no-cache")  # revalidate, so updates show at once
        return response

    app.include_router(auth.router)
    app.include_router(partnerships.router)
    app.include_router(tasks.router)

    @app.get("/api/health")
    def health():
        return {"ok": True}

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/manifest.webmanifest")
    def manifest():
        return FileResponse(STATIC / "manifest.webmanifest", media_type="application/manifest+json")

    @app.get("/{path:path}", include_in_schema=False)
    def spa(path: str):
        if path.startswith("api/"):
            return JSONResponse({"detail": "Not found"}, status_code=404)
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})

    return app


def app_factory() -> FastAPI:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    return create_app()
