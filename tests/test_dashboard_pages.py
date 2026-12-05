# tests/test_dashboard_pages.py
"""
P5-T02..P5-T06: Tests for BI Pages 01-05.

Uses `st.testing.v1.AppTest.from_file` backed by deterministic Phase 4 calculation
engines (`compute_kpis_from_records`, `analyze_pricing_from_records`,
`simulate_price_scenario_from_records`, `analyze_rfm_from_records`,
`analyze_retention_from_records`, `analyze_treasury_from_records`,
`forecast_from_records`, `detect_anomalies_from_records`) and verifies schema guards,
DB error boundaries (zero DSN leakage), filter/horizon recalculation, and Excel parity.
"""

from __future__ import annotations

import io
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

import openpyxl
import pytest
import streamlit as st
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from streamlit.testing.v1 import AppTest

from analytics.anomaly import AnomalyFilter, detect_anomalies_from_records
from analytics.forecasting import ForecastFilter, forecast_from_records
from analytics.kpis import KPIFilter, compute_kpis_from_records
from analytics.pricing import (
    MARGIN_BAND_HIGH,
    PricingFilter,
    analyze_pricing_from_records,
    simulate_price_scenario_from_records,
)
from analytics.retention import RetentionFilter, analyze_retention_from_records
from analytics.rfm import CustomerRFMFilter, analyze_rfm_from_records
from analytics.treasury import TreasuryFilter, analyze_treasury_from_records
from dashboard.components.data_loaders import (
    format_safe_db_error,
    load_filter_metadata_uncached,
)
from dashboard.components.exports import dataframes_to_excel_bytes
from dashboard.components.page_helpers import (
    build_anomaly_timeline_figure,
    build_band_comparison_figure,
    build_cohort_retention_heatmap,
    build_decomposition_figure,
    build_forecast_fan_figure,
    build_mismatch_breakdown_figure,
    build_nba_bar_figure,
    build_pricing_scatter_figure,
    build_rfm_scatter_figure,
    build_rfm_treemap_figure,
    build_treasury_branch_figure,
    build_treasury_waterfall_figure,
    filter_reconciliation_rows,
    prepare_alerts_export_df,
)
from db.connection import DatabaseQueryError

# ---------------------------------------------------------------------------
# Deterministic Non-PII Synthetic Analytics Fixtures
# ---------------------------------------------------------------------------
_SYNTHETIC_BRANCHES = [
    {"branch_id": 1, "name": "فرع القاهرة", "active": True},
    {"branch_id": 2, "name": "فرع الإسكندرية", "active": True},
]

_SYNTHETIC_REPS = [
    {"sales_person_id": 10, "branch_id": 1, "active": True},
    {"sales_person_id": 20, "branch_id": 2, "active": True},
]

_SYNTHETIC_INVOICES = [
    {
        "invoice_id": 101,
        "customer_id": 1,
        "branch_id": 1,
        "sales_person_id": 10,
        "status": "COMPLETED",
        "is_draft": False,
        "is_valid_order": True,
        "subtotal": Decimal("1000.00"),
        "discount_type": "percentage",
        "discount_value": Decimal("10.00"),
        "discount_amount": Decimal("100.00"),
        "shipping_price": Decimal("0.00"),
        "total": Decimal("900.00"),
        "paid_amount": Decimal("900.00"),
        "remaining_amount": Decimal("0.00"),
        "cairo_date": date(2026, 2, 1),
    },
    {
        "invoice_id": 102,
        "customer_id": 2,
        "branch_id": 2,
        "sales_person_id": 20,
        "status": "COMPLETED",
        "is_draft": False,
        "is_valid_order": True,
        "subtotal": Decimal("500.00"),
        "discount_type": "none",
        "discount_value": Decimal(0),
        "discount_amount": Decimal(0),
        "shipping_price": Decimal("50.00"),
        "total": Decimal("550.00"),
        "paid_amount": Decimal("300.00"),
        "remaining_amount": Decimal("250.00"),
        "cairo_date": date(2026, 2, 10),
    },
]

_SYNTHETIC_PAYMENTS = [
    {
        "payment_id": 1,
        "invoice_id": 101,
        "branch_id": 1,
        "amount": Decimal("900.00"),
        "method": "cash",
        "cairo_date": date(2026, 2, 1),
    },
    {
        "payment_id": 2,
        "invoice_id": 102,
        "branch_id": 2,
        "amount": Decimal("300.00"),
        "method": "card",
        "cairo_date": date(2026, 2, 10),
    },
]

