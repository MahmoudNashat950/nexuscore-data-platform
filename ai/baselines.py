"""Pure-Python offline forecasting baselines and evaluation metrics (AI-001..003)."""

from __future__ import annotations

import math
from collections import defaultdict
from typing import Any

from ai.dataset import APPROVAL_STATUS, SYNTHETIC_LIMITATION, DatasetSnapshot, chronological_split
from ai.features import FeatureSample, StandardScaler, build_causal_features


def mae(y_true: list[float], y_pred: list[float]) -> float:
    if not y_true or len(y_true) != len(y_pred):
        raise ValueError("y_true and y_pred must be non-empty and equal length")
    return sum(abs(a - b) for a, b in zip(y_true, y_pred, strict=True)) / len(y_true)


def rmse(y_true: list[float], y_pred: list[float]) -> float:
    if not y_true or len(y_true) != len(y_pred):
        raise ValueError("y_true and y_pred must be non-empty and equal length")
    mse = sum((a - b) ** 2 for a, b in zip(y_true, y_pred, strict=True)) / len(y_true)
    return math.sqrt(mse)


def smape(y_true: list[float], y_pred: list[float]) -> float:
    if not y_true or len(y_true) != len(y_pred):
        raise ValueError("y_true and y_pred must be non-empty and equal length")
    total = 0.0
    for a, b in zip(y_true, y_pred, strict=True):
        denom = abs(a) + abs(b)
        total += 0.0 if denom == 0.0 else (2.0 * abs(a - b) / denom)
    return 100.0 * total / len(y_true)


def forecast_skill_score(model_mae: float, reference_mae: float) -> float | None:
    if reference_mae <= 0.0:
        return None
    return 1.0 - (model_mae / reference_mae)


def _solve_linear_system(matrix: list[list[float]], rhs: list[float]) -> list[float]:
    """Solve Ax = b via Gaussian elimination with partial pivoting."""
    n = len(rhs)
    aug = [row[:] + [rhs[i]] for i, row in enumerate(matrix)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(aug[r][col]))
        if abs(aug[pivot][col]) < 1e-12:
            raise ValueError("Singular linear system")
        aug[col], aug[pivot] = aug[pivot], aug[col]
        diag = aug[col][col]
        for j in range(col, n + 1):
            aug[col][j] /= diag
        for r in range(n):
            if r != col:
                factor = aug[r][col]
                for j in range(col, n + 1):
                    aug[r][j] -= factor * aug[col][j]
    return [aug[i][n] for i in range(n)]


class RidgeRegressor:
    """Minimal L2-regularized linear regression solver (stdlib only)."""

    def __init__(self, alpha: float = 1.0) -> None:
        if alpha <= 0.0 or not math.isfinite(alpha):
            raise ValueError("alpha must be finite and positive")
        self.alpha = alpha
        self.scaler = StandardScaler()
        self.intercept: float = 0.0
        self.weights: list[float] = []

    def fit(self, samples: list[FeatureSample]) -> RidgeRegressor:
        if not samples:
            raise ValueError("Cannot fit RidgeRegressor on empty samples")
        x_raw = [s.features for s in samples]
        y = [s.target_power_w for s in samples]
        self.scaler.fit(x_raw)
        x = self.scaler.transform(x_raw)
        d = len(x[0])
        self.intercept = sum(y) / len(y)
        yc = [val - self.intercept for val in y]

        xtx = [[0.0] * d for _ in range(d)]
        xty = [0.0] * d
        for row, target in zip(x, yc, strict=True):
            for i in range(d):
                xty[i] += row[i] * target
                for j in range(d):
                    xtx[i][j] += row[i] * row[j]
        for i in range(d):
            xtx[i][i] += self.alpha
        self.weights = _solve_linear_system(xtx, xty)
        return self

    def predict(self, samples: list[FeatureSample]) -> list[float]:
        x = self.scaler.transform([s.features for s in samples])
        return [
            self.intercept + sum(w * v for w, v in zip(self.weights, row, strict=True))
            for row in x
        ]


def predict_persistence(samples: list[FeatureSample]) -> list[float]:
    return [s.current_power_w for s in samples]


def predict_seasonal_naive(
    samples: list[FeatureSample],
    history_lookup: dict[tuple[str, int], float],
    *,
    seasonal_seconds: int = 86_400,
) -> list[float]:
    preds = []
    for s in samples:
        target_epoch = int(s.target_timestamp.timestamp())
        prior = history_lookup.get((s.device_id, target_epoch - seasonal_seconds))
        preds.append(prior if prior is not None else s.current_power_w)
    return preds


def _summarize_metrics(
    y_true: list[float],
    y_pred: list[float],
    seasonal_mae: float,
) -> dict[str, float | None]:
    model_mae = mae(y_true, y_pred)
    skill = forecast_skill_score(model_mae, seasonal_mae)
    return {
        "mae_w": round(model_mae, 3),
        "rmse_w": round(rmse(y_true, y_pred), 3),
        "smape_pct": round(smape(y_true, y_pred), 3),
        "skill_vs_seasonal_naive": round(skill, 4) if skill is not None else None,
    }


def evaluate_offline_benchmark(
    snapshot: DatasetSnapshot,
    *,
    horizon_steps: int = 1,
    lags: tuple[int, ...] = (1, 2, 4),
    rolling_window: int = 4,
    purge_gap_minutes: int = 60,
    seasonal_seconds: int = 86_400,
    alpha: float = 1.0,
) -> dict[str, Any]:
    """Run leakage-safe chronological evaluation comparing Persistence, Seasonal Naive, and Ridge."""
    split = chronological_split(snapshot.rows, purge_gap_minutes=purge_gap_minutes)
    train_samples = build_causal_features(
        split.train, horizon_steps=horizon_steps, lags=lags, rolling_window=rolling_window
    )
    test_samples = build_causal_features(
        split.test, horizon_steps=horizon_steps, lags=lags, rolling_window=rolling_window
    )
    if not train_samples or not test_samples:
        raise ValueError("Insufficient samples after causal feature alignment")

    # Build seasonal lookup only from observations strictly before each test origin.
    # For simplicity and zero leakage, index train+val+prior test by exact (device_id, epoch).
    lookup: dict[tuple[str, int], float] = {}
    for row in snapshot.rows:
        lookup[(row.device_id, int(row.timestamp.timestamp()))] = row.power_w

    y_true = [s.target_power_w for s in test_samples]
    pers_preds = predict_persistence(test_samples)
    seas_preds = predict_seasonal_naive(test_samples, lookup, seasonal_seconds=seasonal_seconds)
    ridge = RidgeRegressor(alpha=alpha).fit(train_samples)
    ridge_preds = ridge.predict(test_samples)

    seas_mae = mae(y_true, seas_preds)
    per_device_counts = defaultdict(int)
    for s in test_samples:
        per_device_counts[s.device_id] += 1

    return {
        "academic_approval_status": APPROVAL_STATUS,
        "synthetic_data_limitation": SYNTHETIC_LIMITATION,
        "dataset_checksum_sha256": snapshot.metadata.checksum_sha256,
        "horizon_steps": horizon_steps,
        "train_samples": len(train_samples),
        "test_samples": len(test_samples),
        "test_devices": len(per_device_counts),
        "purge_gap_minutes": purge_gap_minutes,
        "models": {
            "persistence": _summarize_metrics(y_true, pers_preds, seas_mae),
            "seasonal_naive": _summarize_metrics(y_true, seas_preds, seas_mae),
            "ridge_lag_calendar": _summarize_metrics(y_true, ridge_preds, seas_mae),
        },
    }
