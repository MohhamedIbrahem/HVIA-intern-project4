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

### 6. Run ETL Pipeline & Post-Repair Validation

Choose **only one** of the two ETL modes below (running `--no-ai` second replaces `staging` tables and overwrites any previously accepted Ollama product matches with offline fallback results):

```bash
# Option A: Full ETL (with local Ollama Tier-2 advisor, falling back gracefully if offline)
python -m etl.pipeline --json-out reports/etl_pipeline_summary.json

# Option B (alternative): Deterministic ETL bypassing live Ollama timeouts (routes Tier-2 candidates to dq_audit.review_queue)
python -m etl.pipeline --no-ai --json-out reports/etl_pipeline_summary.json

# Run Pandera (19 contracts) & SQL business-rule validation
python -m data_quality.validator --json-out reports/data_quality_final_report.json
```

### 7. Launch the Interactive BI Dashboard

#### Option A: Full Dockerized Stack (PostgreSQL + One-Shot Bootstrap + Loopback Streamlit)

```bash
# On Linux hosts, prepare writable directories for non-root container UID 10001 if needed:
# mkdir -p logs reports && chown -R 10001:10001 logs reports

# Builds slim runtime image, runs one-shot admin `bootstrap` (with log/report chown + verification),
# then starts non-root `dashboard` with read-only `hvia_app` credentials only (bound to 127.0.0.1:8501)
docker compose up -d
docker compose ps
```

*(Within the `1.916 GiB` Docker VM RAM budget: `postgres` = `512m`, `dashboard` = `768m`; `bootstrap` (`512m`) runs before `dashboard` and exits `0`, while Ollama stays natively on the Windows host via `http://host.docker.internal:11434`. Streamlit has no built-in viewer authentication and defaults to `127.0.0.1:8501`; place an authenticated reverse proxy in front of the service if setting `STREAMLIT_BIND_HOST=0.0.0.0`.)*

#### Option B: Local Conda Environment

```bash
streamlit run dashboard/app.py
```

Open `http://localhost:8501` in a browser to access the **Overview & System Health** landing page plus all 5 analytics apps (`Executive Command`, `Pricing & Profit Lab`, `Customer 360 & Retention`, `Treasury Reconciliation`, and `Forecasting & Anomaly`).

---

## Documentation Suite

| Document | Description |
|---|---|
| [docs/architecture.md](docs/architecture.md) | 3-schema PostgreSQL architecture, RBAC isolation, local Ollama & async lifecycle design |
| [docs/schema_documentation.md](docs/schema_documentation.md) | Catalog metadata for all 42 `raw` tables, 5 ENUMs, and 70 FKs |
| [docs/analytics_and_audit_schema.md](docs/analytics_and_audit_schema.md) | Analytical star schema (`analytics` · 11 tables) & governance audit schema (`dq_audit` · 7 tables) |
| [docs/etl_documentation.md](docs/etl_documentation.md) | 6-checkpoint `raw -> staging -> analytics` ETL lineage, margin/treasury transforms & idempotency |
| [docs/data_quality_report.md](docs/data_quality_report.md) | Validated before/after remediation metrics, scope notes, and zero-regression proof |
| [docs/testing_and_troubleshooting.md](docs/testing_and_troubleshooting.md) | Offline/integration test commands, coverage gate, security audit & troubleshooting runbook |
| [docs/demo_script.md](docs/demo_script.md) | Live 6–8 minute presentation & platform walkthrough script |

---

## Running Tests

```bash
# Offline unit, security & Streamlit AppTest suite (no Docker Postgres required)
pytest -m "not integration" -v

# Mandatory live PostgreSQL integration gate (fails immediately if hvia_postgres is unhealthy)
HVIA_REQUIRE_INTEGRATION=1 pytest tests/ -v

# Security, privacy & credential leakage audit
pytest tests/test_security_audit.py -v

# Coverage gate (>=80%) and Ruff lint
pytest -m "not integration" --cov=config --cov=db --cov=etl --cov=data_quality --cov=ai --cov=analytics --cov=dashboard --cov-fail-under=80
ruff check .
```

---

## Project Status

- **Phase 1 (Foundation & Infrastructure):** `COMPLETED` (7/7 tasks — `PR #3` `d7b6a0a`, tagged `phase-1-complete`)
- **Phase 2 (Data Profiling & Quality Diagnosis):** `COMPLETED` (6/6 tasks — `PR #4`–`#9`, baseline DQ reports generated)
- **Phase 3 (AI Engine, Automated Repair & ETL):** `COMPLETED` (7/7 tasks — `PR #11`–`#17`; `raw -> staging -> analytics` idempotent ETL loading 4,548 analytics rows, 19/19 Pandera contracts & 8/8 SQL rules passed)
- **Phase 4 (Analytics & ML Engines):** `COMPLETED` (6/6 tasks — `PR #18`, `#21`–`#23`; KPIs, pricing, RFM/retention, treasury reconciliation, walk-forward forecasting & ensemble anomaly detection)
- **Phase 5 (Interactive BI Dashboards):** `COMPLETED` (7/7 tasks — `PR #24`–`#27`; shared Arabic/RTL UI kit, 5 BI apps, unified `dashboard/app.py`, persistent cross-page filters, and error boundaries)
- **Phase 6 (QA, Security, Documentation & Docker Deployment):** `COMPLETED` (`P6-T01` >=80% coverage gate, `P6-T02` security audit, `P6-T03` technical docs suite, `P6-T04` Dockerized Streamlit deployment & live demo script)