_SYNTHETIC_REFUNDS = [
    {
        "source_pk": 1,
        "invoice_id": 101,
        "branch_id": 1,
        "amount": Decimal("50.00"),
        "cairo_date": date(2026, 2, 2),
    },
]

_SYNTHETIC_PRODUCTS = [
    {
        "product_id": 1,
        "sku": "SKU-001",
        "name": "طقم سبوع كلاسيك",
        "canonical_product_name": "طقم سبوع كلاسيك",
        "category_name": "Gifts",
        "sale_price": Decimal("150.00"),
        "cost_price": Decimal("60.00"),
        "price_invalid": False,
        "active": True,
        "archived": False,
    },
    {
        "product_id": 2,
        "sku": "SKU-ZERO",
        "name": "صنف بدون سعر",
        "canonical_product_name": "صنف بدون سعر",
        "category_name": "Misc",
        "sale_price": Decimal("0.00"),
        "cost_price": Decimal("25.00"),
        "price_invalid": True,
        "active": True,
        "archived": False,
    },
]

_SYNTHETIC_ITEMS = [
    {
        "invoice_item_id": 1,
        "invoice_id": 101,
        "product_id": 1,
        "matched_product_id": 1,
        "is_valid_order": True,
        "cairo_date": date(2026, 2, 1),
        "quantity": Decimal("10.000"),
        "unit_sale_price": Decimal("100.00"),
        "unit_cost_price": Decimal("60.00"),
        "line_total": Decimal("1000.00"),
        "margin_amount": Decimal("400.00"),
    },
]

_SYNTHETIC_META = {
    "min_date": date(2026, 2, 1),
    "max_date": date(2026, 2, 15),
    "branches": _SYNTHETIC_BRANCHES,
    "sales_reps": [
        {"sales_person_id": 10, "branch_id": 1, "active": True, "label": "Rep #10"},
        {"sales_person_id": 20, "branch_id": 2, "active": True, "label": "Rep #20"},
    ],
    "categories": ["Gifts", "Misc"],
    "payment_methods": ["cash", "card"],
}


def _fake_compute_executive_kpis(**kwargs):
    flt = KPIFilter(
        date_from=kwargs.get("date_from"),
        date_to=kwargs.get("date_to"),
        branch_ids=kwargs.get("branch_ids"),
        sales_person_ids=kwargs.get("sales_person_ids"),
        include_cancelled=bool(kwargs.get("include_cancelled", False)),
    )
    return compute_kpis_from_records(
        invoices=_SYNTHETIC_INVOICES,
        branches=_SYNTHETIC_BRANCHES,
        sales_people=_SYNTHETIC_REPS,
        payments=_SYNTHETIC_PAYMENTS,
        refunds=_SYNTHETIC_REFUNDS,
        kpi_filter=flt,
    )


def _fake_analyze_pricing(**kwargs):
    flt = PricingFilter(
        date_from=kwargs.get("date_from"),
        date_to=kwargs.get("date_to"),
        product_ids=kwargs.get("product_ids"),
        category_names=kwargs.get("category_names"),
        branch_ids=kwargs.get("branch_ids"),
        margin_bands=kwargs.get("margin_bands"),
        include_cancelled=bool(kwargs.get("include_cancelled", False)),
        only_catalog_altered=bool(kwargs.get("only_catalog_altered", False)),
    )
    return analyze_pricing_from_records(
        _SYNTHETIC_PRODUCTS,
        _SYNTHETIC_ITEMS,
        _SYNTHETIC_INVOICES,
        pricing_filter=flt,
    )


def _fake_simulate_scenario(**kwargs):
    return simulate_price_scenario_from_records(
        _SYNTHETIC_PRODUCTS,
        _SYNTHETIC_ITEMS,
        _SYNTHETIC_INVOICES,
        product_ids=kwargs.get("product_ids"),
        price_delta_pct=kwargs.get("price_delta_pct", 0.0),
        cost_delta_pct=kwargs.get("cost_delta_pct", 0.0),
        elasticity=kwargs.get("elasticity", 0.0),
        date_from=kwargs.get("date_from"),
        date_to=kwargs.get("date_to"),
        branch_ids=kwargs.get("branch_ids"),
        include_cancelled=bool(kwargs.get("include_cancelled", False)),
    )


