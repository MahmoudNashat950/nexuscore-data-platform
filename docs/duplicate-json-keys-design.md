# DQ-011: Duplicate JSON-Key Loss Gap (Design)

- **Status:** OWNER-ACTIVATED (`DQ-011` Option A + Q1 via Roadmap V2) — **LOCAL IMPLEMENTATION COMPLETE (`V2-03`: `IMPLEMENTED / INTEGRATION_PENDING`)**
- **Roadmap item:** Order 09 (`DQ-011`: design only after `GATE-REV`)
- **Baseline:** `feature/mqtt-subscriber` (`2de49a4`)

---

## 1. Problem Statement & Verified Current Behavior

1. **Telemetry ingestion (`mqtt_subscriber.py`):**
   - `process_telemetry()` decodes payloads with `json.loads(..., parse_constant=_parse_json_float, parse_float=_parse_json_float)` without an `object_pairs_hook`.
   - Python's default JSON object decoding silently applies **last-key-wins** at every nesting level. A payload such as `{"device_id":"<A>","device_id":"<B>",...}` or `{"measurements":{"temperature":21.0,"temperature":99.0}}` passes validation with no warning or rejection, silently discarding earlier values.
2. **Quarantine persistence (`repositories/quarantine.py`):**
   - `save_quarantine()` also calls `json.loads(original, parse_constant=_reject_constant)` without detecting duplicate keys.
   - For ordinary JSON payloads, `save_quarantine()` passes `original` directly to `%s::jsonb`. PostgreSQL `JSONB` normalizes formatting, key order, numeric representation, and **deduplicates keys (last-key-wins)**.
   - Consequently, any rejected payload containing duplicate keys loses the earlier key/value pairs on insert into `telemetry_quarantine.original_payload` (`JSONB NOT NULL`).

---

## 2. Semantic JSONB vs. Byte Preservation

| Aspect | Semantic `JSONB` | Lossless Base64 Wrapper (`e0ca9ce`) |
|---|---|---|
| Schema compatibility | Native `telemetry_quarantine.original_payload` (`JSONB`) | Stored in the same `JSONB` column (`{"encoding":"base64","data":"..."}`) |
| Duplicate object keys | **Lost** (PostgreSQL deduplicates using last-key-wins) | **Preserved** (exact MQTT wire bytes retained) |
| Whitespace / key order / `\uXXXX` escapes | Normalized by PostgreSQL | Preserved verbatim |
| Queryability in SQL | Directly indexable/queryable (`->>`) | Requires `decode_quarantine_payload()` (decoded once) |

**Design principle:** Semantic `JSONB` is appropriate only when normalization loses no diagnostic meaning. Duplicate keys change or obscure diagnostic evidence (e.g., conflicting `event_id`, `device_id`, or measurement readings) and must be detected **before** Python `dict` construction or PostgreSQL `JSONB` normalization.

---

## 3. Detection Mechanism (Pre-Normalization)

Pass an `object_pairs_hook` to `json.loads()` in both `process_telemetry()` and `save_quarantine()`:

```python
class DuplicateJsonKeyError(ValueError):
    """Raised when a JSON object contains duplicate keys."""

def _unique_object_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj: dict[str, object] = {}
    for key, value in pairs:
        if key in obj:
            raise DuplicateJsonKeyError(f"Duplicate JSON key: {key!r}")
        obj[key] = value
    return obj
```

Key properties:
- Runs recursively on **every** JSON object (top-level and nested, including `measurements` and objects inside arrays) before a `dict` is returned.
- Evaluates decoded key strings, so escape equivalents such as `{"\u0061": 1, "a": 2}` are caught accurately.
- Runs in linear time in the number of keys without re-parsing the payload.

> **Important implementation note for `mqtt_subscriber.py`:** `DuplicateJsonKeyError` is a `ValueError` subclass. In `process_telemetry()`, catch `DuplicateJsonKeyError` **before** `except (ValueError, RecursionError):` so `rejection_reason` accurately records the duplicate key rather than reporting `"Invalid numeric value or excessive JSON nesting"`.

---

## 4. Policy Decisions Required Before Implementation

1. **Valid-path disposition (`process_telemetry`):**
   - *Option A (Recommended):* Reject payloads with duplicate JSON keys at any nesting level and route them to `telemetry_quarantine` with a clear `rejection_reason` (never persist ambiguous telemetry).
   - *Option B:* Accept last-key-wins on telemetry (not recommended; allows silent field/identifier shadowing).
2. **Quarantine byte-preservation policy (`save_quarantine`):**
   - *Option Q1 (Recommended):* When `_unique_object_pairs` raises `DuplicateJsonKeyError` inside `save_quarantine()`, set `original = None` so the complete raw bytes are stored via the existing Base64 wrapper (`decode_quarantine_payload()` recovers the exact bytes in one decode step).
   - *Option Q2:* Allow PostgreSQL `JSONB` to deduplicate keys for quarantined payloads (accepts loss of duplicate keys in quarantine).
3. **Top-level metadata column extraction (`event_id`, `device_id`) on duplicate keys:**
   - Under Option Q1, `data` is `None` when `DuplicateJsonKeyError` occurs, so `telemetry_quarantine.event_id` and `device_id` default cleanly to `NULL` (recommended: avoids attributing a row to an ambiguous/conflicting identifier) unless a secondary non-conflicting extractor is explicitly desired.

---

## 5. Planned Verification Cases (Post-Approval)

1. Top-level duplicate keys (e.g., `device_id`, `event_id`, `temperature`) are detected prior to normalization.
2. Nested duplicate keys inside `measurements` or arrays are detected prior to normalization.
3. Escaped duplicate keys (`{"\u0061": 1, "a": 2}`) are detected identically to literal duplicates.
4. On quarantine under Option Q1, `save_quarantine()` writes the Base64 wrapper with exact original bytes (never passing the duplicate-key text to `%s::jsonb`), `decode_quarantine_payload()` recovers the exact original bytes once, and QoS 1 ACK waits for commit confirmation.
5. Ordinary JSON without duplicate keys continues using the direct `JSONB` path unchanged (preserving existing `e0ca9ce` behavior).
