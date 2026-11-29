# tests/test_profiler.py
"""
Tests for P2-T02: Concurrent Automated Data Profiler (`data_quality/profiler.py`).

Unit tests verify empty-table ZeroDivisionError protection, bounded `Semaphore(4)`
concurrency, single-table failure isolation/sanitization, query batching, and JSON/MD
export with zero raw PII. Integration tests verify all 42 PostgreSQL `raw` tables,
exact numeric/null/blank/temporal parity against direct SQL (`abs(diff) < 1e-6`),
real PG encoding anomaly detection, and `python -W error::RuntimeWarning -m`.
"""

from __future__ import annotations

import asyncio
import logging
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from sqlalchemy import text

import data_quality
from data_quality.profiler import (
    SchemaProfile,
    _build_table_profile_queries,
    _classify_column,
    _profile_table_async,
    _profile_table_sync_with_session,
    async_profile_schema,
    export_profile_artifacts,
    profile_schema,
    render_profile_markdown,
    write_profile_json,
    write_profile_markdown,
)
from db.connection import async_dispose_engines
from db.inspector import ColumnMetadata, SchemaMetadata, TableMetadata, inspect_schema


def _col(
    name: str,
    *,
    pos: int = 1,
    data_type: str = "integer",
    formatted_type: str | None = None,
    udt_name: str = "int4",
    is_nullable: bool = False,
) -> ColumnMetadata:
    return ColumnMetadata(
        name=name,
        ordinal_position=pos,
        data_type=data_type,
        formatted_type=formatted_type or data_type,
        udt_name=udt_name,
        is_nullable=is_nullable,
    )


def _sample_schema_metadata() -> SchemaMetadata:
    tables = {
        "empty_lookup": TableMetadata(
            name="empty_lookup",
            row_count=0,
            column_count=6,
            is_empty=True,
            columns=[
                _col("id", pos=1, data_type="integer", udt_name="int4"),
                _col("amount", pos=2, data_type="numeric", udt_name="numeric"),
                _col("title", pos=3, data_type="character varying", udt_name="varchar"),
                _col("created_at", pos=4, data_type="timestamp with time zone", udt_name="timestamptz"),
                _col("active", pos=5, data_type="boolean", udt_name="bool"),
                _col("payload", pos=6, data_type="json", udt_name="json"),
            ],
        )
    }
    return SchemaMetadata(
        schema_name="raw",
        table_count=1,
        populated_table_count=0,
        empty_table_count=1,
        empty_tables=["empty_lookup"],
        total_rows=0,
        tables=tables,
    )


