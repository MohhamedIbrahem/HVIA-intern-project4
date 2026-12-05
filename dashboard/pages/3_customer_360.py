# ruff: noqa: N999
# dashboard/pages/3_customer_360.py
"""
P5-T04: App 03 — Customer 360 & Retention Dashboard.

Wired strictly read-only to `analytics/rfm.py` and `analytics/retention.py`
(`@st.cache_data(ttl=300)`), rendering RFM segment distributions, non-PII
Recency vs Monetary scatter (`Customer #<id>`), Monthly/Weekly cohort retention
heatmaps, Next Best Action recommendations, and sanitized CSV/Excel exports.
"""

from __future__ import annotations

import pandas as pd
import streamlit as st

from analytics.retention import RetentionAnalysisReport
from analytics.rfm import RFM_SEGMENT_ORDER, RFMAnalysisReport
from dashboard.components.arabic import bilingual_label, format_count, format_egp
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
    fetch_customer_retention,
    fetch_customer_rfm,
    fetch_filter_metadata,
    log_and_format_error,
)
from dashboard.components.exports import render_export_buttons
from dashboard.components.filters import render_sidebar_filters, reset_filter_state
from dashboard.components.page_helpers import (
    build_cohort_retention_heatmap,
    build_customer_kpi_cards,
    build_nba_bar_figure,
    build_rfm_scatter_figure,
    build_rfm_treemap_figure,
)

_KEY_N_CLUSTERS = "cust360_n_clusters"
_KEY_INCLUDE_ARCHIVED = "cust360_include_archived"
_KEY_SEGMENTS = "cust360_segments"
_KEY_COHORT_GRAN = "cust360_cohort_granularity"

inject_dashboard_css()

render_section_header(
    "Customer 360 & Retention",
    ar_title="تحليل العملاء والاحتفاظ",
    subtitle="RFM behavioral scoring, KMeans clustering, cohort retention curves, and Next Best Actions (zero PII).",
    badge_text="analytics schema · zero PII",
    badge_color="blue",
    icon=":material/group:",
    divider=True,
)

try:
    meta = fetch_filter_metadata()
except DB_HANDLED_ERRORS as exc:
    render_status_badge("Database Unavailable", "error")
    st.error(
        log_and_format_error("dashboard.customer_360.metadata", exc),
        title="Unable to load filter options",
    )
    st.stop()


def _reset_customer_filters() -> None:
    reset_filter_state(meta.get("min_date"), meta.get("max_date"))
    st.session_state[_KEY_N_CLUSTERS] = 4
    st.session_state[_KEY_INCLUDE_ARCHIVED] = False
    st.session_state[_KEY_SEGMENTS] = []
    st.session_state[_KEY_COHORT_GRAN] = "Monthly"


flt = render_sidebar_filters(
    min_date=meta.get("min_date"),
    max_date=meta.get("max_date"),
    branches=meta.get("branches", ()),
    show_sales_reps=False,
    show_methods=False,
    show_include_cancelled=True,
    key_prefix="cust360",
    on_reset=_reset_customer_filters,
)

with st.sidebar:
    st.subheader(bilingual_label("Customer Modeling", "إعدادات التجزئة"), divider=True)
    n_clusters = st.slider(
        bilingual_label("KMeans Clusters (k)", "عدد مجموعات التجزئة"),
        min_value=2,
        max_value=8,
        value=4,
        step=1,
        key=_KEY_N_CLUSTERS,
    )
    include_archived = st.toggle(
        bilingual_label("Include Archived Customers", "تضمين العملاء المؤرشفين"),
        value=False,
        key=_KEY_INCLUDE_ARCHIVED,
    )

try:
    raw_rfm = fetch_customer_rfm(
        date_from=flt.date_from,
        date_to=flt.date_to,
        branch_ids=flt.branch_ids,
        include_cancelled=flt.include_cancelled,
        include_archived=include_archived,
        n_clusters=int(n_clusters),
    )
    raw_ret = fetch_customer_retention(
        date_from=flt.date_from,
        date_to=flt.date_to,
        branch_ids=flt.branch_ids,
        include_cancelled=flt.include_cancelled,
        include_archived=include_archived,
    )
    rfm_report = RFMAnalysisReport.model_validate(raw_rfm)
    ret_report = RetentionAnalysisReport.model_validate(raw_ret)
