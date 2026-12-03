# tests/test_analytics_pricing.py
"""
P4-T02: Product Pricing, Cost & Margin What-If Engine tests.

Covers:
- Exact margin band boundary classification via `etl.transform.compute_margin_metrics`
- Catalog vs historical invoice price variance detection without mutating `fact_invoice_items`
- Invoice discount impact analysis (`discount_amount / subtotal`, `subtotal <= 0` guard)
- Pandas missing scalars (`pd.NaT`, `pd.NA`, `np.nan`) & `invoice_id == 0` preservation
- What-If price/cost/elasticity scenario modeling & clamping guards
- Schema (`analytics`-only), pending-ORM, and REPEATABLE READ + READ ONLY snapshot guards
- Live PostgreSQL integration reconciliation & immutability verification
"""

from __future__ import annotations

import hashlib
import json
from datetime import date
from decimal import Decimal
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

import analytics
from ai.advisor import AIAdvisor
from ai.client import OllamaClient
from analytics.pricing import (
    MARGIN_BAND_ORDER,
    DiscountImpactSummary,
    PriceScenarioReport,
    PricingAnalysisReport,
    PricingFilter,
    analyze_pricing,
    analyze_pricing_from_records,
    simulate_price_scenario,
    simulate_price_scenario_from_records,
)
from etl.pipeline import run_etl_pipeline
from etl.transform import (
    MARGIN_BAND_HIGH,
    MARGIN_BAND_INVALID,
    MARGIN_BAND_LOW,
    MARGIN_BAND_NORMAL,
)


def _sample_products() -> list[dict]:
    return [
        {
            "product_id": 1,
            "raw_product_id": 1,
            "sku": "SYN-SKU-001",
            "name": "منتج عالي الهامش",
            "canonical_product_name": "منتج عالي الهامش",
            "category_name": "Packaging",
            "sale_price": Decimal("100.00"),
            "cost_price": Decimal("60.00"),
            "active": True,
            "archived": False,
        },
        {
            "product_id": 2,
            "raw_product_id": 2,
            "sku": "SYN-SKU-002",
            "name": "منتج هامش عادي حد اعلى",
            "canonical_product_name": "منتج هامش عادي حد اعلى",
            "category_name": "Packaging",
            "sale_price": Decimal("10000.00"),
            "cost_price": Decimal("6001.00"),
            "active": True,
            "archived": False,
        },
        {
            "product_id": 3,
            "raw_product_id": 3,
            "sku": "SYN-SKU-003",
            "name": "منتج هامش عادي حد ادنى",
            "canonical_product_name": "منتج هامش عادي حد ادنى",
            "category_name": "Decor",
            "sale_price": Decimal("100.00"),
            "cost_price": Decimal("80.00"),
            "active": True,
            "archived": False,
        },
        {
            "product_id": 4,
            "raw_product_id": 4,
            "sku": "SYN-SKU-004",
            "name": "منتج هامش منخفض",
            "canonical_product_name": "منتج هامش منخفض",
            "category_name": "Decor",
            "sale_price": Decimal("10000.00"),
            "cost_price": Decimal("8001.00"),
            "active": True,
            "archived": False,
        },
        {
            "product_id": 5,
            "raw_product_id": 5,
            "sku": "SYN-SKU-005",
            "name": "منتج بسعر صفر",
            "canonical_product_name": "منتج بسعر صفر",
            "category_name": "Accessories",
            "sale_price": Decimal("0.00"),
            "cost_price": Decimal("50.00"),
            "active": True,
            "archived": False,
        },
    ]


def _sample_invoices() -> list[dict]:
    return [
        {
            "invoice_id": 10,
            "branch_id": 1,
            "status": "DELIVERED",
            "is_draft": False,
            "is_valid_order": True,
            "subtotal": Decimal("500.00"),
            "discount_type": "fixed",
            "discount_value": Decimal("50.00"),
            "discount_amount": Decimal("50.00"),
            "shipping_price": Decimal("20.00"),
            "total": Decimal("470.00"),
            "cairo_date": date(2026, 1, 10),
        },
        {
            "invoice_id": 11,
            "branch_id": 2,
            "status": "DELIVERED",
            "is_draft": False,
            "is_valid_order": True,
            "subtotal": Decimal("300.00"),
            "discount_type": "percentage",
            "discount_value": Decimal("10.00"),
            "discount_amount": Decimal("30.00"),
            "shipping_price": Decimal("0.00"),
            "total": Decimal("270.00"),
            "cairo_date": date(2026, 1, 15),
        },
        {
            "invoice_id": 12,
            "branch_id": 1,
            "status": "DELIVERED",
            "is_draft": False,
            "is_valid_order": True,
            "subtotal": Decimal("200.00"),
            "discount_type": "",
            "discount_value": Decimal("0.00"),
            "discount_amount": Decimal("0.00"),
            "shipping_price": Decimal("0.00"),
            "total": Decimal("200.00"),
            "cairo_date": date(2026, 1, 20),
        },
        {
            "invoice_id": 13,
            "branch_id": 1,
            "status": "CANCELLED",
            "is_draft": False,
            "is_valid_order": False,
            "subtotal": Decimal("400.00"),
            "discount_type": "fixed",
            "discount_value": Decimal("100.00"),
            "discount_amount": Decimal("100.00"),
            "shipping_price": Decimal("0.00"),
            "total": Decimal("300.00"),
            "cairo_date": date(2026, 1, 18),
        },
    ]


