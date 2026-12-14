#!/usr/bin/env python3
"""Bounded-memory Tier 1 (17-rec Canary), Tier 2 (185-rec 3-DB), and Tier 3 (419-rec 7-DB) QRS Ablation Runner.

Evaluates Repolaris QRS detection under exact Milestone 2 parity rules:
- Standard AAMI/WFDB beat annotation symbols (`NLRBAaJSVrFejnE/fQ?`) with `.atr` -> `.qrs` fallback.
- `evaluate_qrs_and_classification_ec57(..., match_window_ms=150.0, learning_period_sec=300.0, clip_to_ref_span=True)`.
- `stream_threshold_mb=12.0`: Format 16 (`iter_wfdb_chunks_format16`) & Format 212 (`wfdb.rdrecord` chunked slicing)
  with exact `analyze_ecg_stream(..., lead="auto")` lead voting and `int(0.20 * fs)` dedup.
- Tier 1 (`incartdb/I28`) and Tier 3 (all 75 `incartdb` records) run 12-lead inputs through full
  `analyze_ecg(..., multi_lead_signals=leads, auto_select_lead=True)` to actively gate 12-lead consensus and
  `auto_select_lead` cache sync.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import gc
import json
import resource
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import numpy as np
import wfdb

try:
    import psutil
except ImportError:  # pragma: no cover - fallback when packaging extra is absent
    psutil = None  # type: ignore[assignment]

from repolaris.benchmarks.ec57 import evaluate_qrs_and_classification_ec57
from repolaris.config import ECGConfig
from repolaris.detection.pipeline import (
    _condition_signal,
    _condition_signal_and_noise_flags,
    _sanitize_raw_signal,
    _select_secondary_lead_name,
    analyze_ecg,
    analyze_ecg_stream,
)
from repolaris.detection.qrs import detect_r_peaks
from repolaris.detection.sqi import rank_leads_two_stage
from repolaris.io.ecg_loader import load_ecg_dataset
from repolaris.io.wfdb_reader import deduplicate_lead_names, iter_wfdb_chunks_format16

WFDB_BEAT_SYMBOLS: frozenset[str] = frozenset("NLRBAaJSVrFejnE/fQ?")

NAMED_CANARIES: tuple[tuple[str, str], ...] = (
    ("incartdb", "I28"),
    ("mitdb", "100"),
    ("mitdb", "108"),
    ("qtdb", "sele0104"),
    ("edb", "e1301"),
    ("sddb", "41"),
    ("ltafdb", "103"),
    ("apnea-ecg", "a03"),
)

STRESS_CANARIES: tuple[tuple[str, str], ...] = (
    ("mitdb", "200"),
    ("mitdb", "203"),
    ("mitdb", "208"),
    ("ltdb", "14134"),
    ("qtdb", "sel103"),
    ("edb", "e0817"),
    ("sddb", "35"),
    ("ltafdb", "45"),
    ("ltafdb", "56"),
)

TIER1_CANARIES: tuple[tuple[str, str], ...] = NAMED_CANARIES + STRESS_CANARIES
TIER2_DBS: tuple[str, ...] = ("sddb", "ltafdb", "edb")
TIER3_DBS: tuple[str, ...] = ("mitdb", "incartdb", "edb", "ltafdb", "sddb", "ltdb", "qtdb")
PARITY_CHECK_RECORDS: frozenset[tuple[str, str]] = frozenset(
    {("incartdb", "I28"), ("edb", "e1301"), ("sddb", "41"), ("ltafdb", "103"), ("ltdb", "14134")}
)


def _current_rss_mb() -> float:
    if psutil is not None:
        return float(psutil.Process().memory_info().rss) / (1024.0 * 1024.0)
    with contextlib.suppress(OSError, ValueError):
        for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("VmRSS:"):
                return float(line.split()[1]) / 1024.0
    return _peak_process_rss_mb()


def _peak_process_rss_mb() -> float:
    return float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) / 1024.0


def _trim_memory() -> float:
    gc.collect()
    with contextlib.suppress(Exception):
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    return _current_rss_mb()


def _resolve_annotation_path(hea_path: Path) -> Path | None:
    """Resolves `.atr` first, falling back to `.qrs` (e.g. `apnea-ecg/a03`)."""
    atr = hea_path.with_suffix(".atr")
    if atr.is_file():
        return atr
    qrs = hea_path.with_suffix(".qrs")
    if qrs.is_file():
        return qrs
    return None


def _load_wfdb_beats(ann_path: Path) -> np.ndarray:
    ext = ann_path.suffix.lstrip(".")
    ann = wfdb.rdann(str(ann_path.with_suffix("")), ext)
    beats = [int(s) for s, sym in zip(ann.sample, ann.symbol, strict=False) if sym in WFDB_BEAT_SYMBOLS]
    return np.sort(np.asarray(beats, dtype=np.int64))


def _iter_wfdb_chunks_bounded(
    hea_path: Path,
    chunk_duration_sec: float = 300.0,
    overlap_sec: float = 5.0,
) -> Iterator[dict[str, Any]]:
    """Bounded-memory WFDB chunk generator for both Format 16 and Format 212."""
    fmt16_gen = iter_wfdb_chunks_format16(
        hea_path,
        lead_name_or_index="all",
        chunk_duration_sec=chunk_duration_sec,
        overlap_sec=overlap_sec,
    )
    if fmt16_gen is not None:
        yield from fmt16_gen
        return

    rec_base = str(hea_path.with_suffix(""))
    hdr = wfdb.rdheader(rec_base)
    fs = float(hdr.fs)
    total_samples = int(hdr.sig_len)
    lead_names = deduplicate_lead_names(list(hdr.sig_name or []))
    units = list(hdr.units or [])
    chunk_samples = max(1, int(round(chunk_duration_sec * fs)))
    overlap_samples = max(0, int(round(overlap_sec * fs)))
    meta = {
        "source_format": "wfdb",
        "record_name": hdr.record_name,
        "lead_names": lead_names,
        "mmap_backed": False,
        "true_streaming_wfdb": True,
    }
    read_rec = getattr(wfdb, "read_record", wfdb.rdrecord)

    core_start = 0
    chunk_idx = 0
    while core_start < total_samples:
        core_end = min(total_samples, core_start + chunk_samples)
        win_start = max(0, core_start - overlap_samples)
        win_end = min(total_samples, core_end + overlap_samples)
        rec = read_rec(rec_base, sampfrom=win_start, sampto=win_end)
        sig_chunk = rec.p_signal.T.astype(np.float32)
        for ch_idx, unit_val in enumerate(units):
            if ch_idx < sig_chunk.shape[0] and str(unit_val).strip().lower() == "uv":
                sig_chunk[ch_idx] /= 1000.0
        yield {
            "chunk_index": chunk_idx,
            "start_sample": win_start,
            "end_sample": win_end,
            "core_start_sample": core_start,
            "core_end_sample": core_end,
            "signal": sig_chunk,
            "fs": fs,
            "total_samples": total_samples,
            "metadata": meta,
        }
        del rec, sig_chunk
        core_start = core_end
        chunk_idx += 1


def _detect_chunk_qrs(
    raw_signal: np.ndarray,
    fs: float,
    cfg: ECGConfig,
    secondary_signal: np.ndarray | None = None,
) -> np.ndarray:
    """Runs the exact `analyze_ecg` single-lead conditioning + QRS detection path."""
    raw_s, is_flat = _sanitize_raw_signal(raw_signal)
    if is_flat:
        return np.array([], dtype=int)
    clean_s, hf_r = _condition_signal_and_noise_flags(raw_s, fs, cfg.filter_cfg)
    return detect_r_peaks(
        clean_s,
        fs,
        cfg.detection_cfg.refractory_period_ms,
        backend=cfg.detection_cfg.qrs_backend,
        t_wave_slope_ratio=cfg.detection_cfg.t_wave_slope_ratio,
        hf_ratios=hf_r,
        secondary_signal=secondary_signal,
    )


def _detect_record_qrs(
    db_name: str,
    hea_path: Path,
    *,
    stream_threshold_mb: float,
    multilead_consensus_if_6plus: bool,
    verify_parity: bool,
) -> tuple[np.ndarray, float, bool, float]:
    """Detects R-peaks for one record with bounded memory and optional full-pipeline parity assertion."""
    dat_size_mb = sum(
        p.stat().st_size for p in hea_path.parent.glob(f"{hea_path.stem}.*") if p.is_file()
    ) / (1024.0 * 1024.0)
    use_stream = dat_size_mb >= stream_threshold_mb

    hdr = wfdb.rdheader(str(hea_path.with_suffix("")))
    fs = float(hdr.fs)
    cfg = ECGConfig(sampling_rate=fs)

    if use_stream:
        active_lead_idx = 0
        lead_initialized = False
        consec_bad = 0
        consec_sup = 0
        lead_names: list[str] = []
        last_r = -1
        out_peaks: list[int] = []

        for ch in _iter_wfdb_chunks_bounded(hea_path, chunk_duration_sec=300.0, overlap_sec=5.0):
            actual_fs = float(ch["fs"])
            fs = actual_fs
            w_start = int(ch["start_sample"])
            core_start = int(ch["core_start_sample"])
            core_end = int(ch["core_end_sample"])
            sig_win = ch["signal"]
            meta = ch.get("metadata") or {}
            if not lead_names and isinstance(meta.get("lead_names"), list):
                lead_names = [str(n) for n in meta["lead_names"]]

            sec_clean: np.ndarray | None = None
            if isinstance(sig_win, np.ndarray) and sig_win.ndim == 2:
                n_ch_leads = sig_win.shape[0]
                if not lead_names or len(lead_names) != n_ch_leads:
                    lead_names = [f"Lead_{i + 1}" for i in range(n_ch_leads)]
                elif len(set(lead_names)) != len(lead_names):
                    lead_names = deduplicate_lead_names(lead_names)
                if active_lead_idx >= n_ch_leads:
                    active_lead_idx = 0

                cond_chunk = {
                    lead_names[i]: _condition_signal(sig_win[i].astype(np.float64), actual_fs, cfg.filter_cfg)
                    for i in range(n_ch_leads)
                }
                raw_chunk = {lead_names[i]: sig_win[i] for i in range(n_ch_leads)}
                chunk_vote = rank_leads_two_stage(raw_chunk, fs=actual_fs, conditioned_leads=cond_chunk)
                best_name = chunk_vote.get("recommended_lead")

                if not lead_initialized:
                    lead_initialized = True
                    init_target = (
                        best_name
                        if (chunk_vote["quorum_passed"] and best_name in lead_names)
                        else chunk_vote.get("fallback_lead")
                    )
                    if init_target in lead_names:
                        active_lead_idx = lead_names.index(init_target)
                else:
                    act_name = lead_names[active_lead_idx]
                    act_sqi = chunk_vote["per_lead"].get(act_name, {})
                    is_flat_sat = (
                        float(act_sqi.get("non_flat_ratio", 1.0)) < 0.80
                        or float(np.std(sig_win[active_lead_idx])) <= 1e-6
                    )
                    passed_act = bool(act_sqi.get("passed_absolute_gate", False))

                    if chunk_vote["quorum_passed"] and best_name in lead_names:
                        best_sqi = chunk_vote["per_lead"].get(best_name, {})
                        if is_flat_sat:
                            active_lead_idx = lead_names.index(best_name)
                            consec_bad = 0
                            consec_sup = 0
                        elif not passed_act:
                            consec_bad += 1
                            consec_sup = 0
                            if consec_bad >= 2:
                                active_lead_idx = lead_names.index(best_name)
                                consec_bad = 0
                        else:
                            consec_bad = 0
                            act_vi = float(act_sqi.get("voting_index", 0.0))
                            best_vi = float(best_sqi.get("voting_index", 0.0))
                            act_ksqi = float(act_sqi.get("ksqi", 0.0))
                            best_ksqi = float(best_sqi.get("ksqi", 0.0))
                            clearly_superior = best_name != act_name and (
                                (best_vi - act_vi >= 2.0 and best_ksqi > max(2.0, 2.0 * max(act_ksqi, 0.0)))
                                or (act_ksqi < 1.5 and best_ksqi >= 3.0)
                            )
                            if clearly_superior:
                                consec_sup += 1
                                if consec_sup >= 2:
                                    active_lead_idx = lead_names.index(best_name)
                                    consec_sup = 0
                            else:
                                consec_sup = 0
                    else:
                        consec_bad += 1
                        consec_sup = 0

                sig_1d = sig_win[active_lead_idx]
                if n_ch_leads >= 2:
                    sec_name = _select_secondary_lead_name(
                        lead_names,
                        lead_names[active_lead_idx],
                        chunk_vote.get("per_lead"),
                    )
                    if sec_name is not None:
                        sec_clean = cond_chunk.get(sec_name)
                del cond_chunk, raw_chunk, chunk_vote
            else:
                sig_1d = sig_win

            pks = _detect_chunk_qrs(sig_1d, actual_fs, cfg, secondary_signal=sec_clean)
            min_gap = int(0.20 * actual_fs)
            for p_local in pks:
                global_r = int(p_local) + w_start
                if core_start <= global_r < core_end:
                    if last_r >= 0 and (global_r - last_r) < min_gap:
                        continue
                    out_peaks.append(global_r)
                    last_r = global_r
            del sig_win, sig_1d, sec_clean, ch

        det_arr = np.asarray(out_peaks, dtype=np.int64)
        if verify_parity:
            prod_r = np.asarray(analyze_ecg_stream(str(hea_path), lead="auto")["r_peaks"], dtype=np.int64)
            if not np.array_equal(det_arr, prod_r):
                raise AssertionError(
                    f"Stream parity mismatch on {db_name}/{hea_path.stem}: {len(det_arr)} vs {len(prod_r)}"
                )
        return det_arr, fs, True, dat_size_mb

    leads, fs, _ = load_ecg_dataset(hea_path)
    first_sig = next(iter(leads.values()))
    if multilead_consensus_if_6plus and len(leads) >= 6:
        res = analyze_ecg(
            first_sig,
            fs=fs,
            config=cfg,
            multi_lead_signals=leads,
            lead_names=list(leads.keys()),
            auto_select_lead=True,
        )
        det_arr = np.asarray(res["r_peaks"], dtype=np.int64)
        del res, leads
        return det_arr, fs, False, dat_size_mb

    det_arr = np.asarray(_detect_chunk_qrs(first_sig, fs, cfg), dtype=np.int64)
    if verify_parity:
        prod_r = np.asarray(analyze_ecg(first_sig, fs=fs, config=cfg)["r_peaks"], dtype=np.int64)
        if not np.array_equal(det_arr, prod_r):
            raise AssertionError(
                f"Single-lead parity mismatch on {db_name}/{hea_path.stem}: {len(det_arr)} vs {len(prod_r)}"
            )
    del leads
    return det_arr, fs, False, dat_size_mb


def _find_record_hea(root: Path, db: str, rec_stem: str) -> Path:
    matches = sorted((root / db).rglob(f"{rec_stem}.hea"))
    if not matches:
        raise FileNotFoundError(f"Record header not found: {db}/{rec_stem}.hea under {root}")
    return matches[0]


def _evaluate_targets(
    targets: list[tuple[str, Path]],
    *,
    tier: int,
    stream_threshold_mb: float,
    learning_period_sec: float,
    verify_parity: bool,
) -> dict[str, Any]:
    t0 = time.time()
    records_out: list[dict[str, Any]] = []
    per_db_acc: dict[str, list[int]] = {}
    peak_post_gc_rss = 0.0

    for idx, (db, hea) in enumerate(targets, 1):
        ann_path = _resolve_annotation_path(hea)
        if ann_path is None:
            continue
        rec_t0 = time.time()
        ref_beats = _load_wfdb_beats(ann_path)
        do_parity = verify_parity and ((db, hea.stem) in PARITY_CHECK_RECORDS)
        det_arr, fs, streamed, dat_mb = _detect_record_qrs(
            db,
            hea,
            stream_threshold_mb=stream_threshold_mb,
            multilead_consensus_if_6plus=(tier in (1, 3)),
            verify_parity=do_parity,
        )
        ec = evaluate_qrs_and_classification_ec57(
            ref_beats,
            det_arr,
            fs=fs,
            match_window_ms=150.0,
            learning_period_sec=learning_period_sec,
            clip_to_ref_span=True,
        )
        rec_sec = time.time() - rec_t0
        post_gc_rss = _trim_memory()
        peak_post_gc_rss = max(peak_post_gc_rss, post_gc_rss)

        tp, fp, fn = int(ec["tp"]), int(ec["fp"]), int(ec["fn"])
        se = 100.0 * tp / max(tp + fn, 1)
        pp = 100.0 * tp / max(tp + fp, 1)
        rec_info = {
            "db": db,
            "record": hea.stem,
            "ann_ext": ann_path.suffix,
            "fs": fs,
            "dat_size_mb": round(dat_mb, 2),
            "streamed": streamed,
            "tp": tp,
            "fp": fp,
            "fn": fn,
            "se_pct": round(se, 3),
            "pp_pct": round(pp, 3),
            "elapsed_sec": round(rec_sec, 2),
            "post_gc_rss_mb": round(post_gc_rss, 2),
            "parity_verified": do_parity,
        }
        records_out.append(rec_info)
        acc = per_db_acc.setdefault(db, [0, 0, 0, 0])
        acc[0] += 1
        acc[1] += tp
        acc[2] += fp
        acc[3] += fn
        print(
            f"  [{idx:3d}/{len(targets)}] {db}/{hea.stem}: "
            f"TP={tp:7d} FP={fp:5d} FN={fn:5d} Se={se:6.2f}% +P={pp:6.2f}% "
            f"({rec_sec:5.1f}s, postGC={post_gc_rss:5.1f}MB"
            f"{', PARITY_OK' if do_parity else ''})",
            flush=True,
        )

    per_db: dict[str, dict[str, Any]] = {}
    for db, (n_rec, tp, fp, fn) in per_db_acc.items():
        per_db[db] = {
            "records": n_rec,
            "tp": tp,
            "fp": fp,
            "fn": fn,
            "se_pct": round(100.0 * tp / max(tp + fn, 1), 3),
            "pp_pct": round(100.0 * tp / max(tp + fp, 1), 3),
        }

    g_tp = sum(d["tp"] for d in per_db.values())
    g_fp = sum(d["fp"] for d in per_db.values())
    g_fn = sum(d["fn"] for d in per_db.values())
    g_se = 100.0 * g_tp / max(g_tp + g_fn, 1)
    g_pp = 100.0 * g_tp / max(g_tp + g_fp, 1)

    return {
        "tier": tier,
        "elapsed_sec": round(time.time() - t0, 2),
        "peak_process_rss_mb": round(_peak_process_rss_mb(), 2),
        "peak_post_gc_rss_mb": round(peak_post_gc_rss, 2),
        "per_db": per_db,
        "gross": {
            "records": len(records_out),
            "tp": g_tp,
            "fp": g_fp,
            "fn": g_fn,
            "se_pct": round(g_se, 3),
            "pp_pct": round(g_pp, 3),
        },
        "records": records_out,
    }


def _print_comparison(cur: dict[str, Any], base: dict[str, Any]) -> None:
    base_map = {(r["db"], r["record"]): r for r in base["records"]}
    named_set = set(NAMED_CANARIES)
    print("\n=== Comparison vs Baseline ===")
    named_regressions: list[str] = []
    for r in cur["records"]:
        key = (r["db"], r["record"])
        b = base_map.get(key)
        if b is None:
            continue
        d_se = r["se_pct"] - b["se_pct"]
        d_pp = r["pp_pct"] - b["pp_pct"]
        d_fp = r["fp"] - b["fp"]
        d_fn = r["fn"] - b["fn"]
        tag = "[NAMED]" if key in named_set else "[STRESS]"
        if key in named_set and (d_se < -0.05 or d_pp < -0.05):
            named_regressions.append(f"{r['db']}/{r['record']} (dSe={d_se:+.3f}pp, d+P={d_pp:+.3f}pp)")
        print(
            f"  {tag:8s} {r['db']}/{r['record']:10s}: "
            f"Se {b['se_pct']:6.3f}% -> {r['se_pct']:6.3f}% ({d_se:+6.3f}pp) | "
            f"+P {b['pp_pct']:6.3f}% -> {r['pp_pct']:6.3f}% ({d_pp:+6.3f}pp) | "
            f"dFP={d_fp:+6d} dFN={d_fn:+5d}"
        )

    cg, bg = cur["gross"], base["gross"]
    d_gse = cg["se_pct"] - bg["se_pct"]
    d_gpp = cg["pp_pct"] - bg["pp_pct"]
    se_spent = max(0.0, -d_gse)
    if se_spent <= 1e-9:
        ratio_str = "INF" if d_gpp > 0.0 else ("0.00:1" if d_gpp == 0.0 else "N/A")
    else:
        ratio_str = f"{d_gpp / se_spent:.2f}:1"
    print(
        f"\n  GROSS: Se {bg['se_pct']:.3f}% -> {cg['se_pct']:.3f}% ({d_gse:+.3f}pp) | "
        f"+P {bg['pp_pct']:.3f}% -> {cg['pp_pct']:.3f}% ({d_gpp:+.3f}pp) | "
        f"Trade-off={ratio_str} | Named regressions={len(named_regressions)}"
    )
    for reg in named_regressions:
        print(f"    REGRESSION: {reg}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Tier 1 / Tier 2 / Tier 3 QRS ablation benchmark runner.")
    parser.add_argument("--datasets-dir", default="repolaris_datasets")
    parser.add_argument("--tier", type=int, choices=(1, 2, 3), required=True)
    parser.add_argument("--stream-threshold-mb", type=float, default=12.0)
    parser.add_argument("--learning-period-sec", type=float, default=300.0)
    parser.add_argument("--verify-parity", action="store_true")
    parser.add_argument("--baseline-json", default=None)
    parser.add_argument("--out-json", default=None)
    args = parser.parse_args()

    root = Path(args.datasets_dir)
    if args.tier == 1:
        targets = [(db, _find_record_hea(root, db, rec)) for db, rec in TIER1_CANARIES]
    else:
        dbs_to_run = TIER2_DBS if args.tier == 2 else TIER3_DBS
        targets = []
        for db in dbs_to_run:
            for hea in sorted((root / db).rglob("*.hea")):
                if hea.with_suffix(".atr").is_file():
                    targets.append((db, hea))

    print(f"=== Running Tier {args.tier} QRS Ablation ({len(targets)} records) ===", flush=True)
    res = _evaluate_targets(
        targets,
        tier=args.tier,
        stream_threshold_mb=args.stream_threshold_mb,
        learning_period_sec=args.learning_period_sec,
        verify_parity=args.verify_parity,
    )

    g = res["gross"]
    print(
        f"\n=== Tier {args.tier} Summary ({g['records']} recs, {res['elapsed_sec']:.1f}s) ===\n"
        f"  Gross: TP={g['tp']:,} FP={g['fp']:,} FN={g['fn']:,} "
        f"Se={g['se_pct']:.3f}% +P={g['pp_pct']:.3f}%\n"
        f"  Peak process RSS={res['peak_process_rss_mb']:.2f} MB | "
        f"Peak post-GC RSS={res['peak_post_gc_rss_mb']:.2f} MB",
        flush=True,
    )
    for db, d in res["per_db"].items():
        print(
            f"  {db:10s} ({d['records']:2d} recs): TP={d['tp']:9,d} FP={d['fp']:7,d} FN={d['fn']:6,d} "
            f"Se={d['se_pct']:.3f}% +P={d['pp_pct']:.3f}%",
            flush=True,
        )

    if args.baseline_json:
        base = json.loads(Path(args.baseline_json).read_text(encoding="utf-8"))
        _print_comparison(res, base)

    if args.out_json:
        out_p = Path(args.out_json)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(res, indent=2), encoding="utf-8")
        print(f"Wrote JSON: {out_p}", flush=True)


if __name__ == "__main__":
    main()
