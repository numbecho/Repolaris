# Milestone 2 — QRS `+P` Ablation Log (H2 Release Gate >= 99.0%)

Tracks all Milestone 2 isolated single-lever ablations (Stage B, Tier 2 3-DB subset: `sddb` + `ltafdb` + `edb`) and final winning lever verification (Stage C, Tier 3 full 419-record EC57 sweep) against the `v1.0.1` baseline.

## Release Gate Targets (Tier 3)
- **H1 Gross QRS Se:** `>= 99.0%` (`v1.0.1` baseline: `99.420%`; max spendable margin: `0.420 pp`)
- **H2 Gross QRS +P:** `>= 99.0%` (`v1.0.1` baseline: `98.456%`; required lift: `+0.544 pp`)
- **H4 Streaming Peak Post-GC RSS:** `<= 512.0 MB` (`v1.0.1` baseline: `404.52 MB`)
- **H5 Unhandled Crashes:** `0`
- **Stage B Lever Acceptance Rule:** Tier 1 17-rec canaries green (0 regressions) + Tier 2 `>= 3:1` trade-off (`+P` pp gained per `1` pp `Se` spent), `Se` drop `<= 0.25 pp`, `0` crashes.

---

## Tier 3 Baseline & Final Release Gate Scorecard

| lever | commit | sddb_+P | ltafdb_+P | edb_+P | gross_Se | gross_+P | peak_rss_mb | verdict |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | :--- |
| `v1.0.1` baseline (Tier 3, 419 recs) | `1a2c170` | 98.240% | 98.304% | 98.938% | 99.420% | 98.456% | 404.52 | BASELINE (H2 FAIL) |
| **`lever_e_sec_lead` (Tier 3, 419 recs)** | **`8ece5ea`** | **98.506%** | **99.249%** | **98.938%** | **99.552%** | **99.214%** | **220.75** | **PASS (H1/H2/H4/H5 ALL GREEN; `+0.758pp +P`, `+0.132pp Se`, `0` crashes)** |

### Stage C — Tier 3 Per-Database Breakdown (`8ece5ea`, 419 Records, 4,754.0 s)

Executed via `scripts/run_qrs_ablation.py --datasets-dir <datasets_dir> --tier 3 --out-json /tmp/m2_stage_c_tier3.json` (`learning_period_sec=300.0`, `match_window_ms=150.0`, `clip_to_ref_span=True`, `stream_threshold_mb=12.0 MB`, 12-lead consensus enabled on `incartdb`).

| Database | Records | Streamed (`>= 12 MB`) | TP | FP | FN | Se (%) | +P (%) | Max Post-GC RSS (MB) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `mitdb` | 71 | 0 | 98,856 | 801 | 438 | 99.559% | 99.196% | 202.61 (`233`) |
| `incartdb` | 75 | 0 | 147,325 | 238 | 245 | 99.834% | 99.839% | 220.75 (`I38`) |
| `edb` | 90 | 0 | 758,688 | 8,140 | 1,190 | 99.843% | 98.938% | 219.70 (`e0103`) |
| `ltafdb` | 83 | 82 | 8,828,471 | 66,784 | 43,664 | 99.508% | 99.249% | 203.99 (`68`) |
| `sddb` | 12 | 10 | 841,351 | 12,762 | 4,377 | 99.482% | 98.506% | 199.20 (`30`) |
| `ltdb` | 6 | 6 | 550,335 | 617 | 785 | 99.858% | 99.888% | 199.64 (`14149`) |
| `qtdb` | 82 | 0 | 57,760 | 20 | 25 | 99.957% | 99.965% | 195.31 (`sele0409`) |
| **Gross Total** | **419** | **98** | **11,282,786** | **89,362** | **50,724** | **99.552%** | **99.214%** | **220.75** *(streaming max: 203.99)* |

- **H1 Gross QRS Se:** `99.552%` `>= 99.0%` (**PASS**, `+0.132 pp` vs `v1.0.1` `99.420%`)
- **H2 Gross QRS +P:** `99.214%` `>= 99.0%` (**PASS**, `+0.758 pp` vs `v1.0.1` `98.456%`)
- **H4 Streaming Peak Post-GC RSS:** `220.75 MB` overall / `203.99 MB` streaming `<= 512.0 MB` (**PASS**; process-wide OS high-water mark `ru_maxrss = 599.20 MB` across the 419-record sweep, consistent with Stage A's `601.50 MB` pre-Lever E baseline)
- **H5 Unhandled Crashes:** `0` (**PASS**)

---

## Stage A / Tier 2 (3-DB Subset: `sddb` 12 + `ltafdb` 83 + `edb` 90 = 185 recs)

> **Stage A Note:** Measured on `dev` (`f923afe`, unmodified `v1.0.1` QRS detector — zero changes under `src/repolaris/detection/` between `1a2c170` and `f923afe`) via `scripts/profile_qrs_fp.py` (`learning_period_sec=300.0`, `clip_to_ref_span=True`, `stream_threshold_mb=12.0 MB`, standard WFDB beat symbols `NLRBAaJSVrFejnE/fQ?` including 54,725 `'B'` beats in `sddb/36`). Minor per-DB deltas vs. the external Tier 3 `v1.0.1` runner (`sddb` `97.439%` vs. `98.240%`, `ltafdb` `98.465%` vs. `98.304%`) reflect harness/lead-mode/annotation-filter differences; all Stage B Tier 2 ablations will be compared apples-to-apples against `stage_a_baseline` on the same harness. See [m2_qrs_fp_forensics.md](m2_qrs_fp_forensics.md) for the full Stage A ranked bucket breakdown.

| lever | commit | sddb_+P | ltafdb_+P | edb_+P | gross_Se | gross_+P | peak_rss_mb | verdict |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | :--- |
| `stage_a_baseline` (3-DB read-only, WFDB beats) | `f923afe` | 97.439% | 98.465% | 98.938% | 99.504% | 98.415% | 334.06 | STAGE_A_BASELINE |
| `lever_a_prelpf_sqi` (Tier 2.5 `1.5x` + hard lead-off) | `c0349f1+wt` | 97.443% | 98.575% | 98.941% | 99.447% | 98.509% | 264.89 | REVERT (`1.65:1` < `3:1`; `+0.094pp +P` / `-0.057pp Se`) |
| `lever_e_sec_lead` (chunk secondary-lead confirmation `P2` + `s_kurt>=1.5`) | `c0349f1+wt` | 98.506% | 99.249% | 98.938% | 99.530% | 99.166% | 195.60 | **KEEP (`INF` Pareto dominant; `+0.751pp +P`, `+0.026pp Se`, `-80,179 FP / -2,780 FN`)** |

> **Lever E Coverage Note:** In Tier 2 (`stream_threshold_mb=12.0 MB`), `edb` (`0/90` streamed, all ~5.2 MB) ran single-lead for apples-to-apples baseline parity (remaining at `98.938%`), while `sddb` (`10/12` streamed) jumped `+1.067 pp` (`97.439% -> 98.506%`, `-9,341 FP / -284 FN`) and `ltafdb` (`82/83` streamed) jumped `+0.784 pp` (`98.465% -> 99.249%`, `-70,838 FP / -2,496 FN`). Production `analyze_ecg(..., multi_lead_signals=leads)` also supports Lever E on 2–5 lead `< 12 MB` recordings.
