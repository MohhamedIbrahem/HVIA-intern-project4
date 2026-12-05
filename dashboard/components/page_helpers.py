# dashboard/components/page_helpers.py
"""
P5-T02..P5-T06: Pure chart, KPI card, and table helpers for BI dashboard pages.

Separating presentation transformations from top-level Streamlit page scripts keeps
page files concise and enables deterministic unit verification alongside `AppTest`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Literal

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go

from analytics.anomaly import AnomalyReport
from analytics.forecasting import ForecastReport
from analytics.kpis import ExecutiveDashboardSummary
from analytics.pricing import (
    MARGIN_BAND_HIGH,
    MARGIN_BAND_INVALID,
    MARGIN_BAND_LOW,
    MARGIN_BAND_NORMAL,
    PriceScenarioReport,
    PricingAnalysisReport,
)
from analytics.retention import RetentionAnalysisReport
from analytics.rfm import RFM_SEGMENT_ORDER, RFMAnalysisReport
from analytics.treasury import AccountingSummary, TreasuryReconciliationReport
from dashboard.components.arabic import format_delta, format_egp
from dashboard.components.cards import KPICardSpec
from dashboard.components.charts import (
    BI_COLOR_PALETTE,
    BI_COLORS,
    apply_bi_layout,
    build_bar_chart,
    build_heatmap_chart,
    build_line_chart,
    build_pie_chart,
    build_waterfall_chart,
    make_empty_figure,
)

BAND_DISPLAY_LABELS: dict[str, str] = {
    MARGIN_BAND_HIGH: MARGIN_BAND_HIGH,
    MARGIN_BAND_NORMAL: MARGIN_BAND_NORMAL,
    MARGIN_BAND_LOW: MARGIN_BAND_LOW,
    MARGIN_BAND_INVALID: MARGIN_BAND_INVALID,
}

BAND_COLORS: dict[str, str] = {
    MARGIN_BAND_HIGH: BI_COLORS["success"],
    MARGIN_BAND_NORMAL: BI_COLORS["primary"],
    MARGIN_BAND_LOW: BI_COLORS["warning"],
    MARGIN_BAND_INVALID: BI_COLORS["danger"],
}


# ---------------------------------------------------------------------------
# App 01 — Executive Command Center Helpers (P5-T02)
# ---------------------------------------------------------------------------
def build_exec_kpi_cards(summary: ExecutiveDashboardSummary) -> list[KPICardSpec]:
    """Build the 6 executive KPI cards matching `ExecutiveKPIs` metrics."""
    k = summary.kpis
    rev_spark = [float(p.net_sales) for p in summary.daily_trend]
    ord_spark = [float(p.order_count) for p in summary.daily_trend]

    return [
        KPICardSpec(
            label="Net Sales",
            ar_label="صافي المبيعات",
            value=k.net_sales,
            format_kind="egp",
            chart_data=rev_spark if len(rev_spark) >= 2 else None,
            chart_type="area",
            help_text="Invoiced total minus refunds for valid orders in the active scope.",
        ),
        KPICardSpec(
            label="Total Invoiced",
            ar_label="إجمالي الفواتير",
            value=k.invoiced_total,
            format_kind="egp",
            delta=f"Discounts: {format_egp(k.discount_total, compact=True)}",
            delta_color="off",
            help_text="Gross sales minus invoice discounts plus shipping charges.",
        ),
        KPICardSpec(
            label="Total Orders",
            ar_label="إجمالي الطلبات",
            value=k.order_count,
            format_kind="count",
            delta=f"{k.active_customers:,} active customers",
            delta_color="off",
            chart_data=ord_spark if len(ord_spark) >= 2 else None,
            chart_type="bar",
        ),
        KPICardSpec(
            label="Average Order Value",
            ar_label="متوسط قيمة الطلب",
            value=k.aov,
            format_kind="egp",
            help_text="Invoiced total divided by valid order count.",
        ),
        KPICardSpec(
            label="Collection Rate",
            ar_label="نسبة التحصيل",
            value=k.collection_rate_pct,
            format_kind="pct",
            decimals=1,
            delta=f"Collected: {format_egp(k.total_collected, compact=True)}",
            delta_color="off",
            help_text="Paid amount / invoiced total across scoped invoices.",
        ),
        KPICardSpec(
            label="Refund Rate",
            ar_label="نسبة المرتجعات",
            value=k.refund_rate_pct,
            format_kind="pct",
            decimals=1,
            delta=f"{k.refunds_count} refunds · {format_egp(k.refunds_amount, compact=True)}",
            delta_color="off",
            help_text="Refunds total as % of invoiced revenue.",
        ),
    ]


def build_exec_trend_figure(
    summary: ExecutiveDashboardSummary,
    granularity: Literal["Daily", "Weekly"] = "Daily",
) -> go.Figure:
    """Build Daily or Weekly revenue & collections trend figure."""
    df = summary.weekly_trend_df() if granularity == "Weekly" else summary.daily_trend_df()
    if df.empty:
        return make_empty_figure(
            title=f"{granularity} Sales & Collections Trend · اتجاه المبيعات",
            message="No trend observations in selected filter window · لا توجد حركات",
        )
    plot_df = df.copy()
    for col in ("net_sales", "total_collected", "refunds_amount"):
        plot_df[col] = pd.to_numeric(plot_df[col], errors="coerce").fillna(0.0)
    return build_line_chart(
        plot_df,
        x="period_label",
        y=["net_sales", "total_collected", "refunds_amount"],
        title=f"{granularity} Revenue vs Collections · الإيرادات والتحصيل",
        x_title="Period",
        y_title="Amount (EGP)",
        markers=len(plot_df) <= 45,
    )


def build_exec_branch_figure(summary: ExecutiveDashboardSummary) -> go.Figure:
    """Build branch revenue comparison bar chart."""
    df = summary.branch_breakdown_df()
    if df.empty:
        return make_empty_figure(
            title="Revenue by Branch · المبيعات حسب الفرع",
            message="No branch activity in selected window · لا توجد بيانات فروع",
        )
    plot_df = df.copy()
    plot_df["net_sales"] = pd.to_numeric(plot_df["net_sales"], errors="coerce").fillna(0.0)
    return build_bar_chart(
        plot_df,
        x="branch_name",
        y="net_sales",
        title="Net Sales by Branch · صافي المبيعات حسب الفرع",
        x_title="Branch",
        y_title="Net Sales (EGP)",
    )


def build_exec_payment_figure(summary: ExecutiveDashboardSummary) -> go.Figure:
    """Build payment method mix donut chart."""
    df = pd.DataFrame([m.model_dump() for m in summary.payment_method_breakdown])
    if df.empty:
        return make_empty_figure(
            title="Collections by Method · التحصيل حسب طريقة الدفع",
            message="No payment receipts in selected window · لا توجد مدفوعات",
        )
    plot_df = df.copy()
    plot_df["total_amount"] = pd.to_numeric(plot_df["total_amount"], errors="coerce").fillna(0.0)
    return build_pie_chart(
        plot_df,
        names="method",
        values="total_amount",
        title="Collections by Payment Method · توزيع طرق التحصيل",
    )


def build_exec_rep_figure(
    summary: ExecutiveDashboardSummary,
    *,
    top_n: int = 12,
) -> go.Figure:
    """Build horizontal bar chart ranking top sales representatives by net sales."""
    df = summary.sales_rep_ranking_df()
    if df.empty:
        return make_empty_figure(
            title="Sales Rep Ranking · ترتيب مناديب المبيعات",
            message="No sales rep orders in selected window · لا توجد مبيعات للمناديب",
        )
    plot_df = df.head(top_n).copy()
    plot_df["net_sales"] = pd.to_numeric(plot_df["net_sales"], errors="coerce").fillna(0.0)
    plot_df = plot_df.sort_values("net_sales", ascending=True)
    return build_bar_chart(
        plot_df,
        x="net_sales",
        y="sales_person_name",
        orientation="h",
        title=f"Top {min(top_n, len(plot_df))} Sales Representatives · أفضل المناديب",
        x_title="Net Sales (EGP)",
        y_title="Sales Rep",
    )


# ---------------------------------------------------------------------------
# App 02 — Product Pricing & Profit Lab Helpers (P5-T03)
# ---------------------------------------------------------------------------
def build_pricing_kpi_cards(report: PricingAnalysisReport) -> list[KPICardSpec]:
    """Build top-level KPI cards summarizing catalog health, variances, and discounts."""
    disc = report.discount_impact
    return [
        KPICardSpec(
            label="Products Evaluated",
            ar_label="المنتجات المحللة",
            value=report.total_products_evaluated,
            format_kind="count",
            delta=f"{report.matched_invoice_item_count:,} matched invoice lines",
            delta_color="off",
        ),
        KPICardSpec(
            label="Catalog Altered SKUs",
            ar_label="أسعار كتالوج معدلة",
            value=report.altered_product_count,
            format_kind="count",
            help_text=(
                "Products whose catalog sale_price differs from historical invoice unit prices. "
                "Historical invoice prices remain unmodified."
            ),
        ),
        KPICardSpec(
            label="Zero / Invalid Price SKUs",
            ar_label="أسعار صفرية / غير صالحة",
            value=report.invalid_price_product_count,
            format_kind="count",
            help_text="Catalog entries with sale_price <= 0; safely excluded from division.",
        ),
        KPICardSpec(
            label="Effective Discount Rate",
            ar_label="معدل الخصم الفعلي",
            value=disc.effective_discount_pct,
            format_kind="pct",
            decimals=2,
            delta=f"Total: {format_egp(disc.total_discount_amount, compact=True)}",
            delta_color="off",
            help_text="Total invoice discounts divided by gross invoice subtotal.",
        ),
    ]


def build_band_comparison_figure(report: PricingAnalysisReport) -> go.Figure:
    """Build grouped bar chart comparing Catalog SKUs vs Historical Invoice Lines by margin band."""
    cat_df = report.catalog_bands_df()
    hist_df = report.historical_bands_df()
    rows: list[dict[str, object]] = []
    for source_label, frame in (
        ("Catalog SKUs", cat_df),
        ("Historical Invoice Lines", hist_df),
    ):
        if frame.empty:
            continue
        for r in frame.to_dict(orient="records"):
            band_key = str(r.get("margin_band") or "")
            rows.append(
                {
                    "Margin Band": BAND_DISPLAY_LABELS.get(band_key, band_key),
                    "Count": int(r.get("item_count") or 0),
                    "Basis": source_label,
                }
            )
    if not rows:
        return make_empty_figure(
            title="Margin Band Distribution · توزيع شرائح الهامش",
            message="No margin bands available for active filters · لا توجد بيانات",
        )
    df = pd.DataFrame(rows)
    return build_bar_chart(
        df,
        x="Margin Band",
        y="Count",
        color="Basis",
        barmode="group",
        title="Margin Band Distribution (Catalog SKUs vs Historical Lines) · شرائح الهامش",
        x_title="Margin Band",
        y_title="Count (SKUs / Invoice Lines)",
        text_auto=".0f",
    )


def build_pricing_scatter_figure(report: PricingAnalysisReport) -> go.Figure:
    """Build cost-vs-margin% scatter chart sized by units sold cleanly (zero-price safe)."""
    df = report.products_df()
    if df.empty:
        return make_empty_figure(
            title="Cost vs Margin % · التكلفة مقابل نسبة الهامش",
            message="No products match active filters · لا توجد منتجات مطابقة",
        )
    plot_df = df.copy()
    plot_df["cost_num"] = pd.to_numeric(plot_df["catalog_cost_price"], errors="coerce")
    # Convert margin ratio (0.60) into percentage points (60.0) for display against 20%/40% thresholds
    plot_df["margin_num"] = pd.to_numeric(plot_df["catalog_margin_pct"], errors="coerce") * 100.0
    plot_df["units_num"] = (
        pd.to_numeric(plot_df["historical_units_sold"], errors="coerce").fillna(0.0).clip(lower=0.0)
    )
    plot_df = plot_df.dropna(subset=["cost_num", "margin_num"]).copy()
    if plot_df.empty:
        return make_empty_figure(
            title="Cost vs Margin % · التكلفة مقابل نسبة الهامش",
            message="All filtered SKUs have zero/missing catalog sale prices.",
        )

    plot_df["marker_size"] = plot_df["units_num"].map(lambda u: max(8.0, min(42.0, 8.0 + u**0.5 * 3.0)))
    plot_df["band_label"] = plot_df["catalog_margin_band"].map(
        lambda b: BAND_DISPLAY_LABELS.get(str(b), str(b))
    )
    fig = px.scatter(
        plot_df,
        x="cost_num",
        y="margin_num",
        color="catalog_margin_band",
        size="marker_size",
        hover_name="name",
        hover_data={
            "sku": True,
            "category_name": True,
            "cost_num": ":.2f",
            "margin_num": ":.1f",
            "units_num": ":.1f",
            "marker_size": False,
        },
        color_discrete_map=BAND_COLORS,
    )
    fig.add_hline(y=40.0, line_dash="dot", line_color=BI_COLORS["success"], annotation_text="40% High")
    fig.add_hline(y=20.0, line_dash="dot", line_color=BI_COLORS["warning"], annotation_text="20% Normal")
    return apply_bi_layout(
        fig,
        title="Catalog Cost vs Margin % · التكلفة ونسبة الهامش",
        x_title="Catalog Cost Price (EGP)",
        y_title="Catalog Margin (%)",
    )


def build_discount_type_figure(report: PricingAnalysisReport) -> go.Figure:
    """Build invoice discount breakdown bar chart."""
    df = report.discount_types_df()
    if df.empty:
        return make_empty_figure(
            title="Discounts by Type · الخصومات حسب النوع",
            message="No invoice discount records in active window · لا توجد خصومات",
        )
    plot_df = df.copy()
    plot_df["total_discount_amount"] = pd.to_numeric(
        plot_df["total_discount_amount"], errors="coerce"
    ).fillna(0.0)
    return build_bar_chart(
        plot_df,
        x="discount_type",
        y="total_discount_amount",
        title="Discount Impact by Discount Type · أثر الخصومات حسب النوع",
        x_title="Discount Type",
        y_title="Total Discount (EGP)",
    )


def build_scenario_kpi_cards(scenario: PriceScenarioReport) -> list[KPICardSpec]:
    """Build 4 KPI comparison cards summarizing the active What-If pricing scenario."""
    rev_delta, rev_desc = format_delta(
        scenario.total_simulated_revenue,
        scenario.total_baseline_revenue,
        as_percent=False,
        currency=True,
        delta_description="vs baseline",
    )
    prof_delta, prof_desc = format_delta(
        scenario.total_simulated_profit,
        scenario.total_baseline_profit,
        as_percent=False,
        currency=True,
        delta_description="vs baseline",
    )
    return [
        KPICardSpec(
            label="Simulated Revenue",
            ar_label="الإيراد المتوقع",
            value=scenario.total_simulated_revenue,
            format_kind="egp",
            delta=rev_delta,
            delta_description=rev_desc,
        ),
        KPICardSpec(
            label="Simulated Profit",
            ar_label="الربح المتوقع",
            value=scenario.total_simulated_profit,
            format_kind="egp",
            delta=prof_delta,
            delta_description=prof_desc,
        ),
        KPICardSpec(
            label="Band Transitions",
            ar_label="تحولات الشريحة",
            value=scenario.band_changed_count,
            format_kind="count",
            delta=f"{scenario.product_count} SKUs modeled",
            delta_color="off",
        ),
        KPICardSpec(
            label="Baseline Profit",
            ar_label="ربح الأساس",
            value=scenario.total_baseline_profit,
            format_kind="egp",
        ),
    ]


def build_scenario_comparison_figure(scenario: PriceScenarioReport) -> go.Figure:
    """Build grouped Baseline vs Simulated Revenue and Profit comparison bar chart."""
    if scenario.product_count == 0:
        return make_empty_figure(
            title="What-If Baseline vs Simulated Impact · محاكاة الأسعار",
            message="No SKUs selected for scenario simulation · لا توجد منتجات للمحاكاة",
        )
    df = pd.DataFrame(
        [
            {"Metric": "Revenue · الإيرادات", "Scenario": "Baseline", "Amount": float(scenario.total_baseline_revenue)},
            {"Metric": "Revenue · الإيرادات", "Scenario": "Simulated", "Amount": float(scenario.total_simulated_revenue)},
            {"Metric": "Profit · الأرباح", "Scenario": "Baseline", "Amount": float(scenario.total_baseline_profit)},
            {"Metric": "Profit · الأرباح", "Scenario": "Simulated", "Amount": float(scenario.total_simulated_profit)},
        ]
    )
    fig = px.bar(
        df,
        x="Metric",
        y="Amount",
        color="Scenario",
        barmode="group",
        text_auto=".2s",
        color_discrete_sequence=[BI_COLOR_PALETTE[6], BI_COLOR_PALETTE[1]],
    )
    return apply_bi_layout(
        fig,
        title="Baseline vs Simulated Financial Impact · مقارنة السيناريو",
        x_title="Metric",
        y_title="Amount (EGP)",
        show_legend=True,
    )


# ---------------------------------------------------------------------------
# App 03 — Customer 360 & Retention Helpers (P5-T04)
# ---------------------------------------------------------------------------
_SEGMENT_COLORS: dict[str, str] = {
    "Champions": BI_COLORS["success"],
    "Loyal": BI_COLORS["primary"],
    "Potential Loyalist": BI_COLORS["violet"],
    "New Customers": BI_COLORS["info"],
    "At Risk": BI_COLORS["warning"],
    "Hibernating": BI_COLORS["danger"],
}


def build_customer_kpi_cards(
    rfm: RFMAnalysisReport,
    retention: RetentionAnalysisReport,
) -> list[KPICardSpec]:
    """Build KPI cards summarizing RFM coverage, repeat rate, cadence, and KMeans clusters."""
    cadence_val = (
        f"{retention.avg_inter_purchase_days:.1f} d"
        if retention.avg_inter_purchase_days is not None
        else "—"
    )
    cadence_delta = (
        f"Median {retention.median_inter_purchase_days:.1f} d"
        if retention.median_inter_purchase_days is not None
        else "Single-purchase cohort"
    )
    sil_delta = (
        f"Silhouette {rfm.silhouette_score:.2f}"
        if rfm.silhouette_score is not None
        else (rfm.kmeans_note[:40] if rfm.kmeans_note else "Rule-based")
    )
    return [
        KPICardSpec(
            label="Scored Customers",
            ar_label="العملاء المصنفون",
            value=rfm.scored_customer_count,
            format_kind="count",
            delta=f"{rfm.total_catalog_customers} catalog",
            delta_color="off",
        ),
        KPICardSpec(
            label="Repeat Purchase Rate",
            ar_label="معدل تكرار الشراء",
            value=retention.repeat_purchase_rate_pct,
            format_kind="pct",
            delta=f"{retention.repeat_customer_count} repeat",
            delta_color="normal",
        ),
        KPICardSpec(
            label="Avg Purchase Cadence",
            ar_label="متوسط دورة الشراء",
            value=cadence_val,
            format_kind="raw",
            delta=cadence_delta,
            delta_color="off",
        ),
        KPICardSpec(
            label="KMeans Clusters",
            ar_label="تجمعات العملاء",
            value=rfm.kmeans_k if rfm.kmeans_k is not None else "—",
            format_kind="count" if rfm.kmeans_k is not None else "raw",
            delta=sil_delta,
            delta_color="off",
        ),
    ]


def build_rfm_treemap_figure(rfm: RFMAnalysisReport) -> go.Figure:
    """Build an RFM segment treemap weighted by customer count and colored by revenue."""
    df = rfm.segment_summary_df()
    if df.empty or float(df["customer_count"].sum()) <= 0:
        return make_empty_figure(
            title="RFM Segment Share · توزيع شرائح العملاء",
            message="No scored customers in selected window · لا يوجد عملاء",
        )
    plot_df = df[df["customer_count"] > 0].copy()
    plot_df["total_monetary"] = pd.to_numeric(plot_df["total_monetary"], errors="coerce").fillna(0.0)
    fig = px.treemap(
        plot_df,
        path=["segment"],
        values="customer_count",
        color="segment",
        color_discrete_map=_SEGMENT_COLORS,
        hover_data={
            "share_pct": ":.1f",
            "revenue_share_pct": ":.1f",
            "total_monetary": ":,.2f",
            "avg_recency_days": ":.1f",
            "avg_frequency": ":.1f",
        },
    )
    fig.update_traces(textinfo="label+value+percent root")
    return apply_bi_layout(
        fig,
        title="RFM Segment Treemap · خريطة شرائح العملاء",
        height=400,
        show_legend=False,
    )


def build_rfm_scatter_figure(customers_df: pd.DataFrame) -> go.Figure:
    """Plot Recency vs Monetary scatter colored by RFM segment with non-PII IDs."""
    if customers_df is None or customers_df.empty:
        return make_empty_figure(
            title="Recency vs Monetary Distribution · حداثة وإنفاق العملاء",
            message="No customer RFM points to plot · لا توجد نقاط عملاء",
        )
    plot_df = customers_df.copy()
    plot_df["monetary"] = pd.to_numeric(plot_df["monetary"], errors="coerce").fillna(0.0)
    plot_df["frequency"] = pd.to_numeric(plot_df["frequency"], errors="coerce").fillna(1.0)
    plot_df["recency_days"] = pd.to_numeric(plot_df["recency_days"], errors="coerce").fillna(0.0)
    fig = px.scatter(
        plot_df,
        x="recency_days",
        y="monetary",
        size="frequency",
        color="segment",
        category_orders={"segment": list(RFM_SEGMENT_ORDER)},
        color_discrete_map=_SEGMENT_COLORS,
        hover_data=["customer_label", "rfm_code", "frequency", "kmeans_cluster"],
    )
    return apply_bi_layout(
        fig,
        title="Recency vs Monetary Spend · الحداثة مقابل الإنفاق",
        x_title="Recency (Days Since Last Purchase)",
        y_title="Total Spend (EGP)",
        height=400,
        show_legend=True,
    )


def build_cohort_retention_heatmap(
    retention: RetentionAnalysisReport,
    granularity: Literal["monthly", "weekly"] = "monthly",
) -> go.Figure:
    """Build monthly or weekly cohort retention percentage heatmap."""
    matrix_df = (
        retention.monthly_cohort_retention_df()
        if granularity == "monthly"
        else retention.weekly_cohort_retention_df()
    )
    label_ar = "الشهرية" if granularity == "monthly" else "الأسبوعية"
    title = f"{granularity.title()} Cohort Retention (%) · مصفوفة الاحتفاظ {label_ar}"
    if matrix_df.empty:
        return make_empty_figure(
            title=title,
            message="No acquisition cohorts available · لا توجد مجموعات احتفاظ",
        )

    period_cols = [c for c in matrix_df.columns if c.startswith("period_")]
    if not period_cols:
        return make_empty_figure(title=title)

    reset_df = matrix_df[period_cols].reset_index()
    melted = reset_df.melt(
        id_vars=["cohort_label"],
        value_vars=period_cols,
        var_name="period",
        value_name="retention_pct",
    ).dropna(subset=["retention_pct"])
    if melted.empty:
        return make_empty_figure(title=title)

    melted["period"] = melted["period"].str.replace("period_", "P", regex=False)
    return build_heatmap_chart(
        melted,
        x="period",
        y="cohort_label",
        z="retention_pct",
        title=title,
        x_title="Period Offset",
        y_title="Acquisition Cohort",
        zmin=0.0,
        zmax=100.0,
        text_fmt=".1f",
        height=420,
    )


def build_nba_bar_figure(retention: RetentionAnalysisReport) -> go.Figure:
    """Build horizontal bar chart of recommended Next Best Actions across customers."""
    df = retention.next_best_action_summary_df()
    return build_bar_chart(
        df,
        x="customer_count",
        y="next_best_action",
        title="Next Best Action Queue · الإجراء المقترح التالي",
        x_title="Customers",
        y_title="Recommended Action",
        orientation="h",
        height=340,
        empty_message="No customer actions generated · لا توجد توصيات",
    )


# ---------------------------------------------------------------------------
# App 04 — Treasury Reconciliation Helpers (P5-T05)
# ---------------------------------------------------------------------------
def build_treasury_kpi_cards(report: TreasuryReconciliationReport) -> list[KPICardSpec]:
    """Build 4 KPI cards matching `AccountingSummary` and reconciliation variance totals."""
    s = report.accounting_summary
    return [
        KPICardSpec(
            label="Net Cash Flow",
            ar_label="صافي التدفق النقدي",
            value=s.net_cash,
            format_kind="egp",
            delta=f"{s.movement_count} movements",
            delta_color="off",
        ),
        KPICardSpec(
            label="Total Inflows",
            ar_label="إجمالي التدفقات الداخلة",
            value=s.total_inflows,
            format_kind="egp",
            delta=f"Pay {format_egp(s.payments_total, compact=True)}",
            delta_color="off",
        ),
        KPICardSpec(
            label="Total Outflows",
            ar_label="إجمالي التدفقات الخارجة",
            value=s.total_outflows,
            format_kind="egp",
            delta=f"Partner Net {format_egp(s.partner_net_total, compact=True)}",
            delta_color="off",
        ),
        KPICardSpec(
            label="Discrepancies",
            ar_label="فروقات المطابقة",
            value=report.total_mismatch_count,
            format_kind="count",
            delta=f"Abs Var: {format_egp(report.total_abs_variance)}",
            delta_color="inverse" if report.total_mismatch_count > 0 else "off",
        ),
    ]


def build_treasury_waterfall_figure(summary: AccountingSummary) -> go.Figure:
    """Build accounting bridge waterfall matching `treasury.py` Net Cash equation."""
    if summary.movement_count == 0 and summary.net_cash == 0:
        return make_empty_figure(
            title="Cash Flow Bridge · جسر التدفقات النقدية",
            message="No treasury movements in selected window · لا توجد حركات خزينة",
        )
    labels = [
        "Treasury Additions",
        "Customer Payments",
        "Partner Net",
        "Customer Refunds",
        "Operating Expenses",
        "Supplier Payments",
        "Net Cash Flow",
    ]
    values = [
        float(summary.treasury_additions_total),
        float(summary.payments_total),
        float(summary.partner_net_total),
        -float(summary.refunds_total),
        -float(summary.expenses_total),
        -float(summary.supplier_payments_total),
        float(summary.net_cash),
    ]
    measures: list[Literal["relative", "total", "absolute"]] = [
        "relative",
        "relative",
        "relative",
        "relative",
        "relative",
        "relative",
        "total",
    ]
    return build_waterfall_chart(
        labels,
        values,
        measures,
        title="Net Cash Flow Waterfall · تحليل صافي الخزينة",
        y_title="EGP",
        height=400,
    )


def build_treasury_branch_figure(report: TreasuryReconciliationReport) -> go.Figure:
    """Build net cash contribution bar chart by branch."""
    df = report.branch_summary_df()
    if not df.empty:
        df = df.copy()
        df["net_cash"] = pd.to_numeric(df["net_cash"], errors="coerce").fillna(0.0)
    return build_bar_chart(
        df,
        x="branch_name",
        y="net_cash",
        title="Net Cash by Branch · صافي النقدية حسب الفرع",
        x_title="Branch",
        y_title="Net Cash (EGP)",
        height=380,
        empty_message="No branch cash breakdown · لا توجد حركات للفروع",
    )


def build_mismatch_breakdown_figure(report: TreasuryReconciliationReport) -> go.Figure:
    """Build bar chart of discrepancy counts excluding matched rows."""
    rows = [
        {"category": cat, "count": cnt}
        for cat, cnt in sorted(report.mismatch_counts.items(), key=lambda kv: (-kv[1], kv[0]))
        if cat != "matched" and cnt > 0
    ]
    if not rows:
        return make_empty_figure(
            title="Discrepancy Categories · تصنيف الفروقات",
            message="Zero discrepancies detected in scope · جميع الفواتير مطابقة",
        )
    fig = build_bar_chart(
        pd.DataFrame(rows),
        x="count",
        y="category",
        title="Reconciliation Discrepancies by Category · الفروقات حسب التصنيف",
        x_title="Count",
        y_title="Discrepancy Category",
        orientation="h",
        height=340,
    )
    fig.update_traces(marker_color=BI_COLORS["danger"])
    return fig


def filter_reconciliation_rows(
    df: pd.DataFrame | None,
    categories: Sequence[str] | None = None,
) -> pd.DataFrame:
    """Filter reconciliation records by selected mismatch category labels."""
    if df is None or df.empty:
        return pd.DataFrame(columns=list(df.columns) if df is not None else [])
    if not categories:
        return df.copy()
    allowed = {str(c).strip() for c in categories if str(c).strip()}
    if not allowed:
        return df.copy()
    return df[df["category"].astype(str).isin(allowed)].copy()


# ---------------------------------------------------------------------------
# App 05 — Forecasting & Anomaly Engine Helpers (P5-T06)
# ---------------------------------------------------------------------------
def build_forecast_kpi_cards(
    forecast_report: ForecastReport,
    anomaly_report: AnomalyReport,
) -> list[KPICardSpec]:
    """Build 4 KPI cards for model selection, history window, horizon total, and anomaly alerts."""
    horizon_sum = sum(p.yhat for p in forecast_report.forecast)
    is_count_metric = forecast_report.filters.metric == "order_count"
    total_alerts = len(anomaly_report.alerts) + len(anomaly_report.entity_alerts)
    return [
        KPICardSpec(
            label="Selected Forecast Model",
            ar_label="نموذج التنبؤ المختار",
            value=forecast_report.selected_model.replace("_", " ").title(),
            format_kind="raw",
            delta=f"Trust: {forecast_report.trust_level.upper()}",
            delta_color="normal" if forecast_report.trust_level == "high" else "off",
        ),
        KPICardSpec(
            label="History Window",
            ar_label="أيام السجل التاريخي",
            value=forecast_report.history_days,
            format_kind="count",
            delta="Baseline fallback" if forecast_report.fallback_used else "Walk-forward CV",
            delta_color="off",
        ),
        KPICardSpec(
            label=f"{len(forecast_report.forecast)}d Forecast Total",
            ar_label="إجمالي التنبؤ",
            value=round(horizon_sum) if is_count_metric else horizon_sum,
            format_kind="count" if is_count_metric else "egp",
            delta=forecast_report.filters.metric.replace("_", " "),
            delta_color="off",
        ),
        KPICardSpec(
            label="Anomaly Alerts",
            ar_label="تنبيهات الشذوذ",
            value=total_alerts,
            format_kind="count",
            delta=f"{len(anomaly_report.alerts)} daily · {len(anomaly_report.entity_alerts)} invoice",
            delta_color="inverse" if total_alerts > 0 else "off",
        ),
    ]


def build_forecast_fan_figure(
    forecast_report: ForecastReport,
    anomaly_report: AnomalyReport | None = None,
) -> go.Figure:
    """Build combined historical actuals, out-of-sample forecast + 95% PI band, and anomaly overlay."""
    decomp_df = forecast_report.decomposition_df()
    fc_df = forecast_report.forecast_df()
    if decomp_df.empty and fc_df.empty:
        return make_empty_figure(
            title="Historical & Forecast Trajectory · المسار التاريخي والتنبؤ",
            message="Insufficient daily series records · لا توجد بيانات يومية كافية",
        )

    fig = go.Figure()
    if not decomp_df.empty:
        fig.add_trace(
            go.Scatter(
                x=decomp_df["point_date"],
                y=decomp_df["observed"],
                mode="lines",
                name="Observed Actual",
                line={"color": BI_COLORS["primary"], "width": 2.2},
            )
        )

    if not fc_df.empty:
        fig.add_trace(
            go.Scatter(
                x=fc_df["forecast_date"],
                y=fc_df["upper_95"],
                mode="lines",
                line={"width": 0},
                showlegend=False,
                hoverinfo="skip",
                name="Upper 95% PI",
            )
        )
        fig.add_trace(
            go.Scatter(
                x=fc_df["forecast_date"],
                y=fc_df["lower_95"],
                mode="lines",
                line={"width": 0},
                fill="tonexty",
                fillcolor="rgba(79, 70, 229, 0.16)",
                name="95% Prediction Interval",
            )
        )
        fig.add_trace(
            go.Scatter(
                x=fc_df["forecast_date"],
                y=fc_df["yhat"],
                mode="lines+markers",
                name="Forecast (yhat)",
                line={"color": BI_COLORS["violet"], "width": 2.5, "dash": "dash"},
            )
        )

    if anomaly_report is not None and anomaly_report.alerts:
        alerts_df = anomaly_report.alerts_df()
        fig.add_trace(
            go.Scatter(
                x=alerts_df["alert_date"],
                y=alerts_df["observed"],
                mode="markers",
                name="Anomaly Alert",
                marker={
                    "color": BI_COLORS["danger"],
                    "size": 10,
                    "symbol": "diamond",
                    "line": {"color": "#FFFFFF", "width": 1.2},
                },
                text=alerts_df["explanation"],
                hovertemplate="%{x}<br>Observed: %{y:,.2f}<br>%{text}<extra></extra>",
            )
        )

    metric_label = forecast_report.filters.metric.replace("_", " ").title()
    return apply_bi_layout(
        fig,
        title=f"{metric_label}: History, Forecast & 95% PI · التنبؤ والانحرافات",
        x_title="Date",
        y_title=metric_label,
        height=430,
        show_legend=True,
    )


def build_decomposition_figure(
    forecast_report: ForecastReport,
    component: Literal["trend", "seasonal", "residual"] = "trend",
) -> go.Figure:
    """Build additive time-series decomposition chart for the selected component."""
    df = forecast_report.decomposition_df()
    titles = {
        "trend": "Additive Trend Component · الاتجاه العام",
        "seasonal": "Additive Weekly Seasonality · الموسمية الأسبوعية",
        "residual": "Decomposition Residuals · البواقي العشوائية",
    }
    return build_line_chart(
        df,
        x="point_date",
        y=[component],
        title=titles[component],
        x_title="Date",
        y_title=component.title(),
        height=340,
        empty_message="No decomposition points available · لا توجد نقاط تحليل",
    )


def build_anomaly_timeline_figure(anomaly_report: AnomalyReport) -> go.Figure:
    """Build Z-score magnitude bar chart colored by anomaly severity."""
    df = anomaly_report.alerts_df()
    if df.empty:
        return make_empty_figure(
            title="Time-Series Anomaly Timeline · الجدول الزمني للشذوذ",
            message="No daily anomalies detected at current threshold · لا توجد تنبيهات يومية",
        )
    plot_df = df.copy()
    plot_df["abs_z"] = pd.to_numeric(plot_df["z_score"], errors="coerce").abs().fillna(0.0)
    severity_colors = {
        "critical": BI_COLORS["danger"],
        "high": BI_COLORS["warning"],
        "medium": BI_COLORS["violet"],
        "low": BI_COLORS["primary"],
    }
    fig = px.bar(
        plot_df,
        x="alert_date",
        y="abs_z",
        color="severity",
        color_discrete_map=severity_colors,
        hover_data=["observed", "expected_range", "direction", "detector_agreement"],
    )
    return apply_bi_layout(
        fig,
        title="Detected Daily Anomalies (|Z-Score|) · التنبيهات اليومية",
        x_title="Alert Date",
        y_title="|Z-Score|",
        height=340,
        show_legend=True,
    )


def prepare_alerts_export_df(df: pd.DataFrame | None) -> pd.DataFrame:
    """Return an export-safe copy of alerts with sequence fields joined as strings."""
    if df is None or df.empty:
        return pd.DataFrame(columns=list(df.columns) if df is not None else [])
    export_df = df.copy()
    if "detectors_triggered" in export_df.columns:
        export_df["detectors_triggered"] = export_df["detectors_triggered"].map(
            lambda vals: ", ".join(str(v) for v in vals)
            if isinstance(vals, (list, tuple, set))
            else ("" if vals is None else str(vals))
        )
    return export_df


# ---------------------------------------------------------------------------
# Home Overview & DQ Helpers (P5-T07)
# ---------------------------------------------------------------------------
def build_home_dq_kpi_cards(dq_overview: Mapping[str, Any]) -> list[KPICardSpec]:
    """Build 4 KPI cards summarizing ETL volume and Data Quality before/after results."""
    t1_before = int(dq_overview.get("tier1_scoped_before", 0) or 0)
    t1_rem = int(dq_overview.get("tier1_scoped_remaining", 0) or 0)
    regressions = int(dq_overview.get("regressions_detected", 0) or 0)
    dq_passed = dq_overview.get("dq_passed")
    table_count = int(dq_overview.get("table_count", 0) or 0)
    raw_rows = int(dq_overview.get("raw_total_rows", 0) or 0)
    analytics_rows = int(dq_overview.get("analytics_total_rows", 0) or 0)
    before_issues = int(dq_overview.get("before_total_issues", 0) or 0)
    after_raw_issues = int(dq_overview.get("after_raw_column_issues", 0) or 0)
    repaired = max(before_issues - after_raw_issues, 0)

    if dq_passed is True:
        val_status = "PASSED"
    elif dq_passed is False:
        val_status = "FAILED"
    else:
        val_status = "PENDING"

    return [
        KPICardSpec(
            label="Tier-1 Scoped Repairs",
            ar_label="إصلاحات الجودة التلقائية",
            value=f"{t1_before} -> {t1_rem}",
            format_kind="raw",
            delta=f"{regressions} regressions",
            delta_color="normal" if t1_rem == 0 and regressions == 0 else "off",
        ),
        KPICardSpec(
            label="Pandera & Parity Gate",
            ar_label="بوابة التحقق والتكافؤ",
            value=val_status,
            format_kind="raw",
            delta=f"{table_count} raw tables",
            delta_color="normal" if dq_passed is True else "off",
        ),
        KPICardSpec(
            label="Analytics Warehouse Rows",
            ar_label="سجلات مستودع التحليلات",
            value=analytics_rows,
            format_kind="count",
            delta=f"From {raw_rows:,} raw rows",
            delta_color="off",
        ),
        KPICardSpec(
            label="Baseline -> Raw Col Deltas",
            ar_label="المشكلات المُعالجة",
            value=repaired,
            format_kind="count",
            delta=f"{before_issues:,} audited baseline",
            delta_color="off",
        ),
    ]


def build_dq_comparison_figure(dq_overview: Mapping[str, Any]) -> go.Figure:
    """Build grouped Before vs After bar chart by Data Quality dimension."""
    rows = dq_overview.get("dimension_comparison")
    if not isinstance(rows, list) or not rows:
        return make_empty_figure(
            title="Data Quality Audit by Dimension · تدقيق جودة البيانات",
            message="Run Phase 2/3 DQ validation to view before/after comparison · لا توجد تقارير جودة",
        )
    long_rows: list[dict[str, Any]] = []
    for row in rows:
        dim = str(row.get("dimension", ""))
        long_rows.append({"Dimension": dim, "Stage": "Before (raw)", "Issues": int(row.get("before", 0))})
        long_rows.append({"Dimension": dim, "Stage": "After (staging)", "Issues": int(row.get("after", 0))})
    fig = px.bar(
        pd.DataFrame(long_rows),
        x="Dimension",
        y="Issues",
        color="Stage",
        barmode="group",
        text_auto=".2s",
        color_discrete_sequence=[BI_COLORS["muted"], BI_COLORS["primary"]],
    )
    return apply_bi_layout(
        fig,
        title="Data Quality Before vs After by Dimension · جودة البيانات قبل وبعد",
        x_title="DQ Dimension",
        y_title="Tracked Findings",
        height=370,
        show_legend=True,
    )