class TestDataLoadersUnit:
    """Verify schema enforcement, DSN redaction, and read-only metadata loader."""

    def test_safe_error_redacts_dsn_and_loader_enforces_analytics_schema(self):
        err = OperationalError(
            "SELECT 1",
            {},
            Exception("connect postgresql+psycopg2://hvia_user:SuperSecret123@localhost:5433/hvia failed"),
        )
        safe_msg = format_safe_db_error(err)
        assert "SuperSecret123" not in safe_msg
        assert "<redacted-dsn>" in safe_msg

        with pytest.raises(PermissionError, match="analytics"):
            load_filter_metadata_uncached(analytics_schema="raw")

        sess = MagicMock(spec=Session)
        sess.new = set()
        sess.dirty = set()
        sess.deleted = set()
        sess.in_transaction.return_value = False
        sess.get_bind.return_value.in_transaction.return_value = False
        empty_res = MagicMock()
        empty_res.mappings.return_value.first.return_value = {"min_date": None, "max_date": None}
        empty_res.mappings.return_value.all.return_value = []
        sess.execute.side_effect = [MagicMock(), empty_res, empty_res, empty_res, empty_res, empty_res]

        meta = load_filter_metadata_uncached(session=sess)
        assert meta["branches"] == []
        assert meta["categories"] == []
        sess.rollback.assert_called_once()


class TestExecutiveCommandPage:
    """AppTest coverage for P5-T02 (`dashboard/pages/1_executive_command.py`)."""

    def test_executive_command(self):
        exec_page = str(
            Path(__file__).resolve().parents[1] / "dashboard" / "pages" / "1_executive_command.py"
        )
        st.cache_data.clear()
        with (
            patch("dashboard.components.data_loaders.load_filter_metadata_uncached", return_value=_SYNTHETIC_META),
            patch("dashboard.components.data_loaders.compute_executive_kpis", side_effect=_fake_compute_executive_kpis),
        ):
            at = AppTest.from_file(exec_page, default_timeout=20).run()
            assert not at.exception
            assert len(at.metric) == 6
            # Net sales = (900 + 550) - 50 refund = 1,400.00 EGP; 2 orders
            assert at.metric[0].value == "1,400.00 EGP"
            assert at.metric[2].value == "2"
            assert not at.info  # Non-empty match -> no empty warning

            # Branch filter restricts KPIs cleanly (Branch #1 has 900 invoiced - 50 refund = 850.00 EGP, 1 order)
            branch_ms = at.sidebar.multiselect[0]
            branch_ms.select("فرع القاهرة (#1)").run()
            assert not at.exception
            assert at.metric[0].value == "850.00 EGP"
            assert at.metric[2].value == "1"

            # Toggle Daily -> Weekly trend granularity
            at.segmented_control[0].set_value("Weekly").run()
            assert not at.exception

            # 0-invoice date window inside valid bounds triggers friendly empty-state alert without crashing
            st.cache_data.clear()
            at.sidebar.date_input[0].set_value((date(2026, 2, 12), date(2026, 2, 15))).run()
            assert not at.exception
            assert at.metric[0].value == "0.00 EGP"
            assert at.metric[2].value == "0"
            assert len(at.info) >= 1

        # Simulated DatabaseQueryError renders friendly error banner without leaking DSN
        st.cache_data.clear()
        with patch(
            "dashboard.components.data_loaders.load_filter_metadata_uncached",
            side_effect=DatabaseQueryError("postgresql://u:secret@localhost:5433/db down"),
        ):
            at_err = AppTest.from_file(exec_page, default_timeout=15).run()
            assert not at_err.exception
            assert len(at_err.error) == 1
            assert "secret" not in at_err.error[0].value


