# HVIA Task 04 — Amira Al Sebou

**Advanced Data Engineering, BI & AI Challenge**  
*Theme: From Messy Data to Trusted Decisions*

---

## Overview

This repository houses the end-to-end data engineering, data quality, machine learning, local AI, and Business Intelligence solution for **HVIA Task 04 (Amira Al Sebou)**. The project transforms a multi-table PostgreSQL business database (42 connected tables across sales, products, customers, inventory, suppliers, and treasury) into a validated analytical foundation powering five interactive Streamlit applications.

---

## Mandatory Privacy, Security & Data Integrity Principles

1. **Source Data Immutability:** The original PostgreSQL dump and `raw` schema remain strictly read-only. `raw` is owned by the NOLOGIN `raw_owner` role; the non-superuser `hvia_app` login gets SELECT-only access through the `amira_readonly` group; row- and statement-level triggers block INSERT/UPDATE/DELETE/TRUNCATE. Only the audited `rebuild_raw_schema(confirm=True)` path may replace `raw`.
2. **Historical Fact Preservation:** Historical invoice unit prices and transaction totals are never overwritten with current catalog prices.
3. **100% Local AI Only:** All LLM-assisted diagnostics run strictly locally via **Ollama** using `qwen3.5:4b` (or local `qwen3.5:9b`). Company data must **never** be sent to external APIs, cloud LLMs, or remote Ollama models (such as `kimi-k3:cloud`).
4. **AI-Assisted & Deterministic Verification:** Deterministic Tier-1 normalization (Unicode NFC Arabic cleaning, digits, dirty phone flagging) runs unconditionally; local Ollama `qwen3.5:4b` handles Tier-2 ambiguity (product name clusters, manual-to-catalog matching). "No manual preprocessing" means no manual Excel/human record edits — never "no deterministic code." Every AI suggestion is verified by Python/SQL rules before staging writes.
5. **Auditability & Zero Silent Deletion:** Every transformation is recorded in an auditable repair log (`old_value`, `new_value`, `rule`, `reason`, `timestamp`); records are never arbitrarily deleted.
6. **Zero Data Exposure:** Database dumps (`.sql`), `.env` files, logs, and generated business reports are excluded from version control via `.gitignore`.

---

## Architecture Summary

### Data Pipeline Flow

1. **Restore (`raw`):** Load the original PostgreSQL dump into an isolated database instance (`amira_training_lab`) with an untouched `raw` schema copy (full DDL preserved via `LIKE ... INCLUDING ALL`, self-contained serial sequences, `raw_owner` ownership, and SELECT-only `hvia_app` access).
2. **Data Quality (`Profile -> Diagnose -> Repair -> Validate -> Document`):**
   - **Tier 1 (Deterministic Rules):** Schema, completeness, Unicode NFC Arabic normalization, financial arithmetic checks, outlier detection, and referential integrity.
   - **Tier 2 (Local AI Advisor):** Summarized metadata/pattern review via local Ollama `qwen3.5:4b` (never raw PII).
   - **Tier 3 (Human Approval):** Review queue for ambiguous duplicate clusters or business rule conflicts.
3. **ETL (`raw -> staging -> analytics`):** Idempotent Python + SQLAlchemy pipelines writing cleaned/annotated records into `staging` and analytical marts/views into `analytics`.
4. **BI & ML Applications (Streamlit + Plotly):**
   - **App 01 — Executive Command Center:** Sales, orders, collections, refunds, branches, and sales representatives.
   - **App 02 — Product Pricing & Profit Lab:** Catalog vs. historical invoice prices, cost breakdown, margin bands, and what-if price simulations.
   - **App 03 — Customer 360 & Retention:** RFM scoring, segmentation (KMeans validation), repeat purchase behavior, and cohort retention.
   - **App 04 — Treasury Reconciliation:** Cash position by branch/payment method, receipts/payments/refunds matching, and discrepancy drill-downs.
   - **App 05 — Forecasting & Anomaly Engine:** Short-horizon time-series forecasting (`statsmodels` ETS/ARIMA with 95% CI and temporal walk-forward validation) and anomaly alerts.

---

## Technology Stack

