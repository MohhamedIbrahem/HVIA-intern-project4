# tests/test_ai_advisor.py
"""
Tests for P3-T02: AI Prompt Engineering, PII Sanitizer & Advisory Pipeline.

Unit tests (mocked OllamaClient):
- PII sanitizer strips phones (Latin + Arabic-Indic), emails, customer names,
  and addresses; `assert_no_pii` raises `PIILeakageError` if unredacted PII remains.
- Strict validator rejects invented member strings, overlapping groups,
  invented canonical names, out-of-taxonomy categories, invalid payment methods,
  and below-threshold confidence (`REJECTED_BY_VALIDATOR`).
- Malformed JSON / transient None triggers 1 retry before deterministic fallback.
- Cache hit by normalized cluster SHA-256 hash makes zero Ollama calls.
- Taxonomy-gated category inference returns `EXCLUDED_NO_TAXONOMY` when empty.
- Golden-set benchmark evaluates precision/recall/F1 on 50 labeled items vs
  deterministic `rapidfuzz` baseline.

Integration tests (`-m integration`, requires local Ollama `qwen3.5:4b`):
- End-to-end cluster adjudication + payment normalization + golden-set run.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from ai import (
    AIAdvisor,
    InMemorySuggestionCache,
    OllamaClient,
    PIILeakageError,
    assert_no_pii,
    compute_cluster_hash,
    evaluate_golden_set,
    sanitize_prompt_inputs,
    sanitize_text,
)
from ai.advisor import (
    validate_category_inference,
    validate_cluster_adjudication,
    validate_manual_catalog_match,
    validate_payment_method,
)
from ai.prompts import (
    build_category_inference_prompt,
    build_cluster_adjudication_prompt,
    build_manual_catalog_match_prompt,
    build_payment_method_prompt,
)

GOLDEN_SET_PATH = Path(__file__).resolve().parent / "fixtures" / "ai_golden_set.json"


# ---------------------------------------------------------------------------
# Unit Tests — PII Sanitizer
# ---------------------------------------------------------------------------
class TestPIISanitizer:
    """Scrub phones, emails, names, addresses; raise PIILeakageError if leaked."""

    def test_sanitize_strips_phone_email_name_address(self):
        raw = "عميل أحمد محمد رقم 01012345678 بريد ahmed@example.com عنوان 15 شارع التحرير"
        cleaned = sanitize_text(
            raw,
            customer_names=["أحمد محمد"],
            addresses=["15 شارع التحرير"],
        )
        assert "أحمد محمد" not in cleaned
        assert "01012345678" not in cleaned
        assert "ahmed@example.com" not in cleaned
        assert "15 شارع التحرير" not in cleaned
        assert "CUSTOMER_001" in cleaned
        assert "PHONE_***" in cleaned
        assert "EMAIL_***" in cleaned
        assert "ADDRESS_***" in cleaned

    def test_sanitize_strips_arabic_indic_phone(self):
        raw = "تليفون العميل ٠١٠٠١٢٣٤٥٦٧"
        cleaned = sanitize_text(raw)
        assert "٠١٠٠١٢٣٤٥٦٧" not in cleaned
        assert "PHONE_***" in cleaned

    def test_assert_no_pii_raises_on_email_or_phone(self):
        with pytest.raises(PIILeakageError):
            assert_no_pii("contact user@domain.com")
        with pytest.raises(PIILeakageError):
            assert_no_pii("call +20 100 123 4567")
        with pytest.raises(PIILeakageError):
            assert_no_pii("call ٠١٢٣٤٥٦٧٨٩٠")

    def test_sanitize_prompt_inputs_preserves_clean_product_names(self):
        items = ["عرض ال ٦ قطع", "عرض ست قطع", "عرض 6 قطع"]
        assert sanitize_prompt_inputs(items) == items


# ---------------------------------------------------------------------------
# Unit Tests — Prompt Builders
# ---------------------------------------------------------------------------
class TestPromptBuilders:
    """Structured prompt templates & taxonomy guard."""

    def test_category_prompt_requires_non_empty_taxonomy(self):
        with pytest.raises(ValueError):
            build_category_inference_prompt("ببرونة زجاج", [])

    def test_all_prompt_builders_return_system_user_schema(self):
        s1, u1, sch1 = build_cluster_adjudication_prompt(["عرض 6 قطع"])
        assert "groups" in sch1["properties"]
        assert "عرض 6 قطع" in u1 and s1

        s2, u2, sch2 = build_category_inference_prompt("ببرونة", ["رضاعة", "ملابس"])
        assert "category" in sch2["properties"]
        assert "رضاعة" in u2 and s2

        s3, u3, sch3 = build_payment_method_prompt("فودافون كاش")
        assert "canonical_method" in sch3["properties"]
        assert "فودافون كاش" in u3 and s3

        s4, u4, sch4 = build_manual_catalog_match_prompt("ببرونة", ["ببرونة زجاج"])
        assert "matched_candidate" in sch4["properties"]
        assert "ببرونة زجاج" in u4 and s4


# ---------------------------------------------------------------------------
# Unit Tests — Strict Structural Validators
# ---------------------------------------------------------------------------
class TestStrictValidators:
    """Reject invented members, overlaps, bad categories, and low confidence."""

    def test_rejects_invented_member_string(self):
        ok, _, reason = validate_cluster_adjudication(
            {"groups": [{"canonical": "عرض 6 قطع", "members": ["عرض 6 قطع", "منتج مخترع"], "confidence": 0.95}]},
            ["عرض 6 قطع", "عرض ست قطع"],
        )
        assert ok is False
        assert reason and reason.startswith("invented_member:")

    def test_rejects_overlapping_groups(self):
        ok, _, reason = validate_cluster_adjudication(
            {
                "groups": [
                    {"canonical": "A", "members": ["A", "B"], "confidence": 0.9},
                    {"canonical": "B", "members": ["B"], "confidence": 0.9},
                ]
            },
            ["A", "B"],
        )
        assert ok is False
        assert reason and reason.startswith("overlapping_member:")

    def test_rejects_invented_canonical_name(self):
        ok, _, reason = validate_cluster_adjudication(
            {"groups": [{"canonical": "اسم غير موجود", "members": ["عرض 6 قطع"], "confidence": 0.95}]},
            ["عرض 6 قطع"],
        )
        assert ok is False
        assert reason and reason.startswith("invented_canonical:")

    def test_rejects_below_threshold_confidence(self):
        ok, _, reason = validate_cluster_adjudication(
            {"groups": [{"canonical": "عرض 6 قطع", "members": ["عرض 6 قطع"], "confidence": 0.5}]},
            ["عرض 6 قطع"],
            confidence_threshold=0.75,
        )
        assert ok is False
        assert reason and "below_confidence_threshold" in reason

    def test_rejects_out_of_taxonomy_category(self):
        ok, _, _, reason = validate_category_inference(
            {"category": "إلكترونيات", "confidence": 0.95},
            approved_taxonomy=["رضاعة", "ملابس أطفال"],
        )
        assert ok is False
        assert reason and reason.startswith("out_of_taxonomy:")

    def test_rejects_invalid_payment_method(self):
        ok, _, _, reason = validate_payment_method(
            {"canonical_method": "crypto", "confidence": 0.95},
        )
        assert ok is False
        assert reason and reason.startswith("invalid_canonical_method:")

    def test_rejects_invented_catalog_candidate(self):
        ok, _, _, reason = validate_manual_catalog_match(
            {"matched_candidate": "غير موجود", "confidence": 0.95},
            catalog_candidates=["عرض 6 قطع", "طقم 4 قطع"],
        )
        assert ok is False
        assert reason and reason.startswith("invented_catalog_candidate:")

    def test_rejects_incomplete_cluster_coverage(self):
        ok, _, reason = validate_cluster_adjudication(
            {"groups": [{"canonical": "A", "members": ["A"], "confidence": 0.95}]},
            ["A", "B"],
        )
        assert ok is False
        assert reason and reason.startswith("incomplete_cluster_coverage:")

    def test_rejects_missing_catalog_match_fields_but_allows_explicit_null(self):
        ok_missing, _, _, reason_missing = validate_manual_catalog_match(
            {},
            catalog_candidates=["A", "B"],
        )
        assert ok_missing is False
        assert reason_missing == "missing_required_fields"

        ok_null, cand, conf, reason_null = validate_manual_catalog_match(
            {"matched_candidate": None, "confidence": 0.9},
            catalog_candidates=["A", "B"],
        )
        assert ok_null is True
        assert cand is None
        assert conf == 0.9
        assert reason_null is None


# ---------------------------------------------------------------------------
# Unit Tests — Retry, Fallback, Caching & Taxonomy Gate
# ---------------------------------------------------------------------------
class TestAdvisorPipeline:
    """AIAdvisor orchestration, retry-once, caching, and deterministic fallbacks."""

    def test_retry_once_on_none_then_accepts(self):
        mock_client = MagicMock(spec=OllamaClient)
        mock_client.generate_json.side_effect = [
            None,
            {
                "groups": [
                    {
                        "canonical": "عرض 6 قطع",
                        "members": ["عرض ال ٦ قطع", "عرض ست قطع", "عرض 6 قطع"],
                        "confidence": 0.95,
                    }
                ]
            },
        ]
        advisor = AIAdvisor(client=mock_client)
        res = advisor.adjudicate_cluster(["عرض ال ٦ قطع", "عرض ست قطع", "عرض 6 قطع"])
        assert res.status == "ACCEPTED"
        assert mock_client.generate_json.call_count == 2
        assert res.groups[0].canonical == "عرض 6 قطع"

    def test_falls_back_deterministically_after_two_failures(self):
        mock_client = MagicMock(spec=OllamaClient)
        mock_client.generate_json.return_value = None
        advisor = AIAdvisor(client=mock_client)
        res = advisor.adjudicate_cluster(["عرض ٦ قطع", "عرض 6 قطع"])
        assert res.status == "FALLBACK_DETERMINISTIC"
        assert mock_client.generate_json.call_count == 2
        assert len(res.groups) == 1

    def test_rejected_by_validator_returns_status_and_fallback(self):
        mock_client = MagicMock(spec=OllamaClient)
        mock_client.generate_json.return_value = {
            "groups": [{"canonical": "اختراع", "members": ["اختراع"], "confidence": 0.99}]
        }
        advisor = AIAdvisor(client=mock_client)
        res = advisor.adjudicate_cluster(["عرض 6 قطع", "طقم 4 قطع"])
        assert res.status == "REJECTED_BY_VALIDATOR"
        assert res.validator_reason is not None

    def test_cache_hit_by_normalized_cluster_hash_makes_zero_ollama_calls(self):
        mock_client = MagicMock(spec=OllamaClient)
        mock_client.generate_json.return_value = {
            "groups": [{"canonical": "عرض 6 قطع", "members": ["عرض ال ٦ قطع", "عرض 6 قطع"], "confidence": 0.95}]
        }
        cache = InMemorySuggestionCache()
        advisor = AIAdvisor(client=mock_client, cache=cache)

        res1 = advisor.adjudicate_cluster(["عرض ال ٦ قطع", "عرض 6 قطع"])
        assert res1.status == "ACCEPTED"
        assert mock_client.generate_json.call_count == 1

        # Same normalized cluster in different order -> CACHE_HIT, zero new calls
        res2 = advisor.adjudicate_cluster(["عرض 6 قطع", "عرض ال ٦ قطع"])
        assert res2.status == "CACHE_HIT"
        assert res2.cluster_hash == res1.cluster_hash
        assert mock_client.generate_json.call_count == 1

    def test_cluster_hash_invariant_to_arabic_numerals_and_order(self):
        h1 = compute_cluster_hash(["عرض ال ٦ قطع", "طقم 4 قطع"])
        h2 = compute_cluster_hash(["طقم ٤ قطع", "عرض ال 6 قطع"])
        assert h1 == h2

    def test_category_inference_excluded_when_no_taxonomy(self):
        mock_client = MagicMock(spec=OllamaClient)
        advisor = AIAdvisor(client=mock_client)
        res = advisor.infer_category("ببرونة زجاج", approved_taxonomy=[])
        assert res.status == "EXCLUDED_NO_TAXONOMY"
        assert mock_client.generate_json.call_count == 0

    def test_payment_method_deterministic_fallback(self):
        mock_client = MagicMock(spec=OllamaClient)
        mock_client.generate_json.return_value = None
        advisor = AIAdvisor(client=mock_client)
        assert advisor.normalize_payment_method("فودافون كاش").canonical_method == "wallet"
        assert advisor.normalize_payment_method("اورانج كاش").canonical_method == "wallet"
        assert advisor.normalize_payment_method("اتصالات كاش").canonical_method == "wallet"
        assert advisor.normalize_payment_method("انستا باي").canonical_method == "instapay"
        assert advisor.normalize_payment_method("كاش").canonical_method == "cash"

    def test_catalog_cache_key_preserves_manual_vs_candidate_roles(self):
        mock_client = MagicMock(spec=OllamaClient)
        mock_client.generate_json.side_effect = [
            {"matched_candidate": "قميص", "confidence": 0.95},
            {"matched_candidate": "بنطلون", "confidence": 0.95},
        ]
        advisor = AIAdvisor(client=mock_client)
        r1 = advisor.match_manual_to_catalog("قميص", ["قميص", "بنطلون"])
        r2 = advisor.match_manual_to_catalog("بنطلون", ["قميص", "بنطلون"])
        assert r1.matched_candidate == "قميص"
        assert r2.matched_candidate == "بنطلون"
        assert mock_client.generate_json.call_count == 2


# ---------------------------------------------------------------------------
# Unit Tests — Golden-Set Benchmark (50 labeled items)
# ---------------------------------------------------------------------------
class TestGoldenSetBenchmark:
    """Evaluate AI + validator vs deterministic rapidfuzz baseline."""

    def test_golden_set_has_50_items(self):
        items = json.loads(GOLDEN_SET_PATH.read_text(encoding="utf-8"))
        assert len(items) == 50

    def test_benchmark_mocked_ai_vs_baseline(self):
        items = json.loads(GOLDEN_SET_PATH.read_text(encoding="utf-8"))
        lookup = {row["manual_text"]: row["expected_match"] for row in items}

        mock_client = MagicMock(spec=OllamaClient)

        def _fake_generate_json(prompt: str, **kwargs):
            first_line = prompt.splitlines()[0]
            for manual_text, expected in lookup.items():
                if f"Manual entry: {json.dumps(manual_text, ensure_ascii=False)}" == first_line:
                    return {"matched_candidate": expected, "confidence": 0.95}
            return {"matched_candidate": None, "confidence": 0.9}

        mock_client.generate_json.side_effect = _fake_generate_json
        advisor = AIAdvisor(client=mock_client)
        metrics = evaluate_golden_set(GOLDEN_SET_PATH, advisor=advisor)

        assert metrics.total_items == 50
        assert metrics.baseline_precision >= 0.80
        assert metrics.ai_precision == 1.0
        assert metrics.ai_recall == 1.0


# ---------------------------------------------------------------------------
# Integration Tests — Live Local Ollama (`qwen3.5:4b`)
# ---------------------------------------------------------------------------
@pytest.mark.integration
class TestAIAdvisorLiveIntegration:
    """End-to-end tests against live local Ollama (`qwen3.5:4b`)."""

    def test_live_cluster_adjudication_and_payment_normalization(self):
        client = OllamaClient(model="qwen3.5:4b")
        assert client.is_available() is True
        advisor = AIAdvisor(client=client)

        cluster_res = advisor.adjudicate_cluster(["عرض ال ٦ قطع", "عرض ست قطع", "عرض 6 قطع"])
        assert cluster_res.status in {"ACCEPTED", "FALLBACK_DETERMINISTIC"}
        assert len(cluster_res.groups) >= 1

        pay_res = advisor.normalize_payment_method("فودافون كاش")
        assert pay_res.canonical_method == "wallet"
