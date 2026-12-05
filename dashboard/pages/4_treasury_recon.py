# ruff: noqa: N999
# dashboard/pages/4_treasury_recon.py
"""
P5-T05: App 04 — Treasury Reconciliation & Cash Flow Audit.

Wired strictly read-only to `analytics/treasury.py` (`@st.cache_data(ttl=300)`),
displaying net cash position KPIs, cash movement bridge (with partner inflows/
outflows), branch/method cash matrix, filterable invoice/payment/refund/proof
reconciliation discrepancies, explicit training-data disclosure, and Excel/CSV exports.
"""

from __future__ import annotations

import streamlit as st

from analytics.treasury import TreasuryReconciliationReport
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
    fetch_filter_metadata,
    fetch_treasury_recon,
    log_and_format_error,
)
from dashboard.components.exports import render_export_buttons
from dashboard.components.filters import render_sidebar_filters, reset_filter_state
from dashboard.components.page_helpers import (
    build_mismatch_breakdown_figure,
    build_treasury_branch_figure,
    build_treasury_kpi_cards,
    build_treasury_waterfall_figure,
    filter_reconciliation_rows,
)

_RECON_CATEGORIES: tuple[str, ...] = (
    "matched",
    "invoice_payment_mismatch",
    "invoice_balance_mismatch",
    "overpaid_invoice",
    "missing_payment_proof",
    "excess_refund",
    "orphan_payment",
    "orphan_refund",
)
_KEY_RECON_CATS = "treasury_recon_categories"

inject_dashboard_css()

render_section_header(
    "Treasury Reconciliation",
    ar_title="مطابقة الخزينة والتدفقات النقدية",
    subtitle="Cash movement bridge across 6 treasury sources plus invoice, payment, proof, and refund audit.",
    badge_text="analytics schema · read-only",
    badge_color="blue",
    icon=":material/account_balance:",
    divider=True,
)

st.info(
    "Training-dataset note: `fact_treasury_movements` includes synthetic/altered movements "
    "for reconciliation training (`Net Cash = Additions + Payments + Partner Net - Refunds "
    "- Expenses - Supplier Payments`). Always review categorized variances before posting adjustments.",
    title="Training-Dataset Alteration & Accounting Formula",
    icon=":material/info:",
)

try:
    meta = fetch_filter_metadata()
except DB_HANDLED_ERRORS as exc:
    render_status_badge("Database Unavailable", "error")
    st.error(
        log_and_format_error("dashboard.treasury_recon.metadata", exc),
        title="Unable to load filter options",
    )
    st.stop()


def _reset_treasury_filters() -> None:
    reset_filter_state(meta.get("min_date"), meta.get("max_date"))
    st.session_state[_KEY_RECON_CATS] = []


flt = render_sidebar_filters(
    min_date=meta.get("min_date"),
    max_date=meta.get("max_date"),
    branches=meta.get("branches", ()),
    payment_methods=meta.get("payment_methods", ()),
    show_sales_reps=False,
    show_methods=True,
    show_include_cancelled=True,
    key_prefix="treasury",
    on_reset=_reset_treasury_filters,
)

try:
    raw_report = fetch_treasury_recon(**flt.to_treasury_kwargs())
    report = TreasuryReconciliationReport.model_validate(raw_report)
except DB_HANDLED_ERRORS as exc:
    render_status_badge("Query Failed", "error")
    st.error(
        log_and_format_error("dashboard.treasury_recon.report", exc),
        title="Treasury reconciliation failed",
    )
    st.stop()

status_c1, status_c2 = st.columns([3, 1], vertical_alignment="center")
with status_c1:
    st.caption(
        bilingual_label(
            f"Movements: {report.accounting_summary.movement_count} · Invoices/Entities Audited: {len(report.reconciliation_report)} · Schema: {report.analytics_schema}",
            "ملخص مطابقة الخزينة",
        )
    )
with status_c2:
    if report.total_mismatch_count == 0:
        render_status_badge("All Matched", "ok")
    else:
        render_status_badge(f"{report.total_mismatch_count} Discrepancies", "warn")

render_kpi_row(build_treasury_kpi_cards(report), columns=4)

if report.accounting_summary.movement_count == 0 and not report.reconciliation_report:
    render_empty_state(
        "No treasury movements or invoice reconciliation rows match the selected filters.",
        title="No matching treasury records",
        ar_message="لا توجد حركات خزينة مطابقة للفلاتر المحددة.",
    )

col_wf, col_br = st.columns(2, gap="medium")
with col_wf, st.container(border=True):
    render_section_header("Cash Flow Waterfall", ar_title="شلال التدفقات النقدية")
    render_plotly_chart(
        build_treasury_waterfall_figure(report.accounting_summary),
        key="treasury_waterfall",
        alt="Waterfall chart bridging additions, payments, partner net, refunds, expenses, and supplier payments to net cash",
    )

with col_br, st.container(border=True):
    render_section_header("Branch Cash Contribution", ar_title="صافي النقدية حسب الفرع")
    render_plotly_chart(
        build_treasury_branch_figure(report),
        key="treasury_branch_bar",
        alt="Net cash bar chart by branch",
    )