| Layer | Technology |
|---|---|
| **Database** | PostgreSQL 16 (Docker Compose) |
| **Core Language** | Python 3.12 (Conda environment `hvia_task04`) |
| **ORM & Drivers** | SQLAlchemy 2.0, `psycopg2-binary`, `asyncpg` |
| **Data Processing & DQ** | Pandas, NumPy, SciPy, Pandera, Pydantic, RapidFuzz |
| **Arabic Text Support** | Python `unicodedata`, `arabic-reshaper`, `python-bidi` |
| **Analytics & ML** | `statsmodels`, `scikit-learn` |
| **BI Dashboards** | Streamlit, Plotly, Matplotlib, Seaborn |
| **Local AI** | Ollama (`qwen3.5:4b`) via `ollama` / `httpx` |
| **Testing & Linting** | `pytest`, `pytest-cov`, `pytest-asyncio`, `pytest-mock`, `ruff` |

---

## Repository Structure

```text
HVIA-intern-project4/
├── .gitignore
├── README.md
├── pytest.ini                       # Pytest markers, strict mode & async loop config
├── requirements.txt                 # Direct Python dependencies
├── requirements.lock.txt            # Locked reproducible environment snapshot
├── docker-compose.yml               # PostgreSQL 16 service
├── .env.example                     # Environment variable template
├── config/                          # Settings & centralized rotating logging
├── db/                              # Connection pooling, SQLAlchemy ORM models & catalog inspector
├── etl/                             # Dump restoration & raw -> staging -> analytics ETL
├── data_quality/                    # Profiler, diagnoser, repairer, validator, reporter & rules
├── ai/                              # Local Ollama client, prompt templates & DQ advisor
├── analytics/                       # KPIs, pricing, RFM, retention, treasury, forecasting, anomaly
├── dashboard/                       # Multi-page Streamlit app & reusable Plotly components
├── tests/                           # Unit, integration, DQ, ETL, ML & negative tests
├── docs/                            # Architecture, schema, ETL, DQ & user documentation
├── logs/                            # Rotating log files (gitignored)
└── reports/                         # Generated DQ & validation reports (gitignored)
```

---

## Environment Setup

### 1. Create and Activate the Conda Environment

```bash
conda create -n hvia_task04 python=3.12 -y
conda activate hvia_task04
# Reproducible install (recommended):
pip install -r requirements.lock.txt
# Or, to intentionally re-resolve versions:
# pip install -r requirements.txt
```

### 2. Configure Environment Variables

```bash
cp .env.example .env
# Set POSTGRES_PASSWORD for the hvia_admin restore/ETL role and
# POSTGRES_APP_PASSWORD for the non-superuser hvia_app runtime role.
# Use POSTGRES_PORT=5433 if a local PostgreSQL already occupies 5432.
```

### 3. Start PostgreSQL

```bash
docker compose up -d postgres
```

### 4. Restore the Database

```bash
# Initial restore into an empty database (protected by $student_restore_guard$):
python -m etl.restore
# or with a specific dump file:
python -m etl.restore path/to/dump.sql

# Non-destructive repair/verification on an already-restored database:
python -m etl.restore --ensure-raw
python -m etl.restore --verify-only

# Explicit destructive raw rebuild only with confirmation flag:
python -m etl.restore --rebuild-raw --confirm
```

Re-running `python -m etl.restore` on an already-populated database stops safely at `$student_restore_guard$`. Use `--ensure-raw` on an existing database to non-destructively create missing `raw` objects, synchronize sequences/roles, and enforce immutability triggers without dropping existing `raw` tables.

### Database Roles & Raw Protection

| Role | Login | Purpose | Key privileges |
|---|---|---|---|
| `hvia_admin` | Yes (superuser) | Restore, ETL, migrations, verification | Owns `public`; may explicitly rebuild `raw` |
| `hvia_app` | Yes (non-superuser) | Application/runtime queries | SELECT on `public` and `raw` through `amira_readonly`; no DDL/DML |
| `raw_owner` | No | Owns the immutable snapshot | Owns `raw` schema, tables, sequences, indexes, and trigger function |
| `amira_readonly` | No | NOLOGIN privilege group | USAGE on `public`/`raw`; SELECT on tables |

