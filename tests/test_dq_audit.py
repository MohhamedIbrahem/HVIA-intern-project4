# tests/test_dq_audit.py
"""
Tests for P2-T05: Cross-Table Referential, Financial, Completeness & Outlier Audit.

Covers:
- **Referential:** Invoice arithmetic (all 6 equations), rounding tolerance, cancelled
  order invariants, FK orphan detection (mocked), error isolation, export path validation,
  CLI schema-invalid exit code.
- **Completeness:** Column classification (`mandatory`/`conditional`/`optional`), conditional
  null rules, temporal bounds (inverted/future), code variant detection, numeric range rules.
- **Outliers:** IQR + Z-score detection on injected spikes, constant column safety (zero IQR,
  zero std → no ZeroDivisionError), empty/single-row inputs.
- **Integration:** Live `raw` schema scan, savepoint DDL isolation, CLI `-W error::RuntimeWarning`.
"""

from __future__ import annotations

import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from sqlalchemy import text

import data_quality.rules as rules_pkg
from data_quality.rules.completeness import (
    CompletenessScanReport,
    ConditionalNullRule,
    NumericRangeRule,
    check_conditional_nulls,
    check_numeric_range_rules,
    check_temporal_bounds,
    classify_column_completeness,
    detect_code_variants,
    export_completeness_artifacts,
    render_completeness_markdown,
    scan_schema_completeness,
)
from data_quality.rules.completeness import (
    main as completeness_main,
)
from data_quality.rules.outliers import (
    OutlierScanReport,
    detect_numeric_outliers,
    export_outliers_artifacts,
    render_outliers_markdown,
    scan_schema_outliers,
)
from data_quality.rules.outliers import (
    main as outliers_main,
)
from data_quality.rules.referential import (
    ReferentialScanReport,
    _scan_fk_orphans_for_table,
    audit_cancelled_invoices,
    audit_invoice_arithmetic,
    export_referential_artifacts,
    render_referential_markdown,
    scan_schema_referential,
)
from data_quality.rules.referential import (
    main as referential_main,
)
from db.inspector import (
    ColumnMetadata,
    ForeignKeyMetadata,
    SchemaMetadata,
    TableMetadata,
)
from db.models import Branch


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _col(
    name: str,
    *,
    pos: int = 1,
    data_type: str = "integer",
    is_nullable: bool = False,
) -> ColumnMetadata:
    udt = {
        "integer": "int4",
        "bigint": "int8",
        "character varying": "varchar",
        "text": "text",
        "numeric": "numeric",
        "timestamp with time zone": "timestamptz",
    }.get(data_type, data_type)
    return ColumnMetadata(
        name=name,
        ordinal_position=pos,
        data_type=data_type,
        formatted_type=data_type,
        udt_name=udt,
        is_nullable=is_nullable,
    )


