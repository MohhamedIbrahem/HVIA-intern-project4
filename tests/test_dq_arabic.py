# tests/test_dq_arabic.py
"""
Tests for P2-T03: Arabic Text, Unicode Encoding & Numeral Diagnostics
(`data_quality/rules/arabic_text.py`).

Unit tests verify detection of Alef variants, Ya/Kaf variants, Ta-Marbuta/Ha confusion,
tatweel, diacritics/harakat, non-NFC Unicode, Arabic presentation forms, zero-width &
directional controls, `\ufffd`/mojibake, redundant whitespace, Eastern-Arabic & spelled
numeral inconsistencies (`٦` vs `6` vs `ست`), clean NFC zero-issue passes, safe edge-value
handling, zero-PII output guarantees, and failure isolation. Integration tests verify
live PostgreSQL `raw` scanning, savepoint DDL probing, and strict `-W error::RuntimeWarning` CLI.
"""

from __future__ import annotations

import logging
import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from sqlalchemy import text

import data_quality.rules as rules_pkg
from data_quality.rules.arabic_text import (
    ArabicScanReport,
    analyze_arabic_text,
    detect_numeral_inconsistencies,
    normalize_arabic_for_matching,
    render_arabic_diagnostics_markdown,
    scan_schema_arabic_text,
)
from db.inspector import ColumnMetadata, SchemaMetadata, TableMetadata


def _txt_col(name: str, *, pos: int = 1, data_type: str = "character varying") -> ColumnMetadata:
    return ColumnMetadata(
        name=name,
        ordinal_position=pos,
        data_type=data_type,
        formatted_type=data_type,
        udt_name="varchar" if data_type == "character varying" else "text",
        is_nullable=True,
    )


def _int_col(name: str, *, pos: int = 1) -> ColumnMetadata:
    return ColumnMetadata(
        name=name,
        ordinal_position=pos,
        data_type="integer",
        formatted_type="integer",
        udt_name="int4",
        is_nullable=False,
    )


