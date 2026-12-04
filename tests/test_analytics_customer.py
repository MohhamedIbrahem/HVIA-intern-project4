# tests/test_analytics_customer.py
"""
Tests for P4-T03: Customer 360, RFM Segmentation & Cohort Retention Engine.

Covers:
- Heavy-tie RFM quantile scoring without `pandas.qcut` bin-edge failures
- KMeans clustering + finite `silhouette_score` + small/degenerate cohort guards
- Exact monthly & weekly cohort retention % matrix on a 10-customer synthetic fixture
- Default cancelled/draft exclusion + 1-purchase `inter_purchase_days = NaN` in DataFrame
- Next Best Action deterministic tagging and zero-PII enforcement (`Customer #<id>`)
- Pandas `NaT`/`NA` & `0`-ID preservation, schema/pending-ORM/snapshot guards, lazy exports
- Live PostgreSQL integration parity against `analytics.dim_customers` & `analytics.fact_invoices`
"""

from __future__ import annotations

import math
from datetime import date
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

import analytics
from ai.advisor import AIAdvisor
from ai.client import OllamaClient
from analytics.retention import (
    RetentionAnalysisReport,
    RetentionFilter,
    analyze_retention,
    analyze_retention_from_records,
    assign_next_best_action,
)
from analytics.rfm import (
    CustomerRFMFilter,
    RFMAnalysisReport,
    analyze_rfm,
    analyze_rfm_from_records,
    classify_rfm_segment,
    score_rfm_dimension,
)
from etl.pipeline import run_etl_pipeline