# ---------------------------------------------------------------------------
# Unit Tests — Referential
# ---------------------------------------------------------------------------
class TestReferentialUnit:
    """Pure in-memory arithmetic, cancelled-order, and FK audit tests."""

    # ---- Invoice Arithmetic (6 equations) ----

    def test_line_total_mismatch_triggers_correct_variance(self):
        """LINE_TOTAL_MISMATCH fires when quantity*unit_sale_price ≠ line_total."""
        items = [
            {"id": 1, "invoice_id": 10, "quantity": 3, "unit_sale_price": 100.00, "line_total": 350.00},
        ]
        inv = [{"id": 10, "subtotal": 350, "total": 350, "paid_amount": 0, "remaining_amount": 350}]
        result = audit_invoice_arithmetic(inv, items)
        codes = {d.check_code for d in result}
        assert "LINE_TOTAL_MISMATCH" in codes
        lt = next(d for d in result if d.check_code == "LINE_TOTAL_MISMATCH")
        assert lt.expected_value == pytest.approx(300.0, abs=0.01)
        assert lt.actual_value == pytest.approx(350.0, abs=0.01)
        assert abs(lt.variance) == pytest.approx(50.0, abs=0.01)
        assert lt.invoice_id == 10
        assert lt.invoice_item_id == 1

    def test_subtotal_mismatch(self):
        """SUBTOTAL_MISMATCH when invoice subtotal ≠ SUM(line_total)."""
        items = [
            {"id": 1, "invoice_id": 10, "quantity": 2, "unit_sale_price": 50.0, "line_total": 100.0},
            {"id": 2, "invoice_id": 10, "quantity": 1, "unit_sale_price": 50.0, "line_total": 50.0},
        ]
        inv = [{"id": 10, "subtotal": 200.0, "total": 200.0, "paid_amount": 0, "remaining_amount": 200}]
        result = audit_invoice_arithmetic(inv, items)
        codes = {d.check_code for d in result}
        assert "SUBTOTAL_MISMATCH" in codes
        d = next(d for d in result if d.check_code == "SUBTOTAL_MISMATCH")
        assert d.expected_value == pytest.approx(150.0, abs=0.01)
        assert d.actual_value == pytest.approx(200.0, abs=0.01)

    def test_total_mismatch(self):
        """TOTAL_MISMATCH when total ≠ subtotal - discount + shipping."""
        inv = [{
            "id": 10, "subtotal": 100.0, "discount_amount": 10.0, "shipping_price": 20.0,
            "total": 999.0, "paid_amount": 0, "remaining_amount": 999,
        }]
        result = audit_invoice_arithmetic(inv)
        codes = {d.check_code for d in result}
        assert "TOTAL_MISMATCH" in codes
        d = next(d for d in result if d.check_code == "TOTAL_MISMATCH")
        # expected = 100 - 10 + 20 = 110
        assert d.expected_value == pytest.approx(110.0, abs=0.01)

    def test_paid_amount_mismatch(self):
        """PAID_AMOUNT_MISMATCH when paid_amount ≠ SUM(payments.amount)."""
        inv = [{
            "id": 10, "subtotal": 100.0, "total": 100.0,
            "paid_amount": 999.0, "remaining_amount": -899,
        }]
        pays = [{"invoice_id": 10, "amount": 50.0}, {"invoice_id": 10, "amount": 30.0}]
        result = audit_invoice_arithmetic(inv, payments=pays)
        codes = {d.check_code for d in result}
        assert "PAID_AMOUNT_MISMATCH" in codes
        d = next(d for d in result if d.check_code == "PAID_AMOUNT_MISMATCH")
        assert d.expected_value == pytest.approx(80.0, abs=0.01)

    def test_remaining_amount_mismatch(self):
        """REMAINING_AMOUNT_MISMATCH when remaining ≠ total - paid_amount."""
        inv = [{
            "id": 10, "subtotal": 100.0, "total": 100.0,
            "paid_amount": 40.0, "remaining_amount": 100.0,
        }]
        result = audit_invoice_arithmetic(inv)
        codes = {d.check_code for d in result}
        assert "REMAINING_AMOUNT_MISMATCH" in codes
        d = next(d for d in result if d.check_code == "REMAINING_AMOUNT_MISMATCH")
        assert d.expected_value == pytest.approx(60.0, abs=0.01)

    def test_payment_status_inconsistent_paid_with_remaining(self):
        """PAYMENT_STATUS_INCONSISTENT when marked PAID but remaining > 0."""
        inv = [{
            "id": 10, "subtotal": 100, "total": 100, "paid_amount": 70,
            "remaining_amount": 30, "payment_status": "PAID",
        }]
        result = audit_invoice_arithmetic(inv)
        codes = {d.check_code for d in result}
        assert "PAYMENT_STATUS_INCONSISTENT" in codes

    def test_rounding_within_tolerance_no_false_positive(self):
        """Rounding difference 0.005 ≤ 0.01 tolerance → no false positive."""
        inv = [{"id": 10, "subtotal": 100.005, "total": 100.005, "paid_amount": 0, "remaining_amount": 100.005}]
        items = [{"id": 1, "invoice_id": 10, "quantity": 1, "unit_sale_price": 100.0, "line_total": 100.0}]
        result = audit_invoice_arithmetic(inv, items, tolerance=0.01)
        sub = [d for d in result if d.check_code == "SUBTOTAL_MISMATCH"]
        assert len(sub) == 0, "0.005 diff should be within 0.01 tolerance"

    def test_clean_invoice_produces_zero_discrepancies(self):
        """Perfectly balanced invoice/items/payments → 0 discrepancies."""
        items = [
            {"id": 1, "invoice_id": 1, "quantity": 2, "unit_sale_price": 50.0, "line_total": 100.0},
            {"id": 2, "invoice_id": 1, "quantity": 1, "unit_sale_price": 50.0, "line_total": 50.0},
        ]
        inv = [{
            "id": 1, "subtotal": 150.0, "discount_amount": 10.0, "shipping_price": 5.0,
            "total": 145.0, "paid_amount": 145.0, "remaining_amount": 0.0,
            "payment_status": "PAID",
        }]
        pays = [{"invoice_id": 1, "amount": 100.0}, {"invoice_id": 1, "amount": 45.0}]
        result = audit_invoice_arithmetic(inv, items, pays)
        assert len(result) == 0

    # ---- Cancelled Order Invariants ----

    def test_cancelled_missing_all_fields(self):
        """CANCELLED with cancelled_at/cancelled_by_id/cancel_reason all NULL."""
        inv = [{
            "id": 1, "status": "CANCELLED",
            "cancelled_at": None, "cancelled_by_id": None, "cancel_reason": None,
            "paid_amount": 0,
        }]
        findings = audit_cancelled_invoices(inv)
        codes = {f.issue_code for f in findings}
        assert "CANCELLED_MISSING_TIMESTAMP" in codes
        assert "CANCELLED_MISSING_ACTOR" in codes
        assert "CANCELLED_MISSING_REASON" in codes

    def test_cancelled_with_positive_payment(self):
        """CANCELLED with paid_amount > 0 triggers CANCELLED_WITH_POSITIVE_PAYMENT."""
        inv = [{
            "id": 5, "status": "CANCELLED",
            "cancelled_at": "2024-01-01", "cancelled_by_id": 99, "cancel_reason": "returned",
            "paid_amount": 500.0,
        }]
        findings = audit_cancelled_invoices(inv)
        codes = {f.issue_code for f in findings}
        assert "CANCELLED_WITH_POSITIVE_PAYMENT" in codes
        f = next(f for f in findings if f.issue_code == "CANCELLED_WITH_POSITIVE_PAYMENT")
        assert f.severity == "HIGH"

    def test_non_cancelled_with_cancellation_metadata(self):
        """Non-CANCELLED invoice with cancelled_at populated → CANCELLED_FLAG_ON_NON_CANCELLED."""
        inv = [{
            "id": 10, "status": "DELIVERED",
            "cancelled_at": "2024-01-01", "cancelled_by_id": None, "cancel_reason": None,
            "paid_amount": 0,
        }]
        findings = audit_cancelled_invoices(inv)
        assert any(f.issue_code == "CANCELLED_FLAG_ON_NON_CANCELLED" for f in findings)

    def test_clean_cancelled_no_findings(self):
        """Properly cancelled invoice with all fields → 0 findings."""
        inv = [{
            "id": 1, "status": "CANCELLED",
            "cancelled_at": "2024-06-01T10:00:00+00:00",
            "cancelled_by_id": 42,
            "cancel_reason": "Customer request",
            "paid_amount": 0.0,
        }]
        findings = audit_cancelled_invoices(inv)
        assert len(findings) == 0

    # ---- Export Paths & Schema Validation ----

    def test_export_same_path_raises_value_error(self, tmp_path: Path):
        """Exporting JSON and Markdown to the same path raises ValueError."""
        report = ReferentialScanReport(schema_name="test")
        same_path = tmp_path / "out.json"
        with pytest.raises(ValueError, match="must resolve to distinct files"):
            export_referential_artifacts(report, json_path=same_path, markdown_path=same_path)

    def test_invalid_schema_returns_empty_report(self):
        """Invalid schema → empty report (no DB hit), exit-code 2 semantics."""
        rep = scan_schema_referential(schema="bad;schema")
        assert rep.schema_name == "bad;schema"
        assert len(rep.orphan_findings) == 0
        assert rep.arithmetic_probe_clean is True

    # ---- Render Markdown ----

    def test_render_referential_markdown_produces_header(self):
        """Markdown rendering produces the report header and overview."""
        report = ReferentialScanReport(schema_name="raw")
        md = render_referential_markdown(report)
        assert "# Referential" in md
        assert "raw" in md

    def test_lazy_package_exports(self):
        """Lazy package exports resolve identically across P2-T05 rule modules."""
        assert rules_pkg.scan_schema_referential is scan_schema_referential
        assert rules_pkg.scan_schema_completeness is scan_schema_completeness
        assert rules_pkg.scan_schema_outliers is scan_schema_outliers

    def test_fk_orphan_detection_mocked(self):
        """Mocked LEFT JOIN orphan rows are mapped to structured ReferentialOrphanFinding."""
        parent_tbl = TableMetadata(
            name="customers",
            row_count=5,
            column_count=1,
            is_empty=False,
            columns=[_col("id", pos=1)],
            primary_key=["id"],
        )
        child_tbl = TableMetadata(
            name="invoices",
            row_count=3,
            column_count=2,
            is_empty=False,
            columns=[_col("id", pos=1), _col("customer_id", pos=2)],
            primary_key=["id"],
            foreign_keys=[
                ForeignKeyMetadata(
                    constraint_name="fk_invoices_customer",
                    columns=["customer_id"],
                    referred_schema="staging",
                    referred_table="customers",
                    referred_columns=["id"],
                    on_update="NO ACTION",
                    on_delete="NO ACTION",
                )
            ],
        )
        meta = SchemaMetadata(
            schema_name="staging",
            table_count=2,
            populated_table_count=2,
            empty_table_count=0,
            total_rows=8,
            tables={"customers": parent_tbl, "invoices": child_tbl},
        )
        mock_exec = MagicMock()
        mock_exec.execute.return_value.mappings.return_value.all.return_value = [
            {"pk_id": 77, "fk_0": 999},
        ]

        findings = _scan_fk_orphans_for_table(mock_exec, "staging", child_tbl, meta)
        assert len(findings) == 1
        assert findings[0].child_table == "invoices"
        assert findings[0].parent_table == "customers"
        assert findings[0].child_record_id == 77
        assert findings[0].orphan_value == 999
        assert findings[0].severity == "HIGH"

    def test_referential_error_isolation_keeps_surviving_checks(self):
        """One failing orphan table probe is isolated in `errors` while remaining checks run."""
        bad_fk = ForeignKeyMetadata(
            constraint_name="fk_bad",
            columns=["cust_id"],
            referred_schema="staging",
            referred_table="customers",
            referred_columns=["id"],
            on_update="NO ACTION",
            on_delete="NO ACTION",
        )
        customers_tbl = TableMetadata(
            name="customers",
            row_count=1,
            column_count=1,
            is_empty=False,
            columns=[_col("id", pos=1)],
            primary_key=["id"],
        )
        broken_tbl = TableMetadata(
            name="broken_child",
            row_count=1,
            column_count=2,
            is_empty=False,
            columns=[_col("id", pos=1), _col("cust_id", pos=2)],
            primary_key=["id"],
            foreign_keys=[bad_fk],
        )
        expenses_tbl = TableMetadata(
            name="expenses",
            row_count=1,
            column_count=2,
            is_empty=False,
            columns=[_col("id", pos=1), _col("amount", pos=2, data_type="numeric")],
            primary_key=["id"],
        )
        meta = SchemaMetadata(
            schema_name="staging",
            table_count=3,
            populated_table_count=3,
            empty_table_count=0,
            total_rows=3,
            tables={"customers": customers_tbl, "broken_child": broken_tbl, "expenses": expenses_tbl},
        )

        mock_session = MagicMock()

        def _fake_execute(stmt):
            sql_text = str(stmt)
            res = MagicMock()
            if "broken_child" in sql_text:
                raise RuntimeError("broken relation")
            if 'FROM "staging"."expenses"' in sql_text:
                res.mappings.return_value.all.return_value = [{"id": 12, "amt": -25.0}]
                return res
            res.mappings.return_value.all.return_value = []
            return res

        mock_session.execute.side_effect = _fake_execute
        report = scan_schema_referential(session=mock_session, schema="staging", schema_metadata=meta)
        assert any(e.startswith("orphans.broken_child:") for e in report.errors)
        assert len(report.treasury_amount_anomalies) == 1
        assert report.treasury_amount_anomalies[0].table_name == "expenses"
        assert report.treasury_amount_anomalies[0].issue_code == "NEGATIVE_AMOUNT"

    def test_cli_bad_schema_returns_exit_2_without_writing_files(self, tmp_path: Path):
        """All three CLIs reject bad schema names with exit code 2 and write no artifacts."""
        j = tmp_path / "bad.json"
        m = tmp_path / "bad.md"
        args = ["--schema", "bad;schema", "--json-out", str(j), "--md-out", str(m)]
        assert referential_main(args) == 2
        assert completeness_main(args) == 2
        assert outliers_main(args) == 2
        assert not j.exists()
        assert not m.exists()


