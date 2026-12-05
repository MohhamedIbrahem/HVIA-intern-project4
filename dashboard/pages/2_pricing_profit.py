# ruff: noqa: N999
# dashboard/pages/2_pricing_profit.py
"""
P5-T03: App 02 — Product Pricing & Profit Lab.

Wired strictly read-only to `analytics/pricing.py` (`@st.cache_data(ttl=300)`):
displays catalog vs protected historical invoice price variance, margin band
distributions, cost vs margin scatter, discount breakdown, zero-price flags,
and interactive What-If price/cost/elasticity sliders.
"""

from __future__ import annotations

import pandas as pd
import streamlit as st

from analytics.pricing import (
    MARGIN_BAND_ORDER,
    MarginBand,
    PriceScenarioReport,
    PricingAnalysisReport,
)
from dashboard.components.arabic import bilingual_label, format_egp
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
    fetch_filter_metadata,
    fetch_price_scenario,
    fetch_pricing_analysis,
    log_and_format_error,
)
from dashboard.components.exports import render_export_buttons
from dashboard.components.filters import (
    render_sidebar_filters,
    reset_filter_state,
    resolve_multiselect_strings,
)
from dashboard.components.page_helpers import (
    BAND_DISPLAY_LABELS,
    build_band_comparison_figure,
    build_discount_type_figure,
    build_pricing_kpi_cards,
    build_pricing_scatter_figure,
    build_scenario_comparison_figure,
    build_scenario_kpi_cards,
)

inject_dashboard_css()

render_section_header(
    "Product Pricing & Profit Lab",
    ar_title="تحليل التسعير وهوامش الربح",
    subtitle="Audit catalog price changes against immutable historical invoice prices and simulate pricing scenarios.",
    badge_text="Historical prices preserved",
    badge_color="green",
    icon=":material/price_check:",
    divider=True,
)

st.info(
    "Catalog `sale_price` overrides are audited side-by-side against actual historical `fact_invoice_items.unit_sale_price` "
    "values. Historical invoice transactions are never rewritten.",
    title="Historical Price Integrity",
    icon=":material/verified:",
)

try:
    meta = fetch_filter_metadata()
except DB_HANDLED_ERRORS as exc:
    render_status_badge("Database Unavailable", "error")
    st.error(log_and_format_error("dashboard.pricing_profit.metadata", exc), title="Unable to load catalog filters")
    st.stop()


def _reset_pricing_filters() -> None:
    reset_filter_state(meta.get("min_date"), meta.get("max_date"))
    st.session_state["pricing_categories_filter"] = []
    st.session_state["pricing_margin_bands_filter"] = []
    st.session_state["pricing_only_altered_toggle"] = False


flt = render_sidebar_filters(
    min_date=meta.get("min_date"),
    max_date=meta.get("max_date"),
    branches=meta.get("branches", ()),
    show_sales_reps=False,
    show_methods=False,
    show_include_cancelled=True,
    key_prefix="pricing",
    on_reset=_reset_pricing_filters,
)

all_categories: list[str] = list(meta.get("categories", ()))
band_options: list[MarginBand] = list(MARGIN_BAND_ORDER)

with st.sidebar:
    st.subheader(bilingual_label("Catalog Filters", "فلاتر الكتالوج"))
    selected_categories = st.multiselect(
        bilingual_label("Categories", "الفئات"),
        options=all_categories,
        placeholder="All Categories",
        key="pricing_categories_filter",
    )
    selected_bands = st.pills(
        bilingual_label("Margin Bands", "شرائح الهامش"),
        options=band_options,
        format_func=lambda b: BAND_DISPLAY_LABELS.get(b, b),
        selection_mode="multi",
        key="pricing_margin_bands_filter",
    )
    only_altered = st.toggle(
        bilingual_label("Altered Catalog Only", "المعدلة في الكتالوج فقط"),
        value=False,
        key="pricing_only_altered_toggle",
    )

