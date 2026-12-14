"""FastAPI application entry point."""

import asyncio
import contextlib
import logging
import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError

from app import db as database
from app.config import get_settings
from app.migrations import run_migrations
from app.models import User
from app.routers import admin, auth, books, collections, discover, docs, health, kobo, libraries, me, shelves, users
from app.security import hash_password
from app.services import backups
from app.services.scanner import scan_manager

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("naiteca")
MYSQL_ACCESS_DENIED = 1045
_KOBO_TOKEN_PATH = re.compile(r"(/(?:api/)?kobo/)[^/\s?]+")


class KoboTokenLogFilter(logging.Filter):
    """Keep the bearer URL used by Kobo out of Uvicorn access logs."""

    @staticmethod
    def _redact(value):
        return _KOBO_TOKEN_PATH.sub(r"\1[redactado]", value) if isinstance(value, str) else value

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = self._redact(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(self._redact(value) for value in record.args)
        elif isinstance(record.args, dict):
            record.args = {key: self._redact(value) for key, value in record.args.items()}
        return True


logging.getLogger("uvicorn.access").addFilter(KoboTokenLogFilter())


def wait_for_database(timeout: float = 90.0, interval: float = 2.0) -> None:
    """Wait until the database accepts connections; `docker compose restart` does not wait for MySQL."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            with database.engine.connect():
                return
        except OperationalError as exc:
            code = exc.orig.args[0] if exc.orig is not None and exc.orig.args else None
            if code == MYSQL_ACCESS_DENIED:
                logger.error(
                    "MySQL rejected MYSQL_USER/MYSQL_PASSWORD. The MySQL volume keeps the passwords it was "
                    "first created with; editing .env afterwards does not change them."
                )
                raise
            if time.monotonic() >= deadline:
                raise
            logger.info("Database not reachable yet (%s); retrying in %.0fs.", code, interval)
            time.sleep(interval)


def bootstrap_admin() -> None:
    """Create the first administrator from INITIAL_ADMIN_* when the user table is empty."""
    settings = get_settings()
    username = settings.initial_admin_username.strip().lower()
    password = settings.initial_admin_password
    if not username or not password:
        return
    if len(password) < 8:
        logger.error("INITIAL_ADMIN_PASSWORD must have at least 8 characters; admin not created.")
        return
    with database.SessionLocal() as db:
        if db.scalar(select(func.count()).select_from(User)):
            return
        db.add(
            User(
                username=username,
                display_name=settings.initial_admin_username.strip(),
                password_hash=hash_password(password),
                is_admin=True,
                must_change_password=True,
            )
        )
        db.commit()
        logger.info("Initial administrator '%s' created (must change password).", username)


async def periodic_scan(interval_minutes: int) -> None:
    while True:
        await asyncio.sleep(interval_minutes * 60)
        scan_manager.start()


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    for folder in (settings.cache_dir, settings.backup_dir):
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            logger.warning("Cannot create %s: %s", folder, exc)
    task = None
    if settings.run_migrations_on_startup:
        await asyncio.to_thread(wait_for_database)
        recovered = False
        if settings.is_mysql:
            recovered = await asyncio.to_thread(backups.recover_interrupted_restore)
        await asyncio.to_thread(run_migrations)
        await asyncio.to_thread(bootstrap_admin)
        if recovered or settings.scan_on_startup:
            scan_manager.start()
        if settings.scan_interval_minutes > 0:
            task = asyncio.create_task(periodic_scan(settings.scan_interval_minutes))
    yield
    if task:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    scan_manager.stop()


settings = get_settings()
app = FastAPI(
    title="Naiteca API",
    version="1.0.0",
    lifespan=lifespan,
    root_path="/api",
    servers=[{"url": "/api"}],
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

if settings.allowed_cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.allowed_cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=["Accept", "Authorization", "Content-Type", "X-Naiteca-Client"],
        expose_headers=["Content-Disposition", "Retry-After", "X-Naiteca-Reason"],
    )

for module in (health, auth, me, kobo, libraries, collections, books, discover, shelves, users, admin, docs):
    app.include_router(module.router)
