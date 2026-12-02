# etl/pipeline.py
"""
P3-T06 (Part 4): End-to-End Idempotent ETL Runner (`raw` -> `staging` -> `analytics`).

Orchestrates six checkpointed stages with structured timing, cryptographic source
immutability checks, transaction rollback recovery, and JSON summary reporting:
1. `extract_raw`: snapshot `raw` SHA-256 checksums and financial totals.
2. `repair_staging`: run P3-T04 Tier-1/Tier-2 repairs (`raw` -> `staging`) unless skipped.
3. `populate_review_queue`: run P3-T05 discrepancy & duplicate queue capture.
4. `extract_staging_and_transform`: extract `staging` and build star-schema tables.
5. `load_analytics`: atomically refresh all 11 `analytics` tables + `lineage_links`.
6. `verify_parity_and_integrity`: assert `raw` unmodified + financial parity across all layers.
"""

from __future__ import annotations

import argparse
import sys
import time
import uuid
from collections.abc import Sequence
from contextlib import nullcontext
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ai.advisor import AIAdvisor
from ai.client import OllamaClient
from config.logging_config import get_logger, log_execution, setup_logging
from config.settings import PROJECT_ROOT
from data_quality.repairer import RepairLogger, assert_mutable_schema
from data_quality.review_queue import ReviewQueueManager, ReviewQueueSummary
from data_quality.transform_rules import (
    RepairPipelineReport,
    _validate_repair_target,
    run_repairs,
)
from db.connection import get_session
from db.inspector import atomic_write_text
from db.queries import validate_schema_name
from etl.extract import (
    DEFAULT_ETL_SOURCE_TABLES,
    ExtractManifest,
    compute_schema_checksum,
    extract_schema_tables,
    verify_source_integrity,
)
from etl.load import (
    AnalyticsLoadSummary,
    _validate_analytics_target,
    load_analytics_schema,
)
from etl.transform import transform_staging_to_star

logger = get_logger(__name__)

DEFAULT_ETL_SUMMARY_PATH = PROJECT_ROOT / "reports" / "etl_pipeline_summary.json"


# ---------------------------------------------------------------------------
# Typed Pipeline Report Models
# ---------------------------------------------------------------------------
class CheckpointResult(BaseModel):
    """Execution status, duration, and non-PII metrics for one pipeline checkpoint."""

    step_name: str
    status: Literal["COMPLETED", "SKIPPED", "FAILED"]
    duration_seconds: float
    detail: dict[str, Any] = Field(default_factory=dict)


class ETLPipelineReport(BaseModel):
    """Complete P3-T06 ETL execution summary."""

    etl_batch_id: str
    source_schema: str
    staging_schema: str
    analytics_schema: str
    status: Literal["COMPLETED", "FAILED"]
    duration_seconds: float = 0.0
    checkpoints: list[CheckpointResult] = Field(default_factory=list)
    raw_manifest: ExtractManifest | None = None
    staging_manifest: ExtractManifest | None = None
    load_summary: AnalyticsLoadSummary | None = None
    repair_report: RepairPipelineReport | None = None
    review_summary: ReviewQueueSummary | None = None
    parity_ok: bool = False
    raw_unmodified: bool = False


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _verify_analytics_financial_parity(
    raw_manifest: ExtractManifest,
    load_summary: AnalyticsLoadSummary,
    bundle_fact_invoices: Sequence[dict[str, Any]],
    bundle_fact_items: Sequence[dict[str, Any]],
) -> None:
    """Ensure `analytics` row counts & historical invoice/item sums match `raw` identically."""
    if "invoices" in raw_manifest.tables:
        expected_inv_cnt = raw_manifest.tables["invoices"].row_count
        actual_inv_cnt = load_summary.table_row_counts.get("fact_invoices", 0)
        if actual_inv_cnt != expected_inv_cnt:
            raise RuntimeError(
                f"Analytics parity error: fact_invoices count {actual_inv_cnt} != raw.invoices count {expected_inv_cnt}."
            )
        if "invoices.total_sum" in raw_manifest.financial_totals:
            expected_tot = raw_manifest.financial_totals["invoices.total_sum"]
            actual_tot = sum((r["total"] for r in bundle_fact_invoices), Decimal("0.00")).quantize(
                Decimal("0.01")
            )
            if actual_tot != expected_tot:
                raise RuntimeError(
                    f"Analytics parity error: fact_invoices.total sum {actual_tot} != raw {expected_tot}."
                )

    if "invoice_items" in raw_manifest.tables:
        expected_item_cnt = raw_manifest.tables["invoice_items"].row_count
        actual_item_cnt = load_summary.table_row_counts.get("fact_invoice_items", 0)
        if actual_item_cnt != expected_item_cnt:
            raise RuntimeError(
                f"Analytics parity error: fact_invoice_items count {actual_item_cnt} != raw.invoice_items {expected_item_cnt}."
            )
        if "invoice_items.line_total_sum" in raw_manifest.financial_totals:
            expected_line = raw_manifest.financial_totals["invoice_items.line_total_sum"]
            actual_line = sum((r["line_total"] for r in bundle_fact_items), Decimal("0.00")).quantize(
                Decimal("0.01")
            )
            if actual_line != expected_line:
                raise RuntimeError(
                    f"Analytics parity error: fact_invoice_items.line_total sum {actual_line} != raw {expected_line}."
                )


