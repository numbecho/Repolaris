# Arrhythmia Classification, Rhythm Patterns & Holter Trends

Repolaris incorporates an automated beat classification engine, Stage 2 PVC-support plugin hook, clinical annotation manager, Holter trend aggregator, and native **ANSI/AAMI EC57** benchmarking engine built on the **Patrick Hamilton (2002)** OSEA framework.

---

## 1. AAMI EC57 Beat Taxonomy

Individual cardiac cycles follow the five standard ANSI/AAMI EC57 classes:

| Class | Label | Codebase Classification Behavior |
| :--- | :--- | :--- |
| **`N`** | Normal (incl. LBBB/RBBB, nodal escape) | Dominant sinus/baseline rhythm template (`match_threshold = 0.82`). `HamiltonBeatClassifier` seeds the first template as `NORMAL`, protects dominant wide-QRS rhythms (`qrs_dur_ms >= 1.20 * dom_width_ms`), and promotes any cluster reaching `>= 45%` of seen beats to `NORMAL`. |
| **`V`** | Premature Ventricular Contraction (PVC) | Novel-cluster PVC gating in `HamiltonBeatClassifier` triggers on `crit_width` (`qrs_dur_ms >= 1.20 * dom_width_ms` relative to the dominant normal QRS width and `>= 110 ms` with template correlation `best_corr < 0.82`, tightened to `< 0.75` under irregular rhythm) **or** `crit_inv` (polarity inversion, premature `pre_ratio < 0.82` relative to running RR, and `best_corr < 0.65`). Compensatory pause (`comp_ratio = (pre_rr + post_rr) / (2 * running_rr) >= 0.92` and `post_ratio = post_rr / running_rr > 1.12`) boosts confidence to `0.94` rather than acting as a hard gate. |
| **`S`** | Supraventricular Ectopic (PAC) | Reclassified from a matched `NORMAL` template (`best_corr >= 0.82`) when premature (`pre_ratio < 0.82`), narrow (`qrs_dur_ms < 115.0 ms`), and not in an irregular rhythm (`not is_irregular_rhythm`). |
| **`F`** | Fusion Beat | Intermediate hybrid morphology combining normal and ventricular conduction. Emitted only by the standalone single-beat helper `repolaris.detection.classifier.classify_heartbeat()` or manual physician overrides (the default pipeline classifier `HamiltonBeatClassifier` outputs `N`, `V`, and `S` only). |
| **`Q`** | Unknown / Artifact / Paced | Distorted or unclassifiable waveform. Emitted only by standalone `classify_heartbeat()` or manual overrides in `AnnotationManager`. |

---

## 2. Patrick Hamilton (2002) OSEA Template Matching & Stage 2 PVC Plugins

Repolaris implements the public-domain Patrick Hamilton (2002) Open Source ECG Analysis dynamic template-matching classifier (`repolaris.detection.hamilton_classifier`):

* **Asymmetric QRS-Core Template Clustering**: Extracts unit-norm `float32` morphology windows over `[-50 ms, +70 ms]` around each R-peak, compares via dot-product correlation (`match_threshold = 0.82`), and caps clusters at `max_templates = 24` (pinning the dominant and top-2 normal templates during eviction).
* **12.5% Exponential Adaptation**: Updates matched normal templates with an exponential moving average:
  $$T_{n}[k] = (1 - \alpha) T_{n-1}[k] + \alpha \cdot X[k], \quad \alpha = 0.125$$
