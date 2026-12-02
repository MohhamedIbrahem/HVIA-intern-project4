# tests/test_etl_pipeline.py
"""
Tests for P3-T06: Idempotent `raw -> staging -> analytics` ETL Pipeline.

Unit tests:
- Cairo calendar date derivation (`to_cairo_date`, UTC->Cairo boundary & naive guard)
- Order validity rules (`compute_is_valid_order`)
- Margin bands (`High (≥40%)`, `Normal (20%–<40%)`, `Low (<20%)`, `Invalid (zero price)`)
- Treasury movement direction (`IN`/`OUT`) & schema permission guards
- Source integrity assertion (`verify_source_integrity`) & CLI guard (`_cli_main`)

Integration tests (`-m integration`, savepoint-isolated `db_session`):
- End-to-end `raw -> staging -> analytics` twice -> identical row counts & checksums
- Lineage verification (`analytics.fact_invoices` -> `staging.invoices` -> `raw.invoices` + `dq_audit.lineage_links`)
- Continuous `dim_dates` + `amira_readonly` SELECT privilege check
- Simulated mid-load DB failure -> atomic rollback leaves zero partial `analytics` tables & marks batch `FAILED`
"""

from __future__ import annotations

import sys
from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from sqlalchemy import text

from ai.advisor import AIAdvisor
from ai.client import OllamaClient
from etl import load as etl_load
from etl.extract import ExtractManifest, TableChecksum, verify_source_integrity
from etl.load import ANALYTICS_TABLE_ORDER, load_analytics_schema
from etl.pipeline import _cli_main, run_etl_pipeline
from etl.transform import (
    MARGIN_BAND_HIGH,
    MARGIN_BAND_INVALID,
    MARGIN_BAND_LOW,
    MARGIN_BAND_NORMAL,
    TransformBundle,
    classify_treasury_direction,
    compute_is_valid_order,
    compute_margin_metrics,
    to_cairo_date,
)


def _make_offline_advisor() -> AIAdvisor:
    client = MagicMock(spec=OllamaClient)
    client.is_available.return_value = False
    return AIAdvisor(client=client)


