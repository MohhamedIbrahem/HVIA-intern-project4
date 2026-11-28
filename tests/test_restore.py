# tests/test_restore.py
"""
Tests for etl/restore.py — SQL dump restoration and immutable raw schema creation.
Integration tests that require a running PostgreSQL Docker container.
"""

from __future__ import annotations

import subprocess
import uuid

import pytest

from config.settings import PROJECT_ROOT, get_settings

# Force reload settings from real .env (not test overrides from conftest)
get_settings.cache_clear()

from etl.restore import (
    EXPECTED_ENUM_TYPES,
    EXPECTED_TABLE_COUNT,
    RAW_OWNER_ROLE,
    READONLY_ROLE,
    _parse_args,
    _psql,
    copy_dump_to_container,
    create_raw_schema,
    ensure_raw_protection,
    execute_restore,
    rebuild_raw_schema,
    verify_restore,
)


def _pg_is_healthy() -> bool:
    try:
        result = subprocess.run(
            ["docker", "inspect", "--format", "{{.State.Health.Status}}", "hvia_postgres"],
            check=False, capture_output=True, text=True, timeout=5,
        )
        return result.stdout.strip() == "healthy"
    except Exception:  # noqa: BLE001
        return False


pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not _pg_is_healthy(),
        reason="PostgreSQL container 'hvia_postgres' is not running/healthy",
    ),
]


class TestRestoreVerification:
    """Tests that verify the restored database state in amira_training_lab."""

    def test_public_table_count(self):
        """Public schema should contain exactly 42 base tables."""
        count = int(_psql(
            "SELECT COUNT(*) FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_type = 'BASE TABLE';"
        ))
        assert count == EXPECTED_TABLE_COUNT, (
            f"Expected {EXPECTED_TABLE_COUNT} public tables, found {count}"
        )

    def test_raw_schema_exists(self):
        """The 'raw' schema should exist."""
        result = _psql(
            "SELECT schema_name FROM information_schema.schemata "
            "WHERE schema_name = 'raw';"
        )
        assert result == "raw", "Schema 'raw' does not exist"

    def test_raw_table_count(self):
        """Raw schema should contain the same number of tables as public."""
        raw_count = int(_psql(
            "SELECT COUNT(*) FROM information_schema.tables "
            "WHERE table_schema = 'raw' AND table_type = 'BASE TABLE';"
        ))
        assert raw_count == EXPECTED_TABLE_COUNT, (
            f"Expected {EXPECTED_TABLE_COUNT} raw tables, found {raw_count}"
        )

    def test_raw_tables_match_public(self):
        """Raw schema table names should exactly match public schema."""
        summary = verify_restore()
        assert summary["tables_match"], (
            f"Only public: {summary['public_tables'] - summary['raw_tables']}, "
            f"Only raw: {summary['raw_tables'] - summary['public_tables']}"
        )

    def test_enum_types_exist(self):
        """All 5 expected ENUM types should exist."""
        enums_csv = _psql(
            "SELECT string_agg(typname, ',') FROM pg_type WHERE typtype = 'e';"
        )
        found = {e.strip() for e in enums_csv.split(",") if e.strip()}
        assert found == EXPECTED_ENUM_TYPES, (
            f"ENUM mismatch. Expected: {EXPECTED_ENUM_TYPES}, Found: {found}"
        )

    def test_raw_row_counts_match_public(self):
        """Row counts in all 42 raw tables match public tables (single SQL query)."""
        summary = verify_restore()
        assert summary["row_counts_match"], f"Row count mismatches: {summary['row_mismatches']}"

    def test_verify_restore_summary(self):
        """verify_restore() returns a complete summary dict with full parity."""
        summary = verify_restore()
        assert summary["public_table_count"] == EXPECTED_TABLE_COUNT
        assert summary["raw_table_count"] == EXPECTED_TABLE_COUNT
        assert summary["tables_match"] is True
        assert summary["enum_match"] is True
        assert summary["row_counts_match"] is True
        assert summary["metadata_match"] is True
        assert summary["fk_definitions_match"] is True
        assert summary["default_definitions_match"] is True
        assert summary["security_match"] is True
        assert summary["enum_types"] == EXPECTED_ENUM_TYPES
        assert summary["raw_row_trigger_count"] == EXPECTED_TABLE_COUNT
        assert summary["raw_statement_trigger_count"] == EXPECTED_TABLE_COUNT
        assert summary["raw_row_triggers_always"] == EXPECTED_TABLE_COUNT
        assert summary["raw_statement_triggers_always"] == EXPECTED_TABLE_COUNT

    def test_restore_guard_prevents_double_restore_on_disposable_db(self):
        """
        Re-running restore on a populated database triggers $student_restore_guard$
        and fails safely — executed against a disposable test database, never
        against the live training database.
        """
        dump_path = PROJECT_ROOT / "amira_training_original_invoices_fixed.sql"
        if not dump_path.exists():
            pytest.skip("SQL dump file not found")

        disposable_db = f"amira_test_guard_{uuid.uuid4().hex[:8]}"
        copy_dump_to_container(dump_path)

        try:
            _psql(f'CREATE DATABASE "{disposable_db}";', db="postgres")
            # First restore into empty disposable DB must succeed
            execute_restore(db=disposable_db)
            # Second restore into now-populated disposable DB must trigger guard
            with pytest.raises(RuntimeError, match="[Rr]estore guard|already contains"):
                execute_restore(db=disposable_db)

            # Cold raw creation + confirmed rebuild + full verification on disposable DB
            create_raw_schema(db=disposable_db)
            cold_summary = verify_restore(db=disposable_db)
            assert cold_summary["tables_match"] is True
            assert cold_summary["metadata_match"] is True
            assert cold_summary["security_match"] is True

            rebuild_raw_schema(confirm=True, db=disposable_db)
            rebuilt_summary = verify_restore(db=disposable_db)
            assert rebuilt_summary["tables_match"] is True
            assert rebuilt_summary["row_counts_match"] is True
            assert rebuilt_summary["metadata_match"] is True
            assert rebuilt_summary["security_match"] is True
        finally:
            _psql(
                f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                f"WHERE datname = '{disposable_db}' AND pid <> pg_backend_pid();",
                db="postgres",
            )
            _psql(f'DROP DATABASE IF EXISTS "{disposable_db}";', db="postgres")


