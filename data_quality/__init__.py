# data_quality/__init__.py
"""Data Quality package — automated profiling, diagnostic rules, and reporting."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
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
    """Lazily expose profiler APIs without breaking `python -m data_quality.profiler`."""
    if name in _PROFILER_EXPORTS:
        from data_quality import profiler

        return getattr(profiler, name)
    raise AttributeError(f"module 'data_quality' has no attribute {name!r}")


__all__ = [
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
]
