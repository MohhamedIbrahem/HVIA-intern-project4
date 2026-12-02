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
from contextlib import contextmanager
from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from ai.advisor import AIAdvisor
from ai.client import OllamaClient
from db.connection import get_engine
from db.inspector import ColumnMetadata, SchemaMetadata, TableMetadata
from etl import extract as etl_extract
from etl import load as etl_load
from etl import pipeline as etl_pipeline
from etl.extract import (
    ExtractManifest,
    TableChecksum,
    _sortable_cell,
    extract_schema_tables,
    verify_source_integrity,
)
from etl.load import (
    ANALYTICS_TABLE_ORDER,
    _grant_readonly_select,
    _insert_table_rows,
    build_analytics_ddl,
    load_analytics_schema,
)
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
        ("sale", "cost", "qty", "expected_band", "expected_pct", "expected_unit_margin", "expected_margin_amt"),
        [
            (Decimal("100.00"), Decimal("60.00"), Decimal(2), MARGIN_BAND_HIGH, Decimal("0.400000"), Decimal("40.00"), Decimal("80.00")),
            (Decimal("100.00"), Decimal("60.01"), Decimal(1), MARGIN_BAND_NORMAL, Decimal("0.399900"), Decimal("39.99"), Decimal("39.99")),
            (Decimal("100.00"), Decimal("80.00"), Decimal(1), MARGIN_BAND_NORMAL, Decimal("0.200000"), Decimal("20.00"), Decimal("20.00")),
            (Decimal("100.00"), Decimal("80.01"), Decimal(1), MARGIN_BAND_LOW, Decimal("0.199900"), Decimal("19.99"), Decimal("19.99")),
            (Decimal("0.00"), Decimal("50.00"), Decimal(3), MARGIN_BAND_INVALID, None, Decimal("-50.00"), Decimal("-150.00")),
            (Decimal("-10.00"), Decimal("5.00"), Decimal(1), MARGIN_BAND_INVALID, None, Decimal("-15.00"), Decimal("-15.00")),
            (None, Decimal("5.00"), Decimal(1), MARGIN_BAND_INVALID, None, Decimal("0.00"), Decimal("0.00")),
        ],
    )
    def test_compute_margin_metrics_boundaries(
        self,
        sale,
        cost,
        qty,
        expected_band,
        expected_pct,
        expected_unit_margin,
        expected_margin_amt,
    ):
        m = compute_margin_metrics(sale, cost, qty)
        assert m.margin_band == expected_band
        assert m.margin_pct == expected_pct
        assert m.unit_margin == expected_unit_margin
        assert m.margin_amount == expected_margin_amt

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

    def test_extract_pkless_table_handles_none_and_mixed_values(self, monkeypatch):
        sample_cols = [
            ColumnMetadata(
                name="label",
                ordinal_position=1,
                data_type="text",
                formatted_type="text",
                udt_name="text",
                is_nullable=True,
            ),
            ColumnMetadata(
                name="seq",
                ordinal_position=2,
                data_type="integer",
                formatted_type="integer",
                udt_name="int4",
                is_nullable=True,
            ),
        ]
        meta = SchemaMetadata(
            schema_name="staging",
            tables={
                "pkless_notes": TableMetadata(
                    name="pkless_notes",
                    columns=sample_cols,
                    primary_key=[],
                )
            },
        )
        rows_order_a = [
            {"label": "beta", "seq": 2},
            {"label": None, "seq": 10},
            {"label": "alpha", "seq": None},
        ]
        rows_order_b = list(reversed(rows_order_a))

        def _make_session(rows):
            sess = MagicMock()
            sess.execute.return_value.mappings.return_value.all.return_value = rows
            return sess

        monkeypatch.setattr(etl_extract, "inspect_schema", lambda schema, session=None: meta)
        monkeypatch.setattr(etl_extract, "_compute_financial_totals", lambda session, schema, meta: {})

        ds_a = extract_schema_tables(schema="staging", session=_make_session(rows_order_a))
        ds_b = extract_schema_tables(schema="staging", session=_make_session(rows_order_b))

        assert ds_a.manifest.tables["pkless_notes"].content_sha256 == ds_b.manifest.tables["pkless_notes"].content_sha256
        assert _sortable_cell(None) < _sortable_cell(True) < _sortable_cell(10) < _sortable_cell("alpha")

    def test_bulk_insert_redacts_row_parameters_and_scopes_grants(self):
        secret_customer = "SECRET_CUSTOMER_PII_NAME"
        mock_sess = MagicMock()
        mock_sess.execute.side_effect = IntegrityError(
            "INSERT INTO analytics.dim_customers ...",
            {"name": secret_customer, "customer_id": 1},
            Exception("duplicate key value"),
        )

        with pytest.raises(RuntimeError) as exc_info:
            _insert_table_rows(
                mock_sess,
                "analytics",
                "dim_customers",
                [{"customer_id": 1, "raw_customer_id": 1, "name": secret_customer}],
            )
        msg = str(exc_info.value)
        assert "Bulk insert failed for analytics.dim_customers (1 rows): IntegrityError" in msg
        assert secret_customer not in msg
        assert exc_info.value.__cause__ is None
        assert get_engine().hide_parameters is True

        ddl = "\n".join(build_analytics_ddl("analytics"))
        assert "margin_pct NUMERIC(18, 6)" in ddl
        assert "ALTER TABLE \"analytics\".dim_products ALTER COLUMN margin_pct TYPE NUMERIC(18, 6)" in ddl
        assert "ALTER TABLE \"analytics\".fact_invoice_items ALTER COLUMN margin_pct TYPE NUMERIC(18, 6)" in ddl

        grant_sess = MagicMock()
        _grant_readonly_select(grant_sess, "analytics")
        executed_sql = str(grant_sess.execute.call_args.args[0])
        assert "ALL TABLES IN SCHEMA" not in executed_sql
        for tbl in ANALYTICS_TABLE_ORDER:
            assert f'"analytics"."{tbl}"' in executed_sql

    def test_standalone_pipeline_failure_marks_failed_outside_rolled_back_tx(self, monkeypatch):
        lifecycle: list[tuple[str, str | None]] = []
        tx_state = {"rolled_back": False, "entered": 0}

        @contextmanager
        def _fake_get_session():
            tx_state["entered"] += 1
            sess = MagicMock()
            try:
                yield sess
            except Exception:
                tx_state["rolled_back"] = True
                lifecycle.append(("session_rolled_back", None))
                raise

        class _FakeRepairLogger:
            def __init__(self, session=None, *, executed_by="system", ensure_schema=True):
                self.session = session

            def start_batch(self, batch_id=None, notes=None):
                lifecycle.append(("start_batch", f"standalone={self.session is None}:{batch_id}"))
                return batch_id

            def complete_batch(self, batch_id, *, status="COMPLETED"):
                lifecycle.append(("complete_batch", f"standalone={self.session is None}:{status}:{batch_id}"))

        monkeypatch.setattr(etl_pipeline, "get_session", _fake_get_session)
        monkeypatch.setattr(etl_pipeline, "RepairLogger", _FakeRepairLogger)
        monkeypatch.setattr(
            etl_pipeline,
            "compute_schema_checksum",
            MagicMock(side_effect=RuntimeError("boom inside pipeline")),
        )

        with pytest.raises(RuntimeError, match="boom inside pipeline"):
            run_etl_pipeline(
                source_schema="raw",
                staging_schema="staging",
                analytics_schema="analytics",
                session=None,
                batch_id="etl_standalone_fail_unit",
            )

        assert tx_state["rolled_back"] is True
        assert lifecycle == [
            ("start_batch", "standalone=True:etl_standalone_fail_unit"),
            ("session_rolled_back", None),
            ("complete_batch", "standalone=True:FAILED:etl_standalone_fail_unit"),
        ]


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

    def test_extreme_negative_margin_pct_widens_and_loads(self, db_session):
        """
        Pre-existing NUMERIC(10, 6) `margin_pct` columns are widened idempotently to NUMERIC(18, 6)
        and accept extreme negative percentages such as -10000.000000 without overflow.
        """
        db_session.execute(text("CREATE SCHEMA IF NOT EXISTS analytics"))
        db_session.execute(text("DROP TABLE IF EXISTS analytics.fact_invoice_items CASCADE"))
        db_session.execute(text("DROP TABLE IF EXISTS analytics.dim_products CASCADE"))
        db_session.execute(
            text(
                "CREATE TABLE analytics.dim_products ("
                "product_id INTEGER PRIMARY KEY, raw_product_id INTEGER NOT NULL, "
                "sku TEXT NOT NULL, name TEXT NOT NULL, name_normalized TEXT, canonical_product_name TEXT, "
                "category_id INTEGER, category_name TEXT, suggested_category TEXT, "
                "sale_price NUMERIC(12, 2) NOT NULL, cost_price NUMERIC(12, 2) NOT NULL, "
                "unit_margin NUMERIC(12, 2) NOT NULL, margin_pct NUMERIC(10, 6), "
                "margin_band TEXT NOT NULL, price_invalid BOOLEAN NOT NULL DEFAULT FALSE, "
                "active BOOLEAN NOT NULL DEFAULT TRUE, archived BOOLEAN NOT NULL DEFAULT FALSE, "
                "dq_status TEXT NOT NULL DEFAULT 'CLEAN', created_cairo_date DATE)"
            )
        )

        m = compute_margin_metrics(Decimal("0.01"), Decimal("100.01"), Decimal(1))
        assert m.margin_pct == Decimal("-10000.000000")

        bundle = TransformBundle(
            etl_batch_id="etl_wide_margin_test",
            source_schema="staging",
            dim_products=[
                {
                    "product_id": 999999,
                    "raw_product_id": 999999,
                    "sku": "SKU-LOSS-TEST",
                    "name": "Extreme Loss Test Product",
                    "name_normalized": "extreme loss test product",
                    "canonical_product_name": None,
                    "category_id": None,
                    "category_name": None,
                    "suggested_category": None,
                    "sale_price": Decimal("0.01"),
                    "cost_price": Decimal("100.01"),
                    "unit_margin": m.unit_margin,
                    "margin_pct": m.margin_pct,
                    "margin_band": m.margin_band,
                    "price_invalid": False,
                    "active": True,
                    "archived": False,
                    "dq_status": "CLEAN",
                    "created_cairo_date": date(2026, 1, 1),
                }
            ],
        )

        summary = load_analytics_schema(
            bundle,
            session=db_session,
            target_schema="analytics",
            record_lineage=False,
        )
        assert summary.table_row_counts["dim_products"] == 1
        loaded_pct = db_session.execute(
            text("SELECT margin_pct FROM analytics.dim_products WHERE product_id = 999999")
        ).scalar_one()
        assert loaded_pct == Decimal("-10000.000000")
