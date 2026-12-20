# NexusCore — Smart Building Automation Platform

NexusCore is a smart building automation platform designed to monitor
devices, collect real-time telemetry, support automation, and enable
data-driven insights.

## Project Scope

This repository focuses on the Data Engineering and AI components
of the NexusCore graduation project.

The initial proof of concept uses simulated devices to generate
realistic smart-building telemetry.

## Architecture

- Python — Device simulation, provisioning, telemetry ingestion, and internal read-only analytics queries (`simulator/`, `ingestion/`, `analytics/`)
- MQTT / Mosquitto — Device messaging (Docker Compose)
- PostgreSQL + TimescaleDB — Telemetry, metadata, and quarantine storage (Docker Compose)
- Docker Compose — Local infrastructure (`infrastructure/docker-compose.yml`)
- Planned (placeholder directories, not yet implemented) — Backend APIs (`backend/`)
- Offline AI Engineering Scaffold (`ai/`, pure Python stdlib; `PENDING DEC-AI-01..08`, zero live inference)
- Standalone Simulated Demo — Executive & Operations Dashboard (`dashboard/`, disposable TimescaleDB stack `infrastructure/docker-compose.demo.yml`)

## Current Progress

- [x] Docker and WSL2 environment
- [x] MQTT broker setup
- [x] PostgreSQL + TimescaleDB setup
- [x] Database schema (migrations 001–003 and incremental migration runner capability)
- [x] POC building and device provisioning
- [x] Device simulator
- [x] Telemetry ingestion (local implementation complete: validation, duplicate-key rejection, transactional device registry checks, unexpected-topic quarantine, MQTT recovery supervisor & QoS 1 readiness; TimescaleDB chunk-prefixed FK fix committed; live PostgreSQL/TimescaleDB & Mosquitto integration verified in DE-02 and DE-03)
- [x] Internal read-only historical, latest, health/lag, and POC domain analytics (`analytics/readings.py`, `analytics/metrics.py`, `analytics/domain_metrics.py`; live DB verified)
- [x] Standalone Simulated BI Dashboard & Phase 1 Engineering Operations Center (`dashboard/` + `infrastructure/docker-compose.demo.yml`; 9-view BI UX + Device Troubleshooting Drawer + Commissioning Readiness + Bounded 90d/5000-row CSV/JSON Export + AI question catalog & 7 read-only tool contracts, loopback-only `127.0.0.1:8080`, zero Software Backend or live LLM integration)
- [x] Live MQTT broker integration & sustained 100-device workload (`DE-03` / `V2-07`: 300 events at `9.99 events/s`, zero loss, in disposable QA stack)
- [x] Candidate `v2.0` integration contracts, dry-run metadata reconciliation planner & handoff specs (`contracts_v2.py`, `metadata_reconciler.py`, `docs/integration-contracts-and-migration-004-spec.md`, `docs/de05-policies-and-operations-design.md`, `docs/graduation-readiness-and-demo-guide.md`, `docs/pr-11-readiness-summary.md`)
- [x] Offline AI dataset, causal features, forecasting baselines & `SIM-012` seeded synthetic anomaly benchmark scaffold (`ai/`, pure stdlib; **pending academic approval `DEC-AI-01..08`**)
- [ ] Backend APIs (production `API-001–007` remains blocked on `DEC-DE-09` / `DEC-SW-07`)
- [ ] Data retention activation (`DEC-DE-04`), offline scheduler (`OPS-002`), and persisted alerts (`DEC-DE-08`)

## Getting Started

### Fresh local deployment

From the repository root, use Python 3.12 and Docker Compose v2. Create a
local environment file only if one does not already exist.

```bash
test -f .env || cp .env.example .env
python3.12 -m venv ingestion/.venv
ingestion/.venv/bin/python -m pip install -e 'ingestion[dev]'
```

