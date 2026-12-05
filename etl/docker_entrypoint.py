# etl/docker_entrypoint.py
"""
P6-T04: Idempotent Docker Cold-Start Entrypoint for HVIA Task 04 Dashboard.

Startup sequence inside Docker:
1. Wait for PostgreSQL (`postgres:5432`) via `wait_for_db`.
2. Check `public` schema table count:
   - If empty (`0` tables), restore dump only if a mounted dump exists
     (never bypassing `$student_restore_guard$`).
3. Ensure `raw` schema parity and `hvia_app` read-only permissions non-destructively.
4. Execute idempotent `raw -> staging -> analytics` ETL and post-repair validation
   when `analytics` is empty/incomplete, required overview JSON reports are missing,
   or `HVIA_FORCE_ETL=1` is set.
5. Launch Streamlit (`dashboard/app.py`) via `os.execvp` unless `--bootstrap-only`.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from sqlalchemy import text

from config.logging_config import get_logger, setup_logging
from config.settings import PROJECT_ROOT
from data_quality.validator import validate_post_repair
from db.connection import app_health_check, get_session, wait_for_db
from etl.pipeline import _offline_advisor, run_etl_pipeline
from etl.restore import (
    DEFAULT_DUMP_FILENAME,
    EXPECTED_TABLE_COUNT,
    create_raw_schema,
    run_full_restore,
)

logger = get_logger(__name__)

_DEFAULT_SUMMARY_JSON = PROJECT_ROOT / "reports" / "etl_pipeline_summary.json"
_DEFAULT_DQ_JSON = PROJECT_ROOT / "reports" / "data_quality_final_report.json"


def _env_flag(name: str, *, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _count_schema_tables(schema_name: str) -> int:
    with get_session() as session:
        cnt = session.execute(
            text(
                "SELECT COUNT(*) FROM pg_tables "
                "WHERE schemaname = :schema_name AND tablename NOT LIKE 'pg_%'"
            ),
            {"schema_name": schema_name},
        ).scalar()
        return int(cnt or 0)


def _analytics_fact_invoices_count() -> int:
    with get_session() as session:
        exists = session.execute(
            text(
                "SELECT EXISTS ("
                "SELECT 1 FROM information_schema.tables "
                "WHERE table_schema = 'analytics' AND table_name = 'fact_invoices'"
                ")"
            )
        ).scalar()
        if not exists:
            return 0
        cnt = session.execute(text('SELECT COUNT(*) FROM "analytics".fact_invoices')).scalar()
        return int(cnt or 0)


def _resolve_dump_candidate() -> Path | None:
    env_dump = os.environ.get("HVIA_DUMP_PATH", "").strip()
    candidates = [
        *( [Path(env_dump)] if env_dump else [] ),
        PROJECT_ROOT / "restore" / DEFAULT_DUMP_FILENAME,
        PROJECT_ROOT / "restore" / "dump.sql",
        PROJECT_ROOT / DEFAULT_DUMP_FILENAME,
    ]
    for path in candidates:
        if path.is_file():
            return path
    return None


def ensure_runtime_bootstrap(
    *,
    summary_json_path: Path | None = None,
    dq_json_path: Path | None = None,
) -> dict[str, object]:
    """
    Idempotently verify PostgreSQL schemas (`public`, `raw`, `analytics`) and
    overview JSON artifacts before serving Streamlit.
    """
    setup_logging()
    summary_out = summary_json_path or _DEFAULT_SUMMARY_JSON
    dq_out = dq_json_path or _DEFAULT_DQ_JSON

    logger.info("Waiting for PostgreSQL readiness...")
    wait_for_db(retries=20, backoff_seconds=2.0)

    public_tables = _count_schema_tables("public")
    if public_tables == 0:
        dump_path = _resolve_dump_candidate()
        if dump_path is None:
            raise RuntimeError(
                "PostgreSQL `public` schema is empty and no SQL dump file is mounted. "
                "Run `python -m etl.restore` from the host or mount the SQL dump into `/app/restore/dump.sql`."
            )
        logger.info("Empty `public` schema detected — running guarded initial restore from %s", dump_path.name)
        run_full_restore(dump_path=dump_path)
        public_tables = _count_schema_tables("public")

    raw_tables = _count_schema_tables("raw")
    app_ok = app_health_check()
    if raw_tables < EXPECTED_TABLE_COUNT or not app_ok:
        logger.info(
            "Ensuring immutable `raw` schema & `hvia_app` role (raw_tables=%d, app_ok=%s)",
            raw_tables,
            app_ok,
        )
        create_raw_schema()
        raw_tables = _count_schema_tables("raw")

    analytics_tables = _count_schema_tables("analytics")
    analytics_invoices = _analytics_fact_invoices_count()
    reports_present = summary_out.is_file() and dq_out.is_file()
    force_etl = _env_flag("HVIA_FORCE_ETL", default=False)

    etl_executed = False
    if force_etl or analytics_tables < 11 or analytics_invoices == 0 or not reports_present:
        use_no_ai = _env_flag("HVIA_ETL_NO_AI", default=True)
        logger.info(
            "Running idempotent ETL bootstrap (analytics_tables=%d, fact_invoices=%d, reports_present=%s, no_ai=%s)",
            analytics_tables,
            analytics_invoices,
            reports_present,
            use_no_ai,
        )
        advisor = _offline_advisor() if use_no_ai else None
        etl_report = run_etl_pipeline(
            advisor=advisor,
            check_ai_availability=not use_no_ai,
        )
        summary_out.parent.mkdir(parents=True, exist_ok=True)
        summary_out.write_text(etl_report.model_dump_json(indent=2), encoding="utf-8")

        val_report = validate_post_repair(schema="staging", analytics_schema="analytics")
        dq_out.parent.mkdir(parents=True, exist_ok=True)
        dq_out.write_text(val_report.model_dump_json(indent=2), encoding="utf-8")
        etl_executed = True
        analytics_tables = _count_schema_tables("analytics")
        analytics_invoices = _analytics_fact_invoices_count()
    else:
        logger.info(
            "PostgreSQL `analytics` (%d tables, %d invoices) and overview reports ready — skipping ETL bootstrap",
            analytics_tables,
            analytics_invoices,
        )

    return {
        "public_tables": public_tables,
        "raw_tables": raw_tables,
        "analytics_tables": analytics_tables,
        "analytics_invoices": analytics_invoices,
        "etl_executed": etl_executed,
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Idempotent Docker bootstrap + Streamlit launcher.")
    parser.add_argument(
        "--bootstrap-only",
        action="store_true",
        help="Verify/bootstrap DB & reports and exit without launching Streamlit.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        ensure_runtime_bootstrap()
    except Exception:
        logger.exception("Docker cold-start bootstrap failed")
        return 1

    if args.bootstrap_only:
        return 0

    cmd = [
        sys.executable,
        "-m",
        "streamlit",
        "run",
        str(PROJECT_ROOT / "dashboard" / "app.py"),
        "--server.port=8501",
        "--server.address=0.0.0.0",
        "--server.headless=true",
    ]
    logger.info("Launching Streamlit BI platform on 0.0.0.0:8501")
    os.execvp(cmd[0], cmd)
    return 0


if __name__ == "__main__":
    sys.exit(main())
