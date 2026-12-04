"""
Patrick Hamilton (2002) OSEA Beat Classification & Template Matching Engine.

Unencumbered public-domain implementation of:
- Dynamic beat morphology template clustering (12.5% running adaptation rate)
- Asymmetric QRS-core [-50 ms, +70 ms] unit-norm float32 dot-product correlation
- Unclamped S-wave-aware post-R QRS duration estimation (up to +120 ms)
- BBB-safe multi-feature ventricular gating (relative+absolute width AND / polarity inversion + prematurity)
- Rhythm-aware dominant-normal drift promotion & chunk-local read-only overlap seam protection
"""

from __future__ import annotations

import logging
from collections import Counter, deque
from dataclasses import dataclass
from typing import Any

import numpy as np

from repolaris.plugins import (
    GLOBAL_PLUGIN_REGISTRY,
    BeatContext,
    PVCSupportDecision,
    PVCSupportPlugin,
)

from repolaris.detection.classifier import (
    BeatClass,
    BeatFeatures,
    ClassifiedBeat,
    RhythmPattern,
    detect_rhythm_patterns,
)


def _to_unit_vector(arr: np.ndarray) -> np.ndarray:
    """Returns zero-mean L2-normalized float32 vector for fast Pearson dot-product correlation."""
    v = np.asarray(arr, dtype=np.float32)
    v = v - float(np.mean(v))
    nrm = float(np.linalg.norm(v))
    if nrm > 1e-6:
        return v / nrm
    return np.zeros_like(v, dtype=np.float32)


logger = logging.getLogger(__name__)


def _downsample_8bin(unit_slice: np.ndarray) -> tuple[float, ...]:
    """Compresses a QRS unit waveform into 8 equal-width mean bins."""
    if unit_slice.size == 0:
        return (0.0,) * 8
    chunks = np.array_split(unit_slice, 8)
    return tuple(float(np.mean(c)) if c.size > 0 else 0.0 for c in chunks)


def _compute_local_2s_sqi(signal: np.ndarray, r_idx: int, fs: float) -> tuple[float, float, float]:
    """Computes deterministic 2-second local SQI around r_idx: (hf_emg_ratio, baseline_step_ratio, local_non_flat_ratio)."""
    n = len(signal)
    if n == 0 or fs <= 0.0:
        return 0.0, 0.0, 1.0
    half_w = max(1, int(round(fs)))
    lo = max(0, int(r_idx) - half_w)
    hi = min(n, int(r_idx) + half_w)
    win = np.asarray(signal[lo:hi], dtype=np.float64)
    min_samples = max(4, int(round(0.25 * fs)))
    if win.size < min_samples:
        return 0.0, 0.0, 1.0

    p2p = float(np.max(win) - np.min(win))
    non_flat_ratio = float(np.mean(np.abs(np.diff(win)) > 1e-6)) if win.size > 1 else 1.0
    if p2p <= 1e-6:
        return 0.0, 0.0, non_flat_ratio

    r_rel = int(r_idx) - lo
    core_half = max(1, int(round(0.10 * fs)))
    c_lo = max(0, r_rel - core_half)
    c_hi = min(win.size, r_rel + core_half)

    # High-frequency (> 35 Hz) EMG power ratio outside +/-100 ms QRS core
    centered = win - float(np.median(win))
    masked = centered.copy()
    masked[c_lo:c_hi] = 0.0
    freqs = np.fft.rfftfreq(masked.size, d=1.0 / float(fs))
    spec = np.abs(np.fft.rfft(masked)) ** 2
    total_power = float(np.sum(spec))
    if total_power > 1e-6:
        hf_power = float(np.sum(spec[freqs > 35.0]))
        hf_emg_ratio = hf_power / max(total_power, 1e-6)
    else:
        hf_emg_ratio = 0.0

    # Baseline step discontinuity between pre-QRS and post-QRS segments
    pre_seg = win[:c_lo]
    post_seg = win[c_hi:]
    if pre_seg.size > 0 and post_seg.size > 0:
        step = abs(float(np.median(post_seg)) - float(np.median(pre_seg)))
        baseline_step_ratio = step / max(p2p, 1e-6)
    else:
        baseline_step_ratio = 0.0

    return float(hf_emg_ratio), float(baseline_step_ratio), float(non_flat_ratio)


