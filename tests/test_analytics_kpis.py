# tests/test_analytics_kpis.py
"""
Tests for P4-T01: Executive KPI, Branch & Sales Rep Analytics.

Unit tests:
- Cancelled & draft invoice exclusion by default (`include_cancelled=False`), counted when toggled
- Zero-row filter produces zeroed `Decimal` KPI dict without `ZeroDivisionError`
- Branch breakdown, rep ranking, payment mix, refund deduction, daily/weekly trends,
  and graceful empty vs populated `sales_targets` target attainment (including zero-target guard)
- Read-only `analytics`-only schema enforcement, date-range validation, & pending-ORM session guard

Integration tests (`-m integration`, savepoint-isolated `db_session`):
- Python KPIs match direct PostgreSQL `SUM(...)`/`COUNT(...)` queries on `analytics`
  (396 valid orders, 409 total with cancelled, exact 1,045,974.22 / 1,088,639.22 totals,
  327 active customers, branch sums, rep ranking sum, payment receipts parity, empty `sales_targets`)
- Interactive branch, rep, and date window filters reconcile 100% with SQL
"""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from sqlalchemy import Integer, text
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from ai.advisor import AIAdvisor
from ai.client import OllamaClient
from analytics.kpis import (
    KPIFilter,
    compute_executive_kpis,
    compute_kpis_from_records,
)
from etl.pipeline import run_etl_pipeline


def _make_offline_advisor() -> AIAdvisor:
    client = MagicMock(spec=OllamaClient)
    client.is_available.return_value = False
    return AIAdvisor(client=client)


def _synthetic_records():
    branches = [
        {"branch_id": 1, "name": "Cairo Main", "active": True},
        {"branch_id": 2, "name": "Alexandria", "active": True},
    ]
    sales_people = [
        {"sales_person_id": 10, "branch_id": 1, "name": "Rep Alpha", "active": True},
        {"sales_person_id": 20, "branch_id": 2, "name": "Rep Beta", "active": True},
        {"sales_person_id": 30, "branch_id": 1, "name": "Rep Gamma", "active": False},
    ]
    invoices = [
        {
            "invoice_id": 101,
            "customer_id": 1,
            "branch_id": 1,
            "sales_person_id": 10,
            "status": "DELIVERED",
            "is_draft": False,
            "is_valid_order": True,
            "subtotal": Decimal("1000.00"),
            "discount_amount": Decimal("50.00"),
            "shipping_price": Decimal("25.00"),
            "total": Decimal("975.00"),
            "paid_amount": Decimal("800.00"),
            "remaining_amount": Decimal("175.00"),
            "cairo_date": date(2026, 11, 2),  # Monday
        },
        {
            "invoice_id": 102,
            "customer_id": 2,
            "branch_id": 2,
            "sales_person_id": 20,
            "status": "NEW",
            "is_draft": False,
            "is_valid_order": True,
            "subtotal": Decimal("500.00"),
            "discount_amount": Decimal("0.00"),
            "shipping_price": Decimal("0.00"),
            "total": Decimal("500.00"),
            "paid_amount": Decimal("500.00"),
            "remaining_amount": Decimal("0.00"),
            "cairo_date": date(2026, 11, 4),  # Wednesday (same ISO week as Nov 2)
        },
        {
            "invoice_id": 103,
            "customer_id": 3,
            "branch_id": 1,
            "sales_person_id": 10,
            "status": "CANCELLED",
            "is_draft": False,
            "is_valid_order": False,
            "subtotal": Decimal("300.00"),
            "discount_amount": Decimal("0.00"),
            "shipping_price": Decimal("0.00"),
            "total": Decimal("300.00"),
            "paid_amount": Decimal("100.00"),
            "remaining_amount": Decimal("200.00"),
            "cairo_date": date(2026, 11, 4),
        },
        {
            "invoice_id": 104,
            "customer_id": 4,
            "branch_id": 2,
            "sales_person_id": 20,
            "status": "NEW",
            "is_draft": True,
            "is_valid_order": False,
            "subtotal": Decimal("200.00"),
            "discount_amount": Decimal("0.00"),
            "shipping_price": Decimal("0.00"),
            "total": Decimal("200.00"),
            "paid_amount": Decimal("0.00"),
            "remaining_amount": Decimal("200.00"),
            "cairo_date": date(2026, 11, 9),  # Next Monday
        },
    ]
    payments = [
        {"payment_id": 1, "invoice_id": 101, "branch_id": 1, "amount": Decimal("800.00"), "method": "cash", "cairo_date": date(2026, 11, 2)},
        {"payment_id": 2, "invoice_id": 102, "branch_id": 2, "amount": Decimal("500.00"), "method": "instapay", "cairo_date": date(2026, 11, 4)},
        {"payment_id": 3, "invoice_id": 103, "branch_id": 1, "amount": Decimal("100.00"), "method": "cash", "cairo_date": date(2026, 11, 4)},
    ]
    refunds = [
        {"source_pk": 1, "invoice_id": 101, "branch_id": 1, "amount": Decimal("75.00"), "cairo_date": date(2026, 11, 3)},
    ]
    return {
        "invoices": invoices,
        "branches": branches,
        "sales_people": sales_people,
        "payments": payments,
        "refunds": refunds,
    }


