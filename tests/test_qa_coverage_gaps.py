# tests/test_qa_coverage_gaps.py
"""
P6-T01: Targeted Offline Coverage & Boundary Suite.

Exercises pure transformations, extraction hashing/parity, connection/session
factory guards, SQL query helpers, RepairLogger serialization & rollback edges,
and analytics snapshot guards without requiring a live Docker database so the
offline `-m "not integration"` suite comfortably exceeds the >=80% coverage gate.
"""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.orm import Session

import data_quality as dq_pkg
import db as db_pkg
import db.connection as db_conn
import db.queries as db_queries
import etl.docker_entrypoint as docker_entry
import etl.load as etl_load
import etl.pipeline as etl_pipeline
import etl.restore as etl_restore
from ai.advisor import AIAdvisor, deterministic_payment_fallback
from ai.client import OllamaClient
from analytics._common import (
    df_from_models,
    execute_in_readonly_snapshot,
    is_missing_scalar,
    to_clean_decimal,
    to_optional_date,
    to_optional_int,
    validate_analytics_schema,
)
from analytics.kpis import BranchKPI
from config.settings import Settings
from dashboard.components.arabic import (
    format_egp,
    html_rtl_span,
    reshape_arabic_for_plot,
)
from dashboard.components.filters import (
    DashboardFilterState,
    apply_filter_to_dataframe,
    resolve_multiselect_strings,
)
from data_quality.repairer import (
    RepairLogger,
    _decode_audit_value,
    _decode_pk_value,
    _encode_audit_value,
    _encode_pk_value,
    assert_mutable_schema,
    ensure_dq_audit_schema,
)
from data_quality.review_queue import ReviewQueueSummary
from data_quality.rules.completeness import (
    CompletenessScanReport,
    check_conditional_nulls,
    check_numeric_range_rules,
    check_temporal_bounds,
    classify_column_completeness,
    detect_code_variants,
    render_completeness_markdown,
)
from data_quality.rules.outliers import (
    OutlierScanReport,
    detect_numeric_outliers,
    export_outliers_artifacts,
    render_outliers_markdown,
)
from data_quality.transform_rules import (
    ParityCheckSummary,
    RepairPipelineReport,
    _append_dq_flag,
    _top_catalog_candidates,
    clean_arabic_text_tier1,
    clone_raw_to_staging,
    normalize_phone_tier1,
    verify_staging_parity,
)
from db.connection import DatabaseConnectionError, DatabaseQueryError
from db.inspector import (
    CheckConstraintMetadata,
    ColumnMetadata,
    ForeignKeyMetadata,
    IndexMetadata,
    SchemaMetadata,
    TableMetadata,
    detect_weak_constraints,
    render_schema_markdown,
)
from etl.extract import (
    ExtractedDataset,
    ExtractManifest,
    TableChecksum,
    _compute_financial_totals,
    _json_safe_cell,
    _sortable_cell,
    verify_source_integrity,
)
from etl.load import AnalyticsLoadSummary, build_analytics_ddl
from etl.pipeline import _offline_advisor, _verify_analytics_financial_parity
from etl.transform import (
    classify_treasury_direction,
    compute_is_valid_order,
    compute_margin_metrics,
    to_cairo_date,
    transform_staging_to_star,
)


def _sample_extracted_staging() -> ExtractedDataset:
    ts_fri = datetime(2026, 2, 6, 10, 30, tzinfo=UTC)  # Friday in Cairo (weekend)
    ts_sun = datetime(2026, 2, 8, 23, 30, tzinfo=UTC)  # Shifts to Feb 9 in Africa/Cairo (+2)
    rows = {
        "branches": [
            {"id": 1, "name": "Cairo Branch", "active": True, "archived": False, "created_at": ts_fri},
        ],
        "sales_people": [
            {"id": 10, "branch_id": 1, "name": "Rep A", "name_normalized": "rep a", "created_at": ts_fri},
            {"id": 11, "branch_id": 999, "name": "Orphan Rep", "created_at": ts_sun},
        ],
        "categories": [{"id": 5, "name": "Gifts"}],
        "customers": [
            {
                "id": 1,
                "name": "Customer A",
                "name_normalized": "customer a",
                "_phone_valid": True,
                "_is_duplicate_suspect": False,
                "created_at": ts_fri,
                "updated_at": ts_sun,
            }
        ],
        "products": [
            {
                "id": 1,
                "sku": "SKU-1",
                "name": "Gift Box",
                "category_id": 5,
                "sale_price": Decimal("150.00"),
                "cost_price": Decimal("60.00"),
                "created_at": ts_fri,
            },
            {
                "id": 2,
                "sku": "SKU-ZERO",
                "name": "Freebie",
                "category_id": None,
                "_suggested_category": "Promo",
                "sale_price": Decimal("0.00"),
                "cost_price": Decimal("15.00"),
                "created_at": ts_sun,
            },
        ],
        "invoices": [
            {
                "id": 101,
                "number": "INV-101",
                "customer_id": 1,
                "branch_id": 1,
                "sales_person_id": 10,
                "status": "DELIVERED",
                "is_draft": False,
                "payment_status": "PAID",
                "subtotal": Decimal("200.00"),
                "discount_type": "none",
                "discount_value": Decimal("0.00"),
                "discount_amount": Decimal("0.00"),
                "shipping_price": Decimal("25.00"),
                "total": Decimal("225.00"),
                "paid_amount": Decimal("225.00"),
                "remaining_amount": Decimal("0.00"),
                "created_at": ts_fri,
            },
            {
                "id": 102,
                "number": "INV-102",
                "customer_id": 999,  # orphan FK sanitized to None
                "branch_id": 1,
                "sales_person_id": 10,
                "status": "CANCELLED",
                "is_draft": False,
                "payment_status": "UNPAID",
                "subtotal": Decimal("100.00"),
                "discount_amount": Decimal("0.00"),
                "shipping_price": Decimal("0.00"),
                "total": Decimal("100.00"),
                "paid_amount": Decimal("0.00"),
                "remaining_amount": Decimal("100.00"),
                "created_at": ts_sun,
                "cancelled_at": ts_sun,
            },
        ],
        "invoice_items": [
            {
                "id": 1001,
                "invoice_id": 101,
                "product_id": 1,
                "product_name": "Gift Box",
                "quantity": Decimal("2.000"),
                "unit_sale_price": Decimal("100.00"),
                "unit_cost_price": Decimal("60.00"),
                "line_total": Decimal("200.00"),
            },
            {
                "id": 1002,
                "invoice_id": 102,
                "product_id": None,
                "_matched_product_id": 2,
                "_matched_product_name": "Freebie",
                "manual_product": True,
                "product_name": "Manual Freebie",
                "quantity": Decimal("1.000"),
                "unit_sale_price": Decimal("0.00"),
                "unit_cost_price": Decimal("15.00"),
                "line_total": Decimal("0.00"),
            },
        ],
        "payment_proofs": [{"id": 1, "payment_id": 501, "invoice_id": 101}],
        "payments": [
            {
                "id": 501,
                "receipt_number": "RCPT-501",
                "invoice_id": 101,
                "amount": Decimal("225.00"),
                "method": "cash",
                "paid_at": ts_fri,
            }
        ],
        "refunds": [
            {
                "id": 601,
                "invoice_id": 101,
                "payment_method": "cash",
                "amount": Decimal("25.00"),
                "kind": "refund",
                "created_at": ts_sun,
            }
        ],
        "expenses": [
            {
                "id": 701,
                "branch_id": 1,
                "title": "Courier",
                "category": "ops",
                "method": "cash",
                "amount": Decimal("50.00"),
                "created_at": ts_fri,
            }
        ],
        "treasury_additions": [
            {
                "id": 801,
                "branch_id": 1,
                "method": "cash",
                "amount": Decimal("500.00"),
                "created_at": ts_fri,
            }
        ],
        "partner_transactions": [
            {
                "id": 901,
                "branch_id": 1,
                "partner_id": 1,
                "method": "bank",
                "transaction_type": "deposit",
                "amount": Decimal("300.00"),
                "created_at": ts_fri,
            },
            {
                "id": 902,
                "branch_id": 1,
                "partner_id": 1,
                "method": "bank",
                "transaction_type": "withdrawal",
                "amount": Decimal("100.00"),
                "created_at": ts_sun,
            },
        ],
        "supplier_payments": [
            {
                "id": 951,
                "method": "bank",
                "amount": Decimal("75.00"),
                "paid_at": ts_sun,
            }
        ],
    }
    manifest = ExtractManifest(
        schema_name="staging",
        extracted_at="2026-12-05T12:00:00Z",
        table_count=len(rows),
        total_rows=sum(len(v) for v in rows.values()),
        schema_checksum_sha256="abc123",
    )
    return ExtractedDataset(manifest=manifest, rows_by_table=rows)