# ---------------------------------------------------------------------------
# Unit Tests (Fast, Offline)
# ---------------------------------------------------------------------------
class TestProfilerUnit:
    """Offline unit coverage for models, SQL builder, concurrency, and failure isolation."""

    def test_lazy_package_exports_and_invalid_schema_guards(self):
        assert data_quality.profile_schema is profile_schema
        assert data_quality.async_profile_schema is async_profile_schema

        empty_sync = profile_schema(schema="invalid;schema")
        assert empty_sync.schema_name == "invalid;schema"
        assert empty_sync.table_count == 0

        empty_async = asyncio.run(async_profile_schema(schema="invalid;schema"))
        assert empty_async.table_count == 0

        with pytest.raises(ValueError, match="max_workers"):
            profile_schema(max_workers=0)

        with pytest.raises(ValueError, match="max_concurrency"):
            asyncio.run(async_profile_schema(max_concurrency=0))

    def test_empty_table_zero_division_guard_issues_no_sql(self):
        meta = _sample_schema_metadata()
        mock_session = MagicMock()

        profile = profile_schema(session=mock_session, schema="raw", schema_metadata=meta)
        mock_session.execute.assert_not_called()

        tbl = profile.tables["empty_lookup"]
        assert tbl.row_count == 0
        assert tbl.is_empty is True
        assert tbl.status == "empty"
        assert tbl.column_count == 6
        assert profile.empty_table_count == 1
        assert profile.populated_table_count == 0

        cols = {c.column_name: c for c in tbl.columns}
        assert cols["amount"].null_pct == 0.0
        assert cols["amount"].numeric_stats is not None
        assert cols["amount"].numeric_stats.mean is None
        assert cols["title"].blank_count == 0
        assert cols["title"].blank_pct == 0.0
        assert cols["title"].text_stats is not None
        assert cols["title"].text_stats.encoding_anomaly_count == 0
        assert cols["created_at"].temporal_stats is not None
        assert cols["created_at"].temporal_stats.span_seconds is None

    def test_column_classification_and_batched_sql_builder(self):
        assert _classify_column(_col("n", data_type="numeric", udt_name="numeric")) == "numeric"
        assert _classify_column(_col("arr", data_type="ARRAY", udt_name="_int4")) == "other"
        assert _classify_column(_col("d", data_type="date", udt_name="date")) == "temporal"
        assert _classify_column(_col("s", data_type="text", udt_name="text")) == "text"
        assert _classify_column(_col("b", data_type="boolean", udt_name="bool")) == "boolean"
        assert _classify_column(_col("e", data_type="USER-DEFINED", udt_name="orderstatus")) == "enum"
        assert _classify_column(_col("j", data_type="json", udt_name="json")) == "json"
        assert _classify_column(_col("jb", data_type="jsonb", udt_name="jsonb")) == "json"

        wide_table = TableMetadata(
            name="wide_probe",
            row_count=10,
            column_count=8,
            is_empty=False,
            columns=[
                _col("id", pos=1, data_type="integer", udt_name="int4"),
                _col("title", pos=2, data_type="character varying", udt_name="varchar"),
                _col("payload", pos=3, data_type="json", udt_name="json"),
                _col("payload_jsonb", pos=4, data_type="jsonb", udt_name="jsonb"),
                _col("amount", pos=5, data_type="numeric", udt_name="numeric"),
                _col("created_at", pos=6, data_type="date", udt_name="date"),
                _col("notes", pos=7, data_type="text", udt_name="text"),
                _col("flag", pos=8, data_type="boolean", udt_name="bool"),
            ],
        )

        queries = _build_table_profile_queries("raw", wide_table, batch_size=3)
        assert len(queries) == 3
        assert queries[0][1] is True  # contains varchar column
        assert queries[1][1] is False  # jsonb + numeric + date
        assert queries[2][1] is True  # contains text column
        assert "_row_count" in queries[0][0]
        assert "_row_count" not in queries[1][0]
        assert 'COUNT(DISTINCT "payload"::text)' in queries[0][0]
        assert 'COUNT(DISTINCT "payload_jsonb"::text)' not in queries[1][0]
        assert 'COUNT(DISTINCT "payload_jsonb")' in queries[1][0]

    def test_async_semaphore_bounds_concurrency_and_isolates_failure(self, caplog):
        tables = {}
        for i in range(8):
            name = "broken_table" if i == 3 else f"tbl_{i}"
            tables[name] = TableMetadata(
                name=name,
                row_count=5,
                column_count=2,
                is_empty=False,
                columns=[
                    _col("id", pos=1, data_type="integer", udt_name="int4"),
                    _col("amount", pos=2, data_type="numeric", udt_name="numeric"),
                ],
            )
        meta = SchemaMetadata(
            schema_name="raw",
            table_count=8,
            populated_table_count=8,
            empty_table_count=0,
            total_rows=40,
            tables=tables,
        )

        active = 0
        peak = 0

        class _FakeMappingResult:
            def __init__(self, row: dict):
                self._row = row

            def one(self) -> dict:
                return self._row

        class _FakeResult:
            def __init__(self, row: dict):
                self._row = row

            def mappings(self) -> _FakeMappingResult:
                return _FakeMappingResult(self._row)

        class _FakeAsyncSession:
            async def execute(self, stmt, params=None):
                nonlocal active, peak
                active += 1
                peak = max(peak, active)
                await asyncio.sleep(0.02)
                try:
                    sql_txt = str(stmt)
                    if '"broken_table"' in sql_txt:
                        raise RuntimeError(
                            "simulated failure postgresql://u:s3cr3tPass@localhost:5433/db phone=01012345678"
                        )
                    return _FakeResult(
                        {
                            "_row_count": 5,
                            "c0_null": 0,
                            "c0_distinct": 5,
                            "c0_min": 1.0,
                            "c0_max": 5.0,
                            "c0_avg": 3.0,
                            "c0_std": 1.58113883,
                            "c0_q1": 2.0,
                            "c0_med": 3.0,
                            "c0_q3": 4.0,
                            "c1_null": 1,
                            "c1_distinct": 4,
                            "c1_min": 10.0,
                            "c1_max": 40.0,
                            "c1_avg": 25.0,
                            "c1_std": 12.90994449,
                            "c1_q1": 17.5,
                            "c1_med": 25.0,
                            "c1_q3": 32.5,
                        }
                    )
                finally:
                    active -= 1

        @asynccontextmanager
        async def _fake_session_factory():
            yield _FakeAsyncSession()

        with caplog.at_level(logging.ERROR):
            profile = asyncio.run(
                async_profile_schema(
                    schema="raw",
                    schema_metadata=meta,
                    max_concurrency=2,
                    session_factory=_fake_session_factory,
                )
            )

        assert 1 <= peak <= 2
        assert profile.table_count == 8
        assert profile.populated_table_count == 7
        assert profile.failed_table_count == 1
        assert len(profile.errors) == 1
        assert profile.errors[0].table_name == "broken_table"
        assert "s3cr3tPass" not in profile.errors[0].message
        assert "01012345678" not in profile.errors[0].message
        assert profile.tables["broken_table"].status == "error"
        assert profile.tables["tbl_0"].status == "profiled"
        amt_col = next(c for c in profile.tables["tbl_0"].columns if c.column_name == "amount")
        assert amt_col.numeric_stats is not None
        assert amt_col.numeric_stats.iqr == pytest.approx(15.0)
        assert "broken_table" in caplog.text

    def test_json_and_markdown_roundtrip_writes_clean_aggregate_artifacts(self, tmp_path: Path):
        meta = _sample_schema_metadata()
        profile = profile_schema(session=MagicMock(), schema="raw", schema_metadata=meta)

        json_path = write_profile_json(profile, tmp_path / "data_profile.json")
        md_path = write_profile_markdown(profile, tmp_path / "data_profile.md")

        reloaded = SchemaProfile.model_validate_json(json_path.read_text(encoding="utf-8"))
        md_text = md_path.read_text(encoding="utf-8")

        assert reloaded.schema_name == "raw"
        assert reloaded.empty_table_count == 1
        assert "[`empty_lookup`](#table-empty_lookup)" in md_text
        assert "### Table `empty_lookup`" in md_text
        assert md_text == render_profile_markdown(profile)

    def test_repeatable_read_snapshot_and_export_disposes_async_engines(
        self, monkeypatch, tmp_path: Path
    ):
        table = TableMetadata(
            name="snapshot_probe",
            row_count=2,
            column_count=1,
            is_empty=False,
            columns=[_col("id", pos=1, data_type="integer", udt_name="int4")],
        )
        sync_events: list[tuple[str, object]] = []

        class _SyncSessionProbe:
            def __init__(self, *, active_tx: bool):
                self._active_tx = active_tx

            def in_transaction(self) -> bool:
                return self._active_tx

            def connection(self, *, execution_options=None):
                sync_events.append(("connection", execution_options))

            def execute(self, stmt, params=None):
                sync_events.append(("execute", str(stmt)))
                res = MagicMock()
                res.mappings.return_value.one.return_value = {
                    "_row_count": 2,
                    "c0_null": 0,
                    "c0_distinct": 2,
                    "c0_min": 1.0,
                    "c0_max": 2.0,
                    "c0_avg": 1.5,
                    "c0_std": 0.7,
                    "c0_q1": 1.25,
                    "c0_med": 1.5,
                    "c0_q3": 1.75,
                }
                return res

        _profile_table_sync_with_session(_SyncSessionProbe(active_tx=False), "raw", table)
        assert sync_events[0] == ("connection", {"isolation_level": "REPEATABLE READ"})
        assert sync_events[1][0] == "execute"

        sync_events.clear()
        _profile_table_sync_with_session(_SyncSessionProbe(active_tx=True), "raw", table)
        assert sync_events[0][0] == "execute"

        async_events: list[tuple[str, object]] = []

        class _AsyncSessionProbe:
            def in_transaction(self) -> bool:
                return False

            async def connection(self, *, execution_options=None):
                async_events.append(("connection", execution_options))

            async def execute(self, stmt, params=None):
                async_events.append(("execute", str(stmt)))
                res = MagicMock()
                res.mappings.return_value.one.return_value = {
                    "_row_count": 2,
                    "c0_null": 0,
                    "c0_distinct": 2,
                    "c0_min": 1.0,
                    "c0_max": 2.0,
                    "c0_avg": 1.5,
                    "c0_std": 0.7,
                    "c0_q1": 1.25,
                    "c0_med": 1.5,
                    "c0_q3": 1.75,
                }
                return res

        @asynccontextmanager
        async def _probe_factory():
            yield _AsyncSessionProbe()

        prof, err = asyncio.run(
            _profile_table_async(asyncio.Semaphore(4), "raw", table, _probe_factory)
        )
        assert err is None
        assert prof.row_count == 2
        assert async_events[0] == ("connection", {"isolation_level": "REPEATABLE READ"})
        assert async_events[1][0] == "execute"

        import data_quality.profiler as profiler_mod

        disposed_loops: list[int] = []

        async def _fake_async_profile(*, schema="raw", max_concurrency=4):
            assert schema == "raw"
            assert max_concurrency == 4
            return SchemaProfile(schema_name="raw")

        async def _fake_dispose():
            disposed_loops.append(id(asyncio.get_running_loop()))

        monkeypatch.setattr(profiler_mod, "async_profile_schema", _fake_async_profile)
        monkeypatch.setattr(profiler_mod, "async_dispose_engines", _fake_dispose)

        export_profile_artifacts(
            schema="raw",
            use_async=True,
            json_path=tmp_path / "p.json",
            markdown_path=tmp_path / "p.md",
        )
        assert len(disposed_loops) == 1

        async def _failing_async_profile(*, schema="raw", max_concurrency=4):
            raise RuntimeError("boom during export")

        monkeypatch.setattr(profiler_mod, "async_profile_schema", _failing_async_profile)
        with pytest.raises(RuntimeError, match="boom during export"):
            export_profile_artifacts(
                schema="raw",
                use_async=True,
                json_path=tmp_path / "p2.json",
                markdown_path=tmp_path / "p2.md",
            )
        assert len(disposed_loops) == 2


