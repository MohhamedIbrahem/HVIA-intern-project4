# analytics/_common.py
"""
Shared read-only `analytics` snapshot helpers, scalar coercion, and invoice scoping
for Phase 4 analytics modules.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal
from typing import Any, TypeVar

import numpy as np
import pandas as pd
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from data_quality.rules._utils import quote_ident
from db.connection import get_app_session
from db.queries import validate_schema_name
from etl.transform import _to_decimal, compute_is_valid_order

_T = TypeVar("_T")

ANALYTICS_READ_SCHEMAS: frozenset[str] = frozenset({"analytics"})
MONEY_SCALE = Decimal("0.01")
PCT_SCALE = Decimal("0.0001")
SHARE_SCALE = Decimal("0.01")


def validate_analytics_schema(analytics_schema: str) -> str:
    """Enforce read access strictly to the `analytics` star schema."""
    if analytics_schema not in ANALYTICS_READ_SCHEMAS:
        raise PermissionError(
            f"Analytics engine may only query {sorted(ANALYTICS_READ_SCHEMAS)}, got {analytics_schema!r}"
        )
    return validate_schema_name(analytics_schema)


def is_missing_scalar(val: Any) -> bool:
    """Normalize None and pandas/numpy NA scalars (`pd.NaT`, `pd.NA`, `np.nan`)."""
    if val is None:
        return True
    if isinstance(val, (list, tuple, dict, set)):
        return False
    try:
        res = pd.isna(val)
    except (TypeError, ValueError):
        return False
    return isinstance(res, (bool, np.bool_)) and bool(res)


def to_optional_int(val: Any) -> int | None:
    """Convert scalar to int while preserving `0` and turning NA/blank strings into None."""
    if is_missing_scalar(val):
        return None
    if isinstance(val, str) and not val.strip():
        return None
    return int(val)


def to_optional_str(val: Any) -> str | None:
    """Convert non-missing scalar to str, preserving None/NA as None."""
    if is_missing_scalar(val):
        return None
    return str(val)


def to_optional_date(val: Any) -> date | None:
    """Coerce date/datetime/Timestamp/ISO string cleanly, returning None on NA/blank."""
    if is_missing_scalar(val):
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


def to_clean_decimal(val: Any, default: Decimal = Decimal(0)) -> Decimal:
    """Coerce numeric scalar to finite `Decimal`, treating NA/blank strings as `default`."""
    if is_missing_scalar(val):
        return default
    if isinstance(val, str) and not val.strip():
        return default
    dec = _to_decimal(val, default=default)
    if not dec.is_finite():
        raise ValueError(f"Numeric value must be finite, got {val!r}")
    return dec


def normalize_id_tuple(val: Any) -> tuple[int, ...] | None:
    """Deduplicate an optional sequence of integer IDs while preserving `0`."""
    if val is None:
        return None
    if isinstance(val, (str, bytes)):
        raise TypeError("ID filter sequence must not be a bare string or bytes.")
    seen: list[int] = []
    for item in val:
        parsed = to_optional_int(item)
        if parsed is not None and parsed not in seen:
            seen.append(parsed)
    return tuple(seen)


def normalize_str_tuple(val: Any) -> tuple[str, ...] | None:
    """Deduplicate an optional sequence of stripped strings while rejecting bare str/bytes."""
    if val is None:
        return None
    if isinstance(val, (str, bytes)):
        raise TypeError("String filter sequence must not be a bare string or bytes.")
    seen: list[str] = []
    for item in val:
        if not is_missing_scalar(item):
            s = str(item).strip()
            if s and s not in seen:
                seen.append(s)
    return tuple(seen)


def records_from_input(
    data: Sequence[Mapping[str, Any]] | pd.DataFrame | None,
) -> list[dict[str, Any]]:
    """Normalize sequence of mappings or DataFrame into a list of dicts."""
    if data is None:
        return []
    if isinstance(data, pd.DataFrame):
        if data.empty:
            return []
        return data.to_dict(orient="records")
    return [dict(row) for row in data]


def df_from_models(models: Sequence[BaseModel], model_cls: type[BaseModel]) -> pd.DataFrame:
    """Build a DataFrame matching `model_cls` field order even when `models` is empty."""
    cols = list(model_cls.model_fields)
    if not models:
        return pd.DataFrame(columns=cols)
    return pd.DataFrame([m.model_dump() for m in models], columns=cols)


def _assert_session_not_autocommit(active_session: Session) -> None:
    """Reject AUTOCOMMIT SQLAlchemy or DBAPI sessions when consistent snapshots are required."""
    if not isinstance(active_session, Session):
        return
    conn = active_session.connection()
    get_iso = getattr(conn, "get_isolation_level", None)
    conn_iso = get_iso() if callable(get_iso) else None
    if isinstance(conn_iso, str) and conn_iso.strip().upper() == "AUTOCOMMIT":
        raise ValueError(
            "Caller transaction cannot run in AUTOCOMMIT mode for consistent snapshots."
        )
    raw_conn = getattr(conn, "connection", None)
    driver_conn = getattr(raw_conn, "driver_connection", raw_conn)
    if getattr(driver_conn, "autocommit", None) is True:
        raise ValueError(
            "Caller DBAPI connection has autocommit=True and cannot "
            "hold a single consistent snapshot."
        )


def execute_in_readonly_snapshot(
    session: Session | None,
    *,
    require_consistent_snapshot: bool,
    fn: Callable[[Session], _T],
) -> _T:
    """
    Execute `fn(active_session)` inside a read-only `REPEATABLE READ` snapshot.

    Uses `get_app_session()` when `session is None`, validates non-autocommit
    consistent snapshot settings on caller transactions (both idle and active) when
    `require_consistent_snapshot=True`, and rolls back self-started idle
    transactions in `finally:`.
    """

    def _run(active_session: Session) -> _T:
        if isinstance(active_session, Session) and (
            active_session.new or active_session.dirty or active_session.deleted
        ):
            raise ValueError(
                "Analytics engine cannot run on a Session with pending ORM changes "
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
                started_tx = True
                if session is not None and require_consistent_snapshot:
                    _assert_session_not_autocommit(active_session)
                active_session.execute(
                    text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                )
                if session is not None and require_consistent_snapshot:
                    _assert_session_not_autocommit(active_session)
                    if isinstance(active_session, Session):
                        conn_in_tx = getattr(active_session.connection(), "in_transaction", None)
                        if callable(conn_in_tx) and not conn_in_tx():
                            raise ValueError(
                                "Idle caller session remained outside a transaction after "
                                "SET TRANSACTION READ ONLY (autocommit)."
                            )
            elif session is not None and require_consistent_snapshot:
                _assert_session_not_autocommit(active_session)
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


_SQL_LOAD_DIM_CUSTOMERS = text(
    'SELECT customer_id, raw_customer_id, phone_valid, '
    'is_duplicate_suspect, archived, created_cairo_date '
    'FROM "analytics".dim_customers ORDER BY customer_id'
)
_SQL_LOAD_FACT_INVOICES_ALL_BRANCHES = text(
    'SELECT invoice_id, customer_id, branch_id, status, is_draft, '
    'is_valid_order, subtotal, discount_amount, total, paid_amount, '
    'remaining_amount, cairo_date '
    'FROM "analytics".fact_invoices '
    'WHERE (CAST(:date_from AS DATE) IS NULL OR cairo_date >= CAST(:date_from AS DATE)) '
    'AND (CAST(:effective_to AS DATE) IS NULL OR cairo_date <= CAST(:effective_to AS DATE)) '
    'ORDER BY invoice_id'
)
_SQL_LOAD_FACT_INVOICES_BY_BRANCH = text(
    'SELECT invoice_id, customer_id, branch_id, status, is_draft, '
    'is_valid_order, subtotal, discount_amount, total, paid_amount, '
    'remaining_amount, cairo_date '
    'FROM "analytics".fact_invoices '
    'WHERE branch_id = ANY(CAST(:branch_ids AS INTEGER[])) '
    'AND (CAST(:date_from AS DATE) IS NULL OR cairo_date >= CAST(:date_from AS DATE)) '
    'AND (CAST(:effective_to AS DATE) IS NULL OR cairo_date <= CAST(:effective_to AS DATE)) '
    'ORDER BY invoice_id'
)


def _to_bool_flag(val: Any, *, default: bool = False) -> bool:
    return default if is_missing_scalar(val) else bool(val)


def load_customer_and_invoice_tables(
    session: Session,
    analytics_schema: str,
    *,
    date_from: date | None = None,
    effective_to: date | None = None,
    branch_ids: tuple[int, ...] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Load strictly non-PII `dim_customers` and filtered `fact_invoices` projections."""
    safe = validate_analytics_schema(analytics_schema)
    # Keep quote_ident check explicit even though `safe` is pinned to `"analytics"`.
    _ = quote_ident(safe)

    customers = [
        dict(r)
        for r in session.execute(_SQL_LOAD_DIM_CUSTOMERS).mappings().all()
    ]
    if branch_ids is not None and len(branch_ids) == 0:
        return customers, []

    params: dict[str, Any] = {
        "date_from": date_from,
        "effective_to": effective_to,
    }
    if branch_ids is not None:
        stmt = _SQL_LOAD_FACT_INVOICES_BY_BRANCH
        params["branch_ids"] = list(branch_ids)
    else:
        stmt = _SQL_LOAD_FACT_INVOICES_ALL_BRANCHES

    invoices = [dict(r) for r in session.execute(stmt, params).mappings().all()]
    return customers, invoices