render_section_header(
    "Consolidated Cash Statement & Partner Transactions",
    ar_title="بيان التدفقات النقدية ومعاملات الشركاء",
    subtitle="All 6 treasury sources including partner inflows, partner outflows, and partner net.",
)
acct_df = report.accounting_summary_df()
st.dataframe(
    acct_df,
    hide_index=True,
    alt="Consolidated period cash statement across all 6 treasury sources",
    column_config={
        "treasury_additions_total": st.column_config.NumberColumn("Additions (EGP)", format="%.2f"),
        "payments_total": st.column_config.NumberColumn("Payments (EGP)", format="%.2f"),
        "refunds_total": st.column_config.NumberColumn("Refunds (EGP)", format="%.2f"),
        "expenses_total": st.column_config.NumberColumn("Expenses (EGP)", format="%.2f"),
        "supplier_payments_total": st.column_config.NumberColumn("Suppliers (EGP)", format="%.2f"),
        "partner_inflows_total": st.column_config.NumberColumn("Partner In (EGP)", format="%.2f"),
        "partner_outflows_total": st.column_config.NumberColumn("Partner Out (EGP)", format="%.2f"),
        "partner_net_total": st.column_config.NumberColumn("Partner Net (EGP)", format="%.2f"),
        "total_inflows": st.column_config.NumberColumn("Inflows (EGP)", format="%.2f"),
        "total_outflows": st.column_config.NumberColumn("Outflows (EGP)", format="%.2f"),
        "net_cash": st.column_config.NumberColumn("Net Cash (EGP)", format="%.2f"),
        "movement_count": st.column_config.NumberColumn("Movements", format="%d"),
    },
)

branch_method_df = report.treasury_report_df()
if not branch_method_df.empty:
    with st.expander(bilingual_label("Branch × Payment Method Cash Matrix", "مصفوفة الفروع وطرق الدفع"), expanded=False):
        st.dataframe(
            branch_method_df,
            hide_index=True,
            alt="Branch and payment method cash flow matrix",
            column_config={
                "branch_name": "Branch",
                "method": "Method",
                "total_inflows": st.column_config.NumberColumn("Inflows (EGP)", format="%.2f"),
                "total_outflows": st.column_config.NumberColumn("Outflows (EGP)", format="%.2f"),
                "partner_net": st.column_config.NumberColumn("Partner Net (EGP)", format="%.2f"),
                "net_cash": st.column_config.NumberColumn("Net Cash (EGP)", format="%.2f"),
                "movement_count": st.column_config.NumberColumn("Movements", format="%d"),
            },
        )

render_section_header(
    "Reconciliation Audit & Discrepancy Drill-Down",
    ar_title="تدقيق المطابقة والفروقات",
    subtitle="Inspect matched invoices alongside payment, balance, proof, refund, and orphan movement exceptions.",
)
render_plotly_chart(
    build_mismatch_breakdown_figure(report),
    key="treasury_mismatch_chart",
    alt="Horizontal bar chart of reconciliation discrepancy counts by category",
)

selected_categories = st.pills(
    bilingual_label("Filter Reconciliation Categories", "تصفية فئات المطابقة"),
    options=list(_RECON_CATEGORIES),
    selection_mode="multi",
    key=_KEY_RECON_CATS,
)

recon_df = report.reconciliation_report_df()
filtered_recon_df = filter_reconciliation_rows(recon_df, selected_categories)

if not filtered_recon_df.empty:
    display_cols = [
        "entity_key",
        "invoice_id",
        "branch_name",
        "cairo_date",
        "category",
        "invoice_total",
        "stored_paid_amount",
        "matched_payments_total",
        "matched_refunds_total",
        "variance_amount",
        "missing_proof_count",
        "detail",
    ]
    st.dataframe(
        filtered_recon_df[[c for c in display_cols if c in filtered_recon_df.columns]],
        hide_index=True,
        alt="Filterable invoice and payment reconciliation audit table",
        column_config={
            "entity_key": "Entity Key",
            "invoice_id": st.column_config.NumberColumn("Invoice #", format="%d"),
            "branch_name": "Branch",
            "cairo_date": "Date",
            "category": "Category",
            "invoice_total": st.column_config.NumberColumn("Invoice Total", format="%.2f"),
            "stored_paid_amount": st.column_config.NumberColumn("Stored Paid", format="%.2f"),
            "matched_payments_total": st.column_config.NumberColumn("Matched Pay", format="%.2f"),
            "matched_refunds_total": st.column_config.NumberColumn("Refunds", format="%.2f"),
            "variance_amount": st.column_config.NumberColumn("Variance (EGP)", format="%.2f"),
            "missing_proof_count": st.column_config.NumberColumn("Missing Proof", format="%d"),
            "detail": "Audit Detail",
        },
    )
else:
    render_empty_state(
        "No reconciliation entries match the selected category filter.",
        title="No matching audit rows",
    )

render_section_header("Exports", ar_title="تصدير البيانات")
render_export_buttons(
    filtered_recon_df,
    filename_prefix="hvia_treasury_reconciliation",
    excel_sheets={
        "Accounting_Summary": acct_df,
        "Branch_Method_Cash": branch_method_df,
        "Branch_Summary": report.branch_summary_df(),
        "Reconciliation_Filtered": filtered_recon_df,
        "Discrepancies_Only": report.mismatches_df(),
    },
    metadata={
        "report": "Treasury Reconciliation",
        "date_from": str(flt.date_from or "All"),
        "date_to": str(flt.date_to or "All"),
        "net_cash": str(report.accounting_summary.net_cash),
        "total_mismatches": report.total_mismatch_count,
        "total_abs_variance": str(report.total_abs_variance),
    },
    key_prefix="treasury_export",
    primary_sheet_name="Reconciliation_Filtered",
)