except DB_HANDLED_ERRORS as exc:
    render_status_badge("Query Failed", "error")
    st.error(
        log_and_format_error("dashboard.customer_360.analytics", exc),
        title="Customer RFM & retention calculation failed",
    )
    st.stop()

status_c1, status_c2 = st.columns([3, 1], vertical_alignment="center")
with status_c1:
    st.caption(
        bilingual_label(
            f"As-Of Date: {rfm_report.as_of_date or 'N/A'} · Excluded (no valid orders): {rfm_report.excluded_no_orders_count} · Schema: {rfm_report.analytics_schema}",
            "نطاق تحليل العملاء",
        )
    )
with status_c2:
    if rfm_report.kmeans_k is not None:
        render_status_badge(f"KMeans k={rfm_report.kmeans_k}", "ok")
    else:
        render_status_badge("Rule-Based RFM", "unknown")

render_kpi_row(build_customer_kpi_cards(rfm_report, ret_report), columns=4)

if rfm_report.scored_customer_count == 0:
    render_empty_state(
        "No scored customer purchases match the active date, branch, or archive filters.",
        title="No matching customer records",
        ar_message="لا توجد مشتريات عملاء مطابقة للفلاتر المحددة.",
    )

selected_segments = st.pills(
    bilingual_label("Filter RFM Segments", "تصفية الشرائح"),
    options=list(RFM_SEGMENT_ORDER),
    selection_mode="multi",
    key=_KEY_SEGMENTS,
)

rfm_df = rfm_report.customers_df()
ret_df = ret_report.customer_retention_df()
seg_df = rfm_report.segment_summary_df()
cluster_df = rfm_report.cluster_summary_df()

if selected_segments and not rfm_df.empty:
    filtered_rfm_df = rfm_df[rfm_df["segment"].isin(selected_segments)].copy()
else:
    filtered_rfm_df = rfm_df.copy()

if selected_segments and not ret_df.empty:
    filtered_ret_df = ret_df[ret_df["rfm_segment"].isin(selected_segments)].copy()
else:
    filtered_ret_df = ret_df.copy()

col_left, col_right = st.columns(2, gap="medium")
with col_left, st.container(border=True):
    render_section_header("RFM Segment Distribution", ar_title="توزيع شرائح RFM")
    render_plotly_chart(
        build_rfm_treemap_figure(rfm_report),
        key="cust360_treemap",
        alt="Treemap of customer counts and spend share by RFM segment",
    )

with col_right, st.container(border=True):
    render_section_header("Recency vs Spend Scatter", ar_title="الحداثة مقابل الإنفاق")
    render_plotly_chart(
        build_rfm_scatter_figure(filtered_rfm_df),
        key="cust360_scatter",
        alt="Scatter plot of customer recency days versus total monetary spend by RFM segment",
    )

render_section_header(
    "Cohort Retention Matrix",
    ar_title="مصفوفة الاحتفاظ بالعملاء",
    subtitle="Percentage of each acquisition cohort returning in subsequent periods.",
)
cohort_sel = st.segmented_control(
    "Cohort Granularity",
    options=["Monthly", "Weekly"],
    default="Monthly",
    key=_KEY_COHORT_GRAN,
    label_visibility="collapsed",
)
cohort_gran = "weekly" if cohort_sel == "Weekly" else "monthly"
render_plotly_chart(
    build_cohort_retention_heatmap(ret_report, granularity=cohort_gran),
    key="cust360_cohort_heatmap",
    alt=f"{cohort_gran.title()} customer acquisition cohort retention heatmap",
)

nba_col, drill_col = st.columns([3, 2], gap="medium")
with nba_col, st.container(border=True):
    render_section_header("Next Best Action Queue", ar_title="الإجراءات المقترحة للعملاء")
    render_plotly_chart(
        build_nba_bar_figure(ret_report),
        key="cust360_nba_chart",
        alt="Customer count breakdown by recommended Next Best Action",
    )