def _ten_customer_fixture() -> tuple[list[dict], list[dict]]:
    """
    Deterministic 10-customer, 3-month synthetic fixture (Jan–Mar 2026):
    - Cohort 2026-01 (4 customers: 1, 2, 3, 4):
        M0 = 4 (100.00%), M1 = 2 (cust 1 & 2 -> 50.00%), M2 = 1 (cust 1 -> 25.00%)
    - Cohort 2026-02 (3 customers: 5, 6, 7):
        M0 = 3 (100.00%), M1 = 2 (cust 5 & 6 -> 66.67%)
    - Cohort 2026-03 (3 customers: 8, 9, 10):
        M0 = 3 (100.00%), M1 = NaN (future unreached beyond Mar)
    Includes cancelled/draft orders that must be ignored unless `include_cancelled=True`.
    """
    customers = [
        {"customer_id": cid, "name": f"Secret Person {cid}", "archived": False, "is_duplicate_suspect": False}
        for cid in range(1, 11)
    ]
    # Add an archived customer (cid=99) that is skipped by default
    customers.append(
        {"customer_id": 99, "name": "Archived Person", "archived": True, "is_duplicate_suspect": False}
    )

    invoices = [
        # --- Cohort 2026-01 ---
        # Cust 1 (Champion: 4 valid orders in Jan, Feb, Mar; 15d / 15d / 20d gaps)
        {"invoice_id": 101, "customer_id": 1, "branch_id": 1, "status": "DELIVERED", "is_draft": False, "is_valid_order": True, "total": Decimal("1000.00"), "cairo_date": date(2026, 1, 5)},
        {"invoice_id": 102, "customer_id": 1, "branch_id": 1, "status": "DELIVERED", "is_draft": False, "is_valid_order": True, "total": Decimal("1200.00"), "cairo_date": date(2026, 2, 5)},
        {"invoice_id": 103, "customer_id": 1, "branch_id": 1, "status": "DELIVERED", "is_draft": False, "is_valid_order": True, "total": Decimal("1500.00"), "cairo_date": date(2026, 3, 5)},
        {"invoice_id": 104, "customer_id": 1, "branch_id": 1, "status": "DELIVERED", "is_draft": False, "is_valid_order": True, "total": Decimal("1800.00"), "cairo_date": date(2026, 3, 25)},
        # Cust 2 (At Risk / Loyal: active Jan + Feb, stale by Mar 25)
        {"invoice_id": 105, "customer_id": 2, "branch_id": 1, "status": "DELIVERED", "is_draft": False, "is_valid_order": True, "total": Decimal("600.00"), "cairo_date": date(2026, 1, 10)},
        {"invoice_id": 106, "customer_id": 2, "branch_id": 1, "status": "DELIVERED", "is_draft": False, "is_valid_order": True, "total": Decimal("700.00"), "cairo_date": date(2026, 2, 10)},
        # Cust 3 (1 valid Jan order + 1 CANCELLED Mar order -> treated as 1-purchase Hibernating by default!)
        {"invoice_id": 107, "customer_id": 3, "branch_id": 2, "status": "DELIVERED", "is_draft": False, "is_valid_order": True, "total": Decimal("150.00"), "cairo_date": date(2026, 1, 12)},
        {"invoice_id": 108, "customer_id": 3, "branch_id": 2, "status": "CANCELLED", "is_draft": False, "is_valid_order": False, "total": Decimal("500.00"), "cairo_date": date(2026, 3, 20)},
        # Cust 4 (1 valid Jan order + 1 draft Feb order -> 1-purchase by default)
        {"invoice_id": 109, "customer_id": 4, "branch_id": 2, "status": "NEW", "is_draft": True, "is_valid_order": False, "total": Decimal("999.00"), "cairo_date": date(2026, 2, 18)},
        {"invoice_id": 110, "customer_id": 4, "branch_id": 2, "status": "DELIVERED", "is_draft": False, "is_valid_order": True, "total": Decimal("180.00"), "cairo_date": date(2026, 1, 15)},

        # --- Cohort 2026-02 ---
        # Cust 5 (Feb + Mar repeat buyer)
        {"invoice_id": 111, "customer_id": 5, "branch_id": 1, "status": "DELIVERED", "is_draft": False, "is_valid_order": True, "total": Decimal("500.00"), "cairo_date": date(2026, 2, 2)},
        {"invoice_id": 112, "customer_id": 5, "branch_id": 1, "status": "DELIVERED", "is_draft": False, "is_valid_order": True, "total": Decimal("550.00"), "cairo_date": date(2026, 3, 18)},
        # Cust 6 (Feb + Mar repeat buyer)
        {"invoice_id": 113, "customer_id": 6, "branch_id": 1, "status": "DELIVERED", "is_draft": False, "is_valid_order": True, "total": Decimal("400.00"), "cairo_date": date(2026, 2, 8)},
        {"invoice_id": 114, "customer_id": 6, "branch_id": 1, "status": "DELIVERED", "is_draft": False, "is_valid_order": True, "total": Decimal("450.00"), "cairo_date": date(2026, 3, 22)},
        # Cust 7 (Single Feb purchase)
        {"invoice_id": 115, "customer_id": 7, "branch_id": 2, "status": "DELIVERED", "is_draft": False, "is_valid_order": True, "total": Decimal("220.00"), "cairo_date": date(2026, 2, 20)},

        # --- Cohort 2026-03 ---
        # Cust 8 (Two Mar purchases in different weeks)
        {"invoice_id": 116, "customer_id": 8, "branch_id": 1, "status": "DELIVERED", "is_draft": False, "is_valid_order": True, "total": Decimal("300.00"), "cairo_date": date(2026, 3, 2)},
        {"invoice_id": 117, "customer_id": 8, "branch_id": 1, "status": "DELIVERED", "is_draft": False, "is_valid_order": True, "total": Decimal("350.00"), "cairo_date": date(2026, 3, 16)},
        # Cust 9 & 10 (Single Mar purchase each)
        {"invoice_id": 118, "customer_id": 9, "branch_id": 2, "status": "DELIVERED", "is_draft": False, "is_valid_order": True, "total": Decimal("190.00"), "cairo_date": date(2026, 3, 20)},
        {"invoice_id": 119, "customer_id": 10, "branch_id": 2, "status": "DELIVERED", "is_draft": False, "is_valid_order": True, "total": Decimal("210.00"), "cairo_date": date(2026, 3, 24)},

        # --- Archived customer invoice (filtered unless include_archived=True) ---
        {"invoice_id": 120, "customer_id": 99, "branch_id": 1, "status": "DELIVERED", "is_draft": False, "is_valid_order": True, "total": Decimal("9000.00"), "cairo_date": date(2026, 3, 25)},
    ]
    return customers, invoices


