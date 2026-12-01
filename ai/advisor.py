# ai/advisor.py
"""
P3-T02: AI Advisory Pipeline with Strict Validators, Caching & Deterministic Fallback.

Pipeline flow:
1. Deterministic candidate clustering / lookup
2. Normalized-cluster SHA-256 cache lookup (`SuggestionCache`)
3. PII sanitization (`ai.sanitizer`) before every prompt
4. Local `OllamaClient` call (`qwen3.5:4b`) with 1 retry on JSON parse failure
5. Strict Pydantic + structural validation (`REJECTED_BY_VALIDATOR` on violation)
6. Deterministic fallback (`rapidfuzz` / rule mapping) when AI is unavailable or rejected
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field
from rapidfuzz import fuzz

from ai.client import OllamaClient
from ai.prompts import (
    CANONICAL_PAYMENT_METHODS,
    build_category_inference_prompt,
    build_cluster_adjudication_prompt,
    build_manual_catalog_match_prompt,
    build_payment_method_prompt,
)
from ai.sanitizer import sanitize_prompt_inputs, sanitize_text
from config.logging_config import get_logger
from data_quality.rules.arabic_text import normalize_arabic_for_matching

logger = get_logger(__name__)

DEFAULT_CONFIDENCE_THRESHOLD = 0.75
DEFAULT_DETERMINISTIC_FUZZY_THRESHOLD = 88.0

_CANONICAL_PAYMENT_SET = frozenset(CANONICAL_PAYMENT_METHODS)

# Deterministic Egyptian Arabic / English payment method map
_DETERMINISTIC_PAYMENT_MAP: dict[str, str] = {
    "cash": "cash",
    "كاش": "cash",
    "نقدي": "cash",
    "نقدى": "cash",
    "instapay": "instapay",
    "انستا باي": "instapay",
    "انستاباي": "instapay",
    "wallet": "wallet",
    "vodafone cash": "wallet",
    "فودافون كاش": "wallet",
    "اورانج كاش": "wallet",
    "أورانج كاش": "wallet",
    "اتصالات كاش": "wallet",
    "محفظة": "wallet",
    "cod": "cod",
    "الدفع عند الاستلام": "cod",
    "عند الاستلام": "cod",
    "bank_transfer": "bank_transfer",
    "bank transfer": "bank_transfer",
    "تحويل بنكي": "bank_transfer",
    "تحويل": "bank_transfer",
}


# ---------------------------------------------------------------------------
# Typed Output Models
# ---------------------------------------------------------------------------
class ClusterGroup(BaseModel):
    """Single validated product equivalence group."""

    canonical: str
    members: list[str]
    confidence: float = Field(ge=0.0, le=1.0)


class ClusterAdjudicationResult(BaseModel):
    """Result of Arabic product cluster adjudication."""

    groups: list[ClusterGroup]
    status: Literal[
        "ACCEPTED",
        "REJECTED_BY_VALIDATOR",
        "FALLBACK_DETERMINISTIC",
        "CACHE_HIT",
    ]
    validator_reason: str | None = None
    cluster_hash: str


class CategoryInferenceResult(BaseModel):
    """Result of taxonomy-gated product category inference."""

    product_name: str
    category: str | None = None
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    status: Literal[
        "ACCEPTED",
        "REJECTED_BY_VALIDATOR",
        "EXCLUDED_NO_TAXONOMY",
        "FALLBACK_UNAVAILABLE",
    ]
    validator_reason: str | None = None


class PaymentMethodResult(BaseModel):
    """Result of payment method normalization."""

    raw_method: str
    canonical_method: str | None = None
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    status: Literal[
        "ACCEPTED",
        "REJECTED_BY_VALIDATOR",
        "FALLBACK_DETERMINISTIC",
    ]
    validator_reason: str | None = None


class ManualCatalogMatchResult(BaseModel):
    """Result of matching a manual entry against catalog candidates."""

    manual_text: str
    matched_candidate: str | None = None
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    status: Literal[
        "ACCEPTED",
        "REJECTED_BY_VALIDATOR",
        "FALLBACK_DETERMINISTIC",
    ]
    validator_reason: str | None = None


class GoldenBenchmarkMetrics(BaseModel):
    """Precision/recall/F1 metrics for AI+validator vs deterministic baseline."""

    total_items: int
    ai_precision: float
    ai_recall: float
    ai_f1: float
    baseline_precision: float
    baseline_recall: float
    baseline_f1: float


# ---------------------------------------------------------------------------
# Normalized Cluster Hashing & Cache
# ---------------------------------------------------------------------------
def compute_cluster_hash(items: Sequence[str]) -> str:
    """Compute a deterministic SHA-256 key from normalized, sorted unique strings."""
    normalized = sorted({normalize_arabic_for_matching(item) for item in items if item is not None})
    payload = "\n".join(normalized)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def compute_catalog_match_hash(manual_text: str, catalog_candidates: Sequence[str]) -> str:
    """Compute a role-preserving SHA-256 cache key for manual-to-catalog matching."""
    m_norm = normalize_arabic_for_matching(manual_text)
    c_norm = sorted({normalize_arabic_for_matching(c) for c in catalog_candidates if c is not None})
    payload = json.dumps({"manual": m_norm, "candidates": c_norm}, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class SuggestionCache(Protocol):
    """Cache interface keyed by normalized cluster SHA-256 hash."""

    def get(self, cluster_hash: str) -> dict[str, Any] | None: ...

    def put(self, cluster_hash: str, payload: dict[str, Any]) -> None: ...


class InMemorySuggestionCache:
    """Default in-memory suggestion cache keyed by normalized cluster SHA-256 hash."""

    def __init__(self) -> None:
        self._store: dict[str, dict[str, Any]] = {}

    def get(self, cluster_hash: str) -> dict[str, Any] | None:
        return self._store.get(cluster_hash)

    def put(self, cluster_hash: str, payload: dict[str, Any]) -> None:
        self._store[cluster_hash] = payload


# ---------------------------------------------------------------------------
# Strict Structural Validators
# ---------------------------------------------------------------------------
def validate_cluster_adjudication(
    raw_json: dict[str, Any],
    input_strings: Sequence[str],
    *,
    confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
) -> tuple[bool, list[ClusterGroup], str | None]:
    """
    Strictly validate AI cluster output:
    - `groups` must be a non-empty list
    - Every member must match an input string identically
    - Groups must be disjoint (no duplicate member across groups)
    - `canonical` must be an exact member or match a member after Arabic normalization
    - Every group's `confidence >= confidence_threshold`
    """
    raw_groups = raw_json.get("groups")
    if not isinstance(raw_groups, list) or not raw_groups:
        return False, [], "missing_or_empty_groups"

    input_set = set(input_strings)
    seen_members: set[str] = set()
    validated: list[ClusterGroup] = []

    for grp in raw_groups:
        if not isinstance(grp, dict):
            return False, [], "invalid_group_object"
        try:
            parsed = ClusterGroup.model_validate(grp)
        except Exception:  # noqa: BLE001
            return False, [], "invalid_group_schema"

        if not parsed.members:
            return False, [], "empty_group_members"
        if parsed.confidence < confidence_threshold:
            return False, [], f"below_confidence_threshold:{parsed.confidence:.2f}"

        for member in parsed.members:
            if member not in input_set:
                return False, [], f"invented_member:{member}"
            if member in seen_members:
                return False, [], f"overlapping_member:{member}"
            seen_members.add(member)

        # Canonical must be a member or normalized match of a member (zero invented names)
        member_norm_set = {normalize_arabic_for_matching(m) for m in parsed.members}
        if parsed.canonical not in parsed.members and (
            normalize_arabic_for_matching(parsed.canonical) not in member_norm_set
        ):
            return False, [], f"invented_canonical:{parsed.canonical}"

        validated.append(parsed)

    if seen_members != input_set:
        missing = sorted(input_set - seen_members)
        return False, [], f"incomplete_cluster_coverage:{missing}"

    return True, validated, None


def validate_category_inference(
    raw_json: dict[str, Any],
    approved_taxonomy: Sequence[str],
    *,
    confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
) -> tuple[bool, str | None, float, str | None]:
    """Validate that `category` is in `approved_taxonomy` and meets confidence threshold."""
    category = raw_json.get("category")
    conf_raw = raw_json.get("confidence", 0.0)
    try:
        conf = float(conf_raw)
    except (TypeError, ValueError):
        return False, None, 0.0, "invalid_confidence"

    if not (0.0 <= conf <= 1.0):
        return False, None, 0.0, "confidence_out_of_range"
    if not isinstance(category, str) or category not in set(approved_taxonomy):
        return False, None, conf, f"out_of_taxonomy:{category}"
    if conf < confidence_threshold:
        return False, None, conf, f"below_confidence_threshold:{conf:.2f}"
    return True, category, conf, None


def validate_payment_method(
    raw_json: dict[str, Any],
    *,
    confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
) -> tuple[bool, str | None, float, str | None]:
    """Validate that `canonical_method` is in `CANONICAL_PAYMENT_METHODS` and meets confidence."""
    method = raw_json.get("canonical_method")
    conf_raw = raw_json.get("confidence", 0.0)
    try:
        conf = float(conf_raw)
    except (TypeError, ValueError):
        return False, None, 0.0, "invalid_confidence"

    if not (0.0 <= conf <= 1.0):
        return False, None, 0.0, "confidence_out_of_range"
    if not isinstance(method, str) or method not in _CANONICAL_PAYMENT_SET:
        return False, None, conf, f"invalid_canonical_method:{method}"
    if conf < confidence_threshold:
        return False, None, conf, f"below_confidence_threshold:{conf:.2f}"
    return True, method, conf, None


def validate_manual_catalog_match(
    raw_json: dict[str, Any],
    catalog_candidates: Sequence[str],
    *,
    confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
) -> tuple[bool, str | None, float, str | None]:
    """Validate that `matched_candidate` is None or identically in `catalog_candidates`."""
    if "matched_candidate" not in raw_json or "confidence" not in raw_json:
        return False, None, 0.0, "missing_required_fields"
    cand = raw_json["matched_candidate"]
    conf_raw = raw_json["confidence"]
    if isinstance(conf_raw, bool):
        return False, None, 0.0, "invalid_confidence"
    try:
        conf = float(conf_raw)
    except (TypeError, ValueError):
        return False, None, 0.0, "invalid_confidence"

    if not (0.0 <= conf <= 1.0):
        return False, None, 0.0, "confidence_out_of_range"
    if cand is None:
        return True, None, conf, None
    if not isinstance(cand, str) or cand not in set(catalog_candidates):
        return False, None, conf, f"invented_catalog_candidate:{cand}"
    if conf < confidence_threshold:
        return False, None, conf, f"below_confidence_threshold:{conf:.2f}"
    return True, cand, conf, None


# ---------------------------------------------------------------------------
# Deterministic Fallbacks (`rapidfuzz` & Rule Maps)
# ---------------------------------------------------------------------------
def deterministic_cluster_fallback(
    candidates: Sequence[str],
    *,
    fuzzy_threshold: float = DEFAULT_DETERMINISTIC_FUZZY_THRESHOLD,
) -> list[ClusterGroup]:
    """Group strings deterministically using `normalize_arabic_for_matching` + `rapidfuzz`."""
    items = list(dict.fromkeys(candidates))
    if not items:
        return []

    norms = [normalize_arabic_for_matching(x) for x in items]
    used = [False] * len(items)
    groups: list[ClusterGroup] = []

    for i, item in enumerate(items):
        if used[i]:
            continue
        used[i] = True
        members = [item]
        for j in range(i + 1, len(items)):
            if used[j]:
                continue
            if norms[i] == norms[j] or fuzz.token_sort_ratio(norms[i], norms[j]) >= fuzzy_threshold:
                used[j] = True
                members.append(items[j])
        groups.append(
            ClusterGroup(
                canonical=members[0],
                members=members,
                confidence=1.0 if len({norms[items.index(m)] for m in members}) == 1 else 0.85,
            )
        )
    return groups


def deterministic_payment_fallback(raw_method: str) -> str | None:
    """Map raw payment method string deterministically when possible."""
    norm = normalize_arabic_for_matching(raw_method).lower()
    if norm in _DETERMINISTIC_PAYMENT_MAP:
        return _DETERMINISTIC_PAYMENT_MAP[norm]
    if "insta" in norm or "انستا" in norm:
        return "instapay"
    if (
        "vodafone" in norm
        or "فودافون" in norm
        or "orange" in norm
        or "اورانج" in norm
        or "اتصالات" in norm
        or "etisalat" in norm
        or "wallet" in norm
        or "محفظ" in norm
    ):
        return "wallet"
    if "كاش" in norm or "cash" in norm:
        return "cash"
    if "استلام" in norm or "cod" in norm:
        return "cod"
    if "تحويل" in norm or "bank" in norm:
        return "bank_transfer"
    return None


def deterministic_catalog_match_fallback(
    manual_text: str,
    catalog_candidates: Sequence[str],
    *,
    fuzzy_threshold: float = DEFAULT_DETERMINISTIC_FUZZY_THRESHOLD,
) -> tuple[str | None, float]:
    """Return best matching catalog candidate using `normalize_arabic_for_matching` + `rapidfuzz`."""
    if not catalog_candidates:
        return None, 0.0
    m_norm = normalize_arabic_for_matching(manual_text)
    best_cand: str | None = None
    best_score = 0.0
    for cand in catalog_candidates:
        c_norm = normalize_arabic_for_matching(cand)
        if m_norm == c_norm:
            return cand, 1.0
        score = float(fuzz.token_sort_ratio(m_norm, c_norm))
        if score > best_score:
            best_score = score
            best_cand = cand
    if best_cand is not None and best_score >= fuzzy_threshold:
        return best_cand, round(best_score / 100.0, 3)
    return None, round(best_score / 100.0, 3)


# ---------------------------------------------------------------------------
# AIAdvisor Orchestrator
# ---------------------------------------------------------------------------
class AIAdvisor:
    """
    Advisory pipeline combining PII sanitization, cluster-hash caching,
    local `OllamaClient` calls (with 1 JSON retry), strict validators, and
    deterministic fallbacks.
    """

    def __init__(
        self,
        *,
        client: OllamaClient | None = None,
        cache: SuggestionCache | None = None,
        confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
    ) -> None:
        self.client = client if client is not None else OllamaClient()
        self.cache: SuggestionCache = cache if cache is not None else InMemorySuggestionCache()
        self.confidence_threshold = float(confidence_threshold)

    def _call_json_with_retry(
        self,
        *,
        system: str,
        prompt: str,
        schema: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Call Ollama JSON endpoint, retrying once on malformed JSON / None."""
        for attempt in range(2):
            parsed = self.client.generate_json(prompt, system=system, schema=schema, temperature=0.0)
            if parsed is not None:
                return parsed
            logger.debug("AIAdvisor JSON retry triggered (attempt=%d)", attempt + 1)
        return None

    def adjudicate_cluster(
        self,
        candidates: Sequence[str],
        *,
        customer_names: Sequence[str] = (),
        addresses: Sequence[str] = (),
    ) -> ClusterAdjudicationResult:
        """Adjudicate a candidate Arabic product cluster with cache, sanitizer, validator, and fallback."""
        sanitized = sanitize_prompt_inputs(candidates, customer_names=customer_names, addresses=addresses)
        cluster_hash = compute_cluster_hash(sanitized)

        cached = self.cache.get(cluster_hash)
        if cached is not None:
            ok, groups, _ = validate_cluster_adjudication(
                cached,
                sanitized,
                confidence_threshold=self.confidence_threshold,
            )
            if ok:
                return ClusterAdjudicationResult(
                    groups=groups,
                    status="CACHE_HIT",
                    cluster_hash=cluster_hash,
                )

        system, prompt, schema = build_cluster_adjudication_prompt(sanitized)
        raw = self._call_json_with_retry(system=system, prompt=prompt, schema=schema)
        if raw is None:
            return ClusterAdjudicationResult(
                groups=deterministic_cluster_fallback(sanitized),
                status="FALLBACK_DETERMINISTIC",
                validator_reason="ollama_unavailable_or_invalid_json",
                cluster_hash=cluster_hash,
            )

        ok, groups, reason = validate_cluster_adjudication(
            raw,
            sanitized,
            confidence_threshold=self.confidence_threshold,
        )
        if not ok:
            logger.warning("Cluster adjudication rejected by validator (%s)", reason)
            return ClusterAdjudicationResult(
                groups=deterministic_cluster_fallback(sanitized),
                status="REJECTED_BY_VALIDATOR",
                validator_reason=reason,
                cluster_hash=cluster_hash,
            )

        self.cache.put(cluster_hash, {"groups": [g.model_dump() for g in groups]})
        return ClusterAdjudicationResult(
            groups=groups,
            status="ACCEPTED",
            cluster_hash=cluster_hash,
        )

    def infer_category(
        self,
        product_name: str,
        approved_taxonomy: Sequence[str],
        *,
        customer_names: Sequence[str] = (),
        addresses: Sequence[str] = (),
    ) -> CategoryInferenceResult:
        """Classify a product into `approved_taxonomy` only (excluded if taxonomy empty)."""
        sanitized_name = sanitize_text(product_name, customer_names=customer_names, addresses=addresses)
        if not approved_taxonomy:
            return CategoryInferenceResult(
                product_name=sanitized_name,
                category=None,
                confidence=0.0,
                status="EXCLUDED_NO_TAXONOMY",
                validator_reason="no_approved_taxonomy",
            )

        system, prompt, schema = build_category_inference_prompt(sanitized_name, approved_taxonomy)
        raw = self._call_json_with_retry(system=system, prompt=prompt, schema=schema)
        if raw is None:
            return CategoryInferenceResult(
                product_name=sanitized_name,
                status="FALLBACK_UNAVAILABLE",
                validator_reason="ollama_unavailable_or_invalid_json",
            )

        ok, category, conf, reason = validate_category_inference(
            raw,
            approved_taxonomy,
            confidence_threshold=self.confidence_threshold,
        )
        if not ok:
            return CategoryInferenceResult(
                product_name=sanitized_name,
                category=None,
                confidence=conf,
                status="REJECTED_BY_VALIDATOR",
                validator_reason=reason,
            )
        return CategoryInferenceResult(
            product_name=sanitized_name,
            category=category,
            confidence=conf,
            status="ACCEPTED",
        )

    def normalize_payment_method(
        self,
        raw_method: str,
        *,
        customer_names: Sequence[str] = (),
        addresses: Sequence[str] = (),
    ) -> PaymentMethodResult:
        """Normalize a payment method string into one of the 5 canonical codes."""
        sanitized_method = sanitize_text(raw_method, customer_names=customer_names, addresses=addresses)
        det = deterministic_payment_fallback(sanitized_method)
        if det is not None:
            return PaymentMethodResult(
                raw_method=sanitized_method,
                canonical_method=det,
                confidence=1.0,
                status="FALLBACK_DETERMINISTIC",
            )

        system, prompt, schema = build_payment_method_prompt(sanitized_method)
        raw = self._call_json_with_retry(system=system, prompt=prompt, schema=schema)
        if raw is None:
            return PaymentMethodResult(
                raw_method=sanitized_method,
                canonical_method=None,
                confidence=0.0,
                status="FALLBACK_DETERMINISTIC",
                validator_reason="ollama_unavailable_or_invalid_json",
            )

        ok, canonical, conf, reason = validate_payment_method(
            raw,
            confidence_threshold=self.confidence_threshold,
        )
        if not ok:
            return PaymentMethodResult(
                raw_method=sanitized_method,
                canonical_method=None,
                confidence=conf,
                status="REJECTED_BY_VALIDATOR",
                validator_reason=reason,
            )
        return PaymentMethodResult(
            raw_method=sanitized_method,
            canonical_method=canonical,
            confidence=conf,
            status="ACCEPTED",
        )

    def match_manual_to_catalog(
        self,
        manual_text: str,
        catalog_candidates: Sequence[str],
        *,
        customer_names: Sequence[str] = (),
        addresses: Sequence[str] = (),
    ) -> ManualCatalogMatchResult:
        """Match a manual product entry against top deterministic catalog candidates."""
        sanitized_manual = sanitize_text(manual_text, customer_names=customer_names, addresses=addresses)
        sanitized_cands = sanitize_prompt_inputs(
            catalog_candidates, customer_names=customer_names, addresses=addresses
        )
        cluster_hash = compute_catalog_match_hash(sanitized_manual, sanitized_cands)

        cached = self.cache.get(cluster_hash)
        if cached is not None and "matched_candidate" in cached:
            ok, cand, conf, _ = validate_manual_catalog_match(
                cached,
                sanitized_cands,
                confidence_threshold=self.confidence_threshold,
            )
            if ok:
                return ManualCatalogMatchResult(
                    manual_text=sanitized_manual,
                    matched_candidate=cand,
                    confidence=conf,
                    status="ACCEPTED",
                )

        system, prompt, schema = build_manual_catalog_match_prompt(sanitized_manual, sanitized_cands)
        raw = self._call_json_with_retry(system=system, prompt=prompt, schema=schema)
        if raw is None:
            fb_cand, fb_conf = deterministic_catalog_match_fallback(sanitized_manual, sanitized_cands)
            return ManualCatalogMatchResult(
                manual_text=sanitized_manual,
                matched_candidate=fb_cand,
                confidence=fb_conf,
                status="FALLBACK_DETERMINISTIC",
                validator_reason="ollama_unavailable_or_invalid_json",
            )

        ok, cand, conf, reason = validate_manual_catalog_match(
            raw,
            sanitized_cands,
            confidence_threshold=self.confidence_threshold,
        )
        if not ok:
            fb_cand, fb_conf = deterministic_catalog_match_fallback(sanitized_manual, sanitized_cands)
            return ManualCatalogMatchResult(
                manual_text=sanitized_manual,
                matched_candidate=fb_cand,
                confidence=fb_conf,
                status="REJECTED_BY_VALIDATOR",
                validator_reason=reason,
            )

        self.cache.put(cluster_hash, {"matched_candidate": cand, "confidence": conf})
        return ManualCatalogMatchResult(
            manual_text=sanitized_manual,
            matched_candidate=cand,
            confidence=conf,
            status="ACCEPTED",
        )


