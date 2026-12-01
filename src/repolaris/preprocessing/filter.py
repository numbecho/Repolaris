from __future__ import annotations

import numpy as np
from scipy import signal

from repolaris.config import FilterConfig


def bandpass_filter(data: np.ndarray, fs: float, cfg: FilterConfig | None = None) -> np.ndarray:
    """Zero-phase Butterworth bandpass filter using numerically stable second-order sections."""
    arr = np.asarray(data, dtype=np.float64)
    n_axis = arr.shape[-1] if arr.ndim >= 1 else 0
    if n_axis < 4 or not np.isfinite(fs) or fs <= 0:
        return arr.copy()
    if cfg is None:
        cfg = FilterConfig()
    nyq = 0.5 * fs
    low = max(cfg.lowcut / nyq, 1e-4)
    high = min(cfg.highcut / nyq, 0.999)
    if not (np.isfinite(low) and np.isfinite(high)) or high <= low:
        return arr.copy()
    sos = signal.butter(cfg.filter_order, [low, high], btype="bandpass", output="sos")
    default_padlen = 3 * (2 * sos.shape[0] + 1)
    if n_axis <= default_padlen:
        padlen = max(0, n_axis - 1)
        return signal.sosfiltfilt(sos, arr, padlen=padlen)
    return signal.sosfiltfilt(sos, arr)


def notch_filter(data: np.ndarray, fs: float, freq: float = 50.0, q: float = 30.0) -> np.ndarray:
    """IIR Notch filter to eliminate 50Hz or 60Hz powerline hum."""
    arr = np.asarray(data, dtype=np.float64)
    n_axis = arr.shape[-1] if arr.ndim >= 1 else 0
    if n_axis < 4 or not np.isfinite(fs) or fs <= 0 or not np.isfinite(freq) or not np.isfinite(q) or q <= 0:
        return arr.copy()
    nyq = 0.5 * fs
    w0 = freq / nyq
    if w0 >= 1.0 or w0 <= 0.0:
        return arr.copy()
    b, a = signal.iirnotch(w0, q)
    default_padlen = 3 * max(len(a), len(b))
    if n_axis <= default_padlen:
        padlen = max(0, n_axis - 1)
        return signal.filtfilt(b, a, arr, padlen=padlen)
    return signal.filtfilt(b, a, arr)
