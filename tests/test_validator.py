# tests/test_validator.py
"""
Tests for P3-T07: Post-Repair Validation & Before/After Quality Report.

Unit tests:
- All 11 `analytics` and 8 `staging` Pandera `DataFrameSchema` contracts validate valid rows cleanly
- Injected negative `line_total` raises Pandera `SchemaErrors`/`SchemaError` and fails gate
- Zero-PII sanitization strips raw failing customer/phone values from summaries and exports
- Before/after comparator separates `RESOLVED`, `SHIFTED_NULLED`, `ENRICHMENT_ARTIFACT`, and `REGRESSION`
- Export path distinctness guards (`export_validation_artifacts`) and CLI exit codes (`_cli_main`)

Integration tests (`-m integration`, savepoint-isolated `db_session`):
- Live `raw -> staging -> analytics` post-repair validation passes all 19 Pandera contracts,
  8 SQL assertions, historical price integrity, Tier-1 scoped cleanup, and zero-regression gate
- Injected negative `line_total` in `analytics.fact_invoice_items` fails Pandera, SQL validity,
  and historical parity checks without persisting mutations
"""

from __future__ import annotations

import sys
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock

import pandas as pd
import pandera.errors as pa_errors
import pytest
from sqlalchemy import Integer, text
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from ai.advisor import AIAdvisor
from ai.client import OllamaClient
from data_quality.diagnoser import DiagnosisReport, DQIssue
from data_quality.validator import (
    _cli_main,
    build_analytics_contracts,
    build_staging_contracts,
    compare_before_after_diagnosis,
    export_validation_artifacts,
    render_docs_quality_summary,
    render_validation_markdown,
    validate_dataframe_contract,
    validate_post_repair,
)
from etl.load import ANALYTICS_TABLE_ORDER
from etl.pipeline import run_etl_pipeline
from etl.transform import MARGIN_BAND_HIGH


def _make_offline_advisor() -> AIAdvisor:
    client = MagicMock(spec=OllamaClient)
    client.is_available.return_value = False
    return AIAdvisor(client=client)


