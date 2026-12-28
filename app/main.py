"""FastAPI application factory and startup."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone
import logging
from pathlib import Path
import shutil
import sqlite3
import threading
import time

from alembic import command
from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app.config import AppConfig, get_bundle_root, load_config
from app.database import Base, create_db_engine, create_session_factory
from app.models import User
from app.modules import OPTIONAL_MODULES
from app.routers import accessions, auth, condition_checks, exhibitions, imports, loans, objects, recent, reports, settings, setup, vocabularies
from app.security import LoginRateLimiter, hash_password, require_user, resolve_session_user
from app.services.backup_service import _BACKUP_LOCK, BackupScheduler, get_backup_error_state
from app.services.media_service import SAFE_INLINE_IMAGE_EXTENSIONS, audit_existing_image_files
from app.services.network_service import is_request_host_and_origin_allowed
from app.services.seed_service import seed_demo_data
from app.services.setup_service import get_setting, is_setup_completed, set_setting


def _backup_db_before_migration(config: AppConfig, alembic_cfg: AlembicConfig) -> Path | None:
    """Copy the SQLite DB to a timestamped safety backup if pending migrations exist."""
    if not config.db_path.is_file() or config.db_path.stat().st_size == 0:
        return None
    target_head = ScriptDirectory.from_config(alembic_cfg).get_current_head()
    current_rev: str | None = None
    try:
        conn = sqlite3.connect(f"file:{config.db_path}?mode=ro", uri=True)
        try:
            row = conn.execute("SELECT version_num FROM alembic_version LIMIT 1").fetchone()
            current_rev = str(row[0]) if row else None
        except sqlite3.OperationalError:
            current_rev = None
        finally:
            conn.close()
    except sqlite3.Error:
        return None

    if current_rev == target_head:
        return None

    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    config.backups_dir.mkdir(parents=True, exist_ok=True)
    backup_path = config.backups_dir / f"pre_migration_{current_rev or 'init'}_{ts}.db"
    src = sqlite3.connect(str(config.db_path), timeout=30.0)
    dst = sqlite3.connect(str(backup_path))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return backup_path


def run_migrations(config: AppConfig) -> None:
    """Apply all pending Alembic migrations to the configured SQLite database."""
    bundle_root = get_bundle_root()
    alembic_cfg = AlembicConfig(str(bundle_root / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(bundle_root / "migrations"))
    alembic_cfg.set_main_option("sqlalchemy.url", config.database_url)
    _backup_db_before_migration(config, alembic_cfg)
    command.upgrade(alembic_cfg, "head")


_DEMO_BLOCKED_PREFIXES = (
    "/settings/fs/",
    "/setup/fs/",
    "/settings/backup/restore",
    "/settings/backup/schedule",
    "/settings/backup/run-folder",
    "/settings/backup/dismiss-error",
    "/settings/import/",
    "/settings/general",
    "/settings/service/",
    "/settings/users/",
    "/profile/password",
)


def _is_blocked_in_demo_mode(method: str, path: str) -> bool:
    if (
        path.startswith("/settings/fs/")
        or path.startswith("/setup/fs/")
        or path.startswith("/settings/backup/download")
        or path.startswith("/settings/backup/files/")
        or path.startswith("/settings/export")
        or path.startswith("/settings/import/")
    ):
        return True
    if method in ("POST", "PUT", "DELETE", "PATCH"):
        if any(path.startswith(p) for p in _DEMO_BLOCKED_PREFIXES):
            return True
        if path.startswith("/settings/features/") and path.endswith("/erase"):
            return True
    return False


def _ensure_demo_seeded(session_factory, config: AppConfig) -> None:
    """Seed the demo database on startup when COLLECTIONS_DEMO_MODE=true."""
    from sqlalchemy import select
    from app.models import User

    with session_factory() as db:
        for uname, dname, role, pw in (
            ("admin", "Demo Administrator", "admin", "demo-admin-pass"),
            ("volunteer", "Demo Editor", "user", "demo-editor-pass"),
            ("viewer", "Demo Viewer", "viewer", "demo-viewer-pass"),
        ):
            if db.execute(select(User).where(User.username == uname)).scalar_one_or_none() is None:
                db.add(
                    User(
                        username=uname,
                        display_name=dname,
                        email=f"{uname}@demo.local",
                        password_hash=hash_password(pw),
                        role=role,
                        is_active=True,
                    )
                )
        db.commit()

        if not is_setup_completed(db):
            set_setting(db, "institution_name", "Oakridge Historical Society (Demo)")
            set_setting(db, "setup_completed", "true")
            db.commit()
            seed_demo_data(db, config, count=60, generate_images=True)


_demo_logger = logging.getLogger(__name__)


def reset_demo_environment(engine, session_factory, config: AppConfig) -> None:
    """Wipe all demo data/media and re-seed fresh sample data (only allowed in demo mode)."""
    if not config.demo_mode:
        raise RuntimeError("Demo reset is only allowed when COLLECTIONS_DEMO_MODE is enabled.")

    with _BACKUP_LOCK:
        with engine.connect() as conn:
            is_sqlite = engine.dialect.name == "sqlite"
            if is_sqlite:
                conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
            try:
                for table in reversed(Base.metadata.sorted_tables):
                    conn.execute(table.delete())
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                if is_sqlite:
                    conn.exec_driver_sql("PRAGMA foreign_keys = ON")
        engine.dispose()

        for subdir in (
            config.images_dir,
            config.thumbs_dir,
            config.previews_dir,
            config.docs_dir,
            config.data_dir / "imports_staging",
        ):
            if subdir.is_dir():
                for child in list(subdir.iterdir()):
                    if child.is_dir():
                        shutil.rmtree(child, ignore_errors=True)
                    else:
                        try:
                            child.unlink()
                        except OSError:
                            pass
            else:
                subdir.mkdir(parents=True, exist_ok=True)

        _ensure_demo_seeded(session_factory, config)


class DemoResetScheduler:
    """Background daemon that periodically resets the database in public demo mode."""

    def __init__(self, engine, session_factory, config: AppConfig) -> None:
        self._engine = engine
        self._session_factory = session_factory
        self._config = config
        self._interval = max(60.0, float(config.demo_reset_minutes) * 60.0)
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._loop,
            name="collections-demo-reset",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)

    def _loop(self) -> None:
        while not self._stop_event.wait(self._interval):
            try:
                reset_demo_environment(self._engine, self._session_factory, self._config)
                _demo_logger.info("Public demo database reset completed.")
            except Exception:
                _demo_logger.exception("Public demo database reset failed.")


def create_app(
    data_dir: Path | str | None = None,
    *,
    auto_migrate: bool = True,
    enable_scheduler: bool = True,
) -> FastAPI:
    """Create and configure the FastAPI application."""
    config = load_config(data_dir)
    if auto_migrate:
        run_migrations(config)
    audit_existing_image_files(config)

    engine = create_db_engine(config.database_url)
    session_factory = create_session_factory(engine)
    if config.demo_mode:
        _ensure_demo_seeded(session_factory, config)
    scheduler = BackupScheduler(session_factory, config, check_interval_seconds=60.0)
    demo_scheduler = DemoResetScheduler(engine, session_factory, config) if config.demo_mode else None

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if enable_scheduler:
            scheduler.start()
            if demo_scheduler is not None:
                demo_scheduler.start()
        try:
            yield
        finally:
            if demo_scheduler is not None:
                demo_scheduler.stop()
            scheduler.stop()
            engine.dispose()

    app = FastAPI(title="Collections Database", docs_url=None, redoc_url=None, lifespan=lifespan)
    app.state.config = config
    app.state.engine = engine
    app.state.session_factory = session_factory
    app.state.login_limiter = LoginRateLimiter()
    app.state.backup_scheduler = scheduler
    app.state.demo_reset_scheduler = demo_scheduler
    app.state.reset_demo = (
        (lambda: reset_demo_environment(engine, session_factory, config))
        if config.demo_mode
        else None
    )
    app.state.run_migrations = run_migrations
    app.state.allowed_hosts_cache = ("", 0.0)

    @app.middleware("http")
    async def enforce_allowed_hosts_and_origins(request: Request, call_next):
        path = request.url.path
        if path != "/health":
            if config.demo_mode and _is_blocked_in_demo_mode(request.method, path):
                return PlainTextResponse(
                    "This action is disabled in public demo mode.",
                    status_code=403,
                )

            cached_val = ""
            if not config.demo_mode:
                cached_val, expires_mono = app.state.allowed_hosts_cache
                now_mono = time.monotonic()
                if now_mono >= expires_mono:
                    with session_factory() as db:
                        cached_val = get_setting(db, "allowed_hosts", "")
                    app.state.allowed_hosts_cache = (cached_val, now_mono + 2.0)

            req_scheme = (
                request.headers.get("x-forwarded-proto") or request.url.scheme
            ).split(",")[0].strip()
            ok, reason = is_request_host_and_origin_allowed(
                method=request.method,
                host_header=request.headers.get("host"),
                origin_header=request.headers.get("origin"),
                allowed_hosts_raw=cached_val,
                referer_header=request.headers.get("referer"),
                request_scheme=req_scheme,
                enforce_host_allowlist=not config.demo_mode,
            )
            if not ok:
                return PlainTextResponse(reason, status_code=400)

            # Enforce read-only 'viewer' role across all mutating endpoints
            if request.method in ("POST", "PUT", "DELETE", "PATCH") and path not in (
                "/login",
                "/logout",
                "/profile",
                "/profile/password",
                "/objects/columns",
            ):
                raw_token = request.cookies.get(config.session_cookie_name)
                if raw_token:
                    with session_factory() as db:
                        sess_user = resolve_session_user(db, raw_token)
                    if sess_user is not None and sess_user.role == "viewer":
                        return PlainTextResponse(
                            "Read-only viewer accounts cannot modify collection data.",
                            status_code=403,
                        )
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        if request.method in ("POST", "PUT", "DELETE") and (
            path.startswith("/settings") or path.startswith("/setup")
        ):
            app.state.allowed_hosts_cache = ("", 0.0)
        return response

    def _inject_global_template_context(_request: Request) -> dict[str, object]:
        try:
            with session_factory() as db:
                return {"scheduled_backup_error": get_backup_error_state(db)}
        except Exception:
            return {"scheduled_backup_error": None}

    app_dir = get_bundle_root() / "app"
    templates = Jinja2Templates(
        directory=str(app_dir / "templates"),
        context_processors=[_inject_global_template_context],
    )
    templates.env.globals["OPTIONAL_MODULES"] = OPTIONAL_MODULES
    templates.env.globals["demo_mode"] = config.demo_mode
    app.state.templates = templates
    app.mount("/static", StaticFiles(directory=str(app_dir / "static")), name="static")

    media_root = config.media_dir.resolve()
    docs_root = config.docs_dir.resolve()

    @app.get("/media/{media_path:path}", name="media")
    def serve_authenticated_media(
        media_path: str,
        current_user: User = Depends(require_user),
    ):
        if (
            not media_path
            or "\x00" in media_path
            or "\\" in media_path
            or media_path.startswith("/")
            or any(part in ("..", ".", "") for part in media_path.split("/"))
        ):
            raise HTTPException(status_code=404, detail="Media file not found.")
        target = (media_root / media_path).resolve()
        if not target.is_relative_to(media_root) or not target.is_file():
            raise HTTPException(status_code=404, detail="Media file not found.")
        headers: dict[str, str] = {
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox",
        }
        if target.is_relative_to(docs_root):
            headers["Content-Disposition"] = "attachment"
            headers["Cache-Control"] = "private, no-store"
            return FileResponse(path=str(target), headers=headers)
        if target.suffix.lower() not in SAFE_INLINE_IMAGE_EXTENSIONS:
            headers["Content-Disposition"] = "attachment"
            headers["Cache-Control"] = "private, no-store"
            return FileResponse(path=str(target), media_type="application/octet-stream", headers=headers)
        headers["Cache-Control"] = "private, max-age=86400"
        return FileResponse(path=str(target), headers=headers)

    app.include_router(setup.router)
    app.include_router(auth.router)
    app.include_router(objects.router)
    app.include_router(exhibitions.router)
    app.include_router(loans.router)
    app.include_router(accessions.router)
    app.include_router(condition_checks.router)
    app.include_router(vocabularies.router)
    app.include_router(recent.router)
    app.include_router(imports.router)
    app.include_router(reports.router)
    app.include_router(settings.router)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "app": "shoebox"}

    return app


_default_app: FastAPI | None = None


def __getattr__(name: str) -> FastAPI:
    """Lazily build the default app for `uvicorn app.main:app` without side effects on plain import."""
    global _default_app
    if name == "app":
        if _default_app is None:
            _default_app = create_app()
        return _default_app
    raise AttributeError(name)
