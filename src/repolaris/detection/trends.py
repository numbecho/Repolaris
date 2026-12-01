"""
Hourly Arrhythmia Trend Histograms and Holter Summary Module.

Generates clinical hourly distribution tables and trend breakdowns for 24h/48h Holter monitoring:
- Hourly heart rate extremes (Min HR, Mean HR, Max HR)
- Ventricular ectopy trends (Total PVCs, Couplets, Triplets / Runs of VT, Bigeminy episodes)
- Supraventricular ectopy trends (Total PACs, SVEB runs, AF burden seconds/percentage)
- Bradyarrhythmia trends (Sinus Pauses >= 2.0s, Pauses >= 2.5s, Asystole)
- Binned histogram serialization for clinical report tables and graphical histograms.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import Any

import numpy as np

from repolaris.detection.classifier import BeatClass, ClassifiedBeat, RhythmPattern


@dataclass
class HourlyTrendBin:
    """Arrhythmia and rate statistics aggregated across a 1-hour recording epoch."""
    hour_index: int
    start_time_sec: float
    end_time_sec: float
    total_beats: int
    mean_hr_bpm: float
    min_hr_bpm: float
    max_hr_bpm: float
    pvc_count: int
    pac_count: int
    couplet_count: int
    vt_run_count: int
    pause_count: int
    longest_pause_sec: float
    af_burden_sec: float
    af_burden_pct: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class HolterTrendReport:
    """Holter 24h/48h multi-hour summary and hourly breakdown report."""
    total_duration_hours: float
    total_beats: int
    overall_mean_hr: float
    overall_min_hr: float
    overall_max_hr: float
    total_pvcs: int
    total_pacs: int
    total_couplets: int
    total_vt_runs: int
    total_pauses: int
    max_pause_sec: float
    total_af_sec: float
    overall_af_burden_pct: float
    hourly_bins: list[HourlyTrendBin]

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["hourly_bins"] = [b.to_dict() for b in self.hourly_bins]
        return d


def _generate_hourly_trends_proxy(
    classified_beats: Any,
    total_duration_sec: float | None,
    bin_size_sec: float,
    af_episodes: list[Any] | None,
) -> HolterTrendReport:
    """Vectorized O(N) hourly trend aggregation directly over BeatArrayProxy structured arrays."""
    arr = classified_beats._arr
    n = len(arr)
    if n == 0:
        return HolterTrendReport(
            total_duration_hours=0.0,
            total_beats=0,
            overall_mean_hr=0.0,
            overall_min_hr=0.0,
            overall_max_hr=0.0,
            total_pvcs=0,
            total_pacs=0,
            total_couplets=0,
            total_vt_runs=0,
            total_pauses=0,
            max_pause_sec=0.0,
            total_af_sec=0.0,
            overall_af_burden_pct=0.0,
            hourly_bins=[],
        )

    fs = float(classified_beats._fs)
    times = arr["r_peak_sample"].astype(np.float64) / fs
    rrs = arr["rr_sec"].astype(np.float64)
    bc = arr["beat_class_code"]
    rc = arr["rhythm_code"]

    t_start = 0.0
    t_end = float(total_duration_sec) if total_duration_sec is not None else float(np.max(times))
    t_end = max(t_end, t_start + 1.0)
    dur_total = t_end - t_start

    num_bins = max(1, int(np.ceil(dur_total / bin_size_sec)))
    bin_indices = np.floor(times / bin_size_sec).astype(np.int64)

    parsed_af: list[tuple[float, float]] = []
    if af_episodes:
        for ep in af_episodes:
            s_t = ep.get("start_time_sec") if isinstance(ep, dict) else getattr(ep, "start_time_sec", 0.0)
            e_t = ep.get("end_time_sec") if isinstance(ep, dict) else getattr(ep, "end_time_sec", 0.0)
            parsed_af.append((float(s_t), float(e_t)))

    # Code constants matching pipeline.py _BEAT_CLASSES / _RHYTHM_PATTERNS
    # BeatClass: NORMAL=0, PVC=1, PAC=2; RhythmPattern: COUPLET=3, VT_RUN=4
    bins: list[HourlyTrendBin] = []
    for b_idx in range(num_bins):
        b_start = b_idx * bin_size_sec
        b_end = min(dur_total, (b_idx + 1) * bin_size_sec)
        actual_dur = max(1.0, b_end - b_start)

        af_dur = 0.0
        for s_t, e_t in parsed_af:
            overlap = max(0.0, min(b_end, e_t) - max(b_start, s_t))
            af_dur += overlap
        af_dur = min(af_dur, actual_dur)
        af_pct = (af_dur / actual_dur * 100.0) if actual_dur > 0 else 0.0

        mask = (bin_indices == b_idx) & (times >= b_start) & (times < b_end)
        cnt = int(np.sum(mask))
        if cnt == 0:
            bins.append(
                HourlyTrendBin(
                    hour_index=b_idx + 1,
                    start_time_sec=round(b_start, 2),
                    end_time_sec=round(b_end, 2),
                    total_beats=0,
                    mean_hr_bpm=0.0,
                    min_hr_bpm=0.0,
                    max_hr_bpm=0.0,
                    pvc_count=0,
                    pac_count=0,
                    couplet_count=0,
                    vt_run_count=0,
                    pause_count=0,
                    longest_pause_sec=0.0,
                    af_burden_sec=round(af_dur, 1),
                    af_burden_pct=round(af_pct, 2),
                )
            )
            continue

        b_rrs = rrs[mask]
        valid_rr = b_rrs[b_rrs > 0.2]
        if valid_rr.size > 0:
            b_hrs = 60.0 / valid_rr
            mean_hr = float(np.mean(b_hrs))
            min_hr = float(np.min(b_hrs))
            max_hr = float(np.max(b_hrs))
        else:
            mean_hr = min_hr = max_hr = 75.0

        b_bc = bc[mask]
        b_rc = rc[mask]
        pvc_cnt = int(np.sum(b_bc == 1))
        pac_cnt = int(np.sum(b_bc == 2))
        couplet_cnt = int(np.sum(b_rc == 3)) // 2
        vt_cnt = int(np.sum(b_rc == 4))

        # Exact hourly pauses directly from beat_arr["rr_sec"] >= 2.0 (immune to event list capping)
        b_pauses = b_rrs[b_rrs >= 2.0]
        pause_cnt = int(b_pauses.size)
        longest_p = float(np.max(b_pauses)) if pause_cnt > 0 else 0.0

        bins.append(
            HourlyTrendBin(
                hour_index=b_idx + 1,
                start_time_sec=round(b_start, 2),
                end_time_sec=round(b_end, 2),
                total_beats=cnt,
                mean_hr_bpm=round(mean_hr, 1),
                min_hr_bpm=round(min_hr, 1),
                max_hr_bpm=round(max_hr, 1),
                pvc_count=pvc_cnt,
                pac_count=pac_cnt,
                couplet_count=couplet_cnt,
                vt_run_count=vt_cnt,
                pause_count=pause_cnt,
                longest_pause_sec=round(longest_p, 2),
                af_burden_sec=round(af_dur, 1),
                af_burden_pct=round(af_pct, 2),
            )
        )

    valid_all_rr = rrs[rrs > 0.2]
    if valid_all_rr.size > 0:
        all_hrs = 60.0 / valid_all_rr
        o_mean = float(np.mean(all_hrs))
        o_min = float(np.min(all_hrs))
        o_max = float(np.max(all_hrs))
    else:
        o_mean = o_min = o_max = 75.0

    total_af = sum(b.af_burden_sec for b in bins)
    overall_af_pct = (total_af / dur_total * 100.0) if dur_total > 0 else 0.0

    return HolterTrendReport(
        total_duration_hours=round(dur_total / 3600.0, 2),
        total_beats=n,
        overall_mean_hr=round(o_mean, 1),
        overall_min_hr=round(o_min, 1),
        overall_max_hr=round(o_max, 1),
        total_pvcs=sum(b.pvc_count for b in bins),
        total_pacs=sum(b.pac_count for b in bins),
        total_couplets=sum(b.couplet_count for b in bins),
        total_vt_runs=sum(b.vt_run_count for b in bins),
        total_pauses=sum(b.pause_count for b in bins),
        max_pause_sec=round(max((b.longest_pause_sec for b in bins), default=0.0), 2),
        total_af_sec=round(total_af, 1),
        overall_af_burden_pct=round(min(100.0, overall_af_pct), 2),
        hourly_bins=bins,
    )


def generate_hourly_trends(
    classified_beats: Sequence[ClassifiedBeat],
    events: list[dict[str, Any]] | None = None,
    total_duration_sec: float | None = None,
    bin_size_sec: float = 3600.0,
    af_episodes: list[Any] | None = None,
) -> HolterTrendReport:
    """Aggregates beat-by-beat classifications and events into hourly trend bins."""
    if not classified_beats:
        return HolterTrendReport(
            total_duration_hours=0.0,
            total_beats=0,
            overall_mean_hr=0.0,
            overall_min_hr=0.0,
            overall_max_hr=0.0,
            total_pvcs=0,
            total_pacs=0,
            total_couplets=0,
            total_vt_runs=0,
            total_pauses=0,
            max_pause_sec=0.0,
            total_af_sec=0.0,
            overall_af_burden_pct=0.0,
            hourly_bins=[],
        )

    if hasattr(classified_beats, "_arr") and hasattr(classified_beats, "_fs"):
        return _generate_hourly_trends_proxy(
            classified_beats,
            total_duration_sec=total_duration_sec,
            bin_size_sec=bin_size_sec,
            af_episodes=af_episodes,
        )

    t_start = 0.0
    t_end = total_duration_sec if total_duration_sec is not None else max(b.time_sec for b in classified_beats)
    t_end = max(t_end, t_start + 1.0)
    dur_total = t_end - t_start

    num_bins = max(1, int(np.ceil(dur_total / bin_size_sec)))
    bins: list[HourlyTrendBin] = []

    # Map events into lookup by timestamp
    pause_events = []
    if events:
        for ev in events:
            ev_type = ev.get("event_type") if isinstance(ev, dict) else getattr(ev, "event_type", "")
            if ev_type == "PAUSE":
                t = ev.get("timestamp_sec") if isinstance(ev, dict) else getattr(ev, "timestamp_sec", 0.0)
                dur = ev.get("metric_value") if isinstance(ev, dict) else getattr(ev, "metric_value", 0.0)
                pause_events.append((t, dur))

    # Parse AF episodes for interval overlap
    parsed_af = []
    if af_episodes:
        for ep in af_episodes:
            s_t = ep.get("start_time_sec") if isinstance(ep, dict) else getattr(ep, "start_time_sec", 0.0)
            e_t = ep.get("end_time_sec") if isinstance(ep, dict) else getattr(ep, "end_time_sec", 0.0)
            parsed_af.append((s_t, e_t))

    for b_idx in range(num_bins):
        b_start = b_idx * bin_size_sec
        b_end = min(dur_total, (b_idx + 1) * bin_size_sec)
        actual_dur = max(1.0, b_end - b_start)

        # Filter beats in this bin
        bin_beats = [b for b in classified_beats if b_start <= b.time_sec < b_end]

        # Calculate AF overlap in this epoch
        af_dur = 0.0
        for s_t, e_t in parsed_af:
            overlap = max(0.0, min(b_end, e_t) - max(b_start, s_t))
            af_dur += overlap
        af_dur = min(af_dur, actual_dur)
        af_pct = (af_dur / actual_dur * 100.0) if actual_dur > 0 else 0.0

        if not bin_beats:
            bins.append(
                HourlyTrendBin(
                    hour_index=b_idx + 1,
                    start_time_sec=round(b_start, 2),
                    end_time_sec=round(b_end, 2),
                    total_beats=0,
                    mean_hr_bpm=0.0,
                    min_hr_bpm=0.0,
                    max_hr_bpm=0.0,
                    pvc_count=0,
                    pac_count=0,
                    couplet_count=0,
                    vt_run_count=0,
                    pause_count=0,
                    longest_pause_sec=0.0,
                    af_burden_sec=round(af_dur, 1),
                    af_burden_pct=round(af_pct, 2),
                )
            )
            continue

        # Heart rates
        rrs = [b.features.pre_rr_sec for b in bin_beats if b.features.pre_rr_sec > 0.2]
        hrs = [60.0 / r for r in rrs] if rrs else [75.0]
        mean_hr = float(np.mean(hrs))
        min_hr = float(np.min(hrs))
        max_hr = float(np.max(hrs))

        # Ectopic counts
        pvc_cnt = sum(1 for b in bin_beats if b.beat_class == BeatClass.PVC)
        pac_cnt = sum(1 for b in bin_beats if b.beat_class == BeatClass.PAC)
        couplet_cnt = sum(1 for b in bin_beats if b.rhythm_pattern == RhythmPattern.COUPLET) // 2
        vt_cnt = sum(1 for b in bin_beats if b.rhythm_pattern == RhythmPattern.VT_RUN)

        # Pauses in bin
        bin_pauses = [p_dur for p_t, p_dur in pause_events if b_start <= p_t < b_end]
        pause_cnt = len(bin_pauses)
        longest_p = max(bin_pauses, default=0.0)

        bins.append(
            HourlyTrendBin(
                hour_index=b_idx + 1,
                start_time_sec=round(b_start, 2),
                end_time_sec=round(b_end, 2),
                total_beats=len(bin_beats),
                mean_hr_bpm=round(mean_hr, 1),
                min_hr_bpm=round(min_hr, 1),
                max_hr_bpm=round(max_hr, 1),
                pvc_count=pvc_cnt,
                pac_count=pac_cnt,
                couplet_count=couplet_cnt,
                vt_run_count=vt_cnt,
                pause_count=pause_cnt,
                longest_pause_sec=round(longest_p, 2),
                af_burden_sec=round(af_dur, 1),
                af_burden_pct=round(af_pct, 2),
            )
        )

    all_rrs = [b.features.pre_rr_sec for b in classified_beats if b.features.pre_rr_sec > 0.2]
    all_hrs = [60.0 / r for r in all_rrs] if all_rrs else [75.0]

    total_af = sum(b.af_burden_sec for b in bins)
    overall_af_pct = (total_af / dur_total * 100.0) if dur_total > 0 else 0.0

    return HolterTrendReport(
        total_duration_hours=round(dur_total / 3600.0, 2),
        total_beats=len(classified_beats),
        overall_mean_hr=round(float(np.mean(all_hrs)), 1),
        overall_min_hr=round(float(np.min(all_hrs)), 1),
        overall_max_hr=round(float(np.max(all_hrs)), 1),
        total_pvcs=sum(b.pvc_count for b in bins),
        total_pacs=sum(b.pac_count for b in bins),
        total_couplets=sum(b.couplet_count for b in bins),
        total_vt_runs=sum(b.vt_run_count for b in bins),
        total_pauses=sum(b.pause_count for b in bins),
        max_pause_sec=round(max((b.longest_pause_sec for b in bins), default=0.0), 2),
        total_af_sec=round(total_af, 1),
        overall_af_burden_pct=round(min(100.0, overall_af_pct), 2),
        hourly_bins=bins,
    )