def _offline_advisor() -> AIAdvisor:
    """Build an offline-stubbed `AIAdvisor` when `--no-ai` skips live Ollama probes."""
    from unittest.mock import MagicMock

    client = MagicMock(spec=OllamaClient)
    client.is_available.return_value = False
    return AIAdvisor(client=client)


# ---------------------------------------------------------------------------
# End-to-End Orchestrator
# ---------------------------------------------------------------------------
@log_execution("etl.pipeline")
def run_etl_pipeline(
    *,
    source_schema: str = "raw",
    staging_schema: str = "staging",
    analytics_schema: str = "analytics",
    session: Session | None = None,
    advisor: AIAdvisor | None = None,
    approved_taxonomy: Sequence[str] | None = None,
    check_ai_availability: bool = True,
    skip_repairs: bool = False,
    skip_review_queue: bool = False,
    executed_by: str = "etl_pipeline",
    batch_id: str | None = None,
) -> ETLPipelineReport:
    """
    Execute the full idempotent `raw -> staging -> analytics` ETL pipeline.

    Supports both savepoint-isolated caller sessions (`session=db_session` in tests)
    and standalone managed transactions (`session=None`).
    """
    src = validate_schema_name(source_schema)
    stg = assert_mutable_schema(staging_schema)
    if not skip_repairs:
        _validate_repair_target(stg)
    ana = _validate_analytics_target(analytics_schema)
    if len({src, stg, ana}) != 3:
        raise ValueError(
            f"Source, staging, and analytics schemas must be distinct, got ({src!r}, {stg!r}, {ana!r})."
        )

    etl_bid = batch_id or f"etl_{uuid.uuid4().hex[:16]}"
    t_pipeline = time.monotonic()

    def _run_with_session(
        active_session: Session,
        *,
        start_batch_in_session: bool,
    ) -> ETLPipelineReport:
        checkpoints: list[CheckpointResult] = []
        repairer = RepairLogger(session=active_session, executed_by=executed_by)
        if start_batch_in_session:
            repairer.start_batch(
                batch_id=etl_bid,
                notes=f"P3-T06 ETL ({src} -> {stg} -> {ana})",
            )

        raw_before: ExtractManifest | None = None
        staging_data = None
        repair_report: RepairPipelineReport | None = None
        review_summary: ReviewQueueSummary | None = None
        load_summary: AnalyticsLoadSummary | None = None

        try:
            with active_session.begin_nested() if session is not None else nullcontext():
                # 1. Extract `raw` manifest
                t0 = time.monotonic()
                raw_before = compute_schema_checksum(active_session, schema=src)
                checkpoints.append(
                    CheckpointResult(
                        step_name="extract_raw",
                        status="COMPLETED",
                        duration_seconds=round(time.monotonic() - t0, 4),
                        detail={
                            "table_count": raw_before.table_count,
                            "total_rows": raw_before.total_rows,
                            "checksum": raw_before.schema_checksum_sha256[:16],
                        },
                    )
                )

                # 2. Tier-1 & Tier-2 Repairs (`raw` -> `staging`)
                t0 = time.monotonic()
                if skip_repairs:
                    checkpoints.append(
                        CheckpointResult(
                            step_name="repair_staging",
                            status="SKIPPED",
                            duration_seconds=0.0,
                            detail={"reason": "skip_repairs=True"},
                        )
                    )
                else:
                    repair_report = run_repairs(
                        session=active_session,
                        source_schema=src,
                        target_schema=stg,
                        advisor=advisor,
                        approved_taxonomy=approved_taxonomy,
                        check_ai_availability=check_ai_availability,
                        executed_by=executed_by,
                    )
                    if not (repair_report.parity and repair_report.parity.all_parity_ok):
                        raise RuntimeError("Staging repair parity check failed during ETL.")
                    checkpoints.append(
                        CheckpointResult(
                            step_name="repair_staging",
                            status="COMPLETED",
                            duration_seconds=round(time.monotonic() - t0, 4),
                            detail={
                                "batch_id": repair_report.batch_id,
                                "tables_cloned": repair_report.tables_cloned,
                                "tier1_arabic": repair_report.tier1_arabic_repairs,
                                "tier1_phone": repair_report.tier1_phone_repairs,
                            },
                        )
                    )

                # 3. Populate financial discrepancies & review queue
                t0 = time.monotonic()
                if skip_review_queue:
                    checkpoints.append(
                        CheckpointResult(
                            step_name="populate_review_queue",
                            status="SKIPPED",
                            duration_seconds=0.0,
                            detail={"reason": "skip_review_queue=True"},
                        )
                    )
                else:
                    review_summary = ReviewQueueManager(session=active_session).populate_review_queue(
                        source_schema=stg
                    )
                    if review_summary.scan_errors:
                        raise RuntimeError(
                            f"Review queue population encountered scan errors: {review_summary.scan_errors}"
                        )
                    checkpoints.append(
                        CheckpointResult(
                            step_name="populate_review_queue",
                            status="COMPLETED",
                            duration_seconds=round(time.monotonic() - t0, 4),
                            detail={
                                "financial_discrepancies": review_summary.financial_discrepancies_total,
                                "duplicate_clusters": review_summary.duplicate_clusters_total,
                                "review_queue_total": review_summary.review_queue_total,
                            },
                        )
                    )

                # 4. Extract `staging` & transform to star schema
                t0 = time.monotonic()
                staging_data = extract_schema_tables(
                    session=active_session,
                    schema=stg,
                    table_names=DEFAULT_ETL_SOURCE_TABLES,
                )
                dq_counts: dict[str, Any] = {}
                if review_summary is not None:
                    dq_counts["financial_discrepancies_total"] = review_summary.financial_discrepancies_total
                    dq_counts["duplicate_clusters_total"] = review_summary.duplicate_clusters_total
                    dq_counts["review_queue_total"] = review_summary.review_queue_total
                if repair_report is not None:
                    dq_counts["tier1_arabic_repairs"] = repair_report.tier1_arabic_repairs
                    dq_counts["tier1_payment_repairs"] = repair_report.tier1_payment_repairs
                    dq_counts["tier1_phone_repairs"] = repair_report.tier1_phone_repairs
                    dq_counts["tier2_manual_matches"] = repair_report.tier2_manual_matches_applied

                bundle = transform_staging_to_star(
                    staging_data,
                    etl_batch_id=etl_bid,
                    raw_manifest=raw_before,
                    dq_audit_counts=dq_counts,
                )
                checkpoints.append(
                    CheckpointResult(
                        step_name="transform_star_schema",
                        status="COMPLETED",
                        duration_seconds=round(time.monotonic() - t0, 4),
                        detail={
                            "dim_customers": len(bundle.dim_customers),
                            "dim_products": len(bundle.dim_products),
                            "dim_dates": len(bundle.dim_dates),
                            "fact_invoices": len(bundle.fact_invoices),
                            "fact_invoice_items": len(bundle.fact_invoice_items),
                            "fact_treasury_movements": len(bundle.fact_treasury_movements),
                        },
                    )
                )

                # 5. Load `analytics` atomically
                t0 = time.monotonic()
                load_summary = load_analytics_schema(
                    bundle,
                    session=active_session,
                    target_schema=ana,
                    record_lineage=True,
                )
                checkpoints.append(
                    CheckpointResult(
                        step_name="load_analytics",
                        status="COMPLETED",
                        duration_seconds=round(time.monotonic() - t0, 4),
                        detail={
                            "total_rows_loaded": load_summary.total_rows_loaded,
                            "lineage_links_written": load_summary.lineage_links_written,
                            "checksum": load_summary.analytics_checksum_sha256[:16],
                        },
                    )
                )

                # 6. Verify `raw` immutability + end-to-end financial parity
                t0 = time.monotonic()
                raw_after = compute_schema_checksum(active_session, schema=src)
                verify_source_integrity(raw_before, raw_after)
                _verify_analytics_financial_parity(
                    raw_before,
                    load_summary,
                    bundle.fact_invoices,
                    bundle.fact_invoice_items,
                )
                checkpoints.append(
                    CheckpointResult(
                        step_name="verify_parity_and_integrity",
                        status="COMPLETED",
                        duration_seconds=round(time.monotonic() - t0, 4),
                        detail={"raw_unmodified": True, "parity_ok": True},
                    )
                )

                repairer.complete_batch(etl_bid, status="COMPLETED")

            return ETLPipelineReport(
                etl_batch_id=etl_bid,
                source_schema=src,
                staging_schema=stg,
                analytics_schema=ana,
                status="COMPLETED",
                duration_seconds=round(time.monotonic() - t_pipeline, 4),
                checkpoints=checkpoints,
                raw_manifest=raw_before,
                staging_manifest=staging_data.manifest if staging_data else None,
                load_summary=load_summary,
                repair_report=repair_report,
                review_summary=review_summary,
                parity_ok=True,
                raw_unmodified=True,
            )
        except Exception:
            if session is not None:
                try:
                    with active_session.begin_nested():
                        repairer.complete_batch(etl_bid, status="FAILED")
                except Exception:
                    logger.exception("Failed to mark ETL batch %s as FAILED", etl_bid)
            raise

    if session is not None:
        return _run_with_session(session, start_batch_in_session=True)

    # Standalone mode: commit RUNNING batch row before work transaction, and mark FAILED
    # in a fresh independent session after admin_session rolls back on exception.
    RepairLogger(session=None, executed_by=executed_by).start_batch(
        batch_id=etl_bid,
        notes=f"P3-T06 ETL ({src} -> {stg} -> {ana})",
    )
    try:
        with get_session() as admin_session:
            return _run_with_session(admin_session, start_batch_in_session=False)
    except Exception:
        try:
            RepairLogger(session=None, ensure_schema=False).complete_batch(etl_bid, status="FAILED")
        except Exception:
            logger.exception("Failed to mark ETL batch %s as FAILED", etl_bid)
        raise


