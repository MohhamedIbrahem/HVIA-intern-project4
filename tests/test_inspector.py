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
from sqlalchemy import text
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

        md_text = render_schema_markdown(meta, output_path=md_file)
        assert md_file.read_text(encoding="utf-8") == md_text
        assert "[analytics_and_audit_schema.md](analytics_and_audit_schema.md)" in render_schema_markdown(meta)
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
        self, db_session: Session, caplog
    ):
        # A live ETL run may have committed `staging`; drop it inside the test
        # savepoint (rolled back on teardown) so the missing-schema path is testable.
        db_session.execute(text("DROP SCHEMA IF EXISTS staging CASCADE"))
        with caplog.at_level(logging.WARNING):
            meta = inspect_schema(db_session, schema="staging")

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


def _probe_col(
    name: str,
    *,
    pos: int = 1,
    data_type: str = "character varying",
    formatted_type: str | None = None,
    udt_name: str = "varchar",
) -> object:
    from db.inspector import ColumnMetadata

    return ColumnMetadata(
        name=name,
        ordinal_position=pos,
        data_type=data_type,
        formatted_type=formatted_type or data_type,
        udt_name=udt_name,
        is_nullable=False,
    )


def test_include_partial_and_invalid_indexes_in_weak_constraints():
    from db.inspector import (
        ForeignKeyMetadata,
        IndexMetadata,
        TableMetadata,
        detect_weak_constraints,
    )

    tables = {
        "customers": TableMetadata(
            name="customers",
            row_count=10,
            column_count=2,
            is_empty=False,
            columns=[
                _probe_col("id", pos=1, data_type="integer", udt_name="int4"),
                _probe_col("email", pos=2),
                _probe_col("phone", pos=3),
                _probe_col("mobile", pos=4),
            ],
            primary_key=["id"],
            indexes=[
                # INCLUDE column must not prevent uniqueness on `email`
                IndexMetadata(
                    name="uq_cust_email_inc",
                    columns=["email", "phone"],
                    key_columns=["email"],
                    is_unique=True,
                    is_primary=False,
                    is_valid=True,
                    predicate=None,
                    access_method="btree",
                    definition="CREATE UNIQUE INDEX uq_cust_email_inc ON customers (email) INCLUDE (phone)",
                ),
                # Partial unique index must NOT satisfy table-wide uniqueness on `phone`
                IndexMetadata(
                    name="uq_cust_phone_partial",
                    columns=["phone"],
                    key_columns=["phone"],
                    is_unique=True,
                    is_primary=False,
                    is_valid=True,
                    predicate="(email IS NOT NULL)",
                    access_method="btree",
                    definition="CREATE UNIQUE INDEX uq_cust_phone_partial ON customers (phone) WHERE (email IS NOT NULL)",
                ),
                # Invalid unique index must NOT satisfy uniqueness on `mobile`
                IndexMetadata(
                    name="uq_cust_mobile_invalid",
                    columns=["mobile"],
                    key_columns=["mobile"],
                    is_unique=True,
                    is_primary=False,
                    is_valid=False,
                    predicate=None,
                    access_method="btree",
                    definition="CREATE UNIQUE INDEX uq_cust_mobile_invalid ON customers (mobile)",
                ),
            ],
        ),
        "orders": TableMetadata(
            name="orders",
            row_count=5,
            column_count=3,
            is_empty=False,
            columns=[
                _probe_col("id", pos=1, data_type="integer", udt_name="int4"),
                _probe_col("customer_id", pos=2, data_type="integer", udt_name="int4"),
                _probe_col("alt_customer_id", pos=3, data_type="integer", udt_name="int4"),
            ],
            primary_key=["id"],
            foreign_keys=[
                ForeignKeyMetadata(
                    constraint_name="fk_orders_cust",
                    columns=["customer_id"],
                    referred_schema="raw",
                    referred_table="customers",
                    referred_columns=["id"],
                    on_update="NO ACTION",
                    on_delete="NO ACTION",
                ),
                ForeignKeyMetadata(
                    constraint_name="fk_orders_alt_cust",
                    columns=["alt_customer_id"],
                    referred_schema="raw",
                    referred_table="customers",
                    referred_columns=["id"],
                    on_update="NO ACTION",
                    on_delete="NO ACTION",
                ),
            ],
            indexes=[
                # INCLUDE `customer_id` must NOT satisfy FK index check
                IndexMetadata(
                    name="ix_orders_note_inc_cust",
                    columns=["id", "customer_id"],
                    key_columns=["id"],
                    is_unique=False,
                    is_primary=False,
                    is_valid=True,
                    access_method="btree",
                    definition="CREATE INDEX ix_orders_note_inc_cust ON orders (id) INCLUDE (customer_id)",
                ),
                # Invalid index on `alt_customer_id` must NOT satisfy FK index check
                IndexMetadata(
                    name="ix_orders_alt_cust_invalid",
                    columns=["alt_customer_id"],
                    key_columns=["alt_customer_id"],
                    is_unique=False,
                    is_primary=False,
                    is_valid=False,
                    access_method="btree",
                    definition="CREATE INDEX ix_orders_alt_cust_invalid ON orders (alt_customer_id)",
                ),
            ],
        ),
    }

    findings = detect_weak_constraints(tables, schema_name="raw")
    pairs = {(f.finding_type, f.table, f.column) for f in findings}

    assert ("non_unique_identifier", "customers", "email") not in pairs
    assert ("non_unique_identifier", "customers", "phone") in pairs
    assert ("non_unique_identifier", "customers", "mobile") in pairs
    assert ("unindexed_foreign_key", "orders", "customer_id") in pairs
    assert ("unindexed_foreign_key", "orders", "alt_customer_id") in pairs