def _sample_analytics_frames() -> dict[str, pd.DataFrame]:
    now = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    d = date(2026, 12, 1)
    return {
        "dim_branches": pd.DataFrame(
            [
                {
                    "branch_id": 1,
                    "raw_branch_id": 1,
                    "name": "Cairo Main",
                    "active": True,
                    "archived": False,
                    "dq_status": "CLEAN",
                    "created_cairo_date": d,
                }
            ]
        ),
        "dim_sales_people": pd.DataFrame(
            [
                {
                    "sales_person_id": 1,
                    "raw_sales_person_id": 1,
                    "branch_id": 1,
                    "name": "Rep One",
                    "name_normalized": "rep one",
                    "active": True,
                    "archived": False,
                    "dq_status": "CLEAN",
                    "created_cairo_date": d,
                }
            ]
        ),
        "dim_customers": pd.DataFrame(
            [
                {
                    "customer_id": 1,
                    "raw_customer_id": 1,
                    "name": "Customer A",
                    "name_normalized": "customer a",
                    "phone_valid": True,
                    "is_duplicate_suspect": False,
                    "archived": False,
                    "dq_status": "TIER1_REPAIRED",
                    "created_at": now,
                    "updated_at": now,
                    "created_cairo_date": d,
                }
            ]
        ),
        "dim_products": pd.DataFrame(
            [
                {
                    "product_id": 1,
                    "raw_product_id": 1,
                    "sku": "SKU-001",
                    "name": "Gift Box",
                    "name_normalized": "gift box",
                    "canonical_product_name": None,
                    "category_id": None,
                    "category_name": None,
                    "suggested_category": None,
                    "sale_price": Decimal("100.00"),
                    "cost_price": Decimal("55.00"),
                    "unit_margin": Decimal("45.00"),
                    "margin_pct": Decimal("0.450000"),
                    "margin_band": MARGIN_BAND_HIGH,
                    "price_invalid": False,
                    "active": True,
                    "archived": False,
                    "dq_status": "CLEAN",
                    "created_cairo_date": d,
                }
            ]
        ),
        "dim_dates": pd.DataFrame(
            [
                {
                    "date_key": 20261201,
                    "calendar_date": d,
                    "year": 2026,
                    "quarter": 4,
                    "month": 12,
                    "month_name": "December",
                    "week_of_year": 49,
                    "day_of_month": 1,
                    "day_of_week": 2,
                    "day_name": "Tuesday",
                    "is_weekend": False,
                }
            ]
        ),
        "fact_invoices": pd.DataFrame(
            [
                {
                    "invoice_id": 1,
                    "staging_invoice_id": 1,
                    "raw_invoice_id": 1,
                    "invoice_number": "INV-1001",
                    "customer_id": 1,
                    "branch_id": 1,
                    "sales_person_id": 1,
                    "supplier_id": None,
                    "is_supplier_importer": False,
                    "party_type": "customer",
                    "status": "DELIVERED",
                    "is_draft": False,
                    "is_valid_order": True,
                    "payment_status": "PAID",
                    "subtotal": Decimal("200.00"),
                    "discount_type": "",
                    "discount_value": Decimal("0.00"),
                    "discount_amount": Decimal("0.00"),
                    "shipping_price": Decimal("0.00"),
                    "total": Decimal("200.00"),
                    "paid_amount": Decimal("200.00"),
                    "remaining_amount": Decimal("0.00"),
                    "created_at": now,
                    "updated_at": now,
                    "cancelled_at": None,
                    "cairo_date": d,
                    "date_key": 20261201,
                    "dq_status": "CLEAN",
                    "dq_flags": "[]",
                    "etl_batch_id": "etl_unit_01",
                }
            ]
        ),
        "fact_invoice_items": pd.DataFrame(
            [
                {
                    "invoice_item_id": 1,
                    "staging_item_id": 1,
                    "raw_item_id": 1,
                    "invoice_id": 1,
                    "product_id": 1,
                    "raw_product_id": 1,
                    "matched_product_id": None,
                    "matched_product_name": None,
                    "product_name": "Gift Box",
                    "manual_product": False,
                    "is_valid_order": True,
                    "cairo_date": d,
                    "date_key": 20261201,
                    "quantity": Decimal("2.000"),
                    "unit_sale_price": Decimal("100.00"),
                    "unit_cost_price": Decimal("55.00"),
                    "line_total": Decimal("200.00"),
                    "margin_amount": Decimal("90.00"),
                    "margin_pct": Decimal("0.450000"),
                    "margin_band": MARGIN_BAND_HIGH,
                    "price_override_reason": "",
                    "price_review_status": "ok",
                    "dq_status": "CLEAN",
                    "etl_batch_id": "etl_unit_01",
                }
            ]
        ),
        "fact_payments": pd.DataFrame(
            [
                {
                    "payment_id": 1,
                    "staging_payment_id": 1,
                    "raw_payment_id": 1,
                    "receipt_number": "REC-1001",
                    "invoice_id": 1,
                    "customer_id": 1,
                    "branch_id": 1,
                    "amount": Decimal("200.00"),
                    "method": "cash",
                    "has_proof": False,
                    "is_valid_order": True,
                    "paid_at": now,
                    "cairo_date": d,
                    "date_key": 20261201,
                    "dq_status": "TIER1_REPAIRED",
                    "etl_batch_id": "etl_unit_01",
                }
            ]
        ),
        "fact_expenses": pd.DataFrame(
            [
                {
                    "expense_id": 1,
                    "staging_expense_id": 1,
                    "raw_expense_id": 1,
                    "branch_id": 1,
                    "amount": Decimal("25.00"),
                    "method": "cash",
                    "reason": "Packaging",
                    "created_by_id": 1,
                    "created_at": now,
                    "cairo_date": d,
                    "date_key": 20261201,
                    "dq_status": "CLEAN",
                    "etl_batch_id": "etl_unit_01",
                }
            ]
        ),
        "fact_treasury_movements": pd.DataFrame(
            [
                {
                    "movement_key": "payments:1",
                    "source_table": "payments",
                    "source_pk": 1,
                    "raw_source_pk": 1,
                    "branch_id": 1,
                    "method": "cash",
                    "direction": "IN",
                    "amount": Decimal("200.00"),
                    "signed_amount": Decimal("200.00"),
                    "transaction_type": None,
                    "invoice_id": 1,
                    "partner_id": None,
                    "event_at": now,
                    "cairo_date": d,
                    "date_key": 20261201,
                    "dq_status": "CLEAN",
                    "etl_batch_id": "etl_unit_01",
                }
            ]
        ),
        "dq_summary_metrics": pd.DataFrame(
            [
                {
                    "metric_key": "tier1_repairs",
                    "category": "repairs",
                    "source_schema": "staging",
                    "metric_value": Decimal(362),
                    "detail_json": {"phones": 322},
                    "computed_at": now,
                }
            ]
        ),
    }


