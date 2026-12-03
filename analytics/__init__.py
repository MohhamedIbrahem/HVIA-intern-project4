# analytics/__init__.py
"""Analytics & ML engines querying strictly from the `analytics` star schema."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from analytics.kpis import (
        BranchKPI,
        ExecutiveDashboardSummary,
        ExecutiveKPIs,
        KPIFilter,
        PaymentMethodSummary,
        SalesRepKPI,
        SalesTrendPoint,
        compute_executive_kpis,
        compute_kpis_from_records,
    )

_KPI_EXPORTS = frozenset(
    {
        "BranchKPI",
        "ExecutiveDashboardSummary",
        "ExecutiveKPIs",
        "KPIFilter",
        "PaymentMethodSummary",
        "SalesRepKPI",
        "SalesTrendPoint",
        "compute_executive_kpis",
        "compute_kpis_from_records",
    }
)


def __getattr__(name: str):
    """Lazily expose Phase 4 analytics module APIs."""
    if name in _KPI_EXPORTS:
        from analytics import kpis

        return getattr(kpis, name)
    raise AttributeError(f"module 'analytics' has no attribute {name!r}")


__all__ = [
    "BranchKPI",
    "ExecutiveDashboardSummary",
    "ExecutiveKPIs",
    "KPIFilter",
    "PaymentMethodSummary",
    "SalesRepKPI",
    "SalesTrendPoint",
    "compute_executive_kpis",
    "compute_kpis_from_records",
]