# ---------------------------------------------------------------------------
# Unit Tests — Completeness
# ---------------------------------------------------------------------------
class TestCompletenessUnit:
    """Pure in-memory completeness, conditional null, temporal, variant, and range tests."""

    # ---- Column Classification ----

    def test_mandatory_non_nullable_ok(self):
        """Non-nullable column with 0 nulls → mandatory OK."""
        m = classify_column_completeness(
            "invoices", "total", is_nullable=False, row_count=100, null_count=0,
        )
        assert m.requirement_level == "mandatory"
        assert m.status == "OK"

    def test_mandatory_violation_with_nulls(self):
        """Non-nullable column with nulls → mandatory VIOLATION."""
        m = classify_column_completeness(
            "invoices", "total", is_nullable=False, row_count=100, null_count=5,
        )
        assert m.requirement_level == "mandatory"
        assert m.status == "VIOLATION"
        assert m.null_count == 5

    def test_optional_nullable_column(self):
        """Nullable column not in mandatory/conditional sets → optional OK."""
        m = classify_column_completeness(
            "invoices", "notes", is_nullable=True, row_count=100, null_count=50,
        )
        assert m.requirement_level == "optional"
        assert m.status == "OK"

    # ---- Conditional Null Rules ----

    def test_conditional_null_violated_when_status_cancelled(self):
        """When status=CANCELLED but cancelled_at is NULL → violation."""
        rule = ConditionalNullRule(
            column_name="cancelled_at",
            rule_name="cancelled_at required when CANCELLED",
            sql_condition="status = 'CANCELLED'",
            predicate=lambda r: str(r.get("status", "")).upper() == "CANCELLED",
        )
        records = [
            {"id": 1, "status": "CANCELLED", "cancelled_at": None},
            {"id": 2, "status": "CANCELLED", "cancelled_at": "2024-01-01"},
            {"id": 3, "status": "DELIVERED", "cancelled_at": None},
        ]
        viols = check_conditional_nulls(records, table_name="invoices", rules=[rule])
        assert len(viols) == 1
        assert viols[0].record_id == 1
        assert viols[0].column_name == "cancelled_at"

    def test_conditional_null_ok_when_condition_not_met(self):
        """Non-matching predicate rows → 0 violations."""
        rule = ConditionalNullRule(
            column_name="cancelled_at",
            rule_name="test",
            sql_condition="status = 'CANCELLED'",
            predicate=lambda r: str(r.get("status", "")).upper() == "CANCELLED",
        )
        records = [{"id": 1, "status": "DELIVERED", "cancelled_at": None}]
        viols = check_conditional_nulls(records, table_name="invoices", rules=[rule])
        assert len(viols) == 0

    # ---- Temporal Bounds ----

    def test_updated_at_before_created_at_flagged(self):
        """updated_at < created_at → temporal violation."""
        now = datetime(2025, 6, 1, tzinfo=UTC)
        records = [{
            "id": 1,
            "created_at": datetime(2025, 3, 1, tzinfo=UTC),
            "updated_at": datetime(2025, 1, 1, tzinfo=UTC),
        }]
        viols = check_temporal_bounds(records, table_name="customers", now=now)
        assert any(v.issue_code == "UPDATED_BEFORE_CREATED" for v in viols)

    def test_future_timestamp_flagged(self):
        """Timestamp far in the future → temporal violation."""
        now = datetime(2025, 6, 1, tzinfo=UTC)
        records = [{
            "id": 1,
            "created_at": datetime(2030, 1, 1, tzinfo=UTC),
            "updated_at": datetime(2030, 1, 2, tzinfo=UTC),
        }]
        viols = check_temporal_bounds(records, table_name="customers", now=now)
        assert any(v.issue_code == "FUTURE_TIMESTAMP" for v in viols)

    def test_temporal_clean_records_no_violations(self):
        """Normal timestamps → 0 violations."""
        now = datetime(2025, 6, 1, tzinfo=UTC)
        records = [{
            "id": 1,
            "created_at": datetime(2024, 1, 1, tzinfo=UTC),
            "updated_at": datetime(2024, 6, 1, tzinfo=UTC),
        }]
        viols = check_temporal_bounds(records, table_name="customers", now=now)
        assert len(viols) == 0

    # ---- Numeric Range Rules ----

    def test_negative_cost_price_flagged(self):
        """cost_price < 0 → range violation."""
        rule = NumericRangeRule(
            column_name="cost_price",
            rule_name="cost_price >= 0",
            issue_code="NEGATIVE_COST_PRICE",
            kind="ge_zero",
        )
        records = [{"id": 1, "cost_price": -10.0}, {"id": 2, "cost_price": 50.0}]
        viols = check_numeric_range_rules(records, table_name="products", rules=[rule])
        assert len(viols) == 1
        assert viols[0].record_id == 1
        assert viols[0].issue_code == "NEGATIVE_COST_PRICE"

    def test_sale_below_cost_flagged(self):
        """sale_price < cost_price → gte_col violation."""
        rule = NumericRangeRule(
            column_name="sale_price",
            rule_name="sale_price >= cost_price",
            issue_code="SALE_BELOW_COST",
            kind="gte_col",
            compare_column="cost_price",
        )
        records = [{"id": 1, "sale_price": 30.0, "cost_price": 50.0}]
        viols = check_numeric_range_rules(records, table_name="products", rules=[rule])
        assert len(viols) == 1
        assert viols[0].issue_code == "SALE_BELOW_COST"

    def test_zero_quantity_flagged(self):
        """quantity == 0 when rule is gt_zero → violation."""
        rule = NumericRangeRule(
            column_name="quantity",
            rule_name="quantity > 0",
            issue_code="NON_POSITIVE_QUANTITY",
            kind="gt_zero",
        )
        records = [{"id": 1, "quantity": 0}, {"id": 2, "quantity": 5}]
        viols = check_numeric_range_rules(records, table_name="invoice_items", rules=[rule])
        assert len(viols) == 1
        assert viols[0].record_id == 1

    # ---- Code Variant Detection ----

    def test_detect_code_variants_mixed_case(self):
        """Mixed case and bilingual tokens ('Cash', 'cash', 'كاش') group into 1 canonical variant."""
        records = [
            {"id": 1, "method": "Cash"},
            {"id": 2, "method": "cash"},
            {"id": 3, "method": "CASH"},
            {"id": 4, "method": "كاش"},
        ]
        groups = detect_code_variants(records, table_name="payments", column_name="method")
        assert len(groups) == 1
        assert groups[0].table_name == "payments"
        assert groups[0].column_name == "method"
        assert groups[0].canonical_group == "cash"
        assert groups[0].variant_count == 4
        assert groups[0].total_rows == 4

    # ---- Schema Validation ----

    def test_invalid_schema_returns_empty_completeness_report(self):
        rep = scan_schema_completeness(schema="bad;schema")
        assert rep.schema_name == "bad;schema"
        assert rep.tables_audited == 0

    # ---- Export Paths ----

    def test_completeness_export_same_path_raises(self, tmp_path: Path):
        """Exporting to same path raises ValueError."""
        report = CompletenessScanReport(schema_name="test")
        same = tmp_path / "out.json"
        with pytest.raises(ValueError, match="must resolve to distinct files"):
            export_completeness_artifacts(report, json_path=same, markdown_path=same)

    # ---- Render Markdown ----

    def test_render_completeness_markdown_produces_header(self):
        report = CompletenessScanReport(schema_name="raw", tables_audited=5)
        md = render_completeness_markdown(report)
        assert "# Completeness" in md
        assert "raw" in md


