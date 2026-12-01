# tests/test_ai_client.py
"""
Tests for P3-T01: Local Ollama Client with Cloud Guard & Graceful Fallback.

Unit tests (no live Ollama required):
- Cloud guard blocks `:cloud` models, non-allowlisted models, `0.0.0.0`,
  external hosts (`https://api.openai.com`), and userinfo spoofing.
- Mocked `httpx.MockTransport` verifies `is_available`, `warm_up`, `generate`,
  `generate_json`, retries, timeout fallback (`WARNING` + `None`), and zero
  prompt payload in logs.
- Async `asyncio.gather` concurrent health + generation calls complete cleanly.

Integration tests (`-m integration`, requires local Ollama with `qwen3.5:4b`):
- `is_available()` and `warm_up()` succeed.
- `qwen3.5:4b` responds with valid JSON (`temperature=0`).
"""

from __future__ import annotations

import asyncio
import json
import logging

import httpx
import pytest

from ai import (
    ALLOWED_MODELS,
    LOCAL_HOSTS,
    OllamaClient,
    OllamaResponse,
    SecurityError,
    validate_local_model,
    validate_local_ollama_url,
)


# ---------------------------------------------------------------------------
# Unit Tests — Cloud Guard & Security Boundaries
# ---------------------------------------------------------------------------
class TestCloudGuardSecurity:
    """Enforce local-only hosts and allowlisted models."""

    @pytest.mark.parametrize(
        "bad_model",
        [
            "kimi-k3:cloud",
            "qwen3.5:4b:CLOUD",
            "gpt-4o",
            "gemini-2.5-pro",
            "llama3:8b",
            "",
        ],
    )
    def test_blocked_models_raise_security_error(self, bad_model: str):
        with pytest.raises(SecurityError):
            validate_local_model(bad_model)
        with pytest.raises(SecurityError):
            OllamaClient(model=bad_model)

    @pytest.mark.parametrize(
        "bad_url",
        [
            "https://api.openai.com",
            "https://generativelanguage.googleapis.com",
            "http://0.0.0.0:11434",
            "http://192.168.1.50:11434",
            "http://localhost@evil.com:11434",
            "ftp://localhost:11434",
            "not-a-url",
        ],
    )
    def test_blocked_urls_raise_security_error(self, bad_url: str):
        with pytest.raises(SecurityError):
            validate_local_ollama_url(bad_url)
        with pytest.raises(SecurityError):
            OllamaClient(base_url=bad_url)

    @pytest.mark.parametrize("good_model", sorted(ALLOWED_MODELS))
    def test_allowlisted_models_accepted(self, good_model: str):
        assert validate_local_model(good_model) == good_model

    @pytest.mark.parametrize(
        "good_url",
        [
            "http://localhost:11434",
            "http://127.0.0.1:11434",
            "http://[::1]:11434",
            "http://host.docker.internal:11434",
        ],
    )
    def test_local_urls_accepted(self, good_url: str):
        assert validate_local_ollama_url(good_url) == good_url

    def test_per_call_model_override_still_enforces_guard(self):
        client = OllamaClient()
        with pytest.raises(SecurityError):
            client.generate("hello", model="kimi-k3:cloud")
        with pytest.raises(SecurityError):
            asyncio.run(client.async_generate("hello", model="gpt-4o"))

    def test_constants_match_policy(self):
        assert ALLOWED_MODELS == frozenset({"qwen3.5:4b", "qwen3.5:9b"})
        assert LOCAL_HOSTS == frozenset({"localhost", "127.0.0.1", "::1", "host.docker.internal"})