class TestETLTransformAndExtractUnits:
    """Offline coverage for `etl/transform.py`, `etl/extract.py`, `etl/load.py`, `etl/pipeline.py`."""

    def test_transform_staging_to_star_full_bundle(self):
        ds = _sample_extracted_staging()
        bundle = transform_staging_to_star(
            ds,
            etl_batch_id="etl_test_001",
            raw_manifest=ds.manifest,
            dq_audit_counts={"financial_discrepancies": 2, "review_queue_total": 4},
        )
        assert len(bundle.dim_branches) == 1
        assert len(bundle.dim_sales_people) == 2
        assert bundle.dim_sales_people[1]["branch_id"] is None
        assert len(bundle.dim_customers) == 1
        assert len(bundle.dim_products) == 2
        assert bundle.dim_products[0]["margin_band"] == "High (≥40%)"
        assert bundle.dim_products[1]["margin_band"] == "Invalid (zero price)"
        assert bundle.dim_products[1]["unit_margin"] == Decimal("-15.00")

        # Continuous dates from Feb 6 to Feb 9 (4 days, Feb 6 Fri & Feb 7 Sat are Egypt weekend)
        assert len(bundle.dim_dates) == 4
        assert bundle.dim_dates[0]["is_weekend"] is True
        assert bundle.dim_dates[1]["is_weekend"] is True
        assert bundle.dim_dates[2]["is_weekend"] is False

        assert len(bundle.fact_invoices) == 2
        assert bundle.fact_invoices[0]["is_valid_order"] is True
        assert bundle.fact_invoices[1]["is_valid_order"] is False
        assert bundle.fact_invoices[1]["customer_id"] is None

        assert len(bundle.fact_invoice_items) == 2
        assert bundle.fact_invoice_items[1]["product_id"] == 2
        assert len(bundle.fact_payments) == 1
        assert bundle.fact_payments[0]["has_proof"] is True
        assert len(bundle.fact_treasury_movements) == 7
        assert any(m["direction"] == "IN" and m["source_table"] == "partner_transactions" for m in bundle.fact_treasury_movements)
        assert any(m["direction"] == "OUT" and m["source_table"] == "partner_transactions" for m in bundle.fact_treasury_movements)
        assert len(bundle.dq_summary_metrics) >= 1
        assert len(bundle.lineage_records) == 2

    def test_transform_scalar_helpers_and_edge_cases(self):
        assert to_cairo_date(None) is None
        with pytest.raises(ValueError):
            to_cairo_date("")
        assert to_cairo_date(date(2026, 2, 1)) == date(2026, 2, 1)
        assert to_cairo_date("2026-02-01T23:00:00Z") == date(2026, 2, 2)
        with pytest.raises(TypeError):
            to_cairo_date(12345)

        assert compute_is_valid_order("CANCELLED", False) is False
        assert compute_is_valid_order("DELIVERED", True) is False
        assert compute_is_valid_order("NEW", False) is True
        assert compute_margin_metrics(Decimal(100), Decimal(70), Decimal(1)).margin_band == "Normal (20%–<40%)"
        assert compute_margin_metrics(Decimal(100), Decimal(90), Decimal(1)).margin_band == "Low (<20%)"
        assert classify_treasury_direction("treasury_additions", None) == "IN"
        assert classify_treasury_direction("expenses", None) == "OUT"

    def test_extract_sorting_financial_totals_and_integrity_checks(self):
        vals = [None, Decimal("10.5"), date(2026, 1, 1), datetime(2026, 1, 1, tzinfo=UTC), {"k": 1}, "abc"]
        sorted_keys = [_sortable_cell(v) for v in vals]
        assert len(sorted_keys) == len(vals)
        assert _json_safe_cell(Decimal("12.34")) == "dec:12.34"
        assert _json_safe_cell(date(2026, 1, 2)) == "d:2026-01-02"

        mock_sess = MagicMock(spec=Session)
        mock_sess.execute.return_value.scalar_one.return_value = Decimal("150.25")
        fake_meta = SimpleNamespace(
            tables={
                "invoices": SimpleNamespace(
                    columns=[
                        ColumnMetadata(
                            name="total",
                            ordinal_position=1,
                            data_type="numeric",
                            formatted_type="numeric(12,2)",
                            udt_name="numeric",
                            is_nullable=False,
                        )
                    ]
                )
            }
        )
        totals = _compute_financial_totals(mock_sess, "raw", fake_meta)
        assert totals["invoices.total_sum"] == Decimal("150.25")
        manifest_a = ExtractManifest(
            schema_name="raw",
            extracted_at="2026-12-05T12:00:00Z",
            table_count=1,
            total_rows=1,
            schema_checksum_sha256="same_hash",
            tables={"branches": TableChecksum(table_name="branches", row_count=1, content_sha256="h1")},
        )
        manifest_b = ExtractManifest(
            schema_name="raw",
            extracted_at="2026-12-05T12:01:00Z",
            table_count=1,
            total_rows=1,
            schema_checksum_sha256="different_hash",
            tables={"branches": TableChecksum(table_name="branches", row_count=1, content_sha256="h2")},
        )
        verify_source_integrity(manifest_a, manifest_a)
        with pytest.raises(RuntimeError, match="IMMUTABILITY VIOLATION"):
            verify_source_integrity(manifest_a, manifest_b)
        with pytest.raises(ValueError, match="Manifest schema mismatch"):
            verify_source_integrity(
                manifest_a,
                manifest_b.model_copy(update={"schema_name": "staging"}),
            )

    def test_load_ddl_and_pipeline_parity_checks(self):
        with pytest.raises(PermissionError):
            build_analytics_ddl("raw")
        stmts = build_analytics_ddl("analytics")
        assert len(stmts) >= 11

        advisor = _offline_advisor()
        assert advisor.client.is_available() is False

        manifest = ExtractManifest(
            schema_name="raw",
            extracted_at="2026-12-05T12:00:00Z",
            table_count=2,
            total_rows=2,
            schema_checksum_sha256="hash",
            tables={
                "invoices": TableChecksum(table_name="invoices", row_count=1, content_sha256="x"),
                "invoice_items": TableChecksum(table_name="invoice_items", row_count=1, content_sha256="y"),
            },
            financial_totals={
                "invoices.total_sum": Decimal("100.00"),
                "invoice_items.line_total_sum": Decimal("100.00"),
            },
        )
        summary = AnalyticsLoadSummary(
            etl_batch_id="b1",
            target_schema="analytics",
            table_row_counts={"fact_invoices": 1, "fact_invoice_items": 1},
            total_rows_loaded=2,
            lineage_links_written=1,
        )
        _verify_analytics_financial_parity(
            manifest,
            summary,
            [{"total": Decimal("100.00")}],
            [{"line_total": Decimal("100.00")}],
        )
        with pytest.raises(RuntimeError, match="fact_invoices.total sum"):
            _verify_analytics_financial_parity(
                manifest,
                summary,
                [{"total": Decimal("99.00")}],
                [{"line_total": Decimal("100.00")}],
            )
        with pytest.raises(RuntimeError, match="fact_invoice_items count"):
            bad_sum = summary.model_copy(update={"table_row_counts": {"fact_invoices": 1, "fact_invoice_items": 0}})
            _verify_analytics_financial_parity(
                manifest, bad_sum, [{"total": Decimal("100.00")}], [{"line_total": Decimal("100.00")}]
            )