# ---------------------------------------------------------------------------
# Unit Tests
# ---------------------------------------------------------------------------
class TestExecutiveKPIsUnit:
    """Pure KPI arithmetic, filter semantics, zero-row guards, and schema enforcement."""

    def test_cancelled_and_draft_excluded_by_default_and_included_when_toggled(self):
        rec = _synthetic_records()

        # Default: excludes invoice 103 (CANCELLED) and 104 (draft)
        res_valid = compute_kpis_from_records(**rec)
        k = res_valid.kpis
        assert k.order_count == 2
        assert k.active_customers == 2
        assert k.gross_sales == Decimal("1500.00")
        assert k.discount_total == Decimal("50.00")
        assert k.shipping_total == Decimal("25.00")
        assert k.invoiced_total == Decimal("1475.00")
        assert k.refunds_count == 1
        assert k.refunds_amount == Decimal("75.00")
        assert k.net_sales == Decimal("1400.00")
        assert k.total_collected == Decimal("1300.00")
        assert k.payment_receipts_total == Decimal("1300.00")
        assert k.outstanding_receivables == Decimal("175.00")
        assert k.aov == Decimal("737.50")
        assert k.collection_rate_pct == Decimal("88.14")
        assert k.refund_rate_pct == Decimal("5.08")
        assert res_valid.targets_available is False
        assert all(rp.target_attainment_pct is None for rp in res_valid.sales_rep_ranking)

        # Toggle include_cancelled=True: counts all 4 invoices including CANCELLED + draft
        res_all = compute_kpis_from_records(
            **rec, kpi_filter=KPIFilter(include_cancelled=True)
        )
        assert res_all.kpis.order_count == 4
        assert res_all.kpis.invoiced_total == Decimal("1975.00")
        assert res_all.kpis.total_collected == Decimal("1400.00")
        assert res_all.kpis.payment_receipts_total == Decimal("1400.00")
        assert res_all.kpis.net_sales == Decimal("1900.00")

    def test_zero_row_filter_returns_zeroed_kpis_without_zerodivision(self):
        rec = _synthetic_records()
        res_empty = compute_kpis_from_records(
            **rec,
            kpi_filter=KPIFilter(
                date_from=date(2099, 1, 1),
                date_to=date(2099, 1, 31),
            ),
        )
        d = res_empty.kpis.to_metric_dict()
        assert d["order_count"] == 0
        assert d["active_customers"] == 0
        assert d["gross_sales"] == Decimal("0.00")
        assert d["net_sales"] == Decimal("0.00")
        assert d["aov"] == Decimal("0.00")
        assert d["collection_rate"] == Decimal("0.0000")
        assert d["collection_rate_pct"] == Decimal("0.00")
        assert d["refunds_amount"] == Decimal("0.00")
        assert d["refund_rate"] == Decimal("0.0000")
        assert res_empty.daily_trend == []
        assert res_empty.weekly_trend == []

    def test_branch_rep_target_attainment_and_continuous_trends(self):
        rec = _synthetic_records()
        targets = [
            {"sales_person_id": 10, "month": "2026-11", "target_amount": Decimal("1800.00")},
            {"sales_person_id": 20, "month": "2026-11", "target_amount": Decimal("0.00")},  # Zero-target guard
            {"sales_person_id": 10, "month": "2026-10", "target_amount": Decimal("9999.00")},  # Out of Nov range
        ]
        res = compute_kpis_from_records(
            **rec,
            sales_targets=targets,
            kpi_filter=KPIFilter(date_from=date(2026, 11, 2), date_to=date(2026, 11, 4)),
        )
        assert res.targets_available is True

        # Branch breakdown sums to overall invoiced_total
        assert sum(b.invoiced_total for b in res.branch_breakdown) == res.kpis.invoiced_total
        assert sum(b.net_sales for b in res.branch_breakdown) == res.kpis.net_sales

        # Rep Alpha (rank 1): net_sales = 975 - 75 = 900.00 / 1800.00 = 50.00%
        rep1 = res.sales_rep_ranking[0]
        assert rep1.rank == 1 and rep1.sales_person_id == 10
        assert rep1.net_sales == Decimal("900.00")
        assert rep1.target_amount == Decimal("1800.00")
        assert rep1.target_attainment_pct == Decimal("50.00")

        # Rep Beta (rank 2): target_amount == 0.00 -> target_attainment_pct is cleanly None
        rep2 = res.sales_rep_ranking[1]
        assert rep2.sales_person_id == 20
        assert rep2.target_amount == Decimal("0.00")
        assert rep2.target_attainment_pct is None

        # Continuous daily trend for Nov 2..Nov 4 (3 days including zero-order Nov 3 refund day)
        assert [p.period_start for p in res.daily_trend] == [
            date(2026, 11, 2),
            date(2026, 11, 3),
            date(2026, 11, 4),
        ]
        assert res.daily_trend[1].order_count == 0
        assert res.daily_trend[1].refunds_amount == Decimal("75.00")
        assert res.daily_trend[1].net_sales == Decimal("-75.00")
        assert len(res.weekly_trend) == 1
        assert res.weekly_trend[0].net_sales == Decimal("1400.00")

        # DataFrame accessors work cleanly for Streamlit dashboards
        assert len(res.branch_breakdown_df()) == 2
        assert len(res.sales_rep_ranking_df()) == 3
        assert len(res.daily_trend_df()) == 3
        assert len(res.weekly_trend_df()) == 1

    def test_schema_date_and_pending_orm_guards(self):
        with pytest.raises(PermissionError, match="analytics"):
            compute_executive_kpis(analytics_schema="raw")
        with pytest.raises(PermissionError, match="analytics"):
            compute_executive_kpis(analytics_schema="staging")
        with pytest.raises(ValueError, match="date_from"):
            KPIFilter(date_from=date(2026, 11, 10), date_to=date(2026, 11, 1))

        class _Base(DeclarativeBase):
            pass

        class _Tmp(_Base):
            __tablename__ = "tmp_kpi"
            id: Mapped[int] = mapped_column(Integer, primary_key=True)

        pending = Session()
        pending.add(_Tmp(id=1))
        with pytest.raises(ValueError, match="pending ORM changes"):
            compute_executive_kpis(session=pending)

    def test_to_metric_dict_and_date_max_loop_guard(self):
        rec = _synthetic_records()
        res = compute_kpis_from_records(**rec)
        metric_dict = res.kpis.to_metric_dict()
        assert isinstance(metric_dict["gross_sales"], Decimal)
        assert isinstance(metric_dict["net_sales"], Decimal)
        json_payload = json.dumps(res.kpis.model_dump(mode="json"))
        assert '"net_sales"' in json_payload

        # Single-day filter with activity at date.max must not overflow cur + timedelta(days=1)
        res_max = compute_kpis_from_records(
            invoices=[
                {
                    "invoice_id": 1,
                    "customer_id": 1,
                    "branch_id": 1,
                    "sales_person_id": 10,
                    "status": "DELIVERED",
                    "is_draft": False,
                    "is_valid_order": True,
                    "subtotal": Decimal("100.00"),
                    "discount_amount": Decimal("0.00"),
                    "shipping_price": Decimal("0.00"),
                    "total": Decimal("100.00"),
                    "paid_amount": Decimal("100.00"),
                    "remaining_amount": Decimal("0.00"),
                    "cairo_date": date.max,
                }
            ],
            branches=[],
            sales_people=[],
            payments=[],
            refunds=[],
            calendar_dates=[],
            kpi_filter=KPIFilter(date_from=date.max, date_to=date.max),
            fill_zero_days=True,
        )
        assert [p.period_start for p in res_max.daily_trend] == [date.max]

    def test_dataframe_missing_dates_zero_invoice_id_and_missing_branch_dim(self):
        branches = [{"branch_id": 1, "name": "Cairo Main", "active": True}]
        sales_people = [{"sales_person_id": 10, "branch_id": 1, "active": True}]
        inv_df = pd.DataFrame(
            [
                {
                    "invoice_id": 0,
                    "customer_id": 1,
                    "branch_id": 1,
                    "sales_person_id": 10,
                    "status": "DELIVERED",
                    "is_draft": False,
                    "is_valid_order": True,
                    "subtotal": Decimal("200.00"),
                    "discount_amount": Decimal("0.00"),
                    "shipping_price": Decimal("0.00"),
                    "total": Decimal("200.00"),
                    "paid_amount": Decimal("200.00"),
                    "remaining_amount": Decimal("0.00"),
                    "cairo_date": pd.Timestamp("2026-11-02"),
                },
                {
                    "invoice_id": 101,
                    "customer_id": 2,
                    "branch_id": 77,  # Missing from dim_branches
                    "sales_person_id": 10,
                    "status": "DELIVERED",
                    "is_draft": False,
                    "is_valid_order": True,
                    "subtotal": Decimal("100.00"),
                    "discount_amount": Decimal("0.00"),
                    "shipping_price": Decimal("0.00"),
                    "total": Decimal("100.00"),
                    "paid_amount": Decimal("100.00"),
                    "remaining_amount": Decimal("0.00"),
                    "cairo_date": pd.Timestamp("2026-11-02"),
                },
                {
                    "invoice_id": 102,
                    "customer_id": 3,
                    "branch_id": 1,
                    "sales_person_id": 10,
                    "status": "DELIVERED",
                    "is_draft": False,
                    "is_valid_order": True,
                    "subtotal": Decimal("999.00"),
                    "discount_amount": Decimal("0.00"),
                    "shipping_price": Decimal("0.00"),
                    "total": Decimal("999.00"),
                    "paid_amount": Decimal("999.00"),
                    "remaining_amount": Decimal("0.00"),
                    "cairo_date": pd.NaT,
                },
            ]
        )
        ref_df = pd.DataFrame(
            [
                {
                    "source_pk": 1,
                    "invoice_id": 0,
                    "branch_id": 1,
                    "amount": Decimal("50.00"),
                    "cairo_date": pd.Timestamp("2026-11-03"),
                },
                {
                    "source_pk": 2,
                    "invoice_id": 0,
                    "branch_id": 1,
                    "amount": Decimal("25.00"),
                    "cairo_date": pd.NaT,
                },
            ]
        )
        res = compute_kpis_from_records(
            invoices=inv_df,
            branches=branches,
            sales_people=sales_people,
            payments=[],
            refunds=ref_df,
            calendar_dates=[],
            kpi_filter=KPIFilter(date_from=date(2026, 11, 2), date_to=date(2026, 11, 4)),
        )
        assert res.kpis.order_count == 2
        assert res.kpis.invoiced_total == Decimal("300.00")
        assert res.kpis.refunds_amount == Decimal("50.00")
        assert res.kpis.net_sales == Decimal("250.00")

        by_branch = {b.branch_id: b for b in res.branch_breakdown}
        assert by_branch[1].refunds_amount == Decimal("50.00")
        assert by_branch[77].branch_name == "Branch #77"
        assert sum(b.invoiced_total for b in res.branch_breakdown) == res.kpis.invoiced_total
        assert res.sales_rep_ranking[0].net_sales == Decimal("250.00")

    def test_cross_branch_rep_refund_only_rep_and_pseudonymous_names(self):
        rec = _synthetic_records()
        # Rep 20 (home branch 2) sells on branch 1; Rep 40 only has a matched refund in window
        rec["sales_people"].append(
            {"sales_person_id": 40, "branch_id": 1, "name": "Secret Person Name", "active": True}
        )
        rec["invoices"].append(
            {
                "invoice_id": 105,
                "customer_id": 5,
                "branch_id": 1,
                "sales_person_id": 20,
                "status": "DELIVERED",
                "is_draft": False,
                "is_valid_order": True,
                "subtotal": Decimal("400.00"),
                "discount_amount": Decimal("0.00"),
                "shipping_price": Decimal("0.00"),
                "total": Decimal("400.00"),
                "paid_amount": Decimal("400.00"),
                "remaining_amount": Decimal("0.00"),
                "cairo_date": date(2026, 11, 4),
            }
        )
        rec["invoices"].append(
            {
                "invoice_id": 106,
                "customer_id": 6,
                "branch_id": 1,
                "sales_person_id": 40,
                "status": "DELIVERED",
                "is_draft": False,
                "is_valid_order": True,
                "subtotal": Decimal("300.00"),
                "discount_amount": Decimal("0.00"),
                "shipping_price": Decimal("0.00"),
                "total": Decimal("300.00"),
                "paid_amount": Decimal("300.00"),
                "remaining_amount": Decimal("0.00"),
                "cairo_date": date(2026, 10, 20),  # Prior to filtered window
            }
        )
        rec["refunds"].append(
            {
                "source_pk": 99,
                "invoice_id": 106,
                "branch_id": 1,
                "amount": Decimal("60.00"),
                "cairo_date": date(2026, 11, 4),  # Refund inside Nov 2..Nov 4 window
            }
        )

        res = compute_kpis_from_records(
            **rec,
            kpi_filter=KPIFilter(
                date_from=date(2026, 11, 2),
                date_to=date(2026, 11, 4),
                branch_ids=(1,),
            ),
        )
        rep_by_id = {r.sales_person_id: r for r in res.sales_rep_ranking}
        assert 20 in rep_by_id
        assert rep_by_id[20].branch_id == 2
        assert rep_by_id[20].invoiced_total == Decimal("400.00")
        assert 40 in rep_by_id
        assert rep_by_id[40].net_sales == Decimal("-60.00")
        assert sum(r.invoiced_total for r in res.sales_rep_ranking) == res.kpis.invoiced_total
        assert sum(r.net_sales for r in res.sales_rep_ranking) == res.kpis.net_sales

        names = [r.sales_person_name for r in res.sales_rep_ranking]
        assert all(
            not any(pii in n for pii in ("Rep Alpha", "Rep Beta", "Rep Gamma", "Secret Person Name"))
            for n in names
        )
        assert rep_by_id[10].sales_person_name == "Rep #10"
        assert rep_by_id[20].sales_person_name == "Rep #20"
        assert rep_by_id[40].sales_person_name == "Rep #40"

    def test_started_tx_rolls_back_only_when_started_by_helper(self):
        mock_sess = MagicMock(spec=Session)
        mock_sess.new = ()
        mock_sess.dirty = ()
        mock_sess.deleted = ()
        mock_sess.get_bind.return_value.in_transaction.return_value = False
        mock_sess.in_transaction.side_effect = [False, True]
        mock_sess.execute.side_effect = RuntimeError("SET TRANSACTION READ ONLY failed")

        with (
            patch("analytics.kpis.begin_repeatable_read_sync") as begin_rr,
            pytest.raises(RuntimeError, match="READ ONLY"),
        ):
            compute_executive_kpis(session=mock_sess)

        begin_rr.assert_called_once_with(mock_sess)
        mock_sess.rollback.assert_called_once_with()

        # Active caller tx already in REPEATABLE READ + READ ONLY must NOT be rolled back
        active_sess = MagicMock(spec=Session)
        active_sess.new = ()
        active_sess.dirty = ()
        active_sess.deleted = ()
        active_sess.in_transaction.return_value = True

        def _exec_side_effect(stmt, *args, **kwargs):
            sql = str(stmt)
            m = MagicMock()
            if "SHOW transaction_isolation" in sql:
                m.scalar.return_value = "repeatable read"
            elif "SHOW transaction_read_only" in sql:
                m.scalar.return_value = "on"
            elif "to_regclass" in sql:
                m.scalar_one.return_value = None
            else:
                m.mappings.return_value.all.return_value = []
            return m

        active_sess.execute.side_effect = _exec_side_effect
        compute_executive_kpis(session=active_sess)
        active_sess.rollback.assert_not_called()


