# data_quality/rules/__init__.py
"""Data quality diagnostic rules package (Arabic text, duplicates, referential, completeness, outliers)."""

from __future__ import annotations

_ARABIC_TEXT_EXPORTS = frozenset(
    {
        "ArabicIssueCode",
        "ArabicScanReport",
        "ArabicTextIssue",
        "ColumnArabicScanResult",
        "NumeralInconsistencyGroup",
        "analyze_arabic_text",
        "detect_numeral_inconsistencies",
        "export_arabic_diagnostics_artifacts",
        "normalize_arabic_for_matching",
        "render_arabic_diagnostics_markdown",
        "scan_schema_arabic_text",
    }
)

_DUPLICATES_EXPORTS = frozenset(
    {
        "DirtyIdentifierIssue",
        "DuplicateCluster",
        "DuplicateScanReport",
        "ManualCatalogMatchCandidate",
        "OrphanReferenceFinding",
        "analyze_phone_number",
        "cluster_duplicate_records",
        "export_duplicate_artifacts",
        "match_manual_entries_to_catalog",
        "render_duplicates_markdown",
        "scan_schema_duplicates",
    }
)

_REFERENTIAL_EXPORTS = frozenset(
    {
        "AlteredTreasuryMovement",
        "ArithmeticDiscrepancy",
        "CancelledOrderFinding",
        "CatalogPriceDivergenceItem",
        "CatalogPriceDivergenceSummary",
        "ReferentialOrphanFinding",
        "ReferentialScanReport",
        "TreasuryAmountAnomaly",
        "audit_cancelled_invoices",
        "audit_invoice_arithmetic",
        "export_referential_artifacts",
        "render_referential_markdown",
        "scan_schema_referential",
    }
)

_COMPLETENESS_EXPORTS = frozenset(
    {
        "CodeVariantGroup",
        "ColumnCompletenessMetric",
        "CompletenessScanReport",
        "ConditionalNullRule",
        "ConditionalNullViolation",
        "NumericRangeRule",
        "RangeRuleViolation",
        "TemporalBoundsViolation",
        "check_conditional_nulls",
        "check_numeric_range_rules",
        "check_temporal_bounds",
        "classify_column_completeness",
        "detect_code_variants",
        "export_completeness_artifacts",
        "render_completeness_markdown",
        "scan_schema_completeness",
    }
)

_OUTLIER_EXPORTS = frozenset(
    {
        "NumericOutlierMetricSummary",
        "OutlierRecordFinding",
        "OutlierScanReport",
        "OutlierTargetSpec",
        "detect_numeric_outliers",
        "export_outliers_artifacts",
        "render_outliers_markdown",
        "scan_schema_outliers",
    }
)


def __getattr__(name: str):
    """Lazily expose rule symbols so `python -m data_quality.rules.<mod>` emits no warning."""
    if name in _ARABIC_TEXT_EXPORTS:
        from data_quality.rules import arabic_text

        return getattr(arabic_text, name)
    if name in _DUPLICATES_EXPORTS:
        from data_quality.rules import duplicates

        return getattr(duplicates, name)
    if name in _REFERENTIAL_EXPORTS:
        from data_quality.rules import referential

        return getattr(referential, name)
    if name in _COMPLETENESS_EXPORTS:
        from data_quality.rules import completeness

        return getattr(completeness, name)
    if name in _OUTLIER_EXPORTS:
        from data_quality.rules import outliers

        return getattr(outliers, name)
    raise AttributeError(f"module 'data_quality.rules' has no attribute {name!r}")


__all__ = [
    "AlteredTreasuryMovement",
    "ArabicIssueCode",
    "ArabicScanReport",
    "ArabicTextIssue",
    "ArithmeticDiscrepancy",
    "CancelledOrderFinding",
    "CatalogPriceDivergenceItem",
    "CatalogPriceDivergenceSummary",
    "CodeVariantGroup",
    "ColumnArabicScanResult",
    "ColumnCompletenessMetric",
    "CompletenessScanReport",
    "ConditionalNullRule",
    "ConditionalNullViolation",
    "DirtyIdentifierIssue",
    "DuplicateCluster",
    "DuplicateScanReport",
    "ManualCatalogMatchCandidate",
    "NumeralInconsistencyGroup",
    "NumericOutlierMetricSummary",
    "NumericRangeRule",
    "OrphanReferenceFinding",
    "OutlierRecordFinding",
    "OutlierScanReport",
    "OutlierTargetSpec",
    "RangeRuleViolation",
    "ReferentialOrphanFinding",
    "ReferentialScanReport",
    "TemporalBoundsViolation",
    "TreasuryAmountAnomaly",
    "analyze_arabic_text",
    "analyze_phone_number",
    "audit_cancelled_invoices",
    "audit_invoice_arithmetic",
    "check_conditional_nulls",
    "check_numeric_range_rules",
    "check_temporal_bounds",
    "classify_column_completeness",
    "cluster_duplicate_records",
    "detect_code_variants",
    "detect_numeral_inconsistencies",
    "detect_numeric_outliers",
    "export_arabic_diagnostics_artifacts",
    "export_completeness_artifacts",
    "export_duplicate_artifacts",
    "export_outliers_artifacts",
    "export_referential_artifacts",
    "match_manual_entries_to_catalog",
    "normalize_arabic_for_matching",
    "render_arabic_diagnostics_markdown",
    "render_completeness_markdown",
    "render_duplicates_markdown",
    "render_outliers_markdown",
    "render_referential_markdown",
    "scan_schema_arabic_text",
    "scan_schema_completeness",
    "scan_schema_duplicates",
    "scan_schema_outliers",
    "scan_schema_referential",
]
