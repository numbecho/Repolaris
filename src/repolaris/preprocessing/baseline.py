from __future__ import annotations

import numpy as np
from scipy.ndimage import median_filter

def remove_baseline_wander(data: np.ndarray, fs: float) -> np.ndarray:
    """Removes baseline drift via two-stage median filtering (QRS suppression + P/T suppression)."""
    if not np.isfinite(fs) or fs <= 0:
        raise ValueError(f"Invalid sampling rate: {fs}")
    arr = np.asarray(data)
    if arr.size == 0 or arr.shape[-1] < 4:
        return arr.copy()

    # First stage: 200ms median filter suppresses QRS
    w1 = max(1, int(0.200 * fs))
    if w1 % 2 == 0:
        w1 += 1
    # Second stage: 600ms median filter suppresses P and T waves
    w2 = max(1, int(0.600 * fs))
    if w2 % 2 == 0:
        w2 += 1

    size1 = (1,) * (arr.ndim - 1) + (w1,) if arr.ndim > 1 else w1
    size2 = (1,) * (arr.ndim - 1) + (w2,) if arr.ndim > 1 else w2
    baseline = median_filter(arr, size=size1, mode="reflect")
    baseline = median_filter(baseline, size=size2, mode="reflect")
    return arr - baseline
