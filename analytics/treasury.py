# analytics/treasury.py
"""
P4-T04: Treasury Reconciliation & Discrepancy Engine.

Read-only analytics module operating strictly on the `analytics` star schema
(`dim_branches`, `fact_invoices`, `fact_payments`, `fact_treasury_movements`)
or equivalent in-memory record sequences / DataFrames.

Non-Negotiable Guarantees:
- Strictly queries only the `analytics` schema (`PermissionError` otherwise).
- Recomputes exact `Decimal` net cash:
  `Net Cash = Additions + Payments - Refunds - Expenses - SupplierPayments + PartnerNet`.
- Reconciles `fact_invoices` vs `fact_payments` vs `has_proof` vs `refunds` and classifies
  mismatches with exact signed variance amounts.
- Handles empty optional tables (`refunds`, `supplier_payments`, `expenses`, etc.) cleanly
  with `Decimal("0.00")` totals and zero join errors.
- Zero personal PII emitted (pseudonymous `Invoice #<id>` / `Branch #<id>` references).
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal
from typing import Any, Literal

import pandas as pd
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy.orm import Session

from analytics._common import (
    MONEY_SCALE,
    df_from_models,
    execute_in_readonly_snapshot,
    is_missing_scalar,
    load_treasury_tables,
    normalize_id_tuple,
    normalize_str_tuple,
    records_from_input,
    to_clean_decimal,
    to_optional_date,
    to_optional_int,
    validate_analytics_schema,
)
from config.logging_config import get_logger, log_execution
from etl.transform import classify_treasury_direction, compute_is_valid_order

logger = get_logger("analytics.treasury")

VARIANCE_TOLERANCE = Decimal("0.01")

MismatchCategory = Literal[
    "matched",
    "invoice_payment_mismatch",
    "invoice_balance_mismatch",
    "overpaid_invoice",
    "missing_payment_proof",
    "excess_refund",
    "orphan_payment",
    "orphan_refund",
]

TREASURY_SOURCE_TABLES: tuple[str, ...] = (
    "treasury_additions",
    "payments",
    "refunds",
    "expenses",
    "partner_transactions",
    "supplier_payments",
)


# ---------------------------------------------------------------------------
# Pydantic Filters & Output Models
# ---------------------------------------------------------------------------
class TreasuryFilter(BaseModel):
    """Validated filter specification for treasury cash and reconciliation analysis."""

    date_from: date | None = None
    date_to: date | None = None
    branch_ids: tuple[int, ...] | None = None
    methods: tuple[str, ...] | None = None
    include_cancelled: bool = False

    @field_validator("branch_ids", mode="before")
    @classmethod
    def _coerce_branch_ids(cls, value: Any) -> tuple[int, ...] | None:
        return normalize_id_tuple(value)

    @field_validator("methods", mode="before")
    @classmethod
    def _coerce_methods(cls, value: Any) -> tuple[str, ...] | None:
        return normalize_str_tuple(value)

    @model_validator(mode="after")
    def _validate_dates(self) -> TreasuryFilter:
        if self.date_from is not None and self.date_to is not None and self.date_from > self.date_to:
            raise ValueError(
                f"date_from must be <= date_to (got {self.date_from} > {self.date_to})"
            )
        return self


class AccountingSummary(BaseModel):
    """Consolidated period cash-flow statement across all 6 treasury sources."""

    treasury_additions_total: Decimal = Decimal("0.00")
    payments_total: Decimal = Decimal("0.00")
    refunds_total: Decimal = Decimal("0.00")
    expenses_total: Decimal = Decimal("0.00")
    supplier_payments_total: Decimal = Decimal("0.00")
    partner_inflows_total: Decimal = Decimal("0.00")
    partner_outflows_total: Decimal = Decimal("0.00")
    partner_net_total: Decimal = Decimal("0.00")
    total_inflows: Decimal = Decimal("0.00")
    total_outflows: Decimal = Decimal("0.00")
    net_cash: Decimal = Decimal("0.00")
    movement_count: int = 0


class BranchMethodCashRow(BaseModel):
    """Treasury movement summary grouped by `(branch_id, method)`."""

    branch_id: int | None
    branch_name: str
    method: str
    treasury_additions: Decimal = Decimal("0.00")
    payments: Decimal = Decimal("0.00")
    refunds: Decimal = Decimal("0.00")
    expenses: Decimal = Decimal("0.00")
    supplier_payments: Decimal = Decimal("0.00")
    partner_inflows: Decimal = Decimal("0.00")
    partner_outflows: Decimal = Decimal("0.00")
    partner_net: Decimal = Decimal("0.00")
    total_inflows: Decimal = Decimal("0.00")
    total_outflows: Decimal = Decimal("0.00")
    net_cash: Decimal = Decimal("0.00")
    movement_count: int = 0


class ReconciliationRow(BaseModel):
    """Invoice-level (or orphan movement) payment/proof/refund reconciliation verdict."""

    entity_key: str
    invoice_id: int | None
    branch_id: int | None = None
    branch_name: str = "Unassigned Branch"
    cairo_date: date | None = None
    invoice_total: Decimal = Decimal("0.00")
    stored_paid_amount: Decimal = Decimal("0.00")
    stored_remaining_amount: Decimal = Decimal("0.00")
    matched_payments_total: Decimal = Decimal("0.00")
    matched_refunds_total: Decimal = Decimal("0.00")
    payment_count: int = 0
    missing_proof_count: int = 0
    category: MismatchCategory
    variance_amount: Decimal = Decimal("0.00")
    detail: str


class TreasuryReconciliationReport(BaseModel):
    """Complete P4-T04 accounting summary, branch/method cash report & reconciliation."""

    analytics_schema: str = "analytics"
    filters: TreasuryFilter
    accounting_summary: AccountingSummary
    treasury_report: list[BranchMethodCashRow] = Field(default_factory=list)
    reconciliation_report: list[ReconciliationRow] = Field(default_factory=list)
    mismatch_counts: dict[str, int] = Field(default_factory=dict)
    total_mismatch_count: int = 0
    total_abs_variance: Decimal = Decimal("0.00")

    def accounting_summary_df(self) -> pd.DataFrame:
        return pd.DataFrame([self.accounting_summary.model_dump()])

    def treasury_report_df(self) -> pd.DataFrame:
        return df_from_models(self.treasury_report, BranchMethodCashRow)

    def branch_summary_df(self) -> pd.DataFrame:
        df = self.treasury_report_df()
        if df.empty:
            return df
        num_cols = [
            "treasury_additions",
            "payments",
            "refunds",
            "expenses",
            "supplier_payments",
            "partner_inflows",
            "partner_outflows",
            "partner_net",
            "total_inflows",
            "total_outflows",
            "net_cash",
            "movement_count",
        ]
        grouped = df.groupby(["branch_id", "branch_name"], dropna=False, sort=True)[num_cols].sum()
        return grouped.reset_index()

    def reconciliation_report_df(self) -> pd.DataFrame:
        return df_from_models(self.reconciliation_report, ReconciliationRow)

    def mismatches_df(self) -> pd.DataFrame:
        mismatches = [r for r in self.reconciliation_report if r.category != "matched"]
        return df_from_models(mismatches, ReconciliationRow)


# ---------------------------------------------------------------------------
# Pure Helpers — Movement Normalization & Discrepancy Classification
# ---------------------------------------------------------------------------
def _branch_label(branch_id: int | None, branch_meta: Mapping[int, str]) -> str:
    if branch_id is None:
        return "Unassigned Branch"
    return branch_meta.get(branch_id) or f"Branch #{branch_id}"


def _clean_method(val: Any) -> str:
    if is_missing_scalar(val):
        return "unspecified"
    cleaned = str(val).strip()
    return cleaned if cleaned else "unspecified"


def _synthesize_movements_from_separate_tables(
    *,
    treasury_additions: Sequence[Mapping[str, Any]] | pd.DataFrame,
    payments: Sequence[Mapping[str, Any]] | pd.DataFrame,
    refunds: Sequence[Mapping[str, Any]] | pd.DataFrame,
    expenses: Sequence[Mapping[str, Any]] | pd.DataFrame,
    partner_transactions: Sequence[Mapping[str, Any]] | pd.DataFrame,
    supplier_payments: Sequence[Mapping[str, Any]] | pd.DataFrame,
    invoice_branch_lookup: Mapping[int, int | None],
) -> list[dict[str, Any]]:
    """Build normalized unified movement dicts from individual treasury tables."""
    combined: list[dict[str, Any]] = []

    def _push(
        src: str,
        raw: Mapping[str, Any],
        pk_keys: tuple[str, ...],
        date_keys: tuple[str, ...],
        *,
        tx_type_key: str | None = None,
        method_key: str = "method",
        inherit_invoice_branch: bool = False,
    ) -> None:
        pk: int | None = None
        for k in pk_keys:
            pk = to_optional_int(raw.get(k))
            if pk is not None:
                break
        if pk is None:
            pk = len(combined) + 1
        inv_id = to_optional_int(raw.get("invoice_id"))
        bid = to_optional_int(raw.get("branch_id"))
        if bid is None and inherit_invoice_branch and inv_id is not None:
            bid = invoice_branch_lookup.get(inv_id)
        cdate: date | None = None
        for dk in date_keys:
            cdate = to_optional_date(raw.get(dk))
            if cdate is not None:
                break
        tx_type = (
            None
            if tx_type_key is None or is_missing_scalar(raw.get(tx_type_key))
            else str(raw.get(tx_type_key))
        )
        direction = classify_treasury_direction(src, tx_type)
        amt = to_clean_decimal(raw.get("amount")).quantize(MONEY_SCALE)
        signed = amt if direction == "IN" else -amt
        is_valid_raw = raw.get("is_valid_order")
        is_valid_mv = None if is_missing_scalar(is_valid_raw) else bool(is_valid_raw)
        combined.append(
            {
                "movement_key": f"{src}:{pk}",
                "source_table": src,
                "source_pk": pk,
                "branch_id": bid,
                "method": _clean_method(raw.get(method_key)),
                "direction": direction,
                "amount": amt,
                "signed_amount": signed,
                "transaction_type": tx_type,
                "invoice_id": inv_id,
                "cairo_date": cdate,
                "is_valid_order": is_valid_mv,
            }
        )

    for r in records_from_input(treasury_additions):
        _push("treasury_additions", r, ("id", "source_pk"), ("cairo_date", "created_at"))
    for r in records_from_input(payments):
        _push(
            "payments",
            r,
            ("payment_id", "id", "source_pk"),
            ("cairo_date", "paid_at"),
            inherit_invoice_branch=True,
        )
    for r in records_from_input(refunds):
        _push(
            "refunds",
            r,
            ("source_pk", "id"),
            ("cairo_date", "created_at"),
            tx_type_key="kind",
            method_key="payment_method" if "payment_method" in r else "method",
            inherit_invoice_branch=True,
        )
    for r in records_from_input(expenses):
        _push("expenses", r, ("expense_id", "id", "source_pk"), ("cairo_date", "created_at"))
    for r in records_from_input(partner_transactions):
        _push(
            "partner_transactions",
            r,
            ("id", "source_pk"),
            ("cairo_date", "created_at"),
            tx_type_key="transaction_type",
        )
    for r in records_from_input(supplier_payments):
        _push("supplier_payments", r, ("id", "source_pk"), ("cairo_date", "paid_at"))

    return combined


def _normalize_movements(
    movements: Sequence[Mapping[str, Any]] | pd.DataFrame,
    invoice_branch_lookup: Mapping[int, int | None],
) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for raw in records_from_input(movements):
        src = str(raw.get("source_table") or "").strip()
        if src not in TREASURY_SOURCE_TABLES:
            continue
        tx_type = (
            None
            if is_missing_scalar(raw.get("transaction_type"))
            else str(raw.get("transaction_type"))
        )
        raw_dir = raw.get("direction")
        direction = (
            str(raw_dir).strip().upper()
            if not is_missing_scalar(raw_dir) and str(raw_dir).strip().upper() in {"IN", "OUT"}
            else classify_treasury_direction(src, tx_type)
        )
        amt = to_clean_decimal(raw.get("amount")).quantize(MONEY_SCALE)
        signed = (
            to_clean_decimal(raw.get("signed_amount")).quantize(MONEY_SCALE)
            if not is_missing_scalar(raw.get("signed_amount"))
            else (amt if direction == "IN" else -amt)
        )
        inv_id = to_optional_int(raw.get("invoice_id"))
        bid = to_optional_int(raw.get("branch_id"))
        if bid is None and inv_id is not None:
            bid = invoice_branch_lookup.get(inv_id)
        is_valid_raw = raw.get("is_valid_order")
        is_valid_mv = None if is_missing_scalar(is_valid_raw) else bool(is_valid_raw)
        normalized.append(
            {
                "movement_key": str(raw.get("movement_key") or f"{src}:{raw.get('source_pk')}"),
                "source_table": src,
                "source_pk": to_optional_int(raw.get("source_pk")),
                "branch_id": bid,
                "method": _clean_method(raw.get("method")),
                "direction": direction,
                "amount": amt,
                "signed_amount": signed,
                "transaction_type": tx_type,
                "invoice_id": inv_id,
                "cairo_date": to_optional_date(raw.get("cairo_date")),
                "is_valid_order": is_valid_mv,
            }
        )
    return normalized


def _parse_invoice_meta(raw_inv: Mapping[str, Any]) -> dict[str, Any] | None:
    inv_id = to_optional_int(raw_inv.get("invoice_id"))
    if inv_id is None:
        inv_id = to_optional_int(raw_inv.get("id"))
    if inv_id is None:
        return None
    is_valid_raw = raw_inv.get("is_valid_order")
    if not is_missing_scalar(is_valid_raw):
        is_valid = bool(is_valid_raw)
    else:
        st_val = None if is_missing_scalar(raw_inv.get("status")) else raw_inv.get("status")
        dr_val = False if is_missing_scalar(raw_inv.get("is_draft")) else raw_inv.get("is_draft")
        is_valid = compute_is_valid_order(st_val, dr_val)
    return {
        "invoice_id": inv_id,
        "branch_id": to_optional_int(raw_inv.get("branch_id")),
        "is_valid_order": is_valid,
        "cairo_date": to_optional_date(raw_inv.get("cairo_date")),
        "total": to_clean_decimal(raw_inv.get("total")).quantize(MONEY_SCALE),
        "paid_amount": to_clean_decimal(raw_inv.get("paid_amount")).quantize(MONEY_SCALE),
        "remaining_amount": to_clean_decimal(raw_inv.get("remaining_amount")).quantize(
            MONEY_SCALE
        ),
    }


def _is_linked_record_valid(
    explicit_flag: bool | None,
    parent_inv: Mapping[str, Any] | None,
) -> bool:
    """Enforce consistent payment/refund validity across cash flows and reconciliation."""
    return explicit_flag is not False and (
        parent_inv is None or bool(parent_inv["is_valid_order"])
    )


def _normalize_payment_record(
    raw_pay: Mapping[str, Any],
    *,
    all_invoices_by_id: Mapping[int, Mapping[str, Any]],
    inv_branch_lookup: Mapping[int, int | None],
) -> dict[str, Any]:
    pay_id = to_optional_int(raw_pay.get("payment_id"))
    if pay_id is None:
        pay_id = to_optional_int(raw_pay.get("id"))
    cdate = to_optional_date(raw_pay.get("cairo_date"))
    if cdate is None:
        cdate = to_optional_date(raw_pay.get("paid_at"))
    inv_id = to_optional_int(raw_pay.get("invoice_id"))
    bid = to_optional_int(raw_pay.get("branch_id"))
    if bid is None and inv_id is not None:
        bid = inv_branch_lookup.get(inv_id)
    parent_inv = all_invoices_by_id.get(inv_id) if inv_id is not None else None
    is_valid_raw = raw_pay.get("is_valid_order")
    explicit_flag = None if is_missing_scalar(is_valid_raw) else bool(is_valid_raw)
    pay_valid = _is_linked_record_valid(explicit_flag, parent_inv)
    has_proof_val = raw_pay.get("has_proof")
    has_proof = False if is_missing_scalar(has_proof_val) else bool(has_proof_val)
    return {
        "payment_id": pay_id,
        "invoice_id": inv_id,
        "branch_id": bid,
        "cairo_date": cdate,
        "method": _clean_method(raw_pay.get("method")),
        "amount": to_clean_decimal(raw_pay.get("amount")).quantize(MONEY_SCALE),
        "has_proof": has_proof,
        "is_valid_order": pay_valid,
    }


# ---------------------------------------------------------------------------
# Public API — Record & Database Entry Points
# ---------------------------------------------------------------------------
def analyze_treasury_from_records(
    *,
    branches: Sequence[Mapping[str, Any]] | pd.DataFrame = (),
    invoices: Sequence[Mapping[str, Any]] | pd.DataFrame = (),
    payments: Sequence[Mapping[str, Any]] | pd.DataFrame = (),
    movements: Sequence[Mapping[str, Any]] | pd.DataFrame | None = None,
    treasury_additions: Sequence[Mapping[str, Any]] | pd.DataFrame = (),
    refunds: Sequence[Mapping[str, Any]] | pd.DataFrame = (),
    expenses: Sequence[Mapping[str, Any]] | pd.DataFrame = (),
    partner_transactions: Sequence[Mapping[str, Any]] | pd.DataFrame = (),
    supplier_payments: Sequence[Mapping[str, Any]] | pd.DataFrame = (),
    parent_invoices: Sequence[Mapping[str, Any]] | pd.DataFrame | None = None,
    reconciliation_payments: Sequence[Mapping[str, Any]] | pd.DataFrame | None = None,
    reconciliation_movements: Sequence[Mapping[str, Any]] | pd.DataFrame | None = None,
    treasury_filter: TreasuryFilter | None = None,
    analytics_schema: str = "analytics",
) -> TreasuryReconciliationReport:
    """
    Recompute treasury cash flows by `(branch, method)` and reconcile invoices
    against payments, proofs, and refunds purely from in-memory records/DataFrames.
    """
    safe_schema = validate_analytics_schema(analytics_schema)
    flt = treasury_filter or TreasuryFilter()

    branch_meta: dict[int, str] = {}
    for br in records_from_input(branches):
        bid = to_optional_int(br.get("branch_id"))
        if bid is None:
            bid = to_optional_int(br.get("id"))
        if bid is not None:
            name_raw = br.get("name")
            label = (
                str(name_raw).strip()
                if not is_missing_scalar(name_raw) and str(name_raw).strip()
                else f"Branch #{bid}"
            )
            branch_meta[bid] = label

    branch_filter = set(flt.branch_ids) if flt.branch_ids is not None else None
    method_filter = {m.lower() for m in flt.methods} if flt.methods is not None else None

    all_invoices_by_id: dict[int, dict[str, Any]] = {}
    if parent_invoices is not None:
        for raw_parent in records_from_input(parent_invoices):
            norm_parent = _parse_invoice_meta(raw_parent)
            if norm_parent is not None:
                all_invoices_by_id[norm_parent["invoice_id"]] = norm_parent

    scoped_invoices: list[dict[str, Any]] = []
    seen_inv_ids: set[int] = set()

    for raw_inv in records_from_input(invoices):
        norm_inv = _parse_invoice_meta(raw_inv)
        if norm_inv is None:
            continue
        inv_id = norm_inv["invoice_id"]
        is_valid = norm_inv["is_valid_order"]
        cdate = norm_inv["cairo_date"]
        bid = norm_inv["branch_id"]
        all_invoices_by_id[inv_id] = norm_inv

        if inv_id in seen_inv_ids:
            continue
        if not flt.include_cancelled and not is_valid:
            continue
        if (flt.date_from is not None or flt.date_to is not None) and (
            cdate is None
            or (flt.date_from is not None and cdate < flt.date_from)
            or (flt.date_to is not None and cdate > flt.date_to)
        ):
            continue
        if branch_filter is not None and (bid is None or bid not in branch_filter):
            continue
        seen_inv_ids.add(inv_id)
        scoped_invoices.append(norm_inv)

    inv_branch_lookup = {iid: inv["branch_id"] for iid, inv in all_invoices_by_id.items()}

    if movements is not None:
        raw_movements = _normalize_movements(movements, inv_branch_lookup)
    else:
        raw_movements = _synthesize_movements_from_separate_tables(
            treasury_additions=treasury_additions,
            payments=payments,
            refunds=refunds,
            expenses=expenses,
            partner_transactions=partner_transactions,
            supplier_payments=supplier_payments,
            invoice_branch_lookup=inv_branch_lookup,
        )

    payment_explicit_validity: dict[int, bool] = {}
    for pay_src in (payments, reconciliation_payments or ()):
        for raw_pay in records_from_input(pay_src):
            pid = to_optional_int(raw_pay.get("payment_id"))
            if pid is None:
                pid = to_optional_int(raw_pay.get("id"))
            raw_flag = raw_pay.get("is_valid_order")
            if pid is not None and not is_missing_scalar(raw_flag):
                payment_explicit_validity[pid] = bool(raw_flag)

    scoped_movements: list[dict[str, Any]] = []
    orphan_refunds: list[dict[str, Any]] = []

    for mv in raw_movements:
        cdate = mv["cairo_date"]
        bid = mv["branch_id"]
        meth_norm = mv["method"].lower()
        if (flt.date_from is not None or flt.date_to is not None) and (
            cdate is None
            or (flt.date_from is not None and cdate < flt.date_from)
            or (flt.date_to is not None and cdate > flt.date_to)
        ):
            continue
        if branch_filter is not None and (bid is None or bid not in branch_filter):
            continue
        if method_filter is not None and meth_norm not in method_filter:
            continue

        inv_id = mv["invoice_id"]
        parent_inv = all_invoices_by_id.get(inv_id) if inv_id is not None else None
        explicit_flag = mv.get("is_valid_order")
        if (
            explicit_flag is None
            and mv["source_table"] == "payments"
            and mv.get("source_pk") is not None
        ):
            explicit_flag = payment_explicit_validity.get(mv["source_pk"])
        if (
            not flt.include_cancelled
            and mv["source_table"] in {"payments", "refunds"}
            and not _is_linked_record_valid(explicit_flag, parent_inv)
        ):
            continue

        scoped_movements.append(mv)
        if mv["source_table"] == "refunds" and (
            inv_id is None or inv_id not in all_invoices_by_id
        ):
            orphan_refunds.append(mv)

    recon_refunds_by_inv: dict[int, list[dict[str, Any]]] = defaultdict(list)
    recon_mov_source = (
        _normalize_movements(reconciliation_movements, inv_branch_lookup)
        if reconciliation_movements is not None
        else raw_movements
    )
    for mv in recon_mov_source:
        if mv["source_table"] != "refunds":
            continue
        inv_id = mv["invoice_id"]
        if inv_id is None or inv_id not in seen_inv_ids:
            continue
        parent_inv = all_invoices_by_id.get(inv_id)
        if not flt.include_cancelled and not _is_linked_record_valid(
            mv.get("is_valid_order"), parent_inv
        ):
            continue
        recon_refunds_by_inv[inv_id].append(mv)

    # Aggregate Accounting Summary & (branch_id, method) Cash Matrix
    add_total = Decimal("0.00")
    pay_total = Decimal("0.00")
    ref_total = Decimal("0.00")
    exp_total = Decimal("0.00")
    sup_total = Decimal("0.00")
    part_in = Decimal("0.00")
    part_out = Decimal("0.00")

    bucket_map: dict[tuple[int | None, str], dict[str, Any]] = defaultdict(
        lambda: {
            "add": Decimal("0.00"),
            "pay": Decimal("0.00"),
            "ref": Decimal("0.00"),
            "exp": Decimal("0.00"),
            "sup": Decimal("0.00"),
            "pin": Decimal("0.00"),
            "pout": Decimal("0.00"),
            "cnt": 0,
        }
    )

    for mv in scoped_movements:
        src = mv["source_table"]
        amt = mv["amount"]
        direction = mv["direction"]
        b = bucket_map[(mv["branch_id"], mv["method"])]
        b["cnt"] += 1
        if src == "treasury_additions":
            add_total += amt
            b["add"] += amt
        elif src == "payments":
            pay_total += amt
            b["pay"] += amt
        elif src == "refunds":
            ref_total += amt
            b["ref"] += amt
        elif src == "expenses":
            exp_total += amt
            b["exp"] += amt
        elif src == "supplier_payments":
            sup_total += amt
            b["sup"] += amt
        elif src == "partner_transactions":
            if direction == "IN":
                part_in += amt
                b["pin"] += amt
            else:
                part_out += amt
                b["pout"] += amt

    part_net = (part_in - part_out).quantize(MONEY_SCALE)
    total_in = (add_total + pay_total + part_in).quantize(MONEY_SCALE)
    total_out = (ref_total + exp_total + sup_total + part_out).quantize(MONEY_SCALE)
    net_cash = (add_total + pay_total - ref_total - exp_total - sup_total + part_net).quantize(
        MONEY_SCALE
    )

    accounting_summary = AccountingSummary(
        treasury_additions_total=add_total.quantize(MONEY_SCALE),
        payments_total=pay_total.quantize(MONEY_SCALE),
        refunds_total=ref_total.quantize(MONEY_SCALE),
        expenses_total=exp_total.quantize(MONEY_SCALE),
        supplier_payments_total=sup_total.quantize(MONEY_SCALE),
        partner_inflows_total=part_in.quantize(MONEY_SCALE),
        partner_outflows_total=part_out.quantize(MONEY_SCALE),
        partner_net_total=part_net,
        total_inflows=total_in,
        total_outflows=total_out,
        net_cash=net_cash,
        movement_count=len(scoped_movements),
    )

    treasury_rows: list[BranchMethodCashRow] = []
    for bid, meth in sorted(
        bucket_map,
        key=lambda k: (1 if k[0] is None else 0, k[0] if k[0] is not None else 0, k[1].lower()),
    ):
        d = bucket_map[(bid, meth)]
        p_net = (d["pin"] - d["pout"]).quantize(MONEY_SCALE)
        t_in = (d["add"] + d["pay"] + d["pin"]).quantize(MONEY_SCALE)
        t_out = (d["ref"] + d["exp"] + d["sup"] + d["pout"]).quantize(MONEY_SCALE)
        row_net = (d["add"] + d["pay"] - d["ref"] - d["exp"] - d["sup"] + p_net).quantize(
            MONEY_SCALE
        )
        treasury_rows.append(
            BranchMethodCashRow(
                branch_id=bid,
                branch_name=_branch_label(bid, branch_meta),
                method=meth,
                treasury_additions=d["add"].quantize(MONEY_SCALE),
                payments=d["pay"].quantize(MONEY_SCALE),
                refunds=d["ref"].quantize(MONEY_SCALE),
                expenses=d["exp"].quantize(MONEY_SCALE),
                supplier_payments=d["sup"].quantize(MONEY_SCALE),
                partner_inflows=d["pin"].quantize(MONEY_SCALE),
                partner_outflows=d["pout"].quantize(MONEY_SCALE),
                partner_net=p_net,
                total_inflows=t_in,
                total_outflows=t_out,
                net_cash=row_net,
                movement_count=d["cnt"],
            )
        )

    # Reconcile Invoices vs Payments vs Proofs vs Refunds
    # Keep full receipts (across methods/dates) per scoped invoice so method/date filters do not
    # fabricate false `invoice_payment_mismatch` / `excess_refund` rows against stored `paid_amount`.
    payments_by_inv: dict[int, list[dict[str, Any]]] = defaultdict(list)
    seen_recon_pay_ids: set[int] = set()
    recon_pay_source = reconciliation_payments if reconciliation_payments is not None else payments
    for raw_pay in records_from_input(recon_pay_source):
        norm_pay = _normalize_payment_record(
            raw_pay,
            all_invoices_by_id=all_invoices_by_id,
            inv_branch_lookup=inv_branch_lookup,
        )
        pay_id = norm_pay["payment_id"]
        inv_id = norm_pay["invoice_id"]
        if pay_id is not None and pay_id in seen_recon_pay_ids:
            continue
        if not flt.include_cancelled and not norm_pay["is_valid_order"]:
            continue
        if pay_id is not None:
            seen_recon_pay_ids.add(pay_id)
        if inv_id is not None and inv_id in seen_inv_ids:
            payments_by_inv[inv_id].append(norm_pay)

    orphan_payments: list[dict[str, Any]] = []
    seen_pay_ids: set[int] = set()
    for raw_pay in records_from_input(payments):
        norm_pay = _normalize_payment_record(
            raw_pay,
            all_invoices_by_id=all_invoices_by_id,
            inv_branch_lookup=inv_branch_lookup,
        )
        pay_id = norm_pay["payment_id"]
        cdate = norm_pay["cairo_date"]
        inv_id = norm_pay["invoice_id"]
        bid = norm_pay["branch_id"]
        meth = norm_pay["method"]
        if pay_id is not None and pay_id in seen_pay_ids:
            continue
        if (flt.date_from is not None or flt.date_to is not None) and (
            cdate is None
            or (flt.date_from is not None and cdate < flt.date_from)
            or (flt.date_to is not None and cdate > flt.date_to)
        ):
            continue
        if branch_filter is not None and (bid is None or bid not in branch_filter):
            continue
        if method_filter is not None and meth.lower() not in method_filter:
            continue
        if not flt.include_cancelled and not norm_pay["is_valid_order"]:
            continue
        if pay_id is not None:
            seen_pay_ids.add(pay_id)
        if inv_id is None or inv_id not in all_invoices_by_id:
            orphan_payments.append(norm_pay)

    recon_rows: list[ReconciliationRow] = []
    for inv in sorted(scoped_invoices, key=lambda r: r["invoice_id"]):
        iid = inv["invoice_id"]
        inv_pays = payments_by_inv.get(iid, [])
        inv_refs = recon_refunds_by_inv.get(iid, [])
        pay_sum = sum((p["amount"] for p in inv_pays), Decimal("0.00")).quantize(MONEY_SCALE)
        ref_sum = sum((rf["amount"] for rf in inv_refs), Decimal("0.00")).quantize(MONEY_SCALE)
        missing_proofs = sum(1 for p in inv_pays if not p["has_proof"])

        inv_total = inv["total"]
        paid_stored = inv["paid_amount"]
        rem_stored = inv["remaining_amount"]

        balance_gap = (inv_total - (paid_stored + rem_stored)).quantize(MONEY_SCALE)
        pay_gap = (pay_sum - paid_stored).quantize(MONEY_SCALE)

        if abs(balance_gap) > VARIANCE_TOLERANCE:
            category: MismatchCategory = "invoice_balance_mismatch"
            variance = balance_gap
            detail = (
                f"Invoice #{iid}: total ({inv_total}) != paid ({paid_stored}) + remaining ({rem_stored})."
            )
        elif abs(pay_gap) > VARIANCE_TOLERANCE:
            category = "invoice_payment_mismatch"
            variance = pay_gap
            detail = (
                f"Invoice #{iid}: stored paid ({paid_stored}) differs from payment receipts ({pay_sum})."
            )
        elif ref_sum > pay_sum + VARIANCE_TOLERANCE:
            category = "excess_refund"
            variance = (ref_sum - pay_sum).quantize(MONEY_SCALE)
            detail = f"Invoice #{iid}: refunds ({ref_sum}) exceed matched payments ({pay_sum})."
        elif pay_sum > inv_total + VARIANCE_TOLERANCE:
            category = "overpaid_invoice"
            variance = (pay_sum - inv_total).quantize(MONEY_SCALE)
            detail = f"Invoice #{iid}: matched payments ({pay_sum}) exceed invoice total ({inv_total})."
        elif missing_proofs > 0:
            category = "missing_payment_proof"
            variance = sum(
                (p["amount"] for p in inv_pays if not p["has_proof"]),
                Decimal("0.00"),
            ).quantize(MONEY_SCALE)
            detail = f"Invoice #{iid}: {missing_proofs} payment receipt(s) lack proof verification."
        else:
            category = "matched"
            variance = Decimal("0.00")
            detail = f"Invoice #{iid}: payments, proof status, refunds, and balances reconcile."

        recon_rows.append(
            ReconciliationRow(
                entity_key=f"invoice:{iid}",
                invoice_id=iid,
                branch_id=inv["branch_id"],
                branch_name=_branch_label(inv["branch_id"], branch_meta),
                cairo_date=inv["cairo_date"],
                invoice_total=inv_total,
                stored_paid_amount=paid_stored,
                stored_remaining_amount=rem_stored,
                matched_payments_total=pay_sum,
                matched_refunds_total=ref_sum,
                payment_count=len(inv_pays),
                missing_proof_count=missing_proofs,
                category=category,
                variance_amount=variance,
                detail=detail,
            )
        )

    for idx, op in enumerate(orphan_payments, 1):
        recon_rows.append(
            ReconciliationRow(
                entity_key=f"orphan_payment:{op['payment_id'] if op['payment_id'] is not None else idx}",
                invoice_id=op["invoice_id"],
                branch_id=op["branch_id"],
                branch_name=_branch_label(op["branch_id"], branch_meta),
                cairo_date=op["cairo_date"],
                matched_payments_total=op["amount"],
                payment_count=1,
                missing_proof_count=0 if op["has_proof"] else 1,
                category="orphan_payment",
                variance_amount=op["amount"],
                detail=(
                    f"Payment #{op['payment_id']}: references missing invoice_id={op['invoice_id']}."
                ),
            )
        )

    for idx, orf in enumerate(orphan_refunds, 1):
        recon_rows.append(
            ReconciliationRow(
                entity_key=f"orphan_refund:{orf['source_pk'] if orf['source_pk'] is not None else idx}",
                invoice_id=orf["invoice_id"],
                branch_id=orf["branch_id"],
                branch_name=_branch_label(orf["branch_id"], branch_meta),
                cairo_date=orf["cairo_date"],
                matched_refunds_total=orf["amount"],
                category="orphan_refund",
                variance_amount=-orf["amount"],
                detail=f"Refund movement {orf['movement_key']} has no matching invoice.",
            )
        )

    counts = Counter(r.category for r in recon_rows)
    mismatch_rows = [r for r in recon_rows if r.category != "matched"]
    total_abs_var = sum((abs(r.variance_amount) for r in mismatch_rows), Decimal("0.00")).quantize(
        MONEY_SCALE
    )

    return TreasuryReconciliationReport(
        analytics_schema=safe_schema,
        filters=flt,
        accounting_summary=accounting_summary,
        treasury_report=treasury_rows,
        reconciliation_report=recon_rows,
        mismatch_counts=dict(sorted(counts.items())),
        total_mismatch_count=len(mismatch_rows),
        total_abs_variance=total_abs_var,
    )


@log_execution("analytics.treasury")
def analyze_treasury(
    *,
    session: Session | None = None,
    analytics_schema: str = "analytics",
    date_from: date | None = None,
    date_to: date | None = None,
    branch_ids: Sequence[int] | None = None,
    methods: Sequence[str] | None = None,
    include_cancelled: bool = False,
    require_consistent_snapshot: bool = True,
) -> TreasuryReconciliationReport:
    """Query `analytics` in a read-only `REPEATABLE READ` snapshot and reconcile treasury."""
    safe_schema = validate_analytics_schema(analytics_schema)
    flt = TreasuryFilter(
        date_from=date_from,
        date_to=date_to,
        branch_ids=branch_ids,
        methods=methods,
        include_cancelled=include_cancelled,
    )

    def _run(active_session: Session) -> TreasuryReconciliationReport:
        (
            branches,
            invoices,
            payments,
            movements,
            parent_invoices,
            recon_payments,
            recon_refunds,
        ) = load_treasury_tables(
            active_session,
            safe_schema,
            date_from=flt.date_from,
            effective_to=flt.date_to,
            branch_ids=flt.branch_ids,
        )
        report = analyze_treasury_from_records(
            branches=branches,
            invoices=invoices,
            payments=payments,
            movements=movements,
            parent_invoices=parent_invoices,
            reconciliation_payments=recon_payments,
            reconciliation_movements=recon_refunds,
            treasury_filter=flt,
            analytics_schema=safe_schema,
        )
        logger.info(
            "Treasury reconciliation complete: schema=%s, net_cash=%s, mismatches=%d",
            safe_schema,
            report.accounting_summary.net_cash,
            report.total_mismatch_count,
        )
        return report

    return execute_in_readonly_snapshot(
        session,
        require_consistent_snapshot=require_consistent_snapshot,
        fn=_run,
    )
