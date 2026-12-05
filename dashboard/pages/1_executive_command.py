# ruff: noqa: N999
# dashboard/pages/1_executive_command.py
"""
P5-T02: App 01 — Executive Command Center.

Wired strictly read-only to `analytics/kpis.py` (`@st.cache_data(ttl=300)`),
displaying executive KPIs, Daily/Weekly sales & collections trends, branch
comparisons, payment collection breakdown, sales representative ranking/targets,
and sanitized CSV/Excel exports.
"""

from __future__ import annotations

import pandas as pd
import streamlit as st
from sqlalchemy.exc import SQLAlchemyError

from analytics.kpis import ExecutiveDashboardSummary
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
    fetch_executive_kpis,
    fetch_filter_metadata,
    log_and_format_error,
)
from dashboard.components.exports import render_export_buttons
from dashboard.components.filters import render_sidebar_filters
from dashboard.components.page_helpers import (
    build_exec_branch_figure,
    build_exec_kpi_cards,
    build_exec_payment_figure,
    build_exec_rep_figure,
    build_exec_trend_figure,
)

inject_dashboard_css()

render_section_header(
    "Executive Command Center",
    ar_title="مركز القيادة التنفيذي",
    subtitle="Live sales, collections, refunds, branch benchmarks, and sales representative attainment.",
    badge_text="analytics schema · read-only",
    badge_color="blue",
    icon=":material/analytics:",
    divider=True,
)

try:
    meta = fetch_filter_metadata()
except (SQLAlchemyError, PermissionError, ValueError, RuntimeError) as exc:
    render_status_badge("Database Unavailable", "error")
    st.error(log_and_format_error("dashboard.executive_command.metadata", exc), title="Unable to load filter options")
    st.stop()

flt = render_sidebar_filters(
    min_date=meta.get("min_date"),
    max_date=meta.get("max_date"),
    branches=meta.get("branches", ()),
    sales_reps=meta.get("sales_reps", ()),
    show_sales_reps=True,
    show_methods=False,
    show_include_cancelled=True,
    key_prefix="exec",
)

try:
    raw_summary = fetch_executive_kpis(
        date_from=flt.date_from,
        date_to=flt.date_to,
        branch_ids=flt.branch_ids,
        sales_person_ids=flt.sales_person_ids,
        include_cancelled=flt.include_cancelled,
    )
    summary = ExecutiveDashboardSummary.model_validate(raw_summary)
except (SQLAlchemyError, PermissionError, ValueError, RuntimeError) as exc:
    render_status_badge("Query Failed", "error")
    st.error(log_and_format_error("dashboard.executive_command.kpis", exc), title="Executive KPI calculation failed")
    st.stop()

status_col1, status_col2 = st.columns([3, 1], vertical_alignment="center")
with status_col1:
    st.caption(
        bilingual_label(
            f"Valid Orders Scope: {'All (incl. cancelled/draft)' if summary.filters.include_cancelled else 'Valid Orders Only'} · Schema: {summary.analytics_schema}",
            "نطاق الطلبات",
        )
    )
with status_col2:
    if summary.targets_available:
        render_status_badge("Sales Targets Linked", "ok")
    else:
        render_status_badge("Targets Optional", "unknown")

render_kpi_row(build_exec_kpi_cards(summary), columns=3)

if summary.kpis.order_count == 0 and float(summary.kpis.net_sales) == 0.0:
    render_empty_state(
        "No matching orders or revenue found for the active date, branch, and sales representative filters.",
        title="No matching orders",
        ar_message="لا توجد طلبات أو مبيعات مطابقة للفلاتر المحددة.",
    )

render_section_header(
    "Sales & Collections Trend",
    ar_title="اتجاه المبيعات والتحصيل",
    subtitle="Compare invoiced net revenue, collections, and refunds across time.",
)
granularity_sel = st.segmented_control(
    "Trend Granularity",
    options=["Daily", "Weekly"],
    default="Daily",
    key="exec_trend_granularity",
    label_visibility="collapsed",
)
granularity = granularity_sel if granularity_sel in {"Daily", "Weekly"} else "Daily"
render_plotly_chart(
    build_exec_trend_figure(summary, granularity=granularity),
    key="exec_trend_chart",
    alt=f"{granularity} net sales, collections, and refunds trend chart",
)

col_branch, col_pay = st.columns(2, gap="medium")
branch_df = summary.branch_breakdown_df()
pay_df = pd.DataFrame([m.model_dump() for m in summary.payment_method_breakdown])

