# Milestone 2 — Stage A: Read-Only QRS False-Positive Forensics

- **Branch:** `agent/m2-qrs-ablation` (read-only against unmodified `v1.0.1` / `dev` QRS detector)
- **Databases Evaluated:** `sddb` (12 recs), `ltafdb` (83 recs), `edb` (90 recs) (total **185 records**)
- **EC57 Protocol:** `±150 ms` 1-to-1 `bxb`, `learning_period_sec=300s`, `clip_to_ref_span=True`, `stream_threshold_mb=12.0 MB`
- **Runtime:** `4434.8s` | **Peak Live RSS (`ru_maxrss`):** `601.50 MB` | **Peak Post-GC RSS:** `334.06 MB` (H4 gate: `<= 512.0 MB`)
- **Gross QRS (3-DB Aggregate, WFDB AAMI Beats):** `TP=10,425,730` | `FP=167,865` | `FN=52,011` | `Se=99.504%` | `+P=98.415%`

---

## 1. Per-Database Baseline Parity & Annotation Audit

| Database | Records | TP | FP | FN | QRS Se (%) | QRS +P (%) | In-Repo `read_wfdb_annotations` +P (%) | Notes |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |
| `sddb` | 12 | 841,067 | 22,103 | 4,661 | 99.449% | **97.439%** | 91.330% | Includes 54,725 `'B'` beats in `sddb/36` omitted by `read_wfdb_annotations()` |
| `ltafdb` | 83 | 8,825,975 | 137,622 | 46,160 | 99.480% | **98.465%** | 98.465% | 128 Hz Format 16 (82 streamed, 1 `< 12 MB` non-streamed) |
| `edb` | 90 | 758,688 | 8,140 | 1,190 | 99.843% | **98.938%** | 98.938% | Exact match with v1.0.1 `98.938%` baseline |
| **3-DB Gross** | **185** | **10,425,730** | **167,865** | **52,011** | **99.504%** | **98.415%** | 97.919% | Standard WFDB beat set (`NLRBAaJSVrFejnE/fQ?`) |

---

## 2. Ranked 5-Bucket FP Breakdown (Primary — Conditioned 2 s Local SQI Parity)

Strict mutually exclusive precedence: `Bucket 5 (Lead-Off/Unannotated)` → `Bucket 1 (Burst EMG/Motion, unconfirmed)` → `Bucket 2 (Searchback/Fallback)` → `Bucket 3 (T-Wave/ST-T)` → `Bucket 4 (P-Wave/Step)` → `Residual`.

| Rank | Bucket | Gross FPs | % of Gross FPs | `sddb` FPs (%) | `ltafdb` FPs (%) | `edb` FPs (%) | >= 15% Gate |
| ---: | :--- | ---: | ---: | ---: | ---: | ---: | :---: |
| 1 | **Residual — Unclassified Primary-Threshold** | 142,589 | **84.94%** | 14,694 (66.48%) | 121,576 (88.34%) | 6,319 (77.63%) | YES |
| 2 | **Bucket 4 — P-Wave / Baseline Step** | 8,474 | **5.05%** | 1,112 (5.03%) | 6,953 (5.05%) | 409 (5.02%) | no |
| 3 | **Bucket 2 — Searchback Noise Lock-On** | 6,323 | **3.77%** | 673 (3.04%) | 5,393 (3.92%) | 257 (3.16%) | no |
| 4 | **Bucket 5 — Unannotated / Lead-Off Gap** | 5,332 | **3.18%** | 5,327 (24.10%) | 4 (0.00%) | 1 (0.01%) | no |
| 5 | **Bucket 3 — T-Wave / ST-T Drift** | 5,136 | **3.06%** | 297 (1.34%) | 3,686 (2.68%) | 1,153 (14.16%) | no |
| 6 | **Bucket 1 — Burst EMG / Motion Artifact** | 11 | **0.01%** | 0 (0.00%) | 10 (0.01%) | 1 (0.01%) | no |

---

## 3. Parallel Pre-LPF / Raw-SQI Sensitivity Ranking (Goldfish H1 Audit)

Because `clean_signal` is 6th-order zero-phase Butterworth `0.05–45 Hz` bandlimited, even flat white noise has `> 35 Hz` power ratio `<= 0.22` (below `sqi_hf_emg > 0.45`). This parallel table evaluates Bucket 1 using pre-LPF/raw EMG & step cues (`sqi_hf_emg_raw > 0.45` or `sqi_step_raw > 0.55` or `hf_ratio > 0.45`, unconfirmed on secondary lead):

| Rank | Bucket (Pre-LPF / Raw SQI Sensitivity) | Gross FPs | % of Gross FPs | `sddb` FPs (%) | `ltafdb` FPs (%) | `edb` FPs (%) | >= 15% Gate |
| ---: | :--- | ---: | ---: | ---: | ---: | ---: | :---: |
| 1 | **Residual — Unclassified Primary-Threshold** | 117,245 | **69.84%** | 13,895 (62.86%) | 97,947 (71.17%) | 5,403 (66.38%) | YES |
| 2 | **Bucket 1 — Burst EMG / Motion Artifact** | 28,487 | **16.97%** | 908 (4.11%) | 26,533 (19.28%) | 1,046 (12.85%) | YES |
| 3 | **Bucket 4 — P-Wave / Baseline Step** | 7,226 | **4.30%** | 1,068 (4.83%) | 5,807 (4.22%) | 351 (4.31%) | no |
| 4 | **Bucket 5 — Unannotated / Lead-Off Gap** | 5,332 | **3.18%** | 5,327 (24.10%) | 4 (0.00%) | 1 (0.01%) | no |
| 5 | **Bucket 3 — T-Wave / ST-T Drift** | 4,889 | **2.91%** | 288 (1.30%) | 3,469 (2.52%) | 1,132 (13.91%) | no |
| 6 | **Bucket 2 — Searchback Noise Lock-On** | 4,686 | **2.79%** | 617 (2.79%) | 3,862 (2.81%) | 207 (2.54%) | no |