category_filter = (
    resolve_multiselect_strings(selected_categories, all_categories) if all_categories else None
)
margin_band_filter: tuple[MarginBand, ...] | None = (
    tuple(selected_bands) if selected_bands and len(selected_bands) < len(band_options) else None
)

try:
    raw_report = fetch_pricing_analysis(
        date_from=flt.date_from,
        date_to=flt.date_to,
        branch_ids=flt.branch_ids,
        category_names=category_filter,
        margin_bands=margin_band_filter,
        include_cancelled=flt.include_cancelled,
        only_catalog_altered=only_altered,
    )
    report = PricingAnalysisReport.model_validate(raw_report)
except DB_HANDLED_ERRORS as exc:
    render_status_badge("Query Failed", "error")
    st.error(log_and_format_error("dashboard.pricing_profit.analysis", exc), title="Pricing analysis failed")
    st.stop()

render_kpi_row(build_pricing_kpi_cards(report), columns=4)

if report.total_products_evaluated == 0:
    render_empty_state(
        "No products match the active category, margin band, date, or altered-only filters.",
        title="No matching SKUs",
        ar_message="لا توجد منتجات مطابقة للفلاتر المحددة.",
    )

col_bands, col_scatter = st.columns(2, gap="medium")
with col_bands, st.container(border=True):
    render_plotly_chart(
        build_band_comparison_figure(report),
        key="pricing_bands_chart",
        alt="Grouped bar chart comparing catalog vs historical margin bands",
    )
with col_scatter, st.container(border=True):
    render_plotly_chart(
        build_pricing_scatter_figure(report),
        key="pricing_scatter_chart",
        alt="Scatter plot of catalog cost versus margin percentage sized by historical units sold",
    )

render_section_header(
    "Price Variance & Discount Diagnostics",
    ar_title="فروقات الأسعار والخصومات",
    subtitle="Inspect altered SKUs, zero/missing-price guards, and invoice-level discount erosion.",
)
view_sel = st.segmented_control(
    "Diagnostic View",
    options=["Altered Catalog Prices", "Full Product Catalog", "Discount Impact"],
    default="Altered Catalog Prices",
    key="pricing_diagnostic_view",
    label_visibility="collapsed",
)
active_view = view_sel or "Altered Catalog Prices"

products_df = report.products_df()
altered_df = report.altered_products_df()
discount_df = report.discount_types_df()

if active_view == "Altered Catalog Prices":
    if altered_df.empty:
        render_empty_state(
            "No catalog price alterations detected under the current filter scope.",
            title="No altered catalog prices",
            ar_message="لا توجد فروقات مسجلة بين كتالوج الأسعار والفواتير التاريخية في النطاق المحدد.",
        )
    else:
        st.dataframe(
            altered_df[
                [
                    "sku",
                    "name",
                    "category_name",
                    "catalog_sale_price",
                    "historical_avg_sale_price",
                    "price_variance_amount",
                    "price_variance_pct",
                    "altered_line_count",
                    "catalog_margin_band",
                ]
            ],
            hide_index=True,
            alt="Products where current catalog price differs from historical invoice prices",
            column_config={
                "sku": "SKU",
                "name": "Product",
                "category_name": "Category",
                "catalog_sale_price": st.column_config.NumberColumn("Catalog Price (EGP)", format="%.2f"),
                "historical_avg_sale_price": st.column_config.NumberColumn("Hist. Avg Price (EGP)", format="%.2f"),
                "price_variance_amount": st.column_config.NumberColumn("Variance (EGP)", format="%.2f"),
                "price_variance_pct": st.column_config.NumberColumn("Variance %", format="%.1f%%"),
                "altered_line_count": st.column_config.NumberColumn("Altered Lines", format="%d"),
                "catalog_margin_band": "Margin Band",
            },
        )