Set `POSTGRES_PASSWORD` in `.env` before the first launch. Use the existing
database password when reusing a volume. The local initializer and ingestion
use the same password as Compose unless `DATABASE_URL` overrides it.

### Start or resume the local stack

Run this sequence from the repository root for both new and existing volumes.
The last command starts the subscriber in the foreground.

```bash
docker compose --env-file .env -f infrastructure/docker-compose.yml up -d --wait --no-recreate &&
ingestion/.venv/bin/python -m nexuscore_ingestion.migrations &&
ingestion/.venv/bin/python -m nexuscore_ingestion.mqtt_subscriber
```

The initializer targets `nexuscore.public` on localhost port 5432. It installs
the three migrations on an empty schema or verifies an existing installation.
It stops on untracked objects or ambiguous history. Ingestion checks readiness
before connecting to MQTT. See [database initialization and status](docs/database-design.md#local-database-initialization)
for inspection commands and failure handling.

### Provision the smart-building POC

After database initialization, run this command from the repository root.
It can run before starting the subscriber.

```bash
ingestion/.venv/bin/python -m nexuscore_ingestion.provision
```

This creates one tenant, one site, two buildings, six floors, 30 rooms and
100 devices. Each building has 50 devices across 15 rooms. The inventory has
25 environmental sensors, 15 energy meters, 20 occupancy sensors, 20 smart
lights and 20 HVAC devices.

Rerun the same command to verify existing records and add missing ones.
Conflicts abort the transaction. Existing UUIDs and device states are preserved.
The [inventory query](docs/database-design.md#poc-device-inventory) lists the
database UUIDs, codes and room assignments.

### Simulate telemetry

With the subscriber running and the POC provisioned, open a second terminal
at the repository root and run `ingestion/.venv/bin/python -m simulator`.
The default workload spreads 100 messages across 10 seconds. Press Ctrl+C to
stop. See the [simulator guide](docs/simulator.md) for smaller runs, seeded
measurements and database verification.

### Standalone Dashboard Demo (Simulated Data)

Launch the isolated executive/operations dashboard backed by a disposable
TimescaleDB instance (`tmpfs`, separate project `nexuscore_demo_disposable`,
no host port `5432` exposed, zero impact on existing development data):

```bash
export DEMO_POSTGRES_PASSWORD="$(openssl rand -hex 24)"
docker compose -p nexuscore_demo_disposable -f infrastructure/docker-compose.demo.yml up -d --wait
```

Open `http://127.0.0.1:8080` in your browser. All data is explicitly labeled
as **SIMULATED DEMO DATA** (POC topology only; no live Software Backend,
hardware, or AI integration).

Tear down ONLY the disposable demo stack when finished:

```bash
docker compose -p nexuscore_demo_disposable -f infrastructure/docker-compose.demo.yml down -v --remove-orphans
unset DEMO_POSTGRES_PASSWORD
```

### Automated Tests and Limitations

Run the isolated unit test suite (374 mocked tests across `ingestion/tests`,
`simulator/tests`, `analytics/tests`, `dashboard/tests`, and `ai/tests`) from
the repository root without a running broker or database:

```bash
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 PYTHON_DOTENV_DISABLED=1 \
  ingestion/.venv/bin/python -B -m pytest -p no:cacheprovider -p no:tmpdir \
  ingestion/tests simulator/tests analytics/tests dashboard/tests ai/tests
```

Current limitations:
- Automatic data-retention policies for `telemetry`, `event_deduplication`, and `telemetry_quarantine` are design targets only and are not yet implemented (`DEC-DE-04`).
- 20 live integration tests (`DE-02` / `V2-06`: 11 DB + 4 analytics; `analytics/tests/test_metrics_integration.py`: 1 live metrics/domain test; `DE-03` / `V2-07`: 4 live Mosquitto E2E/recovery/100-device workload tests) pass in the disposable QA stack (`infrastructure/docker-compose.test.yml`).
- In-process MQTT session continuity tracking detects session loss across reconnects within one process run, not across full process restarts.
