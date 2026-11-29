# data_quality/rules/completeness.py
"""
P2-T05 (Part 2): Completeness, Conditional Null, Temporal Bounds, Code Variant & Range Audit.

Read-only non-mutating diagnostics covering:
1. Column completeness classified into `mandatory`, `conditional`, and `optional`
   tiers (null counts, blank string counts on mandatory text fields, missing %).
2. Conditional null invariants (e.g., `cancelled_at` / `cancelled_by_id` allowed NULL
   when `status != 'CANCELLED'`, flagged when `status == 'CANCELLED'`).
3. Temporal bounds (`updated_at >= created_at`, no impossible future event timestamps).
4. Code / payment-method / status standardization variants (`"Cash"` vs `"cash"` vs `"كاش"`).
5. Numeric range & margin checks (`quantity > 0`, `cost_price >= 0`, `sale_price >= 0`,
   `amount >= 0`, `sale_price >= cost_price`).
"""

from __future__ import annotations

import argparse
import math
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator
from sqlalchemy import text
from sqlalchemy.orm import Session

from config.logging_config import get_logger, log_execution, setup_logging
from config.settings import PROJECT_ROOT
from data_quality.rules._audit_common import (
    classify_scan_error,
    execute_in_savepoint,
    format_safe_record_id,
    is_sensitive_pk_column,
    quote_ident,
    redact_pk_value,
    resolve_distinct_export_paths,
    resolve_row_key_columns,
    sort_key_mixed_id,
    sql_blank_text_expr,
    validate_non_negative_param,
)
from db.connection import get_app_session
from db.inspector import (
    SchemaMetadata,
    TableMetadata,
    atomic_write_text,
    inspect_schema,
)
from db.queries import begin_repeatable_read_sync, validate_schema_name

logger = get_logger(__name__)

DEFAULT_COMPLETENESS_JSON_PATH = PROJECT_ROOT / "reports" / "dq_completeness.json"
DEFAULT_COMPLETENESS_MD_PATH = PROJECT_ROOT / "reports" / "dq_completeness.md"

_TEXT_DATA_TYPES = frozenset({"character varying", "text", "character"})
_VARIANT_SPACE_RE = re.compile(r"[\s_\-]+")
_ALEF_NORM_RE = re.compile(r"[أإآٱ]")
_YA_NORM_RE = re.compile(r"[ى]")

RequirementLevel = Literal["mandatory", "conditional", "optional"]
TemporalIssueCode = Literal[
    "UPDATED_BEFORE_CREATED",
    "FUTURE_TIMESTAMP",
]
RangeIssueCode = Literal[
    "NON_POSITIVE_QUANTITY",
    "NEGATIVE_COST_PRICE",
    "NEGATIVE_SALE_PRICE",
    "NEGATIVE_AMOUNT",
    "SALE_BELOW_COST",
]
RepairTier = Literal["Tier 1 Auto", "Tier 2 AI-Assist", "Tier 3 Human"]

# Domain-mandatory columns (checked for both NULL and blank strings when text)
DOMAIN_MANDATORY_COLUMNS: frozenset[tuple[str, str]] = frozenset(
    {
        ("branches", "name"),
        ("customers", "name"),
        ("expenses", "reason"),
        ("expenses", "branch_id"),
        ("invoices", "number"),
        ("invoices", "customer_id"),
        ("invoices", "sales_person_id"),
        ("invoices", "branch_id"),
        ("invoice_items", "product_name"),
        ("invoice_items", "quantity"),
        ("invoice_items", "unit_sale_price"),
        ("invoice_items", "unit_cost_price"),
        ("manual_product_suggestions", "name"),
        ("partners", "name"),
        ("payments", "receipt_number"),
        ("payments", "amount"),
        ("payments", "method"),
        ("products", "sku"),
        ("products", "name"),
        ("products", "category_id"),
        ("products", "sale_price"),
        ("products", "cost_price"),
        ("sales_people", "name"),
        ("supplier_importers", "name"),
        ("users", "email"),
        ("users", "full_name"),
    }
)

CONDITIONAL_COLUMN_DESCRIPTIONS: dict[tuple[str, str], str] = {
    ("invoices", "cancelled_at"): "Required when status == 'CANCELLED'",
    ("invoices", "cancelled_by_id"): "Required when status == 'CANCELLED'",
    ("invoices", "cancel_reason"): "Required non-blank when status == 'CANCELLED'",
    ("invoices", "supplier_id"): "Required when is_supplier_importer == True",
    ("invoices", "shipping_address"): "Required non-blank when shipping_required == True",
    ("invoices", "shipping_status"): "Required when shipping_required == True",
    ("invoice_items", "price_reviewed_by_id"): "Required when price_review_status == 'reviewed'",
    ("invoice_items", "price_reviewed_at"): "Required when price_review_status == 'reviewed'",
    (
        "invoice_items",
        "price_review_original_price",
    ): "Required when price_override_reason is non-empty",
    ("manual_product_suggestions", "product_id"): "Required when status in ('matched', 'approved')",
    (
        "manual_product_suggestions",
        "reviewed_by_id",
    ): "Required when status in ('approved', 'superseded')",
    (
        "manual_product_suggestions",
        "reviewed_at",
    ): "Required when status in ('approved', 'superseded')",
}

# Canonical bilingual normalization map for code/method/status variant detection
CANONICAL_CODE_ALIASES: dict[str, str] = {
    "cash": "cash",
    "كاش": "cash",
    "نقدي": "cash",
    "نقدى": "cash",
    "instapay": "instapay",
    "insta_pay": "instapay",
    "انستاباي": "instapay",
    "انستا_باي": "instapay",
    "wallet": "wallet",
    "محفظه": "wallet",
    "محفظة": "wallet",
    "vodafone_cash": "vodafone_cash",
    "فودافون_كاش": "vodafone_cash",
    "bank_transfer": "bank_transfer",
    "تحويل_بنكي": "bank_transfer",
    "fixed": "fixed",
    "ثابت": "fixed",
    "percent": "percentage",
    "percentage": "percentage",
    "نسبه": "percentage",
    "نسبة": "percentage",
    "pending": "pending",
    "معلق": "pending",
    "approved": "approved",
    "معتمد": "approved",
    "cancelled": "cancelled",
    "canceled": "cancelled",
    "ملغي": "cancelled",
    "ملغى": "cancelled",
}

DEFAULT_VARIANT_TARGETS: tuple[tuple[str, str], ...] = (
    ("payments", "method"),
    ("expenses", "method"),
    ("treasury_additions", "method"),
    ("partner_transactions", "method"),
    ("partner_transactions", "transaction_type"),
    ("invoices", "discount_type"),
    ("invoices", "status"),
    ("invoices", "payment_status"),
    ("invoice_items", "price_review_status"),
    ("invoice_items", "price_review_action"),
    ("manual_product_suggestions", "status"),
    ("products", "inventory_origin"),
    ("users", "role"),
)
APPROVED_RAW_VARIANT_COLUMNS: frozenset[tuple[str, str]] = frozenset(DEFAULT_VARIANT_TARGETS)

