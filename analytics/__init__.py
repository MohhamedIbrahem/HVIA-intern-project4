# analytics/__init__.py
"""Analytics & ML engines package — lazily exported public interfaces."""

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
    from analytics.pricing import (
        MARGIN_BAND_ORDER,
        DiscountImpactSummary,
        DiscountTypeSummary,
        MarginBandSummary,
        PriceScenarioItem,
        PriceScenarioReport,
        PricingAnalysisReport,
        PricingFilter,
        ProductPricingRow,
        analyze_pricing,
        analyze_pricing_from_records,
        simulate_price_scenario,
        simulate_price_scenario_from_records,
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

_PRICING_EXPORTS = frozenset(
    {
        "DiscountImpactSummary",
        "DiscountTypeSummary",
        "MARGIN_BAND_ORDER",
        "MarginBandSummary",
        "PriceScenarioItem",
        "PriceScenarioReport",
        "PricingAnalysisReport",
        "PricingFilter",
        "ProductPricingRow",
        "analyze_pricing",
        "analyze_pricing_from_records",
        "simulate_price_scenario",
        "simulate_price_scenario_from_records",
    }
)


def __getattr__(name: str):
    """Lazily expose analytics package public symbols."""
    if name in _KPI_EXPORTS:
        from analytics import kpis

        return getattr(kpis, name)
    if name in _PRICING_EXPORTS:
        from analytics import pricing

        return getattr(pricing, name)
    raise AttributeError(f"module 'analytics' has no attribute {name!r}")


__all__ = [
    "MARGIN_BAND_ORDER",
    "BranchKPI",
    "DiscountImpactSummary",
    "DiscountTypeSummary",
    "ExecutiveDashboardSummary",
    "ExecutiveKPIs",
    "KPIFilter",
    "MarginBandSummary",
    "PaymentMethodSummary",
    "PriceScenarioItem",
    "PriceScenarioReport",
    "PricingAnalysisReport",
    "PricingFilter",
    "ProductPricingRow",
    "SalesRepKPI",
    "SalesTrendPoint",
    "analyze_pricing",
    "analyze_pricing_from_records",
    "compute_executive_kpis",
    "compute_kpis_from_records",
    "simulate_price_scenario",
    "simulate_price_scenario_from_records",
]
