# EGM-Lite Checklist — Repolaris v1.1.0 Milestone 2 (Stage A: Read-Only QRS FP Forensics)

**Branch:** `agent/m2-qrs-ablation` (branched from `dev` @ `f923afe`)  
**Phase:** Stage A ONLY (Read-Only False-Positive Forensics across `sddb`, `ltafdb`, `edb`)  
**Hard Stop:** Halt after Stage A Goldfish Diff Review and present ranked bucket table for human approval before Stage B.

---

## 1. File Write Allowlist (Stage A)

| Action | Path | Purpose |
| :--- | :--- | :--- |
| CREATE | `egm_lite_checklist.md` | EGM-lite Stage A checklist and verification contract |
| CREATE | `scripts/profile_qrs_fp.py` | Bounded-memory, read-only QRS FP forensics profiler with chunk-level parity assertions |
| CREATE | `docs/benchmarks/m2_qrs_fp_forensics.md` | Ranked 5-bucket FP breakdown, per-DB split, top-10 worst records, diagnostic notes |
| CREATE | `docs/benchmarks/m2_qrs_ablation_log.md` | Initialized ablation log containing the v1.0.1 baseline row |

**FORBIDDEN in Stage A:**
- Zero edits to `src/repolaris/detection/qrs.py`, `src/repolaris/detection/pipeline.py`, `src/repolaris/io/wfdb_reader.py`, `src/repolaris/weights/gbdt_weights.cbor`, or any production module under `src/repolaris/`.
- Zero new third-party dependencies.
- `scripts/profile_qrs_fp.py` must use `from __future__ import annotations` and PEP 585/604 unions (`AGENTS.md`).

---

## 2. Verified Runner & Forensics Contract (Post-Goldfish Spec Review)

1. **Dataset Root:** `/numbecho/repolaris_datasets` (CLI `--datasets-dir`), targeting `.atr` records in:
   - `sddb` (12 `.atr` records)
   - `ltafdb` (83 `.atr` records)
   - `edb` (90 `.atr` records)
2. **EC57 Matching Parameters & Index Mapping (Fixes B3, M3):**
   - `evaluate_qrs_and_classification_ec57(..., match_window_ms=150.0, learning_period_sec=300.0, clip_to_ref_span=True)` (verified exact `98.938%` `+P` parity on 90-rec `edb`).
   - Reference beats parsed via `wfdb.rdann(..., "atr")` filtered to standard AAMI/WFDB beat symbols `N, L, R, B, A, a, J, S, V, r, F, e, j, n, E, /, f, Q, ?` (sorted ascending; avoids dropping 54,725 `'B'` beats in `sddb/36` omitted by `read_wfdb_annotations()`; report also documents the `read_wfdb_annotations()` delta and proximity to WFDB `'|'` and `'~'` markers).
   - Reconstruct exact `test_mask` from `ec57.py:67-82` (including `len(ref_valid) == 0` fallback `test_arr >= min_sample`), build `valid_to_global = np.flatnonzero(test_mask)`, map unmatched `t_valid` indices to global `r_peaks` indices, **assert `len(fp_global_idx) == ec["fp"]`**, and compute `pre_rr_ms`/`post_rr_ms` on full global `r_peaks`.
