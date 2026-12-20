# HIGH-01: MQTT Subscriber & Persistence Recovery Design Review

- **Status:** OWNER-ACTIVATED (`DEC-DE-01` / `REL-006` via Roadmap V2) — **LOCAL IMPLEMENTATION COMPLETE (`V2-02`: `IMPLEMENTED / INTEGRATION_PENDING`)**
- **Roadmap items:** `REL-001–006`, `REL-008–010`, `INF-007` (local implementation verified with mocked tests; live broker/DB failure injection pending `V2-06`/`V2-07`)
- **Cross-restart continuity limitation:** In-process `prior_session_established` marker detects session continuity loss across reconnects within a running process, not across full process restarts.
- **Timeout caveat:** Individual configurable bounds (`DB_CONNECT_TIMEOUT=5s`, `DB_POOL_TIMEOUT=5s`, `DB_LOCK_TIMEOUT_MS=2000`, `DB_STATEMENT_TIMEOUT_MS=5000`, `MQTT_CONNECT_TIMEOUT<=keepalive`, `MQTT_SUBACK_TIMEOUT<=keepalive`) bound each stage independently and do not guarantee a single total transaction wall-clock deadline.
- **Reviewed against baseline:** `feature/mqtt-subscriber` at `e0ca9ce5d0aa7c4f35e3770ba1ba7eb3bc39f006`
- **Prior brief status:** No separate revised HIGH-01 brief file existed in the repository or Git history; this document establishes the reviewed design baseline from the existing source code and `PROJECT_ROADMAP.md` acceptance criteria.

---

## 1. Verified Current Behavior and Reliability Gaps

Inspection of `ingestion/src/nexuscore_ingestion/mqtt_subscriber.py`, `database.py`, `repositories/telemetry.py`, `repositories/quarantine.py`, and `infrastructure/mosquitto/config/mosquitto.conf` shows the following verified baseline behavior:

1. **No failure latch (`mqtt_subscriber.py`):** On `PERSISTENCE_ERROR` or `INVALID_PAYLOAD` (e.g., database outage or lock timeout), `on_message` logs the error, skips `client.ack()`, and returns normally. `client.loop_forever()` keeps the MQTT session open and continues receiving and processing later messages.
2. **Competing reconnect owners (`mqtt_subscriber.py`, `database.py`):** `create_client()` leaves Paho's `reconnect_on_failure=True` (default), so `loop_forever()` automatically reconnects to Mosquitto with Paho's internal 1–120 s backoff without verifying PostgreSQL readiness (`require_initialized`). Meanwhile, `psycopg_pool.ConnectionPool` runs its own background reconnect workers (`timeout=30.0`, `reconnect_timeout=300.0`).
3. **Unbounded or uncoordinated timeouts (`database.py`, `config.py`):** `ConnectionPool` configures `min_size=2, max_size=10, open=False` without explicit `connect_timeout`, `statement_timeout`, or `lock_timeout`. A blocked SQL statement or connection wait can stall `on_message` longer than `MQTT_KEEPALIVE` (default 60 s).
4. **Uncertain commit asymmetry (`repositories/telemetry.py` vs `quarantine.py`):** `quarantine.py` checks `if conn.closed: raise OperationalError(...)` after exiting `with conn.transaction():`. `telemetry.py` returns `True` *inside* `with conn.transaction():`, before `__exit__` executes `COMMIT`, and has no `conn.closed` post-commit check.
5. **ACK-stage failure ignored (`mqtt_subscriber.py`):** When `client.ack(message.mid, message.qos)` raises or returns `!= MQTT_ERR_SUCCESS` (e.g., `MQTT_ERR_NO_CONN`), `on_message` logs an error and returns without tripping recovery.
6. **Session continuity loss not surfaced (`mqtt_subscriber.py`):** `on_connect` logs `flags.session_present` at `INFO` level only; an unexpected `session_present=False` on reconnect is not detected or distinguished from first startup.
7. **Subscription readiness (`REL-006`):** `on_subscribe` logs an error on rejected `SUBACK` or QoS downgrade (`reason_codes[0] != 1`) but leaves the client running without disconnecting or marking readiness unhealthy.
8. **No graceful `SIGTERM` handling (`mqtt_subscriber.py`):** `run_subscriber()` relies on `loop_forever()` and `finally: client.disconnect()`. It installs no `SIGTERM` handler and has no shared shutdown event to interrupt retry/backoff sleeps.

