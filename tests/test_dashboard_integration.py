# tests/test_dashboard_integration.py
"""
P5-T07: Multi-Page App Integration, Filter Persistence & Error Boundary Tests.

Verifies `dashboard/app.py` using `st.testing.v1.AppTest.from_file`:
1. Overview landing page (DQ before/after metrics, ETL checkpoints, health badges).
2. Navigation across all 6 views (Overview + Pages 01..05) with zero exceptions.
3. Persistent shared sidebar filter state across page switches.
4. Isolated page-level `try/except` error boundary (uncaught exception inside one
   page logs safely without leaking DSN secrets and keeps navigation functional).
5. Live health probe accuracy (`PostgreSQL`, `ETL`, local `Ollama`).
"""

from __future__ import annotations

from contextlib import ExitStack
from datetime import date
from pathlib import Path
from unittest.mock import patch

import streamlit as st
from streamlit.testing.v1 import AppTest

from dashboard.components.data_loaders import (
    load_dq_overview_uncached,
    load_system_health_uncached,
)
from tests.test_dashboard_pages import (
    _SYNTHETIC_META,
    _fake_analyze_pricing,
    _fake_analyze_retention,
    _fake_analyze_rfm,
    _fake_analyze_treasury,
    _fake_compute_executive_kpis,
    _fake_detect_anomalies,
    _fake_generate_forecast,
    _fake_simulate_scenario,
)

_APP_PATH = str(Path(__file__).resolve().parents[1] / "dashboard" / "app.py")

_ALL_PAGE_REL_PATHS: tuple[str, ...] = (
    "pages/1_executive_command.py",
    "pages/2_pricing_profit.py",
    "pages/3_customer_360.py",
    "pages/4_treasury_recon.py",
    "pages/5_forecasting.py",
)


def _mock_analytics_patches():
    return [
        patch("dashboard.components.data_loaders.app_health_check", return_value=True),
        patch("dashboard.components.data_loaders.OllamaClient.is_available", return_value=True),
        patch(
            "dashboard.components.data_loaders.load_filter_metadata_uncached",
            return_value={
                **_SYNTHETIC_META,
                "min_date": date(2026, 1, 1),
                "max_date": date(2026, 2, 20),
            },
        ),
        patch("dashboard.components.data_loaders.compute_executive_kpis", side_effect=_fake_compute_executive_kpis),
        patch("dashboard.components.data_loaders.analyze_pricing", side_effect=_fake_analyze_pricing),
        patch("dashboard.components.data_loaders.simulate_price_scenario", side_effect=_fake_simulate_scenario),
        patch("dashboard.components.data_loaders.analyze_rfm", side_effect=_fake_analyze_rfm),
        patch("dashboard.components.data_loaders.analyze_retention", side_effect=_fake_analyze_retention),
        patch("dashboard.components.data_loaders.analyze_treasury", side_effect=_fake_analyze_treasury),
        patch("dashboard.components.data_loaders.generate_forecast", side_effect=_fake_generate_forecast),
        patch("dashboard.components.data_loaders.detect_anomalies", side_effect=_fake_detect_anomalies),
    ]


class TestDashboardMultiPageIntegration:
    """End-to-end navigation, filter persistence, health, and fault isolation tests."""

    def test_all_six_pages_navigate_with_zero_exceptions(self):
        st.cache_data.clear()
        with ExitStack() as stack:
            for cm in _mock_analytics_patches():
                stack.enter_context(cm)
            at = AppTest.from_file(_APP_PATH, default_timeout=25).run()
            assert not at.exception
            # Home view displays DQ KPI cards & 5 page_link cards
            assert len(at.metric) == 4
            assert len(at.get("page_link")) == 5
            assert any("System Health" in sh.value for sh in at.sidebar.subheader)

            for idx, page_rel in enumerate(_ALL_PAGE_REL_PATHS):
                at = at.switch_page(page_rel).run()
                assert not at.exception, f"Navigation failed on {page_rel}: {at.exception}"
                if idx == 0:
                    assert at.session_state["hvia_filter_date_range"] == (date(2026, 1, 1), date(2026, 2, 20))
                assert len(at.metric) >= 4

    def test_filter_state_persists_across_pages(self):
        st.cache_data.clear()
        with ExitStack() as stack:
            for cm in _mock_analytics_patches():
                stack.enter_context(cm)
            at = AppTest.from_file(_APP_PATH, default_timeout=25).run()
            at = at.switch_page("pages/1_executive_command.py").run()
            assert not at.exception

            branch_ms = at.sidebar.multiselect[0]
            branch_ms.select("فرع القاهرة (#1)").run()
            assert at.metric[0].value == "850.00 EGP"

            # Navigate to Treasury Recon and verify branch filter persisted
            at = at.switch_page("pages/4_treasury_recon.py").run()
            assert not at.exception
            assert "فرع القاهرة (#1)" in at.sidebar.multiselect[0].value
            # Navigate back to Pricing & verify persistence
            at = at.switch_page("pages/2_pricing_profit.py").run()
            assert not at.exception
            assert "فرع القاهرة (#1)" in at.sidebar.multiselect[0].value

    def test_single_page_crash_isolated_by_error_boundary(self):
        st.cache_data.clear()
        with ExitStack() as stack:
            for cm in _mock_analytics_patches():
                stack.enter_context(cm)
            stack.enter_context(
                patch(
                    "dashboard.components.data_loaders.compute_executive_kpis",
                    side_effect=KeyError("postgresql://app:topsecret99@localhost:5433/hvia missing"),
                )
            )
            at = AppTest.from_file(_APP_PATH, default_timeout=25).run()
            at = at.switch_page("pages/1_executive_command.py").run()
            # Error boundary caught KeyError before Streamlit crashed
            assert not at.exception
            assert len(at.error) == 1
            assert "Page Error Boundary" in (at.error[0].title or "")
            assert "topsecret99" not in at.error[0].value
            assert "postgresql" not in at.error[0].value
            assert "missing" not in at.error[0].value

            # App remains alive and can cleanly switch to Customer 360
            at = at.switch_page("pages/3_customer_360.py").run()
            assert not at.exception
            assert not at.error
            assert int(at.metric[0].value) >= 1


class TestSystemHealthAndDQOverview:
    """Verify DB/Ollama health status checks and graceful missing-report fallbacks."""

    def test_health_indicators_reflect_online_and_offline_states(self):
        with (
            patch("dashboard.components.data_loaders.app_health_check", return_value=True),
            patch("dashboard.components.data_loaders.OllamaClient.is_available", return_value=True),
        ):
            up = load_system_health_uncached()
            assert up["db"]["state"] == "ok"
            assert up["ollama"]["state"] == "ok"
            assert up["etl"]["state"] in {"ok", "unknown", "warn"}

        with (
            patch("dashboard.components.data_loaders.app_health_check", return_value=False),
            patch("dashboard.components.data_loaders.OllamaClient.is_available", return_value=False),
        ):
            down = load_system_health_uncached()
            assert down["db"]["state"] == "error"
            assert down["ollama"]["state"] == "warn"

    def test_dq_overview_handles_missing_reports_dir(self, tmp_path: Path):
        res = load_dq_overview_uncached(reports_dir=tmp_path)
        assert res["dq_report_available"] is False
        assert res["etl_report_available"] is False
        assert res["dimension_comparison"] == []
        assert res["checkpoints"] == []
