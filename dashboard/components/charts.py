# dashboard/components/charts.py
"""
P5-T01: Theme-consistent, Arabic/RTL-safe Plotly chart builders and Streamlit renderer.

Every builder guards cleanly against empty DataFrames, missing columns, or all-zero
breakdowns by returning a formatted empty-state Plotly figure rather than raising.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Literal

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st

from analytics._common import is_missing_scalar
from dashboard.components.arabic import (
    contains_arabic,
    normalize_arabic_display,
)

BI_COLOR_PALETTE: tuple[str, ...] = (
    "#0F4C81",
    "#0E9F6E",
    "#D97706",
    "#DC2626",
    "#7C3AED",
    "#0284C7",
    "#475569",
)

BI_COLORS: dict[str, str] = {
    "primary": "#0F4C81",
    "success": "#0E9F6E",
    "warning": "#D97706",
    "danger": "#DC2626",
    "violet": "#7C3AED",
    "info": "#0284C7",
    "muted": "#475569",
}

_FONT_STACK = "Cairo, Inter, -apple-system, BlinkMacSystemFont, sans-serif"


def _has_valid_columns(df: pd.DataFrame | None, required: Sequence[str]) -> bool:
    if df is None or df.empty:
        return False
    return all(col in df.columns for col in required)


def _normalize_label_columns(df: pd.DataFrame, cols: Sequence[str]) -> pd.DataFrame:
    out = df.copy()
    for col in cols:
        if col in out.columns and (
            pd.api.types.is_string_dtype(out[col]) or out[col].dtype == object
        ):
            out[col] = out[col].map(
                lambda v: "" if is_missing_scalar(v) else normalize_arabic_display(str(v))
            )
    return out


def make_empty_figure(
    *,
    title: str = "",
    message: str = "No data available for current filters · لا توجد بيانات متاحة",
    height: int = 360,
) -> go.Figure:
    """Return a clean Plotly figure announcing no available data with zero trace errors."""
    fig = go.Figure()
    clean_title = normalize_arabic_display(title)
    clean_msg = normalize_arabic_display(message)
    fig.add_annotation(
        text=clean_msg,
        x=0.5,
        y=0.5,
        xref="paper",
        yref="paper",
        showarrow=False,
        font={"family": _FONT_STACK, "size": 14, "color": BI_COLORS["muted"]},
    )
    fig.update_layout(
        title={"text": clean_title, "x": 0.98 if contains_arabic(clean_title) else 0.02}
        if clean_title
        else None,
        height=height,
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font={"family": _FONT_STACK},
        xaxis={"visible": False},
        yaxis={"visible": False},
        margin={"l": 24, "r": 24, "t": 48 if clean_title else 20, "b": 24},
    )
    return fig


def apply_bi_layout(
    fig: go.Figure,
    *,
    title: str = "",
    x_title: str | None = None,
    y_title: str | None = None,
    height: int = 400,
    rtl: bool | None = None,
    show_legend: bool = True,
) -> go.Figure:
    """Apply consistent HVIA typography, transparent theme surfaces, and Arabic/RTL alignment."""
    clean_title = normalize_arabic_display(title)
    clean_x = normalize_arabic_display(x_title) if x_title else None
    clean_y = normalize_arabic_display(y_title) if y_title else None
    is_rtl = rtl if rtl is not None else any(
        contains_arabic(t) for t in (clean_title, clean_x, clean_y) if t
    )

    title_cfg: dict[str, Any] | None = None
    if clean_title:
        title_cfg = {
            "text": clean_title,
            "x": 0.98 if is_rtl else 0.01,
            "xanchor": "right" if is_rtl else "left",
            "font": {"family": _FONT_STACK, "size": 16},
        }

    fig.update_layout(
        title=title_cfg,
        height=height,
        font={"family": _FONT_STACK, "size": 12},
        colorway=list(BI_COLOR_PALETTE),
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        showlegend=show_legend,
        legend={
            "orientation": "h",
            "yanchor": "bottom",
            "y": 1.02,
            "xanchor": "right" if is_rtl else "left",
            "x": 1.0 if is_rtl else 0.0,
        },
        hovermode="x unified" if not is_rtl else "closest",
        hoverlabel={"align": "right" if is_rtl else "left", "font": {"family": _FONT_STACK}},
        margin={"l": 48, "r": 24, "t": 56 if clean_title else 32, "b": 48},
    )
    fig.update_xaxes(
        title_text=clean_x,
        showgrid=False,
        zeroline=False,
        automargin=True,
    )
    fig.update_yaxes(
        title_text=clean_y,
        gridcolor="rgba(148, 163, 184, 0.2)",
        zerolinecolor="rgba(148, 163, 184, 0.35)",
        automargin=True,
    )
    return fig


def build_bar_chart(
    df: pd.DataFrame | None,
    *,
    x: str,
    y: str,
    color: str | None = None,
    orientation: Literal["v", "h"] = "v",
    barmode: Literal["group", "stack", "relative"] = "group",
    text_auto: bool | str = ".2s",
    title: str = "",
    x_title: str | None = None,
    y_title: str | None = None,
    height: int = 400,
    empty_message: str = "No data available · لا توجد بيانات",
) -> go.Figure:
    """Build a themed bar chart with safe empty-state fallback and Arabic label cleanup."""
    req = [x, y] + ([color] if color else [])
    if not _has_valid_columns(df, req):
        return make_empty_figure(title=title, message=empty_message, height=height)

    assert df is not None
    label_cols = [y if orientation == "h" else x]
    if color:
        label_cols.append(color)
    val_col = x if orientation == "h" else y
    clean_df = _normalize_label_columns(df, label_cols)
    if clean_df[val_col].dtype == object:
        clean_df[val_col] = pd.to_numeric(clean_df[val_col], errors="coerce")
    fig = px.bar(
        clean_df,
        x=x,
        y=y,
        color=color,
        orientation=orientation,
        barmode=barmode,
        text_auto=text_auto,
        color_discrete_sequence=list(BI_COLOR_PALETTE),
    )
    return apply_bi_layout(
        fig,
        title=title,
        x_title=x_title or x,
        y_title=y_title or y,
        height=height,
        show_legend=bool(color),
    )


def build_line_chart(
    df: pd.DataFrame | None,
    *,
    x: str,
    y: str | Sequence[str],
    color: str | None = None,
    markers: bool = True,
    fill_area: bool = False,
    title: str = "",
    x_title: str | None = None,
    y_title: str | None = None,
    height: int = 400,
    empty_message: str = "No trend points available · لا توجد بيانات زمنية",
) -> go.Figure:
    """Build a themed line/area time-series chart supporting single or multi-series columns."""
    y_cols = [y] if isinstance(y, str) else list(y)
    req = [x, *y_cols] + ([color] if color else [])
    if not y_cols or not _has_valid_columns(df, req):
        return make_empty_figure(title=title, message=empty_message, height=height)

    assert df is not None
    clean_df = _normalize_label_columns(df, [x] + ([color] if color else []))
    if fill_area:
        fig = px.area(
            clean_df,
            x=x,
            y=y_cols if len(y_cols) > 1 else y_cols[0],
            color=color,
            markers=markers,
            color_discrete_sequence=list(BI_COLOR_PALETTE),
        )
    else:
        fig = px.line(
            clean_df,
            x=x,
            y=y_cols if len(y_cols) > 1 else y_cols[0],
            color=color,
            markers=markers,
            color_discrete_sequence=list(BI_COLOR_PALETTE),
        )
    return apply_bi_layout(
        fig,
        title=title,
        x_title=x_title or x,
        y_title=y_title or (y_cols[0] if len(y_cols) == 1 else "Value"),
        height=height,
        show_legend=bool(color or len(y_cols) > 1),
    )


def build_pie_chart(
    df: pd.DataFrame | None,
    *,
    names: str,
    values: str,
    hole: float = 0.45,
    title: str = "",
    height: int = 380,
    empty_message: str = "No share breakdown available · لا توجد بيانات",
) -> go.Figure:
    """Build a donut/pie chart that returns an empty-state figure when total <= 0."""
    if not _has_valid_columns(df, [names, values]):
        return make_empty_figure(title=title, message=empty_message, height=height)

    assert df is not None
    clean_df = _normalize_label_columns(df, [names])
    numeric_vals = pd.to_numeric(clean_df[values], errors="coerce").fillna(0.0)
    clean_df = clean_df.loc[numeric_vals > 0].copy()
    if clean_df.empty or float(numeric_vals[numeric_vals > 0].sum()) <= 0.0:
        return make_empty_figure(title=title, message=empty_message, height=height)

    fig = px.pie(
        clean_df,
        names=names,
        values=values,
        hole=hole,
        color_discrete_sequence=list(BI_COLOR_PALETTE),
    )
    fig.update_traces(textposition="inside", textinfo="percent+label")
    return apply_bi_layout(fig, title=title, height=height, show_legend=True)


def build_heatmap_chart(
    df: pd.DataFrame | None,
    *,
    x: str,
    y: str,
    z: str,
    title: str = "",
    x_title: str | None = None,
    y_title: str | None = None,
    colorscale: str = "Blues",
    zmin: float | None = None,
    zmax: float | None = None,
    text_fmt: str = ".1f",
    height: int = 420,
    empty_message: str = "No matrix values available · لا توجد بيانات مصفوفة",
) -> go.Figure:
    """Build a cohort/correlation heatmap cleanly from long `(x, y, z)` records."""
    if not _has_valid_columns(df, [x, y, z]):
        return make_empty_figure(title=title, message=empty_message, height=height)

    assert df is not None
    clean_df = _normalize_label_columns(df, [x, y])
    piv = clean_df.pivot_table(index=y, columns=x, values=z, aggfunc="mean", sort=False)
    if piv.empty:
        return make_empty_figure(title=title, message=empty_message, height=height)

    fig = go.Figure(
        data=go.Heatmap(
            z=piv.to_numpy(dtype=float),
            x=[str(c) for c in piv.columns],
            y=[str(idx) for idx in piv.index],
            colorscale=colorscale,
            zmin=zmin,
            zmax=zmax,
            text=piv.astype(object).where(piv.notna(), "").to_numpy(),
            texttemplate=f"%{{text:{text_fmt}}}" if text_fmt else "%{text}",
            hoverongaps=False,
        )
    )
    return apply_bi_layout(
        fig,
        title=title,
        x_title=x_title or x,
        y_title=y_title or y,
        height=height,
        show_legend=False,
    )


def build_waterfall_chart(
    labels: Sequence[str],
    values: Sequence[float],
    measures: Sequence[Literal["relative", "total", "absolute"]] | None = None,
    *,
    title: str = "",
    y_title: str = "EGP",
    height: int = 400,
    empty_message: str = "No movement breakdown available · لا توجد حركات مالية",
) -> go.Figure:
    """Build a treasury/accounting waterfall bridge chart safely."""
    if not labels or not values or len(labels) != len(values):
        return make_empty_figure(title=title, message=empty_message, height=height)

    clean_labels = [normalize_arabic_display(lbl) for lbl in labels]
    clean_measures = list(measures) if measures else ["relative"] * len(clean_labels)
    fig = go.Figure(
        go.Waterfall(
            x=clean_labels,
            y=[float(v) for v in values],
            measure=clean_measures,
            connector={"line": {"color": "rgba(148, 163, 184, 0.5)"}},
            increasing={"marker": {"color": BI_COLORS["success"]}},
            decreasing={"marker": {"color": BI_COLORS["danger"]}},
            totals={"marker": {"color": BI_COLORS["primary"]}},
        )
    )
    return apply_bi_layout(
        fig,
        title=title,
        y_title=y_title,
        height=height,
        show_legend=False,
    )


def render_plotly_chart(
    fig: go.Figure,
    *,
    alt: str = "Interactive analytics chart",
    key: str | None = None,
    on_select: Literal["rerun", "ignore"] = "ignore",
    config: dict[str, Any] | None = None,
) -> Any:
    """Render a Plotly figure in Streamlit >=1.57 using `width='stretch'` and accessible `alt=`."""
    merged_config = {"displaylogo": False, "responsive": True}
    if config:
        merged_config.update(config)
    return st.plotly_chart(
        fig,
        width="stretch",
        theme="streamlit",
        key=key,
        on_select=on_select,
        config=merged_config,
        alt=normalize_arabic_display(alt) or "Interactive analytics chart",
    )