_SQL_LOAD_DIM_BRANCHES = text(
    'SELECT branch_id, name, active FROM "analytics".dim_branches ORDER BY branch_id'
)
_SQL_LOAD_DIM_DATES = text(
    'SELECT calendar_date FROM "analytics".dim_dates '
    'WHERE (CAST(:date_from AS DATE) IS NULL OR calendar_date >= CAST(:date_from AS DATE)) '
    'AND (CAST(:effective_to AS DATE) IS NULL OR calendar_date <= CAST(:effective_to AS DATE)) '
    'ORDER BY calendar_date'
)
_SQL_LOAD_FACT_PAYMENTS_ALL = text(
    'SELECT payment_id, invoice_id, branch_id, amount, method, has_proof, '
    'is_valid_order, cairo_date '
    'FROM "analytics".fact_payments '
    'WHERE (CAST(:date_from AS DATE) IS NULL OR cairo_date >= CAST(:date_from AS DATE)) '
    'AND (CAST(:effective_to AS DATE) IS NULL OR cairo_date <= CAST(:effective_to AS DATE)) '
    'ORDER BY payment_id'
)
_SQL_LOAD_FACT_PAYMENTS_BY_BRANCH = text(
    'SELECT payment_id, invoice_id, branch_id, amount, method, has_proof, '
    'is_valid_order, cairo_date '
    'FROM "analytics".fact_payments '
    'WHERE branch_id = ANY(CAST(:branch_ids AS INTEGER[])) '
    'AND (CAST(:date_from AS DATE) IS NULL OR cairo_date >= CAST(:date_from AS DATE)) '
    'AND (CAST(:effective_to AS DATE) IS NULL OR cairo_date <= CAST(:effective_to AS DATE)) '
    'ORDER BY payment_id'
)
_SQL_LOAD_FACT_TREASURY_ALL = text(
    'SELECT movement_key, source_table, source_pk, branch_id, method, direction, '
    'amount, signed_amount, transaction_type, invoice_id, partner_id, cairo_date '
    'FROM "analytics".fact_treasury_movements '
    'WHERE (CAST(:date_from AS DATE) IS NULL OR cairo_date >= CAST(:date_from AS DATE)) '
    'AND (CAST(:effective_to AS DATE) IS NULL OR cairo_date <= CAST(:effective_to AS DATE)) '
    'ORDER BY movement_key'
)
_SQL_LOAD_FACT_TREASURY_BY_BRANCH = text(
    'SELECT movement_key, source_table, source_pk, branch_id, method, direction, '
    'amount, signed_amount, transaction_type, invoice_id, partner_id, cairo_date '
    'FROM "analytics".fact_treasury_movements '
    'WHERE branch_id = ANY(CAST(:branch_ids AS INTEGER[])) '
    'AND (CAST(:date_from AS DATE) IS NULL OR cairo_date >= CAST(:date_from AS DATE)) '
    'AND (CAST(:effective_to AS DATE) IS NULL OR cairo_date <= CAST(:effective_to AS DATE)) '
    'ORDER BY movement_key'
)
_SQL_LOAD_FACT_INVOICE_PARENTS = text(
    'SELECT invoice_id, branch_id, status, is_draft, is_valid_order '
    'FROM "analytics".fact_invoices '
    'WHERE invoice_id = ANY(CAST(:inv_ids AS INTEGER[])) '
    'ORDER BY invoice_id'
)
_SQL_LOAD_FACT_PAYMENTS_FOR_INVOICES = text(
    'SELECT payment_id, invoice_id, branch_id, amount, method, has_proof, '
    'is_valid_order, cairo_date '
    'FROM "analytics".fact_payments '
    'WHERE invoice_id = ANY(CAST(:inv_ids AS INTEGER[])) '
    'ORDER BY payment_id'
)
_SQL_LOAD_FACT_REFUNDS_FOR_INVOICES = text(
    'SELECT movement_key, source_table, source_pk, branch_id, method, direction, '
    'amount, signed_amount, transaction_type, invoice_id, partner_id, cairo_date '
    'FROM "analytics".fact_treasury_movements '
    "WHERE source_table = 'refunds' "
    'AND invoice_id = ANY(CAST(:inv_ids AS INTEGER[])) '
    'ORDER BY movement_key'
)