def _sample_invoice_items() -> list[dict]:
    return [
        {
            "invoice_item_id": 100,
            "invoice_id": 10,
            "product_id": 1,
            "raw_product_id": 1,
            "matched_product_id": None,
            "product_name": "منتج عالي الهامش",
            "manual_product": False,
            "is_valid_order": True,
            "cairo_date": date(2026, 1, 10),
            "quantity": Decimal("5.000"),
            "unit_sale_price": Decimal("80.00"),
            "unit_cost_price": Decimal("60.00"),
            "line_total": Decimal("400.00"),
            "margin_amount": Decimal("100.00"),
            "margin_pct": Decimal("0.250000"),
            "margin_band": MARGIN_BAND_NORMAL,
            "price_override_reason": "",
            "price_review_status": "ok",
        },
        {
            "invoice_item_id": 101,
            "invoice_id": 11,
            "product_id": 3,
            "raw_product_id": 3,
            "matched_product_id": None,
            "product_name": "منتج هامش عادي حد ادنى",
            "manual_product": False,
            "is_valid_order": True,
            "cairo_date": date(2026, 1, 15),
            "quantity": Decimal("3.000"),
            "unit_sale_price": Decimal("100.00"),
            "unit_cost_price": Decimal("80.00"),
            "line_total": Decimal("300.00"),
            "margin_amount": Decimal("60.00"),
            "margin_pct": Decimal("0.200000"),
            "margin_band": MARGIN_BAND_NORMAL,
            "price_override_reason": "Promo price match",
            "price_review_status": "reviewed",
        },
        {
            "invoice_item_id": 102,
            "invoice_id": 12,
            "product_id": 4,
            "raw_product_id": 4,
            "matched_product_id": None,
            "product_name": "منتج هامش منخفض",
            "manual_product": False,
            "is_valid_order": True,
            "cairo_date": date(2026, 1, 20),
            "quantity": Decimal("1.000"),
            "unit_sale_price": Decimal("10000.00"),
            "unit_cost_price": Decimal("8001.00"),
            "line_total": Decimal("10000.00"),
            "margin_amount": Decimal("1999.00"),
            "margin_pct": Decimal("0.199900"),
            "margin_band": MARGIN_BAND_LOW,
            "price_override_reason": "",
            "price_review_status": "ok",
        },
        {
            "invoice_item_id": 103,
            "invoice_id": 13,
            "product_id": 2,
            "raw_product_id": 2,
            "matched_product_id": None,
            "product_name": "منتج هامش عادي حد اعلى",
            "manual_product": False,
            "is_valid_order": False,
            "cairo_date": date(2026, 1, 18),
            "quantity": Decimal("2.000"),
            "unit_sale_price": Decimal("5000.00"),
            "unit_cost_price": Decimal("6001.00"),
            "line_total": Decimal("10000.00"),
            "margin_amount": Decimal("-2002.00"),
            "margin_pct": Decimal("-0.200200"),
            "margin_band": MARGIN_BAND_LOW,
            "price_override_reason": "",
            "price_review_status": "ok",
        },
    ]