# ---------------------------------------------------------------------------
# Unit Tests (Fast, Offline)
# ---------------------------------------------------------------------------
class TestArabicTextUnit:
    """Unit coverage for encoding, orthographic, whitespace, and numeral diagnostics."""

    def test_lazy_package_exports_and_invalid_schema_guard(self):
        assert rules_pkg.analyze_arabic_text is analyze_arabic_text
        assert rules_pkg.scan_schema_arabic_text is scan_schema_arabic_text

        empty = scan_schema_arabic_text(schema="bad;schema")
        assert empty.schema_name == "bad;schema"
        assert empty.tables_scanned == 0
        assert empty.total_issues == 0

    @pytest.mark.parametrize(
        ("sample", "expected_code"),
        [
            ("أحمد", "ALEF_VARIANT"),
            ("إبراهيم", "ALEF_VARIANT"),
            ("آمال", "ALEF_VARIANT"),
            ("علي\u0640\u0640ي", "TATWEEL"),
            ("شاي \ufb50 ممتاز", "ARABIC_PRESENTATION_FORM"),
            ("منتج\u200bجديد", "ZERO_WIDTH_OR_BIDI"),
            ("منتج\u202eسري", "ZERO_WIDTH_OR_BIDI"),
            ("منتج\ufeffنظيف", "ZERO_WIDTH_OR_BIDI"),
            ("منتج \ufffd مكسور", "MOJIBAKE_OR_REPLACEMENT"),
            ("Ø´Ø§ÙŠ Ø§Ø®Ø¶Ø±", "MOJIBAKE_OR_REPLACEMENT"),
            ("ا\u0654حمد", "NON_NFC"),
            ("شركه النيل", "TA_MARBUTA_HA_CONFUSION"),
            ("على", "YA_VARIANT"),
            ("کریم یوسف", "YA_VARIANT"),
            ("شَايٌ مُحَلًّى", "INCONSISTENT_DIACRITICS"),
            ("  شاي اخضر", "REDUNDANT_WHITESPACE"),
            ("شاي  اخضر", "REDUNDANT_WHITESPACE"),
            ("شاي\u00a0اخضر", "REDUNDANT_WHITESPACE"),
            ("شاي\tاخضر", "REDUNDANT_WHITESPACE"),
        ],
    )
    def test_detects_unicode_encoding_and_orthographic_issues(
        self, sample: str, expected_code: str
    ):
        issues = analyze_arabic_text(
            sample,
            table_name="products",
            column_name="name",
            record_id=42,
        )
        codes = {iss.issue_code for iss in issues}
        assert expected_code in codes
        for iss in issues:
            assert iss.table_name == "products"
            assert iss.column_name == "name"
            assert iss.record_id == 42
            # Non-PII summary must never embed the raw sample string
            assert sample not in iss.diagnostic_summary

    def test_detects_numeral_variants_and_cross_row_inconsistencies(self):
        # Single-value numeral checks
        eastern = {i.issue_code for i in analyze_arabic_text("كيلو ٦")}
        mixed = {i.issue_code for i in analyze_arabic_text("عرض ٦ / 6")}
        spelled = {i.issue_code for i in analyze_arabic_text("علبة ست قطع")}

        assert "EASTERN_ARABIC_NUMERAL" in eastern
        assert {"EASTERN_ARABIC_NUMERAL", "MIXED_NUMERAL_SCRIPTS"}.issubset(mixed)
        assert "ARABIC_SPELLED_NUMERAL" in spelled

        # Canonical normalization unifies ٦, 6, ست and Arabic variants consistently
        k1 = normalize_arabic_for_matching("عبوة شاي ٦ قطع")
        k2 = normalize_arabic_for_matching("عبوه شاى 6 قطع")
        k3 = normalize_arabic_for_matching("عبوة  شاي ست قطع")
        assert k1 == k2 == k3 == "عبوه شاي 6 قطع"

        # Cross-row inconsistency grouping
        records = [
            (101, "عبوة شاي ٦ قطع"),
            (102, "عبوة شاي 6 قطع"),
            (103, "عبوة شاي ست قطع"),
            (104, "قهوة سادة 250 جم"),
        ]
        groups = detect_numeral_inconsistencies(
            records,
            table_name="products",
            column_name="name",
        )
        assert len(groups) == 1
        grp = groups[0]
        assert grp.record_ids == [101, 102, 103]
        assert grp.numeral_styles == ["eastern_arabic", "spelled_arabic", "western_ascii"]
        assert "عبوة شاي" not in grp.diagnostic_summary
        assert "ست" not in grp.diagnostic_summary

    @pytest.mark.parametrize(
        "clean_text",
        [
            "شاي اخضر ممتاز",
            "شركة النيل للمنتجات الغذائية",
            "قهوة عربية اصلية 500 جم",
            "مرحبا بكم في المتجر 123",
            "عبد الله وهذه فاتورة فيه وجه جنيه",
            "Product منتج 250 ml",
            "Acme Wholesale Corp 2026",
        ],
    )
    def test_clean_nfc_arabic_and_latin_produce_zero_issues(self, clean_text: str):
        assert analyze_arabic_text(clean_text, table_name="products", column_name="name") == []

    def test_multiline_handling_distinguishes_notes_vs_single_line_names(self):
        assert (
            analyze_arabic_text("سطر اول\nسطر ثاني", column_name="notes", multiline_allowed=True)
            == []
        )
        name_issues = analyze_arabic_text(
            "اسم\nعميل",
            column_name="name",
            multiline_allowed=False,
        )
        assert [i.issue_code for i in name_issues] == ["REDUNDANT_WHITESPACE"]

    @pytest.mark.parametrize(
        "edge_value",
        [None, "", 0, 12345, 99.5, Decimal("12.34"), True, False, ["list"], {"k": "v"}],
    )
    def test_edge_values_handled_without_exceptions(self, edge_value):
        assert analyze_arabic_text(edge_value) == []

    def test_scan_isolates_failing_table_and_redacts_error_secrets(self, caplog):
        meta = SchemaMetadata(
            schema_name="raw",
            table_count=3,
            populated_table_count=2,
            empty_table_count=1,
            total_rows=10,
            tables={
                "empty_tbl": TableMetadata(
                    name="empty_tbl",
                    row_count=0,
                    column_count=2,
                    is_empty=True,
                    columns=[_int_col("id", pos=1), _txt_col("name", pos=2)],
                    primary_key=["id"],
                ),
                "broken_tbl": TableMetadata(
                    name="broken_tbl",
                    row_count=5,
                    column_count=2,
                    is_empty=False,
                    columns=[_int_col("id", pos=1), _txt_col("name", pos=2)],
                    primary_key=["id"],
                ),
                "good_tbl": TableMetadata(
                    name="good_tbl",
                    row_count=2,
                    column_count=3,
                    is_empty=False,
                    columns=[
                        _int_col("id", pos=1),
                        _txt_col("name", pos=2),
                        _txt_col("email", pos=3),  # excluded PII/contact field by default
                    ],
                    primary_key=["id"],
                ),
            },
        )

        mock_session = MagicMock()

        def _fake_execute(stmt):
            sql_txt = str(stmt)
            if '"broken_tbl"' in sql_txt:
                raise RuntimeError("broken postgresql://u:sup3rS3cret@localhost/db 01099887766")
            res = MagicMock()
            res.mappings.return_value.all.return_value = [
                {"id": 10, "name": "أحمد علي\u200b"},
                {"id": 20, "name": "شاي اخضر ممتاز"},
            ]
            return res

        mock_session.execute.side_effect = _fake_execute

        with caplog.at_level(logging.ERROR):
            report = scan_schema_arabic_text(
                session=mock_session,
                schema="raw",
                schema_metadata=meta,
            )

        assert report.tables_scanned == 1
        assert report.columns_scanned == 1  # `email` excluded, `empty_tbl` skipped
        assert len(report.errors) == 1
        assert "broken_tbl" in report.errors[0]
        assert "sup3rS3cret" not in report.errors[0]
        assert "01099887766" not in report.errors[0]

        good_col = report.columns[0]
        assert good_col.affected_rows == 1
        assert all(i.record_id == 10 for i in good_col.issues)
        assert {"ALEF_VARIANT", "ZERO_WIDTH_OR_BIDI"}.issubset(good_col.issue_counts)

        md = render_arabic_diagnostics_markdown(report)
        assert "أحمد" not in md
        assert isinstance(ArabicScanReport.model_validate_json(report.model_dump_json()), ArabicScanReport)


