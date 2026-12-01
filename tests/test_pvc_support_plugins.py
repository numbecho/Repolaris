"""Unit and contract tests for mutually exclusive Stage 2 PVC-support plugins."""

from __future__ import annotations

import threading
from typing import Any

import numpy as np
import pytest

from repolaris.detection.classifier import BeatClass
from repolaris.detection.hamilton_classifier import HamiltonBeatClassifier, _compute_local_2s_sqi
from repolaris.detection.pipeline import analyze_ecg, analyze_ecg_stream
from repolaris.plugins import (
    GLOBAL_PLUGIN_REGISTRY,
    BeatContext,
    PVCSupportDecision,
    clear_registered_plugins,
    get_registered_plugins,
    register_pvc_support,
)


def _make_synthetic_ecg(fs: float = 250.0, duration_sec: float = 12.0, wide_beat_idx: int | None = None) -> tuple[np.ndarray, np.ndarray]:
    """Generates a deterministic synthetic ECG with clean narrow beats and an optional wide beat."""
    n = int(fs * duration_sec)
    t = np.arange(n, dtype=np.float64) / fs
    sig = 0.02 * np.sin(2.0 * np.pi * 0.25 * t)
    r_peaks = np.arange(int(1.0 * fs), n - int(1.0 * fs), int(0.8 * fs), dtype=np.int64)
    for idx, rp in enumerate(r_peaks):
        width = 0.055 if idx == wide_beat_idx else 0.010
        amp = -1.4 if idx == wide_beat_idx else 1.2
        sig += amp * np.exp(-0.5 * ((t - rp / fs) / width) ** 2)
    return sig, r_peaks


@pytest.fixture(autouse=True)
def _clean_registry():
    clear_registered_plugins()
    yield
    clear_registered_plugins()


def test_registry_listing_builtin_preservation_and_reserved_names() -> None:
    def _dummy_stateless(ctx: BeatContext) -> PVCSupportDecision:
        return PVCSupportDecision("KEEP")

    register_pvc_support("test_stateless")(_dummy_stateless)
    assert "test_stateless" in get_registered_plugins()["pvc_support"]

    clear_registered_plugins()
    assert "test_stateless" not in get_registered_plugins()["pvc_support"]

    # Built-in flag preserves plugin across clear_registered_plugins()
    GLOBAL_PLUGIN_REGISTRY.register_pvc_support("_test_builtin_keep", _dummy_stateless, builtin=True)
    try:
        clear_registered_plugins()
        assert "_test_builtin_keep" in get_registered_plugins()["pvc_support"]
    finally:
        with GLOBAL_PLUGIN_REGISTRY._lock:
            GLOBAL_PLUGIN_REGISTRY._builtin_pvc_support.pop("_test_builtin_keep", None)
            GLOBAL_PLUGIN_REGISTRY._pvc_support.pop("_test_builtin_keep", None)

    for bad_name in ("", "none", "hamilton", "a,b"):
        with pytest.raises(ValueError):
            register_pvc_support(bad_name)(_dummy_stateless)


def test_registry_thread_safety() -> None:
    errors: list[Exception] = []

    def _worker(tid: int) -> None:
        try:
            for j in range(25):
                name = f"thread_plug_{tid}_{j}"
                register_pvc_support(name)(lambda ctx: PVCSupportDecision("KEEP"))
                _ = GLOBAL_PLUGIN_REGISTRY.get_pvc_support(name)
                _ = get_registered_plugins()["pvc_support"]
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(6)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert not errors


def test_mutual_exclusivity_validation() -> None:
    register_pvc_support("p1")(lambda ctx: PVCSupportDecision("KEEP"))
    register_pvc_support("p2")(lambda ctx: PVCSupportDecision("KEEP"))

    for invalid in ("p1,p2", "p1, p2", "nonexistent_plugin"):
        with pytest.raises(ValueError):
            HamiltonBeatClassifier(fs=250.0, pvc_support=invalid)


def test_default_hamilton_none_and_alias_parity_bypass_sqi() -> None:
    sig, r_peaks = _make_synthetic_ecg(fs=250.0, duration_sec=12.0, wide_beat_idx=6)
    # Inject heavy HF noise around wide beat 6; default Hamilton must bypass 2s SQI veto
    rng = np.random.default_rng(7)
    rp6 = int(r_peaks[6])
    sig[rp6 - 200 : rp6 + 200] += 0.35 * rng.normal(size=400)

    clf_none = HamiltonBeatClassifier(fs=250.0, pvc_support="none")
    clf_ham = HamiltonBeatClassifier(fs=250.0, pvc_support="hamilton")
    b_none, s_none = clf_none.classify_recording(sig, r_peaks, reset_state=True)
    b_ham, s_ham = clf_ham.classify_recording(sig, r_peaks, reset_state=True)

    assert [b.beat_class for b in b_none] == [b.beat_class for b in b_ham]
    assert s_none == s_ham