# ---------------------------------------------------------------------------
# Unit Tests — Outliers
# ---------------------------------------------------------------------------
class TestOutliersUnit:
    """Pure in-memory IQR + Z-score detection, constant column safety, edge cases."""

    def test_iqr_zscore_identifies_extreme_spike(self):
        """An extreme outlier (1_000_000 among normal values) is flagged by both methods."""
        records = [{"id": i, "value": 100.0 + i} for i in range(1, 51)]
        records.append({"id": 999, "value": 1_000_000.0})
        summary, findings = detect_numeric_outliers(
            records, table_name="test", column_name="value",
        )
        assert summary.sample_count == 51
        assert summary.total_flagged_count >= 1
        outlier_ids = {f.record_id for f in findings}
        assert 999 in outlier_ids
        # The extreme point should be flagged as HIGH by both methods
        big = next(f for f in findings if f.record_id == 999)
        assert big.iqr_flagged is True
        assert big.zscore_flagged is True
        assert big.direction == "HIGH"

    def test_constant_column_zero_iqr_no_crash(self):
        """All identical values → IQR=0, std=0, no ZeroDivisionError, 0 findings."""
        records = [{"id": i, "value": 42.0} for i in range(1, 21)]
        summary, findings = detect_numeric_outliers(
            records, table_name="test", column_name="value",
        )
        assert summary.zero_iqr_constant is True
        assert summary.zero_std_constant is True
        assert summary.iqr_status == "skipped_zero_iqr"
        assert summary.zscore_status == "skipped_zero_std"
        assert len(findings) == 0

    def test_empty_input_returns_zero_findings(self):
        """No records → empty summary and 0 findings, no crash."""
        summary, findings = detect_numeric_outliers(
            [], table_name="test", column_name="value",
        )
        assert summary.sample_count == 0
        assert len(findings) == 0
        assert summary.iqr_status == "insufficient_rows"

    def test_single_row_input_returns_zero_findings(self):
        """Single record → no IQR/Z-score possible, 0 findings."""
        records = [{"id": 1, "value": 99.0}]
        summary, findings = detect_numeric_outliers(
            records, table_name="test", column_name="value",
        )
        assert summary.sample_count == 1
        assert len(findings) == 0

    def test_low_outlier_flagged(self):
        """A very low value among normal data is flagged as LOW direction."""
        records = [{"id": i, "value": 100.0 + i * 10} for i in range(1, 31)]
        records.append({"id": 999, "value": -5000.0})
        _summary, findings = detect_numeric_outliers(
            records, table_name="test", column_name="value",
        )
        low = [f for f in findings if f.record_id == 999]
        assert len(low) == 1
        assert low[0].direction == "LOW"

    def test_two_records_with_same_value(self):
        """Two identical rows → constant → 0 findings."""
        records = [{"id": 1, "value": 50.0}, {"id": 2, "value": 50.0}]
        _summary, findings = detect_numeric_outliers(
            records, table_name="test", column_name="value",
        )
        assert len(findings) == 0

    # ---- Schema Validation ----

    def test_invalid_schema_returns_empty_outlier_report(self):
        rep = scan_schema_outliers(schema="bad;schema")
        assert rep.schema_name == "bad;schema"
        assert len(rep.summaries) == 0

    # ---- Export Paths ----

    def test_outliers_export_same_path_raises(self, tmp_path: Path):
        report = OutlierScanReport(schema_name="test")
        same = tmp_path / "out.json"
        with pytest.raises(ValueError, match="must resolve to distinct files"):
            export_outliers_artifacts(report, json_path=same, markdown_path=same)

    # ---- Render Markdown ----

    def test_render_outliers_markdown_produces_header(self):
        report = OutlierScanReport(schema_name="raw")
        md = render_outliers_markdown(report)
        assert "# Outlier" in md or "# Statistical" in md
        assert "raw" in md


