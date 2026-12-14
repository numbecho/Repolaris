"""QRS complex & R-peak detection module (adaptive derivative-energy & Phasor Transform)."""

from __future__ import annotations

import statistics
from collections import deque

import numpy as np
from scipy.signal import find_peaks

DEFAULT_T_WAVE_SLOPE_RATIO: float = 0.60


def _refine_r_peaks_polarity_locked(
    signal: np.ndarray,
    candidates: list[int] | np.ndarray,
    fs: float,
    min_sep_ms: float = 200.0,
) -> np.ndarray:
    """Snaps detected QRS candidates to the true R/S apex with consistent polarity."""
    n_samples = len(signal)
    if len(candidates) == 0 or n_samples == 0:
        return np.array([], dtype=int)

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
        return np.array([], dtype=int)

    med_pos = float(np.median(pos_scores))
    med_neg = float(np.median(neg_scores))
    prefer_pos = med_pos >= 0.85 * med_neg

    refined: list[int] = []
    min_sep = max(1, int(round((min_sep_ms / 1000.0) * fs)))
    for c in candidates:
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
        else:
            refined.append(idx)

    return np.asarray(refined, dtype=int)


def _apply_adaptive_threshold_and_t_guard(
    envelope: np.ndarray,
    abs_diff: np.ndarray,
    fs: float,
    refractory_ms: float = 200.0,
    t_wave_slope_ratio: float = DEFAULT_T_WAVE_SLOPE_RATIO,
    candidate_min_height: float = 0.0,
    max_half_width_samples: int | None = None,
    diagnostics_out: dict[str, int] | None = None,
    signal: np.ndarray | None = None,
    min_qrs_amp_mv: float = 0.15,
    hf_ratios: np.ndarray | None = None,
    secondary_signal: np.ndarray | None = None,
) -> list[int]:
    """Pan-Tompkins-style adaptive dual-thresholding with 3-tier per-block floor & T-wave slope guard."""
    n_samples = len(envelope)
    if n_samples < 4:
        return []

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
    block_p2ps = np.zeros(n_blocks, dtype=np.float64)
    block_snrs = np.full(n_blocks, np.inf, dtype=np.float64)
    block_kurts = np.full(n_blocks, np.inf, dtype=np.float64)
    block_hfs = np.zeros(n_blocks, dtype=np.float64)

    if signal is not None and n_samples >= 4:
        hf_arr = np.asarray(hf_ratios, dtype=np.float32) if hf_ratios is not None else None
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

            block_p2ps[bi] = block_p2p
            block_snrs[bi] = snr_b
            block_kurts[bi] = kurt_b
            block_hfs[bi] = hf_b

            if base_floor > 0.0:
                # Strict evaluation precedence: Tier 3 (Severe Broadband Artifact) -> Tier 1 (Clean Low-Amp) -> Tier 2
                if (block_p2p >= 0.045 and snr_b < 3.0) or (hf_b > 0.65 and kurt_b < 0.5 and snr_b < 10.5):
                    block_tier3[bi] = True
                    block_floors[bi] = max(base_floor, 6.0 * mad_base)
                elif 0.045 <= block_p2p < 0.40 and snr_b >= 6.0 and hf_b <= 0.35:
                    block_floors[bi] = max(0.035, min(base_floor, 0.35 * block_p2p))
                else:
                    block_floors[bi] = base_floor

    sec_env: np.ndarray | None = None
    sec_block_alive = np.zeros(n_blocks, dtype=bool)
    if (
        secondary_signal is not None
        and len(secondary_signal) == n_samples
        and n_samples >= 4
        and fs > 0.0
    ):
        sec_sig = np.asarray(secondary_signal, dtype=np.float64)
        if not np.all(np.isfinite(sec_sig)):
            sec_sig = np.nan_to_num(sec_sig, nan=0.0, posinf=0.0, neginf=0.0)
        # fs-invariant physical mV/s derivative squared with 60 ms window (prevents VT duty-cycle saturation)
        sec_diff = np.diff(sec_sig, prepend=sec_sig[0]) * float(fs)
        win60 = min(n_samples, max(3, int(round(0.060 * fs))))
        sec_env = np.convolve(sec_diff * sec_diff, np.ones(win60) / win60, mode="same")
        for bi in range(n_blocks):
            b_start = bi * block_len
            b_end = min(n_samples, b_start + block_len)
            s_seg = sec_sig[b_start:b_end]
            if s_seg.size < 4:
                continue
            s_p2p = float(np.max(s_seg) - np.min(s_seg))
            if s_p2p < 0.045:
                continue
            s_med = float(np.median(s_seg))
            s_mad = float(np.median(np.abs(s_seg - s_med))) + 1e-4
            if (s_p2p / s_mad) < 6.0:
                continue
            s_cent = s_seg - float(s_seg.mean())
            s_var = float(s_cent.dot(s_cent)) / s_cent.size
            s_kurt = float(np.mean(s_cent**4) / (s_var * s_var) - 3.0) if s_var > 1e-12 else 0.0
            if s_kurt >= 1.5:
                sec_block_alive[bi] = True

    def _block_index(sample_idx: int) -> int:
        return min(n_blocks - 1, max(0, sample_idx) // block_len)

    def _is_tier3(sample_idx: int) -> bool:
        return bool(block_tier3[_block_index(sample_idx)])

    rad_sec = max(1, int(round(0.050 * fs)))
    half_2s = max(1, int(round(fs)))
    sec_floor_phys = 0.02
    sec_veto_cache: dict[int, bool] = {}

    def _sec_vetoes(sample_idx: int) -> bool:
        if sec_env is None:
            return False
        cached = sec_veto_cache.get(sample_idx)
        if cached is not None:
            return cached
        if not bool(sec_block_alive[_block_index(sample_idx)]):
            sec_veto_cache[sample_idx] = False
            return False
        w2 = sec_env[max(0, sample_idx - half_2s) : min(n_samples, sample_idx + half_2s)]
        if w2.size < 4:
            sec_veto_cache[sample_idx] = False
            return False
        pk = float(np.max(sec_env[max(0, sample_idx - rad_sec) : min(n_samples, sample_idx + rad_sec + 1)]))
        s_med_e = float(np.median(w2))
        s_mad_e = float(np.median(np.abs(w2 - s_med_e)))
        q15 = float(np.percentile(w2, 15))
        w_max = float(np.max(w2))
        confirmed = (pk > max(s_med_e + 3.0 * s_mad_e, sec_floor_phys)) or (
            pk > max(3.0 * q15, sec_floor_phys) and pk >= 0.35 * w_max
        )
        veto = not confirmed
        sec_veto_cache[sample_idx] = veto
        return veto

    rapid_360_samples = max(hard_ref_samples, int(round(0.360 * fs)))

    # Refractory-separated peak seeding over initial <=4s window (immune to both single spikes and MAD-clipping)
    init_n = min(n_samples, max(10, int(round(4.0 * fs))))
    init_seg = envelope[:init_n]
    raw_med = float(np.median(init_seg))
    med = raw_med if np.isfinite(raw_med) else 0.0
    npki_seed = max(med, 1e-12)

    init_pk_kwargs: dict[str, float | int] = {"distance": hard_ref_samples}
    if candidate_min_height > 0.0:
        init_pk_kwargs["height"] = candidate_min_height
    init_peaks, _ = find_peaks(init_seg, **init_pk_kwargs)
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
    cand_kwargs: dict[str, float | int] = {"distance": min_cand_dist}
    if candidate_min_height > 0.0:
        cand_kwargs["height"] = candidate_min_height
    candidates, _ = find_peaks(envelope, **cand_kwargs)

    def _beat_p2p(sample_idx: int) -> float:
        if signal is None:
            return 0.0
        win = signal[max(0, sample_idx - rad40) : min(n_samples, sample_idx + rad40 + 1)]
        return float(np.max(win) - np.min(win)) if win.size > 0 else 0.0

    accepted: list[int] = []
    rr_history: list[float] = []
    mean_rr = 0.8 * fs
    r_slope_buf: deque[float] = deque(maxlen=8)
    r_amp_buf: deque[float] = deque(maxlen=8)
    refractory_rejected = 0
    t_wave_rejected = 0
    seen_soft_rejected: set[int] | None = set() if diagnostics_out is not None else None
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

        if max_half_width_samples is not None:
            half_lvl = med + 0.5 * (val - med)
            left = cp
            while left > 0 and envelope[left - 1] >= half_lvl:
                left -= 1
            right = cp
            while right + 1 < n_samples and envelope[right + 1] >= half_lvl:
                right += 1
            if (right - left + 1) > max_half_width_samples:
                noise_peaks_buf.append(val)
                continue

        if accepted and (cp - accepted[-1]) < hard_ref_samples:
            refractory_rejected += 1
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

        vetoed_by_sec = False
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
                if seen_soft_rejected is not None and cp not in seen_soft_rejected:
                    seen_soft_rejected.add(cp)
                    refractory_rejected += 1
                continue
            if rej == "t_wave":
                if seen_soft_rejected is not None and cp not in seen_soft_rejected:
                    seen_soft_rejected.add(cp)
                    t_wave_rejected += 1
                noise_peaks_buf.append(val)
                continue

            if sec_env is not None:
                bi_cp = _block_index(cp)
                deg_sqi = (
                    (block_hfs[bi_cp] > 0.35)
                    or (block_snrs[bi_cp] < 8.0)
                    or (block_kurts[bi_cp] < 1.0)
                )
                rapid_rr = bool(accepted and (cp - accepted[-1]) <= rapid_360_samples)
                rapid_suspicious = rapid_rr and (
                    val < 1.5 * thr1
                    or (signal is not None and ref_r_amp > 0.0 and cand_amp < 0.80 * ref_r_amp)
                )
                low_local_amp = (
                    signal is not None
                    and block_p2ps[bi_cp] > 0.0
                    and cand_amp < 0.55 * block_p2ps[bi_cp]
                )
                if (deg_sqi or rapid_suspicious or low_local_amp) and _sec_vetoes(cp):
                    vetoed_by_sec = True

            if not vetoed_by_sec:
                rr_curr = float(cp - accepted[-1]) if accepted else ref_rr
                if accepted:
                    rr_history.append(rr_curr)
                    if len(rr_history) > 8:
                        rr_history.pop(0)
                    mean_rr = sum(rr_history) / len(rr_history)
                accepted.append(cp)
                if _should_update_ref_buffers(
                    rr_curr, cand_slope, cand_amp, soft_zone_end, ref_rr, ref_r_slope, ref_r_amp
                ):
                    qrs_peaks_buf.append(val)
                    r_slope_buf.append(cand_slope)
                    if signal is not None and cand_amp > 0.0:
                        r_amp_buf.append(cand_amp)
                last_decay_sample = cp

        if not amp_ok or vetoed_by_sec:
            if not vetoed_by_sec:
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

                # Standard thr2 search-back (in-loop soft guard prevents T-wave/split shadowing)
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
                        if rej_j == "split":
                            if seen_soft_rejected is not None and cand_j not in seen_soft_rejected:
                                seen_soft_rejected.add(cand_j)
                                refractory_rejected += 1
                            continue
                        if rej_j == "t_wave":
                            if seen_soft_rejected is not None and cand_j not in seen_soft_rejected:
                                seen_soft_rejected.add(cand_j)
                                t_wave_rejected += 1
                            continue
                        if _sec_vetoes(cand_j):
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
                    if _should_update_ref_buffers(
                        rr_sb, sb_best_slope, sb_best_amp, soft_zone_end, ref_rr, ref_r_slope, ref_r_amp
                    ):
                        qrs_peaks_buf.append(sb_best_val)
                        r_slope_buf.append(sb_best_slope)
                        if signal is not None and sb_best_amp > 0.0:
                            r_amp_buf.append(sb_best_amp)
                    last_decay_sample = sb_best_cp
                    sb_accepted = True

                # 1.4s silence fallback (in-loop soft guard prevents T-wave/split shadowing)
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
                            if rej_j == "split":
                                if seen_soft_rejected is not None and cand_j not in seen_soft_rejected:
                                    seen_soft_rejected.add(cand_j)
                                    refractory_rejected += 1
                                continue
                            if rej_j == "t_wave":
                                if seen_soft_rejected is not None and cand_j not in seen_soft_rejected:
                                    seen_soft_rejected.add(cand_j)
                                    t_wave_rejected += 1
                                continue
                            if _sec_vetoes(cand_j):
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
                        qrs_peaks_buf = deque([fb_best_val], maxlen=8)
                        noise_peaks_buf = deque([npki_seed], maxlen=8)
                        r_slope_buf.append(fb_best_slope)
                        if signal is not None and fb_best_amp > 0.0:
                            r_amp_buf.append(fb_best_amp)
                        soft_skip_streak = 0
                        last_decay_sample = fb_best_cp
                        sb_accepted = True

                    # Rate-limited halving during prolonged silence with no valid candidate
                    if not sb_accepted and (cp - last_decay_sample) >= silence_limit:
                        floor_val = max(6.0 * npki, 1e-6)
                        qrs_peaks_buf = deque(
                            (max(floor_val, 0.5 * v) for v in qrs_peaks_buf),
                            maxlen=8,
                        )
                        last_decay_sample = cp

    if diagnostics_out is not None:
        diagnostics_out["refractory_rejected"] = refractory_rejected
        diagnostics_out["t_wave_rejected"] = t_wave_rejected

    return accepted


def detect_r_peaks_phasor_adaptive(
    filtered_signal: np.ndarray,
    fs: float,
    refractory_ms: float = 200.0,
    t_wave_slope_ratio: float = DEFAULT_T_WAVE_SLOPE_RATIO,
    diagnostics_out: dict[str, int] | None = None,
    hf_ratios: np.ndarray | None = None,
    secondary_signal: np.ndarray | None = None,
) -> np.ndarray:
    """Adaptive-scale, slope-conditioned Phasor Transform R-peak detector for ablation studies."""
    sig = np.asarray(filtered_signal, dtype=np.float64)
    n_samples = len(sig)
    if n_samples < 4 or fs <= 0:
        return np.array([], dtype=int)
    if not np.all(np.isfinite(sig)):
        sig = np.nan_to_num(sig, nan=0.0, posinf=0.0, neginf=0.0)

    diff = np.diff(sig, prepend=sig[0])
    abs_diff = np.abs(diff)
    squared = diff ** 2
    win_len = max(3, int(round(0.080 * fs)))
    e_slope = np.convolve(squared, np.ones(win_len) / win_len, mode="same")

    block_len = max(1, int(round(fs)))
    n_blocks = max(1, (n_samples + block_len - 1) // block_len)
    block_mads = np.empty(n_blocks, dtype=np.float64)
    for b in range(n_blocks):
        b_start = b * block_len
        b_end = min(n_samples, b_start + block_len)
        seg = e_slope[b_start:b_end]
        med = float(np.median(seg))
        block_mads[b] = float(np.median(np.abs(seg - med)))

    rv_blocks = np.empty(n_blocks, dtype=np.float64)
    block_meds = np.empty(n_blocks, dtype=np.float64)
    for b in range(n_blocks):
        b_start = b * block_len
        b_end = min(n_samples, b_start + block_len)
        block_meds[b] = float(np.median(e_slope[b_start:b_end]))

    med_blocks = np.empty(n_blocks, dtype=np.float64)
    for b in range(n_blocks):
        w0 = max(0, b - 2)
        w1 = min(n_blocks, b + 3)
        med_blocks[b] = float(np.median(block_meds[w0:w1]))
        rv_blocks[b] = max(1.5 * float(np.median(block_mads[w0:w1])), 1e-6)

    block_centers = np.minimum(n_samples - 1, (np.arange(n_blocks) * block_len) + (block_len // 2))
    if n_blocks == 1:
        rv = np.full(n_samples, rv_blocks[0], dtype=np.float64)
        base_e = np.full(n_samples, med_blocks[0], dtype=np.float64)
    else:
        x_idx = np.arange(n_samples, dtype=np.float64)
        c_idx = block_centers.astype(np.float64)
        rv = np.interp(x_idx, c_idx, rv_blocks)
        base_e = np.interp(x_idx, c_idx, med_blocks)

    phi = np.arctan(np.maximum(0.0, e_slope - base_e) / rv)
    max_width_samples = max(1, int(round(0.180 * fs)))
    candidates = _apply_adaptive_threshold_and_t_guard(
        phi,
        abs_diff,
        fs=fs,
        refractory_ms=refractory_ms,
        t_wave_slope_ratio=t_wave_slope_ratio,
        candidate_min_height=float(np.deg2rad(15.0)),
        max_half_width_samples=max_width_samples,
        diagnostics_out=diagnostics_out,
        signal=sig,
        hf_ratios=hf_ratios,
        secondary_signal=secondary_signal,
    )
    return _refine_r_peaks_polarity_locked(sig, candidates, fs, min_sep_ms=refractory_ms)


def detect_r_peaks(
    filtered_signal: np.ndarray,
    fs: float,
    refractory_ms: float = 200.0,
    *,
    backend: str = "adaptive_derivative",
    t_wave_slope_ratio: float = DEFAULT_T_WAVE_SLOPE_RATIO,
    diagnostics_out: dict[str, int] | None = None,
    hf_ratios: np.ndarray | None = None,
    secondary_signal: np.ndarray | None = None,
) -> np.ndarray:
    """Adaptive derivative-energy or slope-conditioned Phasor R-peak detection."""
    sig = np.asarray(filtered_signal, dtype=np.float64)
    if len(sig) < 4 or fs <= 0:
        return np.array([], dtype=int)
    if not np.all(np.isfinite(sig)):
        sig = np.nan_to_num(sig, nan=0.0, posinf=0.0, neginf=0.0)

    if backend == "phasor_slope_adaptive":
        return detect_r_peaks_phasor_adaptive(
            sig,
            fs=fs,
            refractory_ms=refractory_ms,
            t_wave_slope_ratio=t_wave_slope_ratio,
            diagnostics_out=diagnostics_out,
            hf_ratios=hf_ratios,
            secondary_signal=secondary_signal,
        )

    diff = np.diff(sig, prepend=sig[0])
    abs_diff = np.abs(diff)
    squared = diff ** 2
    window_len = max(3, int(round(0.120 * fs)))
    integrated = np.convolve(squared, np.ones(window_len) / window_len, mode="same")

    candidates = _apply_adaptive_threshold_and_t_guard(
        integrated,
        abs_diff,
        fs=fs,
        refractory_ms=refractory_ms,
        t_wave_slope_ratio=t_wave_slope_ratio,
        diagnostics_out=diagnostics_out,
        signal=sig,
        hf_ratios=hf_ratios,
        secondary_signal=secondary_signal,
    )
    return _refine_r_peaks_polarity_locked(sig, candidates, fs, min_sep_ms=refractory_ms)