DEFAULT_FUTURE_TIMESTAMP_COLUMNS: tuple[str, ...] = (
    "created_at",
    "updated_at",
    "cancelled_at",
    "reviewed_at",
    "price_reviewed_at",
    "paid_at",
    "last_login_at",
)


# ---------------------------------------------------------------------------
# Typed Output Models (Strictly Non-PII Aggregates, IDs & Summaries)
# ---------------------------------------------------------------------------
class ColumnCompletenessMetric(BaseModel):
    """Per-column completeness classification (`mandatory`, `conditional`, `optional`)."""

    table_name: str
    column_name: str
    requirement_level: RequirementLevel
    is_nullable_in_db: bool
    row_count: int
    null_count: int
    blank_count: int
    missing_pct: float
    condition_rule: str | None = None
    status: Literal["OK", "VIOLATION", "NOT_EVALUATED"]
    repair_tier: RepairTier | None = None
    diagnostic_summary: str


class ConditionalNullViolation(BaseModel):
    """Row-level missing value where domain conditional predicate is true."""

    table_name: str
    record_id: int | str
    column_name: str
    rule_name: str
    severity: Literal["HIGH", "MEDIUM"]
    repair_tier: RepairTier
    diagnostic_summary: str


class TemporalBoundsViolation(BaseModel):
    """Chronology error (`updated_at < created_at` or impossible future event timestamp)."""

    table_name: str
    record_id: int | str
    issue_code: TemporalIssueCode
    column_pair: str
    severity: Literal["HIGH", "MEDIUM"]
    repair_tier: RepairTier
    diagnostic_summary: str


class CodeVariantGroup(BaseModel):
    """Detected casing, whitespace, or bilingual variant inconsistency in a code column."""

    table_name: str
    column_name: str
    canonical_group: str
    variants: dict[str, int]
    variant_count: int
    total_rows: int
    raw_values_redacted: bool = False
    repair_tier: RepairTier = "Tier 1 Auto"
    diagnostic_summary: str


class RangeRuleViolation(BaseModel):
    """Detected non-positive quantity, negative monetary field, or inverted margin."""

    table_name: str
    column_name: str
    record_id: int | str
    rule_name: str
    issue_code: RangeIssueCode
    observed_value: float
    severity: Literal["HIGH", "MEDIUM"]
    repair_tier: RepairTier
    diagnostic_summary: str


@dataclass(frozen=True)
class ConditionalNullRule:
    """Declarative conditional-null invariant over one record mapping."""

    column_name: str
    rule_name: str
    sql_condition: str
    predicate: Callable[[Mapping[str, Any]], bool]
    severity: Literal["HIGH", "MEDIUM"] = "HIGH"
    repair_tier: RepairTier = "Tier 3 Human"
    disallow_blank: bool = True


@dataclass(frozen=True)
class NumericRangeRule:
    """Declarative numeric range or cross-column invariant."""

    column_name: str
    rule_name: str
    issue_code: RangeIssueCode
    kind: Literal["gt_zero", "ge_zero", "gte_col"]
    compare_column: str | None = None
    severity: Literal["HIGH", "MEDIUM"] = "HIGH"
    repair_tier: RepairTier = "Tier 3 Human"


DEFAULT_CONDITIONAL_NULL_RULES: dict[str, tuple[ConditionalNullRule, ...]] = {
    "invoices": (
        ConditionalNullRule(
            column_name="cancelled_at",
            rule_name="cancelled_requires_timestamp",
            sql_condition="status::text = 'CANCELLED'",
            predicate=lambda r: str(r.get("status") or "").strip().upper() == "CANCELLED",
            severity="HIGH",
        ),
        ConditionalNullRule(
            column_name="cancelled_by_id",
            rule_name="cancelled_requires_actor",
            sql_condition="status::text = 'CANCELLED'",
            predicate=lambda r: str(r.get("status") or "").strip().upper() == "CANCELLED",
            severity="HIGH",
        ),
        ConditionalNullRule(
            column_name="cancel_reason",
            rule_name="cancelled_requires_reason",
            sql_condition="status::text = 'CANCELLED'",
            predicate=lambda r: str(r.get("status") or "").strip().upper() == "CANCELLED",
            severity="MEDIUM",
        ),
        ConditionalNullRule(
            column_name="supplier_id",
            rule_name="supplier_importer_requires_supplier_id",
            sql_condition="is_supplier_importer = TRUE",
            predicate=lambda r: bool(r.get("is_supplier_importer")),
            severity="MEDIUM",
        ),
        ConditionalNullRule(
            column_name="shipping_address",
            rule_name="shipping_required_needs_address",
            sql_condition="shipping_required = TRUE",
            predicate=lambda r: bool(r.get("shipping_required")),
            severity="MEDIUM",
        ),
        ConditionalNullRule(
            column_name="shipping_status",
            rule_name="shipping_required_needs_status",
            sql_condition="shipping_required = TRUE",
            predicate=lambda r: bool(r.get("shipping_required")),
            severity="MEDIUM",
        ),
    ),
    "invoice_items": (
        ConditionalNullRule(
            column_name="price_reviewed_by_id",
            rule_name="reviewed_item_requires_reviewer",
            sql_condition="price_review_status = 'reviewed'",
            predicate=lambda r: str(r.get("price_review_status") or "").strip().lower() == "reviewed",
            severity="MEDIUM",
        ),
        ConditionalNullRule(
            column_name="price_reviewed_at",
            rule_name="reviewed_item_requires_reviewed_at",
            sql_condition="price_review_status = 'reviewed'",
            predicate=lambda r: str(r.get("price_review_status") or "").strip().lower() == "reviewed",
            severity="MEDIUM",
        ),
        ConditionalNullRule(
            column_name="price_review_original_price",
            rule_name="price_override_requires_original_price",
            sql_condition="COALESCE(price_override_reason, '') <> ''",
            predicate=lambda r: bool(str(r.get("price_override_reason") or "").strip()),
            severity="MEDIUM",
        ),
    ),
    "manual_product_suggestions": (
        ConditionalNullRule(
            column_name="product_id",
            rule_name="matched_or_approved_suggestion_requires_product",
            sql_condition="status IN ('matched', 'approved')",
            predicate=lambda r: str(r.get("status") or "").strip().lower() in {"matched", "approved"},
            severity="HIGH",
        ),
        ConditionalNullRule(
            column_name="reviewed_by_id",
            rule_name="reviewed_suggestion_requires_reviewer",
            sql_condition="status IN ('approved', 'superseded')",
            predicate=lambda r: str(r.get("status") or "").strip().lower() in {"approved", "superseded"},
            severity="MEDIUM",
        ),
        ConditionalNullRule(
            column_name="reviewed_at",
            rule_name="reviewed_suggestion_requires_reviewed_at",
            sql_condition="status IN ('approved', 'superseded')",
            predicate=lambda r: str(r.get("status") or "").strip().lower() in {"approved", "superseded"},
            severity="MEDIUM",
        ),
    ),
}