# ---------------------------------------------------------------------------
# Integration Tests (Marked, require live PostgreSQL)
# ---------------------------------------------------------------------------
@pytest.mark.integration
class TestReferentialIntegration:
    """Live `raw` schema referential scan with savepoint isolation and CLI."""

    def test_live_referential_scan_raw(self, db_app_session):
        """Full referential scan completes on `raw` schema without crash."""
        report = scan_schema_referential(session=db_app_session, schema="raw")
        assert report.schema_name == "raw"
        assert isinstance(report.orphan_findings, list)
        assert isinstance(report.arithmetic_discrepancies, list)
        assert isinstance(report.cancelled_order_findings, list)
        assert isinstance(report.treasury_amount_anomalies, list)
        # We know from live probes: 0 arithmetic mismatches, 3 cancelled findings
        assert len(report.arithmetic_discrepancies) == 0
        assert len(report.cancelled_order_findings) >= 3

    def test_referential_export_round_trip(self, db_app_session, tmp_path: Path):
        """Scan → export JSON + MD → files exist and have content."""
        report = scan_schema_referential(session=db_app_session, schema="raw")
        j = tmp_path / "ref.json"
        m = tmp_path / "ref.md"
        export_referential_artifacts(report, json_path=j, markdown_path=m)
        assert j.exists() and j.stat().st_size > 100
        assert m.exists() and m.stat().st_size > 100

    @pytest.mark.reset_tables("staging")
    def test_postgres_savepoint_recovery_preserves_caller_tx_and_unflushed_orm(self, db_session):
        """Missing table error in savepoint preserves caller DDL and unflushed ORM state."""
        db_session.execute(text("CREATE SCHEMA IF NOT EXISTS staging"))
        db_session.execute(
            text(
                "CREATE TABLE staging.expenses "
                "(id integer PRIMARY KEY, amount numeric(12,2), method varchar(32))"
            )
        )
        db_session.execute(
            text("INSERT INTO staging.expenses (id, amount, method) VALUES (1, -50.00, 'cash')")
        )

        unflushed = Branch()
        db_session.add(unflushed)
        try:
            meta = SchemaMetadata(
                schema_name="staging",
                table_count=3,
                populated_table_count=3,
                empty_table_count=0,
                total_rows=3,
                tables={
                    "customers": TableMetadata(
                        name="customers",
                        row_count=1,
                        column_count=1,
                        is_empty=False,
                        columns=[_col("id", pos=1)],
                        primary_key=["id"],
                    ),
                    "aaa_missing_child": TableMetadata(
                        name="aaa_missing_child",
                        row_count=1,
                        column_count=2,
                        is_empty=False,
                        columns=[_col("id", pos=1), _col("customer_id", pos=2)],
                        primary_key=["id"],
                        foreign_keys=[
                            ForeignKeyMetadata(
                                constraint_name="fk_missing_cust",
                                columns=["customer_id"],
                                referred_schema="staging",
                                referred_table="customers",
                                referred_columns=["id"],
                                on_update="NO ACTION",
                                on_delete="NO ACTION",
                            )
                        ],
                    ),
                    "expenses": TableMetadata(
                        name="expenses",
                        row_count=1,
                        column_count=3,
                        is_empty=False,
                        columns=[
                            _col("id", pos=1),
                            _col("amount", pos=2, data_type="numeric"),
                            _col("method", pos=3, data_type="character varying"),
                        ],
                        primary_key=["id"],
                    ),
                },
            )

            rep = scan_schema_referential(session=db_session, schema="staging", schema_metadata=meta)
            assert any("aaa_missing_child" in err for err in rep.errors)
            assert any(
                a.table_name == "expenses" and a.amount == -50.0
                for a in rep.treasury_amount_anomalies
            )

            with db_session.no_autoflush:
                cnt = db_session.execute(
                    text("SELECT COUNT(*) FROM staging.expenses")
                ).scalar()
            assert cnt == 1
            assert len(db_session.new) == 1
        finally:
            if unflushed in db_session:
                db_session.expunge(unflushed)

    def test_cli_referential_no_runtime_warning(self, tmp_path: Path):
        """CLI `-W error::RuntimeWarning` exits cleanly with code 0."""
        j = tmp_path / "ref.json"
        m = tmp_path / "ref.md"
        result = subprocess.run(
            [
                sys.executable, "-W", "error::RuntimeWarning",
                "-m", "data_quality.rules.referential",
                "--schema", "raw",
                "--json-out", str(j),
                "--md-out", str(m),
            ],
            capture_output=True, text=True, check=False,
            cwd=str(Path(__file__).resolve().parent.parent),
            env={**__import__("os").environ, "PYTHONPATH": str(Path(__file__).resolve().parent.parent)},
        )
        assert result.returncode == 0, result.stderr
        assert j.exists()
        assert m.exists()