def _estimate_qrs_duration_ms(
    signal: np.ndarray,
    r_idx: int,
    q_on: int,
    fs: float,
) -> float:
    """S-wave-aware unclamped post-R QRS width estimator (up to +120 ms post-R).

    Scans past any opposite-polarity post-R S-wave nadir (>= 25% beat p2p in [+20, +90] ms)
    before terminating at baseline return (|x - base| <= 15% beat p2p) or post-peak recovery
    slope flattening (|dx/dt| <= 15% max recovery slope strictly after peak_slope_idx).
    """
    n = len(signal)
    if n < 4 or fs <= 0:
        return 85.0

    r_i = max(0, min(n - 1, int(r_idx)))
    q_i = max(0, min(r_i, int(q_on)))

    # Local pre-Q isoelectric baseline
    base_lo = max(0, q_i - max(1, int(round(0.020 * fs))))
    base_seg = signal[base_lo : q_i + 1]
    base = float(np.median(base_seg)) if base_seg.size > 0 else float(signal[q_i])

    # Beat peak-to-peak amplitude over QRS neighborhood
    qrs_hi = min(n, r_i + max(2, int(round(0.090 * fs))))
    qrs_seg = signal[q_i:qrs_hi]
    if qrs_seg.size < 2:
        return max(30.0, float(r_i + int(round(0.050 * fs)) - q_i) / fs * 1000.0)
    beat_p2p = float(np.max(qrs_seg) - np.min(qrs_seg))
    if beat_p2p < 1e-6:
        return max(30.0, float(r_i + int(round(0.050 * fs)) - q_i) / fs * 1000.0)

    r_dev = float(signal[r_i]) - base
    r_sign = 1.0 if r_dev >= 0.0 else -1.0

    s_lo = min(n - 1, r_i + max(1, int(round(0.020 * fs))))
    s_hi = min(n, r_i + max(2, int(round(0.090 * fs))) + 1)
    scan_start = s_lo

    if s_hi > s_lo:
        post_seg = signal[s_lo:s_hi] - base
        # Opposite polarity excursion relative to R-peak
        opp = -r_sign * post_seg
        best_rel = int(np.argmax(opp))
        if float(opp[best_rel]) >= 0.25 * beat_p2p:
            scan_start = s_lo + best_rel

    max_off = min(n - 1, r_i + max(2, int(round(0.120 * fs))))
    if max_off <= scan_start + 1:
        qrs_off = max(r_i + max(1, int(round(0.020 * fs))), scan_start)
        return max(30.0, float(qrs_off - q_i) / fs * 1000.0)

    rec_seg = signal[scan_start : max_off + 1]
    grad = np.abs(np.diff(rec_seg))
    peak_slope_rel = int(np.argmax(grad)) if grad.size > 0 else 0
    max_rec_slope = float(grad[peak_slope_rel]) if grad.size > 0 else 0.0

    amp_tol = 0.15 * beat_p2p
    slope_tol = 0.15 * max_rec_slope

    qrs_off = max_off
    for rel_k in range(1, len(rec_seg)):
        if abs(float(rec_seg[rel_k]) - base) <= amp_tol:
            qrs_off = scan_start + rel_k
            break
        # Restrict slope-flattening termination strictly to after peak_slope_rel
        if rel_k > peak_slope_rel + 1 and max_rec_slope > 1e-9 and float(grad[rel_k - 1]) <= slope_tol:
            qrs_off = scan_start + rel_k
            break

    return max(30.0, float(qrs_off - q_i) / fs * 1000.0)


@dataclass
class MorphologyTemplate:
    """A running heartbeat morphology template cluster."""
    template_id: int
    beat_class: BeatClass
    waveform: np.ndarray
    count: int = 1
    mean_width_ms: float = 85.0
    mean_amplitude_mv: float = 1.0
    mean_signed_area: float = 0.0
    polarity_ema: float = 1.0
    last_seen_beat_idx: int = 0
    unit_waveform: np.ndarray | None = None

    def __post_init__(self) -> None:
        if self.unit_waveform is None:
            self.unit_waveform = _to_unit_vector(self.waveform)

    @property
    def dominant_polarity(self) -> int:
        return 1 if self.polarity_ema >= 0.0 else -1