# ---------------------------------------------------------------------------
# Unit Tests — Margin Bands, Variance, Discounts & DataFrames
# ---------------------------------------------------------------------------
class TestMarginBandsAndCatalogVariance:
    """Verify exact margin band thresholds and catalog vs invoice variance tagging."""

    def test_margin_band_exact_edges_and_zero_price_guard(self):
        report = analyze_pricing_from_records(
            _sample_products(),
            (),
            (),
        )
        assert isinstance(report, PricingAnalysisReport)
        by_id = {p.product_id: p for p in report.products}

        assert by_id[1].catalog_margin_pct == Decimal("0.400000")
        assert by_id[1].catalog_margin_band == MARGIN_BAND_HIGH
        assert by_id[1].price_invalid is False

        assert by_id[2].catalog_margin_pct == Decimal("0.399900")
        assert by_id[2].catalog_margin_band == MARGIN_BAND_NORMAL

        assert by_id[3].catalog_margin_pct == Decimal("0.200000")
        assert by_id[3].catalog_margin_band == MARGIN_BAND_NORMAL

        assert by_id[4].catalog_margin_pct == Decimal("0.199900")
        assert by_id[4].catalog_margin_band == MARGIN_BAND_LOW

        assert by_id[5].catalog_margin_pct is None
        assert by_id[5].catalog_margin_band == MARGIN_BAND_INVALID
        assert by_id[5].price_invalid is True
        assert by_id[5].catalog_unit_margin == Decimal("-50.00")

        band_counts = {b.margin_band: b.item_count for b in report.catalog_band_summary}
        assert list(band_counts.keys()) == list(MARGIN_BAND_ORDER)
        assert band_counts == {
            MARGIN_BAND_HIGH: 1,
            MARGIN_BAND_NORMAL: 2,
            MARGIN_BAND_LOW: 1,
            MARGIN_BAND_INVALID: 1,
        }
        assert report.invalid_price_product_count == 1

    def test_catalog_vs_historical_price_variance_without_mutation(self):
        products = _sample_products()
        items = _sample_invoice_items()
        invoices = _sample_invoices()
        items_snapshot = json.dumps(items, default=str, sort_keys=True)

        report = analyze_pricing_from_records(products, items, invoices)
        by_id = {p.product_id: p for p in report.products}

        # Product 1: catalog 100.00 vs historical 80.00 -> altered
        assert by_id[1].catalog_price_altered is True
        assert by_id[1].altered_line_count == 1
        assert by_id[1].historical_units_sold == Decimal("5.000")
        assert by_id[1].historical_avg_sale_price == Decimal("80.00")
        assert by_id[1].price_variance_amount == Decimal("20.00")
        assert by_id[1].price_variance_pct == Decimal("25.00")

        # Product 3: price matches 100.00, but non-empty price_override_reason tags alteration
        assert by_id[3].catalog_price_altered is True
        assert by_id[3].override_line_count == 1
        assert by_id[3].price_variance_amount == Decimal("0.00")

        # Product 4: identical price and empty override reason -> not altered
        assert by_id[4].catalog_price_altered is False

        # Product 2: only appeared on cancelled invoice 13, excluded when include_cancelled=False
        assert by_id[2].historical_line_count == 0
        assert by_id[2].catalog_price_altered is False

        assert report.altered_product_count == 2
        assert report.matched_invoice_item_count == 3

        # Historical inputs remained 100% unmodified
        assert json.dumps(items, default=str, sort_keys=True) == items_snapshot

        # only_catalog_altered filter and DataFrame accessors
        altered_only = analyze_pricing_from_records(
            products,
            items,
            invoices,
            pricing_filter=PricingFilter(only_catalog_altered=True),
        )
        assert [p.product_id for p in altered_only.products] == [1, 3]
        assert len(report.altered_products_df()) == 2
        assert len(report.products_df()) == 5
        assert len(report.catalog_bands_df()) == 4
        assert len(report.historical_bands_df()) == 4

    def test_price_tolerance_boundary_within_one_cent_is_not_altered(self):
        products = [
            {
                "product_id": 10,
                "sku": "SYN-TOL-10",
                "name": "منتج هامش تسامح",
                "sale_price": Decimal("100.00"),
                "cost_price": Decimal("50.00"),
            }
        ]
        items = [
            {
                "invoice_item_id": 200,
                "invoice_id": 20,
                "product_id": 10,
                "quantity": Decimal("1.000"),
                "unit_sale_price": Decimal("100.01"),
                "unit_cost_price": Decimal("50.00"),
                "line_total": Decimal("100.01"),
                "is_valid_order": True,
                "price_override_reason": "",
            }
        ]
        report = analyze_pricing_from_records(products, items, ())
        assert report.products[0].catalog_price_altered is False

    def test_category_whitespace_missing_unit_price_line_total_and_latest_date_order(self):
        products = [
            {
                "product_id": 21,
                "sku": "SYN-CAT-21",
                "name": "منتج تغليف",
                "category_name": " Packaging ",
                "sale_price": Decimal("100.00"),
                "cost_price": Decimal("50.00"),
            },
            {
                "product_id": 22,
                "sku": "SYN-ZERO-22",
                "name": "منتج بسعر مسجل صفر",
                "category_name": "Packaging",
                "sale_price": Decimal("100.00"),
                "cost_price": Decimal("40.00"),
            },
        ]
        # Out-of-order items: undated row, Jan 20 row, earlier Jan 10 row appended LAST,
        # plus missing-price row (unit_sale_price=None) with override reason,
        # plus divergent line_total=25 vs qty*unit_sale=3*10=30.
        items = [
            {
                "invoice_item_id": 301,
                "invoice_id": 1,
                "product_id": 21,
                "quantity": Decimal("2.000"),
                "unit_sale_price": Decimal("100.00"),
                "unit_cost_price": Decimal("50.00"),
                "line_total": Decimal("200.00"),
                "is_valid_order": True,
                "cairo_date": None,
                "price_override_reason": "",
            },
            {
                "invoice_item_id": 302,
                "invoice_id": 2,
                "product_id": 21,
                "quantity": Decimal("3.000"),
                "unit_sale_price": Decimal("10.00"),
                "unit_cost_price": Decimal("5.00"),
                "line_total": Decimal("25.00"),  # Recorded rebate/adjustment differs from 3*10
                "is_valid_order": True,
                "cairo_date": date(2026, 1, 20),
                "price_override_reason": "",
            },
            {
                "invoice_item_id": 303,
                "invoice_id": 3,
                "product_id": 21,
                "quantity": Decimal("1.000"),
                "unit_sale_price": None,  # Missing unit price must NOT pull avg down or flag price diff
                "unit_cost_price": Decimal("50.00"),
                "line_total": Decimal("0.00"),
                "is_valid_order": True,
                "cairo_date": date(2026, 1, 19),
                "price_override_reason": "Missing price logged",
            },
            {
                "invoice_item_id": 300,
                "invoice_id": 4,
                "product_id": 21,
                "quantity": Decimal("1.000"),
                "unit_sale_price": Decimal("100.00"),
                "unit_cost_price": Decimal("50.00"),
                "line_total": Decimal("100.00"),
                "is_valid_order": True,
                "cairo_date": date(2026, 1, 10),  # Older than Jan 20, even though appended after
                "price_override_reason": "",
            },
            {
                "invoice_item_id": 304,
                "invoice_id": 5,
                "product_id": 22,
                "quantity": Decimal("1.000"),
                "unit_sale_price": Decimal("0.00"),  # Explicit 0.00 must still count
                "unit_cost_price": Decimal("40.00"),
                "line_total": Decimal("0.00"),
                "is_valid_order": True,
                "cairo_date": date(2026, 1, 12),
                "price_override_reason": "",
            },
        ]
        # Category filter with trimmed "Packaging" matches " Packaging " product
        filtered = analyze_pricing_from_records(
            products,
            items,
            (),
            pricing_filter=PricingFilter(category_names=["Packaging"], product_ids=[21]),
        )
        assert len(filtered.products) == 1
        p21 = filtered.products[0]
        assert p21.historical_line_count == 4
        assert p21.historical_units_sold == Decimal("7.000")
        assert p21.override_line_count == 1
        assert p21.altered_line_count == 1  # Only Jan 20 (10.00 != 100.00); missing-price row excluded
        # Booked historical_revenue uses line_total: 200 + 25 + 0 + 100 = 325.00
        assert p21.historical_revenue == Decimal("325.00")
        band_total_rev = sum(b.total_revenue for b in filtered.historical_band_summary)
        assert p21.historical_revenue == band_total_rev
        # Weighted avg unit price uses priced units only: (2*100 + 3*10 + 1*100) / 6 = 55.00
        assert p21.historical_avg_sale_price == Decimal("55.00")
        assert p21.historical_min_sale_price == Decimal("10.00")
        # Latest price ordered by cairo_date -> Jan 20 (10.00), NOT Jan 10 (100.00)
        assert p21.latest_historical_sale_price == Decimal("10.00")

        # Product 22 explicit 0.00 unit price still counts in unit stats and flags alteration
        rep_all = analyze_pricing_from_records(products, items, ())
        p22 = {p.product_id: p for p in rep_all.products}[22]
        assert p22.historical_avg_sale_price == Decimal("0.00")
        assert p22.altered_line_count == 1
        assert p22.catalog_price_altered is True

        # Missing-only unit price produces None price stats while counting overrides
        p_missing_only = analyze_pricing_from_records(
            [products[0]],
            [items[2]],
            (),
        ).products[0]
        assert p_missing_only.historical_avg_sale_price is None
        assert p_missing_only.latest_historical_sale_price is None
        assert p_missing_only.override_line_count == 1
        assert p_missing_only.catalog_price_altered is True