---

## 2. Proposed Recovery Architecture (`DEC-DE-01`)

### 2.1 Single Reconnect Owner & State Machine

Disable Paho's automatic reconnect (`reconnect_on_failure=False` in `create_client()`). One outer supervisor loop in `run_subscriber()` owns the entire lifecycle across both PostgreSQL and MQTT:

```text
STARTING ──(pool open + require_initialized + MQTT connect + SUBACK QoS 1)──▶ HEALTHY
    ▲                                                                            │
    │                                          (recoverable DB/ACK/SUBACK/MQTT   │
    │                                           failure or unexpected disconnect) │
    │                                                                            ▼
STOPPED ◀──(stop_event set)──── RECOVERING ◀──(trip failure latch + disconnect)──┘
```

- **Why:** Paho's built-in `loop_forever()` reconnects blindly on socket loss even when PostgreSQL is unavailable or when a DB failure occurs on a healthy MQTT socket. Owning reconnect in a single supervisor guarantees:
  1. MQTT never reconnects until PostgreSQL passes a readiness/schema probe (`SELECT 1` + `require_initialized`).
  2. No two components (`on_disconnect`, Paho `loop_forever`, outer loop) race on `connect()` / `reconnect()` / `disconnect()`.
  3. Only one MQTT client instance per process uses `MQTT_CLIENT_ID`, preventing self-eviction loops at the broker.

### 2.2 Failure Latch (`on_message` & Callbacks)

Introduce a per-session `SessionState` (protected by a lock / `threading.Event` for `failed` and `ready`):

- **Trigger conditions:**
  - `process_telemetry()` returns `PERSISTENCE_ERROR`, `INVALID_PAYLOAD` (quarantine persistence failure), or `PROCESSING_ERROR`.
  - `client.ack()` raises an exception or returns `!= mqtt.MQTT_ERR_SUCCESS`.
  - `on_connect` receives a failure CONNACK or unexpected `session_present=False` (per policy).
  - `on_subscribe` fails to confirm QoS 1 (`len(reason_codes) != 1 or reason_codes[0] != QOS`).
- **Latch semantics:**
  1. Immediately set `session.failed = True` and record `failure_reason`.
  2. Do **not** call `client.ack()` for the triggering message or any queued callback in the same session.
  3. In `on_message`: check `if session.failed or stop_event.is_set(): return` at entry (before `process_telemetry`) and again before `client.ack()`. This prevents processing or ACKing any buffered messages from the failed session while Paho drains callbacks.
  4. Request clean teardown of the current MQTT network loop (`client.disconnect()`), waking the outer supervisor loop to enter `RECOVERING`.

### 2.3 Bounded Backoff and Timeouts

All blocking I/O and recovery waits must be bounded:

| Layer | Proposed bound (candidate defaults) | Purpose |
|---|---|---|
| PostgreSQL `connect_timeout` | 5 s (aligned with `migrations.py` / `provision.py`) | Prevent TCP SYN stalls during DB outage |
| Pool acquisition `timeout` | 5 s (currently 30 s default) | Fail fast back to latch when pool is exhausted/down |
| Per-transaction `lock_timeout` | 2 s (via connection `options` or `SET LOCAL`) | Prevent table-lock hangs from blocking MQTT keepalive |
| Per-transaction `statement_timeout` | 5 s | Bound stuck queries inside `on_message` |
| MQTT `connect` / `SUBACK` wait | `min(keepalive, 10)` s | Prevent half-open broker hangs |
| Recovery backoff | Exponential with full jitter: `min_delay=1 s`, `factor=2`, `max_delay=60 s` | Avoid thundering herd while bounding recovery latency |

> **Note:** Combined worst-case `on_message` DB wait (`acquire + lock/statement timeout`) should stay comfortably below `MQTT_KEEPALIVE` (60 s) so Paho's network loop continues servicing PINGREQ/PINGRESP or cleanly detects a dead broker.

### 2.4 Retained-Session Redelivery

