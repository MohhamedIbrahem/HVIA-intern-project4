# data_quality/__init__.py
"""Data Quality package — automated profiling, diagnostic rules, and reporting."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from data_quality.diagnoser import (
        DiagnosisReport,
        DQDimension,
        DQIssue,
        run_diagnosis,
    )
    from data_quality.profiler import (
        ColumnProfile,
        NumericStats,
        SchemaProfile,
        TableProfile,
        TableProfileError,
        TemporalStats,
        TextStats,
        async_profile_schema,
        export_profile_artifacts,
        profile_schema,
        render_profile_markdown,
        write_profile_json,
        write_profile_markdown,
    )
    from data_quality.reporter import (
        export_diagnosis_artifacts,
        render_diagnosis_markdown,
        write_diagnosis_excel,
    )

_DIAGNOSER_EXPORTS = frozenset(
    {
        "DQDimension",
        "DQIssue",
        "DiagnosisReport",
        "run_diagnosis",
    }
)

_REPORTER_EXPORTS = frozenset(
    {
        "export_diagnosis_artifacts",
        "render_diagnosis_markdown",
        "write_diagnosis_excel",
    }
)

_PROFILER_EXPORTS = frozenset(
    {
        "ColumnProfile",
        "NumericStats",
        "SchemaProfile",
        "TableProfile",
        "TableProfileError",
        "TemporalStats",
        "TextStats",
        "async_profile_schema",
        "export_profile_artifacts",
        "profile_schema",
        "render_profile_markdown",
        "write_profile_json",
        "write_profile_markdown",
    }
)


def __getattr__(name: str):
    """Lazily expose profiler, diagnoser, and reporter APIs."""
    if name in _DIAGNOSER_EXPORTS:
        from data_quality import diagnoser

        return getattr(diagnoser, name)
    if name in _REPORTER_EXPORTS:
        from data_quality import reporter

        return getattr(reporter, name)
    if name in _PROFILER_EXPORTS:
        from data_quality import profiler

        return getattr(profiler, name)
    raise AttributeError(f"module 'data_quality' has no attribute {name!r}")


__all__ = [
    "ColumnProfile",
    "DQDimension",
    "DQIssue",
    "DiagnosisReport",
    "NumericStats",
    "SchemaProfile",
    "TableProfile",
    "TableProfileError",
    "TemporalStats",
    "TextStats",
    "async_profile_schema",
    "export_diagnosis_artifacts",
    "export_profile_artifacts",
    "profile_schema",
    "render_diagnosis_markdown",
    "render_profile_markdown",
    "run_diagnosis",
    "write_diagnosis_excel",
    "write_profile_json",
    "write_profile_markdown",
]