# ---------------------------------------------------------------------------
# Unit Tests
# ---------------------------------------------------------------------------
class TestETLPipelineUnit:
    """Pure transform rules, target schema guards, and integrity checks."""

    def test_to_cairo_date_converts_utc_across_midnight(self):
        # 2026-10-09 22:30 UTC == 2026-10-10 01:30 Cairo (DST UTC+3)
        assert to_cairo_date(datetime(2026, 10, 9, 22, 30, tzinfo=UTC)) == date(2026, 10, 10)
        # Naive timestamp assumed UTC: 2026-11-20 22:30 UTC == 2026-11-21 00:30 Cairo (UTC+2)
        assert to_cairo_date(datetime(2026, 11, 20, 22, 30)) == date(2026, 11, 21)
        assert to_cairo_date(date(2026, 11, 1)) == date(2026, 11, 1)
        assert to_cairo_date(None) is None
        with pytest.raises(TypeError, match="Unsupported timestamp type"):
            to_cairo_date(12345)  # type: ignore[arg-type]

    def test_compute_is_valid_order(self):
        assert compute_is_valid_order("NEW", False) is True
        assert compute_is_valid_order("DELIVERED", False) is True
        assert compute_is_valid_order("CANCELLED", False) is False
        assert compute_is_valid_order("cancelled", False) is False
        assert compute_is_valid_order("NEW", True) is False

    @pytest.mark.parametrize(
        ("sale", "cost", "qty", "expected_band", "expected_pct"),
        [
            (Decimal("100.00"), Decimal("60.00"), Decimal(2), MARGIN_BAND_HIGH, Decimal("0.400000")),
            (Decimal("100.00"), Decimal("60.01"), Decimal(1), MARGIN_BAND_NORMAL, Decimal("0.399900")),
            (Decimal("100.00"), Decimal("80.00"), Decimal(1), MARGIN_BAND_NORMAL, Decimal("0.200000")),
            (Decimal("100.00"), Decimal("80.01"), Decimal(1), MARGIN_BAND_LOW, Decimal("0.199900")),
            (Decimal("0.00"), Decimal("50.00"), Decimal(3), MARGIN_BAND_INVALID, None),
            (Decimal("-10.00"), Decimal("5.00"), Decimal(1), MARGIN_BAND_INVALID, None),
            (None, Decimal("5.00"), Decimal(1), MARGIN_BAND_INVALID, None),
        ],
    )
    def test_compute_margin_metrics_boundaries(
        self, sale, cost, qty, expected_band, expected_pct
    ):
        m = compute_margin_metrics(sale, cost, qty)
        assert m.margin_band == expected_band
        assert m.margin_pct == expected_pct

    def test_classify_treasury_direction(self):
        assert classify_treasury_direction("treasury_additions") == "IN"
        assert classify_treasury_direction("payments") == "IN"
        assert classify_treasury_direction("refunds") == "OUT"
        assert classify_treasury_direction("expenses") == "OUT"
        assert classify_treasury_direction("supplier_payments") == "OUT"
        assert classify_treasury_direction("partner_transactions", "withdrawal") == "OUT"
        assert classify_treasury_direction("partner_transactions", "deposit") == "IN"
        with pytest.raises(ValueError, match="Unsupported treasury"):
            classify_treasury_direction("unknown_table")

    @pytest.mark.parametrize("bad_analytics", ["raw", "staging", "public", "dq_audit"])
    def test_load_and_pipeline_block_disallowed_target_schemas(self, bad_analytics: str):
        bundle = TransformBundle(etl_batch_id="etl_test", source_schema="staging")
        with pytest.raises(PermissionError):
            load_analytics_schema(bundle, target_schema=bad_analytics)
        with pytest.raises(PermissionError):
            run_etl_pipeline(analytics_schema=bad_analytics)

    def test_distinct_schema_validation_and_cli_exit_2(self, monkeypatch):
        with pytest.raises(ValueError, match="must be distinct"):
            run_etl_pipeline(
                source_schema="staging",
                staging_schema="staging",
                analytics_schema="analytics",
                skip_repairs=True,
            )

        monkeypatch.setattr(
            sys, "argv", ["etl.pipeline", "--source", "raw", "--analytics", "raw"]
        )
        assert _cli_main() == 2

    def test_verify_source_integrity_detects_drift(self):
        m1 = ExtractManifest(
            schema_name="raw",
            table_count=1,
            total_rows=10,
            schema_checksum_sha256="aaa",
            tables={"invoices": TableChecksum(table_name="invoices", row_count=10, content_sha256="x")},
            financial_totals={"invoices.total_sum": Decimal("100.00")},
        )
        m2 = m1.model_copy(update={"schema_checksum_sha256": "bbb"})
        with pytest.raises(RuntimeError, match="IMMUTABILITY VIOLATION"):
            verify_source_integrity(m1, m2)


