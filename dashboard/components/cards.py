# dashboard/components/cards.py
"""
P5-T01: Reusable KPI metric cards, section headers, status badges, and empty-state banners.

Follows Streamlit >=1.57 UI conventions: native `st.metric(border=True, height="stretch")`,
keyword `title=` on `st.info` alerts, no deprecated `use_container_width`, and zero custom HTML
except optional loading of `dashboard/assets/style.css` via `st.html`.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

import streamlit as st
from pydantic import BaseModel, Field

from dashboard.components.arabic import (
    bilingual_label,
    format_count,
    format_egp,
    format_pct,
    normalize_arabic_display,
)

DEFAULT_STYLE_CSS_PATH = Path(__file__).resolve().parents[1] / "assets" / "style.css"

DeltaColor = Literal["normal", "inverse", "off"]
CardFormatKind = Literal["egp", "egp_compact", "pct", "count", "raw"]
ChartSparkType = Literal["line", "bar", "area"]
StatusLevel = Literal["ok", "warn", "error", "unknown"]


class KPICardSpec(BaseModel):
    """Typed UI specification for a single KPI metric card."""

    label: str
    ar_label: str | None = None
    value: Any
    format_kind: CardFormatKind = "raw"
    delta: str | int | float | None = None
    delta_color: DeltaColor = "normal"
    delta_description: str | None = None
    help_text: str | None = None
    icon: str | None = None
    chart_data: list[float] | None = None
    chart_type: ChartSparkType = "line"
    border: bool = True
    decimals: int = Field(default=2, ge=0, le=6)

    def display_label(self) -> str:
        return bilingual_label(self.label, self.ar_label)

    def display_value(self) -> str:
        if self.format_kind == "egp":
            return format_egp(self.value, compact=False, decimals=self.decimals)
        if self.format_kind == "egp_compact":
            return format_egp(self.value, compact=True)
        if self.format_kind == "pct":
            return format_pct(self.value, decimals=min(self.decimals, 4))
        if self.format_kind == "count":
            return format_count(self.value)
        if isinstance(self.value, (int, float)):
            return str(self.value)
        return normalize_arabic_display(str(self.value)) if self.value is not None else "—"


@st.cache_data(ttl=3600)
def _load_css_text(path_str: str) -> str:
    path = Path(path_str)
    if not path.is_file():
        return ""
    return path.read_text(encoding="utf-8")


def inject_dashboard_css(css_path: Path | None = None) -> None:
    """Inject shared BI stylesheet once per run via `st.html` when available."""
    target = css_path or DEFAULT_STYLE_CSS_PATH
    css_body = _load_css_text(str(target))
    if css_body:
        st.html(f"<style>\n{css_body}\n</style>")


def render_kpi_card(
    spec: KPICardSpec,
    *,
    height: Literal["content", "stretch"] = "stretch",
) -> None:
    """Render one native `st.metric` card with consistent EGP/Arabic formatting."""
    delta_val: str | int | float | None = spec.delta
    # Avoid green up-arrow when numeric or formatted string represents exact zero
    if isinstance(delta_val, float) and delta_val == 0.0:
        delta_val = 0

    st.metric(
        label=spec.display_label(),
        value=spec.display_value(),
        delta=delta_val,
        delta_color=spec.delta_color,
        help=spec.help_text,
        icon=spec.icon,
        border=spec.border,
        height=height,
        chart_data=spec.chart_data,
        chart_type=spec.chart_type,
        delta_description=spec.delta_description,
    )


def render_kpi_row(
    cards: Sequence[KPICardSpec],
    *,
    columns: int = 4,
    use_horizontal: bool = False,
    gap: Literal["small", "medium", "large"] = "medium",
) -> None:
    """Render a grid or responsive horizontal row of sibling KPI cards."""
    if not cards:
        return
    if columns < 1:
        raise ValueError(f"columns must be >= 1, got {columns!r}")

    if use_horizontal:
        with st.container(horizontal=True):
            for spec in cards:
                render_kpi_card(spec, height="stretch")
        return

    for start in range(0, len(cards), columns):
        chunk = cards[start : start + columns]
        cols = st.columns(len(chunk), gap=gap)
        for col, spec in zip(cols, chunk, strict=True):
            with col:
                render_kpi_card(spec, height="stretch")


def render_section_header(
    title: str,
    *,
    ar_title: str | None = None,
    subtitle: str | None = None,
    badge_text: str | None = None,
    badge_color: Literal["red", "orange", "yellow", "blue", "green", "violet", "gray", "primary"] = "blue",
    icon: str | None = None,
    divider: bool = False,
) -> None:
    """Render a clean BI section heading with optional Arabic subtitle and status badge."""
    full_title = bilingual_label(title, ar_title)
    st.subheader(full_title, divider=divider)
    if badge_text:
        st.badge(normalize_arabic_display(badge_text), color=badge_color, icon=icon)
    if subtitle:
        st.caption(normalize_arabic_display(subtitle))


def render_empty_state(
    message: str = "No records match the active filter selection.",
    *,
    title: str = "No matching data",
    ar_message: str | None = "لا توجد سجلات مطابقة للفلاتر المحددة.",
    icon: str = ":material/info:",
) -> None:
    """Render a friendly, non-alarming empty-state banner using native `st.info`."""
    body = normalize_arabic_display(message)
    if ar_message:
        body = f"{body}\n\n{normalize_arabic_display(ar_message)}"
    st.info(body, title=title, icon=icon)


def render_status_badge(label: str, state: StatusLevel = "unknown") -> None:
    """Render a compact operational health badge (`ok`, `warn`, `error`, `unknown`)."""
    palette: dict[StatusLevel, tuple[Literal["green", "orange", "red", "gray"], str]] = {
        "ok": ("green", ":material/check_circle:"),
        "warn": ("orange", ":material/warning:"),
        "error": ("red", ":material/error:"),
        "unknown": ("gray", ":material/help:"),
    }
    color, icon = palette[state]
    st.badge(normalize_arabic_display(label), color=color, icon=icon)
