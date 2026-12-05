# analytics/pricing.py
"""
P4-T02: Product Pricing, Cost & Margin What-If Engine.

Read-only analytics module operating strictly on the `analytics` star schema
(`dim_products`, `fact_invoices`, `fact_invoice_items`) or equivalent in-memory
record sequences / DataFrames.

Non-Negotiable Guarantees:
- Strictly queries only the `analytics` schema (`PermissionError` otherwise).
- Never mutates `raw` or historical `fact_invoice_items` rows.
- Rejects caller sessions with pending ORM changes (`new`/`dirty`/`deleted`).
- Runs inside `REPEATABLE READ` + `READ ONLY` snapshot isolation on idle sessions
  (rolled back in `finally:`) and validates active caller snapshot isolation.
- Reuses `compute_margin_metrics`, `MARGIN_BAND_*`, and `_to_decimal` from `etl.transform`.
- Zero PII emitted in outputs or structured logs.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal
from typing import Any, TypeVar

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from config.logging_config import get_logger, log_execution
from data_quality.rules._utils import quote_ident
from db.connection import get_app_session
from db.queries import begin_repeatable_read_sync, validate_schema_name
from etl.transform import (
    MARGIN_BAND_HIGH,
    MARGIN_BAND_INVALID,
    MARGIN_BAND_LOW,
    MARGIN_BAND_NORMAL,
    MarginBand,
    MarginMetrics,
    _to_decimal,
    compute_is_valid_order,
    compute_margin_metrics,
)

logger = get_logger("analytics.pricing")

_T = TypeVar("_T")

ANALYTICS_READ_SCHEMAS: frozenset[str] = frozenset({"analytics"})
PRICE_VARIANCE_TOLERANCE = Decimal("0.01")
QTY_SCALE = Decimal("0.001")
MONEY_SCALE = Decimal("0.01")
PCT_SCALE = Decimal("0.000001")
SHARE_SCALE = Decimal("0.01")

MARGIN_BAND_ORDER: tuple[MarginBand, ...] = (
    MARGIN_BAND_HIGH,
    MARGIN_BAND_NORMAL,
    MARGIN_BAND_LOW,
    MARGIN_BAND_INVALID,
)


# ---------------------------------------------------------------------------
# Internal Normalization & Safety Helpers
# ---------------------------------------------------------------------------
def _validate_analytics_schema(analytics_schema: str) -> str:
    safe = validate_schema_name(analytics_schema)
    if safe not in ANALYTICS_READ_SCHEMAS:
        raise PermissionError(
            f"Pricing engine may only query {sorted(ANALYTICS_READ_SCHEMAS)}, got {safe!r}"
        )
    return safe


def _is_missing(val: Any) -> bool:
    if val is None:
        return True
    if isinstance(val, (list, tuple, dict, set)):
        return False
    try:
        na_result = pd.isna(val)
    except (TypeError, ValueError):
        return False
    return isinstance(na_result, (bool, np.bool_)) and bool(na_result)


def _to_optional_int(val: Any) -> int | None:
    if _is_missing(val):
        return None
    if isinstance(val, str) and not val.strip():
        return None
    return int(val)


def _to_optional_str(val: Any) -> str | None:
    if _is_missing(val):
        return None
    text_val = str(val)
    return text_val


def _to_optional_date(val: Any) -> date | None:
    if _is_missing(val):
        return None
    if isinstance(val, pd.Timestamp):
        return val.date()
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    if isinstance(val, str):
        stripped = val.strip()
        if not stripped:
            return None
        try:
            return date.fromisoformat(stripped)
        except ValueError:
            return datetime.fromisoformat(stripped).date()
    raise TypeError(f"Unsupported date value type: {type(val).__name__}")


def _to_clean_decimal(val: Any, default: Decimal = Decimal(0)) -> Decimal:
    if _is_missing(val):
        return default
    if isinstance(val, str) and not val.strip():
        return default
    dec = _to_decimal(val, default=default)
    if not dec.is_finite():
        raise ValueError(f"Numeric value must be finite, got {val!r}")
    return dec


def _to_optional_sale_price(val: Any) -> Decimal | None:
    if _is_missing(val):
        return None
    if isinstance(val, str) and not val.strip():
        return None
    dec = _to_decimal(val)
    if not dec.is_finite():
        return None
    return dec.quantize(MONEY_SCALE)


def _records_from_input(data: Sequence[Mapping[str, Any]] | pd.DataFrame | None) -> list[dict[str, Any]]:
    if data is None:
        return []
    if isinstance(data, pd.DataFrame):
        if data.empty:
            return []
        return data.to_dict(orient="records")
    return [dict(row) for row in data]


def _normalize_id_tuple(val: Any) -> tuple[int, ...] | None:
    if val is None:
        return None
    seen: list[int] = []
    for item in val:
        parsed = _to_optional_int(item)
        if parsed is not None and parsed not in seen:
            seen.append(parsed)
    return tuple(seen)


def _normalize_str_tuple(val: Any) -> tuple[str, ...] | None:
    if val is None:
        return None
    seen: list[str] = []
    for item in val:
        if not _is_missing(item):
            s = str(item).strip()
            if s and s not in seen:
                seen.append(s)
    return tuple(seen)


def _df_from_models(models: Sequence[BaseModel], model_cls: type[BaseModel]) -> pd.DataFrame:
    cols = list(model_cls.model_fields)
    if not models:
        return pd.DataFrame(columns=cols)
    return pd.DataFrame([m.model_dump() for m in models], columns=cols)


def _execute_in_readonly_snapshot(
    session: Session | None,
    *,
    require_consistent_snapshot: bool,
    fn: Callable[[Session], _T],
) -> _T:
    def _run(active_session: Session) -> _T:
        if isinstance(active_session, Session) and (
            active_session.new or active_session.dirty or active_session.deleted
        ):
            raise ValueError(
                "Pricing engine cannot run on a Session with pending ORM changes "
                "(new/dirty/deleted) because queries may trigger autoflush."
            )

        in_tx_fn = getattr(active_session, "in_transaction", None)
        is_active_tx = bool(callable(in_tx_fn) and in_tx_fn())
        if not is_active_tx and isinstance(active_session, Session):
            try:
                bind = active_session.get_bind()
                in_conn_tx = getattr(bind, "in_transaction", None)
                if callable(in_conn_tx) and in_conn_tx():
                    is_active_tx = True
            except SQLAlchemyError:
                pass

        started_tx = False
        try:
            if not is_active_tx:
                # Set ownership before Session.connection() so pool-timeout/checkout
                # failures roll back any logical transaction started on the session.
                started_tx = True
                begin_repeatable_read_sync(active_session)
                active_session.execute(text("SET TRANSACTION READ ONLY"))
            elif session is not None and require_consistent_snapshot:
                if isinstance(active_session, Session):
                    conn = active_session.connection()
                    get_iso = getattr(conn, "get_isolation_level", None)
                    conn_iso = get_iso() if callable(get_iso) else None
                    if isinstance(conn_iso, str) and conn_iso.strip().upper() == "AUTOCOMMIT":
                        raise ValueError(
                            "Active caller transaction cannot run in AUTOCOMMIT mode for "
                            "consistent snapshots."
                        )
                    raw_conn = getattr(conn, "connection", None)
                    driver_conn = getattr(raw_conn, "driver_connection", raw_conn)
                    if getattr(driver_conn, "autocommit", None) is True:
                        raise ValueError(
                            "Active caller DBAPI connection has autocommit=True and cannot "
                            "hold a single consistent snapshot."
                        )
                iso_raw = active_session.execute(text("SHOW transaction_isolation")).scalar()
                ro_raw = active_session.execute(text("SHOW transaction_read_only")).scalar()
                iso_norm = str(iso_raw or "").strip().lower()
                ro_norm = str(ro_raw or "").strip().lower()
                if iso_norm not in {"repeatable read", "serializable"} or ro_norm != "on":
                    raise ValueError(
                        "Active caller transaction must use REPEATABLE READ or SERIALIZABLE "
                        "isolation with READ ONLY mode for consistent snapshots "
                        f"(got isolation={iso_raw!r}, read_only={ro_raw!r}). "
                        "Pass require_consistent_snapshot=False only when reading inside an "
                        "uncommitted caller transaction."
                    )
            return fn(active_session)
        finally:
            if started_tx:
                rollback_fn = getattr(active_session, "rollback", None)
                if callable(rollback_fn):
                    rollback_fn()

    if session is not None:
        return _run(session)
    with get_app_session() as own_session:
        return _run(own_session)


# ---------------------------------------------------------------------------
# Pydantic Filters & Output Models
# ---------------------------------------------------------------------------
class PricingFilter(BaseModel):
    """Validated filter specification for pricing & margin analysis."""

    date_from: date | None = None
    date_to: date | None = None
    product_ids: tuple[int, ...] | None = None
    category_names: tuple[str, ...] | None = None
    branch_ids: tuple[int, ...] | None = None
    margin_bands: tuple[MarginBand, ...] | None = None
    include_cancelled: bool = False
    only_catalog_altered: bool = False

    @field_validator("product_ids", "branch_ids", mode="before")
    @classmethod
    def _coerce_int_ids(cls, value: Any) -> tuple[int, ...] | None:
        return _normalize_id_tuple(value)

    @field_validator("category_names", mode="before")
    @classmethod
    def _coerce_categories(cls, value: Any) -> tuple[str, ...] | None:
        return _normalize_str_tuple(value)

    @field_validator("margin_bands", mode="before")
    @classmethod
    def _coerce_margin_bands(cls, value: Any) -> tuple[MarginBand, ...] | None:
        if value is None:
            return None
        return tuple(value)

    @model_validator(mode="after")
    def _validate_date_range(self) -> PricingFilter:
        if self.date_from is not None and self.date_to is not None and self.date_from > self.date_to:
            raise ValueError(
                f"date_from must be <= date_to (got {self.date_from} > {self.date_to})"
            )
        return self


class ProductPricingRow(BaseModel):
    """Catalog margin classification paired with historical invoice-line variance."""

    product_id: int
    sku: str
    name: str
    canonical_product_name: str | None = None
    category_name: str | None = None
    active: bool = True
    archived: bool = False
    catalog_sale_price: Decimal
    catalog_cost_price: Decimal
    catalog_unit_margin: Decimal
    catalog_margin_pct: Decimal | None = None
    catalog_margin_band: MarginBand
    price_invalid: bool
    historical_line_count: int = 0
    historical_units_sold: Decimal = Decimal("0.000")
    historical_revenue: Decimal = Decimal("0.00")
    historical_cost_total: Decimal = Decimal("0.00")
    historical_margin_amount: Decimal = Decimal("0.00")
    historical_avg_sale_price: Decimal | None = None
    historical_min_sale_price: Decimal | None = None
    historical_max_sale_price: Decimal | None = None
    latest_historical_sale_price: Decimal | None = None
    price_variance_amount: Decimal | None = None
    price_variance_pct: Decimal | None = None
    altered_line_count: int = 0
    override_line_count: int = 0
    catalog_price_altered: bool = False


class MarginBandSummary(BaseModel):
    """Aggregated counts, share, units, revenue, and margin per margin band."""

    margin_band: MarginBand
    item_count: int
    share_pct: Decimal
    total_units: Decimal = Decimal("0.000")
    total_revenue: Decimal = Decimal("0.00")
    total_margin_amount: Decimal = Decimal("0.00")


class DiscountTypeSummary(BaseModel):
    """Invoice discount breakdown grouped by `discount_type`."""

    discount_type: str
    invoice_count: int
    discounted_invoice_count: int
    gross_subtotal: Decimal
    total_discount_amount: Decimal
    effective_discount_rate: Decimal
    effective_discount_pct: Decimal


class DiscountImpactSummary(BaseModel):
    """Invoice-level discount impact across matched invoices (`date_from`/`date_to`/`branch_ids`/`include_cancelled`)."""

    total_invoices: int = 0
    discounted_invoice_count: int = 0
    discounted_invoice_share_pct: Decimal = Decimal("0.00")
    gross_subtotal: Decimal = Decimal("0.00")
    total_discount_amount: Decimal = Decimal("0.00")
    net_after_discount: Decimal = Decimal("0.00")
    effective_discount_rate: Decimal = Decimal("0.000000")
    effective_discount_pct: Decimal = Decimal("0.00")
    discount_type_breakdown: list[DiscountTypeSummary] = Field(default_factory=list)


class PricingAnalysisReport(BaseModel):
    """Complete P4-T02 pricing, catalog-variance, margin-band, and discount-impact report."""

    analytics_schema: str = "analytics"
    filters: PricingFilter
    total_products_evaluated: int
    invalid_price_product_count: int
    altered_product_count: int
    matched_invoice_item_count: int
    unmatched_invoice_item_count: int
    products: list[ProductPricingRow]
    catalog_band_summary: list[MarginBandSummary]
    historical_band_summary: list[MarginBandSummary]
    discount_impact: DiscountImpactSummary

    def products_df(self) -> pd.DataFrame:
        return _df_from_models(self.products, ProductPricingRow)

    def altered_products_df(self) -> pd.DataFrame:
        altered = [p for p in self.products if p.catalog_price_altered]
        return _df_from_models(altered, ProductPricingRow)

    def catalog_bands_df(self) -> pd.DataFrame:
        return _df_from_models(self.catalog_band_summary, MarginBandSummary)

    def historical_bands_df(self) -> pd.DataFrame:
        return _df_from_models(self.historical_band_summary, MarginBandSummary)

    def discount_types_df(self) -> pd.DataFrame:
        return _df_from_models(self.discount_impact.discount_type_breakdown, DiscountTypeSummary)


class PriceScenarioItem(BaseModel):
    """Per-product baseline vs hypothetical simulated pricing outcome."""

    product_id: int
    sku: str
    name: str
    category_name: str | None = None
    baseline_sale_price: Decimal
    baseline_cost_price: Decimal
    baseline_unit_margin: Decimal
    baseline_margin_pct: Decimal | None = None
    baseline_margin_band: MarginBand
    baseline_price_invalid: bool
    baseline_quantity: Decimal
    uses_unit_fallback: bool
    baseline_revenue: Decimal
    baseline_profit: Decimal
    simulated_sale_price: Decimal
    simulated_cost_price: Decimal
    simulated_unit_margin: Decimal
    simulated_margin_pct: Decimal | None = None
    simulated_margin_band: MarginBand
    simulated_price_invalid: bool
    simulated_quantity: Decimal
    simulated_revenue: Decimal
    simulated_profit: Decimal
    price_delta_amount: Decimal
    profit_delta: Decimal
    unit_margin_delta: Decimal
    margin_pct_delta: Decimal | None = None
    band_changed: bool


class PriceScenarioReport(BaseModel):
    """Hypothetical What-If simulation output with explicit elasticity assumptions."""

    analytics_schema: str = "analytics"
    price_delta_pct: Decimal
    cost_delta_pct: Decimal
    elasticity: Decimal
    include_cancelled: bool = False
    assumption_note: str
    product_count: int
    band_changed_count: int
    total_baseline_revenue: Decimal
    total_simulated_revenue: Decimal
    total_revenue_delta: Decimal
    total_baseline_profit: Decimal
    total_simulated_profit: Decimal
    total_profit_delta: Decimal
    items: list[PriceScenarioItem]

    def scenario_df(self) -> pd.DataFrame:
        return _df_from_models(self.items, PriceScenarioItem)


# ---------------------------------------------------------------------------
# Pure Deterministic Core Helpers
# ---------------------------------------------------------------------------
def _build_invoice_scope(
    invoice_rows: list[dict[str, Any]],
    *,
    date_from: date | None,
    date_to: date | None,
    branch_ids: tuple[int, ...] | None,
    include_cancelled: bool,
) -> tuple[dict[int, dict[str, Any]], set[int], list[dict[str, Any]]]:
    """Filter invoices and return `(all_invoices_by_id, included_invoice_ids, included_invoices)`."""
    all_by_id: dict[int, dict[str, Any]] = {}
    included_ids: set[int] = set()
    included_rows: list[dict[str, Any]] = []
    branch_set = set(branch_ids) if branch_ids is not None else None

    for raw_inv in invoice_rows:
        inv_id = _to_optional_int(raw_inv.get("invoice_id"))
        if inv_id is None:
            continue
        cdate = _to_optional_date(raw_inv.get("cairo_date"))
        branch_id = _to_optional_int(raw_inv.get("branch_id"))
        is_valid_raw = raw_inv.get("is_valid_order")
        is_valid = (
            bool(is_valid_raw)
            if not _is_missing(is_valid_raw)
            else compute_is_valid_order(raw_inv.get("status"), raw_inv.get("is_draft"))
        )
        normalized = {
            "invoice_id": inv_id,
            "branch_id": branch_id,
            "is_valid_order": is_valid,
            "cairo_date": cdate,
            "subtotal": _to_clean_decimal(raw_inv.get("subtotal")).quantize(MONEY_SCALE),
            "discount_type": (_to_optional_str(raw_inv.get("discount_type")) or "").strip(),
            "discount_amount": _to_clean_decimal(raw_inv.get("discount_amount")).quantize(
                MONEY_SCALE
            ),
        }
        all_by_id[inv_id] = normalized

        if not include_cancelled and not is_valid:
            continue
        if (date_from is not None or date_to is not None) and (
            cdate is None
            or (date_from is not None and cdate < date_from)
            or (date_to is not None and cdate > date_to)
        ):
            continue
        if branch_set is not None and (branch_id is None or branch_id not in branch_set):
            continue

        included_ids.add(inv_id)
        included_rows.append(normalized)

    return all_by_id, included_ids, included_rows


def _filter_invoice_items(
    item_rows: list[dict[str, Any]],
    *,
    all_invoices_by_id: dict[int, dict[str, Any]],
    included_invoice_ids: set[int],
    date_from: date | None,
    date_to: date | None,
    branch_ids: tuple[int, ...] | None,
    include_cancelled: bool,
) -> list[dict[str, Any]]:
    """Filter `fact_invoice_items` consistently with invoice-level date, branch, and status rules."""
    has_invoices = bool(all_invoices_by_id)
    branch_set = set(branch_ids) if branch_ids is not None else None
    scoped: list[dict[str, Any]] = []

    for raw_item in item_rows:
        inv_id = _to_optional_int(raw_item.get("invoice_id"))
        if has_invoices and inv_id is not None and inv_id in all_invoices_by_id:
            if inv_id not in included_invoice_ids:
                continue
        else:
            if branch_set is not None:
                continue
            is_valid_raw = raw_item.get("is_valid_order")
            is_valid = True if _is_missing(is_valid_raw) else bool(is_valid_raw)
            if not include_cancelled and not is_valid:
                continue
            cdate = _to_optional_date(raw_item.get("cairo_date"))
            if (date_from is not None or date_to is not None) and (
                cdate is None
                or (date_from is not None and cdate < date_from)
                or (date_to is not None and cdate > date_to)
            ):
                continue

        pid = _to_optional_int(raw_item.get("product_id"))
        if pid is None:
            pid = _to_optional_int(raw_item.get("matched_product_id"))

        qty = _to_clean_decimal(raw_item.get("quantity")).quantize(QTY_SCALE)
        unit_sale = _to_optional_sale_price(raw_item.get("unit_sale_price"))
        unit_cost = _to_clean_decimal(raw_item.get("unit_cost_price")).quantize(MONEY_SCALE)
        line_total = _to_clean_decimal(raw_item.get("line_total")).quantize(MONEY_SCALE)
        mm = compute_margin_metrics(unit_sale, unit_cost, qty)
        override_reason = (_to_optional_str(raw_item.get("price_override_reason")) or "").strip()

        scoped.append(
            {
                "invoice_item_id": _to_optional_int(raw_item.get("invoice_item_id")),
                "invoice_id": inv_id,
                "product_id": pid,
                "cairo_date": _to_optional_date(raw_item.get("cairo_date")),
                "quantity": qty,
                "unit_sale_price": (
                    unit_sale if unit_sale is not None else Decimal("0.00")
                ),
                "unit_sale_price_raw": unit_sale,
                "unit_cost_price": unit_cost,
                "line_total": line_total,
                "margin_amount": mm.margin_amount,
                "margin_band": mm.margin_band,
                "price_override_reason": override_reason,
            }
        )

    return scoped


def _summarize_bands(
    entries: Sequence[tuple[MarginBand, Decimal, Decimal, Decimal]],
) -> list[MarginBandSummary]:
    counts: dict[MarginBand, int] = {band: 0 for band in MARGIN_BAND_ORDER}
    units: dict[MarginBand, Decimal] = {band: Decimal("0.000") for band in MARGIN_BAND_ORDER}
    revs: dict[MarginBand, Decimal] = {band: Decimal("0.00") for band in MARGIN_BAND_ORDER}
    margins: dict[MarginBand, Decimal] = {band: Decimal("0.00") for band in MARGIN_BAND_ORDER}

    for band, qty, rev, marg in entries:
        counts[band] += 1
        units[band] += qty
        revs[band] += rev
        margins[band] += marg

    total_count = len(entries)
    summaries: list[MarginBandSummary] = []
    for band in MARGIN_BAND_ORDER:
        share = (
            (Decimal(counts[band]) / Decimal(total_count) * Decimal(100)).quantize(SHARE_SCALE)
            if total_count > 0
            else Decimal("0.00")
        )
        summaries.append(
            MarginBandSummary(
                margin_band=band,
                item_count=counts[band],
                share_pct=share,
                total_units=units[band].quantize(QTY_SCALE),
                total_revenue=revs[band].quantize(MONEY_SCALE),
                total_margin_amount=margins[band].quantize(MONEY_SCALE),
            )
        )
    return summaries


def _build_discount_impact(included_invoices: list[dict[str, Any]]) -> DiscountImpactSummary:
    total_invoices = len(included_invoices)
    if total_invoices == 0:
        return DiscountImpactSummary()

    discounted_count = 0
    gross_subtotal = Decimal("0.00")
    total_discount = Decimal("0.00")
    by_type: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "invoice_count": 0,
            "discounted_invoice_count": 0,
            "gross_subtotal": Decimal("0.00"),
            "total_discount_amount": Decimal("0.00"),
        }
    )

    for inv in included_invoices:
        sub = inv["subtotal"]
        disc = inv["discount_amount"]
        raw_dt = inv["discount_type"]
        if raw_dt:
            dtype = raw_dt
        elif disc > Decimal("0.00"):
            dtype = "unspecified"
        else:
            dtype = "none"

        gross_subtotal += sub
        total_discount += disc
        is_discounted = disc > Decimal("0.00")
        if is_discounted:
            discounted_count += 1

        bucket = by_type[dtype]
        bucket["invoice_count"] += 1
        if is_discounted:
            bucket["discounted_invoice_count"] += 1
        bucket["gross_subtotal"] += sub
        bucket["total_discount_amount"] += disc

    gross_q = gross_subtotal.quantize(MONEY_SCALE)
    disc_q = total_discount.quantize(MONEY_SCALE)
    net_q = (gross_q - disc_q).quantize(MONEY_SCALE)
    disc_share = (Decimal(discounted_count) / Decimal(total_invoices) * Decimal(100)).quantize(
        SHARE_SCALE
    )
    if gross_q > Decimal("0.00"):
        eff_rate = (disc_q / gross_q).quantize(PCT_SCALE)
        eff_pct = (disc_q / gross_q * Decimal(100)).quantize(SHARE_SCALE)
    else:
        eff_rate = Decimal("0.000000")
        eff_pct = Decimal("0.00")

    breakdown: list[DiscountTypeSummary] = []
    for dtype in sorted(by_type):
        b = by_type[dtype]
        b_sub = b["gross_subtotal"].quantize(MONEY_SCALE)
        b_disc = b["total_discount_amount"].quantize(MONEY_SCALE)
        if b_sub > Decimal("0.00"):
            b_rate = (b_disc / b_sub).quantize(PCT_SCALE)
            b_pct = (b_disc / b_sub * Decimal(100)).quantize(SHARE_SCALE)
        else:
            b_rate = Decimal("0.000000")
            b_pct = Decimal("0.00")
        breakdown.append(
            DiscountTypeSummary(
                discount_type=dtype,
                invoice_count=b["invoice_count"],
                discounted_invoice_count=b["discounted_invoice_count"],
                gross_subtotal=b_sub,
                total_discount_amount=b_disc,
                effective_discount_rate=b_rate,
                effective_discount_pct=b_pct,
            )
        )

    return DiscountImpactSummary(
        total_invoices=total_invoices,
        discounted_invoice_count=discounted_count,
        discounted_invoice_share_pct=disc_share,
        gross_subtotal=gross_q,
        total_discount_amount=disc_q,
        net_after_discount=net_q,
        effective_discount_rate=eff_rate,
        effective_discount_pct=eff_pct,
        discount_type_breakdown=breakdown,
    )


def _load_analytics_tables(
    session: Session,
    analytics_schema: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    safe = _validate_analytics_schema(analytics_schema)
    q = quote_ident(safe)

    products = [
        dict(r)
        for r in session.execute(
            text(
                f"SELECT product_id, raw_product_id, sku, name, name_normalized, "
                f"canonical_product_name, category_id, category_name, suggested_category, "
                f"sale_price, cost_price, unit_margin, margin_pct, margin_band, "
                f"price_invalid, active, archived, created_cairo_date "
                f"FROM {q}.dim_products ORDER BY product_id"
            )
        )
        .mappings()
        .all()
    ]
    invoices = [
        dict(r)
        for r in session.execute(
            text(
                f"SELECT invoice_id, branch_id, status, is_draft, is_valid_order, "
                f"subtotal, discount_type, discount_value, discount_amount, "
                f"shipping_price, total, cairo_date "
                f"FROM {q}.fact_invoices ORDER BY invoice_id"
            )
        )
        .mappings()
        .all()
    ]
    items = [
        dict(r)
        for r in session.execute(
            text(
                f"SELECT invoice_item_id, invoice_id, product_id, raw_product_id, "
                f"matched_product_id, matched_product_name, product_name, manual_product, "
                f"is_valid_order, cairo_date, quantity, unit_sale_price, unit_cost_price, "
                f"line_total, margin_amount, margin_pct, margin_band, "
                f"price_override_reason, price_review_status "
                f"FROM {q}.fact_invoice_items ORDER BY invoice_item_id"
            )
        )
        .mappings()
        .all()
    ]
    return products, items, invoices


# ---------------------------------------------------------------------------
# Public API — Pricing, Variance, Margin Bands & Discount Analysis
# ---------------------------------------------------------------------------
def analyze_pricing_from_records(
    products: Sequence[Mapping[str, Any]] | pd.DataFrame,
    invoice_items: Sequence[Mapping[str, Any]] | pd.DataFrame = (),
    invoices: Sequence[Mapping[str, Any]] | pd.DataFrame = (),
    *,
    pricing_filter: PricingFilter | None = None,
    analytics_schema: str = "analytics",
) -> PricingAnalysisReport:
    """
    Analyze catalog margins, catalog-vs-historical price variances, and invoice
    discount impact purely from in-memory records or DataFrames.
    """
    safe_schema = _validate_analytics_schema(analytics_schema)
    flt = pricing_filter or PricingFilter()

    prod_rows = _records_from_input(products)
    item_rows = _records_from_input(invoice_items)
    inv_rows = _records_from_input(invoices)

    all_inv_by_id, included_inv_ids, included_invoices = _build_invoice_scope(
        inv_rows,
        date_from=flt.date_from,
        date_to=flt.date_to,
        branch_ids=flt.branch_ids,
        include_cancelled=flt.include_cancelled,
    )
    scoped_items = _filter_invoice_items(
        item_rows,
        all_invoices_by_id=all_inv_by_id,
        included_invoice_ids=included_inv_ids,
        date_from=flt.date_from,
        date_to=flt.date_to,
        branch_ids=flt.branch_ids,
        include_cancelled=flt.include_cancelled,
    )

    items_by_product: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for item in scoped_items:
        pid = item["product_id"]
        if pid is not None:
            items_by_product[pid].append(item)

    prod_id_filter = set(flt.product_ids) if flt.product_ids is not None else None
    cat_filter = set(flt.category_names) if flt.category_names is not None else None
    band_filter = set(flt.margin_bands) if flt.margin_bands is not None else None

    evaluated_rows: list[ProductPricingRow] = []
    evaluated_pids: set[int] = set()

    for raw_prod in prod_rows:
        pid = _to_optional_int(raw_prod.get("product_id"))
        if pid is None:
            pid = _to_optional_int(raw_prod.get("id"))
        if pid is None:
            continue
        if prod_id_filter is not None and pid not in prod_id_filter:
            continue

        cat_name = _to_optional_str(raw_prod.get("category_name"))
        if cat_name is None:
            cat_name = _to_optional_str(raw_prod.get("suggested_category"))
        if cat_filter is not None and (cat_name is None or cat_name.strip() not in cat_filter):
            continue

        cat_sale_raw = _to_optional_sale_price(raw_prod.get("sale_price"))
        cat_cost = _to_clean_decimal(raw_prod.get("cost_price")).quantize(MONEY_SCALE)
        cat_metrics: MarginMetrics = compute_margin_metrics(cat_sale_raw, cat_cost, Decimal(1))
        if band_filter is not None and cat_metrics.margin_band not in band_filter:
            continue

        cat_sale = cat_sale_raw if cat_sale_raw is not None else Decimal("0.00")
        prod_items = items_by_product.get(pid, [])

        line_count = len(prod_items)
        units_sold = Decimal("0.000")
        hist_rev = Decimal("0.00")
        hist_cost = Decimal("0.00")
        hist_margin = Decimal("0.00")
        priced_units = Decimal("0.000")
        priced_rev = Decimal("0.00")
        unit_prices: list[Decimal] = []
        # Deterministic ordering: dated rows strictly after undated rows, broken by item_id then input index.
        priced_entries: list[tuple[tuple[int, date, int, int], Decimal]] = []
        altered_lines = 0
        override_lines = 0

        for idx, it in enumerate(prod_items):
            qty = it["quantity"]
            u_sale_raw = it["unit_sale_price_raw"]
            u_cost = it["unit_cost_price"]
            units_sold += qty
            hist_rev += it["line_total"]
            hist_cost += u_cost * qty
            hist_margin += it["margin_amount"]
            if u_sale_raw is not None:
                priced_units += qty
                priced_rev += u_sale_raw * qty
                unit_prices.append(u_sale_raw)
                cdate = it["cairo_date"]
                item_id = it["invoice_item_id"]
                order_key = (
                    1 if cdate is not None else 0,
                    cdate if cdate is not None else date.min,
                    item_id if item_id is not None else -1,
                    idx,
                )
                priced_entries.append((order_key, u_sale_raw))
                if abs(u_sale_raw - cat_sale) > PRICE_VARIANCE_TOLERANCE:
                    altered_lines += 1
            if it["price_override_reason"]:
                override_lines += 1

        if unit_prices:
            if priced_units > Decimal("0.000"):
                avg_hist_price = (priced_rev / priced_units).quantize(MONEY_SCALE)
            else:
                avg_hist_price = (
                    sum(unit_prices, Decimal("0.00")) / Decimal(len(unit_prices))
                ).quantize(MONEY_SCALE)
            min_hist_price = min(unit_prices).quantize(MONEY_SCALE)
            max_hist_price = max(unit_prices).quantize(MONEY_SCALE)
            latest_hist_price = max(priced_entries, key=lambda pair: pair[0])[1].quantize(MONEY_SCALE)
            var_amt = (cat_sale - avg_hist_price).quantize(MONEY_SCALE)
            var_pct = (
                ((var_amt / avg_hist_price) * Decimal(100)).quantize(SHARE_SCALE)
                if avg_hist_price > Decimal("0.00")
                else None
            )
        else:
            avg_hist_price = None
            min_hist_price = None
            max_hist_price = None
            latest_hist_price = None
            var_amt = None
            var_pct = None

        is_altered = altered_lines > 0 or override_lines > 0
        if flt.only_catalog_altered and not is_altered:
            continue

        evaluated_pids.add(pid)
        evaluated_rows.append(
            ProductPricingRow(
                product_id=pid,
                sku=_to_optional_str(raw_prod.get("sku")) or f"SKU-{pid}",
                name=_to_optional_str(raw_prod.get("name")) or f"Product {pid}",
                canonical_product_name=_to_optional_str(raw_prod.get("canonical_product_name")),
                category_name=cat_name,
                active=bool(raw_prod.get("active", True)),
                archived=bool(raw_prod.get("archived", False)),
                catalog_sale_price=cat_sale,
                catalog_cost_price=cat_cost,
                catalog_unit_margin=cat_metrics.unit_margin,
                catalog_margin_pct=cat_metrics.margin_pct,
                catalog_margin_band=cat_metrics.margin_band,
                price_invalid=cat_metrics.margin_band == MARGIN_BAND_INVALID,
                historical_line_count=line_count,
                historical_units_sold=units_sold.quantize(QTY_SCALE),
                historical_revenue=hist_rev.quantize(MONEY_SCALE),
                historical_cost_total=hist_cost.quantize(MONEY_SCALE),
                historical_margin_amount=hist_margin.quantize(MONEY_SCALE),
                historical_avg_sale_price=avg_hist_price,
                historical_min_sale_price=min_hist_price,
                historical_max_sale_price=max_hist_price,
                latest_historical_sale_price=latest_hist_price,
                price_variance_amount=var_amt,
                price_variance_pct=var_pct,
                altered_line_count=altered_lines,
                override_line_count=override_lines,
                catalog_price_altered=is_altered,
            )
        )

    evaluated_rows.sort(key=lambda r: r.product_id)

    has_product_filter = any(
        (
            flt.product_ids is not None,
            flt.category_names is not None,
            flt.margin_bands is not None,
            flt.only_catalog_altered,
        )
    )
    matched_count = 0
    unmatched_count = 0
    historical_entries: list[tuple[MarginBand, Decimal, Decimal, Decimal]] = []

    for it in scoped_items:
        pid = it["product_id"]
        if pid is not None and pid in evaluated_pids:
            matched_count += 1
            historical_entries.append(
                (it["margin_band"], it["quantity"], it["line_total"], it["margin_amount"])
            )
        elif not has_product_filter:
            unmatched_count += 1
            historical_entries.append(
                (it["margin_band"], it["quantity"], it["line_total"], it["margin_amount"])
            )

    catalog_entries = [
        (r.catalog_margin_band, Decimal("1.000"), r.catalog_sale_price, r.catalog_unit_margin)
        for r in evaluated_rows
    ]

    return PricingAnalysisReport(
        analytics_schema=safe_schema,
        filters=flt,
        total_products_evaluated=len(evaluated_rows),
        invalid_price_product_count=sum(1 for r in evaluated_rows if r.price_invalid),
        altered_product_count=sum(1 for r in evaluated_rows if r.catalog_price_altered),
        matched_invoice_item_count=matched_count,
        unmatched_invoice_item_count=unmatched_count,
        products=evaluated_rows,
        catalog_band_summary=_summarize_bands(catalog_entries),
        historical_band_summary=_summarize_bands(historical_entries),
        discount_impact=_build_discount_impact(included_invoices),
    )


@log_execution("analytics.pricing")
def analyze_pricing(
    *,
    session: Session | None = None,
    analytics_schema: str = "analytics",
    date_from: date | None = None,
    date_to: date | None = None,
    product_ids: Sequence[int] | None = None,
    category_names: Sequence[str] | None = None,
    branch_ids: Sequence[int] | None = None,
    margin_bands: Sequence[MarginBand] | None = None,
    include_cancelled: bool = False,
    only_catalog_altered: bool = False,
    require_consistent_snapshot: bool = True,
) -> PricingAnalysisReport:
    """
    Query `analytics` (`dim_products`, `fact_invoices`, `fact_invoice_items`) inside a
    consistent read-only snapshot and return a `PricingAnalysisReport`.
    """
    safe_schema = _validate_analytics_schema(analytics_schema)
    flt = PricingFilter(
        date_from=date_from,
        date_to=date_to,
        product_ids=product_ids,
        category_names=category_names,
        branch_ids=branch_ids,
        margin_bands=margin_bands,
        include_cancelled=include_cancelled,
        only_catalog_altered=only_catalog_altered,
    )

    def _run(active_session: Session) -> PricingAnalysisReport:
        products, items, invoices = _load_analytics_tables(active_session, safe_schema)
        report = analyze_pricing_from_records(
            products,
            items,
            invoices,
            pricing_filter=flt,
            analytics_schema=safe_schema,
        )
        logger.info(
            "Pricing analysis complete: schema=%s, products=%d, altered=%d, invalid_prices=%d, invoices=%d",
            safe_schema,
            report.total_products_evaluated,
            report.altered_product_count,
            report.invalid_price_product_count,
            report.discount_impact.total_invoices,
        )
        return report

    return _execute_in_readonly_snapshot(
        session,
        require_consistent_snapshot=require_consistent_snapshot,
        fn=_run,
    )


# ---------------------------------------------------------------------------
# Public API — What-If Price, Cost & Elasticity Simulation
# ---------------------------------------------------------------------------
def _build_assumption_note(elasticity: Decimal) -> str:
    if elasticity == Decimal(0):
        return (
            "Hypothetical simulation only (distinct from observed historical outcomes). "
            "Assumes zero demand change (elasticity=0.0): simulated quantities equal observed "
            "historical units sold, or 1.000 unit fallback when a product has zero historical sales."
        )
    return (
        "Hypothetical simulation only (distinct from observed historical outcomes). "
        f"Applies modeled demand response with elasticity={elasticity}: "
        "simulated_quantity = max(0, base_quantity * (1 + elasticity * price_delta_pct / 100)), "
        "using 1.000 unit fallback when a product has zero historical sales."
    )


def simulate_price_scenario_from_records(
    products: Sequence[Mapping[str, Any]] | pd.DataFrame,
    invoice_items: Sequence[Mapping[str, Any]] | pd.DataFrame = (),
    invoices: Sequence[Mapping[str, Any]] | pd.DataFrame = (),
    *,
    product_ids: Sequence[int] | None = None,
    price_delta_pct: Decimal | float = Decimal(0),
    cost_delta_pct: Decimal | float = Decimal(0),
    elasticity: Decimal | float = 0.0,
    date_from: date | None = None,
    date_to: date | None = None,
    branch_ids: Sequence[int] | None = None,
    include_cancelled: bool = False,
    analytics_schema: str = "analytics",
) -> PriceScenarioReport:
    """
    Simulate percentage-point changes to catalog sale price and cost price with
    optional demand elasticity, preserving zero/invalid-price guards.
    """
    safe_schema = _validate_analytics_schema(analytics_schema)
    if date_from is not None and date_to is not None and date_from > date_to:
        raise ValueError(f"date_from must be <= date_to (got {date_from} > {date_to})")

    if _is_missing(price_delta_pct) or _is_missing(cost_delta_pct) or _is_missing(elasticity):
        raise ValueError("price_delta_pct, cost_delta_pct, and elasticity must be finite numbers")
    delta_p = _to_clean_decimal(price_delta_pct, Decimal(0))
    delta_c = _to_clean_decimal(cost_delta_pct, Decimal(0))
    elast = _to_clean_decimal(elasticity, Decimal(0))
    branch_tuple = _normalize_id_tuple(branch_ids)

    prod_rows = _records_from_input(products)
    item_rows = _records_from_input(invoice_items)
    inv_rows = _records_from_input(invoices)

    all_inv_by_id, included_inv_ids, _ = _build_invoice_scope(
        inv_rows,
        date_from=date_from,
        date_to=date_to,
        branch_ids=branch_tuple,
        include_cancelled=include_cancelled,
    )
    scoped_items = _filter_invoice_items(
        item_rows,
        all_invoices_by_id=all_inv_by_id,
        included_invoice_ids=included_inv_ids,
        date_from=date_from,
        date_to=date_to,
        branch_ids=branch_tuple,
        include_cancelled=include_cancelled,
    )

    hist_qty_by_product: dict[int, Decimal] = defaultdict(lambda: Decimal("0.000"))
    for it in scoped_items:
        pid = it["product_id"]
        if pid is not None:
            hist_qty_by_product[pid] += it["quantity"]

    pid_filter = _normalize_id_tuple(product_ids)
    pid_filter_set = set(pid_filter) if pid_filter is not None else None

    price_factor = Decimal(1) + delta_p / Decimal(100)
    cost_factor = Decimal(1) + delta_c / Decimal(100)
    qty_factor = Decimal(1) + elast * (delta_p / Decimal(100))

    sim_items: list[PriceScenarioItem] = []
    total_base_rev = Decimal("0.00")
    total_sim_rev = Decimal("0.00")
    total_base_profit = Decimal("0.00")
    total_sim_profit = Decimal("0.00")

    for raw_prod in prod_rows:
        pid = _to_optional_int(raw_prod.get("product_id"))
        if pid is None:
            pid = _to_optional_int(raw_prod.get("id"))
        if pid is None:
            continue
        if pid_filter_set is not None and pid not in pid_filter_set:
            continue

        base_price_raw = _to_optional_sale_price(raw_prod.get("sale_price"))
        # Clamp negative catalog values symmetrically on both baseline and simulated sides
        # so zero-delta scenarios never emit spurious profit/revenue deltas.
        base_cost = max(
            Decimal("0.00"),
            _to_clean_decimal(raw_prod.get("cost_price")).quantize(MONEY_SCALE),
        )
        base_price = (
            max(Decimal("0.00"), base_price_raw) if base_price_raw is not None else Decimal("0.00")
        )
        base_price_eval = None if base_price_raw is None else base_price

        hist_qty = hist_qty_by_product.get(pid, Decimal("0.000")).quantize(QTY_SCALE)
        uses_fallback = hist_qty <= Decimal("0.000")
        base_qty = Decimal("1.000") if uses_fallback else hist_qty

        base_metrics = compute_margin_metrics(base_price_eval, base_cost, base_qty)
        sim_price = max(Decimal("0.00"), (base_price * price_factor).quantize(MONEY_SCALE))
        sim_cost = max(Decimal("0.00"), (base_cost * cost_factor).quantize(MONEY_SCALE))
        sim_qty = max(Decimal("0.000"), (base_qty * qty_factor).quantize(QTY_SCALE))

        sim_price_input = None if base_price_raw is None else sim_price
        sim_metrics = compute_margin_metrics(sim_price_input, sim_cost, sim_qty)

        base_rev = (base_price * base_qty).quantize(MONEY_SCALE)
        sim_rev = (sim_price * sim_qty).quantize(MONEY_SCALE)
        base_profit = base_metrics.margin_amount
        sim_profit = sim_metrics.margin_amount

        if base_metrics.margin_pct is not None and sim_metrics.margin_pct is not None:
            margin_pct_delta = (sim_metrics.margin_pct - base_metrics.margin_pct).quantize(PCT_SCALE)
        else:
            margin_pct_delta = None

        total_base_rev += base_rev
        total_sim_rev += sim_rev
        total_base_profit += base_profit
        total_sim_profit += sim_profit

        cat_name = _to_optional_str(raw_prod.get("category_name"))
        if cat_name is None:
            cat_name = _to_optional_str(raw_prod.get("suggested_category"))

        sim_items.append(
            PriceScenarioItem(
                product_id=pid,
                sku=_to_optional_str(raw_prod.get("sku")) or f"SKU-{pid}",
                name=_to_optional_str(raw_prod.get("name")) or f"Product {pid}",
                category_name=cat_name,
                baseline_sale_price=base_price,
                baseline_cost_price=base_cost,
                baseline_unit_margin=base_metrics.unit_margin,
                baseline_margin_pct=base_metrics.margin_pct,
                baseline_margin_band=base_metrics.margin_band,
                baseline_price_invalid=base_metrics.margin_band == MARGIN_BAND_INVALID,
                baseline_quantity=base_qty,
                uses_unit_fallback=uses_fallback,
                baseline_revenue=base_rev,
                baseline_profit=base_profit,
                simulated_sale_price=sim_price,
                simulated_cost_price=sim_cost,
                simulated_unit_margin=sim_metrics.unit_margin,
                simulated_margin_pct=sim_metrics.margin_pct,
                simulated_margin_band=sim_metrics.margin_band,
                simulated_price_invalid=sim_metrics.margin_band == MARGIN_BAND_INVALID,
                simulated_quantity=sim_qty,
                simulated_revenue=sim_rev,
                simulated_profit=sim_profit,
                price_delta_amount=(sim_price - base_price).quantize(MONEY_SCALE),
                profit_delta=(sim_profit - base_profit).quantize(MONEY_SCALE),
                unit_margin_delta=(sim_metrics.unit_margin - base_metrics.unit_margin).quantize(
                    MONEY_SCALE
                ),
                margin_pct_delta=margin_pct_delta,
                band_changed=sim_metrics.margin_band != base_metrics.margin_band,
            )
        )

    sim_items.sort(key=lambda r: r.product_id)
    base_rev_q = total_base_rev.quantize(MONEY_SCALE)
    sim_rev_q = total_sim_rev.quantize(MONEY_SCALE)
    base_prof_q = total_base_profit.quantize(MONEY_SCALE)
    sim_prof_q = total_sim_profit.quantize(MONEY_SCALE)

    return PriceScenarioReport(
        analytics_schema=safe_schema,
        price_delta_pct=delta_p,
        cost_delta_pct=delta_c,
        elasticity=elast,
        include_cancelled=include_cancelled,
        assumption_note=_build_assumption_note(elast),
        product_count=len(sim_items),
        band_changed_count=sum(1 for i in sim_items if i.band_changed),
        total_baseline_revenue=base_rev_q,
        total_simulated_revenue=sim_rev_q,
        total_revenue_delta=(sim_rev_q - base_rev_q).quantize(MONEY_SCALE),
        total_baseline_profit=base_prof_q,
        total_simulated_profit=sim_prof_q,
        total_profit_delta=(sim_prof_q - base_prof_q).quantize(MONEY_SCALE),
        items=sim_items,
    )


@log_execution("analytics.pricing")
def simulate_price_scenario(
    product_ids: Sequence[int] | None = None,
    price_delta_pct: Decimal | float = Decimal(0),
    cost_delta_pct: Decimal | float = Decimal(0),
    elasticity: Decimal | float = 0.0,
    *,
    session: Session | None = None,
    analytics_schema: str = "analytics",
    products: Sequence[Mapping[str, Any]] | pd.DataFrame | None = None,
    invoice_items: Sequence[Mapping[str, Any]] | pd.DataFrame | None = None,
    invoices: Sequence[Mapping[str, Any]] | pd.DataFrame | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    branch_ids: Sequence[int] | None = None,
    include_cancelled: bool = False,
    require_consistent_snapshot: bool = True,
) -> PriceScenarioReport:
    """
    Simulate What-If price, cost, and demand-elasticity changes using either
    supplied in-memory records or a read-only `analytics` database snapshot.
    """
    safe_schema = _validate_analytics_schema(analytics_schema)

    if products is not None:
        return simulate_price_scenario_from_records(
            products,
            invoice_items if invoice_items is not None else (),
            invoices if invoices is not None else (),
            product_ids=product_ids,
            price_delta_pct=price_delta_pct,
            cost_delta_pct=cost_delta_pct,
            elasticity=elasticity,
            date_from=date_from,
            date_to=date_to,
            branch_ids=branch_ids,
            include_cancelled=include_cancelled,
            analytics_schema=safe_schema,
        )

    def _run(active_session: Session) -> PriceScenarioReport:
        db_products, db_items, db_invoices = _load_analytics_tables(active_session, safe_schema)
        report = simulate_price_scenario_from_records(
            db_products,
            db_items,
            db_invoices,
            product_ids=product_ids,
            price_delta_pct=price_delta_pct,
            cost_delta_pct=cost_delta_pct,
            elasticity=elasticity,
            date_from=date_from,
            date_to=date_to,
            branch_ids=branch_ids,
            include_cancelled=include_cancelled,
            analytics_schema=safe_schema,
        )
        logger.info(
            "Pricing scenario simulation complete: schema=%s, products=%d, band_changed=%d",
            safe_schema,
            report.product_count,
            report.band_changed_count,
        )
        return report

    return _execute_in_readonly_snapshot(
        session,
        require_consistent_snapshot=require_consistent_snapshot,
        fn=_run,
    )
