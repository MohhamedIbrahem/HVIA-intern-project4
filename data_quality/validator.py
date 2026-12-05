# data_quality/validator.py
"""
P3-T07: Post-Repair Validation & Before/After Quality Report.

Proves data-quality improvements end-to-end across `raw`, `staging`, and
`analytics` using three complementary layers:
1. Pandera `DataFrameSchema` contracts (`pandera.pandas`) on all 11
   `analytics` star-schema tables and the 8 core business `staging` tables.
2. SQL business-rule assertions covering Completeness, Validity, Uniqueness,
   and Consistency — including strict historical price/financial immutability
   across `raw == staging == analytics`.
3. Before-vs-after diagnostic comparison (`raw` baseline vs `staging` repaired),
   partitioning repaired source-column improvements from added enrichment keys
   (`name_normalized`, `_canonical_product_name`) and safe corrupt-phone nulling
   so zero regressions go undetected while every residual issue is justified.

Outputs:
- `reports/data_quality_final_report.json` (gitignored, machine-readable)
- `reports/data_quality_final_report.md` (gitignored, detailed markdown)
- `reports/data_quality_final_report.xlsx` (gitignored, multi-sheet Excel)
- `docs/data_quality_report.md` (tracked summary, metrics only, zero PII)

Security & Governance:
- Strictly read-only DB queries (never modifies `raw`, `staging`, or `analytics`).
- Zero PII: raw failing values from Pandera (`failure_cases`) are stripped and
  only column name, check name, and failure count are ever recorded or logged.
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
import time
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import pandas as pd
import pandera.errors as pa_errors
import pandera.pandas as pa
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from config.logging_config import get_logger, log_execution, setup_logging
from config.settings import PROJECT_ROOT
from data_quality.diagnoser import DiagnosisReport, DQIssue, run_diagnosis
from data_quality.rules._audit_common import quote_ident, resolve_distinct_export_paths
from data_quality.transform_rules import TIER1_ARABIC_TEXT_TARGETS, TIER1_PHONE_TARGETS
from db.connection import get_session
from db.inspector import atomic_write_text, inspect_schema
from db.queries import begin_repeatable_read_sync, validate_schema_name
from etl.load import ANALYTICS_TABLE_ORDER
from etl.transform import (
    MARGIN_BAND_HIGH,
    MARGIN_BAND_INVALID,
    MARGIN_BAND_LOW,
    MARGIN_BAND_NORMAL,
)

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# Paths & Constants
# ---------------------------------------------------------------------------
DEFAULT_FINAL_JSON_PATH = PROJECT_ROOT / "reports" / "data_quality_final_report.json"
DEFAULT_FINAL_MD_PATH = PROJECT_ROOT / "reports" / "data_quality_final_report.md"
DEFAULT_FINAL_XLSX_PATH = PROJECT_ROOT / "reports" / "data_quality_final_report.xlsx"
DEFAULT_DOCS_DQ_REPORT_PATH = PROJECT_ROOT / "docs" / "data_quality_report.md"

ALLOWED_MARGIN_BANDS: frozenset[str] = frozenset(
    {MARGIN_BAND_HIGH, MARGIN_BAND_NORMAL, MARGIN_BAND_LOW, MARGIN_BAND_INVALID}
)
CANONICAL_PAYMENT_METHODS: frozenset[str] = frozenset(
    {"cash", "instapay", "wallet", "cod", "bank_transfer"}
)
ALLOWED_DQ_STATUSES: frozenset[str] = frozenset(
    {"CLEAN", "TIER1_REPAIRED", "TIER2_AI_RESOLVED", "TIER3_REVIEW"}
)
ALLOWED_DIRECTIONS: frozenset[str] = frozenset({"IN", "OUT"})

CORE_STAGING_CONTRACT_TABLES: tuple[str, ...] = (
    "branches",
    "sales_people",
    "customers",
    "products",
    "invoices",
    "invoice_items",
    "payments",
    "expenses",
)

# Enrichment columns appended in `staging` that normalize Arabic text intentionally
_ENRICHMENT_COLUMNS: frozenset[str] = frozenset(
    {
        "name_normalized",
        "_canonical_product_name",
        "_matched_product_name",
        "_suggested_category",
        "_dq_status",
        "_dq_flags",
    }
)

# Tier-1 dirty phone issue codes resolved by nulling/normalizing corrupt phone strings
_DIRTY_PHONE_FORMAT_CODES: frozenset[str] = frozenset(
    {
        "INVALID_EGYPTIAN_MOBILE_FORMAT",
        "MASKED_PLACEHOLDER",
        "PLACEHOLDER_STRING",
        "REPEATED_OR_TEST_DIGITS",
    }
)

# Arabic cleaning codes targeted inside `TIER1_ARABIC_TEXT_TARGETS`
_TIER1_ARABIC_CLEAN_CODES: frozenset[str] = frozenset(
    {"REDUNDANT_WHITESPACE", "ARABIC_PRESENTATION_FORM", "ZERO_WIDTH_CONTROL_CHAR", "UNICODE_NON_NFC"}
)

_TIER1_ARABIC_TARGET_PAIRS: frozenset[tuple[str, str]] = frozenset(
    (tbl, col) for tbl, col, _ in TIER1_ARABIC_TEXT_TARGETS
)

_ISSUE_JUSTIFICATIONS: dict[str, str] = {
    "INVALID_EGYPTIAN_MOBILE_FORMAT": "Resolved in staging via Tier-1 Egyptian mobile normalization / safe NULL replacement.",
    "MASKED_PLACEHOLDER": "Resolved in staging by replacing masked placeholders (****/XXXX) with NULL + _phone_valid=False.",
    "PLACEHOLDER_STRING": "Resolved in staging by replacing placeholder strings (N/A, 000) with NULL + _phone_valid=False.",
    "REPEATED_OR_TEST_DIGITS": "Resolved in staging by replacing repeated/test phone digits with NULL + _phone_valid=False.",
    "EMPTY_OR_NULL": "Includes original NULLs plus invalid/placeholder phones safely nulled rather than fabricating numbers.",
    "REDUNDANT_WHITESPACE": "Resolved in all 9 Tier-1 business text columns; remainder resides in untouched system/log tables.",
    "TA_MARBUTA_HA_CONFUSION": "Source columns unchanged; staging increase reflects search-index normalization in name_normalized columns.",
    "ALEF_VARIANT": "Intentional Orthographic Alef variation preserved in display text; search keys normalized in name_normalized.",
    "YA_VARIANT": "Intentional Yaa/Alef Maksura variation preserved in display text; search keys normalized in name_normalized.",
    "TATWEEL": "Kashida characters flagged in diagnostic audit on source/system text outside destructive rewriting scope.",
    "INCONSISTENT_DIACRITICS": "Optional Arabic tashkeel preserved in source display text; stripped cleanly in name_normalized.",
    "EASTERN_ARABIC_NUMERAL": "Eastern Arabic digits preserved in free-text labels; phone/numeric fields normalized where safe.",
    "MIXED_NUMERAL_SCRIPTS": "Mixed numeral scripts inside free-text chat/logs outside business-column rewriting scope.",
    "ARABIC_SPELLED_NUMERAL": "Spelled Arabic number words inside text descriptions; intentionally preserved.",
    "SALE_BELOW_COST": "Historical pricing & promotional losses preserved verbatim per financial immutability policy.",
    "NEGATIVE_SALE_PRICE": "Catalog anomalies flagged in dq_status for steward review without altering source ledger prices.",
    "NEGATIVE_COST_PRICE": "Catalog anomalies flagged in dq_status for steward review without altering source ledger costs.",
    "NEGATIVE_AMOUNT": "Reversal/adjustment entries in treasury_additions preserved verbatim to protect ledger reconciliation.",
    "ZERO_AMOUNT": "Zero-amount test/placeholder treasury additions retained for full audit traceability.",
    "CANCELLED_WITH_POSITIVE_PAYMENT": "Cancelled orders retaining partial/full payments flagged into dq_audit for financial reconciliation.",
    "STATISTICAL_OUTLIER": "Authentic high-value orders and seasonal spikes retained verbatim after IQR/Z-score verification.",
    "UPDATED_BEFORE_CREATED": "Inverted legacy timestamps flagged as TIER3_REVIEW in staging without fabricating event dates.",
    "NULL_BLANK_MANDATORY": "Four legacy blank customer names retained as non-fabricated entries with explicit DQ flags.",
    "NULL_BLANK_CONDITIONAL": "Legacy records missing conditional metadata retained with explicit dq_status flags.",
    "CONDITIONAL_NULL_PRICE_OVERRIDE_REQUIRES_ORIGINAL_PRICE": "Price override metadata gaps preserved for human review without mutating invoice lines.",
    "DUPLICATE_EXACT_NORMALIZED_ARABIC": "Suspected duplicates flagged with _is_duplicate_suspect=TRUE / queued in dq_audit; never auto-merged.",
    "DUPLICATE_FUZZY_ARABIC_TOKEN_SORT": "Near-duplicate Arabic names queued in dq_audit.duplicate_clusters for human confirmation.",
    "CATALOG_MATCH_EXACT_NORMALIZED_CATALOG": "Manual line items linked via _matched_product_id / dq_audit while preserving verbatim invoice prices.",
    "CATALOG_MATCH_FUZZY_ARABIC_CATALOG": "Fuzzy catalog matches routed through Tier-2/Tier-3 review without mutating historical prices.",
}


# ---------------------------------------------------------------------------
# Typed Output Models (Strict Non-PII)
# ---------------------------------------------------------------------------
RuleCategory = Literal["Completeness", "Validity", "Uniqueness", "Consistency"]
DeltaStatus = Literal[
    "RESOLVED",
    "PARTIALLY_RESOLVED",
    "UNCHANGED_JUSTIFIED",
    "SHIFTED_NULLED",
    "ENRICHMENT_ARTIFACT",
    "REGRESSION",
]


class ContractViolationSummary(BaseModel):
    """Sanitized Pandera check failure count (never contains raw failing cell values)."""

    column: str | None = None
    check_name: str
    failure_count: int


class PanderaTableValidationResult(BaseModel):
    """Pandera DataFrame contract result for one `staging` or `analytics` table."""

    schema_name: str
    table_name: str
    rows_checked: int
    passed: bool
    violations: list[ContractViolationSummary] = Field(default_factory=list)
    error: str | None = None


class SQLRuleCheckResult(BaseModel):
    """Result of one deterministic SQL Completeness/Validity/Uniqueness/Consistency rule."""

    rule_id: str
    category: RuleCategory
    description: str
    passed: bool
    violation_count: int = 0
    detail: str = ""


class HistoricalIntegrityCheck(BaseModel):
    """Proof that row counts and historical prices are preserved identically raw->staging->analytics."""

    tables_checked: int
    row_count_parity_ok: bool
    raw_staging_price_diffs: int | None = None
    raw_analytics_price_diffs: int | None = None
    raw_invoice_sum: Decimal | None = None
    staging_invoice_sum: Decimal | None = None
    analytics_invoice_sum: Decimal | None = None
    raw_line_sum: Decimal | None = None
    staging_line_sum: Decimal | None = None
    analytics_line_sum: Decimal | None = None
    passed: bool
    error: str | None = None


class IssueCodeDelta(BaseModel):
    """Before vs after comparison row for one diagnostic issue code."""

    issue_code: str
    dimension: str
    repair_tier: str
    before_count: int
    after_raw_columns_count: int
    after_total_count: int
    resolved_count: int
    net_delta: int
    status: DeltaStatus
    justification: str


class BeforeAfterComparison(BaseModel):
    """Consolidated baseline (`raw`) vs repaired (`staging`) diagnostic comparison."""

    before_schema: str
    after_schema: str
    before_total_issues: int
    after_total_issues: int
    after_raw_column_issues: int
    tier1_before: int
    tier1_after: int
    tier1_after_raw_columns: int
    tier1_scoped_before: int
    tier1_scoped_remaining: int
    regressions_detected: int
    counts_by_dimension_before: dict[str, int] = Field(default_factory=dict)
    counts_by_dimension_after: dict[str, int] = Field(default_factory=dict)
    counts_by_tier_before: dict[str, int] = Field(default_factory=dict)
    counts_by_tier_after: dict[str, int] = Field(default_factory=dict)
    issue_deltas: list[IssueCodeDelta] = Field(default_factory=list)


class ValidationReport(BaseModel):
    """Complete P3-T07 validation report aggregating contracts, SQL assertions, and before/after diffs."""

    validated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    source_schema: str
    staging_schema: str
    analytics_schema: str
    duration_seconds: float = 0.0
    passed: bool
    pandera_results: list[PanderaTableValidationResult] = Field(default_factory=list)
    sql_checks: list[SQLRuleCheckResult] = Field(default_factory=list)
    historical_integrity: HistoricalIntegrityCheck
    comparison: BeforeAfterComparison
    failure_reasons: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Pandera DataFrameSchema Contracts
# ---------------------------------------------------------------------------
def _datetime_like_check() -> pa.Check:
    """Validate that non-null entries parse cleanly as UTC timestamps without dtype brittleness."""

    def _check_series(series: pd.Series) -> pd.Series:
        non_null = series.dropna()
        if non_null.empty:
            return pd.Series(True, index=series.index, dtype=bool)
        try:
            parsed = pd.to_datetime(non_null, utc=True, errors="coerce")
        except (TypeError, ValueError, OverflowError):
            return pd.Series(False, index=series.index, dtype=bool)
        ok = pd.Series(True, index=series.index, dtype=bool)
        ok.loc[non_null.index] = parsed.notna()
        return ok

    return pa.Check(_check_series, name="valid_datetime_or_null")


def build_analytics_contracts() -> dict[str, pa.DataFrameSchema]:
    """Return strict Pandera `DataFrameSchema` contracts for all 11 `analytics` star-schema tables."""
    dt_check = _datetime_like_check()
    return {
        "dim_branches": pa.DataFrameSchema(
            {
                "branch_id": pa.Column(int, pa.Check.gt(0), unique=True, coerce=True),
                "raw_branch_id": pa.Column(int, pa.Check.gt(0), coerce=True),
                "name": pa.Column(str, pa.Check.str_length(min_value=1), coerce=True),
                "active": pa.Column(bool, coerce=True),
                "archived": pa.Column(bool, coerce=True),
                "dq_status": pa.Column(str, pa.Check.isin(ALLOWED_DQ_STATUSES), coerce=True),
                "created_cairo_date": pa.Column("datetime64[ns]", nullable=True, coerce=True),
            },
            strict=True,
        ),
        "dim_sales_people": pa.DataFrameSchema(
            {
                "sales_person_id": pa.Column(int, pa.Check.gt(0), unique=True, coerce=True),
                "raw_sales_person_id": pa.Column(int, pa.Check.gt(0), coerce=True),
                "branch_id": pa.Column("Int64", nullable=True, coerce=True),
                "name": pa.Column(str, pa.Check.str_length(min_value=1), coerce=True),
                "name_normalized": pa.Column(str, nullable=True, coerce=True),
                "active": pa.Column(bool, coerce=True),
                "archived": pa.Column(bool, coerce=True),
                "dq_status": pa.Column(str, pa.Check.isin(ALLOWED_DQ_STATUSES), coerce=True),
                "created_cairo_date": pa.Column("datetime64[ns]", nullable=True, coerce=True),
            },
            strict=True,
        ),
        "dim_customers": pa.DataFrameSchema(
            {
                "customer_id": pa.Column(int, pa.Check.gt(0), unique=True, coerce=True),
                "raw_customer_id": pa.Column(int, pa.Check.gt(0), coerce=True),
                "name": pa.Column(str, nullable=False, coerce=True),
                "name_normalized": pa.Column(str, nullable=True, coerce=True),
                "phone_valid": pa.Column("boolean", nullable=True, coerce=True),
                "is_duplicate_suspect": pa.Column(bool, coerce=True),
                "archived": pa.Column(bool, coerce=True),
                "dq_status": pa.Column(str, pa.Check.isin(ALLOWED_DQ_STATUSES), coerce=True),
                "created_at": pa.Column(None, dt_check, nullable=True),
                "updated_at": pa.Column(None, dt_check, nullable=True),
                "created_cairo_date": pa.Column("datetime64[ns]", nullable=True, coerce=True),
            },
            strict=True,
        ),
        "dim_products": pa.DataFrameSchema(
            {
                "product_id": pa.Column(int, pa.Check.gt(0), unique=True, coerce=True),
                "raw_product_id": pa.Column(int, pa.Check.gt(0), coerce=True),
                "sku": pa.Column(str, coerce=True),
                "name": pa.Column(str, pa.Check.str_length(min_value=1), coerce=True),
                "name_normalized": pa.Column(str, nullable=True, coerce=True),
                "canonical_product_name": pa.Column(str, nullable=True, coerce=True),
                "category_id": pa.Column("Int64", nullable=True, coerce=True),
                "category_name": pa.Column(str, nullable=True, coerce=True),
                "suggested_category": pa.Column(str, nullable=True, coerce=True),
                "sale_price": pa.Column(float, coerce=True),
                "cost_price": pa.Column(float, coerce=True),
                "unit_margin": pa.Column(float, coerce=True),
                "margin_pct": pa.Column(float, nullable=True, coerce=True),
                "margin_band": pa.Column(str, pa.Check.isin(ALLOWED_MARGIN_BANDS), coerce=True),
                "price_invalid": pa.Column(bool, coerce=True),
                "active": pa.Column(bool, coerce=True),
                "archived": pa.Column(bool, coerce=True),
                "dq_status": pa.Column(str, pa.Check.isin(ALLOWED_DQ_STATUSES), coerce=True),
                "created_cairo_date": pa.Column("datetime64[ns]", nullable=True, coerce=True),
            },
            strict=True,
        ),
        "dim_dates": pa.DataFrameSchema(
            {
                "date_key": pa.Column(int, pa.Check.ge(19000101), unique=True, coerce=True),
                "calendar_date": pa.Column("datetime64[ns]", unique=True, coerce=True),
                "year": pa.Column(int, pa.Check.ge(2000), coerce=True),
                "quarter": pa.Column(int, pa.Check.in_range(1, 4), coerce=True),
                "month": pa.Column(int, pa.Check.in_range(1, 12), coerce=True),
                "month_name": pa.Column(str, pa.Check.str_length(min_value=1), coerce=True),
                "week_of_year": pa.Column(int, pa.Check.in_range(1, 53), coerce=True),
                "day_of_month": pa.Column(int, pa.Check.in_range(1, 31), coerce=True),
                "day_of_week": pa.Column(int, pa.Check.in_range(0, 6), coerce=True),
                "day_name": pa.Column(str, pa.Check.str_length(min_value=1), coerce=True),
                "is_weekend": pa.Column(bool, coerce=True),
            },
            strict=True,
        ),
        "fact_invoices": pa.DataFrameSchema(
            {
                "invoice_id": pa.Column(int, pa.Check.gt(0), unique=True, coerce=True),
                "staging_invoice_id": pa.Column(int, pa.Check.gt(0), coerce=True),
                "raw_invoice_id": pa.Column(int, pa.Check.gt(0), coerce=True),
                "invoice_number": pa.Column(str, pa.Check.str_length(min_value=1), coerce=True),
                "customer_id": pa.Column("Int64", nullable=True, coerce=True),
                "branch_id": pa.Column("Int64", nullable=True, coerce=True),
                "sales_person_id": pa.Column("Int64", nullable=True, coerce=True),
                "supplier_id": pa.Column("Int64", nullable=True, coerce=True),
                "is_supplier_importer": pa.Column(bool, coerce=True),
                "party_type": pa.Column(str, nullable=True, coerce=True),
                "status": pa.Column(str, pa.Check.str_length(min_value=1), coerce=True),
                "is_draft": pa.Column(bool, coerce=True),
                "is_valid_order": pa.Column(bool, coerce=True),
                "payment_status": pa.Column(str, pa.Check.str_length(min_value=1), coerce=True),
                "subtotal": pa.Column(float, pa.Check.ge(0.0), coerce=True),
                "discount_type": pa.Column(str, coerce=True),
                "discount_value": pa.Column(float, pa.Check.ge(0.0), coerce=True),
                "discount_amount": pa.Column(float, pa.Check.ge(0.0), coerce=True),
                "shipping_price": pa.Column(float, pa.Check.ge(0.0), coerce=True),
                "total": pa.Column(float, pa.Check.ge(0.0), coerce=True),
                "paid_amount": pa.Column(float, pa.Check.ge(0.0), coerce=True),
                "remaining_amount": pa.Column(float, coerce=True),
                "created_at": pa.Column(None, dt_check, nullable=True),
                "updated_at": pa.Column(None, dt_check, nullable=True),
                "cancelled_at": pa.Column(None, dt_check, nullable=True),
                "cairo_date": pa.Column("datetime64[ns]", nullable=True, coerce=True),
                "date_key": pa.Column("Int64", nullable=True, coerce=True),
                "dq_status": pa.Column(str, pa.Check.isin(ALLOWED_DQ_STATUSES), coerce=True),
                "dq_flags": pa.Column(str, coerce=True),
                "etl_batch_id": pa.Column(str, pa.Check.str_length(min_value=1), coerce=True),
            },
            strict=True,
        ),
        "fact_invoice_items": pa.DataFrameSchema(
            {
                "invoice_item_id": pa.Column(int, pa.Check.gt(0), unique=True, coerce=True),
                "staging_item_id": pa.Column(int, pa.Check.gt(0), coerce=True),
                "raw_item_id": pa.Column(int, pa.Check.gt(0), coerce=True),
                "invoice_id": pa.Column("Int64", nullable=True, coerce=True),
                "product_id": pa.Column("Int64", nullable=True, coerce=True),
                "raw_product_id": pa.Column("Int64", nullable=True, coerce=True),
                "matched_product_id": pa.Column("Int64", nullable=True, coerce=True),
                "matched_product_name": pa.Column(str, nullable=True, coerce=True),
                "product_name": pa.Column(str, coerce=True),
                "manual_product": pa.Column(bool, coerce=True),
                "is_valid_order": pa.Column(bool, coerce=True),
                "cairo_date": pa.Column("datetime64[ns]", nullable=True, coerce=True),
                "date_key": pa.Column("Int64", nullable=True, coerce=True),
                "quantity": pa.Column(float, pa.Check.gt(0.0), coerce=True),
                "unit_sale_price": pa.Column(float, pa.Check.ge(0.0), coerce=True),
                "unit_cost_price": pa.Column(float, pa.Check.ge(0.0), coerce=True),
                "line_total": pa.Column(float, pa.Check.ge(0.0), coerce=True),
                "margin_amount": pa.Column(float, coerce=True),
                "margin_pct": pa.Column(float, nullable=True, coerce=True),
                "margin_band": pa.Column(str, pa.Check.isin(ALLOWED_MARGIN_BANDS), coerce=True),
                "price_override_reason": pa.Column(str, coerce=True),
                "price_review_status": pa.Column(str, coerce=True),
                "dq_status": pa.Column(str, pa.Check.isin(ALLOWED_DQ_STATUSES), coerce=True),
                "etl_batch_id": pa.Column(str, pa.Check.str_length(min_value=1), coerce=True),
            },
            strict=True,
        ),
        "fact_payments": pa.DataFrameSchema(
            {
                "payment_id": pa.Column(int, pa.Check.gt(0), unique=True, coerce=True),
                "staging_payment_id": pa.Column(int, pa.Check.gt(0), coerce=True),
                "raw_payment_id": pa.Column(int, pa.Check.gt(0), coerce=True),
                "receipt_number": pa.Column(str, pa.Check.str_length(min_value=1), coerce=True),
                "invoice_id": pa.Column("Int64", nullable=True, coerce=True),
                "customer_id": pa.Column("Int64", nullable=True, coerce=True),
                "branch_id": pa.Column("Int64", nullable=True, coerce=True),
                "amount": pa.Column(float, pa.Check.gt(0.0), coerce=True),
                "method": pa.Column(str, pa.Check.isin(CANONICAL_PAYMENT_METHODS), coerce=True),
                "has_proof": pa.Column(bool, coerce=True),
                "is_valid_order": pa.Column(bool, coerce=True),
                "paid_at": pa.Column(None, dt_check, nullable=True),
                "cairo_date": pa.Column("datetime64[ns]", nullable=True, coerce=True),
                "date_key": pa.Column("Int64", nullable=True, coerce=True),
                "dq_status": pa.Column(str, pa.Check.isin(ALLOWED_DQ_STATUSES), coerce=True),
                "etl_batch_id": pa.Column(str, pa.Check.str_length(min_value=1), coerce=True),
            },
            strict=True,
        ),
        "fact_expenses": pa.DataFrameSchema(
            {
                "expense_id": pa.Column(int, pa.Check.gt(0), unique=True, coerce=True),
                "staging_expense_id": pa.Column(int, pa.Check.gt(0), coerce=True),
                "raw_expense_id": pa.Column(int, pa.Check.gt(0), coerce=True),
                "branch_id": pa.Column("Int64", nullable=True, coerce=True),
                "amount": pa.Column(float, pa.Check.ge(0.0), coerce=True),
                "method": pa.Column(str, pa.Check.isin(CANONICAL_PAYMENT_METHODS), coerce=True),
                "reason": pa.Column(str, coerce=True),
                "created_by_id": pa.Column("Int64", nullable=True, coerce=True),
                "created_at": pa.Column(None, dt_check, nullable=True),
                "cairo_date": pa.Column("datetime64[ns]", nullable=True, coerce=True),
                "date_key": pa.Column("Int64", nullable=True, coerce=True),
                "dq_status": pa.Column(str, pa.Check.isin(ALLOWED_DQ_STATUSES), coerce=True),
                "etl_batch_id": pa.Column(str, pa.Check.str_length(min_value=1), coerce=True),
            },
            strict=True,
        ),
        "fact_treasury_movements": pa.DataFrameSchema(
            {
                "movement_key": pa.Column(str, pa.Check.str_length(min_value=1), unique=True, coerce=True),
                "source_table": pa.Column(str, pa.Check.str_length(min_value=1), coerce=True),
                "source_pk": pa.Column(int, pa.Check.gt(0), coerce=True),
                "raw_source_pk": pa.Column(int, pa.Check.gt(0), coerce=True),
                "branch_id": pa.Column("Int64", nullable=True, coerce=True),
                "method": pa.Column(str, pa.Check.isin(CANONICAL_PAYMENT_METHODS), coerce=True),
                "direction": pa.Column(str, pa.Check.isin(ALLOWED_DIRECTIONS), coerce=True),
                "amount": pa.Column(float, coerce=True),
                "signed_amount": pa.Column(float, coerce=True),
                "transaction_type": pa.Column(str, nullable=True, coerce=True),
                "invoice_id": pa.Column("Int64", nullable=True, coerce=True),
                "partner_id": pa.Column("Int64", nullable=True, coerce=True),
                "event_at": pa.Column(None, dt_check, nullable=True),
                "cairo_date": pa.Column("datetime64[ns]", nullable=True, coerce=True),
                "date_key": pa.Column("Int64", nullable=True, coerce=True),
                "dq_status": pa.Column(str, pa.Check.isin(ALLOWED_DQ_STATUSES), coerce=True),
                "etl_batch_id": pa.Column(str, pa.Check.str_length(min_value=1), coerce=True),
            },
            strict=True,
        ),
        "dq_summary_metrics": pa.DataFrameSchema(
            {
                "metric_key": pa.Column(str, pa.Check.str_length(min_value=1), unique=True, coerce=True),
                "category": pa.Column(str, pa.Check.str_length(min_value=1), coerce=True),
                "source_schema": pa.Column(str, pa.Check.str_length(min_value=1), coerce=True),
                "metric_value": pa.Column(float, coerce=True),
                "detail_json": pa.Column(object, nullable=False),
                "computed_at": pa.Column(None, dt_check, nullable=False),
            },
            strict=True,
        ),
    }


def build_staging_contracts() -> dict[str, pa.DataFrameSchema]:
    """Return Pandera `DataFrameSchema` contracts for the 8 core business `staging` tables."""
    valid_phone_check = pa.Check(
        lambda df: (
            df["phone"]
            .where(df["_phone_valid"].fillna(False).astype(bool))
            .dropna()
            .astype(str)
            .str.fullmatch(r"01[0125][0-9]{8}")
            .all()
            if {"phone", "_phone_valid"}.issubset(df.columns)
            else True
        ),
        name="valid_egyptian_mobile_when_flagged_valid",
    )

    return {
        "branches": pa.DataFrameSchema(
            {
                "id": pa.Column(int, pa.Check.gt(0), unique=True, coerce=True),
                "name": pa.Column(str, pa.Check.str_length(min_value=1), coerce=True),
                "_dq_status": pa.Column(str, pa.Check.isin(ALLOWED_DQ_STATUSES), coerce=True),
            },
            strict=False,
        ),
        "sales_people": pa.DataFrameSchema(
            {
                "id": pa.Column(int, pa.Check.gt(0), unique=True, coerce=True),
                "name": pa.Column(str, pa.Check.str_length(min_value=1), coerce=True),
                "name_normalized": pa.Column(str, nullable=True, coerce=True),
                "_dq_status": pa.Column(str, pa.Check.isin(ALLOWED_DQ_STATUSES), coerce=True),
            },
            strict=False,
        ),
        "customers": pa.DataFrameSchema(
            {
                "id": pa.Column(int, pa.Check.gt(0), unique=True, coerce=True),
                "name": pa.Column(str, nullable=True, coerce=True),
                "name_normalized": pa.Column(str, nullable=True, coerce=True),
                "phone": pa.Column(str, nullable=True, coerce=True),
                "_phone_valid": pa.Column("boolean", nullable=True, coerce=True),
                "_is_duplicate_suspect": pa.Column(bool, coerce=True),
                "_dq_status": pa.Column(str, pa.Check.isin(ALLOWED_DQ_STATUSES), coerce=True),
            },
            checks=[valid_phone_check],
            strict=False,
        ),
        "products": pa.DataFrameSchema(
            {
                "id": pa.Column(int, pa.Check.gt(0), unique=True, coerce=True),
                "name": pa.Column(str, pa.Check.str_length(min_value=1), coerce=True),
                "name_normalized": pa.Column(str, nullable=True, coerce=True),
                "sale_price": pa.Column(float, coerce=True),
                "cost_price": pa.Column(float, coerce=True),
                "_dq_status": pa.Column(str, pa.Check.isin(ALLOWED_DQ_STATUSES), coerce=True),
            },
            strict=False,
        ),
        "invoices": pa.DataFrameSchema(
            {
                "id": pa.Column(int, pa.Check.gt(0), unique=True, coerce=True),
                "number": pa.Column(str, pa.Check.str_length(min_value=1), coerce=True),
                "subtotal": pa.Column(float, pa.Check.ge(0.0), coerce=True),
                "total": pa.Column(float, pa.Check.ge(0.0), coerce=True),
                "paid_amount": pa.Column(float, pa.Check.ge(0.0), coerce=True),
                "_dq_status": pa.Column(str, pa.Check.isin(ALLOWED_DQ_STATUSES), coerce=True),
            },
            strict=False,
        ),
        "invoice_items": pa.DataFrameSchema(
            {
                "id": pa.Column(int, pa.Check.gt(0), unique=True, coerce=True),
                "invoice_id": pa.Column("Int64", nullable=True, coerce=True),
                "quantity": pa.Column(float, pa.Check.gt(0.0), coerce=True),
                "unit_sale_price": pa.Column(float, pa.Check.ge(0.0), coerce=True),
                "unit_cost_price": pa.Column(float, pa.Check.ge(0.0), coerce=True),
                "line_total": pa.Column(float, pa.Check.ge(0.0), coerce=True),
                "_dq_status": pa.Column(str, pa.Check.isin(ALLOWED_DQ_STATUSES), coerce=True),
            },
            strict=False,
        ),
        "payments": pa.DataFrameSchema(
            {
                "id": pa.Column(int, pa.Check.gt(0), unique=True, coerce=True),
                "amount": pa.Column(float, pa.Check.gt(0.0), coerce=True),
                "method": pa.Column(str, pa.Check.isin(CANONICAL_PAYMENT_METHODS), coerce=True),
                "_dq_status": pa.Column(str, pa.Check.isin(ALLOWED_DQ_STATUSES), coerce=True),
            },
            strict=False,
        ),
        "expenses": pa.DataFrameSchema(
            {
                "id": pa.Column(int, pa.Check.gt(0), unique=True, coerce=True),
                "amount": pa.Column(float, pa.Check.ge(0.0), coerce=True),
                "method": pa.Column(str, pa.Check.isin(CANONICAL_PAYMENT_METHODS), coerce=True),
                "_dq_status": pa.Column(str, pa.Check.isin(ALLOWED_DQ_STATUSES), coerce=True),
            },
            strict=False,
        ),
    }


def _sanitize_schema_errors(
    exc: pa_errors.SchemaError | pa_errors.SchemaErrors,
) -> list[ContractViolationSummary]:
    """Extract column, check name, and count from Pandera errors without raw cell values."""
    counts: Counter[tuple[str | None, str]] = Counter()
    errors_list = exc.schema_errors if isinstance(exc, pa_errors.SchemaErrors) else [exc]
    for err in errors_list:
        col = getattr(getattr(err, "schema", None), "name", None)
        col_name = str(col) if col is not None and not str(col).startswith("DataFrameSchema") else None
        check = getattr(err, "check", None)
        check_name = str(getattr(check, "name", None) or getattr(err, "reason_code", "schema_violation"))
        fc = getattr(err, "failure_cases", None)
        n_fail = len(fc) if hasattr(fc, "__len__") and not isinstance(fc, (str, bytes)) else 1
        counts[(col_name, check_name)] += max(n_fail, 1)

    if not counts and isinstance(exc, pa_errors.SchemaErrors):
        fc = getattr(exc, "failure_cases", None)
        if isinstance(fc, pd.DataFrame) and not fc.empty and "check" in fc.columns:
            for _, row in fc.iterrows():
                col_v = row.get("column")
                counts[(str(col_v) if pd.notna(col_v) else None, str(row.get("check")))] += 1

    if not counts:
        counts[(None, type(exc).__name__)] = 1

    return [
        ContractViolationSummary(column=col_n, check_name=chk_n, failure_count=cnt)
        for (col_n, chk_n), cnt in sorted(counts.items(), key=lambda item: (item[0][0] or "", item[0][1]))
    ]


def validate_dataframe_contract(
    schema_name: str,
    table_name: str,
    df: pd.DataFrame,
    contract: pa.DataFrameSchema,
    *,
    raise_on_failure: bool = False,
) -> PanderaTableValidationResult:
    """Validate an in-memory DataFrame against a Pandera contract cleanly with zero PII leaks."""
    try:
        contract.validate(df, lazy=True)
        return PanderaTableValidationResult(
            schema_name=schema_name,
            table_name=table_name,
            rows_checked=len(df),
            passed=True,
        )
    except (pa_errors.SchemaError, pa_errors.SchemaErrors) as exc:
        if raise_on_failure:
            raise
        violations = _sanitize_schema_errors(exc)
        return PanderaTableValidationResult(
            schema_name=schema_name,
            table_name=table_name,
            rows_checked=len(df),
            passed=False,
            violations=violations,
            error=f"{len(violations)} Pandera contract violation group(s)",
        )


def _fetch_table_dataframe(session: Session, schema_name: str, table_name: str) -> pd.DataFrame:
    q_s, q_t = quote_ident(schema_name), quote_ident(table_name)
    rows = session.execute(text(f"SELECT * FROM {q_s}.{q_t}")).mappings().all()
    if not rows:
        cols = list(session.execute(text(f"SELECT * FROM {q_s}.{q_t} WHERE FALSE")).keys())
        return pd.DataFrame(columns=cols)
    return pd.DataFrame([dict(r) for r in rows])


def _run_pandera_suite(
    session: Session,
    staging_schema: str,
    analytics_schema: str,
) -> list[PanderaTableValidationResult]:
    results: list[PanderaTableValidationResult] = []
    for table_name, contract in build_staging_contracts().items():
        try:
            with session.begin_nested():
                df = _fetch_table_dataframe(session, staging_schema, table_name)
            results.append(validate_dataframe_contract(staging_schema, table_name, df, contract))
        except Exception as exc:  # noqa: BLE001
            results.append(
                PanderaTableValidationResult(
                    schema_name=staging_schema,
                    table_name=table_name,
                    rows_checked=0,
                    passed=False,
                    error=f"Contract read error: {type(exc).__name__}",
                )
            )

    analytics_contracts = build_analytics_contracts()
    for table_name in ANALYTICS_TABLE_ORDER:
        contract = analytics_contracts[table_name]
        try:
            with session.begin_nested():
                df = _fetch_table_dataframe(session, analytics_schema, table_name)
            results.append(validate_dataframe_contract(analytics_schema, table_name, df, contract))
        except Exception as exc:  # noqa: BLE001
            results.append(
                PanderaTableValidationResult(
                    schema_name=analytics_schema,
                    table_name=table_name,
                    rows_checked=0,
                    passed=False,
                    error=f"Contract read error: {type(exc).__name__}",
                )
            )
    return results


# ---------------------------------------------------------------------------
# Historical Data Integrity & SQL Business-Rule Assertions
# ---------------------------------------------------------------------------
def check_historical_integrity(
    session: Session,
    *,
    source_schema: str = "raw",
    staging_schema: str = "staging",
    analytics_schema: str = "analytics",
) -> HistoricalIntegrityCheck:
    """
    Prove zero rows dropped `raw -> staging` and zero price/amount mutations
    across `raw`, `staging`, and `analytics`.
    """
    raw_s = quote_ident(source_schema)
    stg_s = quote_ident(staging_schema)
    ana_s = quote_ident(analytics_schema)

    try:
        with session.begin_nested():
            raw_meta = inspect_schema(schema=source_schema, session=session)
            stg_meta = inspect_schema(schema=staging_schema, session=session)

            tables_checked = len(raw_meta.tables)
            row_mismatches = [
                t
                for t, tm in raw_meta.tables.items()
                if t not in stg_meta.tables or stg_meta.tables[t].row_count != tm.row_count
            ]

            raw_stg_item_diffs = int(
                session.execute(
                    text(
                        f"SELECT COUNT(*) FROM {raw_s}.invoice_items r "
                        f"FULL OUTER JOIN {stg_s}.invoice_items s ON r.id = s.id "
                        "WHERE r.id IS NULL OR s.id IS NULL "
                        "OR r.invoice_id IS DISTINCT FROM s.invoice_id "
                        "OR r.unit_sale_price IS DISTINCT FROM s.unit_sale_price "
                        "OR r.unit_cost_price IS DISTINCT FROM s.unit_cost_price "
                        "OR r.quantity IS DISTINCT FROM s.quantity "
                        "OR r.line_total IS DISTINCT FROM s.line_total"
                    )
                ).scalar_one()
            )
            raw_stg_inv_diffs = int(
                session.execute(
                    text(
                        f"SELECT COUNT(*) FROM {raw_s}.invoices r "
                        f"FULL OUTER JOIN {stg_s}.invoices s ON r.id = s.id "
                        "WHERE r.id IS NULL OR s.id IS NULL "
                        "OR r.subtotal IS DISTINCT FROM s.subtotal "
                        "OR r.discount_value IS DISTINCT FROM s.discount_value "
                        "OR r.discount_amount IS DISTINCT FROM s.discount_amount "
                        "OR r.shipping_price IS DISTINCT FROM s.shipping_price "
                        "OR r.total IS DISTINCT FROM s.total "
                        "OR r.paid_amount IS DISTINCT FROM s.paid_amount "
                        "OR r.remaining_amount IS DISTINCT FROM s.remaining_amount"
                    )
                ).scalar_one()
            )

            raw_ana_item_diffs = int(
                session.execute(
                    text(
                        f"SELECT COUNT(*) FROM {raw_s}.invoice_items r "
                        f"FULL OUTER JOIN {ana_s}.fact_invoice_items a ON r.id = a.raw_item_id "
                        f"LEFT JOIN {ana_s}.fact_invoices p ON a.invoice_id = p.invoice_id "
                        "WHERE r.id IS NULL OR a.raw_item_id IS NULL "
                        "OR (r.invoice_id IS NOT NULL AND p.invoice_id IS NULL) "
                        "OR r.invoice_id IS DISTINCT FROM p.raw_invoice_id "
                        "OR r.unit_sale_price IS DISTINCT FROM a.unit_sale_price "
                        "OR r.unit_cost_price IS DISTINCT FROM a.unit_cost_price "
                        "OR r.quantity IS DISTINCT FROM a.quantity "
                        "OR r.line_total IS DISTINCT FROM a.line_total"
                    )
                ).scalar_one()
            )
            raw_ana_inv_diffs = int(
                session.execute(
                    text(
                        f"SELECT COUNT(*) FROM {raw_s}.invoices r "
                        f"FULL OUTER JOIN {ana_s}.fact_invoices a ON r.id = a.raw_invoice_id "
                        "WHERE r.id IS NULL OR a.raw_invoice_id IS NULL "
                        "OR r.subtotal IS DISTINCT FROM a.subtotal "
                        "OR ROUND(COALESCE(r.discount_value, 0)::numeric, 2) IS DISTINCT FROM a.discount_value "
                        "OR r.discount_amount IS DISTINCT FROM a.discount_amount "
                        "OR r.shipping_price IS DISTINCT FROM a.shipping_price "
                        "OR r.total IS DISTINCT FROM a.total "
                        "OR r.paid_amount IS DISTINCT FROM a.paid_amount "
                        "OR r.remaining_amount IS DISTINCT FROM a.remaining_amount"
                    )
                ).scalar_one()
            )
            raw_ana_item_dup_diffs = int(
                session.execute(
                    text(
                        f"SELECT COUNT(*) FROM ("
                        f"  SELECT raw_item_id FROM {ana_s}.fact_invoice_items "
                        "  GROUP BY raw_item_id HAVING COUNT(*) != 1"
                        ") dup_items"
                    )
                ).scalar_one()
            )
            raw_ana_inv_dup_diffs = int(
                session.execute(
                    text(
                        f"SELECT COUNT(*) FROM ("
                        f"  SELECT raw_invoice_id FROM {ana_s}.fact_invoices "
                        "  GROUP BY raw_invoice_id HAVING COUNT(*) != 1"
                        ") dup_invs"
                    )
                ).scalar_one()
            )

            raw_inv_sum = Decimal(
                session.execute(text(f"SELECT COALESCE(SUM(total), 0) FROM {raw_s}.invoices")).scalar_one()
            )
            stg_inv_sum = Decimal(
                session.execute(text(f"SELECT COALESCE(SUM(total), 0) FROM {stg_s}.invoices")).scalar_one()
            )
            ana_inv_sum = Decimal(
                session.execute(text(f"SELECT COALESCE(SUM(total), 0) FROM {ana_s}.fact_invoices")).scalar_one()
            )

            raw_line_sum = Decimal(
                session.execute(text(f"SELECT COALESCE(SUM(line_total), 0) FROM {raw_s}.invoice_items")).scalar_one()
            )
            stg_line_sum = Decimal(
                session.execute(text(f"SELECT COALESCE(SUM(line_total), 0) FROM {stg_s}.invoice_items")).scalar_one()
            )
            ana_line_sum = Decimal(
                session.execute(
                    text(f"SELECT COALESCE(SUM(line_total), 0) FROM {ana_s}.fact_invoice_items")
                ).scalar_one()
            )
    except SQLAlchemyError as exc:
        return HistoricalIntegrityCheck(
            tables_checked=0,
            row_count_parity_ok=False,
            raw_staging_price_diffs=None,
            raw_analytics_price_diffs=None,
            raw_invoice_sum=None,
            staging_invoice_sum=None,
            analytics_invoice_sum=None,
            raw_line_sum=None,
            staging_line_sum=None,
            analytics_line_sum=None,
            passed=False,
            error=f"Query failed: {type(exc).__name__}",
        )

    raw_staging_diffs = raw_stg_item_diffs + raw_stg_inv_diffs
    raw_analytics_diffs = (
        raw_ana_item_diffs + raw_ana_inv_diffs + raw_ana_item_dup_diffs + raw_ana_inv_dup_diffs
    )
    sums_match = (
        raw_inv_sum == stg_inv_sum == ana_inv_sum
        and raw_line_sum == stg_line_sum == ana_line_sum
    )
    passed = (
        not row_mismatches
        and raw_staging_diffs == 0
        and raw_analytics_diffs == 0
        and sums_match
    )
    return HistoricalIntegrityCheck(
        tables_checked=tables_checked,
        row_count_parity_ok=not row_mismatches,
        raw_staging_price_diffs=raw_staging_diffs,
        raw_analytics_price_diffs=raw_analytics_diffs,
        raw_invoice_sum=raw_inv_sum,
        staging_invoice_sum=stg_inv_sum,
        analytics_invoice_sum=ana_inv_sum,
        raw_line_sum=raw_line_sum,
        staging_line_sum=stg_line_sum,
        analytics_line_sum=ana_line_sum,
        passed=passed,
    )


def run_sql_validation_checks(
    session: Session,
    *,
    staging_schema: str = "staging",
    analytics_schema: str = "analytics",
) -> list[SQLRuleCheckResult]:
    """Execute SQL Completeness, Validity, Uniqueness, and Consistency assertions with savepoint recovery."""
    stg = quote_ident(staging_schema)
    ana = quote_ident(analytics_schema)

    def _scalar_int(sql: str) -> int:
        return int(session.execute(text(sql)).scalar_one() or 0)

    checks: list[SQLRuleCheckResult] = []

    def _run_rule(rule_id: str, category: RuleCategory, description: str, fn: Any) -> None:
        try:
            with session.begin_nested():
                passed, count, detail = fn()
            checks.append(
                SQLRuleCheckResult(
                    rule_id=rule_id,
                    category=category,
                    description=description,
                    passed=passed,
                    violation_count=count,
                    detail=detail,
                )
            )
        except SQLAlchemyError as exc:
            checks.append(
                SQLRuleCheckResult(
                    rule_id=rule_id,
                    category=category,
                    description=description,
                    passed=False,
                    violation_count=1,
                    detail=f"Query failed: {type(exc).__name__}",
                )
            )

    def _comp_populated() -> tuple[bool, int, str]:
        empty_ana_tbls = sum(
            1 for tbl in ANALYTICS_TABLE_ORDER if _scalar_int(f"SELECT COUNT(*) FROM {ana}.{quote_ident(tbl)}") == 0
        )
        return empty_ana_tbls == 0, empty_ana_tbls, f"{11 - empty_ana_tbls}/11 tables populated"

    def _comp_required() -> tuple[bool, int, str]:
        cnt = _scalar_int(
            f"SELECT COUNT(*) FROM {ana}.fact_invoice_items WHERE invoice_id IS NULL OR etl_batch_id = ''"
        ) + _scalar_int(
            f"SELECT COUNT(*) FROM {ana}.fact_invoices WHERE invoice_number = '' OR etl_batch_id = ''"
        )
        return cnt == 0, cnt, f"{cnt} missing required fields"

    def _uniq_dim_dates() -> tuple[bool, int, str]:
        date_span = session.execute(
            text(
                f"SELECT COUNT(*) AS cnt, "
                f"COALESCE((MAX(calendar_date) - MIN(calendar_date)) + 1, 0) AS span "
                f"FROM {ana}.dim_dates"
            )
        ).mappings().one()
        gaps = 0 if int(date_span["cnt"]) > 0 and int(date_span["cnt"]) == int(date_span["span"]) else 1
        return gaps == 0, gaps, f"count={date_span['cnt']} expected_span={date_span['span']}"

    def _val_sales() -> tuple[bool, int, str]:
        neg_items = _scalar_int(
            f"SELECT COUNT(*) FROM {ana}.fact_invoice_items "
            "WHERE line_total < 0 OR unit_sale_price < 0 OR unit_cost_price < 0 OR quantity <= 0"
        )
        neg_invs = _scalar_int(
            f"SELECT COUNT(*) FROM {ana}.fact_invoices "
            "WHERE total < 0 OR subtotal < 0 OR discount_amount < 0 OR paid_amount < 0"
        )
        total = neg_items + neg_invs
        return total == 0, total, f"item_violations={neg_items} invoice_violations={neg_invs}"

    def _val_methods() -> tuple[bool, int, str]:
        invalid = _scalar_int(
            f"SELECT COUNT(*) FROM {stg}.payments "
            "WHERE method IS NOT NULL AND method NOT IN ('cash', 'instapay', 'wallet', 'cod', 'bank_transfer')"
        ) + _scalar_int(
            f"SELECT COUNT(*) FROM {stg}.expenses "
            "WHERE method IS NOT NULL AND method NOT IN ('cash', 'instapay', 'wallet', 'cod', 'bank_transfer')"
        )
        return invalid == 0, invalid, f"{invalid} non-canonical method rows"

    def _val_phones() -> tuple[bool, int, str]:
        violations = 0
        for tbl, col in TIER1_PHONE_TARGETS:
            qt, qc = quote_ident(tbl), quote_ident(col)
            violations += _scalar_int(
                f"SELECT COUNT(*) FROM {stg}.{qt} "
                f"WHERE (_phone_valid IS TRUE AND ({qc} IS NULL OR {qc} !~ '^01[0125][0-9]{{8}}$')) "
                f"OR (_phone_valid IS FALSE AND {qc} IS NOT NULL)"
            )
        return (
            violations == 0,
            violations,
            f"{violations} phone normalization inconsistencies across {len(TIER1_PHONE_TARGETS)} tables",
        )

    def _cons_ref() -> tuple[bool, int, str]:
        orphans = (
            _scalar_int(
                f"SELECT COUNT(*) FROM {ana}.fact_invoices fi LEFT JOIN {ana}.dim_customers dc "
                "ON fi.customer_id = dc.customer_id WHERE fi.customer_id IS NOT NULL AND dc.customer_id IS NULL"
            )
            + _scalar_int(
                f"SELECT COUNT(*) FROM {ana}.fact_invoices fi LEFT JOIN {ana}.dim_branches db "
                "ON fi.branch_id = db.branch_id WHERE fi.branch_id IS NOT NULL AND db.branch_id IS NULL"
            )
            + _scalar_int(
                f"SELECT COUNT(*) FROM {ana}.fact_invoice_items fii LEFT JOIN {ana}.fact_invoices fi "
                "ON fii.invoice_id = fi.invoice_id WHERE fii.invoice_id IS NOT NULL AND fi.invoice_id IS NULL"
            )
            + _scalar_int(
                f"SELECT COUNT(*) FROM {ana}.fact_invoice_items fii LEFT JOIN {ana}.dim_products dp "
                "ON fii.product_id = dp.product_id WHERE fii.product_id IS NOT NULL AND dp.product_id IS NULL"
            )
            + _scalar_int(
                f"SELECT COUNT(*) FROM {ana}.fact_payments fp LEFT JOIN {ana}.fact_invoices fi "
                "ON fp.invoice_id = fi.invoice_id WHERE fp.invoice_id IS NOT NULL AND fi.invoice_id IS NULL"
            )
        )
        return orphans == 0, orphans, f"{orphans} orphan analytics references"

    def _cons_lineage() -> tuple[bool, int, str]:
        gaps = _scalar_int(
            f"SELECT COUNT(*) FROM {ana}.fact_invoices fi "
            "WHERE NOT EXISTS ("
            "  SELECT 1 FROM dq_audit.lineage_links ll "
            "  WHERE ll.batch_id = fi.etl_batch_id "
            "    AND ll.entity_type = 'fact_invoices' "
            "    AND ll.raw_pk = fi.raw_invoice_id::text"
            ")"
        )
        return gaps == 0, gaps, f"{gaps} fact_invoices rows missing lineage"

    _run_rule("SQL_COMP_ANALYTICS_POPULATED", "Completeness", "All 11 star-schema analytics tables are non-empty", _comp_populated)
    _run_rule("SQL_COMP_REQUIRED_FIELDS", "Completeness", "No blank invoice numbers, empty etl_batch_id, or null item invoice_id", _comp_required)
    _run_rule("SQL_UNIQ_CONTINUOUS_DIM_DATES", "Uniqueness", "dim_dates forms a continuous gap-free calendar span", _uniq_dim_dates)
    _run_rule("SQL_VAL_NONNEGATIVE_SALES", "Validity", "No negative line totals, invoice totals, prices, or non-positive quantities", _val_sales)
    _run_rule("SQL_VAL_CANONICAL_PAYMENT_METHODS", "Validity", "Staging payments & expenses use only canonical payment method codes", _val_methods)
    _run_rule("SQL_VAL_TIER1_PHONES", "Validity", "Valid staging phones match ^01[0125]\\d{8}$ and invalid placeholders are nulled", _val_phones)
    _run_rule("SQL_CONS_ANALYTICS_REFERENTIAL", "Consistency", "Zero orphan foreign keys across analytics fact-to-dimension & fact-to-fact joins", _cons_ref)
    _run_rule("SQL_CONS_LINEAGE_COVERAGE", "Consistency", "Every analytics.fact_invoices row has an auditable dq_audit.lineage_links record", _cons_lineage)

    return checks


# ---------------------------------------------------------------------------
# Before vs After Diagnostic Comparator
# ---------------------------------------------------------------------------
def compare_before_after_diagnosis(
    before_report: DiagnosisReport,
    after_report: DiagnosisReport,
) -> BeforeAfterComparison:
    """
    Compare pre-repair (`raw`) vs post-repair (`staging`) diagnostics.

    Distinguishes original business-schema columns from ETL-added enrichment columns
    (`name_normalized`, `_canonical_product_name`, etc.), tracks Tier-1 target cleanup
    (`TIER1_ARABIC_TEXT_TARGETS` + dirty phone strings), accounts for corrupt phones
    safely nulled to `EMPTY_OR_NULL`, and flags any true regression.
    """
    before_report.sync_counts()
    after_report.sync_counts()

    def _is_raw_col_issue(issue_col: str | None) -> bool:
        return not (issue_col and (issue_col in _ENRICHMENT_COLUMNS or issue_col.startswith("_")))

    def _issue_identity(issue: DQIssue) -> tuple[str, str, str, str]:
        rec = str(issue.record_id) if issue.record_id is not None else ""
        return (issue.issue_code, issue.table_name or "", issue.column_name or "", rec)

    def _phone_record_key(issue: DQIssue) -> tuple[str, str, str]:
        rec = str(issue.record_id) if issue.record_id is not None else ""
        return (issue.table_name or "", issue.column_name or "", rec)

    before_by_code: Counter[str] = Counter(i.issue_code for i in before_report.issues)
    before_keys: Counter[tuple[str, str, str, str]] = Counter()
    dirty_before_phone_keys: Counter[tuple[str, str, str]] = Counter()

    after_raw_by_code: Counter[str] = Counter()
    after_total_by_code: Counter[str] = Counter()
    after_raw_keys: Counter[tuple[str, str, str, str]] = Counter()
    dirty_after_phone_keys: Counter[tuple[str, str, str]] = Counter()

    code_dim: dict[str, str] = {}
    code_tier: dict[str, str] = {}

    for issue in before_report.issues:
        code_dim.setdefault(issue.issue_code, issue.dimension)
        code_tier.setdefault(issue.issue_code, issue.repair_tier)
        before_keys[_issue_identity(issue)] += 1
        if issue.issue_code in _DIRTY_PHONE_FORMAT_CODES:
            dirty_before_phone_keys[_phone_record_key(issue)] += 1

    after_raw_total = 0
    tier1_after_raw = 0
    for issue in after_report.issues:
        after_total_by_code[issue.issue_code] += 1
        code_dim.setdefault(issue.issue_code, issue.dimension)
        code_tier.setdefault(issue.issue_code, issue.repair_tier)
        if _is_raw_col_issue(issue.column_name):
            after_raw_by_code[issue.issue_code] += 1
            after_raw_total += 1
            after_raw_keys[_issue_identity(issue)] += 1
            if issue.issue_code in _DIRTY_PHONE_FORMAT_CODES:
                dirty_after_phone_keys[_phone_record_key(issue)] += 1
            if issue.repair_tier == "Tier 1 Auto":
                tier1_after_raw += 1

    # Scoped Tier-1 cleanup metrics: dirty phone strings + Tier-1 Arabic text targets
    tier1_scoped_before = sum(before_by_code[c] for c in _DIRTY_PHONE_FORMAT_CODES)
    tier1_scoped_remaining = sum(after_raw_by_code[c] for c in _DIRTY_PHONE_FORMAT_CODES)

    for issue in before_report.issues:
        if issue.issue_code in _TIER1_ARABIC_CLEAN_CODES and (issue.table_name, issue.column_name) in _TIER1_ARABIC_TARGET_PAIRS:
            tier1_scoped_before += 1
    for issue in after_report.issues:
        if issue.issue_code in _TIER1_ARABIC_CLEAN_CODES and (issue.table_name, issue.column_name) in _TIER1_ARABIC_TARGET_PAIRS:
            tier1_scoped_remaining += 1

    # Match newly observed findings against exact prior finding identities before code aggregation
    resolved_dirty_phone_record_keys = dirty_before_phone_keys - dirty_after_phone_keys
    new_raw_keys = after_raw_keys - before_keys
    shifted_nulled_by_code: Counter[str] = Counter()
    new_regressions_by_code: Counter[str] = Counter()

    for (code, tbl, col, rec), cnt in new_raw_keys.items():
        if code == "EMPTY_OR_NULL" and rec != "":
            avail = resolved_dirty_phone_record_keys[(tbl, col, rec)]
            matched = min(cnt, avail)
            if matched > 0:
                resolved_dirty_phone_record_keys[(tbl, col, rec)] -= matched
                shifted_nulled_by_code[code] += matched
            unmatched = cnt - matched
            if unmatched > 0:
                new_regressions_by_code[code] += unmatched
        else:
            new_regressions_by_code[code] += cnt

    deltas: list[IssueCodeDelta] = []
    regressions = 0
    for code in sorted(set(before_by_code) | set(after_total_by_code)):
        b_cnt = before_by_code[code]
        a_raw = after_raw_by_code[code]
        a_tot = after_total_by_code[code]
        resolved = max(0, b_cnt - a_raw)
        net = a_raw - b_cnt
        reg_cnt = new_regressions_by_code[code]

        if reg_cnt > 0:
            status: DeltaStatus = "REGRESSION"
            regressions += reg_cnt
        elif code == "EMPTY_OR_NULL" and shifted_nulled_by_code[code] > 0:
            status = "SHIFTED_NULLED"
        elif a_raw == 0 and b_cnt > 0:
            status = "RESOLVED"
        elif net < 0:
            status = "PARTIALLY_RESOLVED"
        elif net == 0 and a_tot > a_raw:
            status = "ENRICHMENT_ARTIFACT"
        else:
            status = "UNCHANGED_JUSTIFIED"

        deltas.append(
            IssueCodeDelta(
                issue_code=code,
                dimension=code_dim[code],
                repair_tier=code_tier[code],
                before_count=b_cnt,
                after_raw_columns_count=a_raw,
                after_total_count=a_tot,
                resolved_count=resolved,
                net_delta=net,
                status=status,
                justification=_ISSUE_JUSTIFICATIONS.get(
                    code,
                    "Residual item flagged in staging/dq_audit without altering immutable historical source facts.",
                ),
            )
        )

    return BeforeAfterComparison(
        before_schema=before_report.schema_name,
        after_schema=after_report.schema_name,
        before_total_issues=before_report.total_issues,
        after_total_issues=after_report.total_issues,
        after_raw_column_issues=after_raw_total,
        tier1_before=before_report.counts_by_tier.get("Tier 1 Auto", 0),
        tier1_after=after_report.counts_by_tier.get("Tier 1 Auto", 0),
        tier1_after_raw_columns=tier1_after_raw,
        tier1_scoped_before=tier1_scoped_before,
        tier1_scoped_remaining=tier1_scoped_remaining,
        regressions_detected=regressions,
        counts_by_dimension_before=dict(before_report.counts_by_dimension),
        counts_by_dimension_after=dict(after_report.counts_by_dimension),
        counts_by_tier_before=dict(before_report.counts_by_tier),
        counts_by_tier_after=dict(after_report.counts_by_tier),
        issue_deltas=deltas,
    )


# ---------------------------------------------------------------------------
# Report Renderers & Exporters (Zero PII)
# ---------------------------------------------------------------------------
def _md_cell(value: str) -> str:
    return value.replace("\r", " ").replace("\n", " ").replace("|", r"\|")


def _fmt_diff(val: int | None) -> str:
    return f"{val:,}" if val is not None else "UNAVAILABLE"


def _fmt_money(val: Decimal | None) -> str:
    return f"{val:,.2f}" if val is not None else "UNAVAILABLE"


def _sum_status(a: Decimal | None, b: Decimal | None, c: Decimal | None) -> str:
    if a is None or b is None or c is None:
        return "UNAVAILABLE"
    return "MATCH" if a == b == c else "MISMATCH"


def render_validation_markdown(report: ValidationReport) -> str:
    """Render detailed post-repair validation & before/after comparison Markdown report."""
    comp = report.comparison
    hist = report.historical_integrity
    verdict = "PASS" if report.passed else "FAIL"
    hist_summary = (
        f"UNAVAILABLE ({hist.error})"
        if hist.error
        else f"diffs: raw-staging={_fmt_diff(hist.raw_staging_price_diffs)}, raw-analytics={_fmt_diff(hist.raw_analytics_price_diffs)}"
    )

    lines: list[str] = [
        f"# Post-Repair Data Quality Validation Report (`{report.source_schema}` -> `{report.staging_schema}` -> `{report.analytics_schema}`)",
        "",
        f"*Generated by `data_quality/validator.py` on `{report.validated_at.isoformat()}` — metrics, contract checks, and rule summaries only (zero PII).*",
        "",
        f"## Validation Verdict: **{verdict}**",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Source / Staging / Analytics | `{report.source_schema}` / `{report.staging_schema}` / `{report.analytics_schema}` |",
        f"| Overall Status | **{verdict}** |",
        f"| Pandera Contracts Passed | {sum(1 for r in report.pandera_results if r.passed)}/{len(report.pandera_results)} |",
        f"| SQL Assertions Passed | {sum(1 for c in report.sql_checks if c.passed)}/{len(report.sql_checks)} |",
        f"| Historical Price Integrity | **{'VERIFIED' if hist.passed else 'FAILED'}** ({hist_summary}) |",
        f"| Tier-1 Targeted Scope | {comp.tier1_scoped_before} -> {comp.tier1_scoped_remaining} remaining |",
        f"| Tier-1 Overall (source cols) | {comp.tier1_before:,} -> {comp.tier1_after_raw_columns:,} |",
        f"| Regressions Detected | {comp.regressions_detected} |",
        f"| Duration | {report.duration_seconds:.2f}s |",
        "",
        "## Historical Price & Financial Parity Proof",
        "",
        "| Metric | `raw` | `staging` | `analytics` | Status |",
        "|---|---:|---:|---:|---|",
        (
            f"| `invoices.total` SUM | {_fmt_money(hist.raw_invoice_sum)} | {_fmt_money(hist.staging_invoice_sum)} | "
            f"{_fmt_money(hist.analytics_invoice_sum)} | {_sum_status(hist.raw_invoice_sum, hist.staging_invoice_sum, hist.analytics_invoice_sum)} |"
        ),
        (
            f"| `invoice_items.line_total` SUM | {_fmt_money(hist.raw_line_sum)} | {_fmt_money(hist.staging_line_sum)} | "
            f"{_fmt_money(hist.analytics_line_sum)} | {_sum_status(hist.raw_line_sum, hist.staging_line_sum, hist.analytics_line_sum)} |"
        ),
        "",
        "## Pandera Contract Validation",
        "",
        "| Schema | Table | Rows | Status | Violations |",
        "|---|---|---:|---|---:|",
    ]
    for r in report.pandera_results:
        cnt = sum(v.failure_count for v in r.violations)
        lines.append(
            f"| `{_md_cell(r.schema_name)}` | `{_md_cell(r.table_name)}` | {r.rows_checked:,} | "
            f"{'PASS' if r.passed else 'FAIL'} | {cnt} |"
        )

    lines.extend(["", "## SQL Business-Rule Assertions", "", "| Rule ID | Category | Status | Violations | Detail |", "|---|---|---|---:|---|"])
    for c in report.sql_checks:
        lines.append(
            f"| `{_md_cell(c.rule_id)}` | {c.category} | {'PASS' if c.passed else 'FAIL'} | {c.violation_count} | {_md_cell(c.detail)} |"
        )

    lines.extend(
        [
            "",
            "## Before vs After Issue Breakdown (With Justifications)",
            "",
            "| Issue Code | Dimension | Before (`raw`) | After (raw cols) | After (incl. enrichment) | Status | Justification |",
            "|---|---|---:|---:|---:|---|---|",
        ]
    )
    for d in comp.issue_deltas:
        lines.append(
            f"| `{_md_cell(d.issue_code)}` | `{_md_cell(d.dimension)}` | {d.before_count:,} | "
            f"{d.after_raw_columns_count:,} | {d.after_total_count:,} | `{d.status}` | {_md_cell(d.justification)} |"
        )

    if report.failure_reasons:
        lines.extend(["", "## Gate Failure Reasons", ""])
        for reason in report.failure_reasons:
            lines.append(f"- {_md_cell(reason)}")

    lines.append("")
    return "\n".join(lines)


def render_docs_quality_summary(report: ValidationReport) -> str:
    """Render tracked repository summary `docs/data_quality_report.md` (zero PII)."""
    comp = report.comparison
    hist = report.historical_integrity
    dirty_phone_before = sum(
        d.before_count for d in comp.issue_deltas if d.issue_code in _DIRTY_PHONE_FORMAT_CODES
    )
    dirty_phone_remaining = sum(
        d.after_raw_columns_count for d in comp.issue_deltas if d.issue_code in _DIRTY_PHONE_FORMAT_CODES
    )
    arabic_target_before = max(0, comp.tier1_scoped_before - dirty_phone_before)
    arabic_target_remaining = max(0, comp.tier1_scoped_remaining - dirty_phone_remaining)
    arabic_target_resolved = arabic_target_before - arabic_target_remaining
    parity_label = "0 dropped rows" if hist.row_count_parity_ok else "row-count parity mismatch"
    verdict = "PASSED" if report.passed else "FAILED"
    lines: list[str] = [
        "# Data Quality Remediation & Validation Summary",
        "",
        f"*Validated `{report.source_schema}` -> `{report.staging_schema}` -> `{report.analytics_schema}` on `{report.validated_at.isoformat()}` — aggregate counts and rule checks only, zero PII.*",
        "",
        f"## Validation Gate: **{verdict}**",
        "",
        (
            "- **Pandera Contracts:** "
            f"{sum(1 for r in report.pandera_results if r.passed)}/{len(report.pandera_results)} "
            "schemas passed (`8` staging core tables + `11` analytics star-schema tables)."
        ),
        (
            "- **SQL Business Assertions:** "
            f"{sum(1 for c in report.sql_checks if c.passed)}/{len(report.sql_checks)} "
            "Completeness, Validity, Uniqueness, and Consistency rules passed."
        ),
        (
            f"- **Historical Data Integrity:** `{parity_label}` across {hist.tables_checked} cloned tables; "
            f"`{_fmt_diff(hist.raw_staging_price_diffs)}` raw-to-staging and `{_fmt_diff(hist.raw_analytics_price_diffs)}` "
            f"raw-to-analytics item/invoice price differences (`SUM(invoices.total) = {_fmt_money(hist.analytics_invoice_sum)}`, "
            f"`SUM(invoice_items.line_total) = {_fmt_money(hist.analytics_line_sum)}`)."
            if not hist.error
            else f"- **Historical Data Integrity:** `UNAVAILABLE` ({hist.error})."
        ),
        "",
        "## Key Remediation Improvements (`raw` -> `staging`)",
        "",
        "| Metric | Pre-Repair (`raw`) | Post-Repair (`staging`) | Net Change |",
        "|---|---:|---:|---:|",
        f"| Scoped Tier-1 Target Issues | {comp.tier1_scoped_before:,} | {comp.tier1_scoped_remaining:,} | {comp.tier1_scoped_remaining - comp.tier1_scoped_before:+,} |",
        f"| Dirty / Placeholder Phone Formats | {dirty_phone_before:,} | {dirty_phone_remaining:,} | {dirty_phone_remaining - dirty_phone_before:+,} |",
        (
            f"| Business Text Whitespace / Unicode Cleanups | {arabic_target_resolved:,} resolved in {len(TIER1_ARABIC_TEXT_TARGETS)} target cols "
            f"| {arabic_target_remaining:,} remaining in target cols | {-arabic_target_resolved:+,} |"
        ),
        f"| Overall Tier-1 Issues (Source Cols) | {comp.tier1_before:,} | {comp.tier1_after_raw_columns:,} | {comp.tier1_after_raw_columns - comp.tier1_before:+,} |",
        f"| Unexpected Regressions | — | {comp.regressions_detected} | {comp.regressions_detected} |",
        "",
        "## Metric Scope (read before comparing totals)",
        "",
        (
            f"- **Not a like-for-like total:** the `{comp.before_total_issues:,}` pre-repair figure scans `raw` business "
            f"columns only, while the `{comp.after_total_issues:,}` post-repair figure also scans staging DQ metadata "
            f"columns (`_dq_flags`, `name_normalized`, `_canonical_product_name`, `_matched_product_name`, ...). "
            f"`{comp.after_total_issues - comp.after_raw_column_issues:,}` post-repair hits come from those metadata "
            f"columns; the like-for-like source-column total is `{comp.before_total_issues:,}` -> "
            f"`{comp.after_raw_column_issues:,}` (Tier-1 subset `{comp.tier1_before:,}` -> "
            f"`{comp.tier1_after_raw_columns:,}`)."
        ),
        (
            "- **Tier-2 is human-gated:** AI cluster/manual-match suggestions the validator does not accept are queued in "
            "`dq_audit.review_queue`, so `tier2_product_clusters_resolved` / `tier2_manual_matches_applied` can legitimately "
            "be `0` in a valid run. Product clusters that collapse to one identical normalized name are canonicalized "
            "deterministically and flagged `DUPLICATE_PRODUCT_IDENTICAL_NAME`."
        ),
        "",
        "## Why Remaining Diagnostic Findings Persist Intentionally",
        "",
        (
            "1. **Historical Pricing & Ledger Conservatism:** Existing `SALE_BELOW_COST`, `NEGATIVE_SALE_PRICE`, "
            "`NEGATIVE_COST_PRICE`, `NEGATIVE_AMOUNT`, and `STATISTICAL_OUTLIER` records represent real historical orders, "
            "catalog edge entries, and ledger reversals; values are preserved verbatim and flagged via `_dq_status` / `margin_band`."
        ),
        (
            "2. **Safe Phone Nulling vs Fabrication:** Invalid phone strings (placeholders/masked strings/bad formats) "
            "are never guessed or overwritten with synthetic digits; replacing them with `NULL` (`_phone_valid = FALSE`) "
            + (
                "eliminates invalid-format violations (`0` remaining) and shifts those counts cleanly to `EMPTY_OR_NULL`."
                if dirty_phone_remaining == 0
                else f"leaves `{dirty_phone_remaining:,}` invalid-format phone violation(s) remaining (phone cleanup incomplete)."
            )
        ),
        (
            "3. **Search-Normalized Keys (`name_normalized`):** Tier-1 enrichment adds normalized Arabic search keys "
            "without corrupting original display names; secondary scanner findings on `name_normalized` reflect search normalization, not source regression."
        ),
        (
            "4. **Non-Destructive Human Review Routing:** Duplicate customer clusters, temporal inversions (`UPDATED_BEFORE_CREATED`), "
            "and cancelled orders with positive payments remain in `staging` tagged `TIER3_REVIEW` and logged inside `dq_audit.review_queue`."
        ),
        "",
    ]
    return "\n".join(lines)


def write_validation_excel(report: ValidationReport, xlsx_path: Path) -> Path:
    """Write a multi-sheet styled Excel workbook summarizing P3-T07 validation results."""
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill

    wb = openpyxl.Workbook()
    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
    wrap_align = Alignment(wrap_text=True, vertical="top")

    def _style_header(ws: Any, ncols: int) -> None:
        for col_idx in range(1, ncols + 1):
            cell = ws.cell(row=1, column=col_idx)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = wrap_align

    comp = report.comparison
    hist = report.historical_integrity

    ws_over = wb.active
    ws_over.title = "Overview"
    for row in [
        ["Metric", "Value"],
        ["Validated At", report.validated_at.isoformat()],
        ["Verdict", "PASS" if report.passed else "FAIL"],
        ["Source Schema", report.source_schema],
        ["Staging Schema", report.staging_schema],
        ["Analytics Schema", report.analytics_schema],
        ["Pandera Passed", f"{sum(1 for r in report.pandera_results if r.passed)}/{len(report.pandera_results)}"],
        ["SQL Rules Passed", f"{sum(1 for c in report.sql_checks if c.passed)}/{len(report.sql_checks)}"],
        ["Tier-1 Target Scope Before", comp.tier1_scoped_before],
        ["Tier-1 Target Scope Remaining", comp.tier1_scoped_remaining],
        ["Regressions Detected", comp.regressions_detected],
        ["Raw vs Staging Price Diffs", _fmt_diff(hist.raw_staging_price_diffs)],
        ["Raw vs Analytics Price Diffs", _fmt_diff(hist.raw_analytics_price_diffs)],
        ["Invoices Total Parity", _fmt_money(hist.analytics_invoice_sum)],
        ["Line Total Parity", _fmt_money(hist.analytics_line_sum)],
    ]:
        ws_over.append(row)
    _style_header(ws_over, 2)
    ws_over.column_dimensions["A"].width = 34
    ws_over.column_dimensions["B"].width = 40

    ws_pa = wb.create_sheet("Pandera Contracts")
    ws_pa.append(["Schema", "Table", "Rows Checked", "Status", "Violation Count", "Error"])
    _style_header(ws_pa, 6)
    for r in report.pandera_results:
        ws_pa.append(
            [
                r.schema_name,
                r.table_name,
                r.rows_checked,
                "PASS" if r.passed else "FAIL",
                sum(v.failure_count for v in r.violations),
                r.error or "",
            ]
        )

    ws_sql = wb.create_sheet("SQL Assertions")
    ws_sql.append(["Rule ID", "Category", "Status", "Violations", "Description", "Detail"])
    _style_header(ws_sql, 6)
    for c in report.sql_checks:
        ws_sql.append([c.rule_id, c.category, "PASS" if c.passed else "FAIL", c.violation_count, c.description, c.detail])

    ws_diff = wb.create_sheet("Before vs After")
    ws_diff.append(
        [
            "Issue Code",
            "Dimension",
            "Repair Tier",
            "Before (raw)",
            "After (raw cols)",
            "After (total)",
            "Resolved",
            "Status",
            "Justification",
        ]
    )
    _style_header(ws_diff, 9)
    for d in comp.issue_deltas:
        ws_diff.append(
            [
                d.issue_code,
                d.dimension,
                d.repair_tier,
                d.before_count,
                d.after_raw_columns_count,
                d.after_total_count,
                d.resolved_count,
                d.status,
                d.justification,
            ]
        )

    if report.failure_reasons:
        ws_fail = wb.create_sheet("Failures")
        ws_fail.append(["Reason"])
        _style_header(ws_fail, 1)
        for reason in report.failure_reasons:
            ws_fail.append([reason])

    xlsx_path = Path(xlsx_path)
    xlsx_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{xlsx_path.name}.", suffix=".tmp", dir=xlsx_path.parent)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        wb.save(str(tmp_path))
        os.replace(tmp_path, xlsx_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return xlsx_path


def export_validation_artifacts(
    report: ValidationReport,
    *,
    json_path: Path | None = None,
    markdown_path: Path | None = None,
    xlsx_path: Path | None = None,
    docs_path: Path | None = None,
    write_docs: bool = True,
) -> tuple[Path, Path, Path, Path | None]:
    """Export JSON, Markdown, Excel, and optional tracked `docs/data_quality_report.md`."""
    json_target, md_target = resolve_distinct_export_paths(
        json_path,
        markdown_path,
        DEFAULT_FINAL_JSON_PATH,
        DEFAULT_FINAL_MD_PATH,
    )
    xlsx_target = (xlsx_path or DEFAULT_FINAL_XLSX_PATH).resolve()
    if xlsx_target in (json_target, md_target):
        raise ValueError(f"Excel export path must be distinct from JSON/MD paths: {xlsx_target}")

    docs_target: Path | None = None
    if write_docs:
        docs_target = (docs_path or DEFAULT_DOCS_DQ_REPORT_PATH).resolve()
        if docs_target in (json_target, md_target, xlsx_target):
            raise ValueError(f"Docs export path must be distinct from report paths: {docs_target}")

    atomic_write_text(json_target, report.model_dump_json(indent=2))
    atomic_write_text(md_target, render_validation_markdown(report))
    write_validation_excel(report, xlsx_target)
    if docs_target is not None:
        atomic_write_text(docs_target, render_docs_quality_summary(report))

    return json_target, md_target, xlsx_target, docs_target


# ---------------------------------------------------------------------------
# End-to-End Post-Repair Validator Orchestrator
# ---------------------------------------------------------------------------
@log_execution("data_quality.validator")
def validate_post_repair(
    *,
    session: Session | None = None,
    source_schema: str = "raw",
    staging_schema: str = "staging",
    analytics_schema: str = "analytics",
    before_diagnosis: DiagnosisReport | None = None,
    after_diagnosis: DiagnosisReport | None = None,
    require_consistent_snapshot: bool = True,
) -> ValidationReport:
    """
    Validate post-repair `staging` and star-schema `analytics` against `raw` baseline.

    Strictly read-only: rejects caller sessions with pending ORM state (`new`/`dirty`/`deleted`),
    starts `REPEATABLE READ` on idle sessions (and rolls back that read transaction before
    returning), requires `REPEATABLE READ` / `SERIALIZABLE` for active caller transactions
    unless `require_consistent_snapshot=False`, verifies Pandera contracts, SQL assertions,
    historical price/cardinality parity, diagnostic completeness, and zero regressions.
    """
    src = validate_schema_name(source_schema)
    stg = validate_schema_name(staging_schema)
    ana = validate_schema_name(analytics_schema)
    if len({src, stg, ana}) != 3:
        raise ValueError(
            f"source, staging, and analytics schemas must be distinct, got ({src!r}, {stg!r}, {ana!r})."
        )

    t0 = time.monotonic()

    def _execute(active_session: Session) -> ValidationReport:
        if isinstance(active_session, Session) and (
            active_session.new or active_session.dirty or active_session.deleted
        ):
            raise ValueError(
                "validate_post_repair cannot run on a Session with pending ORM changes "
                "(new/dirty/deleted) because savepoints flush pending ORM state."
            )

        started_tx = False
        in_tx = getattr(active_session, "in_transaction", None)
        is_active_tx = bool(callable(in_tx) and in_tx())
        if not is_active_tx and isinstance(active_session, Session):
            try:
                bind = active_session.get_bind()
                in_conn_tx = getattr(bind, "in_transaction", None)
                if callable(in_conn_tx) and in_conn_tx():
                    is_active_tx = True
            except SQLAlchemyError:
                pass
        if not is_active_tx:
            begin_repeatable_read_sync(active_session)
            started_tx = True
            if isinstance(active_session, Session):
                active_session.execute(text("SET TRANSACTION READ ONLY"))
        elif session is not None and require_consistent_snapshot:
            iso_raw = active_session.execute(text("SHOW transaction_isolation")).scalar()
            iso_norm = str(iso_raw or "").strip().lower()
            if iso_norm not in {"repeatable read", "serializable"}:
                raise ValueError(
                    "Active caller transaction must use REPEATABLE READ or SERIALIZABLE isolation "
                    f"for consistent snapshots (got {iso_raw!r}). Pass require_consistent_snapshot=False "
                    "only when validating uncommitted caller transaction data."
                )

        try:
            pandera_results = _run_pandera_suite(active_session, stg, ana)
            sql_checks = run_sql_validation_checks(
                active_session,
                staging_schema=stg,
                analytics_schema=ana,
            )
            historical = check_historical_integrity(
                active_session,
                source_schema=src,
                staging_schema=stg,
                analytics_schema=ana,
            )

            before_rep = (
                before_diagnosis
                if before_diagnosis is not None
                else run_diagnosis(session=active_session, schema=src)
            )
            after_rep = (
                after_diagnosis
                if after_diagnosis is not None and not require_consistent_snapshot
                else run_diagnosis(session=active_session, schema=stg)
            )
            if before_rep.schema_name != src or after_rep.schema_name != stg:
                raise ValueError(
                    "Diagnosis reports must match the requested schemas: "
                    f"before={before_rep.schema_name!r} expected {src!r}, "
                    f"after={after_rep.schema_name!r} expected {stg!r}."
                )
            comparison = compare_before_after_diagnosis(before_rep, after_rep)

            failure_reasons: list[str] = []
            if before_rep.errors:
                failure_reasons.append(
                    f"Diagnosis incomplete for '{src}': {len(before_rep.errors)} scanner error(s)"
                )
            if after_rep.errors:
                failure_reasons.append(
                    f"Diagnosis incomplete for '{stg}': {len(after_rep.errors)} scanner error(s)"
                )
            for pr in pandera_results:
                if not pr.passed:
                    failure_reasons.append(f"Pandera failed: {pr.schema_name}.{pr.table_name} ({pr.error})")
            for chk in sql_checks:
                if not chk.passed:
                    failure_reasons.append(f"SQL assertion failed: {chk.rule_id} ({chk.detail})")
            if not historical.passed:
                hist_detail = (
                    historical.error
                    if historical.error
                    else (
                        f"raw-stg diffs={historical.raw_staging_price_diffs}, "
                        f"raw-ana diffs={historical.raw_analytics_price_diffs}, parity={historical.row_count_parity_ok}"
                    )
                )
                failure_reasons.append(f"Historical integrity failed: {hist_detail}")
            if comparison.tier1_scoped_remaining > 0:
                failure_reasons.append(
                    f"Targeted Tier-1 issues still remain: {comparison.tier1_scoped_remaining}"
                )
            if comparison.tier1_after_raw_columns > comparison.tier1_before:
                failure_reasons.append(
                    f"Overall Tier-1 issues increased: {comparison.tier1_before} -> {comparison.tier1_after_raw_columns}"
                )
            if comparison.regressions_detected > 0:
                failure_reasons.append(
                    f"Diagnostic regressions detected: {comparison.regressions_detected}"
                )

            return ValidationReport(
                source_schema=src,
                staging_schema=stg,
                analytics_schema=ana,
                duration_seconds=round(time.monotonic() - t0, 4),
                passed=len(failure_reasons) == 0,
                pandera_results=pandera_results,
                sql_checks=sql_checks,
                historical_integrity=historical,
                comparison=comparison,
                failure_reasons=failure_reasons,
            )
        finally:
            if session is not None and started_tx:
                active_session.rollback()

    if session is not None:
        return _execute(session)
    with get_session() as read_session:
        return _execute(read_session)


# ---------------------------------------------------------------------------
# CLI Entry Point (`python -m data_quality.validator`)
# ---------------------------------------------------------------------------
def _cli_main() -> int:
    setup_logging()
    parser = argparse.ArgumentParser(
        description="P3-T07: Run post-repair Pandera & SQL validation and generate DQ reports."
    )
    parser.add_argument("--source", default="raw", help="Source schema (default: raw)")
    parser.add_argument("--staging", default="staging", help="Staging schema (default: staging)")
    parser.add_argument("--analytics", default="analytics", help="Analytics schema (default: analytics)")
    parser.add_argument("--json-out", default=str(DEFAULT_FINAL_JSON_PATH), help="JSON output path")
    parser.add_argument("--md-out", default=str(DEFAULT_FINAL_MD_PATH), help="Markdown output path")
    parser.add_argument("--xlsx-out", default=str(DEFAULT_FINAL_XLSX_PATH), help="Excel output path")
    parser.add_argument("--docs-out", default=str(DEFAULT_DOCS_DQ_REPORT_PATH), help="Tracked docs summary path")
    parser.add_argument("--no-docs", action="store_true", help="Skip updating docs/data_quality_report.md")
    args = parser.parse_args()

    try:
        report = validate_post_repair(
            source_schema=args.source,
            staging_schema=args.staging,
            analytics_schema=args.analytics,
        )
        export_validation_artifacts(
            report,
            json_path=Path(args.json_out),
            markdown_path=Path(args.md_out),
            xlsx_path=Path(args.xlsx_out),
            docs_path=Path(args.docs_out),
            write_docs=not args.no_docs,
        )
    except ValueError as exc:
        logger.error("Validation CLI argument error: %s", exc)
        return 2
    except Exception:
        logger.exception("Post-repair validation failed unexpectedly")
        return 1

    return 0 if report.passed else 1


if __name__ == "__main__":
    sys.exit(_cli_main())
