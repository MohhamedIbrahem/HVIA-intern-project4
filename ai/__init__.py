# ai/__init__.py
"""Local AI package — Ollama client with cloud guard, PII sanitizer, and advisory pipeline."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ai.advisor import (
        AIAdvisor,
        CategoryInferenceResult,
        ClusterAdjudicationResult,
        ClusterGroup,
        GoldenBenchmarkMetrics,
        InMemorySuggestionCache,
        ManualCatalogMatchResult,
        PaymentMethodResult,
        compute_cluster_hash,
        evaluate_golden_set,
    )
    from ai.client import (
        ALLOWED_MODELS,
        LOCAL_HOSTS,
        OllamaClient,
        OllamaResponse,
        SecurityError,
        validate_local_model,
        validate_local_ollama_url,
    )
    from ai.sanitizer import (
        PIILeakageError,
        assert_no_pii,
        sanitize_prompt_inputs,
        sanitize_text,
    )

_CLIENT_EXPORTS = frozenset(
    {
        "ALLOWED_MODELS",
        "LOCAL_HOSTS",
        "OllamaClient",
        "OllamaResponse",
        "SecurityError",
        "validate_local_model",
        "validate_local_ollama_url",
    }
)

_SANITIZER_EXPORTS = frozenset(
    {
        "PIILeakageError",
        "assert_no_pii",
        "sanitize_prompt_inputs",
        "sanitize_text",
    }
)

_ADVISOR_EXPORTS = frozenset(
    {
        "AIAdvisor",
        "CategoryInferenceResult",
        "ClusterAdjudicationResult",
        "ClusterGroup",
        "GoldenBenchmarkMetrics",
        "InMemorySuggestionCache",
        "ManualCatalogMatchResult",
        "PaymentMethodResult",
        "compute_cluster_hash",
        "evaluate_golden_set",
    }
)


def __getattr__(name: str):
    """Lazily expose AI client, sanitizer, and advisor APIs."""
    if name in _CLIENT_EXPORTS:
        from ai import client

        return getattr(client, name)
    if name in _SANITIZER_EXPORTS:
        from ai import sanitizer

        return getattr(sanitizer, name)
    if name in _ADVISOR_EXPORTS:
        from ai import advisor

        return getattr(advisor, name)
    raise AttributeError(f"module 'ai' has no attribute {name!r}")


__all__ = [
    "ALLOWED_MODELS",
    "LOCAL_HOSTS",
    "AIAdvisor",
    "CategoryInferenceResult",
    "ClusterAdjudicationResult",
    "ClusterGroup",
    "GoldenBenchmarkMetrics",
    "InMemorySuggestionCache",
    "ManualCatalogMatchResult",
    "OllamaClient",
    "OllamaResponse",
    "PIILeakageError",
    "PaymentMethodResult",
    "SecurityError",
    "assert_no_pii",
    "compute_cluster_hash",
    "evaluate_golden_set",
    "sanitize_prompt_inputs",
    "sanitize_text",
    "validate_local_model",
    "validate_local_ollama_url",
]
