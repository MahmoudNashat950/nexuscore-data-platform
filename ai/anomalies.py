"""Seeded synthetic anomaly injection (SIM-012) and causal offline anomaly evaluation.

Provides an external ground-truth anomaly manifest with canonical SHA-256 checksums
and leakage-safe chronological evaluation (PR-AUC, Precision/Recall/F1 at a validation-only
threshold, false alerts per device-day, and detection latency) as specified in
docs/ai-objective-and-evaluation-plan.md.

Status: OFFLINE SCAFFOLD ONLY — PENDING ACADEMIC & TEAM APPROVAL (DEC-AI-01..08).
Zero external ML dependencies and zero live inference endpoints.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from ai.dataset import (
    APPROVAL_STATUS,
    SYNTHETIC_LIMITATION,
    DatasetSnapshot,
    EnergyRow,
    chronological_split,
    compute_snapshot_checksum,
)


ANOMALY_TYPES: tuple[str, ...] = (
    "after_hours_power_spike",
    "stuck_flatline_sensor",
    "abrupt_step_drift",
)


@dataclass(frozen=True)
class AnomalyEvent:
    event_index: int
    device_id: str
    device_code: str
    anomaly_type: str
    start_timestamp: datetime
    end_timestamp: datetime
    affected_rows: int
    magnitude_w: float


@dataclass(frozen=True)
class AnnotatedEnergyRow:
    row: EnergyRow
    is_anomaly: bool
    anomaly_type: str | None = None
    event_index: int | None = None


@dataclass(frozen=True)
class AnomalyDataset:
    base_checksum_sha256: str
    injected_checksum_sha256: str
    manifest_checksum_sha256: str
    seed: int
    target_anomaly_rate: float
    actual_anomaly_rate: float
    rows: tuple[AnnotatedEnergyRow, ...]
    manifest: tuple[AnomalyEvent, ...]
    academic_approval_status: str = APPROVAL_STATUS
    synthetic_data_limitation: str = SYNTHETIC_LIMITATION


def compute_manifest_checksum(manifest: Sequence[AnomalyEvent]) -> str:
    """Compute canonical SHA-256 digest over ordered ground-truth AnomalyEvent items."""
    payload = [
        {
            "event_index": ev.event_index,
            "device_id": ev.device_id,
            "device_code": ev.device_code,
            "anomaly_type": ev.anomaly_type,
            "start_timestamp": ev.start_timestamp.astimezone(UTC).isoformat(),
            "end_timestamp": ev.end_timestamp.astimezone(UTC).isoformat(),
            "affected_rows": ev.affected_rows,
            "magnitude_w": round(ev.magnitude_w, 3),
        }
        for ev in manifest
    ]
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _is_off_hours_utc(ts: datetime) -> bool:
    utc_ts = ts.astimezone(UTC)
    return utc_ts.weekday() >= 5 or utc_ts.hour < 8 or utc_ts.hour >= 18


def inject_seeded_anomalies(
    snapshot: DatasetSnapshot,
    *,
    seed: int = 42,
    anomaly_rate: float = 0.04,
) -> AnomalyDataset:
    """ deterministically inject labeled contextual/sensor anomalies (SIM-012).

    Distributes non-overlapping multi-step anomaly episodes across chronological
    segments (early/mid/late) so train, validation, and held-out test windows all
    contain ground-truth episodes without random shuffling.
    """
    if not snapshot.rows:
        raise ValueError("Cannot inject anomalies into an empty DatasetSnapshot")
    if not (0.0 < anomaly_rate <= 0.30) or not math.isfinite(anomaly_rate):
        raise ValueError("anomaly_rate must be finite and in (0.0, 0.30]")

    rng = random.Random(seed)
    total_rows = len(snapshot.rows)
    target_anomalous_rows = max(3, round(total_rows * anomaly_rate))
    interval_hours = (snapshot.metadata.interval_minutes or 15) / 60.0

    per_device_indices: dict[str, list[int]] = defaultdict(list)
    for idx, row in enumerate(snapshot.rows):
        per_device_indices[row.device_id].append(idx)

    for indices in per_device_indices.values():
        for pos in range(1, len(indices)):
            if snapshot.rows[indices[pos]].timestamp < snapshot.rows[indices[pos - 1]].timestamp:
                raise ValueError("Snapshot rows per device must be chronologically ordered")

    device_ids = sorted(per_device_indices.keys())
    occupied: set[int] = set()
    annotations: dict[int, tuple[str, int]] = {}
    mutated_rows: list[EnergyRow] = list(snapshot.rows)
    manifest: list[AnomalyEvent] = []

    # Partition each device's timeline into 3 chronological bands (train / val / test regions)
    # so validation threshold tuning and test evaluation both receive deterministic episodes.
    bands = ((0.08, 0.55), (0.63, 0.78), (0.83, 0.98))
    anomalous_count = 0
    episode_idx = 0
    max_attempts = max(60, target_anomalous_rows * 12)
    attempts = 0

    while anomalous_count < target_anomalous_rows and attempts < max_attempts:
        band_lo, band_hi = bands[episode_idx % len(bands)]
        anomaly_type = ANOMALY_TYPES[episode_idx % len(ANOMALY_TYPES)]
        dev_id = device_ids[(episode_idx + attempts) % len(device_ids)]
        attempts += 1

        dev_positions = per_device_indices[dev_id]
        n_dev = len(dev_positions)
        if n_dev < 16:
            continue

        lo_pos = max(4, int(n_dev * band_lo))
        hi_pos = min(n_dev - 4, int(n_dev * band_hi))
        if hi_pos <= lo_pos:
            continue

        duration = min(rng.randint(2, 4), max(1, target_anomalous_rows - anomalous_count))
        candidate_starts = list(range(lo_pos, max(lo_pos + 1, hi_pos - duration + 1)))
        if anomaly_type == "after_hours_power_spike":
            off_hour_starts = [
                p
                for p in candidate_starts
                if _is_off_hours_utc(snapshot.rows[dev_positions[p]].timestamp)
            ]
            if off_hour_starts:
                candidate_starts = off_hour_starts

        rng.shuffle(candidate_starts)
        chosen_pos: int | None = None
        for start_pos in candidate_starts:
            span = dev_positions[start_pos : start_pos + duration]
            # Keep a 2-step guard buffer around each episode on the same device.
            guarded_lo = max(0, start_pos - 2)
            guarded_hi = min(n_dev, start_pos + duration + 2)
            guarded = dev_positions[guarded_lo:guarded_hi]
            if len(span) == duration and not any(g in occupied for g in guarded):
                chosen_pos = start_pos
                break

        if chosen_pos is None:
            continue

        span_indices = dev_positions[chosen_pos : chosen_pos + duration]
        anchor_row = mutated_rows[span_indices[0]]
        base_power = anchor_row.power_w

        if anomaly_type == "after_hours_power_spike":
            magnitude = round(max(650.0, base_power * 1.8 + rng.uniform(450.0, 750.0)), 3)
            for r_idx in span_indices:
                orig = mutated_rows[r_idx]
                new_power = round(orig.power_w + magnitude, 3)
                extra_kwh = round(magnitude * interval_hours / 1000.0, 6)
                mutated_rows[r_idx] = EnergyRow(
                    device_id=orig.device_id,
                    device_code=orig.device_code,
                    room_type=orig.room_type,
                    timestamp=orig.timestamp,
                    power_w=new_power,
                    energy_delta_kwh=round(max(0.0, orig.energy_delta_kwh + extra_kwh), 6),
                    counter_reset=orig.counter_reset,
                )
        elif anomaly_type == "stuck_flatline_sensor":
            stuck_offset = round(rng.uniform(420.0, 680.0), 3)
            stuck_power = round(base_power + stuck_offset, 3)
            stuck_kwh = round(max(0.0, stuck_power * interval_hours / 1000.0), 6)
            magnitude = stuck_offset
            for r_idx in span_indices:
                orig = mutated_rows[r_idx]
                mutated_rows[r_idx] = EnergyRow(
                    device_id=orig.device_id,
                    device_code=orig.device_code,
                    room_type=orig.room_type,
                    timestamp=orig.timestamp,
                    power_w=stuck_power,
                    energy_delta_kwh=stuck_kwh,
                    counter_reset=orig.counter_reset,
                )
        else:  # abrupt_step_drift
            magnitude = round(max(520.0, base_power * 1.5 + rng.uniform(380.0, 640.0)), 3)
            for step_offset, r_idx in enumerate(span_indices):
                orig = mutated_rows[r_idx]
                drift = magnitude + step_offset * 35.0
                new_power = round(orig.power_w + drift, 3)
                extra_kwh = round(drift * interval_hours / 1000.0, 6)
                mutated_rows[r_idx] = EnergyRow(
                    device_id=orig.device_id,
                    device_code=orig.device_code,
                    room_type=orig.room_type,
                    timestamp=orig.timestamp,
                    power_w=new_power,
                    energy_delta_kwh=round(max(0.0, orig.energy_delta_kwh + extra_kwh), 6),
                    counter_reset=orig.counter_reset,
                )

        for r_idx in span_indices:
            occupied.add(r_idx)
            annotations[r_idx] = (anomaly_type, episode_idx)

        manifest.append(
            AnomalyEvent(
                event_index=episode_idx,
                device_id=anchor_row.device_id,
                device_code=anchor_row.device_code,
                anomaly_type=anomaly_type,
                start_timestamp=mutated_rows[span_indices[0]].timestamp,
                end_timestamp=mutated_rows[span_indices[-1]].timestamp,
                affected_rows=len(span_indices),
                magnitude_w=magnitude,
            )
        )
        anomalous_count += len(span_indices)
        episode_idx += 1

    # Re-number manifest in strict chronological order for stable indexing.
    ordered_manifest_raw = sorted(
        manifest,
        key=lambda ev: (ev.start_timestamp.astimezone(UTC), ev.device_code, ev.event_index),
    )
    old_to_new_idx = {
        ev.event_index: new_i for new_i, ev in enumerate(ordered_manifest_raw)
    }
    ordered_manifest = tuple(
        AnomalyEvent(
            event_index=new_i,
            device_id=ev.device_id,
            device_code=ev.device_code,
            anomaly_type=ev.anomaly_type,
            start_timestamp=ev.start_timestamp,
            end_timestamp=ev.end_timestamp,
            affected_rows=ev.affected_rows,
            magnitude_w=ev.magnitude_w,
        )
        for new_i, ev in enumerate(ordered_manifest_raw)
    )

    annotated_rows = tuple(
        AnnotatedEnergyRow(
            row=row,
            is_anomaly=(idx in annotations),
            anomaly_type=annotations[idx][0] if idx in annotations else None,
            event_index=old_to_new_idx[annotations[idx][1]] if idx in annotations else None,
        )
        for idx, row in enumerate(mutated_rows)
    )
    injected_checksum = compute_snapshot_checksum(mutated_rows)
    manifest_checksum = compute_manifest_checksum(ordered_manifest)

    return AnomalyDataset(
        base_checksum_sha256=snapshot.metadata.checksum_sha256,
        injected_checksum_sha256=injected_checksum,
        manifest_checksum_sha256=manifest_checksum,
        seed=seed,
        target_anomaly_rate=anomaly_rate,
        actual_anomaly_rate=round(anomalous_count / total_rows, 6),
        rows=annotated_rows,
        manifest=ordered_manifest,
    )


class CausalZScoreDetector:
    """Strictly causal per-device rolling z-score and stuck-flatline detector.

    Scores each observation at timestamp t using ONLY observations strictly prior
    to t (plus exact zero-variance repetition across t-1, t). Updating future rows
    at t' > t never alters scores at <= t.
    """

    def __init__(
        self,
        *,
        window_size: int = 12,
        min_history: int = 4,
        std_floor_w: float = 20.0,
        winsorize_z: float = 3.5,
    ) -> None:
        if window_size < 3:
            raise ValueError("window_size must be >= 3")
        if min_history < 2 or min_history > window_size:
            raise ValueError("min_history must be between 2 and window_size")
        if std_floor_w <= 0.0 or not math.isfinite(std_floor_w):
            raise ValueError("std_floor_w must be finite and positive")
        self.window_size = window_size
        self.min_history = min_history
        self.std_floor_w = std_floor_w
        self.winsorize_z = winsorize_z

    def score_sequence(self, rows: Sequence[EnergyRow]) -> list[float]:
        filtered_history: dict[str, list[float]] = defaultdict(list)
        raw_recent: dict[str, list[float]] = defaultdict(list)
        last_ts: dict[str, datetime] = {}
        scores: list[float] = []

        for row in rows:
            ts = row.timestamp.astimezone(UTC)
            prev_ts = last_ts.get(row.device_id)
            if prev_ts is not None and ts < prev_ts:
                raise ValueError(
                    f"Out-of-order timestamp for device {row.device_id}: causal scoring requires monotonic order"
                )
            last_ts[row.device_id] = ts

            hist = filtered_history[row.device_id]
            recent = raw_recent[row.device_id]
            if len(hist) < self.min_history:
                score = 0.0
                update_val = row.power_w
            else:
                window = hist[-self.window_size :]
                mean = sum(window) / len(window)
                variance = sum((x - mean) ** 2 for x in window) / max(1, len(window) - 1)
                denom = max(math.sqrt(variance), self.std_floor_w)
                z_level = abs(row.power_w - mean) / denom

                flatline_bonus = 0.0
                if len(recent) >= 1 and abs(row.power_w - recent[-1]) < 1e-6:
                    if abs(row.power_w - mean) > self.std_floor_w:
                        flatline_bonus = 1.5 if len(recent) < 2 or abs(row.power_w - recent[-2]) >= 1e-6 else 2.5

                score = round(z_level + flatline_bonus, 6)
                # Causal Winsorized state update prevents multi-step spikes from masking step 2..k.
                max_step = self.winsorize_z * denom
                if row.power_w > mean + max_step:
                    update_val = mean + max_step * 0.25
                elif row.power_w < mean - max_step:
                    update_val = mean - max_step * 0.25
                else:
                    update_val = row.power_w

            scores.append(score)
            hist.append(update_val)
            recent.append(row.power_w)
            if len(recent) > 4:
                del recent[0]

        return scores


class ContextualScheduleDetector:
    """Unsupervised contextual schedule baseline fitted exclusively on the train split.

    Learns per-(device_id, is_off_hours) robust median/MAD scale on training rows
    without inspecting anomaly labels, then scores arbitrary sequences causally.
    """

    def __init__(self, *, scale_floor_w: float = 20.0) -> None:
        if scale_floor_w <= 0.0 or not math.isfinite(scale_floor_w):
            raise ValueError("scale_floor_w must be finite and positive")
        self.scale_floor_w = scale_floor_w
        self._stats: dict[tuple[str, bool], tuple[float, float]] = {}
        self._global_fallback: tuple[float, float] = (0.0, scale_floor_w)

    @staticmethod
    def _median(values: list[float]) -> float:
        ordered = sorted(values)
        n = len(ordered)
        mid = n // 2
        if n % 2 == 1:
            return ordered[mid]
        return 0.5 * (ordered[mid - 1] + ordered[mid])

    def fit(self, train_rows: Sequence[EnergyRow]) -> ContextualScheduleDetector:
        if not train_rows:
            raise ValueError("Cannot fit ContextualScheduleDetector on empty train_rows")
        buckets: dict[tuple[str, bool], list[float]] = defaultdict(list)
        all_vals: list[float] = []
        for row in train_rows:
            key = (row.device_id, _is_off_hours_utc(row.timestamp))
            buckets[key].append(row.power_w)
            all_vals.append(row.power_w)

        g_med = self._median(all_vals)
        g_mad = self._median([abs(v - g_med) for v in all_vals]) * 1.4826
        self._global_fallback = (g_med, max(g_mad, self.scale_floor_w))

        self._stats.clear()
        for key, vals in buckets.items():
            med = self._median(vals)
            mad = self._median([abs(v - med) for v in vals]) * 1.4826
            self._stats[key] = (med, max(mad, self.scale_floor_w))
        return self

    def score_sequence(self, rows: Sequence[EnergyRow]) -> list[float]:
        scores: list[float] = []
        recent_by_dev: dict[str, float] = {}
        for row in rows:
            key = (row.device_id, _is_off_hours_utc(row.timestamp))
            med, scale = self._stats.get(key, self._global_fallback)
            z = abs(row.power_w - med) / scale
            prev_val = recent_by_dev.get(row.device_id)
            flatline_bonus = (
                1.5
                if prev_val is not None
                and abs(row.power_w - prev_val) < 1e-6
                and abs(row.power_w - med) > self.scale_floor_w
                else 0.0
            )
            recent_by_dev[row.device_id] = row.power_w
            scores.append(round(z + flatline_bonus, 6))
        return scores


def precision_recall_f1(
    labels: Sequence[bool],
    predictions: Sequence[bool],
) -> dict[str, float | int]:
    """Compute binary anomaly classification confusion counts, precision, recall, and F1."""
    if not labels or len(labels) != len(predictions):
        raise ValueError("labels and predictions must be non-empty and equal length")

    tp = fp = fn = tn = 0
    for truth, pred in zip(labels, predictions, strict=True):
        if truth and pred:
            tp += 1
        elif not truth and pred:
            fp += 1
        elif truth and not pred:
            fn += 1
        else:
            tn += 1

    precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
    recall = tp / (tp + fn) if (tp + fn) > 0 else 0.0
    f1 = (
        (2.0 * precision * recall / (precision + recall))
        if (precision + recall) > 0.0
        else 0.0
    )
    return {
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "f1": round(f1, 4),
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
    }


def pr_auc(labels: Sequence[bool], scores: Sequence[float]) -> float:
    """Compute tie-safe Area Under the Precision-Recall Curve (Average Precision)."""
    if not labels or len(labels) != len(scores):
        raise ValueError("labels and scores must be non-empty and equal length")
    total_positives = sum(1 for lbl in labels if lbl)
    if total_positives == 0:
        return 0.0

    grouped: dict[float, list[bool]] = defaultdict(list)
    for lbl, sc in zip(labels, scores, strict=True):
        grouped[float(sc)].append(bool(lbl))

    tp = 0
    fp = 0
    prev_recall = 0.0
    area = 0.0
    for score_val in sorted(grouped.keys(), reverse=True):
        batch = grouped[score_val]
        tp += sum(1 for lbl in batch if lbl)
        fp += sum(1 for lbl in batch if not lbl)
        recall = tp / total_positives
        precision = tp / (tp + fp)
        area += (recall - prev_recall) * precision
        prev_recall = recall

    return round(area, 4)


def select_threshold_on_validation(
    val_scores: Sequence[float],
    val_labels: Sequence[bool],
    *,
    default_threshold: float = 3.0,
) -> float:
    """Choose the F1-maximizing score threshold exclusively on the validation split."""
    if not val_scores or len(val_scores) != len(val_labels):
        raise ValueError("val_scores and val_labels must be non-empty and equal length")
    if not any(val_labels):
        return default_threshold

    candidates = sorted({float(s) for s in val_scores if s > 0.0})
    if not candidates:
        return default_threshold

    best_threshold = default_threshold
    best_key = (-1.0, -1.0, -1.0)
    for thresh in candidates:
        preds = [s >= thresh for s in val_scores]
        metrics = precision_recall_f1(val_labels, preds)
        key = (float(metrics["f1"]), float(metrics["precision"]), thresh)
        if key > best_key:
            best_key = key
            best_threshold = thresh

    return round(best_threshold, 6)


def false_alerts_per_device_day(
    rows: Sequence[EnergyRow],
    labels: Sequence[bool],
    predictions: Sequence[bool],
) -> float:
    """Compute false-positive alert rate normalized per monitored device-day."""
    if not rows or len(rows) != len(labels) or len(rows) != len(predictions):
        raise ValueError("rows, labels, and predictions must be non-empty and equal length")

    per_dev_bounds: dict[str, list[datetime]] = {}
    for row in rows:
        ts = row.timestamp.astimezone(UTC)
        bounds = per_dev_bounds.get(row.device_id)
        if bounds is None:
            per_dev_bounds[row.device_id] = [ts, ts]
        else:
            if ts < bounds[0]:
                bounds[0] = ts
            if ts > bounds[1]:
                bounds[1] = ts

    device_days = sum(
        max((b[1] - b[0]).total_seconds() / 86_400.0, 1.0 / 96.0)
        for b in per_dev_bounds.values()
    )
    false_positives = sum(
        1 for truth, pred in zip(labels, predictions, strict=True) if (not truth and pred)
    )
    return round(false_positives / device_days, 4)


def mean_detection_latency_minutes(
    annotated_rows: Sequence[AnnotatedEnergyRow],
    predictions: Sequence[bool],
) -> float | None:
    """Compute mean time-to-first-alert (minutes) across detected ground-truth episodes."""
    if not annotated_rows or len(annotated_rows) != len(predictions):
        raise ValueError("annotated_rows and predictions must be non-empty and equal length")

    event_starts: dict[int, datetime] = {}
    first_detections: dict[int, datetime] = {}
    for item, pred in zip(annotated_rows, predictions, strict=True):
        if not item.is_anomaly or item.event_index is None:
            continue
        ts = item.row.timestamp.astimezone(UTC)
        ev_id = item.event_index
        if ev_id not in event_starts or ts < event_starts[ev_id]:
            event_starts[ev_id] = ts
        if pred and (ev_id not in first_detections or ts < first_detections[ev_id]):
            first_detections[ev_id] = ts

    if not first_detections:
        return None

    latencies = [
        (first_detections[ev_id] - event_starts[ev_id]).total_seconds() / 60.0
        for ev_id in sorted(first_detections.keys())
    ]
    return round(sum(latencies) / len(latencies), 3)


def evaluate_anomaly_benchmark(
    anomaly_dataset: AnomalyDataset,
    *,
    window_size: int = 12,
    purge_gap_minutes: int = 60,
) -> dict[str, object]:
    """Evaluate causal rolling z-score and train-fitted contextual baselines chronologically.

    Thresholds are selected strictly on the validation partition and evaluated once on
    the untouched held-out test partition.
    """
    base_rows = tuple(item.row for item in anomaly_dataset.rows)
    split = chronological_split(base_rows, purge_gap_minutes=purge_gap_minutes)

    train_keys = {(r.device_id, r.timestamp.astimezone(UTC)) for r in split.train}
    val_keys = {(r.device_id, r.timestamp.astimezone(UTC)) for r in split.val}
    test_keys = {(r.device_id, r.timestamp.astimezone(UTC)) for r in split.test}

    train_ann = [
        item
        for item in anomaly_dataset.rows
        if (item.row.device_id, item.row.timestamp.astimezone(UTC)) in train_keys
    ]
    val_ann = [
        item
        for item in anomaly_dataset.rows
        if (item.row.device_id, item.row.timestamp.astimezone(UTC)) in val_keys
    ]
    test_ann = [
        item
        for item in anomaly_dataset.rows
        if (item.row.device_id, item.row.timestamp.astimezone(UTC)) in test_keys
    ]

    val_rows = [item.row for item in val_ann]
    val_labels = [item.is_anomaly for item in val_ann]
    test_rows = [item.row for item in test_ann]
    test_labels = [item.is_anomaly for item in test_ann]

    rolling_detector = CausalZScoreDetector(window_size=window_size)
    contextual_detector = ContextualScheduleDetector().fit([item.row for item in train_ann])

    models_report: dict[str, object] = {}
    for name, detector in (
        ("causal_rolling_zscore", rolling_detector),
        ("contextual_schedule_mad", contextual_detector),
    ):
        val_scores = detector.score_sequence(val_rows)
        threshold = select_threshold_on_validation(val_scores, val_labels)
        test_scores = detector.score_sequence(test_rows)
        test_preds = [s >= threshold for s in test_scores]
        clf = precision_recall_f1(test_labels, test_preds)
        models_report[name] = {
            "validation_threshold": threshold,
            "pr_auc": pr_auc(test_labels, test_scores),
            "precision": clf["precision"],
            "recall": clf["recall"],
            "f1": clf["f1"],
            "false_alerts_per_device_day": false_alerts_per_device_day(
                test_rows, test_labels, test_preds
            ),
            "mean_detection_latency_minutes": mean_detection_latency_minutes(
                test_ann, test_preds
            ),
        }

    return {
        "academic_approval_status": APPROVAL_STATUS,
        "synthetic_data_limitation": SYNTHETIC_LIMITATION,
        "base_checksum_sha256": anomaly_dataset.base_checksum_sha256,
        "injected_checksum_sha256": anomaly_dataset.injected_checksum_sha256,
        "manifest_checksum_sha256": anomaly_dataset.manifest_checksum_sha256,
        "manifest_events": len(anomaly_dataset.manifest),
        "train_rows": len(train_ann),
        "val_rows": len(val_ann),
        "test_rows": len(test_ann),
        "test_anomalous_rows": sum(1 for lbl in test_labels if lbl),
        "purge_gap_minutes": purge_gap_minutes,
        "models": models_report,
    }