class TestPricingProfitPage:
    """AppTest coverage for P5-T03 (`dashboard/pages/2_pricing_profit.py`)."""

    def test_pricing_profit(self):
        pricing_page = str(
            Path(__file__).resolve().parents[1] / "dashboard" / "pages" / "2_pricing_profit.py"
        )
        st.cache_data.clear()
        with (
            patch("dashboard.components.data_loaders.load_filter_metadata_uncached", return_value=_SYNTHETIC_META),
            patch("dashboard.components.data_loaders.analyze_pricing", side_effect=_fake_analyze_pricing),
            patch("dashboard.components.data_loaders.simulate_price_scenario", side_effect=_fake_simulate_scenario),
        ):
            at = AppTest.from_file(pricing_page, default_timeout=20).run()
            assert not at.exception
            # Zero-price SKU safely counted without division errors
            assert at.metric[0].value == "2"  # Total SKUs evaluated
            assert at.metric[1].value == "1"  # Altered SKU (#1: catalog 150 vs hist 100)
            assert at.metric[2].value == "1"  # Zero/invalid price SKU (#2)
            assert any("Historical Price Integrity" in (inf.title or "") for inf in at.info)

            # Baseline scenario at 0% change -> SKU #1 revenue = 10 * 150 = 1,500.00 EGP
            sim_rev_before = at.metric[4].value
            assert sim_rev_before == "1,500.00 EGP"

            # Adjust What-If Price slider (+20%) with elasticity 0.0 -> revenue recalculates to 1,800.00 EGP
            price_slider = next(s for s in at.slider if s.key == "pricing_sim_price_delta")
            elast_slider = next(s for s in at.slider if s.key == "pricing_sim_elasticity")
            elast_slider.set_value(0.0).run()
            price_slider.set_value(20.0).run()
            assert not at.exception
            assert at.metric[4].value == "1,800.00 EGP"

            # Switch diagnostic views (Full Catalog -> verify *100% margin display, Discount Impact)
            view_ctrl = next(c for c in at.segmented_control if c.key == "pricing_diagnostic_view")
            view_ctrl.set_value("Full Product Catalog").run()
            assert not at.exception
            cat_table = at.dataframe[0].value
            assert cat_table.loc[cat_table["sku"] == "SKU-001", "catalog_margin_pct"].iloc[0] == pytest.approx(60.0)
            view_ctrl.set_value("Discount Impact").run()
            assert not at.exception

            # Select canonical MarginBand subset ("High (≥40%)") via st.pills cleanly
            band_ctrl = next(w for w in at.sidebar.get("pills") if w.key == "pricing_margin_bands_filter")
            band_ctrl.set_value([MARGIN_BAND_HIGH]).run()
            assert not at.exception
            assert at.metric[0].value == "1"

            # Branch filter restricts What-If scenario quantities cleanly (Branch 2 has 0 sales of SKU #1 -> 1.0 fallback)
            branch_ms = at.sidebar.multiselect[0]
            branch_ms.select("فرع الإسكندرية (#2)").run()
            assert not at.exception
            sim_rev_metric = next(m for m in at.metric if "Simulated Revenue" in m.label)
            assert sim_rev_metric.value == "180.00 EGP"  # 1.0 unit fallback * 150 * 1.20 = 180.00 EGP

            # Reset filters clears both shared filters AND Pricing-owned catalog selections
            only_alt_toggle = next(t for t in at.sidebar.toggle if t.key == "pricing_only_altered_toggle")
            only_alt_toggle.set_value(True).run()
            reset_btn = next(b for b in at.sidebar.button if b.key == "pricing_reset_filters_btn")
            reset_btn.click().run()
            assert not at.exception
            assert at.session_state["pricing_categories_filter"] == []
            assert at.session_state["pricing_margin_bands_filter"] == []
            assert at.session_state["pricing_only_altered_toggle"] is False
            assert at.session_state["hvia_filter_date_range"] == (date(2026, 2, 1), date(2026, 2, 15))

    def test_pricing_chart_units_and_margin_pct_scaling(self):
        rep = _fake_analyze_pricing()
        band_fig = build_band_comparison_figure(rep)
        bases = {tr.name for tr in band_fig.data}
        assert "Catalog SKUs" in bases
        assert "Historical Invoice Lines" in bases

        scatter_fig = build_pricing_scatter_figure(rep)
        # SKU-001 has price=150, cost=60 -> 60.0% margin plotted above 40% reference
        assert float(scatter_fig.data[0].y[0]) == pytest.approx(60.0)


# ---------------------------------------------------------------------------
# P5-T04 (App 03 — Customer 360), P5-T05 (App 04 — Treasury), P5-T06 (App 05 — Forecast)
# ---------------------------------------------------------------------------
_SYNTHETIC_CUSTOMERS = [
    {"customer_id": 1, "is_duplicate_suspect": False, "archived": False},
    {"customer_id": 2, "is_duplicate_suspect": False, "archived": False},
    {"customer_id": 3, "is_duplicate_suspect": False, "archived": False},
    {"customer_id": 4, "is_duplicate_suspect": False, "archived": True},
]

_SYNTHETIC_CUST_INVOICES = [
    {
        "invoice_id": 201,
        "customer_id": 1,
        "branch_id": 1,
        "is_valid_order": True,
        "total": Decimal("1200.00"),
        "cairo_date": date(2026, 1, 5),
    },
    {
        "invoice_id": 202,
        "customer_id": 1,
        "branch_id": 1,
        "is_valid_order": True,
        "total": Decimal("1400.00"),
        "cairo_date": date(2026, 2, 10),
    },
    {
        "invoice_id": 203,
        "customer_id": 2,
        "branch_id": 2,
        "is_valid_order": True,
        "total": Decimal("550.00"),
        "cairo_date": date(2026, 2, 11),
    },
    {
        "invoice_id": 204,
        "customer_id": 3,
        "branch_id": 1,
        "is_valid_order": True,
        "total": Decimal("320.00"),
        "cairo_date": date(2026, 1, 15),
    },
    {
        "invoice_id": 205,
        "customer_id": 4,
        "branch_id": 1,
        "is_valid_order": True,
        "total": Decimal("250.00"),
        "cairo_date": date(2026, 2, 1),
    },
]

