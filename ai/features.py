"""Causal feature engineering and train-only scaling (AI-003, anti-leakage)."""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime

from ai.dataset import EnergyRow


@dataclass(frozen=True)
class FeatureSample:
    device_id: str
    origin_timestamp: datetime
    target_timestamp: datetime
    features: tuple[float, ...]
    current_power_w: float
    target_power_w: float


FEATURE_NAMES_BASE = (
    "current_power_w",
    "rolling_mean_w",
    "rolling_std_w",
    "hour_sin",
    "hour_cos",
    "is_workday",
    "is_server_room",
)


def feature_names(lags: tuple[int, ...] = (1, 2, 4)) -> tuple[str, ...]:
    lag_names = tuple(f"lag_{k}_power_w" for k in lags)
    return lag_names + FEATURE_NAMES_BASE


def build_causal_features(
    rows: tuple[EnergyRow, ...] | list[EnergyRow],
    *,
    horizon_steps: int = 1,
    lags: tuple[int, ...] = (1, 2, 4),
    rolling_window: int = 4,
) -> list[FeatureSample]:
    """Build strictly causal per-device tabular features using only timestamps <= t."""
    if horizon_steps < 1:
        raise ValueError("horizon_steps must be >= 1")
    if not lags or any(k < 1 for k in lags):
        raise ValueError("lags must be non-empty positive integers")
    if rolling_window < 1:
        raise ValueError("rolling_window must be >= 1")

    by_device: dict[str, list[EnergyRow]] = defaultdict(list)
    for row in rows:
        by_device[row.device_id].append(row)

    max_lookback = max(max(lags), rolling_window - 1)
    samples: list[FeatureSample] = []

    for dev_id in sorted(by_device):
        series = sorted(by_device[dev_id], key=lambda r: r.timestamp.astimezone(UTC))
        for idx in range(max_lookback, len(series) - horizon_steps):
            origin = series[idx]
            target = series[idx + horizon_steps]
            ts = origin.timestamp.astimezone(UTC)

            lag_vals = tuple(series[idx - k].power_w for k in lags)
            window_vals = [series[j].power_w for j in range(idx - rolling_window + 1, idx + 1)]
            mean_w = sum(window_vals) / len(window_vals)
            var_w = sum((v - mean_w) ** 2 for v in window_vals) / len(window_vals)
            std_w = math.sqrt(var_w)

            hour_angle = 2.0 * math.pi * (ts.hour + ts.minute / 60.0) / 24.0
            is_workday = 1.0 if (ts.weekday() < 5 and 8 <= ts.hour < 18) else 0.0
            is_server = 1.0 if origin.room_type == "server_room" else 0.0

            feats = lag_vals + (
                origin.power_w,
                mean_w,
                std_w,
                math.sin(hour_angle),
                math.cos(hour_angle),
                is_workday,
                is_server,
            )
            samples.append(
                FeatureSample(
                    device_id=dev_id,
                    origin_timestamp=ts,
                    target_timestamp=target.timestamp.astimezone(UTC),
                    features=feats,
                    current_power_w=origin.power_w,
                    target_power_w=target.power_w,
                )
            )

    samples.sort(key=lambda s: (s.origin_timestamp, s.device_id))
    return samples


class StandardScaler:
    """Zero-mean unit-variance scaler fit strictly on the training partition."""

    def __init__(self) -> None:
        self.means: tuple[float, ...] = ()
        self.stds: tuple[float, ...] = ()

    def fit(self, matrix: list[tuple[float, ...]]) -> StandardScaler:
        if not matrix:
            raise ValueError("Cannot fit StandardScaler on empty matrix")
        cols = len(matrix[0])
        n = len(matrix)
        means = []
        stds = []
        for c in range(cols):
            col_vals = [row[c] for row in matrix]
            mean = sum(col_vals) / n
            var = sum((v - mean) ** 2 for v in col_vals) / n
            std = math.sqrt(var)
            means.append(mean)
            stds.append(std if std > 1e-12 else 1.0)
        self.means = tuple(means)
        self.stds = tuple(stds)
        return self

    def transform(self, matrix: list[tuple[float, ...]]) -> list[list[float]]:
        if not self.means:
            raise RuntimeError("StandardScaler must be fit before transform()")
        return [
            [(row[c] - self.means[c]) / self.stds[c] for c in range(len(self.means))]
            for row in matrix
        ]