def _sample_staging_frames() -> dict[str, pd.DataFrame]:
    return {
        "branches": pd.DataFrame([{"id": 1, "name": "Main", "_dq_status": "CLEAN"}]),
        "sales_people": pd.DataFrame(
            [{"id": 1, "name": "Rep One", "name_normalized": "rep one", "_dq_status": "CLEAN"}]
        ),
        "customers": pd.DataFrame(
            [
                {
                    "id": 1,
                    "name": "Customer A",
                    "name_normalized": "customer a",
                    "phone": "01012345678",
                    "_phone_valid": True,
                    "_is_duplicate_suspect": False,
                    "_dq_status": "TIER1_REPAIRED",
                }
            ]
        ),
        "products": pd.DataFrame(
            [
                {
                    "id": 1,
                    "name": "Gift Box",
                    "name_normalized": "gift box",
                    "sale_price": Decimal("100.00"),
                    "cost_price": Decimal("55.00"),
                    "_dq_status": "CLEAN",
                }
            ]
        ),
        "invoices": pd.DataFrame(
            [
                {
                    "id": 1,
                    "number": "INV-1001",
                    "subtotal": Decimal("200.00"),
                    "total": Decimal("200.00"),
                    "paid_amount": Decimal("200.00"),
                    "_dq_status": "CLEAN",
                }
            ]
        ),
        "invoice_items": pd.DataFrame(
            [
                {
                    "id": 1,
                    "invoice_id": 1,
                    "quantity": Decimal("2.000"),
                    "unit_sale_price": Decimal("100.00"),
                    "unit_cost_price": Decimal("55.00"),
                    "line_total": Decimal("200.00"),
                    "_dq_status": "CLEAN",
                }
            ]
        ),
        "payments": pd.DataFrame(
            [{"id": 1, "amount": Decimal("200.00"), "method": "instapay", "_dq_status": "TIER1_REPAIRED"}]
        ),
        "expenses": pd.DataFrame(
            [{"id": 1, "amount": Decimal("25.00"), "method": "cash", "_dq_status": "CLEAN"}]
        ),
    }


def _issue(
    code: str,
    *,
    dimension: str = "ARABIC_TEXT",
    tier: str = "Tier 1 Auto",
    table: str = "customers",
    col: str = "name",
    record_id: int | str | None = None,
) -> DQIssue:
    return DQIssue(
        dimension=dimension,  # type: ignore[arg-type]
        issue_code=code,
        table_name=table,
        column_name=col,
        record_id=record_id,
        severity="MEDIUM",
        repair_tier=tier,  # type: ignore[arg-type]
        diagnostic_summary="synthetic test issue",
        source_module="test",
    )