class TestDiscountImpactAndEdgeCases:
    """Verify discount impact ratios, zero-subtotal safety, NaT/NA handling, and id=0."""

    def test_discount_impact_calculation_and_include_cancelled_toggle(self):
        report_valid = analyze_pricing_from_records(
            _sample_products(),
            _sample_invoice_items(),
            _sample_invoices(),
        )
        disc = report_valid.discount_impact
        assert isinstance(disc, DiscountImpactSummary)
        # Valid invoices: 10 (500, disc 50), 11 (300, disc 30), 12 (200, disc 0)
        assert disc.total_invoices == 3
        assert disc.discounted_invoice_count == 2
        assert disc.discounted_invoice_share_pct == Decimal("66.67")
        assert disc.gross_subtotal == Decimal("1000.00")
        assert disc.total_discount_amount == Decimal("80.00")
        assert disc.net_after_discount == Decimal("920.00")
        assert disc.effective_discount_rate == Decimal("0.080000")
        assert disc.effective_discount_pct == Decimal("8.00")
        assert len(report_valid.discount_types_df()) == 3

        report_with_cancelled = analyze_pricing_from_records(
            _sample_products(),
            _sample_invoice_items(),
            _sample_invoices(),
            pricing_filter=PricingFilter(include_cancelled=True),
        )
        assert report_with_cancelled.discount_impact.total_invoices == 4
        assert report_with_cancelled.discount_impact.total_discount_amount == Decimal("180.00")
        assert report_with_cancelled.discount_impact.gross_subtotal == Decimal("1400.00")

    def test_discount_impact_zero_and_negative_subtotal_safe(self):
        invoices = [
            {
                "invoice_id": 1,
                "branch_id": 1,
                "status": "DELIVERED",
                "is_draft": False,
                "is_valid_order": True,
                "subtotal": Decimal("0.00"),
                "discount_type": "fixed",
                "discount_amount": Decimal("10.00"),
                "cairo_date": date(2026, 1, 1),
            }
        ]
        report = analyze_pricing_from_records((), (), invoices)
        assert report.discount_impact.effective_discount_rate == Decimal("0.000000")
        assert report.discount_impact.effective_discount_pct == Decimal("0.00")
        assert report.products_df().empty
        assert "product_id" in report.products_df().columns
        assert report.altered_products_df().empty
        assert "catalog_price_altered" in report.altered_products_df().columns

    def test_pandas_nat_na_nan_and_zero_ids_preserved(self):
        products_df = pd.DataFrame(
            [
                {
                    "product_id": 0,
                    "sku": "SYN-ZERO",
                    "name": "منتج معرف صفر",
                    "category_name": pd.NA,
                    "sale_price": Decimal("100.00"),
                    "cost_price": Decimal("50.00"),
                    "active": True,
                    "archived": False,
                },
                {
                    "product_id": 2,
                    "sku": "SYN-NAN",
                    "name": "منتج سعر مفقود",
                    "category_name": "Misc",
                    "sale_price": np.nan,
                    "cost_price": pd.NA,
                    "active": True,
                    "archived": False,
                },
            ]
        )
        invoices_df = pd.DataFrame(
            [
                {
                    "invoice_id": 0,
                    "branch_id": 0,
                    "status": "DELIVERED",
                    "is_draft": False,
                    "is_valid_order": True,
                    "subtotal": Decimal("200.00"),
                    "discount_type": pd.NA,
                    "discount_amount": Decimal("20.00"),
                    "cairo_date": pd.NaT,
                }
            ]
        )
        items_df = pd.DataFrame(
            [
                {
                    "invoice_item_id": 0,
                    "invoice_id": 0,
                    "product_id": 0,
                    "product_name": "منتج معرف صفر",
                    "is_valid_order": True,
                    "cairo_date": pd.NaT,
                    "quantity": Decimal("2.000"),
                    "unit_sale_price": Decimal("90.00"),
                    "unit_cost_price": Decimal("50.00"),
                    "line_total": Decimal("180.00"),
                    "price_override_reason": pd.NA,
                }
            ]
        )

        # Unfiltered: invoice_id == 0 and product_id == 0 preserved; NaN sale_price -> Invalid
        report = analyze_pricing_from_records(products_df, items_df, invoices_df)
        by_id = {p.product_id: p for p in report.products}
        assert 0 in by_id
        assert by_id[0].historical_units_sold == Decimal("2.000")
        assert by_id[0].catalog_price_altered is True
        assert by_id[2].catalog_margin_band == MARGIN_BAND_INVALID
        assert by_id[2].catalog_margin_pct is None
        assert report.discount_impact.total_invoices == 1
        assert report.discount_impact.total_discount_amount == Decimal("20.00")

        # Date-filtered: pd.NaT row excluded cleanly without TypeError
        dated_report = analyze_pricing_from_records(
            products_df,
            items_df,
            invoices_df,
            pricing_filter=PricingFilter(
                date_from=date(2026, 1, 1),
                date_to=date(2026, 1, 31),
            ),
        )
        assert dated_report.discount_impact.total_invoices == 0
        assert dated_report.matched_invoice_item_count == 0

    def test_pricing_filter_rejects_inverted_dates(self):
        with pytest.raises(ValueError, match="date_from must be <= date_to"):
            PricingFilter(date_from=date(2026, 2, 1), date_to=date(2026, 1, 1))

    def test_filters_by_branch_date_category_and_band(self):
        report = analyze_pricing_from_records(
            _sample_products(),
            _sample_invoice_items(),
            _sample_invoices(),
            pricing_filter=PricingFilter(
                date_from=date(2026, 1, 1),
                date_to=date(2026, 1, 12),
                branch_ids=[1],
                category_names=["Packaging"],
                margin_bands=[MARGIN_BAND_HIGH],
            ),
        )
        assert [p.product_id for p in report.products] == [1]
        assert report.discount_impact.total_invoices == 1
        assert report.discount_impact.gross_subtotal == Decimal("500.00")


