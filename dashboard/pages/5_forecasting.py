# ruff: noqa: N999
# dashboard/pages/5_forecasting.py
"""
P5-T06: App 05 — Time-Series Forecasting & Anomaly Detection Engine.

Wired strictly read-only to `analytics/forecasting.py` and `analytics/anomaly.py`
(`@st.cache_data(ttl=300)`), featuring interactive 7-14 day horizons, metric selection,
historical + 95% PI fan charts with anomaly overlays, Trend/Seasonal/Residual
decomposition tabs, walk-forward CV benchmarks, `< 90 days` statistical confidence
warnings, non-PII `Invoice #<id>` entity alerts, and sanitized CSV/Excel exports.
"""

from __future__ import annotations

from typing import Literal, cast

import streamlit as st

from analytics.anomaly import AnomalyReport
from analytics.forecasting import ForecastMetric, ForecastReport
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
    fetch_anomaly_report,
    fetch_filter_metadata,
    fetch_forecast_report,
    log_and_format_error,
)
from dashboard.components.exports import render_export_buttons
from dashboard.components.filters import render_sidebar_filters, reset_filter_state
from dashboard.components.page_helpers import (
    build_anomaly_timeline_figure,
    build_decomposition_figure,
    build_forecast_fan_figure,
    build_forecast_kpi_cards,
    prepare_alerts_export_df,
)

_METRIC_LABELS: dict[ForecastMetric, str] = {
    "net_sales": "Net Sales (EGP)",
    "invoiced_total": "Invoiced Total (EGP)",
    "order_count": "Valid Order Count",
}
_KEY_METRIC = "fc_metric_choice"
_KEY_HORIZON = "fc_horizon_days"
_KEY_Z_THRESH = "fc_z_threshold"
_KEY_DECOMP_TAB = "fc_decomp_component"

inject_dashboard_css()

render_section_header(
    "Forecasting & Anomaly Engine",
    ar_title="التنبؤ واكتشاف الشذوذ",
    subtitle="Walk-forward model benchmarking, 7–14 day forecasts with 95% prediction intervals, and explainable anomaly detection.",
    badge_text="analytics schema · read-only",
    badge_color="blue",
    icon=":material/monitoring:",
    divider=True,
)

try:
    meta = fetch_filter_metadata()
except DB_HANDLED_ERRORS as exc:
    render_status_badge("Database Unavailable", "error")
    st.error(
        log_and_format_error("dashboard.forecasting.metadata", exc),
        title="Unable to load filter options",
    )
    st.stop()


def _reset_forecast_filters() -> None:
    reset_filter_state(meta.get("min_date"), meta.get("max_date"))
    st.session_state[_KEY_METRIC] = "net_sales"
    st.session_state[_KEY_HORIZON] = 7
    st.session_state[_KEY_Z_THRESH] = 3.0
    st.session_state[_KEY_DECOMP_TAB] = "Trend"


flt = render_sidebar_filters(
    min_date=meta.get("min_date"),
    max_date=meta.get("max_date"),
    branches=meta.get("branches", ()),
    show_sales_reps=False,
    show_methods=False,
    show_include_cancelled=True,
    key_prefix="forecast",
    on_reset=_reset_forecast_filters,
)

with st.sidebar:
    st.subheader(bilingual_label("Forecast & Detector Settings", "إعدادات التنبؤ والشذوذ"), divider=True)
    selected_metric_raw = st.selectbox(
        bilingual_label("Target Metric", "المؤشر المستهدف"),
        options=list(_METRIC_LABELS),
        format_func=lambda m: _METRIC_LABELS[cast(ForecastMetric, m)],
        index=0,
        key=_KEY_METRIC,
    )
    selected_metric = cast(ForecastMetric, selected_metric_raw)
    horizon_days = st.slider(
        bilingual_label("Forecast Horizon (Days)", "أفق التنبؤ (أيام)"),
        min_value=7,
        max_value=14,
        value=7,
        step=1,
        key=_KEY_HORIZON,
    )
    z_threshold = st.slider(
        bilingual_label("Anomaly Z-Score Threshold", "حد حساسية الشذوذ"),
        min_value=2.0,
        max_value=5.0,
        value=3.0,
        step=0.25,
        key=_KEY_Z_THRESH,
    )

