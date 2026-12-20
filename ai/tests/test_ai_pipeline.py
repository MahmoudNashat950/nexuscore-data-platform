import math
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from ai.baselines import (
    evaluate_offline_benchmark,
    forecast_skill_score,
    mae,
    rmse,
    smape,
)
from ai.dataset import chronological_split, generate_seeded_energy_dataset
from ai.features import StandardScaler, build_causal_features


def test_seeded_dataset_is_deterministic_and_checksum_verified():
    s1 = generate_seeded_energy_dataset(seed=42, days=2, interval_minutes=30, devices_limit=2)
    s2 = generate_seeded_energy_dataset(seed=42, days=2, interval_minutes=30, devices_limit=2)
    assert s1.metadata.checksum_sha256 == s2.metadata.checksum_sha256
    assert s1.metadata.row_count == 2 * 48 * 2
    assert s1.metadata.academic_approval_status.startswith("PENDING")
    assert all(r.energy_delta_kwh >= 0.0 for r in s1.rows)


def test_chronological_split_enforces_strict_purge_gap():
    snap = generate_seeded_energy_dataset(seed=7, days=4, interval_minutes=30, devices_limit=2)
    split = chronological_split(snap.rows, train_ratio=0.6, val_ratio=0.2, purge_gap_minutes=60)
    max_train = max(r.timestamp for r in split.train)
    min_val = min(r.timestamp for r in split.val)
    max_val = max(r.timestamp for r in split.val)
    min_test = min(r.timestamp for r in split.test)
    assert (min_val - max_train) >= timedelta(minutes=60)
    assert (min_test - max_val) >= timedelta(minutes=60)


def test_build_causal_features_has_zero_future_leakage():
    snap = generate_seeded_energy_dataset(seed=1, days=1, interval_minutes=30, devices_limit=1)
    base_samples = build_causal_features(snap.rows, horizon_steps=1, lags=(1, 2), rolling_window=3)

    # Mutate all future rows after cutoff timestamp wildly.
    cutoff = datetime(2026, 5, 4, 12, 0, 0, tzinfo=UTC)
    mutated = [
        replace(r, power_w=999_999.0) if r.timestamp > cutoff else r
        for r in snap.rows
    ]
    mutated_samples = build_causal_features(mutated, horizon_steps=1, lags=(1, 2), rolling_window=3)

    for a, b in zip(base_samples, mutated_samples, strict=True):
        if a.origin_timestamp <= cutoff:
            assert a.features == b.features


def test_standard_scaler_handles_constant_column():
    scaler = StandardScaler().fit([(5.0, 1.0), (5.0, 3.0)])
    transformed = scaler.transform([(5.0, 2.0)])
    assert transformed == [[0.0, 0.0]]


def test_metrics_and_offline_benchmark_end_to_end():
    assert mae([10.0, 20.0], [12.0, 16.0]) == 3.0
    assert rmse([0.0, 3.0], [0.0, 7.0]) == pytest.approx(math.sqrt(8.0))
    assert smape([100.0, 100.0], [100.0, 100.0]) == 0.0
    assert forecast_skill_score(5.0, 10.0) == 0.5
    assert forecast_skill_score(5.0, 0.0) is None

    snap = generate_seeded_energy_dataset(seed=42, days=5, interval_minutes=60, devices_limit=2)
    report = evaluate_offline_benchmark(
        snap, horizon_steps=1, lags=(1, 2), rolling_window=3, purge_gap_minutes=60
    )
    assert report["academic_approval_status"].startswith("PENDING")
    assert set(report["models"].keys()) == {"persistence", "seasonal_naive", "ridge_lag_calendar"}
    for metrics_map in report["models"].values():
        assert metrics_map["mae_w"] >= 0.0
        assert metrics_map["rmse_w"] >= metrics_map["mae_w"]