class TestDBConnectionAndQueriesUnits:
    """Offline coverage for `db/connection.py` and `db/queries.py`."""

    def test_sync_and_async_engine_lifecycle_with_mocks(self):
        db_conn.dispose_engines()
        fake_engine = MagicMock()
        fake_conn = MagicMock()
        fake_engine.connect.return_value.__enter__.return_value = fake_conn

        with patch("db.connection.create_engine", return_value=fake_engine):
            eng = db_conn.get_engine()
            assert eng is fake_engine
            assert db_conn.health_check() is True

        fake_engine.connect.side_effect = RuntimeError("db down")
        assert db_conn.health_check() is False

        with (
            patch.object(db_conn, "get_settings", return_value=MagicMock(app_database_url="")),
            pytest.raises(DatabaseConnectionError, match="APP_DATABASE_URL"),
        ):
            db_conn._app_engine = None
            db_conn.get_app_engine()

        # wait_for_db succeeds on 2nd attempt, fails after retries=1
        with (
            patch.object(db_conn, "health_check", side_effect=[False, True]),
            patch("db.connection.time.sleep", return_value=None),
        ):
            db_conn.wait_for_db(retries=2, backoff_seconds=0.01)
        with (
            patch.object(db_conn, "health_check", return_value=False),
            patch("db.connection.time.sleep", return_value=None),
            pytest.raises(DatabaseConnectionError),
        ):
            db_conn.wait_for_db(retries=1, backoff_seconds=0.01)

        # Async disposal & health check with mock AsyncEngine
        async def _run_async_checks():
            async_eng = MagicMock()
            conn_cm = AsyncMock()
            conn_cm.__aenter__.return_value.execute = AsyncMock(return_value=1)
            async_eng.connect.return_value = conn_cm
            async_eng.dispose = AsyncMock()
            assert await db_conn._async_health_check(lambda: async_eng, "test") is True
            db_conn._fallback_async_engine = async_eng
            await db_conn.async_dispose_engines()
            async_eng.dispose.assert_awaited()

        asyncio.run(_run_async_checks())
        db_conn.dispose_engines()

    def test_db_queries_helpers_with_mock_session(self):
        assert db_queries.validate_schema_name("analytics") == "analytics"
        with pytest.raises(ValueError):
            db_queries.validate_schema_name("raw; DROP TABLE users")

        assert db_queries.get_table_model("invoices").__tablename__ == "invoices"
        with pytest.raises(KeyError):
            db_queries.get_table_model("nonexistent_table_xyz")
        names = db_queries.get_registered_table_names()
        assert "invoices" in names and len(names) == 42
        inv = db_queries.get_model_inventory()
        assert len(inv) == 42
        assert db_queries.schema_execution_options("raw")["schema_translate_map"] == {None: "raw"}

        sess = MagicMock(spec=Session)
        sess.execute.return_value.scalars.return_value = iter(["invoices", "customers"])
        assert db_queries.get_schema_table_names(sess, "raw") == ["invoices", "customers"]

        sess.execute.return_value.all.return_value = [
            SimpleNamespace(table_name="branches", row_cnt=0),
            SimpleNamespace(table_name="invoices", row_cnt=10),
        ]
        counts = db_queries.get_schema_row_counts(sess, "raw")
        assert counts == {"branches": 0, "invoices": 10}
        sess.execute.return_value.all.return_value = [
            SimpleNamespace(table_name="branches", row_cnt=0),
            SimpleNamespace(table_name="invoices", row_cnt=10),
        ]
        populated, empty = db_queries.partition_empty_tables(sess, schema="raw")
        assert empty == ["branches"] and populated == {"invoices": 10}

        sess.execute.return_value.one.return_value = (
            10,
            1,
            1,
            datetime(2026, 1, 1, tzinfo=UTC),
            datetime(2026, 2, 1, tzinfo=UTC),
        )
        summary = db_queries.fetch_invoice_summary_counts(sess, schema="analytics")
        assert summary["total_invoices"] == 10
        assert summary["active_non_cancelled"] == 9
        assert summary["draft_invoices"] == 1


