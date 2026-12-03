"""Unit tests for `repolaris.utils.signal.generate_synthetic_ecg`."""

from __future__ import annotations

import numpy as np
import pytest

from repolaris.utils.signal import generate_synthetic_ecg


def test_generate_synthetic_ecg_validation_errors() -> None:
    with pytest.raises(ValueError, match="duration_sec"):
        generate_synthetic_ecg(duration_sec=0.0)
    with pytest.raises(ValueError, match="duration_sec"):
        generate_synthetic_ecg(duration_sec=-5.0)
    with pytest.raises(ValueError, match="fs"):
        generate_synthetic_ecg(fs=0.0)
    with pytest.raises(ValueError, match="heart_rate_bpm"):
        generate_synthetic_ecg(heart_rate_bpm=0.0)
    with pytest.raises(ValueError, match="heart_rate_bpm"):
        generate_synthetic_ecg(heart_rate_bpm=float("nan"))
    with pytest.raises(ValueError, match="noise_std"):
        generate_synthetic_ecg(noise_std=-0.01)
    with pytest.raises(ValueError, match="noise_std"):
        generate_synthetic_ecg(noise_std=float("inf"))


def test_generate_synthetic_ecg_rint_alignment_and_seed() -> None:
    t, sig, r_peaks = generate_synthetic_ecg(duration_sec=10.0, fs=500.0, heart_rate_bpm=72.0, noise_std=0.0)
    assert len(t) == len(sig) == 5000
    assert r_peaks.dtype == np.int64
    assert len(r_peaks) >= 10
    # Every reported R-peak index must align within 1 sample of the local maximum (Q/S superposition shifts peak <1 sample)
    for rp in r_peaks:
        s0 = max(0, int(rp) - 5)
        s1 = min(len(sig), int(rp) + 6)
        peak_idx = s0 + int(np.argmax(sig[s0:s1]))
        assert abs(peak_idx - int(rp)) <= 1
        assert sig[rp] > 1.15

    _, s_a, _ = generate_synthetic_ecg(duration_sec=4.0, noise_std=0.05, seed=42)
    _, s_b, _ = generate_synthetic_ecg(duration_sec=4.0, noise_std=0.05, seed=42)
    _, s_c, _ = generate_synthetic_ecg(duration_sec=4.0, noise_std=0.05, seed=99)
    assert np.array_equal(s_a, s_b)
    assert not np.array_equal(s_a, s_c)


def test_generate_synthetic_ecg_asymmetric_t_and_hr_scaled_qt() -> None:
    fs = 500.0
    _, sig_sym, r_sym = generate_synthetic_ecg(
        duration_sec=6.0, fs=fs, heart_rate_bpm=72.0, noise_std=0.0, asymmetric_t=False
    )
    _, sig_asym, r_asym = generate_synthetic_ecg(
        duration_sec=6.0, fs=fs, heart_rate_bpm=72.0, noise_std=0.0, asymmetric_t=True
    )
    assert np.array_equal(r_sym, r_asym)
    # Around the T-wave peak (rp + 0.22s = rp + 110 samples), asymmetric T has a much slower upslope than downslope
    rp = int(r_asym[2])
    t_peak_idx = rp + int(round(0.22 * fs))
    offset_samples = int(round(0.08 * fs))
    asym_skew = float(sig_asym[t_peak_idx - offset_samples] - sig_asym[t_peak_idx + offset_samples])
    sym_skew = float(sig_sym[t_peak_idx - offset_samples] - sig_sym[t_peak_idx + offset_samples])
    assert asym_skew > 0.08
    assert abs(sym_skew) < 0.01

    # Bazett HR scaling shortens R-to-T latency at 150 bpm relative to 60 bpm
    _, sig_60, r_60 = generate_synthetic_ecg(
        duration_sec=6.0, fs=fs, heart_rate_bpm=60.0, noise_std=0.0, asymmetric_t=True, scale_qt_with_hr=True
    )
    _, sig_150, r_150 = generate_synthetic_ecg(
        duration_sec=6.0, fs=fs, heart_rate_bpm=150.0, noise_std=0.0, asymmetric_t=True, scale_qt_with_hr=True
    )
    rp60 = int(r_60[2])
    rp150 = int(r_150[4])
    rt_60 = int(np.argmax(sig_60[rp60 + 40 : rp60 + 200])) + 40
    rt_150 = int(np.argmax(sig_150[rp150 + 40 : rp150 + 140])) + 40
    assert rt_150 < rt_60