# ---------------------------------------------------------------------------
# Unit Tests — RFM Scoring, Tie Fallback, Segments & KMeans
# ---------------------------------------------------------------------------
class TestRFMSegmentationUnit:
    """Verify tie-safe 1..5 scoring, rule segments, KMeans silhouette, and zero PII."""

    def test_heavy_tie_frequency_scores_cleanly_without_qcut_error(self):
        # 10 out of 12 observations are tied at frequency == 1 (>80% ties collapses qcut edges)
        tied_freqs = [1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 3, 6]
        scores = score_rfm_dimension(tied_freqs, higher_is_better=True)
        assert len(scores) == 12
        assert all(1 <= s <= 5 for s in scores)
        # All tied 1s receive the exact same lowest score, strictly below 3 and 6
        assert len(set(scores[:10])) == 1
        assert scores[0] < scores[10] <= scores[11]
        assert scores[-1] == 5

        # Constant vector assigns middle score 3 without error
        assert score_rfm_dimension([1, 1, 1, 1], higher_is_better=True) == [3, 3, 3, 3]
        assert score_rfm_dimension([], higher_is_better=False) == []

        # Recency: smaller recency_days gets higher score (5 is most recent)
        r_scores = score_rfm_dimension([1, 5, 10, 30, 90], higher_is_better=False)
        assert r_scores == [5, 4, 3, 2, 1]

    def test_rfm_segments_kmeans_silhouette_and_zero_pii(self):
        customers, invoices = _ten_customer_fixture()
        report = analyze_rfm_from_records(
            customers,
            invoices,
            rfm_filter=CustomerRFMFilter(n_clusters=3),
        )
        assert isinstance(report, RFMAnalysisReport)
        assert report.scored_customer_count == 10
        assert report.total_catalog_customers == 10  # Archived excluded
        assert report.as_of_date == date(2026, 3, 25)

        # Finite silhouette_score and valid cluster labels 0..k-1
        assert report.kmeans_k == 3
        assert report.silhouette_score is not None
        assert math.isfinite(report.silhouette_score)
        assert -1.0 <= report.silhouette_score <= 1.0
        assert sum(c.customer_count for c in report.cluster_summary) == 10
        assert sum(s.customer_count for s in report.segment_summary) == 10

        # Highest-frequency/spend recent customer #1 -> Champions
        by_cid = {c.customer_id: c for c in report.customers}
        assert by_cid[1].frequency == 4
        assert by_cid[1].monetary == Decimal("5500.00")
        assert by_cid[1].recency_days == 0
        assert by_cid[1].segment == "Champions"

        # Zero personal PII emitted
        for rec in report.customers:
            assert rec.customer_label == f"Customer #{rec.customer_id}"
            assert "Secret Person" not in rec.customer_label

        # DataFrame accessors work cleanly
        assert len(report.customers_df()) == 10
        assert not report.segment_summary_df().empty
        assert len(report.cluster_summary_df()) == 3

    def test_kmeans_small_cohort_and_segment_coverage(self):
        # < 3 customers skips KMeans gracefully without raising ValueError
        customers = [{"customer_id": 1}, {"customer_id": 2}]
        invoices = [
            {"invoice_id": 1, "customer_id": 1, "is_valid_order": True, "total": Decimal("100.00"), "cairo_date": date(2026, 3, 1)},
            {"invoice_id": 2, "customer_id": 2, "is_valid_order": True, "total": Decimal("200.00"), "cairo_date": date(2026, 3, 2)},
        ]
        rep = analyze_rfm_from_records(customers, invoices)
        assert rep.kmeans_k is None
        assert rep.silhouette_score is None
        assert rep.kmeans_note is not None

        # Exhaustively verify every (R, F, M) in {1..5}^3 maps cleanly
        for r in range(1, 6):
            for f in range(1, 6):
                for m in range(1, 6):
                    assert classify_rfm_segment(r, f, m) in {
                        "Champions",
                        "Loyal",
                        "Potential Loyalist",
                        "New Customers",
                        "At Risk",
                        "Hibernating",
                    }