# ---------------------------------------------------------------------------
# Unit Tests
# ---------------------------------------------------------------------------
class TestValidatorUnit:
    """Pure contract, comparator, PII-redaction, export, and CLI guard tests."""

    def test_all_analytics_and_staging_contracts_pass_valid_dataframes(self):
        ana_contracts = build_analytics_contracts()
        ana_frames = _sample_analytics_frames()
        assert tuple(ana_contracts.keys()) == ANALYTICS_TABLE_ORDER
        for tbl, contract in ana_contracts.items():
            res = validate_dataframe_contract("analytics", tbl, ana_frames[tbl], contract)
            assert res.passed is True, f"{tbl} failed: {res.violations}"

        stg_contracts = build_staging_contracts()
        stg_frames = _sample_staging_frames()
        for tbl, contract in stg_contracts.items():
            res = validate_dataframe_contract("staging", tbl, stg_frames[tbl], contract)
            assert res.passed is True, f"{tbl} failed: {res.violations}"

    def test_injected_negative_line_total_raises_schema_error_and_fails_gate(self):
        ana_contract = build_analytics_contracts()["fact_invoice_items"]
        bad_ana = _sample_analytics_frames()["fact_invoice_items"].copy()
        bad_ana.loc[0, "line_total"] = Decimal("-10.00")

        with pytest.raises((pa_errors.SchemaError, pa_errors.SchemaErrors)):
            validate_dataframe_contract(
                "analytics", "fact_invoice_items", bad_ana, ana_contract, raise_on_failure=True
            )

        res = validate_dataframe_contract("analytics", "fact_invoice_items", bad_ana, ana_contract)
        assert res.passed is False
        assert any(v.column == "line_total" for v in res.violations)

        stg_contract = build_staging_contracts()["invoice_items"]
        bad_stg = _sample_staging_frames()["invoice_items"].copy()
        bad_stg.loc[0, "line_total"] = Decimal("-1.00")
        stg_res = validate_dataframe_contract("staging", "invoice_items", bad_stg, stg_contract)
        assert stg_res.passed is False

    def test_contract_failure_strips_raw_pii_values(self):
        secret_phone = "SECRET_01999998888_PII"
        secret_name = "SECRET_CUSTOMER_NAME_XYZ"
        stg_contract = build_staging_contracts()["customers"]
        bad_df = _sample_staging_frames()["customers"].copy()
        bad_df.loc[0, "name"] = secret_name
        bad_df.loc[0, "phone"] = secret_phone
        bad_df.loc[0, "_phone_valid"] = True
        bad_df.loc[0, "_dq_status"] = "UNKNOWN_SECRET_STATUS"

        res = validate_dataframe_contract("staging", "customers", bad_df, stg_contract)
        assert res.passed is False
        serialized = res.model_dump_json()
        assert secret_phone not in serialized
        assert secret_name not in serialized
        assert "UNKNOWN_SECRET_STATUS" not in serialized

    def test_before_after_comparison_handles_null_shift_enrichment_and_regressions(self):
        before = DiagnosisReport(
            schema_name="raw",
            issues=[
                _issue("INVALID_EGYPTIAN_MOBILE_FORMAT", dimension="DUPLICATES", tier="Tier 1 Auto", col="phone", record_id=1),
                _issue("MASKED_PLACEHOLDER", dimension="DUPLICATES", tier="Tier 1 Auto", col="phone", record_id=2),
                _issue("REDUNDANT_WHITESPACE", dimension="ARABIC_TEXT", tier="Tier 1 Auto", table="customers", col="name", record_id=4),
                _issue("TA_MARBUTA_HA_CONFUSION", dimension="ARABIC_TEXT", tier="Tier 2 AI-Assist", col="name", record_id=5),
                _issue("EMPTY_OR_NULL", dimension="DUPLICATES", tier="Tier 1 Auto", col="phone", record_id=3),
            ],
        )
        after_clean = DiagnosisReport(
            schema_name="staging",
            issues=[
                # 2 dirty phones (record_id=1, 2) shifted cleanly into EMPTY_OR_NULL alongside record_id=3
                _issue("EMPTY_OR_NULL", dimension="DUPLICATES", tier="Tier 1 Auto", col="phone", record_id=1),
                _issue("EMPTY_OR_NULL", dimension="DUPLICATES", tier="Tier 1 Auto", col="phone", record_id=2),
                _issue("EMPTY_OR_NULL", dimension="DUPLICATES", tier="Tier 1 Auto", col="phone", record_id=3),
                # Original TA_MARBUTA unchanged + enrichment name_normalized copy
                _issue("TA_MARBUTA_HA_CONFUSION", dimension="ARABIC_TEXT", tier="Tier 2 AI-Assist", col="name", record_id=5),
                _issue(
                    "TA_MARBUTA_HA_CONFUSION",
                    dimension="ARABIC_TEXT",
                    tier="Tier 2 AI-Assist",
                    col="name_normalized",
                    record_id=5,
                ),
            ],
        )
        comp = compare_before_after_diagnosis(before, after_clean)
        assert comp.regressions_detected == 0
        assert comp.tier1_scoped_before == 3
        assert comp.tier1_scoped_remaining == 0
        assert comp.tier1_after_raw_columns < comp.tier1_before
        statuses = {d.issue_code: d.status for d in comp.issue_deltas}
        assert statuses["INVALID_EGYPTIAN_MOBILE_FORMAT"] == "RESOLVED"
        assert statuses["REDUNDANT_WHITESPACE"] == "RESOLVED"
        assert statuses["EMPTY_OR_NULL"] == "SHIFTED_NULLED"
        assert statuses["TA_MARBUTA_HA_CONFUSION"] == "ENRICHMENT_ARTIFACT"

        # Now inject a true regression in an original column
        after_regressed = DiagnosisReport(
            schema_name="staging",
            issues=after_clean.issues
            + [_issue("TATWEEL", dimension="ARABIC_TEXT", tier="Tier 1 Auto", table="products", col="name")],
        )
        comp_reg = compare_before_after_diagnosis(before, after_regressed)
        assert comp_reg.regressions_detected == 1

    def test_export_distinct_paths_and_cli_exit_codes(self, tmp_path: Path, monkeypatch):
        before = DiagnosisReport(schema_name="raw", issues=[])
        after = DiagnosisReport(schema_name="staging", issues=[])
        from data_quality.validator import HistoricalIntegrityCheck, ValidationReport

        rep = ValidationReport(
            source_schema="raw",
            staging_schema="staging",
            analytics_schema="analytics",
            passed=True,
            historical_integrity=HistoricalIntegrityCheck(
                tables_checked=42,
                row_count_parity_ok=True,
                raw_staging_price_diffs=0,
                raw_analytics_price_diffs=0,
                raw_invoice_sum=Decimal("100.00"),
                staging_invoice_sum=Decimal("100.00"),
                analytics_invoice_sum=Decimal("100.00"),
                raw_line_sum=Decimal("100.00"),
                staging_line_sum=Decimal("100.00"),
                analytics_line_sum=Decimal("100.00"),
                passed=True,
            ),
            comparison=compare_before_after_diagnosis(before, after),
        )

        # Reject duplicate output paths
        with pytest.raises(ValueError, match="distinct"):
            export_validation_artifacts(
                rep,
                json_path=tmp_path / "same.out",
                markdown_path=tmp_path / "same.out",
                xlsx_path=tmp_path / "out.xlsx",
                write_docs=False,
            )

        jp, mp, xp, dp = export_validation_artifacts(
            rep,
            json_path=tmp_path / "r.json",
            markdown_path=tmp_path / "r.md",
            xlsx_path=tmp_path / "r.xlsx",
            docs_path=tmp_path / "docs_dq.md",
        )
        assert jp.is_file() and mp.is_file() and xp.is_file() and dp is not None and dp.is_file()
        assert "PASS" in render_validation_markdown(rep)
        assert "PASSED" in render_docs_quality_summary(rep)

        # CLI argument error (same schemas) returns exit code 2
        monkeypatch.setattr(
            sys, "argv", ["data_quality.validator", "--source", "raw", "--staging", "raw"]
        )
        assert _cli_main() == 2

    def test_comparator_catches_column_migration_repeated_digits_and_unmatched_nulls(self):
        before = DiagnosisReport(
            schema_name="raw",
            issues=[
                DQIssue(
                    dimension="DUPLICATES",
                    issue_code="REPEATED_OR_TEST_DIGITS",
                    table_name="customers",
                    column_name="phone",
                    record_id=10,
                    severity="MEDIUM",
                    repair_tier="Tier 1 Auto",
                    diagnostic_summary="repeated",
                    source_module="duplicates",
                ),
                DQIssue(
                    dimension="ARABIC_TEXT",
                    issue_code="TA_MARBUTA_HA_CONFUSION",
                    table_name="customers",
                    column_name="name",
                    record_id=5,
                    severity="LOW",
                    repair_tier="Tier 2 AI-Assist",
                    diagnostic_summary="ta",
                    source_module="arabic_text",
                ),
            ],
        )
        # 1. Valid shift on exact record_id=10 + unchanged TA_MARBUTA on record_id=5
        after_same = DiagnosisReport(
            schema_name="staging",
            issues=[
                DQIssue(
                    dimension="DUPLICATES",
                    issue_code="EMPTY_OR_NULL",
                    table_name="customers",
                    column_name="phone",
                    record_id=10,
                    severity="LOW",
                    repair_tier="Tier 1 Auto",
                    diagnostic_summary="null",
                    source_module="duplicates",
                ),
                DQIssue(
                    dimension="ARABIC_TEXT",
                    issue_code="TA_MARBUTA_HA_CONFUSION",
                    table_name="customers",
                    column_name="name",
                    record_id=5,
                    severity="LOW",
                    repair_tier="Tier 2 AI-Assist",
                    diagnostic_summary="ta",
                    source_module="arabic_text",
                ),
            ],
        )
        comp_ok = compare_before_after_diagnosis(before, after_same)
        assert comp_ok.regressions_detected == 0
        assert comp_ok.tier1_scoped_before == 1
        assert comp_ok.tier1_scoped_remaining == 0

        # 2. Unmatched NULL on different record_id=99 AND TA_MARBUTA moved to products.name must BOTH regress!
        after_shifted_bad = DiagnosisReport(
            schema_name="staging",
            issues=[
                DQIssue(
                    dimension="DUPLICATES",
                    issue_code="EMPTY_OR_NULL",
                    table_name="customers",
                    column_name="phone",
                    record_id=99,
                    severity="LOW",
                    repair_tier="Tier 1 Auto",
                    diagnostic_summary="null on valid customer",
                    source_module="duplicates",
                ),
                DQIssue(
                    dimension="ARABIC_TEXT",
                    issue_code="TA_MARBUTA_HA_CONFUSION",
                    table_name="products",
                    column_name="name",
                    record_id=5,
                    severity="LOW",
                    repair_tier="Tier 2 AI-Assist",
                    diagnostic_summary="moved ta",
                    source_module="arabic_text",
                ),
            ],
        )
        comp_bad = compare_before_after_diagnosis(before, after_shifted_bad)
        assert comp_bad.regressions_detected == 2
        statuses = {d.issue_code: d.status for d in comp_bad.issue_deltas}
        assert statuses["EMPTY_OR_NULL"] == "REGRESSION"
        assert statuses["TA_MARBUTA_HA_CONFUSION"] == "REGRESSION"

    def test_validate_guards_pending_orm_schema_mismatch_incomplete_and_docs_phone(self, monkeypatch):
        class _Base(DeclarativeBase):
            pass

        class _Dummy(_Base):
            __tablename__ = "dummy"
            id: Mapped[int] = mapped_column(Integer, primary_key=True)

        pending_sess = Session()
        pending_sess.add(_Dummy(id=1))
        with pytest.raises(ValueError, match="pending ORM changes"):
            validate_post_repair(session=pending_sess)

        # Mock healthy DB steps to test schema mismatch, unavailable historical reporting, & incomplete diagnosis
        mock_sess = MagicMock()
        mock_sess.in_transaction.return_value = True
        mock_sess.execute.return_value.scalar.return_value = "repeatable read"

        from data_quality import validator as dq_val
        from data_quality.validator import (
            HistoricalIntegrityCheck,
            PanderaTableValidationResult,
        )

        monkeypatch.setattr(
            dq_val,
            "_run_pandera_suite",
            lambda s, stg, ana: [
                PanderaTableValidationResult(schema_name=ana, table_name="dim_branches", rows_checked=1, passed=True)
            ],
        )
        monkeypatch.setattr(dq_val, "run_sql_validation_checks", lambda s, staging_schema, analytics_schema: [])
        monkeypatch.setattr(
            dq_val,
            "check_historical_integrity",
            lambda s, source_schema, staging_schema, analytics_schema: HistoricalIntegrityCheck(
                tables_checked=0,
                row_count_parity_ok=False,
                passed=False,
                error="Query failed: OperationalError",
            ),
        )

        # Even with clean after_diagnosis supplied, require_consistent_snapshot=True must recompute staging diagnosis
        recomputed_staging = DiagnosisReport(
            schema_name="staging",
            issues=[_issue("MASKED_PLACEHOLDER", dimension="DUPLICATES", col="phone", record_id=1)],
            errors=["SECRET_LIVE_SCAN_ERROR"],
        )
        monkeypatch.setattr(dq_val, "run_diagnosis", lambda session=None, schema="raw": recomputed_staging)

        # Schema mismatch fails immediately (with opt-out so caller reports are compared directly)
        with pytest.raises(ValueError, match="must match"):
            validate_post_repair(
                session=mock_sess,
                before_diagnosis=DiagnosisReport(schema_name="wrong_schema", issues=[]),
                after_diagnosis=DiagnosisReport(schema_name="staging", issues=[]),
                require_consistent_snapshot=False,
            )

        # require_consistent_snapshot=True ignores stale clean after_diagnosis and uses recomputed diagnosis
        rep_recomputed = validate_post_repair(
            session=mock_sess,
            before_diagnosis=DiagnosisReport(schema_name="raw", issues=[]),
            after_diagnosis=DiagnosisReport(schema_name="staging", issues=[]),
            require_consistent_snapshot=True,
        )
        assert rep_recomputed.passed is False
        assert any("Diagnosis incomplete for 'staging': 1" in r for r in rep_recomputed.failure_reasons)
        assert "SECRET_LIVE_SCAN_ERROR" not in " ".join(rep_recomputed.failure_reasons)
        # Historical fallback marks measurements UNAVAILABLE (never MATCH)
        md_unavail = render_validation_markdown(rep_recomputed)
        assert "UNAVAILABLE" in md_unavail
        assert "| MATCH |" not in md_unavail
        docs_text = render_docs_quality_summary(rep_recomputed)
        assert "phone cleanup incomplete" in docs_text
        assert "UNAVAILABLE" in docs_text

        # When both before and after omit record_id on EMPTY_OR_NULL, shift credit is NOT granted
        anonymous_before = DiagnosisReport(
            schema_name="raw",
            issues=[_issue("INVALID_EGYPTIAN_MOBILE_FORMAT", dimension="DUPLICATES", col="phone", record_id=None)],
        )
        anonymous_after = DiagnosisReport(
            schema_name="staging",
            issues=[_issue("EMPTY_OR_NULL", dimension="DUPLICATES", col="phone", record_id=None)],
        )
        anon_comp = compare_before_after_diagnosis(anonymous_before, anonymous_after)
        assert anon_comp.regressions_detected == 1


