"""Encode tidal time on the circle and estimate a reusable height baseline."""
import numpy as np

from src.domain.numeric import number


PERIOD_MINUTES = 745


def harmonic_matrix(minute, harmonics):
    angle = (2 * np.pi / PERIOD_MINUTES) * minute
    waves = [np.ones_like(angle)]
    for order in range(1, harmonics + 1):
        waves.extend((np.sin(order * angle), np.cos(order * angle)))
    return np.column_stack(waves)


def fitting_rows(rows):
    # An interleaved, phase-ordered holdout keeps sparse phases visible in both partitions.
    ordering = sorted(range(len(rows)), key=lambda i: (rows[i]["tide_minute"], rows[i]["id"]))
    validate = np.asarray(ordering[2::5], dtype=int)
    train = np.setdiff1d(np.arange(len(rows)), validate, assume_unique=True)
    return train, validate


def evaluate(rows, params):
    minute = np.asarray([row["tide_minute"] for row in rows], dtype=float)
    height = np.asarray([row["ramp_height_cm"] for row in rows], dtype=float)
    design = harmonic_matrix(minute, params.harmonics)
    train, validate = fitting_rows(rows)
    coefficients, _, rank, _ = np.linalg.lstsq(design[train], height[train], rcond=None)
    if rank != design.shape[1]:
        raise ValueError("Insufficient independent tidal phases for the configured harmonics.")
    expected = np.sum(design * coefficients, axis=1)
    residual = np.abs(height - expected)
    records = []
    validation_ids = set(validate)
    for i, row in enumerate(rows):
        record = {
            "id": row["id"],
            "tide_minute": row["tide_minute"],
            "ramp_baseline_cm": number(expected[i]),
            "height_error_cm": number(residual[i]),
            "held_out": bool(i in validation_ids),
        }
        for order in range(1, params.harmonics + 1):
            record[f"phase_sin_{order}"] = number(design[i, 2 * order - 1])
            record[f"phase_cos_{order}"] = number(design[i, 2 * order])
        record["review"] = bool(residual[i] > 10 or not 5 <= expected[i] <= 330)
        records.append(record)
    seam_features = harmonic_matrix(np.asarray([0.0, PERIOD_MINUTES - 1]), params.harmonics)[:, 1:]
    return {
        "metrics": {"holdout_mae_cm": number(residual[validate].mean()), "review_count": sum(row["review"] for row in records)},
        "diagnostics": {
            "period_minutes": PERIOD_MINUTES,
            "harmonics": params.harmonics,
            "design_rank": int(rank),
            "coefficients": [number(value) for value in coefficients],
            "seam_feature_distance": number(np.linalg.norm(seam_features[0] - seam_features[1])),
        },
        "records": records,
    }
