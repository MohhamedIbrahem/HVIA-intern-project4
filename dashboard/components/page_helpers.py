# dashboard/components/page_helpers.py
"""
P5-T02 / P5-T03: Pure chart, KPI card, and table helpers for Executive & Pricing BI pages.

Separating presentation transformations from top-level Streamlit page scripts keeps
page files concise and enables deterministic unit verification alongside `AppTest`.
"""

from __future__ import annotations

from typing import Literal

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go

from analytics.kpis import ExecutiveDashboardSummary
from analytics.pricing import (
    MARGIN_BAND_HIGH,
    MARGIN_BAND_INVALID,
    MARGIN_BAND_LOW,
    MARGIN_BAND_NORMAL,
    PriceScenarioReport,
    PricingAnalysisReport,
)
from dashboard.components.arabic import format_delta, format_egp
from dashboard.components.cards import KPICardSpec
from dashboard.components.charts import (
    BI_COLOR_PALETTE,
    BI_COLORS,
    apply_bi_layout,
    build_bar_chart,
    build_line_chart,
    build_pie_chart,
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
