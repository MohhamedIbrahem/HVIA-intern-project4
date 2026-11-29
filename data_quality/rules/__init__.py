# data_quality/rules/__init__.py
"""Data quality diagnostic rules package (Arabic text, duplicates, audit)."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from data_quality.rules.arabic_text import (
        ArabicIssueCode,
        ArabicScanReport,
        ArabicTextIssue,
        ColumnArabicScanResult,
        NumeralInconsistencyGroup,
        analyze_arabic_text,
        detect_numeral_inconsistencies,
        export_arabic_diagnostics_artifacts,
        normalize_arabic_for_matching,
        render_arabic_diagnostics_markdown,
        scan_schema_arabic_text,
    )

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


def __getattr__(name: str):
    """Lazily expose rule symbols so `python -m data_quality.rules.<mod>` emits no warning."""
    if name in _ARABIC_TEXT_EXPORTS:
        from data_quality.rules import arabic_text

        return getattr(arabic_text, name)
    raise AttributeError(f"module 'data_quality.rules' has no attribute {name!r}")


__all__ = [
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
]