# ---------------------------------------------------------------------------
# Integration Tests (Live PostgreSQL 16 via hvia_postgres)
# ---------------------------------------------------------------------------
@pytest.mark.integration
class TestArabicTextIntegration:
    """Integration suite executed against live PostgreSQL `raw` and savepoint DDL."""

    def test_scan_raw_schema_finds_real_arabic_and_numeral_issues_without_pii(self):
        report = scan_schema_arabic_text(schema="raw")

        assert report.schema_name == "raw"
        assert report.tables_scanned == 25
        assert report.columns_scanned > 50
        assert report.total_issues > 0
        assert report.errors == []

        # Cross-row numeral inconsistencies and real variant detections exist in products/suggestions
        col_map = {(c.table_name, c.column_name): c for c in report.columns}
        assert ("customers", "name") in col_map
        assert ("customers", "phone") not in col_map
        assert ("customers", "email") not in col_map
        assert ("products", "name") in col_map
        assert ("manual_product_suggestions", "name") in col_map

        assert col_map[("customers", "name")].issue_counts.get("ALEF_VARIANT", 0) > 0
        assert col_map[("customers", "name")].issue_counts.get("YA_VARIANT", 0) > 0
        assert (
            col_map[("manual_product_suggestions", "name")].issue_counts.get(
                "ARABIC_SPELLED_NUMERAL", 0
            )
            > 0
        )

        # Ensure report JSON and Markdown emit zero sensitive PII tokens
        md = render_arabic_diagnostics_markdown(report)
        json_txt = report.model_dump_json()
        assert "@gmail.com" not in md
        assert "@gmail.com" not in json_txt
        assert "!DISABLED_NON_HASH!" not in json_txt

    def test_postgres_savepoint_table_detects_all_injected_defects(self, db_session):
        db_session.execute(text("CREATE SCHEMA IF NOT EXISTS staging"))
        db_session.execute(
            text(
                """
                CREATE TABLE staging._probe_arabic (
                    id integer PRIMARY KEY,
                    name varchar(200),
                    notes text
                )
                """
            )
        )
        rows = [
            (1, "شاي اخضر ممتاز", "ملاحظة رقم 1\nسطر ثاني"),
            (2, "ا\u0654حمد\u200bعلى", None),
            (3, "كـرتـونـة \ufb50 \ufffd", "مسافة  زائدة"),
            (4, "علبة ٦ قطع", None),
            (5, "علبة 6 قطع", None),
            (6, "علبة ست قطع", None),
            (7, "شركه النيل", None),
            (8, None, ""),
        ]
        for rid, name_val, note_val in rows:
            db_session.execute(
                text("INSERT INTO staging._probe_arabic (id, name, notes) VALUES (:id, :n, :t)"),
                {"id": rid, "n": name_val, "t": note_val},
            )

        rep = scan_schema_arabic_text(session=db_session, schema="staging", tables=["_probe_arabic"])
        assert rep.tables_scanned == 1
        assert rep.errors == []

        cols = {c.column_name: c for c in rep.columns}
        name_res = cols["name"]
        notes_res = cols["notes"]

        assert name_res.rows_scanned == 8
        assert name_res.affected_rows == 5  # rows 2, 3, 4, 6, 7 (rows 1, 5, 8 clean on their own)
        codes = set(name_res.issue_counts)
        assert {
            "NON_NFC",
            "ZERO_WIDTH_OR_BIDI",
            "YA_VARIANT",
            "TATWEEL",
            "ARABIC_PRESENTATION_FORM",
            "MOJIBAKE_OR_REPLACEMENT",
            "TA_MARBUTA_HA_CONFUSION",
            "EASTERN_ARABIC_NUMERAL",
            "ARABIC_SPELLED_NUMERAL",
            "NUMERAL_INCONSISTENCY",
        }.issubset(codes)

        assert len(name_res.numeral_inconsistencies) == 1
        assert name_res.numeral_inconsistencies[0].record_ids == [4, 5, 6]

        # Notes row 1 valid multi-line has 0 issues; row 3 has redundant double space
        assert notes_res.affected_rows == 1
        assert notes_res.issues[0].record_id == 3
        assert notes_res.issues[0].issue_code == "REDUNDANT_WHITESPACE"

    def test_cli_module_emits_no_runtime_warning(self, tmp_path: Path):
        json_out = tmp_path / "arabic.json"
        md_out = tmp_path / "arabic.md"
        result = subprocess.run(
            [
                sys.executable,
                "-W",
                "error::RuntimeWarning",
                "-m",
                "data_quality.rules.arabic_text",
                "--schema",
                "raw",
                "--json-out",
                str(json_out),
                "--md-out",
                str(md_out),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        assert "Arabic scan 'raw':" in result.stdout
        assert json_out.exists()
        assert md_out.exists()