def test_check_constraint_column_scoping_for_categorical_text():
    from db.inspector import (
        CheckConstraintMetadata,
        TableMetadata,
        detect_weak_constraints,
    )

    tables = {
        "shipments": TableMetadata(
            name="shipments",
            row_count=12,
            column_count=4,
            is_empty=False,
            columns=[
                _probe_col("id", pos=1, data_type="integer", udt_name="int4"),
                _probe_col("amount", pos=2, data_type="numeric", udt_name="numeric"),
                _probe_col("status", pos=3),
                _probe_col("channel", pos=4),
            ],
            primary_key=["id"],
            check_constraints=[
                CheckConstraintMetadata(
                    constraint_name="ck_shipments_amount",
                    definition="CHECK ((amount >= (0)::numeric))",
                    columns=["amount"],
                ),
                CheckConstraintMetadata(
                    constraint_name="ck_shipments_status",
                    definition="CHECK ((status = ANY (ARRAY['open'::text, 'closed'::text])))",
                    columns=["status"],
                ),
            ],
        ),
        "legacy_no_conkey": TableMetadata(
            name="legacy_no_conkey",
            row_count=3,
            column_count=3,
            is_empty=False,
            columns=[
                _probe_col("id", pos=1, data_type="integer", udt_name="int4"),
                _probe_col("status", pos=2),
                _probe_col("kind", pos=3),
            ],
            primary_key=["id"],
            check_constraints=[
                CheckConstraintMetadata(
                    constraint_name="ck_legacy_status",
                    definition="CHECK (status IN ('a', 'b'))",
                ),
            ],
        ),
    }

    findings = detect_weak_constraints(tables, schema_name="raw")
    cat_cols = {(f.table, f.column) for f in findings if f.finding_type == "unconstrained_categorical_text"}

    assert ("shipments", "status") not in cat_cols
    assert ("shipments", "channel") in cat_cols
    assert ("legacy_no_conkey", "status") not in cat_cols
    assert ("legacy_no_conkey", "kind") in cat_cols


def test_cross_schema_fk_graph_and_markdown_anchor_links():
    from db.inspector import (
        ForeignKeyMetadata,
        SchemaMetadata,
        TableMetadata,
        _build_fk_graphs,
        detect_weak_constraints,
        render_schema_markdown,
    )

    tables = {
        "approval_requests": TableMetadata(
            name="approval_requests",
            row_count=5,
            column_count=2,
            is_empty=False,
            columns=[
                _probe_col("id", pos=1, data_type="integer", udt_name="int4"),
                _probe_col("user_id", pos=2, data_type="integer", udt_name="int4"),
            ],
            primary_key=["id"],
            foreign_keys=[
                ForeignKeyMetadata(
                    constraint_name="fk_req_ext_user",
                    columns=["user_id"],
                    referred_schema="public",
                    referred_table="users",
                    referred_columns=["id"],
                    on_update="NO ACTION",
                    on_delete="NO ACTION",
                )
            ],
        ),
        "users": TableMetadata(
            name="users",
            row_count=0,
            column_count=1,
            is_empty=True,
            columns=[_probe_col("id", pos=1, data_type="integer", udt_name="int4")],
            primary_key=["id"],
        ),
    }

    fk_graph, reverse_fk_graph = _build_fk_graphs(tables, schema_name="analytics")
    assert fk_graph["approval_requests"] == ["public.users"]
    assert reverse_fk_graph["users"] == []
    assert reverse_fk_graph["public.users"] == ["approval_requests"]

    findings = detect_weak_constraints(tables, schema_name="analytics")
    assert not any(f.finding_type == "fk_to_empty_reference_table" for f in findings)

    md = render_schema_markdown(
        SchemaMetadata(
            schema_name="analytics",
            table_count=2,
            populated_table_count=1,
            empty_table_count=1,
            empty_tables=["users"],
            total_rows=5,
            tables=tables,
            fk_graph=fk_graph,
            reverse_fk_graph=reverse_fk_graph,
            weak_constraints=findings,
        )
    )
    assert "[`approval_requests`](#table-approval_requests)" in md
    assert "#table-approval-requests" not in md
    assert 'approval_requests --> public_users["public.users"]' in md