# ---------------------------------------------------------------------------
# CLI Entry Point (`python -m etl.pipeline`)
# ---------------------------------------------------------------------------
def _cli_main() -> int:
    setup_logging()
    parser = argparse.ArgumentParser(
        description="P3-T06: Execute idempotent raw -> staging -> analytics ETL pipeline."
    )
    parser.add_argument("--source", default="raw", help="Source schema (default: raw)")
    parser.add_argument("--staging", default="staging", help="Staging schema (default: staging)")
    parser.add_argument("--analytics", default="analytics", help="Target analytics schema (default: analytics)")
    parser.add_argument("--skip-repairs", action="store_true", help="Skip P3-T04 staging repairs")
    parser.add_argument("--skip-review-queue", action="store_true", help="Skip P3-T05 queue population")
    parser.add_argument("--no-ai", action="store_true", help="Run offline deterministic fallback without Ollama")
    parser.add_argument("--json-out", default=str(DEFAULT_ETL_SUMMARY_PATH), help="Output JSON report path")
    args = parser.parse_args()

    try:
        advisor = _offline_advisor() if args.no_ai else None
        report = run_etl_pipeline(
            source_schema=args.source,
            staging_schema=args.staging,
            analytics_schema=args.analytics,
            advisor=advisor,
            check_ai_availability=not args.no_ai,
            skip_repairs=args.skip_repairs,
            skip_review_queue=args.skip_review_queue,
        )
        atomic_write_text(Path(args.json_out).resolve(), report.model_dump_json(indent=2))
        return 0 if report.parity_ok and report.raw_unmodified else 1
    except (ValueError, PermissionError) as exc:
        logger.error("Invalid ETL configuration: %s", exc)
        return 2
    except Exception:
        logger.exception("ETL pipeline failed")
        return 1


if __name__ == "__main__":
    sys.exit(_cli_main())
