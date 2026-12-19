# AI-001: AI Objective and Evaluation Plan (Design)

- **Status:** PROPOSED DESIGN — **PENDING ACADEMIC & TEAM APPROVAL (`DEC-AI-01`–`DEC-AI-08`)**
- **Roadmap item:** Order 27 (`AI-001`, design only; `AI-002–005`, `AI-008–010`, `API-008` remain `PROPOSED`/`BLOCKED`)
- **Baseline:** `feature/mqtt-subscriber` (`f049aaf`)

---

## 1. Candidate Use-Case Selection (One Initial Focus)

Consistent with `PROJECT_ROADMAP.md`, initial AI work targets **one** defensible, data-supported objective rather than multiple speculative models:

- **Recommended Primary Objective — Short-Horizon Energy-Load Forecasting:**
  - Predict room/building/meter electrical `power` (W) or interval energy delta ($\Delta\text{kWh}$) over a fixed horizon (e.g., 15-minute or 1-hour ahead) using historical `energy_meter` readings joined with room-level `occupancy_sensor`, `hvac`, `smart_lighting`, `environmental_sensor`, and calendar features.
  - **Why recommended:** `public.telemetry` and `simulator/telemetry.py` already produce continuous ground-truth `power` and cumulative `energy` readings across 15 POC meters with realistic workday/lunch/server-room dynamics, requiring zero fabricated failure labels.
- **Alternative Objective (if preferred by `DEC-AI-03`) — Contextual Telemetry Anomaly Detection:**
  - Detect out-of-schedule energy waste (e.g., high HVAC/lighting/meter power during unoccupied off-hours) or stuck/drifting sensor readings.
  - **Prerequisite if selected:** Requires documented synthetic anomaly injection (`SIM-012`) with an external ground-truth anomaly manifest so evaluation does not rely on unlabeled heuristics.
- **Explicitly Excluded Initially:** Predictive maintenance (`AI-006`) is deferred because neither the POC schema nor the simulator provides hardware failure/maintenance ground truth.

---

## 2. Dataset Specification and Leakage Controls

- **Source tables:** Read-only snapshots from `public.telemetry` joined with `public.devices` and `public.rooms` (`building_id`, `floor_id`, `room_type`, `device_type`), **excluding** `telemetry_quarantine`.
- **Reproducible dataset versioning (`AI-002`):** Export immutable, timestamp-bounded dataset snapshots with recorded query parameters, seed/simulator metadata (`SIMULATOR_SEED`), row counts, and SHA-256 checksums.
- **Feature causality (anti-leakage):**
  - All lag features (`t - Δt`), rolling statistics, and cross-sensor room context features at prediction origin `t` must use **only** observations with `timestamp <= t` (and handle missing/late readings cleanly without forward-filling from `t + k`).
  - Handle cumulative `energy` counter resets (e.g., simulator restarts reset `self.energy_kwh` to `0`) by using `power` or non-negative interval differences rather than raw cumulative totals.
  - Fit scalers, encoders, and imputation statistics exclusively on the training partition.

---

## 3. Baselines and Evaluation Metrics

### 3.1 Mandatory Simple Baselines

Any trained model (e.g., Ridge regression or gradient-boosted trees on tabular lag/calendar features) must be evaluated against simple interpretable baselines:
1. **Persistence baseline:** $\hat{y}_{t+h} = y_t$.
2. **Seasonal naive baseline:** $\hat{y}_{t+h} = y_{t+h-24\text{h}}$ (or same-slot prior workday).
3. **Linear / Ridge lag-calendar baseline** before introducing nonlinear models.

### 3.2 Metrics

- **If Energy Forecasting (recommended):**
  - **MAE** (primary, in W / kWh), **RMSE** (penalizes large peak errors), **sMAPE** (avoids zero-division spikes on near-zero idle loads), and **Forecast Skill Score** ($1 - \text{MAE}_{\text{model}} / \text{MAE}_{\text{seasonal\_naive}}$).
- **If Anomaly Detection (alternative):**
  - **PR-AUC (AUPRC)** (preferred over ROC-AUC under rare-anomaly class imbalance), **Precision / Recall / F1** at an explicit operating threshold chosen on the validation split only, **false alerts per device-day**, and **detection latency**.

### 3.3 Temporal Evaluation Protocol

- **No random shuffling or random K-fold cross-validation:** Time-series dependencies cause severe future leakage under random splits.
- Use **chronological train / validation / held-out test splits** (e.g., 60% / 20% / 20% across multi-week simulated data, or rolling-origin expanding-window backtests) with a purge gap $\ge$ maximum lag/horizon between splits.
- Final metrics must be reported on the **untouched held-out test window** alongside the baseline comparison on the exact same window.

---

## 4. Explicit Synthetic Data Limitations

- Current POC data comes from `simulator/telemetry.py`, which models a deterministic Monday–Friday `08:00–18:00 UTC` schedule, fixed lunch break (`12:00`), periodic meeting/corridor slots, and bounded uniform random noise.
- Consequently:
  1. Strong offline scores on simulated data demonstrate **reproducible data engineering, valid temporal splitting, leakage prevention, and baseline outperformance**—not real-world building thermal physics or occupant unpredictability.
  2. Weather/seasonality, tariff changes, sensor calibration drift, and hardware faults are absent unless explicitly modeled later (`SIM-012`) or supplied by real operational telemetry (`INT-006`).
  3. Academic grading rubrics are **not assumed**; all scope and deliverables remain subject to `DEC-AI-01`–`DEC-AI-08`.

---

## 5. Unresolved Academic & Team Decisions (`DEC-AI-01`–`DEC-AI-08`)

Implementation (`AI-002+`) awaits explicit confirmation of:
- `DEC-AI-01`: Whether an AI/ML model is mandatory.
- `DEC-AI-02`: Required use-case count.
- `DEC-AI-03`: Acceptance of deterministic/seeded synthetic POC data when real hardware data is unavailable.
- `DEC-AI-04`: Selected primary use case (energy forecasting vs contextual anomaly detection).
- `DEC-AI-05`: Required target metrics and baseline bar.
- `DEC-AI-06`: Whether live inference (`API-008`) is required for the graduation demo.
- `DEC-AI-07`: Approved ML libraries/technologies and deliverable format.
- `DEC-AI-08`: Deadline and team capacity constraints.