_SYNTHETIC_CUST_META = {
    **_SYNTHETIC_META,
    "min_date": date(2026, 1, 1),
    "max_date": date(2026, 2, 20),
}


def _fake_analyze_rfm(**kwargs):
    flt = CustomerRFMFilter(
        date_from=kwargs.get("date_from"),
        date_to=kwargs.get("date_to"),
        as_of_date=kwargs.get("as_of_date"),
        branch_ids=kwargs.get("branch_ids"),
        include_cancelled=bool(kwargs.get("include_cancelled", False)),
        include_archived=bool(kwargs.get("include_archived", False)),
        n_clusters=int(kwargs.get("n_clusters", 4)),
    )
    return analyze_rfm_from_records(
        customers=_SYNTHETIC_CUSTOMERS,
        invoices=_SYNTHETIC_CUST_INVOICES,
        rfm_filter=flt,
    )


def _fake_analyze_retention(**kwargs):
    flt = RetentionFilter(
        date_from=kwargs.get("date_from"),
        date_to=kwargs.get("date_to"),
        as_of_date=kwargs.get("as_of_date"),
        branch_ids=kwargs.get("branch_ids"),
        include_cancelled=bool(kwargs.get("include_cancelled", False)),
        include_archived=bool(kwargs.get("include_archived", False)),
    )
    return analyze_retention_from_records(
        customers=_SYNTHETIC_CUSTOMERS,
        invoices=_SYNTHETIC_CUST_INVOICES,
        retention_filter=flt,
    )


class TestCustomer360Page:
    """AppTest coverage for P5-T04 (`dashboard/pages/3_customer_360.py`)."""

    def test_customer_360(self):
        page_path = str(
            Path(__file__).resolve().parents[1] / "dashboard" / "pages" / "3_customer_360.py"
        )
        st.cache_data.clear()
        with (
            patch("dashboard.components.data_loaders.load_filter_metadata_uncached", return_value=_SYNTHETIC_CUST_META),
            patch("dashboard.components.data_loaders.analyze_rfm", side_effect=_fake_analyze_rfm),
            patch("dashboard.components.data_loaders.analyze_retention", side_effect=_fake_analyze_retention),
        ):
            at = AppTest.from_file(page_path, default_timeout=20).run()
            assert not at.exception
            # Archived customer #4 excluded by default -> 3 scored customers
            assert at.metric[0].value == "3"
            # Repeat rate = 1/3 = 33.33%
            assert at.metric[1].value == "33.33%"
            # Non-PII customer drill-down selectbox emits Customer #<id>
            cust_sb = next(sb for sb in at.selectbox if sb.key == "cust360_drill_select")
            assert all(str(opt).startswith("Customer #") for opt in cust_sb.options)
            assert any("Next Best Action" in (inf.title or "") for inf in at.info)

            # Switch cohort heatmap granularity to Weekly cleanly
            gran_ctrl = next(c for c in at.segmented_control if c.key == "cust360_cohort_granularity")
            gran_ctrl.set_value("Weekly").run()
            assert not at.exception

            # Toggle archived customers -> 4 scored customers
            arch_toggle = next(t for t in at.sidebar.toggle if t.key == "cust360_include_archived")
            arch_toggle.set_value(True).run()
            assert not at.exception
            assert at.metric[0].value == "4"

            # Filter segment pills dynamically narrows the customer table without crashing
            ret_rep = _fake_analyze_retention(include_archived=True)
            available_segs = list(dict.fromkeys(ret_rep.customer_retention_df()["rfm_segment"].tolist()))
            seg_pills = next(w for w in at.get("pills") if w.key == "cust360_segments")
            seg_pills.set_value([available_segs[0]]).run()
            assert not at.exception
            assert len(at.dataframe[0].value) >= 1

        # DB failure emits sanitized banner without DSN secrets
        st.cache_data.clear()
        with patch(
            "dashboard.components.data_loaders.load_filter_metadata_uncached",
            side_effect=DatabaseQueryError("postgresql://u:secret@localhost:5433/db failed"),
        ):
            at_err = AppTest.from_file(page_path, default_timeout=15).run()
            assert not at_err.exception
            assert len(at_err.error) == 1
            assert "secret" not in at_err.error[0].value

    def test_customer_360_figure_builders(self):
        rfm_rep = _fake_analyze_rfm()
        ret_rep = _fake_analyze_retention()
        assert len(build_rfm_treemap_figure(rfm_rep).data) == 1
        assert len(build_rfm_scatter_figure(rfm_rep.customers_df()).data) >= 1
        assert len(build_cohort_retention_heatmap(ret_rep, granularity="monthly").data) == 1
        assert len(build_cohort_retention_heatmap(ret_rep, granularity="weekly").data) == 1
        nba_fig = build_nba_bar_figure(ret_rep)
        assert len(nba_fig.data) == 1
        assert sum(float(v) for v in nba_fig.data[0].x) > 0