# ---------------------------------------------------------------------------
# Integration Tests (Savepoint-Isolated PostgreSQL `db_session`)
# ---------------------------------------------------------------------------
@pytest.mark.integration
class TestExecutiveKPIsIntegration:
    """Reconcile `analytics.kpis` outputs directly against PostgreSQL SQL queries."""

    @staticmethod
    def _ensure_analytics(db_session) -> None:
        has_ana = db_session.execute(text("SELECT to_regclass('analytics.fact_invoices')")).scalar_one()
        if has_ana is None:
            run_etl_pipeline(
                source_schema="raw",
                staging_schema="staging",
                analytics_schema="analytics",
                session=db_session,
                advisor=_make_offline_advisor(),
                check_ai_availability=False,
                executed_by="pytest_kpis",
            )

    def test_live_kpis_match_direct_sql_and_cancelled_toggle(self, db_session):
        self._ensure_analytics(db_session)

        # 0. Caller active READ COMMITTED / writable tx is rejected unless explicitly opted out
        with pytest.raises(ValueError, match="REPEATABLE READ"):
            compute_executive_kpis(session=db_session)

        # 1. Default valid-orders KPI summary matches raw SQL on analytics
        res = compute_executive_kpis(session=db_session, require_consistent_snapshot=False)
        sql_valid = db_session.execute(
            text(
                "SELECT COUNT(*) AS cnt, "
                "COUNT(DISTINCT customer_id) AS custs, "
                "COALESCE(SUM(subtotal), 0) AS gross, "
                "COALESCE(SUM(discount_amount), 0) AS disc, "
                "COALESCE(SUM(total), 0) AS total_sum, "
                "COALESCE(SUM(paid_amount), 0) AS paid_sum, "
                "COALESCE(SUM(remaining_amount), 0) AS rem_sum "
                "FROM analytics.fact_invoices WHERE is_valid_order = TRUE"
            )
        ).mappings().one()

        assert res.kpis.order_count == int(sql_valid["cnt"]) == 396
        assert res.kpis.active_customers == int(sql_valid["custs"]) == 327
        assert res.kpis.gross_sales == Decimal(sql_valid["gross"])
        assert res.kpis.discount_total == Decimal(sql_valid["disc"])
        assert res.kpis.invoiced_total == Decimal(sql_valid["total_sum"]) == Decimal("1045974.22")
        assert res.kpis.total_collected == Decimal(sql_valid["paid_sum"])
        assert res.kpis.outstanding_receivables == Decimal(sql_valid["rem_sum"])
        assert res.targets_available is False

        # Branch breakdown and sales rep ranking sum identically to overall totals
        assert sum(b.invoiced_total for b in res.branch_breakdown) == res.kpis.invoiced_total
        assert sum(b.order_count for b in res.branch_breakdown) == res.kpis.order_count
        assert sum(r.invoiced_total for r in res.sales_rep_ranking) == res.kpis.invoiced_total
        assert sum(r.order_count for r in res.sales_rep_ranking) == res.kpis.order_count
        assert res.sales_rep_ranking == sorted(
            res.sales_rep_ranking, key=lambda r: r.rank
        )
        assert [p.order_count for p in res.daily_trend] and sum(
            p.order_count for p in res.daily_trend
        ) == res.kpis.order_count
        assert sum(p.invoiced_total for p in res.weekly_trend) == res.kpis.invoiced_total

        # No PII rep names emitted
        assert all(
            r.sales_person_name.startswith("Rep #") or r.sales_person_name == "Unassigned Rep"
            for r in res.sales_rep_ranking
        )

        # 2. Toggle include_cancelled=True -> includes all 409 invoices
        res_all = compute_executive_kpis(
            session=db_session,
            include_cancelled=True,
            require_consistent_snapshot=False,
        )
        sql_all = db_session.execute(
            text(
                "SELECT COUNT(*) AS cnt, COALESCE(SUM(total), 0) AS total_sum "
                "FROM analytics.fact_invoices"
            )
        ).mappings().one()
        assert res_all.kpis.order_count == int(sql_all["cnt"]) == 409
        assert res_all.kpis.invoiced_total == Decimal(sql_all["total_sum"]) == Decimal("1088639.22")

    def test_filtered_date_branch_rep_and_empty_date_queries_reconcile_with_sql(self, db_session):
        self._ensure_analytics(db_session)

        bounds = db_session.execute(
            text(
                "SELECT MIN(cairo_date) AS dmin, MAX(cairo_date) AS dmax "
                "FROM analytics.fact_invoices WHERE is_valid_order = TRUE"
            )
        ).mappings().one()
        d_mid = bounds["dmin"] + (bounds["dmax"] - bounds["dmin"]) // 2

        top_rep_row = db_session.execute(
            text(
                "SELECT sales_person_id, branch_id "
                "FROM analytics.fact_invoices WHERE is_valid_order = TRUE AND cairo_date >= :dmid "
                "GROUP BY sales_person_id, branch_id ORDER BY SUM(total) DESC LIMIT 1"
            ),
            {"dmid": d_mid},
        ).mappings().one()

        filtered = compute_executive_kpis(
            session=db_session,
            date_from=d_mid,
            date_to=bounds["dmax"],
            branch_ids=[int(top_rep_row["branch_id"])],
            sales_person_ids=[int(top_rep_row["sales_person_id"])],
            require_consistent_snapshot=False,
        )
        sql_filt = db_session.execute(
            text(
                "SELECT COUNT(*) AS cnt, COALESCE(SUM(total), 0) AS total_sum, "
                "COALESCE(SUM(paid_amount), 0) AS paid_sum "
                "FROM analytics.fact_invoices "
                "WHERE is_valid_order = TRUE AND cairo_date BETWEEN :dfrom AND :dto "
                "AND branch_id = :bid AND sales_person_id = :spid"
            ),
            {
                "dfrom": d_mid,
                "dto": bounds["dmax"],
                "bid": int(top_rep_row["branch_id"]),
                "spid": int(top_rep_row["sales_person_id"]),
            },
        ).mappings().one()

        assert filtered.kpis.order_count == int(sql_filt["cnt"])
        assert filtered.kpis.invoiced_total == Decimal(sql_filt["total_sum"])
        assert filtered.kpis.total_collected == Decimal(sql_filt["paid_sum"])

        # Out-of-range DB query produces zeroed metrics without ZeroDivisionError
        zero_res = compute_executive_kpis(
            session=db_session,
            date_from=date(2099, 1, 1),
            date_to=date(2099, 1, 31),
            require_consistent_snapshot=False,
        )
        assert zero_res.kpis.order_count == 0
        assert zero_res.kpis.invoiced_total == Decimal("0.00")
        assert zero_res.kpis.aov == Decimal("0.00")
        assert zero_res.kpis.collection_rate_pct == Decimal("0.00")

    def test_reuses_repeatable_read_only_caller_transaction_without_rollback(self, db_session):
        self._ensure_analytics(db_session)
        engine = db_session.get_bind().engine
        with engine.connect() as chk_conn:
            has_committed = chk_conn.execute(
                text("SELECT to_regclass('analytics.fact_invoices')")
            ).scalar_one()
        if has_committed is None:
            pytest.skip("analytics schema not committed outside savepoint fixture")

        with Session(bind=engine) as rr_session:
            rr_session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            rr_session.execute(text("SET TRANSACTION READ ONLY"))
            assert rr_session.in_transaction() is True
            res = compute_executive_kpis(session=rr_session)
            assert res.kpis.order_count == 396
            assert rr_session.in_transaction() is True
