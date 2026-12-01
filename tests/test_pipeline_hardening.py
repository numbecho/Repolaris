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
    arr["beat_class_code"] = 0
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
    arr_mix["beat_class_code"] = 0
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


def test_wfdb_duplicate_lead_names_collision_free_and_streaming(tmp_path) -> None:
    from repolaris.io.ecg_loader import load_ecg_dataset, open_ecg_buffer, stream_ecg_chunks
    from repolaris.io.wfdb_reader import deduplicate_lead_names, read_wfdb

    assert deduplicate_lead_names(["ECG"]) == ["ECG"]
    assert deduplicate_lead_names(["ECG", "ECG"]) == ["ECG_1", "ECG_2"]
    assert deduplicate_lead_names(["ECG", "ECG_1", "ECG"]) == ["ECG_2", "ECG_1", "ECG_3"]

    fs = 128
    n = fs * 6
    ch0 = np.full(n, 0.5, dtype=np.float64)
    ch1 = np.full(n, -1.0, dtype=np.float64)
    interleaved = np.empty(n * 2, dtype="<i2")
    interleaved[0::2] = np.round(ch0 * 200.0).astype("<i2")
    interleaved[1::2] = np.round(ch1 * 200.0).astype("<i2")
    (tmp_path / "dup.dat").write_bytes(interleaved.tobytes())
    (tmp_path / "dup.hea").write_text(
        f"dup 2 {fs} {n}\n"
        "dup.dat 16 200(0)/mV 16 0 0 0 0 ECG\n"
        "dup.dat 16 200(0)/mV 16 0 0 0 0 ECG\n",
        encoding="utf-8",
    )

    rec = read_wfdb(tmp_path / "dup.hea")
    assert rec.lead_names == ["ECG_1", "ECG_2"]

    sigs, _, meta = load_ecg_dataset(tmp_path / "dup.hea")
    assert list(sigs.keys()) == ["ECG_1", "ECG_2"]
    assert meta["lead_names"] == ["ECG_1", "ECG_2"]

    with open_ecg_buffer(tmp_path / "dup.hea") as buf:
        assert buf.num_leads == 2
        assert buf.lead_names == ["ECG_1", "ECG_2"]

    chunks = list(stream_ecg_chunks(tmp_path / "dup.hea", lead_name_or_index="ECG_2", chunk_duration_sec=10.0))
    assert len(chunks) == 1
    assert float(np.median(chunks[0]["signal"])) == pytest.approx(-1.0, abs=0.05)


def test_qrs_h2_split_twave_pvc_and_tachycardia_guards() -> None:
    from repolaris.detection.qrs import detect_r_peaks

    fs = 250.0
    n = int(fs * 12.0)
    t = np.arange(n, dtype=np.float64) / fs

    # 1. Normal 75 BPM sinus + split-QRS notch at +215 ms + tall T-wave at +300 ms
    sig = np.zeros(n, dtype=np.float64)
    true_peaks = np.arange(int(0.8 * fs), n - int(0.8 * fs), int(0.8 * fs))
    for rp in true_peaks:
        t0 = rp / fs
        sig += 1.5 * np.exp(-0.5 * ((t - t0) / 0.010) ** 2)
        sig += 0.55 * np.exp(-0.5 * ((t - (t0 + 0.215)) / 0.014) ** 2)  # split-QRS deflection
        sig += 0.72 * np.exp(-0.5 * ((t - (t0 + 0.300)) / 0.032) ** 2)  # tall T-wave (~48% amp)
    det = detect_r_peaks(sig, fs=fs)
    assert abs(len(det) - len(true_peaks)) <= 1

    # 2. Tall wide premature PVC at +360 ms (high amp >= 85% R, lower slope) must still be detected
    sig_pvc = np.zeros(n, dtype=np.float64)
    pvc_times = [0.8, 1.6, 2.4, 3.2, 4.0, 4.36, 5.6, 6.4, 7.2, 8.0, 8.8]
    for i, t0 in enumerate(pvc_times):
        if i == 5:  # wide tall PVC
            sig_pvc += 1.6 * np.exp(-0.5 * ((t - t0) / 0.024) ** 2)
        else:
            sig_pvc += 1.5 * np.exp(-0.5 * ((t - t0) / 0.010) ** 2)
    det_pvc = detect_r_peaks(sig_pvc, fs=fs)
    assert any(abs(p - int(4.36 * fs)) <= int(0.05 * fs) for p in det_pvc)

    # 3. Sustained 200 BPM tachycardia (RR = 300 ms < 360 ms) with 35% amplitude drop must not freeze
    sig_tachy = np.zeros(int(fs * 10.0), dtype=np.float64)
    tt = np.arange(len(sig_tachy), dtype=np.float64) / fs
    t_beats = [0.6, 1.4, 2.2, 3.0] + [3.0 + 0.30 * k for k in range(1, 20)]
    for i, t0 in enumerate(t_beats):
        amp = 1.5 if i < 4 else 0.95
        sig_tachy += amp * np.exp(-0.5 * ((tt - t0) / 0.011) ** 2)
    det_tachy = detect_r_peaks(sig_tachy, fs=fs)
    assert len(det_tachy) >= len(t_beats) - 2


