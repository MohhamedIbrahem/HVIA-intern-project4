# ai/client.py
"""
P3-T01: Local Ollama Client with Cloud Guard & Graceful Fallback.

Provides sync and async HTTP clients (`httpx`) for local-only Ollama inference.
Enforces strict security boundaries:
- Loopback/local hosts only (`localhost`, `127.0.0.1`, `::1`, `host.docker.internal`)
- Hard model allowlist (`qwen3.5:4b`, `qwen3.5:9b`)
- Hard block on `:cloud` models, `0.0.0.0`, external hosts, and userinfo spoofing

Operational reliability:
- Separate connect vs read timeouts + extended first-load timeout (>30s)
- `warm_up()` + `keep_alive` to keep the 3.4 GB model resident in memory
- `temperature=0` + strict JSON / JSON-schema output support
- Graceful fallback: returns `None` with a `WARNING` log if Ollama is unavailable
- Logs request metadata (`model`, `latency_ms`, `token_count`) without prompt payloads
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import time
from typing import Any
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field

from config.logging_config import get_logger
from config.settings import get_settings

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# Security Constants (Local-Only Enforcement)
# ---------------------------------------------------------------------------
ALLOWED_MODELS: frozenset[str] = frozenset({"qwen3.5:4b", "qwen3.5:9b"})
LOCAL_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1", "host.docker.internal"})

DEFAULT_CONNECT_TIMEOUT = 5.0
DEFAULT_READ_TIMEOUT = 30.0
DEFAULT_FIRST_LOAD_TIMEOUT = 60.0
DEFAULT_KEEP_ALIVE = "10m"


class SecurityError(ValueError):
    """Raised when a cloud model, external host, or unsafe URL is requested."""


class OllamaResponse(BaseModel):
    """Structured metadata and raw text payload from a local Ollama generation call."""

    model: str
    content: str
    latency_ms: float = Field(ge=0.0)
    prompt_tokens: int = Field(default=0, ge=0)
    eval_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)
    done_reason: str | None = None


# ---------------------------------------------------------------------------
# Cloud Guard Validators
# ---------------------------------------------------------------------------
def validate_local_ollama_url(base_url: str) -> str:
    """Validate that `base_url` targets a loopback/local Ollama instance only."""
    cleaned = base_url.strip().rstrip("/")
    parsed = urlsplit(cleaned)
    host = (parsed.hostname or "").lower()

    if parsed.scheme not in ("http", "https") or not host:
        raise SecurityError(f"Invalid Ollama URL '{base_url}': must use http/https with a local host.")
    if parsed.username or parsed.password:
        raise SecurityError(f"SECURITY VIOLATION: Userinfo credentials are not allowed in Ollama URL '{base_url}'.")
    if host not in LOCAL_HOSTS:
        raise SecurityError(
            f"SECURITY VIOLATION: External or non-local host '{host}' is blocked. "
            f"Allowed local hosts: {sorted(LOCAL_HOSTS)}"
        )
    return cleaned


def validate_local_model(model: str) -> str:
    """Validate that `model` is in the local allowlist and never a `:cloud` model."""
    cleaned = model.strip()
    if ":cloud" in cleaned.lower():
        raise SecurityError(
            f"SECURITY VIOLATION: Cloud model '{cleaned}' is blocked. "
            f"Allowed local models: {sorted(ALLOWED_MODELS)}"
        )
    if cleaned not in ALLOWED_MODELS:
        raise SecurityError(
            f"SECURITY VIOLATION: Model '{cleaned}' is not in the local allowlist. "
            f"Allowed local models: {sorted(ALLOWED_MODELS)}"
        )
    return cleaned


# ---------------------------------------------------------------------------
# Internal Helpers
# ---------------------------------------------------------------------------
_KEEP_ALIVE_RE = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*(ms|s|m|h)?\s*$", re.IGNORECASE)


def _parse_keep_alive_seconds(keep_alive: str) -> float | None:
    """Parse Ollama `keep_alive` duration (e.g. '10m', '30s', '-1') into seconds."""
    m = _KEEP_ALIVE_RE.match(keep_alive)
    if not m:
        return None
    val = float(m.group(1))
    if not math.isfinite(val):
        return None
    if val < 0:
        return float("inf")
    unit = (m.group(2) or "s").lower()
    scale = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}.get(unit)
    if scale is None:
        return None
    return val * scale


def _build_timeout(connect_timeout: float, read_timeout: float) -> httpx.Timeout:
    return httpx.Timeout(
        connect=connect_timeout,
        read=read_timeout,
        write=connect_timeout,
        pool=connect_timeout,
    )


def _build_generate_payload(
    *,
    model: str,
    prompt: str,
    system: str | None,
    output_format: str | dict[str, Any] | None,
    temperature: float,
    keep_alive: str,
    num_predict: int | None = None,
) -> dict[str, Any]:
    options: dict[str, Any] = {"temperature": temperature}
    if num_predict is not None:
        options["num_predict"] = num_predict

    payload: dict[str, Any] = {
        "model": model,
        "prompt": prompt,
        "stream": False,
        "think": False,
        "keep_alive": keep_alive,
        "options": options,
    }
    if system is not None:
        payload["system"] = system
    if output_format is not None:
        payload["format"] = output_format
    return payload


def _parse_generate_response(data: dict[str, Any], fallback_model: str, latency_ms: float) -> OllamaResponse:
    prompt_tokens = int(data.get("prompt_eval_count") or 0)
    eval_tokens = int(data.get("eval_count") or 0)
    return OllamaResponse(
        model=str(data.get("model") or fallback_model),
        content=str(data.get("response") or ""),
        latency_ms=round(latency_ms, 2),
        prompt_tokens=prompt_tokens,
        eval_tokens=eval_tokens,
        total_tokens=prompt_tokens + eval_tokens,
        done_reason=data.get("done_reason"),
    )


# ---------------------------------------------------------------------------
# OllamaClient
# ---------------------------------------------------------------------------
class OllamaClient:
    """
    Sync & async local-only Ollama client with cloud guard, warm-up, and fallback.

    Any `SecurityError` (cloud model or non-local URL) is raised immediately.
    Network, timeout, or 5xx errors are logged as `WARNING` and return `None`/`False`.
    """

    def __init__(
        self,
        *,
        base_url: str | None = None,
        model: str | None = None,
        connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
        read_timeout: float | None = None,
        first_load_timeout: float = DEFAULT_FIRST_LOAD_TIMEOUT,
        max_retries: int | None = None,
        keep_alive: str = DEFAULT_KEEP_ALIVE,
        sync_transport: httpx.BaseTransport | None = None,
        async_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        settings = get_settings()
        raw_url = base_url if base_url is not None else settings.ollama_base_url
        raw_model = model if model is not None else settings.ollama_model

        self.base_url: str = validate_local_ollama_url(raw_url)
        self.model: str = validate_local_model(raw_model)
        self.connect_timeout: float = float(connect_timeout)
        self.read_timeout: float = float(
            read_timeout if read_timeout is not None else settings.ollama_timeout_seconds
        )
        self.first_load_timeout: float = float(first_load_timeout)
        self.max_retries: int = int(
            max_retries if max_retries is not None else settings.ollama_max_retries
        )
        self.keep_alive: str = keep_alive
        self._sync_transport = sync_transport
        self._async_transport = async_transport
        self._warm_until: dict[str, float] = {}

    def _is_model_warm(self, model: str) -> bool:
        deadline = self._warm_until.get(model)
        if deadline is None:
            return False
        if math.isinf(deadline):
            return True
        if time.monotonic() < deadline:
            return True
        self._warm_until.pop(model, None)
        return False

    def _mark_model_warm(self, model: str) -> None:
        ttl = _parse_keep_alive_seconds(self.keep_alive)
        if ttl is None or ttl <= 0.0:
            self._warm_until.pop(model, None)
        elif math.isinf(ttl):
            self._warm_until[model] = float("inf")
        else:
            self._warm_until[model] = time.monotonic() + ttl

    def _effective_read_timeout(self, model: str, timeout: float | None) -> float:
        if timeout is not None:
            return float(timeout)
        if self._is_model_warm(model):
            return self.read_timeout
        return max(self.read_timeout, self.first_load_timeout)

    def _new_sync_client(self, read_timeout: float) -> httpx.Client:
        kwargs: dict[str, Any] = {
            "base_url": self.base_url,
            "timeout": _build_timeout(self.connect_timeout, read_timeout),
            "trust_env": False,
        }
        if self._sync_transport is not None:
            kwargs["transport"] = self._sync_transport
        return httpx.Client(**kwargs)

    def _new_async_client(self, read_timeout: float) -> httpx.AsyncClient:
        kwargs: dict[str, Any] = {
            "base_url": self.base_url,
            "timeout": _build_timeout(self.connect_timeout, read_timeout),
            "trust_env": False,
        }
        if self._async_transport is not None:
            kwargs["transport"] = self._async_transport
        return httpx.AsyncClient(**kwargs)

    # --- Health Check ---
    def is_available(self, *, require_model: bool = True) -> bool:
        """Return True if local Ollama responds and (optionally) has `self.model` installed."""
        validate_local_ollama_url(self.base_url)
        target_model = validate_local_model(self.model)
        try:
            with self._new_sync_client(self.connect_timeout) as client:
                resp = client.get("/api/tags")
                resp.raise_for_status()
                data = resp.json()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Local Ollama unavailable at %s (%s)", self.base_url, type(exc).__name__)
            return False

        if not require_model:
            return True
        installed = {m.get("name") for m in data.get("models", []) if isinstance(m, dict)}
        if target_model not in installed:
            logger.warning("Local Ollama reachable, but allowlisted model '%s' is not installed", target_model)
            return False
        return True

    async def async_is_available(self, *, require_model: bool = True) -> bool:
        """Async check whether local Ollama responds and has `self.model` installed."""
        validate_local_ollama_url(self.base_url)
        target_model = validate_local_model(self.model)
        try:
            async with self._new_async_client(self.connect_timeout) as client:
                resp = await client.get("/api/tags")
                resp.raise_for_status()
                data = resp.json()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Local Ollama unavailable at %s (%s)", self.base_url, type(exc).__name__)
            return False

        if not require_model:
            return True
        installed = {m.get("name") for m in data.get("models", []) if isinstance(m, dict)}
        if target_model not in installed:
            logger.warning("Local Ollama reachable, but allowlisted model '%s' is not installed", target_model)
            return False
        return True

    # --- Warm-Up ---
    def warm_up(self, *, model: str | None = None) -> bool:
        """Load the model into memory with extended first-load timeout and `keep_alive`."""
        target_model = validate_local_model(model or self.model)
        payload = _build_generate_payload(
            model=target_model,
            prompt="ping",
            system=None,
            output_format=None,
            temperature=0.0,
            keep_alive=self.keep_alive,
            num_predict=1,
        )
        t0 = time.monotonic()
        try:
            with self._new_sync_client(self.first_load_timeout) as client:
                resp = client.post("/api/generate", json=payload)
                resp.raise_for_status()
            latency_ms = (time.monotonic() - t0) * 1000.0
            self._mark_model_warm(target_model)
            logger.info("Ollama warm_up succeeded: model=%s latency_ms=%.1f", target_model, latency_ms)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("Ollama warm_up failed: model=%s error=%s", target_model, type(exc).__name__)
            return False

    async def async_warm_up(self, *, model: str | None = None) -> bool:
        """Async model warm-up using `first_load_timeout`."""
        target_model = validate_local_model(model or self.model)
        payload = _build_generate_payload(
            model=target_model,
            prompt="ping",
            system=None,
            output_format=None,
            temperature=0.0,
            keep_alive=self.keep_alive,
            num_predict=1,
        )
        t0 = time.monotonic()
        try:
            async with self._new_async_client(self.first_load_timeout) as client:
                resp = await client.post("/api/generate", json=payload)
                resp.raise_for_status()
            latency_ms = (time.monotonic() - t0) * 1000.0
            self._mark_model_warm(target_model)
            logger.info("Ollama async_warm_up succeeded: model=%s latency_ms=%.1f", target_model, latency_ms)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("Ollama async_warm_up failed: model=%s error=%s", target_model, type(exc).__name__)
            return False

    # --- Generation ---
    def generate(
        self,
        prompt: str,
        *,
        system: str | None = None,
        output_format: str | dict[str, Any] | None = "json",
        model: str | None = None,
        temperature: float = 0.0,
        timeout: float | None = None,
    ) -> OllamaResponse | None:
        """Generate a completion synchronously; returns `None` on failure with WARNING log."""
        validate_local_ollama_url(self.base_url)
        target_model = validate_local_model(model or self.model)
        effective_timeout = self._effective_read_timeout(target_model, timeout)
        payload = _build_generate_payload(
            model=target_model,
            prompt=prompt,
            system=system,
            output_format=output_format,
            temperature=temperature,
            keep_alive=self.keep_alive,
        )

        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            t0 = time.monotonic()
            try:
                with self._new_sync_client(effective_timeout) as client:
                    resp = client.post("/api/generate", json=payload)
                    resp.raise_for_status()
                    data = resp.json()
                latency_ms = (time.monotonic() - t0) * 1000.0
                self._mark_model_warm(target_model)
                result = _parse_generate_response(data, target_model, latency_ms)
                logger.info(
                    "Ollama generate: model=%s latency_ms=%.1f token_count=%d",
                    result.model,
                    result.latency_ms,
                    result.total_tokens,
                )
                return result
            except (httpx.TimeoutException, httpx.TransportError, httpx.HTTPStatusError, ValueError) as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    time.sleep(0.25 * (2**attempt))

        logger.warning(
            "Ollama generate fallback (returning None): model=%s attempts=%d error=%s",
            target_model,
            self.max_retries + 1,
            type(last_exc).__name__ if last_exc else "UnknownError",
        )
        return None

    async def async_generate(
        self,
        prompt: str,
        *,
        system: str | None = None,
        output_format: str | dict[str, Any] | None = "json",
        model: str | None = None,
        temperature: float = 0.0,
        timeout: float | None = None,
    ) -> OllamaResponse | None:
        """Generate a completion asynchronously; returns `None` on failure with WARNING log."""
        validate_local_ollama_url(self.base_url)
        target_model = validate_local_model(model or self.model)
        effective_timeout = self._effective_read_timeout(target_model, timeout)
        payload = _build_generate_payload(
            model=target_model,
            prompt=prompt,
            system=system,
            output_format=output_format,
            temperature=temperature,
            keep_alive=self.keep_alive,
        )

        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            t0 = time.monotonic()
            try:
                async with self._new_async_client(effective_timeout) as client:
                    resp = await client.post("/api/generate", json=payload)
                    resp.raise_for_status()
                    data = resp.json()
                latency_ms = (time.monotonic() - t0) * 1000.0
                self._mark_model_warm(target_model)
                result = _parse_generate_response(data, target_model, latency_ms)
                logger.info(
                    "Ollama async_generate: model=%s latency_ms=%.1f token_count=%d",
                    result.model,
                    result.latency_ms,
                    result.total_tokens,
                )
                return result
            except (httpx.TimeoutException, httpx.TransportError, httpx.HTTPStatusError, ValueError) as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    await asyncio.sleep(0.25 * (2**attempt))

        logger.warning(
            "Ollama async_generate fallback (returning None): model=%s attempts=%d error=%s",
            target_model,
            self.max_retries + 1,
            type(last_exc).__name__ if last_exc else "UnknownError",
        )
        return None

    def generate_json(
        self,
        prompt: str,
        *,
        system: str | None = None,
        schema: dict[str, Any] | None = None,
        model: str | None = None,
        temperature: float = 0.0,
        timeout: float | None = None,
    ) -> dict[str, Any] | None:
        """Generate and parse JSON output synchronously; returns `None` on failure."""
        resp = self.generate(
            prompt,
            system=system,
            output_format=schema if schema is not None else "json",
            model=model,
            temperature=temperature,
            timeout=timeout,
        )
        if resp is None:
            return None
        try:
            parsed = json.loads(resp.content)
        except json.JSONDecodeError:
            logger.warning("Ollama generate_json received invalid JSON from model=%s", resp.model)
            return None
        if not isinstance(parsed, dict):
            logger.warning("Ollama generate_json expected JSON object from model=%s", resp.model)
            return None
        return parsed

    async def async_generate_json(
        self,
        prompt: str,
        *,
        system: str | None = None,
        schema: dict[str, Any] | None = None,
        model: str | None = None,
        temperature: float = 0.0,
        timeout: float | None = None,
    ) -> dict[str, Any] | None:
        """Generate and parse JSON output asynchronously; returns `None` on failure."""
        resp = await self.async_generate(
            prompt,
            system=system,
            output_format=schema if schema is not None else "json",
            model=model,
            temperature=temperature,
            timeout=timeout,
        )
        if resp is None:
            return None
        try:
            parsed = json.loads(resp.content)
        except json.JSONDecodeError:
            logger.warning("Ollama async_generate_json received invalid JSON from model=%s", resp.model)
            return None
        if not isinstance(parsed, dict):
            logger.warning("Ollama async_generate_json expected JSON object from model=%s", resp.model)
            return None
        return parsed