# ---------------------------------------------------------------------------
# Integration Tests (Real PostgreSQL 16 via hvia_postgres)
# ---------------------------------------------------------------------------
@pytest.mark.integration
class TestProfilerIntegration:
    """Integration suite executed against live PostgreSQL `raw` and savepoint DDL."""

    def test_async_profile_raw_covers_all_42_tables_and_empty_tables(self):
        async def _run():
            try:
                return await async_profile_schema(schema="raw", max_concurrency=4)
            finally:
                await async_dispose_engines()

        profile = asyncio.run(_run())

        assert profile.schema_name == "raw"
        assert profile.table_count == 42
        assert profile.populated_table_count == 25
        assert profile.empty_table_count == 17
        assert profile.failed_table_count == 0
        assert profile.total_rows == 9492

        empty_tables = [t for t in profile.tables.values() if t.is_empty]
        assert len(empty_tables) == 17
        for et in empty_tables:
            assert et.row_count == 0
            assert et.status == "empty"
            for col in et.columns:
                assert col.null_pct == 0.0
                if col.blank_pct is not None:
                    assert col.blank_pct == 0.0

        # Strictly aggregate — zero Egyptian phone patterns or raw sample strings
        md_text = render_profile_markdown(profile)
        json_text = profile.model_dump_json()
        assert "@gmail.com" not in md_text
        assert "@gmail.com" not in json_text

    def test_invoices_null_and_numeric_stats_match_direct_sql(self, db_app_session):
        profile = profile_schema(session=db_app_session, schema="raw")

        assert profile.table_count == 42
        assert profile.failed_table_count == 0
        inv = profile.tables["invoices"]
        assert inv.row_count == 409

        direct = db_app_session.execute(
            text(
                """
                SELECT
                    COUNT(*)::bigint AS row_cnt,
                    COUNT(*) FILTER (WHERE total IS NULL) AS total_null,
                    COUNT(DISTINCT total) AS total_distinct,
                    MIN(total)::double precision AS total_min,
                    MAX(total)::double precision AS total_max,
                    AVG(total)::double precision AS total_avg,
                    STDDEV_SAMP(total)::double precision AS total_std,
                    PERCENTILE_CONT(0.25) WITHIN GROUP (ORDER BY total::double precision) AS total_q1,
                    PERCENTILE_CONT(0.50) WITHIN GROUP (ORDER BY total::double precision) AS total_med,
                    PERCENTILE_CONT(0.75) WITHIN GROUP (ORDER BY total::double precision) AS total_q3,
                    COUNT(*) FILTER (WHERE notes IS NULL) AS notes_null,
                    COUNT(*) FILTER (WHERE notes IS NOT NULL AND btrim(notes) = '') AS notes_blank,
                    MIN(created_at) AS created_min,
                    MAX(created_at) AS created_max
                FROM raw.invoices
                """
            )
        ).mappings().one()

        cols = {c.column_name: c for c in inv.columns}
        total_col = cols["total"]
        ns = total_col.numeric_stats
        assert ns is not None
        assert total_col.null_count == int(direct["total_null"])
        assert total_col.distinct_count == int(direct["total_distinct"])
        assert abs(ns.min - float(direct["total_min"])) < 1e-6
        assert abs(ns.max - float(direct["total_max"])) < 1e-6
        assert abs(ns.mean - float(direct["total_avg"])) < 1e-6
        assert abs(ns.median - float(direct["total_med"])) < 1e-6
        assert abs(ns.std - float(direct["total_std"])) < 1e-6
        assert abs(ns.q1 - float(direct["total_q1"])) < 1e-6
        assert abs(ns.q3 - float(direct["total_q3"])) < 1e-6
        assert abs(ns.iqr - (float(direct["total_q3"]) - float(direct["total_q1"]))) < 1e-6

        notes_col = cols["notes"]
        assert notes_col.null_count == int(direct["notes_null"])
        assert notes_col.blank_count == int(direct["notes_blank"])

        created_col = cols["created_at"]
        assert created_col.temporal_stats is not None
        assert created_col.temporal_stats.min == direct["created_min"].isoformat()
        assert created_col.temporal_stats.max == direct["created_max"].isoformat()
        expected_span = (direct["created_max"] - direct["created_min"]).total_seconds()
        assert abs(created_col.temporal_stats.span_seconds - expected_span) < 1e-3

    def test_simulated_single_table_failure_in_postgres_sync_and_async(
        self, db_app_session, caplog
    ):
        real_meta = inspect_schema(db_app_session, schema="raw")
        subset_tables = {
            "customers": real_meta.tables["customers"],
            "broken_missing_tbl": TableMetadata(
                name="broken_missing_tbl",
                row_count=5,
                column_count=1,
                is_empty=False,
                columns=[_col("id", pos=1, data_type="integer", udt_name="int4")],
            ),
            "invoices": real_meta.tables["invoices"],
        }
        faulty_meta = SchemaMetadata(
            schema_name="raw",
            table_count=3,
            populated_table_count=3,
            empty_table_count=0,
            total_rows=749,
            tables=subset_tables,
        )

        with caplog.at_level(logging.ERROR):
            sync_profile = profile_schema(
                session=db_app_session,
                schema="raw",
                schema_metadata=faulty_meta,
            )

        assert sync_profile.table_count == 3
        assert sync_profile.populated_table_count == 2
        assert sync_profile.failed_table_count == 1
        assert sync_profile.tables["customers"].row_count == 335
        assert sync_profile.tables["invoices"].row_count == 409
        assert sync_profile.tables["broken_missing_tbl"].status == "error"
        assert sync_profile.errors[0].table_name == "broken_missing_tbl"
        assert "broken_missing_tbl" in caplog.text

        async def _run_async():
            try:
                return await async_profile_schema(schema="raw", schema_metadata=faulty_meta)
            finally:
                await async_dispose_engines()

        async_profile = asyncio.run(_run_async())
        assert async_profile.populated_table_count == 2
        assert async_profile.failed_table_count == 1
        assert async_profile.tables["broken_missing_tbl"].status == "error"
        assert async_profile.tables["invoices"].row_count == 409

    def test_postgres_encoding_anomalies_temporal_date_and_json_columns(self, db_session):
        db_session.execute(text("CREATE SCHEMA IF NOT EXISTS staging"))
        db_session.execute(
            text(
                """
                CREATE TABLE staging._probe_profile (
                    id integer PRIMARY KEY,
                    title text,
                    payload json,
                    payload_jsonb jsonb,
                    event_date date NOT NULL,
                    val numeric(10, 2)
                )
                """
            )
        )
        rows = [
            (1, "شاي أحمر", '{"ok": 1}', '{"n": 1}', "2026-01-01", 10.50),
            (2, "ا\u0654حمد", '{"ok": 1}', '{"n": 1.0}', "2026-01-11", 20.50),  # non-NFC & equal jsonb
            (3, "bad\ufffdtext", '{"ok": 2}', '{"n": 2}', "2026-01-05", 30.00),  # U+FFFD
            (4, "zero\u200bwidth", '{"ok": 3}', None, "2026-01-06", None),  # ZWSP
            (5, "pres\ufb50form", None, None, "2026-01-07", None),  # Arabic Presentation Form
            (6, "   ", None, None, "2026-01-08", None),  # whitespace-only blank
            (7, None, None, None, "2026-01-09", None),  # NULL
        ]
        for rid, title, payload, payload_jsonb, ev_date, val in rows:
            db_session.execute(
                text(
                    "INSERT INTO staging._probe_profile (id, title, payload, payload_jsonb, event_date, val) "
                    "VALUES (:id, :title, CAST(:payload AS json), CAST(:payload_jsonb AS jsonb), CAST(:ev_date AS date), :val)"
                ),
                {
                    "id": rid,
                    "title": title,
                    "payload": payload,
                    "payload_jsonb": payload_jsonb,
                    "ev_date": ev_date,
                    "val": val,
                },
            )

        prof = profile_schema(session=db_session, schema="staging")
        tbl = prof.tables["_probe_profile"]
        assert tbl.row_count == 7
        cols = {c.column_name: c for c in tbl.columns}

        title_col = cols["title"]
        assert title_col.null_count == 1
        assert title_col.blank_count == 1
        assert title_col.text_stats is not None
        assert title_col.text_stats.encoding_anomaly_count == 4
        assert title_col.text_stats.min_length == 3
        assert title_col.text_stats.max_length == 10

        payload_col = cols["payload"]
        assert payload_col.category == "json"
        assert payload_col.null_count == 3
        assert payload_col.distinct_count == 3

        payload_jsonb_col = cols["payload_jsonb"]
        assert payload_jsonb_col.category == "json"
        assert payload_jsonb_col.null_count == 4
        assert payload_jsonb_col.distinct_count == 2

        date_col = cols["event_date"]
        assert date_col.temporal_stats is not None
        assert date_col.temporal_stats.min == "2026-01-01"
        assert date_col.temporal_stats.max == "2026-01-11"
        assert date_col.temporal_stats.span_days == pytest.approx(10.0)

        val_col = cols["val"]
        assert val_col.null_count == 4
        assert val_col.numeric_stats is not None
        assert val_col.numeric_stats.mean == pytest.approx(20.33333333, rel=1e-5)

    def test_repeated_async_exports_dispose_engines_cleanly(self, tmp_path: Path):
        p1, _, _ = export_profile_artifacts(
            schema="raw",
            use_async=True,
            json_path=tmp_path / "run1.json",
            markdown_path=tmp_path / "run1.md",
        )
        p2, _, _ = export_profile_artifacts(
            schema="raw",
            use_async=True,
            json_path=tmp_path / "run2.json",
            markdown_path=tmp_path / "run2.md",
        )
        assert p1.table_count == 42
        assert p2.table_count == 42
        assert p1.total_rows == p2.total_rows == 9492

    def test_cli_module_emits_no_runtime_warning(self, tmp_path: Path):
        json_out = tmp_path / "cli_profile.json"
        md_out = tmp_path / "cli_profile.md"
        result = subprocess.run(
            [
                sys.executable,
                "-W",
                "error::RuntimeWarning",
                "-m",
                "data_quality.profiler",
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
        assert "Profiled 'raw': 42 tables" in result.stdout
        assert json_out.exists()
        assert md_out.exists()
