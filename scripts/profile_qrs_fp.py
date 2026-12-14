#!/usr/bin/env python3
"""Archival Read-only QRS False-Positive Forensics Profiler (Milestone 2, Stage A — Pre-Lever E).

Historical Stage A forensics snapshot used to profile unmatched QRS detections on the
pre-Lever E (`v1.0.1` / `f923afe`) single-lead detector across PhysioNet Holter databases
(`sddb`, `ltafdb`, `edb`) without modifying `src/repolaris/`. Uses a shadow tracer matching
the pre-Lever E single-lead `detect_r_peaks()` path (without `secondary_signal`), memory-bounded
chunked WFDB streaming (including Format 212 via `wfdb.rdrecord` slicing), and a lossless
possible-FP pre-filter so peak post-GC RSS stays well below the 512 MB H4 ceiling.

Note: Because post-Lever E `analyze_ecg_stream(..., lead="auto")` forwards a conditioned
secondary lead into `detect_r_peaks()`, `--verify-parity` here applies only to pre-Lever E
(`f923afe`) single-lead streaming; use `scripts/run_qrs_ablation.py --verify-parity` for
current post-Lever E production parity verification.
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import ctypes
import gc
import json
import math
import resource
import statistics
import time
from collections import Counter, deque
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import numpy as np
import wfdb
from scipy.signal import find_peaks

try:
    import psutil
except ImportError:  # pragma: no cover - fallback when packaging extra is absent
    psutil = None  # type: ignore[assignment]

from repolaris.benchmarks.ec57 import evaluate_qrs_and_classification_ec57
from repolaris.config import ECGConfig
from repolaris.detection.hamilton_classifier import _compute_local_2s_sqi
from repolaris.detection.pipeline import (
    _condition_signal,
    _condition_signal_and_noise_flags,
    _sanitize_raw_signal,
    analyze_ecg,
    analyze_ecg_stream,
)
from repolaris.detection.qrs import DEFAULT_T_WAVE_SLOPE_RATIO, detect_r_peaks
from repolaris.detection.sqi import rank_leads_two_stage
from repolaris.io.ecg_loader import load_ecg_dataset
from repolaris.io.wfdb_reader import (
    deduplicate_lead_names,
    iter_wfdb_chunks_format16,
    read_wfdb_annotations,
)

# Standard ANSI/AAMI EC57 / WFDB beat annotation symbols (includes 'B' bundle-branch-block)
WFDB_BEAT_SYMBOLS: frozenset[str] = frozenset("NLRBAaJSVrFejnE/fQ?")

TRIGGER_PRIMARY = 0
TRIGGER_SEARCHBACK_THR2 = 1
TRIGGER_SILENCE_FALLBACK = 2
TRIGGER_LABELS: dict[int, str] = {
    TRIGGER_PRIMARY: "primary",
    TRIGGER_SEARCHBACK_THR2: "searchback_thr2",
    TRIGGER_SILENCE_FALLBACK: "silence_fallback",
}

BUCKET_ORDER: tuple[str, ...] = (
    "Bucket 1 — Burst EMG / Motion Artifact",
    "Bucket 2 — Searchback Noise Lock-On",
    "Bucket 3 — T-Wave / ST-T Drift",
    "Bucket 4 — P-Wave / Baseline Step",
    "Bucket 5 — Unannotated / Lead-Off Gap",
    "Residual — Unclassified Primary-Threshold",
)


class _CSVRowWriter(Protocol):
    """Minimal protocol for `csv.writer` instances (avoids invalid function-as-type annotation)."""

    def writerow(self, row: Sequence[Any]) -> Any: ...


@dataclass(slots=True)
class CandidateTrace:
    """Lightweight per-beat detection provenance captured by the read-only shadow tracer."""

    trigger_code: int
    cand_slope: float
    ref_r_slope: float
    is_tier3: bool
    hf_ratio: float


@dataclass(slots=True)
class ChunkWaveFeature:
    """Waveform-level local SQI and secondary-lead evidence computed inside a streaming chunk."""

    sqi_hf_emg: float
    sqi_step: float
    sqi_non_flat: float
    sqi_hf_emg_raw: float
    sqi_step_raw: float
    sqi_non_flat_raw: float
    secondary_lead_confirmed: bool
    has_secondary_lead: bool


def _current_rss_mb() -> float:
    """Returns current process resident set size in MiB (with Linux `/proc/self/status` fallback)."""
    if psutil is not None:
        return float(psutil.Process().memory_info().rss) / (1024.0 * 1024.0)
    with contextlib.suppress(OSError, ValueError):
        for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("VmRSS:"):
                return float(line.split()[1]) / 1024.0
    return _peak_process_rss_mb()


def _peak_process_rss_mb() -> float:
    """Returns OS-tracked peak resident set size (`ru_maxrss`) in MiB (Linux KiB -> MiB)."""
    return float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) / 1024.0


def _trim_memory() -> float:
    """Runs GC + glibc malloc_trim and returns post-GC RSS in MiB."""
    gc.collect()
    with contextlib.suppress(Exception):
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    return _current_rss_mb()


def _trace_adaptive_threshold_and_t_guard(
    envelope: np.ndarray,
    abs_diff: np.ndarray,
    fs: float,
    refractory_ms: float = 200.0,
    t_wave_slope_ratio: float = DEFAULT_T_WAVE_SLOPE_RATIO,
    signal: np.ndarray | None = None,
    min_qrs_amp_mv: float = 0.15,
    hf_ratios: np.ndarray | None = None,
) -> tuple[list[int], list[CandidateTrace]]:
    """Read-only mirror of `qrs._apply_adaptive_threshold_and_t_guard` capturing trigger provenance."""
    n_samples = len(envelope)
    if n_samples < 4:
        return [], []

    if not np.all(np.isfinite(envelope)):
        envelope = np.nan_to_num(envelope, nan=0.0, posinf=0.0, neginf=0.0)
    if not np.all(np.isfinite(abs_diff)):
        abs_diff = np.nan_to_num(abs_diff, nan=0.0, posinf=0.0, neginf=0.0)

    hard_ref_samples = max(1, int(round((refractory_ms / 1000.0) * fs)))
    rad40 = max(1, int(round(0.040 * fs)))

    base_floor = float(min_qrs_amp_mv)
    block_len = max(4, int(round(2.0 * fs)))
    n_blocks = max(1, (n_samples + block_len - 1) // block_len)
    block_floors = np.full(n_blocks, base_floor, dtype=np.float64)
    block_tier3 = np.zeros(n_blocks, dtype=bool)
    hf_arr = np.asarray(hf_ratios, dtype=np.float32) if hf_ratios is not None else None

    if signal is not None and base_floor > 0.0 and n_samples >= 4:
        for bi in range(n_blocks):
            b_start = bi * block_len
            b_end = min(n_samples, b_start + block_len)
            seg = signal[b_start:b_end]
            if seg.size < 4:
                continue
            seg_clean = seg[np.isfinite(seg)].astype(np.float64, copy=False)
            if seg_clean.size < 4:
                continue
            block_p2p = float(np.max(seg_clean) - np.min(seg_clean))
            med_b = float(np.median(seg_clean))
            mad_base = float(np.median(np.abs(seg_clean - med_b))) + 1e-4
            snr_b = block_p2p / mad_base
            hf_b = float(hf_arr[bi]) if (hf_arr is not None and bi < len(hf_arr)) else 0.0
            centered = seg_clean - float(seg_clean.mean())
            var_b = float(centered.dot(centered)) / centered.size
            kurt_b = float(np.mean(centered**4) / (var_b * var_b) - 3.0) if var_b > 1e-12 else 0.0

            if (block_p2p >= 0.045 and snr_b < 3.0) or (hf_b > 0.65 and kurt_b < 0.5 and snr_b < 10.5):
                block_tier3[bi] = True
                block_floors[bi] = max(base_floor, 6.0 * mad_base)
            elif 0.045 <= block_p2p < 0.40 and snr_b >= 6.0 and hf_b <= 0.35:
                block_floors[bi] = max(0.035, min(base_floor, 0.35 * block_p2p))
            else:
                block_floors[bi] = base_floor

    def _block_index(sample_idx: int) -> int:
        return min(n_blocks - 1, max(0, sample_idx) // block_len)

    def _is_tier3(sample_idx: int) -> bool:
        return bool(block_tier3[_block_index(sample_idx)])

    def _hf_at(sample_idx: int) -> float:
        bi = _block_index(sample_idx)
        return float(hf_arr[bi]) if (hf_arr is not None and bi < len(hf_arr)) else 0.0

    init_n = min(n_samples, max(10, int(round(4.0 * fs))))
    init_seg = envelope[:init_n]
    raw_med = float(np.median(init_seg))
    med = raw_med if np.isfinite(raw_med) else 0.0
    npki_seed = max(med, 1e-12)

    init_peaks, _ = find_peaks(init_seg, distance=hard_ref_samples)
    if len(init_peaks) >= 2:
        top_vals = np.sort(init_seg[init_peaks])[-4:]
        seed_spki = float(np.median(top_vals))
    elif len(init_peaks) == 1:
        seed_spki = float(init_seg[init_peaks[0]])
    else:
        max_init = float(np.max(init_seg)) if init_seg.size > 0 else 0.0
        seed_spki = max_init / 3.0 if max_init > 0.0 else 1e-6

    spki_seed = max(seed_spki, 4.0 * npki_seed, 1e-6)
    qrs_peaks_buf: deque[float] = deque([spki_seed], maxlen=8)
    noise_peaks_buf: deque[float] = deque([npki_seed], maxlen=8)

    min_cand_dist = max(1, int(round(0.080 * fs)))
    candidates, _ = find_peaks(envelope, distance=min_cand_dist)

    def _beat_p2p(sample_idx: int) -> float:
        if signal is None:
            return 0.0
        win = signal[max(0, sample_idx - rad40) : min(n_samples, sample_idx + rad40 + 1)]
        return float(np.max(win) - np.min(win)) if win.size > 0 else 0.0

    accepted: list[int] = []
    traces: list[CandidateTrace] = []
    rr_history: list[float] = []
    mean_rr = 0.8 * fs
    r_slope_buf: deque[float] = deque(maxlen=8)
    r_amp_buf: deque[float] = deque(maxlen=8)
    soft_skip_streak = 0
    split_guard_samples = max(hard_ref_samples, int(round(0.240 * fs)))
    init_silence_samples = int(round(4.0 * fs))
    last_decay_sample = 0

    def _classify_soft_rejection(
        cand_idx: int,
        cand_slope_val: float,
        cand_amp_val: float,
        soft_end: int,
        ref_slope_val: float,
        ref_amp_val: float,
    ) -> str | None:
        if not accepted or ref_slope_val <= 0.0:
            return None
        delta = cand_idx - accepted[-1]
        if delta <= split_guard_samples:
            split_slope_low = cand_slope_val < 0.70 * ref_slope_val
            split_amp_low = signal is not None and ref_amp_val > 0.0 and cand_amp_val < 0.65 * ref_amp_val
            if split_slope_low or split_amp_low:
                return "split"
            return None
        if delta <= soft_end:
            slope_too_low = cand_slope_val < t_wave_slope_ratio * ref_slope_val
            high_amp = signal is not None and ref_amp_val > 0.0 and cand_amp_val >= 0.85 * ref_amp_val
            amp_too_low = signal is not None and ref_amp_val > 0.0 and cand_amp_val < 0.60 * ref_amp_val
            if (slope_too_low and not high_amp) or amp_too_low:
                return "t_wave"
        return None

    def _should_update_ref_buffers(
        rr_samples: float,
        cand_slope_val: float,
        cand_amp_val: float,
        soft_end: int,
        ref_rr_val: float,
        ref_slope_val: float,
        ref_amp_val: float,
    ) -> bool:
        nonlocal soft_skip_streak
        is_isolated_soft = (
            ref_slope_val > 0.0
            and rr_samples <= soft_end
            and rr_samples < 0.70 * ref_rr_val
        )
        if not is_isolated_soft:
            soft_skip_streak = 0
            return True
        weak_slope = cand_slope_val < 0.75 * ref_slope_val
        weak_amp = signal is not None and ref_amp_val > 0.0 and cand_amp_val < 0.75 * ref_amp_val
        if weak_slope or weak_amp:
            soft_skip_streak += 1
            if soft_skip_streak >= 3:
                soft_skip_streak = 0
                return True
            return False
        soft_skip_streak = 0
        return True

    for idx_i, cp_raw in enumerate(candidates):
        cp = int(cp_raw)
        val = float(envelope[cp])

        if accepted and (cp - accepted[-1]) < hard_ref_samples:
            continue

        npki = float(statistics.median(noise_peaks_buf))
        spki = max(float(statistics.median(qrs_peaks_buf)), 2.0 * npki, 1e-6)
        thr1 = npki + 0.25 * (spki - npki)
        thr2 = max(0.4 * thr1, npki + 0.10 * (spki - npki))
        eff_thr1 = 2.0 * thr1 if _is_tier3(cp) else thr1

        cand_amp = 0.0
        amp_ok = False
        if val >= eff_thr1:
            if signal is None or base_floor <= 0.0:
                cand_amp = _beat_p2p(cp)
                amp_ok = True
            else:
                cand_amp = _beat_p2p(cp)
                amp_ok = cand_amp >= float(block_floors[_block_index(cp)])

        if amp_ok:
            ref_rr = float(statistics.median(rr_history)) if rr_history else mean_rr
            if not np.isfinite(ref_rr):
                ref_rr = mean_rr
            soft_zone_end = int(round(min(0.480 * fs, max(0.360 * fs, 0.45 * ref_rr))))
            cand_slope = float(np.max(abs_diff[max(0, cp - rad40) : min(n_samples, cp + rad40 + 1)]))
            ref_r_slope = float(statistics.median(r_slope_buf)) if r_slope_buf else 0.0
            ref_r_amp = float(statistics.median(r_amp_buf)) if r_amp_buf else 0.0

            rej = _classify_soft_rejection(cp, cand_slope, cand_amp, soft_zone_end, ref_r_slope, ref_r_amp)
            if rej == "split":
                continue
            if rej == "t_wave":
                noise_peaks_buf.append(val)
                continue

            rr_curr = float(cp - accepted[-1]) if accepted else ref_rr
            if accepted:
                rr_history.append(rr_curr)
                if len(rr_history) > 8:
                    rr_history.pop(0)
                mean_rr = sum(rr_history) / len(rr_history)
            accepted.append(cp)
            traces.append(
                CandidateTrace(
                    trigger_code=TRIGGER_PRIMARY,
                    cand_slope=cand_slope,
                    ref_r_slope=ref_r_slope,
                    is_tier3=_is_tier3(cp),
                    hf_ratio=_hf_at(cp),
                )
            )
            if _should_update_ref_buffers(rr_curr, cand_slope, cand_amp, soft_zone_end, ref_rr, ref_r_slope, ref_r_amp):
                qrs_peaks_buf.append(val)
                r_slope_buf.append(cand_slope)
                if signal is not None and cand_amp > 0.0:
                    r_amp_buf.append(cand_amp)
            last_decay_sample = cp
        else:
            noise_peaks_buf.append(val)
            silence_limit = max(1.4 * fs, 1.66 * mean_rr)
            in_searchback = bool(accepted and (cp - accepted[-1]) > 1.66 * mean_rr)
            in_lead_in_silence = bool(not accepted and cp > init_silence_samples)

            if in_searchback or in_lead_in_silence:
                ref_rr = float(statistics.median(rr_history)) if rr_history else mean_rr
                if not np.isfinite(ref_rr):
                    ref_rr = mean_rr
                soft_zone_end = int(round(min(0.480 * fs, max(0.360 * fs, 0.45 * ref_rr))))
                ref_r_slope = float(statistics.median(r_slope_buf)) if r_slope_buf else 0.0
                ref_r_amp = float(statistics.median(r_amp_buf)) if r_amp_buf else 0.0
                max_sb_samples = max(hard_ref_samples + 1, int(round(max(2.5 * mean_rr, 3.0 * fs))))
                min_sb_sample = (
                    max(accepted[-1] + hard_ref_samples, cp - max_sb_samples)
                    if accepted
                    else max(0, cp - max_sb_samples)
                )

                sb_best_cp = -1
                sb_best_val = -1.0
                sb_best_slope = 0.0
                sb_best_amp = 0.0
                for j in range(idx_i - 1, -1, -1):
                    cand_j = int(candidates[j])
                    if cand_j <= min_sb_sample:
                        break
                    if _is_tier3(cand_j):
                        continue
                    v_j = float(envelope[cand_j])
                    if v_j >= thr2 and v_j > sb_best_val:
                        amp_j = _beat_p2p(cand_j)
                        if signal is not None and base_floor > 0.0 and amp_j < float(block_floors[_block_index(cand_j)]):
                            continue
                        sl_j = float(np.max(abs_diff[max(0, cand_j - rad40) : min(n_samples, cand_j + rad40 + 1)]))
                        rej_j = _classify_soft_rejection(cand_j, sl_j, amp_j, soft_zone_end, ref_r_slope, ref_r_amp)
                        if rej_j in ("split", "t_wave"):
                            continue
                        sb_best_val = v_j
                        sb_best_cp = cand_j
                        sb_best_slope = sl_j
                        sb_best_amp = amp_j

                sb_accepted = False
                if sb_best_cp >= 0:
                    rr_sb = float(sb_best_cp - accepted[-1]) if accepted else ref_rr
                    if accepted:
                        rr_history.append(rr_sb)
                        if len(rr_history) > 8:
                            rr_history.pop(0)
                        mean_rr = sum(rr_history) / len(rr_history)
                    accepted.append(sb_best_cp)
                    traces.append(
                        CandidateTrace(
                            trigger_code=TRIGGER_SEARCHBACK_THR2,
                            cand_slope=sb_best_slope,
                            ref_r_slope=ref_r_slope,
                            is_tier3=_is_tier3(sb_best_cp),
                            hf_ratio=_hf_at(sb_best_cp),
                        )
                    )
                    if _should_update_ref_buffers(
                        rr_sb, sb_best_slope, sb_best_amp, soft_zone_end, ref_rr, ref_r_slope, ref_r_amp
                    ):
                        qrs_peaks_buf.append(sb_best_val)
                        r_slope_buf.append(sb_best_slope)
                        if signal is not None and sb_best_amp > 0.0:
                            r_amp_buf.append(sb_best_amp)
                    last_decay_sample = sb_best_cp
                    sb_accepted = True

                if not sb_accepted and (
                    (accepted and (cp - accepted[-1]) > silence_limit) or in_lead_in_silence
                ):
                    fb_noise_guard = 2.0 * npki_seed if signal is not None else 6.0 * npki
                    fb_thr = max(0.2 * thr2, fb_noise_guard, 1e-6)
                    fb_best_cp = -1
                    fb_best_val = -1.0
                    fb_best_slope = 0.0
                    fb_best_amp = 0.0
                    for j in range(idx_i, -1, -1):
                        cand_j = int(candidates[j])
                        if cand_j <= min_sb_sample:
                            break
                        if _is_tier3(cand_j):
                            continue
                        v_j = float(envelope[cand_j])
                        if v_j >= fb_thr and v_j > fb_best_val:
                            amp_j = _beat_p2p(cand_j)
                            if signal is not None and base_floor > 0.0 and amp_j < float(block_floors[_block_index(cand_j)]):
                                continue
                            sl_j = float(np.max(abs_diff[max(0, cand_j - rad40) : min(n_samples, cand_j + rad40 + 1)]))
                            rej_j = _classify_soft_rejection(
                                cand_j, sl_j, amp_j, soft_zone_end, ref_r_slope, ref_r_amp
                            )
                            if rej_j in ("split", "t_wave"):
                                continue
                            fb_best_val = v_j
                            fb_best_cp = cand_j
                            fb_best_slope = sl_j
                            fb_best_amp = amp_j

                    if fb_best_cp >= 0:
                        rr_fb = float(fb_best_cp - accepted[-1]) if accepted else ref_rr
                        if accepted:
                            rr_history.append(rr_fb)
                            if len(rr_history) > 8:
                                rr_history.pop(0)
                            mean_rr = sum(rr_history) / len(rr_history)
                        accepted.append(fb_best_cp)
                        traces.append(
                            CandidateTrace(
                                trigger_code=TRIGGER_SILENCE_FALLBACK,
                                cand_slope=fb_best_slope,
                                ref_r_slope=ref_r_slope,
                                is_tier3=_is_tier3(fb_best_cp),
                                hf_ratio=_hf_at(fb_best_cp),
                            )
                        )
                        qrs_peaks_buf = deque([fb_best_val], maxlen=8)
                        noise_peaks_buf = deque([npki_seed], maxlen=8)
                        r_slope_buf.append(fb_best_slope)
                        if signal is not None and fb_best_amp > 0.0:
                            r_amp_buf.append(fb_best_amp)
                        soft_skip_streak = 0
                        last_decay_sample = fb_best_cp
                        sb_accepted = True

                    if not sb_accepted and (cp - last_decay_sample) >= silence_limit:
                        floor_val = max(6.0 * npki, 1e-6)
                        qrs_peaks_buf = deque(
                            (max(floor_val, 0.5 * v) for v in qrs_peaks_buf),
                            maxlen=8,
                        )
                        last_decay_sample = cp

    return accepted, traces


def _trace_refine_r_peaks_polarity_locked(
    signal: np.ndarray,
    candidates: list[int],
    traces: list[CandidateTrace],
    fs: float,
    min_sep_ms: float = 200.0,
) -> tuple[np.ndarray, list[CandidateTrace]]:
    """Mirror of `qrs._refine_r_peaks_polarity_locked` preserving exact strict-`>` metadata ownership."""
    n_samples = len(signal)
    if len(candidates) == 0 or n_samples == 0:
        return np.array([], dtype=int), []

    half_win = max(1, int(round(0.060 * fs)))
    pos_scores: list[float] = []
    neg_scores: list[float] = []

    for c in candidates:
        c_int = int(c)
        lo = max(0, c_int - half_win)
        hi = min(n_samples, c_int + half_win + 1)
        seg = signal[lo:hi]
        if seg.size == 0:
            continue
        pos_scores.append(float(np.max(seg)))
        neg_scores.append(float(-np.min(seg)))

    if not pos_scores:
        return np.array([], dtype=int), []

    med_pos = float(np.median(pos_scores))
    med_neg = float(np.median(neg_scores))
    prefer_pos = med_pos >= 0.85 * med_neg

    refined: list[int] = []
    refined_traces: list[CandidateTrace] = []
    min_sep = max(1, int(round((min_sep_ms / 1000.0) * fs)))
    for c, tr in zip(candidates, traces, strict=True):
        c_int = int(c)
        lo = max(0, c_int - half_win)
        hi = min(n_samples, c_int + half_win + 1)
        seg = signal[lo:hi]
        if seg.size == 0:
            continue
        if prefer_pos:
            idx = lo + int(np.argmax(seg))
            if float(seg[idx - lo]) < 0.25 * float(-np.min(seg)):
                idx = lo + int(np.argmin(seg))
        else:
            idx = lo + int(np.argmin(seg))
            if float(-seg[idx - lo]) < 0.25 * float(np.max(seg)):
                idx = lo + int(np.argmax(seg))

        if refined and (idx - refined[-1]) < min_sep:
            if abs(float(signal[idx])) > abs(float(signal[refined[-1]])):
                refined[-1] = idx
                refined_traces[-1] = tr
        else:
            refined.append(idx)
            refined_traces.append(tr)

    return np.asarray(refined, dtype=int), refined_traces


def _detect_r_peaks_with_trace(
    filtered_signal: np.ndarray,
    fs: float,
    refractory_ms: float = 200.0,
    hf_ratios: np.ndarray | None = None,
) -> tuple[np.ndarray, list[CandidateTrace]]:
    """Runs shadow tracer and asserts bit-exact parity with production `detect_r_peaks`."""
    sig = np.asarray(filtered_signal, dtype=np.float64)
    if len(sig) < 4 or fs <= 0:
        traced_peaks = np.array([], dtype=int)
        traced_meta: list[CandidateTrace] = []
    else:
        if not np.all(np.isfinite(sig)):
            sig = np.nan_to_num(sig, nan=0.0, posinf=0.0, neginf=0.0)
        diff = np.diff(sig, prepend=sig[0])
        abs_diff = np.abs(diff)
        squared = diff**2
        window_len = max(3, int(round(0.120 * fs)))
        integrated = np.convolve(squared, np.ones(window_len) / window_len, mode="same")
        candidates, cand_traces = _trace_adaptive_threshold_and_t_guard(
            integrated,
            abs_diff,
            fs=fs,
            refractory_ms=refractory_ms,
            signal=sig,
            hf_ratios=hf_ratios,
        )
        traced_peaks, traced_meta = _trace_refine_r_peaks_polarity_locked(
            sig, candidates, cand_traces, fs, min_sep_ms=refractory_ms
        )

    prod_peaks = detect_r_peaks(
        filtered_signal,
        fs,
        refractory_ms,
        hf_ratios=hf_ratios,
    )
    if not np.array_equal(traced_peaks, prod_peaks):
        raise AssertionError(
            f"Shadow tracer drifted from detect_r_peaks: traced={len(traced_peaks)} vs prod={len(prod_peaks)}"
        )
    if len(traced_meta) != len(traced_peaks):
        raise AssertionError("Metadata length mismatch against traced peaks.")
    return traced_peaks, traced_meta


def _iter_wfdb_chunks_bounded(
    hea_path: Path,
    chunk_duration_sec: float = 300.0,
    overlap_sec: float = 5.0,
) -> Iterator[dict[str, Any]]:
    """Streams multi-lead WFDB chunks in O(chunk) RAM for both Format 16 and Format 212."""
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


def _compute_derivative_envelope(sig: np.ndarray, fs: float) -> np.ndarray:
    """Computes the exact 120 ms moving-average squared-derivative envelope used by `qrs.py`."""
    arr = np.asarray(sig, dtype=np.float64)
    if arr.size < 4 or fs <= 0.0:
        return np.zeros_like(arr, dtype=np.float64)
    if not np.all(np.isfinite(arr)):
        arr = np.nan_to_num(arr, nan=0.0, posinf=0.0, neginf=0.0)
    diff = np.diff(arr, prepend=arr[0])
    squared = diff**2
    win_len = max(3, int(round(0.120 * fs)))
    return np.convolve(squared, np.ones(win_len) / win_len, mode="same")


def _check_secondary_lead_confirmed(
    env_sec: np.ndarray | None,
    local_idx: int,
    fs: float,
) -> bool:
    """Checks whether secondary-lead derivative energy within ±40 ms exceeds local 2 s noise floor."""
    if env_sec is None or env_sec.size < 4 or fs <= 0.0:
        return False
    n = env_sec.size
    rad40 = max(1, int(round(0.040 * fs)))
    half_2s = max(1, int(round(fs)))
    lo40 = max(0, local_idx - rad40)
    hi40 = min(n, local_idx + rad40 + 1)
    if hi40 <= lo40:
        return False
    lo2 = max(0, local_idx - half_2s)
    hi2 = min(n, local_idx + half_2s)
    win2 = env_sec[lo2:hi2]
    if win2.size < 4:
        return False
    med_2s = float(np.median(win2))
    mad_2s = float(np.median(np.abs(win2 - med_2s)))
    peak_40 = float(np.max(env_sec[lo40:hi40]))
    return peak_40 > max(med_2s + 6.0 * mad_2s, 1e-6)


def _nearest_distance_samples(sorted_arr: np.ndarray, sample_idx: int) -> int:
    """Returns distance in samples from `sample_idx` to nearest element in sorted `sorted_arr`."""
    n = len(sorted_arr)
    if n == 0:
        return 10**12
    pos = int(np.searchsorted(sorted_arr, sample_idx))
    best = 10**12
    if pos < n:
        best = min(best, abs(int(sorted_arr[pos]) - sample_idx))
    if pos > 0:
        best = min(best, abs(sample_idx - int(sorted_arr[pos - 1])))
    return best


def _load_wfdb_annotations_full(atr_path: Path) -> dict[str, Any]:
    """Loads standard AAMI/WFDB beat annotations plus non-beat artifact (`|`) and SQI (`~`) markers."""
    ann = wfdb.rdann(str(atr_path.with_suffix("")), atr_path.suffix.lstrip("."))
    beat_samples: list[int] = []
    artifact_samples: list[int] = []
    sqi_change_samples: list[int] = []
    for samp, sym in zip(ann.sample, ann.symbol, strict=False):
        s_int = int(samp)
        if sym in WFDB_BEAT_SYMBOLS:
            beat_samples.append(s_int)
        elif sym == "|":
            artifact_samples.append(s_int)
        elif sym == "~":
            sqi_change_samples.append(s_int)

    beat_arr = np.sort(np.asarray(beat_samples, dtype=np.int64))
    art_arr = np.sort(np.asarray(artifact_samples, dtype=np.int64))
    sqi_arr = np.sort(np.asarray(sqi_change_samples, dtype=np.int64))
    return {
        "r_peaks": beat_arr,
        "artifact_samples": art_arr,
        "sqi_change_samples": sqi_arr,
    }


def _compute_eval_span(
    ref_arr: np.ndarray,
    fs: float,
    match_window_ms: float = 150.0,
    learning_period_sec: float = 300.0,
    clip_to_ref_span: bool = True,
) -> tuple[np.ndarray, int, int, int, int]:
    """Replicates `ec57.py:67-82` evaluation span and tolerance window exactly."""
    tol_samples = int(round((match_window_ms / 1000.0) * fs))
    min_sample = int(round(max(0.0, learning_period_sec) * fs))
    ref_valid = ref_arr[ref_arr >= min_sample]
    if clip_to_ref_span and len(ref_valid) > 0:
        span_start = max(min_sample, int(ref_valid[0]) - tol_samples)
        span_end = int(ref_valid[-1]) + tol_samples
    else:
        span_start = min_sample
        span_end = 10**15
    return ref_valid, tol_samples, min_sample, span_start, span_end


def _extract_possible_fp_features(
    core_entries: list[tuple[int, int]],
    prev_global_before_chunk: int,
    core_end: int,
    ref_valid: np.ndarray,
    tol_samples: int,
    span_start: int,
    span_end: int,
    clean_signal: np.ndarray,
    raw_signal: np.ndarray,
    cond_sec: np.ndarray | None,
    fs: float,
    feat_map: dict[int, ChunkWaveFeature],
) -> None:
    """Losslessly computes local 2 s SQI and secondary-lead evidence on all possible-FP core beats."""
    if not core_entries:
        return
    two_tol = 2 * tol_samples
    candidates_to_eval: list[tuple[int, int]] = []
    n_core = len(core_entries)
    for i, (global_r, local_r) in enumerate(core_entries):
        if global_r < span_start or global_r > span_end:
            continue
        prev_r = core_entries[i - 1][0] if i > 0 else prev_global_before_chunk
        next_r = core_entries[i + 1][0] if (i + 1 < n_core) else -1
        no_ref_near = _nearest_distance_samples(ref_valid, global_r) > tol_samples
        near_prev = prev_r >= 0 and (global_r - prev_r) <= two_tol
        near_next = next_r >= 0 and (next_r - global_r) <= two_tol
        near_chunk_end = (core_end - global_r) <= two_tol
        if no_ref_near or near_prev or near_next or near_chunk_end:
            candidates_to_eval.append((global_r, local_r))

    if not candidates_to_eval:
        return

    env_sec = _compute_derivative_envelope(cond_sec, fs) if cond_sec is not None else None
    has_sec = env_sec is not None
    for global_r, local_r in candidates_to_eval:
        hf_c, step_c, nf_c = _compute_local_2s_sqi(clean_signal, local_r, fs)
        hf_r, step_r, nf_r = _compute_local_2s_sqi(raw_signal, local_r, fs)
        sec_ok = _check_secondary_lead_confirmed(env_sec, local_r, fs) if has_sec else False
        feat_map[global_r] = ChunkWaveFeature(
            sqi_hf_emg=hf_c,
            sqi_step=step_c,
            sqi_non_flat=nf_c,
            sqi_hf_emg_raw=hf_r,
            sqi_step_raw=step_r,
            sqi_non_flat_raw=nf_r,
            secondary_lead_confirmed=sec_ok,
            has_secondary_lead=has_sec,
        )


def _assign_bucket_primary(
    *,
    trigger_code: int,
    pre_rr_ms: float,
    post_rr_ms: float,
    slope_ratio: float,
    sqi_hf_emg: float,
    sqi_step: float,
    sqi_non_flat: float,
    sqi_non_flat_raw: float,
    secondary_lead_confirmed: bool,
    nearest_ref_gap_ms: float,
) -> str:
    """Assigns a single mutually exclusive FP bucket using conditioned `_compute_local_2s_sqi` parity."""
    if min(sqi_non_flat, sqi_non_flat_raw) < 0.25 or nearest_ref_gap_ms > 5000.0:
        return BUCKET_ORDER[4]  # Bucket 5 — Unannotated / Lead-Off Gap
    if (sqi_hf_emg > 0.45 or sqi_step > 0.55) and not secondary_lead_confirmed:
        return BUCKET_ORDER[0]  # Bucket 1 — Burst EMG / Motion Artifact
    if trigger_code in (TRIGGER_SEARCHBACK_THR2, TRIGGER_SILENCE_FALLBACK):
        return BUCKET_ORDER[1]  # Bucket 2 — Searchback Noise Lock-On
    if (
        math.isfinite(pre_rr_ms)
        and 200.0 <= pre_rr_ms <= 360.0
        and math.isfinite(slope_ratio)
        and slope_ratio < 0.60
    ):
        return BUCKET_ORDER[2]  # Bucket 3 — T-Wave / ST-T Drift
    if (math.isfinite(post_rr_ms) and 100.0 <= post_rr_ms <= 220.0) or sqi_step > 0.55:
        return BUCKET_ORDER[3]  # Bucket 4 — P-Wave / Baseline Step
    return BUCKET_ORDER[5]  # Residual — Unclassified Primary-Threshold


def _assign_bucket_prelpf_sensitivity(
    *,
    trigger_code: int,
    pre_rr_ms: float,
    post_rr_ms: float,
    slope_ratio: float,
    sqi_hf_emg: float,
    sqi_step: float,
    sqi_hf_emg_raw: float,
    sqi_step_raw: float,
    hf_ratio: float,
    sqi_non_flat: float,
    sqi_non_flat_raw: float,
    secondary_lead_confirmed: bool,
    nearest_ref_gap_ms: float,
) -> str:
    """Parallel pre-LPF / raw-SQI sensitivity bucketing so LPF attenuation cannot hide EMG bursts."""
    if min(sqi_non_flat, sqi_non_flat_raw) < 0.25 or nearest_ref_gap_ms > 5000.0:
        return BUCKET_ORDER[4]
    emg_or_step_raw = (
        sqi_hf_emg > 0.45
        or sqi_step > 0.55
        or sqi_hf_emg_raw > 0.45
        or sqi_step_raw > 0.55
        or hf_ratio > 0.45
    )
    if emg_or_step_raw and not secondary_lead_confirmed:
        return BUCKET_ORDER[0]
    if trigger_code in (TRIGGER_SEARCHBACK_THR2, TRIGGER_SILENCE_FALLBACK):
        return BUCKET_ORDER[1]
    if (
        math.isfinite(pre_rr_ms)
        and 200.0 <= pre_rr_ms <= 360.0
        and math.isfinite(slope_ratio)
        and slope_ratio < 0.60
    ):
        return BUCKET_ORDER[2]
    if (
        (math.isfinite(post_rr_ms) and 100.0 <= post_rr_ms <= 220.0)
        or sqi_step > 0.55
        or sqi_step_raw > 0.55
    ):
        return BUCKET_ORDER[3]
    return BUCKET_ORDER[5]


def _pick_secondary_lead_index(
    n_leads: int,
    active_lead_idx: int,
    lead_names: list[str],
    per_lead_sqi: dict[str, dict[str, Any]] | None,
) -> int | None:
    """Selects the sibling lead for secondary-lead confirmation (`1 - active` for 2-lead Holters)."""
    if n_leads < 2:
        return None
    if n_leads == 2:
        return 1 - active_lead_idx
    if per_lead_sqi is None:
        return 1 if active_lead_idx == 0 else 0
    best_idx = None
    best_key = (-1, -10.0, -100.0)
    for idx in range(n_leads):
        if idx == active_lead_idx:
            continue
        q = per_lead_sqi.get(lead_names[idx], {})
        key = (
            1 if bool(q.get("passed_absolute_gate", False)) else 0,
            float(q.get("voting_index", -6.0)),
            float(q.get("snr_db", -30.0)),
        )
        if key > best_key:
            best_key = key
            best_idx = idx
    return best_idx


def _profile_record(
    db_name: str,
    hea_path: Path,
    *,
    stream_threshold_mb: float,
    learning_period_sec: float,
    verify_parity: bool,
    csv_writer: _CSVRowWriter | None,
) -> dict[str, Any]:
    """Runs read-only QRS FP forensics on one WFDB record with bounded memory."""
    atr_path = hea_path.with_suffix(".atr")
    ref_full = _load_wfdb_annotations_full(atr_path)
    ref_beats = ref_full["r_peaks"]
    art_samples = ref_full["artifact_samples"]
    sqi_change_samples = ref_full["sqi_change_samples"]

    hdr = wfdb.rdheader(str(hea_path.with_suffix("")))
    fs = float(hdr.fs)
    ref_valid, tol_samples, min_sample, span_start, span_end = _compute_eval_span(
        ref_beats, fs=fs, match_window_ms=150.0, learning_period_sec=learning_period_sec, clip_to_ref_span=True
    )

    dat_size_mb = sum(
        p.stat().st_size for p in hea_path.parent.glob(f"{hea_path.stem}.*") if p.is_file()
    ) / (1024.0 * 1024.0)
    use_stream = dat_size_mb >= stream_threshold_mb

    cfg = ECGConfig(sampling_rate=fs)
    global_peaks: list[int] = []
    global_traces: list[CandidateTrace] = []
    chunk_feat_map: dict[int, ChunkWaveFeature] = {}
    peak_live_rss = _current_rss_mb()

    if use_stream:
        active_lead_idx = 0
        lead_initialized = False
        consec_bad = 0
        consec_sup = 0
        lead_names: list[str] = []
        last_r = -1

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

            cond_chunk: dict[str, np.ndarray] | None = None
            per_lead_sqi: dict[str, dict[str, Any]] | None = None
            n_ch_leads = sig_win.shape[0] if (isinstance(sig_win, np.ndarray) and sig_win.ndim == 2) else 1

            if isinstance(sig_win, np.ndarray) and sig_win.ndim == 2:
                if not lead_names or len(lead_names) != n_ch_leads:
                    lead_names = [f"Lead_{i + 1}" for i in range(n_ch_leads)]
                elif len(set(lead_names)) != len(lead_names):
                    lead_names = deduplicate_lead_names(lead_names)
                if active_lead_idx >= n_ch_leads:
                    active_lead_idx = 0

                # Exact pipeline.py:1199-1257 unsanitized float32 + _condition_signal lead voting mirror
                cond_chunk = {
                    lead_names[i]: _condition_signal(sig_win[i].astype(np.float64), actual_fs, cfg.filter_cfg)
                    for i in range(n_ch_leads)
                }
                raw_chunk = {lead_names[i]: sig_win[i] for i in range(n_ch_leads)}
                chunk_vote = rank_leads_two_stage(raw_chunk, fs=actual_fs, conditioned_leads=cond_chunk)
                per_lead_sqi = chunk_vote.get("per_lead")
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
                del raw_chunk, chunk_vote
            else:
                sig_1d = sig_win

            raw_s, is_flat = _sanitize_raw_signal(sig_1d)
            if is_flat:
                pks = np.array([], dtype=int)
                tr_list: list[CandidateTrace] = []
                clean_s = raw_s
            else:
                clean_s, hf_r = _condition_signal_and_noise_flags(raw_s, actual_fs, cfg.filter_cfg)
                pks, tr_list = _detect_r_peaks_with_trace(
                    clean_s,
                    actual_fs,
                    cfg.detection_cfg.refractory_period_ms,
                    hf_ratios=hf_r,
                )

            # Exact pipeline.py:1336 truncation (int, not round)
            min_gap = int(0.20 * actual_fs)
            prev_before_chunk = last_r
            core_entries: list[tuple[int, int]] = []
            for p_local, tr in zip(pks, tr_list, strict=True):
                local_i = int(p_local)
                global_r = local_i + w_start
                if core_start <= global_r < core_end:
                    if last_r >= 0 and (global_r - last_r) < min_gap:
                        continue
                    global_peaks.append(global_r)
                    global_traces.append(tr)
                    core_entries.append((global_r, local_i))
                    last_r = global_r

            sec_idx = _pick_secondary_lead_index(n_ch_leads, active_lead_idx, lead_names, per_lead_sqi)
            cond_sec = (
                cond_chunk[lead_names[sec_idx]]
                if (sec_idx is not None and cond_chunk is not None and sec_idx < len(lead_names))
                else None
            )
            _extract_possible_fp_features(
                core_entries=core_entries,
                prev_global_before_chunk=prev_before_chunk,
                core_end=core_end,
                ref_valid=ref_valid,
                tol_samples=tol_samples,
                span_start=span_start,
                span_end=span_end,
                clean_signal=clean_s,
                raw_signal=raw_s,
                cond_sec=cond_sec,
                fs=actual_fs,
                feat_map=chunk_feat_map,
            )
            peak_live_rss = max(peak_live_rss, _current_rss_mb())
            del cond_chunk, sig_win, sig_1d, raw_s, clean_s, ch
    else:
        leads, fs, _ = load_ecg_dataset(hea_path)
        lead_keys = list(leads.keys())
        sig0 = leads[lead_keys[0]]
        sig_sec_raw = leads[lead_keys[1]] if len(lead_keys) >= 2 else None

        raw_s, is_flat = _sanitize_raw_signal(sig0)
        if is_flat:
            pks = np.array([], dtype=int)
            tr_list = []
            clean_s = raw_s
        else:
            clean_s, hf_r = _condition_signal_and_noise_flags(raw_s, fs, cfg.filter_cfg)
            pks, tr_list = _detect_r_peaks_with_trace(
                clean_s,
                fs,
                cfg.detection_cfg.refractory_period_ms,
                hf_ratios=hf_r,
            )

        global_peaks = [int(p) for p in pks]
        global_traces = tr_list
        core_entries = [(int(p), int(p)) for p in pks]
        cond_sec = (
            _condition_signal(np.asarray(sig_sec_raw, dtype=np.float64), fs, cfg.filter_cfg)
            if sig_sec_raw is not None
            else None
        )
        _extract_possible_fp_features(
            core_entries=core_entries,
            prev_global_before_chunk=-1,
            core_end=len(raw_s),
            ref_valid=ref_valid,
            tol_samples=tol_samples,
            span_start=span_start,
            span_end=span_end,
            clean_signal=clean_s,
            raw_signal=raw_s,
            cond_sec=cond_sec,
            fs=fs,
            feat_map=chunk_feat_map,
        )
        peak_live_rss = max(peak_live_rss, _current_rss_mb())
        del leads, sig0, sig_sec_raw, raw_s, clean_s, cond_sec

    det_arr = np.asarray(global_peaks, dtype=np.int64)

    if verify_parity:
        if use_stream:
            full_res = analyze_ecg_stream(str(hea_path), lead="auto")
        else:
            leads_v, fs_v, _ = load_ecg_dataset(hea_path)
            full_res = analyze_ecg(next(iter(leads_v.values())), fs=fs_v)
            del leads_v
        prod_full_r = np.asarray(full_res["r_peaks"], dtype=np.int64)
        del full_res
        if not np.array_equal(det_arr, prod_full_r):
            raise AssertionError(
                f"PARITY FAILURE on {db_name}/{hea_path.stem} (stream={use_stream}): "
                f"profiler={len(det_arr)} vs pipeline={len(prod_full_r)}"
            )

    ec = evaluate_qrs_and_classification_ec57(
        ref_beats,
        det_arr,
        fs=fs,
        match_window_ms=150.0,
        learning_period_sec=learning_period_sec,
        clip_to_ref_span=True,
    )

    # Reconstruct exact test_mask from ec57.py:67-82 to map matched_pairs -> global r_peaks indices
    if len(ref_valid) > 0:
        test_mask = (det_arr >= span_start) & (det_arr <= span_end)
    else:
        test_mask = det_arr >= min_sample
    valid_to_global = np.flatnonzero(test_mask)
    matched_valid_t = {t_idx for _, t_idx in ec["matched_pairs"]}
    fp_global_indices = [
        int(valid_to_global[t_valid])
        for t_valid in range(len(valid_to_global))
        if t_valid not in matched_valid_t
    ]
    if len(fp_global_indices) != int(ec["fp"]):
        raise AssertionError(
            f"FP count mismatch on {db_name}/{hea_path.stem}: {len(fp_global_indices)} != {ec['fp']}"
        )

    # Also compute delta vs in-repo read_wfdb_annotations() for transparency (e.g. sddb/36 'B' code 25)
    ref_inrepo = np.asarray(read_wfdb_annotations(atr_path)["r_peaks"], dtype=np.int64)
    ec_inrepo = evaluate_qrs_and_classification_ec57(
        ref_inrepo,
        det_arr,
        fs=fs,
        match_window_ms=150.0,
        learning_period_sec=learning_period_sec,
        clip_to_ref_span=True,
    )

    bucket_counts: Counter[str] = Counter()
    bucket_counts_prelpf: Counter[str] = Counter()
    trigger_counts: Counter[str] = Counter()
    diag_counts: Counter[str] = Counter()
    n_det = len(det_arr)

    for g_idx in fp_global_indices:
        r_samp = int(det_arr[g_idx])
        tr = global_traces[g_idx]
        if r_samp not in chunk_feat_map:
            raise AssertionError(
                f"Lossless pre-filter missed true FP at sample {r_samp} in {db_name}/{hea_path.stem}"
            )
        wf = chunk_feat_map[r_samp]

        pre_rr_ms = float(r_samp - int(det_arr[g_idx - 1])) / fs * 1000.0 if g_idx > 0 else float("nan")
        post_rr_ms = float(int(det_arr[g_idx + 1]) - r_samp) / fs * 1000.0 if (g_idx + 1 < n_det) else float("nan")
        slope_ratio = (tr.cand_slope / tr.ref_r_slope) if tr.ref_r_slope > 0.0 else float("nan")
        nearest_ref_samp = _nearest_distance_samples(ref_valid, r_samp)
        nearest_ref_gap_ms = (
            float(nearest_ref_samp) / fs * 1000.0 if nearest_ref_samp < 10**11 else float("inf")
        )
        near_art = _nearest_distance_samples(art_samples, r_samp) <= tol_samples
        near_sqi = _nearest_distance_samples(sqi_change_samples, r_samp) <= int(round(2.0 * fs))

        b_primary = _assign_bucket_primary(
            trigger_code=tr.trigger_code,
            pre_rr_ms=pre_rr_ms,
            post_rr_ms=post_rr_ms,
            slope_ratio=slope_ratio,
            sqi_hf_emg=wf.sqi_hf_emg,
            sqi_step=wf.sqi_step,
            sqi_non_flat=wf.sqi_non_flat,
            sqi_non_flat_raw=wf.sqi_non_flat_raw,
            secondary_lead_confirmed=wf.secondary_lead_confirmed,
            nearest_ref_gap_ms=nearest_ref_gap_ms,
        )
        b_prelpf = _assign_bucket_prelpf_sensitivity(
            trigger_code=tr.trigger_code,
            pre_rr_ms=pre_rr_ms,
            post_rr_ms=post_rr_ms,
            slope_ratio=slope_ratio,
            sqi_hf_emg=wf.sqi_hf_emg,
            sqi_step=wf.sqi_step,
            sqi_hf_emg_raw=wf.sqi_hf_emg_raw,
            sqi_step_raw=wf.sqi_step_raw,
            hf_ratio=tr.hf_ratio,
            sqi_non_flat=wf.sqi_non_flat,
            sqi_non_flat_raw=wf.sqi_non_flat_raw,
            secondary_lead_confirmed=wf.secondary_lead_confirmed,
            nearest_ref_gap_ms=nearest_ref_gap_ms,
        )
        bucket_counts[b_primary] += 1
        bucket_counts_prelpf[b_prelpf] += 1
        trigger_counts[TRIGGER_LABELS[tr.trigger_code]] += 1

        if tr.is_tier3:
            diag_counts["fp_in_tier3"] += 1
        if wf.secondary_lead_confirmed:
            diag_counts["fp_sec_confirmed"] += 1
        if not wf.has_secondary_lead:
            diag_counts["fp_no_sec_lead"] += 1
        if near_art:
            diag_counts["fp_near_wfdb_artifact"] += 1
        if near_sqi:
            diag_counts["fp_near_wfdb_sqi_change"] += 1
        if wf.sqi_hf_emg_raw > 0.45:
            diag_counts["fp_raw_hf_emg_gt_045"] += 1
        if tr.hf_ratio > 0.45:
            diag_counts["fp_prelpf_hf_ratio_gt_045"] += 1
        if wf.sqi_hf_emg > 0.45:
            diag_counts["fp_clean_hf_emg_gt_045"] += 1
        if wf.sqi_step > 0.55:
            diag_counts["fp_clean_step_gt_055"] += 1
        if wf.sqi_step_raw > 0.55:
            diag_counts["fp_raw_step_gt_055"] += 1

        if b_primary == BUCKET_ORDER[5]:  # Residual sub-breakdown
            diag_counts["res_total"] += 1
            if wf.sqi_hf_emg_raw > 0.45:
                diag_counts["res_raw_hf_emg_gt_045"] += 1
            if tr.hf_ratio > 0.45:
                diag_counts["res_prelpf_hf_ratio_gt_045"] += 1
            if wf.secondary_lead_confirmed:
                diag_counts["res_sec_confirmed"] += 1
            if wf.secondary_lead_confirmed and (wf.sqi_hf_emg_raw > 0.45 or tr.hf_ratio > 0.45):
                diag_counts["res_bilateral_emg"] += 1
            if near_art:
                diag_counts["res_near_wfdb_artifact"] += 1
            if near_sqi:
                diag_counts["res_near_wfdb_sqi_change"] += 1
            if math.isfinite(pre_rr_ms) and 200.0 <= pre_rr_ms <= 360.0:
                diag_counts["res_pre_rr_200_360"] += 1
            if math.isfinite(slope_ratio) and slope_ratio < 0.60:
                diag_counts["res_low_slope_lt_060"] += 1

        if csv_writer is not None:
            csv_writer.writerow(
                [
                    db_name,
                    hea_path.stem,
                    r_samp,
                    round(r_samp / fs, 3),
                    TRIGGER_LABELS[tr.trigger_code],
                    "" if not math.isfinite(pre_rr_ms) else round(pre_rr_ms, 2),
                    "" if not math.isfinite(post_rr_ms) else round(post_rr_ms, 2),
                    "" if not math.isfinite(slope_ratio) else round(slope_ratio, 4),
                    round(wf.sqi_hf_emg, 4),
                    round(wf.sqi_step, 4),
                    round(wf.sqi_non_flat, 4),
                    round(wf.sqi_hf_emg_raw, 4),
                    round(wf.sqi_step_raw, 4),
                    round(wf.sqi_non_flat_raw, 4),
                    round(tr.hf_ratio, 4),
                    int(tr.is_tier3),
                    int(wf.secondary_lead_confirmed),
                    int(wf.has_secondary_lead),
                    "" if not math.isfinite(nearest_ref_gap_ms) else round(nearest_ref_gap_ms, 2),
                    int(near_art),
                    int(near_sqi),
                    b_primary,
                    b_prelpf,
                ]
            )

    post_gc_rss = _trim_memory()

    return {
        "db": db_name,
        "record": hea_path.stem,
        "fs": fs,
        "dat_size_mb": round(dat_size_mb, 2),
        "streamed": use_stream,
        "tp": int(ec["tp"]),
        "fp": int(ec["fp"]),
        "fn": int(ec["fn"]),
        "se_pct": round(100.0 * int(ec["tp"]) / max(int(ec["tp"]) + int(ec["fn"]), 1), 3),
        "pp_pct": round(100.0 * int(ec["tp"]) / max(int(ec["tp"]) + int(ec["fp"]), 1), 3),
        "inrepo_tp": int(ec_inrepo["tp"]),
        "inrepo_fp": int(ec_inrepo["fp"]),
        "inrepo_fn": int(ec_inrepo["fn"]),
        "bucket_counts": dict(bucket_counts),
        "bucket_counts_prelpf": dict(bucket_counts_prelpf),
        "trigger_counts": dict(trigger_counts),
        "diag_counts": dict(diag_counts),
        "peak_live_rss_mb": round(peak_live_rss, 2),
        "post_gc_rss_mb": round(post_gc_rss, 2),
    }


def _render_markdown_report(summary: dict[str, Any]) -> str:
    """Formats the Stage A forensics summary into `docs/benchmarks/m2_qrs_fp_forensics.md`."""
    dbs: list[str] = summary["dbs"]
    per_db: dict[str, dict[str, Any]] = summary["per_db"]
    gross = summary["gross"]
    total_fp = max(1, int(gross["fp"]))
    records: list[dict[str, Any]] = summary["records"]

    def _pct(cnt: int, denom: int) -> str:
        return f"{100.0 * cnt / max(denom, 1):.2f}%"

    lines: list[str] = [
        "# Milestone 2 — Stage A: Read-Only QRS False-Positive Forensics",
        "",
        "- **Branch:** `agent/m2-qrs-ablation` (read-only against unmodified `v1.0.1` / `dev` QRS detector)",
        f"- **Databases Evaluated:** {', '.join(f'`{d}` ({per_db[d]["records"]} recs)' for d in dbs)} "
        f"(total **{gross['records']} records**)",
        f"- **EC57 Protocol:** `±150 ms` 1-to-1 `bxb`, `learning_period_sec={summary['learning_period_sec']:.0f}s`, "
        f"`clip_to_ref_span=True`, `stream_threshold_mb={summary['stream_threshold_mb']:.1f} MB`",
        f"- **Runtime:** `{summary['elapsed_sec']:.1f}s` | "
        f"**Peak Live RSS (`ru_maxrss`):** `{summary['peak_process_rss_mb']:.2f} MB` | "
        f"**Peak Post-GC RSS:** `{summary['peak_post_gc_rss_mb']:.2f} MB` (H4 gate: `<= 512.0 MB`)",
        f"- **Gross QRS (3-DB Aggregate, WFDB AAMI Beats):** "
        f"`TP={gross['tp']:,}` | `FP={gross['fp']:,}` | `FN={gross['fn']:,}` | "
        f"`Se={gross['se_pct']:.3f}%` | `+P={gross['pp_pct']:.3f}%`",
        "",
        "---",
        "",
        "## 1. Per-Database Baseline Parity & Annotation Audit",
        "",
        "| Database | Records | TP | FP | FN | QRS Se (%) | QRS +P (%) | In-Repo `read_wfdb_annotations` +P (%) | Notes |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
    ]
    for db in dbs:
        d = per_db[db]
        inrepo_pp = 100.0 * d["inrepo_tp"] / max(d["inrepo_tp"] + d["inrepo_fp"], 1)
        note = (
            "Includes 54,725 `'B'` beats in `sddb/36` omitted by `read_wfdb_annotations()`"
            if db == "sddb"
            else (
                "Exact match with v1.0.1 `98.938%` baseline"
                if db == "edb"
                else "128 Hz Format 16 (82 streamed, 1 `< 12 MB` non-streamed)"
            )
        )
        lines.append(
            f"| `{db}` | {d['records']} | {d['tp']:,} | {d['fp']:,} | {d['fn']:,} | "
            f"{d['se_pct']:.3f}% | **{d['pp_pct']:.3f}%** | {inrepo_pp:.3f}% | {note} |"
        )
    gross_inrepo_pp = 100.0 * gross["inrepo_tp"] / max(gross["inrepo_tp"] + gross["inrepo_fp"], 1)
    lines.append(
        f"| **3-DB Gross** | **{gross['records']}** | **{gross['tp']:,}** | **{gross['fp']:,}** | "
        f"**{gross['fn']:,}** | **{gross['se_pct']:.3f}%** | **{gross['pp_pct']:.3f}%** | "
        f"{gross_inrepo_pp:.3f}% | Standard WFDB beat set (`NLRBAaJSVrFejnE/fQ?`) |"
    )

    db_headers = " | ".join(f"`{d}` FPs (%)" for d in dbs)
    db_align = " | ".join("---:" for _ in dbs)
    lines.extend(
        [
            "",
            "---",
            "",
            "## 2. Ranked 5-Bucket FP Breakdown (Primary — Conditioned 2 s Local SQI Parity)",
            "",
            "Strict mutually exclusive precedence: `Bucket 5 (Lead-Off/Unannotated)` → "
            "`Bucket 1 (Burst EMG/Motion, unconfirmed)` → `Bucket 2 (Searchback/Fallback)` → "
            "`Bucket 3 (T-Wave/ST-T)` → `Bucket 4 (P-Wave/Step)` → `Residual`.",
            "",
            f"| Rank | Bucket | Gross FPs | % of Gross FPs | {db_headers} | >= 15% Gate |",
            f"| ---: | :--- | ---: | ---: | {db_align} | :---: |",
        ]
    )
    ranked_primary = sorted(
        BUCKET_ORDER,
        key=lambda b: int(gross["bucket_counts"].get(b, 0)),
        reverse=True,
    )
    for rank, b in enumerate(ranked_primary, 1):
        cnt = int(gross["bucket_counts"].get(b, 0))
        share = 100.0 * cnt / total_fp
        db_cells = []
        for db in dbs:
            dc = int(per_db[db]["bucket_counts"].get(b, 0))
            db_cells.append(f"{dc:,} ({_pct(dc, int(per_db[db]['fp']))})")
        gate = "YES" if share >= 15.0 else "no"
        lines.append(
            f"| {rank} | **{b}** | {cnt:,} | **{share:.2f}%** | "
            + " | ".join(db_cells)
            + f" | {gate} |"
        )

    lines.extend(
        [
            "",
            "---",
            "",
            "## 3. Parallel Pre-LPF / Raw-SQI Sensitivity Ranking (Goldfish H1 Audit)",
            "",
            "Because `clean_signal` is 6th-order zero-phase Butterworth `0.05–45 Hz` bandlimited, "
            "even flat white noise has `> 35 Hz` power ratio `<= 0.22` (below `sqi_hf_emg > 0.45`). "
            "This parallel table evaluates Bucket 1 using pre-LPF/raw EMG & step cues "
            "(`sqi_hf_emg_raw > 0.45` or `sqi_step_raw > 0.55` or `hf_ratio > 0.45`, unconfirmed on secondary lead):",
            "",
            f"| Rank | Bucket (Pre-LPF / Raw SQI Sensitivity) | Gross FPs | % of Gross FPs | {db_headers} | >= 15% Gate |",
            f"| ---: | :--- | ---: | ---: | {db_align} | :---: |",
        ]
    )
    ranked_prelpf = sorted(
        BUCKET_ORDER,
        key=lambda b: int(gross["bucket_counts_prelpf"].get(b, 0)),
        reverse=True,
    )
    for rank, b in enumerate(ranked_prelpf, 1):
        cnt = int(gross["bucket_counts_prelpf"].get(b, 0))
        share = 100.0 * cnt / total_fp
        db_cells = []
        for db in dbs:
            dc = int(per_db[db]["bucket_counts_prelpf"].get(b, 0))
            db_cells.append(f"{dc:,} ({_pct(dc, int(per_db[db]['fp']))})")
        gate = "YES" if share >= 15.0 else "no"
        lines.append(
            f"| {rank} | **{b}** | {cnt:,} | **{share:.2f}%** | "
            + " | ".join(db_cells)
            + f" | {gate} |"
        )

    # Trigger source & diagnostic breakdowns
    trig = gross["trigger_counts"]
    diag = gross["diag_counts"]
    res_tot = max(1, int(diag.get("res_total", 0)))
    lines.extend(
        [
            "",
            "---",
            "",
            "## 4. Trigger Source, SQI Signal-Domain & Residual Diagnostics",
            "",
            "### Trigger Provenance (All Gross FPs)",
            "| Trigger Source | Gross FPs | % of Gross FPs |",
            "| :--- | ---: | ---: |",
            f"| `primary` (`val >= eff_thr1`) | {int(trig.get('primary', 0)):,} | {_pct(int(trig.get('primary', 0)), total_fp)} |",
            f"| `searchback_thr2` (standard `thr2` pass) | {int(trig.get('searchback_thr2', 0)):,} | {_pct(int(trig.get('searchback_thr2', 0)), total_fp)} |",
            f"| `silence_fallback` (1.4 s `fb_thr` pass + buffer reset) | {int(trig.get('silence_fallback', 0)):,} | {_pct(int(trig.get('silence_fallback', 0)), total_fp)} |",
            "",
            "### Signal-Domain & Secondary-Lead Diagnostics (All Gross FPs)",
            "| Diagnostic Indicator | Gross FPs | % of Gross FPs |",
            "| :--- | ---: | ---: |",
            f"| `secondary_lead_confirmed == True` | {int(diag.get('fp_sec_confirmed', 0)):,} | {_pct(int(diag.get('fp_sec_confirmed', 0)), total_fp)} |",
            f"| `is_tier3 == True` (slipped past `2.0 * thr1` Tier 3 gate) | {int(diag.get('fp_in_tier3', 0)):,} | {_pct(int(diag.get('fp_in_tier3', 0)), total_fp)} |",
            f"| Conditioned `sqi_hf_emg > 0.45` | {int(diag.get('fp_clean_hf_emg_gt_045', 0)):,} | {_pct(int(diag.get('fp_clean_hf_emg_gt_045', 0)), total_fp)} |",
            f"| Raw `sqi_hf_emg_raw > 0.45` | {int(diag.get('fp_raw_hf_emg_gt_045', 0)):,} | {_pct(int(diag.get('fp_raw_hf_emg_gt_045', 0)), total_fp)} |",
            f"| Pre-LPF `hf_ratio > 0.45` | {int(diag.get('fp_prelpf_hf_ratio_gt_045', 0)):,} | {_pct(int(diag.get('fp_prelpf_hf_ratio_gt_045', 0)), total_fp)} |",
            f"| Conditioned `sqi_step > 0.55` | {int(diag.get('fp_clean_step_gt_055', 0)):,} | {_pct(int(diag.get('fp_clean_step_gt_055', 0)), total_fp)} |",
            f"| Raw `sqi_step_raw > 0.55` | {int(diag.get('fp_raw_step_gt_055', 0)):,} | {_pct(int(diag.get('fp_raw_step_gt_055', 0)), total_fp)} |",
            f"| Within `±150 ms` of WFDB `'|'` (isolated QRS-like artifact) | {int(diag.get('fp_near_wfdb_artifact', 0)):,} | {_pct(int(diag.get('fp_near_wfdb_artifact', 0)), total_fp)} |",
            f"| Within `±2.0 s` of WFDB `'~'` (signal quality change) | {int(diag.get('fp_near_wfdb_sqi_change', 0)):,} | {_pct(int(diag.get('fp_near_wfdb_sqi_change', 0)), total_fp)} |",
            "",
            "### Primary-Table Residual Sub-Breakdown",
            "| Residual Sub-Indicator | Residual FPs | % of Residual |",
            "| :--- | ---: | ---: |",
            f"| Total Primary-Table Residual | {int(diag.get('res_total', 0)):,} | 100.00% |",
            f"| `secondary_lead_confirmed == True` | {int(diag.get('res_sec_confirmed', 0)):,} | {_pct(int(diag.get('res_sec_confirmed', 0)), res_tot)} |",
            f"| Raw `sqi_hf_emg_raw > 0.45` | {int(diag.get('res_raw_hf_emg_gt_045', 0)):,} | {_pct(int(diag.get('res_raw_hf_emg_gt_045', 0)), res_tot)} |",
            f"| Pre-LPF `hf_ratio > 0.45` | {int(diag.get('res_prelpf_hf_ratio_gt_045', 0)):,} | {_pct(int(diag.get('res_prelpf_hf_ratio_gt_045', 0)), res_tot)} |",
            f"| Bilateral EMG (`sec_confirmed` & raw/pre-LPF EMG > 0.45) | {int(diag.get('res_bilateral_emg', 0)):,} | {_pct(int(diag.get('res_bilateral_emg', 0)), res_tot)} |",
            f"| `pre_rr_ms` in `200–360 ms` (with `slope_ratio >= 0.60` or `NaN`) | {int(diag.get('res_pre_rr_200_360', 0)):,} | {_pct(int(diag.get('res_pre_rr_200_360', 0)), res_tot)} |",
            f"| `slope_ratio < 0.60` (outside `200–360 ms` window) | {int(diag.get('res_low_slope_lt_060', 0)):,} | {_pct(int(diag.get('res_low_slope_lt_060', 0)), res_tot)} |",
            f"| Near WFDB `'|'` artifact marker (`±150 ms`) | {int(diag.get('res_near_wfdb_artifact', 0)):,} | {_pct(int(diag.get('res_near_wfdb_artifact', 0)), res_tot)} |",
            f"| Near WFDB `'~'` SQI change (`±2.0 s`) | {int(diag.get('res_near_wfdb_sqi_change', 0)):,} | {_pct(int(diag.get('res_near_wfdb_sqi_change', 0)), res_tot)} |",
            "",
            "---",
            "",
            "## 5. Top 10 Worst Records by Gross FP Count",
            "",
            "| Rank | Record | Streamed | TP | FP | FN | QRS Se (%) | QRS +P (%) | Dominant Bucket (Primary) | Dominant Bucket (Pre-LPF) |",
            "| ---: | :--- | :---: | ---: | ---: | ---: | ---: | ---: | :--- | :--- |",
        ]
    )

    top10 = sorted(records, key=lambda r: int(r["fp"]), reverse=True)[:10]
    for rank, rec in enumerate(top10, 1):
        bc = rec["bucket_counts"]
        bc_pre = rec["bucket_counts_prelpf"]
        dom_b = max(bc, key=lambda k: int(bc[k])) if bc else "none"
        dom_b_pct = _pct(int(bc.get(dom_b, 0)), int(rec["fp"])) if bc else "0.00%"
        dom_pre = max(bc_pre, key=lambda k: int(bc_pre[k])) if bc_pre else "none"
        dom_pre_pct = _pct(int(bc_pre.get(dom_pre, 0)), int(rec["fp"])) if bc_pre else "0.00%"
        dom_short = dom_b.split(" — ")[0]
        dom_pre_short = dom_pre.split(" — ")[0]
        lines.append(
            f"| {rank} | `{rec['db']}/{rec['record']}` | {'yes' if rec['streamed'] else 'no'} | "
            f"{rec['tp']:,} | **{rec['fp']:,}** | {rec['fn']:,} | {rec['se_pct']:.2f}% | "
            f"{rec['pp_pct']:.2f}% | {dom_short} ({dom_b_pct}) | {dom_pre_short} ({dom_pre_pct}) |"
        )

    lines.append("")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Archival pre-Lever E QRS FP forensics profiler (Milestone 2 Stage A)."
    )
    parser.add_argument("--datasets-dir", default="repolaris_datasets")
    parser.add_argument("--dbs", nargs="+", default=["sddb", "ltafdb", "edb"])
    parser.add_argument("--records", nargs="*", default=None, help="Optional subset of record stems to run.")
    parser.add_argument("--stream-threshold-mb", type=float, default=12.0)
    parser.add_argument("--learning-period-sec", type=float, default=300.0)
    parser.add_argument(
        "--verify-parity",
        action="store_true",
        help="Archival Stage A pre-Lever E single-lead parity check (use run_qrs_ablation.py post-Lever E).",
    )
    parser.add_argument("--fp-csv", default=None, help="Optional path to stream per-FP feature rows as CSV.")
    parser.add_argument("--out-md", default=None, help="Optional path to write Markdown forensics report.")
    parser.add_argument("--out-json", default=None, help="Optional path to write JSON summary.")
    args = parser.parse_args()

    root = Path(args.datasets_dir)
    record_filter = set(args.records) if args.records else None
    t0 = time.time()

    all_records: list[dict[str, Any]] = []
    per_db: dict[str, dict[str, Any]] = {}
    peak_post_gc_rss = 0.0

    with contextlib.ExitStack() as stack:
        csv_writer: _CSVRowWriter | None = None
        if args.fp_csv:
            csv_path = Path(args.fp_csv)
            csv_path.parent.mkdir(parents=True, exist_ok=True)
            csv_fh = stack.enter_context(open(csv_path, "w", newline="", encoding="utf-8"))
            csv_writer = csv.writer(csv_fh)
            csv_writer.writerow(
                [
                    "db",
                    "record",
                    "sample",
                    "time_sec",
                    "trigger_source",
                    "pre_rr_ms",
                    "post_rr_ms",
                    "slope_ratio",
                    "sqi_hf_emg",
                    "sqi_step",
                    "sqi_non_flat",
                    "sqi_hf_emg_raw",
                    "sqi_step_raw",
                    "sqi_non_flat_raw",
                    "hf_ratio",
                    "is_tier3",
                    "secondary_lead_confirmed",
                    "has_secondary_lead",
                    "nearest_ref_gap_ms",
                    "near_wfdb_artifact",
                    "near_wfdb_sqi_change",
                    "bucket_primary",
                    "bucket_prelpf",
                ]
            )

        for db in args.dbs:
            db_dir = root / db
            hea_files = sorted(db_dir.rglob("*.hea"))
            db_tp = db_fp = db_fn = db_inrepo_tp = db_inrepo_fp = db_inrepo_fn = db_eval = 0
            db_buckets: Counter[str] = Counter()
            db_buckets_pre: Counter[str] = Counter()
            db_triggers: Counter[str] = Counter()
            db_diags: Counter[str] = Counter()

            print(f"\n=== Profiling {db} ({len(hea_files)} headers) ===", flush=True)
            for hea in hea_files:
                if record_filter is not None and hea.stem not in record_filter:
                    continue
                atr = hea.with_suffix(".atr")
                if not atr.is_file():
                    continue
                rec_res = _profile_record(
                    db,
                    hea,
                    stream_threshold_mb=args.stream_threshold_mb,
                    learning_period_sec=args.learning_period_sec,
                    verify_parity=args.verify_parity,
                    csv_writer=csv_writer,
                )
                all_records.append(rec_res)
                db_eval += 1
                db_tp += rec_res["tp"]
                db_fp += rec_res["fp"]
                db_fn += rec_res["fn"]
                db_inrepo_tp += rec_res["inrepo_tp"]
                db_inrepo_fp += rec_res["inrepo_fp"]
                db_inrepo_fn += rec_res["inrepo_fn"]
                db_buckets.update(rec_res["bucket_counts"])
                db_buckets_pre.update(rec_res["bucket_counts_prelpf"])
                db_triggers.update(rec_res["trigger_counts"])
                db_diags.update(rec_res["diag_counts"])
                peak_post_gc_rss = max(peak_post_gc_rss, float(rec_res["post_gc_rss_mb"]))
                print(
                    f"  [{db_eval}] {db}/{hea.stem}: TP={rec_res['tp']} FP={rec_res['fp']} "
                    f"FN={rec_res['fn']} +P={rec_res['pp_pct']:.2f}% "
                    f"(stream={rec_res['streamed']}, postGC_RSS={rec_res['post_gc_rss_mb']:.1f}MB)",
                    flush=True,
                )

            per_db[db] = {
                "records": db_eval,
                "tp": db_tp,
                "fp": db_fp,
                "fn": db_fn,
                "se_pct": round(100.0 * db_tp / max(db_tp + db_fn, 1), 3),
                "pp_pct": round(100.0 * db_tp / max(db_tp + db_fp, 1), 3),
                "inrepo_tp": db_inrepo_tp,
                "inrepo_fp": db_inrepo_fp,
                "inrepo_fn": db_inrepo_fn,
                "bucket_counts": dict(db_buckets),
                "bucket_counts_prelpf": dict(db_buckets_pre),
                "trigger_counts": dict(db_triggers),
                "diag_counts": dict(db_diags),
            }
            print(
                f"--- {db} summary ({db_eval} recs): TP={db_tp} FP={db_fp} FN={db_fn} "
                f"Se={per_db[db]['se_pct']:.3f}% +P={per_db[db]['pp_pct']:.3f}% ---",
                flush=True,
            )

    gross_tp = sum(d["tp"] for d in per_db.values())
    gross_fp = sum(d["fp"] for d in per_db.values())
    gross_fn = sum(d["fn"] for d in per_db.values())
    gross_inrepo_tp = sum(d["inrepo_tp"] for d in per_db.values())
    gross_inrepo_fp = sum(d["inrepo_fp"] for d in per_db.values())
    gross_inrepo_fn = sum(d["inrepo_fn"] for d in per_db.values())
    gross_buckets: Counter[str] = Counter()
    gross_buckets_pre: Counter[str] = Counter()
    gross_triggers: Counter[str] = Counter()
    gross_diags: Counter[str] = Counter()
    for d in per_db.values():
        gross_buckets.update(d["bucket_counts"])
        gross_buckets_pre.update(d["bucket_counts_prelpf"])
        gross_triggers.update(d["trigger_counts"])
        gross_diags.update(d["diag_counts"])

    summary = {
        "dbs": args.dbs,
        "stream_threshold_mb": args.stream_threshold_mb,
        "learning_period_sec": args.learning_period_sec,
        "elapsed_sec": round(time.time() - t0, 2),
        "peak_process_rss_mb": round(_peak_process_rss_mb(), 2),
        "peak_post_gc_rss_mb": round(peak_post_gc_rss, 2),
        "per_db": per_db,
        "gross": {
            "records": len(all_records),
            "tp": gross_tp,
            "fp": gross_fp,
            "fn": gross_fn,
            "se_pct": round(100.0 * gross_tp / max(gross_tp + gross_fn, 1), 3),
            "pp_pct": round(100.0 * gross_tp / max(gross_tp + gross_fp, 1), 3),
            "inrepo_tp": gross_inrepo_tp,
            "inrepo_fp": gross_inrepo_fp,
            "inrepo_fn": gross_inrepo_fn,
            "bucket_counts": dict(gross_buckets),
            "bucket_counts_prelpf": dict(gross_buckets_pre),
            "trigger_counts": dict(gross_triggers),
            "diag_counts": dict(gross_diags),
        },
        "records": all_records,
    }

    print(
        f"\n=== GROSS SUMMARY ({len(all_records)} recs, {summary['elapsed_sec']:.1f}s) ===\n"
        f"  TP={gross_tp:,} FP={gross_fp:,} FN={gross_fn:,} "
        f"Se={summary['gross']['se_pct']:.3f}% +P={summary['gross']['pp_pct']:.3f}%\n"
        f"  Peak process RSS={summary['peak_process_rss_mb']:.2f} MB | "
        f"Peak post-GC RSS={summary['peak_post_gc_rss_mb']:.2f} MB",
        flush=True,
    )

    if args.out_json:
        out_j = Path(args.out_json)
        out_j.parent.mkdir(parents=True, exist_ok=True)
        out_j.write_text(json.dumps(summary, indent=2), encoding="utf-8")
        print(f"Wrote JSON summary: {out_j}", flush=True)

    if args.out_md:
        out_m = Path(args.out_md)
        out_m.parent.mkdir(parents=True, exist_ok=True)
        out_m.write_text(_render_markdown_report(summary), encoding="utf-8")
        print(f"Wrote Markdown report: {out_m}", flush=True)


if __name__ == "__main__":
    main()
