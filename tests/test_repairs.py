# tests/test_repairs.py
"""
Tests for P3-T04: Deterministic Tier-1 & AI-Assisted Tier-2 Repairs (`raw` -> `staging`).

Unit tests:
- Arabic text NFC/control-char/presentation-form/whitespace cleaning
- Phone normalization (valid -> 01xxxxxxxxx; junk -> NULL + issue_code)
- Top deterministic catalog candidate extraction
- Immutability guard blocks `target_schema="raw"` with `PermissionError`

Integration tests (`-m integration`, savepoint-isolated `db_session`):
- Full live `raw` -> `staging` clone + Tier-1 + AI-offline graceful Tier-3 flagging:
  - `COUNT(*)` in every `staging` table == `COUNT(*)` in corresponding `raw` table
  - `SUM(unit_sale_price * quantity)` and `SUM(total)` identical between `staging` and `raw`
  - All Tier-1 Arabic, phone, and `name_normalized` rules applied & logged
- Controlled synthetic -> `staging` with mocked `AIAdvisor`:
  - Payment method canonicalization (`"فودافون كاش"` -> `"wallet"`), Arabic cleaning, phone fixes
  - AI product cluster adjudication (`_canonical_product_name`) + `dq_audit.ai_suggestions` trail
  - AI manual-to-catalog matching preserving historical `unit_sale_price` & `total`
  - Duplicate customer flagging (`_is_duplicate_suspect=TRUE`) with zero merges/deletes
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from sqlalchemy import text

from ai.advisor import AIAdvisor
from ai.client import OllamaClient
from data_quality.transform_rules import (
    _top_catalog_candidates,
    clean_arabic_text_tier1,
    normalize_phone_tier1,
    run_repairs,
)


# ---------------------------------------------------------------------------
# Unit Tests
# ---------------------------------------------------------------------------
class TestTransformHelpersUnit:
    """Pure Tier-1 Arabic, phone, candidate, and immutability helper tests."""

    def test_clean_arabic_text_tier1_strips_controls_and_presentation_forms(self):
        dirty = "  \u200bعرض   \ufecb\ufeae\ufebe\u00a06  قطع\nجديد  "
        cleaned = clean_arabic_text_tier1(dirty, multiline_allowed=False)
        assert "\u200b" not in cleaned
        assert "\n" not in cleaned
        assert "  " not in cleaned
        assert cleaned == "عرض عرض 6 قطع جديد"

        multiline = "سطر أول  \nسطر  ثاني"
        assert clean_arabic_text_tier1(multiline, multiline_allowed=True) == "سطر أول\nسطر ثاني"

    def test_normalize_phone_tier1_valid_and_invalid(self):
        assert normalize_phone_tier1("+20 100 123 4567") == ("01001234567", True, None)
        assert normalize_phone_tier1("٠١٠١٢٣٤٥٦٧٨") == ("01012345678", True, None)
        assert normalize_phone_tier1("012-8471-9350") == ("01284719350", True, None)

        val, ok, code = normalize_phone_tier1("N/A")
        assert val is None and ok is False and code == "PLACEHOLDER_STRING"

        val2, ok2, code2 = normalize_phone_tier1("01000000000")
        assert val2 is None and ok2 is False and code2 == "REPEATED_OR_TEST_DIGITS"

        val3, ok3, code3 = normalize_phone_tier1(None)
        assert val3 is None and ok3 is False and code3 == "EMPTY_OR_NULL"

    def test_top_catalog_candidates_ranks_closest_match(self):
        catalog = [
            (1, "ببرونة زجاج 150 مل", "ببرونة زجاج 150 مل"),
            (2, "عرض 6 قطع", "عرض 6 قطع"),
            (3, "كوفرتة قطن مواليد", "كوفرتة قطن مواليد"),
        ]
        cands, mapping = _top_catalog_candidates("عرض ال ٦ قطع", catalog, limit=2)
        assert cands[0] == "عرض 6 قطع"
        assert mapping["عرض 6 قطع"] == 2

    def test_run_repairs_blocks_raw_target_schema(self):
        with pytest.raises(PermissionError, match="immutable|read-only"):
            run_repairs(target_schema="raw")

    @pytest.mark.parametrize("bad_target", ["public", "analytics", "dq_audit"])
    def test_run_repairs_blocks_non_staging_target_schemas(self, bad_target: str):
        with pytest.raises(PermissionError, match="staging|read-only"):
            run_repairs(target_schema=bad_target)

    def test_cli_main_exits_2_on_identical_or_disallowed_schemas(self, monkeypatch):
        import sys

        from data_quality.transform_rules import _cli_main

        monkeypatch.setattr(
            sys, "argv", ["data_quality.transform_rules", "--source", "staging", "--target", "staging"]
        )
        assert _cli_main() == 2

        monkeypatch.setattr(
            sys, "argv", ["data_quality.transform_rules", "--source", "raw", "--target", "analytics"]
        )
        assert _cli_main() == 2


# ---------------------------------------------------------------------------
# Integration Tests (Savepoint-Isolated PostgreSQL `db_session`)
# ---------------------------------------------------------------------------
@pytest.mark.integration
class TestRepairsIntegration:
    """PostgreSQL integration tests for P3-T04 Tier-1 & Tier-2 repairs."""

    def test_live_raw_to_staging_parity_and_ai_offline_resilience(self, db_session):
        """
        Clone all 42 `raw` tables to `staging`, apply Tier-1 repairs, simulate
        Ollama offline -> Tier-3 review flags, verify 100% row & financial parity.
        """
        mock_client = MagicMock(spec=OllamaClient)
        mock_client.is_available.return_value = False
        offline_advisor = AIAdvisor(client=mock_client)

        report = run_repairs(
            session=db_session,
            source_schema="raw",
            target_schema="staging",
            advisor=offline_advisor,
            executed_by="pytest_offline",
        )

        assert report.tables_cloned == 42
        assert report.ai_offline_fallback is True
        assert report.category_inference_skipped_reason == "no_approved_taxonomy"
        assert report.tier3_flagged_unresolved > 0
        assert report.parity is not None
        assert report.parity.tables_checked == 42
        assert report.parity.row_count_mismatches == {}
        assert report.parity.raw_line_total_sum == report.parity.staging_line_total_sum
        assert report.parity.raw_invoice_total_sum == report.parity.staging_invoice_total_sum
        assert report.parity.all_parity_ok is True

        # Check `name_normalized` & `_phone_valid` populated in staging
        null_norm = db_session.execute(
            text("SELECT COUNT(*) FROM staging.customers WHERE name IS NOT NULL AND name_normalized IS NULL")
        ).scalar_one()
        assert null_norm == 0

        checked_phones = db_session.execute(
            text("SELECT COUNT(*) FROM staging.customers WHERE _phone_valid IS NOT NULL")
        ).scalar_one()
        assert checked_phones == 335

        # Duplicate customer suspects flagged without merging/deleting any customer
        stg_cust_cnt = db_session.execute(text("SELECT COUNT(*) FROM staging.customers")).scalar_one()
        assert stg_cust_cnt == 335

        # Re-verify Tier-1 rules pass cleanly on staging
        for tbl_name, col_name in (("customers", "name"), ("products", "name")):
            vals = db_session.execute(
                text(f"SELECT {col_name} FROM staging.{tbl_name} WHERE {col_name} IS NOT NULL")
            ).scalars().all()
            assert all(clean_arabic_text_tier1(v) == v for v in vals)

        non_null_invalid_phones = db_session.execute(
            text(
                "SELECT COUNT(*) FROM staging.customers "
                "WHERE phone IS NOT NULL AND _phone_valid = FALSE"
            )
        ).scalar_one()
        assert non_null_invalid_phones == 0

        bad_methods = db_session.execute(
            text(
                "SELECT COUNT(*) FROM staging.payments "
                "WHERE method NOT IN ('cash', 'instapay', 'wallet', 'cod', 'bank_transfer')"
            )
        ).scalar_one()
        assert bad_methods == 0

        # Repair batch recorded COMPLETED
        batch_status = db_session.execute(
            text("SELECT status FROM dq_audit.repair_batches WHERE batch_id = :bid"),
            {"bid": report.batch_id},
        ).scalar_one()
        assert batch_status == "COMPLETED"

    @pytest.mark.reset_tables("analytics")
    def test_identical_normalized_product_names_are_canonicalized_not_dropped(self, db_session):
        """Tier-1 can collapse a cluster to one distinct name; it must still be resolved and flagged."""
        db_session.execute(text("CREATE SCHEMA IF NOT EXISTS analytics"))
        db_session.execute(text("DROP TABLE IF EXISTS analytics.products CASCADE"))
        db_session.execute(
            text(
                "CREATE TABLE analytics.products ("
                "id integer PRIMARY KEY, name varchar(120), category_id integer)"
            )
        )
        db_session.execute(
            text(
                "INSERT INTO analytics.products VALUES "
                "(1, '  شاي\u200b أخضر  ', NULL),"
                "(2, 'شاي أخضر', NULL)"
            )
        )

        mock_client = MagicMock(spec=OllamaClient)
        mock_client.is_available.return_value = True
        report = run_repairs(
            session=db_session,
            source_schema="analytics",
            target_schema="staging",
            advisor=AIAdvisor(client=mock_client),
            executed_by="pytest_identical_cluster",
        )

        assert report.tier1_product_clusters_canonicalized == 1
        assert report.tier2_product_clusters_resolved == 0
        mock_client.generate_json.assert_not_called()

        rows = db_session.execute(
            text(
                "SELECT id, name, _canonical_product_name, _dq_flags, _dq_status "
                "FROM staging.products ORDER BY id"
            )
        ).mappings().all()
        assert [r["name"] for r in rows] == ["شاي أخضر", "شاي أخضر"]
        assert {r["_canonical_product_name"] for r in rows} == {"شاي أخضر"}
        assert all("DUPLICATE_PRODUCT_IDENTICAL_NAME" in r["_dq_flags"] for r in rows)
        assert {r["_dq_status"] for r in rows} == {"TIER1_REPAIRED"}

    @pytest.mark.reset_tables("analytics")
    def test_synthetic_tier1_and_mocked_ai_tier2_repairs_with_audit_trail(self, db_session):
        """
        Build a miniature dirty source schema (`analytics`) -> `staging`, run Tier-1
        + mocked AI Tier-2 + taxonomy-gated category inference, verify every repair
        and `dq_audit.ai_suggestions` record while keeping historical prices intact.
        """
        db_session.execute(text("CREATE SCHEMA IF NOT EXISTS analytics"))
        for tbl in (
            "payments",
            "manual_product_suggestions",
            "invoice_items",
            "invoices",
            "products",
            "customers",
        ):
            db_session.execute(text(f"DROP TABLE IF EXISTS analytics.{tbl} CASCADE"))
        db_session.execute(
            text(
                "CREATE TABLE analytics.customers ("
                "id integer PRIMARY KEY, name varchar(120), phone varchar(64), "
                "created_at timestamptz, updated_at timestamptz)"
            )
        )
        db_session.execute(
            text(
                "INSERT INTO analytics.customers VALUES "
                "(1, '  أحمد\u200b علي  ', '+20 100 123 4567', NOW(), NOW()),"
                "(2, 'احمد علي', 'N/A', NOW(), NOW() - interval '1 day')"
            )
        )
        db_session.execute(
            text(
                "CREATE TABLE analytics.products ("
                "id integer PRIMARY KEY, name varchar(120), category_id integer, "
                "sale_price numeric(12,2), cost_price numeric(12,2))"
            )
        )
        db_session.execute(
            text(
                "INSERT INTO analytics.products VALUES "
                "(10, 'عرض ال ٦ قطع', NULL, 250.00, 150.00),"
                "(11, 'عرض ست قطع', NULL, 250.00, 150.00)"
            )
        )
        db_session.execute(
            text(
                "CREATE TABLE analytics.invoices ("
                "id integer PRIMARY KEY, total numeric(12,2), shipping_receiver_phone varchar(64))"
            )
        )
        db_session.execute(text("INSERT INTO analytics.invoices VALUES (100, 200.00, '01112345678')"))
        db_session.execute(
            text(
                "CREATE TABLE analytics.invoice_items ("
                "id integer PRIMARY KEY, invoice_id integer, product_id integer, "
                "product_name varchar(120), manual_product boolean, "
                "quantity numeric(12,2), unit_sale_price numeric(12,2), unit_cost_price numeric(12,2))"
            )
        )
        db_session.execute(
            text(
                "INSERT INTO analytics.invoice_items VALUES "
                "(1000, 100, NULL, 'عرض ست قطع خاص', TRUE, 2.00, 100.00, 60.00)"
            )
        )
        db_session.execute(
            text(
                "CREATE TABLE analytics.manual_product_suggestions ("
                "id integer PRIMARY KEY, name varchar(120))"
            )
        )
        db_session.execute(text("INSERT INTO analytics.manual_product_suggestions VALUES (50, 'عرض ال ٦ قطع')"))
        db_session.execute(
            text("CREATE TABLE analytics.payments (id integer PRIMARY KEY, method varchar(64))")
        )
        db_session.execute(text("INSERT INTO analytics.payments VALUES (1, 'فودافون كاش'), (2, 'cash')"))

        # Mock local Ollama responses for Tier-2
        mock_client = MagicMock(spec=OllamaClient)
        mock_client.is_available.return_value = True

        def _fake_generate(prompt: str, **kwargs):
            if "Group these Arabic product names" in prompt:
                return {
                    "groups": [
                        {
                            "canonical": "عرض ال ٦ قطع",
                            "members": ["عرض ال ٦ قطع", "عرض ست قطع"],
                            "confidence": 0.95,
                        }
                    ]
                }
            if "Manual entry:" in prompt:
                # Prompts receive catalog candidate list; pick first candidate
                if '"عرض ال ٦ قطع"' in prompt:
                    return {"matched_candidate": "عرض ال ٦ قطع", "confidence": 0.92}
                return {"matched_candidate": "عرض ست قطع", "confidence": 0.9}
            if "Approved taxonomy" in prompt:
                return {"category": "أطقم هدايا", "confidence": 0.9}
            return None

        mock_client.generate_json.side_effect = _fake_generate
        advisor = AIAdvisor(client=mock_client)

        rep = run_repairs(
            session=db_session,
            source_schema="analytics",
            target_schema="staging",
            advisor=advisor,
            approved_taxonomy=["أطقم هدايا", "رضاعة"],
            executed_by="pytest_ai",
        )

        assert rep.tables_cloned == 6
        assert rep.tier1_arabic_repairs == 1  # trimmed zero-width from customer#1
        assert rep.tier1_payment_repairs == 1  # 'فودافون كاش' -> 'wallet'
        assert rep.tier1_phone_repairs == 1  # '+20 100 123 4567' -> '01001234567'
        assert rep.tier1_phone_nulled == 1  # 'N/A' -> NULL
        assert rep.tier1_temporal_flagged == 1  # customer#2 updated_at < created_at
        assert rep.tier2_product_clusters_resolved == 1
        assert rep.tier2_manual_matches_applied == 2  # 1 manual_product_suggestions + 1 invoice_item
        assert rep.tier2_duplicate_customers_flagged == 2  # customers 1 & 2 flagged, NOT merged
        assert rep.tier2_categories_inferred == 2
        assert rep.parity is not None and rep.parity.all_parity_ok is True

        # Verify Tier-1 outputs in staging
        c1 = db_session.execute(
            text("SELECT name, phone, _phone_valid, _is_duplicate_suspect FROM staging.customers WHERE id = 1")
        ).mappings().one()
        assert c1["name"] == "أحمد علي"
        assert c1["phone"] == "01001234567"
        assert c1["_phone_valid"] is True
        assert c1["_is_duplicate_suspect"] is True

        c2 = db_session.execute(
            text("SELECT phone, _phone_valid, _dq_status, _is_duplicate_suspect FROM staging.customers WHERE id = 2")
        ).mappings().one()
        assert c2["phone"] is None
        assert c2["_phone_valid"] is False
        assert c2["_dq_status"] == "TIER3_REVIEW"
        assert c2["_is_duplicate_suspect"] is True

        p1 = db_session.execute(text("SELECT method FROM staging.payments WHERE id = 1")).scalar_one()
        assert p1 == "wallet"

        # Verify historical invoice_item prices untouched while _matched_product_id populated
        ii = db_session.execute(
            text(
                "SELECT unit_sale_price, quantity, _matched_product_id, _matched_product_name "
                "FROM staging.invoice_items WHERE id = 1000"
            )
        ).mappings().one()
        assert ii["unit_sale_price"] == Decimal("100.00")
        assert ii["quantity"] == Decimal("2.00")
        assert ii["_matched_product_id"] == 10
        assert ii["_matched_product_name"] == "عرض ال ٦ قطع"

        # Verify dq_audit.repair_log and dq_audit.ai_suggestions populated
        log_cnt = db_session.execute(
            text("SELECT COUNT(*) FROM dq_audit.repair_log WHERE batch_id = :bid"),
            {"bid": rep.batch_id},
        ).scalar_one()
        assert log_cnt >= 9

        ai_cnt = db_session.execute(
            text("SELECT COUNT(*) FROM dq_audit.ai_suggestions WHERE batch_id = :bid"),
            {"bid": rep.batch_id},
        ).scalar_one()
        assert ai_cnt >= 2

    @pytest.mark.reset_tables("analytics")
    def test_coderabbit_edge_cases_schema_guards_ambiguity_and_parity_rollback(
        self, db_session, monkeypatch
    ):
        """
        Cover:
        - identical source/target schema rejected
        - missing/tableless source schema rejected
        - TIER3_REVIEW preserved when category inference succeeds later
        - empty catalog manual item flagged TIER2_NO_CATALOG_CANDIDATES
        - duplicate catalog product name flagged TIER2_AMBIGUOUS_CATALOG_PRODUCT_ID
        - offline category inference flagged TIER2_AI_OFFLINE_CATEGORY
        - parity mismatch rolls back clone & marks batch FAILED
        """
        with pytest.raises(ValueError, match="must be distinct"):
            run_repairs(session=db_session, source_schema="staging", target_schema="staging")

        db_session.execute(text("CREATE SCHEMA IF NOT EXISTS analytics"))
        for tbl in (
            "payments",
            "manual_product_suggestions",
            "invoice_items",
            "invoices",
            "products",
            "customers",
        ):
            db_session.execute(text(f"DROP TABLE IF EXISTS analytics.{tbl} CASCADE"))

        # Empty source schema -> ValueError
        with pytest.raises(ValueError, match="contains no tables"):
            run_repairs(session=db_session, source_schema="analytics", target_schema="staging")

        # Setup edge-case tables: temporal anomaly on product + duplicate product names + empty-norm manual item
        db_session.execute(
            text(
                "CREATE TABLE analytics.products ("
                "id integer PRIMARY KEY, name varchar(120), category_id integer, "
                "created_at timestamptz, updated_at timestamptz)"
            )
        )
        db_session.execute(
            text(
                "INSERT INTO analytics.products VALUES "
                "(10, 'عرض 6 قطع', NULL, NOW(), NOW() - interval '1 day'),"
                "(20, 'عرض 6 قطع', NULL, NOW(), NOW())"
            )
        )
        db_session.execute(
            text(
                "CREATE TABLE analytics.manual_product_suggestions "
                "(id integer PRIMARY KEY, name varchar(120))"
            )
        )
        db_session.execute(
            text(
                "INSERT INTO analytics.manual_product_suggestions VALUES "
                "(1, 'عرض ٦ قطع'), (2, '   ')"
            )
        )

        # Case A: offline AI flags TIER2_AI_OFFLINE_CATEGORY
        off_client = MagicMock(spec=OllamaClient)
        off_client.is_available.return_value = False
        rep_off = run_repairs(
            session=db_session,
            source_schema="analytics",
            target_schema="staging",
            advisor=AIAdvisor(client=off_client),
            approved_taxonomy=["أطقم هدايا"],
        )
        assert rep_off.tier3_flagged_unresolved >= 2
        p10_flags = db_session.execute(
            text("SELECT _dq_flags FROM staging.products WHERE id = 10")
        ).scalar_one()
        assert "TIER2_AI_OFFLINE_CATEGORY" in p10_flags

        # Case B: online AI -> temporal TIER3_REVIEW preserved + ambiguous catalog ID flagged
        on_client = MagicMock(spec=OllamaClient)
        on_client.is_available.return_value = True

        def _fake_gen(prompt: str, **kwargs):
            if "Group these Arabic product names" in prompt:
                return {"groups": [{"canonical": "عرض 6 قطع", "members": ["عرض 6 قطع"], "confidence": 0.95}]}
            if "Manual entry:" in prompt:
                return {"matched_candidate": "عرض 6 قطع", "confidence": 0.95}
            if "Approved taxonomy" in prompt:
                return {"category": "أطقم هدايا", "confidence": 0.95}
            return None

        on_client.generate_json.side_effect = _fake_gen
        rep_on = run_repairs(
            session=db_session,
            source_schema="analytics",
            target_schema="staging",
            advisor=AIAdvisor(client=on_client),
            approved_taxonomy=["أطقم هدايا"],
        )
        p10 = db_session.execute(
            text("SELECT _dq_status, _suggested_category FROM staging.products WHERE id = 10")
        ).mappings().one()
        # Product 10 has TEMPORAL_ANOMALY so _dq_status stays TIER3_REVIEW even after category inference
        assert p10["_dq_status"] == "TIER3_REVIEW"
        assert p10["_suggested_category"] == "أطقم هدايا"
        # Product 20 had no temporal anomaly -> becomes TIER2_AI_RESOLVED
        p20_status = db_session.execute(
            text("SELECT _dq_status FROM staging.products WHERE id = 20")
        ).scalar_one()
        assert p20_status == "TIER2_AI_RESOLVED"

        # Ambiguous catalog match flagged instead of picking arbitrary ID
        m1_flags = db_session.execute(
            text("SELECT _dq_flags FROM staging.manual_product_suggestions WHERE id = 1")
        ).scalar_one()
        assert "TIER2_AMBIGUOUS_CATALOG_PRODUCT_ID" in m1_flags
        m2_flags = db_session.execute(
            text("SELECT _dq_flags FROM staging.manual_product_suggestions WHERE id = 2")
        ).scalar_one()
        assert "TIER2_NO_CATALOG_CANDIDATES" in m2_flags
        assert rep_on.tier2_manual_matches_applied == 0

        # Case C: Parity mismatch rolls back staging changes and marks batch FAILED
        from data_quality import transform_rules
        from data_quality.transform_rules import ParityCheckSummary

        monkeypatch.setattr(
            transform_rules,
            "verify_staging_parity",
            lambda *a, **kw: ParityCheckSummary(
                tables_checked=2,
                row_count_mismatches={"products": (2, 1)},
                all_parity_ok=False,
            ),
        )
        # Drop staging.products first so rollback proves it remains absent
        db_session.execute(text("DROP TABLE IF EXISTS staging.products CASCADE"))
        rep_fail = run_repairs(
            session=db_session,
            source_schema="analytics",
            target_schema="staging",
            advisor=AIAdvisor(client=off_client),
        )
        assert rep_fail.parity is not None and rep_fail.parity.all_parity_ok is False
        assert db_session.execute(text("SELECT to_regclass('staging.products')")).scalar_one() is None
        fail_status = db_session.execute(
            text("SELECT status FROM dq_audit.repair_batches WHERE batch_id = :bid"),
            {"bid": rep_fail.batch_id},
        ).scalar_one()
        assert fail_status == "FAILED"

    @pytest.mark.reset_tables("analytics")
    def test_step3b_sanitized_catalog_lookup_and_collision_ambiguity(self, db_session):
        """
        Catalog names containing PII sanitize cleanly in AIAdvisor prompts (`EMAIL_***`)
        and map back to the original catalog product name; distinct catalog products
        that collide after sanitization trigger `TIER2_AMBIGUOUS_CATALOG_PRODUCT_ID`.
        """
        db_session.execute(text("CREATE SCHEMA IF NOT EXISTS analytics"))
        for tbl in (
            "payments",
            "manual_product_suggestions",
            "invoice_items",
            "invoices",
            "products",
            "customers",
        ):
            db_session.execute(text(f"DROP TABLE IF EXISTS analytics.{tbl} CASCADE"))

        db_session.execute(
            text(
                "CREATE TABLE analytics.products ("
                "id integer PRIMARY KEY, name varchar(120), category_id integer, "
                "created_at timestamptz, updated_at timestamptz)"
            )
        )
        db_session.execute(
            text(
                "INSERT INTO analytics.products VALUES "
                "(10, 'عرض support@example.com', NULL, NOW(), NOW()),"
                "(20, 'منتج a@one.com', NULL, NOW(), NOW()),"
                "(21, 'منتج b@two.com', NULL, NOW(), NOW())"
            )
        )
        db_session.execute(
            text(
                "CREATE TABLE analytics.manual_product_suggestions "
                "(id integer PRIMARY KEY, name varchar(120))"
            )
        )
        db_session.execute(
            text(
                "INSERT INTO analytics.manual_product_suggestions VALUES "
                "(1, 'عرض سبورت'), (2, 'منتج أي')"
            )
        )

        mock_client = MagicMock(spec=OllamaClient)
        mock_client.is_available.return_value = True

        def _fake_gen(prompt: str, **kwargs):
            if "Group these Arabic product names" in prompt:
                return {"groups": []}
            if "Manual entry:" in prompt:
                if "عرض سبورت" in prompt:
                    return {"matched_candidate": "عرض EMAIL_***", "confidence": 0.94}
                if "منتج أي" in prompt:
                    return {"matched_candidate": "منتج EMAIL_***", "confidence": 0.94}
            return None

        mock_client.generate_json.side_effect = _fake_gen
        rep = run_repairs(
            session=db_session,
            source_schema="analytics",
            target_schema="staging",
            advisor=AIAdvisor(client=mock_client),
            executed_by="pytest_sanitized_catalog",
        )
        assert rep.tier2_manual_matches_applied == 1

        # Unique sanitized match restores original catalog name & product_id
        m1 = db_session.execute(
            text(
                "SELECT _matched_product_id, _matched_product_name, _dq_flags "
                "FROM staging.manual_product_suggestions WHERE id = 1"
            )
        ).mappings().one()
        assert m1["_matched_product_id"] == 10
        assert m1["_matched_product_name"] == "عرض support@example.com"
        assert "TIER2_AI_CATALOG_MATCHED" in m1["_dq_flags"]

        # Sanitization collision (products 20 & 21 -> 'منتج EMAIL_***') goes to TIER3_REVIEW
        m2 = db_session.execute(
            text(
                "SELECT _matched_product_id, _dq_status, _dq_flags "
                "FROM staging.manual_product_suggestions WHERE id = 2"
            )
        ).mappings().one()
        assert m2["_matched_product_id"] is None
        assert m2["_dq_status"] == "TIER3_REVIEW"
        assert "TIER2_AMBIGUOUS_CATALOG_PRODUCT_ID" in m2["_dq_flags"]
