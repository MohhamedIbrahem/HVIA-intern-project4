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
from sqlalchemy import text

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
) -> DQIssue:
    return DQIssue(
        dimension=dimension,  # type: ignore[arg-type]
        issue_code=code,
        table_name=table,
        column_name=col,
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
                _issue("INVALID_EGYPTIAN_MOBILE_FORMAT", dimension="DUPLICATES", tier="Tier 1 Auto", col="phone"),
                _issue("MASKED_PLACEHOLDER", dimension="DUPLICATES", tier="Tier 1 Auto", col="phone"),
                _issue("REDUNDANT_WHITESPACE", dimension="ARABIC_TEXT", tier="Tier 1 Auto", table="customers", col="name"),
                _issue("TA_MARBUTA_HA_CONFUSION", dimension="ARABIC_TEXT", tier="Tier 2 AI-Assist", col="name"),
                _issue("EMPTY_OR_NULL", dimension="DUPLICATES", tier="Tier 1 Auto", col="phone"),
            ],
        )
        after_clean = DiagnosisReport(
            schema_name="staging",
            issues=[
                # 2 dirty phones shifted cleanly into EMPTY_OR_NULL
                _issue("EMPTY_OR_NULL", dimension="DUPLICATES", tier="Tier 1 Auto", col="phone"),
                _issue("EMPTY_OR_NULL", dimension="DUPLICATES", tier="Tier 1 Auto", col="phone"),
                _issue("EMPTY_OR_NULL", dimension="DUPLICATES", tier="Tier 1 Auto", col="phone"),
                # Original TA_MARBUTA unchanged + enrichment name_normalized copy
                _issue("TA_MARBUTA_HA_CONFUSION", dimension="ARABIC_TEXT", tier="Tier 2 AI-Assist", col="name"),
                _issue(
                    "TA_MARBUTA_HA_CONFUSION",
                    dimension="ARABIC_TEXT",
                    tier="Tier 2 AI-Assist",
                    col="name_normalized",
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

        report = validate_post_repair(
            session=db_session,
            source_schema="raw",
            staging_schema="staging",
            analytics_schema="analytics",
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

    def test_injected_negative_line_total_in_analytics_fails_validation_gate(self, db_session):
        self._ensure_staging_and_analytics(db_session)
        clean_before = DiagnosisReport(schema_name="raw", issues=[])
        clean_after = DiagnosisReport(schema_name="staging", issues=[])

        # Inject a corrupt negative `line_total` inside the savepoint-isolated transaction
        target_id = db_session.execute(
            text("SELECT invoice_item_id FROM analytics.fact_invoice_items ORDER BY invoice_item_id LIMIT 1")
        ).scalar_one()
        db_session.execute(
            text("UPDATE analytics.fact_invoice_items SET line_total = -25.00 WHERE invoice_item_id = :iid"),
            {"iid": target_id},
        )

        report = validate_post_repair(
            session=db_session,
            source_schema="raw",
            staging_schema="staging",
            analytics_schema="analytics",
            before_diagnosis=clean_before,
            after_diagnosis=clean_after,
        )
        assert report.passed is False
        assert report.historical_integrity.passed is False
        assert report.historical_integrity.raw_analytics_price_diffs >= 1

        fact_item_contract = next(
            r for r in report.pandera_results if r.schema_name == "analytics" and r.table_name == "fact_invoice_items"
        )
        assert fact_item_contract.passed is False
        assert any(v.column == "line_total" for v in fact_item_contract.violations)

        nonneg_sql = next(c for c in report.sql_checks if c.rule_id == "SQL_VAL_NONNEGATIVE_SALES")
        assert nonneg_sql.passed is False