def test_beat_array_proxy_canonical_enum_codes_events_and_trends() -> None:
    """BeatArrayProxy, events.py, and trends.py must share pipeline.py canonical enum codes."""
    from repolaris.detection.events import detect_clinical_events
    from repolaris.detection.pipeline import (
        _BEAT_CLASS_TO_CODE,
        _RHYTHM_TO_CODE,
        BEAT_DTYPE,
        BeatArrayProxy,
    )
    from repolaris.detection.pipeline import BeatClass, RhythmPattern
    from repolaris.detection.trends import generate_hourly_trends

    pvc_code = _BEAT_CLASS_TO_CODE[BeatClass.PVC.value]
    pac_code = _BEAT_CLASS_TO_CODE[BeatClass.PAC.value]
    couplet_code = _RHYTHM_TO_CODE[RhythmPattern.COUPLET.value]
    vt_code = _RHYTHM_TO_CODE[RhythmPattern.VT_RUN.value]
    assert pvc_code == 1
    assert pac_code == 2
    assert couplet_code == 3
    assert vt_code == 4

    fs = 250.0
    arr = np.zeros(6, dtype=BEAT_DTYPE)
    arr["r_peak_sample"] = np.arange(1, 7, dtype=np.int64) * 200
    arr["rr_sec"] = 0.8
    arr["qt_sec"] = 0.36
    arr["beat_class_code"] = np.array([0, pvc_code, pvc_code, pac_code, 0, pvc_code], dtype=np.uint8)
    arr["rhythm_code"] = np.array([0, couplet_code, couplet_code, 0, 0, vt_code], dtype=np.uint8)

    proxy_evs = BeatArrayProxy(arr, fs=fs, as_classified=False)
    evs = detect_clinical_events(proxy_evs, fs=fs)
    pvc_evs = [e for e in evs if e.event_type == "PVC"]
    assert len(pvc_evs) == 3

    proxy_tr = BeatArrayProxy(arr, fs=fs, as_classified=True)
    trends = generate_hourly_trends(proxy_tr, events=None, total_duration_sec=10.0)
    assert trends.total_pvcs == 3
    assert trends.total_pacs == 1
    assert trends.hourly_bins[0].couplet_count == 1
    assert trends.hourly_bins[0].vt_run_count == 1


def test_batch_api_extract_row_matches_pipeline_schema(tmp_path) -> None:
    """_extract_batch_row must read current pipeline summary, HRV, HRT, QTV, TWA, and ectopic keys."""
    from repolaris.api.batch import _extract_batch_row

    res = {
        "fs": 250.0,
        "summary": {
            "total_beats": 42,
            "mean_hr_bpm": 72.5,
            "mean_qt_ms": 390.0,
            "mean_jt_peak_ms": 210.5,
            "mean_jt_peak_c_ms": 230.2,
            "stv_risk_category": "BORDERLINE_TDP_RISK",
        },
        "ectopic_summary": {"pvc_count": 3, "pac_count": 2},
        "stv_qt": {"stv_qt_ms": 4.2, "ltv_qt_ms": 9.1, "risk_category": "HIGH_TDP_RISK"},
        "hrv": {"sdnn": 55.4, "rmssd": 31.2},
        "hrt": {"category": "CATEGORY_1_ABNORMAL_TO"},
        "twa": {"mma": {"max_v_mma_uv": 24.7}},
    }
    row = _extract_batch_row(tmp_path / "rec.dat", res, mode="Standard")
    assert row["total_beats"] == 42
    assert row["mean_j_tpeak_ms"] == 210.5
    assert row["mean_j_tpeakc_ms"] == 230.2
    assert row["tdp_risk_category"] == "HIGH_TDP_RISK"
    assert row["hrv_sdnn_ms"] == 55.4
    assert row["hrv_rmssd_ms"] == 31.2
    assert row["hrt_category"] == "CATEGORY_1_ABNORMAL_TO"
    assert row["peak_mma_twa_uv"] == 24.7
    assert row["pvc_count"] == 3
    assert row["pac_count"] == 2


