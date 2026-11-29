"""Deterministic simulated observations for the documented workflow."""
import numpy as np


def observation(i, rng):
    minute = (i * 107) % 745
    angle = 2 * np.pi * minute / 745
    height = 146 + 78 * np.sin(angle) - 17 * np.cos(2 * angle) + 7 * np.sin(3 * angle)
    spray_movement = 13.0 if i % 22 == 11 else 0.0
    return {"tide_minute": minute, "ramp_height_cm": height + spray_movement + rng.normal(0.0, 1.4)}


def sample_rows():
    rng = np.random.default_rng(553)
    rows = []
    for i in range(180):
        observation_data = observation(i, rng)
        values = {key: value.item() if isinstance(value, np.generic) else value
                  for key, value in observation_data.items()}
        rows.append({"id": f"ramp-phase-{i + 1:03d}", **values})
    return rows