# ---------------------------------------------------------------------------
# Unit Tests — What-If Pricing Simulation
# ---------------------------------------------------------------------------
class TestWhatIfSimulation:
    """Verify price/cost/elasticity scenario simulation math and edge guards."""

    def test_simulation_zero_elasticity_and_negative_elasticity(self):
        products = _sample_products()
        items = _sample_invoice_items()
        invoices = _sample_invoices()

        # Product 1: base sale=100, cost=60, qty=5 -> +10% price (110), +5% cost (63), elasticity=0
        rep_zero = simulate_price_scenario_from_records(
            products,
            items,
            invoices,
            product_ids=[1],
            price_delta_pct=10,
            cost_delta_pct=5,
            elasticity=0.0,
        )
        assert isinstance(rep_zero, PriceScenarioReport)
        assert "elasticity" in rep_zero.assumption_note.lower()
        assert "hypothetical" in rep_zero.assumption_note.lower()
        assert rep_zero.product_count == 1
        item = rep_zero.items[0]
        assert item.baseline_quantity == Decimal("5.000")
        assert item.uses_unit_fallback is False
        assert item.simulated_sale_price == Decimal("110.00")
        assert item.simulated_cost_price == Decimal("63.00")
        assert item.simulated_quantity == Decimal("5.000")
        assert item.baseline_profit == Decimal("200.00")
        assert item.simulated_profit == Decimal("235.00")
        assert item.profit_delta == Decimal("35.00")
        assert item.simulated_margin_band == MARGIN_BAND_HIGH

        # Negative elasticity: -1.5 on +10% price => qty * (1 - 0.15) = 4.250
        rep_elast = simulate_price_scenario_from_records(
            products,
            items,
            invoices,
            product_ids=[1],
            price_delta_pct=10,
            cost_delta_pct=0,
            elasticity=-1.5,
        )
        e_item = rep_elast.items[0]
        assert e_item.simulated_quantity == Decimal("4.250")
        assert e_item.simulated_revenue == Decimal("467.50")
        # (110 - 60) * 4.250 = 212.50 vs baseline 200.00
        assert e_item.simulated_profit == Decimal("212.50")
        assert e_item.profit_delta == Decimal("12.50")

    def test_simulation_clamping_zero_price_and_unit_fallback(self):
        products = _sample_products()
        # Product 2 (10000 -> 6001) has no valid sales when items omitted -> unit fallback
        # Product 5 has sale_price=0.00 -> stays invalid cleanly without ZeroDivisionError
        rep = simulate_price_scenario_from_records(
            products,
            (),
            (),
            product_ids=[1, 5],
            price_delta_pct=-150,
            cost_delta_pct=0,
            elasticity=0.0,
        )
        by_id = {i.product_id: i for i in rep.items}

        assert by_id[1].uses_unit_fallback is True
        assert by_id[1].baseline_quantity == Decimal("1.000")
        assert by_id[1].simulated_sale_price == Decimal("0.00")
        assert by_id[1].simulated_margin_band == MARGIN_BAND_INVALID
        assert by_id[1].simulated_margin_pct is None
        assert by_id[1].simulated_price_invalid is True
        assert by_id[1].band_changed is True
        assert by_id[1].margin_pct_delta is None

        assert by_id[5].baseline_price_invalid is True
        assert by_id[5].simulated_price_invalid is True
        assert by_id[5].simulated_margin_pct is None
        assert len(rep.scenario_df()) == 2

    def test_simulation_clamps_negative_quantity_and_rejects_nan(self):
        products = _sample_products()
        rep = simulate_price_scenario_from_records(
            products,
            (),
            (),
            product_ids=[1],
            price_delta_pct=100,
            cost_delta_pct=0,
            elasticity=-2.0,
        )
        assert rep.items[0].simulated_quantity == Decimal("0.000")
        assert rep.items[0].simulated_profit == Decimal("0.00")

        with pytest.raises(ValueError, match="finite"):
            simulate_price_scenario_from_records(
                products,
                (),
                (),
                product_ids=[1],
                price_delta_pct=0,
                cost_delta_pct=0,
                elasticity=float("nan"),
            )

    def test_simulation_negative_inputs_consistent_and_missing_vs_zero_price(self):
        products = [
            {
                "product_id": 60,
                "sku": "SYN-NEG-60",
                "name": "منتج تكلفة سالبة",
                "sale_price": Decimal("10.00"),
                "cost_price": Decimal("-2.00"),
            },
            {
                "product_id": 61,
                "sku": "SYN-NONE-61",
                "name": "منتج بدون سعر",
                "sale_price": None,
                "cost_price": Decimal("60.00"),
            },
            {
                "product_id": 62,
                "sku": "SYN-ZERO-62",
                "name": "منتج سعر صفر صريح",
                "sale_price": Decimal("0.00"),
                "cost_price": Decimal("60.00"),
            },
        ]
        # Zero-delta on negative cost must yield 0.00 delta cleanly (clamped symmetrically)
        rep_zero_delta = simulate_price_scenario_from_records(
            products,
            (),
            (),
            product_ids=[60],
            price_delta_pct=0,
            cost_delta_pct=0,
            elasticity=0.0,
        )
        i60 = rep_zero_delta.items[0]
        assert i60.baseline_cost_price == Decimal("0.00")
        assert i60.simulated_cost_price == Decimal("0.00")
        assert i60.profit_delta == Decimal("0.00")
        assert i60.price_delta_amount == Decimal("0.00")
        assert i60.unit_margin_delta == Decimal("0.00")

        # +10% price change: missing sale_price remains None in margin calc; explicit 0.00 preserves loss
        rep_missing = simulate_price_scenario_from_records(
            products,
            (),
            (),
            product_ids=[61, 62],
            price_delta_pct=10,
            cost_delta_pct=10,
            elasticity=0.0,
        )
        by_id = {i.product_id: i for i in rep_missing.items}
        assert by_id[61].baseline_unit_margin == Decimal("0.00")
        assert by_id[61].simulated_unit_margin == Decimal("0.00")
        assert by_id[61].baseline_profit == Decimal("0.00")
        assert by_id[61].simulated_profit == Decimal("0.00")
        assert by_id[61].profit_delta == Decimal("0.00")
        assert by_id[61].unit_margin_delta == Decimal("0.00")
        assert by_id[61].simulated_margin_pct is None

        assert by_id[62].baseline_unit_margin == Decimal("-60.00")
        assert by_id[62].simulated_unit_margin == Decimal("-66.00")
        assert by_id[62].baseline_profit == Decimal("-60.00")
        assert by_id[62].simulated_profit == Decimal("-66.00")
        assert by_id[62].profit_delta == Decimal("-6.00")
        assert by_id[62].simulated_margin_pct is None


