# analytics/kpis.py
"""
P4-T01: Executive KPI, Branch & Sales Rep Analytics (`analytics` schema only).

Computes executive revenue, collections, refunds, branch breakdown, sales rep
ranking & target attainment, payment method mix, and daily/weekly sales trends
using strict `Decimal` accounting precision and read-only SQL/snapshot queries
against the `analytics` star schema.

Guarantees:
- Strictly queries the `analytics` schema only (never reads or mutates `raw`/`staging`).
- Exact `Decimal` financial arithmetic matching PostgreSQL `SUM(...)` aggregates.
- Excludes cancelled & draft orders by default (`is_valid_order = TRUE`), toggleable
  via `include_cancelled=True`.
- Zero `ZeroDivisionError` on empty filter matches or missing/zero sales targets.
- Non-PII output suitable for BI cards and Streamlit (`@st.cache_data`) consumption.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pandas as pd
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from config.logging_config import get_logger, log_execution
from data_quality.rules._audit_common import quote_ident
from db.connection import get_session
from db.queries import begin_repeatable_read_sync, validate_schema_name

logger = get_logger(__name__)

ANALYTICS_READ_SCHEMAS: frozenset[str] = frozenset({"analytics"})

_TWO_PLACES = Decimal("0.01")
_FOUR_PLACES = Decimal("0.0001")
_HUNDRED = Decimal(100)


def _validate_analytics_schema(schema_name: str) -> str:
    safe = validate_schema_name(schema_name)
    if safe not in ANALYTICS_READ_SCHEMAS:
        raise PermissionError(
            f"Analytics modules must query from 'analytics' only, got {safe!r}."
        )
    return safe


def _to_decimal(val: Any, default: Decimal = Decimal(0)) -> Decimal:
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return default
    if isinstance(val, Decimal):
        return val
    return Decimal(str(val))


def _q2(val: Decimal) -> Decimal:
    return val.quantize(_TWO_PLACES)


def _q4(val: Decimal) -> Decimal:
    return val.quantize(_FOUR_PLACES)


def _safe_ratio(numerator: Decimal, denominator: Decimal) -> tuple[Decimal, Decimal]:
    """Return `(ratio_4dp, pct_2dp)` safely without `ZeroDivisionError`."""
    if denominator <= 0:
        return Decimal("0.0000"), Decimal("0.00")
    ratio = numerator / denominator
    return _q4(ratio), _q2(ratio * _HUNDRED)


# ---------------------------------------------------------------------------
# Filter & Typed Output Models
# ---------------------------------------------------------------------------
class KPIFilter(BaseModel):
    """Consolidated filter contract for Executive KPI & trend queries."""

    date_from: date | None = None
    date_to: date | None = None
    branch_ids: tuple[int, ...] | None = None
    sales_person_ids: tuple[int, ...] | None = None
    include_cancelled: bool = False

    @model_validator(mode="after")
    def _validate_date_range(self) -> KPIFilter:
        if self.date_from is not None and self.date_to is not None and self.date_from > self.date_to:
            raise ValueError(
                f"date_from ({self.date_from}) cannot be after date_to ({self.date_to})."
            )
        return self


class ExecutiveKPIs(BaseModel):
    """Top-level executive financial & operational KPIs."""

    gross_sales: Decimal = Decimal("0.00")
    discount_total: Decimal = Decimal("0.00")
    shipping_total: Decimal = Decimal("0.00")
    invoiced_total: Decimal = Decimal("0.00")
    net_sales: Decimal = Decimal("0.00")
    order_count: int = 0
    active_customers: int = 0
    aov: Decimal = Decimal("0.00")
    total_collected: Decimal = Decimal("0.00")
    payment_receipts_total: Decimal = Decimal("0.00")
    outstanding_receivables: Decimal = Decimal("0.00")
    collection_rate: Decimal = Decimal("0.0000")
    collection_rate_pct: Decimal = Decimal("0.00")
    refunds_count: int = 0
    refunds_amount: Decimal = Decimal("0.00")
    refund_rate: Decimal = Decimal("0.0000")
    refund_rate_pct: Decimal = Decimal("0.00")

    def to_metric_dict(self) -> dict[str, Any]:
        """
        Return Python-mode dictionary representation (`Decimal` values preserved).

        For JSON-compatible serialization with stringified `Decimal` precision,
        use `model_dump(mode="json")`.
        """
        return self.model_dump()


class BranchKPI(BaseModel):
    """Per-branch performance metrics."""

    branch_id: int | None
    branch_name: str
    active: bool = True
    order_count: int = 0
    gross_sales: Decimal = Decimal("0.00")
    invoiced_total: Decimal = Decimal("0.00")
    net_sales: Decimal = Decimal("0.00")
    aov: Decimal = Decimal("0.00")
    total_collected: Decimal = Decimal("0.00")
    outstanding_receivables: Decimal = Decimal("0.00")
    refunds_amount: Decimal = Decimal("0.00")
    collection_rate_pct: Decimal = Decimal("0.00")
    revenue_share_pct: Decimal = Decimal("0.00")


class SalesRepKPI(BaseModel):
    """Sales representative ranking and optional sales target attainment."""

    rank: int
    sales_person_id: int | None
    sales_person_name: str
    branch_id: int | None = None
    branch_name: str | None = None
    active: bool = True
    order_count: int = 0
    gross_sales: Decimal = Decimal("0.00")
    invoiced_total: Decimal = Decimal("0.00")
    net_sales: Decimal = Decimal("0.00")
    aov: Decimal = Decimal("0.00")
    total_collected: Decimal = Decimal("0.00")
    collection_rate_pct: Decimal = Decimal("0.00")
    target_amount: Decimal | None = None
    target_attainment_pct: Decimal | None = None


class PaymentMethodSummary(BaseModel):
    """Payment collection breakdown grouped by canonical payment method."""

    method: str
    payment_count: int = 0
    total_amount: Decimal = Decimal("0.00")
    share_pct: Decimal = Decimal("0.00")


class SalesTrendPoint(BaseModel):
    """Single daily or weekly sales/collections trend bucket."""

    period_start: date
    period_label: str
    order_count: int = 0
    gross_sales: Decimal = Decimal("0.00")
    invoiced_total: Decimal = Decimal("0.00")
    net_sales: Decimal = Decimal("0.00")
    total_collected: Decimal = Decimal("0.00")
    refunds_amount: Decimal = Decimal("0.00")


class ExecutiveDashboardSummary(BaseModel):
    """Complete P4-T01 output bundle combining KPIs, breakdowns, rankings, and trends."""

    analytics_schema: str
    filters: KPIFilter
    kpis: ExecutiveKPIs
    branch_breakdown: list[BranchKPI] = Field(default_factory=list)
    sales_rep_ranking: list[SalesRepKPI] = Field(default_factory=list)
    payment_method_breakdown: list[PaymentMethodSummary] = Field(default_factory=list)
    daily_trend: list[SalesTrendPoint] = Field(default_factory=list)
    weekly_trend: list[SalesTrendPoint] = Field(default_factory=list)
    targets_available: bool = False

    def branch_breakdown_df(self) -> pd.DataFrame:
        return pd.DataFrame([b.model_dump() for b in self.branch_breakdown])

    def sales_rep_ranking_df(self) -> pd.DataFrame:
        return pd.DataFrame([r.model_dump() for r in self.sales_rep_ranking])

    def daily_trend_df(self) -> pd.DataFrame:
        return pd.DataFrame([p.model_dump() for p in self.daily_trend])

    def weekly_trend_df(self) -> pd.DataFrame:
        return pd.DataFrame([p.model_dump() for p in self.weekly_trend])


# ---------------------------------------------------------------------------
# Pure Deterministic KPI Calculation Engine (Unit-Testable Without DB)
# ---------------------------------------------------------------------------
def _to_records(data: Sequence[dict[str, Any]] | pd.DataFrame | None) -> list[dict[str, Any]]:
    if data is None:
        return []
    if isinstance(data, pd.DataFrame):
        if data.empty:
            return []
        return data.to_dict(orient="records")
    return [dict(r) for r in data]


def _is_missing_scalar(val: Any) -> bool:
    return val is None or (not isinstance(val, (list, dict, tuple, set)) and bool(pd.isna(val)))


def _coerce_date(val: Any) -> date | None:
    if _is_missing_scalar(val):
        return None
    if isinstance(val, pd.Timestamp):
        return val.date()
    if hasattr(val, "date") and callable(val.date):
        return val.date()
    if isinstance(val, date):
        return val
    return date.fromisoformat(str(val))


def _coerce_int(val: Any) -> int | None:
    if _is_missing_scalar(val):
        return None
    return int(val)


def _target_in_date_range(month_str: Any, date_from: date | None, date_to: date | None) -> bool:
    if date_from is None and date_to is None:
        return True
    raw = str(month_str or "").strip()
    if len(raw) < 7 or raw[4] != "-":
        return True
    try:
        year = int(raw[:4])
        month = int(raw[5:7])
        m_start = date(year, month, 1)
        next_m = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
        m_end = next_m - timedelta(days=1)
    except ValueError:
        return True
    if date_from is not None and m_end < date_from:
        return False
    return not (date_to is not None and m_start > date_to)


def compute_kpis_from_records(
    *,
    invoices: Sequence[dict[str, Any]] | pd.DataFrame,
    branches: Sequence[dict[str, Any]] | pd.DataFrame,
    sales_people: Sequence[dict[str, Any]] | pd.DataFrame,
    payments: Sequence[dict[str, Any]] | pd.DataFrame = (),
    refunds: Sequence[dict[str, Any]] | pd.DataFrame = (),
    calendar_dates: Sequence[dict[str, Any]] | pd.DataFrame = (),
    sales_targets: Sequence[dict[str, Any]] | pd.DataFrame | None = None,
    kpi_filter: KPIFilter | None = None,
    analytics_schema: str = "analytics",
    fill_zero_days: bool = True,
) -> ExecutiveDashboardSummary:
    """
    Compute all P4-T01 executive KPIs, branch/rep breakdowns, and trends purely
    from extracted `analytics` records.
    """
    flt = kpi_filter or KPIFilter()
    inv_rows = _to_records(invoices)
    branch_rows = _to_records(branches)
    rep_rows = _to_records(sales_people)
    pay_rows = _to_records(payments)
    ref_rows = _to_records(refunds)
    cal_rows = _to_records(calendar_dates)
    target_rows = _to_records(sales_targets)

    branch_set = set(flt.branch_ids) if flt.branch_ids is not None else None
    rep_set = set(flt.sales_person_ids) if flt.sales_person_ids is not None else None

    # Unfiltered invoice lookup supports payment/refund rep resolution cleanly
    inv_by_id: dict[int, dict[str, Any]] = {}
    for row in inv_rows:
        iid = _coerce_int(row.get("invoice_id"))
        if iid is not None:
            inv_by_id[iid] = row

    matched_invoices: list[dict[str, Any]] = []
    matched_inv_ids: set[int] = set()
    for row in inv_rows:
        is_valid = bool(row.get("is_valid_order", True))
        if not flt.include_cancelled and not is_valid:
            continue
        cdate = _coerce_date(row.get("cairo_date"))
        if flt.date_from is not None and (cdate is None or cdate < flt.date_from):
            continue
        if flt.date_to is not None and (cdate is None or cdate > flt.date_to):
            continue
        bid = _coerce_int(row.get("branch_id"))
        if branch_set is not None and bid not in branch_set:
            continue
        sp_id = _coerce_int(row.get("sales_person_id"))
        if rep_set is not None and sp_id not in rep_set:
            continue
        matched_invoices.append(row)
        iid = _coerce_int(row.get("invoice_id"))
        if iid is not None:
            matched_inv_ids.add(iid)

    # Filter refunds independently by refund event date, branch, and parent invoice attribution
    matched_refunds: list[dict[str, Any]] = []
    for ref in ref_rows:
        ref_date = _coerce_date(ref.get("cairo_date"))
        if flt.date_from is not None and (ref_date is None or ref_date < flt.date_from):
            continue
        if flt.date_to is not None and (ref_date is None or ref_date > flt.date_to):
            continue
        ref_bid = _coerce_int(ref.get("branch_id"))
        ref_iid = _coerce_int(ref.get("invoice_id"))
        parent_inv = inv_by_id.get(ref_iid) if ref_iid is not None else None
        if ref_bid is None and parent_inv is not None:
            ref_bid = _coerce_int(parent_inv.get("branch_id"))
        if branch_set is not None and ref_bid not in branch_set:
            continue
        if rep_set is not None:
            parent_sp = _coerce_int(parent_inv.get("sales_person_id")) if parent_inv is not None else None
            if parent_sp not in rep_set:
                continue
        if not flt.include_cancelled and parent_inv is not None and not bool(parent_inv.get("is_valid_order", True)):
            continue
        matched_refunds.append(ref)

    # Filter payments consistently against matched invoices & date window
    matched_payments: list[dict[str, Any]] = []
    for pay in pay_rows:
        pay_iid = _coerce_int(pay.get("invoice_id"))
        if pay_iid is not None:
            if pay_iid not in matched_inv_ids:
                continue
        else:
            pdate = _coerce_date(pay.get("cairo_date"))
            if flt.date_from is not None and (pdate is None or pdate < flt.date_from):
                continue
            if flt.date_to is not None and (pdate is None or pdate > flt.date_to):
                continue
            pbid = _coerce_int(pay.get("branch_id"))
            if branch_set is not None and pbid not in branch_set:
                continue
            if rep_set is not None:
                continue
        matched_payments.append(pay)

    # 1. Core KPI Totals
    gross_sales = _q2(sum((_to_decimal(r.get("subtotal")) for r in matched_invoices), Decimal(0)))
    discount_total = _q2(sum((_to_decimal(r.get("discount_amount")) for r in matched_invoices), Decimal(0)))
    shipping_total = _q2(sum((_to_decimal(r.get("shipping_price")) for r in matched_invoices), Decimal(0)))
    invoiced_total = _q2(sum((_to_decimal(r.get("total")) for r in matched_invoices), Decimal(0)))
    total_collected = _q2(sum((_to_decimal(r.get("paid_amount")) for r in matched_invoices), Decimal(0)))
    outstanding_receivables = _q2(
        sum((_to_decimal(r.get("remaining_amount")) for r in matched_invoices), Decimal(0))
    )
    order_count = len(matched_invoices)
    active_customers = len(
        {
            cid
            for r in matched_invoices
            if (cid := _coerce_int(r.get("customer_id"))) is not None
        }
    )
    aov = _q2(invoiced_total / order_count) if order_count > 0 else Decimal("0.00")

    payment_receipts_total = _q2(sum((_to_decimal(p.get("amount")) for p in matched_payments), Decimal(0)))
    refunds_count = len(matched_refunds)
    refunds_amount = _q2(sum((_to_decimal(r.get("amount")) for r in matched_refunds), Decimal(0)))
    net_sales = _q2(invoiced_total - refunds_amount)

    collection_rate, collection_rate_pct = _safe_ratio(total_collected, invoiced_total)
    refund_rate, refund_rate_pct = _safe_ratio(refunds_amount, invoiced_total)

    kpis = ExecutiveKPIs(
        gross_sales=gross_sales,
        discount_total=discount_total,
        shipping_total=shipping_total,
        invoiced_total=invoiced_total,
        net_sales=net_sales,
        order_count=order_count,
        active_customers=active_customers,
        aov=aov,
        total_collected=total_collected,
        payment_receipts_total=payment_receipts_total,
        outstanding_receivables=outstanding_receivables,
        collection_rate=collection_rate,
        collection_rate_pct=collection_rate_pct,
        refunds_count=refunds_count,
        refunds_amount=refunds_amount,
        refund_rate=refund_rate,
        refund_rate_pct=refund_rate_pct,
    )

    # 2. Branch Breakdown (include all matching `dim_branches`, plus Unassigned only if orders/refunds exist)
    branch_meta: dict[int, dict[str, Any]] = {}
    for b in branch_rows:
        bid = _coerce_int(b.get("branch_id"))
        if bid is not None and (branch_set is None or bid in branch_set):
            branch_meta[bid] = b

    inv_by_branch: dict[int | None, list[dict[str, Any]]] = defaultdict(list)
    for r in matched_invoices:
        inv_by_branch[_coerce_int(r.get("branch_id"))].append(r)

    ref_by_branch: dict[int | None, Decimal] = defaultdict(Decimal)
    ref_by_rep: dict[int | None, Decimal] = defaultdict(Decimal)
    resolved_ref_rep_keys: set[int | None] = set()
    for ref in matched_refunds:
        ref_iid = _coerce_int(ref.get("invoice_id"))
        parent_inv = inv_by_id.get(ref_iid) if ref_iid is not None else None
        bid = _coerce_int(ref.get("branch_id"))
        if bid is None and parent_inv is not None:
            bid = _coerce_int(parent_inv.get("branch_id"))
        amt = _to_decimal(ref.get("amount"))
        ref_by_branch[bid] += amt
        if parent_inv is not None:
            sp_key = _coerce_int(parent_inv.get("sales_person_id"))
            ref_by_rep[sp_key] += amt
            resolved_ref_rep_keys.add(sp_key)

    observed_branch_ids = {k for k in inv_by_branch if k is not None} | {
        k for k in ref_by_branch if k is not None
    }
    branch_keys: list[int | None] = sorted(set(branch_meta.keys()) | observed_branch_ids)
    if None in inv_by_branch or None in ref_by_branch:
        branch_keys.append(None)

    branch_breakdown: list[BranchKPI] = []
    for bid in branch_keys:
        rows_b = inv_by_branch.get(bid, [])
        cnt_b = len(rows_b)
        gross_b = _q2(sum((_to_decimal(r.get("subtotal")) for r in rows_b), Decimal(0)))
        inv_b = _q2(sum((_to_decimal(r.get("total")) for r in rows_b), Decimal(0)))
        coll_b = _q2(sum((_to_decimal(r.get("paid_amount")) for r in rows_b), Decimal(0)))
        out_b = _q2(sum((_to_decimal(r.get("remaining_amount")) for r in rows_b), Decimal(0)))
        ref_b = _q2(ref_by_branch.get(bid, Decimal(0)))
        net_b = _q2(inv_b - ref_b)
        aov_b = _q2(inv_b / cnt_b) if cnt_b > 0 else Decimal("0.00")
        _, coll_pct_b = _safe_ratio(coll_b, inv_b)
        _, share_pct_b = _safe_ratio(inv_b, invoiced_total)
        meta_b = branch_meta.get(bid) if bid is not None else None
        b_label = str(meta_b["name"]) if meta_b else ("Unassigned Branch" if bid is None else f"Branch #{bid}")
        branch_breakdown.append(
            BranchKPI(
                branch_id=bid,
                branch_name=b_label,
                active=bool(meta_b.get("active", True)) if meta_b else True,
                order_count=cnt_b,
                gross_sales=gross_b,
                invoiced_total=inv_b,
                net_sales=net_b,
                aov=aov_b,
                total_collected=coll_b,
                outstanding_receivables=out_b,
                refunds_amount=ref_b,
                collection_rate_pct=coll_pct_b,
                revenue_share_pct=share_pct_b,
            )
        )
    branch_breakdown.sort(key=lambda b: (-b.invoiced_total, -b.order_count, b.branch_id if b.branch_id is not None else 10**9))

    # 3. Sales Targets & Rep Ranking
    target_by_rep: dict[int, Decimal] = defaultdict(Decimal)
    targets_present = False
    for tgt in target_rows:
        sp_id = _coerce_int(tgt.get("sales_person_id"))
        if sp_id is None:
            continue
        if not _target_in_date_range(tgt.get("month"), flt.date_from, flt.date_to):
            continue
        target_by_rep[sp_id] += _to_decimal(tgt.get("target_amount"))
        targets_present = True

    all_rep_meta: dict[int, dict[str, Any]] = {}
    eligible_roster_keys: set[int] = set()
    for sp in rep_rows:
        sp_id = _coerce_int(sp.get("sales_person_id"))
        if sp_id is None:
            continue
        all_rep_meta[sp_id] = sp
        sp_bid = _coerce_int(sp.get("branch_id"))
        if (branch_set is None or sp_bid in branch_set) and (rep_set is None or sp_id in rep_set):
            eligible_roster_keys.add(sp_id)

    inv_by_rep: dict[int | None, list[dict[str, Any]]] = defaultdict(list)
    for r in matched_invoices:
        inv_by_rep[_coerce_int(r.get("sales_person_id"))].append(r)

    observed_rep_keys = set(inv_by_rep.keys()) | resolved_ref_rep_keys
    rep_keys: list[int | None] = sorted(eligible_roster_keys | {k for k in observed_rep_keys if k is not None})
    if None in observed_rep_keys:
        rep_keys.append(None)

    all_branch_names = {
        bid: str(b["name"])
        for b in branch_rows
        if (bid := _coerce_int(b.get("branch_id"))) is not None
    }

    rep_unsorted: list[SalesRepKPI] = []
    for sp_id in rep_keys:
        rows_r = inv_by_rep.get(sp_id, [])
        cnt_r = len(rows_r)
        gross_r = _q2(sum((_to_decimal(r.get("subtotal")) for r in rows_r), Decimal(0)))
        inv_r = _q2(sum((_to_decimal(r.get("total")) for r in rows_r), Decimal(0)))
        coll_r = _q2(sum((_to_decimal(r.get("paid_amount")) for r in rows_r), Decimal(0)))
        ref_r = _q2(ref_by_rep.get(sp_id, Decimal(0)))
        net_r = _q2(inv_r - ref_r)
        aov_r = _q2(inv_r / cnt_r) if cnt_r > 0 else Decimal("0.00")
        _, coll_pct_r = _safe_ratio(coll_r, inv_r)

        meta_r = all_rep_meta.get(sp_id) if sp_id is not None else None
        sp_bid = _coerce_int(meta_r.get("branch_id")) if meta_r else None
        tgt_amt = _q2(target_by_rep[sp_id]) if (sp_id is not None and sp_id in target_by_rep) else None
        _, att_pct = _safe_ratio(net_r, tgt_amt) if (tgt_amt is not None and tgt_amt > 0) else (Decimal(0), None)
        # Redact raw personal names behind pseudonymous BI identifier (zero-PII policy)
        rep_label = f"Rep #{sp_id}" if sp_id is not None else "Unassigned Rep"

        rep_unsorted.append(
            SalesRepKPI(
                rank=0,
                sales_person_id=sp_id,
                sales_person_name=rep_label,
                branch_id=sp_bid,
                branch_name=all_branch_names.get(sp_bid) if sp_bid is not None else None,
                active=bool(meta_r.get("active", True)) if meta_r else True,
                order_count=cnt_r,
                gross_sales=gross_r,
                invoiced_total=inv_r,
                net_sales=net_r,
                aov=aov_r,
                total_collected=coll_r,
                collection_rate_pct=coll_pct_r,
                target_amount=tgt_amt,
                target_attainment_pct=att_pct,
            )
        )

    rep_unsorted.sort(
        key=lambda rp: (
            -rp.net_sales,
            -rp.invoiced_total,
            -rp.order_count,
            rp.sales_person_id if rp.sales_person_id is not None else 10**9,
        )
    )
    sales_rep_ranking = [
        rp.model_copy(update={"rank": idx}) for idx, rp in enumerate(rep_unsorted, start=1)
    ]

    # 4. Payment Method Breakdown
    pay_counts: dict[str, int] = defaultdict(int)
    pay_amounts: dict[str, Decimal] = defaultdict(Decimal)
    for pay in matched_payments:
        method = str(pay.get("method") or "unknown").strip() or "unknown"
        pay_counts[method] += 1
        pay_amounts[method] += _to_decimal(pay.get("amount"))

    payment_method_breakdown: list[PaymentMethodSummary] = []
    for method, amt in sorted(pay_amounts.items(), key=lambda kv: (-kv[1], kv[0])):
        q_amt = _q2(amt)
        _, share_pct = _safe_ratio(q_amt, payment_receipts_total)
        payment_method_breakdown.append(
            PaymentMethodSummary(
                method=method,
                payment_count=pay_counts[method],
                total_amount=q_amt,
                share_pct=share_pct,
            )
        )

    # 5. Daily & Weekly Sales Trends
    day_orders: dict[date, list[dict[str, Any]]] = defaultdict(list)
    for r in matched_invoices:
        cdate = _coerce_date(r.get("cairo_date"))
        if cdate is not None:
            day_orders[cdate].append(r)

    day_refunds: dict[date, Decimal] = defaultdict(Decimal)
    for ref in matched_refunds:
        cdate = _coerce_date(ref.get("cairo_date"))
        if cdate is not None:
            day_refunds[cdate] += _to_decimal(ref.get("amount"))

    active_dates = sorted(set(day_orders.keys()) | set(day_refunds.keys()))
    all_trend_days: list[date] = []
    if active_dates:
        cal_dates_filtered = sorted(
            d
            for row in cal_rows
            if (d := _coerce_date(row.get("calendar_date"))) is not None
            and (flt.date_from is None or d >= flt.date_from)
            and (flt.date_to is None or d <= flt.date_to)
        )
        start_d = flt.date_from or min(active_dates[0], cal_dates_filtered[0] if cal_dates_filtered else active_dates[0])
        end_d = flt.date_to or max(active_dates[-1], cal_dates_filtered[-1] if cal_dates_filtered else active_dates[-1])
        if fill_zero_days:
            cur = start_d
            while True:
                all_trend_days.append(cur)
                if cur >= end_d:
                    break
                cur += timedelta(days=1)
        else:
            all_trend_days = active_dates

    daily_trend: list[SalesTrendPoint] = []
    week_buckets: dict[date, dict[str, Any]] = {}
    for d in all_trend_days:
        d_rows = day_orders.get(d, [])
        d_cnt = len(d_rows)
        d_gross = _q2(sum((_to_decimal(r.get("subtotal")) for r in d_rows), Decimal(0)))
        d_inv = _q2(sum((_to_decimal(r.get("total")) for r in d_rows), Decimal(0)))
        d_coll = _q2(sum((_to_decimal(r.get("paid_amount")) for r in d_rows), Decimal(0)))
        d_ref = _q2(day_refunds.get(d, Decimal(0)))
        d_net = _q2(d_inv - d_ref)
        daily_trend.append(
            SalesTrendPoint(
                period_start=d,
                period_label=d.isoformat(),
                order_count=d_cnt,
                gross_sales=d_gross,
                invoiced_total=d_inv,
                net_sales=d_net,
                total_collected=d_coll,
                refunds_amount=d_ref,
            )
        )

        w_start = d - timedelta(days=d.weekday())
        bucket = week_buckets.setdefault(
            w_start,
            {
                "order_count": 0,
                "gross_sales": Decimal(0),
                "invoiced_total": Decimal(0),
                "total_collected": Decimal(0),
                "refunds_amount": Decimal(0),
            },
        )
        bucket["order_count"] += d_cnt
        bucket["gross_sales"] += d_gross
        bucket["invoiced_total"] += d_inv
        bucket["total_collected"] += d_coll
        bucket["refunds_amount"] += d_ref

    weekly_trend: list[SalesTrendPoint] = []
    for w_start in sorted(week_buckets.keys()):
        b = week_buckets[w_start]
        iso_year, iso_week, _ = w_start.isocalendar()
        w_inv = _q2(b["invoiced_total"])
        w_ref = _q2(b["refunds_amount"])
        weekly_trend.append(
            SalesTrendPoint(
                period_start=w_start,
                period_label=f"{iso_year}-W{iso_week:02d}",
                order_count=int(b["order_count"]),
                gross_sales=_q2(b["gross_sales"]),
                invoiced_total=w_inv,
                net_sales=_q2(w_inv - w_ref),
                total_collected=_q2(b["total_collected"]),
                refunds_amount=w_ref,
            )
        )

    return ExecutiveDashboardSummary(
        analytics_schema=analytics_schema,
        filters=flt,
        kpis=kpis,
        branch_breakdown=branch_breakdown,
        sales_rep_ranking=sales_rep_ranking,
        payment_method_breakdown=payment_method_breakdown,
        daily_trend=daily_trend,
        weekly_trend=weekly_trend,
        targets_available=targets_present,
    )


# ---------------------------------------------------------------------------
# PostgreSQL Reader & Public Entry Point (`analytics` Schema Only)
# ---------------------------------------------------------------------------
@log_execution("analytics.kpis")
def compute_executive_kpis(
    *,
    session: Session | None = None,
    analytics_schema: str = "analytics",
    date_from: date | None = None,
    date_to: date | None = None,
    branch_ids: Sequence[int] | None = None,
    sales_person_ids: Sequence[int] | None = None,
    include_cancelled: bool = False,
    fill_zero_days: bool = True,
    sales_targets: Sequence[dict[str, Any]] | pd.DataFrame | None = None,
    require_consistent_snapshot: bool = True,
) -> ExecutiveDashboardSummary:
    """
    Query `analytics` tables inside a read-only consistent snapshot and return
    executive KPIs, branch breakdown, sales rep ranking, payment mix, and trends.
    """
    safe_schema = _validate_analytics_schema(analytics_schema)
    flt = KPIFilter(
        date_from=date_from,
        date_to=date_to,
        branch_ids=tuple(branch_ids) if branch_ids is not None else None,
        sales_person_ids=tuple(sales_person_ids) if sales_person_ids is not None else None,
        include_cancelled=include_cancelled,
    )
    q = quote_ident(safe_schema)

    def _run_with_session(active_session: Session) -> ExecutiveDashboardSummary:
        if isinstance(active_session, Session) and (
            active_session.new or active_session.dirty or active_session.deleted
        ):
            raise ValueError(
                "compute_executive_kpis cannot run on a Session with pending ORM changes."
            )

        started_tx = False
        try:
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
                if isinstance(active_session, Session):
                    started_tx = bool(callable(in_tx) and in_tx())
                    active_session.execute(text("SET TRANSACTION READ ONLY"))
            elif session is not None and require_consistent_snapshot:
                iso_raw = active_session.execute(text("SHOW transaction_isolation")).scalar()
                ro_raw = active_session.execute(text("SHOW transaction_read_only")).scalar()
                iso_norm = str(iso_raw or "").strip().lower()
                ro_norm = str(ro_raw or "").strip().lower()
                if iso_norm not in {"repeatable read", "serializable"} or ro_norm != "on":
                    raise ValueError(
                        "Active caller transaction must use REPEATABLE READ/SERIALIZABLE isolation "
                        f"and READ ONLY mode for consistent KPI snapshots (got isolation={iso_raw!r}, "
                        f"read_only={ro_raw!r}). Pass require_consistent_snapshot=False only to query "
                        "uncommitted caller transaction changes."
                    )

            invoices = (
                active_session.execute(
                    text(
                        f"SELECT invoice_id, customer_id, branch_id, sales_person_id, "
                        f"status, is_draft, is_valid_order, subtotal, discount_amount, "
                        f"shipping_price, total, paid_amount, remaining_amount, cairo_date "
                        f"FROM {q}.fact_invoices"
                    )
                )
                .mappings()
                .all()
            )
            branches = (
                active_session.execute(
                    text(f"SELECT branch_id, name, active FROM {q}.dim_branches")
                )
                .mappings()
                .all()
            )
            sales_people = (
                active_session.execute(
                    text(f"SELECT sales_person_id, branch_id, active FROM {q}.dim_sales_people")
                )
                .mappings()
                .all()
            )
            payments = (
                active_session.execute(
                    text(
                        f"SELECT payment_id, invoice_id, branch_id, amount, method, cairo_date "
                        f"FROM {q}.fact_payments"
                    )
                )
                .mappings()
                .all()
            )
            refunds = (
                active_session.execute(
                    text(
                        f"SELECT source_pk, invoice_id, branch_id, amount, cairo_date "
                        f"FROM {q}.fact_treasury_movements WHERE source_table = 'refunds'"
                    )
                )
                .mappings()
                .all()
            )
            cal_dates = (
                active_session.execute(
                    text(f"SELECT calendar_date FROM {q}.dim_dates ORDER BY calendar_date")
                )
                .mappings()
                .all()
            )

            resolved_targets: Sequence[dict[str, Any]] | pd.DataFrame | None = sales_targets
            if resolved_targets is None:
                has_targets_tbl = active_session.execute(
                    text("SELECT to_regclass(:reg)"),
                    {"reg": f"{safe_schema}.sales_targets"},
                ).scalar_one()
                if has_targets_tbl is not None:
                    resolved_targets = [
                        dict(r)
                        for r in active_session.execute(
                            text(f"SELECT sales_person_id, month, target_amount FROM {q}.sales_targets")
                        )
                        .mappings()
                        .all()
                    ]

            return compute_kpis_from_records(
                invoices=[dict(r) for r in invoices],
                branches=[dict(r) for r in branches],
                sales_people=[dict(r) for r in sales_people],
                payments=[dict(r) for r in payments],
                refunds=[dict(r) for r in refunds],
                calendar_dates=[dict(r) for r in cal_dates],
                sales_targets=resolved_targets,
                kpi_filter=flt,
                analytics_schema=safe_schema,
                fill_zero_days=fill_zero_days,
            )
        finally:
            if session is not None and started_tx:
                active_session.rollback()

    if session is not None:
        return _run_with_session(session)
    with get_session() as read_session:
        return _run_with_session(read_session)
