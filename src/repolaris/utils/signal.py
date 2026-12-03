"""Synthetic ECG waveform generation utilities."""

from __future__ import annotations

import math

import numpy as np


def _require_positive_finite(val: float, name: str) -> float:
    f = float(val)
    if not math.isfinite(f) or f <= 0.0:
        raise ValueError(f"{name} must be a finite positive number, got {val!r}.")
    return f


def generate_synthetic_ecg(
    duration_sec: float = 10.0,
    fs: float = 500.0,
    heart_rate_bpm: float = 72.0,
    noise_std: float = 0.02,
    *,
    seed: int | None = 42,
    asymmetric_t: bool = False,
    scale_qt_with_hr: bool = False,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Generates a synthetic ECG lead using localized Gaussian P-QRS-T wave components.

    Parameters
    ----------
    duration_sec:
        Total recording duration in seconds (must be finite and > 0).
    fs:
        Sampling frequency in Hz (must be finite and > 0).
    heart_rate_bpm:
        Heart rate in beats per minute (must be finite and > 0).
    noise_std:
        Additive white Gaussian noise standard deviation in mV (must be finite and >= 0).
    seed:
        Random seed for additive noise reproducibility (default ``42``; pass ``None`` for random).
    asymmetric_t:
        When ``True``, renders a physiological asymmetric bi-Gaussian T-wave (slower upslope,
        steeper downslope). Defaults to ``False`` for backward-compatible symmetric Gaussians.
    scale_qt_with_hr:
        When ``True``, scales T-wave latency and width with ``sqrt(RR / RR_ref)`` (Bazett scaling
        referenced to 72 bpm) to prevent T-P overlap at high heart rates. Defaults to ``False``.

    Returns
    -------
    tuple[np.ndarray, np.ndarray, np.ndarray]
        ``(t, signal, r_peak_indices)`` where ``r_peak_indices`` is an ``int64`` array aligned
        via nearest-sample rounding.
    """
    dur = _require_positive_finite(duration_sec, "duration_sec")
    fs_val = _require_positive_finite(fs, "fs")
    hr = _require_positive_finite(heart_rate_bpm, "heart_rate_bpm")
    n_std = float(noise_std)
    if not math.isfinite(n_std) or n_std < 0.0:
        raise ValueError(f"noise_std must be a finite non-negative number, got {noise_std!r}.")

    total_samples = int(dur * fs_val)
    if total_samples <= 0:
        raise ValueError(
            f"duration_sec * fs must produce at least 1 sample, got {total_samples}."
        )

    t = np.linspace(0.0, dur, total_samples, endpoint=False)
    signal = np.zeros(total_samples, dtype=np.float64)

    rr_interval_sec = 60.0 / hr
    beat_times = np.arange(0.5 * rr_interval_sec, dur - 0.2, rr_interval_sec)
    if len(beat_times) > 0:
        r_peak_indices = np.clip(
            np.rint(beat_times * fs_val).astype(np.int64),
            0,
            total_samples - 1,
        )
    else:
        r_peak_indices = np.empty(0, dtype=np.int64)

    # Bazett-style HR scaling referenced to 72 bpm (RR_ref = 0.8333 s)
    qt_scale = 1.0
    if scale_qt_with_hr:
        rr_ref = 60.0 / 72.0
        qt_scale = float(np.clip(math.sqrt(rr_interval_sec / rr_ref), 0.55, 1.35))

    t_offset = 0.22 * qt_scale
    t_width = 0.070 * qt_scale
    p_offset = -0.16 * min(1.0, qt_scale)

    # Symmetric Gaussian components: (amplitude_mv, time_offset_sec, width_sec)
    pqrs_waves = [
        (0.15, p_offset, 0.035),  # P-wave
        (-0.15, -0.04, 0.015),    # Q-wave
        (1.20, 0.00, 0.025),      # R-peak
        (-0.25, 0.04, 0.020),     # S-wave
    ]
    t_amp = 0.30
    t_width_left = 1.25 * t_width
    t_width_right = 0.70 * t_width

    # Evaluate each beat within a local window (+/- 0.65s scaled) for O(N_samples) complexity
    half_win = int(round(0.65 * max(1.0, qt_scale) * fs_val))
    for bt in beat_times:
        center = int(round(bt * fs_val))
        s0 = max(0, center - half_win)
        s1 = min(total_samples, center + half_win)
        t_local = t[s0:s1]
        for amp, offset, width in pqrs_waves:
            mu = bt + offset
            signal[s0:s1] += amp * np.exp(-0.5 * ((t_local - mu) / width) ** 2)

        mu_t = bt + t_offset
        dt_t = t_local - mu_t
        if asymmetric_t:
            w_t = np.where(dt_t < 0.0, t_width_left, t_width_right)
            signal[s0:s1] += t_amp * np.exp(-0.5 * (dt_t / w_t) ** 2)
        else:
            signal[s0:s1] += t_amp * np.exp(-0.5 * (dt_t / t_width) ** 2)

    if n_std > 0.0:
        rng = np.random.default_rng(seed)
        signal += rng.normal(0.0, n_std, total_samples)

    return t, signal, r_peak_indices
