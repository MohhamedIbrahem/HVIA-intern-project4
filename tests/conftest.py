# tests/conftest.py
"""
Shared test fixtures for HVIA Task 04.

Provides:
- Non-skipping `-m integration` / `HVIA_REQUIRE_INTEGRATION=1` gate enforcement
- Session-scoped environment defaults
- Session-scoped PostgreSQL engine & factory + savepoint-isolated `db_session`
- Non-superuser app-role engine/session (`db_app_engine`, `db_app_session`)
- Pydantic synthetic data factories (`customer_factory`, `product_factory`, `invoice_factory`, `payment_factory`)
- Configurable offline `mock_ollama` fixture
- Temporary log and report directory fixtures
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable, Generator
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

# ---------------------------------------------------------------------------
# Ensure project root is on sys.path for imports
# ---------------------------------------------------------------------------
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from tests.fixtures import (
    MockOllamaController,
    SyntheticCustomer,
    SyntheticInvoice,
    SyntheticPayment,
    SyntheticProduct,
    make_synthetic_customer,
    make_synthetic_invoice,
    make_synthetic_payment,
    make_synthetic_product,
)


def _pg_is_healthy() -> bool:
    """Return True if the hvia_postgres container reports healthy."""
    try:
        result = subprocess.run(
            ["docker", "inspect", "--format", "{{.State.Health.Status}}", "hvia_postgres"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
        return result.stdout.strip() == "healthy"
    except Exception:  # noqa: BLE001
        return False


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """
    Prevent integration gate from silently passing with 100% skipped tests.
    Inspects post-filter selected `items` so boolean `-m` expressions such as
    `-m "not (integration)"` vs `-m "not (not integration)"` are respected, while
    `HVIA_REQUIRE_INTEGRATION=1` always enforces PostgreSQL readiness.
    """
    require_env = os.environ.get("HVIA_REQUIRE_INTEGRATION") == "1"
    markexpr = (getattr(config.option, "markexpr", "") or "").strip()
    has_selected_integration = any(
        item.get_closest_marker("integration") is not None for item in items
    )
    if not require_env and not (markexpr and has_selected_integration):
        return

    if not _pg_is_healthy():
        pytest.exit(
            "INTEGRATION GATE FAILED: PostgreSQL container 'hvia_postgres' is not running/healthy. "
            "Start Docker PostgreSQL before running `-m integration` tests.",
            returncode=1,
        )


@pytest.fixture(scope="session", autouse=True)
def _set_test_env():
    """
    Set minimal env vars for tests that need Settings.
    Preserves real `.env` credentials while supplying safe defaults for unit tests.
    """
    defaults = {
        "OLLAMA_BASE_URL": "http://localhost:11434",
        "OLLAMA_MODEL": "qwen3.5:4b",
        "LOG_LEVEL": "DEBUG",
    }
    env = {k: v for k, v in defaults.items() if k not in os.environ}
    with patch.dict(os.environ, env, clear=False):
        yield


# ---------------------------------------------------------------------------
# Database Session & Transaction Isolation Fixtures
# ---------------------------------------------------------------------------
@pytest.fixture(scope="session")
def db_engine() -> Generator[Engine, None, None]:
    """Session-scoped SQLAlchemy engine for PostgreSQL integration tests."""
    if not _pg_is_healthy():
        pytest.skip("PostgreSQL container 'hvia_postgres' is not running/healthy")

    from config.settings import get_settings
    from db.connection import dispose_engines, get_engine

    get_settings.cache_clear()
    engine = get_engine()
    yield engine
    dispose_engines()
    get_settings.cache_clear()


@pytest.fixture(scope="session")
def db_session_factory(db_engine: Engine) -> sessionmaker[Session]:
    """Session-scoped sessionmaker bound to the real PostgreSQL test engine."""
    return sessionmaker(bind=db_engine, expire_on_commit=False)


@pytest.fixture
def db_session(db_engine: Engine, request: pytest.FixtureRequest) -> Generator[Session, None, None]:
    """
    Provide a database session wrapped in an outer transaction + savepoint.
    Any writes or commits inside a test are rolled back completely on teardown.

    Tests that build synthetic data inside a shared schema can request
    ``@pytest.mark.reset_tables("staging")`` to drop that schema's committed
    tables inside the savepoint first, so the test is isolated from a live ETL
    run. Everything is rolled back on teardown.
    """
    connection = db_engine.connect()
    outer_tx = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint")
    reset_marker = request.node.get_closest_marker("reset_tables")
    if reset_marker is not None:
        for schema in reset_marker.args:
            table_names = session.execute(
                text(
                    "SELECT c.relname FROM pg_class c "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = :schema AND c.relkind IN ('r', 'p')"
                ),
                {"schema": schema},
            ).scalars().all()
            for table_name in table_names:
                session.execute(
                    text(f'DROP TABLE IF EXISTS "{schema}"."{table_name}" CASCADE')
                )
    try:
        yield session
    finally:
        session.close()
        if outer_tx.is_active:
            outer_tx.rollback()
        connection.close()


@pytest.fixture(scope="session")
def db_app_engine(db_engine: Engine) -> Generator[Engine, None, None]:
    """Session-scoped engine bound to the non-superuser `hvia_app` role."""
    from db.connection import get_app_engine

    engine = get_app_engine()
    yield engine


@pytest.fixture
def db_app_session(db_app_engine: Engine) -> Generator[Session, None, None]:
    """Read-only session bound to the non-superuser application role."""
    session = Session(bind=db_app_engine, expire_on_commit=False)
    try:
        yield session
    finally:
        session.rollback()
        session.close()


# ---------------------------------------------------------------------------
# Synthetic Data Factories (Pydantic — Zero Real Records)
# ---------------------------------------------------------------------------
@pytest.fixture
def customer_factory() -> Callable[..., SyntheticCustomer]:
    """Return a factory creating synthetic Pydantic customer models."""
    return make_synthetic_customer


@pytest.fixture
def product_factory() -> Callable[..., SyntheticProduct]:
    """Return a factory creating synthetic Pydantic product models."""
    return make_synthetic_product


@pytest.fixture
def invoice_factory() -> Callable[..., SyntheticInvoice]:
    """Return a factory creating arithmetic-valid synthetic invoice models."""
    return make_synthetic_invoice


@pytest.fixture
def payment_factory() -> Callable[..., SyntheticPayment]:
    """Return a factory creating synthetic Pydantic payment models."""
    return make_synthetic_payment


# ---------------------------------------------------------------------------
# Local Ollama Mock & Temp Directories
# ---------------------------------------------------------------------------
@pytest.fixture
def mock_ollama() -> MockOllamaController:
    """Return a configurable offline mock controller for local Ollama calls."""
    return MockOllamaController()


@pytest.fixture
def temp_log_dir(tmp_path: Path) -> Path:
    """Provide an isolated temporary directory for log file tests."""
    log_dir = tmp_path / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    return log_dir


@pytest.fixture
def temp_reports_dir(tmp_path: Path) -> Path:
    """Provide an isolated temporary directory for generated test reports."""
    reports_dir = tmp_path / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    return reports_dir