---

## 4. Trigger Source, SQI Signal-Domain & Residual Diagnostics

### Trigger Provenance (All Gross FPs)
| Trigger Source | Gross FPs | % of Gross FPs |
| :--- | ---: | ---: |
| `primary` (`val >= eff_thr1`) | 161,333 | 96.11% |
| `searchback_thr2` (standard `thr2` pass) | 5,418 | 3.23% |
| `silence_fallback` (1.4 s `fb_thr` pass + buffer reset) | 1,114 | 0.66% |

### Signal-Domain & Secondary-Lead Diagnostics (All Gross FPs)
| Diagnostic Indicator | Gross FPs | % of Gross FPs |
| :--- | ---: | ---: |
| `secondary_lead_confirmed == True` | 15,464 | 9.21% |
| `is_tier3 == True` (slipped past `2.0 * thr1` Tier 3 gate) | 118 | 0.07% |
| Conditioned `sqi_hf_emg > 0.45` | 12 | 0.01% |
| Raw `sqi_hf_emg_raw > 0.45` | 190 | 0.11% |
| Pre-LPF `hf_ratio > 0.45` | 29,173 | 17.38% |
| Conditioned `sqi_step > 0.55` | 0 | 0.00% |
| Raw `sqi_step_raw > 0.55` | 733 | 0.44% |
| Within `±150 ms` of WFDB `'|'` (isolated QRS-like artifact) | 4,902 | 2.92% |
| Within `±2.0 s` of WFDB `'~'` (signal quality change) | 2,751 | 1.64% |

### Primary-Table Residual Sub-Breakdown
| Residual Sub-Indicator | Residual FPs | % of Residual |
| :--- | ---: | ---: |
| Total Primary-Table Residual | 142,589 | 100.00% |
| `secondary_lead_confirmed == True` | 13,229 | 9.28% |
| Raw `sqi_hf_emg_raw > 0.45` | 159 | 0.11% |
| Pre-LPF `hf_ratio > 0.45` | 25,996 | 18.23% |
| Bilateral EMG (`sec_confirmed` & raw/pre-LPF EMG > 0.45) | 1,101 | 0.77% |
| `pre_rr_ms` in `200–360 ms` (with `slope_ratio >= 0.60` or `NaN`) | 57,440 | 40.28% |
| `slope_ratio < 0.60` (outside `200–360 ms` window) | 18,741 | 13.14% |
| Near WFDB `'|'` artifact marker (`±150 ms`) | 3,641 | 2.55% |
| Near WFDB `'~'` SQI change (`±2.0 s`) | 2,303 | 1.62% |

---

## 5. Top 10 Worst Records by Gross FP Count

| Rank | Record | Streamed | TP | FP | FN | QRS Se (%) | QRS +P (%) | Dominant Bucket (Primary) | Dominant Bucket (Pre-LPF) |
| ---: | :--- | :---: | ---: | ---: | ---: | ---: | ---: | :--- | :--- |
| 1 | `ltafdb/45` | yes | 89,893 | **19,302** | 5,415 | 94.32% | 82.32% | Residual (88.40%) | Bucket 1 (69.36%) |
| 2 | `ltafdb/56` | yes | 124,355 | **19,007** | 7,315 | 94.44% | 86.74% | Residual (88.28%) | Residual (74.54%) |
| 3 | `ltafdb/24` | yes | 92,311 | **16,146** | 3,138 | 96.71% | 85.11% | Residual (91.89%) | Residual (57.05%) |
| 4 | `ltafdb/32` | yes | 86,841 | **12,875** | 2,254 | 97.47% | 87.09% | Residual (89.49%) | Residual (86.58%) |
| 5 | `ltafdb/55` | yes | 104,580 | **7,660** | 1,996 | 98.13% | 93.17% | Residual (87.96%) | Residual (86.87%) |
| 6 | `sddb/35` | yes | 95,239 | **7,612** | 1,123 | 98.83% | 92.60% | Residual (87.72%) | Residual (86.88%) |
| 7 | `sddb/45` | yes | 96,519 | **5,515** | 898 | 99.08% | 94.59% | Residual (77.15%) | Residual (66.17%) |
| 8 | `ltafdb/62` | yes | 119,392 | **4,708** | 3,554 | 97.11% | 96.21% | Residual (86.47%) | Residual (77.95%) |
| 9 | `ltafdb/113` | yes | 110,901 | **4,500** | 1,875 | 98.34% | 96.10% | Residual (88.38%) | Residual (82.24%) |
| 10 | `ltafdb/21` | yes | 81,244 | **4,496** | 356 | 99.56% | 94.76% | Residual (79.72%) | Residual (76.22%) |