DEFAULT_RANGE_RULES: dict[str, tuple[NumericRangeRule, ...]] = {
    "products": (
        NumericRangeRule("cost_price", "cost_price >= 0", "NEGATIVE_COST_PRICE", "ge_zero"),
        NumericRangeRule("sale_price", "sale_price >= 0", "NEGATIVE_SALE_PRICE", "ge_zero"),
        NumericRangeRule(
            "sale_price",
            "sale_price >= cost_price",
            "SALE_BELOW_COST",
            "gte_col",
            compare_column="cost_price",
            severity="MEDIUM",
            repair_tier="Tier 2 AI-Assist",
        ),
    ),
    "invoice_items": (
        NumericRangeRule("quantity", "quantity > 0", "NON_POSITIVE_QUANTITY", "gt_zero"),
        NumericRangeRule("unit_cost_price", "unit_cost_price >= 0", "NEGATIVE_COST_PRICE", "ge_zero"),
        NumericRangeRule("unit_sale_price", "unit_sale_price >= 0", "NEGATIVE_SALE_PRICE", "ge_zero"),
        NumericRangeRule("line_total", "line_total >= 0", "NEGATIVE_AMOUNT", "ge_zero"),
        NumericRangeRule(
            "unit_sale_price",
            "unit_sale_price >= unit_cost_price",
            "SALE_BELOW_COST",
            "gte_col",
            compare_column="unit_cost_price",
            severity="MEDIUM",
            repair_tier="Tier 3 Human",
        ),
    ),
    "manual_product_suggestions": (
        NumericRangeRule("quantity", "quantity > 0", "NON_POSITIVE_QUANTITY", "gt_zero"),
        NumericRangeRule("unit_price", "unit_price >= 0", "NEGATIVE_SALE_PRICE", "ge_zero"),
    ),
    "invoices": (
        NumericRangeRule("subtotal", "subtotal >= 0", "NEGATIVE_AMOUNT", "ge_zero"),
        NumericRangeRule("discount_amount", "discount_amount >= 0", "NEGATIVE_AMOUNT", "ge_zero"),
        NumericRangeRule("shipping_price", "shipping_price >= 0", "NEGATIVE_AMOUNT", "ge_zero"),
        NumericRangeRule("total", "total >= 0", "NEGATIVE_AMOUNT", "ge_zero"),
        NumericRangeRule("paid_amount", "paid_amount >= 0", "NEGATIVE_AMOUNT", "ge_zero"),
        NumericRangeRule("remaining_amount", "remaining_amount >= 0", "NEGATIVE_AMOUNT", "ge_zero"),
    ),
    "expenses": (
        NumericRangeRule("amount", "amount >= 0", "NEGATIVE_AMOUNT", "ge_zero"),
    ),
    "payments": (
        NumericRangeRule("amount", "amount >= 0", "NEGATIVE_AMOUNT", "ge_zero"),
    ),
    "treasury_additions": (
        NumericRangeRule("amount", "amount >= 0", "NEGATIVE_AMOUNT", "ge_zero"),
    ),
    "partner_transactions": (
        NumericRangeRule("amount", "amount >= 0", "NEGATIVE_AMOUNT", "ge_zero"),
    ),
}


def _summarize_completeness_counts(
    metrics: Sequence[ColumnCompletenessMetric],
    cond_violations: Sequence[ConditionalNullViolation],
    temporal_violations: Sequence[TemporalBoundsViolation],
    code_variants: Sequence[CodeVariantGroup],
    range_violations: Sequence[RangeRuleViolation],
) -> tuple[dict[str, int], dict[str, int], dict[str, int], dict[str, int]]:
    level_cnt = Counter(m.requirement_level for m in metrics)
    mandatory_viol_tbl = Counter(
        m.table_name
        for m in metrics
        if m.requirement_level == "mandatory" and m.status == "VIOLATION"
    )
    temporal_by_code = Counter(t.issue_code for t in temporal_violations)
    range_by_code = Counter(f"{r.table_name}.{r.column_name}:{r.issue_code}" for r in range_violations)
    return (
        dict(sorted(level_cnt.items())),
        dict(sorted(mandatory_viol_tbl.items())),
        dict(sorted(temporal_by_code.items())),
        dict(sorted(range_by_code.items())),
    )


class CompletenessScanReport(BaseModel):
    """Complete P2-T05 Part 2 completeness, temporal, variant, and range audit report."""

    schema_name: str
    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    tables_audited: int = 0
    column_metrics: list[ColumnCompletenessMetric] = Field(default_factory=list)
    conditional_violations: list[ConditionalNullViolation] = Field(default_factory=list)
    temporal_violations: list[TemporalBoundsViolation] = Field(default_factory=list)
    code_variant_groups: list[CodeVariantGroup] = Field(default_factory=list)
    range_violations: list[RangeRuleViolation] = Field(default_factory=list)
    counts_by_requirement_level: dict[str, int] = Field(default_factory=dict)
    mandatory_violations_by_table: dict[str, int] = Field(default_factory=dict)
    temporal_counts_by_code: dict[str, int] = Field(default_factory=dict)
    range_counts_by_rule: dict[str, int] = Field(default_factory=dict)
    errors: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _sync_counts(self) -> CompletenessScanReport:
        """Keep aggregate count maps aligned when built directly from finding lists."""
        l_c, mv_c, t_c, r_c = _summarize_completeness_counts(
            self.column_metrics,
            self.conditional_violations,
            self.temporal_violations,
            self.code_variant_groups,
            self.range_violations,
        )
        self.counts_by_requirement_level = l_c
        self.mandatory_violations_by_table = mv_c
        self.temporal_counts_by_code = t_c
        self.range_counts_by_rule = r_c
        return self


# ---------------------------------------------------------------------------
# Internal Helpers & Pure Check Functions
# ---------------------------------------------------------------------------
def _coerce_rows(data: Any, *, id_column: str = "id") -> list[dict[str, Any]]:
    if data is None:
        return []
    if hasattr(data, "to_dict") and hasattr(data, "columns"):
        return list(data.to_dict(orient="records"))
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(data, start=1):
        if isinstance(item, Mapping):
            out.append(dict(item))
        elif isinstance(item, tuple) and len(item) >= 2:
            out.append({id_column: item[0], "value": item[1]})
        elif isinstance(item, (str, int, float)) and not isinstance(item, bool):
            out.append({id_column: idx, "value": item})
    return out


def _coerce_utc_datetime(val: Any) -> datetime | None:
    """Parse `datetime`, `date`, numpy/pandas Timestamp, or ISO string into UTC-aware `datetime`."""
    if val is None or isinstance(val, bool):
        return None
    if hasattr(val, "to_pydatetime"):
        val = val.to_pydatetime()
    # Guard pandas NaT cleanly
    if type(val).__name__ == "NaTType" or val is None:
        return None
    if isinstance(val, datetime):
        return val.replace(tzinfo=UTC) if val.tzinfo is None else val.astimezone(UTC)
    if isinstance(val, date):
        return datetime(val.year, val.month, val.day, tzinfo=UTC)
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))  # noqa: FURB162
        except ValueError:
            return None
        return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    return None