try:
    raw_fc = fetch_forecast_report(
        date_from=flt.date_from,
        date_to=flt.date_to,
        branch_ids=flt.branch_ids,
        metric=selected_metric,
        horizon_days=int(horizon_days),
        include_cancelled=flt.include_cancelled,
    )
    raw_anom = fetch_anomaly_report(
        date_from=flt.date_from,
        date_to=flt.date_to,
        branch_ids=flt.branch_ids,
        metric=selected_metric,
        z_threshold=float(z_threshold),
        include_cancelled=flt.include_cancelled,
    )
    forecast_report = ForecastReport.model_validate(raw_fc)
    anomaly_report = AnomalyReport.model_validate(raw_anom)
except DB_HANDLED_ERRORS as exc:
    render_status_badge("Query Failed", "error")
    st.error(
        log_and_format_error("dashboard.forecasting.engine", exc),
        title="Forecasting and anomaly execution failed",
    )
    st.stop()

disclaimer_text = forecast_report.trust_disclaimer.strip() or (
    f"History covers {forecast_report.history_days} days (< 90 days): seasonal confidence and "
    "95% prediction intervals carry elevated statistical uncertainty."
)
if forecast_report.history_days < 90 or forecast_report.trust_level == "low":
    st.warning(
        f"{disclaimer_text} (History window: {forecast_report.history_days} days · "
        f"Trust level: {forecast_report.trust_level.upper()})",
        title="Forecast Limitations & < 90-Day Statistical Trust Disclaimer",
        icon=":material/warning:",
    )
else:
    st.info(
        f"{disclaimer_text} (History window: {forecast_report.history_days} days · "
        f"Trust level: {forecast_report.trust_level.upper()})",
        title="Forecast Statistical Confidence Status",
        icon=":material/verified:",
    )

render_kpi_row(build_forecast_kpi_cards(forecast_report, anomaly_report), columns=4)

if forecast_report.history_days == 0 and not forecast_report.forecast:
    render_empty_state(
        "No daily series records found in the active date and branch window.",
        title="Insufficient time-series history",
        ar_message="لا توجد بيانات تاريخية كافية للتنبؤ في النطاق المحدد.",
    )

render_section_header(
    "Historical Trajectory, Forecast & 95% Prediction Interval",
    ar_title="المسار التاريخي والتنبؤ ونطاق الثقة ٩٥٪",
    subtitle="Combines daily actuals, out-of-sample forecast band, and statistical/ML anomaly markers.",
)
render_plotly_chart(
    build_forecast_fan_figure(forecast_report, anomaly_report),
    key="fc_fan_chart",
    alt="Time-series chart showing observed actuals, forecast line, 95% prediction interval ribbon, and anomaly markers",
)

render_section_header(
    "Additive Time-Series Decomposition",
    ar_title="تفكيك السلسلة الزمنية",
    subtitle="Inspect trend, weekly seasonality, and unexplained residual noise.",
)
decomp_choice = st.segmented_control(
    "Decomposition Component",
    options=["Trend", "Seasonal", "Residual"],
    default="Trend",
    key=_KEY_DECOMP_TAB,
    label_visibility="collapsed",
)
comp_key = cast(
    Literal["trend", "seasonal", "residual"],
    (decomp_choice or "Trend").lower(),
)
render_plotly_chart(
    build_decomposition_figure(forecast_report, component=comp_key),
    key="fc_decomp_chart",
    alt=f"{comp_key.title()} component of daily time-series decomposition",
)

col_bt, col_fc = st.columns(2, gap="medium")
backtest_df = forecast_report.backtest_summary_df()
fc_df = forecast_report.forecast_df()

with col_bt, st.container(border=True):
    render_section_header(
        "Walk-Forward Validation Comparison",
        ar_title="مقارنة نماذج التحقق المتقدم",
        subtitle="Strict non-overlapping expanding-window CV (`max(train) < min(test)`).",
    )
    if not backtest_df.empty:
        st.dataframe(
            backtest_df,
            hide_index=True,
            alt="Candidate model walk-forward backtest error comparison",
            column_config={
                "model_name": "Model",
                "folds_evaluated": st.column_config.NumberColumn("Folds", format="%d"),
                "mae": st.column_config.NumberColumn("MAE", format="%.2f"),
                "rmse": st.column_config.NumberColumn("RMSE", format="%.2f"),
                "smape": st.column_config.NumberColumn("sMAPE (%)", format="%.2f"),
                "pi_coverage_95": st.column_config.NumberColumn("95% PI Cov", format="%.2f"),
            },
        )
    else:
        render_empty_state(
            "Insufficient history folds for walk-forward comparison; seasonal-naive baseline active.",
            title="Walk-forward CV skipped",
        )

