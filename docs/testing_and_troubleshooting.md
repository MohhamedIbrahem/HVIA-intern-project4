# Testing, Security Verification & Troubleshooting Guide

---

## 1. Running the Test Suite (`pytest`)

All commands run from `HVIA-intern-project4/` inside the Conda environment `hvia_task04`:

```bash
# 1. Offline unit & AppTest suite (no Docker Postgres or Ollama required)
pytest -m "not integration" -v

# 2. Full suite with mandatory PostgreSQL integration gate (fails immediately if hvia_postgres is unhealthy)
HVIA_REQUIRE_INTEGRATION=1 pytest tests/ -v

# 3. Full suite with >=80% module coverage gate
pytest -m "not integration" --cov=config --cov=db --cov=etl --cov=data_quality --cov=ai --cov=analytics --cov=dashboard --cov-fail-under=80 --cov-report=term-missing

# 4. Security, privacy & credential leakage audit
pytest tests/test_security_audit.py -v

# 5. Phase 5 multi-page Streamlit BI tests (UI components, 5 apps, unified navigation)
pytest tests/test_dashboard_components.py tests/test_dashboard_pages.py tests/test_dashboard_integration.py -v

# 6. Lint & code-quality check
ruff check .
```

### Pytest Isolation Markers (`pytest.ini` & `tests/conftest.py`)
- `integration`: Tests requiring the running `hvia_postgres` PostgreSQL 16 container (`HVIA_REQUIRE_INTEGRATION=1` aborts cleanly instead of silently skipping if Postgres is down).
- `reset_tables`: Drops committed tables inside the savepoint rollback wrapper for scratch tests verifying clean missing-schema / clean-slate behaviors without interfering with live `etl.pipeline` schemas.
- **Zero Production Records in Tests:** All unit suites consume Pydantic-validated synthetic builders in `tests/fixtures/factories.py` (`customer_factory`, `product_factory`, `invoice_factory`, `payment_factory`) and `MockOllamaController`.

---

## 2. Launching the Interactive BI Suite

```bash
# Unified multi-page Streamlit application (Overview + Apps 01-05)
streamlit run dashboard/app.py
```

Default URL: `http://localhost:8501`  
All pages read strictly from the `"analytics"` schema via the non-superuser `hvia_app` role (`@st.cache_data(ttl=300)`).

---

## 3. Troubleshooting Runbook

### 1. PostgreSQL Container Port Conflict (`5432` Already In Use)
- **Symptom:** `docker compose up -d postgres` fails to bind port `5432`, or `hvia_app` connects to a local Windows PostgreSQL service instead of `hvia_postgres`.
- **Resolution:** Ensure `.env` sets `POSTGRES_PORT=5433` (so `5433:5432` maps to Docker), recreate cleanly with `docker compose up -d postgres`, and confirm health via `docker inspect --format "{{.State.Health.Status}}" hvia_postgres`.

### 2. Re-Running Restore Hits `$student_restore_guard$`
- **Symptom:** Running `python -m etl.restore` on an already populated database stops immediately at `$student_restore_guard$`.
- **Resolution:** This protects existing tables from accidental overwrite. Run non-destructive verification/repair via `python -m etl.restore --ensure-raw` or `python -m etl.restore --verify-only`. Only pass `--rebuild-raw --confirm` if intentionally replacing `raw`.

### 3. Local Ollama `qwen3.5:4b` Read Timeouts or Slow Cold Loads
- **Symptom:** Live ETL takes >15–20 minutes or logs `Ollama unavailable` / read timeouts during Tier-2 product clustering.
- **Resolution:** Run deterministic ETL safely using `python -m etl.pipeline --no-ai`. Ambiguous Tier-2 suggestions are preserved as `PENDING` inside `dq_audit.review_queue`, keeping `analytics` 100% populated while `dashboard/app.py` displays `Ollama Offline` cleanly without blocking dashboard pages (`connect_timeout=1.5`s advisory probe).

### 4. Integration Tests Fail Immediately with `INTEGRATION GATE FAILED`
- **Symptom:** `HVIA_REQUIRE_INTEGRATION=1 pytest` exits code `1` during collection.
- **Resolution:** Start PostgreSQL (`docker compose up -d postgres`) and wait for `healthy`, or run offline tests (`pytest -m "not integration"`).

### 5. `UnicodeEncodeError` or Arabic Text Display Artifacts on Windows Console
- **Symptom:** PowerShell stdout prints garbled characters or `charmap` errors when running scripts.
- **Resolution:** Set UTF-8 mode (`$env:PYTHONUTF8=1`) in PowerShell. Note that dashboard Plotly titles/exports already handle NFC normalization, bidi isolation, and Excel formula escaping automatically (`dashboard/components/arabic.py`, `dashboard/components/exports.py`).

### 6. Docker VM Memory Budget (`1.916 GiB`)
- **Symptom:** PostgreSQL or containers get OOM-killed under Docker Desktop WSL limits.
- **Resolution:** Keep Ollama running natively on the Windows host (`http://localhost:11434` / `host.docker.internal:11434`) and never exceed `postgres:16-alpine`'s `512m` `mem_limit` in `docker-compose.yml`.
