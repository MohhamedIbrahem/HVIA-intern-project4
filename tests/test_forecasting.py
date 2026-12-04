# tests/test_forecasting.py
"""
Tests for P4-T05: Time-Series Forecasting & Walk-Forward Validation.

Covers:
- Zero-leakage invariant across every walk-forward fold (`max(train_dates) < min(test_dates)`)
- 45-day continuous series -> 7-day forecast with `lower_95 <= yhat <= upper_95` and `< 90 days` trust disclaimer
- Short series (< 14 days) -> baseline fallback with `trust_level="low"`
- Zero-order calendar gap filling, `>= 90 days` `trust_level="high"`, zero-safe sMAPE
- Schema (`analytics`-only), pending-ORM, bare-string branch, and snapshot guards
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from analytics.forecasting import (
    ForecastFilter,
    ForecastReport,
    _safe_smape,
    build_continuous_daily_series,
    forecast_from_records,
    generate_forecast,
)


def _synthetic_daily_series(n_days: int, *, start: date = date(2026, 1, 1)) -> list[dict]:
    rows = []
    # Smooth upward trend + deterministic 7-day weekly seasonality (Fri/Sat boost)
    weekly_pattern = [1000.0, 1050.0, 1100.0, 1150.0, 1450.0, 1500.0, 1200.0]
    for i in range(n_days):
        d = start + timedelta(days=i)
        val = weekly_pattern[i % 7] + i * 12.5
        rows.append({"date": d, "net_sales": val})
    return rows


class TestForecastingWalkForwardAndGuardsUnit:
    """Verify leak-free walk-forward splits, 95% intervals, fallbacks, and guards."""

    def test_walk_forward_strictly_prevents_leakage_and_predicts_7_days(self):
        series = _synthetic_daily_series(45)
        rep = forecast_from_records(
            daily_series=series,
            forecast_filter=ForecastFilter(horizon_days=7, metric="net_sales"),
        )
        assert isinstance(rep, ForecastReport)
        assert rep.history_days == 45
        assert rep.history_start == date(2026, 1, 1)
        assert rep.history_end == date(2026, 2, 14)
        assert rep.fallback_used is False
        # < 90 days triggers explicit disclaimer while keeping backtest results
        assert rep.trust_level == "medium"
        assert "90" in rep.trust_disclaimer

        # Every CV fold across every candidate model satisfies max(train_dates) < min(test_dates)
        assert len(rep.walk_forward_folds) >= 3
        for fold in rep.walk_forward_folds:
            assert fold.train_start <= fold.train_end < fold.test_start <= fold.test_end

        assert {s.model_name for s in rep.backtest_summary} == {
            "seasonal_naive",
            "exponential_smoothing",
            "arima",
        }
        assert len(rep.decomposition) == 45

        # 7 future dates with lower_95 <= yhat <= upper_95
        assert len(rep.forecast) == 7
        expected_dates = [date(2026, 2, 15) + timedelta(days=i) for i in range(7)]
        assert [p.forecast_date for p in rep.forecast] == expected_dates
        for p in rep.forecast:
            assert 0.0 <= p.lower_95 <= p.yhat <= p.upper_95

        assert len(rep.forecast_df()) == 7
        assert len(rep.decomposition_df()) == 45
        assert len(rep.backtest_summary_df()) == 3
        assert not rep.walk_forward_folds_df().empty

    def test_short_series_under_14_days_uses_baseline_fallback_with_low_trust(self):
        series = _synthetic_daily_series(10)
        rep = forecast_from_records(
            daily_series=series,
            forecast_filter=ForecastFilter(horizon_days=7),
        )
        assert rep.history_days == 10
        assert rep.selected_model == "seasonal_naive"
        assert rep.fallback_used is True
        assert rep.trust_level == "low"
        assert "14 days" in rep.trust_disclaimer
        assert rep.walk_forward_folds == []
        assert len(rep.decomposition) == 10
        assert len(rep.forecast) == 7
        for p in rep.forecast:
            assert p.lower_95 <= p.yhat <= p.upper_95

    def test_long_series_high_trust_calendar_zero_fill_and_zero_safe_smape(self):
        # Invoice with gaps -> continuous daily grid fills zero days
        invoices = [
            {"invoice_id": 1, "branch_id": 1, "is_valid_order": True, "total": Decimal("500.00"), "cairo_date": date(2026, 1, 1)},
            {"invoice_id": 2, "branch_id": 1, "is_valid_order": True, "total": Decimal("300.00"), "cairo_date": date(2026, 1, 4)},
            {"invoice_id": 3, "branch_id": 1, "is_valid_order": False, "total": Decimal("999.00"), "cairo_date": date(2026, 1, 2)},
        ]
        refunds = [
            {"source_table": "refunds", "invoice_id": 1, "branch_id": 1, "amount": Decimal("50.00"), "cairo_date": date(2026, 1, 1)},
        ]
        pts = build_continuous_daily_series(invoices=invoices, movements=refunds, metric="net_sales")
        assert pts == [
            (date(2026, 1, 1), 450.0),
            (date(2026, 1, 2), 0.0),
            (date(2026, 1, 3), 0.0),
            (date(2026, 1, 4), 300.0),
        ]

        # >= 90 days reaches trust_level="high"
        rep_95 = forecast_from_records(
            daily_series=_synthetic_daily_series(95),
            forecast_filter=ForecastFilter(horizon_days=14),
        )
        assert rep_95.trust_level == "high"
        assert len(rep_95.forecast) == 14

        # Zero-safe sMAPE: identical zeros yield 0.0 instead of NaN
        import numpy as np

        assert _safe_smape(np.array([0.0, 100.0]), np.array([0.0, 100.0])) == 0.0

    def test_empty_series_and_security_guards(self):
        empty = forecast_from_records(daily_series=())
        assert empty.history_days == 0
        assert empty.trust_level == "low"
        assert "90 days" in empty.trust_disclaimer
        assert empty.forecast == []

        with pytest.raises(PermissionError, match="analytics"):
            generate_forecast(analytics_schema="raw")
        with pytest.raises(PermissionError, match="analytics"):
            generate_forecast(analytics_schema="bad_schema")
        with pytest.raises(TypeError, match="bare string"):
            ForecastFilter(branch_ids="12")  # type: ignore[arg-type]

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
        app_sess.execute.side_effect = [MagicMock(), empty_res, empty_res, empty_res]
        orig_forecast = forecast_from_records

        def _check_closed_first(**kwargs):
            app_sess.rollback.assert_called_once()
            mock_app.return_value.__exit__.assert_called_once()
            return orig_forecast(**kwargs)

        with (
            patch("analytics._common.get_app_session") as mock_app,
            patch(
                "analytics.forecasting.forecast_from_records",
                side_effect=_check_closed_first,
            ) as spy_compute,
        ):
            mock_app.return_value.__enter__.return_value = app_sess
            out = generate_forecast()
        assert out.history_days == 0
        app_sess.rollback.assert_called_once()
        spy_compute.assert_called_once()

    def test_coderabbit_fixes_parents_trailing_cal_exact14_and_failed_candidate(self):
        import pandas as pd

        import analytics.forecasting as fc_mod

        # Finding 2 + 8: parent_invoices validity applies to refunds; trailing cal_dates extend end_d
        pts = build_continuous_daily_series(
            invoices=[
                {"invoice_id": 10, "branch_id": 1, "is_valid_order": True, "total": Decimal("200.00"), "cairo_date": date(2026, 2, 1)},
            ],
            parent_invoices=[
                {"invoice_id": 9, "branch_id": 1, "is_valid_order": False},
            ],
            movements=[
                {"source_table": "refunds", "invoice_id": 9, "amount": Decimal("999.00"), "cairo_date": date(2026, 2, 2)},
            ],
            calendar_dates=[
                {"calendar_date": date(2026, 2, 1)},
                {"calendar_date": date(2026, 2, 2)},
                {"calendar_date": date(2026, 2, 3)},
            ],
        )
        assert pts == [
            (date(2026, 2, 1), 200.0),
            (date(2026, 2, 2), 0.0),
            (date(2026, 2, 3), 0.0),
        ]

        # Finding 7: pd.NA date keys do not crash
        df_na = pd.DataFrame(
            [
                {"date": pd.NA, "cairo_date": pd.NA, "point_date": date(2026, 1, 1), "net_sales": 100.0},
                {"date": date(2026, 1, 2), "cairo_date": pd.NA, "point_date": pd.NA, "net_sales": 150.0},
            ]
        )
        assert build_continuous_daily_series(daily_series=df_na) == [
            (date(2026, 1, 1), 100.0),
            (date(2026, 1, 2), 150.0),
        ]

        # Finding 9 + 12: exact 14-day series skips CV cleanly rather than using a 13-day fold
        rep14 = forecast_from_records(
            daily_series=_synthetic_daily_series(14),
            forecast_filter=ForecastFilter(horizon_days=7),
        )
        assert rep14.walk_forward_folds == []
        assert rep14.backtest_summary == []
        assert rep14.selected_model == "seasonal_naive"
        assert rep14.fallback_used is True
        assert "90 days" in rep14.trust_disclaimer

        rep10 = forecast_from_records(
            daily_series=_synthetic_daily_series(10),
            forecast_filter=ForecastFilter(horizon_days=7),
        )
        assert "90 days" in rep10.trust_disclaimer

        # Finding 10 + 11: failing candidate fitter is omitted from summaries; pooled CV metrics work
        def _boom(*_args, **_kwargs):
            raise ValueError("synthetic fitter failure")

        with patch.dict(fc_mod._MODEL_FITTERS, {"arima": _boom}):
            rep_fail = forecast_from_records(
                daily_series=_synthetic_daily_series(38),
                forecast_filter=ForecastFilter(horizon_days=7),
            )
        assert "arima" not in {s.model_name for s in rep_fail.backtest_summary}
        assert "arima" not in {f.model_name for f in rep_fail.walk_forward_folds}


@pytest.mark.integration
class TestForecastingIntegration:
    """Verify live PostgreSQL forecasting query when `hvia_postgres` is available."""

    def test_live_forecast_executes_against_analytics(self, db_session: Session):
        has_tbl = db_session.execute(
            text("SELECT to_regclass('analytics.fact_invoices')")
        ).scalar_one()
        if has_tbl is None:
            pytest.skip("analytics.fact_invoices not populated in savepoint")

        rep = generate_forecast(
            session=db_session,
            horizon_days=7,
            require_consistent_snapshot=False,
        )
        assert rep.history_days > 0
        assert len(rep.forecast) == 7