def test_stateful_factory_per_instance_isolation_and_core_bounds() -> None:
    @register_pvc_support("stateful_counter")
    class _CounterPlugin:
        def __init__(self) -> None:
            self.resets = 0
            self.normal_beats = 0

        def on_reset(self) -> None:
            self.resets += 1
            self.normal_beats = 0

        def on_normal_beat(self, ctx: BeatContext) -> None:
            assert ctx.in_core is True
            self.normal_beats += 1

        def evaluate(self, ctx: BeatContext) -> PVCSupportDecision:
            return PVCSupportDecision("KEEP")

    sig, r_peaks = _make_synthetic_ecg(fs=250.0, duration_sec=10.0)
    clf_a = HamiltonBeatClassifier(fs=250.0, pvc_support="stateful_counter")
    clf_b = HamiltonBeatClassifier(fs=250.0, pvc_support="stateful_counter")
    assert clf_a._pvc_plugin is not clf_b._pvc_plugin

    # Only first half of beats inside core_bounds
    mid = int(r_peaks[len(r_peaks) // 2])
    clf_a.classify_recording(sig, r_peaks, reset_state=True, core_bounds=(0, mid))
    in_core_count = int(np.sum(r_peaks < mid))
    assert clf_a._pvc_plugin.resets == 1  # type: ignore[union-attr]
    assert clf_a._pvc_plugin.normal_beats == in_core_count  # type: ignore[union-attr]
    assert clf_b._pvc_plugin.normal_beats == 0  # type: ignore[union-attr]

    # Empty r_peaks with reset_state=True still triggers on_reset()
    clf_a.classify_recording(sig, np.array([], dtype=np.int64), reset_state=True)
    assert clf_a._pvc_plugin.resets == 2  # type: ignore[union-attr]
    assert clf_a._pvc_plugin.normal_beats == 0  # type: ignore[union-attr]


def test_decision_mapping_and_fault_isolation() -> None:
    sig, r_peaks = _make_synthetic_ecg(fs=250.0, duration_sec=12.0, wide_beat_idx=6)

    @register_pvc_support("always_veto")
    def _veto(ctx: BeatContext) -> PVCSupportDecision:
        return PVCSupportDecision("VETO_PVC", confidence=0.91, rationale="test veto")

    @register_pvc_support("always_promote")
    def _promote(ctx: BeatContext) -> PVCSupportDecision:
        return PVCSupportDecision("PROMOTE_PVC", confidence=0.89, rationale="test promote")

    @register_pvc_support("broken_plugin")
    class _Broken:
        def on_reset(self) -> None:
            raise RuntimeError("boom reset")

        def on_normal_beat(self, ctx: BeatContext) -> None:
            raise RuntimeError("boom normal")

        def evaluate(self, ctx: BeatContext) -> Any:
            raise RuntimeError("boom eval")

    @register_pvc_support("invalid_return")
    def _invalid(ctx: BeatContext) -> Any:
        return "BAD_STRING"

    base_beats, _ = HamiltonBeatClassifier(fs=250.0, pvc_support="none").classify_recording(sig, r_peaks)
    assert base_beats[6].beat_class == BeatClass.PVC

    veto_beats, _ = HamiltonBeatClassifier(fs=250.0, pvc_support="always_veto").classify_recording(sig, r_peaks)
    assert veto_beats[6].beat_class == BeatClass.NORMAL

    broken_beats, _ = HamiltonBeatClassifier(fs=250.0, pvc_support="broken_plugin").classify_recording(sig, r_peaks)
    assert [b.beat_class for b in broken_beats] == [b.beat_class for b in base_beats]

    inv_beats, _ = HamiltonBeatClassifier(fs=250.0, pvc_support="invalid_return").classify_recording(sig, r_peaks)
    assert [b.beat_class for b in inv_beats] == [b.beat_class for b in base_beats]

    # Verify PROMOTE_PVC works on clean unmatched beat (e.g. wide_beat_idx=None with slight morphology shift)
    sig_clean, r_peaks_clean = _make_synthetic_ecg(fs=250.0, duration_sec=12.0, wide_beat_idx=None)
    # Create an unmatched narrow negative-ish shift at beat 6
    rp6 = int(r_peaks_clean[6])
    t_local = (np.arange(len(sig_clean)) - rp6) / 250.0
    sig_clean += -2.0 * np.exp(-0.5 * (t_local / 0.012) ** 2)
    prom_beats, _ = HamiltonBeatClassifier(fs=250.0, pvc_support="always_promote").classify_recording(
        sig_clean, r_peaks_clean
    )
    assert prom_beats[6].beat_class == BeatClass.PVC


def test_local_2s_sqi_boundaries_flatline_and_pre_plugin_veto() -> None:
    fs = 250.0
    # Boundary clamping & short signal (< 0.25s)
    short_sig = np.zeros(40, dtype=np.float64)
    assert _compute_local_2s_sqi(short_sig, 10, fs) == (0.0, 0.0, 1.0)

    # Flatline >= 0.25s has zero denominator safety (no NaN, non_flat_ratio == 0.0)
    flat_sig = np.zeros(500, dtype=np.float64)
    hf, step, non_flat = _compute_local_2s_sqi(flat_sig, 250, fs)
    assert hf == 0.0 and step == 0.0 and non_flat == 0.0

    # Pre-plugin 2s SQI veto blocks PROMOTE_PVC on noisy EMG burst
    sig, r_peaks = _make_synthetic_ecg(fs=fs, duration_sec=12.0, wide_beat_idx=6)
    rp6 = int(r_peaks[6])
    t_win = np.arange(450, dtype=np.float64) / fs
    # Inject strong 60 Hz EMG outside +/-100 ms core around beat 6
    emg = 0.8 * np.sin(2.0 * np.pi * 60.0 * t_win)
    emg[225 - 25 : 225 + 25] = 0.0
    sig[rp6 - 225 : rp6 + 225] += emg

    called = {"evals": 0}

    @register_pvc_support("promote_probe")
    def _probe(ctx: BeatContext) -> PVCSupportDecision:
        called["evals"] += 1
        return PVCSupportDecision("PROMOTE_PVC")

    beats, _ = HamiltonBeatClassifier(fs=fs, pvc_support="promote_probe").classify_recording(sig, r_peaks)
    assert beats[6].beat_class == BeatClass.NORMAL
    assert called["evals"] == 0


def test_pipeline_and_stream_parity_with_pvc_support() -> None:
    fs = 250.0
    sig, _ = _make_synthetic_ecg(fs=fs, duration_sec=20.0, wide_beat_idx=10)

    @register_pvc_support("stream_veto")
    def _stream_veto(ctx: BeatContext) -> PVCSupportDecision:
        return PVCSupportDecision("VETO_PVC")

    res_none = analyze_ecg(sig, fs=fs, pvc_support="none")
    res_ham = analyze_ecg(sig, fs=fs, pvc_support="hamilton")
    assert res_none["ectopic_summary"]["pvc_count"] == res_ham["ectopic_summary"]["pvc_count"]

    res_batch_veto = analyze_ecg(sig, fs=fs, pvc_support="stream_veto")
    res_stream_veto = analyze_ecg_stream(sig, fs=fs, chunk_duration_sec=10.0, overlap_sec=2.0, pvc_support="stream_veto")
    assert res_batch_veto["ectopic_summary"]["pvc_count"] == 0
    assert res_stream_veto["ectopic_summary"]["pvc_count"] == 0


def test_local_2s_sqi_step_discontinuity_and_low_non_flat_veto() -> None:
    fs = 250.0
    # 1. Non-zero baseline_step_ratio unit check
    step_win = np.zeros(500, dtype=np.float64)
    step_win[275:] = 2.0
    hf_s, step_s, nf_s = _compute_local_2s_sqi(step_win, 250, fs)
    assert step_s > 0.9
    assert nf_s >= 0.0

    @register_pvc_support("promote_probe_sqi")
    def _probe(ctx: BeatContext) -> PVCSupportDecision:
        return PVCSupportDecision("PROMOTE_PVC")

    # 2. Baseline step discontinuity > sqi_step_thresh triggers sqi_veto on unmatched wide beat
    sig_step, r_peaks = _make_synthetic_ecg(fs=fs, duration_sec=12.0, wide_beat_idx=6)
    rp6 = int(r_peaks[6])
    sig_step[rp6 + 25 :] += 6.0
    beats_step, _ = HamiltonBeatClassifier(fs=fs, pvc_support="promote_probe_sqi").classify_recording(
        sig_step, r_peaks
    )
    assert beats_step[6].beat_class == BeatClass.NORMAL

    # 3. Partially flatlined / saturated 2s window (< sqi_non_flat_min) triggers sqi_veto
    sig_flat, r_peaks_f = _make_synthetic_ecg(fs=fs, duration_sec=12.0, wide_beat_idx=6)
    rp6_f = int(r_peaks_f[6])
    sig_flat[rp6_f - 250 : rp6_f - 40] = 0.0
    sig_flat[rp6_f + 40 : rp6_f + 250] = 0.0
    beats_flat, _ = HamiltonBeatClassifier(fs=fs, pvc_support="promote_probe_sqi").classify_recording(
        sig_flat, r_peaks_f
    )
    assert beats_flat[6].beat_class == BeatClass.NORMAL