Application code should use `get_app_session()` / `get_app_async_session()`; restore, ETL, and admin tests use `get_session()` / `get_async_session()`. The `raw` schema has 42 row-level and 42 statement-level `ENABLE ALWAYS` triggers, so writes are blocked for normal sessions (including table owners) and even when `session_replication_role=replica`. A PostgreSQL superuser can still explicitly disable/drop triggers or drop the schema; that is reserved for the audited rebuild path.

### 5. Verify Local Ollama Setup

Ensure the local Ollama service is running and that only local models are configured:

```bash
ollama list
```

---

## Running Tests

```bash
# Full suite with a hard integration gate (fails if PostgreSQL is down)
HVIA_REQUIRE_INTEGRATION=1 pytest tests/ -v

# Integration tests only (requires running PostgreSQL container)
pytest tests/ -v -m integration

# Unit tests only
pytest tests/ -v -m "not integration"

# With coverage
pytest --cov=. --cov-report=term-missing
```

Current suite: **264 tests** (162 unit, 102 integration), covering config/PII security, app-role privileges, public/raw definition and sequence parity, isolated schema sessions, loop-safe async lifecycle, ORM reflection parity, catalog schema inspection, concurrent SQL data profiling, Arabic text/encoding/numeral diagnostics, and cross-table referential, financial arithmetic, completeness, temporal, range, and outlier diagnostics.

---

## Project Status

- **Phase 1 (Foundation & Infrastructure):** `COMPLETED` (7/7 tasks — merged to `main` in PR #3 `d7b6a0a`, tagged `phase-1-complete`)
  - P1-T01 Repository Hygiene — ✅ Done (`a14cc19`)
  - P1-T02 Docker + Conda — ✅ Done (`8fee081`)
  - P1-T03 Settings & Logging — ✅ Done (`8fee081` + `9fba125` + `b4c1063`)
  - P1-T04 SQL Restore & Immutable `raw` Schema — ✅ Done (`f0a2078` + `9fba125` + `b4c1063`; `raw_owner`/`hvia_app` role split, sequence isolation, 84 `ENABLE ALWAYS` triggers, `--ensure-raw`/`--verify-only`)
  - P1-T05 Database Connection Pool & Async Engine — ✅ Done (`e290431` + `9fba125`; admin and app-role engines, loop-safe async pools)
  - P1-T06 42-Table ORM Models & Query Helpers (`db/models.py`, `db/queries.py`) — ✅ Done (`99bc738` + `b4c1063`)
  - P1-T07 Test Infrastructure, Synthetic Factories & Mock Ollama (`tests/conftest.py`, `tests/fixtures/`) — ✅ Done (`b2bf2ba` + `9fba125` + `b4c1063`)
- **Phase 2 (Data Profiling & Quality Diagnosis):** `IN_PROGRESS` (4/6 on this branch; 5/6 across parallel branches — 264/264 tests passing here, `ruff` clean)
  - P2-T01 Schema, Constraint & Relationship Inspector (`db/inspector.py`, `docs/schema_documentation.md`) — ✅ Done (merged to `main` in PR #4 `ae7366f`)
  - P2-T02 Concurrent Automated Data Profiler (`data_quality/profiler.py`, `reports/data_profile.{json,md}`) — ✅ Done (merged to `main` in PR #5 `34480bd`)
  - P2-T03 Arabic Text & Encoding Diagnostics (`data_quality/rules/arabic_text.py`, `reports/dq_arabic_text.{json,md}`) — ✅ Done (merged to `main` in PR #6 `358c653`)
  - P2-T04 Duplicate, Fuzzy Match & Dirty Identifier Diagnostics (`data_quality/rules/duplicates.py`) — ✅ Done on branch `feature/p2-t04-duplicate-diagnostics` (`36be933`)
  - P2-T05 Cross-Table Referential, Financial, Completeness & Outlier Audit (`data_quality/rules/{referential,completeness,outliers}.py`, `reports/dq_{referential,completeness,outliers}.{json,md}`) — ✅ Done (`feature/p2-t05-audit-rules`)
  - `P2-T06` Pre-Repair Data Quality Diagnoser & Baseline Report is next (after merging `P2-T04` & `P2-T05`)
- **Phase 3–6:** Pending — See implementation plan.
