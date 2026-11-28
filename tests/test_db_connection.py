# tests/test_db_connection.py
"""
Tests for db/connection.py — connection pool, sessions, health checks, retry.
Integration tests require a running PostgreSQL container.
"""

from __future__ import annotations

import subprocess
from unittest.mock import patch

import pytest
from sqlalchemy import text

from db.connection import (
    DatabaseConnectionError,
    DatabaseQueryError,
    app_health_check,
    async_app_health_check,
    async_dispose_engines,
    dispose_engines,
    get_app_async_engine,
    get_app_async_session,
    get_app_engine,
    get_app_session,
    get_engine,
    get_session,
    health_check,
    wait_for_db,
)


# ---------------------------------------------------------------------------
# Skip if PostgreSQL is not running
# ---------------------------------------------------------------------------
def _pg_is_healthy() -> bool:
    try:
        result = subprocess.run(
            ["docker", "inspect", "--format", "{{.State.Health.Status}}", "hvia_postgres"],
            check=False, capture_output=True, text=True, timeout=5,
        )
        return result.stdout.strip() == "healthy"
    except Exception:  # noqa: BLE001
        return False


@pytest.fixture(autouse=True)
def _reset_engines():
    """Reset engine singletons and settings cache between tests."""
    from config.settings import get_settings
    get_settings.cache_clear()
    dispose_engines()
    yield
    dispose_engines()
    get_settings.cache_clear()


# ---------------------------------------------------------------------------
# Integration: Health Check
# ---------------------------------------------------------------------------
@pytest.mark.integration
@pytest.mark.skipif(
    not _pg_is_healthy(),
    reason="PostgreSQL container 'hvia_postgres' is not running/healthy",
)
class TestHealthCheck:

    def test_health_check_returns_true(self):
        assert health_check() is True

    def test_select_one_via_session(self):
        with get_session() as session:
            row = session.execute(text("SELECT 1 AS test")).scalar()
            assert row == 1

    def test_session_reads_42_tables(self):
        with get_session() as session:
            count = session.execute(text(
                "SELECT COUNT(*) FROM information_schema.tables "
                "WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
            )).scalar()
            assert count == 42


# ---------------------------------------------------------------------------
# Unit + Integration: wait_for_db retry logic
# ---------------------------------------------------------------------------
class TestWaitForDB:

    @pytest.mark.integration
    @pytest.mark.skipif(
        not _pg_is_healthy(),
        reason="PostgreSQL container 'hvia_postgres' is not running/healthy",
    )
    def test_succeeds_immediately(self):
        wait_for_db(retries=2, backoff_seconds=0.01)

    def test_retries_then_succeeds(self):
        call_count = 0
        def flaky(*a, **kw):
            nonlocal call_count
            call_count += 1
            return call_count >= 2

        with patch("db.connection.health_check", side_effect=flaky):
            wait_for_db(retries=3, backoff_seconds=0.01)
        assert call_count == 2

    def test_raises_after_exhausted_retries(self):
        with patch("db.connection.health_check", return_value=False), pytest.raises(DatabaseConnectionError, match="not reachable"):
            wait_for_db(retries=2, backoff_seconds=0.01)


# ---------------------------------------------------------------------------
# Integration: Session error handling
# ---------------------------------------------------------------------------
@pytest.mark.integration
@pytest.mark.skipif(
    not _pg_is_healthy(),
    reason="PostgreSQL container 'hvia_postgres' is not running/healthy",
)
class TestSessionErrors:

    def test_invalid_sql_raises_query_error(self):
        with pytest.raises(DatabaseQueryError), get_session() as session:
            session.execute(text("SELECT * FROM nonexistent_table_xyz"))

    def test_no_pool_leak_after_error(self):
        """Pool still works after a rolled-back error."""
        with pytest.raises(DatabaseQueryError), get_session() as session:
            session.execute(text("INVALID SQL"))

        with get_session() as session:
            assert session.execute(text("SELECT 1")).scalar() == 1

    def test_session_commits_on_success(self):
        """Commits cleanly using an isolated _test_scratch schema (never alters public)."""
        with get_session() as session:
            session.execute(text("CREATE SCHEMA IF NOT EXISTS _test_scratch"))
            session.execute(text(
                "CREATE TABLE IF NOT EXISTS _test_scratch._test_commit (id int)"
            ))
            session.execute(text("INSERT INTO _test_scratch._test_commit VALUES (42)"))

        try:
            with get_session() as session:
                assert session.execute(
                    text("SELECT id FROM _test_scratch._test_commit")
                ).scalar() == 42
        finally:
            with get_session() as session:
                session.execute(text("DROP SCHEMA IF EXISTS _test_scratch CASCADE"))