def _normalize_code_token(raw_val: str) -> str:
    """Normalize casing, whitespace, delimiters, and Arabic Alef/Ya into a canonical key."""
    nfc = unicodedata.normalize("NFC", raw_val).strip()
    nfc = _ALEF_NORM_RE.sub("ا", nfc)
    nfc = _YA_NORM_RE.sub("ي", nfc)
    folded = _VARIANT_SPACE_RE.sub("_", nfc.casefold()).strip("_")
    return CANONICAL_CODE_ALIASES.get(folded, folded)


def _safe_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def classify_column_completeness(
    table_name: str,
    column_name: str,
    *,
    is_nullable: bool,
    row_count: int,
    null_count: int,
    blank_count: int = 0,
    is_text: bool = False,
    conditional_violation_count: int = 0,
    conditional_check_failed: bool = False,
) -> ColumnCompletenessMetric:
    """
    Classify a column into `mandatory`, `conditional`, or `optional` and report status.
    """
    missing_pct = round(((null_count + (blank_count if is_text else 0)) / row_count) * 100.0, 2) if row_count > 0 else 0.0
    key = (table_name, column_name)

    if key in CONDITIONAL_COLUMN_DESCRIPTIONS:
        cond_desc = CONDITIONAL_COLUMN_DESCRIPTIONS[key]
        if conditional_check_failed:
            return ColumnCompletenessMetric(
                table_name=table_name,
                column_name=column_name,
                requirement_level="conditional",
                is_nullable_in_db=is_nullable,
                row_count=row_count,
                null_count=null_count,
                blank_count=blank_count,
                missing_pct=missing_pct,
                condition_rule=cond_desc,
                status="NOT_EVALUATED",
                repair_tier=None,
                diagnostic_summary=(
                    f"{table_name}.{column_name} ({cond_desc}): conditional check failed — not evaluated"
                ),
            )
        is_viol = conditional_violation_count > 0
        return ColumnCompletenessMetric(
            table_name=table_name,
            column_name=column_name,
            requirement_level="conditional",
            is_nullable_in_db=is_nullable,
            row_count=row_count,
            null_count=null_count,
            blank_count=blank_count,
            missing_pct=missing_pct,
            condition_rule=cond_desc,
            status="VIOLATION" if is_viol else "OK",
            repair_tier="Tier 3 Human" if is_viol else None,
            diagnostic_summary=(
                f"{table_name}.{column_name} ({cond_desc}): {conditional_violation_count} conditional violations"
                if is_viol
                else f"{table_name}.{column_name} ({cond_desc}): satisfied across {row_count} rows"
            ),
        )

    is_mandatory = (not is_nullable) or (key in DOMAIN_MANDATORY_COLUMNS)
    if is_mandatory:
        effective_missing = null_count + (blank_count if is_text and key in DOMAIN_MANDATORY_COLUMNS else 0)
        is_viol = effective_missing > 0
        return ColumnCompletenessMetric(
            table_name=table_name,
            column_name=column_name,
            requirement_level="mandatory",
            is_nullable_in_db=is_nullable,
            row_count=row_count,
            null_count=null_count,
            blank_count=blank_count,
            missing_pct=missing_pct,
            status="VIOLATION" if is_viol else "OK",
            repair_tier=("Tier 2 AI-Assist" if column_name == "category_id" else "Tier 3 Human")
            if is_viol
            else None,
            diagnostic_summary=(
                f"{table_name}.{column_name} (mandatory) has {null_count} NULLs and {blank_count} blanks"
                if is_viol
                else f"{table_name}.{column_name} (mandatory) is complete across {row_count} rows"
            ),
        )

    return ColumnCompletenessMetric(
        table_name=table_name,
        column_name=column_name,
        requirement_level="optional",
        is_nullable_in_db=is_nullable,
        row_count=row_count,
        null_count=null_count,
        blank_count=blank_count,
        missing_pct=missing_pct,
        status="OK",
        diagnostic_summary=f"{table_name}.{column_name} (optional): {null_count} NULLs ({missing_pct:.1f}%)",
    )


def check_conditional_nulls(
    records: Any,
    *,
    table_name: str,
    rules: Sequence[ConditionalNullRule] | None = None,
    id_column: str = "id",
) -> list[ConditionalNullViolation]:
    """Evaluate conditional-null rules row-by-row without touching rows outside condition."""
    active_rules = tuple(rules) if rules is not None else DEFAULT_CONDITIONAL_NULL_RULES.get(table_name, ())
    if not active_rules:
        return []

    violations: list[ConditionalNullViolation] = []
    redact = is_sensitive_pk_column(id_column)
    for idx, row in enumerate(_coerce_rows(records, id_column=id_column), start=1):
        rec_raw = row.get(id_column, idx)
        rec_id: int | str = (
            redact_pk_value(id_column, rec_raw)
            if (redact and rec_raw is not None)
            else (rec_raw if isinstance(rec_raw, int) and not isinstance(rec_raw, bool) else str(rec_raw))
        )
        for rule in active_rules:
            if not rule.predicate(row):
                continue
            val = row.get(rule.column_name)
            missing = val is None or (rule.disallow_blank and isinstance(val, str) and not val.strip())
            if missing:
                violations.append(
                    ConditionalNullViolation(
                        table_name=table_name,
                        record_id=rec_id,
                        column_name=rule.column_name,
                        rule_name=rule.rule_name,
                        severity=rule.severity,
                        repair_tier=rule.repair_tier,
                        diagnostic_summary=(
                            f"{table_name}#{rec_id} satisfies '{rule.rule_name}' yet {rule.column_name} is missing"
                        ),
                    )
                )
    return sorted(violations, key=lambda v: (v.table_name, sort_key_mixed_id(v.record_id), v.column_name))