# ---------------------------------------------------------------------------
# Unit Tests — Cohort Retention, Repeat Rate, Gaps & Next Best Action
# ---------------------------------------------------------------------------
class TestRetentionAndCohortsUnit:
    """Verify 10-customer cohort matrix, cancelled exclusion, 1-order NaN gap & NBA."""

    def test_cohort_matrix_exact_retention_pct_and_cancelled_exclusion(self):
        customers, invoices = _ten_customer_fixture()
        rep = analyze_retention_from_records(customers, invoices)
        assert isinstance(rep, RetentionAnalysisReport)

        # 10 active valid customers; 5 repeat customers (#1, #2, #5, #6, #8), 5 single-purchase (#3, #4, #7, #9, #10)
        assert rep.total_active_customers == 10
        assert rep.repeat_customer_count == 5
        assert rep.single_purchase_customer_count == 5
        assert rep.repeat_purchase_rate == Decimal("0.5000")
        assert rep.repeat_purchase_rate_pct == Decimal("50.00")

        # Verify monthly cohort retention percentages match 10-customer fixture
        m_df = rep.monthly_cohort_retention_df()
        assert list(m_df.index) == ["2026-01", "2026-02", "2026-03"]
        assert m_df.loc["2026-01", "cohort_size"] == 4
        assert m_df.loc["2026-01", "period_0"] == pytest.approx(100.00)
        assert m_df.loc["2026-01", "period_1"] == pytest.approx(50.00)
        assert m_df.loc["2026-01", "period_2"] == pytest.approx(25.00)

        assert m_df.loc["2026-02", "cohort_size"] == 3
        assert m_df.loc["2026-02", "period_0"] == pytest.approx(100.00)
        assert m_df.loc["2026-02", "period_1"] == pytest.approx(66.67)
        assert math.isnan(m_df.loc["2026-02", "period_2"])

        assert m_df.loc["2026-03", "cohort_size"] == 3
        assert m_df.loc["2026-03", "period_0"] == pytest.approx(100.00)
        assert math.isnan(m_df.loc["2026-03", "period_1"])

        # Weekly cohort matrix also starts at 100.00% in period_0
        w_df = rep.weekly_cohort_retention_df()
        assert not w_df.empty
        assert all(val == pytest.approx(100.00) for val in w_df["period_0"])

        # 1-purchase customers (#3, #4, #7, #9, #10) -> inter_purchase_days is None / NaN
        cust_df = rep.customer_retention_df().set_index("customer_id")
        for single_cid in (3, 4, 7, 9, 10):
            assert bool(cust_df.loc[single_cid, "is_repeat_customer"]) is False
            assert cust_df.loc[single_cid, "valid_order_count"] == 1
            assert pd.isna(cust_df.loc[single_cid, "inter_purchase_days"])

        # Cust 1: Jan 5 -> Feb 5 (31d) -> Mar 5 (28d) -> Mar 25 (20d) => avg = 79 / 3 = 26.33
        assert cust_df.loc[1, "inter_purchase_days"] == pytest.approx(26.33)
        assert cust_df.loc[1, "next_best_action"] == "VIP Loyalty & Early Access"

        # Cancelled toggle includes customer #3's cancelled Mar order and cust #4's draft Feb order
        rep_all = analyze_retention_from_records(
            customers,
            invoices,
            retention_filter=RetentionFilter(include_cancelled=True),
        )
        all_df = rep_all.customer_retention_df().set_index("customer_id")
        assert all_df.loc[3, "valid_order_count"] == 2
        assert bool(all_df.loc[3, "is_repeat_customer"]) is True
        assert all_df.loc[3, "inter_purchase_days"] == pytest.approx(67.0)

        assert not rep.next_best_action_summary_df().empty
        assert not rep.monthly_cohort_counts_df().empty
        assert not rep.weekly_cohort_counts_df().empty

    def test_pandas_missing_scalars_zero_ids_and_nba_branches(self):
        cust_df = pd.DataFrame(
            [{"customer_id": 0, "name": "Zero ID", "archived": False}]
        )
        inv_df = pd.DataFrame(
            [
                {
                    "invoice_id": 0,
                    "customer_id": 0,
                    "branch_id": 1,
                    "is_valid_order": True,
                    "total": Decimal("100.00"),
                    "cairo_date": pd.Timestamp("2026-02-01"),
                },
                {
                    "invoice_id": 1,
                    "customer_id": 0,
                    "branch_id": 1,
                    "is_valid_order": True,
                    "total": Decimal("200.00"),
                    "cairo_date": pd.NaT,
                },
            ]
        )
        rep = analyze_retention_from_records(cust_df, inv_df)
        assert rep.total_active_customers == 1
        assert rep.customers[0].customer_id == 0
        assert rep.customers[0].customer_label == "Customer #0"
        assert pd.isna(rep.customer_retention_df().iloc[0]["inter_purchase_days"])

        tag_at_risk, _ = assign_next_best_action(
            "At Risk",
            is_repeat_customer=True,
            recency_days=90,
            inter_purchase_days=20.0,
            global_avg_gap=20.0,
        )
        assert tag_at_risk == "Targeted Win-Back Campaign"

        tag_overdue_loyal, _ = assign_next_best_action(
            "Loyal",
            is_repeat_customer=True,
            recency_days=45,
            inter_purchase_days=15.0,
            global_avg_gap=15.0,
        )
        assert tag_overdue_loyal == "Frequency Nudge & Tier Incentive"

        # [8] Repeat status overrides segment wording mismatches
        repeat_new_tag, _ = assign_next_best_action(
            "New Customers",
            is_repeat_customer=True,
            recency_days=5,
            inter_purchase_days=10.0,
            global_avg_gap=10.0,
        )
        assert repeat_new_tag == "Cross-Sell & Bundle Upsell"

        single_loyal_tag, reason_loyal = assign_next_best_action(
            "Loyal",
            is_repeat_customer=False,
            recency_days=3,
            inter_purchase_days=None,
            global_avg_gap=None,
        )
        assert single_loyal_tag == "Second-Purchase Welcome Offer"
        assert "repeat buyer" not in reason_loyal.lower()
        assert "first-time buyer" in reason_loyal.lower()

    def test_dataframe_na_flags_duplicate_copy_order_cutoff_rfm_scope_and_bounded_silhouette(self):
        # [5] DataFrame NaN/pd.NA customer flags, [6] rejected copy does not hide later valid copy,
        # [7] pd.NA is_draft fallback without is_valid_order
        cust_df = pd.DataFrame(
            [
                {"customer_id": 1, "archived": None, "is_duplicate_suspect": None},
                {"customer_id": 2, "archived": False, "is_duplicate_suspect": pd.NA},
            ]
        )
        inv_df = pd.DataFrame(
            [
                # Rejected undated duplicate copy first, followed by valid dated copy of same invoice_id
                {"invoice_id": 500, "customer_id": 1, "status": "DELIVERED", "is_draft": pd.NA, "total": Decimal("100.00"), "cairo_date": pd.NaT},
                {"invoice_id": 500, "customer_id": 1, "status": "DELIVERED", "is_draft": pd.NA, "total": Decimal("100.00"), "cairo_date": pd.Timestamp("2026-01-10")},
                {"invoice_id": 501, "customer_id": 2, "status": "DELIVERED", "is_draft": False, "total": Decimal("250.00"), "cairo_date": pd.Timestamp("2026-02-15")},
            ]
        )
        # [10] date_to earlier than as_of_date: recency uses as_of_date, cohorts stop at date_to month (2026-02)
        rep = analyze_retention_from_records(
            cust_df,
            inv_df,
            retention_filter=RetentionFilter(
                date_to=date(2026, 2, 28),
                as_of_date=date(2026, 4, 1),
            ),
        )
        assert rep.total_active_customers == 2
        by_cid = {c.customer_id: c for c in rep.customers}
        assert by_cid[1].recency_days == (date(2026, 4, 1) - date(2026, 1, 10)).days
        m_df = rep.monthly_cohort_retention_df()
        assert "period_2" not in m_df.columns  # Only period_0 and period_1 through 2026-02

        # [9] Supplied rfm_report mismatch raises ValueError; matching scope succeeds
        mismatched_rfm = analyze_rfm_from_records(
            cust_df,
            inv_df,
            rfm_filter=CustomerRFMFilter(branch_ids=[999]),
        )
        with pytest.raises(ValueError, match="must match"):
            analyze_retention_from_records(cust_df, inv_df, rfm_report=mismatched_rfm)

        matching_rfm = analyze_rfm_from_records(
            cust_df,
            inv_df,
            rfm_filter=CustomerRFMFilter(
                date_to=date(2026, 2, 28),
                as_of_date=date(2026, 4, 1),
                n_clusters=2,
            ),
        )
        rep_reused = analyze_retention_from_records(
            cust_df,
            inv_df,
            retention_filter=RetentionFilter(
                date_to=date(2026, 2, 28),
                as_of_date=date(2026, 4, 1),
            ),
            rfm_report=matching_rfm,
        )
        assert rep_reused.total_active_customers == 2

        # [11] Bounded silhouette sample on > 2000 customers runs quickly and stays finite
        large_customers = [{"customer_id": i} for i in range(1, 2105)]
        large_invoices = [
            {
                "invoice_id": i,
                "customer_id": i,
                "is_valid_order": True,
                "total": Decimal(str(50 + (i % 5) * 120)),
                "cairo_date": date(2026, 1 + (i % 3), 1 + (i % 25)),
            }
            for i in range(1, 2105)
        ]
        large_rfm = analyze_rfm_from_records(large_customers, large_invoices)
        assert large_rfm.scored_customer_count == 2104
        assert large_rfm.silhouette_score is not None
        assert math.isfinite(large_rfm.silhouette_score)
        assert large_rfm.kmeans_note is not None and "2000 stratified samples" in large_rfm.kmeans_note


