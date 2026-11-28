# tests/test_models.py
"""
Tests for db/models.py and db/queries.py (P1-T06).

Covers:
- Unit checks: 42-table registry, 5 ENUM mappings, configure_mappers(),
  non-PII __repr__ guarantees, and db.queries input validation
- Integration checks: 1:1 reflection parity (tables, columns, PKs, nullability, FKs,
  ENUM labels) against live PostgreSQL, ORM relationship traversal, and read-only `raw` queries
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import inspect, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, configure_mappers

from db.models import (
    ALL_MODELS,
    EXPECTED_ENUM_MAP,
    MODEL_BY_TABLE,
    ApprovalStatus,
    Base,
    Branch,
    Customer,
    CustomerAddress,
    Invoice,
    OrderStatus,
    Partner,
    PaymentStatus,
    SalesPerson,
    ShippingStatus,
    User,
    UserRole,
)
from db.queries import (
    fetch_invoice_summary_counts,
    get_model_inventory,
    get_registered_table_names,
    get_schema_row_counts,
    get_schema_table_names,
    get_table_model,
    partition_empty_tables,
    schema_execution_options,
    schema_session,
    validate_schema_name,
)
from etl.restore import EXPECTED_TABLE_COUNT

_PG_DIALECT = postgresql.dialect()
_SCHEMA_QUALIFIED_DEFAULT_RE = re.compile(r'(?:"(?:public|raw)"|(?:public|raw))\.')


def _type_signature(type_obj) -> str:
    """Compile a SQLAlchemy type with the PostgreSQL dialect for comparison."""
    return str(type_obj.compile(dialect=_PG_DIALECT)).lower()


def _normalize_default(default: str | None) -> str | None:
    """Remove schema qualifiers from serial defaults so public/raw compare equal."""
    if default is None:
        return None
    return _SCHEMA_QUALIFIED_DEFAULT_RE.sub("", default).strip()


def _fk_signature(fk: dict) -> tuple:
    """Normalize a reflected FK, ignoring the public/raw referred schema."""
    return (
        tuple(fk["constrained_columns"]),
        fk["referred_table"],
        tuple(fk["referred_columns"]),
        tuple(sorted((k, str(v).upper()) for k, v in fk.get("options", {}).items())),
    )


def _index_signature(index: dict) -> tuple:
    """Normalize a reflected index definition, ignoring its generated name."""
    return (
        tuple(index.get("column_names") or []),
        tuple(index.get("expressions") or []),
        bool(index.get("unique")),
    )


# ---------------------------------------------------------------------------
# Unit Tests (No DB Required)
# ---------------------------------------------------------------------------
class TestORMRegistryUnit:
    """Validate declarative metadata, mapper compilation, and PII-safe repr."""

    def test_metadata_contains_all_42_tables(self):
        assert len(Base.metadata.tables) == EXPECTED_TABLE_COUNT
        assert len(ALL_MODELS) == EXPECTED_TABLE_COUNT
        assert len(MODEL_BY_TABLE) == EXPECTED_TABLE_COUNT
        assert set(Base.metadata.tables.keys()) == set(MODEL_BY_TABLE.keys())

    def test_configure_mappers_compiles_all_relationships(self):
        configure_mappers()

    def test_expected_enum_mappings_defined(self):
        assert set(EXPECTED_ENUM_MAP.keys()) == {
            "approvalstatus",
            "orderstatus",
            "paymentstatus",
            "role",
            "shippingstatus",
        }
        assert [e.value for e in ApprovalStatus] == ["PENDING", "APPROVED", "REJECTED"]
        assert [e.value for e in OrderStatus] == [
            "NEW",
            "CONFIRMED",
            "PREPARING",
            "READY",
            "DELIVERED",
            "CANCELLED",
        ]
        assert [e.value for e in PaymentStatus] == ["UNPAID", "PARTIAL", "PAID"]
        assert [e.value for e in UserRole] == ["ADMIN", "SUPER_ADMIN", "OWNER"]
        assert [e.value for e in ShippingStatus] == [
            "IN_TRANSIT",
            "ARRIVED",
            "DELIVERED",
            "DELAYED",
            "CANCELLED",
        ]

    def test_repr_never_exposes_pii_or_secrets(self):
        now = datetime.now(UTC)
        user = User(
            id=7,
            email="secret_admin@example.invalid",
            password_hash="!DISABLED_NON_HASH!",
            role=UserRole.OWNER,
            branch_id=1,
            full_name="Secret Full Name",
            phone="01099988877",
            address="99 Private St",
            gmail="private_gmail@gmail.com",
            is_active=False,
            archived=False,
            profile_completed=True,
            permissions={},
            token_version=1,
            created_at=now,
            updated_at=now,
        )
        user_repr = repr(user)
        for sensitive in (
            "secret_admin@example.invalid",
            "!DISABLED_NON_HASH!",
            "Secret Full Name",
            "01099988877",
            "99 Private St",
            "private_gmail@gmail.com",
        ):
            assert sensitive not in user_repr
        assert "id=7" in user_repr
        assert "OWNER" in user_repr

        cust = Customer(
            id=42,
            name="Private Customer",
            phone="01122334455",
            email="cust@example.invalid",
            notes="Confidential note",
            archived=False,
            created_at=now,
            updated_at=now,
        )
        cust_repr = repr(cust)
        assert "Private Customer" not in cust_repr
        assert "01122334455" not in cust_repr
        assert "cust@example.invalid" not in cust_repr
        assert "Confidential note" not in cust_repr
        assert "id=42" in cust_repr

        addr = CustomerAddress(
            id=5,
            customer_id=42,
            label="Home",
            address="Secret Building 5",
            is_default=True,
        )
        assert "Secret Building 5" not in repr(addr)

        branch = Branch(
            id=2,
            name="Branch Secret Name",
            address="Secret Branch Address",
            phone="01234567890",
            phones=["01234567890"],
            active=True,
            archived=False,
            created_at=now,
        )
        assert "Secret Branch Address" not in repr(branch)
        assert "01234567890" not in repr(branch)

        partner = Partner(
            id=3,
            name="Partner Secret",
            phone="01555666777",
            email="partner@example.invalid",
            notes="note",
            active=True,
            archived=False,
            created_at=now,
            updated_at=now,
        )
        assert "Partner Secret" not in repr(partner)
        assert "01555666777" not in repr(partner)
        assert "partner@example.invalid" not in repr(partner)

        sp = SalesPerson(
            id=4,
            branch_id=1,
            name="Sales Person Secret",
            phone="01077788899",
            active=True,
            archived=False,
            created_at=now,
        )
        assert "Sales Person Secret" not in repr(sp)
        assert "01077788899" not in repr(sp)

        inv = Invoice(
            id=99,
            number="INV-TEST-0099",
            customer_id=42,
            created_by_id=7,
            branch_id=2,
            sales_person_id=4,
            supplier_id=None,
            is_supplier_importer=False,
            party_type=None,
            status=OrderStatus.DELIVERED,
            is_draft=False,
            subtotal=Decimal("100.00"),
            discount_type="none",
            discount_value=Decimal("0.00"),
            discount_amount=Decimal("0.00"),
            discount_reason="",
            shipping_required=False,
            shipping_price=Decimal("0.00"),
            shipping_address="Secret Receiver Address",
            shipping_receiver_name="Secret Receiver",
            shipping_receiver_phone="01999999999",
            shipping_notes="",
            shipping_status=None,
            total=Decimal("100.00"),
            paid_amount=Decimal("100.00"),
            remaining_amount=Decimal("0.00"),
            payment_status=PaymentStatus.PAID,
            due_date=None,
            payment_notes="",
            notes="",
            cancel_reason="",
            cancelled_by_id=None,
            cancelled_at=None,
            version=1,
            created_at=now,
            updated_at=now,
        )
        inv_repr = repr(inv)
        assert "Secret Receiver" not in inv_repr
        assert "01999999999" not in inv_repr
        assert "INV-TEST-0099" in inv_repr


class TestQueryHelpersUnit:
    """Unit tests for db/queries.py registry and validation helpers."""

    def test_validate_schema_name_allows_project_schemas(self):
        for schema in ("public", "raw", "staging", "analytics", "dq_audit"):
            assert validate_schema_name(schema) == schema

    def test_validate_schema_name_rejects_unknown_schema(self):
        with pytest.raises(ValueError, match="Unsupported schema"):
            validate_schema_name("pg_temp_unknown; DROP TABLE invoices;")

    def test_get_table_model_and_inventory(self):
        assert get_table_model("invoices") is Invoice
        with pytest.raises(KeyError, match="Unknown table name"):
            get_table_model("does_not_exist")

        names = get_registered_table_names()
        assert len(names) == EXPECTED_TABLE_COUNT
        inventory = get_model_inventory()
        assert inventory["invoices"]["column_count"] == 36
        assert inventory["invoices"]["pk_columns"] == ["id"]


# ---------------------------------------------------------------------------
# Integration Tests (PostgreSQL Required)
# ---------------------------------------------------------------------------
@pytest.mark.integration
class TestORMReflectionParityIntegration:
    """Compare SQLAlchemy ORM models 1:1 against live PostgreSQL `inspect(engine)`."""

    def test_table_names_and_enums_match_postgresql(self, db_engine: Engine):
        insp = inspect(db_engine)
        db_tables = set(insp.get_table_names(schema="public"))
        assert db_tables == set(Base.metadata.tables.keys())

        db_enums = {e["name"]: list(e["labels"]) for e in insp.get_enums(schema="public")}
        assert set(db_enums.keys()) == set(EXPECTED_ENUM_MAP.keys())
        for enum_name, enum_cls in EXPECTED_ENUM_MAP.items():
            assert db_enums[enum_name] == [item.value for item in enum_cls]

    def test_all_42_tables_columns_pks_nullability_and_fks_match(self, db_engine: Engine):
        insp = inspect(db_engine)
        for table_name, table in Base.metadata.tables.items():
            db_cols = {c["name"]: c for c in insp.get_columns(table_name, schema="public")}
            orm_cols = {c.name: c for c in table.columns}

            assert set(orm_cols.keys()) == set(db_cols.keys()), (
                f"Column mismatch in {table_name}: "
                f"ORM-only={set(orm_cols) - set(db_cols)}, DB-only={set(db_cols) - set(orm_cols)}"
            )

            for col_name, orm_col in orm_cols.items():
                assert orm_col.nullable == db_cols[col_name]["nullable"], (
                    f"Nullability mismatch on {table_name}.{col_name}: "
                    f"ORM={orm_col.nullable}, DB={db_cols[col_name]['nullable']}"
                )
                assert _type_signature(orm_col.type) == _type_signature(db_cols[col_name]["type"]), (
                    f"Type mismatch on {table_name}.{col_name}: "
                    f"ORM={_type_signature(orm_col.type)}, "
                    f"DB={_type_signature(db_cols[col_name]['type'])}"
                )

            db_pk = insp.get_pk_constraint(table_name, schema="public")["constrained_columns"]
            orm_pk = [c.name for c in table.primary_key.columns]
            assert orm_pk == db_pk, f"PK mismatch on {table_name}: ORM={orm_pk}, DB={db_pk}"

            db_fks = {
                _fk_signature(fk)
                for fk in insp.get_foreign_keys(table_name, schema="public")
            }
            orm_fks = {
                (
                    (fk.parent.name,),
                    fk.column.table.name,
                    (fk.column.name,),
                    tuple(sorted(
                        (key, str(value).upper())
                        for key, value in (
                            ("ondelete", fk.ondelete),
                            ("onupdate", fk.onupdate),
                        )
                        if value
                    )),
                )
                for fk in table.foreign_keys
            }
            assert orm_fks == db_fks, f"FK mismatch on {table_name}: ORM={orm_fks}, DB={db_fks}"


@pytest.mark.integration
class TestRawDefinitionParityIntegration:
    """Compare raw definitions 1:1 with public, beyond column/PK/FK names."""

    def test_columns_types_nullability_and_defaults_match(self, db_engine: Engine):
        insp = inspect(db_engine)
        for table_name in Base.metadata.tables:
            pub_cols = {c["name"]: c for c in insp.get_columns(table_name, schema="public")}
            raw_cols = {c["name"]: c for c in insp.get_columns(table_name, schema="raw")}
            assert set(pub_cols) == set(raw_cols), (
                f"Column set mismatch in {table_name}: "
                f"public-only={set(pub_cols) - set(raw_cols)}, "
                f"raw-only={set(raw_cols) - set(pub_cols)}"
            )
            for col_name, pub_col in pub_cols.items():
                raw_col = raw_cols[col_name]
                assert _type_signature(pub_col["type"]) == _type_signature(raw_col["type"]), (
                    f"Type mismatch on {table_name}.{col_name}: "
                    f"public={_type_signature(pub_col['type'])}, "
                    f"raw={_type_signature(raw_col['type'])}"
                )
                assert pub_col["nullable"] == raw_col["nullable"], (
                    f"Nullability mismatch on {table_name}.{col_name}: "
                    f"public={pub_col['nullable']}, raw={raw_col['nullable']}"
                )
                assert _normalize_default(pub_col["default"]) == _normalize_default(raw_col["default"]), (
                    f"Default mismatch on {table_name}.{col_name}: "
                    f"public={pub_col['default']!r}, raw={raw_col['default']!r}"
                )

    def test_pk_unique_and_check_constraints_match(self, db_engine: Engine):
        insp = inspect(db_engine)
        for table_name in Base.metadata.tables:
            pub_pk = insp.get_pk_constraint(table_name, schema="public")
            raw_pk = insp.get_pk_constraint(table_name, schema="raw")
            assert pub_pk["constrained_columns"] == raw_pk["constrained_columns"], (
                f"PK mismatch in {table_name}: "
                f"public={pub_pk['constrained_columns']}, raw={raw_pk['constrained_columns']}"
            )

            pub_unique = {
                tuple(u["column_names"])
                for u in insp.get_unique_constraints(table_name, schema="public")
            }
            raw_unique = {
                tuple(u["column_names"])
                for u in insp.get_unique_constraints(table_name, schema="raw")
            }
            assert pub_unique == raw_unique, (
                f"UNIQUE mismatch in {table_name}: public={pub_unique}, raw={raw_unique}"
            )

            pub_checks = {
                (c["name"], c["sqltext"])
                for c in insp.get_check_constraints(table_name, schema="public")
            }
            raw_checks = {
                (c["name"], c["sqltext"])
                for c in insp.get_check_constraints(table_name, schema="raw")
            }
            assert pub_checks == raw_checks, (
                f"CHECK mismatch in {table_name}: public={pub_checks}, raw={raw_checks}"
            )

    def test_indexes_match(self, db_engine: Engine):
        insp = inspect(db_engine)
        for table_name in Base.metadata.tables:
            pub_indexes = {
                _index_signature(i)
                for i in insp.get_indexes(table_name, schema="public")
            }
            raw_indexes = {
                _index_signature(i)
                for i in insp.get_indexes(table_name, schema="raw")
            }
            assert pub_indexes == raw_indexes, (
                f"Index mismatch in {table_name}: public={pub_indexes}, raw={raw_indexes}"
            )

    def test_foreign_key_definitions_and_actions_match(self, db_engine: Engine):
        insp = inspect(db_engine)
        for table_name in Base.metadata.tables:
            pub_fks = {
                _fk_signature(fk)
                for fk in insp.get_foreign_keys(table_name, schema="public")
            }
            raw_fks = {
                _fk_signature(fk)
                for fk in insp.get_foreign_keys(table_name, schema="raw")
            }
            assert pub_fks == raw_fks, (
                f"FK definition mismatch in {table_name}: public={pub_fks}, raw={raw_fks}"
            )


@pytest.mark.integration
class TestORMQueriesAndRelationshipsIntegration:
    """Verify real ORM queries, relationship traversal, and read-only raw mapping."""

    def test_traverse_invoice_relationships(self, db_session: Session):
        inv = db_session.scalar(select(Invoice).limit(1))
        assert inv is not None
        assert inv.customer is not None
        assert inv.sales_person is not None
        assert inv.created_by is not None
        assert isinstance(inv.items, list)
        assert isinstance(inv.payments, list)
        assert isinstance(inv.payment_status, PaymentStatus)

    def test_user_repr_with_live_rows_never_leaks_secrets(self, db_session: Session):
        users = db_session.scalars(select(User)).all()
        assert users, "Expected at least one live user row"
        for user in users:
            rendered = repr(user)
            assert "!DISABLED_NON_HASH!" not in rendered
            assert "@example.invalid" not in rendered
            assert user.email not in rendered

    def test_raw_schema_orm_query_and_row_counts(self, db_session: Session):
        tables = get_schema_table_names(db_session, schema="raw")
        assert len(tables) == EXPECTED_TABLE_COUNT

        raw_counts = get_schema_row_counts(db_session, schema="raw")
        public_counts = get_schema_row_counts(db_session, schema="public")
        assert raw_counts == public_counts
        assert sum(raw_counts.values()) > 0

        populated, empty = partition_empty_tables(db_session, schema="raw")
        assert len(populated) + len(empty) == EXPECTED_TABLE_COUNT
        assert all(raw_counts[table] == 0 for table in empty)
        assert all(raw_counts[table] > 0 for table in populated)

        summary = fetch_invoice_summary_counts(db_session, schema="raw")
        assert summary["schema"] == "raw"
        assert summary["total_invoices"] == raw_counts["invoices"]
        assert summary["min_created_at"] is not None
        assert summary["max_created_at"] is not None

        # Verify ORM query executed against immutable `raw` schema via schema_translate_map
        raw_inv = db_session.scalar(
            select(Invoice).limit(1),
            execution_options=schema_execution_options("raw"),
        )
        assert raw_inv is not None

    def test_app_role_reads_raw_and_public_through_orm(self, db_engine: Engine, db_app_session: Session):
        """The non-superuser app role can read raw/public via isolated schema_session."""
        raw_counts = get_schema_row_counts(db_app_session, schema="raw")
        public_counts = get_schema_row_counts(db_app_session, schema="public")
        assert raw_counts == public_counts
        assert raw_counts["invoices"] > 0

        with schema_session(schema="raw") as raw_session:
            raw_inv = raw_session.scalar(select(Invoice).limit(1))
            assert raw_inv is not None
            assert isinstance(raw_inv.payment_status, PaymentStatus)
            assert raw_inv.customer is not None

        # Dedicated schema_session must not collide with cached objects in another session
        with schema_session(db_engine, schema="public") as pub_session, schema_session(
            db_engine, schema="raw"
        ) as isolated_raw_session:
            pub_inv = pub_session.scalar(select(Invoice).order_by(Invoice.id).limit(1))
            raw_inv = isolated_raw_session.scalar(select(Invoice).order_by(Invoice.id).limit(1))
            assert pub_inv is not None and raw_inv is not None
            assert pub_inv is not raw_inv

    def test_repr_safe_when_detached_and_expired(self, db_session: Session):
        """Expired detached ORM objects render `<unloaded>` instead of raising DetachedInstanceError."""
        inv = db_session.scalar(select(Invoice).limit(1))
        assert inv is not None
        db_session.expire(inv)
        db_session.expunge(inv)
        rendered = repr(inv)
        assert rendered.startswith("<Invoice(")
        assert "<unloaded>" in rendered