- `clean_session=False` and stable `MQTT_CLIENT_ID` remain mandatory.
- `infrastructure/mosquitto/config/mosquitto.conf` sets `persistence true` without `persistent_client_expiration`, retaining session queues across broker restarts.
- Because the failure latch stops processing/ACKing immediately on the first recoverable error and closes the MQTT session, Mosquitto retains all un-ACKed QoS 1 messages (the failed message plus any inflight un-ACKed deliveries) and redelivers them upon the next clean reconnect after PostgreSQL recovers.
- **Verified limitation:** QoS 0 messages (`message.qos <= 0`) are never retained or redelivered by MQTT; only QoS 1+ deliveries have broker-side session redelivery.

### 2.5 Session Continuity Loss Detection

- Track whether the subscriber has previously established a session (`prior_session_established: bool`, and optionally a local/DB session epoch marker—see Open Decisions).
- On `on_connect`:
  - If `flags.session_present` is `True`: continuity preserved.
  - If `flags.session_present` is `False` **after** a session was previously established (or after a persisted non-clean shutdown marker): emit a `CRITICAL`/`ERROR` log and increment a continuity-loss counter indicating that un-ACKed broker-queued QoS 1 messages may have been dropped (e.g., broker persistence reset or session expiry).
  - Never silently treat unexpected `session_present=False` as normal steady-state recovery.

### 2.6 Uncertain Commits & Idempotency

- **Required fix in `repositories/telemetry.py`:** Move `return True` *outside* `with conn.transaction():` and add `if conn.closed: raise OperationalError("Telemetry commit could not be confirmed")` matching `repositories/quarantine.py`.
- **Commit uncertainty handling:**
  - Any exception during `COMMIT` (or `conn.closed` after transaction exit) propagates as a persistence failure -> `PERSISTENCE_ERROR` (telemetry) or `INVALID_PAYLOAD` (quarantine) -> **never ACKed** -> trips failure latch.
  - On redelivery after recovery:
    - **Telemetry:** `event_deduplication` (`ON CONFLICT (event_id) DO NOTHING`) detects whether the uncertain commit actually landed on PostgreSQL. If it did, `save_telemetry()` returns `False` (`ProcessingOutcome.DUPLICATE`), which is safely ACKed without duplicating `telemetry` rows or regressing `device_state`.
    - **Quarantine:** `telemetry_quarantine` has no deduplication key; redelivery after an uncertain commit may insert a second quarantine row (documented at-least-once behavior), which is safe and preserves rejected payloads.

### 2.7 Explicit ACK Stages

Treat QoS 1 acknowledgment as three explicit stages:

1. **Stage 1 — Persistence committed:** `save_telemetry()` returned `True`/`False` or `save_quarantine()` returned `True`, outer `conn.transaction()` committed without error, `not conn.closed`, and `not session.failed`.
2. **Stage 2 — Paho handoff (`client.ack`):** `client.ack(message.mid, message.qos)` executes without exception and returns `MQTT_ERR_SUCCESS`. Any exception or non-success return code (`MQTT_ERR_NO_CONN`, etc.) **trips the failure latch** and disconnects so the broker retains and redelivers the message.
3. **Stage 3 — Wire delivery (best-effort in MQTT 3.1.1):** MQTT 3.1.1 provides no broker confirmation of `PUBACK`. If TCP drops before the `PUBACK` reaches Mosquitto, Mosquitto redelivers on reconnect and Stage 1 deduplication handles it idempotently.

### 2.8 Graceful Shutdown (`INF-007`)

- Install `SIGINT` and `SIGTERM` handlers in `run_subscriber()` setting a shared `stop_event = threading.Event()`.
- Wake/cancel any recovery backoff sleep via `stop_event.wait(delay)` so shutdown is immediate during outages.
- In `on_message`, if `stop_event.is_set()` before processing begins, return without processing or ACKing so the message remains queued at the broker. If a DB transaction is already in flight, let it finish within its bounded timeout; ACK only if committed cleanly and the socket is still connected; otherwise let the broker redeliver on next startup.
- Call `client.disconnect()`, allow loop exit cleanly, and close `pool` via `with pool:`.

---

## 3. `REL-006`: Subscription Readiness and QoS Enforcement Design

- **Status:** Design complete — **Implementation BLOCKED** pending `DEC-DE-01` / Order 02 (`HIGH-01` single reconnect owner and downgrade retry-vs-exit policy).
- **Verified current gap (`mqtt_subscriber.py`):** `on_connect` calls `client.subscribe(topic, qos=QOS)` and `on_subscribe` checks `len(reason_codes) != 1 or reason_codes[0] != QOS`, but both only log on error. The client stays connected and healthy-looking with no readiness flag and no disconnect/recovery trigger.