def check_temporal_bounds(
    records: Any,
    *,
    table_name: str,
    id_column: str = "id",
    created_col: str = "created_at",
    updated_col: str = "updated_at",
    timestamp_columns: Sequence[str] = DEFAULT_FUTURE_TIMESTAMP_COLUMNS,
    now: datetime | None = None,
    future_grace_seconds: float = 60.0,
) -> list[TemporalBoundsViolation]:
    """
    Detect inverted update chronology (`updated_at < created_at`) and impossible future timestamps.
    """
    grace = validate_non_negative_param(future_grace_seconds, "future_grace_seconds")
    ref_now = _coerce_utc_datetime(now) if now is not None else datetime.now(UTC)
    assert ref_now is not None
    cutoff_future = ref_now + timedelta(seconds=grace)

    rows = _coerce_rows(records, id_column=id_column)
    violations: list[TemporalBoundsViolation] = []
    redact = is_sensitive_pk_column(id_column)

    for idx, row in enumerate(rows, start=1):
        rec_raw = row.get(id_column, idx)
        rec_id: int | str = (
            redact_pk_value(id_column, rec_raw)
            if (redact and rec_raw is not None)
            else (rec_raw if isinstance(rec_raw, int) and not isinstance(rec_raw, bool) else str(rec_raw))
        )

        created_dt = _coerce_utc_datetime(row.get(created_col))
        updated_dt = _coerce_utc_datetime(row.get(updated_col))
        if created_dt is not None and updated_dt is not None and updated_dt < created_dt:
            violations.append(
                TemporalBoundsViolation(
                    table_name=table_name,
                    record_id=rec_id,
                    issue_code="UPDATED_BEFORE_CREATED",
                    column_pair=f"{updated_col} < {created_col}",
                    severity="HIGH",
                    repair_tier="Tier 3 Human",
                    diagnostic_summary=(
                        f"{table_name}#{rec_id} has {updated_col} ({updated_dt.isoformat()}) "
                        f"earlier than {created_col} ({created_dt.isoformat()})"
                    ),
                )
            )

        checked_cols = set(timestamp_columns)
        for col in sorted(checked_cols):
            ts = _coerce_utc_datetime(row.get(col))
            if ts is not None and ts > cutoff_future:
                violations.append(
                    TemporalBoundsViolation(
                        table_name=table_name,
                        record_id=rec_id,
                        issue_code="FUTURE_TIMESTAMP",
                        column_pair=col,
                        severity="HIGH",
                        repair_tier="Tier 3 Human",
                        diagnostic_summary=(
                            f"{table_name}#{rec_id}.{col} ({ts.isoformat()}) exceeds reference UTC {ref_now.isoformat()}"
                        ),
                    )
                )
    return sorted(
        violations,
        key=lambda v: (v.table_name, sort_key_mixed_id(v.record_id), v.issue_code, v.column_pair),
    )


def _build_code_variant_groups(
    table_name: str,
    column_name: str,
    raw_counts: Mapping[str, Counter[str]],
) -> list[CodeVariantGroup]:
    """Build `CodeVariantGroup` items, redacting raw values outside approved code columns."""
    allow_raw = (table_name, column_name) in APPROVED_RAW_VARIANT_COLUMNS
    groups: list[CodeVariantGroup] = []
    for canon, counts in sorted(raw_counts.items()):
        if len(counts) <= 1:
            continue
        if allow_raw:
            sv = dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))
            canon_label = canon
            summary_tail = f"variants: {list(sv.keys())}"
        else:
            redacted_counts: Counter[str] = Counter()
            for raw_val, cnt in counts.items():
                redacted_counts[redact_pk_value(column_name, raw_val)] += cnt
            sv = dict(sorted(redacted_counts.items(), key=lambda kv: (-kv[1], kv[0])))
            canon_label = redact_pk_value(f"{column_name}:canonical", canon)
            summary_tail = "variants redacted (non-allowlisted column)"
        groups.append(
            CodeVariantGroup(
                table_name=table_name,
                column_name=column_name,
                canonical_group=canon_label,
                variants=sv,
                variant_count=len(sv),
                total_rows=sum(sv.values()),
                raw_values_redacted=not allow_raw,
                repair_tier="Tier 1 Auto",
                diagnostic_summary=(
                    f"{table_name}.{column_name} canonical code '{canon_label}' has "
                    f"{len(sv)} {summary_tail}"
                ),
            )
        )
    return groups


def detect_code_variants(
    records: Any,
    *,
    table_name: str,
    column_name: str = "method",
) -> list[CodeVariantGroup]:
    """
    Detect standardization variants (`"Cash"` vs `"cash"` vs `"كاش"`) in code/method columns.
    """
    rows = _coerce_rows(records)
    raw_counts: dict[str, Counter[str]] = defaultdict(Counter)

    for row in rows:
        raw_val = row.get(column_name) if column_name in row else row.get("value")
        if not isinstance(raw_val, str) or not raw_val.strip():
            continue
        canon = _normalize_code_token(raw_val)
        if canon:
            raw_counts[canon][raw_val] += 1

    return _build_code_variant_groups(table_name, column_name, raw_counts)


def check_numeric_range_rules(
    records: Any,
    *,
    table_name: str,
    rules: Sequence[NumericRangeRule] | None = None,
    id_column: str = "id",
) -> list[RangeRuleViolation]:
    """
    Validate numeric positivity/non-negativity (`quantity > 0`, `cost_price >= 0`, `sale_price >= 0`)
    and cross-column pricing floors (`sale_price >= cost_price`).
    """
    active_rules = tuple(rules) if rules is not None else DEFAULT_RANGE_RULES.get(table_name, ())
    if not active_rules:
        return []

    violations: list[RangeRuleViolation] = []
    redact = is_sensitive_pk_column(id_column)

    for idx, row in enumerate(_coerce_rows(records, id_column=id_column), start=1):
        rec_raw = row.get(id_column, idx)
        rec_id: int | str = (
            redact_pk_value(id_column, rec_raw)
            if (redact and rec_raw is not None)
            else (rec_raw if isinstance(rec_raw, int) and not isinstance(rec_raw, bool) else str(rec_raw))
        )
        for rule in active_rules:
            val = _safe_float(row.get(rule.column_name))
            if val is None:
                continue
            violated = False
            if rule.kind == "gt_zero":
                violated = val <= 0.0
            elif rule.kind == "ge_zero":
                violated = val < 0.0
            elif rule.kind == "gte_col" and rule.compare_column:
                cmp_val = _safe_float(row.get(rule.compare_column))
                if cmp_val is not None:
                    violated = val < cmp_val

            if violated:
                violations.append(
                    RangeRuleViolation(
                        table_name=table_name,
                        column_name=rule.column_name,
                        record_id=rec_id,
                        rule_name=rule.rule_name,
                        issue_code=rule.issue_code,
                        observed_value=round(val, 4),
                        severity=rule.severity,
                        repair_tier=rule.repair_tier,
                        diagnostic_summary=(
                            f"{table_name}#{rec_id}.{rule.column_name}={val:.2f} violates {rule.rule_name}"
                        ),
                    )
                )

    return sorted(
        violations,
        key=lambda v: (v.table_name, sort_key_mixed_id(v.record_id), v.issue_code, v.column_name),
    )