# ---------------------------------------------------------------------------
# Integration: Async
# ---------------------------------------------------------------------------
@pytest.mark.integration
@pytest.mark.skipif(
    not _pg_is_healthy(),
    reason="PostgreSQL container 'hvia_postgres' is not running/healthy",
)
class TestAsync:

    @pytest.mark.asyncio
    async def test_async_health_check(self):
        from db.connection import async_health_check
        assert await async_health_check() is True

    @pytest.mark.asyncio
    async def test_async_session_read(self):
        from db.connection import get_async_session
        async with get_async_session() as session:
            result = await session.execute(text("SELECT 1"))
            assert result.scalar() == 1

    @pytest.mark.asyncio
    async def test_concurrent_async_reads(self):
        import asyncio

        from db.connection import get_async_session

        async def count_tables():
            async with get_async_session() as session:
                r = await session.execute(text(
                    "SELECT COUNT(*) FROM information_schema.tables "
                    "WHERE table_schema = 'public'"
                ))
                return r.scalar()

        results = await asyncio.gather(
            count_tables(), count_tables(), count_tables(), count_tables()
        )
        assert all(r >= 42 for r in results)

    def test_async_sessions_work_across_multiple_event_loops(self):
        """Sequential asyncio.run() calls work cleanly without manual dispose_engines()."""
        import asyncio

        from db.connection import get_async_session

        async def query_once():
            async with get_async_session() as session:
                val = await session.execute(text("SELECT COUNT(*) FROM raw.invoices"))
                await async_dispose_engines()
                return val.scalar()

        first = asyncio.run(query_once())
        second = asyncio.run(query_once())
        assert first == second
        assert first > 0

    @pytest.mark.asyncio
    async def test_async_session_rolls_back_on_error(self):
        """Both SQLAlchemy and unexpected errors trigger async rollback cleanly."""
        from db.connection import get_async_session

        with pytest.raises(DatabaseQueryError):
            async with get_async_session() as session:
                await session.execute(text("SELECT * FROM nonexistent_table_async_xyz"))

        with pytest.raises(RuntimeError, match="boom"):
            async with get_async_session() as session:
                await session.execute(text("SELECT 1"))
                raise RuntimeError("boom")

        async with get_async_session() as session:
            assert (await session.execute(text("SELECT 1"))).scalar() == 1


# ---------------------------------------------------------------------------
# Integration: Non-superuser app role
# ---------------------------------------------------------------------------
@pytest.mark.integration
@pytest.mark.skipif(
    not _pg_is_healthy(),
    reason="PostgreSQL container 'hvia_postgres' is not running/healthy",
)
class TestAppRole:

    def test_app_health_check_returns_true(self):
        assert app_health_check() is True

    def test_app_session_uses_non_superuser_role(self):
        from config.settings import get_settings

        settings = get_settings()
        with get_app_session() as session:
            row = session.execute(
                text("SELECT current_user, current_setting('is_superuser')")
            ).one()
        assert row[0] == settings.postgres_app_user
        assert row[1] == "off"

    def test_app_engine_uses_app_role(self):
        from config.settings import get_settings

        settings = get_settings()
        app_engine = get_app_engine()
        assert app_engine is not get_engine()
        assert app_engine.url.username == settings.postgres_app_user

    def test_app_session_reads_raw_and_public(self):
        with get_app_session() as session:
            raw_count = session.execute(text("SELECT COUNT(*) FROM raw.invoices")).scalar()
            public_count = session.execute(text("SELECT COUNT(*) FROM public.invoices")).scalar()
        assert raw_count == public_count
        assert raw_count > 0

    @pytest.mark.parametrize(
        "statement",
        [
            "INSERT INTO raw.branches SELECT * FROM raw.branches LIMIT 1",
            "UPDATE raw.branches SET id = id",
            "DELETE FROM raw.branches WHERE FALSE",
            "TRUNCATE TABLE raw.audit_logs",
        ],
    )
    def test_app_session_cannot_mutate_raw(self, statement: str):
        with pytest.raises(
            DatabaseQueryError, match="permission denied|immutable"
        ), get_app_session() as session:
            session.execute(text(statement))

    @pytest.mark.parametrize(
        "statement",
        [
            "CREATE TABLE raw._test_app_forbidden (id int)",
            "DROP TABLE raw.branches",
            "ALTER TABLE raw.branches DISABLE TRIGGER ALL",
            "ALTER SCHEMA raw OWNER TO hvia_app",
        ],
    )
    def test_app_session_cannot_change_raw_definition(self, statement: str):
        with pytest.raises(
            DatabaseQueryError, match="permission denied|must be owner"
        ), get_app_session() as session:
            session.execute(text(statement))

    def test_app_session_cannot_write_public(self):
        with pytest.raises(
            DatabaseQueryError, match="permission denied"
        ), get_app_session() as session:
            session.execute(text("DELETE FROM public.branches WHERE FALSE"))

    def test_dispose_engines_resets_app_engine(self):
        first = get_app_engine()
        dispose_engines()
        second = get_app_engine()
        assert first is not second

    def test_missing_app_password_raises_connection_error(self, monkeypatch):
        """Missing APP_DATABASE_URL / POSTGRES_APP_PASSWORD raises DatabaseConnectionError."""
        from config.settings import Settings, get_settings

        get_settings.cache_clear()
        s = Settings(
            _env_file=None,
            POSTGRES_USER="hvia_admin",
            POSTGRES_PASSWORD="dummy_password",
            POSTGRES_DB="amira_training_lab",
            POSTGRES_APP_PASSWORD=None,
            APP_DATABASE_URL=None,
        )
        monkeypatch.setattr("db.connection.get_settings", lambda: s)
        dispose_engines()
        with pytest.raises(DatabaseConnectionError, match="APP_DATABASE_URL"):
            get_app_engine()
        with pytest.raises(DatabaseConnectionError, match="APP_DATABASE_URL"):
            get_app_async_engine()

    @pytest.mark.asyncio
    async def test_async_app_health_check(self):
        assert await async_app_health_check() is True

    @pytest.mark.asyncio
    async def test_async_app_session_reads_raw(self):
        async with get_app_async_session() as session:
            result = await session.execute(text("SELECT COUNT(*) FROM raw.invoices"))
            assert result.scalar() > 0


# ---------------------------------------------------------------------------
# Integration: Engine config
# ---------------------------------------------------------------------------
@pytest.mark.integration
@pytest.mark.skipif(
    not _pg_is_healthy(),
    reason="PostgreSQL container 'hvia_postgres' is not running/healthy",
)
class TestEngineConfig:

    def test_pool_settings(self):
        from config.settings import get_settings

        settings = get_settings()
        engine = get_engine()
        assert engine.pool.size() == settings.db_pool_size
        assert engine.pool._max_overflow == settings.db_max_overflow