3. **Production Detector Parity & Memory-Safe Format 212 Streaming (Fixes B1, B2, H2, H3, M2):**
   - Streaming threshold mirrors `benchmarks/compare_gbdt_unseen.py:47-50`: `sum(p.stat().st_size for p in hea.parent.glob(f"{hea.stem}.*") if p.is_file()) / (1024 * 1024) >= 12.0`.
   - For `>= 12.0 MB` Format 16 (`ltafdb`): use `stream_ecg_chunks(..., lead_name_or_index="all", chunk_duration_sec=300.0, overlap_sec=5.0)`.
   - For `>= 12.0 MB` Format 212 (`sddb`): stream `300.0 s` / `5.0 s` overlap chunks directly via `wfdb.rdrecord(rec_base, sampfrom=win_start, sampto=win_end)` with exact `wfdb_reader.py:159-168` (`float32`, `uV/1000`, `deduplicate_lead_names`) transform so peak RSS stays `<< 512 MB` (no 540–720 MB full-file `read_wfdb` allocation).
   - Mirror `pipeline.py:1188-1258`, `559/592/624`, and `1334-1337` verbatim: unsanitized `float32` + `_condition_signal` for `rank_leads_two_stage`, `deduplicate_lead_names`, `_sanitize_raw_signal` before `_condition_signal_and_noise_flags`, and **`int(0.20 * actual_fs)`** (truncation, not `round`) for boundary dedup.
   - For `< 12.0 MB` (`edb`, `sddb/41`, `sddb/46`, 1 `ltafdb`): `load_ecg_dataset()`, run on lead 0 while retaining sibling lead (if present) for secondary-lead confirmation.
   - Shadow tracer mirrors `_apply_adaptive_threshold_and_t_guard` (exact `idx_i - 1` vs `idx_i` searchback bounds, pre-refinement `cp` for `cand_slope`/`is_tier3`/`hf_ratio`, `ref_r_slope` read *before* append) and `_refine_r_peaks_polarity_locked` (exact strict `>` amplitude merge ownership for metadata), asserting `len(traced_meta) == len(traced_peaks)` and `np.array_equal(traced_peaks, detect_r_peaks(...))` on every chunk/record.
4. **Lossless Possible-FP Pre-Filter & Per-FP Features (Fixes H1, H4, M1, M3):**
   - During streaming, retain compact per-beat metadata arrays (`r_peak_sample`, `trigger_source`, `slope_ratio`, `is_tier3`, `hf_ratio`) for all beats, and compute waveform features (`_compute_local_2s_sqi` on `clean_signal` and `raw_signal`, plus `secondary_lead_confirmed`) **only on possible-FP core beats** in `[span_start, span_end]` (beats with no `ref_valid` within `±tol_samples`, or another detected beat within `2 * tol_samples`, or within `2 * tol_samples` of `core_end`). Assert every final EC57 FP exists in the pre-filtered feature map (100% lossless).
   - `secondary_lead_confirmed`: on sibling lead (`1 - active_lead_idx` for 2-lead; highest-SQI non-active lead if `> 2` leads), reuse conditioned sibling trace (`cond_chunk` in streaming, `_condition_signal` in non-streaming), compute identical `120 ms` moving-average squared-derivative envelope `env_sec`, confirmed `True` iff `np.max(env_sec[lo40:hi40]) > max(med_2s + 6.0 * mad_2s, 1e-6)` over `±1 s` window.
   - `nearest_ref_gap_ms`: distance in ms to nearest beat in sorted `ref_valid` (`float("inf")` if `len(ref_valid) == 0`).
5. **Mutually Exclusive Bucket Precedence (Fixes H1, M1, M3):**
   - Primary table (strict conditioned `_compute_local_2s_sqi` parity + raw flatline guard):
     1. **Bucket 5 — Unannotated / Lead-Off Gap:** `min(sqi_non_flat, sqi_non_flat_raw) < 0.25` or `nearest_ref_gap_ms > 5000.0`
     2. **Bucket 1 — Burst EMG / Motion Artifact:** `(sqi_hf_emg > 0.45 or sqi_step > 0.55)` and `not secondary_lead_confirmed`
     3. **Bucket 2 — Searchback Noise Lock-On:** `trigger_source in {"searchback_thr2", "silence_fallback"}`
     4. **Bucket 3 — T-Wave / ST-T Drift:** `np.isfinite(pre_rr_ms)` and `200.0 <= pre_rr_ms <= 360.0` and `np.isfinite(slope_ratio)` and `slope_ratio < 0.60`
     5. **Bucket 4 — P-Wave / Baseline Step:** `(np.isfinite(post_rr_ms) and 100.0 <= post_rr_ms <= 220.0)` or `sqi_step > 0.55`
     - **Residual (Unclassified Primary-Threshold):** Tracked explicitly with sub-breakdown (`sqi_hf_emg_raw > 0.45`, `hf_ratio > 0.45`, bilateral `secondary_lead_confirmed & (sqi_hf_emg_raw > 0.45 | hf_ratio > 0.45)`, `near_wfdb_artifact_|`, `near_wfdb_sqi_~`).
   - Parallel **Pre-LPF / Raw-SQI Sensitivity Table** reported directly alongside the primary table (evaluating Bucket 1 with `sqi_hf_emg_raw > 0.45 or sqi_step_raw > 0.55 or hf_ratio > 0.45`) so post-LPF attenuation cannot disguise EMG bursts as Residual.