_SYNTHETIC_TREASURY_INVOICES = [
    {
        "invoice_id": 301,
        "branch_id": 1,
        "is_valid_order": True,
        "total": Decimal("1000.00"),
        "paid_amount": Decimal("1000.00"),
        "remaining_amount": Decimal("0.00"),
        "cairo_date": date(2026, 2, 1),
    },
    {
        "invoice_id": 302,
        "branch_id": 2,
        "is_valid_order": True,
        "total": Decimal("500.00"),
        "paid_amount": Decimal("500.00"),
        "remaining_amount": Decimal("0.00"),
        "cairo_date": date(2026, 2, 3),
    },
]

_SYNTHETIC_TREASURY_PAYMENTS = [
    {
        "payment_id": 11,
        "invoice_id": 301,
        "branch_id": 1,
        "amount": Decimal("1000.00"),
        "method": "cash",
        "has_proof": True,
        "cairo_date": date(2026, 2, 1),
    },
    {
        "payment_id": 12,
        "invoice_id": 302,
        "branch_id": 2,
        "amount": Decimal("350.00"),  # 150.00 invoice_payment_mismatch + missing proof
        "method": "card",
        "has_proof": False,
        "cairo_date": date(2026, 2, 3),
    },
]

_SYNTHETIC_TREASURY_MOVEMENTS = [
    {
        "movement_id": 1,
        "source_table": "treasury_additions",
        "source_pk": 1,
        "branch_id": 1,
        "amount": Decimal("500.00"),
        "method": "cash",
        "direction": "IN",
        "cairo_date": date(2026, 2, 1),
    },
    {
        "movement_id": 2,
        "source_table": "payments",
        "source_pk": 11,
        "invoice_id": 301,
        "branch_id": 1,
        "amount": Decimal("1000.00"),
        "method": "cash",
        "direction": "IN",
        "cairo_date": date(2026, 2, 1),
    },
    {
        "movement_id": 3,
        "source_table": "payments",
        "source_pk": 12,
        "invoice_id": 302,
        "branch_id": 2,
        "amount": Decimal("350.00"),
        "method": "card",
        "direction": "IN",
        "cairo_date": date(2026, 2, 3),
    },
    {
        "movement_id": 4,
        "source_table": "partner_transactions",
        "source_pk": 1,
        "branch_id": 1,
        "amount": Decimal("400.00"),
        "method": "bank",
        "transaction_type": "deposit",
        "direction": "IN",
        "cairo_date": date(2026, 2, 4),
    },
    {
        "movement_id": 5,
        "source_table": "partner_transactions",
        "source_pk": 2,
        "branch_id": 1,
        "amount": Decimal("100.00"),
        "method": "bank",
        "transaction_type": "withdrawal",
        "direction": "OUT",
        "cairo_date": date(2026, 2, 5),
    },
    {
        "movement_id": 6,
        "source_table": "expenses",
        "source_pk": 1,
        "branch_id": 2,
        "amount": Decimal("200.00"),
        "method": "cash",
        "direction": "OUT",
        "cairo_date": date(2026, 2, 6),
    },
    {
        "movement_id": 7,
        "source_table": "supplier_payments",
        "source_pk": 1,
        "branch_id": 1,
        "amount": Decimal("150.00"),
        "method": "cash",
        "direction": "OUT",
        "cairo_date": date(2026, 2, 7),
    },
]


def _fake_analyze_treasury(**kwargs):
    flt = TreasuryFilter(
        date_from=kwargs.get("date_from"),
        date_to=kwargs.get("date_to"),
        branch_ids=kwargs.get("branch_ids"),
        methods=kwargs.get("methods"),
        include_cancelled=bool(kwargs.get("include_cancelled", False)),
    )
    return analyze_treasury_from_records(
        branches=_SYNTHETIC_BRANCHES,
        invoices=_SYNTHETIC_TREASURY_INVOICES,
        payments=_SYNTHETIC_TREASURY_PAYMENTS,
        movements=_SYNTHETIC_TREASURY_MOVEMENTS,
        reconciliation_payments=_SYNTHETIC_TREASURY_PAYMENTS,
        treasury_filter=flt,
    )