# ---------------------------------------------------------------------------
# Live PostgreSQL Scanner, Report Renderer & CLI
# ---------------------------------------------------------------------------
def _query_table_null_blank_counts(
    executable: Any,
    schema: str,
    tbl: TableMetadata,
) -> tuple[int, dict[str, tuple[int, int]]]:
    """Compute live row_count plus NULL and Python-whitespace-equivalent blank counts in one SQL query."""
    exprs: list[str] = [f"COUNT(*) AS {quote_ident('__row_count__')}"]
    for i, col in enumerate(tbl.columns):
        qc = quote_ident(col.name)
        exprs.append(f"COUNT(*) FILTER (WHERE {qc} IS NULL) AS {quote_ident(f'n_{i}')}")
        if col.data_type in _TEXT_DATA_TYPES:
            exprs.append(
                f"COUNT(*) FILTER (WHERE {qc} IS NOT NULL AND ({sql_blank_text_expr(f'{qc}::text')})) "
                f"AS {quote_ident(f'b_{i}')}"
            )
    sql = f"SELECT {', '.join(exprs)} FROM {quote_ident(schema)}.{quote_ident(tbl.name)}"
    row = executable.execute(text(sql)).mappings().one()
    live_row_count = int(row["__row_count__"] or 0)
    out: dict[str, tuple[int, int]] = {}
    for i, col in enumerate(tbl.columns):
        null_cnt = int(row[f"n_{i}"] or 0)
        blank_cnt = int(row.get(f"b_{i}", 0) or 0) if col.data_type in _TEXT_DATA_TYPES else 0
        out[col.name] = (null_cnt, blank_cnt)
    return live_row_count, out


def _query_conditional_null_sql(
    executable: Any,
    schema: str,
    tbl: TableMetadata,
    rule: ConditionalNullRule,
) -> list[ConditionalNullViolation]:
    """Fetch only conditional-violation PKs cleanly inside PostgreSQL."""
    if not any(c.name == rule.column_name for c in tbl.columns):
        return []
    pk_cols = resolve_row_key_columns(tbl)
    select_sql = ", ".join(quote_ident(c) for c in pk_cols) if pk_cols else "1 AS __row_marker__"
    order_sql = f" ORDER BY {', '.join(quote_ident(c) for c in pk_cols)}" if pk_cols else ""
    col_meta = next(c for c in tbl.columns if c.name == rule.column_name)
    qc_text = f"{quote_ident(rule.column_name)}::text"
    missing_expr = (
        f"({quote_ident(rule.column_name)} IS NULL OR ({sql_blank_text_expr(qc_text)}))"
        if (rule.disallow_blank and col_meta.data_type in _TEXT_DATA_TYPES)
        else f"{quote_ident(rule.column_name)} IS NULL"
    )
    sql = (
        f"SELECT {select_sql} FROM {quote_ident(schema)}.{quote_ident(tbl.name)} "
        f"WHERE ({rule.sql_condition}) AND {missing_expr}{order_sql}"
    )
    rows = executable.execute(text(sql)).mappings().all()
    violations: list[ConditionalNullViolation] = []
    for idx, row in enumerate(rows, start=1):
        rec_id = format_safe_record_id(row, pk_cols, idx)
        if isinstance(rec_id, (float, bool)):
            rec_id = str(rec_id)
        violations.append(
            ConditionalNullViolation(
                table_name=tbl.name,
                record_id=rec_id,
                column_name=rule.column_name,
                rule_name=rule.rule_name,
                severity=rule.severity,
                repair_tier=rule.repair_tier,
                diagnostic_summary=(
                    f"{tbl.name}#{rec_id} satisfies '{rule.rule_name}' yet {rule.column_name} is missing"
                ),
            )
        )
    return violations


def _query_temporal_bounds_sql(
    executable: Any,
    schema: str,
    tbl: TableMetadata,
    *,
    reference_now: datetime,
    grace_seconds: float,
) -> list[TemporalBoundsViolation]:
    col_names = {c.name for c in tbl.columns}
    present_ts = [c for c in DEFAULT_FUTURE_TIMESTAMP_COLUMNS if c in col_names]
    has_order_pair = "created_at" in col_names and "updated_at" in col_names
    if not has_order_pair and not present_ts:
        return []

    predicates: list[str] = []
    if has_order_pair:
        predicates.append(f"{quote_ident('updated_at')} < {quote_ident('created_at')}")
    for tc in present_ts:
        predicates.append(f"{quote_ident(tc)} > :future_cutoff")

    pk_cols = resolve_row_key_columns(tbl)
    select_cols = list(dict.fromkeys([*pk_cols, *present_ts]))
    select_sql = ", ".join(quote_ident(c) for c in select_cols)
    order_sql = f" ORDER BY {', '.join(quote_ident(c) for c in pk_cols)}" if pk_cols else ""
    sql = (
        f"SELECT {select_sql} FROM {quote_ident(schema)}.{quote_ident(tbl.name)} "
        f"WHERE {' OR '.join(predicates)}{order_sql}"
    )
    cutoff = reference_now + timedelta(seconds=grace_seconds)
    rows = executable.execute(text(sql), {"future_cutoff": cutoff}).mappings().all()
    if not rows:
        return []

    mapped_rows = []
    for idx, row in enumerate(rows, start=1):
        rec_id = format_safe_record_id(row, pk_cols, idx)
        entry = {"__safe_id__": rec_id}
        for tc in present_ts:
            entry[tc] = row[tc]
        mapped_rows.append(entry)

    return check_temporal_bounds(
        mapped_rows,
        table_name=tbl.name,
        id_column="__safe_id__",
        timestamp_columns=present_ts,
        now=reference_now,
        future_grace_seconds=grace_seconds,
    )


def _query_range_rules_sql(
    executable: Any,
    schema: str,
    tbl: TableMetadata,
    rules: Sequence[NumericRangeRule],
) -> list[RangeRuleViolation]:
    col_names = {c.name for c in tbl.columns}
    applicable = [
        r
        for r in rules
        if r.column_name in col_names and (r.compare_column is None or r.compare_column in col_names)
    ]
    if not applicable:
        return []

    preds: list[str] = []
    cols_needed = list(dict.fromkeys([r.column_name for r in applicable] + [r.compare_column for r in applicable if r.compare_column]))
    for r in applicable:
        qc = quote_ident(r.column_name)
        if r.kind == "gt_zero":
            preds.append(f"({qc} IS NOT NULL AND {qc} <= 0)")
        elif r.kind == "ge_zero":
            preds.append(f"({qc} IS NOT NULL AND {qc} < 0)")
        elif r.kind == "gte_col" and r.compare_column:
            qcmp = quote_ident(r.compare_column)
            preds.append(f"({qc} IS NOT NULL AND {qcmp} IS NOT NULL AND {qc} < {qcmp})")

    pk_cols = resolve_row_key_columns(tbl)
    select_cols = list(dict.fromkeys([*pk_cols, *cols_needed]))
    select_sql = ", ".join(quote_ident(c) for c in select_cols)
    order_sql = f" ORDER BY {', '.join(quote_ident(c) for c in pk_cols)}" if pk_cols else ""
    sql = (
        f"SELECT {select_sql} FROM {quote_ident(schema)}.{quote_ident(tbl.name)} "
        f"WHERE {' OR '.join(preds)}{order_sql}"
    )
    rows = executable.execute(text(sql)).mappings().all()
    if not rows:
        return []

    mapped_rows = []
    for idx, row in enumerate(rows, start=1):
        rec_id = format_safe_record_id(row, pk_cols, idx)
        entry = {"__safe_id__": rec_id}
        for cn in cols_needed:
            entry[cn] = row[cn]
        mapped_rows.append(entry)

    return check_numeric_range_rules(
        mapped_rows,
        table_name=tbl.name,
        rules=applicable,
        id_column="__safe_id__",
    )