@pytest.mark.integration
class TestCompletenessIntegration:
    """Live `raw` schema completeness scan."""

    def test_live_completeness_scan_raw(self, db_app_session):
        """Full completeness scan completes on `raw` schema."""
        report = scan_schema_completeness(session=db_app_session, schema="raw")
        assert report.schema_name == "raw"
        assert report.tables_audited >= 20
        assert isinstance(report.column_metrics, list)
        assert isinstance(report.temporal_violations, list)
        # We know: 26 customers have updated_at < created_at
        assert len(report.temporal_violations) >= 20

    def test_completeness_export_round_trip(self, db_app_session, tmp_path: Path):
        """Scan → export JSON + MD → files exist."""
        report = scan_schema_completeness(session=db_app_session, schema="raw")
        j = tmp_path / "comp.json"
        m = tmp_path / "comp.md"
        export_completeness_artifacts(report, json_path=j, markdown_path=m)
        assert j.exists() and j.stat().st_size > 100
        assert m.exists() and m.stat().st_size > 100

    def test_cli_completeness_no_runtime_warning(self, tmp_path: Path):
        """CLI `-W error::RuntimeWarning` exits cleanly."""
        j = tmp_path / "comp.json"
        m = tmp_path / "comp.md"
        result = subprocess.run(
            [
                sys.executable, "-W", "error::RuntimeWarning",
                "-m", "data_quality.rules.completeness",
                "--schema", "raw",
                "--json-out", str(j),
                "--md-out", str(m),
            ],
            capture_output=True, text=True, check=False,
            cwd=str(Path(__file__).resolve().parent.parent),
            env={**__import__("os").environ, "PYTHONPATH": str(Path(__file__).resolve().parent.parent)},
        )
        assert result.returncode == 0, result.stderr
        assert j.exists()