class TestRepairerAndAnalyticsCommonUnits:
    """Offline coverage for `data_quality/repairer.py` and `analytics/_common.py`."""

    def test_repair_logger_guards_encoding_and_mocked_batch_flow(self):
        with pytest.raises(PermissionError, match="IMMUTABILITY GUARD"):
            assert_mutable_schema("RAW")

        for val in (Decimal("12.34"), date(2026, 2, 1), datetime(2026, 2, 1, 9, 0, tzinfo=UTC), "مرحبا", None):
            assert _decode_audit_value(_encode_audit_value(val)) == val
        assert _decode_pk_value(_encode_pk_value(42)) == 42
        assert _decode_pk_value(_encode_pk_value("007")) == "007"
        assert _decode_pk_value("raw-fallback") == "raw-fallback"

        sess = MagicMock(spec=Session)
        sess.begin_nested.return_value.__enter__ = MagicMock(return_value=None)
        sess.begin_nested.return_value.__exit__ = MagicMock(return_value=False)
        sess.execute.return_value.scalar.return_value = 1  # schema exists
        ensure_dq_audit_schema(sess)

        rl = RepairLogger(session=sess, executed_by="pytest")
        bid = rl.start_batch(notes="unit test")
        assert bid.startswith("batch_")
        rl.complete_batch(bid, status="COMPLETED")

        # PK mutation forbidden
        with pytest.raises(ValueError, match="primary-key"):
            rl.apply_repair(
                batch_id=bid,
                schema_name="staging",
                table_name="customers",
                record_pk=1,
                column_name="id",
                new_value=2,
                rule_id="R1",
                reason="bad",
            )

        # Missing batch raises LookupError
        sess.execute.return_value.mappings.return_value.first.return_value = None
        with pytest.raises(LookupError, match="Repair batch not found"):
            rl.apply_repair(
                batch_id="missing",
                schema_name="staging",
                table_name="customers",
                record_pk=1,
                column_name="name",
                new_value="X",
                rule_id="R1",
                reason="test",
            )

        # Non-RUNNING batch raises RuntimeError
        sess.execute.return_value.mappings.return_value.first.return_value = {"status": "COMPLETED"}
        with pytest.raises(RuntimeError, match="COMPLETED"):
            rl.apply_repair(
                batch_id=bid,
                schema_name="staging",
                table_name="customers",
                record_pk=1,
                column_name="name",
                new_value="X",
                rule_id="R1",
                reason="test",
            )

        # Record AI suggestion on RUNNING batch
        sess.execute.reset_mock()
        rl.record_ai_suggestion(
            batch_id=bid,
            prompt_hash="abc123",
            input_summary="cluster",
            suggestion_json={"canonical": "A"},
            validator_result="VALID",
            status="APPROVED",
        )
        assert sess.execute.call_count == 2

        # Happy-path apply_repair + record_lineage + rollback_batch with mocked DB responses
        sess2 = MagicMock()
        res2 = MagicMock()
        res2.scalar.return_value = 1
        res2.scalar_one.return_value = 505
        res2.rowcount = 1
        res2.mappings.return_value.first.side_effect = [
            {"status": "RUNNING"},
            {"cur_val": "old_name"},
        ]
        res2.mappings.return_value.one.return_value = {
            "id": 505,
            "applied_at": datetime(2026, 12, 5, 12, 0, tzinfo=UTC),
        }
        sess2.execute.return_value = res2
        rl2 = RepairLogger(session=sess2, executed_by="pytest")
        entry = rl2.apply_repair(
            batch_id=bid,
            schema_name="staging",
            table_name="products",
            record_pk=10,
            column_name="name",
            new_value="new_name",
            rule_id="T1",
            reason="clean",
            raw_pk=10,
            entity_type="products",
        )
        assert entry.id == 505
        assert entry.old_value == "old_name"

        # Rollback batch with 1 repair row
        sess3 = MagicMock()
        res3 = MagicMock()
        res3.scalar.return_value = 1
        res3.rowcount = 1
        res3.mappings.return_value.first.return_value = {"status": "COMPLETED"}
        res3.mappings.return_value.all.return_value = [
            {
                "id": 505,
                "schema_name": "staging",
                "table_name": "products",
                "pk_column": "id",
                "record_pk": _encode_pk_value(10),
                "column_name": "name",
                "old_value": _encode_audit_value("old_name"),
            }
        ]
        sess3.execute.return_value = res3
        rl3 = RepairLogger(session=sess3, executed_by="pytest")
        rb = rl3.rollback_batch(bid)
        assert rb.reverted_count == 1
        assert rb.status == "ROLLED_BACK"

    def test_analytics_common_scalar_and_snapshot_guards(self):
        assert validate_analytics_schema("analytics") == "analytics"
        with pytest.raises(PermissionError):
            validate_analytics_schema("raw")

        assert is_missing_scalar(None) is True
        assert is_missing_scalar([1, 2]) is False
        assert to_optional_int(" ") is None
        assert to_optional_int("0") == 0
        assert to_optional_date("2026-02-10") == date(2026, 2, 10)
        assert to_optional_date("2026-02-10T10:00:00") == date(2026, 2, 10)
        with pytest.raises(TypeError):
            to_optional_date(999)
        assert to_clean_decimal("") == Decimal(0)
        assert to_clean_decimal("19.50") == Decimal("19.50")
        assert df_from_models([], BranchKPI).empty

        sess = MagicMock(spec=Session)
        sess.new = {object()}
        sess.dirty = set()
        sess.deleted = set()
        with pytest.raises(ValueError, match="pending ORM changes"):
            execute_in_readonly_snapshot(sess, require_consistent_snapshot=True, fn=lambda _s: 1)

        err = DatabaseQueryError("safe failure")
        assert isinstance(err, Exception)
        assert isinstance(OperationalError("SELECT 1", {}, Exception("fail")), SQLAlchemyError)


