# tests/test_anomaly.py
"""
Tests for P4-T06: Statistical & ML Anomaly Detection Engine.

Covers:
- Injected 4x spike and near-zero drop flagged with exact direction, severity, and detector agreement
- Reproducibility: identical `random_state` yields identical anomaly flags
- Short series (< 10 points) skips IsolationForest ML and enforces MAD/IQR guard
- Invoice entity outlier flagging (`Invoice #<id>`, zero PII) & `analytics`-only / snapshot guards
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

import analytics
from analytics.anomaly import (
    AnomalyFilter,
    AnomalyReport,
    detect_anomalies,
    detect_anomalies_from_records,
)


def _baseline_series_with_spike_and_drop() -> list[dict]:
    start = date(2026, 1, 1)
    rows = []
    for i in range(30):
        d = start + timedelta(days=i)
        # Steady realistic baseline oscillating tightly around ~1000
        val = 1000.0 + ((i % 4) - 1.5) * 20.0
        if i == 10:
            val = 4200.0  # Injected >4x spike on 2026-01-11
        elif i == 22:
            val = 5.0  # Injected near-zero drop on 2026-01-23
        rows.append({"date": d, "net_sales": val})
    return rows


class TestAnomalyDetectionUnit:
    """Verify spike/drop detection, deterministic ML seeding, <10 guard, and safety."""

    def test_injected_4x_spike_and_near_zero_drop_flagged_with_agreement(self):
        series = _baseline_series_with_spike_and_drop()
        rep = detect_anomalies_from_records(
            daily_series=series,
            anomaly_filter=AnomalyFilter(random_state=42),
        )
        assert isinstance(rep, AnomalyReport)
        assert rep.series_length == 30
        assert rep.ml_used is True

        by_date = {a.alert_date: a for a in rep.alerts}
        spike_d = date(2026, 1, 11)
        drop_d = date(2026, 1, 23)

        assert spike_d in by_date
        assert by_date[spike_d].direction == "spike"
        assert by_date[spike_d].severity in {"critical", "high"}
        assert by_date[spike_d].detector_agreement >= 2
        assert by_date[spike_d].observed == pytest.approx(4200.0)
        assert "[" in by_date[spike_d].expected_range

        assert drop_d in by_date
        assert by_date[drop_d].direction == "drop"
        assert by_date[drop_d].severity in {"critical", "high"}
        assert by_date[drop_d].detector_agreement >= 2
        assert by_date[drop_d].observed == pytest.approx(5.0)

        assert not rep.alerts_df().empty
        assert rep.severity_counts

    def test_same_seed_produces_identical_anomaly_flags(self):
        series = _baseline_series_with_spike_and_drop()
        r1 = detect_anomalies_from_records(
            daily_series=series,
            anomaly_filter=AnomalyFilter(random_state=123),
        )
        r2 = detect_anomalies_from_records(
            daily_series=series,
            anomaly_filter=AnomalyFilter(random_state=123),
        )
        assert [(a.alert_date, a.detectors_triggered, a.severity) for a in r1.alerts] == [
            (a.alert_date, a.detectors_triggered, a.severity) for a in r2.alerts
        ]

    def test_short_series_under_10_points_skips_ml_and_uses_mad_iqr(self):
        short = [
            {"date": date(2026, 2, 1) + timedelta(days=i), "net_sales": 100.0 + (i % 2) * 5.0}
            for i in range(8)
        ]
        short[4]["net_sales"] = 600.0  # Clear spike on 2026-02-05

        rep = detect_anomalies_from_records(daily_series=short)
        assert rep.series_length == 8
        assert rep.ml_used is False
        assert rep.ml_note is not None and "MAD/IQR" in rep.ml_note
        assert any(a.alert_date == date(2026, 2, 5) and a.direction == "spike" for a in rep.alerts)
        assert all("isolation_forest" not in a.detectors_triggered for a in rep.alerts)

    def test_entity_outliers_guards_and_lazy_package_exports(self):
        invoices = [
            {"invoice_id": i, "branch_id": 1, "is_valid_order": True, "total": Decimal("500.00"), "cairo_date": date(2026, 2, 1) + timedelta(days=i % 5)}
            for i in range(1, 15)
        ]
        invoices.append(
            {"invoice_id": 99, "branch_id": 1, "is_valid_order": True, "total": Decimal("5000.00"), "cairo_date": date(2026, 2, 3)}
        )
        rep = detect_anomalies_from_records(invoices=invoices)
        assert any(e.invoice_id == 99 and e.entity_label == "Invoice #99" for e in rep.entity_alerts)
        assert not rep.entity_alerts_df().empty

        with pytest.raises(PermissionError, match="analytics"):
            detect_anomalies(analytics_schema="raw")
        with pytest.raises(PermissionError, match="analytics"):
            detect_anomalies(analytics_schema="invalid_schema")
        with pytest.raises(TypeError, match="bare string"):
            AnomalyFilter(branch_ids="1")  # type: ignore[arg-type]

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
        orig_detect = detect_anomalies_from_records

        def _check_closed_first(**kwargs):
            app_sess.rollback.assert_called_once()
            mock_app.return_value.__exit__.assert_called_once()
            return orig_detect(**kwargs)

        with (
            patch("analytics._common.get_app_session") as mock_app,
            patch(
                "analytics.anomaly.detect_anomalies_from_records",
                side_effect=_check_closed_first,
            ) as spy_detect,
        ):
            mock_app.return_value.__enter__.return_value = app_sess
            empty_rep = detect_anomalies()
        assert empty_rep.series_length == 0
        app_sess.rollback.assert_called_once()
        spy_detect.assert_called_once()

        # Lazy package exports for P4-T04, P4-T05, P4-T06 alongside P4-T01..P4-T03
        assert callable(analytics.analyze_treasury)
        assert callable(analytics.generate_forecast)
        assert callable(analytics.detect_anomalies)
        for sym in (
            "compute_executive_kpis",
            "analyze_pricing",
            "analyze_rfm",
            "analyze_retention",
            "analyze_treasury",
            "generate_forecast",
            "detect_anomalies",
        ):
            assert sym in analytics.__all__

    def test_coderabbit_fixes_random_state_df_truthiness_and_entity_date_bounds(self):
        import pandas as pd
        from pydantic import ValidationError

        # Finding 3: random_state bounds validated upfront
        with pytest.raises(ValidationError):
            AnomalyFilter(random_state=-1)
        with pytest.raises(ValidationError):
            AnomalyFilter(random_state=2**32)

        # Finding 4 + 6: DataFrame `invoices` does not raise ambiguous truthiness, and
        # `_detect_entity_invoice_outliers` enforces both `date_from` and `date_to`
        rows = [
            {
                "invoice_id": i,
                "branch_id": 1,
                "is_valid_order": True,
                "total": Decimal("500.00"),
                "cairo_date": date(2026, 2, 1) + timedelta(days=i % 5),
            }
            for i in range(1, 15)
        ]
        rows.append(
            {
                "invoice_id": 98,
                "branch_id": 1,
                "is_valid_order": True,
                "total": Decimal("5000.00"),
                "cairo_date": date(2026, 2, 3),
            }
        )
        rows.append(
            {
                "invoice_id": 99,
                "branch_id": 1,
                "is_valid_order": True,
                "total": Decimal("9000.00"),
                "cairo_date": pd.Timestamp("2026-03-15"),
            }
        )
        inv_df = pd.DataFrame(rows)
        rep = detect_anomalies_from_records(
            invoices=inv_df,
            anomaly_filter=AnomalyFilter(
                date_from=date(2026, 2, 1),
                date_to=date(2026, 2, 10),
            ),
        )
        entity_ids = {e.invoice_id for e in rep.entity_alerts}
        assert 98 in entity_ids
        assert 99 not in entity_ids

        # Finding 18 + 21 + Review #3 nitpick: raw boundary crossing that rounds back to 115.00
        inside_series = [
            {"date": date(2026, 1, 1), "net_sales": 100.0},
            {"date": date(2026, 1, 2), "net_sales": 100.0},
            {"date": date(2026, 1, 3), "net_sales": 115.0001},
        ]
        rep_in = detect_anomalies_from_records(
            daily_series=inside_series,
            anomaly_filter=AnomalyFilter(z_threshold=3.0),
        )
        assert len(rep_in.alerts) >= 1
        last_alert = next(a for a in rep_in.alerts if a.alert_date == date(2026, 1, 3))
        assert last_alert.observed == 115.0
        assert last_alert.expected_high == 115.0
        assert last_alert.expected_low <= last_alert.observed <= last_alert.expected_high
        assert "outside expected" not in last_alert.explanation
        assert "exceeds detector threshold within" in last_alert.explanation


@pytest.mark.integration
class TestAnomalyDetectionIntegration:
    """Verify live PostgreSQL anomaly scan when `hvia_postgres` is available."""

    def test_live_anomaly_scan_executes_cleanly(self, db_session: Session):
        has_tbl = db_session.execute(
            text("SELECT to_regclass('analytics.fact_invoices')")
        ).scalar_one()
        if has_tbl is None:
            pytest.skip("analytics.fact_invoices not populated in savepoint")

        rep = detect_anomalies(session=db_session, require_consistent_snapshot=False)
        assert rep.series_length > 0