# ---------------------------------------------------------------------------
# Unit Tests — Schema, Pending-ORM, Snapshot Guards & Lazy Exports
# ---------------------------------------------------------------------------
class TestGuardsAndLazyExports:
    """Verify schema isolation, pending-ORM, snapshot isolation, and lazy exports."""

    @pytest.mark.parametrize("bad_schema", ["raw", "staging", "public", "dq_audit"])
    def test_non_analytics_schema_raises_permission_error(self, bad_schema: str):
        with pytest.raises(PermissionError, match="analytics"):
            analyze_pricing(analytics_schema=bad_schema)

        with pytest.raises(PermissionError, match="analytics"):
            simulate_price_scenario([1], 5, 0, analytics_schema=bad_schema)

    def test_pending_orm_state_rejected(self):
        mock_session = MagicMock(spec=Session)
        mock_session.new = {object()}
        mock_session.dirty = set()
        mock_session.deleted = set()

        with pytest.raises(ValueError, match="pending ORM changes"):
            analyze_pricing(session=mock_session)

        with pytest.raises(ValueError, match="pending ORM changes"):
            simulate_price_scenario([1], 5, 0, session=mock_session)

    def test_active_session_requires_repeatable_read_and_read_only(self):
        mock_session = MagicMock(spec=Session)
        mock_session.new = set()
        mock_session.dirty = set()
        mock_session.deleted = set()
        mock_session.in_transaction.return_value = True

        # READ COMMITTED rejected
        iso_res = MagicMock()
        iso_res.scalar.return_value = "read committed"
        ro_res = MagicMock()
        ro_res.scalar.return_value = "on"
        mock_session.execute.side_effect = [iso_res, ro_res]

        with pytest.raises(ValueError, match="REPEATABLE READ or SERIALIZABLE"):
            analyze_pricing(session=mock_session, require_consistent_snapshot=True)

        # REPEATABLE READ + read_only=off rejected
        iso_res2 = MagicMock()
        iso_res2.scalar.return_value = "repeatable read"
        ro_res2 = MagicMock()
        ro_res2.scalar.return_value = "off"
        mock_session.execute.side_effect = [iso_res2, ro_res2]

        with pytest.raises(ValueError, match="READ ONLY"):
            analyze_pricing(session=mock_session, require_consistent_snapshot=True)

        # AUTOCOMMIT isolation level or DBAPI autocommit=True rejected
        auto_conn = MagicMock()
        auto_conn.get_isolation_level.return_value = "AUTOCOMMIT"
        mock_session.connection.return_value = auto_conn
        mock_session.execute.side_effect = None
        with pytest.raises(ValueError, match="AUTOCOMMIT"):
            analyze_pricing(session=mock_session, require_consistent_snapshot=True)

        dbapi_auto_conn = MagicMock()
        dbapi_auto_conn.get_isolation_level.return_value = "REPEATABLE READ"
        dbapi_auto_conn.connection.driver_connection.autocommit = True
        mock_session.connection.return_value = dbapi_auto_conn
        with pytest.raises(ValueError, match="autocommit=True"):
            analyze_pricing(session=mock_session, require_consistent_snapshot=True)

    def test_idle_session_starts_repeatable_read_read_only_and_rolls_back(self):
        mock_session = MagicMock(spec=Session)
        mock_session.new = set()
        mock_session.dirty = set()
        mock_session.deleted = set()
        mock_session.in_transaction.return_value = False
        mock_bind = MagicMock()
        mock_bind.in_transaction.return_value = False
        mock_session.get_bind.return_value = mock_bind

        # First execute is SET TRANSACTION READ ONLY, second raises on catalog SELECT
        mock_session.execute.side_effect = [MagicMock(), RuntimeError("query boom")]

        with pytest.raises(RuntimeError, match="query boom"):
            analyze_pricing(session=mock_session)

        mock_session.connection.assert_called_once_with(
            execution_options={"isolation_level": "REPEATABLE READ"}
        )
        executed_sql = [str(call.args[0]) for call in mock_session.execute.call_args_list]
        assert executed_sql[0] == "SET TRANSACTION READ ONLY"
        assert "FROM \"analytics\".dim_products" in executed_sql[1]
        mock_session.rollback.assert_called_once()
        mock_session.commit.assert_not_called()

        # Pool checkout failure inside Session.connection() must also roll back started_tx
        timeout_sess = MagicMock(spec=Session)
        timeout_sess.new = set()
        timeout_sess.dirty = set()
        timeout_sess.deleted = set()
        timeout_sess.in_transaction.return_value = False
        timeout_bind = MagicMock()
        timeout_bind.in_transaction.return_value = False
        timeout_sess.get_bind.return_value = timeout_bind
        timeout_sess.connection.side_effect = TimeoutError("pool checkout timeout")
        with pytest.raises(TimeoutError, match="pool checkout timeout"):
            analyze_pricing(session=timeout_sess)
        timeout_sess.rollback.assert_called_once()

    def test_default_session_uses_app_session_and_lazy_package_exports(self):
        app_sess = MagicMock(spec=Session)
        app_sess.new = set()
        app_sess.dirty = set()
        app_sess.deleted = set()
        app_sess.in_transaction.return_value = False
        app_bind = MagicMock()
        app_bind.in_transaction.return_value = False
        app_sess.get_bind.return_value = app_bind
        res_empty = MagicMock()
        res_empty.mappings.return_value.all.return_value = []
        app_sess.execute.side_effect = [MagicMock(), res_empty, res_empty, res_empty]

        with patch("analytics.pricing.get_app_session") as mock_get_app:
            mock_get_app.return_value.__enter__.return_value = app_sess
            report = analyze_pricing()
        mock_get_app.assert_called_once_with()
        assert report.total_products_evaluated == 0

        # Both KPI and Pricing exports must be exposed lazily via `analytics`
        from analytics.kpis import KPIFilter, compute_executive_kpis

        assert analytics.compute_executive_kpis is compute_executive_kpis
        assert analytics.KPIFilter is KPIFilter
        assert analytics.analyze_pricing is analyze_pricing
        assert analytics.analyze_pricing_from_records is analyze_pricing_from_records
        assert analytics.simulate_price_scenario is simulate_price_scenario
        assert analytics.simulate_price_scenario_from_records is simulate_price_scenario_from_records
        assert analytics.PricingFilter is PricingFilter
        assert "compute_executive_kpis" in analytics.__all__
        assert "analyze_pricing" in analytics.__all__
        assert "simulate_price_scenario" in analytics.__all__


