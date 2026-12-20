# NexusCore Graduation Readiness & Demo Guide (`INF-008–009` / Order 31)

This guide summarizes how to reproduce, test, and demonstrate the Data Engineering and simulated Dashboard deliverables cleanly and safely without touching persistent development data or Software Team systems.

---

## 1. Architecture Summary

- **Immutable Database Schema (`001–003`):** PostgreSQL 17.6 + TimescaleDB 2.23.0 (`tenants → sites → buildings → floors → rooms → devices → device_state`, hypertable `telemetry`, `event_deduplication`, `telemetry_quarantine`, `schema_migrations`).
- **Ingestion & Reliability (`ingestion/`):** Deterministic UUIDv5 POC provisioner (`100` devices), MQTTv311 QoS 1 subscriber with single-owner reconnect supervisor, failure latch, pre-SUBACK buffering, duplicate-JSON-key rejection with raw Base64 preservation, transactional `FOR SHARE` device registry checks, TimescaleDB chunk-prefixed FK handling, unexpected-topic raw quarantine, and atomic checksummed migration runner.
- **Analytics (`analytics/`):** Read-only, tenant-scoped historical & latest readings (`readings.py`), ingestion health & data-quality lag metrics (`metrics.py`), and reset-safe energy / climate / HVAC / room-deduplicated occupancy / coverage analytics (`domain_metrics.py`).
- **Simulated Executive Dashboard Demo (`dashboard/`):** Zero-dependency read-only Python HTTP server + inline SVG executive UI + safety-guarded simulated feeder backed by a disposable TimescaleDB stack (`infrastructure/docker-compose.demo.yml`).
- **Offline AI Scaffold (`ai/`):** Pure-stdlib reproducible dataset snapshots with SHA-256 checksums, strict chronological purge-gap splitting, causal anti-leakage features, and Persistence / Seasonal Naive / Ridge baselines (**pending academic approval `DEC-AI-01..08`**).

---

## 2. Reproducible Commands

### A. Unit Test Suite (No Docker Required)
```bash
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 PYTHON_DOTENV_DISABLED=1 \
  ingestion/.venv/bin/python -B -m pytest -p no:cacheprovider -p no:tmpdir \
  ingestion/tests simulator/tests analytics/tests dashboard/tests ai/tests
```

### B. Live Dashboard Demo (Simulated Data, Isolated Disposable DB)
```bash
export DEMO_POSTGRES_PASSWORD="$(openssl rand -hex 24)"
docker compose -p nexuscore_demo_disposable -f infrastructure/docker-compose.demo.yml up -d --wait
# Open http://127.0.0.1:8080

# Clean teardown (targets ONLY nexuscore_demo_disposable):
docker compose -p nexuscore_demo_disposable -f infrastructure/docker-compose.demo.yml down -v --remove-orphans
unset DEMO_POSTGRES_PASSWORD
```

### C. Disposable QA Stack (Live TimescaleDB + Mosquitto)
Uses [docker-compose.test.yml](file:///home/mahmoud_nashaat/projects/nexuscore/infrastructure/docker-compose.test.yml) (project `nexuscore_qa_disposable`, `tmpfs` DB, zero host DB port):
- **DE-02 (DB only):** `--profile runner` (`NEXUSCORE_RUN_LIVE_DB_TESTS=1 NEXUSCORE_QA_DISPOSABLE=1`)
- **DE-03 (DB + Mosquitto):** `--profile runner --profile mqtt` (`NEXUSCORE_RUN_LIVE_MQTT_TESTS=1 NEXUSCORE_QA_DISPOSABLE=1 MQTT_BROKER_HOST=qa-mosquitto MQTT_BROKER_PORT=1883`)
- Note: On Docker Desktop WSL2, pass a scratch override dropping `qa-mosquitto`'s `1884` host port if `/forwards/expose` returns HTTP 500.

---

## 3. Verified Live Evidence Matrix

| Area | Evidence |
|---|---|
| Migrations `001–003` + incremental atomic rollback | Verified live on PG 17.6 / TimescaleDB 2.23.0 (`DE-02`, `d9ee79c`) |
| `FOR SHARE` concurrency, TOCTOU prevention, FK chunk prefix | Verified live (`c5a8c34`, `d9ee79c`) |
| JSONB savepoint fallback (`pg_input_error_info`) & chunk pruning | Verified live (`DE-02`, `d9ee79c`) |
| Read-only analytics (`READ ONLY` + `statement_timeout`) | Verified live (`DE-02` + `metrics`/`domain_metrics` integration test) |
| Live Mosquitto E2E, obsolete-topic quarantine & recovery | Verified live (`DE-03`, `c8a0579`) |
| 100-device sustained workload (`300` events, ~`10 events/s`) | **`300/300` persisted in `30.02s` (`9.99 events/s`, zero loss)** (`c8a0579`) |
| Executive Dashboard Demo (`http://127.0.0.1:8080`) | Live-verified: 100 devices, 5 rule-based insights, 24 trend buckets, 6 quarantined rows, live 5s updates |

---

## 4. Honest Limitations & Pending External Gates

- **Simulated Data Only:** No live Software Backend integration, physical hardware telemetry, or production auth exists yet (`INT-00`–`05`, `API-001–007` remain `BLOCKED`).
- **AI Status:** `ai/` is an offline reproducible benchmark scaffold only; final AI objective/metrics/deliverables await `DEC-AI-01..08`.
- **Operations & Policies:** Automated retention (`DEC-DE-04`), persisted offline scheduler (`OPS-002`), cross-restart continuity marker, and persisted alerts (`DEC-DE-08`) await policy/schema approval (`DE-05`).
- **Host Environment Note:** Pre-existing host `nexuscore-mosquitto` container remains in Exit 3 loop due to a stale `"Ubuntu"` WSL bind mount (untouched by design; disposable QA Mosquitto starts cleanly).
- **Sustained Profiling Scope:** `QA-011` verified a 30s baseline (`300` events); multi-hour endurance profiling and production SLAs are not claimed.
