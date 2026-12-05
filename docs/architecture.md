# System Architecture — HVIA Task 04 (Amira Al Sebou)

*Theme: From Messy Data to Trusted Decisions*

---

## 1. End-to-End Architecture

```mermaid
flowchart LR
    DUMP["PostgreSQL SQL Dump (Offline Source)"] -->|"etl.restore (one-time + --ensure-raw)"| RAW["raw Schema (42 Tables · Immutable Snapshot)"]
    RAW -->|"data_quality profiler & rules"| DQ["Pre-Repair Diagnosis & Baseline Reports"]
    RAW -->|"staging clone (0 deletions)"| STG["staging Schema (42 Tables + _dq_* metadata)"]
    STG -->|"Tier-1 Deterministic Rules"| STG
    STG -->|"PII Sanitizer (ai/sanitizer.py)"| OLLAMA["Local Ollama (qwen3.5:4b / localhost:11434)"]
    OLLAMA -->|"Validated JSON Suggestions"| STG
    STG -->|"Ambiguous & Financial Flags"| AUDIT["dq_audit Schema (7 Tables · Repair Log & Queue)"]
    STG -->|"etl/transform.py + etl/load.py"| ANA["analytics Schema (11 Star-Schema Tables)"]
    ANA -->|"hvia_app / amira_readonly (REPEATABLE READ READ ONLY)"| ENG["analytics/ Modules (6 Python Engines)"]
    ENG -->|"@st.cache_data(ttl=300)"| BI["Streamlit Multi-Page BI Suite (dashboard/app.py + 5 Apps)"]
```

---

## 2. Database Schema & Role Isolation

| Schema | Mutability | Purpose | Primary Writers / Readers |
|---|---|---|---|
| `public` | Restored source staging area | Target of initial `psql` restore (`$student_restore_guard$`) | Written once by `etl.restore` (`hvia_admin`); mirrored to `raw` |
| `raw` | **Strictly Immutable** | Untouched 42-table source truth (`raw_owner`, 84 `ENABLE ALWAYS` triggers block DML even in replication mode) | Read-only via `amira_readonly` (`hvia_app`); rebuilt only via `etl.restore --rebuild-raw --confirm` |
| `staging` | Mutable by ETL/DQ (`hvia_admin`) | Holds 42 cloned tables + DQ metadata (`_dq_status`, `_dq_flags`, `name_normalized`, `_canonical_product_name`, `_phone_valid`) | Written exclusively by `data_quality/transform_rules.py` |
| `dq_audit` | Append/Review (`hvia_admin`) | 7 audit & review tables (`repair_batches`, `repair_log`, `lineage_links`, `ai_suggestions`, `financial_discrepancies`, `duplicate_clusters`, `review_queue`) | Written by `data_quality/repairer.py` & `review_queue.py` |
| `analytics` | Atomic ETL Reload (`hvia_admin`) | 11-table star schema (`5` dimensions, `5` facts, `1` DQ metrics table) granted SELECT-only to `amira_readonly` | Read strictly via `hvia_app` (`get_app_session()`) by `analytics/` and `dashboard/` |

---

## 3. Package Responsibilities & Dependency Direction

1. **`config/` (`settings.py`, `logging_config.py`):** Typed `pydantic-settings` configuration with `SecretStr` password handling, DSN masking, loopback-only Ollama URL/model allowlists, and rotating log formatters (`SensitiveDataFilter` redacting DSNs, passwords, and Egyptian phones).
2. **`db/` (`connection.py`, `models.py`, `queries.py`, `inspector.py`):** Dual role engines (`get_engine()` admin vs `get_app_engine()` non-superuser `hvia_app`), `hide_parameters=True`, 42 ORM models matching `raw` parity, and schema catalog inspection generating `docs/schema_documentation.md`.
3. **`data_quality/` (`profiler.py`, `diagnoser.py`, `reporter.py`, `repairer.py`, `transform_rules.py`, `review_queue.py`, `validator.py`, `rules/`):** Read-only diagnostics (`raw`), transaction-scoped repairs (`staging`), rollback-capable JSON audit trail (`dq_audit`), Pandera schema contracts (`19` contracts across `staging` and `analytics`), and automated before/after verification.
4. **`ai/` (`client.py`, `sanitizer.py`, `prompts.py`, `advisor.py`):** Local-only Ollama `httpx` wrapper (`trust_env=False`), hard blocker on `:cloud` models and external hosts, pre-prompt PII scrubber (`PIILeakageError` guard), SHA-256 cluster cache, and strict Pydantic structural validators preventing hallucinated members or taxonomy drift.
5. **`etl/` (`restore.py`, `extract.py`, `transform.py`, `load.py`, `pipeline.py`):** Checksum-verified extraction, pure `Decimal` star-schema transformation (preserving historical prices verbatim), atomic MVCC-safe `analytics` loading, and checkpoint orchestration.
6. **`analytics/` (`_common.py`, `kpis.py`, `pricing.py`, `rfm.py`, `retention.py`, `treasury.py`, `forecasting.py`, `anomaly.py`):** Decoupled analytical & ML engines querying strictly `"analytics"` in `REPEATABLE READ READ ONLY` snapshots. Rejects `raw`/`staging` target schemas (`PermissionError`) and exposes both DB and deterministic in-memory `*_from_records` entry points.
7. **`dashboard/` (`app.py`, `pages/1..5`, `components/`):** Streamlit `>=1.57.0` (`1.67.0` locked) unified multi-page app (`st.navigation` / `st.Page`) with persistent cross-page session filters (`_hvia_persist_*` + `persist_state="session"`), isolated per-page `try/except Exception` error boundaries, `@st.cache_data(ttl=300)` loaders, Arabic/RTL-safe Plotly builders, and formula-escaped PII-free CSV/Excel exports.

---

## 4. Sync vs. Async & Concurrency Decisions

- **Profiler & DB Inspection:** `db/connection.py` provides per-event-loop `AsyncEngine` instances keyed by `WeakKeyDictionary` alongside an event-loop `asyncio.Semaphore` (`_ASYNC_MAX_CONCURRENCY`), preventing cross-loop future collisions in `pytest-asyncio` and async profiling workloads.
- **Analytics & BI Requests:** Synchronized via `get_app_session()` inside `execute_in_readonly_snapshot(...)` (`SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY`), which rolls back in `finally:` **only transactions started by the helper itself**. When a caller supplies an already-active transaction, the caller must commit or roll it back afterward or that transaction may remain idle and retain its snapshot across pooled Streamlit reruns.
- **Local AI Calls:** `OllamaClient` isolates connect timeouts (`5.0s`, `1.5s` for advisory UI health probes), read timeouts (`30.0s`), and cold first-load warm-up timeouts (`60.0s`), degrading cleanly to deterministic-only processing if local Ollama is offline or times out.
