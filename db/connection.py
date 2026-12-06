# db/connection.py
"""
Database connection pool, retry logic, async engine, and health checks.

Provides:
- Synchronous SQLAlchemy engine + session management (get_session)
- Loop-safe Async SQLAlchemy engine + session management (get_async_session)
- Non-superuser application-role engine/session (get_app_engine, get_app_session)
- Health check and wait_for_db with retry/backoff
- Custom domain exceptions
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncGenerator, Callable, Generator
from contextlib import asynccontextmanager, contextmanager
from typing import Any
from weakref import WeakKeyDictionary

from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.orm import Session, sessionmaker

from config.logging_config import get_logger
from config.settings import get_settings

logger = get_logger(__name__)

_ASYNC_MAX_CONCURRENCY = 4


# ---------------------------------------------------------------------------
# Custom Exceptions
# ---------------------------------------------------------------------------
class DatabaseConnectionError(Exception):
    """Raised when the database cannot be reached after retries."""


class DatabaseQueryError(Exception):
    """Raised when a database query fails."""


# ---------------------------------------------------------------------------
# Sync Engine & Session
# ---------------------------------------------------------------------------
_engine = None
_SessionFactory = None
_app_engine = None
_AppSessionFactory = None


@contextmanager
def _managed_sync_session(
    factory_getter: Callable[[], sessionmaker[Session]],
    label: str,
) -> Generator[Session, None, None]:
    """Commit on clean exit; roll back and log on SQLAlchemy or unexpected errors."""
    session = factory_getter()()
    try:
        yield session
        session.commit()
    except SQLAlchemyError as e:
        session.rollback()
        logger.exception("%s error — rolled back", label)
        raise DatabaseQueryError(str(e)) from e
    except Exception:
        session.rollback()
        logger.exception("Unexpected error in %s — rolled back", label)
        raise
    finally:
        session.close()


def get_engine():
    """Get or create the synchronous SQLAlchemy engine (singleton)."""
    global _engine
    if _engine is None:
        settings = get_settings()
        if not settings.database_url:
            raise DatabaseConnectionError(
                "Admin DATABASE_URL is not configured (runtime is running in app-only mode)."
            )
        _engine = create_engine(
            settings.database_url,
            pool_size=settings.db_pool_size,
            max_overflow=settings.db_max_overflow,
            pool_pre_ping=True,
            echo=False,
            hide_parameters=True,
        )
        logger.info(
            "Sync engine created: pool_size=%d, max_overflow=%d",
            settings.db_pool_size,
            settings.db_max_overflow,
        )
    return _engine


def get_session_factory():
    """Get or create the session factory (singleton)."""
    global _SessionFactory
    if _SessionFactory is None:
        _SessionFactory = sessionmaker(bind=get_engine(), expire_on_commit=False)
    return _SessionFactory


@contextmanager
def get_session() -> Generator[Session, None, None]:
    """
    Context-managed database session.
    Commits on success, rolls back + logs on failure.

    Usage:
        with get_session() as session:
            result = session.execute(text("SELECT 1"))
    """
    with _managed_sync_session(get_session_factory, "Database session") as session:
        yield session


# ---------------------------------------------------------------------------
# Application-Role Engine & Session (non-superuser, read-only)
# ---------------------------------------------------------------------------
def get_app_engine():
    """Get or create the non-superuser application-role engine (singleton)."""
    global _app_engine
    if _app_engine is None:
        settings = get_settings()
        if not settings.app_database_url:
            raise DatabaseConnectionError(
                "APP_DATABASE_URL is not configured. Set POSTGRES_APP_PASSWORD "
                "(or APP_DATABASE_URL) in .env and run `python -m etl.restore` to create the role."
            )
        _app_engine = create_engine(
            settings.app_database_url,
            pool_size=settings.db_pool_size,
            max_overflow=settings.db_max_overflow,
            pool_pre_ping=True,
            echo=False,
            hide_parameters=True,
        )
        logger.info(
            "App engine created (role=%s, pool_size=%d, max_overflow=%d)",
            settings.postgres_app_user,
            settings.db_pool_size,
            settings.db_max_overflow,
        )
    return _app_engine


def get_app_session_factory():
    """Get or create the application-role session factory (singleton)."""
    global _AppSessionFactory
    if _AppSessionFactory is None:
        _AppSessionFactory = sessionmaker(bind=get_app_engine(), expire_on_commit=False)
    return _AppSessionFactory


@contextmanager
def get_app_session() -> Generator[Session, None, None]:
    """
    Context-managed session bound to the non-superuser application role.
    Commits on success, rolls back + logs on failure.

    Usage:
        with get_app_session() as session:
            result = session.execute(text("SELECT count(*) FROM raw.invoices"))
    """
    with _managed_sync_session(get_app_session_factory, "App database session") as session:
        yield session


# ---------------------------------------------------------------------------
# Async Engine & Session (Scoped per active event loop)
# ---------------------------------------------------------------------------
_async_engines: WeakKeyDictionary[asyncio.AbstractEventLoop, AsyncEngine] = WeakKeyDictionary()
_app_async_engines: WeakKeyDictionary[asyncio.AbstractEventLoop, AsyncEngine] = WeakKeyDictionary()
_async_semaphores: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    WeakKeyDictionary()
)
_fallback_async_engine: AsyncEngine | None = None
_fallback_app_async_engine: AsyncEngine | None = None


def _current_running_loop() -> asyncio.AbstractEventLoop | None:
    """Return the active running event loop, or None outside an async context."""
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def _get_async_semaphore() -> asyncio.Semaphore:
    """Return a concurrency semaphore bound to the active running event loop."""
    loop = _current_running_loop()
    if loop is None:
        return asyncio.Semaphore(_ASYNC_MAX_CONCURRENCY)
    sem = _async_semaphores.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(_ASYNC_MAX_CONCURRENCY)
        _async_semaphores[loop] = sem
    return sem


def _create_admin_async_engine() -> AsyncEngine:
    """Create a configured admin AsyncEngine."""
    settings = get_settings()
    if not settings.async_database_url:
        raise DatabaseConnectionError(
            "Admin DATABASE_URL is not configured (runtime is running in app-only mode)."
        )
    engine = create_async_engine(
        settings.async_database_url,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        echo=False,
        hide_parameters=True,
    )
    logger.info("Async engine created")
    return engine


def _create_app_async_engine() -> AsyncEngine:
    """Create a configured non-superuser application-role AsyncEngine."""
    settings = get_settings()
    if not settings.async_app_database_url:
        raise DatabaseConnectionError(
            "APP_DATABASE_URL is not configured. Set POSTGRES_APP_PASSWORD "
            "(or APP_DATABASE_URL) in .env and run `python -m etl.restore` to create the role."
        )
    engine = create_async_engine(
        settings.async_app_database_url,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        echo=False,
        hide_parameters=True,
    )
    logger.info("App async engine created (role=%s)", settings.postgres_app_user)
    return engine


def get_async_engine() -> AsyncEngine:
    """Get or create an async SQLAlchemy engine bound to the running event loop."""
    global _fallback_async_engine
    loop = _current_running_loop()
    if loop is None:
        if _fallback_async_engine is None:
            _fallback_async_engine = _create_admin_async_engine()
        return _fallback_async_engine

    engine = _async_engines.get(loop)
    if engine is None:
        engine = _create_admin_async_engine()
        _async_engines[loop] = engine
    return engine


def get_app_async_engine() -> AsyncEngine:
    """Get or create an async application-role engine bound to the running loop."""
    global _fallback_app_async_engine
    loop = _current_running_loop()
    if loop is None:
        if _fallback_app_async_engine is None:
            _fallback_app_async_engine = _create_app_async_engine()
        return _fallback_app_async_engine

    engine = _app_async_engines.get(loop)
    if engine is None:
        engine = _create_app_async_engine()
        _app_async_engines[loop] = engine
    return engine


@asynccontextmanager
async def _managed_async_session(
    engine_getter: Callable[[], AsyncEngine],
    label: str,
) -> AsyncGenerator[AsyncSession, None]:
    """
    Context-managed async session bounded by loop-local concurrency semaphore.
    Commits on clean exit; rolls back and logs on SQLAlchemy or unexpected errors.
    """
    semaphore = _get_async_semaphore()
    async with semaphore:
        engine = engine_getter()
        async with AsyncSession(engine, expire_on_commit=False) as session:
            try:
                yield session
                await session.commit()
            except SQLAlchemyError as e:
                await session.rollback()
                logger.exception("%s error — rolled back", label)
                raise DatabaseQueryError(str(e)) from e
            except Exception:
                await session.rollback()
                logger.exception("Unexpected error in %s — rolled back", label)
                raise


@asynccontextmanager
async def get_async_session() -> AsyncGenerator[AsyncSession, None]:
    """
    Context-managed async database session with bounded concurrency.
    Commits on clean exit and rolls back on failure.
    """
    async with _managed_async_session(get_async_engine, "Async DB session") as session:
        yield session


@asynccontextmanager
async def get_app_async_session() -> AsyncGenerator[AsyncSession, None]:
    """Context-managed async session bound to the non-superuser application role."""
    async with _managed_async_session(get_app_async_engine, "App async DB session") as session:
        yield session


# ---------------------------------------------------------------------------
# Health Check & Wait
# ---------------------------------------------------------------------------
def _sync_health_check(engine_getter: Callable[[], Any], label: str) -> bool:
    """Execute SELECT 1 against a sync engine and return connectivity status."""
    try:
        engine = engine_getter()
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning("%s failed: %s", label, e)
        return False


async def _async_health_check(engine_getter: Callable[[], AsyncEngine], label: str) -> bool:
    """Execute SELECT 1 against an async engine and return connectivity status."""
    try:
        engine = engine_getter()
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning("%s failed: %s", label, e)
        return False


def health_check() -> bool:
    """
    Check if the database is reachable by executing SELECT 1.
    Returns True if healthy, False otherwise.
    """
    return _sync_health_check(get_engine, "Database health check")


async def async_health_check() -> bool:
    """Async version of health_check."""
    return await _async_health_check(get_async_engine, "Async database health check")


def app_health_check() -> bool:
    """Check that the non-superuser application role can connect and read."""
    return _sync_health_check(get_app_engine, "App database health check")


async def async_app_health_check() -> bool:
    """Async version of app_health_check."""
    return await _async_health_check(get_app_async_engine, "Async app database health check")


def wait_for_db(
    retries: int = 3,
    backoff_seconds: float = 1.5,
    max_backoff_seconds: float = 10.0,
) -> None:
    """
    Wait for the database to become available, retrying with capped exponential backoff.
    Raises DatabaseConnectionError if all retries are exhausted.
    """
    for attempt in range(1, retries + 1):
        if health_check():
            logger.info("Database is ready (attempt %d/%d)", attempt, retries)
            return

        if attempt < retries:
            wait = min(max_backoff_seconds, backoff_seconds * (2 ** (attempt - 1)))
            logger.warning(
                "Database not ready (attempt %d/%d), retrying in %.1fs...",
                attempt,
                retries,
                wait,
            )
            time.sleep(wait)

    raise DatabaseConnectionError(f"Database not reachable after {retries} attempts")


# ---------------------------------------------------------------------------
# Cleanup
# ---------------------------------------------------------------------------
_pending_dispose_tasks: set[asyncio.Task[None]] = set()


def _log_dispose_task_result(task: asyncio.Task[None]) -> None:
    """Surface async-disposal failures instead of losing them to a fire-and-forget task."""
    _pending_dispose_tasks.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:  # pragma: no cover - defensive logging path
        logger.warning("Async engine disposal failed: %s", exc)


def _dispose_async_engine_sync(loop: asyncio.AbstractEventLoop | None, engine: AsyncEngine) -> None:
    """Dispose an AsyncEngine safely regardless of caller event-loop state."""
    if loop is not None and loop.is_running():
        task = loop.create_task(engine.dispose())
        _pending_dispose_tasks.add(task)
        task.add_done_callback(_log_dispose_task_result)
        return
    try:
        engine.sync_engine.dispose()
    except Exception as e:  # noqa: BLE001
        logger.debug("Sync disposal of async engine pool skipped: %s", e)


async def async_dispose_engines() -> None:
    """Await clean disposal of async engines bound to the current running loop."""
    global _fallback_async_engine, _fallback_app_async_engine
    loop = _current_running_loop()
    if loop is not None:
        if loop in _async_engines:
            await _async_engines.pop(loop).dispose()
            logger.info("Async engine disposed cleanly")
        if loop in _app_async_engines:
            await _app_async_engines.pop(loop).dispose()
            logger.info("App async engine disposed cleanly")
        _async_semaphores.pop(loop, None)

    if _fallback_async_engine is not None:
        try:
            await _fallback_async_engine.dispose()
            logger.info("Fallback async engine disposed cleanly")
        except Exception as e:  # noqa: BLE001
            logger.warning("Fallback async engine disposal failed: %s", e)
        finally:
            _fallback_async_engine = None

    if _fallback_app_async_engine is not None:
        try:
            await _fallback_app_async_engine.dispose()
            logger.info("Fallback app async engine disposed cleanly")
        except Exception as e:  # noqa: BLE001
            logger.warning("Fallback app async engine disposal failed: %s", e)
        finally:
            _fallback_app_async_engine = None


def dispose_engines() -> None:
    """Dispose of all engine connections. Call at application shutdown."""
    global _engine, _app_engine, _SessionFactory, _AppSessionFactory
    global _fallback_async_engine, _fallback_app_async_engine

    if _engine is not None:
        _engine.dispose()
        _engine = None
        _SessionFactory = None
        logger.info("Sync engine disposed")
    if _app_engine is not None:
        _app_engine.dispose()
        _app_engine = None
        _AppSessionFactory = None
        logger.info("App engine disposed")

    for loop, eng in list(_async_engines.items()):
        _dispose_async_engine_sync(loop, eng)
        logger.info("Async engine disposed")
    _async_engines.clear()

    for loop, eng in list(_app_async_engines.items()):
        _dispose_async_engine_sync(loop, eng)
        logger.info("App async engine disposed")
    _app_async_engines.clear()
    _async_semaphores.clear()

    if _fallback_async_engine is not None:
        _dispose_async_engine_sync(None, _fallback_async_engine)
        _fallback_async_engine = None
        logger.info("Fallback async engine disposed")
    if _fallback_app_async_engine is not None:
        _dispose_async_engine_sync(None, _fallback_app_async_engine)
        _fallback_app_async_engine = None
        logger.info("Fallback app async engine disposed")
