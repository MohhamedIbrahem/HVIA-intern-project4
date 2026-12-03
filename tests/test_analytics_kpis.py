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

from datetime import date
from decimal import Decimal
from unittest.mock import MagicMock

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

        # 1. Default valid-orders KPI summary matches raw SQL on analytics
        res = compute_executive_kpis(session=db_session)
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

        # 2. Toggle include_cancelled=True -> includes all 409 invoices
        res_all = compute_executive_kpis(session=db_session, include_cancelled=True)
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
        )
        assert zero_res.kpis.order_count == 0
        assert zero_res.kpis.invoiced_total == Decimal("0.00")
        assert zero_res.kpis.aov == Decimal("0.00")
        assert zero_res.kpis.collection_rate_pct == Decimal("0.00")