with drill_col, st.container(border=True):
    render_section_header(
        "Customer Drill-Down",
        ar_title="تفاصيل عميل (بدون بيانات شخصية)",
        subtitle="Pseudonymous non-PII `Customer #<id>` behavioral profile.",
    )
    if filtered_ret_df.empty:
        render_empty_state(
            "Select a filter scope with scored customers to inspect individual non-PII metrics.",
            title="No customer selected",
        )
    else:
        customer_options = filtered_ret_df["customer_label"].astype(str).tolist()
        selected_label = st.selectbox(
            bilingual_label("Select Customer", "اختر العميل"),
            options=customer_options,
            key="cust360_drill_select",
        )
        ret_row = filtered_ret_df[filtered_ret_df["customer_label"] == selected_label].iloc[0]
        rfm_match = (
            filtered_rfm_df[filtered_rfm_df["customer_label"] == selected_label]
            if not filtered_rfm_df.empty
            else pd.DataFrame()
        )
        rfm_code_val = str(rfm_match.iloc[0]["rfm_code"]) if not rfm_match.empty else "—"
        m1, m2 = st.columns(2)
        with m1:
            st.metric("Segment", str(ret_row["rfm_segment"]), delta=f"RFM {rfm_code_val}", delta_color="off", border=True)
            st.metric("Valid Orders", format_count(ret_row["valid_order_count"]), border=True)
        with m2:
            st.metric("Total Spend", format_egp(ret_row["total_spend"]), border=True)
            st.metric("Recency", f"{int(ret_row['recency_days'])} d", border=True)
        st.info(
            f"**{ret_row['next_best_action']}**\n\n{ret_row['action_reason']}",
            title=f"Next Best Action · {selected_label}",
            icon=":material/recommend:",
        )

render_section_header(
    "Customer Segmentation & Action Table",
    ar_title="جدول تصنيف العملاء والتوصيات",
)
if not filtered_ret_df.empty:
    display_cols = [
        "customer_label",
        "rfm_segment",
        "valid_order_count",
        "recency_days",
        "total_spend",
        "inter_purchase_days",
        "next_best_action",
        "action_reason",
    ]
    st.dataframe(
        filtered_ret_df[[c for c in display_cols if c in filtered_ret_df.columns]],
        hide_index=True,
        alt="Non-PII customer RFM segmentation and Next Best Action table",
        column_config={
            "customer_label": "Customer ID",
            "rfm_segment": "Segment",
            "valid_order_count": st.column_config.NumberColumn("Orders", format="%d"),
            "recency_days": st.column_config.NumberColumn("Recency (d)", format="%d"),
            "total_spend": st.column_config.NumberColumn("Spend (EGP)", format="%.2f"),
            "inter_purchase_days": st.column_config.NumberColumn("Avg Cadence (d)", format="%.1f"),
            "next_best_action": "Next Best Action",
            "action_reason": "Action Rationale",
        },
    )
else:
    render_empty_state("No customer rows match the active segment selection.", title="Empty customer table")

render_section_header("Exports", ar_title="تصدير البيانات")
render_export_buttons(
    filtered_ret_df,
    filename_prefix="hvia_customer_360_retention",
    excel_sheets={
        "Customer_Retention": filtered_ret_df,
        "Customer_RFM": filtered_rfm_df,
        "Segment_Summary": seg_df,
        "KMeans_Clusters": cluster_df,
        "Monthly_Cohorts": ret_report.monthly_cohort_retention_df().reset_index(),
        "Weekly_Cohorts": ret_report.weekly_cohort_retention_df().reset_index(),
        "NBA_Summary": ret_report.next_best_action_summary_df(),
    },
    metadata={
        "report": "Customer 360 & Retention",
        "date_from": str(flt.date_from or "All"),
        "date_to": str(flt.date_to or "All"),
        "scored_customers": rfm_report.scored_customer_count,
        "repeat_rate_pct": str(ret_report.repeat_purchase_rate_pct),
    },
    key_prefix="cust360_export",
    primary_sheet_name="Customer_Retention",
)