class TestTreasuryReconPage:
    """AppTest coverage for P5-T05 (`dashboard/pages/4_treasury_recon.py`)."""

    def test_treasury_recon(self):
        page_path = str(
            Path(__file__).resolve().parents[1] / "dashboard" / "pages" / "4_treasury_recon.py"
        )
        st.cache_data.clear()
        with (
            patch("dashboard.components.data_loaders.load_filter_metadata_uncached", return_value=_SYNTHETIC_META),
            patch("dashboard.components.data_loaders.analyze_treasury", side_effect=_fake_analyze_treasury),
        ):
            at = AppTest.from_file(page_path, default_timeout=20).run()
            assert not at.exception
            # Explicit training-dataset alteration notice displayed
            assert any("Training-Dataset" in (inf.title or "") for inf in at.info)
            # Net Cash = 500 + 1350 + (400 - 100) - 0 - 200 - 150 = 1,800.00 EGP
            assert at.metric[0].value == "1,800.00 EGP"
            # 1 mismatched invoice (#302: payment mismatch + missing proof)
            assert at.metric[3].value == "1"

            # Filter reconciliation drill-down table to discrepancy category only
            cat_pills = next(w for w in at.get("pills") if w.key == "treasury_recon_categories")
            cat_pills.set_value(["invoice_payment_mismatch"]).run()
            assert not at.exception
            filtered_df = at.dataframe[-1].value
            assert len(filtered_df) == 1
            assert int(filtered_df.iloc[0]["invoice_id"]) == 302

            # Empty category slice handles empty state gracefully
            cat_pills.set_value(["orphan_refund"]).run()
            assert not at.exception
            assert any("No matching audit rows" in (inf.title or "") for inf in at.info)

    def test_treasury_excel_totals_match_engine(self):
        rep = _fake_analyze_treasury()
        assert len(build_treasury_waterfall_figure(rep.accounting_summary).data) == 1
        assert len(build_treasury_branch_figure(rep).data) == 1
        mismatch_fig = build_mismatch_breakdown_figure(rep)
        assert len(mismatch_fig.data) == 1
        assert mismatch_fig.data[0].type == "bar"
        assert sum(float(v) for v in mismatch_fig.data[0].x) == pytest.approx(1.0)
        assert mismatch_fig.data[0].marker.color == "#DC2626"
        filtered = filter_reconciliation_rows(rep.reconciliation_report_df(), ["invoice_payment_mismatch"])
        assert len(filtered) == 1

        xlsx_bytes = dataframes_to_excel_bytes(
            {
                "Accounting_Summary": rep.accounting_summary_df(),
                "Reconciliation_All": rep.reconciliation_report_df(),
            }
        )
        wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=True)
        ws = wb["Accounting_Summary"]
        headers = [ws.cell(1, c).value for c in range(1, ws.max_column + 1)]
        row_vals = {h: ws.cell(2, i + 1).value for i, h in enumerate(headers)}
        assert float(row_vals["net_cash"]) == pytest.approx(float(rep.accounting_summary.net_cash))
        assert float(row_vals["partner_net_total"]) == pytest.approx(300.0)


def _build_synthetic_forecast_series():
    start = date(2026, 1, 1)
    cal_dates = [{"calendar_date": start + timedelta(days=i)} for i in range(21)]
    invoices = []
    for i in range(21):
        d = start + timedelta(days=i)
        amt = Decimal("15000.00") if i == 15 else Decimal(str(400 + (i % 7) * 50))
        invoices.append(
            {
                "invoice_id": 500 + i,
                "branch_id": 1 if i % 2 == 0 else 2,
                "is_valid_order": True,
                "total": amt,
                "discount_amount": Decimal("0.00"),
                "cairo_date": d,
            }
        )
    return cal_dates, invoices


_SYNTHETIC_FC_DATES, _SYNTHETIC_FC_INVOICES = _build_synthetic_forecast_series()
_SYNTHETIC_FC_META = {
    **_SYNTHETIC_META,
    "min_date": date(2026, 1, 1),
    "max_date": date(2026, 1, 21),
}


