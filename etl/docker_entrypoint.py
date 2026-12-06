# etl/docker_entrypoint.py
"""
P6-T04: Idempotent Docker Cold-Start Entrypoint for HVIA Task 04 Bootstrap & UI.

Startup sequence inside Docker:
1. Wait for PostgreSQL (`postgres:5432`) with capped exponential backoff (~60s max).
2. Inspect `public` schema:
   - If empty (`0` tables), restore dump only if a mounted dump exists
     (never bypassing `$student_restore_guard$`).
   - If partially populated (`< EXPECTED_TABLE_COUNT`), abort loudly rather than serving
     incomplete data or overwriting existing tables.
3. Heal missing `raw` tables/grants non-destructively BEFORE running strict `verify_restore()`,
   then enforce parity, metadata equality, immutability triggers, and `hvia_app` access.
4. Separate ETL rebuilds from report validation and preserve existing `staging` repairs:
   - When `analytics` is missing/empty (or `HVIA_FORCE_ETL=1`), clear stale reports first,
     skip Stage 2 repairs (`skip_repairs=True`) if `staging` is already populated unless
     `HVIA_FORCE_ETL=1`, validate via `validate_post_repair(staging_schema=...)`, enforce
     `val_report.passed`, and write both JSON reports atomically.
   - When `analytics` is already populated, ALWAYS verify current `staging` + `analytics`
     via read-only `validate_post_repair(staging_schema=...)` (never blindly trusting cached
     JSON files) and update `data_quality_final_report.json` without overwriting DB data.
5. Clear admin credentials (`POSTGRES_PASSWORD`, `DATABASE_URL`) before launching Streamlit
   if invoked without `--bootstrap-only`.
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
from db.io import atomic_write_text
from etl.pipeline import _offline_advisor, run_etl_pipeline
from etl.restore import (
    DEFAULT_DUMP_FILENAME,
    EXPECTED_TABLE_COUNT,
    create_raw_schema,
    run_full_restore,
    verify_restore,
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
        *([Path(env_dump)] if env_dump else []),
        PROJECT_ROOT / "restore" / DEFAULT_DUMP_FILENAME,
        PROJECT_ROOT / "restore" / "dump.sql",
        PROJECT_ROOT / DEFAULT_DUMP_FILENAME,
    ]
    for path in candidates:
        if path.is_file():
            return path
    return None


def _is_restore_verified(summary: dict[str, object]) -> bool:
    return bool(
        summary.get("public_table_count") == EXPECTED_TABLE_COUNT
        and summary.get("raw_table_count") == EXPECTED_TABLE_COUNT
        and summary.get("tables_match")
        and summary.get("row_counts_match")
        and summary.get("metadata_match")
        and summary.get("security_match")
    )


def ensure_runtime_bootstrap(
    *,
    summary_json_path: Path | None = None,
    dq_json_path: Path | None = None,
) -> dict[str, object]:
    """
    Idempotently verify PostgreSQL schemas (`public`, `raw`, `analytics`), enforce
    immutability protections, and ensure validated overview artifacts exist.
    """
    setup_logging()
    summary_out = summary_json_path or _DEFAULT_SUMMARY_JSON
    dq_out = dq_json_path or _DEFAULT_DQ_JSON

    logger.info("Waiting for PostgreSQL readiness (capped exponential backoff)...")
    wait_for_db(retries=15, backoff_seconds=1.0, max_backoff_seconds=5.0)

    public_tables = _count_schema_tables("public")
    if public_tables == 0:
        dump_path = _resolve_dump_candidate()
        if dump_path is None:
            raise RuntimeError(
                "PostgreSQL `public` schema is empty and no SQL dump file is mounted. "
                "Run `python -m etl.restore` from the host or mount the SQL dump into `/app/restore/dump.sql`."
            )
        logger.info("Empty `public` schema detected — running guarded initial restore from %s", dump_path.name)
        restore_summary = run_full_restore(dump_path=dump_path)
        if not _is_restore_verified(restore_summary):
            raise RuntimeError(f"Initial database restore verification failed: {restore_summary}")
        public_tables = _count_schema_tables("public")
    elif public_tables != EXPECTED_TABLE_COUNT:
        raise RuntimeError(
            f"PostgreSQL `public` schema is incomplete ({public_tables}/{EXPECTED_TABLE_COUNT} tables); "
            "refusing to overwrite an existing database or serve partial data."
        )

    # Create/repair missing raw schema objects BEFORE running strict verify_restore().
    if _count_schema_tables("raw") < EXPECTED_TABLE_COUNT:
        logger.info("`raw` schema absent or incomplete — running non-destructive create_raw_schema()...")
        create_raw_schema()

    verify_summary = verify_restore()
    if not _is_restore_verified(verify_summary) or not app_health_check():
        logger.info("Repairing missing `raw` protections or `hvia_app` grants non-destructively...")
        create_raw_schema()
        verify_summary = verify_restore()
        if not _is_restore_verified(verify_summary) or not app_health_check():
            raise RuntimeError(
                f"PostgreSQL `raw` completeness or immutability protection verification failed: {verify_summary}"
            )

    raw_tables = int(verify_summary["raw_table_count"])
    analytics_tables = _count_schema_tables("analytics")
    analytics_invoices = _analytics_fact_invoices_count()
    force_etl = _env_flag("HVIA_FORCE_ETL", default=False)
    analytics_missing = analytics_tables < 11 or analytics_invoices == 0

    etl_executed = False
    if force_etl or analytics_missing:
        use_no_ai = _env_flag("HVIA_ETL_NO_AI", default=True)
        # Preserve accepted Ollama/staging repairs if `staging` already exists cleanly unless forced.
        staging_ready = _count_schema_tables("staging") >= EXPECTED_TABLE_COUNT
        skip_repairs = staging_ready and not force_etl
        logger.info(
            "Running idempotent ETL bootstrap (analytics_tables=%d, fact_invoices=%d, "
            "staging_ready=%s, skip_repairs=%s, force=%s, no_ai=%s)",
            analytics_tables,
            analytics_invoices,
            staging_ready,
            skip_repairs,
            force_etl,
            use_no_ai,
        )
        summary_out.unlink(missing_ok=True)
        dq_out.unlink(missing_ok=True)

        advisor = _offline_advisor() if (use_no_ai and not skip_repairs) else None
        etl_report = run_etl_pipeline(
            advisor=advisor,
            check_ai_availability=(not use_no_ai) and (not skip_repairs),
            skip_repairs=skip_repairs,
            skip_review_queue=skip_repairs,
        )
        if etl_report.status != "COMPLETED" or not etl_report.parity_ok or not etl_report.raw_unmodified:
            raise RuntimeError(
                f"ETL bootstrap did not complete cleanly (status={etl_report.status}, "
                f"parity_ok={etl_report.parity_ok}, raw_unmodified={etl_report.raw_unmodified})"
            )

        val_report = validate_post_repair(staging_schema="staging", analytics_schema="analytics")
        if not val_report.passed:
            raise RuntimeError("Post-repair Pandera/SQL validation failed during Docker bootstrap.")

        atomic_write_text(summary_out, etl_report.model_dump_json(indent=2))
        atomic_write_text(dq_out, val_report.model_dump_json(indent=2))
        etl_executed = True
        analytics_tables = _count_schema_tables("analytics")
        analytics_invoices = _analytics_fact_invoices_count()
    else:
        # Always verify live staging + analytics via read-only validation rather than trusting
        # potentially stale or tampered report JSONs from previous runs.
        logger.info(
            "Verifying existing `staging` & `analytics` (%d invoices) via read-only post-repair validation...",
            analytics_invoices,
        )
        val_report = validate_post_repair(staging_schema="staging", analytics_schema="analytics")
        if not val_report.passed:
            raise RuntimeError("Read-only post-repair validation failed for existing analytics/staging state.")
        atomic_write_text(dq_out, val_report.model_dump_json(indent=2))
        if not summary_out.is_file():
            logger.warning(
                "%s is absent while `analytics` is populated; skipping destructive ETL rebuild "
                "to preserve existing staging repairs and accepted AI matches.",
                summary_out.name,
            )

    return {
        "public_tables": public_tables,
        "raw_tables": raw_tables,
        "analytics_tables": analytics_tables,
        "analytics_invoices": analytics_invoices,
        "etl_executed": etl_executed,
        "validation_executed": True,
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

    os.environ.pop("POSTGRES_PASSWORD", None)
    os.environ.pop("DATABASE_URL", None)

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