@pytest.mark.integration
def test_postgres_catalog_handles_array_enums_include_partial_checks_and_cross_schema_fk(
    db_session,
):
    from sqlalchemy import text

    from db.inspector import inspect_schema

    db_session.execute(text("CREATE TYPE public._probe_tag_enum AS ENUM ('alpha', 'beta')"))
    db_session.execute(text("CREATE TABLE public._probe_ref (id integer PRIMARY KEY)"))
    db_session.execute(text("CREATE SCHEMA IF NOT EXISTS staging"))
    db_session.execute(text("CREATE TABLE staging._probe_ref (id integer PRIMARY KEY)"))
    db_session.execute(
        text(
            """
            CREATE TABLE staging._probe_orders (
                id integer PRIMARY KEY,
                ref_id integer NOT NULL REFERENCES public._probe_ref(id),
                code varchar(32) NOT NULL,
                note varchar(64) NOT NULL,
                email varchar(120) NOT NULL,
                is_active boolean NOT NULL DEFAULT true,
                status varchar(24) NOT NULL,
                channel varchar(24) NOT NULL,
                tags public._probe_tag_enum[] NOT NULL,
                CONSTRAINT _probe_chk_status CHECK (status IN ('open', 'closed'))
            )
            """
        )
    )
    db_session.execute(
        text(
            "CREATE UNIQUE INDEX _probe_uq_code_inc ON staging._probe_orders (code) INCLUDE (note)"
        )
    )
    db_session.execute(
        text(
            "CREATE UNIQUE INDEX _probe_uq_email_active ON staging._probe_orders (email) WHERE is_active"
        )
    )

    meta = inspect_schema(db_session, schema="staging")

    enum_map = {e.name: e for e in meta.enums}
    assert "_probe_tag_enum" in enum_map
    assert enum_map["_probe_tag_enum"].schema_name == "public"
    assert enum_map["_probe_tag_enum"].labels == ["alpha", "beta"]

    tbl = meta.tables["_probe_orders"]
    idx_by_name = {idx.name: idx for idx in tbl.indexes}
    assert idx_by_name["_probe_uq_code_inc"].key_columns == ["code"]
    assert idx_by_name["_probe_uq_code_inc"].columns == ["code", "note"]
    assert idx_by_name["_probe_uq_code_inc"].predicate is None
    assert idx_by_name["_probe_uq_code_inc"].is_valid is True

    assert idx_by_name["_probe_uq_email_active"].predicate is not None
    assert "is_active" in idx_by_name["_probe_uq_email_active"].predicate

    uq_by_name = {uq.name: uq for uq in tbl.unique_constraints}
    assert "_probe_uq_code_inc" in uq_by_name
    assert uq_by_name["_probe_uq_code_inc"].columns == ["code"]
    assert "_probe_uq_email_active" not in uq_by_name

    chk_by_name = {chk.constraint_name: chk for chk in tbl.check_constraints}
    assert chk_by_name["_probe_chk_status"].columns == ["status"]

    finding_pairs = {(f.finding_type, f.column) for f in meta.weak_constraints if f.table == "_probe_orders"}
    assert ("non_unique_identifier", "email") in finding_pairs
    assert ("unconstrained_categorical_text", "status") not in finding_pairs
    assert ("unconstrained_categorical_text", "channel") in finding_pairs
    assert ("fk_to_empty_reference_table", "ref_id") not in finding_pairs

    assert meta.fk_graph["_probe_orders"] == ["public._probe_ref"]
    assert meta.reverse_fk_graph["public._probe_ref"] == ["_probe_orders"]
    assert meta.reverse_fk_graph["_probe_ref"] == []