# ---------------------------------------------------------------------------
# Unit Tests — Security, Snapshot Guards & Package Exports
# ---------------------------------------------------------------------------
class TestCustomerAnalyticsGuardsAndExports:
    """Verify schema isolation, ORM/snapshot guards, and lazy exports."""

    @pytest.mark.parametrize("bad_schema", ["raw", "staging", "public", "dq_audit", "not_in_allowlist"])
    def test_non_analytics_schema_rejected(self, bad_schema: str):
        with pytest.raises(PermissionError, match="analytics"):
            analyze_rfm(analytics_schema=bad_schema)
        with pytest.raises(PermissionError, match="analytics"):
            analyze_retention(analytics_schema=bad_schema)

    def test_inverted_dates_bare_string_branch_and_pending_orm_rejected(self):
        with pytest.raises(ValueError, match="date_from"):
            CustomerRFMFilter(date_from=date(2026, 3, 10), date_to=date(2026, 3, 1))
        with pytest.raises(ValueError, match="as_of_date"):
            RetentionFilter(date_from=date(2026, 3, 10), as_of_date=date(2026, 3, 1))
        with pytest.raises(TypeError, match="bare string"):
            CustomerRFMFilter(branch_ids="12")  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="bare string"):
            RetentionFilter(branch_ids=b"12")  # type: ignore[arg-type]

        pending = MagicMock(spec=Session)
        pending.new = {object()}
        pending.dirty = set()
        pending.deleted = set()
        with pytest.raises(ValueError, match="pending ORM changes"):
            analyze_rfm(session=pending)
        with pytest.raises(ValueError, match="pending ORM changes"):
            analyze_retention(session=pending)

    def test_snapshot_guard_autocommit_and_default_app_session(self):
        sess = MagicMock(spec=Session)
        sess.new = set()
        sess.dirty = set()
        sess.deleted = set()
        sess.in_transaction.return_value = True
        auto_conn = MagicMock()
        auto_conn.get_isolation_level.return_value = "AUTOCOMMIT"
        sess.connection.return_value = auto_conn
        with pytest.raises(ValueError, match="AUTOCOMMIT"):
            analyze_rfm(session=sess, require_consistent_snapshot=True)

        # Idle session uses get_app_session(), executes SET TRANSACTION READ ONLY first, and rolls back
        app_sess = MagicMock(spec=Session)
        app_sess.new = set()
        app_sess.dirty = set()
        app_sess.deleted = set()
        app_sess.in_transaction.return_value = False
        app_bind = MagicMock()
        app_bind.in_transaction.return_value = False
        app_sess.get_bind.return_value = app_bind
        empty_res = MagicMock()
        empty_res.mappings.return_value.all.return_value = []
        app_sess.execute.side_effect = [MagicMock(), empty_res, empty_res]

        with patch("analytics._common.get_app_session") as mock_app:
            mock_app.return_value.__enter__.return_value = app_sess
            rep = analyze_retention()
        mock_app.assert_called_once_with()
        assert rep.total_active_customers == 0
        executed_sql = [str(c.args[0]) for c in app_sess.execute.call_args_list]
        assert executed_sql[0] == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
        app_sess.rollback.assert_called_once()

        # [4] Empty branch_ids=() skips fact_invoices query completely after loading dim_customers
        empty_branch_sess = MagicMock(spec=Session)
        empty_branch_sess.new = set()
        empty_branch_sess.dirty = set()
        empty_branch_sess.deleted = set()
        empty_branch_sess.in_transaction.return_value = False
        empty_branch_sess.get_bind.return_value = app_bind
        empty_branch_sess.execute.side_effect = [MagicMock(), empty_res]
        with patch("analytics._common.get_app_session") as mock_app2:
            mock_app2.return_value.__enter__.return_value = empty_branch_sess
            rep_empty_b = analyze_rfm(branch_ids=[])
        assert rep_empty_b.scored_customer_count == 0
        assert empty_branch_sess.execute.call_count == 2  # SET TRANSACTION + dim_customers only

    def test_lazy_exports_preserve_all_phase4_modules(self):
        assert analytics.analyze_rfm is analyze_rfm
        assert analytics.analyze_rfm_from_records is analyze_rfm_from_records
        assert analytics.analyze_retention is analyze_retention
        assert analytics.analyze_retention_from_records is analyze_retention_from_records
        assert analytics.CustomerRFMFilter is CustomerRFMFilter
        assert analytics.RetentionFilter is RetentionFilter
        # Existing P4-T01 & P4-T02 exports intact
        assert "compute_executive_kpis" in analytics.__all__
        assert "analyze_pricing" in analytics.__all__
        assert "analyze_rfm" in analytics.__all__
        assert "analyze_retention" in analytics.__all__


