#!/usr/bin/env python3
"""Strict Inter-Patient Training & Threshold Calibration for Repolaris Stage 2 PVC Plugins.

Runs directly on the Vultr VPS (or any machine with PhysioNet WFDB databases) using
pure NumPy + Repolaris (zero scikit-learn / lightgbm dependencies).

Protocol (Zero Patient Leakage):
- MIT-BIH Arrhythmia (`mitdb`): Canonical de Chazal et al. (2004) DS1 (train) vs. DS2 (test),
  excluding paced records (102, 104, 107, 217).
- Additional databases (`incartdb`, `edb`, `ltafdb`, `sddb`, `ltdb`, `qtdb`): Deterministic
  record-level (patient-disjoint) 70% train / 30% validation split.
- Extracts exact `BeatContext` 24-D feature vectors from Stage 1 Hamilton OSEA template-miss
  candidates, matched 1-to-1 against AAMI EC57 reference annotations (+/-150 ms).
- Fits Pure-NumPy Gradient Boosted Decision Trees (`gbdt_weights.cbor`).
- Tunes precision-first `veto_threshold` and `promote_threshold` on the held-out validation
  split targeting H3 (V-class +P >= 95.0%) while maximizing V sensitivity.

Usage:
    python -m repolaris.plugins.trainer \\
        --datasets-dir /home/repolaris_benchmarks/datasets \\
        --output-dir /home/repolaris_benchmarks/pvc_weights \\
        --dbs mitdb incartdb edb \\
        --target-v-pp 95.0
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import time
from pathlib import Path

import numpy as np

from repolaris.detection.hamilton_classifier import HamiltonBeatClassifier
from repolaris.detection.pipeline import analyze_ecg
from repolaris.plugins.base import (
    FEATURE_NAMES,
    WEIGHTS_DIR,
    _clean_sqi_and_morph,
    _is_proposed_pvc,
    _OnlineNormalStats,
    _safe_float,
    beat_context_to_vector,
    save_weights_cbor,
)
from repolaris.plugins.gbdt import FlatDecisionTree, GBDTPVCSupport
from repolaris.io.ecg_loader import load_ecg_dataset
from repolaris.io.wfdb_reader import read_wfdb_annotations
from repolaris.plugins import (
    GLOBAL_PLUGIN_REGISTRY,
    BeatContext,
    PVCSupportDecision,
    register_pvc_support,
)

logger = logging.getLogger(__name__)

# de Chazal et al. (2004) IEEE TBME canonical inter-patient MIT-BIH split
MITDB_DS1_TRAIN: frozenset[str] = frozenset({
    "101", "106", "108", "109", "112", "114", "115", "116", "118", "119", "122",
    "124", "201", "203", "205", "207", "208", "209", "215", "220", "223", "230",
})
MITDB_DS2_TEST: frozenset[str] = frozenset({
    "100", "103", "105", "111", "113", "117", "121", "123", "200", "202", "210",
    "212", "213", "214", "219", "221", "222", "228", "231", "232", "233", "234",
})
MITDB_PACED_EXCLUDED: frozenset[str] = frozenset({"102", "104", "107", "217"})


def _record_is_train(db_name: str, rec_stem: str) -> bool | None:
    """Returns True for train, False for validation/test, or None to exclude."""
    if db_name == "mitdb":
        if rec_stem in MITDB_PACED_EXCLUDED:
            return None
        if rec_stem in MITDB_DS1_TRAIN:
            return True
        if rec_stem in MITDB_DS2_TEST:
            return False
        return None
    digest = hashlib.sha256(f"{db_name}/{rec_stem}".encode()).hexdigest()
    bucket = int(digest[:8], 16) % 10
    return bucket < 7


def _sigmoid_arr(z: np.ndarray) -> np.ndarray:
    z_clip = np.clip(z, -35.0, 35.0)
    return 1.0 / (1.0 + np.exp(-z_clip))


def _fit_regression_tree_flat(
    x: np.ndarray,
    grad: np.ndarray,
    hess: np.ndarray,
    max_depth: int = 3,
    min_leaf: int = 20,
    l2_reg: float = 2.0,
    n_quantiles: int = 16,
) -> FlatDecisionTree:
    """Fits a single exact-quantile Newton-step regression tree in pure NumPy."""
    features: list[int] = []
    thresholds: list[float] = []
    lefts: list[int] = []
    rights: list[int] = []
    values: list[float] = []

    def _build(indices: np.ndarray, depth: int) -> int:
        node_id = len(features)
        g_sum = float(np.sum(grad[indices]))
        h_sum = float(np.sum(hess[indices]))
        leaf_val = -g_sum / (h_sum + l2_reg)

        features.append(-1)
        thresholds.append(0.0)
        lefts.append(-1)
        rights.append(-1)
        values.append(float(np.clip(leaf_val, -2.5, 2.5)))

        if depth >= max_depth or len(indices) < 2 * min_leaf:
            return node_id

        parent_score = (g_sum * g_sum) / (h_sum + l2_reg)
        best_gain = 1e-4
        best_feat = -1
        best_thresh = 0.0
        best_left_mask: np.ndarray | None = None

        x_sub = x[indices]
        g_sub = grad[indices]
        h_sub = hess[indices]

        for f_idx in range(x.shape[1]):
            col = x_sub[:, f_idx]
            c_min = float(np.min(col))
            c_max = float(np.max(col))
            if c_max - c_min < 1e-9:
                continue
            cand_thresh = np.unique(np.quantile(col, np.linspace(0.05, 0.95, n_quantiles)))
            for th in cand_thresh:
                mask = col <= th
                n_l = int(np.sum(mask))
                n_r = len(indices) - n_l
                if n_l < min_leaf or n_r < min_leaf:
                    continue
                gl = float(np.sum(g_sub[mask]))
                hl = float(np.sum(h_sub[mask]))
                gr = g_sum - gl
                hr = h_sum - hl
                gain = 0.5 * ((gl * gl) / (hl + l2_reg) + (gr * gr) / (hr + l2_reg) - parent_score)
                if gain > best_gain:
                    best_gain = gain
                    best_feat = f_idx
                    best_thresh = float(th)
                    best_left_mask = mask

        if best_feat < 0 or best_left_mask is None:
            return node_id

        l_idx = indices[best_left_mask]
        r_idx = indices[~best_left_mask]
        l_child = _build(l_idx, depth + 1)
        r_child = _build(r_idx, depth + 1)
        features[node_id] = best_feat
        thresholds[node_id] = best_thresh
        lefts[node_id] = l_child
        rights[node_id] = r_child
        values[node_id] = 0.0
        return node_id

    _build(np.arange(len(x), dtype=np.int64), 0)
    return FlatDecisionTree(
        feature=tuple(features),
        threshold=tuple(thresholds),
        left=tuple(lefts),
        right=tuple(rights),
        value=tuple(values),
    )


def _fit_gbdt(
    x_train: np.ndarray,
    y_train: np.ndarray,
    n_trees: int = 24,
    max_depth: int = 3,
    learning_rate: float = 0.15,
    min_leaf: int = 25,
) -> tuple[list[FlatDecisionTree], float]:
    """Fits a binary log-loss GBDT ensemble using pure-NumPy Newton boosting."""
    pos_rate = float(np.clip(np.mean(y_train), 1e-4, 1.0 - 1e-4))
    base_score = math.log(pos_rate / (1.0 - pos_rate))
    scores = np.full(len(y_train), base_score, dtype=np.float64)
    trees: list[FlatDecisionTree] = []

    for _ in range(n_trees):
        probs = _sigmoid_arr(scores)
        grad = probs - y_train
        hess = np.maximum(probs * (1.0 - probs), 1e-4)
        tree = _fit_regression_tree_flat(
            x_train,
            grad,
            hess,
            max_depth=max_depth,
            min_leaf=min_leaf,
        )
        trees.append(tree)
        for i in range(len(x_train)):
            scores[i] += learning_rate * tree.predict(x_train[i])
    return trees, base_score


def _apply_online_drift_adjustment(
    logits: np.ndarray,
    drift_states: list[tuple[bool, float, bool, float, bool]],
    *,
    drift_z_veto: float = 1.30,
) -> np.ndarray:
    """Applies exact runtime _OnlineNormalStats QRS-drift logit adjustments for GBDT."""
    adj = np.array(logits, dtype=np.float64, copy=True)
    if not drift_states:
        return adj
    if len(drift_states) != len(adj):
        raise ValueError(
            f"drift_states length ({len(drift_states)}) must match logits length ({len(adj)})."
        )
    for i, (has_stats, z_qrs, pol_flip, _b_corr, _can_prom) in enumerate(drift_states):
        if has_stats and z_qrs < drift_z_veto and not pol_flip:
            adj[i] -= 0.80 * max(0.0, drift_z_veto - z_qrs)
    return adj


def _tune_thresholds(
    probs: np.ndarray,
    proposed_pvc: np.ndarray,
    y_true: np.ndarray,
    target_pp: float = 0.95,
    can_promote: np.ndarray | None = None,
) -> tuple[float, float, dict[str, float]]:
    """Grid-searches precision-first (veto_threshold, promote_threshold) for H3 V-+P >= target_pp.

    Tie-breaking is strictly lexicographic:
    - When pp >= target_pp: maximize (se, pp, promote_threshold, veto_threshold).
    - When pp < target_pp:  maximize (pp, se, promote_threshold, veto_threshold).
    """
    n = len(probs)
    if len(proposed_pvc) != n or len(y_true) != n:
        raise ValueError(
            f"Input length mismatch: probs={n}, proposed_pvc={len(proposed_pvc)}, y_true={len(y_true)}."
        )
    if can_promote is not None and len(can_promote) != n:
        raise ValueError(f"can_promote length ({len(can_promote)}) must match probs length ({n}).")

    empty_stats: dict[str, float] = {"v_pp": 0.0, "v_se": 0.0, "v_tp": 0, "v_fp": 0, "v_fn": 0}
    if n == 0:
        return 0.55, 0.90, empty_stats

    best_veto = 0.55
    best_promote = 0.90
    best_key: tuple[float, float, float, float, float] | None = None
    best_stats = empty_stats
    prom_mask = np.ones(n, dtype=bool) if can_promote is None else np.asarray(can_promote, dtype=bool)

    for veto_th in np.linspace(0.35, 0.92, 24):
        for prom_th in np.linspace(max(veto_th + 0.05, 0.70), 0.98, 12):
            pred = np.where(proposed_pvc, probs >= veto_th, prom_mask & (probs >= prom_th))
            tp = int(np.sum(pred & (y_true == 1)))
            fp = int(np.sum(pred & (y_true == 0)))
            fn = int(np.sum((~pred) & (y_true == 1)))
            pp = tp / max(tp + fp, 1)
            se = tp / max(tp + fn, 1)
            meets = 1.0 if pp >= target_pp else 0.0
            key = (
                meets,
                se if meets > 0 else pp,
                pp if meets > 0 else se,
                float(prom_th),
                float(veto_th),
            )
            if best_key is None or key > best_key:
                best_key = key
                best_veto = float(veto_th)
                best_promote = float(prom_th)
                best_stats = {"v_pp": pp * 100.0, "v_se": se * 100.0, "v_tp": tp, "v_fp": fp, "v_fn": fn}

    return best_veto, best_promote, best_stats


def _evaluate_closed_loop_records(
    val_records: list[tuple[np.ndarray, float, np.ndarray, np.ndarray, dict[int, str]]],
    plugin_factory: object,
) -> dict[str, float]:
    """Runs a closed-loop HamiltonBeatClassifier pass on validation records for full-recording AAMI V metrics."""
    if not val_records:
        return {"v_pp": 0.0, "v_se": 0.0, "v_tp": 0, "v_fp": 0, "v_fn": 0}

    eval_name = "_trainer_closed_loop_eval"
    GLOBAL_PLUGIN_REGISTRY.register_pvc_support(eval_name, plugin_factory)
    tp = fp = fn = 0
    try:
        for clean_sig, fs, pred_peaks, q_ons, pred_to_ref_cls in val_records:
            clf = HamiltonBeatClassifier(fs=fs, pvc_support=eval_name)
            classified_beats, _ = clf.classify_recording(clean_sig, pred_peaks, q_onsets=q_ons)
            for idx, ref_cls in pred_to_ref_cls.items():
                if idx >= len(classified_beats):
                    continue
                pred_v = _is_proposed_pvc(classified_beats[idx].beat_class.value)
                true_v = ref_cls == "V"
                if pred_v and true_v:
                    tp += 1
                elif pred_v and not true_v:
                    fp += 1
                elif (not pred_v) and true_v:
                    fn += 1
    finally:
        GLOBAL_PLUGIN_REGISTRY.unregister_pvc_support(eval_name)

    pp = tp / max(tp + fp, 1)
    se = tp / max(tp + fn, 1)
    return {"v_pp": pp * 100.0, "v_se": se * 100.0, "v_tp": tp, "v_fp": fp, "v_fn": fn}


def _collect_dataset(
    datasets_dir: Path,
    dbs: list[str],
    max_records_per_db: int | None = None,
) -> dict[str, list]:
    """Runs Stage 1 Hamilton OSEA with a collector probe to gather (vec, y_is_v, proposed_pvc) and online drift states."""
    collected_entries: list[tuple[BeatContext, tuple[bool, float, bool, float, bool]]] = []
    normal_stats = _OnlineNormalStats()
    probe_name = "_trainer_probe"

    @register_pvc_support(probe_name)
    class _Probe:
        def on_reset(self) -> None:
            normal_stats.reset()
            collected_entries.clear()

        def on_normal_beat(self, ctx: BeatContext) -> None:
            normal_stats.update(ctx)

        def evaluate(self, ctx: BeatContext) -> PVCSupportDecision:
            has_norm = normal_stats.count >= 8
            z_qrs = (
                float(normal_stats.qrs_zscore(_safe_float(ctx.qrs_dur_ms, normal_stats.qrs_mean)))
                if has_norm
                else 0.0
            )
            b_corr = _safe_float(ctx.best_corr, 1.0)
            clean_sqi_72, morph_72 = _clean_sqi_and_morph(ctx, corr_max=0.72)
            drift_state = (has_norm, z_qrs, bool(ctx.polarity_flipped), b_corr, bool(clean_sqi_72 and morph_72))

            collected_entries.append((ctx, drift_state))
            return PVCSupportDecision("KEEP")

    splits: dict[str, list] = {
        "train": [],
        "val": [],
        "train_drift": [],
        "val_drift": [],
        "val_records": [],
    }

    try:
        for db in dbs:
            db_dir = datasets_dir / db
            if not db_dir.is_dir():
                logger.warning("Database directory not found: %s", db_dir)
                continue
            hea_files = sorted(db_dir.rglob("*.hea"))
            if max_records_per_db is not None:
                hea_files = hea_files[:max_records_per_db]

            for hea in hea_files:
                stem = hea.stem
                is_train = _record_is_train(db, stem)
                if is_train is None:
                    continue
                ann_path = hea.with_suffix(".atr")
                if not ann_path.is_file():
                    continue

                try:
                    leads, fs, _ = load_ecg_dataset(hea)
                    if not leads:
                        continue
                    sig = next(iter(leads.values()))
                    ref = read_wfdb_annotations(ann_path)
                    res = analyze_ecg(sig, fs=fs, pvc_support="none")
                    beats = res.get("beats", [])
                    pred_peaks = [int(b["r_peak_sample"]) for b in beats]
                    if not pred_peaks or len(ref["r_peaks"]) == 0:
                        continue

                    # 1-to-1 +/-150 ms nearest reference beat matching
                    ref_arr = np.asarray(ref["r_peaks"], dtype=np.int64)
                    tol = int(round(0.150 * fs))
                    pred_to_ref_cls: dict[int, str] = {}
                    used_ref: set[int] = set()
                    for p_i, p_s in enumerate(pred_peaks):
                        pos = int(np.searchsorted(ref_arr, p_s))
                        best_r = -1
                        best_d = tol + 1
                        for cand in (pos - 1, pos):
                            if 0 <= cand < len(ref_arr) and cand not in used_ref:
                                d = abs(int(ref_arr[cand]) - p_s)
                                if d <= tol and d < best_d:
                                    best_d = d
                                    best_r = cand
                        if best_r >= 0:
                            used_ref.add(best_r)
                            pred_to_ref_cls[p_i] = str(ref["aami_classes"][best_r])

                    bucket_key = "train" if is_train else "val"
                    drift_key = f"{bucket_key}_drift"
                    clf = HamiltonBeatClassifier(fs=fs, pvc_support=probe_name)
                    collected_entries.clear()
                    q_ons = np.array(
                        [int(b.get("q_onset_sample", max(0, int(b["r_peak_sample"]) - int(0.04 * fs)))) for b in beats],
                        dtype=np.int64,
                    )
                    peaks_arr = np.asarray(pred_peaks, dtype=np.int64)
                    clf.classify_recording(
                        res["clean_signal"],
                        peaks_arr,
                        q_onsets=q_ons,
                    )
                    if not is_train:
                        splits["val_records"].append(
                            (
                                np.asarray(res["clean_signal"], dtype=np.float32),
                                float(fs),
                                peaks_arr,
                                q_ons,
                                pred_to_ref_cls,
                            )
                        )
                    for ctx, drift_state in collected_entries:
                        c_idx = ctx.beat_index
                        if c_idx not in pred_to_ref_cls:
                            continue
                        y_is_v = 1 if pred_to_ref_cls[c_idx] == "V" else 0
                        vec = beat_context_to_vector(ctx)
                        splits[bucket_key].append((vec, y_is_v, _is_proposed_pvc(ctx.proposed_class)))
                        splits[drift_key].append(drift_state)
                except Exception as exc:
                    logger.warning("Skipped %s/%s: %s", db, stem, exc)
    finally:
        GLOBAL_PLUGIN_REGISTRY.unregister_pvc_support(probe_name)

    return splits


def main() -> None:
    parser = argparse.ArgumentParser(description="Train & calibrate Repolaris Stage 2 PVC plugins on inter-patient splits.")
    parser.add_argument("--datasets-dir", required=True, help="Root directory containing PhysioNet WFDB folders (mitdb, incartdb, edb, ...)")
    parser.add_argument("--output-dir", default=str(WEIGHTS_DIR), help="Output directory for calibrated CBOR weight files (default: package weights/ folder)")
    parser.add_argument("--dbs", nargs="+", default=["mitdb", "incartdb", "edb"], help="Database folder names to include")
    parser.add_argument("--target-v-pp", type=float, default=95.0, help="Target V-class positive predictivity (%%) for H3 threshold tuning")
    parser.add_argument("--max-records-per-db", type=int, default=None, help="Optional cap per database for quick smoke tests")
    args = parser.parse_args()

    t0 = time.time()
    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    print(f"Collecting inter-patient Stage 1 candidate beats from {args.dbs}...")
    splits = _collect_dataset(Path(args.datasets_dir), args.dbs, max_records_per_db=args.max_records_per_db)
    train_rows = splits["train"]
    val_rows = splits["val"]
    print(f"Collected {len(train_rows)} train candidates, {len(val_rows)} val candidates in {time.time() - t0:.1f}s.")
    if len(train_rows) < 20 or len(val_rows) < 10:
        raise SystemExit("Insufficient candidate samples collected; verify --datasets-dir and WFDB .hea/.atr files.")

    x_tr = np.stack([r[0] for r in train_rows])
    y_tr = np.array([r[1] for r in train_rows], dtype=np.float64)
    x_va = np.stack([r[0] for r in val_rows])
    y_va = np.array([r[1] for r in val_rows], dtype=np.int64)
    prop_va = np.array([r[2] for r in val_rows], dtype=bool)
    drift_va_states = splits.get("val_drift", [])
    can_promote_va = np.array([s[4] for s in drift_va_states], dtype=bool) if drift_va_states else None

    val_records = splits.get("val_records", [])

    target_pp = args.target_v_pp / 100.0

    # 1. Fit & export GBDT (with online normal-beat drift & promotion-guard parity)
    trees, base_score = _fit_gbdt(x_tr, y_tr, n_trees=24, max_depth=3, learning_rate=0.15, min_leaf=20)
    raw_va = np.full(len(x_va), base_score, dtype=np.float64)
    for tree in trees:
        for i in range(len(x_va)):
            raw_va[i] += 0.15 * tree.predict(x_va[i])
    adj_va_gbdt = _apply_online_drift_adjustment(
        raw_va,
        drift_va_states,
        drift_z_veto=1.30,
    )
    p_va_gbdt = _sigmoid_arr(adj_va_gbdt)
    v_th_g, p_th_g, stats_g = _tune_thresholds(
        p_va_gbdt,
        prop_va,
        y_va,
        target_pp=target_pp,
        can_promote=can_promote_va,
    )
    gbdt_model = GBDTPVCSupport(
        trees=trees,
        base_score=base_score,
        learning_rate=0.15,
        veto_threshold=v_th_g,
        promote_threshold=p_th_g,
        use_env=False,
    )
    gbdt_dict = gbdt_model.to_dict()
    save_weights_cbor(out_dir / "gbdt_weights.cbor", gbdt_dict)
    cl_gbdt = _evaluate_closed_loop_records(val_records, lambda: GBDTPVCSupport.from_dict(gbdt_dict))
    print(
        f"[GBDT] cand V_+P={stats_g['v_pp']:.2f}% V_Se={stats_g['v_se']:.2f}% | "
        f"closed-loop V_+P={cl_gbdt['v_pp']:.2f}% V_Se={cl_gbdt['v_se']:.2f}% "
        f"(veto={v_th_g:.2f}, prom={p_th_g:.2f})"
    )

    summary = {
        "feature_names": list(FEATURE_NAMES),
        "train_candidates": len(train_rows),
        "val_candidates": len(val_rows),
        "val_records": len(val_records),
        "open_loop_note": "gbdt_val is open-loop Stage-1 candidate metrics; gbdt_closed_loop_val is full-recording closed-loop AAMI V metrics.",
        "gbdt_val": stats_g,
        "gbdt_closed_loop_val": cl_gbdt,
    }
    (out_dir / "calibration_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(f"Saved calibrated weights to {out_dir}")


if __name__ == "__main__":
    main()
