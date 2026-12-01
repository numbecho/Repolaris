"""Regression tests for end-to-end pipeline hardening (Stages 1-7)."""

from __future__ import annotations

import numpy as np
import pytest

from repolaris.config import FilterConfig
from repolaris.detection import dispersion as dispersion_mod
from repolaris.detection.af_detector import detect_atrial_fibrillation
from repolaris.detection.dispersion import calculate_qt_dispersion
from repolaris.detection.events import detect_clinical_events
from repolaris.detection.hysteresis import (
    compute_effective_rr_exponential,
    compute_effective_rr_linear,
    optimize_hysteresis_parameter,
)
from repolaris.detection.pipeline import BEAT_DTYPE, BeatArrayProxy, analyze_ecg
from repolaris.detection.q_onset import detect_j_point, detect_q_onset
from repolaris.detection.sqi import evaluate_lead_quality, rank_leads_two_stage
from repolaris.detection.t_end import detect_t_end
from repolaris.io import read_ishne_ann, read_wfdb_annotations, reconstruct_derived_leads
from repolaris.preprocessing.filter import bandpass_filter, notch_filter


def test_io_public_reexports() -> None:
    assert callable(read_ishne_ann)
    assert callable(read_wfdb_annotations)
    assert callable(reconstruct_derived_leads)


def test_filter_short_2d_invalid_fs_and_high_fs_sos_stability() -> None:
    short = np.linspace(-1.0, 1.0, 12, dtype=np.float64)
    bp_short = bandpass_filter(short, fs=250.0)
    nt_short = notch_filter(short, fs=250.0, freq=50.0)
    assert bp_short.shape == short.shape and np.all(np.isfinite(bp_short))
    assert nt_short.shape == short.shape and np.all(np.isfinite(nt_short))

    # 2D short array (2, 10) must use axis=-1 length, not arr.size
    arr_2d = np.vstack([short[:10], short[:10] * 0.5])
    bp_2d = bandpass_filter(arr_2d, fs=250.0)
    nt_2d = notch_filter(arr_2d, fs=250.0, freq=50.0)
    assert bp_2d.shape == arr_2d.shape and np.all(np.isfinite(bp_2d))
    assert nt_2d.shape == arr_2d.shape and np.all(np.isfinite(nt_2d))

    # Boundary guards: len < 4, fs <= 0, fs=NaN, high <= low, notch w0 >= 1.0
    tiny = np.array([1.0, 2.0, 3.0])
    np.testing.assert_array_equal(bandpass_filter(tiny, fs=250.0), tiny)
    np.testing.assert_array_equal(bandpass_filter(short, fs=0.0), short)
    np.testing.assert_array_equal(bandpass_filter(short, fs=float("nan")), short)
    np.testing.assert_array_equal(notch_filter(short, fs=float("nan")), short)
    np.testing.assert_array_equal(notch_filter(short, fs=80.0, freq=50.0), short)
    np.testing.assert_array_equal(notch_filter(short, fs=250.0, freq=float("nan")), short)
    np.testing.assert_array_equal(notch_filter(short, fs=250.0, q=0.0), short)
    np.testing.assert_array_equal(notch_filter(short, fs=250.0, q=float("nan")), short)
    np.testing.assert_array_equal(
        bandpass_filter(short, fs=250.0, cfg=FilterConfig(lowcut=40.0, highcut=10.0)),
        short,
    )

    # High-rate 2000 Hz signal must remain finite with SOS Butterworth
    t = np.arange(4000, dtype=np.float64) / 2000.0
    sig = np.sin(2.0 * np.pi * 10.0 * t)
    bp_hi = bandpass_filter(sig, fs=2000.0)
    assert bp_hi.shape == sig.shape and np.all(np.isfinite(bp_hi))


def test_sqi_nan_fail_closed_and_non_flatline_fallback() -> None:
    nan_sig = np.ones(500, dtype=np.float64)
    nan_sig[10] = np.nan
    res = evaluate_lead_quality(nan_sig, fs=250.0)
    assert res["passed_absolute_gate"] is False
    assert res["verdict"] == "POOR"
    assert "non_finite" in res["failed_criteria"]

    rng = np.random.default_rng(42)
    flat = np.zeros(1000, dtype=np.float64)
    noisy = 5.0 * rng.normal(size=1000)
    ranked = rank_leads_two_stage({"Dead": flat, "Noisy": noisy}, fs=250.0)
    assert ranked["quorum_passed"] is False
    assert ranked["fallback_lead"] == "Noisy"


