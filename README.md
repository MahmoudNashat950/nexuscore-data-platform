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
- [ ] Device simulator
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