def _fake_generate_forecast(**kwargs):
    flt = ForecastFilter(
        date_from=kwargs.get("date_from"),
        date_to=kwargs.get("date_to"),
        branch_ids=kwargs.get("branch_ids"),
        metric=kwargs.get("metric", "net_sales"),
        horizon_days=int(kwargs.get("horizon_days", 7)),
        include_cancelled=bool(kwargs.get("include_cancelled", False)),
        clamp_non_negative=bool(kwargs.get("clamp_non_negative", True)),
    )
    return forecast_from_records(
        invoices=_SYNTHETIC_FC_INVOICES,
        calendar_dates=_SYNTHETIC_FC_DATES,
        forecast_filter=flt,
    )


def _fake_detect_anomalies(**kwargs):
    flt = AnomalyFilter(
        date_from=kwargs.get("date_from"),
        date_to=kwargs.get("date_to"),
        branch_ids=kwargs.get("branch_ids"),
        metric=kwargs.get("metric", "net_sales"),
        z_threshold=float(kwargs.get("z_threshold", 3.0)),
        include_cancelled=bool(kwargs.get("include_cancelled", False)),
    )
    return detect_anomalies_from_records(
        invoices=_SYNTHETIC_FC_INVOICES,
        calendar_dates=_SYNTHETIC_FC_DATES,
        anomaly_filter=flt,
    )


class TestForecastingPage:
    """AppTest coverage for P5-T06 (`dashboard/pages/5_forecasting.py`)."""

    def test_forecasting(self):
        page_path = str(
            Path(__file__).resolve().parents[1] / "dashboard" / "pages" / "5_forecasting.py"
        )
        st.cache_data.clear()
        with (
            patch("dashboard.components.data_loaders.load_filter_metadata_uncached", return_value=_SYNTHETIC_FC_META),
            patch("dashboard.components.data_loaders.generate_forecast", side_effect=_fake_generate_forecast),
            patch("dashboard.components.data_loaders.detect_anomalies", side_effect=_fake_detect_anomalies),
        ):
            at = AppTest.from_file(page_path, default_timeout=25).run()
            assert not at.exception
            # < 90-day trust warning banner prominently displayed
            assert any("90-Day" in (w.title or "") for w in at.warning)
            assert at.metric[1].value == "21"
            assert "7d Forecast Total" in at.metric[2].label
            # Spike day (15000 EGP) + outlier invoice triggers >= 1 alert
            assert int(at.metric[3].value) >= 1

            # Horizon slider switch from 7 -> 14 updates forecast output rows & KPI label
            horizon_slider = next(s for s in at.sidebar.slider if s.key == "fc_horizon_days")
            horizon_slider.set_value(14).run()
            assert not at.exception
            assert "14d Forecast Total" in at.metric[2].label

            # Decomposition tabs (Trend -> Seasonal -> Residual) switch cleanly
            decomp_ctrl = next(c for c in at.segmented_control if c.key == "fc_decomp_component")
            decomp_ctrl.set_value("Seasonal").run()
            decomp_ctrl.set_value("Residual").run()
            assert not at.exception

            # Metric selector switch to order_count updates forecast units cleanly
            metric_sb = next(sb for sb in at.sidebar.selectbox if sb.key == "fc_metric_choice")
            metric_sb.set_value("order_count").run()
            assert not at.exception
            assert "EGP" not in at.metric[2].value

        # DB failure emits sanitized banner without leaking DSN
        st.cache_data.clear()
        with patch(
            "dashboard.components.data_loaders.load_filter_metadata_uncached",
            side_effect=DatabaseQueryError("postgresql://u:secret@localhost:5433/db failed"),
        ):
            at_err = AppTest.from_file(page_path, default_timeout=15).run()
            assert not at_err.exception
            assert len(at_err.error) == 1
            assert "secret" not in at_err.error[0].value

    def test_forecast_and_anomaly_figures(self):
        fc_rep = _fake_generate_forecast(horizon_days=7)
        anom_rep = _fake_detect_anomalies()
        fan_fig = build_forecast_fan_figure(fc_rep, anom_rep)
        trace_names = {tr.name for tr in fan_fig.data}
        assert "Observed Actual" in trace_names
        assert "Forecast (yhat)" in trace_names
        assert "95% Prediction Interval" in trace_names
        assert len(build_decomposition_figure(fc_rep, component="trend").data) == 1
        assert len(build_decomposition_figure(fc_rep, component="seasonal").data) == 1
        assert len(build_decomposition_figure(fc_rep, component="residual").data) == 1
        assert build_anomaly_timeline_figure(anom_rep) is not None

        alerts_export_df = prepare_alerts_export_df(anom_rep.alerts_df())
        assert not alerts_export_df.empty
        xlsx_bytes = dataframes_to_excel_bytes({"Daily_Anomalies": alerts_export_df})
        wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=True)
        ws = wb["Daily_Anomalies"]
        assert ws.max_row >= 2