elif active_view == "Full Product Catalog":
    if products_df.empty:
        render_empty_state(title="No products in selection")
    else:
        cat_display = products_df[
            [
                "sku",
                "name",
                "category_name",
                "catalog_sale_price",
                "catalog_cost_price",
                "catalog_unit_margin",
                "catalog_margin_pct",
                "catalog_margin_band",
                "price_invalid",
                "historical_units_sold",
                "historical_revenue",
            ]
        ].copy()
        cat_display["catalog_margin_pct"] = (
            pd.to_numeric(cat_display["catalog_margin_pct"], errors="coerce") * 100.0
        )
        st.dataframe(
            cat_display,
            hide_index=True,
            alt="Full product pricing table with catalog costs, margins, and zero-price indicators",
            column_config={
                "sku": "SKU",
                "name": "Product",
                "category_name": "Category",
                "catalog_sale_price": st.column_config.NumberColumn("Sale Price (EGP)", format="%.2f"),
                "catalog_cost_price": st.column_config.NumberColumn("Cost Price (EGP)", format="%.2f"),
                "catalog_unit_margin": st.column_config.NumberColumn("Unit Margin (EGP)", format="%.2f"),
                "catalog_margin_pct": st.column_config.NumberColumn("Margin %", format="%.1f%%"),
                "catalog_margin_band": "Band",
                "price_invalid": st.column_config.CheckboxColumn("Zero/Invalid Price"),
                "historical_units_sold": st.column_config.NumberColumn("Units Sold", format="%.1f"),
                "historical_revenue": st.column_config.NumberColumn("Hist. Revenue (EGP)", format="%.2f"),
            },
        )
else:
    di = report.discount_impact
    c1, c2, c3 = st.columns(3)
    with c1:
        st.metric(
            "Discounted Invoices Share",
            f"{di.discounted_invoice_share_pct:.1f}%",
            delta=f"{di.discounted_invoice_count} / {di.total_invoices} invoices",
            delta_color="off",
            border=True,
            height="stretch",
        )
    with c2:
        st.metric("Gross Subtotal", format_egp(di.gross_subtotal), border=True, height="stretch")
    with c3:
        st.metric("Net After Discount", format_egp(di.net_after_discount), border=True, height="stretch")
    render_plotly_chart(
        build_discount_type_figure(report),
        key="pricing_discount_chart",
        alt="Invoice discount amount breakdown by discount type",
    )
    if not discount_df.empty:
        st.dataframe(
            discount_df,
            hide_index=True,
            alt="Discount type breakdown showing counts, totals, and effective discount rate",
            column_config={
                "discount_type": "Discount Type",
                "invoice_count": st.column_config.NumberColumn("Invoices", format="%d"),
                "discounted_invoice_count": st.column_config.NumberColumn("Discounted", format="%d"),
                "gross_subtotal": st.column_config.NumberColumn("Gross Subtotal (EGP)", format="%.2f"),
                "total_discount_amount": st.column_config.NumberColumn("Total Discount (EGP)", format="%.2f"),
                "effective_discount_pct": st.column_config.NumberColumn("Effective %", format="%.2f%%"),
            },
        )