@log_execution("data_quality.rules.completeness")
def scan_schema_completeness(
    session: Session | None = None,
    *,
    schema: str = "raw",
    schema_metadata: SchemaMetadata | None = None,
    variant_targets: Sequence[tuple[str, str]] = DEFAULT_VARIANT_TARGETS,
    reference_now: datetime | None = None,
    future_grace_seconds: float = 60.0,
) -> CompletenessScanReport:
    """
    Scan all populated tables in `schema` for column completeness classification,
    conditional null violations, temporal bounds, code variants, and numeric range rules.
    """
    grace = validate_non_negative_param(future_grace_seconds, "future_grace_seconds")
    ref_now = _coerce_utc_datetime(reference_now) if reference_now is not None else datetime.now(UTC)
    assert ref_now is not None

    try:
        validate_schema_name(schema)
    except ValueError as exc:
        logger.warning("Invalid schema requested for completeness scan (%s)", exc)
        return CompletenessScanReport(schema_name=schema)

    def _run(active_session: Any) -> CompletenessScanReport:
        if isinstance(active_session, Session):
            with active_session.no_autoflush:
                return _run_no_flush(active_session)
        return _run_no_flush(active_session)

    def _run_no_flush(active_session: Any) -> CompletenessScanReport:
        meta = schema_metadata or inspect_schema(session=active_session, schema=schema)
        if meta.table_count == 0:
            return CompletenessScanReport(schema_name=schema)

        metrics: list[ColumnCompletenessMetric] = []
        cond_violations: list[ConditionalNullViolation] = []
        temporal_violations: list[TemporalBoundsViolation] = []
        code_variants: list[CodeVariantGroup] = []
        range_violations: list[RangeRuleViolation] = []
        errors: list[str] = []
        tables_audited = 0

        for tbl_name in sorted(meta.tables):
            tbl = meta.tables[tbl_name]
            if tbl.is_empty:
                continue
            tables_audited += 1

            # 1. Conditional null violations on configured tables
            cond_counts_by_col: Counter[str] = Counter()
            failed_cond_cols: set[str] = set()
            for rule in DEFAULT_CONDITIONAL_NULL_RULES.get(tbl_name, ()):
                try:
                    found_cond = execute_in_savepoint(
                        active_session,
                        lambda ex, tm=tbl, rl=rule: _query_conditional_null_sql(ex, schema, tm, rl),
                    )
                    cond_violations.extend(found_cond)
                    cond_counts_by_col[rule.column_name] += len(found_cond)
                except Exception as exc:  # noqa: BLE001
                    code = classify_scan_error(exc)
                    logger.error(
                        "Conditional null scan failed on %r.%r (%s)", tbl_name, rule.column_name, code
                    )
                    errors.append(f"conditional.{tbl_name}.{rule.column_name}: {code}")
                    failed_cond_cols.add(rule.column_name)

            # 2. Per-column completeness classification (`mandatory` / `conditional` / `optional`)
            try:
                live_row_count, nb_counts = execute_in_savepoint(
                    active_session,
                    lambda ex, tm=tbl: _query_table_null_blank_counts(ex, schema, tm),
                )
                for col in tbl.columns:
                    n_cnt, b_cnt = nb_counts.get(col.name, (0, 0))
                    metrics.append(
                        classify_column_completeness(
                            tbl_name,
                            col.name,
                            is_nullable=col.is_nullable,
                            row_count=live_row_count,
                            null_count=n_cnt,
                            blank_count=b_cnt,
                            is_text=col.data_type in _TEXT_DATA_TYPES,
                            conditional_violation_count=cond_counts_by_col.get(col.name, 0),
                            conditional_check_failed=col.name in failed_cond_cols,
                        )
                    )
            except Exception as exc:  # noqa: BLE001
                code = classify_scan_error(exc)
                logger.error("Completeness counts failed on %r (%s)", tbl_name, code)
                errors.append(f"completeness.{tbl_name}: {code}")

            # 3. Temporal bounds
            try:
                found_temp = execute_in_savepoint(
                    active_session,
                    lambda ex, tm=tbl: _query_temporal_bounds_sql(
                        ex, schema, tm, reference_now=ref_now, grace_seconds=grace
                    ),
                )
                temporal_violations.extend(found_temp)
            except Exception as exc:  # noqa: BLE001
                code = classify_scan_error(exc)
                logger.error("Temporal bounds scan failed on %r (%s)", tbl_name, code)
                errors.append(f"temporal.{tbl_name}: {code}")

            # 4. Numeric range & cost/sale margin checks
            range_rules = DEFAULT_RANGE_RULES.get(tbl_name, ())
            if range_rules:
                try:
                    found_rng = execute_in_savepoint(
                        active_session,
                        lambda ex, tm=tbl, rr=range_rules: _query_range_rules_sql(ex, schema, tm, rr),
                    )
                    range_violations.extend(found_rng)
                except Exception as exc:  # noqa: BLE001
                    code = classify_scan_error(exc)
                    logger.error("Numeric range scan failed on %r (%s)", tbl_name, code)
                    errors.append(f"range.{tbl_name}: {code}")

        # 5. Code & method variant checks via GROUP BY in SQL
        for tbl_name, col_name in variant_targets:
            t_meta = meta.tables.get(tbl_name)
            if t_meta is None or t_meta.is_empty:
                continue
            if not any(c.name == col_name for c in t_meta.columns):
                continue
            try:
                grp_rows = execute_in_savepoint(
                    active_session,
                    lambda ex, tn=tbl_name, cn=col_name: ex.execute(
                        text(
                            f"SELECT {quote_ident(cn)}::text AS val, COUNT(*) AS cnt "
                            f"FROM {quote_ident(schema)}.{quote_ident(tn)} "
                            f"WHERE {quote_ident(cn)} IS NOT NULL "
                            f"GROUP BY {quote_ident(cn)}::text"
                        )
                    )
                    .mappings()
                    .all(),
                )
                raw_counts: dict[str, Counter[str]] = defaultdict(Counter)
                for r in grp_rows:
                    val_txt = r["val"]
                    if isinstance(val_txt, str) and val_txt.strip():
                        canon = _normalize_code_token(val_txt)
                        if canon:
                            raw_counts[canon][val_txt] += int(r["cnt"])
                code_variants.extend(_build_code_variant_groups(tbl_name, col_name, raw_counts))
            except Exception as exc:  # noqa: BLE001
                code = classify_scan_error(exc)
                logger.error("Code variant scan failed on %r.%r (%s)", tbl_name, col_name, code)
                errors.append(f"variants.{tbl_name}.{col_name}: {code}")

        return CompletenessScanReport(
            schema_name=schema,
            tables_audited=tables_audited,
            column_metrics=metrics,
            conditional_violations=cond_violations,
            temporal_violations=temporal_violations,
            code_variant_groups=code_variants,
            range_violations=range_violations,
            errors=errors,
        )

    if session is None:
        with get_app_session() as app_session:
            begin_repeatable_read_sync(app_session)
            report = _run(app_session)
    else:
        begin_repeatable_read_sync(session)
        report = _run(session)

    logger.info(
        "Completeness audit '%s': %d tables, %d mandatory col violations, %d conditional violations, %d temporal violations, %d variant groups, %d range violations",
        schema,
        report.tables_audited,
        sum(report.mandatory_violations_by_table.values()),
        len(report.conditional_violations),
        len(report.temporal_violations),
        len(report.code_variant_groups),
        len(report.range_violations),
    )
    return report