with col_branch, st.container(border=True):
    render_section_header("Branch Performance", ar_title="أداء الفروع")
    render_plotly_chart(
        build_exec_branch_figure(summary),
        key="exec_branch_chart",
        alt="Net sales comparison by branch",
    )
    if not branch_df.empty:
        st.dataframe(
            branch_df[
                [
                    "branch_name",
                    "order_count",
                    "net_sales",
                    "total_collected",
                    "collection_rate_pct",
                    "revenue_share_pct",
                ]
            ],
            hide_index=True,
            alt="Branch revenue, orders, collections, and revenue share breakdown",
            column_config={
                "branch_name": "Branch",
                "order_count": st.column_config.NumberColumn("Orders", format="%d"),
                "net_sales": st.column_config.NumberColumn("Net Sales (EGP)", format="%.2f"),
                "total_collected": st.column_config.NumberColumn("Collected (EGP)", format="%.2f"),
                "collection_rate_pct": st.column_config.NumberColumn("Collection %", format="%.1f%%"),
                "revenue_share_pct": st.column_config.NumberColumn("Share %", format="%.1f%%"),
            },
        )

with col_pay, st.container(border=True):
    render_section_header("Payment Method Mix", ar_title="توزيع طرق التحصيل")
    render_plotly_chart(
        build_exec_payment_figure(summary),
        key="exec_payment_chart",
        alt="Collections share breakdown by payment method",
    )
    if not pay_df.empty:
        st.dataframe(
            pay_df,
            hide_index=True,
            alt="Payment receipt count, amount, and share percentage by method",
            column_config={
                "method": "Method",
                "payment_count": st.column_config.NumberColumn("Receipts", format="%d"),
                "total_amount": st.column_config.NumberColumn("Amount (EGP)", format="%.2f"),
                "share_pct": st.column_config.NumberColumn("Share %", format="%.1f%%"),
            },
        )

rep_df = summary.sales_rep_ranking_df()
render_section_header(
    "Sales Representative Leaderboard",
    ar_title="ترتيب مناديب المبيعات",
    subtitle="Ranked by net sales using non-PII `Rep #<id>` identifiers.",
)
render_plotly_chart(
    build_exec_rep_figure(summary),
    key="exec_rep_chart",
    alt="Top sales representatives ranked by net sales",
)
if not rep_df.empty:
    rep_cols = [
        "rank",
        "sales_person_name",
        "branch_name",
        "order_count",
        "net_sales",
        "aov",
        "total_collected",
        "collection_rate_pct",
    ]
    if summary.targets_available:
        rep_cols.extend(["target_amount", "target_attainment_pct"])
    st.dataframe(
        rep_df[rep_cols],
        hide_index=True,
        alt="Sales representative ranking table with orders, net sales, and collection rates",
        column_config={
            "rank": st.column_config.NumberColumn("Rank", format="%d"),
            "sales_person_name": "Representative",
            "branch_name": "Branch",
            "order_count": st.column_config.NumberColumn("Orders", format="%d"),
            "net_sales": st.column_config.NumberColumn("Net Sales (EGP)", format="%.2f"),
            "aov": st.column_config.NumberColumn("AOV (EGP)", format="%.2f"),
            "total_collected": st.column_config.NumberColumn("Collected (EGP)", format="%.2f"),
            "collection_rate_pct": st.column_config.NumberColumn("Collection %", format="%.1f%%"),
            "target_amount": st.column_config.NumberColumn("Target (EGP)", format="%.2f"),
            "target_attainment_pct": st.column_config.NumberColumn("Attainment %", format="%.1f%%"),
        },
    )

render_section_header("Export Executive Report", ar_title="تصدير التقرير التنفيذي")
kpi_export_df = pd.DataFrame([summary.kpis.model_dump()])
trend_export_df = (
    summary.weekly_trend_df() if granularity == "Weekly" else summary.daily_trend_df()
)
render_export_buttons(
    branch_df if not branch_df.empty else kpi_export_df,
    filename_prefix="executive_command_report",
    primary_sheet_name="Branches",
    excel_sheets={
        "Executive KPIs": kpi_export_df,
        "Branches": branch_df,
        "Sales Reps": rep_df,
        f"{granularity} Trend": trend_export_df,
        "Payment Methods": pay_df,
    },
    metadata={
        "date_from": flt.date_from,
        "date_to": flt.date_to,
        "branch_ids": flt.branch_ids,
        "sales_person_ids": flt.sales_person_ids,
        "include_cancelled": flt.include_cancelled,
    },
    key_prefix="exec_export",
)
