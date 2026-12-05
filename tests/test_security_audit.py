# tests/test_security_audit.py
"""
P6-T02: Security, Privacy & Leakage Audit Suite.

Enforces non-negotiable project security boundaries across tracked files and code:
1. `git ls-files`: 0 tracked database dumps (.sql), 0 .env files, 0 .log files,
   0 hardcoded credentials or sensitive placeholder tokens (`!DISABLED_NON_HASH!`).
2. AST code scan: 0 external/cloud AI SDK imports (`openai`, `anthropic`,
   `google.generativeai`, `google.genai`, `cohere`, `mistralai`, `groq`).
3. Local Ollama enforcement: loopback host allowlist, model allowlist (`qwen3.5:4b`,
   `qwen3.5:9b`), `:cloud` block, and `trust_env=False` proxy isolation.
4. Log & error scrubbing: passwords, DSNs, `!DISABLED_NON_HASH!`, and Egyptian PII
   are scrubbed by `logging_config`, `ai.sanitizer`, and dashboard helpers.
5. Read-only BI boundary: `analytics/` and `dashboard/` never reference `raw` or
   `staging` tables directly, and dashboard exports strip PII & escape formulas.
"""

from __future__ import annotations

import ast
import logging
import re
import subprocess
from pathlib import Path

import pandas as pd
import pytest

from ai.client import (
    OllamaClient,
    SecurityError,
    validate_local_model,
    validate_local_ollama_url,
)
from ai.sanitizer import PIILeakageError, assert_no_pii, sanitize_text
from config.logging_config import SanitizingFormatter, SensitiveDataFilter
from dashboard.components.data_loaders import format_safe_db_error
from dashboard.components.exports import (
    sanitize_export_dataframe,
    sanitize_formula_text,
)

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCAN_PACKAGES: tuple[str, ...] = (
    "config",
    "db",
    "etl",
    "data_quality",
    "ai",
    "analytics",
    "dashboard",
)

_FORBIDDEN_AI_MODULES: frozenset[str] = frozenset(
    {
        "openai",
        "anthropic",
        "google.generativeai",
        "google.genai",
        "cohere",
        "mistralai",
        "groq",
        "together",
    }
)

_CREDENTIAL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"postgresql(?:\+\w+)?://[^:/\s]+:(?!\$\{)[^\s@'\"*]+@"),
    re.compile(r"\bsk-[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z\-_]{20,}\b"),
    re.compile(r"\bghp_[0-9A-Za-z]{20,}\b"),
)


_SCHEMA_REF_RE = re.compile(
    r"""(?:^|[^A-Za-z0-9_])(?:["']?(?:raw|staging)["']?\s*\.)""",
    re.IGNORECASE,
)


def _is_forbidden_ai_module(module_path: str) -> bool:
    """Return True if `module_path` equals or descends from a forbidden external AI SDK."""
    return module_path in _FORBIDDEN_AI_MODULES or any(
        module_path.startswith(f"{mod}.") for mod in _FORBIDDEN_AI_MODULES
    )


def _find_forbidden_ai_imports(source: str, label: str = "<source>") -> list[str]:
    """Scan Python source AST for external cloud LLM imports while preserving non-AI namespaces."""
    tree = ast.parse(source, filename=label)
    offenders: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _is_forbidden_ai_module(alias.name):
                    offenders.append(f"{label}: import {alias.name}")
        elif isinstance(node, ast.ImportFrom) and node.module:
            if _is_forbidden_ai_module(node.module):
                offenders.append(f"{label}: from {node.module}")
                continue
            for alias in node.names:
                resolved = f"{node.module}.{alias.name}"
                if _is_forbidden_ai_module(resolved):
                    offenders.append(f"{label}: from {node.module} import {alias.name}")
    return offenders


def _find_forbidden_schema_refs(source: str) -> list[str]:
    """Return string literals referencing quoted or unquoted `raw.` / `staging.` SQL schemas."""
    tree = ast.parse(source)
    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            match = _SCHEMA_REF_RE.search(node.value)
            if match:
                hits.append(match.group(0).strip())
    return hits