def render_completeness_markdown(report: CompletenessScanReport) -> str:
    """Render non-PII Markdown summary report for `CompletenessScanReport`."""
    mandatory_viol = [
        m
        for m in report.column_metrics
        if m.requirement_level == "mandatory" and m.status == "VIOLATION"
    ]
    lines: list[str] = [
        f"# Completeness, Temporal & Range Diagnostics (`{report.schema_name}`)",
        "",
        f"*Generated by `data_quality/rules/completeness.py` on `{report.generated_at.isoformat()}` — metadata, IDs, and counts only, zero raw PII.*",
        "",
        "## Overview",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Schema | `{report.schema_name}` |",
        f"| Populated Tables Audited | {report.tables_audited:,} |",
        (f"| Columns Classified (`mandatory` / `conditional` / `optional`) | "
         f"{report.counts_by_requirement_level.get('mandatory', 0)} / "
         f"{report.counts_by_requirement_level.get('conditional', 0)} / "
         f"{report.counts_by_requirement_level.get('optional', 0)} |"),
        f"| Mandatory Column Completeness Violations | {len(mandatory_viol):,} |",
        f"| Conditional Null Violations | {len(report.conditional_violations):,} |",
        f"| Temporal Bounds Violations | {len(report.temporal_violations):,} |",
        f"| Code/Method Variant Groups | {len(report.code_variant_groups):,} |",
        f"| Numeric Range & Margin Violations | {len(report.range_violations):,} |",
        "",
        "## Mandatory Column Violations",
        "",
    ]

    if mandatory_viol:
        lines.extend(["| Table.Column | NULLs | Blanks | Missing % | Tier |", "|---|---:|---:|---:|---|"])
        for m in mandatory_viol:
            lines.append(
                f"| `{m.table_name}.{m.column_name}` | {m.null_count:,} | {m.blank_count:,} | "
                f"{m.missing_pct:.1f}% | `{m.repair_tier or 'Tier 3 Human'}` |"
            )
    else:
        lines.append("_No mandatory completeness violations detected._")

    lines.extend(["", "## Conditional Null Violations", ""])
    if report.conditional_violations:
        by_cond = Counter((v.table_name, v.column_name, v.rule_name) for v in report.conditional_violations)
        lines.extend(["| Table.Column | Rule | Count |", "|---|---|---:|"])
        for (tbl, col, rname), cnt in sorted(by_cond.items()):
            lines.append(f"| `{tbl}.{col}` | `{rname}` | {cnt:,} |")
    else:
        lines.append("_0 conditional null violations detected._")

    lines.extend(["", "## Temporal Bounds Violations", ""])
    if report.temporal_violations:
        by_tmp = Counter((v.table_name, v.issue_code, v.column_pair) for v in report.temporal_violations)
        lines.extend(["| Table | Issue Code | Columns | Count |", "|---|---|---|---:|"])
        for (tbl, code, cols), cnt in sorted(by_tmp.items()):
            lines.append(f"| `{tbl}` | `{code}` | `{cols}` | {cnt:,} |")
    else:
        lines.append("_0 temporal bounds violations detected._")

    lines.extend(["", "## Code & Method Standardization Variants", ""])
    if report.code_variant_groups:
        lines.extend(["| Table.Column | Canonical Group | Variants |", "|---|---|---|"])
        for g in report.code_variant_groups:
            lines.append(f"| `{g.table_name}.{g.column_name}` | `{g.canonical_group}` | {g.variants} |")
    else:
        lines.append("_No inconsistent code/method spelling variants detected._")

    lines.extend(["", "## Numeric Range & Negative Margin Violations", ""])
    if report.range_violations:
        lines.extend(["| Table.Column:Issue | Count |", "|---|---:|"])
        for k, cnt in report.range_counts_by_rule.items():
            lines.append(f"| `{k}` | {cnt:,} |")
    else:
        lines.append("_0 numeric range violations detected._")

    if report.errors:
        lines.extend(["", "## Scan Errors", ""])
        for err in report.errors:
            lines.append(f"- `{err}`")

    return "\n".join(lines).rstrip() + "\n"


def export_completeness_artifacts(
    report: CompletenessScanReport | None = None,
    *,
    schema: str = "raw",
    json_path: Path | None = None,
    markdown_path: Path | None = None,
) -> tuple[CompletenessScanReport, Path, Path]:
    """Run completeness audit (if `report` not supplied) and write JSON + Markdown artifacts."""
    json_target, md_target = resolve_distinct_export_paths(
        json_path,
        markdown_path,
        DEFAULT_COMPLETENESS_JSON_PATH,
        DEFAULT_COMPLETENESS_MD_PATH,
    )
    resolved = report if report is not None else scan_schema_completeness(schema=schema)
    atomic_write_text(json_target, resolved.model_dump_json(indent=2))
    atomic_write_text(md_target, render_completeness_markdown(resolved))
    logger.info("Wrote completeness diagnostics -> %s, %s", json_target, md_target)
    return resolved, json_target, md_target


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run non-mutating completeness, conditional null, temporal, variant, and range diagnostics."
    )
    parser.add_argument("--schema", default="raw", help="PostgreSQL schema to inspect (default: raw)")
    parser.add_argument("--json-out", type=Path, default=None, help="Output JSON report path")
    parser.add_argument("--md-out", type=Path, default=None, help="Output Markdown report path")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint validating schema and reporting partial errors cleanly."""
    setup_logging()
    args = _parse_args(argv)
    try:
        validate_schema_name(args.schema)
        rep, j_out, m_out = export_completeness_artifacts(
            schema=args.schema,
            json_path=args.json_out,
            markdown_path=args.md_out,
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    print(
        f"Completeness audit '{rep.schema_name}': {rep.tables_audited} tables, "
        f"{sum(rep.mandatory_violations_by_table.values())} mandatory col violations, "
        f"{len(rep.conditional_violations)} conditional, {len(rep.temporal_violations)} temporal, "
        f"{len(rep.code_variant_groups)} variants, {len(rep.range_violations)} range violations -> {j_out}, {m_out}"
    )
    if rep.errors:
        print(
            f"Error: Completeness audit completed with {len(rep.errors)} partial failure(s): "
            f"{'; '.join(rep.errors)}",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
