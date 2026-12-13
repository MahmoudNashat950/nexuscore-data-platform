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

- Python — Device simulation and data ingestion
- MQTT / Mosquitto — Device messaging
- PostgreSQL + TimescaleDB — Telemetry storage
- FastAPI — Backend APIs
- React + Vite — Monitoring dashboard
- Docker Compose — Local infrastructure

## Current Progress

- [x] Docker and WSL2 environment
- [x] MQTT broker setup
- [x] PostgreSQL + TimescaleDB setup
- [x] Database schema
- [x] POC building and device provisioning
- [x] Device simulator
- [ ] Telemetry ingestion
- [ ] Backend APIs
- [ ] Live dashboard
- [ ] Testing and monitoring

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