def test_delineation_boundary_clamping() -> None:
    sig = np.zeros(100, dtype=np.float64)
    for rp in (-30, 0, 95, 150):
        t_pk, t_end = detect_t_end(sig, r_peak=rp, fs=250.0)
        assert 0 <= t_pk < len(sig)
        assert 0 <= t_end < len(sig)
        j_idx = detect_j_point(sig, r_peak=rp, fs=250.0)
        assert 0 <= j_idx < len(sig)
        q_idx = detect_q_onset(sig, r_peak=rp, fs=250.0)
        assert 0 <= q_idx < len(sig)

    assert detect_q_onset(np.array([], dtype=np.float64), r_peak=10, fs=250.0) == 0
    assert detect_t_end(np.array([], dtype=np.float64), r_peak=10, fs=250.0) == (0, 0)
    assert detect_t_end(sig, r_peak=-30, fs=250.0) == detect_t_end(sig, r_peak=0, fs=250.0)


def test_hysteresis_lfilter_and_nonfinite_rr_guards() -> None:
    rng = np.random.default_rng(123)
    rr = np.clip(0.75 + 0.15 * rng.normal(size=200), 0.4, 1.4)
    lam = 0.04
    alpha = 1.0 - float(np.exp(-lam))

    vec = compute_effective_rr_exponential(rr, lambda_param=lam)
    ref = np.empty_like(rr)
    ref[0] = rr[0]
    for i in range(1, len(rr)):
        ref[i] = (1.0 - alpha) * ref[i - 1] + alpha * rr[i]
    np.testing.assert_allclose(vec, ref, rtol=1e-10, atol=1e-10)

    # Single-element, rr[0] <= 0.2, scalar fallback, and NaN/+Inf poisoning guards
    assert compute_effective_rr_exponential([0.85]).shape == (1,)
    rr_bad = np.array([np.nan, 0.8, np.inf, 0.1, 0.9], dtype=np.float64)
    ew_bad = compute_effective_rr_exponential(rr_bad, lambda_param=lam)
    lw_bad = compute_effective_rr_linear(rr_bad, memory_beats=4)
    assert np.all(np.isfinite(ew_bad))
    assert np.all(np.isfinite(lw_bad))
    assert ew_bad[0] == pytest.approx(0.8)

    # optimize_hysteresis_parameter with ms-scaled inputs containing NaN/Inf must still convert ms->s
    rr_ms = np.array([800.0, np.nan, 750.0, np.inf, 720.0, 760.0, 810.0, 840.0], dtype=np.float64)
    qt_ms = np.array([390.0, 385.0, 380.0, 378.0, 375.0, 382.0, 392.0, 398.0], dtype=np.float64)
    opt = optimize_hysteresis_parameter(qt_ms, rr_ms)
    assert np.isfinite(opt["optimal_lambda"]) and np.isfinite(opt["hysteresis_residual_rmse_ms"])
    assert float(np.max(opt["effective_rr_sec"])) < 5.0


def test_af_detector_strided_long_recording_detects_episode() -> None:
    rng = np.random.default_rng(99)
    rr_all = np.concatenate([np.full(200, 0.80), rng.uniform(0.45, 1.15, size=300), np.full(200, 0.80)])
    r_peaks = np.cumsum(np.round(rr_all * 250.0).astype(np.int64))

    rep = detect_atrial_fibrillation(r_peaks, fs=250.0)
    assert rep.num_episodes >= 1
    assert rep.af_burden_pct > 25.0


def test_dispersion_precomputed_r_peaks_bypass_and_bounds_filtering(monkeypatch: pytest.MonkeyPatch) -> None:
    fs = 250.0
    t = np.arange(int(fs * 6.0), dtype=np.float64) / fs
    r_peaks = np.arange(int(0.8 * fs), len(t) - int(0.8 * fs), int(0.8 * fs), dtype=int)
    base = np.zeros_like(t)
    for rp in r_peaks:
        base += 1.2 * np.exp(-0.5 * ((t - rp / fs) / 0.012) ** 2)
        base += 0.35 * np.exp(-0.5 * ((t - (rp / fs + 0.24)) / 0.035) ** 2)
    leads = {"I": base, "II": base * 1.1, "V2": base * 0.9}

    def _forbid_detect(*args: object, **kwargs: object) -> np.ndarray:
        raise AssertionError("detect_r_peaks should not be called when r_peaks is provided")

    monkeypatch.setattr(dispersion_mod, "detect_r_peaks", _forbid_detect)
    noisy_rp = np.array([-50, *r_peaks.tolist(), len(t) + 500, np.nan], dtype=np.float64)
    disp = calculate_qt_dispersion(leads, fs=fs, r_peaks=noisy_rp)
    assert disp is not None
    assert disp["quorum_met"] is True
    assert len(disp["qt_dispersion_ms"]) == len(r_peaks)

    # All out-of-bounds caller r_peaks -> None
    assert calculate_qt_dispersion(leads, fs=fs, r_peaks=np.array([-10, len(t) + 10])) is None