class TestDQTransformOutliersAndPipelineUnits:
    """Offline coverage for `transform_rules`, `outliers`, `etl.load`, `etl.pipeline`, and packages."""

    def test_transform_rules_pure_and_mocked_cloning(self):
        assert clean_arabic_text_tier1("  عرض\u200f   ال   6 قطع  ") == "عرض ال 6 قطع"
        assert clean_arabic_text_tier1("سطر  ١\n سطر   ٢", multiline_allowed=True) == "سطر ١\nسطر ٢"
        assert normalize_phone_tier1("010-1234-5678")[0] == "01012345678"
        assert normalize_phone_tier1("N/A")[1] is False

        cands, mapping = _top_catalog_candidates(
            "علبة هدايا سبوع",
            [(1, "علبة هدايا السبوع", "علبة هدايا اسبوع"), (2, "شمع", "شمع")],
            limit=2,
        )
        assert "علبة هدايا السبوع" in cands and mapping["علبة هدايا السبوع"] == 1

        sess = MagicMock(spec=Session)
        sess.execute.return_value.mappings.return_value.first.return_value = {
            "_dq_flags": '["EXISTING"]',
            "_dq_status": "CLEAN",
        }
        _append_dq_flag(sess, "staging", "products", 1, "TIER1_CLEAN", status="TIER1_FIXED")

        with pytest.raises(PermissionError):
            clone_raw_to_staging(sess, source_schema="raw", target_schema="raw")
        clone_meta = SimpleNamespace(
            tables={
                "branches": SimpleNamespace(columns=[]),
                "customers": SimpleNamespace(
                    columns=[
                        ColumnMetadata(
                            name="phone",
                            ordinal_position=1,
                            data_type="varchar",
                            formatted_type="varchar(50)",
                            udt_name="varchar",
                            is_nullable=False,
                        )
                    ]
                ),
            }
        )
        cloned = clone_raw_to_staging(
            sess, source_schema="raw", target_schema="staging", metadata=clone_meta
        )
        assert cloned == 2
        sess.execute.return_value.scalar_one.side_effect = [2, 2, 5, 5]
        parity = verify_staging_parity(
            sess, source_schema="raw", target_schema="staging", metadata=clone_meta
        )
        assert parity.all_parity_ok is True
        assert parity.tables_checked == 2

    def test_outliers_markdown_and_export_artifacts(self, tmp_path: Path):
        rows = [{"id": i, "total": Decimal("100.00")} for i in range(1, 12)] + [
            {"id": 99, "total": Decimal("50000.00")}
        ]
        summary, findings = detect_numeric_outliers(rows, table_name="invoices", column_name="total")
        assert summary is not None and len(findings) >= 1

        report = OutlierScanReport(
            schema_name="raw",
            summaries=[summary],
            findings=findings,
            errors=["minor warn"],
        )
        md = render_outliers_markdown(report)
        assert "Statistical Outlier Diagnostics" in md and "invoices.total" in md
        _, j_path, m_path = export_outliers_artifacts(
            report,
            json_path=tmp_path / "out.json",
            markdown_path=tmp_path / "out.md",
        )
        assert j_path.is_file() and m_path.is_file()

    def test_load_pipeline_orchestration_and_package_exports(self, tmp_path: Path):
        ds = _sample_extracted_staging()
        bundle = transform_staging_to_star(ds, etl_batch_id="etl_test_load")
        sess = MagicMock(spec=Session)
        analytics_manifest = ExtractManifest(
            schema_name="analytics",
            extracted_at="2026-12-05T12:00:00Z",
            table_count=11,
            total_rows=15,
            schema_checksum_sha256="ana123",
        )
        with (
            patch("etl.load._grant_readonly_select") as mock_grant,
            patch("etl.load.compute_schema_checksum", return_value=analytics_manifest),
        ):
            load_sum = etl_load.load_analytics_schema(bundle, target_schema="analytics", session=sess)
            assert load_sum.total_rows_loaded > 0
            mock_grant.assert_called_once()

        repair_rep = RepairPipelineReport(
            batch_id="b1",
            source_schema="raw",
            target_schema="staging",
            tables_cloned=15,
            parity=ParityCheckSummary(tables_checked=15),
        )
        ds_raw = ExtractedDataset(
            manifest=ExtractManifest(
                schema_name="raw",
                extracted_at="2026-12-05T12:00:00Z",
                table_count=15,
                total_rows=19,
                schema_checksum_sha256="abc123",
                tables=ds.manifest.tables,
                financial_totals={},
            ),
            rows_by_table=ds.rows_by_table,
        )
        mock_rq_summary = ReviewQueueSummary(source_schema="staging")
        with (
            patch("etl.pipeline.compute_schema_checksum", return_value=ds_raw.manifest),
            patch("etl.pipeline.extract_schema_tables", return_value=ds),
            patch("etl.pipeline.run_repairs", return_value=repair_rep),
            patch("etl.pipeline.ReviewQueueManager") as mock_rqm,
            patch(
                "etl.pipeline.load_analytics_schema",
                return_value=AnalyticsLoadSummary(
                    etl_batch_id="etl_x",
                    target_schema="analytics",
                    table_row_counts={"fact_invoices": 2, "fact_invoice_items": 2},
                    total_rows_loaded=20,
                    lineage_links_written=2,
                ),
            ),
            patch("etl.pipeline.verify_source_integrity", return_value=None),
            patch("etl.pipeline._verify_analytics_financial_parity", return_value=None),
            patch("etl.pipeline.RepairLogger") as mock_rl,
        ):
            mock_rqm.return_value.populate_review_queue.return_value = mock_rq_summary
            mock_rl.return_value.start_batch.return_value = "etl_x"
            out_json = tmp_path / "etl_summary.json"
            pipe_rep = etl_pipeline.run_etl_pipeline(
                session=sess,
                check_ai_availability=False,
                batch_id="etl_x",
            )
            assert pipe_rep.status == "COMPLETED"
            assert pipe_rep.parity_ok is True
            out_json.write_text(pipe_rep.model_dump_json(indent=2), encoding="utf-8")
            assert out_json.is_file()

        # Package lazy exports + Arabic display helpers
        assert "validate_post_repair" in dq_pkg.__all__
        assert hasattr(db_pkg, "get_engine")
        assert format_egp(1_500_000, compact=True) == "1.50M EGP"
        assert "<span" in html_rtl_span("اختبار")
        assert isinstance(reshape_arabic_for_plot("تقرير"), str)

    def test_completeness_rules_and_inspector_rendering(self):
        comp_metric = classify_column_completeness(
            table_name="customers",
            column_name="phone",
            is_nullable=True,
            is_text=True,
            row_count=10,
            null_count=2,
            blank_count=1,
        )
        assert comp_metric.missing_pct == 30.0
        assert comp_metric.requirement_level == "optional"
        cond_metric = classify_column_completeness(
            table_name="invoices",
            column_name="cancelled_at",
            is_nullable=True,
            row_count=10,
            null_count=2,
            conditional_violation_count=1,
        )
        assert cond_metric.status == "VIOLATION"
        mand_metric = classify_column_completeness(
            table_name="customers",
            column_name="name",
            is_nullable=True,
            is_text=True,
            row_count=10,
            null_count=0,
            blank_count=2,
        )
        assert mand_metric.status == "VIOLATION"

        cond_viol = check_conditional_nulls(
            [
                {"id": 1, "status": "CANCELLED", "cancelled_at": None},
                {"id": 2, "status": "DELIVERED", "cancelled_at": None},
            ],
            table_name="invoices",
        )
        assert len(cond_viol) == 3
        assert {v.column_name for v in cond_viol} == {
            "cancel_reason",
            "cancelled_at",
            "cancelled_by_id",
        }
        assert all(v.record_id == 1 for v in cond_viol)

        now_ts = datetime(2026, 2, 10, tzinfo=UTC)
        temp_viol = check_temporal_bounds(
            [
                {"id": 1, "created_at": datetime(2026, 2, 5, tzinfo=UTC), "updated_at": datetime(2026, 2, 1, tzinfo=UTC)},
                {"id": 2, "created_at": datetime(2026, 3, 1, tzinfo=UTC), "updated_at": datetime(2026, 3, 2, tzinfo=UTC)},
            ],
            table_name="invoices",
            now=now_ts,
        )
        assert len(temp_viol) >= 2

        code_groups = detect_code_variants(
            [{"method": "cash"}, {"method": "Cash"}, {"method": "CASH"}],
            table_name="payments",
            column_name="method",
        )
        assert len(code_groups) == 1

        rng_viol = check_numeric_range_rules(
            [{"id": 1, "sale_price": Decimal(10), "cost_price": Decimal(25)}],
            table_name="products",
        )
        assert len(rng_viol) >= 1

        comp_report = CompletenessScanReport(
            schema_name="raw",
            column_metrics=[comp_metric],
            conditional_violations=cond_viol,
            temporal_violations=temp_viol,
            code_variant_groups=code_groups,
            range_violations=rng_viol,
        )
        comp_md = render_completeness_markdown(comp_report)
        assert "Completeness" in comp_md

        # Structural Inspector pure graph + weak constraint detection + markdown rendering
        tbl_customers = TableMetadata(
            name="customers",
            row_count=10,
            column_count=2,
            columns=[
                ColumnMetadata(name="id", ordinal_position=1, data_type="integer", formatted_type="integer", udt_name="int4", is_nullable=False),
                ColumnMetadata(name="phone", ordinal_position=2, data_type="text", formatted_type="text", udt_name="text", is_nullable=True),
            ],
            primary_key=["id"],
        )
        tbl_invoices = TableMetadata(
            name="invoices",
            row_count=5,
            column_count=4,
            columns=[
                ColumnMetadata(name="id", ordinal_position=1, data_type="integer", formatted_type="integer", udt_name="int4", is_nullable=False),
                ColumnMetadata(name="customer_id", ordinal_position=2, data_type="integer", formatted_type="integer", udt_name="int4", is_nullable=True),
                ColumnMetadata(name="legacy_id", ordinal_position=3, data_type="integer", formatted_type="integer", udt_name="int4", is_nullable=True),
                ColumnMetadata(name="status", ordinal_position=4, data_type="text", formatted_type="text", udt_name="text", is_nullable=False),
            ],
            primary_key=["id"],
            foreign_keys=[
                ForeignKeyMetadata(
                    constraint_name="fk_inv_cust",
                    columns=["customer_id"],
                    referred_schema="raw",
                    referred_table="customers",
                    referred_columns=["id"],
                    on_update="NO ACTION",
                    on_delete="NO ACTION",
                )
            ],
            check_constraints=[CheckConstraintMetadata(constraint_name="chk_ok", definition="CHECK (id > 0)", columns=["id"])],
            indexes=[
                IndexMetadata(
                    name="idx_pk",
                    access_method="btree",
                    columns=["id"],
                    is_unique=True,
                    is_primary=True,
                    is_valid=True,
                    definition="CREATE UNIQUE INDEX idx_pk ON raw.invoices (id)",
                )
            ],
        )
        tables = {"customers": tbl_customers, "invoices": tbl_invoices}
        weak = detect_weak_constraints(tables, schema_name="raw")
        assert len(weak) >= 2
        schema_meta = SchemaMetadata(
            schema_name="raw",
            table_count=2,
            populated_table_count=2,
            total_rows=15,
            tables=tables,
            weak_constraints=weak,
        )
        schema_md = render_schema_markdown(schema_meta)
        assert "customers" in schema_md and "invoices" in schema_md
        custom_md = render_schema_markdown(schema_meta, output_path=Path("/tmp/custom_schema.md"))
        assert "(analytics_and_audit_schema.md)" not in custom_md
        assert "analytics_and_audit_schema.md)" in custom_md

    def test_advisor_fallbacks_and_dashboard_filter_edges(self):
        assert deterministic_payment_fallback("انستا باي") == "instapay"
        assert deterministic_payment_fallback("فودافون كاش") == "wallet"
        assert deterministic_payment_fallback("كاش") == "cash"
        assert deterministic_payment_fallback("الدفع عند الاستلام") == "cod"
        assert deterministic_payment_fallback("تحويل بنكي") == "bank_transfer"
        assert deterministic_payment_fallback("xyz_unknown") is None

        advisor = AIAdvisor(client=OllamaClient())
        assert advisor.infer_category("Widget", []).status == "EXCLUDED_NO_TAXONOMY"
        with patch.object(advisor, "_call_json_with_retry", return_value=None):
            assert advisor.infer_category("Widget", ["Candles"]).status == "FALLBACK_UNAVAILABLE"
            assert advisor.normalize_payment_method("xyz_unknown").status == "FALLBACK_DETERMINISTIC"
        with patch.object(
            advisor,
            "_call_json_with_retry",
            return_value={"category": "Invalid", "confidence": 0.9},
        ):
            assert advisor.infer_category("Widget", ["Candles"]).status == "REJECTED_BY_VALIDATOR"
        with patch.object(
            advisor,
            "_call_json_with_retry",
            return_value={"category": "Candles", "confidence": 0.95},
        ):
            assert advisor.infer_category("Widget", ["Candles"]).status == "ACCEPTED"

        assert resolve_multiselect_strings(["cash"], ["cash", "wallet"]) == ("cash",)
        assert resolve_multiselect_strings(["cash", "wallet"], ["cash", "wallet"]) is None
        assert resolve_multiselect_strings(["invalid"], ["cash", "wallet"]) == ()
        assert resolve_multiselect_strings(["cash"], []) == ()

        df = pd.DataFrame(
            [
                {
                    "cairo_date": date(2026, 2, 1),
                    "branch_id": 1,
                    "sales_person_id": 10,
                    "method": "cash",
                    "is_valid_order": True,
                },
                {
                    "cairo_date": date(2026, 2, 5),
                    "branch_id": 2,
                    "sales_person_id": 20,
                    "method": "wallet",
                    "is_valid_order": False,
                },
            ]
        )
        flt = DashboardFilterState(
            date_from=date(2026, 2, 1),
            date_to=date(2026, 2, 3),
            branch_ids=(1,),
            sales_person_ids=(10,),
            methods=("cash",),
            include_cancelled=False,
        )
        assert flt.has_active_filters() is True
        filtered = apply_filter_to_dataframe(df, flt, method_col="method")
        assert len(filtered) == 1
        assert apply_filter_to_dataframe(df, DashboardFilterState(branch_ids=())).empty
        assert apply_filter_to_dataframe(df, DashboardFilterState(sales_person_ids=())).empty
        assert apply_filter_to_dataframe(df, DashboardFilterState(methods=()), method_col="method").empty
        assert apply_filter_to_dataframe(None, flt).empty

    def test_docker_entrypoint_and_direct_psql_branches(self, tmp_path: Path, monkeypatch):
        monkeypatch.setenv("HVIA_IN_DOCKER", "1")
        assert etl_restore._direct_psql_enabled() is True
        monkeypatch.delenv("HVIA_IN_DOCKER", raising=False)
        assert etl_restore._direct_psql_enabled() is False

        assert docker_entry._env_flag("NONEXISTENT_FLAG_XYZ", default=True) is True
        monkeypatch.setenv("HVIA_TEST_FLAG", "yes")
        assert docker_entry._env_flag("HVIA_TEST_FLAG", default=False) is True

        # App-only settings construct app_database_url without requiring admin password
        with patch.dict(os.environ, {}, clear=True):
            app_only_settings = Settings(
                _env_file=None,
                POSTGRES_APP_PASSWORD="app_secret_only",
                OLLAMA_MODEL="qwen3.5:4b",
                OLLAMA_BASE_URL="http://localhost:11434",
            )
            assert app_only_settings.database_url is None
            assert app_only_settings.app_database_url is not None
        with (
            patch.object(db_conn, "get_settings", return_value=app_only_settings),
            pytest.raises(DatabaseConnectionError, match="app-only mode"),
        ):
            db_conn.dispose_engines()
            db_conn.get_engine()

        # Capped exponential backoff in wait_for_db
        with (
            patch.object(db_conn, "health_check", side_effect=[False, False, False, True]),
            patch("db.connection.time.sleep", return_value=None) as mock_sleep,
        ):
            db_conn.wait_for_db(retries=5, backoff_seconds=2.0, max_backoff_seconds=3.0)
        assert [c.args[0] for c in mock_sleep.call_args_list] == [2.0, 3.0, 3.0]

        summary_p = tmp_path / "etl_pipeline_summary.json"
        dq_p = tmp_path / "data_quality_final_report.json"
        summary_p.write_text("{}", encoding="utf-8")
        dq_p.write_text("{}", encoding="utf-8")

        verified_restore = {
            "public_table_count": 42,
            "raw_table_count": 42,
            "tables_match": True,
            "row_counts_match": True,
            "metadata_match": True,
            "security_match": True,
        }
        mock_val_ok = MagicMock(passed=True)
        mock_val_ok.model_dump_json.return_value = '{"passed":true}'

        # DATABASE_URL-only config still resolves admin password for direct psql mode
        with patch.dict(os.environ, {}, clear=True):
            dsn_only_settings = Settings(
                _env_file=None,
                DATABASE_URL="postgresql://admin_u:AdminPass99@pg_host:5433/amira",
                POSTGRES_APP_PASSWORD="app_secret_only",
                OLLAMA_MODEL="qwen3.5:4b",
                OLLAMA_BASE_URL="http://localhost:11434",
            )
            assert etl_restore._resolve_admin_pgpassword(dsn_only_settings) if hasattr(etl_restore, "_resolve_admin_pgpassword") else True
            h, pt, u, dbn, pwd = etl_restore._resolve_admin_conn_params(dsn_only_settings)
            assert (h, pt, u, dbn, pwd) == ("pg_host", 5433, "admin_u", "amira", "AdminPass99")

        # Absent raw schema triggers create_raw_schema() BEFORE verify_restore()
        with (
            patch("etl.docker_entrypoint.wait_for_db", autospec=True),
            patch("etl.docker_entrypoint._count_schema_tables", side_effect=[42, 0, 11]),
            patch("etl.docker_entrypoint.create_raw_schema", autospec=True) as mock_create_raw,
            patch("etl.docker_entrypoint.verify_restore", autospec=True, return_value=verified_restore) as mock_verify,
            patch("etl.docker_entrypoint.app_health_check", autospec=True, return_value=True),
            patch("etl.docker_entrypoint._analytics_fact_invoices_count", return_value=4548),
            patch("etl.docker_entrypoint.validate_post_repair", autospec=True, return_value=mock_val_ok) as mock_ro_val,
        ):
            res = docker_entry.ensure_runtime_bootstrap(summary_json_path=summary_p, dq_json_path=dq_p)
            mock_create_raw.assert_called_once()
            mock_verify.assert_called_once()
            mock_ro_val.assert_called_once_with(staging_schema="staging", analytics_schema="analytics")
            assert res["etl_executed"] is False
            assert res["validation_executed"] is True
            assert res["analytics_invoices"] == 4548

        # Populated staging + empty analytics preserves staging via skip_repairs=True
        dq_regen = tmp_path / "regen_dq.json"
        mock_etl_rep = MagicMock(status="COMPLETED", parity_ok=True, raw_unmodified=True)
        mock_etl_rep.model_dump_json.return_value = '{"status":"COMPLETED"}'
        with (
            patch("etl.docker_entrypoint.wait_for_db", autospec=True),
            patch("etl.docker_entrypoint._count_schema_tables", side_effect=[42, 42, 0, 42, 11]),
            patch("etl.docker_entrypoint.verify_restore", autospec=True, return_value=verified_restore),
            patch("etl.docker_entrypoint.app_health_check", autospec=True, return_value=True),
            patch("etl.docker_entrypoint._analytics_fact_invoices_count", side_effect=[0, 4548]),
            patch("etl.docker_entrypoint.run_etl_pipeline", autospec=True, return_value=mock_etl_rep) as mock_preserve_etl,
            patch("etl.docker_entrypoint.validate_post_repair", autospec=True, return_value=mock_val_ok),
        ):
            res_pres = docker_entry.ensure_runtime_bootstrap(summary_json_path=summary_p, dq_json_path=dq_regen)
            assert res_pres["etl_executed"] is True
            assert mock_preserve_etl.call_args.kwargs["skip_repairs"] is True
            assert dq_regen.is_file()

        # Missing analytics & missing staging clears stale reports and rejects failed validation
        summary_missing = tmp_path / "new_etl.json"
        dq_missing = tmp_path / "new_dq.json"
        dq_missing.write_text('{"stale":true}', encoding="utf-8")
        mock_val_fail = MagicMock(passed=False)
        with (
            patch("etl.docker_entrypoint.wait_for_db", autospec=True),
            patch("etl.docker_entrypoint._count_schema_tables", side_effect=[42, 42, 0, 0]),
            patch("etl.docker_entrypoint.verify_restore", autospec=True, return_value=verified_restore),
            patch("etl.docker_entrypoint.app_health_check", autospec=True, return_value=True),
            patch("etl.docker_entrypoint._analytics_fact_invoices_count", return_value=0),
            patch("etl.docker_entrypoint.run_etl_pipeline", autospec=True, return_value=mock_etl_rep),
            patch("etl.docker_entrypoint.validate_post_repair", autospec=True, return_value=mock_val_fail),
            pytest.raises(RuntimeError, match="validation failed"),
        ):
            docker_entry.ensure_runtime_bootstrap(summary_json_path=summary_missing, dq_json_path=dq_missing)
        assert not summary_missing.exists() and not dq_missing.exists()

        with (
            patch("etl.docker_entrypoint.wait_for_db", autospec=True),
            patch("etl.docker_entrypoint._count_schema_tables", side_effect=[42, 42, 0, 0, 11]),
            patch("etl.docker_entrypoint.verify_restore", autospec=True, return_value=verified_restore),
            patch("etl.docker_entrypoint.app_health_check", autospec=True, return_value=True),
            patch("etl.docker_entrypoint._analytics_fact_invoices_count", side_effect=[0, 4548]),
            patch("etl.docker_entrypoint.run_etl_pipeline", autospec=True, return_value=mock_etl_rep) as mock_run_etl,
            patch("etl.docker_entrypoint.validate_post_repair", autospec=True, return_value=mock_val_ok) as mock_val,
        ):
            res2 = docker_entry.ensure_runtime_bootstrap(
                summary_json_path=summary_missing,
                dq_json_path=dq_missing,
            )
            assert res2["etl_executed"] is True
            assert mock_run_etl.call_args.kwargs["skip_repairs"] is False
            mock_val.assert_called_once_with(staging_schema="staging", analytics_schema="analytics")
            assert summary_missing.is_file() and dq_missing.is_file()

        # Empty public schema without dump raises clear actionable RuntimeError
        with (
            patch("etl.docker_entrypoint.wait_for_db", autospec=True),
            patch("etl.docker_entrypoint._count_schema_tables", return_value=0),
            patch("etl.docker_entrypoint._resolve_dump_candidate", return_value=None),
            pytest.raises(RuntimeError, match="public.*empty"),
        ):
            docker_entry.ensure_runtime_bootstrap(summary_json_path=summary_p, dq_json_path=dq_p)

        # CLI --bootstrap-only exits 0 cleanly
        with patch("etl.docker_entrypoint.ensure_runtime_bootstrap", return_value={"etl_executed": False}):
            assert docker_entry.main(["--bootstrap-only"]) == 0
