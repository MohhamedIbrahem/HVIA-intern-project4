# etl/transform.py
"""
P3-T06 (Part 2): Deterministic Transformations & Star-Schema Shaping (`staging` -> `analytics`).

Pure transformation layer converting extracted `staging` tables and `dq_audit`
metrics into validated `analytics` star-schema dimensions, facts, DQ summary
metrics, and lineage records.

Non-Negotiable Guarantees:
- Zero historical invoice/item price mutations (`unit_sale_price`, `unit_cost_price`,
  `line_total`, `subtotal`, `total`, `paid_amount` pass through verbatim).
- Zero raw PII logged in structured summaries.
- Exact `Africa/Cairo` calendar date derivations (`cairo_date`) and exact
  `Decimal` margin classification (`High (≥40%)`, `Normal (20%–<40%)`,
  `Low (<20%)`, `Invalid (zero price)`).
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

from etl.extract import ExtractedDataset, ExtractManifest

CAIRO_TZ = ZoneInfo("Africa/Cairo")

MARGIN_BAND_HIGH = "High (≥40%)"
MARGIN_BAND_NORMAL = "Normal (20%–<40%)"
MARGIN_BAND_LOW = "Low (<20%)"
MARGIN_BAND_INVALID = "Invalid (zero price)"

MarginBand = Literal[
    "High (≥40%)",
    "Normal (20%–<40%)",
    "Low (<20%)",
    "Invalid (zero price)",
]


# ---------------------------------------------------------------------------
# Pure Deterministic Derivation Helpers
# ---------------------------------------------------------------------------
class MarginMetrics(BaseModel):
    """Exact margin derivation for a catalog product or invoice line item."""

    unit_margin: Decimal
    margin_amount: Decimal
    margin_pct: Decimal | None = None
    margin_band: MarginBand


def _to_decimal(val: Any, default: Decimal = Decimal(0)) -> Decimal:
    if val is None:
        return default
    if isinstance(val, Decimal):
        return val
    return Decimal(str(val))


def to_cairo_date(ts: datetime | date | str | None) -> date | None:
    """Convert a timestamp (naive assumed UTC) or date into its `Africa/Cairo` calendar date."""
    if ts is None:
        return None
    if isinstance(ts, datetime):
        aware = ts if ts.tzinfo is not None else ts.replace(tzinfo=UTC)
        return aware.astimezone(CAIRO_TZ).date()
    if isinstance(ts, date):
        return ts
    if isinstance(ts, str):
        parsed = datetime.fromisoformat(ts)
        aware = parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
        return aware.astimezone(CAIRO_TZ).date()
    raise TypeError(f"Unsupported timestamp type for cairo_date conversion: {type(ts).__name__}")


def _date_key(d: date | None) -> int | None:
    return (d.year * 10000 + d.month * 100 + d.day) if d is not None else None


def compute_is_valid_order(status: Any, is_draft: Any = False) -> bool:
    """Return True for confirmed/active non-cancelled, non-draft orders."""
    status_norm = str(status or "").strip().upper()
    return status_norm != "CANCELLED" and not bool(is_draft)


def compute_margin_metrics(
    sale_price: Decimal | float | None,
    cost_price: Decimal | float | None,
    quantity: Decimal | float = 1,
) -> MarginMetrics:
    """
    Compute unit margin, total line `margin_amount`, `margin_pct`, and `margin_band`.

    Band boundaries (on unrounded `margin_pct = (sale - cost) / sale`):
    - `sale_price <= 0` or `None` -> `"Invalid (zero price)"`, `margin_pct = None`
      (when `sale_price <= 0` with non-null `sale_price`, `unit_margin` and `margin_amount`
      still capture the real margin loss from `(sale - cost)` and `(sale - cost) * qty`)
    - `margin_pct >= 0.40` -> `"High (≥40%)"`
    - `0.20 <= margin_pct < 0.40` -> `"Normal (20%–<40%)"`
    - `margin_pct < 0.20` -> `"Low (<20%)"`
    """
    if sale_price is None:
        return MarginMetrics(
            unit_margin=Decimal("0.00"),
            margin_amount=Decimal("0.00"),
            margin_pct=None,
            margin_band=MARGIN_BAND_INVALID,
        )
    sale = _to_decimal(sale_price)
    cost = _to_decimal(cost_price, default=Decimal(0))
    qty = _to_decimal(quantity, default=Decimal(1))

    unit_margin = (sale - cost).quantize(Decimal("0.01"))
    margin_amount = ((sale - cost) * qty).quantize(Decimal("0.01"))

    if sale <= 0:
        return MarginMetrics(
            unit_margin=unit_margin,
            margin_amount=margin_amount,
            margin_pct=None,
            margin_band=MARGIN_BAND_INVALID,
        )

    unit_margin = (sale - cost).quantize(Decimal("0.01"))
    margin_amount = ((sale - cost) * qty).quantize(Decimal("0.01"))
    exact_ratio = (sale - cost) / sale
    if exact_ratio >= Decimal("0.40"):
        band: MarginBand = MARGIN_BAND_HIGH
    elif exact_ratio >= Decimal("0.20"):
        band = MARGIN_BAND_NORMAL
    else:
        band = MARGIN_BAND_LOW

    return MarginMetrics(
        unit_margin=unit_margin,
        margin_amount=margin_amount,
        margin_pct=exact_ratio.quantize(Decimal("0.000001")),
        margin_band=band,
    )


def classify_treasury_direction(source_table: str, transaction_type: Any = None) -> Literal["IN", "OUT"]:
    """Determine cash inflow (`IN`) vs outflow (`OUT`) for unified treasury movements."""
    if source_table in {"treasury_additions", "payments"}:
        return "IN"
    if source_table in {"refunds", "expenses", "supplier_payments"}:
        return "OUT"
    if source_table == "partner_transactions":
        norm = str(transaction_type or "").strip().lower()
        if norm in {"deposit", "addition", "in", "credit", "contribution", "إيداع"}:
            return "IN"
        return "OUT"
    raise ValueError(f"Unsupported treasury source_table: {source_table!r}")


# ---------------------------------------------------------------------------
# Transform Bundle Container
# ---------------------------------------------------------------------------
class TransformBundle(BaseModel):
    """Complete shaped star-schema dataset ready for atomic loading into `analytics`."""

    etl_batch_id: str
    source_schema: str
    dim_customers: list[dict[str, Any]] = Field(default_factory=list)
    dim_products: list[dict[str, Any]] = Field(default_factory=list)
    dim_branches: list[dict[str, Any]] = Field(default_factory=list)
    dim_sales_people: list[dict[str, Any]] = Field(default_factory=list)
    dim_dates: list[dict[str, Any]] = Field(default_factory=list)
    fact_invoices: list[dict[str, Any]] = Field(default_factory=list)
    fact_invoice_items: list[dict[str, Any]] = Field(default_factory=list)
    fact_payments: list[dict[str, Any]] = Field(default_factory=list)
    fact_treasury_movements: list[dict[str, Any]] = Field(default_factory=list)
    fact_expenses: list[dict[str, Any]] = Field(default_factory=list)
    dq_summary_metrics: list[dict[str, Any]] = Field(default_factory=list)
    lineage_records: list[dict[str, str]] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Dimension & Fact Builders
# ---------------------------------------------------------------------------
def _build_dim_dates(dates_seen: set[date]) -> list[dict[str, Any]]:
    """Build a continuous daily calendar dimension across `[min_date .. max_date]`."""
    if not dates_seen:
        return []
    start = min(dates_seen)
    end = max(dates_seen)
    rows: list[dict[str, Any]] = []
    cur = start
    while cur <= end:
        iso_cal = cur.isocalendar()
        rows.append(
            {
                "date_key": _date_key(cur),
                "calendar_date": cur,
                "year": cur.year,
                "quarter": (cur.month - 1) // 3 + 1,
                "month": cur.month,
                "month_name": cur.strftime("%B"),
                "week_of_year": int(iso_cal.week),
                "day_of_month": cur.day,
                "day_of_week": cur.weekday(),
                "day_name": cur.strftime("%A"),
                # Egypt business calendar weekend is Friday (4) & Saturday (5)
                "is_weekend": cur.weekday() in (4, 5),
            }
        )
        cur += timedelta(days=1)
    return rows


def transform_staging_to_star(
    staging_data: ExtractedDataset,
    *,
    etl_batch_id: str,
    raw_manifest: ExtractManifest | None = None,
    dq_audit_counts: dict[str, Any] | None = None,
    computed_at: datetime | None = None,
) -> TransformBundle:
    """Transform an `ExtractedDataset` (`staging`) into the full `analytics` star schema."""
    rows_by_tbl = staging_data.rows_by_table
    now_ts = computed_at or datetime.now(UTC)
    dates_seen: set[date] = set()

    def _track_date(d: date | None) -> date | None:
        if d is not None:
            dates_seen.add(d)
        return d

    # 1. Dimensions
    dim_branches: list[dict[str, Any]] = []
    branch_ids_present: set[int] = set()
    for r in rows_by_tbl.get("branches", []):
        bid = int(r["id"])
        branch_ids_present.add(bid)
        cdate = _track_date(to_cairo_date(r.get("created_at")))
        dim_branches.append(
            {
                "branch_id": bid,
                "raw_branch_id": bid,
                "name": str(r["name"]),
                "active": bool(r.get("active", True)),
                "archived": bool(r.get("archived", False)),
                "dq_status": str(r.get("_dq_status") or "CLEAN"),
                "created_cairo_date": cdate,
            }
        )

    dim_sales_people: list[dict[str, Any]] = []
    sp_ids_present: set[int] = set()
    for r in rows_by_tbl.get("sales_people", []):
        sp_id = int(r["id"])
        sp_ids_present.add(sp_id)
        bid_raw = r.get("branch_id")
        bid = int(bid_raw) if bid_raw is not None and int(bid_raw) in branch_ids_present else None
        cdate = _track_date(to_cairo_date(r.get("created_at")))
        dim_sales_people.append(
            {
                "sales_person_id": sp_id,
                "raw_sales_person_id": sp_id,
                "branch_id": bid,
                "name": str(r["name"]),
                "name_normalized": r.get("name_normalized"),
                "active": bool(r.get("active", True)),
                "archived": bool(r.get("archived", False)),
                "dq_status": str(r.get("_dq_status") or "CLEAN"),
                "created_cairo_date": cdate,
            }
        )

    dim_customers: list[dict[str, Any]] = []
    cust_ids_present: set[int] = set()
    for r in rows_by_tbl.get("customers", []):
        cid = int(r["id"])
        cust_ids_present.add(cid)
        cdate = _track_date(to_cairo_date(r.get("created_at")))
        dim_customers.append(
            {
                "customer_id": cid,
                "raw_customer_id": cid,
                "name": str(r["name"]),
                "name_normalized": r.get("name_normalized"),
                "phone_valid": r.get("_phone_valid"),
                "is_duplicate_suspect": bool(r.get("_is_duplicate_suspect", False)),
                "archived": bool(r.get("archived", False)),
                "dq_status": str(r.get("_dq_status") or "CLEAN"),
                "created_at": r.get("created_at"),
                "updated_at": r.get("updated_at"),
                "created_cairo_date": cdate,
            }
        )

    categories_by_id = {int(c["id"]): str(c["name"]) for c in rows_by_tbl.get("categories", [])}
    dim_products: list[dict[str, Any]] = []
    prod_ids_present: set[int] = set()
    for r in rows_by_tbl.get("products", []):
        pid = int(r["id"])
        prod_ids_present.add(pid)
        sale_p = _to_decimal(r.get("sale_price")).quantize(Decimal("0.01"))
        cost_p = _to_decimal(r.get("cost_price")).quantize(Decimal("0.01"))
        mm = compute_margin_metrics(sale_p, cost_p, Decimal(1))
        cat_id = int(r["category_id"]) if r.get("category_id") is not None else None
        cdate = _track_date(to_cairo_date(r.get("created_at")))
        dim_products.append(
            {
                "product_id": pid,
                "raw_product_id": pid,
                "sku": str(r["sku"]),
                "name": str(r["name"]),
                "name_normalized": r.get("name_normalized"),
                "canonical_product_name": r.get("_canonical_product_name"),
                "category_id": cat_id,
                "category_name": (
                    categories_by_id.get(cat_id) if cat_id is not None else r.get("_suggested_category")
                ),
                "suggested_category": r.get("_suggested_category"),
                "sale_price": sale_p,
                "cost_price": cost_p,
                "unit_margin": mm.unit_margin,
                "margin_pct": mm.margin_pct,
                "margin_band": mm.margin_band,
                "price_invalid": mm.margin_band == MARGIN_BAND_INVALID,
                "active": bool(r.get("active", True)),
                "archived": bool(r.get("archived", False)),
                "dq_status": str(r.get("_dq_status") or "CLEAN"),
                "created_cairo_date": cdate,
            }
        )

    # 2. Facts: Invoices
    fact_invoices: list[dict[str, Any]] = []
    invoice_lookup: dict[int, dict[str, Any]] = {}
    lineage_records: list[dict[str, str]] = []

    for r in rows_by_tbl.get("invoices", []):
        inv_id = int(r["id"])
        cdate = _track_date(to_cairo_date(r.get("created_at")))
        is_valid = compute_is_valid_order(r.get("status"), r.get("is_draft"))
        cid_raw = r.get("customer_id")
        cid = int(cid_raw) if cid_raw is not None and int(cid_raw) in cust_ids_present else None
        bid_raw = r.get("branch_id")
        bid = int(bid_raw) if bid_raw is not None and int(bid_raw) in branch_ids_present else None
        sp_raw = r.get("sales_person_id")
        sp_id = int(sp_raw) if sp_raw is not None and int(sp_raw) in sp_ids_present else None

        fact_row = {
            "invoice_id": inv_id,
            "staging_invoice_id": inv_id,
            "raw_invoice_id": inv_id,
            "invoice_number": str(r["number"]),
            "customer_id": cid,
            "branch_id": bid,
            "sales_person_id": sp_id,
            "supplier_id": int(r["supplier_id"]) if r.get("supplier_id") is not None else None,
            "is_supplier_importer": bool(r.get("is_supplier_importer", False)),
            "party_type": r.get("party_type"),
            "status": str(r["status"]),
            "is_draft": bool(r.get("is_draft", False)),
            "is_valid_order": is_valid,
            "payment_status": str(r["payment_status"]),
            "subtotal": _to_decimal(r["subtotal"]).quantize(Decimal("0.01")),
            "discount_type": str(r.get("discount_type") or ""),
            "discount_value": _to_decimal(r.get("discount_value")).quantize(Decimal("0.01")),
            "discount_amount": _to_decimal(r.get("discount_amount")).quantize(Decimal("0.01")),
            "shipping_price": _to_decimal(r.get("shipping_price")).quantize(Decimal("0.01")),
            "total": _to_decimal(r["total"]).quantize(Decimal("0.01")),
            "paid_amount": _to_decimal(r["paid_amount"]).quantize(Decimal("0.01")),
            "remaining_amount": _to_decimal(r["remaining_amount"]).quantize(Decimal("0.01")),
            "created_at": r.get("created_at"),
            "updated_at": r.get("updated_at"),
            "cancelled_at": r.get("cancelled_at"),
            "cairo_date": cdate,
            "date_key": _date_key(cdate),
            "dq_status": str(r.get("_dq_status") or "CLEAN"),
            "dq_flags": str(r.get("_dq_flags") or "[]"),
            "etl_batch_id": etl_batch_id,
        }
        fact_invoices.append(fact_row)
        invoice_lookup[inv_id] = fact_row
        lineage_records.append(
            {
                "entity_type": "fact_invoices",
                "raw_pk": str(inv_id),
                "staging_pk": str(inv_id),
            }
        )

    # 3. Facts: Invoice Items (historical prices preserved strictly)
    fact_invoice_items: list[dict[str, Any]] = []
    band_counts: Counter[str] = Counter()
    for r in rows_by_tbl.get("invoice_items", []):
        item_id = int(r["id"])
        inv_id = int(r["invoice_id"])
        parent_inv = invoice_lookup.get(inv_id)
        qty = _to_decimal(r["quantity"]).quantize(Decimal("0.001"))
        sale_u = _to_decimal(r["unit_sale_price"]).quantize(Decimal("0.01"))
        cost_u = _to_decimal(r["unit_cost_price"]).quantize(Decimal("0.01"))
        line_tot = _to_decimal(r["line_total"]).quantize(Decimal("0.01"))
        mm = compute_margin_metrics(sale_u, cost_u, qty)
        band_counts[mm.margin_band] += 1

        orig_pid = int(r["product_id"]) if r.get("product_id") is not None else None
        matched_pid = (
            int(r["_matched_product_id"]) if r.get("_matched_product_id") is not None else None
        )
        eff_pid = orig_pid if orig_pid is not None else matched_pid
        if eff_pid is not None and eff_pid not in prod_ids_present:
            eff_pid = None

        cdate = parent_inv["cairo_date"] if parent_inv else None
        fact_invoice_items.append(
            {
                "invoice_item_id": item_id,
                "staging_item_id": item_id,
                "raw_item_id": item_id,
                "invoice_id": inv_id if parent_inv is not None else None,
                "product_id": eff_pid,
                "raw_product_id": orig_pid,
                "matched_product_id": matched_pid,
                "matched_product_name": r.get("_matched_product_name"),
                "product_name": str(r.get("product_name") or ""),
                "manual_product": bool(r.get("manual_product", False)),
                "is_valid_order": parent_inv["is_valid_order"] if parent_inv else True,
                "cairo_date": cdate,
                "date_key": _date_key(cdate),
                "quantity": qty,
                "unit_sale_price": sale_u,
                "unit_cost_price": cost_u,
                "line_total": line_tot,
                "margin_amount": mm.margin_amount,
                "margin_pct": mm.margin_pct,
                "margin_band": mm.margin_band,
                "price_override_reason": str(r.get("price_override_reason") or ""),
                "price_review_status": str(r.get("price_review_status") or "ok"),
                "dq_status": str(r.get("_dq_status") or "CLEAN"),
                "etl_batch_id": etl_batch_id,
            }
        )

    # 4. Facts: Payments (plus payment_proofs indicator)
    proof_by_payment = {
        int(p["payment_id"])
        for p in rows_by_tbl.get("payment_proofs", [])
        if p.get("payment_id") is not None
    }
    proof_by_invoice = {
        int(p["invoice_id"])
        for p in rows_by_tbl.get("payment_proofs", [])
        if p.get("invoice_id") is not None
    }
    fact_payments: list[dict[str, Any]] = []
    for r in rows_by_tbl.get("payments", []):
        pay_id = int(r["id"])
        inv_id = int(r["invoice_id"])
        parent_inv = invoice_lookup.get(inv_id)
        cdate = _track_date(to_cairo_date(r.get("paid_at")))
        fact_payments.append(
            {
                "payment_id": pay_id,
                "staging_payment_id": pay_id,
                "raw_payment_id": pay_id,
                "receipt_number": str(r["receipt_number"]),
                "invoice_id": inv_id if parent_inv is not None else None,
                "customer_id": parent_inv["customer_id"] if parent_inv else None,
                "branch_id": parent_inv["branch_id"] if parent_inv else None,
                "amount": _to_decimal(r["amount"]).quantize(Decimal("0.01")),
                "method": str(r.get("method") or ""),
                "has_proof": pay_id in proof_by_payment or inv_id in proof_by_invoice,
                "is_valid_order": parent_inv["is_valid_order"] if parent_inv else True,
                "paid_at": r.get("paid_at"),
                "cairo_date": cdate,
                "date_key": _date_key(cdate),
                "dq_status": str(r.get("_dq_status") or "CLEAN"),
                "etl_batch_id": etl_batch_id,
            }
        )

    # 5. Facts: Expenses
    fact_expenses: list[dict[str, Any]] = []
    for r in rows_by_tbl.get("expenses", []):
        exp_id = int(r["id"])
        bid_raw = r.get("branch_id")
        bid = int(bid_raw) if bid_raw is not None and int(bid_raw) in branch_ids_present else None
        cdate = _track_date(to_cairo_date(r.get("created_at")))
        fact_expenses.append(
            {
                "expense_id": exp_id,
                "staging_expense_id": exp_id,
                "raw_expense_id": exp_id,
                "branch_id": bid,
                "amount": _to_decimal(r["amount"]).quantize(Decimal("0.01")),
                "method": str(r.get("method") or ""),
                "reason": str(r.get("reason") or ""),
                "created_by_id": int(r["created_by_id"]) if r.get("created_by_id") is not None else None,
                "created_at": r.get("created_at"),
                "cairo_date": cdate,
                "date_key": _date_key(cdate),
                "dq_status": str(r.get("_dq_status") or "CLEAN"),
                "etl_batch_id": etl_batch_id,
            }
        )

    # 6. Facts: Unified Treasury Movements (`additions + payments - refunds - expenses - supplier_payments +/- partner`)
    fact_treasury_movements: list[dict[str, Any]] = []

    def _append_treasury(
        *,
        source_table: str,
        source_pk: int,
        branch_id: int | None,
        method: str,
        amount: Decimal,
        event_at: Any,
        dq_status: str,
        tx_type: str | None = None,
        invoice_id: int | None = None,
        partner_id: int | None = None,
    ) -> None:
        direction = classify_treasury_direction(source_table, tx_type)
        amt = amount.quantize(Decimal("0.01"))
        signed = amt if direction == "IN" else -amt
        cdate = _track_date(to_cairo_date(event_at))
        safe_bid = branch_id if branch_id is not None and branch_id in branch_ids_present else None
        fact_treasury_movements.append(
            {
                "movement_key": f"{source_table}:{source_pk}",
                "source_table": source_table,
                "source_pk": source_pk,
                "raw_source_pk": source_pk,
                "branch_id": safe_bid,
                "method": method,
                "direction": direction,
                "amount": amt,
                "signed_amount": signed,
                "transaction_type": tx_type,
                "invoice_id": invoice_id if invoice_id in invoice_lookup else None,
                "partner_id": partner_id,
                "event_at": event_at,
                "cairo_date": cdate,
                "date_key": _date_key(cdate),
                "dq_status": dq_status,
                "etl_batch_id": etl_batch_id,
            }
        )

    for r in rows_by_tbl.get("treasury_additions", []):
        _append_treasury(
            source_table="treasury_additions",
            source_pk=int(r["id"]),
            branch_id=int(r["branch_id"]) if r.get("branch_id") is not None else None,
            method=str(r.get("method") or ""),
            amount=_to_decimal(r["amount"]),
            event_at=r.get("created_at"),
            dq_status=str(r.get("_dq_status") or "CLEAN"),
        )
    for r in fact_payments:
        _append_treasury(
            source_table="payments",
            source_pk=int(r["payment_id"]),
            branch_id=r["branch_id"],
            method=r["method"],
            amount=r["amount"],
            event_at=r["paid_at"],
            dq_status=r["dq_status"],
            invoice_id=r["invoice_id"],
        )
    for r in rows_by_tbl.get("refunds", []):
        inv_id = int(r["invoice_id"]) if r.get("invoice_id") is not None else None
        parent_inv = invoice_lookup.get(inv_id) if inv_id is not None else None
        _append_treasury(
            source_table="refunds",
            source_pk=int(r["id"]),
            branch_id=parent_inv["branch_id"] if parent_inv else None,
            method=str(r.get("payment_method") or ""),
            amount=_to_decimal(r["amount"]),
            event_at=r.get("created_at"),
            dq_status=str(r.get("_dq_status") or "CLEAN"),
            tx_type=str(r.get("kind") or ""),
            invoice_id=inv_id,
        )
    for r in fact_expenses:
        _append_treasury(
            source_table="expenses",
            source_pk=int(r["expense_id"]),
            branch_id=r["branch_id"],
            method=r["method"],
            amount=r["amount"],
            event_at=r["created_at"],
            dq_status=r["dq_status"],
        )
    for r in rows_by_tbl.get("partner_transactions", []):
        _append_treasury(
            source_table="partner_transactions",
            source_pk=int(r["id"]),
            branch_id=int(r["branch_id"]) if r.get("branch_id") is not None else None,
            method=str(r.get("method") or ""),
            amount=_to_decimal(r["amount"]),
            event_at=r.get("created_at"),
            dq_status=str(r.get("_dq_status") or "CLEAN"),
            tx_type=str(r.get("transaction_type") or ""),
            partner_id=int(r["partner_id"]) if r.get("partner_id") is not None else None,
        )
    for r in rows_by_tbl.get("supplier_payments", []):
        _append_treasury(
            source_table="supplier_payments",
            source_pk=int(r["id"]),
            branch_id=None,
            method=str(r.get("method") or ""),
            amount=_to_decimal(r["amount"]),
            event_at=r.get("paid_at"),
            dq_status=str(r.get("_dq_status") or "CLEAN"),
        )

    dim_dates = _build_dim_dates(dates_seen)

    # 7. DQ Summary Metrics
    valid_orders = sum(1 for inv in fact_invoices if inv["is_valid_order"])
    cancelled_orders = sum(1 for inv in fact_invoices if str(inv["status"]).upper() == "CANCELLED")
    analytics_inv_sum = sum((inv["total"] for inv in fact_invoices), Decimal("0.00"))
    analytics_line_sum = sum((it["line_total"] for it in fact_invoice_items), Decimal("0.00"))

    dq_summary_metrics: list[dict[str, Any]] = [
        {
            "metric_key": "etl.staging_total_rows",
            "category": "row_counts",
            "source_schema": staging_data.manifest.schema_name,
            "metric_value": Decimal(staging_data.manifest.total_rows),
            "detail_json": json.dumps({"table_count": staging_data.manifest.table_count}),
            "computed_at": now_ts,
        },
        {
            "metric_key": "orders.total_count",
            "category": "orders",
            "source_schema": staging_data.manifest.schema_name,
            "metric_value": Decimal(len(fact_invoices)),
            "detail_json": json.dumps({"valid": valid_orders, "cancelled": cancelled_orders}),
            "computed_at": now_ts,
        },
        {
            "metric_key": "orders.valid_count",
            "category": "orders",
            "source_schema": staging_data.manifest.schema_name,
            "metric_value": Decimal(valid_orders),
            "detail_json": json.dumps({}),
            "computed_at": now_ts,
        },
        {
            "metric_key": "financial.analytics_invoice_total_sum",
            "category": "parity",
            "source_schema": "analytics",
            "metric_value": analytics_inv_sum.quantize(Decimal("0.01")),
            "detail_json": json.dumps(
                {"raw_total": str(raw_manifest.financial_totals.get("invoices.total_sum", "0.00"))}
                if raw_manifest
                else {}
            ),
            "computed_at": now_ts,
        },
        {
            "metric_key": "financial.analytics_line_total_sum",
            "category": "parity",
            "source_schema": "analytics",
            "metric_value": analytics_line_sum.quantize(Decimal("0.01")),
            "detail_json": json.dumps(
                {"raw_line_total": str(raw_manifest.financial_totals.get("invoice_items.line_total_sum", "0.00"))}
                if raw_manifest
                else {}
            ),
            "computed_at": now_ts,
        },
    ]

    for band, slug in (
        (MARGIN_BAND_HIGH, "high"),
        (MARGIN_BAND_NORMAL, "normal"),
        (MARGIN_BAND_LOW, "low"),
        (MARGIN_BAND_INVALID, "invalid"),
    ):
        dq_summary_metrics.append(
            {
                "metric_key": f"margin_band.{slug}_count",
                "category": "margins",
                "source_schema": "analytics",
                "metric_value": Decimal(band_counts[band]),
                "detail_json": json.dumps({"band": band}, ensure_ascii=False),
                "computed_at": now_ts,
            }
        )

    if dq_audit_counts:
        for k, v in sorted(dq_audit_counts.items()):
            if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool):
                dq_summary_metrics.append(
                    {
                        "metric_key": f"dq_audit.{k}",
                        "category": "dq_audit",
                        "source_schema": "dq_audit",
                        "metric_value": Decimal(str(v)),
                        "detail_json": json.dumps({}),
                        "computed_at": now_ts,
                    }
                )

    return TransformBundle(
        etl_batch_id=etl_batch_id,
        source_schema=staging_data.manifest.schema_name,
        dim_customers=dim_customers,
        dim_products=dim_products,
        dim_branches=dim_branches,
        dim_sales_people=dim_sales_people,
        dim_dates=dim_dates,
        fact_invoices=fact_invoices,
        fact_invoice_items=fact_invoice_items,
        fact_payments=fact_payments,
        fact_treasury_movements=fact_treasury_movements,
        fact_expenses=fact_expenses,
        dq_summary_metrics=dq_summary_metrics,
        lineage_records=lineage_records,
    )
