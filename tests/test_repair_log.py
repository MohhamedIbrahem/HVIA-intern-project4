# tests/test_repair_log.py
"""
Tests for P3-T03: Repair Log, Lineage & Rollback Engine (`dq_audit`).

Unit tests:
- Immutability guard blocks `raw` / `RAW` with `PermissionError`.
- Audit value JSON encoding/decoding round-trips losslessly.
- DDL includes `repair_batches`, `repair_log`, `lineage_links`, `ai_suggestions`.

Integration tests (`-m integration`, savepoint-isolated `db_session`):
- `apply_repair` creates `repair_batches`, `repair_log`, and `lineage_links` rows.
- `rollback_batch()` reverts `staging` column to `old_value` and marks batch `ROLLED_BACK`.
- Multiple repairs on the same row revert in reverse order to initial value.
- `record_ai_suggestion` upserts into `dq_audit.ai_suggestions`.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from data_quality.repairer import (
    DQ_AUDIT_DDL,
    RepairLogger,
    _decode_audit_value,
    _decode_pk_value,
    _encode_audit_value,
    _encode_pk_value,
    assert_mutable_schema,
    ensure_dq_audit_schema,
)


# ---------------------------------------------------------------------------
# Unit Tests
# ---------------------------------------------------------------------------
class TestRepairerUnit:
    """Immutability guard, DDL completeness, and serialization round-trips."""

    @pytest.mark.parametrize("raw_name", ["raw", "RAW", " Raw ", "dq_audit", "DQ_AUDIT"])
    def test_targeting_raw_schema_raises_permission_error(self, raw_name: str):
        with pytest.raises(PermissionError, match="immutable|read-only"):
            assert_mutable_schema(raw_name)

        logger = RepairLogger(session=object(), ensure_schema=False)  # type: ignore[arg-type]
        with pytest.raises(PermissionError, match="immutable|read-only"):
            logger.apply_repair(
                batch_id="b1",
                schema_name=raw_name,
                table_name="products",
                record_pk=1,
                column_name="name",
                new_value="x",
                rule_id="R1",
                reason="test",
            )

    def test_staging_schema_allowed(self):
        assert assert_mutable_schema("staging") == "staging"

    def test_ddl_defines_all_four_tables(self):
        joined = "\n".join(DQ_AUDIT_DDL)
        assert "dq_audit.repair_batches" in joined
        assert "dq_audit.repair_log" in joined
        assert "dq_audit.lineage_links" in joined
        assert "dq_audit.ai_suggestions" in joined

    @pytest.mark.parametrize(
        "value",
        [
            None,
            0,
            42,
            3.14,
            True,
            False,
            "عرض 6 قطع",
            Decimal(9007199254740993),
            date(2026, 11, 25),
            datetime(2026, 11, 25, 14, 30, tzinfo=UTC),
        ],
    )
    def test_audit_value_round_trip(self, value):
        encoded = _encode_audit_value(value)
        decoded = _decode_audit_value(encoded)
        assert decoded == value
        assert type(decoded) is type(value)

    def test_pk_value_preserves_str_vs_int(self):
        assert _decode_pk_value(_encode_pk_value("001")) == "001"
        assert isinstance(_decode_pk_value(_encode_pk_value("001")), str)
        assert _decode_pk_value(_encode_pk_value(10)) == 10
        assert isinstance(_decode_pk_value(_encode_pk_value(10)), int)

    def test_repairing_pk_column_raises_value_error(self):
        logger = RepairLogger(session=object(), ensure_schema=False)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="primary-key column"):
            logger.apply_repair(
                batch_id="b1",
                schema_name="staging",
                table_name="products",
                record_pk=10,
                column_name="id",
                new_value=20,
                rule_id="R1",
                reason="test",
            )


# ---------------------------------------------------------------------------
# Integration Tests (Savepoint-Isolated PostgreSQL `db_session`)
# ---------------------------------------------------------------------------
@pytest.mark.integration
class TestRepairLogIntegration:
    """PostgreSQL `dq_audit` + `staging` repair and rollback tests."""

    def test_apply_repair_and_rollback_batch(self, db_session):
        ensure_dq_audit_schema(db_session)
        db_session.execute(text("CREATE SCHEMA IF NOT EXISTS staging"))
        db_session.execute(
            text(
                "CREATE TABLE staging._test_products_p3t03 "
                "(id integer PRIMARY KEY, name text, payment_method text)"
            )
        )
        db_session.execute(
            text(
                "INSERT INTO staging._test_products_p3t03 (id, name, payment_method) "
                "VALUES (10, 'عرض ال ٦ قطع', NULL)"
            )
        )

        repairer = RepairLogger(session=db_session, executed_by="pytest")
        with repairer.batch(notes="P3-T03 test batch") as batch_id:
            entry1 = repairer.apply_repair(
                batch_id=batch_id,
                schema_name="staging",
                table_name="_test_products_p3t03",
                record_pk=10,
                column_name="name",
                new_value="عرض 6 قطع",
                rule_id="ARABIC_NORM",
                reason="Normalize Arabic numerals",
                tier="Tier 2 AI-Assist",
                raw_pk=10,
                entity_type="products",
            )
            # Second edit on same column to verify reverse-order rollback
            repairer.apply_repair(
                batch_id=batch_id,
                schema_name="staging",
                table_name="_test_products_p3t03",
                record_pk=10,
                column_name="name",
                new_value="عرض 6 قطع - نهائي",
                rule_id="ARABIC_TRIM",
                reason="Second pass",
                tier="Tier 1 Auto",
            )
            # Repair NULL column
            repairer.apply_repair(
                batch_id=batch_id,
                schema_name="staging",
                table_name="_test_products_p3t03",
                record_pk=10,
                column_name="payment_method",
                new_value="cash",
                rule_id="PAY_NORM",
                reason="Set default cash",
            )

        assert entry1.id is not None

        # Verify staging updated
        row = db_session.execute(
            text("SELECT name, payment_method FROM staging._test_products_p3t03 WHERE id = 10")
        ).mappings().one()
        assert row["name"] == "عرض 6 قطع - نهائي"
        assert row["payment_method"] == "cash"

        # Verify repair_batches, repair_log, lineage_links populated
        batch_row = db_session.execute(
            text("SELECT status FROM dq_audit.repair_batches WHERE batch_id = :bid"),
            {"bid": batch_id},
        ).mappings().one()
        assert batch_row["status"] == "COMPLETED"

        log_cnt = db_session.execute(
            text("SELECT COUNT(*) FROM dq_audit.repair_log WHERE batch_id = :bid"),
            {"bid": batch_id},
        ).scalar()
        assert log_cnt == 3

        lin_cnt = db_session.execute(
            text("SELECT COUNT(*) FROM dq_audit.lineage_links WHERE batch_id = :bid"),
            {"bid": batch_id},
        ).scalar()
        assert lin_cnt == 1

        # Rollback batch -> restores original 'عرض ال ٦ قطع' and NULL
        summary = repairer.rollback_batch(batch_id)
        assert summary.reverted_count == 3
        assert summary.status == "ROLLED_BACK"

        reverted_row = db_session.execute(
            text("SELECT name, payment_method FROM staging._test_products_p3t03 WHERE id = 10")
        ).mappings().one()
        assert reverted_row["name"] == "عرض ال ٦ قطع"
        assert reverted_row["payment_method"] is None

        batch_after = db_session.execute(
            text("SELECT status FROM dq_audit.repair_batches WHERE batch_id = :bid"),
            {"bid": batch_id},
        ).mappings().one()
        assert batch_after["status"] == "ROLLED_BACK"

    def test_record_ai_suggestion_upsert(self, db_session):
        repairer = RepairLogger(session=db_session, executed_by="pytest")
        bid = repairer.start_batch(notes="ai cache test")
        repairer.record_ai_suggestion(
            prompt_hash="sha256_abc123",
            input_summary="['عرض ال ٦ قطع', 'عرض 6 قطع']",
            suggestion_json={"canonical": "عرض 6 قطع", "confidence": 0.95},
            validator_result="PASS",
            status="ACCEPTED",
            batch_id=bid,
        )
        # Upsert same prompt_hash
        repairer.record_ai_suggestion(
            prompt_hash="sha256_abc123",
            input_summary="['عرض ال ٦ قطع', 'عرض 6 قطع']",
            suggestion_json={"canonical": "عرض 6 قطع", "confidence": 0.99},
            validator_result="PASS",
            status="APPLIED",
            batch_id=bid,
            reviewed_by="admin",
        )
        row = db_session.execute(
            text("SELECT status, reviewed_by FROM dq_audit.ai_suggestions WHERE prompt_hash = 'sha256_abc123'")
        ).mappings().one()
        assert row["status"] == "APPLIED"
        assert row["reviewed_by"] == "admin"

    def test_text_pk_date_and_decimal_rollback_and_failed_batch_recovery(self, db_session):
        ensure_dq_audit_schema(db_session)
        db_session.execute(text("CREATE SCHEMA IF NOT EXISTS staging"))
        db_session.execute(
            text(
                "CREATE TABLE staging._test_text_pk_p3t03 "
                "(code text PRIMARY KEY, doc_date date, amount numeric(20, 0) NOT NULL CHECK (amount >= 0))"
            )
        )
        db_session.execute(
            text(
                "INSERT INTO staging._test_text_pk_p3t03 (code, doc_date, amount) "
                "VALUES ('001', DATE '2026-01-01', 9007199254740993)"
            )
        )

        repairer = RepairLogger(session=db_session, executed_by="pytest")
        with repairer.batch(notes="text pk + date + decimal") as bid:
            repairer.apply_repair(
                batch_id=bid,
                schema_name="staging",
                table_name="_test_text_pk_p3t03",
                pk_column="code",
                record_pk="001",
                column_name="doc_date",
                new_value=date(2026, 12, 1),
                rule_id="DATE_FIX",
                reason="Fix date",
            )
            repairer.apply_repair(
                batch_id=bid,
                schema_name="staging",
                table_name="_test_text_pk_p3t03",
                pk_column="code",
                record_pk="001",
                column_name="amount",
                new_value=Decimal(100),
                rule_id="AMT_FIX",
                reason="Update amount",
            )

        summary = repairer.rollback_batch(bid)
        assert summary.reverted_count == 2
        reverted = db_session.execute(
            text("SELECT doc_date, amount FROM staging._test_text_pk_p3t03 WHERE code = '001'")
        ).mappings().one()
        assert reverted["doc_date"] == date(2026, 1, 1)
        assert reverted["amount"] == Decimal(9007199254740993)

        # Failed batch (CHECK violation) recovers external tx via savepoint and records FAILED
        failed_bid = None
        with pytest.raises(IntegrityError), repairer.batch(notes="will fail") as bid2:
            failed_bid = bid2
            repairer.apply_repair(
                batch_id=bid2,
                schema_name="staging",
                table_name="_test_text_pk_p3t03",
                pk_column="code",
                record_pk="001",
                column_name="amount",
                new_value=Decimal(-5),
                rule_id="BAD",
                reason="Violates CHECK",
            )

        assert failed_bid is not None
        status_row = db_session.execute(
            text("SELECT status FROM dq_audit.repair_batches WHERE batch_id = :bid"),
            {"bid": failed_bid},
        ).mappings().one()
        assert status_row["status"] == "FAILED"

    def test_batch_state_machine_and_rollback_savepoint_atomicity(self, db_session):
        ensure_dq_audit_schema(db_session)
        db_session.execute(text("CREATE SCHEMA IF NOT EXISTS staging"))
        db_session.execute(
            text("CREATE TABLE staging._test_atomic_p3t03 (id integer PRIMARY KEY, label text)")
        )
        db_session.execute(
            text("INSERT INTO staging._test_atomic_p3t03 (id, label) VALUES (1, 'orig_1'), (2, 'orig_2')")
        )

        repairer = RepairLogger(session=db_session, executed_by="pytest")
        with repairer.batch(notes="atomic rollback") as bid:
            repairer.apply_repair(
                batch_id=bid,
                schema_name="staging",
                table_name="_test_atomic_p3t03",
                record_pk=1,
                column_name="label",
                new_value="new_1",
                rule_id="R1",
                reason="first",
            )
            repairer.apply_repair(
                batch_id=bid,
                schema_name="staging",
                table_name="_test_atomic_p3t03",
                record_pk=2,
                column_name="label",
                new_value="new_2",
                rule_id="R2",
                reason="second",
            )

        # Cannot append to COMPLETED batch
        with pytest.raises(RuntimeError, match="COMPLETED"):
            repairer.apply_repair(
                batch_id=bid,
                schema_name="staging",
                table_name="_test_atomic_p3t03",
                record_pk=1,
                column_name="label",
                new_value="late",
                rule_id="R3",
                reason="late",
            )

        # Delete row 1 so rollback fails on the 2nd reversed entry; savepoint must undo 1st revert too
        db_session.execute(text("DELETE FROM staging._test_atomic_p3t03 WHERE id = 1"))
        with pytest.raises(LookupError, match="Rollback target row missing.*rowcount=0"):
            repairer.rollback_batch(bid)

        assert db_session.execute(
            text("SELECT id, label FROM staging._test_atomic_p3t03 ORDER BY id")
        ).all() == [(2, "new_2")]
        unreverted = db_session.execute(
            text("SELECT COUNT(*) FROM dq_audit.repair_log WHERE batch_id = :bid AND rolled_back = FALSE"),
            {"bid": bid},
        ).scalar()
        assert unreverted == 2
        assert db_session.execute(
            text("SELECT status FROM dq_audit.repair_batches WHERE batch_id = :bid"),
            {"bid": bid},
        ).scalar_one() == "COMPLETED"

    def test_failure_recording_error_preserves_original_and_caller_transaction(self, db_session):
        ensure_dq_audit_schema(db_session)
        db_session.execute(
            text(
                "ALTER TABLE dq_audit.repair_batches "
                "ADD CONSTRAINT reject_failed_status CHECK (status <> 'FAILED')"
            )
        )
        repairer = RepairLogger(session=db_session, executed_by="pytest")

        with (
            pytest.raises(IntegrityError, match="original_batch_error"),
            repairer.batch() as bid,
        ):
            db_session.execute(
                text(
                    "CREATE TEMP TABLE _test_batch_failure "
                    "(value integer CONSTRAINT original_batch_error CHECK (value > 0))"
                )
            )
            db_session.execute(text("INSERT INTO _test_batch_failure VALUES (0)"))

        status = db_session.execute(
            text("SELECT status FROM dq_audit.repair_batches WHERE batch_id = :bid"),
            {"bid": bid},
        ).scalar_one()
        assert status == "RUNNING"