# ---------------------------------------------------------------------------
# Integration Tests (Savepoint-Isolated PostgreSQL `db_session`)
# ---------------------------------------------------------------------------
@pytest.mark.integration
class TestValidatorIntegration:
    """Live PostgreSQL validation against `raw`, `staging`, and `analytics`."""

    @staticmethod
    def _ensure_staging_and_analytics(db_session) -> None:
        has_ana = db_session.execute(text("SELECT to_regclass('analytics.fact_invoices')")).scalar_one()
        has_stg = db_session.execute(text("SELECT to_regclass('staging.invoices')")).scalar_one()
        if has_ana is None or has_stg is None:
            run_etl_pipeline(
                source_schema="raw",
                staging_schema="staging",
                analytics_schema="analytics",
                session=db_session,
                advisor=_make_offline_advisor(),
                check_ai_availability=False,
                executed_by="pytest_validator",
            )

    def test_live_post_repair_validation_passes_with_zero_regressions(self, db_session):
        self._ensure_staging_and_analytics(db_session)

        # Active READ COMMITTED fixture session is rejected unless explicitly opted out
        with pytest.raises(ValueError, match="REPEATABLE READ or SERIALIZABLE"):
            validate_post_repair(session=db_session)

        report = validate_post_repair(
            session=db_session,
            source_schema="raw",
            staging_schema="staging",
            analytics_schema="analytics",
            require_consistent_snapshot=False,
        )
        assert report.passed is True, f"Validation failed: {report.failure_reasons}"
        assert len(report.pandera_results) == 19
        assert all(r.passed for r in report.pandera_results)
        assert len(report.sql_checks) == 8
        assert all(c.passed for c in report.sql_checks)
        assert report.historical_integrity.passed is True
        assert report.historical_integrity.raw_staging_price_diffs == 0
        assert report.historical_integrity.raw_analytics_price_diffs == 0
        assert report.comparison.tier1_scoped_remaining == 0
        assert report.comparison.tier1_after_raw_columns < report.comparison.tier1_before
        assert report.comparison.regressions_detected == 0

    def test_injected_negative_line_total_and_parity_anomalies_fail_cleanly(self, db_session):
        self._ensure_staging_and_analytics(db_session)
        clean_before = DiagnosisReport(schema_name="raw", issues=[])
        clean_after = DiagnosisReport(schema_name="staging", issues=[])

        # 1. Corrupt negative `line_total` + altered `discount_value` + duplicate zero-total invoice
        target_id = db_session.execute(
            text("SELECT invoice_item_id FROM analytics.fact_invoice_items ORDER BY invoice_item_id LIMIT 1")
        ).scalar_one()
        db_session.execute(
            text("UPDATE analytics.fact_invoice_items SET line_total = -25.00 WHERE invoice_item_id = :iid"),
            {"iid": target_id},
        )
        inv_id = db_session.execute(
            text("SELECT invoice_id FROM analytics.fact_invoices ORDER BY invoice_id LIMIT 1")
        ).scalar_one()
        db_session.execute(
            text("UPDATE analytics.fact_invoices SET discount_value = discount_value + 1 WHERE invoice_id = :vid"),
            {"vid": inv_id},
        )
        # Drop one staging table to verify savepoint recovery preserves later checks & gate output
        db_session.execute(text("DROP TABLE staging.payments CASCADE"))

        report = validate_post_repair(
            session=db_session,
            source_schema="raw",
            staging_schema="staging",
            analytics_schema="analytics",
            before_diagnosis=clean_before,
            after_diagnosis=clean_after,
            require_consistent_snapshot=False,
        )
        assert report.passed is False
        assert report.historical_integrity.passed is False

        fact_item_contract = next(
            r for r in report.pandera_results if r.schema_name == "analytics" and r.table_name == "fact_invoice_items"
        )
        assert fact_item_contract.passed is False
        assert any(v.column == "line_total" for v in fact_item_contract.violations)

        stg_pay_contract = next(
            r for r in report.pandera_results if r.schema_name == "staging" and r.table_name == "payments"
        )
        assert stg_pay_contract.passed is False
        assert stg_pay_contract.error and "Contract read error" in stg_pay_contract.error

        nonneg_sql = next(c for c in report.sql_checks if c.rule_id == "SQL_VAL_NONNEGATIVE_SALES")
        assert nonneg_sql.passed is False
        methods_sql = next(c for c in report.sql_checks if c.rule_id == "SQL_VAL_CANONICAL_PAYMENT_METHODS")
        assert methods_sql.passed is False
        # Subsequent unaffected SQL rule executes and passes (proves savepoint recovery)
        phones_sql = next(c for c in report.sql_checks if c.rule_id == "SQL_VAL_TIER1_PHONES")
        assert phones_sql.passed is True

    def test_duplicate_zero_total_fact_parent_swap_and_conn_tx_checks(self, db_session):
        self._ensure_staging_and_analytics(db_session)
        from data_quality.validator import check_historical_integrity

        # 1. Bound connection with open caller READ COMMITTED tx is treated as caller-owned
        engine = db_session.get_bind().engine
        with engine.connect() as conn, conn.begin():
            bound_sess = Session(bind=conn)
            with pytest.raises(ValueError, match="REPEATABLE READ or SERIALIZABLE"):
                validate_post_repair(session=bound_sess)
            assert conn.in_transaction() is True

        # 2. Alter discount_value without touching total/discount_amount -> detected
        inv_id = db_session.execute(
            text("SELECT invoice_id FROM analytics.fact_invoices ORDER BY invoice_id LIMIT 1")
        ).scalar_one()
        db_session.execute(
            text("UPDATE analytics.fact_invoices SET discount_value = discount_value + 5 WHERE invoice_id = :vid"),
            {"vid": inv_id},
        )
        hist_disc = check_historical_integrity(
            db_session, source_schema="raw", staging_schema="staging", analytics_schema="analytics"
        )
        assert hist_disc.passed is False
        assert (hist_disc.raw_analytics_price_diffs or 0) >= 1
        db_session.execute(
            text("UPDATE analytics.fact_invoices SET discount_value = discount_value - 5 WHERE invoice_id = :vid"),
            {"vid": inv_id},
        )

        # 3. Reassigning a line item to a different existing analytics invoice fails parent check
        item_pair = db_session.execute(
            text(
                "SELECT fii.invoice_item_id, fii.invoice_id, "
                "(SELECT fi2.invoice_id FROM analytics.fact_invoices fi2 WHERE fi2.invoice_id != fii.invoice_id LIMIT 1) AS other_id "
                "FROM analytics.fact_invoice_items fii WHERE fii.invoice_id IS NOT NULL ORDER BY fii.invoice_item_id LIMIT 1"
            )
        ).one()
        db_session.execute(
            text("UPDATE analytics.fact_invoice_items SET invoice_id = :other WHERE invoice_item_id = :iid"),
            {"other": item_pair[2], "iid": item_pair[0]},
        )
        hist_parent = check_historical_integrity(
            db_session, source_schema="raw", staging_schema="staging", analytics_schema="analytics"
        )
        assert hist_parent.passed is False
        assert (hist_parent.raw_analytics_price_diffs or 0) >= 1
        db_session.execute(
            text("UPDATE analytics.fact_invoice_items SET invoice_id = :orig WHERE invoice_item_id = :iid"),
            {"orig": item_pair[1], "iid": item_pair[0]},
        )

        # 4. Copy an existing 0.00-total invoice verbatim (changing only invoice_id) -> caught solely by cardinality
        zero_inv_id = db_session.execute(
            text("SELECT invoice_id FROM analytics.fact_invoices WHERE total = 0 ORDER BY invoice_id LIMIT 1")
        ).scalar_one()
        hist_baseline = check_historical_integrity(
            db_session, source_schema="raw", staging_schema="staging", analytics_schema="analytics"
        )
        assert hist_baseline.passed is True

        row = db_session.execute(
            text("SELECT * FROM analytics.fact_invoices WHERE invoice_id = :vid"), {"vid": zero_inv_id}
        ).mappings().one()
        cols = [k for k in row if k != "invoice_id"]
        dup_vals = dict(row)
        dup_vals["invoice_id"] = 999999
        col_sql = ", ".join(["invoice_id", *cols])
        val_sql = ", ".join(f":{c}" for c in ["invoice_id", *cols])
        db_session.execute(text(f"INSERT INTO analytics.fact_invoices ({col_sql}) VALUES ({val_sql})"), dup_vals)

        hist_dup = check_historical_integrity(
            db_session, source_schema="raw", staging_schema="staging", analytics_schema="analytics"
        )
        assert hist_dup.raw_invoice_sum == hist_dup.analytics_invoice_sum
        assert hist_dup.passed is False
        assert (hist_dup.raw_analytics_price_diffs or 0) >= 1
