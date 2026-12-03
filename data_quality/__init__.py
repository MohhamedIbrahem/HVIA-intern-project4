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
    from data_quality.validator import (
        ValidationReport,
        export_validation_artifacts,
        validate_post_repair,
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


_VALIDATOR_EXPORTS = frozenset(
    {
        "ValidationReport",
        "export_validation_artifacts",
        "validate_post_repair",
    }
)


def __getattr__(name: str):
    """Lazily expose profiler, diagnoser, reporter, and validator APIs."""
    if name in _DIAGNOSER_EXPORTS:
        from data_quality import diagnoser

        return getattr(diagnoser, name)
    if name in _REPORTER_EXPORTS:
        from data_quality import reporter

        return getattr(reporter, name)
    if name in _PROFILER_EXPORTS:
        from data_quality import profiler

        return getattr(profiler, name)
    if name in _VALIDATOR_EXPORTS:
        from data_quality import validator

        return getattr(validator, name)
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
    "ValidationReport",
    "async_profile_schema",
    "export_diagnosis_artifacts",
    "export_profile_artifacts",
    "export_validation_artifacts",
    "profile_schema",
    "render_diagnosis_markdown",
    "render_profile_markdown",
    "run_diagnosis",
    "validate_post_repair",
    "write_diagnosis_excel",
    "write_profile_json",
    "write_profile_markdown",
]