def test_events_fridericia_and_timeline_cap_proxy_and_dict_parity() -> None:
    fs = 250.0
    n = 40
    # 120 BPM (RR=0.5s, QT=0.36s -> Bazett 509ms >= 500ms vs Fridericia 454ms < 480ms)
    arr = np.zeros(n, dtype=BEAT_DTYPE)
    arr["r_peak_sample"] = np.arange(1, n + 1, dtype=np.int64) * 125
    arr["rr_sec"] = 0.5
    arr["qt_sec"] = 0.36
    arr["beat_class_code"] = 1
    proxy = BeatArrayProxy(arr, fs=fs)

    dict_beats = [
        {
            "time_sec": float((i + 1) * 0.5),
            "rr_sec": 0.5,
            "qt_sec": 0.36,
            "hr_bpm": 120.0,
            "beat_class": "N",
            "qtc": {"bazett_ms": 509.12, "fridericia_ms": 453.57},
        }
        for i in range(n)
    ]

    for seq in (proxy, dict_beats):
        ev_baz = detect_clinical_events(seq, fs=fs, max_events=10, qtc_formula="bazett")
        ev_fri = detect_clinical_events(seq, fs=fs, max_events=10, qtc_formula="fridericia")
        baz_crit = [e for e in ev_baz if e.event_type == "CRITICAL_QTC"]
        fri_crit = [e for e in ev_fri if e.event_type == "CRITICAL_QTC"]
        assert len(baz_crit) > 0
        assert len(fri_crit) == 0
        assert max(e.beat_index for e in baz_crit) == n - 1

    # Dict-path qt_sec/rr_sec fallback (without precomputed qtc map)
    dict_no_qtc = [
        {"time_sec": float((i + 1) * 0.5), "rr_sec": 0.5, "qt_sec": 0.36, "hr_bpm": 120.0, "beat_class": "N"}
        for i in range(n)
    ]
    assert any(e.event_type == "CRITICAL_QTC" for e in detect_clinical_events(dict_no_qtc, fs=fs, qtc_formula="bazett"))
    assert not any(
        e.event_type == "CRITICAL_QTC" for e in detect_clinical_events(dict_no_qtc, fs=fs, qtc_formula="fridericia")
    )

    # Exact proxy vs dict tier parity under max_events=1 (MAX_HR first) and tight mixed-WARNING caps
    arr_mix = np.zeros(4, dtype=BEAT_DTYPE)
    arr_mix["r_peak_sample"] = np.array([250, 500, 750, 1000], dtype=np.int64)
    arr_mix["rr_sec"] = np.array([1.5, 0.45, 0.8, 0.8], dtype=np.float64)  # MIN_HR at t=1s, MAX_HR at t=2s
    arr_mix["qt_sec"] = np.array([0.40, 0.30, 0.44, 0.44], dtype=np.float64)  # BORDERLINE_QTC on beats 2,3
    arr_mix["beat_class_code"] = 1
    proxy_mix = BeatArrayProxy(arr_mix, fs=fs)
    dict_mix = [
        {
            "time_sec": float(arr_mix["r_peak_sample"][i] / fs),
            "rr_sec": float(arr_mix["rr_sec"][i]),
            "qt_sec": float(arr_mix["qt_sec"][i]),
            "hr_bpm": float(60.0 / arr_mix["rr_sec"][i]),
            "beat_class": "N",
        }
        for i in range(4)
    ]
    for cap in (1, 3, 4):
        p_types = [(e.event_type, e.beat_index) for e in detect_clinical_events(proxy_mix, fs=fs, max_events=cap)]
        d_types = [(e.event_type, e.beat_index) for e in detect_clinical_events(dict_mix, fs=fs, max_events=cap)]
        assert p_types == d_types
    assert detect_clinical_events(proxy_mix, fs=fs, max_events=1)[0].event_type == "MAX_HR"


def test_multilead_consensus_pipeline_runs_with_6_leads() -> None:
    fs = 250.0
    t = np.arange(int(fs * 6.0), dtype=np.float64) / fs
    r_peaks = np.arange(int(0.8 * fs), len(t) - int(0.8 * fs), int(0.8 * fs), dtype=int)
    clean = np.zeros_like(t)
    for rp in r_peaks:
        clean += 1.2 * np.exp(-0.5 * ((t - rp / fs) / 0.012) ** 2)
        clean += 0.35 * np.exp(-0.5 * ((t - (rp / fs + 0.24)) / 0.035) ** 2)
    leads = {f"L{i}": clean * (1.0 + 0.05 * i) for i in range(6)}
    res = analyze_ecg(clean, fs=fs, multi_lead_signals=leads, auto_select_lead=True)
    assert len(res["r_peaks"]) >= len(r_peaks) - 1
    assert res["dispersion"] is not None