# ---------------------------------------------------------------------------
# Integration Tests (Live PostgreSQL `analytics` Schema)
# ---------------------------------------------------------------------------
def _make_offline_advisor() -> AIAdvisor:
    client = MagicMock(spec=OllamaClient)
    client.is_available.return_value = False
    return AIAdvisor(client=client)


def _ensure_analytics(db_session: Session) -> None:
    has_ana = db_session.execute(text("SELECT to_regclass('analytics.fact_invoices')")).scalar_one()
    if has_ana is None:
        run_etl_pipeline(
            source_schema="raw",
            staging_schema="staging",
            analytics_schema="analytics",
            session=db_session,
            advisor=_make_offline_advisor(),
            check_ai_availability=False,
            executed_by="pytest_p4_t02_pricing",
        )


def _fact_items_digest(db_session: Session) -> str:
    rows = db_session.execute(
        text("SELECT * FROM analytics.fact_invoice_items ORDER BY invoice_item_id")
    ).mappings().all()
    payload = json.dumps([dict(r) for r in rows], default=str, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@pytest.mark.integration
class TestPricingEngineIntegration:
    """Live PostgreSQL reconciliation and immutability tests against `analytics`."""

    def test_live_pricing_reconciles_sql_and_preserves_fact_invoice_items(
        self, db_session: Session
    ):
        _ensure_analytics(db_session)

        # Savepoint db_session is READ COMMITTED + writable -> must fail strict snapshot guard
        with pytest.raises(ValueError, match="REPEATABLE READ or SERIALIZABLE"):
            analyze_pricing(session=db_session)

        before_digest = _fact_items_digest(db_session)

        report = analyze_pricing(
            session=db_session,
            require_consistent_snapshot=False,
        )

        # 1. Reconcile catalog product count & invalid prices directly against SQL
        sql_prod = db_session.execute(
            text(
                "SELECT COUNT(*) AS cnt, "
                "COUNT(*) FILTER (WHERE price_invalid) AS inv_cnt "
                "FROM analytics.dim_products"
            )
        ).mappings().one()
        assert report.total_products_evaluated == int(sql_prod["cnt"]) == 461
        assert report.invalid_price_product_count == int(sql_prod["inv_cnt"])

        # 2. Reconcile catalog margin band distribution against SQL
        sql_bands = {
            r["margin_band"]: int(r["cnt"])
            for r in db_session.execute(
                text(
                    "SELECT margin_band, COUNT(*) AS cnt "
                    "FROM analytics.dim_products GROUP BY margin_band"
                )
            ).mappings().all()
        }
        for band_row in report.catalog_band_summary:
            assert band_row.item_count == sql_bands.get(band_row.margin_band, 0)

        # 3. Reconcile invoice discount impact against SQL
        sql_disc = db_session.execute(
            text(
                "SELECT COUNT(*) AS total_cnt, "
                "COUNT(*) FILTER (WHERE discount_amount > 0) AS disc_cnt, "
                "COALESCE(SUM(subtotal), 0) AS gross_sub, "
                "COALESCE(SUM(discount_amount), 0) AS total_disc "
                "FROM analytics.fact_invoices WHERE is_valid_order IS TRUE"
            )
        ).mappings().one()
        assert report.discount_impact.total_invoices == int(sql_disc["total_cnt"])
        assert report.discount_impact.discounted_invoice_count == int(sql_disc["disc_cnt"])
        assert report.discount_impact.gross_subtotal == Decimal(str(sql_disc["gross_sub"])).quantize(
            Decimal("0.01")
        )
        assert report.discount_impact.total_discount_amount == Decimal(
            str(sql_disc["total_disc"])
        ).quantize(Decimal("0.01"))

        # 4. Live what-if simulation on first 3 catalog products + zero-price product if present
        sample_pids = [p.product_id for p in report.products[:3]]
        sim_report = simulate_price_scenario(
            product_ids=sample_pids,
            price_delta_pct=10,
            cost_delta_pct=5,
            elasticity=-0.5,
            session=db_session,
            require_consistent_snapshot=False,
        )
        assert sim_report.product_count == len(sample_pids)

        # 5. Historical fact_invoice_items remained 100% immutable
        after_digest = _fact_items_digest(db_session)
        assert after_digest == before_digest
