"""Comprehensive tests for the built-in Stage 2 PVC-support plugin (`gbdt`)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
import threading

import numpy as np
import pytest

from repolaris import cli as cli_mod
from repolaris.api.analysis import AnalysisAPI
from repolaris.api.batch import BatchAPI
from repolaris.cli import _build_parser
from repolaris.detection.classifier import BeatClass
from repolaris.detection.hamilton_classifier import HamiltonBeatClassifier
from repolaris.detection.pipeline import analyze_ecg, analyze_ecg_stream
from repolaris.plugins.base import (
    FEATURE_NAMES,
    N_FEATURES,
    WEIGHTS_DIR,
    _OnlineNormalStats,
    beat_context_to_vector,
    cbor_dumps,
    cbor_loads,
    load_weights_file,
)
from repolaris.plugins.gbdt import FlatDecisionTree, GBDTPVCSupport
from repolaris.plugins import (
    GLOBAL_PLUGIN_REGISTRY,
    BeatContext,
    PluginRegistry,
    PVCSupportDecision,
    clear_registered_plugins,
    get_registered_plugins,
)


def _ctx(
    *,
    qrs_width_ratio: float = 1.0,
    qrs_dur_ms: float = 85.0,
    best_corr: float = 0.92,
    signed_area_ratio: float = 1.0,
    polarity_flipped: bool = False,
    p2p_ratio: float = 1.0,
    unit_slice_8bin: tuple[float, ...] = (0.1, 0.2, 0.6, 0.4, -0.3, -0.2, 0.0, 0.0),
    pre_ratio: float = 1.0,
    post_ratio: float = 1.0,
    comp_ratio: float = 1.0,
    is_irregular_rhythm: bool = False,
    hf_emg_ratio: float = 0.05,
    baseline_step_ratio: float = 0.04,
    local_non_flat_ratio: float = 0.98,
    proposed_class: str = "N",
    crit_width: bool = False,
    crit_inv: bool = False,
    in_core: bool = True,
) -> BeatContext:
    return BeatContext(
        qrs_width_ratio=qrs_width_ratio,
        qrs_dur_ms=qrs_dur_ms,
        best_corr=best_corr,
        signed_area_ratio=signed_area_ratio,
        polarity_flipped=polarity_flipped,
        p2p_ratio=p2p_ratio,
        unit_slice_8bin=unit_slice_8bin,
        pre_ratio=pre_ratio,
        post_ratio=post_ratio,
        comp_ratio=comp_ratio,
        is_irregular_rhythm=is_irregular_rhythm,
        hf_emg_ratio=hf_emg_ratio,
        baseline_step_ratio=baseline_step_ratio,
        local_non_flat_ratio=local_non_flat_ratio,
        proposed_class=proposed_class,
        crit_width=crit_width,
        crit_inv=crit_inv,
        in_core=in_core,
    )


def _make_ecg_with_pvc(fs: float = 250.0, duration_sec: float = 20.0) -> tuple[np.ndarray, np.ndarray]:
    """Synthetic ECG with clean narrow sinus beats and one premature wide biphasic PVC."""
    n = int(fs * duration_sec)
    t = np.arange(n, dtype=np.float64) / fs
    sig = 0.015 * np.sin(2.0 * np.pi * 0.2 * t)
    r_peaks = np.arange(int(1.0 * fs), n - int(1.0 * fs), int(0.8 * fs), dtype=np.int64)
    r_peaks[10] -= int(0.22 * fs)
    for idx, rp in enumerate(r_peaks):
        tp = rp / fs
        if idx == 10:
            sig += -1.5 * np.exp(-0.5 * ((t - tp) / 0.018) ** 2)
            sig += -1.1 * np.exp(-0.5 * ((t - (tp + 0.055)) / 0.032) ** 2)
            sig += 0.55 * np.exp(-0.5 * ((t - (tp + 0.190)) / 0.045) ** 2)
        else:
            sig += 1.2 * np.exp(-0.5 * ((t - tp) / 0.010) ** 2)
            sig += 0.25 * np.exp(-0.5 * ((t - (tp + 0.180)) / 0.030) ** 2)
    return sig, r_peaks


def test_builtin_pvc_plugins_registered_and_preserved_across_clear() -> None:
    plugins_before = get_registered_plugins()["pvc_support"]
    for name in ("gbdt",):
        assert name in plugins_before

    clear_registered_plugins()
    plugins_after = get_registered_plugins()["pvc_support"]
    for name in ("gbdt",):
        assert name in plugins_after


def test_standalone_registry_unregister_and_lazy_loader_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Standalone PluginRegistry() loads built-ins independently
    reg = PluginRegistry()
    assert "gbdt" in reg.list_plugins()["pvc_support"]

    # 2. unregister_pvc_support removes custom plugins but never removes built-ins
    reg.register_pvc_support("custom_tmp", lambda ctx: PVCSupportDecision("KEEP"))
    assert "custom_tmp" in reg.list_plugins()["pvc_support"]
    assert reg.unregister_pvc_support("custom_tmp") is True
    assert "custom_tmp" not in reg.list_plugins()["pvc_support"]
    assert reg.unregister_pvc_support("gbdt") is False
    assert reg.get_pvc_support("gbdt") is GBDTPVCSupport

    # 3. Lazy-loader failure leaves _builtins_loaded == False and retries cleanly
    reg_retry = PluginRegistry()
    import repolaris.plugins.registry as pvc_mod

    orig_reg = pvc_mod.register_builtin_pvc_plugins
    calls = {"n": 0}

    def _flaky_register(target_reg: PluginRegistry = GLOBAL_PLUGIN_REGISTRY) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("transient import failure")
        orig_reg(target_reg)

    monkeypatch.setattr(pvc_mod, "register_builtin_pvc_plugins", _flaky_register)
    with pytest.raises(RuntimeError, match="transient"):
        reg_retry.get_pvc_support("gbdt")
    assert reg_retry._builtins_loaded is False

    assert reg_retry.get_pvc_support("gbdt") is GBDTPVCSupport
    assert reg_retry._builtins_loaded is True


def test_beat_context_to_vector_bounds_and_nan_safety() -> None:
    bad = _ctx(
        qrs_width_ratio=float("nan"),
        qrs_dur_ms=float("inf"),
        best_corr=-99.0,
        signed_area_ratio=999.0,
        p2p_ratio=-5.0,
        unit_slice_8bin=(float("nan"), 10.0, -10.0),
    )
    vec = beat_context_to_vector(bad)
    assert vec.shape == (N_FEATURES,)
    assert len(FEATURE_NAMES) == N_FEATURES
    assert np.all(np.isfinite(vec))
    assert -1.0 <= vec[2] <= 1.0


@pytest.mark.parametrize("plugin_cls", [GBDTPVCSupport])
def test_plugins_veto_noisy_af_false_pvc_and_confirm_true_pvc(plugin_cls: type) -> None:
    plugin = plugin_cls(use_env=False)
    plugin.on_reset()
    normal_beat = _ctx(qrs_dur_ms=88.0, qrs_width_ratio=1.0, best_corr=0.95)
    for _ in range(15):
        plugin.on_normal_beat(normal_beat)

    # 1. Borderline AF / wide-normal drift beat falsely proposed as "V" must be vetoed
    false_pvc = _ctx(
        qrs_width_ratio=1.10,
        qrs_dur_ms=102.0,
        best_corr=0.76,
        signed_area_ratio=0.90,
        polarity_flipped=False,
        pre_ratio=0.98,
        post_ratio=0.95,
        comp_ratio=0.96,
        is_irregular_rhythm=True,
        hf_emg_ratio=0.35,
        baseline_step_ratio=0.35,
        proposed_class="V",
        crit_width=True,
    )
    assert plugin.evaluate(false_pvc).action == "VETO_PVC"

    # 2. Classic wide, inverted, premature, compensatory-pause PVC ("V") must be kept
    true_pvc = _ctx(
        qrs_width_ratio=1.75,
        qrs_dur_ms=155.0,
        best_corr=0.20,
        signed_area_ratio=-1.50,
        polarity_flipped=True,
        p2p_ratio=1.5,
        unit_slice_8bin=(-0.5, -0.6, -0.4, 0.1, 0.5, 0.4, 0.2, 0.1),
        pre_ratio=0.68,
        post_ratio=1.35,
        comp_ratio=1.02,
        is_irregular_rhythm=False,
        hf_emg_ratio=0.04,
        baseline_step_ratio=0.03,
        proposed_class="V",
        crit_width=True,
        crit_inv=True,
    )
    assert plugin.evaluate(true_pvc).action == "KEEP"


@pytest.mark.parametrize("plugin_cls", [GBDTPVCSupport])
def test_plugins_promote_clean_missed_pvc(plugin_cls: type) -> None:
    plugin = plugin_cls(use_env=False)
    plugin.on_reset()
    normal_beat = _ctx(
        qrs_dur_ms=82.0,
        qrs_width_ratio=1.0,
        best_corr=0.96,
        unit_slice_8bin=(0.1, 0.3, 0.7, 0.5, -0.2, -0.1, 0.0, 0.0),
    )
    for _ in range(15):
        plugin.on_normal_beat(normal_beat)

    # Strong clean ectopic beat proposed as "N" by Stage 1 should be promoted to PVC
    missed_pvc = _ctx(
        qrs_width_ratio=1.90,
        qrs_dur_ms=165.0,
        best_corr=0.10,
        signed_area_ratio=-1.80,
        polarity_flipped=True,
        p2p_ratio=1.8,
        unit_slice_8bin=(-0.5, -0.6, -0.4, 0.15, 0.5, 0.45, 0.25, 0.1),
        pre_ratio=0.62,
        post_ratio=1.42,
        comp_ratio=1.05,
        is_irregular_rhythm=False,
        hf_emg_ratio=0.02,
        baseline_step_ratio=0.02,
        local_non_flat_ratio=0.99,
        proposed_class="N",
        crit_width=True,
        crit_inv=True,
    )
    assert plugin.evaluate(missed_pvc).action == "PROMOTE_PVC"


@pytest.mark.parametrize("plugin_cls", [GBDTPVCSupport])
def test_plugins_protect_wide_normal_bbb_rhythm_from_v_fp(plugin_cls: type) -> None:
    """Simulates sddb/32-like wide-normal baseline (135ms normal beats) where a 140ms normal beat should be vetoed."""
    plugin = plugin_cls(use_env=False)
    plugin.on_reset()
    bbb_normal = _ctx(
        qrs_width_ratio=1.0,
        qrs_dur_ms=135.0,
        best_corr=0.92,
        signed_area_ratio=1.0,
        polarity_flipped=False,
    )
    for _ in range(20):
        plugin.on_normal_beat(bbb_normal)

    bbb_drift = _ctx(
        qrs_width_ratio=1.04,
        qrs_dur_ms=140.0,
        best_corr=0.78,
        signed_area_ratio=0.95,
        polarity_flipped=False,
        pre_ratio=0.99,
        post_ratio=1.01,
        comp_ratio=1.00,
        proposed_class="V",
        crit_width=True,
    )
    assert plugin.evaluate(bbb_drift).action == "VETO_PVC"


@pytest.mark.parametrize("plugin_cls", [GBDTPVCSupport])
def test_nan_inf_directly_in_evaluate_and_online_stats_guard(plugin_cls: type) -> None:
    stats = _OnlineNormalStats()
    stats.update(_ctx(qrs_dur_ms=90.0))
    stats.update(_ctx(qrs_dur_ms=float("nan")))
    stats.update(_ctx(qrs_dur_ms=float("inf")))
    stats.update(_ctx(qrs_dur_ms=-10.0))
    assert stats.count == 1
    assert stats.qrs_mean == pytest.approx(90.0)

    plugin = plugin_cls(use_env=False)
    plugin.on_reset()
    for _ in range(10):
        plugin.on_normal_beat(_ctx(qrs_dur_ms=85.0))
    plugin.on_normal_beat(_ctx(qrs_dur_ms=float("nan")))

    nan_ctx = _ctx(
        qrs_dur_ms=float("nan"),
        qrs_width_ratio=float("inf"),
        best_corr=float("nan"),
        hf_emg_ratio=float("nan"),
        baseline_step_ratio=float("inf"),
        local_non_flat_ratio=float("nan"),
        proposed_class="N",
    )
    dec = plugin.evaluate(nan_ctx)
    assert dec.action in ("KEEP", "VETO_PVC")
    assert np.isfinite(dec.confidence)


@pytest.mark.parametrize("mode", ["gbdt"])
def test_end_to_end_hamilton_veto_of_borderline_false_pvc(mode: str) -> None:
    """Verifies real runtime HamiltonBeatClassifier -> Stage 2 VETO_PVC path (BeatClass.PVC.value == 'V')."""
    fs = 250.0
    n = int(fs * 16.0)
    t = np.arange(n, dtype=np.float64) / fs
    sig = 0.015 * np.sin(2.0 * np.pi * 0.25 * t)
    r_peaks = np.arange(int(1.0 * fs), n - int(1.0 * fs), int(0.8 * fs), dtype=np.int64)
    # Irregular AF-like RR intervals + borderline same-polarity drift beat (Stage 1 flags PVC, Stage 2 vetoes)
    rng = np.random.default_rng(19)
    jitter = rng.integers(-int(0.14 * fs), int(0.14 * fs), size=len(r_peaks))
    jitter[11] = -int(0.10 * fs)
    jitter[12] = int(0.12 * fs)
    r_peaks = np.clip(r_peaks + jitter, int(0.4 * fs), n - int(0.4 * fs))
    r_peaks = np.sort(r_peaks)
    for idx, rp in enumerate(r_peaks):
        tp = rp / fs
        if idx == 12:
            sig += 1.0 * np.exp(-0.5 * ((t - (tp + 0.018)) / 0.034) ** 2)
        else:
            sig += 1.2 * np.exp(-0.5 * ((t - tp) / 0.022) ** 2)

    base_beats, _ = HamiltonBeatClassifier(fs=fs, pvc_support="none").classify_recording(sig, r_peaks)
    assert base_beats[12].beat_class == BeatClass.PVC

    vetoed_beats, _ = HamiltonBeatClassifier(fs=fs, pvc_support=mode).classify_recording(sig, r_peaks)
    assert vetoed_beats[12].beat_class == BeatClass.NORMAL


@pytest.mark.parametrize("mode", ["gbdt"])
def test_pipeline_stream_and_determinism_with_builtin_plugins(mode: str) -> None:
    sig, r_peaks = _make_ecg_with_pvc(fs=250.0, duration_sec=20.0)

    b1, s1 = HamiltonBeatClassifier(fs=250.0, pvc_support=mode).classify_recording(sig, r_peaks)
    b2, s2 = HamiltonBeatClassifier(fs=250.0, pvc_support=mode).classify_recording(sig, r_peaks)
    assert [b.beat_class for b in b1] == [b.beat_class for b in b2]
    assert s1 == s2
    assert b1[10].beat_class == BeatClass.PVC

    res_batch = AnalysisAPI.analyze_signal(sig, fs=250.0, pvc_support=mode)
    res_stream = AnalysisAPI.analyze_stream(
        sig,
        fs=250.0,
        chunk_duration_sec=10.0,
        overlap_sec=2.0,
        pvc_support=mode,
    )
    assert res_batch["ectopic_summary"]["pvc_count"] >= 1
    assert res_stream["ectopic_summary"]["pvc_count"] == res_batch["ectopic_summary"]["pvc_count"]


def test_malformed_json_cyclic_tree_and_env_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Cyclic FlatDecisionTree raises ValueError
    with pytest.raises(ValueError, match="cycle"):
        FlatDecisionTree(
            feature=(0, 1),
            threshold=(0.5, 0.5),
            left=(1, 0),
            right=(1, 0),
            value=(0.0, 0.0),
        )

    # 2. Internal node with -1 child index raises ValueError (no Python negative indexing)
    with pytest.raises(ValueError, match="out-of-bounds"):
        FlatDecisionTree(
            feature=(0, -1),
            threshold=(0.5, 0.0),
            left=(-1, -1),
            right=(1, -1),
            value=(0.0, 0.5),
        )


def test_json_serialization_roundtrip_and_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stump = FlatDecisionTree(
        feature=(0, -1, -1),
        threshold=(1.3, 0.0, 0.0),
        left=(1, -1, -1),
        right=(2, -1, -1),
        value=(0.0, -0.5, 0.9),
    )
    gbdt_orig = GBDTPVCSupport(trees=[stump], base_score=0.1, learning_rate=0.5, veto_threshold=0.58)
    gbdt_path = tmp_path / "gbdt.json"
    gbdt_path.write_text(json.dumps(gbdt_orig.to_dict()), encoding="utf-8")
    assert len(GBDTPVCSupport.from_json(gbdt_path).trees) == 1

    monkeypatch.setenv("REPOLARIS_PVC_GBDT_WEIGHTS", str(gbdt_path))
    assert len(GBDTPVCSupport().trees) == 1


def test_cli_benchmark_v_class_output_and_batch_api(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    parser = _build_parser()
    assert parser.parse_args(["analyze", "rec.hea", "--pvc-support", "gbdt"]).pvc_support == "gbdt"
    assert parser.parse_args(["batch", str(tmp_path), "--pvc-support", "gbdt"]).pvc_support == "gbdt"
    assert parser.parse_args(["benchmark", "--pvc-support", "gbdt"]).pvc_support == "gbdt"

    sig, _ = _make_ecg_with_pvc(fs=250.0, duration_sec=12.0)
    np.save(tmp_path / "sample.npy", sig)
    report = BatchAPI.analyze_directory(tmp_path, pvc_support="gbdt")
    assert report["total_files"] == 1
    assert report["succeeded_count"] == 1

    # Verify CLI benchmark --input --reference prints real V-class metrics from per_class_metrics["V"]
    fake_ref = {"r_peaks": [250, 500, 750], "aami_classes": ["N", "V", "N"]}
    fake_res = {
        "beats": [
            {"r_peak_sample": 250, "beat_class": "N"},
            {"r_peak_sample": 500, "beat_class": "V"},
            {"r_peak_sample": 750, "beat_class": "N"},
        ]
    }
    monkeypatch.setattr(cli_mod.StudyAPI, "load_study_dataset", lambda path: ({"II": np.zeros(1000)}, 250.0, {}))
    monkeypatch.setattr(cli_mod.AnalysisAPI, "analyze_signal", lambda s, fs, pvc_support="none": fake_res)
    import repolaris.io.wfdb_reader as wfdb_mod

    monkeypatch.setattr(wfdb_mod, "read_wfdb_annotations", lambda p: fake_ref)
    cli_mod.main(["benchmark", "--input", "rec.hea", "--reference", "rec.atr", "--pvc-support", "gbdt"])
    out = capsys.readouterr().out
    assert "V-Class (PVC):        Se=100.00% | +P=100.00% | V_TP=1 V_FP=0 V_FN=0" in out


def test_lazy_import_lock_safety_and_concurrent_access() -> None:
    """Verifies _ensure_builtin_pvc_plugins does not deadlock under concurrent access or hold _lock during import."""
    reg = PluginRegistry()
    errors: list[Exception] = []
    barrier = threading.Barrier(6)

    def _worker() -> None:
        try:
            barrier.wait(timeout=3.0)
            assert "gbdt" in reg.list_plugins()["pvc_support"]
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker) for _ in range(6)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=5.0)
        assert not th.is_alive(), "Concurrent lazy plugin registration deadlocked"
    assert not errors


def test_beat_index_alignment_under_retroactive_promotion_and_trainer_helpers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = str(Path(__file__).resolve().parents[1])
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    from repolaris.plugins import trainer as tr

    assert tr._record_is_train("mitdb", "101") is True
    assert tr._record_is_train("mitdb", "100") is False
    assert tr._record_is_train("mitdb", "102") is None

    # 1. Verify HamiltonBeatClassifier populates BeatContext.beat_index even when retroactive promotion fires
    seen_eval_indices: list[int] = []
    seen_norm_indices: list[int] = []

    class _IndexProbe:
        def on_reset(self) -> None:
            return None

        def on_normal_beat(self, ctx: BeatContext) -> None:
            seen_norm_indices.append(ctx.beat_index)

        def evaluate(self, ctx: BeatContext) -> PVCSupportDecision:
            seen_eval_indices.append(ctx.beat_index)
            return PVCSupportDecision("KEEP")

    GLOBAL_PLUGIN_REGISTRY.register_pvc_support("_idx_probe_test", _IndexProbe)
    try:
        sig, r_peaks = _make_ecg_with_pvc(fs=250.0, duration_sec=20.0)
        HamiltonBeatClassifier(fs=250.0, pvc_support="_idx_probe_test").classify_recording(sig, r_peaks)
    finally:
        GLOBAL_PLUGIN_REGISTRY.unregister_pvc_support("_idx_probe_test")
    assert 10 in seen_eval_indices
    assert all(idx >= 0 for idx in seen_eval_indices)
    assert all(idx >= 0 for idx in seen_norm_indices)

    # 3. Verify _collect_dataset aligns via ctx.beat_index, skips -1/unmapped, and cleans up _trainer_probe in finally
    db_dir = tmp_path / "mitdb"
    db_dir.mkdir()
    (db_dir / "101.hea").write_text("dummy", encoding="utf-8")
    (db_dir / "101.atr").write_text("dummy", encoding="utf-8")
    sig_s, r_peaks_s = _make_ecg_with_pvc(fs=250.0, duration_sec=20.0)
    monkeypatch.setattr(tr, "load_ecg_dataset", lambda p: ({"II": sig_s}, 250.0, {}))
    monkeypatch.setattr(
        tr,
        "read_wfdb_annotations",
        lambda p: {"r_peaks": r_peaks_s, "aami_classes": ["V" if i == 10 else "N" for i in range(len(r_peaks_s))]},
    )
    splits = tr._collect_dataset(tmp_path, ["mitdb"])
    assert "_trainer_probe" not in get_registered_plugins()["pvc_support"]
    assert len(splits["train"]) >= 1
    assert any(row[1] == 1 for row in splits["train"])

    # 4. Fitting & threshold tuning helpers
    rng = np.random.default_rng(11)
    x = np.vstack([rng.normal(0.0, 1.0, (120, N_FEATURES)), rng.normal(1.6, 1.0, (60, N_FEATURES))])
    y = np.concatenate([np.zeros(120), np.ones(60)])
    trees, base = tr._fit_gbdt(x, y, n_trees=4, max_depth=2, learning_rate=0.2, min_leaf=10)
    assert len(trees) == 4 and np.isfinite(base)


def test_direct_analyze_ecg_and_stream_smoke() -> None:
    sig, _ = _make_ecg_with_pvc(fs=250.0, duration_sec=16.0)
    r_gbdt = analyze_ecg(sig, fs=250.0, pvc_support="gbdt")
    r_stream = analyze_ecg_stream(sig, fs=250.0, chunk_duration_sec=8.0, overlap_sec=2.0, pvc_support="gbdt")
    assert r_gbdt["ectopic_summary"]["total_beats"] > 0
    assert r_stream["ectopic_summary"]["total_beats"] > 0


def test_round4_overflow_custom_override_env_precedence_and_malformed_from_dict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # (b) Pre-lookup custom override on a fresh PluginRegistry is preserved when built-ins load
    reg = PluginRegistry()

    class _CustomGBDT:
        def on_reset(self) -> None:
            return None

        def on_normal_beat(self, ctx: BeatContext) -> None:
            return None

        def evaluate(self, ctx: BeatContext) -> PVCSupportDecision:
            return PVCSupportDecision("KEEP")

    reg.register_pvc_support("gbdt", _CustomGBDT)
    assert reg.get_pvc_support("gbdt") is _CustomGBDT

    # (c) Explicit constructor args and from_dict() win over REPOLARIS_PVC_*_WEIGHTS
    gbdt_env_path = tmp_path / "env_gbdt.json"
    gbdt_env_path.write_text(json.dumps(GBDTPVCSupport(veto_threshold=0.79).to_dict()), encoding="utf-8")
    monkeypatch.setenv("REPOLARIS_PVC_GBDT_WEIGHTS", str(gbdt_env_path))
    assert GBDTPVCSupport(veto_threshold=0.59).veto_threshold == pytest.approx(0.59)

    # (d) Non-dict, explicit scalar null, and malformed nested containers raise ValueError
    for cls in (GBDTPVCSupport,):
        with pytest.raises(ValueError):
            cls.from_dict([])  # type: ignore[arg-type]

    with pytest.raises(ValueError):
        GBDTPVCSupport.from_dict({"trees": None})
    with pytest.raises(ValueError):
        GBDTPVCSupport.from_dict({"trees": [None]})


def test_round5_overflow_error_normalization_and_gbdt_null_env_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Oversized integers in JSON normalize OverflowError -> ValueError
    with pytest.raises(ValueError):
        FlatDecisionTree.from_dict(
            {"feature": [-1], "threshold": [10**400], "left": [-1], "right": [-1], "value": [0.0]}
        )

    # Explicit null trees in REPOLARIS_PVC_GBDT_WEIGHTS trigger full fallback to built-in defaults
    null_gbdt = tmp_path / "null_gbdt.json"
    null_gbdt.write_text(json.dumps({"trees": None, "veto_threshold": 0.77}), encoding="utf-8")
    monkeypatch.setenv("REPOLARIS_PVC_GBDT_WEIGHTS", str(null_gbdt))
    gbdt = GBDTPVCSupport(use_env=True)
    assert len(gbdt.trees) > 0





def test_train_pvc_plugins_live_vs_trainer_parity_and_tuning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = str(Path(__file__).resolve().parents[1])
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    from repolaris.plugins import trainer as tr
    from repolaris.plugins.base import (
        _OnlineNormalStats,
        _clean_sqi_and_morph,
        _safe_float,
    )

    # 1. Exact live-vs-trainer probability AND decision parity across <8 and >=8 normal beats for GBDT
    gbdt_live = GBDTPVCSupport(use_env=False)
    norm_shadow = _OnlineNormalStats()

    def _mk_ctx(**overrides: object) -> BeatContext:
        base: dict[str, object] = {
            "proposed_class": "N",
            "qrs_width_ratio": 1.0,
            "qrs_dur_ms": 88.0,
            "best_corr": 0.95,
            "signed_area_ratio": 1.0,
            "polarity_flipped": False,
            "p2p_ratio": 1.0,
            "unit_slice_8bin": (0.1, 0.2, 0.6, 0.9, 0.5, 0.1, -0.1, 0.0),
            "pre_ratio": 1.0,
            "post_ratio": 1.0,
            "comp_ratio": 1.0,
            "is_irregular_rhythm": False,
            "hf_emg_ratio": 0.05,
            "baseline_step_ratio": 0.04,
            "local_non_flat_ratio": 0.95,
            "crit_width": False,
            "crit_inv": False,
            "in_core": True,
        }
        base.update(overrides)
        return BeatContext(**base)  # type: ignore[arg-type]

    normal_ctx = _mk_ctx(proposed_class="N", qrs_dur_ms=88.0, best_corr=0.95)
    cand_pvc_clean = _mk_ctx(
        proposed_class="V",
        qrs_width_ratio=1.65,
        qrs_dur_ms=148.0,
        best_corr=0.25,
        polarity_flipped=True,
        pre_ratio=0.68,
        post_ratio=1.32,
    )
    cand_n_promotable = _mk_ctx(
        proposed_class="N",
        qrs_width_ratio=1.70,
        qrs_dur_ms=155.0,
        best_corr=0.20,
        polarity_flipped=True,
        pre_ratio=0.65,
        post_ratio=1.35,
        hf_emg_ratio=0.04,
        baseline_step_ratio=0.04,
    )
    cand_n_noisy = _mk_ctx(
        proposed_class="N",
        qrs_width_ratio=1.05,
        qrs_dur_ms=92.0,
        best_corr=0.88,
        hf_emg_ratio=0.60,
        baseline_step_ratio=0.50,
    )

    def _assert_parity_at_step(ctx: BeatContext) -> None:
        has_norm = norm_shadow.count >= 8
        z_qrs = float(norm_shadow.qrs_zscore(_safe_float(ctx.qrs_dur_ms, norm_shadow.qrs_mean))) if has_norm else 0.0
        c72, m72 = _clean_sqi_and_morph(ctx, corr_max=0.72)
        can_prom = bool(c72 and m72)
        dstate = [(has_norm, z_qrs, bool(ctx.polarity_flipped), _safe_float(ctx.best_corr, 1.0), can_prom)]
        prop_v = ctx.proposed_class == "V"

        x_vec = beat_context_to_vector(ctx)
        raw_gbdt = np.array([gbdt_live.base_score + sum(gbdt_live.learning_rate * t.predict(x_vec) for t in gbdt_live.trees)])
        p_gbdt = float(tr._sigmoid_arr(tr._apply_online_drift_adjustment(raw_gbdt, dstate, drift_z_veto=gbdt_live.drift_z_veto))[0])
        assert np.isclose(p_gbdt, gbdt_live.predict_proba(ctx), atol=1e-6)
        gbdt_pred_trainer = (p_gbdt >= gbdt_live.veto_threshold) if prop_v else (can_prom and p_gbdt >= gbdt_live.promote_threshold)
        gbdt_act = gbdt_live.evaluate(ctx).action
        assert ((gbdt_act != "VETO_PVC") if prop_v else (gbdt_act == "PROMOTE_PVC")) == gbdt_pred_trainer

    for target_normals in (0, 4, 10):
        while norm_shadow.count < target_normals:
            gbdt_live.on_normal_beat(normal_ctx)
            norm_shadow.update(normal_ctx)
        for cand in (cand_pvc_clean, cand_n_promotable, cand_n_noisy):
            _assert_parity_at_step(cand)

    # 2. _tune_thresholds: empty input returns defaults; can_promote=False blocks promotion; ties pick conservative thresholds
    vt_e, pt_e, st_e = tr._tune_thresholds(np.array([]), np.array([], dtype=bool), np.array([], dtype=int))
    assert (vt_e, pt_e) == (0.55, 0.90) and st_e["v_tp"] == 0

    probs = np.array([0.99, 0.99, 0.10], dtype=np.float64)
    proposed = np.array([False, False, True], dtype=bool)
    y_g = np.array([1, 0, 0], dtype=np.int64)
    can_prom = np.array([True, False, True], dtype=bool)
    vt_g, pt_g, st_g = tr._tune_thresholds(probs, proposed, y_g, target_pp=0.95, can_promote=can_prom)
    assert st_g["v_tp"] == 1 and st_g["v_fp"] == 0 and st_g["v_pp"] == 100.0
    assert pt_g >= 0.95 and vt_g >= 0.85

    with pytest.raises(ValueError):
        tr._apply_online_drift_adjustment(np.zeros(2), [(False, 0.0, False, 1.0, False)], drift_z_veto=1.30)
    with pytest.raises(ValueError):
        tr._tune_thresholds(np.zeros(2), np.ones(1, dtype=bool), np.zeros(2, dtype=int))

    # 3. End-to-end main() smoke test: exports GBDT CBOR + calibration_summary.json only, cleans up registry
    ds_dir = tmp_path / "datasets"
    mit_dir = ds_dir / "mitdb"
    mit_dir.mkdir(parents=True)
    out_dir = tmp_path / "out_weights"
    for stem in ("101", "100"):
        (mit_dir / f"{stem}.hea").write_text("dummy", encoding="utf-8")
        (mit_dir / f"{stem}.atr").write_text("dummy", encoding="utf-8")

    sig_s, r_peaks_s = _make_ecg_with_pvc(fs=250.0, duration_sec=20.0)
    monkeypatch.setattr(tr, "load_ecg_dataset", lambda p: ({"II": sig_s}, 250.0, {}))
    monkeypatch.setattr(
        tr,
        "read_wfdb_annotations",
        lambda p: {"r_peaks": r_peaks_s, "aami_classes": ["V" if i == 10 else "N" for i in range(len(r_peaks_s))]},
    )

    splits = tr._collect_dataset(ds_dir, ["mitdb"])
    assert len(splits["val_drift"]) == len(splits["val"])
    assert len(splits["val_records"]) == 1

    pos_row = splits["train"][0]
    neg_row = (pos_row[0] * 0.25, 0, True)
    pos_dr = splits["val_drift"][0]
    neg_dr = (True, 0.2, False, 0.90, False)
    padded_splits = {
        "train": [pos_row] * 15 + [neg_row] * 15,
        "val": [pos_row] * 8 + [neg_row] * 8,
        "train_drift": [pos_dr] * 15 + [neg_dr] * 15,
        "val_drift": [pos_dr] * 8 + [neg_dr] * 8,
        "val_records": splits["val_records"],
    }
    monkeypatch.setattr(tr, "_collect_dataset", lambda *a, **kw: padded_splits)
    monkeypatch.setattr(
        sys,
        "argv",
        ["train_pvc_plugins.py", "--datasets-dir", str(ds_dir), "--output-dir", str(out_dir), "--dbs", "mitdb"],
    )
    tr.main()

    assert "_trainer_closed_loop_eval" not in get_registered_plugins()["pvc_support"]
    assert not (out_dir / "lda_weights.cbor").exists()
    assert not (out_dir / "calibration_summary.cbor").exists()
    gbdt_loaded = GBDTPVCSupport.from_cbor(out_dir / "gbdt_weights.cbor")
    assert len(gbdt_loaded.trees) == 24
    assert cbor_loads(cbor_dumps({"k": [1, -2, 3.5, True, None, "ok"]})) == {"k": [1, -2, 3.5, True, None, "ok"]}
    assert (WEIGHTS_DIR / "gbdt_weights.cbor").is_file()

    cal = load_weights_file(out_dir / "calibration_summary.json")
    assert cal["val_records"] == 1
    for key in ("gbdt_val", "gbdt_closed_loop_val"):
        assert key in cal and "v_pp" in cal[key] and "v_se" in cal[key]
