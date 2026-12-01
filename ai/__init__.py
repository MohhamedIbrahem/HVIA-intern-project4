# ai/__init__.py
"""Local AI package — Ollama client with cloud guard, PII sanitizer, and advisory pipeline."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ai.client import (
        ALLOWED_MODELS,
        LOCAL_HOSTS,
        OllamaClient,
        OllamaResponse,
        SecurityError,
        validate_local_model,
        validate_local_ollama_url,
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


def __getattr__(name: str):
    """Lazily expose AI client APIs."""
    if name in _CLIENT_EXPORTS:
        from ai import client

        return getattr(client, name)
    raise AttributeError(f"module 'ai' has no attribute {name!r}")


__all__ = [
    "ALLOWED_MODELS",
    "LOCAL_HOSTS",
    "OllamaClient",
    "OllamaResponse",
    "SecurityError",
    "validate_local_model",
    "validate_local_ollama_url",
]
