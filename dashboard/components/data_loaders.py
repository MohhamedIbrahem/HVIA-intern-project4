# dashboard/components/data_loaders.py
"""
P5-T02..P5-T06: Cached read-only data loaders bridging Streamlit pages to `analytics`.

All database queries strictly target the `"analytics"` schema via read-only snapshots,
cache serializable dictionaries with `@st.cache_data(ttl=300)`, and sanitize any
database exceptions so credentials or DSNs never leak into browser error banners.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any, Literal

import streamlit as st
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from analytics._common import execute_in_readonly_snapshot, validate_analytics_schema
from analytics.anomaly import detect_anomalies
from analytics.forecasting import ForecastMetric, generate_forecast
from analytics.kpis import compute_executive_kpis
from analytics.pricing import MarginBand, analyze_pricing, simulate_price_scenario
from analytics.retention import analyze_retention
from analytics.rfm import analyze_rfm
from analytics.treasury import analyze_treasury
from config.logging_config import get_logger
from data_quality.rules._audit_common import quote_ident
from db.connection import DatabaseConnectionError, DatabaseQueryError

logger = get_logger("dashboard.data_loaders")

DB_HANDLED_ERRORS: tuple[type[Exception], ...] = (
    SQLAlchemyError,
    DatabaseQueryError,
    DatabaseConnectionError,
    PermissionError,
    ValueError,
    RuntimeError,
)

_DSN_REDACT_RE = re.compile(r"[a-zA-Z0-9_+-]+://[^\s'\"`]+")

_SQL_META_DATE_BOUNDS = text(
    'SELECT MIN(calendar_date) AS min_date, MAX(calendar_date) AS max_date '
    'FROM "analytics".dim_dates'
)
_SQL_META_BRANCHES = text(
    'SELECT branch_id, name, active FROM "analytics".dim_branches ORDER BY branch_id'
)
_SQL_META_SALES_REPS = text(
    'SELECT sales_person_id, branch_id, active '
    'FROM "analytics".dim_sales_people ORDER BY sales_person_id'
)
_SQL_META_CATEGORIES = text(
    'SELECT DISTINCT category_name '
    'FROM "analytics".dim_products '
    "WHERE category_name IS NOT NULL AND TRIM(category_name) <> '' "
    'ORDER BY category_name'
)
_SQL_META_PAYMENT_METHODS = text(
    "SELECT DISTINCT COALESCE(NULLIF(TRIM(LOWER(method)), ''), 'unspecified') AS method "
    'FROM "analytics".fact_treasury_movements '
    'UNION '
    "SELECT DISTINCT COALESCE(NULLIF(TRIM(LOWER(method)), ''), 'unspecified') AS method "
    'FROM "analytics".fact_payments '
    'ORDER BY method'
)


def format_safe_db_error(exc: Exception) -> str:
    """Return a sanitized UI-safe database error summary without DSN/credential leaks."""
    raw = str(exc)
    redacted = _DSN_REDACT_RE.sub("<redacted-dsn>", raw)
    return (
        f"Analytics database query unavailable ({type(exc).__name__}). "
        f"Check PostgreSQL service status and schema readiness. Detail: {redacted[:180]}"
    )


def load_filter_metadata_uncached(
    analytics_schema: str = "analytics",
    *,
    session: Session | None = None,
) -> dict[str, Any]:
    """Load non-PII sidebar filter options (`dim_dates`, `dim_branches`, `dim_sales_people`, `dim_products`, `fact_treasury_movements`, `fact_payments`)."""
    safe = validate_analytics_schema(analytics_schema)
    _ = quote_ident(safe)

    def _run(active_session: Session) -> dict[str, Any]:
        bounds_row = active_session.execute(_SQL_META_DATE_BOUNDS).mappings().first()
        min_d = bounds_row["min_date"] if bounds_row else None
        max_d = bounds_row["max_date"] if bounds_row else None

        branches = [
            {
                "branch_id": int(r["branch_id"]),
                "name": str(r["name"] or ""),
                "active": bool(r.get("active", True)),
            }
            for r in active_session.execute(_SQL_META_BRANCHES).mappings().all()
            if r.get("branch_id") is not None
        ]
        sales_reps = [
            {
                "sales_person_id": int(r["sales_person_id"]),
                "branch_id": r.get("branch_id"),
                "active": bool(r.get("active", True)),
                "label": f"Rep #{int(r['sales_person_id'])}",
            }
            for r in active_session.execute(_SQL_META_SALES_REPS).mappings().all()
            if r.get("sales_person_id") is not None
        ]
        categories = [
            str(r["category_name"]).strip()
            for r in active_session.execute(_SQL_META_CATEGORIES).mappings().all()
            if r.get("category_name") and str(r["category_name"]).strip()
        ]
        methods = [
            str(r["method"]).strip()
            for r in active_session.execute(_SQL_META_PAYMENT_METHODS).mappings().all()
            if r.get("method") and str(r["method"]).strip()
        ]
        return {
            "min_date": min_d,
            "max_date": max_d,
            "branches": branches,
            "sales_reps": sales_reps,
            "categories": categories,
            "payment_methods": methods,
        }

    return execute_in_readonly_snapshot(
        session,
        require_consistent_snapshot=False,
        fn=_run,
    )


@st.cache_data(ttl=300, show_spinner=False)
def fetch_filter_metadata(analytics_schema: str = "analytics") -> dict[str, Any]:
    """Cached sidebar option metadata (`ttl=300` seconds)."""
    return load_filter_metadata_uncached(analytics_schema=analytics_schema)


@st.cache_data(ttl=300, show_spinner=False)
def fetch_executive_kpis(
    *,
    date_from: date | None = None,
    date_to: date | None = None,
    branch_ids: tuple[int, ...] | None = None,
    sales_person_ids: tuple[int, ...] | None = None,
    include_cancelled: bool = False,
    analytics_schema: str = "analytics",
) -> dict[str, Any]:
    """Cached P4-T01 `ExecutiveDashboardSummary` dictionary (`ttl=300` seconds)."""
    summary = compute_executive_kpis(
        analytics_schema=analytics_schema,
        date_from=date_from,
        date_to=date_to,
        branch_ids=branch_ids,
        sales_person_ids=sales_person_ids,
        include_cancelled=include_cancelled,
    )
    return summary.model_dump()


@st.cache_data(ttl=300, show_spinner=False)
def fetch_pricing_analysis(
    *,
    date_from: date | None = None,
    date_to: date | None = None,
    product_ids: tuple[int, ...] | None = None,
    category_names: tuple[str, ...] | None = None,
    branch_ids: tuple[int, ...] | None = None,
    margin_bands: tuple[MarginBand, ...] | None = None,
    include_cancelled: bool = False,
    only_catalog_altered: bool = False,
    analytics_schema: str = "analytics",
) -> dict[str, Any]:
    """Cached P4-T02 `PricingAnalysisReport` dictionary (`ttl=300` seconds)."""
    report = analyze_pricing(
        analytics_schema=analytics_schema,
        date_from=date_from,
        date_to=date_to,
        product_ids=product_ids,
        category_names=category_names,
        branch_ids=branch_ids,
        margin_bands=margin_bands,
        include_cancelled=include_cancelled,
        only_catalog_altered=only_catalog_altered,
    )
    return report.model_dump()


@st.cache_data(ttl=300, show_spinner=False)
def fetch_price_scenario(
    *,
    product_ids: tuple[int, ...] | None = None,
    price_delta_pct: float = 0.0,
    cost_delta_pct: float = 0.0,
    elasticity: float = 0.0,
    date_from: date | None = None,
    date_to: date | None = None,
    branch_ids: tuple[int, ...] | None = None,
    include_cancelled: bool = False,
    analytics_schema: str = "analytics",
) -> dict[str, Any]:
    """Cached P4-T02 `PriceScenarioReport` dictionary (`ttl=300` seconds)."""
    report = simulate_price_scenario(
        product_ids=product_ids,
        price_delta_pct=price_delta_pct,
        cost_delta_pct=cost_delta_pct,
        elasticity=elasticity,
        analytics_schema=analytics_schema,
        date_from=date_from,
        date_to=date_to,
        branch_ids=branch_ids,
        include_cancelled=include_cancelled,
    )
    return report.model_dump()


@st.cache_data(ttl=300, show_spinner=False)
def fetch_customer_rfm(
    *,
    date_from: date | None = None,
    date_to: date | None = None,
    as_of_date: date | None = None,
    branch_ids: tuple[int, ...] | None = None,
    include_cancelled: bool = False,
    include_archived: bool = False,
    n_clusters: int = 4,
    analytics_schema: str = "analytics",
) -> dict[str, Any]:
    """Cached P4-T03 `RFMAnalysisReport` dictionary (`ttl=300` seconds)."""
    report = analyze_rfm(
        analytics_schema=analytics_schema,
        date_from=date_from,
        date_to=date_to,
        as_of_date=as_of_date,
        branch_ids=branch_ids,
        include_cancelled=include_cancelled,
        include_archived=include_archived,
        n_clusters=n_clusters,
    )
    return report.model_dump()


@st.cache_data(ttl=300, show_spinner=False)
def fetch_customer_retention(
    *,
    date_from: date | None = None,
    date_to: date | None = None,
    as_of_date: date | None = None,
    branch_ids: tuple[int, ...] | None = None,
    include_cancelled: bool = False,
    include_archived: bool = False,
    analytics_schema: str = "analytics",
) -> dict[str, Any]:
    """Cached P4-T03 `RetentionAnalysisReport` dictionary (`ttl=300` seconds)."""
    report = analyze_retention(
        analytics_schema=analytics_schema,
        date_from=date_from,
        date_to=date_to,
        as_of_date=as_of_date,
        branch_ids=branch_ids,
        include_cancelled=include_cancelled,
        include_archived=include_archived,
    )
    return report.model_dump()


@st.cache_data(ttl=300, show_spinner=False)
def fetch_treasury_recon(
    *,
    date_from: date | None = None,
    date_to: date | None = None,
    branch_ids: tuple[int, ...] | None = None,
    methods: tuple[str, ...] | None = None,
    include_cancelled: bool = False,
    analytics_schema: str = "analytics",
) -> dict[str, Any]:
    """Cached P4-T04 `TreasuryReconciliationReport` dictionary (`ttl=300` seconds)."""
    report = analyze_treasury(
        analytics_schema=analytics_schema,
        date_from=date_from,
        date_to=date_to,
        branch_ids=branch_ids,
        methods=methods,
        include_cancelled=include_cancelled,
    )
    return report.model_dump()


@st.cache_data(ttl=300, show_spinner=False)
def fetch_forecast_report(
    *,
    date_from: date | None = None,
    date_to: date | None = None,
    branch_ids: tuple[int, ...] | None = None,
    metric: ForecastMetric = "net_sales",
    horizon_days: int = 7,
    include_cancelled: bool = False,
    clamp_non_negative: bool = True,
    analytics_schema: str = "analytics",
) -> dict[str, Any]:
    """Cached P4-T05 `ForecastReport` dictionary (`ttl=300` seconds)."""
    report = generate_forecast(
        analytics_schema=analytics_schema,
        date_from=date_from,
        date_to=date_to,
        branch_ids=branch_ids,
        metric=metric,
        horizon_days=horizon_days,
        include_cancelled=include_cancelled,
        clamp_non_negative=clamp_non_negative,
    )
    return report.model_dump()


@st.cache_data(ttl=300, show_spinner=False)
def fetch_anomaly_report(
    *,
    date_from: date | None = None,
    date_to: date | None = None,
    branch_ids: tuple[int, ...] | None = None,
    metric: ForecastMetric = "net_sales",
    window_days: int = 7,
    z_threshold: float = 3.0,
    contamination: float | Literal["auto"] = "auto",
    include_cancelled: bool = False,
    analytics_schema: str = "analytics",
) -> dict[str, Any]:
    """Cached P4-T06 `AnomalyReport` dictionary (`ttl=300` seconds)."""
    report = detect_anomalies(
        analytics_schema=analytics_schema,
        date_from=date_from,
        date_to=date_to,
        branch_ids=branch_ids,
        metric=metric,
        window_days=window_days,
        z_threshold=z_threshold,
        contamination=contamination,
        include_cancelled=include_cancelled,
    )
    return report.model_dump()


def log_and_format_error(stage: str, exc: Exception) -> str:
    """Log safe warning on UI query error and return user-friendly banner message."""
    if isinstance(exc, (SQLAlchemyError, DatabaseQueryError, DatabaseConnectionError)):
        logger.warning("%s database error (%s): %s", stage, type(exc).__name__, format_safe_db_error(exc))
    else:
        logger.warning("%s execution error (%s)", stage, type(exc).__name__)
    return format_safe_db_error(exc)