### 3.1 Readiness Invariant and State Transitions

1. **`SessionState.subscription_ready: bool` (default `False`):**
   - Reset to `False` whenever a connection attempt starts, inside `on_connect` before calling `client.subscribe()`, and inside `on_disconnect`.
   - Set to `True` **only** in `on_subscribe` when `mid == pending_subscribe_mid`, `len(reason_codes) == 1`, and `reason_codes[0] == QOS` (`1`).
   - Expose readiness via `SessionState.is_ready` (`connected and subscription_ready and not failed`), never treating CONNACK alone as ready.
2. **Failure and Downgrade Handling (no silent degradation):**
   - `client.subscribe()` returning `result != mqtt.MQTT_ERR_SUCCESS` (or raising): trip failure latch (`failed = True`), keep `subscription_ready = False`, disconnect and hand off to the single reconnect owner.
   - Rejected `SUBACK` (`reason_code.is_failure`, e.g., `Not authorized`, `Unspecified error`) or unexpected `len(reason_codes) != 1`: keep `subscription_ready = False`, log error, trip failure latch, and disconnect.
   - **QoS downgrade (`Granted QoS 0` when `QOS == 1`):** treat identically to rejection (`subscription_ready = False`, trip failure latch, disconnect). Operating at QoS 0 silently breaks at-least-once broker retention/redelivery.
   - **Reconnect reset:** Even when `flags.session_present is True`, `on_connect` still re-issues `SUBSCRIBE` at `QOS = 1` and waits for `SUBACK` before setting `subscription_ready = True` (unless an explicit retained-subscription policy overrides this).
3. **Why implementation is deferred to `DEC-DE-01`:**
   - Implementing disconnect/retry inside `on_subscribe` while Paho's `loop_forever(reconnect_on_failure=True)` remains active would introduce competing recovery logic.
   - `DEC-DE-01` item 5 must decide whether a QoS 0 downgrade retries with bounded backoff or exits non-zero immediately as broker misconfiguration.

### 3.2 Planned Verification Cases (post-approval)

- Rejected `SUBACK` (`Unspecified error` / `Not authorized`) keeps `subscription_ready == False`, trips failure latch, and prevents normal readiness.
- Downgraded `SUBACK` (`Granted QoS 0`) keeps `subscription_ready == False`, trips failure latch, and triggers configured recovery/exit.
- Multi-code or mismatched-`mid` `SUBACK` is rejected safely.
- `client.subscribe()` returning `MQTT_ERR_NO_CONN` trips failure latch without waiting indefinitely for `SUBACK`.
- Reconnect after failure resets `subscription_ready` to `False` until a new `SUBACK` grants QoS 1.

---

## 4. Unresolved Requirements / Decisions (`DEC-DE-01`)

Implementation (Order 02) remains **BLOCKED** pending explicit owner decisions on the following items:

1. **Maximum recovery retries / liveness policy:** Should `RECOVERING` retry indefinitely with bounded backoff (e.g., capped at 60 s, suitable for Docker `restart: unless-stopped` / long outages) or exit non-zero after `N` consecutive failed attempts / `T` max downtime so the orchestrator restarts the container?
2. **Continuity loss (`session_present=False` after prior session) policy:** Should unexpected `session_present=False` log `CRITICAL` and continue ingesting new deliveries, or halt startup/reconnect requiring operator acknowledgment?
3. **Persistent session-continuity marker:** Should continuity loss detection track in-memory `prior_session_established` only (detects mid-run session loss) or persist a client-session marker in PostgreSQL / local state (also detects broker wipe across subscriber restarts)?
4. **Timeout values & non-recoverable DB errors:** Confirm exact candidate defaults (`connect_timeout=5s`, `pool timeout=5s`, `lock_timeout=2s`, `statement_timeout=5s`) and confirm whether schema/initialization mismatch (`require_initialized` failure during recovery) should be fatal (exit non-zero) rather than retried.
5. **Subscription QoS downgrade (`REL-006`):** Confirm whether a broker QoS 0 downgrade on `SUBACK` should trigger bounded retry/recovery or fail-fast exit as a broker misconfiguration.
