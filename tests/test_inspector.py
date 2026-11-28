# tests/test_inspector.py
"""
Tests for db/inspector.py (P2-T01: Schema, Constraint & Relationship Inspector).

Covers:
- Unit checks: invalid schema warning + empty return, weak-constraint detection,
  JSON/Markdown serialization without business data, CLI arg parsing
- Integration checks: 42 tables (17 empty / 25 populated) & 5 ENUMs in live PostgreSQL,
  FK graph links (`invoices` -> `customers`, `branches`, `sales_people`, `users`),
  alignment with ORM model inventory, missing schema handling, and non-superuser reads
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from db.inspector import (
    CheckConstraintMetadata,
    ColumnMetadata,
    EnumMetadata,
    ForeignKeyMetadata,
    IndexMetadata,
    SchemaMetadata,
    TableMetadata,
    _parse_args,
    detect_weak_constraints,
    export_schema_artifacts,
    inspect_schema,
    render_schema_markdown,
    write_schema_json,
    write_schema_markdown,
)
from db.queries import get_model_inventory
from etl.restore import EXPECTED_ENUM_TYPES, EXPECTED_TABLE_COUNT


# ---------------------------------------------------------------------------
# Unit Tests (No DB Required)
# ---------------------------------------------------------------------------
class TestInspectorUnit:
    """Validate error handling, weak-constraint rules, and artifact export."""

    def test_invalid_schema_name_logs_warning_and_returns_empty(self, caplog):
        with caplog.at_level(logging.WARNING):
            meta = inspect_schema(schema="bad_schema; DROP TABLE users")

        assert isinstance(meta, SchemaMetadata)
        assert meta.schema_name == "bad_schema; DROP TABLE users"
        assert meta.table_count == 0
        assert meta.tables == {}
        assert meta.enums == []
        assert meta.fk_graph == {}
        assert meta.weak_constraints == []
        assert any("Invalid schema" in rec.message for rec in caplog.records)

    def test_detect_weak_constraints_flags_non_unique_phone_not_unique_email(self):
        customers_tbl = TableMetadata(
            name="customers",
            row_count=10,
            column_count=3,
            primary_key=["id"],
            columns=[
                ColumnMetadata(
                    name="id",
                    ordinal_position=1,
                    data_type="integer",
                    formatted_type="integer",
                    udt_name="int4",
                    is_nullable=False,
                ),
                ColumnMetadata(
                    name="phone",
                    ordinal_position=2,
                    data_type="character varying",
                    formatted_type="character varying(50)",
                    udt_name="varchar",
                    is_nullable=False,
                ),
                ColumnMetadata(
                    name="email",
                    ordinal_position=3,
                    data_type="character varying",
                    formatted_type="character varying(255)",
                    udt_name="varchar",
                    is_nullable=False,
                ),
            ],
            indexes=[
                IndexMetadata(
                    name="ix_customers_email_uq",
                    columns=["email"],
                    is_unique=True,
                    is_primary=False,
                    access_method="btree",
                    definition="CREATE UNIQUE INDEX ix_customers_email_uq ON customers (email)",
                )
            ],
        )
        items_tbl = TableMetadata(
            name="invoice_items",
            row_count=5,
            column_count=4,
            primary_key=["id"],
            columns=[
                ColumnMetadata(
                    name="id",
                    ordinal_position=1,
                    data_type="integer",
                    formatted_type="integer",
                    udt_name="int4",
                    is_nullable=False,
                ),
                ColumnMetadata(
                    name="customer_id",
                    ordinal_position=2,
                    data_type="integer",
                    formatted_type="integer",
                    udt_name="int4",
                    is_nullable=False,
                ),
                ColumnMetadata(
                    name="reviewed_by_id",
                    ordinal_position=3,
                    data_type="integer",
                    formatted_type="integer",
                    udt_name="int4",
                    is_nullable=True,
                ),
                ColumnMetadata(
                    name="review_status",
                    ordinal_position=4,
                    data_type="character varying",
                    formatted_type="character varying(30)",
                    udt_name="varchar",
                    is_nullable=False,
                ),
            ],
            foreign_keys=[
                ForeignKeyMetadata(
                    constraint_name="fk_item_customer",
                    columns=["customer_id"],
                    referred_schema="raw",
                    referred_table="customers",
                    referred_columns=["id"],
                    on_update="NO ACTION",
                    on_delete="NO ACTION",
                )
            ],
            check_constraints=[],
        )

        findings = detect_weak_constraints({"customers": customers_tbl, "invoice_items": items_tbl})
        types_by_pair = {(f.table, f.column, f.finding_type) for f in findings}

        assert ("customers", "phone", "non_unique_identifier") in types_by_pair
        assert ("customers", "email", "non_unique_identifier") not in types_by_pair
        assert ("invoice_items", "reviewed_by_id", "missing_foreign_key") in types_by_pair
        assert ("invoice_items", "customer_id", "unindexed_foreign_key") in types_by_pair
        assert ("invoice_items", "review_status", "unconstrained_categorical_text") in types_by_pair

    def test_json_and_markdown_export_roundtrip(self, tmp_path: Path):
        meta = SchemaMetadata(
            schema_name="raw",
            table_count=1,
            populated_table_count=1,
            empty_table_count=0,
            total_rows=12,
            enum_count=1,
            enums=[EnumMetadata(name="role", schema_name="public", labels=["ADMIN", "OWNER"])],
            tables={
                "users": TableMetadata(
                    name="users",
                    row_count=12,
                    column_count=2,
                    primary_key=["id"],
                    columns=[
                        ColumnMetadata(
                            name="id",
                            ordinal_position=1,
                            data_type="integer",
                            formatted_type="integer",
                            udt_name="int4",
                            is_nullable=False,
                        ),
                        ColumnMetadata(
                            name="amount",
                            ordinal_position=2,
                            data_type="numeric",
                            formatted_type="numeric(12,2)",
                            udt_name="numeric",
                            is_nullable=False,
                        ),
                    ],
                    check_constraints=[
                        CheckConstraintMetadata(
                            constraint_name="chk_amount",
                            definition="CHECK (amount >= 0)",
                        )
                    ],
                )
            },
            fk_graph={"users": []},
            reverse_fk_graph={"users": []},
        )
        json_file = write_schema_json(meta, output_path=tmp_path / "schema_metadata.json")
        md_file = write_schema_markdown(meta, output_path=tmp_path / "schema_documentation.md")

        loaded = SchemaMetadata.model_validate_json(json_file.read_text(encoding="utf-8"))
        assert loaded.schema_name == "raw"
        assert loaded.table_count == 1
        assert loaded.enums[0].labels == ["ADMIN", "OWNER"]

        md_text = render_schema_markdown(meta)
        assert md_file.read_text(encoding="utf-8") == md_text
        assert "Table `users`" in md_text
        assert "`role`" in md_text

    def test_cli_arg_parsing(self):
        args = _parse_args(["--schema", "public"])
        assert args.schema == "public"


# ---------------------------------------------------------------------------
# Integration Tests (PostgreSQL Required)
# ---------------------------------------------------------------------------
@pytest.mark.integration
class TestInspectorIntegration:
    """Inspect live restored PostgreSQL catalogs using read-only app session."""

    def test_inspect_raw_returns_42_tables_and_5_enums(self, db_app_session: Session):
        meta = inspect_schema(db_app_session, schema="raw")

        assert meta.schema_name == "raw"
        assert meta.table_count == EXPECTED_TABLE_COUNT
        assert meta.populated_table_count == 25
        assert meta.empty_table_count == 17
        assert len(meta.empty_tables) == 17
        assert meta.total_rows > 0

        assert meta.enum_count == len(EXPECTED_ENUM_TYPES)
        assert {e.name for e in meta.enums} == EXPECTED_ENUM_TYPES
        role_enum = next(e for e in meta.enums if e.name == "role")
        assert role_enum.labels == ["ADMIN", "SUPER_ADMIN", "OWNER"]

    def test_fk_dependency_graph_links_invoices_correctly(self, db_app_session: Session):
        meta = inspect_schema(db_app_session, schema="raw")

        expected_parents = {"customers", "branches", "sales_people", "users"}
        assert expected_parents.issubset(set(meta.fk_graph["invoices"]))
        assert "invoices" in meta.reverse_fk_graph["customers"]
        assert "invoices" in meta.reverse_fk_graph["branches"]

    def test_catalog_matches_orm_inventory_and_detects_weak_constraints(
        self, db_app_session: Session
    ):
        meta = inspect_schema(db_app_session, schema="raw")
        orm_inventory = get_model_inventory()

        assert set(meta.tables.keys()) == set(orm_inventory.keys())
        for tbl_name, tbl_meta in meta.tables.items():
            assert tbl_meta.column_count == orm_inventory[tbl_name]["column_count"]
            assert tbl_meta.primary_key == orm_inventory[tbl_name]["pk_columns"]
            assert len(tbl_meta.foreign_keys) == orm_inventory[tbl_name]["fk_count"]

        weak_pairs = {(f.table, f.column, f.finding_type) for f in meta.weak_constraints}
        assert ("customers", "phone", "non_unique_identifier") in weak_pairs
        assert ("invoice_items", "price_reviewed_by_id", "missing_foreign_key") in weak_pairs
        assert ("users", "email", "non_unique_identifier") not in weak_pairs
        assert ("invoices", "number", "non_unique_identifier") not in weak_pairs

    def test_valid_missing_schema_logs_warning_and_returns_empty(
        self, db_app_session: Session, caplog
    ):
        with caplog.at_level(logging.WARNING):
            meta = inspect_schema(db_app_session, schema="staging")

        assert meta.schema_name == "staging"
        assert meta.table_count == 0
        assert meta.tables == {}
        assert any("does not exist" in rec.message for rec in caplog.records)

    def test_export_schema_artifacts_uses_app_session_by_default(self, tmp_path: Path):
        json_out = tmp_path / "reports" / "schema_metadata.json"
        md_out = tmp_path / "docs" / "schema_documentation.md"
        meta, written_json, written_md = export_schema_artifacts(
            schema="raw",
            json_path=json_out,
            markdown_path=md_out,
        )
        assert written_json.exists()
        assert written_md.exists()
        assert meta.table_count == EXPECTED_TABLE_COUNT
        md_content = written_md.read_text(encoding="utf-8")
        assert "!DISABLED_NON_HASH!" not in md_content
        assert "@example.invalid" not in md_content