@pytest.mark.integration
class TestOutliersIntegration:
    """Live `raw` schema outlier scan."""

    def test_live_outlier_scan_raw(self, db_app_session):
        """Full outlier scan completes on `raw` schema."""
        report = scan_schema_outliers(session=db_app_session, schema="raw")
        assert report.schema_name == "raw"
        assert len(report.summaries) >= 15
        assert isinstance(report.findings, list)
        # At least some outliers expected (treasury has extreme values)
        assert len(report.findings) >= 10

    def test_outlier_export_round_trip(self, db_app_session, tmp_path: Path):
        """Scan → export JSON + MD → files exist."""
        report = scan_schema_outliers(session=db_app_session, schema="raw")
        j = tmp_path / "out.json"
        m = tmp_path / "out.md"
        export_outliers_artifacts(report, json_path=j, markdown_path=m)
        assert j.exists() and j.stat().st_size > 100
        assert m.exists() and m.stat().st_size > 100

    def test_cli_outliers_no_runtime_warning(self, tmp_path: Path):
        """CLI `-W error::RuntimeWarning` exits cleanly."""
        j = tmp_path / "out.json"
        m = tmp_path / "out.md"
        result = subprocess.run(
            [
                sys.executable, "-W", "error::RuntimeWarning",
                "-m", "data_quality.rules.outliers",
                "--schema", "raw",
                "--json-out", str(j),
                "--md-out", str(m),
            ],
            capture_output=True, text=True, check=False,
            cwd=str(Path(__file__).resolve().parent.parent),
            env={**__import__("os").environ, "PYTHONPATH": str(Path(__file__).resolve().parent.parent)},
        )
        assert result.returncode == 0, result.stderr
        assert j.exists()
