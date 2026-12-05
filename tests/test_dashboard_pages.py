# tests/test_dashboard_pages.py
"""
Tests for P5-T02 (App 01 — Executive Command) & P5-T03 (App 02 — Pricing & Profit Lab).

Uses `st.testing.v1.AppTest.from_file` backed by deterministic Phase 4 calculation
engines (`compute_kpis_from_records`, `analyze_pricing_from_records`,
`simulate_price_scenario_from_records`) and also checks schema guards, DB error
boundaries (zero DSN leakage), zero-price SKU safety, empty windows, and slider
recalculation.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import streamlit as st
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from streamlit.testing.v1 import AppTest

from analytics.kpis import KPIFilter, compute_kpis_from_records
from analytics.pricing import (
    MARGIN_BAND_HIGH,
    PricingFilter,
    analyze_pricing_from_records,
    simulate_price_scenario_from_records,
)
from dashboard.components.data_loaders import (
    format_safe_db_error,
    load_filter_metadata_uncached,
)
from dashboard.components.page_helpers import (
    build_band_comparison_figure,
    build_pricing_scatter_figure,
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
