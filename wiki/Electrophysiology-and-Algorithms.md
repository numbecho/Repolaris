# Electrophysiological Foundations and Algorithms

Repolaris implements literature-based signal processing and electrophysiological algorithms for ventricular repolarization research, autonomic profiling, and ambulatory Holter analysis.

---

## 0. Signal Conditioning Pipeline (`preprocessing/`)

Before fiducial delineation, `analyze_ecg` / `analyze_ecg_stream` condition each lead in four deterministic steps:
1. **Non-Finite Sanitization (`_sanitize_raw_signal` / `_sanitize_nonfinite`):** In `analyze_ecg`, `_sanitize_raw_signal` linearly interpolates isolated `NaN`/`Inf` ADC glitches (rejecting all-`NaN` leads as `flatline_or_short`) before SQI and filtering; Stage 1 SQI evaluates raw unsanitized arrays fail-closed when `evaluate_lead_quality()` / `rank_leads_two_stage()` is called directly or during multi-lead auto-lead selection in `analyze_ecg_stream` (where `_condition_signal` invokes `_sanitize_nonfinite`).
2. **Powerline Notch Filter (`notch_filter`):** Zero-phase IIR notch (default `freq=50.0 Hz`, `Q=30.0`, `scipy.signal.iirnotch` + `filtfilt`) with finite-parameter (`fs`, `freq`, `q`) and axis-length `padlen` guards. For 60 Hz regions (e.g., North America), pass `FilterConfig(notch_freq=60.0)` to `analyze_ecg` / `analyze_ecg_stream` or `freq=60.0` to `notch_filter()`.
3. **AHA/ACC/HRS Bandpass Filter (`bandpass_filter`):** Zero-phase 3rd-order Butterworth (`0.05–45.0 Hz`, `FilterConfig.filter_order=3`) implemented via numerically stable second-order sections (`output="sos"`, `scipy.signal.sosfiltfilt`) with adaptive `padlen` guards for short 1D/2D arrays.
4. **Two-Stage Median Baseline Removal (`remove_baseline_wander`):** Cascaded `200 ms` (QRS suppression) and `600 ms` (P/T suppression) median filters with `mode="reflect"`.

---

## 1. Waveform Delineation

### 1.1 R-Peak, Q-Onset, and J-Point Localization
* **R-Peak Localization (`detect_r_peaks` in `qrs.py`):** Supports default `"adaptive_derivative"` (enhanced Pan-Tompkins with 3-tier per-2s-block amplitude flooring down to `0.035 mV` on clean low-amplitude leads, broadband artifact rejection (`2 * thr1` over the adaptive threshold plus `6 * mad_base` over baseline MAD), T-wave slope/amplitude guard `t_wave_slope_ratio=0.60` / `0.60 * ref_r_amp` in `[360, 480] ms`, `1.4 s` silence fallback, optional chunk-level secondary-lead confirmation via `secondary_signal` using an `fs`-invariant `60 ms` `(mV/s)^2` envelope with per-2 s kurtosis/SNR health gating `s_kurt >= 1.5` and `s_snr >= 6.0`, and polarity-locked apex refinement) and selectable `"phasor_slope_adaptive"` (phasor-transform slope variant). On 2–5 lead recordings (`analyze_ecg` and `analyze_ecg_stream(..., lead="auto")`), `pipeline.py` forwards a conditioned sibling lead for secondary confirmation; on `>= 6`-lead recordings, `pipeline.py` fuses R-peaks via majority consensus across the top-5 SQI-ranked leads.
* **Q-Onset & J-Point (`detect_q_onset`, `detect_j_point` in `q_onset.py`):** Clamps `r_peak` to `[0, len(signal) - 1]` up front, searches backward (default `100 ms`) for the Q-wave trough / minimum-gradient baseline inflection, and locates the post-S J-point used by **FDA CiPA sub-intervals** (`compute_cipa_metrics`: $J\text{–}T_{\text{peak}}c = J\text{–}T_{\text{peak}} / RR^{0.58}$, $T_{pe} = T_{\text{end}} - T_{\text{peak}}$, and $T_{pe}/QT$).