# ---------------------------------------------------------------------------
# Integration Tests — Live PostgreSQL `analytics` Schema Parity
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
            executed_by="pytest_p4_t03_customer",
        )


@pytest.mark.integration
class TestCustomerAnalyticsIntegration:
    """Reconcile RFM & cohort retention outputs against live PostgreSQL `analytics` tables."""

    def test_live_rfm_and_retention_reconcile_with_sql(self, db_session: Session):
        _ensure_analytics(db_session)

        # Savepoint db_session is READ COMMITTED + writable -> must fail strict snapshot guard
        with pytest.raises(ValueError, match="REPEATABLE READ or SERIALIZABLE"):
            analyze_rfm(session=db_session)

        rfm = analyze_rfm(session=db_session, require_consistent_snapshot=False)
        retention = analyze_retention(session=db_session, require_consistent_snapshot=False)

        sql_stats = db_session.execute(
            text(
                "SELECT COUNT(DISTINCT customer_id) AS custs, "
                "COALESCE(SUM(total), 0) AS total_sum, "
                "MAX(cairo_date) AS max_date "
                "FROM analytics.fact_invoices "
                "WHERE is_valid_order IS TRUE AND customer_id IS NOT NULL "
                "AND customer_id IN (SELECT customer_id FROM analytics.dim_customers WHERE NOT archived)"
            )
        ).mappings().one()

        assert rfm.scored_customer_count == int(sql_stats["custs"])
        assert retention.total_active_customers == int(sql_stats["custs"])
        assert rfm.as_of_date == sql_stats["max_date"]
        assert sum((c.monetary for c in rfm.customers), Decimal("0.00")) == Decimal(
            str(sql_stats["total_sum"])
        ).quantize(Decimal("0.01"))

        assert rfm.silhouette_score is not None
        assert math.isfinite(rfm.silhouette_score)
        assert sum(r.cohort_size for r in retention.monthly_cohorts) == retention.total_active_customers
        assert all(r.retention_pct_by_period[0] == Decimal("100.00") for r in retention.monthly_cohorts)
        assert all(c.customer_label == f"Customer #{c.customer_id}" for c in rfm.customers)

        # Filtered SQL pushdown parity (branch_ids + date_from, and empty branch_ids=[])
        first_branch = db_session.execute(
            text(
                "SELECT branch_id FROM analytics.fact_invoices "
                "WHERE is_valid_order IS TRUE AND branch_id IS NOT NULL ORDER BY branch_id LIMIT 1"
            )
        ).scalar_one()
        rfm_b = analyze_rfm(
            session=db_session,
            branch_ids=[int(first_branch)],
            date_from=date(2025, 1, 1),
            require_consistent_snapshot=False,
        )
        sql_b = db_session.execute(
            text(
                "SELECT COUNT(DISTINCT customer_id) AS custs "
                "FROM analytics.fact_invoices "
                "WHERE is_valid_order IS TRUE AND branch_id = :bid AND cairo_date >= :dfrom"
            ),
            {"bid": int(first_branch), "dfrom": date(2025, 1, 1)},
        ).scalar_one()
        assert rfm_b.scored_customer_count == int(sql_b)
        assert (
            analyze_rfm(
                session=db_session,
                branch_ids=[],
                require_consistent_snapshot=False,
            ).scored_customer_count
            == 0
        )