# ---------------------------------------------------------------------------
# Golden-Set Evaluation Benchmark
# ---------------------------------------------------------------------------
def _prf(tp: int, fp: int, fn: int) -> tuple[float, float, float]:
    prec = tp / (tp + fp) if (tp + fp) else 0.0
    rec = tp / (tp + fn) if (tp + fn) else 0.0
    f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) else 0.0
    return round(prec, 4), round(rec, 4), round(f1, 4)


def evaluate_golden_set(
    golden_path: str | Any,
    *,
    advisor: AIAdvisor | None = None,
) -> GoldenBenchmarkMetrics:
    """
    Evaluate AI + validator vs deterministic `rapidfuzz` baseline on a labeled
    golden set (`tests/fixtures/ai_golden_set.json`).
    """
    from pathlib import Path

    items = json.loads(Path(golden_path).read_text(encoding="utf-8"))
    adv = advisor if advisor is not None else AIAdvisor()

    ai_tp = ai_fp = ai_fn = 0
    base_tp = base_fp = base_fn = 0

    for item in items:
        expected = item["expected_match"]
        manual_text = item["manual_text"]
        candidates = item["candidates"]

        # Deterministic baseline
        base_pred, _ = deterministic_catalog_match_fallback(manual_text, candidates)
        if expected is not None:
            if base_pred == expected:
                base_tp += 1
            elif base_pred is None:
                base_fn += 1
            else:
                base_fp += 1
                base_fn += 1
        elif base_pred is not None:
            base_fp += 1

        # AI + validator
        ai_res = adv.match_manual_to_catalog(manual_text, candidates)
        ai_pred = ai_res.matched_candidate
        if expected is not None:
            if ai_pred == expected:
                ai_tp += 1
            elif ai_pred is None:
                ai_fn += 1
            else:
                ai_fp += 1
                ai_fn += 1
        elif ai_pred is not None:
            ai_fp += 1

    ai_p, ai_r, ai_f1 = _prf(ai_tp, ai_fp, ai_fn)
    b_p, b_r, b_f1 = _prf(base_tp, base_fp, base_fn)
    return GoldenBenchmarkMetrics(
        total_items=len(items),
        ai_precision=ai_p,
        ai_recall=ai_r,
        ai_f1=ai_f1,
        baseline_precision=b_p,
        baseline_recall=b_r,
        baseline_f1=b_f1,
    )
