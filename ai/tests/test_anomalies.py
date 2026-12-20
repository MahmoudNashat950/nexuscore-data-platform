"""Unit tests for SIM-012 synthetic anomaly manifest and causal baseline evaluation."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from ai.anomalies import (
    ANOMALY_TYPES,
    AnnotatedEnergyRow,
    CausalZScoreDetector,
    ContextualScheduleDetector,
    evaluate_anomaly_benchmark,
    false_alerts_per_device_day,
    inject_seeded_anomalies,
    mean_detection_latency_minutes,
    pr_auc,
    precision_recall_f1,
    select_threshold_on_validation,
)
from ai.dataset import (
    APPROVAL_STATUS,
    DatasetSnapshot,
    EnergyRow,
    generate_seeded_energy_dataset,
)


def test_seeded_anomaly_injection_determinism_and_manifest_alignment() -> None:
    base = generate_seeded_energy_dataset(seed=42, days=7, interval_minutes=15, devices_limit=4)
    ds_a = inject_seeded_anomalies(base, seed=99, anomaly_rate=0.05)
    ds_b = inject_seeded_anomalies(base, seed=99, anomaly_rate=0.05)
    ds_other = inject_seeded_anomalies(base, seed=100, anomaly_rate=0.05)

    assert ds_a.academic_approval_status == APPROVAL_STATUS
    assert ds_a.base_checksum_sha256 == base.metadata.checksum_sha256
    assert ds_a.injected_checksum_sha256 != base.metadata.checksum_sha256
    assert ds_a.injected_checksum_sha256 == ds_b.injected_checksum_sha256
    assert ds_a.manifest_checksum_sha256 == ds_b.manifest_checksum_sha256
    assert ds_a.manifest_checksum_sha256 != ds_other.manifest_checksum_sha256

    seen_types = {ev.anomaly_type for ev in ds_a.manifest}
    assert seen_types == set(ANOMALY_TYPES)

    rows_by_event: dict[int, list[AnnotatedEnergyRow]] = {}
    for item in ds_a.rows:
        if item.is_anomaly:
            assert item.event_index is not None
            assert item.anomaly_type in ANOMALY_TYPES
            rows_by_event.setdefault(item.event_index, []).append(item)
        else:
            assert item.event_index is None
            assert item.anomaly_type is None

    assert len(rows_by_event) == len(ds_a.manifest)
    for ev in ds_a.manifest:
        matched = rows_by_event[ev.event_index]
        assert len(matched) == ev.affected_rows
        assert all(m.row.device_id == ev.device_id for m in matched)
        assert all(m.anomaly_type == ev.anomaly_type for m in matched)
        assert matched[0].row.timestamp == ev.start_timestamp
        assert matched[-1].row.timestamp == ev.end_timestamp
        if ev.anomaly_type == "stuck_flatline_sensor" and len(matched) >= 2:
            powers = {m.row.power_w for m in matched}
            assert len(powers) == 1


def test_anomaly_injection_input_validation() -> None:
    base = generate_seeded_energy_dataset(seed=7, days=2, interval_minutes=30, devices_limit=2)
    with pytest.raises(ValueError, match="anomaly_rate"):
        inject_seeded_anomalies(base, anomaly_rate=0.0)
    with pytest.raises(ValueError, match="anomaly_rate"):
        inject_seeded_anomalies(base, anomaly_rate=0.5)
    empty = DatasetSnapshot(metadata=base.metadata, rows=())
    with pytest.raises(ValueError, match="empty"):
        inject_seeded_anomalies(empty)


def test_causal_zscore_detector_strict_causality_and_ordering() -> None:
    base = generate_seeded_energy_dataset(seed=11, days=3, interval_minutes=15, devices_limit=1)
    rows = list(base.rows)
    detector = CausalZScoreDetector(window_size=8, min_history=4)
    scores_original = detector.score_sequence(rows)

    pivot = len(rows) // 2
    mutated = list(rows)
    mutated[pivot] = replace(mutated[pivot], power_w=mutated[pivot].power_w + 5000.0)
    scores_mutated = detector.score_sequence(mutated)

    # Strict causality: mutating observation at `pivot` cannot alter any score strictly before `pivot`.
    assert scores_original[:pivot] == scores_mutated[:pivot]
    assert scores_mutated[pivot] > scores_original[pivot]

    out_of_order = [rows[1], rows[0]]
    with pytest.raises(ValueError, match="Out-of-order timestamp"):
        detector.score_sequence(out_of_order)


def test_anomaly_metrics_and_validation_threshold_selection() -> None:
    labels = [False, False, True, True, False]
    scores = [0.2, 1.5, 4.2, 3.8, 1.5]

    auc = pr_auc(labels, scores)
    assert auc == 1.0

    # Tied score handling: positive and negative tied at top score cannot yield 1.0 PR-AUC.
    tied_auc = pr_auc([True, False, False], [5.0, 5.0, 1.0])
    assert tied_auc == 0.5

    thresh = select_threshold_on_validation(scores, labels)
    assert thresh == 3.8
    preds = [s >= thresh for s in scores]
    clf = precision_recall_f1(labels, preds)
    assert clf == {"precision": 1.0, "recall": 1.0, "f1": 1.0, "tp": 2, "fp": 0, "fn": 0, "tn": 3}

    t0 = datetime(2026, 5, 4, 0, 0, tzinfo=UTC)
    sample_rows = [
        EnergyRow("dev-1", "D1", "office", t0 + timedelta(hours=i * 6), 100.0, 0.5, False)
        for i in range(5)
    ]
    fa_rate = false_alerts_per_device_day(sample_rows, labels, [False, True, True, True, False])
    assert fa_rate == 1.0  # 1 FP across exactly 24h (1.0 device-day)

    ann = [
        AnnotatedEnergyRow(sample_rows[0], False, None, None),
        AnnotatedEnergyRow(sample_rows[1], True, "abrupt_step_drift", 0),
        AnnotatedEnergyRow(sample_rows[2], True, "abrupt_step_drift", 0),
    ]
    # Detected on second step of episode (+6h = 360 minutes latency).
    latency = mean_detection_latency_minutes(ann, [False, False, True])
    assert latency == 360.0


def test_evaluate_anomaly_benchmark_chronological_pipeline() -> None:
    base = generate_seeded_energy_dataset(seed=42, days=10, interval_minutes=15, devices_limit=4)
    anomaly_ds = inject_seeded_anomalies(base, seed=42, anomaly_rate=0.04)

    ctx = ContextualScheduleDetector().fit([item.row for item in anomaly_ds.rows[:200]])
    ctx_scores = ctx.score_sequence([item.row for item in anomaly_ds.rows[:50]])
    assert len(ctx_scores) == 50

    report = evaluate_anomaly_benchmark(anomaly_ds, window_size=12, purge_gap_minutes=60)
    assert report["academic_approval_status"] == APPROVAL_STATUS
    assert report["manifest_events"] == len(anomaly_ds.manifest)
    assert int(report["test_anomalous_rows"]) > 0  # type: ignore[arg-type]

    models = report["models"]
    assert isinstance(models, dict)
    for model_name in ("causal_rolling_zscore", "contextual_schedule_mad"):
        m = models[model_name]
        assert m["pr_auc"] >= 0.70
        assert m["f1"] >= 0.65
        assert m["mean_detection_latency_minutes"] is not None