* **Unclamped S-Wave QRS Width & Drift Promotion**: Estimates QRS duration up to `+120 ms` post-R (`_estimate_qrs_duration_ms`). Rhythm-aware narrow-QRS drift promotion (12-beat `_drift_window`, blocked at `median_hr_bpm >= 130.0`) retroactively re-labels gradual baseline/electrode shifts as `NORMAL`.
* **Running RR History & Streaming Seam Safety**: Tracks a running median of the last 8 normal RR intervals (falling back to non-normal physiological RR `[0.20, 2.0] s` after `_beats_since_normal >= 8` during sustained ectopy) and supports chunked streaming without double-mutating overlap seams (`core_bounds`, `reset_state=False`).
* **Atrial Fibrillation Entropy & Irregularity Stabilizer**: Activates when global 16-bin RR Shannon entropy exceeds `0.75` (`n_peaks > 8`) **or** a rolling 180-beat window has `>= 12` beats with `>= 1/3` showing `|pre_rr - running_rr| / running_rr > 0.125`. When active, it suppresses PAC reclassification, tightens `width_corr_thresh` from `0.82` to `0.75`, and relaxes drift promotion (`>= 8` of 12 beats), while preserving `crit_inv` gating.
* **Mutually Exclusive Stage 2 PVC-Support Plugin Hook (`@register_pvc_support`)**: `HamiltonBeatClassifier(..., pvc_support="none")` (also threaded through `analyze_ecg`, `analyze_ecg_stream`, and CLI `--pvc-support`) keeps Stage 1 Hamilton OSEA always active and optionally runs a single registered `PVCSupportPlugin` (`"none"` / `"hamilton"` bypass Stage 2; comma-separated strings are rejected; see [Developer Guide](https://github.com/numbecho/repolaris/blob/main/docs/dev/Developer-Guide.md) for custom plugin APIs). The built-in **`"gbdt"`** plugin (`src/repolaris/plugins/gbdt.py`) runs pure-NumPy gradient-boosted tree inference using bundled CBOR weights (`src/repolaris/weights/gbdt_weights.cbor`, overridable via `REPOLARIS_PVC_GBDT_WEIGHTS`). `load_weights_file()` (`plugins/base.py`) enforces `.cbor`/`.json` extensions, `os.O_NONBLOCK` + `stat.S_ISREG` regular-file checks, and a `20 MB` ceiling (`MAX_WEIGHTS_BYTES`). Before calling `plugin.evaluate(BeatContext)`, a deterministic 2-second local SQI veto (high-frequency EMG ratio `sqi_hf_emg_thresh=0.45`, step-artifact ratio `sqi_step_thresh=0.55`, `sqi_non_flat_min=0.70`) suppresses noisy artifact segments; plugin exceptions fall back to `"KEEP"`.

```python
from repolaris.detection.hamilton_classifier import HamiltonBeatClassifier

classifier = HamiltonBeatClassifier(fs=500.0, pvc_support="gbdt")  # or "none" for Stage 1 Hamilton OSEA only
classified_beats, summary = classifier.classify_recording(signal, r_peaks)
print(f"Total Beats: {summary['total_beats']} | PVCs: {summary['pvc_count']} | PACs: {summary['pac_count']}")
print(f"Ectopic Burden: {summary['ectopic_burden_pct']:.2f}% | Clusters Created: {summary['template_cluster_count']}")
```

---

## 3. Rhythm Sequence Detection

The engine analyzes temporal coupling patterns across adjacent beats (`classifier.detect_rhythm_patterns` and streaming `_apply_stream_rhythm_patterns`):

* **Bigeminy:** Alternating sinus and ectopic beats (`N - V - N - V`; streaming mode also detects `S` bigeminy).
* **Trigeminy:** Repetitive sequences of two sinus beats followed by one ectopic beat (`N - N - V - N - N - V`; streaming mode also detects `S` trigeminy).
* **Ventricular Couplets:** Paired consecutive ventricular ectopic beats (`V - V`).
* **Ventricular Tachycardia (VT) Runs:** Any run of `>= 3` consecutive ventricular ectopic beats (`V - V - V ...`) is labeled `RhythmPattern.VT_RUN` (no separate heart-rate gate).
* **Sinus Pause (Streaming):** `_apply_stream_rhythm_patterns` also tags beats with `rr_sec >= 2.0 s` as `RhythmPattern.PAUSE`.

---

## 4. Hourly Arrhythmia Trends & Holter Histograms (`trends.py`)

For multi-hour and 24h/48h Holter monitoring, `generate_hourly_trends()` aggregates beat classifications, pauses, and AF episodes into consecutive 1-hour `HourlyTrendBin` epochs:

* **Heart Rate Extrema**: Tracks hourly minimum, mean, and maximum heart rates.
* **Ventricular Ectopy**: Counts all `V` beats (`pvc_count`), ventricular couplets (`couplet_count`, divided by 2), and beats tagged `RhythmPattern.VT_RUN` (`vt_run_count`).
* **Supraventricular Ectopy**: Counts all `S` beats (`pac_count`).
* **Bradyarrhythmias**: Records a single `pause_count` (`RR >= 2.0 s`) and `longest_pause_sec` per hour. On streaming `BeatArrayProxy` inputs (a compact structured NumPy array wrapper used by `analyze_ecg_stream` in place of Python beat dicts), pauses are computed directly from `arr["rr_sec"] >= 2.0` so hourly pause counts are unaffected by `max_events` capping.
* **Hourly AF Burden**: Quantifies seconds and percentage of atrial fibrillation overlap within each epoch.

```python
from repolaris.detection.trends import generate_hourly_trends

trend_report = generate_hourly_trends(
    classified_beats,
    events=clinical_events,
    total_duration_sec=86400.0,
    af_episodes=af_report.episodes,
)
print(f"Total Duration: {trend_report.total_duration_hours:.1f} hours | Total PVCs: {trend_report.total_pvcs}")
for b in trend_report.hourly_bins:
    print(f"Hour {b.hour_index}: Mean HR {b.mean_hr_bpm:.0f} BPM | PVCs: {b.pvc_count} | AF: {b.af_burden_pct:.1f}%")
```

---

## 5. Clinical Events Triage (`events.py`)

`detect_clinical_events(..., max_events=None, stats_out=None, qtc_formula="bazett")` scans both `BeatArrayProxy` and `Sequence[dict]` inputs:

* **Severe QTc Prolongation (`CRITICAL_QTC`):** $QT_c \ge 500\text{ ms}$ (`CRITICAL`).
* **Borderline QTc Prolongation (`BORDERLINE_QTC`):** $QT_c \ge 480\text{ ms}$ (`WARNING`).
* **Abnormally Short QTc (`SHORT_QT`):** $QT_c \le 340\text{ ms}$ (`WARNING`).
* **QTc Formula Selection (`qtc_formula`):** Defaults to `"bazett"` and supports `"fridericia"` for ICH E14 alerting (falling back to `qt_sec` and `rr_sec` in seconds when precomputed `qtc` keys are absent).
* **Sinus Pauses (`PAUSE`):** $RR \ge 2.0\text{ s}$ (`WARNING`) and $RR \ge 2.5\text{ s}$ (`CRITICAL`).
* **Heart Rate Extremes:** `TACHYCARDIA` ($\text{HR} \ge 120.0\text{ BPM}$, `WARNING`), `BRADYCARDIA` ($\text{HR} \le 45.0\text{ BPM}$, `WARNING`), and study `MAX_HR` / `MIN_HR` (`INFO`).
* **Premature Ventricular Contractions (`PVC`):** Emitted (`INFO`) for `beat_class == "V"` (or when `beat_class is None` and `rr_sec < 0.75 * prev_rr and hr > 80`).
* **Priority-Tiered `max_events` Capping:** When `max_events` is set (`analyze_ecg_stream` uses `max_events=2000`), events are retained in a strict 10-rank priority order (`MAX_HR`, `MIN_HR`, `PAUSE`/`CRITICAL`, `CRITICAL_QTC`, `PAUSE`/`WARNING`, `BORDERLINE_QTC`, `SHORT_QT`, `TACHYCARDIA`, `BRADYCARDIA`, `PVC`) with `np.linspace` timeline-spread subsampling on overflowing tiers, and `stats_out` reports `total_events_detected` and `events_truncated`.

---

## 6. ANSI/AAMI EC57 & CSE Benchmarking (`repolaris.benchmarks.ec57`)

Repolaris provides an automated benchmarking suite in `src/repolaris/benchmarks/ec57.py`:

* **`evaluate_qrs_and_classification_ec57()`**: Performs 1-to-1 beat-by-beat (`bxb`, ANSI/AAMI EC57) matching within `±150 ms`, supports `clip_to_ref_span` and `learning_period_sec`, and computes QRS TP/FP/FN, Sensitivity (`Se`), Positive Predictivity (`+P`), Detection Error Rate (`DER`), `F1`, and a 5×5 AAMI confusion matrix over `("N", "S", "V", "F", "Q")`.
* **`evaluate_episode_overlap_ec57()`**: Computes episode-by-episode (`epi`) overlap metrics on a `100 ms` grid.
* **`evaluate_fiducial_delineation_cse()`**: Evaluates Q-onset and T-end errors against published CSE (Common Standards for Quantitative Electrocardiography) Working Party standard-deviation tolerances.

---

## 7. Clinical Annotation Management (`AnnotationManager`)

The `repolaris.detection.annotations` module supports physician beat review:

* **Manual Override Tracking:** `override_beat_label()` updates `target.label` and `target.author` in place on the matched `ECGAnnotation` (logging the prior label via `logger.info`; initial `created_at` uses UTC ISO 8601). If no existing annotation lies within `tolerance_samples=25`, a new annotation is created (falling back to `float(sample) / 500.0` when `fs` is not supplied). `_build_annotation_manager()` in `pipeline.py` caps stored annotations at `max_normal_annotations=5000` and `max_ectopic_annotations=5000`.
* **PhysioNet Text Serialization:** `AnnotationManager.to_physionet_table()` returns an in-memory tab-separated table (`# Time (s)\tSample\tType\tSub\tReviewer\tNotes`) ready for export or cross-platform validation.
