# dashboard/app.py
"""
P5-T07: Unified Multi-Page Streamlit BI Entrypoint (`HVIA · Amira Al Sebou`).

Coordinates global page config, bilingual Overview & Data Quality landing view,
persistent sidebar health checks (PostgreSQL `hvia_app`, ETL, Local Ollama),
session-persisted filters across all 5 BI apps via `st.navigation`/`st.Page`,
and isolated page-level `try/except` error boundaries.
"""

from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import pandas as pd
import streamlit as st

from dashboard.components.arabic import bilingual_label
from dashboard.components.cards import (
    inject_dashboard_css,
    render_empty_state,
    render_kpi_row,
    render_section_header,
    render_status_badge,
)
from dashboard.components.charts import render_plotly_chart
from dashboard.components.data_loaders import (
    DB_HANDLED_ERRORS,
    fetch_dq_overview,
    fetch_system_health,
    log_and_format_error,
)
from dashboard.components.filters import init_filter_session_state
from dashboard.components.page_helpers import (
    build_dq_comparison_figure,
    build_home_dq_kpi_cards,
)

st.set_page_config(
    page_title="HVIA · Amira Al Sebou BI",
    page_icon=":material/analytics:",
    layout="wide",
    initial_sidebar_state="expanded",
)

init_filter_session_state()

_APP_CATALOG: tuple[tuple[str, str, str, str, str], ...] = (
    (
        "pages/1_executive_command.py",
        "01 · Executive Command",
        ":material/analytics:",
        "executive-command",
        "Net sales, collections, refunds, branch comparisons & sales rep attainment.",
    ),
    (
        "pages/2_pricing_profit.py",
        "02 · Pricing & Profit Lab",
        ":material/sell:",
        "pricing-profit",
        "Catalog vs historical price variances, margin bands & What-If simulator.",
    ),
    (
        "pages/3_customer_360.py",
        "03 · Customer 360 & Retention",
        ":material/group:",
        "customer-360",
        "Non-PII RFM segmentation, KMeans clusters, cohorts & Next Best Action.",
    ),
    (
        "pages/4_treasury_recon.py",
        "04 · Treasury Reconciliation",
        ":material/account_balance:",
        "treasury-recon",
        "6-source cash bridge waterfall & invoice/payment/proof audit discrepancies.",
    ),
    (
        "pages/5_forecasting.py",
        "05 · Forecasting & Anomaly",
        ":material/monitoring:",
        "forecasting-anomaly",
        "Walk-forward forecast models with 95% PI bands & explainable anomaly alerts.",
    ),
)


def _render_sidebar_health_panel() -> None:
    try:
        health = fetch_system_health()
    except Exception as exc:  # noqa: BLE001
        health = {
            "db": {"state": "error", "label": "Health Check Failed"},
            "etl": {"state": "unknown", "label": "ETL Unknown"},
            "ollama": {"state": "warn", "label": "Ollama Offline"},
        }
        log_and_format_error("dashboard.app.health", exc)

    with st.sidebar:
        st.subheader(bilingual_label("System Health", "حالة النظام"), divider=True)
        for comp_key in ("db", "etl", "ollama"):
            entry = health.get(comp_key, {})
            render_status_badge(
                str(entry.get("label", comp_key.upper())),
                entry.get("state", "unknown"),
            )


def _render_home_page() -> None:
    inject_dashboard_css()
    render_section_header(
        "HVIA · Amira Al Sebou BI Platform",
        ar_title="منصة ذكاء الأعمال والتحليلات — أميرة السبوع",
        subtitle="Read-only executive, pricing, customer retention, treasury audit, and forecasting suite backed by the `analytics` star schema.",
        badge_text="analytics schema · read-only · zero PII",
        badge_color="blue",
        icon=":material/hub:",
        divider=True,
    )

    render_section_header("BI Applications", ar_title="تطبيقات التحليلات الخمسة")
    cols = st.columns(3, gap="medium")
    for idx, (page_rel, title, icon, _url_path, desc) in enumerate(_APP_CATALOG):
        col = cols[idx % 3]
        with col, st.container(border=True):
            st.markdown(f"**{title}**")
            st.caption(desc)
            st.page_link(page_rel, label="Open Application", icon=icon)

    render_section_header(
        "Data Quality Before / After & ETL Lineage",
        ar_title="جودة البيانات قبل وبعد ومسار التحويل",
        subtitle="Audit metrics from raw ingestion (immutable), staging repairs, and analytics star-schema load.",
    )
    try:
        dq_overview = fetch_dq_overview()
    except DB_HANDLED_ERRORS as exc:
        st.error(log_and_format_error("dashboard.home.dq_overview", exc), title="Unable to load DQ summary")
        return

    render_kpi_row(build_home_dq_kpi_cards(dq_overview), columns=4)

    col_chart, col_cp = st.columns([3, 2], gap="medium")
    with col_chart, st.container(border=True):
        render_plotly_chart(
            build_dq_comparison_figure(dq_overview),
            key="home_dq_comparison",
            alt="Grouped bar chart comparing Data Quality findings before and after pipeline staging",
        )

    with col_cp, st.container(border=True):
        render_section_header("ETL Pipeline Checkpoints", ar_title="مراحل خط المعالجة")
        checkpoints = dq_overview.get("checkpoints") or []
        if checkpoints:
            st.dataframe(
                pd.DataFrame(checkpoints),
                hide_index=True,
                alt="ETL pipeline checkpoint status and execution durations",
                column_config={
                    "step_name": "Checkpoint",
                    "status": "Status",
                    "duration_seconds": st.column_config.NumberColumn("Duration (s)", format="%.2f"),
                },
            )
        else:
            render_empty_state(
                "No ETL pipeline summary JSON found on disk.",
                title="ETL report unavailable",
            )


overview_page = st.Page(
    _render_home_page,
    title="Overview & System Health",
    icon=":material/home:",
    url_path="overview",
    default=True,
)
app_pages = [
    st.Page(page_rel, title=title, icon=icon, url_path=url_path)
    for page_rel, title, icon, url_path, _desc in _APP_CATALOG
]

active_page = st.navigation(
    {
        "Platform": [overview_page],
        "Analytics Apps": app_pages,
    },
    position="sidebar",
    expanded=True,
)

_render_sidebar_health_panel()

try:
    active_page.run()
except Exception as exc:  # noqa: BLE001
    safe_err = log_and_format_error(f"dashboard.page.{active_page.url_path}", exc)
    render_status_badge("Page Execution Error", "error")
    st.error(
        f"An error interrupted **{active_page.title}**. Navigation remains active so you can switch pages cleanly.\n\n{safe_err}",
        title="Page Error Boundary",
        icon=":material/error:",
    )