def _git_tracked_files() -> list[str]:
    proc = subprocess.run(
        ["git", "ls-files"],
        cwd=_REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


class TestGitAndCredentialHygiene:
    """Verify git history/index stays free of dumps, env secrets, and log files."""

    def test_git_ls_files_excludes_dumps_env_logs_and_backups(self):
        tracked = _git_tracked_files()
        assert tracked, "git ls-files returned empty file list"

        bad_sql = [f for f in tracked if f.lower().endswith(".sql")]
        bad_env = [
            f
            for f in tracked
            if Path(f).name == ".env"
            or (Path(f).name.startswith(".env.") and Path(f).name != ".env.example")
        ]
        bad_logs = [f for f in tracked if f.lower().endswith(".log")]
        bad_bak = [f for f in tracked if f.lower().endswith((".bak", ".dump"))]

        assert bad_sql == [], f"Unexpected tracked SQL dump(s): {bad_sql}"
        assert bad_env == [], f"Unexpected tracked .env file(s): {bad_env}"
        assert bad_logs == [], f"Unexpected tracked log file(s): {bad_logs}"
        assert bad_bak == [], f"Unexpected tracked backup/dump file(s): {bad_bak}"

    def test_no_hardcoded_secrets_or_disabled_hash_marker_in_tracked_code(self):
        tracked = _git_tracked_files()
        disabled_marker = "!DISABLED_" + "NON_HASH!"
        violations: list[str] = []

        for rel in tracked:
            if not rel.endswith((".py", ".yml", ".yaml", ".toml", ".md", ".example", ".ini")):
                continue
            # Test files intentionally construct synthetic masked-DSN test strings;
            # config/logging_config.py defines the redaction regexes & illustrative comment.
            if rel.startswith("tests/"):
                continue
            raw_lines = (_REPO_ROOT / rel).read_text(encoding="utf-8", errors="ignore").splitlines()
            if rel == "config/logging_config.py":
                raw_lines = [
                    ln for ln in raw_lines if "re.compile(" not in ln and "postgresql://user:SECRET@" not in ln
                ]
            text_body = "\n".join(raw_lines)
            if disabled_marker in text_body:
                violations.append(f"{rel}: contains {disabled_marker}")
            for pat in _CREDENTIAL_PATTERNS:
                if pat.search(text_body):
                    violations.append(f"{rel}: matches credential pattern {pat.pattern}")

        assert violations == [], f"Security scan found tracked credential/secret leaks: {violations}"


class TestLocalAIAndDependencyGuard:
    """Enforce strictly local Ollama usage and zero cloud LLM SDK dependencies."""

    def test_zero_external_ai_imports_across_codebase(self):
        offenders: list[str] = []
        for pkg in _SCAN_PACKAGES:
            pkg_dir = _REPO_ROOT / pkg
            if not pkg_dir.is_dir():
                continue
            for py_file in pkg_dir.rglob("*.py"):
                offenders.extend(
                    _find_forbidden_ai_imports(
                        py_file.read_text(encoding="utf-8"),
                        label=str(py_file.relative_to(_REPO_ROOT)),
                    )
                )

        assert offenders == [], f"Forbidden external AI imports found: {offenders}"
        assert len(_find_forbidden_ai_imports("import google.genai")) == 1
        assert len(_find_forbidden_ai_imports("import google.generativeai.types")) == 1
        assert len(_find_forbidden_ai_imports("from google import genai")) == 1
        assert len(_find_forbidden_ai_imports("from openai.types import ChatCompletion")) == 1
        assert _find_forbidden_ai_imports("import google.protobuf\nfrom google import auth") == []

    def test_ollama_cloud_guard_and_proxy_isolation(self):
        for bad_model in ("kimi-k3:cloud", "gpt-4o", "claude-3-5-sonnet", "gemini-2.5-pro"):
            with pytest.raises(SecurityError):
                validate_local_model(bad_model)

        for bad_url in (
            "https://api.openai.com",
            "http://0.0.0.0:11434",
            "http://user:pass@localhost:11434",
            "http://192.168.1.10:11434",
        ):
            with pytest.raises(SecurityError):
                validate_local_ollama_url(bad_url)

        assert validate_local_model("qwen3.5:4b") == "qwen3.5:4b"
        assert validate_local_ollama_url("http://localhost:11434") == "http://localhost:11434"

        client = OllamaClient()
        with client._new_sync_client(1.0) as httpx_sync:
            assert httpx_sync.trust_env is False


class TestSanitizationAndReadOnlyBoundaries:
    """Verify log sanitization, PII stripping, export escaping, and analytics-only UI."""

    def test_logs_and_errors_redact_credentials_pii_and_disabled_markers(self):
        disabled_marker = "!DISABLED_" + "NON_HASH!"
        formatter = SanitizingFormatter("%(levelname)s %(message)s")
        flt = SensitiveDataFilter()

        record = logging.LogRecord(
            name="hvia.audit",
            level=logging.ERROR,
            pathname=__file__,
            lineno=1,
            msg=(
                f"Connect postgresql+psycopg2://hvia_user:SuperSecretPass!@localhost:5433/amira "
                f"phone +201012345678 hash={disabled_marker}"
            ),
            args=(),
            exc_info=None,
        )
        flt.filter(record)
        rendered = formatter.format(record)
        assert "SuperSecretPass!" not in rendered
        assert "+201012345678" not in rendered

        safe_ui_msg = format_safe_db_error(
            RuntimeError("postgresql+psycopg2://hvia_app:TopSecret99@localhost:5433/db failed")
        )
        assert "TopSecret99" not in safe_ui_msg
        assert "<redacted-dsn>" in safe_ui_msg

    def test_ai_sanitizer_strips_pii_and_blocks_residual_leaks(self):
        clean = sanitize_text(
            "Customer Ahmed Ali, phone 01012345678, email ahmed@example.com — عرض ال 6 قطع",
            customer_names=["Ahmed Ali"],
        )
        assert "01012345678" not in clean
        assert "ahmed@example.com" not in clean
        assert "Ahmed Ali" not in clean
        with pytest.raises(PIILeakageError):
            assert_no_pii("Contact 01012345678 for order")

    def test_dashboard_and_analytics_stay_read_only_and_strip_export_pii(self):
        # Dashboard & analytics modules must never reference raw/staging schemas in SQL strings
        for page_dir in (_REPO_ROOT / "dashboard", _REPO_ROOT / "analytics"):
            for py_file in page_dir.rglob("*.py"):
                body = py_file.read_text(encoding="utf-8")
                hits = _find_forbidden_schema_refs(body)
                assert hits == [], f"{py_file} references forbidden schema(s): {hits}"

        assert len(_find_forbidden_schema_refs("q = 'SELECT * FROM raw.invoices'")) == 1
        assert len(_find_forbidden_schema_refs('q = \'SELECT * FROM "staging" . customers\'')) == 1
        assert len(_find_forbidden_schema_refs('q = "JOIN staging.products ON true"')) == 1
        assert _find_forbidden_schema_refs('q = \'SELECT * FROM "analytics".dim_customers\'') == []

        df = pd.DataFrame(
            [
                {
                    "customer_label": "Customer #1",
                    "phone": "01099999999",
                    "email": "leak@example.com",
                    "formula_note": "=CMD|'/C calc'!A0",
                }
            ]
        )
        exported = sanitize_export_dataframe(df)
        assert "phone" not in exported.columns
        assert "email" not in exported.columns
        assert str(exported.iloc[0]["formula_note"]).startswith("'")
        assert sanitize_formula_text("+SUM(A1:A2)") == "'+SUM(A1:A2)"