# ---------------------------------------------------------------------------
# What-If Price, Cost & Elasticity Simulator
# ---------------------------------------------------------------------------
render_section_header(
    "What-If Margin & Elasticity Simulator",
    ar_title="محاكي تعديل الأسعار والتكاليف",
    subtitle="Test hypothetical price/cost adjustments in real time without modifying catalog or invoice tables.",
)
with st.container(border=True):
    s_col1, s_col2, s_col3 = st.columns(3, gap="medium")
    with s_col1:
        price_delta_pct = st.slider(
            bilingual_label("Price Change (%)", "تغير السعر (%)"),
            min_value=-30.0,
            max_value=50.0,
            value=0.0,
            step=1.0,
            key="pricing_sim_price_delta",
        )
    with s_col2:
        cost_delta_pct = st.slider(
            bilingual_label("Cost Change (%)", "تغير التكلفة (%)"),
            min_value=-30.0,
            max_value=50.0,
            value=0.0,
            step=1.0,
            key="pricing_sim_cost_delta",
        )
    with s_col3:
        elasticity = st.slider(
            bilingual_label("Demand Elasticity", "مرونة الطلب"),
            min_value=-3.0,
            max_value=0.0,
            value=-0.5,
            step=0.1,
            key="pricing_sim_elasticity",
        )

    filtered_pid_tuple = tuple(p.product_id for p in report.products)
    if not filtered_pid_tuple:
        scenario: PriceScenarioReport | None = None
        render_empty_state(
            "Adjust catalog or date filters to include at least one product before simulating scenarios.",
            title="No products to simulate",
            ar_message="لا توجد منتجات في النطاق المحدد لتطبيق محاكاة الأسعار.",
        )
    else:
        try:
            raw_scenario = fetch_price_scenario(
                product_ids=filtered_pid_tuple,
                price_delta_pct=price_delta_pct,
                cost_delta_pct=cost_delta_pct,
                elasticity=elasticity,
                date_from=flt.date_from,
                date_to=flt.date_to,
                branch_ids=flt.branch_ids,
                include_cancelled=flt.include_cancelled,
            )
            scenario = PriceScenarioReport.model_validate(raw_scenario)
        except DB_HANDLED_ERRORS as exc:
            st.error(log_and_format_error("dashboard.pricing_profit.scenario", exc), title="What-If simulation failed")
            scenario = None

    if scenario is not None:
        st.caption(scenario.assumption_note)
        render_kpi_row(build_scenario_kpi_cards(scenario), columns=4)
        render_plotly_chart(
            build_scenario_comparison_figure(scenario),
            key="pricing_scenario_chart",
            alt="Baseline versus simulated revenue and profit bar comparison",
        )
        scen_df = scenario.scenario_df()
        if not scen_df.empty:
            scen_display = scen_df[
                [
                    "sku",
                    "name",
                    "baseline_sale_price",
                    "simulated_sale_price",
                    "baseline_margin_pct",
                    "simulated_margin_pct",
                    "baseline_profit",
                    "simulated_profit",
                    "profit_delta",
                    "band_changed",
                ]
            ].copy()
            scen_display["baseline_margin_pct"] = (
                pd.to_numeric(scen_display["baseline_margin_pct"], errors="coerce") * 100.0
            )
            scen_display["simulated_margin_pct"] = (
                pd.to_numeric(scen_display["simulated_margin_pct"], errors="coerce") * 100.0
            )
            st.dataframe(
                scen_display,
                hide_index=True,
                alt="Per-product What-If baseline versus simulated price, margin, and profit breakdown",
                column_config={
                    "sku": "SKU",
                    "name": "Product",
                    "baseline_sale_price": st.column_config.NumberColumn("Base Price", format="%.2f"),
                    "simulated_sale_price": st.column_config.NumberColumn("Sim. Price", format="%.2f"),
                    "baseline_margin_pct": st.column_config.NumberColumn("Base Margin %", format="%.1f%%"),
                    "simulated_margin_pct": st.column_config.NumberColumn("Sim. Margin %", format="%.1f%%"),
                    "baseline_profit": st.column_config.NumberColumn("Base Profit", format="%.2f"),
                    "simulated_profit": st.column_config.NumberColumn("Sim. Profit", format="%.2f"),
                    "profit_delta": st.column_config.NumberColumn("Profit Delta", format="%.2f"),
                    "band_changed": st.column_config.CheckboxColumn("Band Changed"),
                },
            )

render_section_header("Export Pricing & Simulation Report", ar_title="تصدير تحليل التسعير")
scen_export_df = scenario.scenario_df() if scenario is not None else pd.DataFrame()
render_export_buttons(
    products_df,
    filename_prefix="pricing_profit_report",
    primary_sheet_name="Products",
    excel_sheets={
        "Products": products_df,
        "Altered Catalog": altered_df,
        "Discount Types": discount_df,
        "What-If Scenario": scen_export_df,
    },
    metadata={
        "date_from": flt.date_from,
        "date_to": flt.date_to,
        "branch_ids": flt.branch_ids,
        "categories": category_filter,
        "margin_bands": margin_band_filter,
        "price_delta_pct": price_delta_pct,
        "cost_delta_pct": cost_delta_pct,
        "elasticity": elasticity,
    },
    key_prefix="pricing_export",
)
