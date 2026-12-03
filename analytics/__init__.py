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
    from analytics.retention import (
        CohortGranularity,
        CohortRetentionRow,
        CustomerRetentionRecord,
        NextBestActionTag,
        RetentionAnalysisReport,
        RetentionFilter,
        analyze_retention,
        analyze_retention_from_records,
        assign_next_best_action,
    )
    from analytics.rfm import (
        RFM_SEGMENT_ORDER,
        ClusterSummary,
        CustomerRFMFilter,
        CustomerRFMRecord,
        RFMAnalysisReport,
        RFMSegment,
        SegmentSummary,
        analyze_rfm,
        analyze_rfm_from_records,
        classify_rfm_segment,
        score_rfm_dimension,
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

_RFM_EXPORTS = frozenset(
    {
        "ClusterSummary",
        "CustomerRFMFilter",
        "CustomerRFMRecord",
        "RFMAnalysisReport",
        "RFMSegment",
        "RFM_SEGMENT_ORDER",
        "SegmentSummary",
        "analyze_rfm",
        "analyze_rfm_from_records",
        "classify_rfm_segment",
        "score_rfm_dimension",
    }
)

_RETENTION_EXPORTS = frozenset(
    {
        "CohortGranularity",
        "CohortRetentionRow",
        "CustomerRetentionRecord",
        "NextBestActionTag",
        "RetentionAnalysisReport",
        "RetentionFilter",
        "analyze_retention",
        "analyze_retention_from_records",
        "assign_next_best_action",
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
    if name in _RFM_EXPORTS:
        from analytics import rfm

        return getattr(rfm, name)
    if name in _RETENTION_EXPORTS:
        from analytics import retention

        return getattr(retention, name)
    raise AttributeError(f"module 'analytics' has no attribute {name!r}")


__all__ = [
    "MARGIN_BAND_ORDER",
    "RFM_SEGMENT_ORDER",
    "BranchKPI",
    "ClusterSummary",
    "CohortGranularity",
    "CohortRetentionRow",
    "CustomerRFMFilter",
    "CustomerRFMRecord",
    "CustomerRetentionRecord",
    "DiscountImpactSummary",
    "DiscountTypeSummary",
    "ExecutiveDashboardSummary",
    "ExecutiveKPIs",
    "KPIFilter",
    "MarginBandSummary",
    "NextBestActionTag",
    "PaymentMethodSummary",
    "PriceScenarioItem",
    "PriceScenarioReport",
    "PricingAnalysisReport",
    "PricingFilter",
    "ProductPricingRow",
    "RFMAnalysisReport",
    "RFMSegment",
    "RetentionAnalysisReport",
    "RetentionFilter",
    "SalesRepKPI",
    "SalesTrendPoint",
    "SegmentSummary",
    "analyze_pricing",
    "analyze_pricing_from_records",
    "analyze_retention",
    "analyze_retention_from_records",
    "analyze_rfm",
    "analyze_rfm_from_records",
    "assign_next_best_action",
    "classify_rfm_segment",
    "compute_executive_kpis",
    "compute_kpis_from_records",
    "score_rfm_dimension",
    "simulate_price_scenario",
    "simulate_price_scenario_from_records",
]
