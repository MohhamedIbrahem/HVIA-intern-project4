# data_quality/rules/referential.py
"""
P2-T05 (Part 1): Cross-Table Referential Integrity, Financial & Treasury Audit.

Read-only diagnostic scanner using repeatable-read transactions and savepoint isolation:
1. Fast invoice arithmetic probe across all 6 core financial equations (tolerance `0.01`):
   - `line_total == quantity * unit_sale_price`
   - `subtotal == SUM(invoice_items.line_total)`
   - `total == subtotal - discount_amount + shipping_price`
   - `paid_amount == SUM(payments.amount)`
   - `remaining_amount == total - paid_amount`
   - `payment_status` consistency (`PAID` / `UNPAID` / `PARTIAL`)
   When clean (`0` variances, as on protected `raw` invoices), records explicit cleanliness
   and focuses detail on catalog vs historical price divergence and altered treasury activity.
2. Dynamic foreign-key orphan checks across every populated table in `SchemaMetadata`.
3. Historical `invoice_items` vs current `products` catalog price/cost divergence (never
   overwrites historical transaction prices).
4. Cancelled order invariants (`status='CANCELLED'` -> `cancelled_at`/`cancelled_by_id`
   required, plus positive-payment anomalies on cancelled invoices).
5. Altered treasury/financial audit trail diagnostics (`audit_logs` updates/deletions +
   non-positive treasury/payment/expense/partner amounts).
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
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

DEFAULT_REFERENTIAL_JSON_PATH = PROJECT_ROOT / "reports" / "dq_referential.json"
DEFAULT_REFERENTIAL_MD_PATH = PROJECT_ROOT / "reports" / "dq_referential.md"
DEFAULT_ARITHMETIC_TOLERANCE = 0.01

ArithmeticCheckCode = Literal[
    "LINE_TOTAL_MISMATCH",
    "SUBTOTAL_MISMATCH",
    "TOTAL_MISMATCH",
    "PAID_AMOUNT_MISMATCH",
    "REMAINING_AMOUNT_MISMATCH",
    "PAYMENT_STATUS_INCONSISTENT",
]
CancelledIssueCode = Literal[
    "CANCELLED_MISSING_TIMESTAMP",
    "CANCELLED_MISSING_ACTOR",
    "CANCELLED_MISSING_REASON",
    "CANCELLED_WITH_POSITIVE_PAYMENT",
    "CANCELLED_FLAG_ON_NON_CANCELLED",
]
TreasuryIssueCode = Literal[
    "NEGATIVE_AMOUNT",
    "ZERO_AMOUNT",
]
RepairTier = Literal["Tier 1 Auto", "Tier 2 AI-Assist", "Tier 3 Human"]

_FINANCIAL_PROBE_SPECS = (
    ("treasury_additions", "amount"),
    ("expenses", "amount"),
    ("payments", "amount"),
    ("partner_transactions", "amount"),
)
_TREASURY_AUDIT_ENTITIES = (
    "treasury_addition",
    "expense",
    "payment",
    "partner_transaction",
    "invoice",
)


# ---------------------------------------------------------------------------
# Typed Output Models (Strictly Non-PII IDs, Variances & Summaries)
# ---------------------------------------------------------------------------
class ArithmeticDiscrepancy(BaseModel):
    """Detected invoice/item arithmetic or payment-status mismatch beyond tolerance."""

    invoice_id: int
    invoice_item_id: int | None = None
    check_code: ArithmeticCheckCode
    expected_value: float
    actual_value: float
    variance: float
    severity: Literal["HIGH", "MEDIUM"]
    repair_tier: RepairTier = "Tier 3 Human"
    diagnostic_summary: str


class ReferentialOrphanFinding(BaseModel):
    """Foreign-key value pointing to a missing parent row."""

    child_table: str
    child_columns: list[str]
    child_record_id: int | str
    parent_table: str
    parent_columns: list[str]
    orphan_value: int | str
    severity: Literal["HIGH", "MEDIUM"]
    repair_tier: RepairTier = "Tier 3 Human"
    diagnostic_summary: str


class CatalogPriceDivergenceItem(BaseModel):
    """Bounded sample item illustrating historical invoice vs current catalog price divergence."""

    invoice_item_id: int
    invoice_id: int
    product_id: int
    historical_unit_sale_price: float
    catalog_sale_price: float
    sale_delta: float
    historical_unit_cost_price: float
    catalog_cost_price: float
    cost_delta: float


class CatalogPriceDivergenceSummary(BaseModel):
    """Summary of historical invoice pricing vs mutable `products` catalog pricing."""

    linked_item_count: int
    sale_price_diverged_count: int
    cost_price_diverged_count: int
    historical_negative_margin_count: int
    override_missing_original_price_count: int
    min_sale_delta: float | None = None
    max_sale_delta: float | None = None
    mean_abs_sale_delta: float | None = None
    max_cost_delta: float | None = None
    historical_preservation_note: str
    top_divergences: list[CatalogPriceDivergenceItem] = Field(default_factory=list)


class CancelledOrderFinding(BaseModel):
    """Invariant violation on cancelled or non-cancelled invoice metadata."""

    invoice_id: int
    issue_code: CancelledIssueCode
    severity: Literal["HIGH", "MEDIUM", "LOW"]
    repair_tier: RepairTier
    diagnostic_summary: str


class AlteredTreasuryMovement(BaseModel):
    """Audit-log summary of updated, deleted, or cancelled treasury/financial records."""

    entity_type: str
    action: str
    event_count: int
    still_existing_count: int
    deleted_or_missing_count: int
    sample_entity_ids: list[str] = Field(default_factory=list)
    diagnostic_summary: str


class TreasuryAmountAnomaly(BaseModel):
    """Zero or negative monetary entry in treasury/expense/payment/partner tables."""

    table_name: str
    record_id: int | str
    issue_code: TreasuryIssueCode
    amount: float
    method: str | None = None
    severity: Literal["HIGH", "MEDIUM"]
    repair_tier: RepairTier = "Tier 3 Human"
    diagnostic_summary: str


def _summarize_referential_counts(
    orphans: Sequence[ReferentialOrphanFinding],
    arithmetic: Sequence[ArithmeticDiscrepancy],
    cancelled: Sequence[CancelledOrderFinding],
    treasury_anomalies: Sequence[TreasuryAmountAnomaly],
) -> tuple[dict[str, int], dict[str, int], dict[str, int], dict[str, int]]:
    orphan_by_rel = Counter(
        f"{o.child_table}.{','.join(o.child_columns)} -> {o.parent_table}.{','.join(o.parent_columns)}"
        for o in orphans
    )
    arith_by_code = Counter(a.check_code for a in arithmetic)
    cancel_by_code = Counter(c.issue_code for c in cancelled)
    treas_by_tbl = Counter(f"{t.table_name}:{t.issue_code}" for t in treasury_anomalies)
    return (
        dict(sorted(orphan_by_rel.items())),
        dict(sorted(arith_by_code.items())),
        dict(sorted(cancel_by_code.items())),
        dict(sorted(treas_by_tbl.items())),
    )


class ReferentialScanReport(BaseModel):
    """Complete P2-T05 Part 1 referential, arithmetic, divergence, and treasury report."""

    schema_name: str
    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    tolerance: float = DEFAULT_ARITHMETIC_TOLERANCE
    arithmetic_probe_clean: bool | None = True
    arithmetic_narrative: str = ""
    invoice_versions_count: int = 0
    orphan_findings: list[ReferentialOrphanFinding] = Field(default_factory=list)
    skipped_cross_schema_fks: list[str] = Field(default_factory=list)
    arithmetic_discrepancies: list[ArithmeticDiscrepancy] = Field(default_factory=list)
    catalog_price_divergence: CatalogPriceDivergenceSummary | None = None
    cancelled_order_findings: list[CancelledOrderFinding] = Field(default_factory=list)
    altered_treasury_movements: list[AlteredTreasuryMovement] = Field(default_factory=list)
    treasury_amount_anomalies: list[TreasuryAmountAnomaly] = Field(default_factory=list)
    orphan_counts_by_relation: dict[str, int] = Field(default_factory=dict)
    arithmetic_counts_by_code: dict[str, int] = Field(default_factory=dict)
    cancelled_counts_by_code: dict[str, int] = Field(default_factory=dict)
    treasury_anomaly_counts: dict[str, int] = Field(default_factory=dict)
    errors: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _sync_counts(self) -> ReferentialScanReport:
        """Keep aggregate maps consistent when reports are constructed from finding lists."""
        o_cnt, a_cnt, c_cnt, t_cnt = _summarize_referential_counts(
            self.orphan_findings,
            self.arithmetic_discrepancies,
            self.cancelled_order_findings,
            self.treasury_amount_anomalies,
        )
        self.orphan_counts_by_relation = o_cnt
        self.arithmetic_counts_by_code = a_cnt
        self.cancelled_counts_by_code = c_cnt
        self.treasury_anomaly_counts = t_cnt
        return self


# ---------------------------------------------------------------------------
# Internal Decimal & Mapping Helpers
# ---------------------------------------------------------------------------
def _to_decimal(val: Any, default: str = "0") -> Decimal:
    """Convert int/float/Decimal/str safely into exact `Decimal` without binary drift."""
    if val is None or isinstance(val, bool):
        return Decimal(default)
    if isinstance(val, Decimal):
        return val if val.is_finite() else Decimal(default)
    try:
        dec = Decimal(str(val))
    except (InvalidOperation, ValueError):
        return Decimal(default)
    return dec if dec.is_finite() else Decimal(default)


def _get_field(row: Mapping[str, Any], *names: str, default: Any = None) -> Any:
    for name in names:
        if name in row and row[name] is not None:
            return row[name]
    return default


def _rows_from_input(data: Any) -> list[dict[str, Any]]:
    """Coerce pandas DataFrames or iterables of mappings/objects into list of dicts."""
    if data is None:
        return []
    if hasattr(data, "to_dict") and hasattr(data, "columns"):
        return list(data.to_dict(orient="records"))
    out: list[dict[str, Any]] = []
    for item in data:
        if isinstance(item, Mapping):
            out.append(dict(item))
        elif hasattr(item, "__dict__"):
            out.append(dict(vars(item)))
    return out


# ---------------------------------------------------------------------------
# 1. Pure Invoice Arithmetic & Cancelled Order Audits
# ---------------------------------------------------------------------------
def audit_invoice_arithmetic(
    invoices: Iterable[Mapping[str, Any]] | Any,
    invoice_items: Iterable[Mapping[str, Any]] | Any = (),
    payments: Iterable[Mapping[str, Any]] | Any = (),
    *,
    tolerance: float = DEFAULT_ARITHMETIC_TOLERANCE,
) -> list[ArithmeticDiscrepancy]:
    """
    Validate all 6 invoice/item/payment arithmetic equations within `tolerance` (`Decimal`).

    Checks line totals, invoice subtotals vs item sums, invoice grand totals (`subtotal -
    discount + shipping`), paid amounts vs payment sums, remaining balances, and
    `payment_status` consistency (`PAID` / `UNPAID` / `PARTIAL`). Rounding variances `<= tolerance`
    (such as `0.005` or `0.01` under `tolerance=0.01`) produce zero false positives.
    """
    tol_dec = _to_decimal(validate_non_negative_param(tolerance, "tolerance"))
    inv_rows = _rows_from_input(invoices)
    item_rows = _rows_from_input(invoice_items)
    pay_rows = _rows_from_input(payments)

    discrepancies: list[ArithmeticDiscrepancy] = []
    item_sums: dict[int, Decimal] = defaultdict(Decimal)
    items_seen_for_inv: set[int] = set()

    for idx, item in enumerate(item_rows, start=1):
        inv_id_raw = item.get("invoice_id")
        if inv_id_raw is None:
            continue
        inv_id = int(inv_id_raw)
        item_id = int(_get_field(item, "id", "invoice_item_id", default=idx))
        qty = _to_decimal(item.get("quantity"))
        unit_sale = _to_decimal(item.get("unit_sale_price"))
        actual_line = _to_decimal(item.get("line_total"))
        expected_line = qty * unit_sale
        diff = actual_line - expected_line
        if abs(diff) > tol_dec:
            discrepancies.append(
                ArithmeticDiscrepancy(
                    invoice_id=inv_id,
                    invoice_item_id=item_id,
                    check_code="LINE_TOTAL_MISMATCH",
                    expected_value=float(round(expected_line, 4)),
                    actual_value=float(round(actual_line, 4)),
                    variance=float(round(diff, 4)),
                    severity="HIGH",
                    diagnostic_summary=(
                        f"invoice_items#{item_id} (invoice #{inv_id}) line_total variance={diff:+.4f}"
                    ),
                )
            )
        item_sums[inv_id] += actual_line
        items_seen_for_inv.add(inv_id)

    pay_sums: dict[int, Decimal] = defaultdict(Decimal)
    for pay in pay_rows:
        inv_id_raw = pay.get("invoice_id")
        if inv_id_raw is None:
            continue
        pay_sums[int(inv_id_raw)] += _to_decimal(pay.get("amount"))

    check_subtotals = bool(item_rows) or any(inv.get("subtotal") is not None for inv in inv_rows)
    check_payments = bool(pay_rows) or any(inv.get("paid_amount") is not None for inv in inv_rows)

    for idx, inv in enumerate(inv_rows, start=1):
        inv_id = int(_get_field(inv, "id", "invoice_id", default=idx))
        subtotal = _to_decimal(inv.get("subtotal"))
        discount = _to_decimal(_get_field(inv, "discount_amount", "discount", default=0))
        shipping = _to_decimal(_get_field(inv, "shipping_price", "shipping", default=0))
        total = _to_decimal(inv.get("total"))
        paid_amount = _to_decimal(inv.get("paid_amount"))
        remaining = _to_decimal(_get_field(inv, "remaining_amount", "remaining", default=0))

        # 2. subtotal == SUM(line_total)
        if check_subtotals and (inv_id in items_seen_for_inv or abs(subtotal) > tol_dec):
            exp_sub = item_sums.get(inv_id, Decimal(0))
            diff_sub = subtotal - exp_sub
            if abs(diff_sub) > tol_dec:
                discrepancies.append(
                    ArithmeticDiscrepancy(
                        invoice_id=inv_id,
                        check_code="SUBTOTAL_MISMATCH",
                        expected_value=float(round(exp_sub, 4)),
                        actual_value=float(round(subtotal, 4)),
                        variance=float(round(diff_sub, 4)),
                        severity="HIGH",
                        diagnostic_summary=(
                            f"invoices#{inv_id} subtotal vs SUM(line_total) variance={diff_sub:+.4f}"
                        ),
                    )
                )

        # 3. total == subtotal - discount + shipping
        exp_total = subtotal - discount + shipping
        diff_total = total - exp_total
        if abs(diff_total) > tol_dec:
            discrepancies.append(
                ArithmeticDiscrepancy(
                    invoice_id=inv_id,
                    check_code="TOTAL_MISMATCH",
                    expected_value=float(round(exp_total, 4)),
                    actual_value=float(round(total, 4)),
                    variance=float(round(diff_total, 4)),
                    severity="HIGH",
                    diagnostic_summary=(
                        f"invoices#{inv_id} total vs (subtotal-discount+shipping) variance={diff_total:+.4f}"
                    ),
                )
            )

        # 4. paid_amount == SUM(payments.amount)
        if check_payments and (inv_id in pay_sums or abs(paid_amount) > tol_dec):
            exp_paid = pay_sums.get(inv_id, Decimal(0))
            diff_paid = paid_amount - exp_paid
            if abs(diff_paid) > tol_dec:
                discrepancies.append(
                    ArithmeticDiscrepancy(
                        invoice_id=inv_id,
                        check_code="PAID_AMOUNT_MISMATCH",
                        expected_value=float(round(exp_paid, 4)),
                        actual_value=float(round(paid_amount, 4)),
                        variance=float(round(diff_paid, 4)),
                        severity="HIGH",
                        diagnostic_summary=(
                            f"invoices#{inv_id} paid_amount vs SUM(payments.amount) variance={diff_paid:+.4f}"
                        ),
                    )
                )

        # 5. remaining == total - paid_amount
        if "remaining_amount" in inv or "remaining" in inv or abs(total - paid_amount) > tol_dec:
            exp_rem = total - paid_amount
            diff_rem = remaining - exp_rem
            if abs(diff_rem) > tol_dec:
                discrepancies.append(
                    ArithmeticDiscrepancy(
                        invoice_id=inv_id,
                        check_code="REMAINING_AMOUNT_MISMATCH",
                        expected_value=float(round(exp_rem, 4)),
                        actual_value=float(round(remaining, 4)),
                        variance=float(round(diff_rem, 4)),
                        severity="HIGH",
                        diagnostic_summary=(
                            f"invoices#{inv_id} remaining_amount vs (total-paid) variance={diff_rem:+.4f}"
                        ),
                    )
                )

        # 6. payment_status consistency
        pay_status = str(inv.get("payment_status") or "").strip().upper()
        if pay_status == "PAID" and (abs(remaining) > tol_dec or abs(total - paid_amount) > tol_dec):
            if abs(remaining) > tol_dec:
                exp_val = 0.0
                act_val = float(round(remaining, 4))
                var_val = float(round(remaining, 4))
            else:
                exp_val = float(round(total, 4))
                act_val = float(round(paid_amount, 4))
                var_val = float(round(paid_amount - total, 4))
            discrepancies.append(
                ArithmeticDiscrepancy(
                    invoice_id=inv_id,
                    check_code="PAYMENT_STATUS_INCONSISTENT",
                    expected_value=exp_val,
                    actual_value=act_val,
                    variance=var_val,
                    severity="MEDIUM",
                    diagnostic_summary=(
                        f"invoices#{inv_id} marked PAID with unpaid balance remaining={remaining:.2f}"
                    ),
                )
            )
        elif pay_status == "UNPAID" and paid_amount > tol_dec:
            discrepancies.append(
                ArithmeticDiscrepancy(
                    invoice_id=inv_id,
                    check_code="PAYMENT_STATUS_INCONSISTENT",
                    expected_value=0.0,
                    actual_value=float(round(paid_amount, 4)),
                    variance=float(round(paid_amount, 4)),
                    severity="MEDIUM",
                    diagnostic_summary=(
                        f"invoices#{inv_id} marked UNPAID while paid_amount={paid_amount:.2f}"
                    ),
                )
            )
        elif pay_status == "PARTIAL" and (paid_amount <= tol_dec or remaining <= tol_dec):
            if paid_amount <= tol_dec:
                exp_val = float(round(total, 4))
                act_val = float(round(paid_amount, 4))
                var_val = float(round(paid_amount, 4))
            else:
                exp_val = float(round(total - paid_amount, 4))
                act_val = float(round(remaining, 4))
                var_val = float(round(remaining, 4))
            discrepancies.append(
                ArithmeticDiscrepancy(
                    invoice_id=inv_id,
                    check_code="PAYMENT_STATUS_INCONSISTENT",
                    expected_value=exp_val,
                    actual_value=act_val,
                    variance=var_val,
                    severity="MEDIUM",
                    diagnostic_summary=(
                        f"invoices#{inv_id} marked PARTIAL with paid={paid_amount:.2f}, remaining={remaining:.2f}"
                    ),
                )
            )

    return sorted(discrepancies, key=lambda d: (d.invoice_id, d.invoice_item_id or 0, d.check_code))


def audit_cancelled_invoices(
    invoices: Iterable[Mapping[str, Any]] | Any,
    *,
    tolerance: float = DEFAULT_ARITHMETIC_TOLERANCE,
) -> list[CancelledOrderFinding]:
    """
    Validate cancelled order invariants (`cancelled_at`/`cancelled_by_id`/`cancel_reason`
    when `status=='CANCELLED'`, clean cancellation flags otherwise, and paid cancelled orders).
    """
    tol_dec = _to_decimal(validate_non_negative_param(tolerance, "tolerance"))
    findings: list[CancelledOrderFinding] = []
    for idx, inv in enumerate(_rows_from_input(invoices), start=1):
        inv_id = int(_get_field(inv, "id", "invoice_id", default=idx))
        status = str(inv.get("status") or "").strip().upper()
        cancelled_at = inv.get("cancelled_at")
        cancelled_by_id = inv.get("cancelled_by_id")
        cancel_reason = inv.get("cancel_reason")
        paid_amount = _to_decimal(inv.get("paid_amount"))

        if status == "CANCELLED":
            if cancelled_at is None:
                findings.append(
                    CancelledOrderFinding(
                        invoice_id=inv_id,
                        issue_code="CANCELLED_MISSING_TIMESTAMP",
                        severity="HIGH",
                        repair_tier="Tier 3 Human",
                        diagnostic_summary=f"invoices#{inv_id} is CANCELLED with cancelled_at IS NULL",
                    )
                )
            if cancelled_by_id is None:
                findings.append(
                    CancelledOrderFinding(
                        invoice_id=inv_id,
                        issue_code="CANCELLED_MISSING_ACTOR",
                        severity="HIGH",
                        repair_tier="Tier 3 Human",
                        diagnostic_summary=f"invoices#{inv_id} is CANCELLED with cancelled_by_id IS NULL",
                    )
                )
            if cancel_reason is None or (isinstance(cancel_reason, str) and not cancel_reason.strip()):
                findings.append(
                    CancelledOrderFinding(
                        invoice_id=inv_id,
                        issue_code="CANCELLED_MISSING_REASON",
                        severity="MEDIUM",
                        repair_tier="Tier 3 Human",
                        diagnostic_summary=f"invoices#{inv_id} is CANCELLED with missing cancel_reason",
                    )
                )
            if paid_amount > tol_dec:
                findings.append(
                    CancelledOrderFinding(
                        invoice_id=inv_id,
                        issue_code="CANCELLED_WITH_POSITIVE_PAYMENT",
                        severity="HIGH",
                        repair_tier="Tier 3 Human",
                        diagnostic_summary=(
                            f"invoices#{inv_id} is CANCELLED yet still retains paid_amount={paid_amount:.2f}"
                        ),
                    )
                )
        elif cancelled_at is not None or cancelled_by_id is not None or (
            cancel_reason is not None and (not isinstance(cancel_reason, str) or bool(cancel_reason.strip()))
        ):
            findings.append(
                CancelledOrderFinding(
                    invoice_id=inv_id,
                    issue_code="CANCELLED_FLAG_ON_NON_CANCELLED",
                    severity="MEDIUM",
                    repair_tier="Tier 3 Human",
                    diagnostic_summary=(
                        f"invoices#{inv_id} has status={status!r} with populated cancellation metadata"
                    ),
                )
            )
    return sorted(findings, key=lambda f: (f.invoice_id, f.issue_code))


# ---------------------------------------------------------------------------
# Internal SQL Probes
# ---------------------------------------------------------------------------
def _scan_fk_orphans_for_table(
    executable: Any,
    schema: str,
    tbl: TableMetadata,
    meta: SchemaMetadata,
    skipped_cross_schema: list[str] | None = None,
) -> list[ReferentialOrphanFinding]:
    """Scan every declared FK on `tbl` for rows whose non-null parent reference is missing."""
    findings: list[ReferentialOrphanFinding] = []
    pk_select = ", ".join(
        f"c.{quote_ident(col)} AS {quote_ident(f'pk_{col}')}" for col in tbl.primary_key
    )
    select_head = f"{pk_select}, " if pk_select else ""

    for fk in tbl.foreign_keys:
        if fk.referred_schema and fk.referred_schema != schema:
            fk_desc = f"{tbl.name}({', '.join(fk.columns)}) -> {fk.referred_schema}.{fk.referred_table}"
            logger.info("Skipping cross-schema FK check %s", fk_desc)
            if skipped_cross_schema is not None:
                skipped_cross_schema.append(fk_desc)
            continue
        p_meta = meta.tables.get(fk.referred_table)
        if p_meta is None:
            continue
        if len(fk.columns) != len(fk.referred_columns) or not fk.columns:
            continue

        join_cond = " AND ".join(
            f"p.{quote_ident(pc)} = c.{quote_ident(cc)}"
            for cc, pc in zip(fk.columns, fk.referred_columns, strict=True)
        )
        not_null_cond = " AND ".join(f"c.{quote_ident(cc)} IS NOT NULL" for cc in fk.columns)
        orphan_select = ", ".join(
            f"c.{quote_ident(cc)} AS {quote_ident(f'fk_{i}')}" for i, cc in enumerate(fk.columns)
        )
        first_ref = quote_ident(fk.referred_columns[0])
        sql = (
            f"SELECT {select_head}{orphan_select} "
            f"FROM {quote_ident(schema)}.{quote_ident(tbl.name)} c "
            f"LEFT JOIN {quote_ident(schema)}.{quote_ident(fk.referred_table)} p ON {join_cond} "
            f"WHERE {not_null_cond} AND p.{first_ref} IS NULL"
        )
        rows = executable.execute(text(sql)).mappings().all()
        for idx, row in enumerate(rows, start=1):
            pk_map = {col: row[f"pk_{col}"] for col in tbl.primary_key}
            rec_id = format_safe_record_id(pk_map, tbl.primary_key, idx)
            if isinstance(rec_id, (float, bool)):
                rec_id = str(rec_id)
            if len(fk.columns) == 1:
                raw_fk = row["fk_0"]
                if (
                    is_sensitive_pk_column(fk.columns[0])
                    or not isinstance(raw_fk, int)
                    or isinstance(raw_fk, bool)
                ):
                    orphan_val: int | str = redact_pk_value(fk.columns[0], raw_fk)
                else:
                    orphan_val = raw_fk
            else:
                fk_map = {cc: row[f"fk_{i}"] for i, cc in enumerate(fk.columns)}
                orphan_val = str(format_safe_record_id(fk_map, fk.columns, idx))
            findings.append(
                ReferentialOrphanFinding(
                    child_table=tbl.name,
                    child_columns=list(fk.columns),
                    child_record_id=rec_id,
                    parent_table=fk.referred_table,
                    parent_columns=list(fk.referred_columns),
                    orphan_value=orphan_val,
                    severity="HIGH" if tbl.name in {"invoices", "invoice_items", "payments"} else "MEDIUM",
                    diagnostic_summary=(
                        f"{tbl.name}.{','.join(fk.columns)} on record {rec_id} references missing "
                        f"{fk.referred_table}.{','.join(fk.referred_columns)} ({orphan_val})"
                    ),
                )
            )
    return findings


def _fast_sql_arithmetic_probe(executable: Any, schema: str, tolerance: float) -> dict[str, int]:
    """Execute aggregated count probe across all 6 arithmetic equations in a single SQL query."""
    sql = text(
        f"""
        WITH line_m AS (
            SELECT COUNT(*) AS cnt
            FROM {quote_ident(schema)}.{quote_ident('invoice_items')}
            WHERE ABS(COALESCE(line_total, 0) - COALESCE(quantity, 0) * COALESCE(unit_sale_price, 0)) > :tol
        ),
        item_agg AS (
            SELECT invoice_id, COALESCE(SUM(line_total), 0) AS line_sum
            FROM {quote_ident(schema)}.{quote_ident('invoice_items')}
            GROUP BY invoice_id
        ),
        pay_agg AS (
            SELECT invoice_id, COALESCE(SUM(amount), 0) AS pay_sum
            FROM {quote_ident(schema)}.{quote_ident('payments')}
            GROUP BY invoice_id
        ),
        inv_m AS (
            SELECT
                COUNT(*) FILTER (WHERE ABS(COALESCE(i.subtotal, 0) - COALESCE(it.line_sum, 0)) > :tol) AS sub_cnt,
                COUNT(*) FILTER (
                    WHERE ABS(COALESCE(i.total, 0) - (COALESCE(i.subtotal, 0) - COALESCE(i.discount_amount, 0) + COALESCE(i.shipping_price, 0))) > :tol
                ) AS tot_cnt,
                COUNT(*) FILTER (WHERE ABS(COALESCE(i.paid_amount, 0) - COALESCE(p.pay_sum, 0)) > :tol) AS paid_cnt,
                COUNT(*) FILTER (
                    WHERE ABS(COALESCE(i.remaining_amount, 0) - (COALESCE(i.total, 0) - COALESCE(i.paid_amount, 0))) > :tol
                ) AS rem_cnt,
                COUNT(*) FILTER (
                    WHERE (i.payment_status::text = 'PAID' AND (ABS(COALESCE(i.remaining_amount, 0)) > :tol OR ABS(COALESCE(i.total, 0) - COALESCE(i.paid_amount, 0)) > :tol))
                       OR (i.payment_status::text = 'UNPAID' AND COALESCE(i.paid_amount, 0) > :tol)
                       OR (i.payment_status::text = 'PARTIAL' AND (COALESCE(i.paid_amount, 0) <= :tol OR COALESCE(i.remaining_amount, 0) <= :tol))
                ) AS status_cnt
            FROM {quote_ident(schema)}.{quote_ident('invoices')} i
            LEFT JOIN item_agg it ON it.invoice_id = i.id
            LEFT JOIN pay_agg p ON p.invoice_id = i.id
        )
        SELECT line_m.cnt AS line_cnt, inv_m.*
        FROM line_m CROSS JOIN inv_m
        """
    )
    row = executable.execute(sql, {"tol": Decimal(str(tolerance))}).mappings().one()
    return {k: int(v) for k, v in row.items()}


def _scan_catalog_price_divergence(
    executable: Any,
    schema: str,
    tolerance: float,
) -> CatalogPriceDivergenceSummary:
    """Measure divergence between historical invoice prices and current mutable catalog prices."""
    agg_sql = text(
        f"""
        SELECT
            COUNT(*) AS linked_cnt,
            COUNT(*) FILTER (WHERE ABS(ii.unit_sale_price - p.sale_price) > :tol) AS sale_div_cnt,
            COUNT(*) FILTER (WHERE ABS(ii.unit_cost_price - p.cost_price) > :tol) AS cost_div_cnt,
            COUNT(*) FILTER (WHERE ii.unit_sale_price < ii.unit_cost_price) AS neg_margin_cnt,
            MIN(p.sale_price - ii.unit_sale_price) AS min_sale_delta,
            MAX(p.sale_price - ii.unit_sale_price) AS max_sale_delta,
            AVG(ABS(p.sale_price - ii.unit_sale_price)) AS mean_abs_sale_delta,
            MAX(ABS(p.cost_price - ii.unit_cost_price)) AS max_cost_delta
        FROM {quote_ident(schema)}.{quote_ident('invoice_items')} ii
        JOIN {quote_ident(schema)}.{quote_ident('products')} p ON p.id = ii.product_id
        """
    )
    agg = executable.execute(agg_sql, {"tol": Decimal(str(tolerance))}).mappings().one()

    ovr_sql = text(
        f"""
        SELECT COUNT(*) AS cnt
        FROM {quote_ident(schema)}.{quote_ident('invoice_items')}
        WHERE COALESCE(price_override_reason, '') <> ''
          AND price_review_original_price IS NULL
        """
    )
    ovr_cnt = int(executable.execute(ovr_sql).scalar() or 0)

    sample_sql = text(
        f"""
        SELECT
            ii.id AS invoice_item_id,
            ii.invoice_id,
            ii.product_id,
            ii.unit_sale_price AS hist_sale,
            p.sale_price AS cat_sale,
            (p.sale_price - ii.unit_sale_price) AS sale_delta,
            ii.unit_cost_price AS hist_cost,
            p.cost_price AS cat_cost,
            (p.cost_price - ii.unit_cost_price) AS cost_delta
        FROM {quote_ident(schema)}.{quote_ident('invoice_items')} ii
        JOIN {quote_ident(schema)}.{quote_ident('products')} p ON p.id = ii.product_id
        WHERE ABS(ii.unit_sale_price - p.sale_price) > :tol
           OR ABS(ii.unit_cost_price - p.cost_price) > :tol
        ORDER BY GREATEST(ABS(p.sale_price - ii.unit_sale_price), ABS(p.cost_price - ii.unit_cost_price)) DESC, ii.id
        LIMIT 25
        """
    )
    samples = [
        CatalogPriceDivergenceItem(
            invoice_item_id=int(r["invoice_item_id"]),
            invoice_id=int(r["invoice_id"]),
            product_id=int(r["product_id"]),
            historical_unit_sale_price=float(r["hist_sale"]),
            catalog_sale_price=float(r["cat_sale"]),
            sale_delta=float(r["sale_delta"]),
            historical_unit_cost_price=float(r["hist_cost"]),
            catalog_cost_price=float(r["cat_cost"]),
            cost_delta=float(r["cost_delta"]),
        )
        for r in executable.execute(sample_sql, {"tol": Decimal(str(tolerance))}).mappings().all()
    ]

    return CatalogPriceDivergenceSummary(
        linked_item_count=int(agg["linked_cnt"] or 0),
        sale_price_diverged_count=int(agg["sale_div_cnt"] or 0),
        cost_price_diverged_count=int(agg["cost_div_cnt"] or 0),
        historical_negative_margin_count=int(agg["neg_margin_cnt"] or 0),
        override_missing_original_price_count=ovr_cnt,
        min_sale_delta=float(agg["min_sale_delta"]) if agg["min_sale_delta"] is not None else None,
        max_sale_delta=float(agg["max_sale_delta"]) if agg["max_sale_delta"] is not None else None,
        mean_abs_sale_delta=(
            round(float(agg["mean_abs_sale_delta"]), 2)
            if agg["mean_abs_sale_delta"] is not None
            else None
        ),
        max_cost_delta=float(agg["max_cost_delta"]) if agg["max_cost_delta"] is not None else None,
        historical_preservation_note=(
            "Historical invoice_items unit_sale_price/unit_cost_price values are immutable truth; "
            "flag catalog price spikes/cost drift for catalog repair without altering invoice history."
        ),
        top_divergences=samples,
    )


def _scan_altered_treasury_movements(
    executable: Any,
    schema: str,
    meta: SchemaMetadata,
) -> tuple[list[AlteredTreasuryMovement], int]:
    """Summarize updated/deleted financial records from `audit_logs` and `invoice_versions`."""
    inv_ver_cnt = 0
    if "invoice_versions" in meta.tables and not meta.tables["invoice_versions"].is_empty:
        inv_ver_cnt = int(
            executable.execute(
                text(f"SELECT COUNT(*) FROM {quote_ident(schema)}.{quote_ident('invoice_versions')}")
            ).scalar()
            or 0
        )

    audit_tbl = meta.tables.get("audit_logs")
    if audit_tbl is None or audit_tbl.is_empty:
        return [], inv_ver_cnt

    entity_table_map = {
        "treasury_addition": "treasury_additions",
        "expense": "expenses",
        "payment": "payments",
        "partner_transaction": "partner_transactions",
        "invoice": "invoices",
    }
    rows = executable.execute(
        text(
            f"""
            SELECT entity_type, action, entity_id
            FROM {quote_ident(schema)}.{quote_ident('audit_logs')}
            WHERE entity_type = ANY(:entities)
              AND (
                    action LIKE '%!_updated' ESCAPE '!'
                 OR action LIKE '%!_deleted' ESCAPE '!'
                 OR action LIKE '%!_cancelled' ESCAPE '!'
              )
            ORDER BY entity_type, action, id
            """
        ),
        {"entities": list(_TREASURY_AUDIT_ENTITIES)},
    ).mappings().all()

    existing_ids_by_table: dict[str, set[str]] = {}
    for etype, tbl_name in entity_table_map.items():
        tbl_meta = meta.tables.get(tbl_name)
        if tbl_meta is not None and not tbl_meta.is_empty:
            id_rows = executable.execute(
                text(f"SELECT id::text AS id_txt FROM {quote_ident(schema)}.{quote_ident(tbl_name)}")
            ).scalars().all()
            existing_ids_by_table[etype] = set(id_rows)
        else:
            existing_ids_by_table[etype] = set()

    grouped: dict[tuple[str, str], list[str]] = defaultdict(list)
    for r in rows:
        grouped[(str(r["entity_type"]), str(r["action"]))].append(str(r["entity_id"]))

    movements: list[AlteredTreasuryMovement] = []
    for (etype, action), entity_ids in sorted(grouped.items()):
        live_set = existing_ids_by_table.get(etype, set())
        still_live = sum(1 for eid in entity_ids if eid in live_set)
        missing = len(entity_ids) - still_live
        sample_ids = sorted(set(entity_ids), key=lambda s: (len(s), s))[:10]
        movements.append(
            AlteredTreasuryMovement(
                entity_type=etype,
                action=action,
                event_count=len(entity_ids),
                still_existing_count=still_live,
                deleted_or_missing_count=missing,
                sample_entity_ids=sample_ids,
                diagnostic_summary=(
                    f"{etype} logged {len(entity_ids)} '{action}' audit events "
                    f"({still_live} active rows, {missing} deleted/absent)"
                ),
            )
        )
    return movements, inv_ver_cnt


# ---------------------------------------------------------------------------
# Schema-Wide Orchestrator, Markdown Renderer & CLI
# ---------------------------------------------------------------------------
@log_execution("data_quality.rules.referential")
def scan_schema_referential(
    session: Session | None = None,
    *,
    schema: str = "raw",
    schema_metadata: SchemaMetadata | None = None,
    tolerance: float = DEFAULT_ARITHMETIC_TOLERANCE,
) -> ReferentialScanReport:
    """
    Execute read-only cross-table FK, invoice arithmetic, catalog price divergence,
    cancelled-order, and altered treasury diagnostics across `schema`.
    """
    tolerance = validate_non_negative_param(tolerance, "tolerance")
    try:
        validate_schema_name(schema)
    except ValueError as exc:
        logger.warning("Invalid schema requested for referential scan (%s)", exc)
        return ReferentialScanReport(schema_name=schema, tolerance=tolerance)

    def _run(active_session: Any) -> ReferentialScanReport:
        if isinstance(active_session, Session):
            with active_session.no_autoflush:
                return _run_no_flush(active_session)
        return _run_no_flush(active_session)

    def _run_no_flush(active_session: Any) -> ReferentialScanReport:
        meta = schema_metadata or inspect_schema(session=active_session, schema=schema)
        if meta.table_count == 0:
            return ReferentialScanReport(schema_name=schema, tolerance=tolerance)

        orphans: list[ReferentialOrphanFinding] = []
        skipped_cross_schema_fks: list[str] = []
        arithmetic_discrepancies: list[ArithmeticDiscrepancy] = []
        catalog_div: CatalogPriceDivergenceSummary | None = None
        cancelled_findings: list[CancelledOrderFinding] = []
        altered_movements: list[AlteredTreasuryMovement] = []
        treasury_anomalies: list[TreasuryAmountAnomaly] = []
        errors: list[str] = []
        inv_ver_cnt = 0

        # 1. Dynamic FK orphan scan across all populated tables
        for tbl_name in sorted(meta.tables):
            tbl = meta.tables[tbl_name]
            if tbl.is_empty or not tbl.foreign_keys:
                continue
            try:
                found = execute_in_savepoint(
                    active_session,
                    lambda ex, tm=tbl: _scan_fk_orphans_for_table(
                        ex, schema, tm, meta, skipped_cross_schema_fks
                    ),
                )
                orphans.extend(found)
            except Exception as exc:  # noqa: BLE001
                code = classify_scan_error(exc)
                logger.error("Referential orphan check failed on %r (%s)", tbl_name, code)
                errors.append(f"orphans.{tbl_name}: {code}")

        # 2. Fast invoice arithmetic probe + detailed discrepancy extraction
        inv_tbl = meta.tables.get("invoices")
        ii_tbl = meta.tables.get("invoice_items")
        pay_tbl = meta.tables.get("payments")
        probe_clean: bool | None = True
        probe_narrative = (
            f"0 invoice-arithmetic discrepancies checked (tolerance={tolerance:.2f}; no invoices present)."
        )

        if inv_tbl is not None and not inv_tbl.is_empty and (ii_tbl is None or pay_tbl is None):
            missing = [
                name
                for name, tbl_ref in (("invoice_items", ii_tbl), ("payments", pay_tbl))
                if tbl_ref is None
            ]
            probe_clean = None
            probe_narrative = (
                f"Invoice-arithmetic probe not evaluated (tolerance={tolerance:.2f}; "
                f"missing required table(s): {', '.join(missing)})."
            )
        elif inv_tbl is not None and not inv_tbl.is_empty and ii_tbl is not None and pay_tbl is not None:
            try:
                counts = execute_in_savepoint(
                    active_session,
                    lambda ex: _fast_sql_arithmetic_probe(ex, schema, tolerance),
                )
                total_mismatches = sum(counts.values())
                if total_mismatches == 0:
                    probe_clean = True
                    probe_narrative = (
                        f"0 invoice-arithmetic discrepancies found across {inv_tbl.row_count} invoices "
                        f"and {ii_tbl.row_count} invoice_items (tolerance={tolerance:.2f}) — original "
                        "invoices are intact; focus shifts to catalog price divergence and altered treasury activity."
                    )
                else:
                    probe_clean = False
                    inv_rows = execute_in_savepoint(
                        active_session,
                        lambda ex: ex.execute(
                            text(
                                f"SELECT id, subtotal, discount_amount, shipping_price, total, "
                                f"paid_amount, remaining_amount, payment_status "
                                f"FROM {quote_ident(schema)}.{quote_ident('invoices')} ORDER BY id"
                            )
                        )
                        .mappings()
                        .all(),
                    )
                    ii_rows = execute_in_savepoint(
                        active_session,
                        lambda ex: ex.execute(
                            text(
                                f"SELECT id, invoice_id, quantity, unit_sale_price, line_total "
                                f"FROM {quote_ident(schema)}.{quote_ident('invoice_items')} ORDER BY id"
                            )
                        )
                        .mappings()
                        .all(),
                    )
                    pay_rows = execute_in_savepoint(
                        active_session,
                        lambda ex: ex.execute(
                            text(
                                f"SELECT invoice_id, amount "
                                f"FROM {quote_ident(schema)}.{quote_ident('payments')} ORDER BY id"
                            )
                        )
                        .mappings()
                        .all(),
                    )
                    arithmetic_discrepancies = audit_invoice_arithmetic(
                        inv_rows, ii_rows, pay_rows, tolerance=tolerance
                    )
                    probe_narrative = (
                        f"Detected {len(arithmetic_discrepancies)} arithmetic/status discrepancies "
                        f"(tolerance={tolerance:.2f})."
                    )
            except Exception as exc:  # noqa: BLE001
                code = classify_scan_error(exc)
                logger.error("Invoice arithmetic audit failed (%s)", code)
                errors.append(f"arithmetic: {code}")
                probe_clean = False
                probe_narrative = f"Invoice arithmetic audit failed ({code})."

        # 3. Historical invoice price vs current catalog price divergence
        prod_tbl = meta.tables.get("products")
        if (
            ii_tbl is not None
            and not ii_tbl.is_empty
            and prod_tbl is not None
            and not prod_tbl.is_empty
        ):
            try:
                catalog_div = execute_in_savepoint(
                    active_session,
                    lambda ex: _scan_catalog_price_divergence(ex, schema, tolerance),
                )
            except Exception as exc:  # noqa: BLE001
                code = classify_scan_error(exc)
                logger.error("Catalog price divergence check failed (%s)", code)
                errors.append(f"catalog_price_divergence: {code}")

        # 4. Cancelled order invariants
        if inv_tbl is not None and not inv_tbl.is_empty:
            try:
                cancel_rows = execute_in_savepoint(
                    active_session,
                    lambda ex: ex.execute(
                        text(
                            f"SELECT id, status, cancelled_at, cancelled_by_id, cancel_reason, paid_amount "
                            f"FROM {quote_ident(schema)}.{quote_ident('invoices')} "
                            f"WHERE status::text = 'CANCELLED' "
                            f"OR cancelled_at IS NOT NULL "
                            f"OR cancelled_by_id IS NOT NULL "
                            f"OR (cancel_reason IS NOT NULL AND NOT ({sql_blank_text_expr('cancel_reason')})) "
                            f"ORDER BY id"
                        )
                    )
                    .mappings()
                    .all(),
                )
                cancelled_findings = audit_cancelled_invoices(cancel_rows, tolerance=tolerance)
            except Exception as exc:  # noqa: BLE001
                code = classify_scan_error(exc)
                logger.error("Cancelled order audit failed (%s)", code)
                errors.append(f"cancelled_orders: {code}")

        # 5. Altered treasury/financial audit trail + invoice_versions
        try:
            altered_movements, inv_ver_cnt = execute_in_savepoint(
                active_session,
                lambda ex: _scan_altered_treasury_movements(ex, schema, meta),
            )
        except Exception as exc:  # noqa: BLE001
            code = classify_scan_error(exc)
            logger.error("Altered treasury audit scan failed (%s)", code)
            errors.append(f"altered_treasury: {code}")

        # 6. Zero/negative monetary amounts across treasury/financial tables
        for tbl_name, amt_col in _FINANCIAL_PROBE_SPECS:
            t_meta = meta.tables.get(tbl_name)
            if t_meta is None or t_meta.is_empty:
                continue
            has_method = any(c.name == "method" for c in t_meta.columns)
            pk_cols = t_meta.primary_key or ["id"]
            pk_sql = ", ".join(quote_ident(c) for c in pk_cols)
            method_sql = ", method" if has_method else ""
            try:
                bad_rows = execute_in_savepoint(
                    active_session,
                    lambda ex, tn=tbl_name, ac=amt_col, pks=pk_sql, ms=method_sql: ex.execute(
                        text(
                            f"SELECT {pks}, {quote_ident(ac)} AS amt{ms} "
                            f"FROM {quote_ident(schema)}.{quote_ident(tn)} "
                            f"WHERE {quote_ident(ac)} <= 0 ORDER BY {pks}"
                        )
                    )
                    .mappings()
                    .all(),
                )
                for idx, row in enumerate(bad_rows, start=1):
                    rec_id = format_safe_record_id(row, pk_cols, idx)
                    if isinstance(rec_id, (float, bool)):
                        rec_id = str(rec_id)
                    amt_val = float(row["amt"])
                    issue_code: TreasuryIssueCode = (
                        "NEGATIVE_AMOUNT" if amt_val < 0 else "ZERO_AMOUNT"
                    )
                    treasury_anomalies.append(
                        TreasuryAmountAnomaly(
                            table_name=tbl_name,
                            record_id=rec_id,
                            issue_code=issue_code,
                            amount=amt_val,
                            method=str(row["method"]) if has_method and row["method"] is not None else None,
                            severity="HIGH" if amt_val < 0 else "MEDIUM",
                            diagnostic_summary=(
                                f"{tbl_name}#{rec_id} records non-positive amount={amt_val:.2f} ({issue_code})"
                            ),
                        )
                    )
            except Exception as exc:  # noqa: BLE001
                code = classify_scan_error(exc)
                logger.error("Treasury anomaly probe failed on %r (%s)", tbl_name, code)
                errors.append(f"treasury_amounts.{tbl_name}: {code}")

        treasury_anomalies.sort(key=lambda t: (t.table_name, sort_key_mixed_id(t.record_id)))
        return ReferentialScanReport(
            schema_name=schema,
            tolerance=tolerance,
            arithmetic_probe_clean=probe_clean,
            arithmetic_narrative=probe_narrative,
            invoice_versions_count=inv_ver_cnt,
            orphan_findings=orphans,
            skipped_cross_schema_fks=skipped_cross_schema_fks,
            arithmetic_discrepancies=arithmetic_discrepancies,
            catalog_price_divergence=catalog_div,
            cancelled_order_findings=cancelled_findings,
            altered_treasury_movements=altered_movements,
            treasury_amount_anomalies=treasury_anomalies,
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
        "Referential audit '%s': %d orphans, %d arithmetic mismatches, %d cancelled findings, %d altered audit groups, %d treasury amount anomalies",
        schema,
        len(report.orphan_findings),
        len(report.arithmetic_discrepancies),
        len(report.cancelled_order_findings),
        len(report.altered_treasury_movements),
        len(report.treasury_amount_anomalies),
    )
    return report


def render_referential_markdown(report: ReferentialScanReport) -> str:
    """Render non-PII Markdown summary report for `ReferentialScanReport`."""
    probe_status_label = (
        "Not Evaluated"
        if report.arithmetic_probe_clean is None
        else ("Clean (0 discrepancies)" if report.arithmetic_probe_clean else "Discrepancies Found")
    )
    lines: list[str] = [
        f"# Referential, Arithmetic & Treasury Diagnostics (`{report.schema_name}`)",
        "",
        f"*Generated by `data_quality/rules/referential.py` on `{report.generated_at.isoformat()}` — IDs, variances, and aggregates only, zero raw PII.*",
        "",
        "## Overview",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Schema | `{report.schema_name}` |",
        f"| Arithmetic Tolerance | {report.tolerance:.2f} |",
        f"| Arithmetic Probe Status | {probe_status_label} |",
        f"| Orphan FK Findings | {len(report.orphan_findings):,} |",
        f"| Invoice Arithmetic Discrepancies | {len(report.arithmetic_discrepancies):,} |",
        f"| Cancelled Order Findings | {len(report.cancelled_order_findings):,} |",
        f"| Invoice Version History Rows | {report.invoice_versions_count:,} |",
        f"| Non-Positive Treasury/Financial Rows | {len(report.treasury_amount_anomalies):,} |",
        "",
        "## Invoice Arithmetic Probe",
        "",
        report.arithmetic_narrative or "_Not evaluated._",
        "",
    ]

    if report.arithmetic_counts_by_code:
        lines.extend(["| Check Code | Count |", "|---|---:|"])
        for code, cnt in report.arithmetic_counts_by_code.items():
            lines.append(f"| `{code}` | {cnt:,} |")
        lines.append("")

    lines.extend(["## Historical Invoice vs Current Catalog Price Divergence", ""])
    if report.catalog_price_divergence is not None:
        d = report.catalog_price_divergence
        lines.extend(
            [
                f"- **Note:** {d.historical_preservation_note}",
                (f"- Linked `invoice_items` checked: **{d.linked_item_count:,}** "
                 f"(sale price diverged: **{d.sale_price_diverged_count:,}**, cost price diverged: **{d.cost_price_diverged_count:,}**)"),
                f"- Historical negative-margin line items (`unit_sale_price < unit_cost_price`): **{d.historical_negative_margin_count:,}**",
                f"- Price overrides missing `price_review_original_price`: **{d.override_missing_original_price_count:,}**",
            ]
        )
        if d.min_sale_delta is not None and d.max_sale_delta is not None:
            lines.append(
                f"- Sale price delta range (`catalog - historical`): **{d.min_sale_delta:,.2f}** to **{d.max_sale_delta:,.2f}** (mean |delta|: {d.mean_abs_sale_delta or 0:,.2f})"
            )
    else:
        lines.append("_Catalog divergence not evaluated._")

    lines.extend(["", "## Altered Treasury & Financial Audit Events", ""])
    if report.altered_treasury_movements:
        lines.extend(["| Entity Type | Action | Events | Existing Rows | Deleted/Absent |", "|---|---|---:|---:|---:|"])
        for m in report.altered_treasury_movements:
            lines.append(
                f"| `{m.entity_type}` | `{m.action}` | {m.event_count:,} | {m.still_existing_count:,} | {m.deleted_or_missing_count:,} |"
            )
    else:
        lines.append("_No altered treasury/financial audit events recorded._")

    lines.extend(["", "## Treasury & Financial Amount Anomalies (<= 0)", ""])
    if report.treasury_amount_anomalies:
        lines.extend(["| Table:Issue | Count |", "|---|---:|"])
        for k, cnt in report.treasury_anomaly_counts.items():
            lines.append(f"| `{k}` | {cnt:,} |")
    else:
        lines.append("_No zero or negative financial amounts detected._")

    lines.extend(["", "## Cancelled Order Invariants", ""])
    if report.cancelled_order_findings:
        lines.extend(["| Issue Code | Count |", "|---|---:|"])
        for code, cnt in report.cancelled_counts_by_code.items():
            lines.append(f"| `{code}` | {cnt:,} |")
    else:
        lines.append("_No cancelled-order invariant violations detected._")

    lines.extend(["", "## Foreign-Key Orphan Checks", ""])
    if report.orphan_counts_by_relation:
        lines.extend(["| Relation | Orphan Count |", "|---|---:|"])
        for rel, cnt in report.orphan_counts_by_relation.items():
            lines.append(f"| `{rel}` | {cnt:,} |")
    else:
        lines.append("_0 foreign-key orphan rows detected across all audited relations._")

    if report.errors:
        lines.extend(["", "## Scan Errors", ""])
        for err in report.errors:
            lines.append(f"- `{err}`")

    return "\n".join(lines).rstrip() + "\n"


def export_referential_artifacts(
    report: ReferentialScanReport | None = None,
    *,
    schema: str = "raw",
    tolerance: float = DEFAULT_ARITHMETIC_TOLERANCE,
    json_path: Path | None = None,
    markdown_path: Path | None = None,
) -> tuple[ReferentialScanReport, Path, Path]:
    """Run referential audit (if `report` not supplied) and write JSON + Markdown artifacts."""
    json_target, md_target = resolve_distinct_export_paths(
        json_path,
        markdown_path,
        DEFAULT_REFERENTIAL_JSON_PATH,
        DEFAULT_REFERENTIAL_MD_PATH,
    )
    resolved = (
        report
        if report is not None
        else scan_schema_referential(schema=schema, tolerance=tolerance)
    )
    atomic_write_text(json_target, resolved.model_dump_json(indent=2))
    atomic_write_text(md_target, render_referential_markdown(resolved))
    logger.info("Wrote referential diagnostics -> %s, %s", json_target, md_target)
    return resolved, json_target, md_target


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run non-mutating referential, arithmetic, divergence, and treasury diagnostics."
    )
    parser.add_argument("--schema", default="raw", help="PostgreSQL schema to inspect (default: raw)")
    parser.add_argument("--tolerance", type=float, default=DEFAULT_ARITHMETIC_TOLERANCE)
    parser.add_argument("--json-out", type=Path, default=None, help="Output JSON report path")
    parser.add_argument("--md-out", type=Path, default=None, help="Output Markdown report path")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint validating args, running scan cleanly, and reporting partial errors."""
    setup_logging()
    args = _parse_args(argv)
    try:
        validate_schema_name(args.schema)
        rep, j_out, m_out = export_referential_artifacts(
            schema=args.schema,
            tolerance=args.tolerance,
            json_path=args.json_out,
            markdown_path=args.md_out,
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    print(
        f"Referential audit '{rep.schema_name}': {len(rep.orphan_findings)} orphans, "
        f"{len(rep.arithmetic_discrepancies)} arithmetic mismatches, "
        f"{len(rep.cancelled_order_findings)} cancelled findings, "
        f"{len(rep.treasury_amount_anomalies)} treasury amount anomalies -> {j_out}, {m_out}"
    )
    if rep.errors:
        print(
            f"Error: Referential audit completed with {len(rep.errors)} partial failure(s): "
            f"{'; '.join(rep.errors)}",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
