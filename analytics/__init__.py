# analytics/__init__.py
"""Analytics & ML engines package — lazily exported public interfaces."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from analytics.anomaly import (
        AnomalyAlert,
        AnomalyDirection,
        AnomalyFilter,
        AnomalyReport,
        AnomalySeverity,
        EntityAnomalyAlert,
        detect_anomalies,
        detect_anomalies_from_records,
    )
    from analytics.forecasting import (
        DecompositionPoint,
        ForecastFilter,
        ForecastMetric,
        ForecastModelName,
        ForecastPoint,
        ForecastReport,
        ModelBacktestSummary,
        TrustLevel,
        WalkForwardFold,
        build_continuous_daily_series,
        forecast_from_records,
        generate_forecast,
    )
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
    from analytics.treasury import (
        TREASURY_SOURCE_TABLES,
        AccountingSummary,
        BranchMethodCashRow,
        MismatchCategory,
        ReconciliationRow,
        TreasuryFilter,
        TreasuryReconciliationReport,
        analyze_treasury,
        analyze_treasury_from_records,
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

_TREASURY_EXPORTS = frozenset(
    {
        "AccountingSummary",
        "BranchMethodCashRow",
        "MismatchCategory",
        "ReconciliationRow",
        "TREASURY_SOURCE_TABLES",
        "TreasuryFilter",
        "TreasuryReconciliationReport",
        "analyze_treasury",
        "analyze_treasury_from_records",
    }
)

_FORECAST_EXPORTS = frozenset(
    {
        "DecompositionPoint",
        "ForecastFilter",
        "ForecastMetric",
        "ForecastModelName",
        "ForecastPoint",
        "ForecastReport",
        "ModelBacktestSummary",
        "TrustLevel",
        "WalkForwardFold",
        "build_continuous_daily_series",
        "forecast_from_records",
        "generate_forecast",
    }
)

_ANOMALY_EXPORTS = frozenset(
    {
        "AnomalyAlert",
        "AnomalyDirection",
        "AnomalyFilter",
        "AnomalyReport",
        "AnomalySeverity",
        "EntityAnomalyAlert",
        "detect_anomalies",
        "detect_anomalies_from_records",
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
    if name in _TREASURY_EXPORTS:
        from analytics import treasury

        return getattr(treasury, name)
    if name in _FORECAST_EXPORTS:
        from analytics import forecasting

        return getattr(forecasting, name)
    if name in _ANOMALY_EXPORTS:
        from analytics import anomaly

        return getattr(anomaly, name)
    raise AttributeError(f"module 'analytics' has no attribute {name!r}")


__all__ = [
    "MARGIN_BAND_ORDER",
    "RFM_SEGMENT_ORDER",
    "TREASURY_SOURCE_TABLES",
    "AccountingSummary",
    "AnomalyAlert",
    "AnomalyDirection",
    "AnomalyFilter",
    "AnomalyReport",
    "AnomalySeverity",
    "BranchKPI",
    "BranchMethodCashRow",
    "ClusterSummary",
    "CohortGranularity",
    "CohortRetentionRow",
    "CustomerRFMFilter",
    "CustomerRFMRecord",
    "CustomerRetentionRecord",
    "DecompositionPoint",
    "DiscountImpactSummary",
    "DiscountTypeSummary",
    "EntityAnomalyAlert",
    "ExecutiveDashboardSummary",
    "ExecutiveKPIs",
    "ForecastFilter",
    "ForecastMetric",
    "ForecastModelName",
    "ForecastPoint",
    "ForecastReport",
    "KPIFilter",
    "MarginBandSummary",
    "MismatchCategory",
    "ModelBacktestSummary",
    "NextBestActionTag",
    "PaymentMethodSummary",
    "PriceScenarioItem",
    "PriceScenarioReport",
    "PricingAnalysisReport",
    "PricingFilter",
    "ProductPricingRow",
    "RFMAnalysisReport",
    "RFMSegment",
    "ReconciliationRow",
    "RetentionAnalysisReport",
    "RetentionFilter",
    "SalesRepKPI",
    "SalesTrendPoint",
    "SegmentSummary",
    "TreasuryFilter",
    "TreasuryReconciliationReport",
    "TrustLevel",
    "WalkForwardFold",
    "analyze_pricing",
    "analyze_pricing_from_records",
    "analyze_retention",
    "analyze_retention_from_records",
    "analyze_rfm",
    "analyze_rfm_from_records",
    "analyze_treasury",
    "analyze_treasury_from_records",
    "assign_next_best_action",
    "build_continuous_daily_series",
    "classify_rfm_segment",
    "compute_executive_kpis",
    "compute_kpis_from_records",
    "detect_anomalies",
    "detect_anomalies_from_records",
    "forecast_from_records",
    "generate_forecast",
    "score_rfm_dimension",
    "simulate_price_scenario",
    "simulate_price_scenario_from_records",
]