with col_fc, st.container(border=True):
    render_section_header(
        f"{len(forecast_report.forecast)}-Day Forecast Table",
        ar_title="جدول التنبؤ اليومي",
    )
    if not fc_df.empty:
        st.dataframe(
            fc_df,
            hide_index=True,
            alt="Daily forecast values with lower and upper 95% prediction bounds",
            column_config={
                "forecast_date": "Forecast Date",
                "yhat": st.column_config.NumberColumn("Forecast (yhat)", format="%.2f"),
                "lower_95": st.column_config.NumberColumn("Lower 95%", format="%.2f"),
                "upper_95": st.column_config.NumberColumn("Upper 95%", format="%.2f"),
            },
        )
    else:
        render_empty_state("No forecast points generated.", title="Empty forecast table")

render_section_header(
    "Explainable Anomaly Detection",
    ar_title="تنبيهات الشذوذ المفسرة",
    subtitle="Rolling MAD/IQR + Decomposition Residuals + IsolationForest ensemble plus non-PII Invoice alerts.",
)
if anomaly_report.ml_note:
    st.caption(f"Detector Status: {anomaly_report.ml_note} · Series length: {anomaly_report.series_length} days")

render_plotly_chart(
    build_anomaly_timeline_figure(anomaly_report),
    key="fc_anomaly_timeline",
    alt="Daily anomaly Z-score timeline colored by alert severity",
)

alerts_df = anomaly_report.alerts_df()
entity_df = anomaly_report.entity_alerts_df()

col_ts_alerts, col_ent_alerts = st.columns(2, gap="medium")
with col_ts_alerts, st.container(border=True):
    render_section_header("Daily Series Alerts", ar_title="التنبيهات اليومية")
    if not alerts_df.empty:
        ts_cols = [
            "alert_date",
            "severity",
            "direction",
            "observed",
            "expected_range",
            "detector_agreement",
            "explanation",
        ]
        st.dataframe(
            alerts_df[[c for c in ts_cols if c in alerts_df.columns]],
            hide_index=True,
            alt="Daily time-series anomaly alerts with expected range and explanation",
        )
    else:
        render_empty_state("Zero daily anomalies triggered under current threshold.", title="No daily alerts")

with col_ent_alerts, st.container(border=True):
    render_section_header("Invoice Outlier Alerts (Zero PII)", ar_title="تنبيهات الفواتير الشاذة")
    if not entity_df.empty:
        ent_cols = [
            "entity_label",
            "metric",
            "severity",
            "observed",
            "expected_range",
            "explanation",
        ]
        st.dataframe(
            entity_df[[c for c in ent_cols if c in entity_df.columns]],
            hide_index=True,
            alt="Non-PII invoice outlier alerts table",
        )
    else:
        render_empty_state("Zero invoice-level statistical outliers detected.", title="No invoice alerts")

render_section_header("Exports", ar_title="تصدير البيانات")
render_export_buttons(
    fc_df,
    filename_prefix="hvia_forecast_anomalies",
    excel_sheets={
        "Forecast": fc_df,
        "Backtest_Summary": backtest_df,
        "Walk_Forward_Folds": forecast_report.walk_forward_folds_df(),
        "Decomposition": forecast_report.decomposition_df(),
        "Daily_Anomalies": prepare_alerts_export_df(alerts_df),
        "Invoice_Anomalies": entity_df,
    },
    metadata={
        "report": "Forecasting & Anomaly Engine",
        "metric": selected_metric,
        "horizon_days": horizon_days,
        "selected_model": forecast_report.selected_model,
        "trust_level": forecast_report.trust_level,
        "history_days": forecast_report.history_days,
    },
    key_prefix="fc_export",
    primary_sheet_name="Forecast",
)