def _load_missing_parent_invoices(
    session: Session,
    invoices: Sequence[Mapping[str, Any]],
    *row_collections: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Fetch minimal parent metadata only for referenced `invoice_id`s missing from `invoices`."""
    loaded_ids = {
        iid
        for inv in invoices
        if (iid := to_optional_int(inv.get("invoice_id"))) is not None
    }
    missing_ids = sorted(
        {
            iid
            for coll in row_collections
            for row in coll
            if (iid := to_optional_int(row.get("invoice_id"))) is not None
            and iid not in loaded_ids
        }
    )
    if not missing_ids:
        return []
    return [
        dict(r)
        for r in session.execute(_SQL_LOAD_FACT_INVOICE_PARENTS, {"inv_ids": missing_ids})
        .mappings()
        .all()
    ]


def load_treasury_tables(
    session: Session,
    analytics_schema: str,
    *,
    date_from: date | None = None,
    effective_to: date | None = None,
    branch_ids: tuple[int, ...] | None = None,
) -> tuple[
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
]:
    """
    Load strictly non-PII `dim_branches`, `fact_invoices`, `fact_payments`, and
    `fact_treasury_movements`, plus referenced cross-window parent invoices and full
    payment/refund rows for scoped invoices when date or branch filters are active.
    """
    safe = validate_analytics_schema(analytics_schema)
    _ = quote_ident(safe)
    branches = [dict(r) for r in session.execute(_SQL_LOAD_DIM_BRANCHES).mappings().all()]
    if branch_ids is not None and len(branch_ids) == 0:
        return branches, [], [], [], [], [], []

    params: dict[str, Any] = {"date_from": date_from, "effective_to": effective_to}
    if branch_ids is not None:
        params["branch_ids"] = list(branch_ids)
        inv_stmt = _SQL_LOAD_FACT_INVOICES_BY_BRANCH
        pay_stmt = _SQL_LOAD_FACT_PAYMENTS_BY_BRANCH
        trs_stmt = _SQL_LOAD_FACT_TREASURY_BY_BRANCH
    else:
        inv_stmt = _SQL_LOAD_FACT_INVOICES_ALL_BRANCHES
        pay_stmt = _SQL_LOAD_FACT_PAYMENTS_ALL
        trs_stmt = _SQL_LOAD_FACT_TREASURY_ALL

    invoices = [dict(r) for r in session.execute(inv_stmt, params).mappings().all()]
    payments = [dict(r) for r in session.execute(pay_stmt, params).mappings().all()]
    movements = [dict(r) for r in session.execute(trs_stmt, params).mappings().all()]
    if date_from is not None or effective_to is not None or branch_ids is not None:
        parent_invoices = _load_missing_parent_invoices(
            session,
            invoices,
            payments,
            [m for m in movements if m.get("source_table") in {"payments", "refunds"}],
        )
        inv_ids = [
            int(inv["invoice_id"]) for inv in invoices if inv.get("invoice_id") is not None
        ]
        if inv_ids:
            recon_payments = [
                dict(r)
                for r in session.execute(
                    _SQL_LOAD_FACT_PAYMENTS_FOR_INVOICES,
                    {"inv_ids": inv_ids},
                )
                .mappings()
                .all()
            ]
            recon_refunds = [
                dict(r)
                for r in session.execute(
                    _SQL_LOAD_FACT_REFUNDS_FOR_INVOICES,
                    {"inv_ids": inv_ids},
                )
                .mappings()
                .all()
            ]
        else:
            recon_payments = []
            recon_refunds = []
    else:
        parent_invoices = invoices
        recon_payments = payments
        recon_refunds = [m for m in movements if m.get("source_table") == "refunds"]
    return (
        branches,
        invoices,
        payments,
        movements,
        parent_invoices,
        recon_payments,
        recon_refunds,
    )


def load_time_series_tables(
    session: Session,
    analytics_schema: str,
    *,
    date_from: date | None = None,
    effective_to: date | None = None,
    branch_ids: tuple[int, ...] | None = None,
) -> tuple[
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
]:
    """
    Load non-PII `dim_dates`, `fact_invoices`, and `fact_treasury_movements` for
    forecasting/anomaly, plus referenced cross-window parent invoices when filtered.
    """
    safe = validate_analytics_schema(analytics_schema)
    _ = quote_ident(safe)
    params: dict[str, Any] = {"date_from": date_from, "effective_to": effective_to}
    cal_dates = [dict(r) for r in session.execute(_SQL_LOAD_DIM_DATES, params).mappings().all()]
    if branch_ids is not None and len(branch_ids) == 0:
        return cal_dates, [], [], []

    if branch_ids is not None:
        params["branch_ids"] = list(branch_ids)
        inv_stmt = _SQL_LOAD_FACT_INVOICES_BY_BRANCH
        trs_stmt = _SQL_LOAD_FACT_TREASURY_BY_BRANCH
    else:
        inv_stmt = _SQL_LOAD_FACT_INVOICES_ALL_BRANCHES
        trs_stmt = _SQL_LOAD_FACT_TREASURY_ALL

    invoices = [dict(r) for r in session.execute(inv_stmt, params).mappings().all()]
    movements = [dict(r) for r in session.execute(trs_stmt, params).mappings().all()]
    if date_from is not None or effective_to is not None or branch_ids is not None:
        parent_invoices = _load_missing_parent_invoices(
            session,
            invoices,
            [m for m in movements if m.get("source_table") in (None, "", "refunds")],
        )
    else:
        parent_invoices = invoices
    return cal_dates, invoices, movements, parent_invoices


def normalize_customer_metadata(
    customers: Sequence[Mapping[str, Any]] | pd.DataFrame | None,
) -> dict[int, dict[str, Any]]:
    """Index customer non-PII metadata flags (`archived`, `is_duplicate_suspect`) by `customer_id`."""
    meta: dict[int, dict[str, Any]] = {}
    for row in records_from_input(customers):
        cid = to_optional_int(row.get("customer_id"))
        if cid is None:
            cid = to_optional_int(row.get("id"))
        if cid is None:
            continue
        meta[cid] = {
            "customer_id": cid,
            "is_duplicate_suspect": _to_bool_flag(row.get("is_duplicate_suspect"), default=False),
            "archived": _to_bool_flag(row.get("archived"), default=False),
            "phone_valid": (
                None if is_missing_scalar(row.get("phone_valid")) else bool(row.get("phone_valid"))
            ),
            "created_cairo_date": to_optional_date(row.get("created_cairo_date")),
        }
    return meta


def filter_customer_invoices(
    invoices: Sequence[Mapping[str, Any]] | pd.DataFrame,
    customer_meta: Mapping[int, dict[str, Any]],
    *,
    date_from: date | None = None,
    date_to: date | None = None,
    as_of_date: date | None = None,
    branch_ids: tuple[int, ...] | None = None,
    include_cancelled: bool = False,
    include_archived: bool = False,
) -> list[dict[str, Any]]:
    """Normalize and filter `fact_invoices` rows for customer analytics."""
    branch_set = set(branch_ids) if branch_ids is not None else None
    effective_to = (
        min(date_to, as_of_date)
        if date_to is not None and as_of_date is not None
        else (as_of_date if as_of_date is not None else date_to)
    )

    scoped: list[dict[str, Any]] = []
    seen_invoice_ids: set[int] = set()

    for raw_inv in records_from_input(invoices):
        inv_id = to_optional_int(raw_inv.get("invoice_id"))
        if inv_id is None:
            inv_id = to_optional_int(raw_inv.get("id"))
        if inv_id is None or inv_id in seen_invoice_ids:
            continue

        cid = to_optional_int(raw_inv.get("customer_id"))
        if cid is None:
            continue

        c_meta = customer_meta.get(cid)
        if not include_archived and c_meta is not None and c_meta["archived"]:
            continue

        is_valid_raw = raw_inv.get("is_valid_order")
        if not is_missing_scalar(is_valid_raw):
            is_valid = bool(is_valid_raw)
        else:
            status_val = None if is_missing_scalar(raw_inv.get("status")) else raw_inv.get("status")
            draft_val = False if is_missing_scalar(raw_inv.get("is_draft")) else raw_inv.get("is_draft")
            is_valid = compute_is_valid_order(status_val, draft_val)
        if not include_cancelled and not is_valid:
            continue

        cdate = to_optional_date(raw_inv.get("cairo_date"))
        if cdate is None:
            continue
        if date_from is not None and cdate < date_from:
            continue
        if effective_to is not None and cdate > effective_to:
            continue

        branch_id = to_optional_int(raw_inv.get("branch_id"))
        if branch_set is not None and (branch_id is None or branch_id not in branch_set):
            continue

        seen_invoice_ids.add(inv_id)
        scoped.append(
            {
                "invoice_id": inv_id,
                "customer_id": cid,
                "branch_id": branch_id,
                "cairo_date": cdate,
                "is_valid_order": is_valid,
                "total": to_clean_decimal(raw_inv.get("total")).quantize(MONEY_SCALE),
            }
        )
    return scoped