# ---------------------------------------------------------------------------
# Integration Tests (Savepoint-Isolated PostgreSQL `db_session`)
# ---------------------------------------------------------------------------
@pytest.mark.integration
class TestETLPipelineIntegration:
    """PostgreSQL integration tests for idempotency, lineage, parity, and rollback."""

    def test_live_raw_to_analytics_idempotency_lineage_and_parity(self, db_session):
        """
        Run full `raw -> staging -> analytics` pipeline twice and assert:
        - Identical row counts & content checksums across all 11 star-schema tables
        - Every `fact_invoices` row traces cleanly to `staging.invoices` & `raw.invoices`
        - Exact historical price/total parity and `raw` immutability
        - `amira_readonly` SELECT grants and continuous `dim_dates`
        """
        offline_adv = _make_offline_advisor()

        rep1 = run_etl_pipeline(
            source_schema="raw",
            staging_schema="staging",
            analytics_schema="analytics",
            session=db_session,
            advisor=offline_adv,
            check_ai_availability=False,
            executed_by="pytest_etl_1",
        )
        rep2 = run_etl_pipeline(
            source_schema="raw",
            staging_schema="staging",
            analytics_schema="analytics",
            session=db_session,
            advisor=offline_adv,
            check_ai_availability=False,
            executed_by="pytest_etl_2",
        )

        assert rep1.status == "COMPLETED" and rep2.status == "COMPLETED"
        assert rep1.raw_unmodified is True and rep2.raw_unmodified is True
        assert rep1.parity_ok is True and rep2.parity_ok is True

        assert rep1.load_summary is not None and rep2.load_summary is not None
        assert rep1.load_summary.table_row_counts == rep2.load_summary.table_row_counts
        assert rep1.load_summary.total_rows_loaded == rep2.load_summary.total_rows_loaded
        assert rep1.load_summary.analytics_checksum_sha256 == rep2.load_summary.analytics_checksum_sha256

        # Live row counts match raw source tables identically
        assert rep2.raw_manifest is not None
        raw_tbls = rep2.raw_manifest.tables
        counts = rep2.load_summary.table_row_counts
        assert counts["fact_invoices"] == raw_tbls["invoices"].row_count == 409
        assert counts["fact_invoice_items"] == raw_tbls["invoice_items"].row_count == 1213
        assert counts["fact_payments"] == raw_tbls["payments"].row_count == 571
        assert counts["fact_expenses"] == raw_tbls["expenses"].row_count == 363
        assert counts["dim_customers"] == raw_tbls["customers"].row_count == 335
        assert counts["dim_products"] == raw_tbls["products"].row_count == 461

        # Exact lineage: every `analytics.fact_invoices` matches `staging.invoices` & `raw.invoices`
        mismatched_lineage = db_session.execute(
            text(
                "SELECT COUNT(*) FROM analytics.fact_invoices fi "
                "LEFT JOIN staging.invoices si ON fi.staging_invoice_id = si.id "
                "LEFT JOIN raw.invoices ri ON fi.raw_invoice_id = ri.id "
                "WHERE si.id IS NULL OR ri.id IS NULL OR fi.total <> ri.total"
            )
        ).scalar_one()
        assert mismatched_lineage == 0

        lineage_cnt = db_session.execute(
            text(
                "SELECT COUNT(*) FROM dq_audit.lineage_links "
                "WHERE batch_id = :bid AND entity_type = 'fact_invoices'"
            ),
            {"bid": rep2.etl_batch_id},
        ).scalar_one()
        assert lineage_cnt == 409

        # Valid orders vs cancelled orders
        valid_cnt = db_session.execute(
            text("SELECT COUNT(*) FROM analytics.fact_invoices WHERE is_valid_order = TRUE")
        ).scalar_one()
        assert valid_cnt == 396

        # Continuous calendar dates in dim_dates
        date_span = db_session.execute(
            text(
                "SELECT COUNT(*), (MAX(calendar_date) - MIN(calendar_date)) + 1 "
                "FROM analytics.dim_dates"
            )
        ).one()
        assert int(date_span[0]) == int(date_span[1])

        # Verify read-only role grant on analytics tables when role exists
        has_ro_role = db_session.execute(
            text("SELECT 1 FROM pg_roles WHERE rolname = 'amira_readonly'")
        ).scalar()
        if has_ro_role:
            can_select = db_session.execute(
                text("SELECT has_table_privilege('amira_readonly', 'analytics.fact_invoices', 'SELECT')")
            ).scalar_one()
            assert can_select is True

    def test_db_error_mid_load_rolls_back_analytics_cleanly(self, db_session, monkeypatch):
        """
        Mock a DB error while inserting `fact_payments`; verify transaction rollback
        leaves zero partial `analytics` tables and marks the ETL batch `FAILED`.
        """
        for tbl in reversed(ANALYTICS_TABLE_ORDER):
            db_session.execute(text(f"DROP TABLE IF EXISTS analytics.{tbl} CASCADE"))

        orig_insert = etl_load._insert_table_rows

        def _failing_insert(session, schema_name, table_name, rows):
            if table_name == "fact_payments":
                raise RuntimeError("Simulated DB error during fact_payments load")
            return orig_insert(session, schema_name, table_name, rows)

        monkeypatch.setattr(etl_load, "_insert_table_rows", _failing_insert)

        with pytest.raises(RuntimeError, match="Simulated DB error"):
            run_etl_pipeline(
                source_schema="raw",
                staging_schema="staging",
                analytics_schema="analytics",
                session=db_session,
                advisor=_make_offline_advisor(),
                check_ai_availability=False,
                executed_by="pytest_fail",
                batch_id="etl_fail_rollback_test",
            )

        # Savepoint rollback ensures ZERO partial tables remain in `analytics`
        for tbl in ("dim_customers", "dim_products", "fact_invoices", "fact_payments"):
            assert db_session.execute(text(f"SELECT to_regclass('analytics.{tbl}')")).scalar_one() is None

        batch_status = db_session.execute(
            text("SELECT status FROM dq_audit.repair_batches WHERE batch_id = 'etl_fail_rollback_test'")
        ).scalar_one()
        assert batch_status == "FAILED"
