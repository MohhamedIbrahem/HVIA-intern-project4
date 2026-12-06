# etl/restore.py
"""
Restore the SQL dump into PostgreSQL and create an immutable `raw` schema.

This module:
1. Copies the SQL dump into the Docker PostgreSQL container.
2. Executes the dump with ON_ERROR_STOP=1.
3. Creates a `raw` schema and snapshots all public tables with full metadata
   (PKs, FKs, NOT NULL, defaults, indexes, CHECK/UNIQUE constraints, comments)
   plus self-contained serial sequences.
4. Enforces immutability by transferring `raw` ownership to a NOLOGIN
   `raw_owner`, granting read-only access to `hvia_app` through the
   `amira_readonly` group, revoking DDL/DML, and installing PostgreSQL triggers
   that block INSERT/UPDATE/DELETE/TRUNCATE on `raw`.

The dump's built-in $student_restore_guard$ prevents restoration into
a database that already contains application tables.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

from sqlalchemy.engine import make_url

from config.logging_config import get_logger, log_execution, setup_logging
from config.settings import PROJECT_ROOT, get_settings

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
DEFAULT_DUMP_FILENAME = "amira_training_original_invoices_fixed.sql"
COMPOSE_FILE = PROJECT_ROOT / "docker-compose.yml"
CONTAINER_NAME = "hvia_postgres"
CONTAINER_DUMP_PATH = "/tmp/restore_dump.sql"
READONLY_ROLE = "amira_readonly"
RAW_OWNER_ROLE = "raw_owner"

EXPECTED_TABLE_COUNT = 42
EXPECTED_ENUM_TYPES = {
    "approvalstatus",
    "orderstatus",
    "paymentstatus",
    "role",
    "shippingstatus",
}

_IDENT_RE = re.compile(r"^[a-z_][a-z0-9_]*$")


def _validate_identifier(name: str) -> str:
    """Validate that a schema/table/role identifier is safe for DDL interpolation."""
    if not _IDENT_RE.fullmatch(name):
        raise ValueError(f"Unsafe SQL identifier: {name!r}")
    return name


def _sql_literal(value: str) -> str:
    """Quote a string literal for PostgreSQL SQL."""
    return "'" + value.replace("'", "''") + "'"


def _compose_cmd(*args: str) -> list[str]:
    """Build a docker compose command pinned to the repository compose file."""
    return ["compose", "-f", str(COMPOSE_FILE), *args]


def _run_docker_cmd(
    args: list[str],
    *,
    check: bool = True,
    capture: bool = True,
) -> subprocess.CompletedProcess:
    """Run a docker command and return the result."""
    cmd = ["docker", *args]
    logger.debug("Running: %s", " ".join(cmd))
    result = subprocess.run(
        cmd,
        check=False,
        capture_output=capture,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    if check and result.returncode != 0:
        stderr = result.stderr.strip() if result.stderr else ""
        raise RuntimeError(
            f"Docker command failed (exit {result.returncode}): {' '.join(cmd)}\n{stderr}"
        )
    return result


def _direct_psql_enabled() -> bool:
    """Return True when running inside the Docker app container without a Docker daemon."""
    return os.environ.get("HVIA_IN_DOCKER", "").strip().lower() in {"1", "true", "yes"}


def _psql_env(password: str) -> dict[str, str]:
    env = os.environ.copy()
    env["PGPASSWORD"] = password
    return env


def _resolve_admin_conn_params(settings, *, db_override: str | None = None) -> tuple[str, int, str, str, str]:
    """Return `(host, port, user, database, password)` supporting both POSTGRES_PASSWORD and DATABASE_URL-only configs."""
    if settings.postgres_password is not None:
        pwd = settings.postgres_password.get_secret_value()
        if pwd:
            return (
                settings.postgres_host,
                int(settings.postgres_port),
                settings.postgres_user,
                db_override or settings.postgres_db,
                pwd,
            )
    if settings.database_url:
        parsed = make_url(settings.database_url)
        if parsed.password:
            return (
                parsed.host or settings.postgres_host,
                int(parsed.port or settings.postgres_port),
                parsed.username or settings.postgres_user,
                db_override or parsed.database or settings.postgres_db,
                parsed.password,
            )
    raise RuntimeError(
        "Admin PostgreSQL password is not configured in POSTGRES_PASSWORD or DATABASE_URL."
    )


def _psql(sql: str, *, db: str | None = None) -> str:
    """Execute SQL via psql inside the Postgres container or directly over TCP in Docker."""
    settings = get_settings()
    target_db = db or settings.postgres_db
    if _direct_psql_enabled():
        host, port, user, resolved_db, password = _resolve_admin_conn_params(
            settings, db_override=db
        )
        cmd = [
            "psql",
            "-h", host,
            "-p", str(port),
            "-U", user,
            "-d", resolved_db,
            "-t", "-A", "-v", "ON_ERROR_STOP=1", "-c", sql,
        ]
        result = subprocess.run(
            cmd,
            env=_psql_env(password),
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
        )
        if result.returncode != 0:
            raise RuntimeError(f"Direct psql failed:\n{result.stderr.strip()}")
        return result.stdout.strip()
    result = _run_docker_cmd(
        _compose_cmd(
            "exec", "-T", "postgres",
            "psql", "-U", settings.postgres_user, "-d", target_db,
            "-t", "-A", "-v", "ON_ERROR_STOP=1", "-c", sql,
        )
    )
    return result.stdout.strip()


def _psql_stdin(sql: str, *, db: str | None = None) -> str:
    """Execute multi-statement SQL via psql stdin inside Docker or directly over TCP."""
    settings = get_settings()
    target_db = db or settings.postgres_db
    if _direct_psql_enabled():
        host, port, user, resolved_db, password = _resolve_admin_conn_params(
            settings, db_override=db
        )
        cmd = [
            "psql",
            "-h", host,
            "-p", str(port),
            "-U", user,
            "-d", resolved_db,
            "-t", "-A", "-v", "ON_ERROR_STOP=1",
        ]
        result = subprocess.run(
            cmd,
            env=_psql_env(password),
            check=False,
            input=sql,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
        )
        if result.returncode != 0:
            raise RuntimeError(f"Direct psql stdin execution failed:\n{result.stderr.strip()}")
        return result.stdout.strip()
    cmd = [
        "docker",
        *_compose_cmd(
            "exec", "-T", "postgres",
            "psql", "-U", settings.postgres_user, "-d", target_db,
            "-t", "-A", "-v", "ON_ERROR_STOP=1",
        ),
    ]
    result = subprocess.run(
        cmd,
        check=False,
        input=sql,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    if result.returncode != 0:
        stderr = result.stderr.strip() if result.stderr else ""
        raise RuntimeError(f"psql stdin execution failed:\n{stderr}")
    return result.stdout.strip()


# ---------------------------------------------------------------------------
# Step 1: Copy dump into container
# ---------------------------------------------------------------------------
@log_execution("restore.copy")
def copy_dump_to_container(dump_path: Path | None = None) -> Path:
    """Copy the SQL dump file into the PostgreSQL container (or resolve path in Docker)."""
    dump = dump_path or (PROJECT_ROOT / DEFAULT_DUMP_FILENAME)
    if not dump.exists():
        raise FileNotFoundError(f"SQL dump not found: {dump}")

    if _direct_psql_enabled():
        return dump

    logger.info(
        "Copying SQL dump to container: %s -> %s:%s",
        dump.name, CONTAINER_NAME, CONTAINER_DUMP_PATH,
    )
    _run_docker_cmd(["cp", str(dump), f"{CONTAINER_NAME}:{CONTAINER_DUMP_PATH}"])
    return dump


# ---------------------------------------------------------------------------
# Step 2: Restore the dump
# ---------------------------------------------------------------------------
@log_execution("restore.execute")
def execute_restore(*, db: str | None = None, dump_path: Path | None = None) -> None:
    """
    Execute the SQL dump into the container.
    The dump's $student_restore_guard$ raises an error if the target
    database already contains application tables.
    """
    settings = get_settings()
    target_db = db or settings.postgres_db

    logger.info("Restoring dump into database: %s", target_db)
    if _direct_psql_enabled():
        resolved = dump_path or Path(CONTAINER_DUMP_PATH)
        host, port, user, resolved_db, password = _resolve_admin_conn_params(
            settings, db_override=db
        )
        result = subprocess.run(
            [
                "psql",
                "-h", host,
                "-p", str(port),
                "-U", user,
                "-d", resolved_db,
                "-v", "ON_ERROR_STOP=1",
                "-f", str(resolved),
            ],
            env=_psql_env(password),
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=180,
        )
    else:
        result = _run_docker_cmd(
            _compose_cmd(
                "exec", "-T", "postgres",
                "psql", "-U", settings.postgres_user, "-d", target_db,
                "-v", "ON_ERROR_STOP=1",
                "-f", CONTAINER_DUMP_PATH,
            ),
            check=False,
        )

    if result.returncode != 0:
        stderr = result.stderr.strip() if result.stderr else ""
        if "Target contains application tables" in stderr:
            raise RuntimeError(
                "Restore guard triggered: database already contains tables. "
                "Use a new, empty database."
            )
        raise RuntimeError(f"SQL restore failed (exit {result.returncode}):\n{stderr}")

    logger.info("SQL dump restored successfully into '%s'", target_db)


# ---------------------------------------------------------------------------
# Step 3: Create raw schema (immutable snapshot)
# ---------------------------------------------------------------------------
def _raw_fk_sql() -> str:
    """SQL block replicating/repairing `public` FKs onto `raw` tables."""
    return """
    DO $$
    DECLARE
        r RECORD;
        expected_fk_def TEXT;
        existing_fk_def TEXT;
        added_cnt INT := 0;
        repaired_cnt INT := 0;
    BEGIN
        PERFORM set_config('search_path', 'public', true);
        FOR r IN
            SELECT
                c.oid AS con_oid,
                c.conname AS con_name,
                cls.relname AS tbl_name,
                pg_get_constraintdef(c.oid, true) AS con_def
            FROM pg_constraint c
            JOIN pg_class cls ON cls.oid = c.conrelid
            JOIN pg_namespace n ON n.oid = c.connamespace
            WHERE n.nspname = 'public'
              AND c.contype = 'f'
            ORDER BY cls.relname, c.conname
        LOOP
            -- Rewrite REFERENCES table(...) or REFERENCES public.table(...) -> REFERENCES raw.table(...)
            expected_fk_def := regexp_replace(
                r.con_def,
                'REFERENCES (?:public\\.)?([a-zA-Z0-9_"]+)',
                'REFERENCES raw.\\1',
                'g'
            );

            SELECT pg_get_constraintdef(rc.oid, true)
            INTO existing_fk_def
            FROM pg_constraint rc
            JOIN pg_class rcls ON rcls.oid = rc.conrelid
            JOIN pg_namespace rn ON rn.oid = rc.connamespace
            WHERE rn.nspname = 'raw'
              AND rcls.relname = r.tbl_name
              AND rc.conname = r.con_name
              AND rc.contype = 'f';

            IF NOT FOUND THEN
                EXECUTE format(
                    'ALTER TABLE raw.%I ADD CONSTRAINT %I %s;',
                    r.tbl_name,
                    r.con_name,
                    expected_fk_def
                );
                added_cnt := added_cnt + 1;
            ELSIF existing_fk_def IS DISTINCT FROM expected_fk_def THEN
                EXECUTE format(
                    'ALTER TABLE raw.%I DROP CONSTRAINT %I;',
                    r.tbl_name,
                    r.con_name
                );
                EXECUTE format(
                    'ALTER TABLE raw.%I ADD CONSTRAINT %I %s;',
                    r.tbl_name,
                    r.con_name,
                    expected_fk_def
                );
                repaired_cnt := repaired_cnt + 1;
            END IF;
        END LOOP;
        RAISE NOTICE 'Raw FKs: added %, repaired %', added_cnt, repaired_cnt;
    END $$;
    """


def _copy_raw_foreign_keys(*, db: str | None = None) -> int:
    """
    Replicate and verify all FOREIGN KEY constraints from `public` onto `raw` tables
    pointing to `raw.<ref_table>` (LIKE ... INCLUDING ALL omits FKs).
    Returns count of FK constraints in `raw`.
    """
    _psql_stdin(_raw_fk_sql(), db=db)
    raw_fk_count = int(
        _psql(
            "SELECT COUNT(*) FROM information_schema.table_constraints "
            "WHERE constraint_schema = 'raw' AND constraint_type = 'FOREIGN KEY';",
            db=db,
        )
    )
    logger.info("Raw schema foreign keys verified: %d", raw_fk_count)
    return raw_fk_count


def _raw_sequence_sql() -> str:
    """SQL block recreating self-contained `raw` serial sequences with synced state."""
    return """
    DO $$
    DECLARE
        r RECORD;
        seq_params RECORD;
        seq_name TEXT;
        seq_last_val BIGINT;
        seq_is_called BOOLEAN;
        created_cnt INT := 0;
    BEGIN
        FOR r IN
            SELECT
                c.relname AS table_name,
                a.attname AS column_name,
                pg_get_serial_sequence(format('public.%I', c.relname), a.attname) AS qualified_seq
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
            WHERE n.nspname = 'public'
              AND c.relkind = 'r'
              AND pg_get_serial_sequence(format('public.%I', c.relname), a.attname) IS NOT NULL
            ORDER BY c.relname, a.attnum
        LOOP
            seq_name := split_part(r.qualified_seq, '.', 2);

            IF NOT EXISTS (
                SELECT 1
                FROM pg_class sc
                JOIN pg_namespace sn ON sn.oid = sc.relnamespace
                WHERE sn.nspname = 'raw'
                  AND sc.relname = seq_name
                  AND sc.relkind = 'S'
            ) THEN
                SELECT seqincrement, seqmin, seqmax, seqstart, seqcache, seqcycle
                INTO seq_params
                FROM pg_sequence
                WHERE seqrelid = r.qualified_seq::regclass;

                EXECUTE format(
                    'CREATE SEQUENCE raw.%I INCREMENT BY %s MINVALUE %s MAXVALUE %s '
                    'START WITH %s CACHE %s %s;',
                    seq_name,
                    seq_params.seqincrement,
                    seq_params.seqmin,
                    seq_params.seqmax,
                    seq_params.seqstart,
                    seq_params.seqcache,
                    CASE WHEN seq_params.seqcycle THEN 'CYCLE' ELSE 'NO CYCLE' END
                );
                created_cnt := created_cnt + 1;
            END IF;

            EXECUTE format('SELECT last_value, is_called FROM public.%I', seq_name)
                INTO seq_last_val, seq_is_called;
            PERFORM setval(format('raw.%I', seq_name), seq_last_val, seq_is_called);

            EXECUTE format(
                'ALTER TABLE raw.%I ALTER COLUMN %I SET DEFAULT nextval(%L::regclass);',
                r.table_name,
                r.column_name,
                'raw.' || seq_name
            );
            EXECUTE format(
                'ALTER SEQUENCE raw.%I OWNED BY raw.%I.%I;',
                seq_name,
                r.table_name,
                r.column_name
            );
        END LOOP;
        RAISE NOTICE 'Created % raw sequences', created_cnt;
    END $$;
    """


def _copy_raw_sequences(*, db: str | None = None) -> int:
    """
    Recreate serial sequences inside `raw` and repoint raw column defaults at
    them, so `raw` does not depend on mutable `public` sequences.
    Returns the number of raw sequences after the operation.
    """
    _psql_stdin(_raw_sequence_sql(), db=db)
    raw_seq_count = int(
        _psql(
            "SELECT COUNT(*) FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'raw' AND c.relkind = 'S';",
            db=db,
        )
    )
    logger.info("Raw schema sequences verified: %d", raw_seq_count)
    return raw_seq_count


def _resolved_role_settings() -> tuple[str, str, str, str]:
    """Validate role identifiers and return `(app_user, raw_owner, ro_role, app_pwd_literal)`."""
    settings = get_settings()
    app_user = _validate_identifier(settings.postgres_app_user)
    raw_owner = _validate_identifier(RAW_OWNER_ROLE)
    ro_role = _validate_identifier(READONLY_ROLE)
    if len({app_user, raw_owner, ro_role}) != 3:
        raise ValueError("The app, raw-owner, and read-only roles must be distinct.")

    app_password = (
        settings.postgres_app_password.get_secret_value()
        if settings.postgres_app_password
        else ""
    )
    if not app_password:
        raise RuntimeError(
            "POSTGRES_APP_PASSWORD is required to create the application role. "
            "Set it in .env before running the restore."
        )
    return app_user, raw_owner, ro_role, _sql_literal(app_password)


def _raw_immutability_sql(
    app_user: str,
    raw_owner: str,
    ro_role: str,
    app_password_literal: str,
) -> str:
    """Return full SQL enforcing role split, ownership transfer, grants, and ENABLE ALWAYS triggers."""
    return f"""
    DO $$
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{raw_owner}') THEN
            CREATE ROLE {raw_owner} NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE;
        END IF;
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{ro_role}') THEN
            CREATE ROLE {ro_role} NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE;
        END IF;
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{app_user}') THEN
            CREATE ROLE {app_user} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE;
        END IF;
    END $$;

    ALTER ROLE {raw_owner} NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE;
    ALTER ROLE {ro_role} NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE;
    ALTER ROLE {app_user} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE INHERIT
        PASSWORD {app_password_literal};

    GRANT {ro_role} TO {app_user};

    ALTER SCHEMA raw OWNER TO {raw_owner};

    DO $$
    DECLARE
        obj RECORD;
    BEGIN
        FOR obj IN
            SELECT c.relname, c.relkind
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'raw'
              AND c.relkind IN ('r', 'p', 'S', 'v', 'm', 'f')
            ORDER BY c.relname
        LOOP
            IF obj.relkind = 'S' THEN
                EXECUTE format('ALTER SEQUENCE raw.%I OWNER TO %I;', obj.relname, '{raw_owner}');
            ELSIF obj.relkind = 'v' THEN
                EXECUTE format('ALTER VIEW raw.%I OWNER TO %I;', obj.relname, '{raw_owner}');
            ELSIF obj.relkind = 'm' THEN
                EXECUTE format(
                    'ALTER MATERIALIZED VIEW raw.%I OWNER TO %I;', obj.relname, '{raw_owner}'
                );
            ELSIF obj.relkind = 'f' THEN
                EXECUTE format(
                    'ALTER FOREIGN TABLE raw.%I OWNER TO %I;', obj.relname, '{raw_owner}'
                );
            ELSE
                EXECUTE format('ALTER TABLE raw.%I OWNER TO %I;', obj.relname, '{raw_owner}');
            END IF;
        END LOOP;
    END $$;

    REVOKE ALL ON SCHEMA raw FROM PUBLIC;
    REVOKE ALL ON SCHEMA raw FROM {app_user};
    REVOKE ALL ON SCHEMA raw FROM {ro_role};
    GRANT USAGE ON SCHEMA raw TO {ro_role};

    REVOKE ALL ON ALL TABLES IN SCHEMA raw FROM PUBLIC;
    REVOKE ALL ON ALL TABLES IN SCHEMA raw FROM {app_user};
    REVOKE ALL ON ALL TABLES IN SCHEMA raw FROM {ro_role};
    GRANT SELECT ON ALL TABLES IN SCHEMA raw TO {ro_role};

    REVOKE ALL ON ALL SEQUENCES IN SCHEMA raw FROM PUBLIC;
    REVOKE ALL ON ALL SEQUENCES IN SCHEMA raw FROM {app_user};
    REVOKE ALL ON ALL SEQUENCES IN SCHEMA raw FROM {ro_role};

    REVOKE CREATE ON SCHEMA public FROM PUBLIC;
    REVOKE CREATE ON SCHEMA public FROM {app_user};
    REVOKE CREATE ON SCHEMA public FROM {ro_role};
    REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON ALL TABLES IN SCHEMA public
        FROM {app_user};
    REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON ALL TABLES IN SCHEMA public
        FROM {ro_role};
    REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {app_user};
    REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {ro_role};
    GRANT USAGE ON SCHEMA public TO {ro_role};
    GRANT SELECT ON ALL TABLES IN SCHEMA public TO {ro_role};

    ALTER DEFAULT PRIVILEGES IN SCHEMA raw GRANT SELECT ON TABLES TO {ro_role};
    ALTER DEFAULT PRIVILEGES IN SCHEMA raw
        REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLES FROM PUBLIC;
    ALTER DEFAULT PRIVILEGES IN SCHEMA raw
        REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLES FROM {app_user};
    ALTER DEFAULT PRIVILEGES IN SCHEMA raw
        REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLES FROM {ro_role};
    ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO {ro_role};

    CREATE OR REPLACE FUNCTION raw.prevent_raw_mutation()
    RETURNS trigger
    LANGUAGE plpgsql
    AS $fn$
    BEGIN
        RAISE EXCEPTION 'raw schema is immutable: % on %.% is forbidden',
            TG_OP, TG_TABLE_SCHEMA, TG_TABLE_NAME
            USING ERRCODE = 'insufficient_privilege';
    END;
    $fn$;

    ALTER FUNCTION raw.prevent_raw_mutation() OWNER TO {raw_owner};

    DO $$
    DECLARE
        tbl TEXT;
    BEGIN
        FOR tbl IN
            SELECT tablename FROM pg_tables
            WHERE schemaname = 'raw'
            ORDER BY tablename
        LOOP
            IF NOT EXISTS (
                SELECT 1
                FROM pg_trigger t
                JOIN pg_class c ON c.oid = t.tgrelid
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'raw'
                  AND c.relname = tbl
                  AND t.tgname = 'trg_raw_immutable_row'
            ) THEN
                EXECUTE format(
                    'CREATE TRIGGER trg_raw_immutable_row '
                    'BEFORE INSERT OR UPDATE OR DELETE ON raw.%I '
                    'FOR EACH ROW EXECUTE FUNCTION raw.prevent_raw_mutation();',
                    tbl
                );
            END IF;
            EXECUTE format(
                'ALTER TABLE raw.%I ENABLE ALWAYS TRIGGER trg_raw_immutable_row;',
                tbl
            );

            IF NOT EXISTS (
                SELECT 1
                FROM pg_trigger t
                JOIN pg_class c ON c.oid = t.tgrelid
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'raw'
                  AND c.relname = tbl
                  AND t.tgname = 'trg_raw_immutable_stmt'
            ) THEN
                EXECUTE format(
                    'CREATE TRIGGER trg_raw_immutable_stmt '
                    'BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON raw.%I '
                    'FOR EACH STATEMENT EXECUTE FUNCTION raw.prevent_raw_mutation();',
                    tbl
                );
            END IF;
            EXECUTE format(
                'ALTER TABLE raw.%I ENABLE ALWAYS TRIGGER trg_raw_immutable_stmt;',
                tbl
            );
        END LOOP;
    END $$;
    """


def _enforce_raw_immutability(*, db: str | None = None) -> None:
    """
    Lock down the `raw` schema against accidental or unauthorized mutations:
    1. Create/repair `raw_owner` (NOLOGIN), `amira_readonly` (NOLOGIN group),
       and the non-superuser application login `hvia_app`.
    2. Transfer ownership of the `raw` schema, tables, sequences, and trigger
       function to `raw_owner`.
    3. Grant SELECT on `public`/`raw` to `amira_readonly`, grant that group to
       `hvia_app`, and revoke CREATE/INSERT/UPDATE/DELETE/TRUNCATE.
    4. Install row- and statement-level `ENABLE ALWAYS` triggers on all `raw` tables.
    """
    app_user, raw_owner, ro_role, app_pwd_literal = _resolved_role_settings()
    _psql_stdin(
        f"BEGIN;\n{_raw_immutability_sql(app_user, raw_owner, ro_role, app_pwd_literal)}\nCOMMIT;",
        db=db,
    )
    logger.info("Raw ownership, read-only grants, and immutability triggers enforced")


def ensure_raw_protection(*, db: str | None = None) -> None:
    """
    Idempotently apply missing FKs/sequences, ownership transfer, read-only
    grants, and immutability locks onto an already-created `raw` schema without
    modifying or dropping existing rows.
    """
    _copy_raw_foreign_keys(db=db)
    _copy_raw_sequences(db=db)
    _enforce_raw_immutability(db=db)


def _fetch_public_tables(*, db: str) -> list[str]:
    """Fetch validated public base table names ordered deterministically."""
    tables_csv = _psql(
        "SELECT string_agg(tablename, ',' ORDER BY tablename) FROM pg_tables "
        "WHERE schemaname = 'public' AND tablename NOT LIKE 'pg_%';",
        db=db,
    )
    if not tables_csv:
        raise RuntimeError("No tables found in public schema after restore")
    return [_validate_identifier(t.strip()) for t in tables_csv.split(",") if t.strip()]


def _build_table_copy_sql(tables: list[str]) -> str:
    """Build DDL + INSERT SQL statements copying each table from `public` to `raw`."""
    stmts: list[str] = []
    for table in tables:
        stmts.append(f"CREATE TABLE raw.{table} (LIKE public.{table} INCLUDING ALL);")
        stmts.append(f"INSERT INTO raw.{table} SELECT * FROM public.{table};")
    return "\n".join(stmts)


@log_execution("restore.raw_schema")
def create_raw_schema(*, db: str | None = None) -> None:
    """
    Safely create the `raw` schema and snapshot any missing public tables into it
    inside a single REPEATABLE READ transaction, preserving full metadata (PKs, FKs,
    NOT NULL, defaults, indexes, comments) and self-contained serial sequences.

    Existing `raw` tables are NEVER dropped or overwritten here; use
    `rebuild_raw_schema(confirm=True)` when an explicit full rebuild is required.
    """
    settings = get_settings()
    target_db = db or settings.postgres_db

    logger.info("Ensuring 'raw' schema snapshot in '%s' (non-destructive)", target_db)
    _psql("CREATE SCHEMA IF NOT EXISTS raw;", db=target_db)

    tables = _fetch_public_tables(db=target_db)
    existing_csv = _psql(
        "SELECT COALESCE(string_agg(tablename, ','), '') FROM pg_tables "
        "WHERE schemaname = 'raw';",
        db=target_db,
    )
    existing_raw = {t.strip() for t in existing_csv.split(",") if t.strip()}

    missing_tables = [table for table in tables if table not in existing_raw]
    if missing_tables:
        copy_sql = _build_table_copy_sql(missing_tables)
        _psql_stdin(
            f"BEGIN ISOLATION LEVEL REPEATABLE READ;\n{copy_sql}\nCOMMIT;",
            db=target_db,
        )
        logger.info("Created %d new tables in 'raw' schema (REPEATABLE READ)", len(missing_tables))
    else:
        logger.info("All %d 'raw' tables already exist — none dropped or modified", len(tables))

    # Ensure FK/sequence parity, ownership, grants, and triggers are active
    ensure_raw_protection(db=target_db)


@log_execution("restore.rebuild_raw")
def rebuild_raw_schema(*, confirm: bool = False, db: str | None = None) -> None:
    """
    Atomically drop and rebuild the `raw` schema from `public` inside a single
    REPEATABLE READ transaction so failure leaves the previous snapshot intact.
    Requires `confirm=True` so callers cannot accidentally wipe `raw`.
    """
    if not confirm:
        raise ValueError(
            "Refusing to rebuild 'raw' schema without explicit confirmation (confirm=True)."
        )

    settings = get_settings()
    target_db = db or settings.postgres_db
    logger.warning("Explicit rebuild of 'raw' schema confirmed in '%s'", target_db)

    tables = _fetch_public_tables(db=target_db)
    app_user, raw_owner, ro_role, app_pwd_literal = _resolved_role_settings()
    rebuild_sql = "\n".join(
        [
            "BEGIN ISOLATION LEVEL REPEATABLE READ;",
            "DROP SCHEMA IF EXISTS raw CASCADE;",
            "CREATE SCHEMA raw;",
            _build_table_copy_sql(tables),
            _raw_fk_sql(),
            _raw_sequence_sql(),
            _raw_immutability_sql(app_user, raw_owner, ro_role, app_pwd_literal),
            "COMMIT;",
        ]
    )
    _psql_stdin(rebuild_sql, db=target_db)


# ---------------------------------------------------------------------------
# Step 4: Verification
# ---------------------------------------------------------------------------
@log_execution("restore.verify")
def verify_restore(*, db: str | None = None) -> dict:
    """
    Verify the restored database in minimal SQL round-trips:
    - Table count and names parity (`public` vs `raw`)
    - ENUM types
    - Single-query row-count parity across all tables
    - Definition parity (PK, FK, NOT NULL, DEFAULT, indexes, UNIQUE, CHECK,
      serial sequences)
    - Security posture (`raw_owner` ownership, app-role privileges, and
      42 row + 42 statement immutability triggers)
    """
    settings = get_settings()
    app_user = _validate_identifier(settings.postgres_app_user)
    raw_owner = _validate_identifier(RAW_OWNER_ROLE)
    ro_role = _validate_identifier(READONLY_ROLE)

    verify_sql = f"""
    WITH counts AS (
        SELECT
            n.nspname AS schema_name,
            c.relname AS table_name,
            (xpath('/row/cnt/text()', query_to_xml(
                format('SELECT count(*) AS cnt FROM %I.%I', n.nspname, c.relname),
                false, true, ''
            )))[1]::text::bigint AS row_cnt
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname IN ('public', 'raw')
          AND c.relkind = 'r'
    )
    SELECT 'ROW_MISMATCH=' || COALESCE((
        SELECT string_agg(COALESCE(p.table_name, r.table_name) || ':' || COALESCE(p.row_cnt,-1) || '!=' || COALESCE(r.row_cnt,-1), ',')
        FROM (SELECT * FROM counts WHERE schema_name='public') p
        FULL OUTER JOIN (SELECT * FROM counts WHERE schema_name='raw') r USING (table_name)
        WHERE p.row_cnt IS DISTINCT FROM r.row_cnt
    ), '');

    SELECT 'PUBLIC_TABLES=' || COALESCE((
        SELECT string_agg(table_name, ',' ORDER BY table_name)
        FROM information_schema.tables
        WHERE table_schema = 'public' AND table_type = 'BASE TABLE'
    ), '');

    SELECT 'RAW_TABLES=' || COALESCE((
        SELECT string_agg(table_name, ',' ORDER BY table_name)
        FROM information_schema.tables
        WHERE table_schema = 'raw' AND table_type = 'BASE TABLE'
    ), '');

    SELECT 'ENUMS=' || COALESCE((
        SELECT string_agg(typname, ',' ORDER BY typname)
        FROM pg_type WHERE typtype = 'e'
    ), '');

    SELECT 'PUBLIC_PKS=' || COUNT(*) FROM information_schema.table_constraints
        WHERE constraint_schema = 'public' AND constraint_type = 'PRIMARY KEY';
    SELECT 'RAW_PKS=' || COUNT(*) FROM information_schema.table_constraints
        WHERE constraint_schema = 'raw' AND constraint_type = 'PRIMARY KEY';

    SELECT 'PUBLIC_FKS=' || COUNT(*) FROM information_schema.table_constraints
        WHERE constraint_schema = 'public' AND constraint_type = 'FOREIGN KEY';
    SELECT 'RAW_FKS=' || COUNT(*) FROM information_schema.table_constraints
        WHERE constraint_schema = 'raw' AND constraint_type = 'FOREIGN KEY';

    SELECT 'PUBLIC_NOT_NULL=' || COUNT(*) FROM information_schema.columns
        WHERE table_schema = 'public' AND is_nullable = 'NO';
    SELECT 'RAW_NOT_NULL=' || COUNT(*) FROM information_schema.columns
        WHERE table_schema = 'raw' AND is_nullable = 'NO';

    SELECT 'PUBLIC_INDEXES=' || COUNT(*) FROM pg_indexes WHERE schemaname = 'public';
    SELECT 'RAW_INDEXES=' || COUNT(*) FROM pg_indexes WHERE schemaname = 'raw';

    SELECT 'PUBLIC_DEFAULTS=' || COUNT(*) FROM information_schema.columns
        WHERE table_schema = 'public' AND column_default IS NOT NULL;
    SELECT 'RAW_DEFAULTS=' || COUNT(*) FROM information_schema.columns
        WHERE table_schema = 'raw' AND column_default IS NOT NULL;

    SELECT 'PUBLIC_UNIQUES=' || COUNT(*) FROM information_schema.table_constraints
        WHERE constraint_schema = 'public' AND constraint_type = 'UNIQUE';
    SELECT 'RAW_UNIQUES=' || COUNT(*) FROM information_schema.table_constraints
        WHERE constraint_schema = 'raw' AND constraint_type = 'UNIQUE';

    SELECT 'PUBLIC_CHECKS=' || COUNT(*) FROM information_schema.table_constraints
        WHERE constraint_schema = 'public' AND constraint_type = 'CHECK';
    SELECT 'RAW_CHECKS=' || COUNT(*) FROM information_schema.table_constraints
        WHERE constraint_schema = 'raw' AND constraint_type = 'CHECK';

    SELECT 'PUBLIC_SEQUENCES=' || COUNT(*)
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relkind = 'S';
    SELECT 'RAW_SEQUENCES=' || COUNT(*)
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'raw' AND c.relkind = 'S';

    SELECT 'RAW_SCHEMA_OWNER=' || COALESCE((
        SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = 'raw'
    ), '');
    SELECT 'RAW_TABLE_OWNERS=' || COALESCE((
        SELECT string_agg(DISTINCT pg_get_userbyid(c.relowner), ','
                          ORDER BY pg_get_userbyid(c.relowner))
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'raw' AND c.relkind = 'r'
    ), '');
    SELECT 'RAW_TABLE_OWNER_COUNT=' || COUNT(*)
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'raw' AND c.relkind = 'r'
          AND pg_get_userbyid(c.relowner) = '{raw_owner}';
    SELECT 'RAW_SEQUENCE_OWNER_COUNT=' || COUNT(*)
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'raw' AND c.relkind = 'S'
          AND pg_get_userbyid(c.relowner) = '{raw_owner}';
    SELECT 'RAW_FUNCTION_OWNER=' || COALESCE((
        SELECT pg_get_userbyid(p.proowner)
        FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = 'raw' AND p.proname = 'prevent_raw_mutation'
        LIMIT 1
    ), '');

    SELECT 'RAW_OWNER_SUPER=' || COALESCE((
        SELECT rolsuper::text FROM pg_roles WHERE rolname = '{raw_owner}'
    ), 'missing');
    SELECT 'RAW_OWNER_LOGIN=' || COALESCE((
        SELECT rolcanlogin::text FROM pg_roles WHERE rolname = '{raw_owner}'
    ), 'missing');
    SELECT 'APP_ROLE_SUPER=' || COALESCE((
        SELECT rolsuper::text FROM pg_roles WHERE rolname = '{app_user}'
    ), 'missing');
    SELECT 'APP_ROLE_LOGIN=' || COALESCE((
        SELECT rolcanlogin::text FROM pg_roles WHERE rolname = '{app_user}'
    ), 'missing');

    SELECT 'APP_GROUP_MEMBER=' || CASE
        WHEN to_regrole('{app_user}') IS NULL OR to_regrole('{ro_role}') IS NULL
            THEN 'missing'
        ELSE pg_has_role('{app_user}', '{ro_role}', 'MEMBER')::text
    END;
    SELECT 'APP_RAW_OWNER_MEMBER=' || CASE
        WHEN to_regrole('{app_user}') IS NULL OR to_regrole('{raw_owner}') IS NULL
            THEN 'missing'
        ELSE pg_has_role('{app_user}', '{raw_owner}', 'MEMBER')::text
    END;

    SELECT 'APP_RAW_USAGE=' || CASE
        WHEN to_regrole('{app_user}') IS NULL THEN 'missing'
        ELSE has_schema_privilege('{app_user}', 'raw', 'USAGE')::text
    END;
    SELECT 'APP_RAW_CREATE=' || CASE
        WHEN to_regrole('{app_user}') IS NULL THEN 'missing'
        ELSE has_schema_privilege('{app_user}', 'raw', 'CREATE')::text
    END;
    SELECT 'APP_RAW_SELECT=' || CASE
        WHEN to_regrole('{app_user}') IS NULL OR to_regclass('raw.branches') IS NULL
            THEN 'missing'
        ELSE has_table_privilege('{app_user}', 'raw.branches', 'SELECT')::text
    END;
    SELECT 'APP_RAW_INSERT=' || CASE
        WHEN to_regrole('{app_user}') IS NULL OR to_regclass('raw.branches') IS NULL
            THEN 'missing'
        ELSE has_table_privilege('{app_user}', 'raw.branches', 'INSERT')::text
    END;
    SELECT 'APP_RAW_UPDATE=' || CASE
        WHEN to_regrole('{app_user}') IS NULL OR to_regclass('raw.branches') IS NULL
            THEN 'missing'
        ELSE has_table_privilege('{app_user}', 'raw.branches', 'UPDATE')::text
    END;
    SELECT 'APP_RAW_DELETE=' || CASE
        WHEN to_regrole('{app_user}') IS NULL OR to_regclass('raw.branches') IS NULL
            THEN 'missing'
        ELSE has_table_privilege('{app_user}', 'raw.branches', 'DELETE')::text
    END;
    SELECT 'APP_RAW_TRUNCATE=' || CASE
        WHEN to_regrole('{app_user}') IS NULL OR to_regclass('raw.branches') IS NULL
            THEN 'missing'
        ELSE has_table_privilege('{app_user}', 'raw.branches', 'TRUNCATE')::text
    END;
    SELECT 'APP_PUBLIC_SELECT=' || CASE
        WHEN to_regrole('{app_user}') IS NULL OR to_regclass('public.branches') IS NULL
            THEN 'missing'
        ELSE has_table_privilege('{app_user}', 'public.branches', 'SELECT')::text
    END;

    SELECT 'RAW_ROW_TRIGGERS=' || COUNT(*)
        FROM pg_trigger t
        JOIN pg_class c ON c.oid = t.tgrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'raw' AND t.tgname = 'trg_raw_immutable_row'
          AND NOT t.tgisinternal;
    SELECT 'RAW_ROW_TRIGGERS_ALWAYS=' || COUNT(*)
        FROM pg_trigger t
        JOIN pg_class c ON c.oid = t.tgrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'raw' AND t.tgname = 'trg_raw_immutable_row'
          AND t.tgenabled = 'A' AND NOT t.tgisinternal;
    SELECT 'RAW_STMT_TRIGGERS=' || COUNT(*)
        FROM pg_trigger t
        JOIN pg_class c ON c.oid = t.tgrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'raw' AND t.tgname = 'trg_raw_immutable_stmt'
          AND NOT t.tgisinternal;
    SELECT 'RAW_STMT_TRIGGERS_ALWAYS=' || COUNT(*)
        FROM pg_trigger t
        JOIN pg_class c ON c.oid = t.tgrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'raw' AND t.tgname = 'trg_raw_immutable_stmt'
          AND t.tgenabled = 'A' AND NOT t.tgisinternal;

    SELECT 'FK_DEF_MISMATCH=' || COALESCE((
        SELECT string_agg(COALESCE(p.k, r.k), ',')
        FROM (
            SELECT
                cls.relname || '.' || c.conname AS k,
                regexp_replace(
                    pg_get_constraintdef(c.oid, true),
                    'REFERENCES (?:public\\.)?([a-zA-Z0-9_"]+)',
                    'REFERENCES raw.\\1',
                    'g'
                ) AS def
            FROM pg_constraint c
            JOIN pg_class cls ON cls.oid = c.conrelid
            JOIN pg_namespace n ON n.oid = c.connamespace
            WHERE n.nspname = 'public' AND c.contype = 'f'
        ) p
        FULL OUTER JOIN (
            SELECT
                cls.relname || '.' || c.conname AS k,
                pg_get_constraintdef(c.oid, true) AS def
            FROM pg_constraint c
            JOIN pg_class cls ON cls.oid = c.conrelid
            JOIN pg_namespace n ON n.oid = c.connamespace
            WHERE n.nspname = 'raw' AND c.contype = 'f'
        ) r USING (k)
        WHERE p.def IS DISTINCT FROM r.def
    ), '');

    -- Public serial defaults are unqualified (resolved via search_path) while
    -- raw defaults are explicitly qualified with raw.*. Normalize the public
    -- side to raw.<seq> and leave raw untouched, so a raw default that still
    -- points at a public (or unqualified) sequence is reported as a mismatch.
    SELECT 'DEFAULT_DEF_MISMATCH=' || COALESCE((
        SELECT string_agg(COALESCE(p.k, r.k), ',')
        FROM (
            SELECT
                table_name || '.' || column_name AS k,
                regexp_replace(
                    COALESCE(column_default, ''),
                    'nextval\\(''((?:public|raw)\\.)?([^'']+)''::regclass\\)',
                    'nextval(''raw.\\2''::regclass)',
                    'g'
                ) AS def
            FROM information_schema.columns
            WHERE table_schema = 'public'
        ) p
        FULL OUTER JOIN (
            SELECT
                table_name || '.' || column_name AS k,
                COALESCE(column_default, '') AS def
            FROM information_schema.columns
            WHERE table_schema = 'raw'
        ) r USING (k)
        WHERE p.def IS DISTINCT FROM r.def
    ), '');
    """
    raw_out = _psql_stdin(f"SET search_path TO public;\n{verify_sql}", db=db)
    kv: dict[str, str] = {}
    for line in raw_out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            kv[k.strip()] = v.strip()

    public_tables = {t for t in kv.get("PUBLIC_TABLES", "").split(",") if t}
    raw_tables = {t for t in kv.get("RAW_TABLES", "").split(",") if t}
    found_enums = {e for e in kv.get("ENUMS", "").split(",") if e}
    row_mismatch_str = kv.get("ROW_MISMATCH", "")
    fk_def_mismatch_str = kv.get("FK_DEF_MISMATCH", "")
    default_def_mismatch_str = kv.get("DEFAULT_DEF_MISMATCH", "")

    pub_pks = int(kv.get("PUBLIC_PKS", 0))
    raw_pks = int(kv.get("RAW_PKS", 0))
    pub_fks = int(kv.get("PUBLIC_FKS", 0))
    raw_fks = int(kv.get("RAW_FKS", 0))
    pub_nn = int(kv.get("PUBLIC_NOT_NULL", 0))
    raw_nn = int(kv.get("RAW_NOT_NULL", 0))
    pub_idx = int(kv.get("PUBLIC_INDEXES", 0))
    raw_idx = int(kv.get("RAW_INDEXES", 0))
    pub_def = int(kv.get("PUBLIC_DEFAULTS", 0))
    raw_def = int(kv.get("RAW_DEFAULTS", 0))
    pub_unique = int(kv.get("PUBLIC_UNIQUES", 0))
    raw_unique = int(kv.get("RAW_UNIQUES", 0))
    pub_checks = int(kv.get("PUBLIC_CHECKS", 0))
    raw_checks = int(kv.get("RAW_CHECKS", 0))
    pub_seq = int(kv.get("PUBLIC_SEQUENCES", 0))
    raw_seq = int(kv.get("RAW_SEQUENCES", 0))
    raw_seq_owner = int(kv.get("RAW_SEQUENCE_OWNER_COUNT", 0))
    raw_table_owner = int(kv.get("RAW_TABLE_OWNER_COUNT", 0))
    raw_row_trig = int(kv.get("RAW_ROW_TRIGGERS", 0))
    raw_row_always = int(kv.get("RAW_ROW_TRIGGERS_ALWAYS", 0))
    raw_stmt_trig = int(kv.get("RAW_STMT_TRIGGERS", 0))
    raw_stmt_always = int(kv.get("RAW_STMT_TRIGGERS_ALWAYS", 0))

    metadata_match = (
        pub_pks == raw_pks
        and pub_fks == raw_fks
        and pub_nn == raw_nn
        and pub_idx == raw_idx
        and pub_def == raw_def
        and pub_unique == raw_unique
        and pub_checks == raw_checks
        and pub_seq == raw_seq
        and fk_def_mismatch_str == ""
        and default_def_mismatch_str == ""
    )

    security_match = (
        kv.get("RAW_SCHEMA_OWNER") == raw_owner
        and raw_table_owner == len(raw_tables)
        and raw_seq_owner == raw_seq
        and kv.get("RAW_FUNCTION_OWNER") == raw_owner
        and kv.get("RAW_OWNER_SUPER") == "false"
        and kv.get("RAW_OWNER_LOGIN") == "false"
        and kv.get("APP_ROLE_SUPER") == "false"
        and kv.get("APP_ROLE_LOGIN") == "true"
        and kv.get("APP_GROUP_MEMBER") == "true"
        and kv.get("APP_RAW_OWNER_MEMBER") == "false"
        and kv.get("APP_RAW_USAGE") == "true"
        and kv.get("APP_RAW_CREATE") == "false"
        and kv.get("APP_RAW_SELECT") == "true"
        and kv.get("APP_RAW_INSERT") == "false"
        and kv.get("APP_RAW_UPDATE") == "false"
        and kv.get("APP_RAW_DELETE") == "false"
        and kv.get("APP_RAW_TRUNCATE") == "false"
        and kv.get("APP_PUBLIC_SELECT") == "true"
        and raw_row_trig == len(raw_tables)
        and raw_stmt_trig == len(raw_tables)
        and raw_row_always == len(raw_tables)
        and raw_stmt_always == len(raw_tables)
    )

    summary = {
        "public_table_count": len(public_tables),
        "raw_table_count": len(raw_tables),
        "enum_types": found_enums,
        "public_tables": public_tables,
        "raw_tables": raw_tables,
        "tables_match": public_tables == raw_tables,
        "enum_match": found_enums == EXPECTED_ENUM_TYPES,
        "row_counts_match": row_mismatch_str == "",
        "row_mismatches": [m for m in row_mismatch_str.split(",") if m],
        "fk_definitions_match": fk_def_mismatch_str == "",
        "fk_definition_mismatches": [m for m in fk_def_mismatch_str.split(",") if m],
        "default_definitions_match": default_def_mismatch_str == "",
        "default_definition_mismatches": [m for m in default_def_mismatch_str.split(",") if m],
        "public_pk_count": pub_pks,
        "raw_pk_count": raw_pks,
        "public_fk_count": pub_fks,
        "raw_fk_count": raw_fks,
        "public_not_null_count": pub_nn,
        "raw_not_null_count": raw_nn,
        "public_index_count": pub_idx,
        "raw_index_count": raw_idx,
        "public_default_count": pub_def,
        "raw_default_count": raw_def,
        "public_unique_count": pub_unique,
        "raw_unique_count": raw_unique,
        "public_check_count": pub_checks,
        "raw_check_count": raw_checks,
        "public_sequence_count": pub_seq,
        "raw_sequence_count": raw_seq,
        "raw_sequence_owner_count": raw_seq_owner,
        "raw_schema_owner": kv.get("RAW_SCHEMA_OWNER", ""),
        "raw_table_owners": kv.get("RAW_TABLE_OWNERS", ""),
        "raw_table_owner_count": raw_table_owner,
        "raw_function_owner": kv.get("RAW_FUNCTION_OWNER", ""),
        "raw_owner_superuser": kv.get("RAW_OWNER_SUPER", ""),
        "raw_owner_login": kv.get("RAW_OWNER_LOGIN", ""),
        "app_role_superuser": kv.get("APP_ROLE_SUPER", ""),
        "app_role_login": kv.get("APP_ROLE_LOGIN", ""),
        "app_group_member": kv.get("APP_GROUP_MEMBER", ""),
        "app_raw_owner_member": kv.get("APP_RAW_OWNER_MEMBER", ""),
        "app_raw_usage": kv.get("APP_RAW_USAGE", ""),
        "app_raw_create": kv.get("APP_RAW_CREATE", ""),
        "app_raw_select": kv.get("APP_RAW_SELECT", ""),
        "app_raw_insert": kv.get("APP_RAW_INSERT", ""),
        "app_raw_update": kv.get("APP_RAW_UPDATE", ""),
        "app_raw_delete": kv.get("APP_RAW_DELETE", ""),
        "app_raw_truncate": kv.get("APP_RAW_TRUNCATE", ""),
        "app_public_select": kv.get("APP_PUBLIC_SELECT", ""),
        "raw_row_trigger_count": raw_row_trig,
        "raw_statement_trigger_count": raw_stmt_trig,
        "raw_row_triggers_always": raw_row_always,
        "raw_statement_triggers_always": raw_stmt_always,
        "raw_immutability_trigger_tables": raw_stmt_trig,
        "metadata_match": metadata_match,
        "security_match": security_match,
    }

    logger.info(
        "Verification: public=%d raw=%d enums=%d tables_match=%s rows_match=%s "
        "metadata_match=%s security_match=%s "
        "(PK=%d/%d FK=%d/%d NN=%d/%d IDX=%d/%d DEF=%d/%d UQ=%d/%d CHK=%d/%d SEQ=%d/%d) "
        "triggers=%d/%d always=%d/%d",
        len(public_tables),
        len(raw_tables),
        len(found_enums),
        summary["tables_match"],
        summary["row_counts_match"],
        metadata_match,
        security_match,
        raw_pks, pub_pks,
        raw_fks, pub_fks,
        raw_nn, pub_nn,
        raw_idx, pub_idx,
        raw_def, pub_def,
        raw_unique, pub_unique,
        raw_checks, pub_checks,
        raw_seq, pub_seq,
        raw_row_trig, raw_stmt_trig,
        raw_row_always, raw_stmt_always,
    )

    return summary


# ---------------------------------------------------------------------------
# Full Pipeline
# ---------------------------------------------------------------------------
@log_execution("restore.pipeline")
def run_full_restore(dump_path: Path | None = None) -> dict:
    """
    Execute the restore pipeline safely on an empty target database:
    1. Copy dump to container
    2. Restore SQL dump (protected by $student_restore_guard$)
    3. Create missing `raw` tables, sequences, ownership, grants, and triggers
       (never drops existing `raw`)
    4. Verify tables, ENUMs, rows, definitions, and security posture

    On an already-restored database, use `create_raw_schema()` / `--ensure-raw`
    instead so `$student_restore_guard$` is never bypassed.
    """
    setup_logging()

    logger.info("=" * 60)
    logger.info("STARTING DATABASE RESTORE")
    logger.info("=" * 60)

    dump_resolved = copy_dump_to_container(dump_path)
    try:
        execute_restore(dump_path=dump_resolved)
    except RuntimeError as exc:
        if "Restore guard triggered" in str(exc):
            logger.warning(
                "Target database is already populated; use `python -m etl.restore --ensure-raw` "
                "to verify or repair raw immutability without re-loading the dump."
            )
        raise
    create_raw_schema()
    summary = verify_restore()

    if summary["public_table_count"] != EXPECTED_TABLE_COUNT:
        logger.warning(
            "Expected %d public tables, found %d",
            EXPECTED_TABLE_COUNT, summary["public_table_count"],
        )
    if not summary["enum_match"]:
        logger.warning("ENUM mismatch. Expected: %s, Found: %s", EXPECTED_ENUM_TYPES, summary["enum_types"])
    if not summary["tables_match"]:
        logger.warning("Public and raw schemas have different table sets!")
    if not summary["metadata_match"]:
        logger.warning("Public and raw metadata constraints do not fully match!")
    if not summary["security_match"]:
        logger.warning(
            "Raw security posture does not match the required role/ownership/privilege model!"
        )

    logger.info("=" * 60)
    logger.info(
        "RESTORE COMPLETE — public: %d, raw: %d, metadata_match: %s, security_match: %s",
        summary["public_table_count"],
        summary["raw_table_count"],
        summary["metadata_match"],
        summary["security_match"],
    )
    logger.info("=" * 60)

    return summary


# ---------------------------------------------------------------------------
# CLI Entry Point
# ---------------------------------------------------------------------------
def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Restore SQL dump & maintain immutable raw schema.")
    parser.add_argument("dump_path", nargs="?", type=Path, help="Optional path to SQL dump file.")
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--ensure-raw",
        action="store_true",
        help="Non-destructively repair missing raw objects, roles, grants, and triggers.",
    )
    mode_group.add_argument(
        "--verify-only",
        action="store_true",
        help="Verify public/raw parity and immutability posture without making changes.",
    )
    mode_group.add_argument(
        "--rebuild-raw",
        action="store_true",
        help="Explicitly rebuild `raw` schema from `public` (requires --confirm).",
    )
    parser.add_argument(
        "--confirm",
        action="store_true",
        help="Confirm destructive raw rebuild operation.",
    )
    return parser.parse_args(argv)


if __name__ == "__main__":
    args = _parse_args()
    setup_logging()

    if args.rebuild_raw:
        if not args.confirm:
            print("ERROR: --rebuild-raw requires --confirm to avoid accidental raw schema deletion.")
            sys.exit(2)
        rebuild_raw_schema(confirm=True)
        result = verify_restore()
    elif args.ensure_raw:
        create_raw_schema()
        result = verify_restore()
    elif args.verify_only:
        result = verify_restore()
    else:
        result = run_full_restore(args.dump_path)

    if result["public_table_count"] != EXPECTED_TABLE_COUNT:
        print(f"WARNING: Expected {EXPECTED_TABLE_COUNT} tables, got {result['public_table_count']}")
        sys.exit(1)
    if not (
        result["tables_match"]
        and result["row_counts_match"]
        and result["metadata_match"]
        and result["security_match"]
    ):
        print("WARNING: public/raw parity or raw security posture check failed")
        sys.exit(1)

    print(
        f"SUCCESS: {result['public_table_count']} tables verified, "
        f"PK={result['raw_pk_count']}, FK={result['raw_fk_count']}, "
        f"sequences={result['raw_sequence_count']}, raw immutability active"
    )