6. **Memory Tracking (Fix B2):**
   - O(1) per-record aggregation + optional streaming CSV (`--fp-csv`), `gc.collect()` + `malloc_trim(0)` after each record; report **both** peak live/process RSS (`ru_maxrss` / per-chunk max) and peak post-GC RSS (`<= 512.0 MB`).

---

## 3. Stage A Implementation Tasks

- [x] **T1:** Pass fresh-context Goldfish Spec Review on this checklist before creating `scripts/profile_qrs_fp.py` (resolved B1–B3, H1–H4, M1–M3, L1).
- [x] **T2:** Implement `scripts/profile_qrs_fp.py` satisfying every contract item above.
- [x] **T3:** Verify `scripts/profile_qrs_fp.py` with `--verify-parity` across **all 3 regimes**: streamed Format 212 (`sddb/34`), streamed Format 16 (`ltafdb/01`), and non-streamed `< 12 MB` (`sddb/41` and `edb/e0103`), confirming bit-exact parity (`0` mismatches) and peak post-GC RSS `<= 512 MB` (`sddb/51` live `271.89 MB`, post-GC `259.89 MB`).
- [x] **T4:** Execute Stage A forensics across all 185 records (`sddb` 12 + `ltafdb` 83 + `edb` 90), recording peak live RSS, peak post-GC RSS, and runtime.
- [x] **T5:** Generate `docs/benchmarks/m2_qrs_fp_forensics.md` (ranked bucket table, pre-LPF/raw-SQI sensitivity table, counts, % of gross FPs, per-DB split, top-10 worst records, residual & WFDB-marker diagnostics).
- [x] **T6:** Create `docs/benchmarks/m2_qrs_ablation_log.md` initialized with the v1.0.1 baseline row and Stage B/C table schema.
- [x] **T7:** Run verification floor (`ruff check src tests scripts/profile_qrs_fp.py`, `mypy scripts/profile_qrs_fp.py`, `QT_QPA_PLATFORM=offscreen pytest -q`, `git diff --name-only dev` confirming zero `src/` edits) and fresh-context Goldfish Diff Review (PASS; 0 BLOCKER, 0 HIGH; 1 MEDIUM + 4 LOW triaged and resolved).

---

## 4. Runnable Verification Commands

```bash
# 1. Lint check (src, tests, and Stage A profiler)
cd /numbecho/Repolaris && .venv/bin/ruff check src tests scripts/profile_qrs_fp.py

# 2. Full headless unit test suite (234 tests)
cd /numbecho/Repolaris && QT_QPA_PLATFORM=offscreen .venv/bin/pytest -q

# 3. 3-regime bit-exact parity verification against full analyze_ecg_stream / analyze_ecg
cd /numbecho/Repolaris && MPLCONFIGDIR=/tmp/mpl .venv/bin/python scripts/profile_qrs_fp.py \
  --datasets-dir /numbecho/repolaris_datasets --dbs sddb --records 34 41 --verify-parity
cd /numbecho/Repolaris && MPLCONFIGDIR=/tmp/mpl .venv/bin/python scripts/profile_qrs_fp.py \
  --datasets-dir /numbecho/repolaris_datasets --dbs ltafdb --records 00 --verify-parity
cd /numbecho/Repolaris && MPLCONFIGDIR=/tmp/mpl .venv/bin/python scripts/profile_qrs_fp.py \
  --datasets-dir /numbecho/repolaris_datasets --dbs edb --records e0103 --verify-parity

# 4. Full Stage A forensics run (185 records across sddb, ltafdb, edb)
cd /numbecho/Repolaris && MPLCONFIGDIR=/tmp/mpl .venv/bin/python scripts/profile_qrs_fp.py \
  --datasets-dir /numbecho/repolaris_datasets --dbs sddb ltafdb edb \
  --out-md docs/benchmarks/m2_qrs_fp_forensics.md \
  --out-json /tmp/m2_stage_a_forensics.json

# 5. Stage A allowlist enforcement check (must show ZERO files under src/)
git -C /numbecho/Repolaris status --short && git -C /numbecho/Repolaris diff --name-only dev
```