class TestRawSchemaConstraintParityAndImmutability:
    """Tests that raw preserves PKs, FKs, NOT NULL, indexes, defaults, and blocks writes."""

    def test_primary_key_parity(self):
        """Raw schema should have identical PK count to public."""
        summary = verify_restore()
        assert summary["raw_pk_count"] == summary["public_pk_count"]
        assert summary["public_pk_count"] == EXPECTED_TABLE_COUNT

    def test_foreign_key_parity(self):
        """Raw schema should preserve every public FK."""
        summary = verify_restore()
        assert summary["raw_fk_count"] == summary["public_fk_count"]
        assert summary["public_fk_count"] > 0

    def test_not_null_parity(self):
        """Raw schema should have identical NOT NULL column count to public."""
        summary = verify_restore()
        assert summary["raw_not_null_count"] == summary["public_not_null_count"]
        assert summary["public_not_null_count"] > 0

    def test_index_parity(self):
        """Raw schema should have identical index count to public."""
        summary = verify_restore()
        assert summary["raw_index_count"] == summary["public_index_count"]
        assert summary["public_index_count"] > 0

    def test_default_parity(self):
        """Raw schema should preserve all column defaults."""
        summary = verify_restore()
        assert summary["raw_default_count"] == summary["public_default_count"]
        assert summary["public_default_count"] > 0

    def test_unique_constraint_parity(self):
        """Raw schema should preserve every UNIQUE constraint."""
        summary = verify_restore()
        assert summary["raw_unique_count"] == summary["public_unique_count"]

    def test_check_constraint_parity(self):
        """Raw schema should preserve every CHECK constraint."""
        summary = verify_restore()
        assert summary["raw_check_count"] == summary["public_check_count"]
        assert summary["public_check_count"] > 0

    def test_sequence_parity(self):
        """Raw schema should own self-contained copies of public serial sequences."""
        summary = verify_restore()
        assert summary["raw_sequence_count"] == summary["public_sequence_count"]
        assert summary["raw_sequence_count"] > 0
        assert summary["raw_sequence_owner_count"] == summary["raw_sequence_count"]

        pub_seq = int(_psql("SELECT last_value FROM public.invoices_id_seq;"))
        raw_seq = int(_psql("SELECT last_value FROM raw.invoices_id_seq;"))
        assert raw_seq == pub_seq

    def test_cli_flags_parse_cleanly(self):
        """CLI parser supports --ensure-raw, --verify-only, and --rebuild-raw."""
        args_ensure = _parse_args(["--ensure-raw"])
        assert args_ensure.ensure_raw is True
        assert args_ensure.verify_only is False
        assert args_ensure.rebuild_raw is False

        args_verify = _parse_args(["--verify-only"])
        assert args_verify.verify_only is True

        with pytest.raises(SystemExit):
            _parse_args(["--ensure-raw", "--verify-only"])

    def test_immutability_blocks_direct_writes(self):
        """INSERT, UPDATE, DELETE, and TRUNCATE against raw tables must all fail cleanly."""
        from etl.restore import _compose_cmd

        settings = get_settings()
        test_statements = [
            "INSERT INTO raw.branches SELECT * FROM raw.branches LIMIT 1;",
            "UPDATE raw.branches SET id = id;",
            "DELETE FROM raw.branches WHERE FALSE;",
            "TRUNCATE TABLE raw.audit_logs;",
        ]
        for stmt in test_statements:
            # Wrap probe in BEGIN; ... ROLLBACK; so even broken immutability never persists
            tx_sql = f"BEGIN;\n{stmt}\nROLLBACK;\n"
            res = subprocess.run(
                [
                    "docker",
                    *_compose_cmd(
                        "exec", "-T", "postgres",
                        "psql", "-U", settings.postgres_user, "-d", settings.postgres_db,
                        "-v", "ON_ERROR_STOP=1",
                    ),
                ],
                check=False,
                input=tx_sql,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            assert res.returncode != 0, f"Write succeeded unexpectedly (rolled back): {stmt}"
            assert "immutable" in (res.stderr or "").lower(), (
                f"Expected immutability error for {stmt}, got: {res.stderr}"
            )

    def test_create_raw_schema_is_non_destructive_on_rerun(self):
        """Re-running create_raw_schema() preserves existing raw tables without dropping them."""
        before_oids = _psql(
            "SELECT string_agg(c.relname || ':' || c.oid::text, ',' ORDER BY c.relname) "
            "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'raw' AND c.relkind = 'r';"
        )
        create_raw_schema()
        after_oids = _psql(
            "SELECT string_agg(c.relname || ':' || c.oid::text, ',' ORDER BY c.relname) "
            "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'raw' AND c.relkind = 'r';"
        )
        assert before_oids == after_oids, "create_raw_schema() recreated existing raw tables!"

    def test_rebuild_raw_requires_confirmation(self):
        """rebuild_raw_schema() must reject calls without confirm=True."""
        with pytest.raises(ValueError, match="confirm=True"):
            rebuild_raw_schema(confirm=False)


class TestRawSecurityPosture:
    """Verify the raw_owner / hvia_app / amira_readonly security model."""

    def test_security_summary_matches(self):
        """verify_restore() reports the full required security posture."""
        summary = verify_restore()
        assert summary["security_match"] is True
        assert summary["raw_schema_owner"] == RAW_OWNER_ROLE
        assert summary["raw_table_owners"] == RAW_OWNER_ROLE
        assert summary["raw_table_owner_count"] == summary["raw_table_count"]
        assert summary["raw_sequence_owner_count"] == summary["raw_sequence_count"]
        assert summary["raw_function_owner"] == RAW_OWNER_ROLE
        assert summary["raw_owner_superuser"] == "false"
        assert summary["raw_owner_login"] == "false"
        assert summary["app_role_superuser"] == "false"
        assert summary["app_role_login"] == "true"
        assert summary["app_group_member"] == "true"
        assert summary["app_raw_owner_member"] == "false"
        assert summary["app_raw_usage"] == "true"
        assert summary["app_raw_create"] == "false"
        assert summary["app_raw_select"] == "true"
        assert summary["app_raw_insert"] == "false"
        assert summary["app_raw_update"] == "false"
        assert summary["app_raw_delete"] == "false"
        assert summary["app_raw_truncate"] == "false"
        assert summary["app_public_select"] == "true"

    def test_trigger_counts_are_one_row_and_one_statement_per_table(self):
        """Every raw table has both row- and statement-level triggers, ENABLE ALWAYS."""
        summary = verify_restore()
        expected = summary["raw_table_count"]
        assert summary["raw_row_trigger_count"] == expected
        assert summary["raw_statement_trigger_count"] == expected
        assert summary["raw_row_triggers_always"] == expected
        assert summary["raw_statement_triggers_always"] == expected

    def test_app_role_reads_raw_via_set_role(self):
        """hvia_app can SELECT from raw through the amira_readonly group."""
        settings = get_settings()
        output = _psql(
            f"SET ROLE {settings.postgres_app_user}; "
            "SELECT COUNT(*) FROM raw.invoices;"
        )
        count = int(output.splitlines()[-1])
        assert count > 0

    @pytest.mark.parametrize(
        "statement",
        [
            "INSERT INTO raw.branches SELECT * FROM raw.branches LIMIT 1",
            "UPDATE raw.branches SET id = id",
            "DELETE FROM raw.branches WHERE FALSE",
            "TRUNCATE TABLE raw.audit_logs",
        ],
    )
    def test_app_role_cannot_mutate_raw(self, statement: str):
        """DML on raw is denied for hvia_app."""
        settings = get_settings()
        with pytest.raises(RuntimeError, match="permission denied|immutable"):
            _psql(f"SET ROLE {settings.postgres_app_user}; {statement}")

    @pytest.mark.parametrize(
        "statement",
        [
            "CREATE TABLE raw._test_app_forbidden (id int)",
            "DROP TABLE raw.branches",
            "ALTER TABLE raw.branches DISABLE TRIGGER ALL",
            "ALTER SCHEMA raw OWNER TO hvia_app",
        ],
    )
    def test_app_role_cannot_change_raw_definition(self, statement: str):
        """DDL on raw is denied for hvia_app."""
        settings = get_settings()
        with pytest.raises(RuntimeError, match="permission denied|must be owner"):
            _psql(f"SET ROLE {settings.postgres_app_user}; {statement}")

    def test_readonly_group_is_nologin_and_not_superuser(self):
        """amira_readonly is a pure privilege group, not a login."""
        row = _psql(
            "SELECT rolcanlogin::text || '|' || rolsuper::text "
            f"FROM pg_roles WHERE rolname = '{READONLY_ROLE}';"
        )
        assert row == "false|false"

    def test_ensure_raw_protection_is_idempotent(self):
        """Re-applying the security model preserves tables, rows, and parity."""
        before = verify_restore()
        ensure_raw_protection()
        after = verify_restore()
        assert after["security_match"] is True
        assert after["metadata_match"] is True
        assert after["row_counts_match"] is True
        assert after["raw_table_count"] == before["raw_table_count"]
        assert after["raw_sequence_count"] == before["raw_sequence_count"]