# ---------------------------------------------------------------------------
# Unit Tests — Resilience, Timeouts, Retries & Logging
# ---------------------------------------------------------------------------
class TestResilienceAndFallback:
    """Mocked HTTP transport tests for timeouts, retries, and logging hygiene."""

    def test_timeout_logs_warning_and_returns_none(self, caplog):
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            raise httpx.ReadTimeout("timed out", request=request)

        client = OllamaClient(
            max_retries=1,
            sync_transport=httpx.MockTransport(handler),
        )
        with caplog.at_level(logging.WARNING):
            result = client.generate("SENSITIVE_PROMPT_SHOULD_NOT_APPEAR")

        assert result is None
        assert calls == 2  # initial + 1 retry
        assert any("fallback" in rec.message.lower() for rec in caplog.records)
        assert "SENSITIVE_PROMPT_SHOULD_NOT_APPEAR" not in caplog.text

    def test_http_503_retries_and_falls_back(self, caplog):
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(503, json={"error": "loading"})

        client = OllamaClient(
            max_retries=2,
            sync_transport=httpx.MockTransport(handler),
        )
        with caplog.at_level(logging.WARNING):
            result = client.generate_json("hello")

        assert result is None
        assert calls == 3

    def test_is_available_checks_installed_model(self):
        def handler_present(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"models": [{"name": "qwen3.5:4b"}]})

        def handler_missing(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"models": [{"name": "other:latest"}]})

        c_ok = OllamaClient(sync_transport=httpx.MockTransport(handler_present))
        assert c_ok.is_available() is True

        c_missing = OllamaClient(sync_transport=httpx.MockTransport(handler_missing))
        assert c_missing.is_available(require_model=True) is False
        assert c_missing.is_available(require_model=False) is True

    def test_warm_up_and_generate_json_success_without_prompt_in_logs(self, caplog):
        seen_payloads: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            seen_payloads.append(body)
            return httpx.Response(
                200,
                json={
                    "model": "qwen3.5:4b",
                    "response": '{"ok": true, "canonical": "عرض 6 قطع"}',
                    "prompt_eval_count": 12,
                    "eval_count": 8,
                    "done_reason": "stop",
                },
            )

        client = OllamaClient(sync_transport=httpx.MockTransport(handler))
        with caplog.at_level(logging.INFO):
            assert client.warm_up() is True
            parsed = client.generate_json("SECRET_CUSTOMER_STRING")

        assert parsed == {"ok": True, "canonical": "عرض 6 قطع"}
        assert seen_payloads[1]["options"]["temperature"] == 0.0
        assert seen_payloads[1]["format"] == "json"
        assert "SECRET_CUSTOMER_STRING" not in caplog.text
        assert "token_count=20" in caplog.text

    def test_invalid_json_response_returns_none(self, caplog):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"model": "qwen3.5:4b", "response": "not-json"})

        client = OllamaClient(sync_transport=httpx.MockTransport(handler))
        with caplog.at_level(logging.WARNING):
            assert client.generate_json("hello") is None
        assert "invalid JSON" in caplog.text

    def test_env_proxy_ignored_when_no_transport_injected(self, monkeypatch):
        monkeypatch.setenv("HTTP_PROXY", "http://proxy.example.com:8080")
        monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.com:8443")

        client = OllamaClient()
        with client._new_sync_client(30.0) as sync_http:
            assert sync_http.trust_env is False
            assert sync_http._mounts == {}

        async def _check_async():
            async with client._new_async_client(30.0) as async_http:
                assert async_http.trust_env is False
                assert async_http._mounts == {}

        asyncio.run(_check_async())

    def test_warm_state_is_model_scoped_and_expires_after_keep_alive(self, monkeypatch):
        now = 1000.0
        monkeypatch.setattr("ai.client.time.monotonic", lambda: now)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"model": "qwen3.5:4b", "response": '{"ok": true}'})

        client = OllamaClient(
            model="qwen3.5:4b",
            read_timeout=30.0,
            first_load_timeout=60.0,
            keep_alive="10m",
            sync_transport=httpx.MockTransport(handler),
        )
        # Cold initially
        assert client._effective_read_timeout("qwen3.5:4b", None) == 60.0
        assert client.warm_up() is True
        # Warm for qwen3.5:4b, still cold for qwen3.5:9b
        assert client._effective_read_timeout("qwen3.5:4b", None) == 30.0
        assert client._effective_read_timeout("qwen3.5:9b", None) == 60.0

        # Advance 11 minutes past keep_alive=10m -> cold-load timeout restored
        now += 660.0
        assert client._effective_read_timeout("qwen3.5:4b", None) == 60.0


# ---------------------------------------------------------------------------
# Unit Tests — Async Concurrent Calls
# ---------------------------------------------------------------------------
class TestAsyncClient:
    """Concurrent async health and generation calls via `asyncio.gather`."""

    def test_async_gather_health_and_generate(self):
        async def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/tags":
                return httpx.Response(200, json={"models": [{"name": "qwen3.5:4b"}]})
            return httpx.Response(
                200,
                json={
                    "model": "qwen3.5:4b",
                    "response": '{"status": "ok"}',
                    "prompt_eval_count": 5,
                    "eval_count": 4,
                },
            )

        client = OllamaClient(async_transport=httpx.MockTransport(handler))

        async def _run():
            return await asyncio.gather(
                client.async_is_available(),
                client.async_warm_up(),
                client.async_generate("p1"),
                client.async_generate_json("p2"),
            )

        avail, warmed, resp, parsed = asyncio.run(_run())
        assert avail is True
        assert warmed is True
        assert isinstance(resp, OllamaResponse)
        assert resp.total_tokens == 9
        assert parsed == {"status": "ok"}


# ---------------------------------------------------------------------------
# Integration Tests — Live Local Ollama (`qwen3.5:4b`)
# ---------------------------------------------------------------------------
@pytest.mark.integration
class TestOllamaLiveIntegration:
    """Live integration tests against local Ollama (`http://localhost:11434`)."""

    def test_live_available_warmup_and_json_generation(self):
        client = OllamaClient(model="qwen3.5:4b")
        assert client.is_available() is True
        assert client.warm_up() is True

        parsed = client.generate_json(
            'Return a JSON object with exactly one key "ok" set to true.',
            temperature=0.0,
        )
        assert isinstance(parsed, dict)
        assert parsed.get("ok") is True

    def test_live_async_gather_concurrent_calls(self):
        client = OllamaClient(model="qwen3.5:4b")

        async def _run():
            return await asyncio.gather(
                client.async_is_available(),
                client.async_generate_json('Return JSON: {"a": 1}', temperature=0.0),
                client.async_generate_json('Return JSON: {"b": 2}', temperature=0.0),
            )

        avail, res1, res2 = asyncio.run(_run())
        assert avail is True
        assert isinstance(res1, dict) and res1.get("a") == 1
        assert isinstance(res2, dict) and res2.get("b") == 2