class HamiltonBeatClassifier:
    """Patrick Hamilton (2002) OSEA template matching and dynamic beat classification engine."""

    def __init__(
        self,
        fs: float = 500.0,
        match_threshold: float = 0.82,
        prematurity_ratio: float = 0.82,
        adaptation_rate: float = 0.125,
        max_templates: int = 24,
        pvc_support: str = "none",
        sqi_hf_emg_thresh: float = 0.45,
        sqi_step_thresh: float = 0.55,
        sqi_non_flat_min: float = 0.70,
    ) -> None:
        self.fs = fs
        self.match_threshold = match_threshold
        self.prematurity_ratio = prematurity_ratio
        self.adaptation_rate = adaptation_rate
        self.max_templates = max(2, int(max_templates))
        self.sqi_hf_emg_thresh = float(sqi_hf_emg_thresh)
        self.sqi_step_thresh = float(sqi_step_thresh)
        self.sqi_non_flat_min = float(sqi_non_flat_min)

        mode_key = (pvc_support or "none").strip().lower()
        if not mode_key or "," in mode_key:
            raise ValueError(
                f"pvc_support must name a single mode ('none', 'hamilton', or one plugin), got {pvc_support!r}."
            )
        if mode_key in ("none", "hamilton"):
            self.pvc_support = "none"
            self._pvc_plugin: PVCSupportPlugin | None = None
        else:
            factory = GLOBAL_PLUGIN_REGISTRY.get_pvc_support(mode_key)
            if factory is None:
                raise ValueError(f"Unknown PVC support plugin: {pvc_support!r}.")
            self.pvc_support = mode_key
            self._pvc_plugin = factory()

        self.templates: list[MorphologyTemplate] = []
        self.dominant_template_id: int = 0
        self._next_template_id: int = 0
        self.rr_history: list[float] = []
        self.recent_template_ids: deque[int] = deque(maxlen=180)
        self.recent_rr_irregular: deque[bool] = deque(maxlen=180)
        self._drift_window: deque[tuple[int, bool, bool]] = deque(maxlen=12)
        self._beats_since_normal: int = 0
        self._global_beat_idx: int = 0
        # Asymmetric QRS-core window: [-50 ms, +70 ms] around R-peak
        self.pre_w = max(1, int(round(0.050 * fs)))
        self.post_w = max(1, int(round(0.070 * fs)))
        self.window_samples = self.pre_w + self.post_w

    def _update_dominant_template(self) -> MorphologyTemplate | None:
        """Selects the dominant NORMAL template over the last 180 beats (Hamilton 2002 Sec. 3.5)."""
        if not self.templates:
            return None
        recent_counts = Counter(self.recent_template_ids)
        normal_pool = [t for t in self.templates if t.beat_class == BeatClass.NORMAL]
        pool = normal_pool if normal_pool else self.templates
        dom = max(
            pool,
            key=lambda t: (recent_counts.get(t.template_id, 0), t.count, t.last_seen_beat_idx),
        )
        self.dominant_template_id = dom.template_id
        return dom

    def classify_recording(
        self,
        signal: np.ndarray,
        r_peaks: np.ndarray,
        q_onsets: np.ndarray | None = None,
        t_ends: np.ndarray | None = None,
        reset_state: bool = True,
        core_bounds: tuple[int, int] | None = None,
    ) -> tuple[list[ClassifiedBeat], dict[str, Any]]:
        """Executes Hamilton OSEA template clustering, BBB-safe morphology gating, and drift adaptation."""
        if reset_state:
            self.templates = []
            self.dominant_template_id = 0
            self._next_template_id = 0
            self.rr_history = []
            self.recent_template_ids.clear()
            self.recent_rr_irregular.clear()
            self._drift_window.clear()
            self._beats_since_normal = 0
            self._global_beat_idx = 0
            if self._pvc_plugin is not None:
                try:
                    self._pvc_plugin.on_reset()
                except Exception as exc:
                    logger.warning("PVC support plugin %r on_reset() failed: %s", self.pvc_support, exc)
        elif self.templates:
            max_existing_id = max(t.template_id for t in self.templates)
            if self._next_template_id <= max_existing_id:
                self._next_template_id = max_existing_id + 1

        n_peaks = len(r_peaks)
        if n_peaks == 0:
            return [], {
                "total_beats": 0,
                "counts": {},
                "pvc_count": 0,
                "pac_count": 0,
                "pvc_percentage": 0.0,
                "ectopic_burden_pct": 0.0,
                "template_cluster_count": len(self.templates),
                "algorithm": "Hamilton (2002) OSEA Template Matching",
                "af_stabilized": False,
            }

        if n_peaks > 8:
            all_rrs = np.diff(r_peaks) / self.fs
            counts_hist, _ = np.histogram(all_rrs, bins=16, density=False)
            probs = counts_hist / float(len(all_rrs))
            probs = probs[probs > 0]
            shannon_ent = -float(np.sum(probs * np.log2(probs))) / np.log2(16) if len(probs) > 1 else 0.0
            is_high_entropy_rhythm = shannon_ent > 0.75
        else:
            is_high_entropy_rhythm = False

        if not self.rr_history:
            if n_peaks > 1:
                initial_rrs = np.diff(r_peaks[: min(10, n_peaks)]) / self.fs
                self.rr_history = list(initial_rrs[-8:])
                running_rr = float(np.median(self.rr_history))
            else:
                self.rr_history = [1.0]
                running_rr = 1.0
        else:
            running_rr = float(np.median(self.rr_history))

        pre_w = self.pre_w
        post_w = self.post_w
        win_len = self.window_samples
        classified_beats: list[ClassifiedBeat] = []
        beat_template_ids: list[int] = []
        any_af_stabilized = is_high_entropy_rhythm
        n_sig = len(signal)

        for i, r_idx_raw in enumerate(r_peaks):
            r_idx = int(r_idx_raw)
            in_core = (
                core_bounds is None
                or (core_bounds[0] <= r_idx < core_bounds[1])
            )
            if in_core:
                self._global_beat_idx += 1

            start_s = max(0, r_idx - pre_w)
            end_s = min(n_sig, r_idx + post_w)
            beat_slice = signal[start_s:end_s]

            if len(beat_slice) < win_len:
                padded = np.zeros(win_len, dtype=np.float32)
                p_start = max(0, pre_w - (r_idx - start_s))
                padded[p_start : p_start + len(beat_slice)] = beat_slice
                beat_slice = padded
            else:
                beat_slice = np.asarray(beat_slice, dtype=np.float32)

            q_on = int(q_onsets[i]) if (q_onsets is not None and i < len(q_onsets)) else max(0, r_idx - int(0.04 * self.fs))
            base_lo = max(0, q_on - max(1, int(round(0.020 * self.fs))))
            base_seg = signal[base_lo : min(n_sig, q_on + 1)]
            pre_q_base = float(np.median(base_seg)) if base_seg.size > 0 else float(beat_slice[0])

            # Pre-normalization morphology descriptors (preserved before zero-mean unit-norm)
            base_removed = beat_slice - pre_q_base
            beat_signed_area = float(np.sum(base_removed))
            beat_polarity = 1.0 if abs(float(np.max(base_removed))) >= abs(float(np.min(base_removed))) else -1.0

            p2p = float(np.max(beat_slice) - np.min(beat_slice))
            std = float(np.std(beat_slice))
            norm_slice = (beat_slice - float(np.mean(beat_slice))) / (std if std > 1e-6 else 1.0)

            is_measured_rr = i > 0
            pre_rr = float(r_idx - int(r_peaks[i - 1])) / self.fs if is_measured_rr else running_rr
            post_rr = float(int(r_peaks[i + 1]) - r_idx) / self.fs if i < n_peaks - 1 else running_rr
            pre_ratio = pre_rr / running_rr if running_rr > 0 else 1.0
            post_ratio = post_rr / running_rr if running_rr > 0 else 1.0
            comp_ratio = (pre_rr + post_rr) / (2.0 * running_rr) if running_rr > 0 else 1.0

            qrs_dur_ms = _estimate_qrs_duration_ms(signal, r_idx, q_on, self.fs)

            if is_measured_rr and in_core:
                rr_irreg = abs(pre_rr - running_rr) / max(running_rr, 1e-3) > 0.125
                self.recent_rr_irregular.append(rr_irreg)

            dom_tmpl = self._update_dominant_template()
            dom_width_ms = dom_tmpl.mean_width_ms if dom_tmpl is not None else 100.0

            unit_slice = _to_unit_vector(norm_slice)
            best_match_tmpl: MorphologyTemplate | None = None
            best_corr = -1.0

            for tmpl in self.templates:
                if tmpl.unit_waveform is not None and len(tmpl.unit_waveform) == len(unit_slice):
                    corr = float(np.dot(tmpl.unit_waveform, unit_slice))
                    if corr > best_corr:
                        best_corr = corr
                        best_match_tmpl = tmpl

            is_irregular_rhythm = is_high_entropy_rhythm or (
                len(self.recent_rr_irregular) >= 12
                and (sum(self.recent_rr_irregular) / len(self.recent_rr_irregular)) >= (1.0 / 3.0)
            )
            if is_irregular_rhythm:
                any_af_stabilized = True

            is_premature = pre_ratio < self.prematurity_ratio
            is_compensatory = comp_ratio >= 0.92 and post_ratio > 1.12
            is_wide = qrs_dur_ms >= 115.0
            # BBB-safe relative + absolute width expansion (AND)
            is_relatively_wide = (qrs_dur_ms >= 1.20 * dom_width_ms) and (qrs_dur_ms >= 110.0)
            is_polarity_inverted = (
                dom_tmpl is not None
                and (
                    (beat_signed_area * dom_tmpl.mean_signed_area < 0.0)
                    or (int(beat_polarity) != dom_tmpl.dominant_polarity)
                )
            )

            assigned_tmpl_id = -1
            if best_corr >= self.match_threshold and best_match_tmpl is not None:
                assigned_tmpl_id = best_match_tmpl.template_id
                b_class = best_match_tmpl.beat_class

                if in_core:
                    best_match_tmpl.count += 1
                    best_match_tmpl.last_seen_beat_idx = self._global_beat_idx

                if b_class == BeatClass.NORMAL and is_premature and not is_wide and not is_irregular_rhythm:
                    b_class = BeatClass.PAC
                    confidence = 0.88
                    rationale = (
                        f"Hamilton OSEA: Premature (pre-RR {pre_ratio:.2f}) with normal template match (r={best_corr:.2f})"
                    )
                else:
                    if b_class == BeatClass.NORMAL and in_core:
                        alpha = self.adaptation_rate
                        best_match_tmpl.waveform = (1.0 - alpha) * best_match_tmpl.waveform + alpha * norm_slice
                        best_match_tmpl.unit_waveform = _to_unit_vector(best_match_tmpl.waveform)
                        best_match_tmpl.mean_width_ms = (1.0 - alpha) * best_match_tmpl.mean_width_ms + alpha * qrs_dur_ms
                        best_match_tmpl.mean_signed_area = (
                            (1.0 - alpha) * best_match_tmpl.mean_signed_area + alpha * beat_signed_area
                        )
                        best_match_tmpl.polarity_ema = (1.0 - alpha) * best_match_tmpl.polarity_ema + alpha * beat_polarity
                    confidence = max(0.80, min(0.99, best_corr))
                    rationale = (
                        f"Hamilton OSEA: Matched template #{best_match_tmpl.template_id} ({b_class}) "
                        f"with correlation {best_corr:.2f}"
                    )
            else:
                if len(self.templates) == 0:
                    # Never seed the initial rhythm template as PVC (protects dominant BBB / wide-QRS rhythms)
                    b_class = BeatClass.NORMAL
                    confidence = 0.85
                    rationale = "Hamilton OSEA: Seeded initial dominant morphology template"
                else:
                    width_corr_thresh = 0.75 if is_irregular_rhythm else self.match_threshold
                    crit_width = is_relatively_wide and best_corr < width_corr_thresh
                    crit_inv = is_polarity_inverted and is_premature and best_corr < 0.65
                    if crit_width or crit_inv:
                        b_class = BeatClass.PVC
                        confidence = 0.94 if (is_premature and is_compensatory) else (0.88 if crit_width else 0.86)
                        rationale = (
                            f"Hamilton OSEA: Morphology-gated PVC "
                            f"(r={best_corr:.2f}, QRS={qrs_dur_ms:.1f}ms vs dom={dom_width_ms:.1f}ms, "
                            f"pre-RR={pre_ratio:.2f})"
                        )
                    else:
                        b_class = BeatClass.NORMAL
                        confidence = 0.82
                        rationale = f"Hamilton OSEA: Narrow/non-inverted morphology cluster (r={best_corr:.2f})"

                    if self._pvc_plugin is not None:
                        hf_emg, b_step, non_flat = _compute_local_2s_sqi(signal, r_idx, self.fs)
                        sqi_veto = (
                            hf_emg > self.sqi_hf_emg_thresh
                            or b_step > self.sqi_step_thresh
                            or non_flat < self.sqi_non_flat_min
                        )
                        if sqi_veto:
                            if b_class == BeatClass.PVC:
                                b_class = BeatClass.NORMAL
                                confidence = 0.80
                                rationale = (
                                    f"Hamilton + SQI Veto: Artifact blocked PVC seeding "
                                    f"(hf={hf_emg:.2f}, step={b_step:.2f}, non_flat={non_flat:.2f})"
                                )
                        else:
                            dom_area = dom_tmpl.mean_signed_area if dom_tmpl is not None else 0.0
                            dom_p2p = dom_tmpl.mean_amplitude_mv if dom_tmpl is not None else 1.0
                            ctx = BeatContext(
                                qrs_width_ratio=float(qrs_dur_ms / max(dom_width_ms, 1e-6)),
                                qrs_dur_ms=float(qrs_dur_ms),
                                best_corr=float(best_corr),
                                signed_area_ratio=float(beat_signed_area / max(abs(dom_area), 1e-6)),
                                polarity_flipped=bool(is_polarity_inverted),
                                p2p_ratio=float(p2p / max(dom_p2p, 1e-6)),
                                unit_slice_8bin=_downsample_8bin(unit_slice),
                                pre_ratio=float(pre_ratio),
                                post_ratio=float(post_ratio),
                                comp_ratio=float(comp_ratio),
                                is_irregular_rhythm=bool(is_irregular_rhythm),
                                hf_emg_ratio=hf_emg,
                                baseline_step_ratio=b_step,
                                local_non_flat_ratio=non_flat,
                                proposed_class=b_class.value,
                                crit_width=bool(crit_width),
                                crit_inv=bool(crit_inv),
                                in_core=bool(in_core),
                                beat_index=int(i),
                            )
                            try:
                                decision = self._pvc_plugin.evaluate(ctx)
                                if not isinstance(decision, PVCSupportDecision) or decision.action not in (
                                    "KEEP",
                                    "VETO_PVC",
                                    "PROMOTE_PVC",
                                ):
                                    logger.warning(
                                        "PVC support plugin %r returned invalid decision %r; falling back to KEEP.",
                                        self.pvc_support,
                                        decision,
                                    )
                                elif decision.action == "VETO_PVC":
                                    b_class = BeatClass.NORMAL
                                    if decision.confidence > 0.0:
                                        confidence = float(decision.confidence)
                                    rationale = decision.rationale or f"PVC Support ({self.pvc_support}): VETO_PVC -> NORMAL"
                                elif decision.action == "PROMOTE_PVC":
                                    b_class = BeatClass.PVC
                                    if decision.confidence > 0.0:
                                        confidence = float(decision.confidence)
                                    rationale = decision.rationale or f"PVC Support ({self.pvc_support}): PROMOTE_PVC -> PVC"
                            except Exception as exc:
                                logger.warning("PVC support plugin %r evaluate() failed: %s", self.pvc_support, exc)

                if in_core:
                    if len(self.templates) >= self.max_templates:
                        recent_counts = Counter(self.recent_template_ids)
                        normal_sorted = sorted(
                            (t for t in self.templates if t.beat_class == BeatClass.NORMAL),
                            key=lambda t: (recent_counts.get(t.template_id, 0), t.count),
                            reverse=True,
                        )
                        pinned_ids = {self.dominant_template_id} | {t.template_id for t in normal_sorted[:2]}
                        evictable = [t for t in self.templates if t.template_id not in pinned_ids]
                        if not evictable:
                            evictable = [t for t in self.templates if t.template_id != self.dominant_template_id]
                        if evictable:
                            victim = min(
                                evictable,
                                key=lambda t: (recent_counts.get(t.template_id, 0), t.last_seen_beat_idx),
                            )
                            self.templates.remove(victim)

                    new_id = self._next_template_id
                    self._next_template_id += 1
                    self.templates.append(
                        MorphologyTemplate(
                            template_id=new_id,
                            beat_class=b_class,
                            waveform=norm_slice,
                            mean_width_ms=qrs_dur_ms,
                            mean_amplitude_mv=p2p,
                            mean_signed_area=beat_signed_area,
                            polarity_ema=beat_polarity,
                            last_seen_beat_idx=self._global_beat_idx,
                        )
                    )
                    assigned_tmpl_id = new_id

            if in_core:
                if assigned_tmpl_id >= 0:
                    self.recent_template_ids.append(assigned_tmpl_id)

                # Rhythm-aware dominant-normal drift adaptation (blocks sustained VT runs)
                median_hr_bpm = 60.0 / max(running_rr, 0.2)
                is_narrow_non_tachy = (
                    qrs_dur_ms <= 1.15 * dom_width_ms
                    and median_hr_bpm < 130.0
                    and (best_corr >= 0.85 or best_match_tmpl is None)
                )
                is_non_premature = pre_ratio >= self.prematurity_ratio
                self._drift_window.append((assigned_tmpl_id, is_narrow_non_tachy, is_non_premature))

                if assigned_tmpl_id >= 0 and is_narrow_non_tachy:
                    promote = False
                    if not is_irregular_rhythm:
                        if len(self._drift_window) >= 8:
                            tail8 = list(self._drift_window)[-8:]
                            promote = all(tid == assigned_tmpl_id and ok and np_ok for tid, ok, np_ok in tail8)
                    else:
                        qual_count = sum(
                            1 for tid, ok, _ in self._drift_window if tid == assigned_tmpl_id and ok
                        )
                        promote = qual_count >= 8

                    if promote:
                        target_t = next((t for t in self.templates if t.template_id == assigned_tmpl_id), None)
                        if target_t is not None and target_t.beat_class == BeatClass.PVC:
                            target_t.beat_class = BeatClass.NORMAL
                            b_class = BeatClass.NORMAL
                            rationale = "Hamilton OSEA: Drifting narrow-QRS cluster promoted to NORMAL"
                            # Retroactively re-label qualifying prior beats in this chunk
                            back_lo = max(0, len(classified_beats) - 12)
                            for idx_b in range(back_lo, len(classified_beats)):
                                if (
                                    beat_template_ids[idx_b] == assigned_tmpl_id
                                    and classified_beats[idx_b].beat_class == BeatClass.PVC
                                ):
                                    cb_old = classified_beats[idx_b]
                                    classified_beats[idx_b] = ClassifiedBeat(
                                        beat_index=cb_old.beat_index,
                                        r_peak_sample=cb_old.r_peak_sample,
                                        time_sec=cb_old.time_sec,
                                        beat_class=BeatClass.NORMAL,
                                        rhythm_pattern=RhythmPattern.NORMAL_SINUS,
                                        confidence=cb_old.confidence,
                                        features=cb_old.features,
                                        diagnostic_rationale="Hamilton OSEA: Retroactively promoted drifting normal beat",
                                    )

                if b_class == BeatClass.NORMAL:
                    if self._pvc_plugin is not None:
                        dom_area = dom_tmpl.mean_signed_area if dom_tmpl is not None else 0.0
                        dom_p2p = dom_tmpl.mean_amplitude_mv if dom_tmpl is not None else 1.0
                        norm_ctx = BeatContext(
                            qrs_width_ratio=float(qrs_dur_ms / max(dom_width_ms, 1e-6)),
                            qrs_dur_ms=float(qrs_dur_ms),
                            best_corr=float(best_corr),
                            signed_area_ratio=float(beat_signed_area / max(abs(dom_area), 1e-6)),
                            polarity_flipped=bool(is_polarity_inverted),
                            p2p_ratio=float(p2p / max(dom_p2p, 1e-6)),
                            unit_slice_8bin=_downsample_8bin(unit_slice),
                            pre_ratio=float(pre_ratio),
                            post_ratio=float(post_ratio),
                            comp_ratio=float(comp_ratio),
                            is_irregular_rhythm=bool(is_irregular_rhythm),
                            hf_emg_ratio=0.0,
                            baseline_step_ratio=0.0,
                            local_non_flat_ratio=1.0,
                            proposed_class=BeatClass.NORMAL.value,
                            crit_width=False,
                            crit_inv=False,
                            in_core=True,
                            beat_index=int(i),
                        )
                        try:
                            self._pvc_plugin.on_normal_beat(norm_ctx)
                        except Exception as exc:
                            logger.warning("PVC support plugin %r on_normal_beat() failed: %s", self.pvc_support, exc)
                    self._beats_since_normal = 0
                    if is_measured_rr or reset_state:
                        self.rr_history.append(pre_rr)
                        if len(self.rr_history) > 8:
                            self.rr_history.pop(0)
                        running_rr = float(np.median(self.rr_history))
                else:
                    self._beats_since_normal += 1
                    if self._beats_since_normal >= 8 and is_measured_rr and 0.20 <= pre_rr <= 2.0:
                        self.rr_history.append(pre_rr)
                        if len(self.rr_history) > 8:
                            self.rr_history.pop(0)
                        running_rr = float(np.median(self.rr_history))

            features = BeatFeatures(
                pre_rr_sec=pre_rr,
                post_rr_sec=post_rr,
                pre_rr_ratio=pre_ratio,
                post_rr_ratio=post_ratio,
                compensatory_ratio=comp_ratio,
                qrs_duration_ms=qrs_dur_ms,
                qrs_peak_to_peak_mv=p2p,
                qrs_energy=float(np.sum(norm_slice**2)),
                template_correlation=best_corr if best_corr >= 0 else 1.0,
                polarity=int(beat_polarity),
            )

            r_pattern = RhythmPattern.NORMAL_SINUS if b_class == BeatClass.NORMAL else RhythmPattern.ISOLATED_ECTOPIC

            classified_beats.append(
                ClassifiedBeat(
                    beat_index=i,
                    r_peak_sample=r_idx,
                    time_sec=float(r_idx / self.fs),
                    beat_class=b_class,
                    rhythm_pattern=r_pattern,
                    confidence=confidence,
                    features=features,
                    diagnostic_rationale=rationale,
                )
            )
            beat_template_ids.append(assigned_tmpl_id)

        # Promote any dominant morphology cluster (>=45% of beats) to NORMAL (AAMI N-class BBB safeguard)
        if self.templates and n_peaks >= 3:
            dom_all = max(self.templates, key=lambda t: t.count)
            total_seen = sum(t.count for t in self.templates)
            if dom_all.beat_class == BeatClass.PVC and dom_all.count >= max(3, int(0.45 * total_seen)):
                dom_all.beat_class = BeatClass.NORMAL
                for idx_b, tid in enumerate(beat_template_ids):
                    if tid == dom_all.template_id and classified_beats[idx_b].beat_class == BeatClass.PVC:
                        cb = classified_beats[idx_b]
                        classified_beats[idx_b] = ClassifiedBeat(
                            beat_index=cb.beat_index,
                            r_peak_sample=cb.r_peak_sample,
                            time_sec=cb.time_sec,
                            beat_class=BeatClass.NORMAL,
                            rhythm_pattern=RhythmPattern.NORMAL_SINUS,
                            confidence=cb.confidence,
                            features=cb.features,
                            diagnostic_rationale="Hamilton OSEA: Dominant rhythm cluster promoted to NORMAL",
                        )
            self._update_dominant_template()

        # Annotate coupled rhythm sequences (Bigeminy, Trigeminy, Couplets, VT runs)
        classified_beats = detect_rhythm_patterns(classified_beats)

        counts: dict[str, int] = {}
        for b in classified_beats:
            counts[b.beat_class.value] = counts.get(b.beat_class.value, 0) + 1

        total = len(classified_beats)
        pvc = counts.get(BeatClass.PVC.value, 0)
        pac = counts.get(BeatClass.PAC.value, 0)
        pvc_pct = float(pvc / total * 100.0) if total > 0 else 0.0
        burden = float((pvc + pac) / total * 100.0) if total > 0 else 0.0

        summary = {
            "total_beats": total,
            "counts": counts,
            "pvc_count": pvc,
            "pac_count": pac,
            "pvc_percentage": round(pvc_pct, 2),
            "ectopic_burden_pct": round(burden, 2),
            "template_cluster_count": len(self.templates),
            "algorithm": "Hamilton (2002) OSEA Template Matching",
            "af_stabilized": any_af_stabilized,
        }
        return classified_beats, summary
