# tests/test_dashboard_components.py
"""
Tests for P5-T01: Shared Streamlit Theme, Components, Arabic Helpers, Charts & Exports.

Covers:
- `format_egp(52340750)`, compact/Arabic currency, zero-safe deltas, and Arabic normalization/XSS escaping
- Plotly builders (`bar`, `line`, `pie`, `heatmap`, `waterfall`) including empty-DataFrame / all-zero guards & Arabic RTL labels
- `DashboardFilterState` validation, zero-ID slicing, and deterministic DataFrame filtering
- Safe CSV (UTF-8 BOM) and multi-sheet Excel exports (formula-injection escaping, PII drop, metadata secret filter)
- `.streamlit/config.toml` schema validation and headless `st.testing.v1.AppTest` rendering across cards, sidebar filters, charts, and download buttons
"""

from __future__ import annotations

import io
import tomllib
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import openpyxl
import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

from dashboard.components import (
    DashboardFilterState,
    SalesRepOption,
    apply_filter_to_dataframe,
    bilingual_label,
    build_bar_chart,
    build_heatmap_chart,
    build_line_chart,
    build_pie_chart,
    build_waterfall_chart,
    contains_arabic,
    dataframe_to_csv_bytes,
    dataframes_to_excel_bytes,
    format_count,
    format_delta,
    format_egp,
    format_pct,
    html_rtl_span,
    make_empty_figure,
    normalize_arabic_display,
    reshape_arabic_for_plot,
    resolve_multiselect_ids,
    sanitize_export_dataframe,
    sanitize_formula_text,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class TestArabicAndFormattingHelpersUnit:
    """Verify EGP currency formatting, safe deltas, and Arabic/RTL text utilities."""

    def test_format_egp_and_numeric_helpers(self):
        assert format_egp(52340750) == "52,340,750.00 EGP"
        assert format_egp(52340750, compact=True) == "52.34M EGP"
        assert format_egp(Decimal("1250.5"), arabic_currency=True) == "1,250.50 ج.م."
        assert format_egp(Decimal("-0.001")) == "0.00 EGP"
        assert format_egp(None) == "—"
        assert format_egp(float("nan")) == "—"
        assert format_egp(float("inf")) == "—"
        assert format_egp(pd.NA) == "—"

        assert format_pct(12.345, signed=True) == "+12.3%"
        assert format_pct(-0.01) == "0.0%"
        assert format_pct(None) == "—"
        assert format_count(409) == "409"
        assert format_count(12500.4) == "12,500"

        # Flat deltas return numeric 0 for neutral Streamlit gray arrow behavior
        assert format_delta(100, 100, delta_description="vs prev") == (0, "vs prev")
        assert format_delta(120, 100) == ("+20.0%", None)
        assert format_delta(90, 100, as_percent=False, currency=True) == ("-10.00 EGP", None)
        assert format_delta(100, 0) == (None, None)

    def test_arabic_normalization_reshaping_and_html_safety(self):
        raw = "فرع\u200f  القاهرة\u202e   الجديد "
        clean = normalize_arabic_display(raw)
        assert clean == "فرع القاهرة الجديد"
        assert contains_arabic(clean) is True
        assert contains_arabic("Branch #1") is False

        reshaped = reshape_arabic_for_plot(clean)
        assert isinstance(reshaped, str) and len(reshaped) > 0

        assert bilingual_label("Net Revenue", "صافي المبيعات") == "Net Revenue · صافي المبيعات"
        span = html_rtl_span('<script>alert("x")</script> فرع')
        assert "&lt;script&gt;" in span
        assert 'dir="auto"' in span


class TestChartBuildersAndThemeUnit:
    """Verify Plotly chart builders, Arabic RTL layout, empty fallbacks, and TOML config."""

    def test_empty_and_missing_column_charts_return_graceful_figure(self):
        fig_empty = make_empty_figure(title="Empty")
        assert len(fig_empty.data) == 0
        assert len(fig_empty.layout.annotations) == 1
        assert "No data" in fig_empty.layout.annotations[0].text

        df_empty = pd.DataFrame(columns=["branch_name", "revenue"])
        assert len(build_bar_chart(df_empty, x="branch_name", y="revenue").data) == 0
        assert len(build_line_chart(df_empty, x="cairo_date", y="revenue").data) == 0
        assert len(build_pie_chart(df_empty, names="method", values="amount").data) == 0
        assert len(build_heatmap_chart(df_empty, x="col", y="row", z="val").data) == 0
        assert len(build_waterfall_chart([], []).data) == 0

        df_zero_pie = pd.DataFrame([{"method": "cash", "amount": 0.0}])
        assert len(build_pie_chart(df_zero_pie, names="method", values="amount").data) == 0

    def test_arabic_charts_and_theme_toml_valid(self):
        df_bar = pd.DataFrame(
            [
                {"branch_name": "فرع القاهرة", "net_sales": 150000.0},
                {"branch_name": "فرع الجيزة", "net_sales": 95000.0},
            ]
        )
        bar_fig = build_bar_chart(
            df_bar,
            x="branch_name",
            y="net_sales",
            title="إيرادات الفروع",
        )
        assert len(bar_fig.data) == 1
        assert bar_fig.layout.title.text == "إيرادات الفروع"
        assert bar_fig.layout.title.xanchor == "right"

        df_line = pd.DataFrame(
            [
                {"cairo_date": date(2026, 2, 1), "net_sales": 100.0, "yhat": 105.0},
                {"cairo_date": date(2026, 2, 2), "net_sales": 120.0, "yhat": 118.0},
            ]
        )
        line_fig = build_line_chart(df_line, x="cairo_date", y=["net_sales", "yhat"], fill_area=False)
        assert len(line_fig.data) == 2

        df_heat = pd.DataFrame(
            [
                {"cohort": "2026-01", "offset": "M+0", "pct": 100.0},
                {"cohort": "2026-01", "offset": "M+1", "pct": 42.5},
            ]
        )
        heat_fig = build_heatmap_chart(df_heat, x="offset", y="cohort", z="pct", title="Retention")
        assert len(heat_fig.data) == 1

        wf_fig = build_waterfall_chart(
            ["Payments", "Refunds", "Net Cash"],
            [1000.0, -250.0, 750.0],
            ["relative", "relative", "total"],
            title="Cash Flow",
        )
        assert len(wf_fig.data) == 1

        toml_path = PROJECT_ROOT / ".streamlit" / "config.toml"
        css_path = PROJECT_ROOT / "dashboard" / "assets" / "style.css"
        assert toml_path.is_file()
        assert css_path.is_file()
        parsed = tomllib.loads(toml_path.read_text(encoding="utf-8"))
        assert len(parsed["theme"]["chartSequentialColors"]) == 10
        assert len(parsed["theme"]["chartDivergingColors"]) == 10

        # Decimal y-values remain numeric in bar charts (not converted to categories)
        df_dec = pd.DataFrame(
            [
                {"branch": "Cairo", "net_sales": Decimal("100.50")},
                {"branch": "Giza", "net_sales": Decimal("25.00")},
            ]
        )
        bar_dec = build_bar_chart(df_dec, x="branch", y="net_sales")
        assert all(isinstance(v, (int, float)) for v in bar_dec.data[0].y)

        # Heatmap retains full precision until texttemplate formatting
        df_prec = pd.DataFrame(
            [{"col": "A", "row": "R1", "val": 0.0049}]
        )
        heat_prec = build_heatmap_chart(df_prec, x="col", y="row", z="val", text_fmt=".3f")
        assert heat_prec.data[0].text[0][0] == pytest.approx(0.0049)


class TestFiltersAndExportsUnit:
    """Verify persistent filter slicing, zero-ID safety, PII drop, and CSV/Excel exports."""

    def test_filter_state_and_dataframe_filtering(self):
        with pytest.raises(ValueError, match="date_from"):
            DashboardFilterState(date_from=date(2026, 3, 1), date_to=date(2026, 2, 1))
        with pytest.raises(TypeError, match="bare string"):
            DashboardFilterState(branch_ids="12")  # type: ignore[arg-type]

        label_map = {"Main (#0)": 0, "Giza (#2)": 2}
        assert resolve_multiselect_ids([], label_map) is None
        assert resolve_multiselect_ids(["Main (#0)", "Giza (#2)"], label_map) is None
        assert resolve_multiselect_ids(["Main (#0)"], label_map) == (0,)
        assert resolve_multiselect_ids(["Stale (#99)"], label_map) == ()
        assert resolve_multiselect_ids(["Solo (#7)"], {"Solo (#7)": 7}) == (7,)

        rep_a = SalesRepOption(sales_person_id=10, label_text="Ahmed")
        rep_b = SalesRepOption(sales_person_id=20, label_text="Ahmed")
        assert rep_a.label != rep_b.label
        assert "#10" in rep_a.label and "#20" in rep_b.label

        df = pd.DataFrame(
            [
                {"invoice_id": 1, "branch_id": 0, "sales_person_id": 5, "cairo_date": date(2026, 2, 1), "is_valid_order": True},
                {"invoice_id": 2, "branch_id": 2, "sales_person_id": 6, "cairo_date": date(2026, 2, 5), "is_valid_order": True},
                {"invoice_id": 3, "branch_id": 0, "sales_person_id": 5, "cairo_date": date(2026, 2, 3), "is_valid_order": False},
                {"invoice_id": 4, "branch_id": 0, "sales_person_id": 5, "cairo_date": pd.NA, "is_valid_order": True},
            ]
        )
        flt = DashboardFilterState(
            date_from=date(2026, 2, 1),
            date_to=date(2026, 2, 4),
            branch_ids=[0],
            sales_person_ids=[5],
            include_cancelled=False,
        )
        sliced = apply_filter_to_dataframe(df, flt)
        assert sliced["invoice_id"].tolist() == [1]

        flt_cancelled = DashboardFilterState(branch_ids=[0], include_cancelled=True)
        sliced_all = apply_filter_to_dataframe(df, flt_cancelled)
        assert sliced_all["invoice_id"].tolist() == [1, 3, 4]

    def test_csv_and_excel_exports_sanitize_formulas_and_drop_pii(self):
        assert sanitize_formula_text("=CMD|'/C calc'!A0") == "'=CMD|'/C calc'!A0"
        assert sanitize_formula_text("  +1+1") == "'  +1+1"
        assert sanitize_formula_text(1234.5) == 1234.5

        raw_df = pd.DataFrame(
            [
                {
                    "branch_name": "فرع القاهرة",
                    "phone": "01000000000",
                    "email": "test@example.com",
                    "note": "@SUM(A1:A5)",
                    "amount": Decimal("1500.50"),
                    "exported_ts": pd.Timestamp(datetime(2026, 2, 1, 10, 0, tzinfo=UTC)),
                }
            ]
        )
        sanitized = sanitize_export_dataframe(raw_df)
        assert "phone" not in sanitized.columns
        assert "email" not in sanitized.columns
        assert sanitized["note"].iloc[0] == "'@SUM(A1:A5)"

        csv_bytes = dataframe_to_csv_bytes(raw_df)
        assert csv_bytes.startswith(b"\xef\xbb\xbf")  # UTF-8 BOM for Excel Arabic support
        csv_text = csv_bytes.decode("utf-8-sig")
        assert "01000000000" not in csv_text
        assert "فرع القاهرة" in csv_text
        assert "'@SUM(A1:A5)" in csv_text

        xlsx_bytes = dataframes_to_excel_bytes(
            {"Summary [2026]?": raw_df},
            metadata={"branch": "Cairo", "db_password": "secret", "date_range": "2026-02"},
        )
        wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes))
        assert "Summary -2026--" in wb.sheetnames
        assert "Metadata" in wb.sheetnames
        meta_vals = [
            f"{row[0]}={row[1]}"
            for row in wb["Metadata"].iter_rows(min_row=2, values_only=True)
        ]
        assert any("branch=Cairo" in r for r in meta_vals)
        assert not any("secret" in r or "password" in r.lower() for r in meta_vals)

        # Positional duplicate-column handling, CSV header formula escaping, UTC Timestamp, sanitize_formulas=False
        dup_df = pd.DataFrame([[10, 20]], columns=["amount", "amount"])
        dup_csv = dataframe_to_csv_bytes(dup_df).decode("utf-8-sig")
        assert "amount,amount" in dup_csv

        hdr_df = pd.DataFrame([{"=1+1": "val"}])
        hdr_csv = dataframe_to_csv_bytes(hdr_df).decode("utf-8-sig")
        assert "'=1+1" in hdr_csv

        tz_df = pd.DataFrame(
            {
                "aware_obj": pd.Series(
                    [pd.Timestamp("2026-02-01 10:00:00+02:00")],
                    dtype=object,
                ),
                "formula": ["=1+1"],
            }
        )
        raw_xlsx = dataframes_to_excel_bytes({"Calc": tz_df}, sanitize_formulas=False)
        wb_raw = openpyxl.load_workbook(io.BytesIO(raw_xlsx))
        assert wb_raw["Calc"].cell(row=2, column=1).value == datetime(2026, 2, 1, 8, 0)
        assert wb_raw["Calc"].cell(row=2, column=2).value == "=1+1"