def test_scp_huffman_oom_guard_and_wfdb_byte_offset_streaming(tmp_path, monkeypatch) -> None:
    """SCP Huffman decoder caps absurd expected_samples; WFDB streaming honors +byte_offset and uV."""
    import repolaris.io.wfdb_reader as wfdb_reader
    from repolaris.io.ecg_loader import SignalBuffer
    from repolaris.io.scp_reader import _decode_cen_default_huffman
    from repolaris.io.wfdb_reader import iter_wfdb_chunks_format16, read_wfdb

    # 1. SCP Huffman OOM guard: 100M expected_samples on 2-byte payload must not allocate 400 MB
    out = _decode_cen_default_huffman(b"\x00\x00", expected_samples=100_000_000)
    assert len(out) <= 16

    # 2. WFDB Format 16 with :0 skew, +16 byte offset, and 200(0)/uV units -> mV
    hea = tmp_path / "offset_rec.hea"
    dat = tmp_path / "offset_rec.dat"
    hea.write_text(
        "offset_rec 2 100 4\n"
        "offset_rec.dat 16:0+16 200(0)/uV 16 0 0 0 0 MLII\n"
        "offset_rec.dat 16:0+16 200(0)/uV 16 0 0 0 0 V1\n",
        encoding="utf-8",
    )
    header_pad = b"\xff" * 16
    samples = np.array([[20000, -10000], [20000, -10000], [20000, -10000], [20000, -10000]], dtype="<i2")
    dat.write_bytes(header_pad + samples.tobytes() + b"\xaa")  # +1 trailing partial byte

    rec = read_wfdb(hea)
    assert rec.num_samples == 4
    assert np.allclose(rec.signals[0], [0.1, 0.1, 0.1, 0.1], atol=1e-4)

    # Also verify pure-Python parser parity (HAS_WFDB=False)
    monkeypatch.setattr(wfdb_reader, "HAS_WFDB", False)
    rec_py = read_wfdb(hea)
    assert rec_py.num_samples == 4
    assert np.allclose(rec_py.signals[0], [0.1, 0.1, 0.1, 0.1], atol=1e-4)

    chunks = list(iter_wfdb_chunks_format16(hea, lead_name_or_index="MLII", chunk_duration_sec=1.0, overlap_sec=0.0))
    assert len(chunks) == 1
    assert chunks[0]["total_samples"] == 4
    assert np.allclose(chunks[0]["signal"], [0.1, 0.1, 0.1, 0.1], atol=1e-4)

    # 3. SignalBuffer.close() closes memmaps even when temp_mmap_dir is None
    mm_path = tmp_path / "pecg_like.dat"
    mm = np.memmap(mm_path, dtype=np.float32, mode="w+", shape=(10,))
    mm[:] = 1.0
    buf = SignalBuffer({"ECG": mm}, fs=250.0, metadata={}, temp_mmap_dir=None)
    buf.close()
    assert mm._mmap.closed


def test_ec57_searchsorted_and_baseline_2d_channel_isolation() -> None:
    """ec57.compare_r_peaks O(N log N) matching and 2D baseline removal channel isolation."""
    from repolaris.benchmarks.ec57 import evaluate_qrs_and_classification_ec57
    from repolaris.preprocessing.baseline import remove_baseline_wander

    ref = np.array([100, 300, 500, 700], dtype=np.int64)
    test = np.array([102, 298, 505, 900], dtype=np.int64)
    res = evaluate_qrs_and_classification_ec57(ref, test, fs=250.0, match_window_ms=150.0, clip_to_ref_span=False)
    assert res["tp"] == 3
    assert res["fp"] == 1
    assert res["fn"] == 1

    rng = np.random.default_rng(7)
    ch0 = rng.normal(0.0, 0.1, size=500)
    ch1 = rng.normal(100.0, 0.1, size=500)
    out_2d = remove_baseline_wander(np.vstack([ch0, ch1]), fs=250.0)
    out_ch0 = remove_baseline_wander(ch0, fs=250.0)
    assert np.allclose(out_2d[0], out_ch0, atol=1e-10)
