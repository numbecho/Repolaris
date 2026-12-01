"""Clinical ECG Event Detection Engine.

Scans cardiac beat series to identify and classify salient clinical events:
- Repolarization: Severe QTc Prolongation (>=500 ms), Borderline Prolongation (>=480 ms), Short QT (<=340 ms)
- Conduction / Rhythm: Sinus Pauses (RR >= 2.0s / 2.5s)
- Rate Extremes: Severe Bradycardia (<=45 BPM), Severe Tachycardia (>=120 BPM), Study Min/Max HR
- Ectopics: Premature Ventricular Contractions (PVCs, via AAMI beat_class == 'V' or prematurity fallback)
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import Any

import numpy as np


@dataclass
class ECGEvent:
    timestamp_sec: float
    event_type: str
    severity: str
    metric_value: float
    unit: str
    beat_index: int
    description: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _detect_clinical_events_proxy(
    beats: Any,
    fs: float,
    qtc_critical_thresh_ms: float,
    qtc_warning_thresh_ms: float,
    short_qt_thresh_ms: float,
    pause_thresh_sec: float,
    tachy_thresh_bpm: float,
    brady_thresh_bpm: float,
    max_events: int | None,
    stats_out: dict[str, Any] | None,
    qtc_formula: str = "bazett",
) -> list[ECGEvent]:
    """Vectorized NumPy fast path for BeatArrayProxy with in-producer severity-prioritized capping."""
    arr = beats._arr
    n = len(arr)
    if n == 0:
        if stats_out is not None:
            stats_out["total_events_detected"] = 0
            stats_out["events_truncated"] = False
        return []

    arr_fs = float(getattr(beats, "_fs", fs)) or fs
    times = arr["r_peak_sample"].astype(np.float64) / arr_fs
    rr = arr["rr_sec"].astype(np.float64)
    qt = arr["qt_sec"].astype(np.float64)
    bc = arr["beat_class_code"]

    valid_rr = np.isfinite(rr) & (rr > 0.0)
    hrs = np.full(n, np.nan, dtype=np.float64)
    hrs[valid_rr] = 60.0 / rr[valid_rr]

    qtc_b = np.full(n, np.nan, dtype=np.float64)
    valid_qtc = valid_rr & np.isfinite(qt) & (qt > 0.0)
    if qtc_formula.strip().lower() == "fridericia":
        qtc_b[valid_qtc] = (qt[valid_qtc] / np.cbrt(rr[valid_qtc])) * 1000.0
    else:
        qtc_b[valid_qtc] = (qt[valid_qtc] / np.sqrt(rr[valid_qtc])) * 1000.0

    # Collect indices by category without materializing beat dicts
    pause_crit_idx = np.flatnonzero(rr >= 2.5)
    pause_warn_idx = np.flatnonzero((rr >= pause_thresh_sec) & (rr < 2.5))
    qtc_crit_idx = np.flatnonzero(qtc_b >= qtc_critical_thresh_ms)
    qtc_warn_idx = np.flatnonzero((qtc_b >= qtc_warning_thresh_ms) & (qtc_b < qtc_critical_thresh_ms))
    short_qt_idx = np.flatnonzero(qtc_b <= short_qt_thresh_ms)
    tachy_idx = np.flatnonzero(hrs >= tachy_thresh_bpm)
    brady_idx = np.flatnonzero(hrs <= brady_thresh_bpm)
    pvc_idx = np.flatnonzero(bc == 1)  # BeatClass.PVC code == 1 (matches pipeline._BEAT_CLASSES)

    valid_hr_idx = np.flatnonzero(np.isfinite(hrs) & (hrs > 0.0))
    n_extremes = 2 if len(valid_hr_idx) > 0 else 0

    total_detected = (
        len(pause_crit_idx)
        + len(pause_warn_idx)
        + len(qtc_crit_idx)
        + len(qtc_warn_idx)
        + len(short_qt_idx)
        + len(tachy_idx)
        + len(brady_idx)
        + len(pvc_idx)
        + n_extremes
    )

    budget = total_detected if max_events is None else max(0, int(max_events))
    truncated = max_events is not None and total_detected > budget
    if stats_out is not None:
        stats_out["total_events_detected"] = int(total_detected)
        stats_out["events_truncated"] = bool(truncated)

    events: list[ECGEvent] = []

    # Priority 0: Always preserve study MAX_HR / MIN_HR extremes first (within budget)
    if len(valid_hr_idx) > 0 and budget > 0:
        valid_hrs = hrs[valid_hr_idx]
        max_beat = int(valid_hr_idx[int(np.argmax(valid_hrs))])
        min_beat = int(valid_hr_idx[int(np.argmin(valid_hrs))])
        if len(events) < budget:
            events.append(
                ECGEvent(
                    timestamp_sec=float(times[max_beat]),
                    event_type="MAX_HR",
                    severity="INFO",
                    metric_value=float(hrs[max_beat]),
                    unit="BPM",
                    beat_index=max_beat,
                    description=f"Maximum Heart Rate: {hrs[max_beat]:.1f} BPM",
                )
            )
        if len(events) < budget:
            events.append(
                ECGEvent(
                    timestamp_sec=float(times[min_beat]),
                    event_type="MIN_HR",
                    severity="INFO",
                    metric_value=float(hrs[min_beat]),
                    unit="BPM",
                    beat_index=min_beat,
                    description=f"Minimum Heart Rate: {hrs[min_beat]:.1f} BPM",
                )
            )

    def _emit(
        indices: np.ndarray,
        ev_type: str,
        severity: str,
        vals: np.ndarray,
        unit: str,
        desc_fmt: str,
    ) -> None:
        rem = budget - len(events)
        if rem <= 0 or len(indices) == 0:
            return
        sel = indices[np.linspace(0, len(indices) - 1, rem, dtype=int)] if len(indices) > rem else indices
        for idx_raw in sel:
            idx = int(idx_raw)
            v = float(vals[idx])
            events.append(
                ECGEvent(
                    timestamp_sec=float(times[idx]),
                    event_type=ev_type,
                    severity=severity,
                    metric_value=v,
                    unit=unit,
                    beat_index=idx,
                    description=desc_fmt.format(v),
                )
            )

    # Priority 1: CRITICAL (PAUSE >= 2.5s, CRITICAL_QTC)
    _emit(pause_crit_idx, "PAUSE", "CRITICAL", rr, "s", "Sinus pause of {:.2f} s")
    _emit(qtc_crit_idx, "CRITICAL_QTC", "CRITICAL", qtc_b, "ms", "Severe QTc prolongation: {:.1f} ms")

    # Priority 2: WARNING (PAUSE 2.0-2.5s, BORDERLINE_QTC, SHORT_QT, TACHYCARDIA, BRADYCARDIA)
    _emit(pause_warn_idx, "PAUSE", "WARNING", rr, "s", "Sinus pause of {:.2f} s")
    _emit(qtc_warn_idx, "BORDERLINE_QTC", "WARNING", qtc_b, "ms", "Prolonged QTc: {:.1f} ms")
    _emit(short_qt_idx, "SHORT_QT", "WARNING", qtc_b, "ms", "Abnormally short QTc: {:.1f} ms")
    _emit(tachy_idx, "TACHYCARDIA", "WARNING", hrs, "BPM", "Tachycardia episode: {:.1f} BPM")
    _emit(brady_idx, "BRADYCARDIA", "WARNING", hrs, "BPM", "Bradycardia episode: {:.1f} BPM")

    # Priority 3: INFO (PVCs)
    _emit(pvc_idx, "PVC", "INFO", rr, "s", "Premature ventricular ectopic beat")

    events.sort(key=lambda ev: ev.timestamp_sec)
    return events


def detect_clinical_events(
    beats: Sequence[dict[str, Any]],
    fs: float = 500.0,
    qtc_critical_thresh_ms: float = 500.0,
    qtc_warning_thresh_ms: float = 480.0,
    short_qt_thresh_ms: float = 340.0,
    pause_thresh_sec: float = 2.0,
    tachy_thresh_bpm: float = 120.0,
    brady_thresh_bpm: float = 45.0,
    *,
    max_events: int | None = None,
    stats_out: dict[str, Any] | None = None,
    qtc_formula: str = "bazett",
) -> list[ECGEvent]:
    """Scans a list of analyzed beats and flags all clinically salient episodes."""
    if not beats:
        if stats_out is not None:
            stats_out["total_events_detected"] = 0
            stats_out["events_truncated"] = False
        return []

    if hasattr(beats, "_arr") and hasattr(beats, "_fs"):
        return _detect_clinical_events_proxy(
            beats,
            fs=fs,
            qtc_critical_thresh_ms=qtc_critical_thresh_ms,
            qtc_warning_thresh_ms=qtc_warning_thresh_ms,
            short_qt_thresh_ms=short_qt_thresh_ms,
            pause_thresh_sec=pause_thresh_sec,
            tachy_thresh_bpm=tachy_thresh_bpm,
            brady_thresh_bpm=brady_thresh_bpm,
            max_events=max_events,
            stats_out=stats_out,
            qtc_formula=qtc_formula,
        )

    events: list[ECGEvent] = []
    hrs: list[float] = []
    valid_hr_beats: list[int] = []

    for i, beat in enumerate(beats):
        t_sec = beat["time_sec"]
        rr_sec = beat.get("rr_sec", 0.0)
        raw_hr = beat.get("hr_bpm")
        hr = float(raw_hr) if (raw_hr is not None and not np.isnan(raw_hr)) else np.nan

        use_fri = qtc_formula.strip().lower() == "fridericia"
        qtc_map = beat.get("qtc") or {}
        raw_qtc = qtc_map.get("fridericia_ms") if use_fri else qtc_map.get("bazett_ms")
        if raw_qtc is None and beat.get("qt_sec") is not None and np.isfinite(rr_sec) and rr_sec > 0.0:
            qt_s = float(beat["qt_sec"])
            if np.isfinite(qt_s) and qt_s > 0.0:
                raw_qtc = (qt_s / (np.cbrt(rr_sec) if use_fri else np.sqrt(rr_sec))) * 1000.0
        qtc_b = float(raw_qtc) if (raw_qtc is not None and np.isfinite(raw_qtc)) else np.nan

        if not np.isnan(hr) and hr > 0:
            hrs.append(hr)
            valid_hr_beats.append(i)

        # 1. Sinus Pauses / Asystole (RR >= threshold)
        if rr_sec >= pause_thresh_sec:
            sev = "CRITICAL" if rr_sec >= 2.5 else "WARNING"
            events.append(ECGEvent(
                timestamp_sec=float(t_sec),
                event_type="PAUSE",
                severity=sev,
                metric_value=float(rr_sec),
                unit="s",
                beat_index=i,
                description=f"Sinus pause of {rr_sec:.2f} s",
            ))

        # 2. Severe QTc Prolongation (Torsades de Pointes risk)
        if not np.isnan(qtc_b):
            if qtc_b >= qtc_critical_thresh_ms:
                events.append(ECGEvent(
                    timestamp_sec=float(t_sec),
                    event_type="CRITICAL_QTC",
                    severity="CRITICAL",
                    metric_value=float(qtc_b),
                    unit="ms",
                    beat_index=i,
                    description=f"Severe QTc prolongation: {qtc_b:.1f} ms",
                ))
            elif qtc_b >= qtc_warning_thresh_ms:
                events.append(ECGEvent(
                    timestamp_sec=float(t_sec),
                    event_type="BORDERLINE_QTC",
                    severity="WARNING",
                    metric_value=float(qtc_b),
                    unit="ms",
                    beat_index=i,
                    description=f"Prolonged QTc: {qtc_b:.1f} ms",
                ))
            elif qtc_b <= short_qt_thresh_ms:
                events.append(ECGEvent(
                    timestamp_sec=float(t_sec),
                    event_type="SHORT_QT",
                    severity="WARNING",
                    metric_value=float(qtc_b),
                    unit="ms",
                    beat_index=i,
                    description=f"Abnormally short QTc: {qtc_b:.1f} ms",
                ))

        # 3. Tachycardia & Bradycardia runs
        if not np.isnan(hr):
            if hr >= tachy_thresh_bpm:
                events.append(ECGEvent(
                    timestamp_sec=float(t_sec),
                    event_type="TACHYCARDIA",
                    severity="WARNING",
                    metric_value=float(hr),
                    unit="BPM",
                    beat_index=i,
                    description=f"Tachycardia episode: {hr:.1f} BPM",
                ))
            elif hr <= brady_thresh_bpm:
                events.append(ECGEvent(
                    timestamp_sec=float(t_sec),
                    event_type="BRADYCARDIA",
                    severity="WARNING",
                    metric_value=float(hr),
                    unit="BPM",
                    beat_index=i,
                    description=f"Bradycardia episode: {hr:.1f} BPM",
                ))

        # 4. Premature Ventricular Contractions (PVCs)
        b_class = beat.get("beat_class")
        if b_class == "V":
            events.append(ECGEvent(
                timestamp_sec=float(t_sec),
                event_type="PVC",
                severity="INFO",
                metric_value=float(rr_sec),
                unit="s",
                beat_index=i,
                description=str(beat.get("diagnostic_rationale", "Premature ventricular ectopic beat")),
            ))
        elif b_class is None and i >= 2:
            prev_rr = beats[i - 1].get("rr_sec", 1.0)
            if rr_sec < 0.75 * prev_rr and hr > 80:
                events.append(ECGEvent(
                    timestamp_sec=float(t_sec),
                    event_type="PVC",
                    severity="INFO",
                    metric_value=float(rr_sec),
                    unit="s",
                    beat_index=i,
                    description="Premature ventricular ectopic beat",
                ))

    # 5. Flag Study Extremes (Max HR and Min HR of the entire recording)
    if hrs:
        max_idx = int(np.argmax(hrs))
        min_idx = int(np.argmin(hrs))
        max_beat = valid_hr_beats[max_idx]
        min_beat = valid_hr_beats[min_idx]

        events.append(ECGEvent(
            timestamp_sec=float(beats[max_beat]["time_sec"]),
            event_type="MAX_HR",
            severity="INFO",
            metric_value=float(hrs[max_idx]),
            unit="BPM",
            beat_index=max_beat,
            description=f"Maximum Heart Rate: {hrs[max_idx]:.1f} BPM",
        ))

        events.append(ECGEvent(
            timestamp_sec=float(beats[min_beat]["time_sec"]),
            event_type="MIN_HR",
            severity="INFO",
            metric_value=float(hrs[min_idx]),
            unit="BPM",
            beat_index=min_beat,
            description=f"Minimum Heart Rate: {hrs[min_idx]:.1f} BPM",
        ))

    total_detected = len(events)
    truncated = False
    if max_events is not None and total_detected > max_events:
        truncated = True
        budget = max(0, int(max_events))
        tier_order = {
            ("MAX_HR", "INFO"): 0,
            ("MIN_HR", "INFO"): 1,
            ("PAUSE", "CRITICAL"): 2,
            ("CRITICAL_QTC", "CRITICAL"): 3,
            ("PAUSE", "WARNING"): 4,
            ("BORDERLINE_QTC", "WARNING"): 5,
            ("SHORT_QT", "WARNING"): 6,
            ("TACHYCARDIA", "WARNING"): 7,
            ("BRADYCARDIA", "WARNING"): 8,
            ("PVC", "INFO"): 9,
        }
        tiers: dict[int, list[ECGEvent]] = {}
        for ev in events:
            t_key = tier_order.get((ev.event_type, ev.severity), 10)
            tiers.setdefault(t_key, []).append(ev)
        selected: list[ECGEvent] = []
        for t_key in sorted(tiers.keys()):
            rem = budget - len(selected)
            if rem <= 0:
                break
            tier_evs = sorted(tiers[t_key], key=lambda e: e.timestamp_sec)
            if len(tier_evs) > rem:
                pick = np.linspace(0, len(tier_evs) - 1, rem, dtype=int)
                selected.extend(tier_evs[int(k)] for k in pick)
            else:
                selected.extend(tier_evs)
        events = sorted(selected, key=lambda e: e.timestamp_sec)

    if stats_out is not None:
        stats_out["total_events_detected"] = total_detected
        stats_out["events_truncated"] = truncated

    events.sort(key=lambda ev: ev.timestamp_sec)
    return events