### 1.2 T-End Delineation Modes
Repolaris provides **five** built-in T-end delineation algorithms (`detect_t_end` in `t_end.py`, clamping `r_peak` up front and returning `(0, 0)` on empty signals):
1. **Hybrid Steepest Descent (`"hybrid"` — Default):** Combines steepest-descent tangent intersection with the post-T isoelectric baseline, a 15% amplitude threshold crossing, and a sliding-window area fallback for flat or notched T-waves.
2. **ICH E14 Tangent (`"tangent"`):** Formal steepest-descent tangent intersection recommended for Thorough QT clinical trials.
3. **Zhang (2006) Sliding-Window Area (`"zhang_area"` / `"area"` / `"swa"`):** Sliding-window area integration (*Zhang et al., IEEE TBME 2006*) designed for low-amplitude or biphasic T-waves.
4. **Amplitude Threshold (`"threshold"`):** Direct percentage offset along the descending T-wave limb.
5. **Phasor Transform (`"phasor"` / `"phasor_transform"`):** Martínez, Alcaraz & Rieta (2010) phase-angle T-end delineation, also registered as a built-in `"phasor"` plugin in `GLOBAL_PLUGIN_REGISTRY` (see [Developer Guide](https://github.com/numbecho/repolaris/blob/main/docs/dev/Developer-Guide.md) for plugin registration).

---

## 2. Rate-Correction Formulations ($QT_c$)

Measured raw QT intervals ($QT_{\text{ms}}$ in milliseconds) are rate-corrected relative to the preceding cardiac cycle length ($RR$ in seconds, $\text{HR} = 60 / RR$ in BPM):

| Formula | Equation (Output in ms) | Description & Clinical Utility |
| :--- | :--- | :--- |
| **Bazett (1920)** | $QT_c = QT_{\text{ms}} / \sqrt{RR}$ | Clinical standard; overcorrects at tachycardia ($>85\text{ BPM}$) and undercorrects at bradycardia ($<60\text{ BPM}$). |
| **Fridericia (1920)** | $QT_c = QT_{\text{ms}} / \sqrt[3]{RR}$ | Cube-root correction; exhibits less rate-dependent overcorrection during tachycardia than Bazett; preferred in FDA ICH E14 TQT trials. |
| **Framingham (1992)** | $QT_c = QT_{\text{ms}} + 154 \cdot (1 - RR)$ | Linear regression model from 5,018 Framingham Heart Study participants; reduces rate-dependent bias relative to Bazett. |
| **Hodges (1983)** | $QT_c = QT_{\text{ms}} + 1.75 \cdot (\text{HR} - 60)$ | Linear heart-rate formulation widely implemented in hospital telemetry monitors. |
| **Individualized $QT_{c,\text{ind}}$ (2004)** | $QT_{c,\text{ind}} = 1000 \cdot f_{\text{active}}(RR_{\text{eff}} = 1.0\text{ s})$ | Evaluates the active Pueyo (2004) restitution fit (defaults to `preferred_model="linear"`, or lowest-AIC `best_fit` under `qtrr_model="auto_best"`) at $RR_{\text{eff}} = 1.0\text{ s}$ ($60\text{ BPM}$). |

---

## 3. Atrial Fibrillation & Flutter Burden Engine (`af_detector.py`)

Repolaris provides automated detection of sustained Atrial Fibrillation (AF) and Atrial Flutter episodes (returning an empty report when `n_peaks < 10`; default `window_beats = 32`):

### 3.1 Shannon Entropy of RR Distribution
$$H(RR) = -\sum_{i=1}^B p_i \log_2(p_i) \Big/ \log_2(B)$$
Values of normalized entropy $H(RR) \ge 0.68$ indicate chaotic AV conduction.

### 3.2 Median Absolute Difference (MAD) Irregularity
$$\text{Irregularity} = \frac{\text{median}(|RR_{i+1} - RR_i|)}{\text{median}(RR)}$$
Values $\ge 0.12$ indicate rhythm irregularity.

### 3.3 Episode Segmentation, Striding & Burden Percentage
* For large recordings (`len(rr_sec) > 500`), `detect_atrial_fibrillation` strides by `step = max(1, window_beats // 8)` (default 4 beats) and marks `is_af_beat[i : min(n_peaks, i + step + 1)] = True` on qualifying windows.
* Sustained runs satisfying both thresholds for $\ge 30\text{ seconds}$ are isolated as discrete clinical episodes; total recording duration is computed as `(r_peaks[-1] - r_peaks[0]) / fs`:
  $$\text{Burden (\%)} = \frac{\sum \text{Episode Duration}}{\text{Total Recording Duration}} \times 100$$

```python
from repolaris.detection.af_detector import detect_atrial_fibrillation

report = detect_atrial_fibrillation(r_peaks, fs=500.0, min_episode_duration_sec=30.0)
print(f"Total AF Duration: {report.af_total_duration_sec:.1f} s | AF Burden: {report.af_burden_pct:.2f}%")
print(f"Total Episodes: {report.num_episodes} | Longest Episode: {report.longest_episode_sec:.1f} s")
```

---

## 4. Berger QT Variability Index (QTVI) & Poincaré `STV_QT` (`qtvi.py`)

Measures beat-to-beat ventricular repolarization lability (*Berger et al., Circulation 1997*):

$$\text{QTVI} = \log_{10} \left( \frac{\sigma^2_{QT} / \mu^2_{QT}}{\sigma^2_{RR} / \mu^2_{RR}} \right)$$

* Healthy Physiological Baseline: $-1.6$ to $-1.0$; Pathological Vulnerability: $> -0.5$.
* **Numerical & Quantization Guards (`compute_qtvi`):** Requires at least 5 beats (`ddof=1`), floors `var_rr = (0.20 * mean_rr)**2` when `CV_RR < 0.5%` (constant-rate pacing/synthetic records), and clamps `ratio <= 1e-12` to `-12.0`.
* **Berger Resampling & Poincaré Variability:** `resample_berger` maps uneven beat series onto a 4 Hz grid; `compute_qt_variability_poincare` computes short-term ($STV_{QT}$) and long-term ($LTV_{QT}$) repolarization variability.

---

## 5. Domain-Guarded QT-RR Restitution Modeling (`qtrr.py`)

Repolaris fits all **10 biparametric formulations** established by Pueyo et al. (*IEEE TBME 2004*) and Suárez-León et al. (*RIELAC 2018*):

1. **Linear (`linear`):** $QT = \alpha \cdot RR + \beta$
2. **Hyperbolic (`hyperbolic`):** $QT = \frac{\alpha}{RR} + \beta$
3. **Parabolic Power-Law (`parabolic_log`):** $QT = \beta \cdot RR^\alpha \quad (\ln QT = \alpha \ln RR + \ln \beta)$
4. **Logarithmic (`logarithmic`):** $QT = \alpha \cdot \ln(RR) + \beta$
5. **Shifted Logarithmic (`shifted_log`):** $QT = \ln(\alpha \cdot RR + \beta) \quad (\alpha \cdot RR + \beta > 0)$
6. **Exponential (`exponential`):** $QT = \alpha \cdot e^{-RR} + \beta$
7. **Arctangent (`arctan`):** $QT = \alpha \cdot \arctan(RR) + \beta$
8. **Hyperbolic Tangent (`tanh`):** $QT = \alpha \cdot \tanh(RR) + \beta$
9. **Arc-Hyperbolic Sine (`arcsinh`):** $QT = \alpha \cdot \operatorname{arcsinh}(RR) + \beta$
10. **Arc-Hyperbolic Cosine (`arccosh`):** $QT = \alpha \cdot \operatorname{arccosh}(RR + 1) + \beta$

*(Also supports `inverse_exponential`: $QT = \alpha \cdot e^{-1/RR} + \beta$ via `fit_qtrr_model`.)*
`_safe_linear_fit()` uses closed-form 1st-degree least squares with a **Tikhonov low-variance conditioning guard** (`denom = ss_xx + 1e-2` when `x_std < 2e-3`; `well_conditioned=False` if `x_std <= 1e-9` or `qt_at_ref` falls outside `(50.0, 1200.0) ms`), auto-detects ms vs. s inputs, and estimates $QT_{c,\text{ind}} = 1000 \cdot f(1.0\text{ s})$.

---

## 6. Two-Stage Signal Quality Assessment (SQI) (`sqi.py`)

To screen out motion noise, non-finite glitches, and electrode detachment before delineation:
* **Fail-Closed Input Guards:** Any `NaN`/`Inf` sample in raw or conditioned signal immediately rejects the lead (`verdict="POOR"`, `passed_absolute_gate=False`, `snr_db=-20.0`, `failed_criteria=["non_finite"]`); signals with `< 10` samples or `std <= 1e-6` fail with `failed_criteria=["flatline_or_short"]`. When `fs <= 82.0 Hz`, `snr_db` is clamped to `40.0 dB` (`snr_clamped=True`) and the SNR gate is bypassed.
* **Stage 1 (Absolute Physiological Gates — Li, Rajagopalan & Clifford, 2014):** Evaluates five signal metrics: **$p\text{SQI}$** (QRS band `5–15 Hz` power ratio), **$bas\text{SQI}$** (inverse baseline-wander power ratio below `1 Hz`), **`non_flat_ratio`** (fraction of non-flatline samples), **$k\text{SQI}$** (signal kurtosis), and **`snr_db`** (signal-to-noise ratio).
  * **`EXCELLENT`:** $p\text{SQI} \ge 0.50$, $bas\text{SQI} \ge 0.70$, $\text{non-flat} \ge 0.80$, $k\text{SQI} \ge 3.0$, and $\text{SNR} \ge 10.0\text{ dB}$.
  * **`ACCEPTABLE`:** $p\text{SQI} \ge 0.30$, $bas\text{SQI} \ge 0.40$, $\text{non-flat} \ge 0.50$, $k\text{SQI} \ge 1.5$, and $\text{SNR} \ge 3.0\text{ dB}$.
  * **`POOR` (Rejected):** Fails the `ACCEPTABLE` gate. If all leads fail (`quorum_passed=False`), `fallback_lead` prefers non-flatline channels (`non_flat_ratio >= 0.50`) ranked by `snr_db`.
* **Stage 2 (Six-Index Pairwise Voting & T-Amplitude Switch):** Qualified leads undergo pairwise voting across six quality indices (`pSQI`, `basSQI`, `kSQI`, `sSQI` skewness, `snr_db`, and `non_flat_ratio`) yielding $VI_k \in [-6.0, +6.0]$ (*Suárez-León et al., 2018*). Under `auto_select_lead=True`, if the elected QRS lead has median post-R T-wave peak-to-peak `< 0.05 mV`, `pipeline.py` switches `delineation_lead` to the next passing lead with `>= 0.05 mV` T-wave amplitude (or sets `low_t_amplitude_warning=True`).

---

## 7. Multi-Lead QT Dispersion ($QT_d$) (`dispersion.py`)

Quantifies inter-lead spatial heterogeneity in ventricular recovery time:
* **Channel Quorum & Screening:** Requires $\ge 3$ valid leads for 3–7 lead Holters (or $\ge 8$ valid leads when $\ge 8$ channels are present), screening leads at `min_psqi=0.50`, `min_bassqi=0.70`, `min_snr_db=8.0`, and per-beat `min_t_amp_mv=0.05 mV`.
* **Master `r_peaks` & Cache Reuse:** Accepts caller-provided `r_peaks` (reused from `analyze_ecg`, filtered to finite indices within `[0, n_samples)`) with `±40 ms` per-lead R-peak snapping, plus precomputed `conditioned_leads` and `lead_voting`.
* **Metrics & Risk Tiers:** Absolute dispersion $QT_d = \max QT - \min QT$ (`NORMAL < 50 ms`, `BORDERLINE 50–65 ms`, `PATHOLOGICAL > 65 ms`), Fridericia-corrected $QTc_d$, and precordial transmural dispersion $T_{pe,d}$.

---

## 8. Microvolt T-Wave Alternans (TWA) (`twa.py`)

Evaluates beat-to-beat ABAB alternation in ST-T amplitude:
* **Spectral FFT ($0.5\text{ cpb}$):** Clinically positive if $V_\text{alt} \ge 1.9\ \mu\text{V}$, $k \ge 3.0$, and ectopic fraction $\le 10\%$.
* **Modified Moving Average (MMA):** Recursively tracks odd and even beat morphology templates (`update_fraction=8`, `max_step_uv=32.0 uV`) with risk tiers `NORMAL (< 47 uV)`, `ABNORMAL (47–65 uV)`, and `SEVERE (>= 65 uV)`:
  $$V_\text{MMA} = \max |T_\text{odd}(t) - T_\text{even}(t)|$$

---

## 9. Heart Rate Turbulence (HRT) (`hrt.py`)

Models baroreflex autonomic response following solitary PVCs:
* **Turbulence Onset ($TO$):** Early post-extrasystolic sinus acceleration ($TO < 0\%$ is normal).
* **Turbulence Slope ($TS$):** Late post-extrasystolic sinus deceleration ($TS > 2.5\text{ ms/beat}$ is normal).
* **Risk Stratification:** ISHNE Category 0 (normal), Category 1 (one abnormal), Category 2 (both abnormal / high risk).

---

## 10. Heart Rate Variability (HRV) Suite (`hrv.py`)

Implements standard ESC/NASPE Task Force metrics across normal $NN$ cycles:
* **Time Domain:** $SDNN$, $RMSSD$, $pNN50$, $SDANN$, $SDNN_\text{index}$.
* **Frequency Domain:** Welch periodogram bands over 4.0 Hz Berger-resampled series ($ULF$, $VLF$, $LF$, $HF$, $LF/HF$, $LF_\text{nu}$, $HF_\text{nu}$).
* **Non-Linear Dynamics:** Poincaré geometry ($SD1$, $SD2$, $SD1/SD2$), Sample Entropy ($SampEn$, `m=2, r=0.2*SDNN`, capped at 300 beats), and Detrended Fluctuation Analysis ($\alpha_1$ over scales `[4, 11]`, $\alpha_2$ over `[12, 64]`).

---

## 11. Multi-Beat QT-RR Hysteresis (`hysteresis.py`)

Compensates for the 1-to-3 minute physiological lag of repolarization behind rate changes using memory-weighted effective RR intervals ($RR_\text{eff}$) sanitized via a shared `_finite_phys_rr_mask` (`isfinite & > 0.2 s`, fallback seed `0.8 s`):
* **Vectorized Exponential Weighting (`compute_effective_rr_exponential`):** Uses an exact O(N) `scipy.signal.lfilter` state-space IIR recurrence (`b=[alpha]`, `a=[1, -(1-alpha)]`, `alpha = 1 - exp(-lambda)`) when all post-initial RR intervals are valid, falling back to a carry-forward scalar loop across invalid beats (`window_beats=180` retained for backward API compatibility).
* **Linear Weighting (`compute_effective_rr_linear`):** Carries forward valid RR values across invalid entries before applying triangularly decaying weights.
* **Parameter Optimization (`optimize_hysteresis_parameter`):** Auto-converts ms-scaled inputs over finite entries only, searches a 45-point geometric grid `np.geomspace(0.005, 1.5, 45)` minimizing SSE (default `model_type="linear"`), and returns `optimal_lambda`, `t90_beats`, `t90_sec`, `half_life_sec`, `loop_reduction_percent`, and Fridericia-corrected `qtc_hysteresis_ms`.

---

## 12. Additional Pipeline Electrophysiology Modules

Beyond core repolarization and autonomic metrics, `analyze_ecg` integrates six additional modules in `src/repolaris/detection/`:
* **ST-Segment Ischemia (`st_segment.py`):** Rate-adaptive J+60/J+80 ms ST elevation and depression screening.
* **P-Wave, AV Conduction & Pacemaker Guard (`p_wave.py`):** P-wave / PR-interval AV block screening (suppressed during detected AF episodes) and high-rate (`fs >= 1000 Hz`) pacemaker spike detection.
* **3D SVD T-Wave Morphology (`t_morphology.py`):** Ensemble butterfly median beat construction, second-to-first singular value PCA complexity ratio ($T_2/T_1$), and Total Cosine R-to-T (`TCRT`, cosine angle between QRS and T-wave dipole vectors).
* **Phase-Rectified Signal Averaging (`prsa.py`):** Deceleration Capacity (`DC`, vagal slowing) and Acceleration Capacity (`AC`, sympathetic speeding) of heart rate.
* **ECG-Derived Respiration (`edr.py`):** R-amplitude modulation respiratory rate and Cyclic Variation of Heart Rate (`CVHR`) sleep-apnea screening.
* **Circadian Repolarization (`circadian.py`):** Diurnal vs. nocturnal stratification of HR, QT, and QTc across multi-hour Holter recordings (using recording timestamps or elapsed clock windows).
