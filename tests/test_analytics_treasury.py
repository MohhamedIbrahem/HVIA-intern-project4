# tests/test_analytics_treasury.py
"""
Tests for P4-T04: Treasury Reconciliation & Discrepancy Engine.

Covers:
- Controlled ledger formula: Net Cash = Additions + Payments - Refunds - Expenses - SupplierPayments (+ Partner Net)
- Branch x Method treasury report and consolidated accounting summary DataFrames
- Injected mismatches (invoice_payment_mismatch, invoice_balance_mismatch, missing_payment_proof,
  overpaid_invoice, excess_refund, orphan_payment, orphan_refund) classified with exact variances
- Empty optional tables (`refunds=()`, `supplier_payments=()`) yield `0.00` totals without join errors
- Pandas missing scalars, `0`-ID preservation, bare-string filter rejection, & read-only snapshot guards
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from analytics.treasury import (
    AccountingSummary,
    TreasuryFilter,
    TreasuryReconciliationReport,
    analyze_treasury,
    analyze_treasury_from_records,
)


def _controlled_ledger_tables():
    branches = [
        {"branch_id": 1, "name": "Cairo Main"},
        {"branch_id": 2, "name": "Alexandria"},
    ]
    # Net Cash = +1000 (Additions) + 800 (Payments) - 100 (Refunds) - 250 (Expenses)
    #            - 300 (SupplierPayments) + (400 - 150) (Partner Net = +250)
    #          = 1400.00
    additions = [
        {"id": 1, "branch_id": 1, "method": "cash", "amount": Decimal("1000.00"), "created_at": date(2026, 2, 1)},
    ]
    invoices = [
        {
            "invoice_id": 10,
            "branch_id": 1,
            "status": "DELIVERED",
            "is_draft": False,
            "is_valid_order": True,
            "total": Decimal("500.00"),
            "paid_amount": Decimal("500.00"),
            "remaining_amount": Decimal("0.00"),
            "cairo_date": date(2026, 2, 2),
        },
        {
            "invoice_id": 11,
            "branch_id": 2,
            "status": "DELIVERED",
            "is_draft": False,
            "is_valid_order": True,
            "total": Decimal("400.00"),
            "paid_amount": Decimal("300.00"),
            "remaining_amount": Decimal("100.00"),
            "cairo_date": date(2026, 2, 3),
        },
    ]
    payments = [
        {"payment_id": 201, "invoice_id": 10, "branch_id": 1, "method": "cash", "amount": Decimal("500.00"), "has_proof": True, "cairo_date": date(2026, 2, 2)},
        {"payment_id": 202, "invoice_id": 11, "branch_id": 2, "method": "instapay", "amount": Decimal("300.00"), "has_proof": True, "cairo_date": date(2026, 2, 3)},
    ]
    refunds = [
        {"id": 301, "invoice_id": 10, "payment_method": "cash", "amount": Decimal("100.00"), "created_at": date(2026, 2, 4)},
    ]
    expenses = [
        {"expense_id": 401, "branch_id": 1, "method": "cash", "amount": Decimal("250.00"), "cairo_date": date(2026, 2, 5)},
    ]
    partner_transactions = [
        {"id": 501, "branch_id": 2, "method": "bank", "transaction_type": "deposit", "amount": Decimal("400.00"), "created_at": date(2026, 2, 6)},
        {"id": 502, "branch_id": 2, "method": "bank", "transaction_type": "withdrawal", "amount": Decimal("150.00"), "created_at": date(2026, 2, 7)},
    ]
    supplier_payments = [
        {"id": 601, "method": "bank", "amount": Decimal("300.00"), "paid_at": date(2026, 2, 8)},
    ]
    return {
        "branches": branches,
        "treasury_additions": additions,
        "invoices": invoices,
        "payments": payments,
        "refunds": refunds,
        "expenses": expenses,
        "partner_transactions": partner_transactions,
        "supplier_payments": supplier_payments,
    }


class TestTreasuryCashAndReconciliationUnit:
    """Verify exact ledger identity, mismatch classification, empty tables, and edge guards."""

    def test_controlled_ledger_exact_net_cash_formula(self):
        data = _controlled_ledger_tables()
        report = analyze_treasury_from_records(**data)
        assert isinstance(report, TreasuryReconciliationReport)

        acc = report.accounting_summary
        assert isinstance(acc, AccountingSummary)
        assert acc.treasury_additions_total == Decimal("1000.00")
        assert acc.payments_total == Decimal("800.00")
        assert acc.refunds_total == Decimal("100.00")
        assert acc.expenses_total == Decimal("250.00")
        assert acc.supplier_payments_total == Decimal("300.00")
        assert acc.partner_inflows_total == Decimal("400.00")
        assert acc.partner_outflows_total == Decimal("150.00")
        assert acc.partner_net_total == Decimal("250.00")

        expected_net = (
            acc.treasury_additions_total
            + acc.payments_total
            - acc.refunds_total
            - acc.expenses_total
            - acc.supplier_payments_total
            + acc.partner_net_total
        )
        assert acc.net_cash == expected_net == Decimal("1400.00")
        assert report.total_mismatch_count == 0
        assert report.total_abs_variance == Decimal("0.00")

        # Treasury report DataFrame sums cleanly to consolidated net_cash
        t_df = report.treasury_report_df()
        assert not t_df.empty
        assert sum(r.net_cash for r in report.treasury_report) == Decimal("1400.00")
        assert len(report.accounting_summary_df()) == 1
        assert not report.branch_summary_df().empty
        assert len(report.reconciliation_report_df()) == 2
        assert report.mismatches_df().empty

    def test_injected_mismatches_classified_with_exact_variance(self):
        branches = [{"branch_id": 1, "name": "Cairo Main"}]
        invoices = [
            # 1. Stored paid_amount (300) != matched payments (250) -> invoice_payment_mismatch (-50.00)
            {"invoice_id": 1, "branch_id": 1, "is_valid_order": True, "total": Decimal("300.00"), "paid_amount": Decimal("300.00"), "remaining_amount": Decimal("0.00"), "cairo_date": date(2026, 2, 1)},
            # 2. total (200) != paid (100) + remaining (50) -> invoice_balance_mismatch (+50.00)
            {"invoice_id": 2, "branch_id": 1, "is_valid_order": True, "total": Decimal("200.00"), "paid_amount": Decimal("100.00"), "remaining_amount": Decimal("50.00"), "cairo_date": date(2026, 2, 1)},
            # 3. Payment lacks proof -> missing_payment_proof (+120.00)
            {"invoice_id": 3, "branch_id": 1, "is_valid_order": True, "total": Decimal("120.00"), "paid_amount": Decimal("120.00"), "remaining_amount": Decimal("0.00"), "cairo_date": date(2026, 2, 2)},
            # 4. Refund (150) > matched payment (100) -> excess_refund (+50.00)
            {"invoice_id": 4, "branch_id": 1, "is_valid_order": True, "total": Decimal("100.00"), "paid_amount": Decimal("100.00"), "remaining_amount": Decimal("0.00"), "cairo_date": date(2026, 2, 3)},
        ]
        payments = [
            {"payment_id": 10, "invoice_id": 1, "branch_id": 1, "method": "cash", "amount": Decimal("250.00"), "has_proof": True, "cairo_date": date(2026, 2, 1)},
            {"payment_id": 11, "invoice_id": 2, "branch_id": 1, "method": "cash", "amount": Decimal("100.00"), "has_proof": True, "cairo_date": date(2026, 2, 1)},
            {"payment_id": 12, "invoice_id": 3, "branch_id": 1, "method": "instapay", "amount": Decimal("120.00"), "has_proof": False, "cairo_date": date(2026, 2, 2)},
            {"payment_id": 13, "invoice_id": 4, "branch_id": 1, "method": "cash", "amount": Decimal("100.00"), "has_proof": True, "cairo_date": date(2026, 2, 3)},
            # 5. Orphan payment referencing non-existent invoice_id=999
            {"payment_id": 14, "invoice_id": 999, "branch_id": 1, "method": "cash", "amount": Decimal("75.00"), "has_proof": True, "cairo_date": date(2026, 2, 4)},
        ]
        refunds = [
            {"id": 20, "invoice_id": 4, "payment_method": "cash", "amount": Decimal("150.00"), "created_at": date(2026, 2, 3)},
            # 6. Orphan refund referencing missing invoice_id=888
            {"id": 21, "invoice_id": 888, "payment_method": "cash", "amount": Decimal("40.00"), "created_at": date(2026, 2, 4)},
        ]
        report = analyze_treasury_from_records(
            branches=branches,
            invoices=invoices,
            payments=payments,
            refunds=refunds,
        )
        by_key = {r.entity_key: r for r in report.reconciliation_report}

        assert by_key["invoice:1"].category == "invoice_payment_mismatch"
        assert by_key["invoice:1"].variance_amount == Decimal("-50.00")

        assert by_key["invoice:2"].category == "invoice_balance_mismatch"
        assert by_key["invoice:2"].variance_amount == Decimal("50.00")

        assert by_key["invoice:3"].category == "missing_payment_proof"
        assert by_key["invoice:3"].variance_amount == Decimal("120.00")

        assert by_key["invoice:4"].category == "excess_refund"
        assert by_key["invoice:4"].variance_amount == Decimal("50.00")

        assert by_key["orphan_payment:14"].category == "orphan_payment"
        assert by_key["orphan_payment:14"].variance_amount == Decimal("75.00")

        assert by_key["orphan_refund:21"].category == "orphan_refund"
        assert by_key["orphan_refund:21"].variance_amount == Decimal("-40.00")

        assert report.total_mismatch_count == 6
        assert report.total_abs_variance == Decimal("385.00")
        assert len(report.mismatches_df()) == 6

    def test_empty_refunds_and_supplier_payments_return_zero_without_errors(self):
        data = _controlled_ledger_tables()
        data["refunds"] = ()
        data["supplier_payments"] = pd.DataFrame(columns=["id", "method", "amount", "paid_at"])
        report = analyze_treasury_from_records(**data)

        assert report.accounting_summary.refunds_total == Decimal("0.00")
        assert report.accounting_summary.supplier_payments_total == Decimal("0.00")
        # 1000 + 800 - 0 - 250 - 0 + 250 = 1800.00
        assert report.accounting_summary.net_cash == Decimal("1800.00")

        empty_rep = analyze_treasury_from_records()
        assert empty_rep.accounting_summary.net_cash == Decimal("0.00")
        assert empty_rep.treasury_report_df().empty
        assert empty_rep.reconciliation_report_df().empty

    def test_zero_ids_method_branch_filters_and_guards(self):
        # Zero invoice_id / branch_id / pd.NA handling
        inv_df = pd.DataFrame(
            [
                {
                    "invoice_id": 0,
                    "branch_id": 0,
                    "status": "DELIVERED",
                    "is_draft": pd.NA,
                    "total": Decimal("100.00"),
                    "paid_amount": Decimal("100.00"),
                    "remaining_amount": Decimal("0.00"),
                    "cairo_date": pd.Timestamp("2026-02-01"),
                }
            ]
        )
        pay_df = pd.DataFrame(
            [
                {
                    "payment_id": 0,
                    "invoice_id": 0,
                    "branch_id": 0,
                    "method": "cash",
                    "amount": Decimal("100.00"),
                    "has_proof": True,
                    "cairo_date": pd.Timestamp("2026-02-01"),
                }
            ]
        )
        rep = analyze_treasury_from_records(
            branches=[{"branch_id": 0, "name": "HQ Zero"}],
            invoices=inv_df,
            payments=pay_df,
            treasury_filter=TreasuryFilter(branch_ids=[0], methods=["cash"]),
        )
        assert rep.accounting_summary.net_cash == Decimal("100.00")
        assert rep.reconciliation_report[0].invoice_id == 0
        assert rep.reconciliation_report[0].branch_name == "HQ Zero"
        assert rep.reconciliation_report[0].category == "matched"

        # Guards
        with pytest.raises(PermissionError, match="analytics"):
            analyze_treasury(analytics_schema="raw")
        with pytest.raises(PermissionError, match="analytics"):
            analyze_treasury(analytics_schema="unknown")
        with pytest.raises(TypeError, match="bare string"):
            TreasuryFilter(branch_ids="12")  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="bare string"):
            TreasuryFilter(methods="cash")  # type: ignore[arg-type]

        app_sess = MagicMock(spec=Session)
        app_sess.new = set()
        app_sess.dirty = set()
        app_sess.deleted = set()
        app_sess.in_transaction.return_value = False
        bind = MagicMock()
        bind.in_transaction.return_value = False
        app_sess.get_bind.return_value = bind
        empty_res = MagicMock()
        empty_res.mappings.return_value.all.return_value = []
        app_sess.execute.side_effect = [MagicMock(), empty_res, empty_res, empty_res, empty_res]
        with patch("analytics._common.get_app_session") as mock_app:
            mock_app.return_value.__enter__.return_value = app_sess
            out = analyze_treasury()
        assert out.accounting_summary.net_cash == Decimal("0.00")
        assert str(app_sess.execute.call_args_list[0].args[0]) == (
            "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
        )
        app_sess.rollback.assert_called_once()

    def test_coderabbit_fixes_cross_window_parents_partial_scopes_and_pd_na(self):
        # 1 + 15: Split-method & cross-date invoice should not become orphan or false mismatch
        all_parents = [
            {
                "invoice_id": 100,
                "branch_id": 1,
                "is_valid_order": True,
                "total": Decimal("100.00"),
                "paid_amount": Decimal("100.00"),
                "remaining_amount": Decimal("0.00"),
                "cairo_date": date(2026, 1, 15),
            },
            {
                "invoice_id": 101,
                "branch_id": 1,
                "is_valid_order": True,
                "total": Decimal("100.00"),
                "paid_amount": Decimal("100.00"),
                "remaining_amount": Decimal("0.00"),
                "cairo_date": date(2026, 2, 1),
            },
            {
                "invoice_id": 102,
                "branch_id": 1,
                "is_valid_order": False,
                "total": Decimal("75.00"),
                "paid_amount": Decimal("75.00"),
                "remaining_amount": Decimal("0.00"),
                "cairo_date": date(2026, 1, 20),
            },
        ]
        payments_df = pd.DataFrame(
            [
                {
                    "payment_id": 1,
                    "invoice_id": 100,
                    "method": "cash",
                    "amount": Decimal("40.00"),
                    "has_proof": True,
                    "cairo_date": date(2026, 2, 2),
                },
                {
                    "payment_id": 2,
                    "invoice_id": 101,
                    "method": "cash",
                    "amount": Decimal("40.00"),
                    "has_proof": True,
                    "cairo_date": date(2026, 2, 2),
                },
                {
                    "payment_id": 3,
                    "invoice_id": 101,
                    "method": "card",
                    "amount": Decimal("60.00"),
                    "has_proof": True,
                    "cairo_date": pd.NA,
                    "paid_at": "2026-02-02T12:00:00Z",
                },
                {
                    "payment_id": 4,
                    "invoice_id": None,
                    "branch_id": 1,
                    "method": "cash",
                    "amount": Decimal("99.00"),
                    "has_proof": True,
                    "is_valid_order": False,
                    "cairo_date": date(2026, 2, 2),
                },
                {
                    "payment_id": 5,
                    "invoice_id": 102,
                    "method": "cash",
                    "amount": Decimal("75.00"),
                    "has_proof": True,
                    "cairo_date": date(2026, 2, 2),
                },
            ]
        )
        rep = analyze_treasury_from_records(
            branches=[{"branch_id": 1, "name": "Cairo"}],
            invoices=[all_parents[1]],
            parent_invoices=all_parents,
            payments=payments_df,
            refunds=[
                {
                    "id": 9,
                    "invoice_id": 101,
                    "amount": Decimal("30.00"),
                    "method": "cash",
                    "cairo_date": date(2026, 2, 2),
                }
            ],
            treasury_filter=TreasuryFilter(
                date_from=date(2026, 2, 1),
                date_to=date(2026, 2, 28),
                methods=["cash"],
            ),
        )
        # Cash flow excludes standalone invalid payment #4 (99) and cancelled inv #102 payment (75),
        # keeping inv #100 (40) + inv #101 (40) - inv #101 refund (30) = 50.00.
        assert rep.accounting_summary.payments_total == Decimal("80.00")
        assert rep.accounting_summary.refunds_total == Decimal("30.00")
        assert rep.accounting_summary.net_cash == Decimal("50.00")
        # Payment #1 (parent inv #100 in parent_invoices) and #5 (invalid inv #102) are NOT false orphans
        assert [r.category for r in rep.reconciliation_report] == ["matched"]
        assert rep.reconciliation_report[0].invoice_id == 101
        assert rep.reconciliation_report[0].matched_payments_total == Decimal("100.00")

        # Finding 19: explicitly invalid receipt on a valid invoice is excluded in BOTH cash and reconciliation
        rep_invalid_rec = analyze_treasury_from_records(
            branches=[{"branch_id": 1, "name": "Cairo"}],
            invoices=[
                {
                    "invoice_id": 200,
                    "branch_id": 1,
                    "is_valid_order": True,
                    "total": Decimal("100.00"),
                    "paid_amount": Decimal("100.00"),
                    "remaining_amount": Decimal("0.00"),
                    "cairo_date": date(2026, 2, 5),
                }
            ],
            payments=[
                {
                    "payment_id": 21,
                    "invoice_id": 200,
                    "branch_id": 1,
                    "method": "cash",
                    "amount": Decimal("100.00"),
                    "has_proof": True,
                    "is_valid_order": False,
                    "cairo_date": date(2026, 2, 5),
                }
            ],
        )
        assert rep_invalid_rec.accounting_summary.payments_total == Decimal("0.00")
        assert rep_invalid_rec.reconciliation_report[0].matched_payments_total == Decimal("0.00")
        assert rep_invalid_rec.reconciliation_report[0].category == "invoice_payment_mismatch"

        # Finding 20: method filter keeps cash view filtered while full refunds detect excess_refund
        rep_excess_ref = analyze_treasury_from_records(
            branches=[{"branch_id": 1, "name": "Cairo"}],
            invoices=[
                {
                    "invoice_id": 300,
                    "branch_id": 1,
                    "is_valid_order": True,
                    "total": Decimal("100.00"),
                    "paid_amount": Decimal("100.00"),
                    "remaining_amount": Decimal("0.00"),
                    "cairo_date": date(2026, 2, 6),
                }
            ],
            payments=[
                {
                    "payment_id": 31,
                    "invoice_id": 300,
                    "method": "cash",
                    "amount": Decimal("40.00"),
                    "has_proof": True,
                    "cairo_date": date(2026, 2, 6),
                },
                {
                    "payment_id": 32,
                    "invoice_id": 300,
                    "method": "card",
                    "amount": Decimal("60.00"),
                    "has_proof": True,
                    "cairo_date": date(2026, 2, 6),
                },
            ],
            refunds=[
                {
                    "id": 41,
                    "invoice_id": 300,
                    "method": "cash",
                    "amount": Decimal("60.00"),
                    "cairo_date": date(2026, 2, 6),
                },
                {
                    "id": 42,
                    "invoice_id": 300,
                    "method": "card",
                    "amount": Decimal("60.00"),
                    "cairo_date": date(2026, 2, 6),
                },
            ],
            treasury_filter=TreasuryFilter(methods=["cash"]),
        )
        assert rep_excess_ref.accounting_summary.payments_total == Decimal("40.00")
        assert rep_excess_ref.accounting_summary.refunds_total == Decimal("60.00")
        assert rep_excess_ref.accounting_summary.net_cash == Decimal("-20.00")
        assert rep_excess_ref.reconciliation_report[0].category == "excess_refund"
        assert rep_excess_ref.reconciliation_report[0].matched_refunds_total == Decimal("120.00")
        assert rep_excess_ref.reconciliation_report[0].variance_amount == Decimal("20.00")

        # Finding 17: filtered loader skips parent query when no missing parent IDs exist
        flt_sess = MagicMock(spec=Session)
        flt_sess.new = set()
        flt_sess.dirty = set()
        flt_sess.deleted = set()
        flt_sess.in_transaction.return_value = False
        flt_bind = MagicMock()
        flt_bind.in_transaction.return_value = False
        flt_sess.get_bind.return_value = flt_bind
        empty_flt = MagicMock()
        empty_flt.mappings.return_value.all.return_value = []
        flt_sess.execute.side_effect = [MagicMock(), empty_flt, empty_flt, empty_flt, empty_flt]
        with patch("analytics._common.get_app_session") as mock_app:
            mock_app.return_value.__enter__.return_value = flt_sess
            flt_out = analyze_treasury(date_from=date(2026, 2, 1), date_to=date(2026, 2, 1))
        assert flt_out.accounting_summary.net_cash == Decimal("0.00")
        # 1 SET TRANSACTION + 4 base queries (no extra parent/payment/refund queries when empty)
        assert flt_sess.execute.call_count == 5

        # Finding 22 (Review #3): unified movement without explicit flag inherits receipt validity via source_pk
        rep_mov_no_flag = analyze_treasury_from_records(
            branches=[{"branch_id": 1, "name": "Cairo"}],
            invoices=[
                {
                    "invoice_id": 200,
                    "branch_id": 1,
                    "is_valid_order": True,
                    "total": Decimal("100.00"),
                    "paid_amount": Decimal("100.00"),
                    "remaining_amount": Decimal("0.00"),
                    "cairo_date": date(2026, 2, 5),
                }
            ],
            payments=pd.DataFrame(
                [
                    {
                        "payment_id": 21,
                        "invoice_id": 200,
                        "branch_id": 1,
                        "method": "cash",
                        "amount": Decimal("100.00"),
                        "has_proof": True,
                        "is_valid_order": False,
                        "cairo_date": date(2026, 2, 5),
                    }
                ]
            ),
            reconciliation_payments=pd.DataFrame(
                [
                    {
                        "payment_id": 21,
                        "invoice_id": 200,
                        "branch_id": 1,
                        "method": "cash",
                        "amount": Decimal("100.00"),
                        "has_proof": True,
                        "is_valid_order": False,
                        "cairo_date": date(2026, 2, 5),
                    }
                ]
            ),
            movements=[
                {
                    "movement_key": "payments:21",
                    "source_table": "payments",
                    "source_pk": 21,
                    "invoice_id": 200,
                    "branch_id": 1,
                    "method": "cash",
                    "direction": "IN",
                    "amount": Decimal("100.00"),
                    "signed_amount": Decimal("100.00"),
                    "cairo_date": date(2026, 2, 5),
                }
            ],
        )
        assert rep_mov_no_flag.accounting_summary.payments_total == Decimal("0.00")
        assert rep_mov_no_flag.reconciliation_report[0].matched_payments_total == Decimal("0.00")

        # Idle caller session backed by AUTOCOMMIT is rejected cleanly before reads
        idle_auto_sess = MagicMock(spec=Session)
        idle_auto_sess.new = set()
        idle_auto_sess.dirty = set()
        idle_auto_sess.deleted = set()
        idle_auto_sess.in_transaction.return_value = False
        idle_bind = MagicMock()
        idle_bind.in_transaction.return_value = False
        idle_auto_sess.get_bind.return_value = idle_bind
        idle_auto_conn = MagicMock()
        idle_auto_conn.get_isolation_level.return_value = "AUTOCOMMIT"
        idle_auto_sess.connection.return_value = idle_auto_conn
        with pytest.raises(ValueError, match="AUTOCOMMIT"):
            analyze_treasury(session=idle_auto_sess, require_consistent_snapshot=True)
        idle_auto_sess.rollback.assert_called_once()


@pytest.mark.integration
class TestTreasuryReconciliationIntegration:
    """Verify live PostgreSQL treasury SQL reconciliation when `hvia_postgres` is available."""

    def test_live_treasury_sql_parity(self, db_session: Session):
        has_tbl = db_session.execute(
            text("SELECT to_regclass('analytics.fact_treasury_movements')")
        ).scalar_one()
        if has_tbl is None:
            pytest.skip("analytics.fact_treasury_movements not populated in savepoint")

        rep = analyze_treasury(session=db_session, require_consistent_snapshot=False)
        sql_net = db_session.execute(
            text(
                "SELECT COALESCE(SUM(m.signed_amount), 0) "
                "FROM analytics.fact_treasury_movements AS m "
                "LEFT JOIN analytics.fact_invoices AS i "
                "ON m.source_table IN ('payments', 'refunds') AND m.invoice_id = i.invoice_id "
                "WHERE NOT (m.source_table IN ('payments', 'refunds') AND i.is_valid_order IS FALSE)"
            )
        ).scalar_one()
        assert rep.accounting_summary.net_cash == Decimal(str(sql_net)).quantize(Decimal("0.01"))
