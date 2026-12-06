# config/settings.py
"""
Typed application settings loaded from .env via Pydantic BaseSettings.
Includes Ollama cloud-model blocker, SecretStr credential masking, and DSN validation.
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL, make_url

# ---------------------------------------------------------------------------
# Project root is two levels up from config/settings.py → HVIA-intern-project4/
# ---------------------------------------------------------------------------
PROJECT_ROOT = Path(__file__).resolve().parent.parent

# ---------------------------------------------------------------------------
# Allowed Ollama models — ONLY local models, NEVER :cloud
# ---------------------------------------------------------------------------
_ALLOWED_OLLAMA_MODELS: set[str] = {
    "qwen3.5:4b",
    "qwen3.5:9b",
}

_LOCAL_HOSTS: set[str] = {
    "localhost",
    "127.0.0.1",
    "::1",
    "host.docker.internal",
}

_DSN_PASSWORD_RE = re.compile(r"(postgresql(?:\+\w+)?://[^:/@]+:)[^@]+(@)")
_DSN_QUERY_SECRET_RE = re.compile(
    r"([?&](?:password|pass|pwd)=)[^&]+",
    re.IGNORECASE,
)


def _mask_dsn(url: str | None) -> str | None:
    """Return a DSN string with userinfo and query-parameter passwords replaced by '***'."""
    if not url:
        return url
    try:
        parsed = make_url(url)
        query = dict(parsed.query)
        masked_query = {
            k: ("***" if k.lower() in {"password", "pass", "pwd"} else v)
            for k, v in query.items()
        }
        if masked_query != query:
            parsed = parsed.set(query=masked_query)
        return parsed.render_as_string(hide_password=True)
    except Exception:  # noqa: BLE001
        masked = _DSN_PASSWORD_RE.sub(r"\1***\2", url)
        return _DSN_QUERY_SECRET_RE.sub(r"\1***", masked)


def _build_psycopg2_dsn(
    user: str,
    password: str,
    host: str,
    port: int,
    database: str,
) -> str:
    """Construct a PostgreSQL DSN with URL-safe credential escaping."""
    return URL.create(
        drivername="postgresql+psycopg2",
        username=user,
        password=password,
        host=host,
        port=port,
        database=database,
    ).render_as_string(hide_password=False)


def _to_async_dsn(url: str | None) -> str:
    """Convert a sync PostgreSQL DSN to use the asyncpg driver."""
    if url:
        for prefix in ("postgresql+psycopg2://", "postgresql://"):
            if url.startswith(prefix):
                return url.replace(prefix, "postgresql+asyncpg://", 1)
    return ""


def _normalize_dsn(url: str, field: str) -> str:
    """Validate a PostgreSQL DSN and force the psycopg2 driver."""
    if "${" in url:
        raise ValueError(
            f"{field} contains unexpanded '${{...}}' template syntax. "
            "pydantic-settings does not expand shell variables inside .env values; "
            f"remove {field} to let Settings construct it or set a literal DSN."
        )
    if not url.startswith(("postgresql://", "postgresql+psycopg2://")):
        raise ValueError(
            f"{field} must use a 'postgresql://' or 'postgresql+psycopg2://' scheme."
        )
    if url.startswith("postgresql://"):
        return url.replace("postgresql://", "postgresql+psycopg2://", 1)
    return url


class Settings(BaseSettings):
    """Application-wide configuration validated at startup."""

    model_config = SettingsConfigDict(
        env_file=str(PROJECT_ROOT / ".env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # --- PostgreSQL Database (admin / restore role) ---
    postgres_user: str = "hvia_admin"
    postgres_password: SecretStr | None = None
    postgres_db: str = "amira_training_lab"
    postgres_host: str = "localhost"
    postgres_port: int = 5432
    database_url: str | None = None

    # --- Application Runtime Role (non-superuser, read-only) ---
    postgres_app_user: str = "hvia_app"
    postgres_app_password: SecretStr | None = None
    app_database_url: str | None = None

    db_pool_size: int = 5
    db_max_overflow: int = 10

    # --- Ollama (Local AI — Strictly Local Only) ---
    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "qwen3.5:4b"
    ollama_timeout_seconds: int = 30
    ollama_max_retries: int = 2

    # --- Application Settings ---
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    log_dir: str = "logs"

    # --- Data Quality Thresholds ---
    dq_fuzzy_match_threshold: int = 88
    dq_outlier_iqr_factor: float = 1.5

    # -----------------------------------------------------------------------
    # Computed / Validated Fields
    # -----------------------------------------------------------------------
    @model_validator(mode="after")
    def _build_database_urls(self) -> Settings:
        """Construct or validate admin/app DSNs using the psycopg2 driver."""
        if self.database_url:
            self.database_url = _normalize_dsn(self.database_url, "DATABASE_URL")
        elif self.postgres_password is not None:
            admin_pwd = self.postgres_password.get_secret_value()
            if admin_pwd:
                self.database_url = _build_psycopg2_dsn(
                    user=self.postgres_user,
                    password=admin_pwd,
                    host=self.postgres_host,
                    port=self.postgres_port,
                    database=self.postgres_db,
                )

        if self.app_database_url:
            self.app_database_url = _normalize_dsn(self.app_database_url, "APP_DATABASE_URL")
        elif self.postgres_app_password:
            app_pwd = self.postgres_app_password.get_secret_value()
            if app_pwd:
                self.app_database_url = _build_psycopg2_dsn(
                    user=self.postgres_app_user,
                    password=app_pwd,
                    host=self.postgres_host,
                    port=self.postgres_port,
                    database=self.postgres_db,
                )

        if not self.database_url and not self.app_database_url:
            raise ValueError(
                "Either POSTGRES_PASSWORD/DATABASE_URL or "
                "POSTGRES_APP_PASSWORD/APP_DATABASE_URL must be configured."
            )
        return self

    @field_validator("postgres_user", "postgres_app_user")
    @classmethod
    def _validate_role_name(cls, v: str) -> str:
        """Keep role names safe for SQL identifier interpolation."""
        if not re.fullmatch(r"[a-z_][a-z0-9_]*", v):
            raise ValueError(
                f"Invalid PostgreSQL role name {v!r}; use lowercase letters, digits, and underscores."
            )
        return v

    @field_validator("ollama_model")
    @classmethod
    def _block_cloud_models(cls, v: str) -> str:
        """Hard-block any :cloud or external model."""
        if ":cloud" in v.lower():
            raise ValueError(
                f"SECURITY VIOLATION: Cloud model '{v}' is blocked. "
                f"Only local models are allowed: {_ALLOWED_OLLAMA_MODELS}"
            )
        if v not in _ALLOWED_OLLAMA_MODELS:
            raise ValueError(
                f"Model '{v}' is not in the allowlist. "
                f"Allowed models: {_ALLOWED_OLLAMA_MODELS}"
            )
        return v

    @field_validator("ollama_base_url")
    @classmethod
    def _block_remote_ollama(cls, v: str) -> str:
        """Ensure Ollama URL points to a loopback/local host without userinfo spoofing."""
        cleaned = v.strip()
        parsed = urlsplit(cleaned)
        host = (parsed.hostname or "").lower()
        if parsed.scheme not in ("http", "https") or not host or parsed.username or parsed.password:
            raise ValueError(f"Invalid Ollama URL: '{v}'")
        if host not in _LOCAL_HOSTS:
            raise ValueError(
                f"SECURITY VIOLATION: Remote Ollama host '{host}' is blocked. "
                f"Ollama must run locally. Allowed hosts: {_LOCAL_HOSTS}"
            )
        return cleaned

    @property
    def safe_database_url(self) -> str:
        """Return DATABASE_URL with password masked."""
        return _mask_dsn(self.database_url) or ""

    @property
    def async_database_url(self) -> str:
        """Return asyncpg-compatible DATABASE_URL."""
        return _to_async_dsn(self.database_url)

    @property
    def safe_app_database_url(self) -> str:
        """Return APP_DATABASE_URL with password masked."""
        return _mask_dsn(self.app_database_url) or ""

    @property
    def async_app_database_url(self) -> str:
        """Return asyncpg-compatible APP_DATABASE_URL."""
        return _to_async_dsn(self.app_database_url)

    @property
    def log_path(self) -> Path:
        """Absolute path to log directory."""
        p = PROJECT_ROOT / self.log_dir
        p.mkdir(parents=True, exist_ok=True)
        return p

    def model_dump(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        """Override model_dump so credentials are always masked."""
        data = super().model_dump(*args, **kwargs)
        if data.get("postgres_password") is not None:
            data["postgres_password"] = "***"
        if data.get("postgres_app_password") is not None:
            data["postgres_app_password"] = "***"
        if data.get("database_url"):
            data["database_url"] = _mask_dsn(data["database_url"])
        if data.get("app_database_url"):
            data["app_database_url"] = _mask_dsn(data["app_database_url"])
        return data

    def model_dump_json(self, *args: Any, **kwargs: Any) -> str:
        """Override model_dump_json so credentials are always masked in JSON."""
        import json

        indent = kwargs.pop("indent", None)
        kwargs.pop("mode", None)
        data = self.model_dump(*args, mode="json", **kwargs)
        return json.dumps(data, indent=indent)

    def __repr__(self) -> str:
        """Mask password in repr output."""
        return (
            f"Settings(db={self.postgres_host}:{self.postgres_port}/{self.postgres_db}, "
            f"user={self.postgres_user}, app_user={self.postgres_app_user}, "
            f"password=***, "
            f"ollama={self.ollama_base_url} model={self.ollama_model}, "
            f"log_level={self.log_level})"
        )

    def __str__(self) -> str:
        return self.__repr__()


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached singleton Settings instance."""
    return Settings()
