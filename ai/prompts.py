# ai/prompts.py
"""
P3-T02: Structured Prompt Templates & JSON Schemas for Local AI (`qwen3.5:4b`).

Four advisory use cases:
1. Arabic Product Name Cluster Adjudication
2. Taxonomy-Gated Category Inference
3. Payment Method Normalization
4. Manual Product Entry -> Catalog Matching
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

CANONICAL_PAYMENT_METHODS: tuple[str, ...] = (
    "cash",
    "instapay",
    "wallet",
    "cod",
    "bank_transfer",
)

# ---------------------------------------------------------------------------
# 1. Arabic Product Name Cluster Adjudication
# ---------------------------------------------------------------------------
CLUSTER_ADJUDICATION_SYSTEM = (
    "You are an Arabic e-commerce catalog data-quality assistant. "
    "Group the provided product name strings by semantic equivalence and choose "
    "one clean canonical Arabic name for each group. "
    "Rules: Every member in your output MUST match an input string identically. "
    "Each input string may appear in at most one group. Do not invent new names. "
    "Return valid JSON matching the schema."
)

CLUSTER_ADJUDICATION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "groups": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "canonical": {"type": "string"},
                    "members": {"type": "array", "items": {"type": "string"}},
                    "confidence": {"type": "number"},
                },
                "required": ["canonical", "members", "confidence"],
            },
        }
    },
    "required": ["groups"],
}


def build_cluster_adjudication_prompt(candidates: Sequence[str]) -> tuple[str, str, dict[str, Any]]:
    """Build (system, user_prompt, json_schema) for Arabic product cluster adjudication."""
    user_prompt = (
        "Group these Arabic product names into equivalent product groups and pick a canonical name "
        "for each group. Use ONLY the exact input strings as members.\n"
        f"Inputs: {json.dumps(list(candidates), ensure_ascii=False)}"
    )
    return CLUSTER_ADJUDICATION_SYSTEM, user_prompt, CLUSTER_ADJUDICATION_SCHEMA


# ---------------------------------------------------------------------------
# 2. Category Inference (Taxonomy-Gated)
# ---------------------------------------------------------------------------
CATEGORY_INFERENCE_SYSTEM = (
    "You are a product categorization assistant. "
    "Assign the product name to EXACTLY ONE category from the approved taxonomy list. "
    "Never invent categories outside the approved list. Return JSON."
)

CATEGORY_INFERENCE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "category": {"type": "string"},
        "confidence": {"type": "number"},
    },
    "required": ["category", "confidence"],
}


def build_category_inference_prompt(
    product_name: str,
    approved_taxonomy: Sequence[str],
) -> tuple[str, str, dict[str, Any]]:
    """Build (system, user_prompt, json_schema) for taxonomy-gated category inference."""
    if not approved_taxonomy:
        raise ValueError("approved_taxonomy must be non-empty for category inference.")
    user_prompt = (
        f"Product name: {json.dumps(product_name, ensure_ascii=False)}\n"
        f"Approved taxonomy (choose exactly one): {json.dumps(list(approved_taxonomy), ensure_ascii=False)}"
    )
    return CATEGORY_INFERENCE_SYSTEM, user_prompt, CATEGORY_INFERENCE_SCHEMA


# ---------------------------------------------------------------------------
# 3. Payment Method Normalization
# ---------------------------------------------------------------------------
PAYMENT_METHOD_SYSTEM = (
    "You normalize Egyptian Arabic/English payment method strings into one of five "
    f"canonical codes: {', '.join(CANONICAL_PAYMENT_METHODS)}. "
    "Rules: mobile wallets ('فودافون كاش', 'Vodafone Cash', 'اتصالات كاش', 'اورانج كاش', 'محفظة') -> 'wallet'; "
    "'انستا باي' / 'InstaPay' -> 'instapay'; 'كاش' / 'نقدي' -> 'cash'; "
    "'الدفع عند الاستلام' / 'COD' -> 'cod'; 'تحويل بنكي' -> 'bank_transfer'. Return JSON."
)

PAYMENT_METHOD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "canonical_method": {"type": "string", "enum": list(CANONICAL_PAYMENT_METHODS)},
        "confidence": {"type": "number"},
    },
    "required": ["canonical_method", "confidence"],
}


def build_payment_method_prompt(raw_method: str) -> tuple[str, str, dict[str, Any]]:
    """Build (system, user_prompt, json_schema) for payment method normalization."""
    user_prompt = (
        f"Raw payment method: {json.dumps(raw_method, ensure_ascii=False)}\n"
        f"Allowed canonical values: {json.dumps(list(CANONICAL_PAYMENT_METHODS))}"
    )
    return PAYMENT_METHOD_SYSTEM, user_prompt, PAYMENT_METHOD_SCHEMA


# ---------------------------------------------------------------------------
# 4. Manual Product Entry -> Catalog Matching
# ---------------------------------------------------------------------------
MANUAL_CATALOG_MATCH_SYSTEM = (
    "You match a manual invoice product description against a short list of "
    "candidate catalog product names. Return the exact matching candidate string "
    "or null if none match. Never invent a product name. Return JSON."
)

MANUAL_CATALOG_MATCH_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "matched_candidate": {"type": ["string", "null"]},
        "confidence": {"type": "number"},
    },
    "required": ["matched_candidate", "confidence"],
}


def build_manual_catalog_match_prompt(
    manual_text: str,
    catalog_candidates: Sequence[str],
) -> tuple[str, str, dict[str, Any]]:
    """Build (system, user_prompt, json_schema) for manual-to-catalog matching."""
    user_prompt = (
        f"Manual entry: {json.dumps(manual_text, ensure_ascii=False)}\n"
        f"Candidate catalog names (pick one exact string or null): "
        f"{json.dumps(list(catalog_candidates), ensure_ascii=False)}"
    )
    return MANUAL_CATALOG_MATCH_SYSTEM, user_prompt, MANUAL_CATALOG_MATCH_SCHEMA