class TestDashboardComponentsAppTest:
    """Headless Streamlit AppTest verification for P5-T01 UI components."""

    def test_components_render_and_filter_reset_in_apptest(self):
        def _app_script() -> None:
            from datetime import date
            from decimal import Decimal

            import pandas as pd

            from dashboard.components import (
                KPICardSpec,
                build_bar_chart,
                inject_dashboard_css,
                render_empty_state,
                render_export_buttons,
                render_kpi_row,
                render_plotly_chart,
                render_section_header,
                render_sidebar_filters,
                render_status_badge,
            )

            inject_dashboard_css()
            flt = render_sidebar_filters(
                min_date=date(2026, 1, 1),
                max_date=date(2026, 2, 28),
                branches=[{"branch_id": 1, "name": "فرع القاهرة"}, {"branch_id": 2, "name": "فرع الجيزة"}],
                sales_reps=[{"sales_person_id": 10, "name": "Rep #10"}],
                payment_methods=["cash", "card"],
                show_methods=True,
            )
            render_section_header(
                "Executive Overview",
                ar_title="ملخص الأداء",
                subtitle="Verified analytics UI kit",
                badge_text="Live Snapshot",
            )
            render_status_badge("PostgreSQL OK", "ok")
            cards = [
                KPICardSpec(
                    label="Net Revenue",
                    ar_label="صافي الإيرادات",
                    value=Decimal(52340750),
                    format_kind="egp_compact",
                    delta="+12.4%",
                ),
                KPICardSpec(
                    label="Orders",
                    ar_label="الطلبات",
                    value=409,
                    format_kind="count",
                    delta=0,
                    delta_description="flat vs prior",
                ),
            ]
            render_kpi_row(cards, columns=2)
            df = pd.DataFrame(
                [
                    {"branch": "فرع القاهرة", "revenue": 12000.0},
                    {"branch": "فرع الجيزة", "revenue": 8500.0},
                ]
            )
            fig = build_bar_chart(df, x="branch", y="revenue", title="Revenue by Branch")
            render_plotly_chart(fig, key="branch_bar_chart", alt="Revenue by branch")
            render_export_buttons(df, filename_prefix="p5_t01_demo", key_prefix="demo")
            render_empty_state()
            assert isinstance(flt.include_cancelled, bool)

        at = AppTest.from_function(_app_script, default_timeout=15).run()
        assert not at.exception
        assert len(at.metric) == 2
        assert at.metric[0].value == "52.34M EGP"
        assert at.metric[1].value == "409"
        assert len(at.info) == 1

        # Toggle include_cancelled in sidebar, then click Reset filters
        at.sidebar.toggle[0].set_value(True).run()
        assert not at.exception
        assert at.session_state["hvia_filter_include_cancelled"] is True

        reset_btn = next(b for b in at.sidebar.button if b.key == "hvia_reset_filters_btn")
        reset_btn.click().run()
        assert not at.exception
        assert at.session_state["hvia_filter_include_cancelled"] is False
