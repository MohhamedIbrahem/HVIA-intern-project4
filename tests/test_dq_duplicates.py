# tests/test_dq_duplicates.py
"""
Tests for P2-T04: Duplicate Clustering, Dirty Identifier & Catalog Match Diagnostics
(`data_quality/rules/duplicates.py`).

Unit tests verify `rapidfuzz` Arabic duplicate clustering (>=88 threshold) vs distinct
separation, empty/single-row DataFrame handling, dirty phone detection ("N/A", "000",
"", None, "01000000000", masks, bad formats), manual-to-catalog matching, sensitive PK
redaction, error isolation, export path validation, and CLI schema validation.
Integration tests verify live PostgreSQL `raw` scanning, savepoint DDL injection
(duplicates, dirty phones, manual catalog match, and orphan invoice -> customer IDs
while preserving unflushed ORM objects), and strict `-W error::RuntimeWarning` CLI.
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from sqlalchemy import text

import data_quality.rules as rules_pkg
from data_quality.rules._utils import format_safe_record_id
from data_quality.rules.duplicates import (
    DuplicateCluster,
    DuplicateScanReport,
    analyze_phone_number,
    cluster_duplicate_records,
    export_duplicate_artifacts,
    main,
    match_manual_entries_to_catalog,
    render_duplicates_markdown,
    scan_schema_duplicates,
)
from db.inspector import ColumnMetadata, SchemaMetadata, TableMetadata
from db.models import Branch


def _col(name: str, *, pos: int = 1, data_type: str = "character varying") -> ColumnMetadata:
    return ColumnMetadata(
        name=name,
        ordinal_position=pos,
        data_type=data_type,
        formatted_type=data_type,
        udt_name="int4" if data_type == "integer" else "varchar",
        is_nullable=True,
    )


# ---------------------------------------------------------------------------
# Unit Tests (Fast, Offline)
# ---------------------------------------------------------------------------
class TestDuplicatesUnit:
    """Unit tests covering fuzzy clustering, dirty phones, catalog matching, and safety."""

    def test_lazy_exports_and_schema_and_threshold_guards(self, tmp_path: Path, capsys):
        assert rules_pkg.scan_schema_duplicates is scan_schema_duplicates
        assert rules_pkg.cluster_duplicate_records is cluster_duplicate_records
        assert rules_pkg.analyze_phone_number is analyze_phone_number
        assert rules_pkg.match_manual_entries_to_catalog is match_manual_entries_to_catalog

        empty = scan_schema_duplicates(schema="bad;schema")
        assert empty.schema_name == "bad;schema"
        assert empty.duplicate_clusters == []

        with pytest.raises(ValueError, match="threshold"):
            cluster_duplicate_records([], threshold=105.0)
        with pytest.raises(ValueError, match="threshold"):
            match_manual_entries_to_catalog([], [], threshold=-5.0)

        same = tmp_path / "shared.out"
        with pytest.raises(ValueError, match="distinct"):
            export_duplicate_artifacts(
                report=DuplicateScanReport(schema_name="raw"),
                json_path=same,
                markdown_path=same,
            )
        assert not same.exists()

        j_out = tmp_path / "bad.json"
        m_out = tmp_path / "bad.md"
        rc = main(["--schema", "bad_schema", "--json-out", str(j_out), "--md-out", str(m_out)])
        assert rc == 2
        assert not j_out.exists()
        assert not m_out.exists()
        assert "Unsupported schema" in capsys.readouterr().err

    def test_empty_dataframe_and_single_row_return_empty_clusters(self):
        assert cluster_duplicate_records([]) == []
        assert cluster_duplicate_records(None) == []
        assert cluster_duplicate_records([(1, "شاي اخضر")]) == []

        empty_df = pd.DataFrame(columns=["id", "name"])
        single_df = pd.DataFrame([{"id": 1, "name": "شاي اخضر ممتاز"}])
        assert cluster_duplicate_records(empty_df) == []
        assert cluster_duplicate_records(single_df) == []

    def test_rapidfuzz_clusters_near_identical_arabic_names_and_separates_distinct(self):
        df = pd.DataFrame(
            [
                {"id": 1, "name": "محمد أحمد السيد المحمدي"},
                {"id": 2, "name": "محمد احمد السبد المحمدى"},  # Alef/Ya + 1-char typo (>=88)
                {"id": 3, "name": "عبوة شاي اخضر 500 جم"},
                {"id": 4, "name": "عبوه شاى أخضر 500 جم"},  # exact normalized duplicate
                {"id": 5, "name": "قهوة تركية محمصة 250 جم"},
                {"id": 6, "name": None},
            ]
        )

        clusters = cluster_duplicate_records(
            df,
            table_name="customers",
            column_name="name",
            threshold=88.0,
        )
        assert len(clusters) == 2

        by_first = {c.record_ids[0]: c for c in clusters}
        fuzzy_cluster = by_first[1]
        assert fuzzy_cluster.record_ids == [1, 2]
        assert fuzzy_cluster.match_rule == "fuzzy_arabic_token_sort"
        assert fuzzy_cluster.similarity_score >= 88.0
        assert fuzzy_cluster.repair_tier == "Tier 2 AI-Assist"
        assert "محمد" not in fuzzy_cluster.diagnostic_summary

        exact_cluster = by_first[3]
        assert exact_cluster.record_ids == [3, 4]
        assert exact_cluster.match_rule == "exact_normalized_arabic"
        assert exact_cluster.similarity_score == 100.0
        assert exact_cluster.repair_tier == "Tier 1 Auto"
        assert "شاي" not in exact_cluster.diagnostic_summary

        # Ensure numpy int64 IDs serialize cleanly to JSON
        rep = DuplicateScanReport(schema_name="raw", duplicate_clusters=clusters)
        assert isinstance(DuplicateScanReport.model_validate_json(rep.model_dump_json()), DuplicateScanReport)

    @pytest.mark.parametrize(
        ("phone_val", "expected_code"),
        [
            ("N/A", "PLACEHOLDER_STRING"),
            ("NULL", "PLACEHOLDER_STRING"),
            ("000", "PLACEHOLDER_STRING"),
            ("", "EMPTY_OR_NULL"),
            ("   ", "EMPTY_OR_NULL"),
            (None, "EMPTY_OR_NULL"),
            ("01000000000", "REPEATED_OR_TEST_DIGITS"),
            ("11111111111", "REPEATED_OR_TEST_DIGITS"),
            ("01234567890", "REPEATED_OR_TEST_DIGITS"),
            ("010****5678", "MASKED_PLACEHOLDER"),
            ("010XXXX5678", "MASKED_PLACEHOLDER"),
            ("01912345678", "INVALID_EGYPTIAN_MOBILE_FORMAT"),
            ("01012345", "INVALID_EGYPTIAN_MOBILE_FORMAT"),
            ("010abc12345", "INVALID_EGYPTIAN_MOBILE_FORMAT"),
            ("010/28471935", "INVALID_EGYPTIAN_MOBILE_FORMAT"),
            ("010+12345678", "INVALID_EGYPTIAN_MOBILE_FORMAT"),
            ("+12012345678", "INVALID_EGYPTIAN_MOBILE_FORMAT"),
            ("010@12345678", "INVALID_EGYPTIAN_MOBILE_FORMAT"),
        ],
    )
    def test_dirty_phone_fixtures_flagged_accurately_without_raw_pii(
        self, phone_val, expected_code: str
    ):
        issue = analyze_phone_number(
            phone_val,
            table_name="customers",
            column_name="phone",
            record_id=77,
        )
        assert issue is not None
        assert issue.issue_code == expected_code
        assert issue.record_id == 77
        if isinstance(phone_val, str) and len(phone_val.strip()) >= 3:
            assert phone_val not in issue.diagnostic_summary

    @pytest.mark.parametrize(
        "valid_phone",
        [
            "01028471935",
            "010-2847-1935",
            "(010) 2847 1935",
            "01198765432",
            "01284739201",
            "01555123456",
            "+20 10 9876 5432",
            "00201122334455",
            "٠١٠١٢٣٤٥٦٧٨",
        ],
    )
    def test_valid_egyptian_mobile_numbers_pass_cleanly(self, valid_phone: str):
        assert analyze_phone_number(valid_phone, table_name="customers") is None

    def test_manual_to_catalog_matching_handles_exact_fuzzy_and_unmatched(self):
        catalog = [
            (10, "عبوة شاي أخضر 6 قطع"),
            (20, "قهوة عربية ممتازة 250 جم"),
        ]
        manual = [
            ("manual_product_suggestions", 1, "عبوه شاي اخضر ٦ قطع"),  # exact normalized + numeral fold
            ("invoice_items", 2, "قهوه عربيه ممتازه ٢٥٠ جم"),  # exact normalized
            ("invoice_items", 3, "عبوة شاي اخضر ممتاز 6 قطع"),  # fuzzy
            ("invoice_items", 4, "منتج مختلف تماما"),  # no match
        ]

        matches = match_manual_entries_to_catalog(manual, catalog, threshold=80.0)
        by_id = {(m.source_table, m.source_record_id): m for m in matches}

        assert by_id[("manual_product_suggestions", 1)].candidate_product_id == 10
        assert by_id[("manual_product_suggestions", 1)].match_rule == "exact_normalized_catalog"
        assert by_id[("manual_product_suggestions", 1)].similarity_score == 100.0
        assert by_id[("invoice_items", 2)].candidate_product_id == 20
        assert by_id[("invoice_items", 3)].candidate_product_id == 10
        assert by_id[("invoice_items", 3)].match_rule == "fuzzy_arabic_catalog"
        assert ("invoice_items", 4) not in by_id

    def test_scan_isolates_failures_without_leaking_error_details(self, caplog):
        meta = SchemaMetadata(
            schema_name="raw",
            table_count=2,
            populated_table_count=2,
            empty_table_count=0,
            total_rows=4,
            tables={
                "customers": TableMetadata(
                    name="customers",
                    row_count=2,
                    column_count=2,
                    is_empty=False,
                    columns=[_col("id", pos=1, data_type="integer"), _col("name", pos=2)],
                    primary_key=["id"],
                ),
                "products": TableMetadata(
                    name="products",
                    row_count=2,
                    column_count=2,
                    is_empty=False,
                    columns=[_col("id", pos=1, data_type="integer"), _col("name", pos=2)],
                    primary_key=["id"],
                ),
            },
        )
        mock_session = MagicMock()

        def _fake_exec(stmt):
            if '"products"' in str(stmt):
                raise RuntimeError("secret postgresql://u:pwSecret@host/db 01012345678")
            res = MagicMock()
            res.mappings.return_value.all.return_value = [
                {"id": 1, "name": "أحمد على"},
                {"id": 2, "name": "احمد علي"},
            ]
            return res

        mock_session.execute.side_effect = _fake_exec

        with caplog.at_level(logging.ERROR):
            rep = scan_schema_duplicates(
                session=mock_session,
                schema="raw",
                schema_metadata=meta,
                phone_targets=(),
                orphan_checks=(),
            )

        assert len(rep.duplicate_clusters) == 1
        assert rep.duplicate_clusters[0].record_ids == [1, 2]
        assert "pwSecret" not in caplog.text
        assert "01012345678" not in caplog.text
        assert any("SCAN_FAILED" in err for err in rep.errors)
        md = render_duplicates_markdown(rep)
        assert "أحمد" not in md

    def test_composite_pk_encoding_avoids_delimiter_collision_in_clusters(self):
        id_left = format_safe_record_id({"k1": "a:b", "k2": "c"}, ["k1", "k2"], 1)
        id_right = format_safe_record_id({"k1": "a", "k2": "b:c"}, ["k1", "k2"], 2)
        assert id_left != id_right

        clusters = cluster_duplicate_records(
            [(id_left, "شركة النيل"), (id_right, "شركه النيل")],
            table_name="custom",
            column_name="name",
        )
        assert len(clusters) == 1
        assert len(clusters[0].record_ids) == 2

    def test_bounded_block_float64_precision_cluster_ids_sensitive_id_and_transitive_min(self):
        # Float64 preserves 88.88888889 >= 88.888888 across bounded blocks
        borderline = cluster_duplicate_records(
            [(1, "abcdefghi"), (2, "xbcdefghi"), (3, "zzzzzzzzz"), (4, "zzzzzzzzy")],
            table_name="products",
            column_name="name",
            threshold=88.888888,
            block_size=2,
        )
        assert any(c.record_ids == [1, 2] for c in borderline)

        # Transitive chain computes true all-pairs minimum matching `min_similarity=`
        chain = cluster_duplicate_records(
            [(1, "abcdefghij"), (2, "xbcdefghij"), (3, "xbcdefghiy")],
            table_name="products",
            column_name="name",
            threshold=88.0,
            block_size=2,
        )
        assert len(chain) == 1
        assert chain[0].similarity_score == 80.0
        assert "min_similarity=80.00" in chain[0].diagnostic_summary

        # Cluster IDs distinguish columns on the same table and redact sensitive id_column
        by_name = cluster_duplicate_records(
            [{"phone": "01012345678", "name": "محمد علي"}, {"phone": "01099998888", "name": "محمد على"}],
            table_name="customers",
            column_name="name",
            id_column="phone",
        )
        by_disp = cluster_duplicate_records(
            [{"id": 10, "display_name": "شركة النيل"}, {"id": 11, "display_name": "شركه النيل"}],
            table_name="customers",
            column_name="display_name",
        )
        assert by_name[0].cluster_id != by_disp[0].cluster_id
        assert "name" in by_name[0].cluster_id
        assert "display_name" in by_disp[0].cluster_id
        assert all(isinstance(rid, str) and rid.startswith("redacted:") for rid in by_name[0].record_ids)
        assert "01012345678" not in by_name[0].record_ids

    def test_ambiguous_exact_catalog_match_uses_review_tier_and_renders_stored_tier(self):
        catalog = [
            (10, "عبوة شاي أخضر"),
            (11, "عبوه شاى أخضر"),
            (20, "قهوة عربية"),
        ]
        manual = [
            ("invoice_items", 1, "عبوة شاي اخضر"),  # ambiguous exact -> 10 & 11
            ("manual_product_suggestions", 2, "قهوه عربيه"),  # unique exact -> 20
        ]
        matches = match_manual_entries_to_catalog(manual, catalog)
        by_src = {(m.source_table, m.source_record_id): m for m in matches}

        amb = by_src[("invoice_items", 1)]
        assert amb.candidate_product_ids == [10, 11]
        assert amb.repair_tier == "Tier 2 AI-Assist"

        uniq = by_src[("manual_product_suggestions", 2)]
        assert uniq.candidate_product_ids == [20]
        assert uniq.repair_tier == "Tier 1 Auto"

        md = render_duplicates_markdown(
            DuplicateScanReport(schema_name="raw", manual_catalog_matches=matches)
        )
        assert "| `invoice_items` | `exact_normalized_catalog` | 1 | `Tier 2 AI-Assist` |" in md
        assert "| `manual_product_suggestions` | `exact_normalized_catalog` | 1 | `Tier 1 Auto` |" in md

    def test_invalid_thresholds_fail_at_entry_before_session_and_before_export(
        self, tmp_path: Path, capsys
    ):
        mock_session = MagicMock()
        with pytest.raises(ValueError, match="duplicate_threshold"):
            scan_schema_duplicates(
                session=mock_session,
                schema="raw",
                schema_metadata=SchemaMetadata(
                    schema_name="raw",
                    table_count=0,
                    populated_table_count=0,
                    empty_table_count=0,
                    total_rows=0,
                    tables={},
                ),
                duplicate_threshold=105.0,
            )
        mock_session.connection.assert_not_called()

        with pytest.raises(ValueError, match="catalog_match_threshold"):
            scan_schema_duplicates(session=mock_session, schema="raw", catalog_match_threshold=-1.0)

        j_out = tmp_path / "t.json"
        m_out = tmp_path / "t.md"
        rc = main(
            [
                "--schema",
                "raw",
                "--threshold",
                "105",
                "--json-out",
                str(j_out),
                "--md-out",
                str(m_out),
            ]
        )
        assert rc == 2
        assert not j_out.exists()
        assert not m_out.exists()
        assert "duplicate_threshold" in capsys.readouterr().err

    def test_manual_source_error_isolation_keeps_surviving_catalog_candidates(self):
        meta = SchemaMetadata(
            schema_name="raw",
            table_count=3,
            populated_table_count=3,
            empty_table_count=0,
            total_rows=3,
            tables={
                "products": TableMetadata(
                    name="products",
                    row_count=1,
                    column_count=2,
                    is_empty=False,
                    columns=[_col("id", pos=1, data_type="integer"), _col("name", pos=2)],
                    primary_key=["id"],
                ),
                "manual_product_suggestions": TableMetadata(
                    name="manual_product_suggestions",
                    row_count=1,
                    column_count=3,
                    is_empty=False,
                    columns=[
                        _col("id", pos=1, data_type="integer"),
                        _col("product_id", pos=2, data_type="integer"),
                        _col("name", pos=3),
                    ],
                    primary_key=["id"],
                ),
                "invoice_items": TableMetadata(
                    name="invoice_items",
                    row_count=1,
                    column_count=4,
                    is_empty=False,
                    columns=[
                        _col("id", pos=1, data_type="integer"),
                        _col("product_id", pos=2, data_type="integer"),
                        _col("product_name", pos=3),
                        _col("manual_product", pos=4, data_type="boolean"),
                    ],
                    primary_key=["id"],
                ),
            },
        )
        mock_session = MagicMock()

        def _fake_exec(stmt):
            sql_txt = str(stmt)
            if '"invoice_items"' in sql_txt:
                assert "manual_product = TRUE" in sql_txt
                raise RuntimeError("invoice_items failed secret_pw")
            res = MagicMock()
            if '"products"' in sql_txt:
                res.mappings.return_value.all.return_value = [{"id": 10, "name": "شاي أخضر"}]
            else:
                res.mappings.return_value.all.return_value = [{"id": 5, "item_name": "شاى اخضر"}]
            return res

        mock_session.execute.side_effect = _fake_exec
        rep = scan_schema_duplicates(
            session=mock_session,
            schema="raw",
            schema_metadata=meta,
            duplicate_targets=(),
            phone_targets=(),
            orphan_checks=(),
        )
        assert len(rep.manual_catalog_matches) == 1
        assert rep.manual_catalog_matches[0].source_table == "manual_product_suggestions"
        assert rep.errors == ["catalog_match.invoice_items: SCAN_FAILED"]

        # When catalog itself fails, manual sources are not queried or matched
        cat_fail_session = MagicMock()
        cat_fail_session.execute.side_effect = RuntimeError("catalog down")
        cat_fail_rep = scan_schema_duplicates(
            session=cat_fail_session,
            schema="raw",
            schema_metadata=meta,
            duplicate_targets=(),
            phone_targets=(),
            orphan_checks=(),
        )
        assert cat_fail_rep.manual_catalog_matches == []
        assert cat_fail_rep.errors == ["catalog_match.products: SCAN_FAILED"]
        assert cat_fail_session.execute.call_count == 1

    def test_report_count_maps_stay_consistent_in_json_and_markdown(self):
        cluster = DuplicateCluster(
            cluster_id="dup_customers_name_0001",
            table_name="customers",
            column_name="name",
            record_ids=[1, 2],
            similarity_score=100.0,
            match_rule="exact_normalized_arabic",
            repair_tier="Tier 1 Auto",
            canonical_key_hash="abc123",
            diagnostic_summary="2 records duplicate",
        )
        rep = DuplicateScanReport(schema_name="raw", duplicate_clusters=[cluster])
        assert rep.duplicate_counts_by_table == {"customers": 1}
        md = render_duplicates_markdown(rep)
        assert "| `customers` | 1 |" in md
        assert "_No duplicate clusters detected._" not in md

    def test_cli_partial_errors_return_nonzero_with_artifacts_while_clean_empty_returns_zero(
        self, tmp_path: Path, capsys
    ):
        j_err = tmp_path / "partial.json"
        m_err = tmp_path / "partial.md"
        partial_rep = DuplicateScanReport(
            schema_name="raw",
            errors=["duplicates.products: SQL_QUERY_FAILED"],
        )
        with patch("data_quality.rules.duplicates.scan_schema_duplicates", return_value=partial_rep):
            rc_err = main(["--schema", "raw", "--json-out", str(j_err), "--md-out", str(m_err)])
        assert rc_err == 1
        assert j_err.exists()
        assert m_err.exists()
        captured_err = capsys.readouterr()
        assert "duplicates.products: SQL_QUERY_FAILED" in captured_err.err
        assert json.loads(j_err.read_text(encoding="utf-8"))["errors"] == partial_rep.errors

        j_ok = tmp_path / "clean_empty.json"
        m_ok = tmp_path / "clean_empty.md"
        clean_rep = DuplicateScanReport(schema_name="raw")
        with patch("data_quality.rules.duplicates.scan_schema_duplicates", return_value=clean_rep):
            rc_ok = main(["--schema", "raw", "--json-out", str(j_ok), "--md-out", str(m_ok)])
        assert rc_ok == 0
        assert j_ok.exists()
        assert m_ok.exists()


# ---------------------------------------------------------------------------
# Integration Tests (Live PostgreSQL 16 via hvia_postgres)
# ---------------------------------------------------------------------------
@pytest.mark.integration
class TestDuplicatesIntegration:
    """Integration suite executed against live PostgreSQL `raw` and savepoint DDL."""

    def test_scan_raw_finds_clusters_dirty_phones_catalog_matches_and_zero_orphans(self):
        rep = scan_schema_duplicates(schema="raw")

        assert rep.schema_name == "raw"
        assert rep.errors == []
        assert len(rep.duplicate_clusters) > 0
        assert rep.duplicate_counts_by_table.get("customers", 0) > 0
        assert rep.duplicate_counts_by_table.get("products", 0) > 0
        assert len(rep.dirty_phones) > 0
        assert "EMPTY_OR_NULL" in rep.dirty_phone_counts_by_code
        assert "MASKED_PLACEHOLDER" in rep.dirty_phone_counts_by_code
        assert "PLACEHOLDER_STRING" in rep.dirty_phone_counts_by_code
        assert len(rep.manual_catalog_matches) > 0
        assert rep.orphan_references == []

        md = render_duplicates_markdown(rep)
        json_txt = rep.model_dump_json()
        assert "@gmail.com" not in md
        assert "@gmail.com" not in json_txt
        assert "!DISABLED_NON_HASH!" not in json_txt

    @pytest.mark.reset_tables("staging")
    def test_postgres_savepoint_detects_duplicates_phones_catalog_and_orphans_without_flushing_orm(
        self, db_session
    ):
        db_session.execute(text("CREATE SCHEMA IF NOT EXISTS staging"))
        db_session.execute(
            text("CREATE TABLE staging.customers (id integer PRIMARY KEY, name varchar(100), phone varchar(40))")
        )
        db_session.execute(
            text("CREATE TABLE staging.products (id integer PRIMARY KEY, name varchar(100))")
        )
        db_session.execute(
            text("CREATE TABLE staging.invoices (id integer PRIMARY KEY, customer_id integer)")
        )
        db_session.execute(
            text(
                "CREATE TABLE staging.invoice_items ("
                "id integer PRIMARY KEY, invoice_id integer, product_id integer, product_name varchar(100), manual_product boolean)"
            )
        )
        db_session.execute(
            text(
                "CREATE TABLE staging.manual_product_suggestions ("
                "id integer PRIMARY KEY, invoice_id integer, invoice_item_id integer, name varchar(100), product_id integer)"
            )
        )

        # Duplicate Arabic customer names + dirty phones + one valid phone
        cust_rows = [
            (1, "شركة النيل التجارية", "N/A"),
            (2, "شركه النيل التجاريه", "000"),
            (3, "شركة مختلف تماما", ""),
            (4, "مؤسسة الفجر الجديد", None),
            (5, "مؤسسة الصباح السعيد", "01000000000"),
            (6, "متجر النور الحديث", "01012345678"),
        ]
        for cid, cname, cphone in cust_rows:
            db_session.execute(
                text("INSERT INTO staging.customers (id, name, phone) VALUES (:id, :n, :p)"),
                {"id": cid, "n": cname, "p": cphone},
            )

        db_session.execute(
            text("INSERT INTO staging.products (id, name) VALUES (10, 'عبوة شاي ٦ قطع'), (11, 'عبوه شاي 6 قطع')")
        )
        # Invoice 100 valid customer 1; Invoice 101 ORPHAN customer 99999
        db_session.execute(
            text("INSERT INTO staging.invoices (id, customer_id) VALUES (100, 1), (101, 99999)")
        )
        db_session.execute(
            text(
                "INSERT INTO staging.invoice_items (id, invoice_id, product_id, product_name, manual_product) "
                "VALUES (200, 100, NULL, 'عبوة شاي ست قطع', true), "
                "(201, 100, NULL, 'عبوة شاي 6 قطع', false)"
            )
        )
        db_session.execute(
            text(
                "INSERT INTO staging.manual_product_suggestions (id, invoice_id, invoice_item_id, name, product_id) "
                "VALUES (300, 100, 200, 'عبوة شاي 6 قطع', NULL)"
            )
        )

        unflushed = Branch()
        db_session.add(unflushed)
        try:
            rep = scan_schema_duplicates(
                session=db_session,
                schema="staging",
                duplicate_targets=(("customers", "name"), ("products", "name")),
                phone_targets=(("customers", "phone"),),
                orphan_checks=(("invoices", "customer_id", "customers", "id"),),
            )

            assert rep.errors == []
            assert rep.duplicate_counts_by_table == {"customers": 1, "products": 1}
            cust_cluster = next(c for c in rep.duplicate_clusters if c.table_name == "customers")
            assert cust_cluster.record_ids == [1, 2]

            phone_codes = {}
            for dp in rep.dirty_phones:
                phone_codes[dp.record_id] = dp.issue_code
            assert phone_codes == {
                1: "PLACEHOLDER_STRING",
                2: "PLACEHOLDER_STRING",
                3: "EMPTY_OR_NULL",
                4: "EMPTY_OR_NULL",
                5: "REPEATED_OR_TEST_DIGITS",
            }
            assert 6 not in phone_codes  # valid 01012345678 excluded

            assert len(rep.manual_catalog_matches) == 2  # non-manual row 201 excluded
            assert {m.source_record_id for m in rep.manual_catalog_matches} == {200, 300}
            assert all(m.candidate_product_id == 10 for m in rep.manual_catalog_matches)
            assert all(m.candidate_product_ids == [10, 11] for m in rep.manual_catalog_matches)
            assert all(m.repair_tier == "Tier 2 AI-Assist" for m in rep.manual_catalog_matches)
            assert all(m.similarity_score == 100.0 for m in rep.manual_catalog_matches)

            assert len(rep.orphan_references) == 1
            orp = rep.orphan_references[0]
            assert orp.child_table == "invoices"
            assert orp.child_record_id == 101
            assert orp.orphan_value == 99999

            assert len(db_session.new) == 1
        finally:
            if unflushed in db_session:
                db_session.expunge(unflushed)

    def test_cli_module_emits_no_runtime_warning(self, tmp_path: Path):
        json_out = tmp_path / "duplicates.json"
        md_out = tmp_path / "duplicates.md"
        result = subprocess.run(
            [
                sys.executable,
                "-W",
                "error::RuntimeWarning",
                "-m",
                "data_quality.rules.duplicates",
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
        assert "Duplicate scan 'raw':" in result.stdout
        assert json_out.exists()
        assert md_out.exists()
