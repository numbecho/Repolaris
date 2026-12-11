# EGM-Lite Checklist — Repolaris v1.1.0 Milestone 2 (Stage B, Lever E: Chunk-Level Secondary-Lead Confirmation)

**Branch:** `agent/m2-qrs-ablation` (Stage A checkpoint `c0349f1` + retained Tier 1/2 runner & Lever A `REVERT` log on top of `dev` @ `f923afe`)  
**Phase:** Stage B — Isolated Single-Lever Ablation **#2: Lever E (Chunk-Level Secondary-Lead Confirmation)**  
**Goal:** Test Lever E in strict isolation against Tier 1 (17-rec canaries + `pytest` + `ruff` + `mypy`) and Tier 2 (`sddb` + `ltafdb` + `edb`, 185 recs). Keep ONLY if Tier 1 has `0` regressions on all 8 named canaries AND Tier 2 achieves `>= 3:1` (`+P` pp gained per `1` pp `Se` spent), `Se` drop `<= 0.25 pp`, `peak_post_gc_rss <= 512.0 MB`, and `0` crashes.

---

## 1. File Write Allowlist (Stage B — Lever E)

| Action | Path | Purpose |
| :--- | :--- | :--- |
| MODIFY | `egm_lite_checklist.md` | Stage B Lever E Goldfish-hardened checklist, spec, and runnable verification commands |
| MODIFY | `src/repolaris/detection/qrs.py` | Optional `secondary_signal: np.ndarray | None = None` on `detect_r_peaks`, `detect_r_peaks_phasor_adaptive`, `_apply_adaptive_threshold_and_t_guard`; `fs`-invariant `60 ms` `(mV/s)^2` secondary envelope with high-rate VT fallback, memoized `_sec_vetoes`, local 2 s health guard, neutral block sentinels, and `P2` trigger |
| MODIFY | `src/repolaris/detection/pipeline.py` | Defensive `_select_secondary_lead_name` helper; optional `secondary_clean_signal: np.ndarray | None = None` on `analyze_ecg()`; zero-extra-memmap `cond_chunk` forwarding in `analyze_ecg_stream(..., lead="auto")` and 2–5 lead `conditioned_cache` forwarding in `analyze_ecg()` |
| CREATE | `scripts/run_qrs_ablation.py` | Bounded-memory Tier 1/2 ablation runner forwarding conditioned sibling lead in streaming chunks (`>= 12 MB`, matching `analyze_ecg_stream` verbatim) while keeping `< 12 MB` single-lead apples-to-apples parity with `stage_a_baseline` |
| MODIFY | `tests/test_benchmark_fixes.py` | Targeted Lever E unit tests: single-lead artifact burst veto; dead/flatlined secondary lead bypass (`0` TP loss); `220 bpm` wide-QRS VT preservation (B1); `2000 Hz` `0.08 mV` low-amp preservation (H1); closely coupled PVC preservation; `auto_select_lead=False`/`True` 2–3 lead `analyze_ecg` & `analyze_ecg_stream` parity; single-lead fallback |
| MODIFY | `docs/benchmarks/m2_qrs_ablation_log.md` | Append Tier 2 Lever E row with exact per-DB `+P`, `gross_Se`, `gross_+P`, `peak_rss_mb`, `< 12 MB` `edb` coverage note (M2), and `KEEP`/`REVERT` verdict |

**FORBIDDEN in Stage B — Lever E:**
- Zero edits to `src/repolaris/weights/gbdt_weights.cbor`, `src/repolaris/detection/hamilton_classifier.py`, `src/repolaris/io/`, `pyproject.toml`, or `uv.lock`.
- Zero mixing with Levers A, B, C, or D (`src/repolaris/` starts cleanly at `c0349f1`).
- Zero new third-party dependencies (pure NumPy + existing stdlib/project dependencies only).
- Preserve `analyze_ecg()` / `analyze_ecg_stream()` parity (`AGENTS.md:43`).

---

## 2. Exact Signal-Processing & Wiring Specification (Post-Goldfish Spec Review)

1. **Secondary-Lead Selection & Zero-Overhead Forwarding in `src/repolaris/detection/pipeline.py` (Fixes H4, L1):**
   - Add pure helper `_select_secondary_lead_name(lead_names: Sequence[str], primary_name: str, per_lead_sqi: dict[str, dict[str, Any]] | None) -> str | None`:
     - If `< 2` leads: return `None`.
     - If `2` leads: return the other lead name (`!= primary_name`).
     - If `3–5` leads: select non-primary lead maximizing `(1 if bool(info.get("passed_absolute_gate", False)) else 0, float(info.get("voting_index", -6.0)), float(info.get("snr_db", -30.0)))` using defensive `.get()` defaults (safe with partial `fake_rank` dicts in `tests/test_benchmark_fixes.py` — H4), falling back to first non-primary lead if `per_lead_sqi` is absent.
   - **In `analyze_ecg_stream(..., lead="auto")` (`pipeline.py:1187-1379`):**
     - Pre-initialize `sec_clean_1d: np.ndarray | None = None` **before** the 2D `if auto_lead_mode ...` branch (preventing `UnboundLocalError` on 1D/`lead != "auto"` inputs — H4).
     - Inside the 2D `auto_lead_mode` branch, immediately before `del cond_chunk, raw_chunk, chunk_vote` (`pipeline.py:1258`), when `n_ch_leads >= 2`, resolve `sec_name = _select_secondary_lead_name(lead_names_list, lead_names_list[active_lead_idx], chunk_vote.get("per_lead"))` and keep `sec_clean_1d = cond_chunk.get(sec_name) if sec_name is not None else None` (~0.6 MB chunk slice, zero extra memmap or filtering).
     - Pass `secondary_clean_signal=sec_clean_1d` into `analyze_ecg(sig_1d, ...)` (`pipeline.py:1289`), then `del sec_clean_1d` at line `1379`.
   - **In `analyze_ecg()` (`pipeline.py:540-715`):**
     - Add optional keyword parameter `secondary_clean_signal: np.ndarray | None = None`.
     - In the `< 6`-lead `else:` QRS branch (`pipeline.py:704-714`):
       - Start with `sec_sig_for_qrs = secondary_clean_signal`.
       - If `sec_sig_for_qrs is None` and `conditioned_cache is not None` and `2 <= len(conditioned_cache) < 6`:
         - Determine `primary_key = qrs_lead` when `qrs_lead in conditioned_cache`, else identify the key in `raw_lead_dict` matching `raw_signal` via `np.array_equal` (with `next(iter(conditioned_cache))` fallback), select `sec_key = _select_secondary_lead_name(list(conditioned_cache.keys()), primary_key, lead_voting.get("per_lead") if lead_voting else None)`, and set `sec_sig_for_qrs = conditioned_cache.get(sec_key)`.
       - Forward `secondary_signal=sec_sig_for_qrs` to `detect_r_peaks(...)`.
     - `>= 6`-lead consensus branch (`pipeline.py:626-703`) remains untouched.

2. **Secondary-Lead Confirmation Engine in `src/repolaris/detection/qrs.py` (Fixes B1, H1, H2, H3, M1):**
   - Add optional keyword parameter `secondary_signal: np.ndarray | None = None` to `_apply_adaptive_threshold_and_t_guard`, `detect_r_peaks_phasor_adaptive`, and `detect_r_peaks` (forwarded through both backends; default `None` = exact unmodified single-lead behavior).
   - **Neutral Block-Metric Initialization & `base_floor` Decoupling (`qrs.py:102-133`, fixing H2):**
     - Initialize `block_p2ps = np.zeros(n_blocks, dtype=np.float64)`, `block_snrs = np.full(n_blocks, np.inf, dtype=np.float64)`, `block_kurts = np.full(n_blocks, np.inf, dtype=np.float64)`, `block_hfs = np.zeros(n_blocks, dtype=np.float64)`.
     - Change `qrs.py:105` loop guard to `if signal is not None and n_samples >= 4:` so block metrics are always populated; keep `block_floors`/`block_tier3` updates guarded by `if base_floor > 0.0:`.
   - **`fs`-Invariant `60 ms` Secondary Envelope & Local Health Guard (Fixes B1, H1):**
     - When `secondary_signal is not None` and `len(secondary_signal) == n_samples` and `n_samples >= 4` and `fs > 0.0`:
       - Convert `sec_sig = np.asarray(secondary_signal, dtype=np.float64)`; sanitize non-finite via `np.nan_to_num(..., nan=0.0, posinf=0.0, neginf=0.0)`.
       - Physical `mV/s` derivative (`fs`-invariant — H1): `sec_diff = np.diff(sec_sig, prepend=sec_sig[0]) * fs`; `win60 = max(3, int(round(0.060 * fs)))`; `sec_env = np.convolve(sec_diff * sec_diff, np.ones(win60) / win60, mode="same")` (`60 ms` window prevents `>50%` duty-cycle saturation in `180–250 bpm` VT — B1).
       - Per-2s-block secondary-lead health `sec_block_alive[bi]` (requires genuine QRS-like spikiness, excluding Gaussian/sinusoidal noise storms & weak micro-leads):
         `s_p2p = max(s_seg) - min(s_seg)`, `s_mad = median(|s_seg - median(s_seg)|) + 1e-4`, excess kurtosis `s_kurt`,
         `sec_block_alive[bi] = (s_p2p >= 0.045) and ((s_p2p / s_mad) >= 6.0) and (s_kurt >= 1.5)`.
   - **Memoized `_sec_vetoes(sample_idx)` with High-Rate VT Fallback (Fixes B1, H1, H3):**
     - Maintain `sec_veto_cache: dict[int, bool] = {}` (each candidate index evaluated at most once across primary + searchback/fallback passes — H3).
     - Constants: `rad_sec = max(1, int(round(0.050 * fs)))` (`±50 ms` protects LBBB/PVC inter-lead latency — B1), `half_2s = max(1, int(round(fs)))`, `floor_phys = 0.02` `(mV/s)^2` (`>35×` headroom for `0.05 mV` wide QRS across `128–2000 Hz` — H1).
     - Inside `_sec_vetoes(sample_idx)`:
       - Return `False` if `sec_env is None` or `not sec_block_alive[_block_index(sample_idx)]`.
       - `w2 = sec_env[max(0, sample_idx - half_2s) : min(n_samples, sample_idx + half_2s)]`; return `False` if `w2.size < 4`.
       - `pk = float(np.max(sec_env[max(0, sample_idx - rad_sec) : min(n_samples, sample_idx + rad_sec + 1)]))`
       - `s_med_e = float(np.median(w2))`
       - `s_mad_e = float(np.median(np.abs(w2 - s_med_e)))`
       - `q15 = float(np.percentile(w2, 15))`
       - `w_max = float(np.max(w2))`
       - `confirmed = (pk > max(s_med_e + 3.0 * s_mad_e, floor_phys)) or (pk > max(3.0 * q15, floor_phys) and pk >= 0.35 * w_max)` *(0% true-beat vetoes across `35–250 bpm` wide/narrow VT while rejecting mid-RR artifacts and pure-noise windows — B1)*.
       - Cache and return `not confirmed`.
   - **Policy `P2` Primary Trigger & Searchback Placement (Fixes H3, M1):**
     - In primary pass (when `amp_ok` is True and `_classify_soft_rejection` returned `None`):
       - `bi = _block_index(cp)`
       - `deg_sqi = (block_hfs[bi] > 0.35) or (block_snrs[bi] < 8.0) or (block_kurts[bi] < 1.0)`
       - `rapid_rr = bool(accepted and (cp - accepted[-1]) <= rapid_360_samples)` (`rapid_360_samples = max(hard_ref_samples, int(round(0.360 * fs)))`)
       - `rapid_suspicious = rapid_rr and (val < 1.5 * thr1 or (signal is not None and ref_r_amp > 0.0 and cand_amp < 0.80 * ref_r_amp))` *(protects strong normal-amplitude rapid AF beats on clean primary leads)*
       - `low_local_amp = (signal is not None) and (block_p2ps[bi] > 0.0) and (cand_amp < 0.55 * block_p2ps[bi])`
       - If `(deg_sqi or rapid_suspicious or low_local_amp) and _sec_vetoes(cp)`:
         - Do NOT accept `cp` and do NOT mutate `qrs_peaks_buf`, `r_slope_buf`, `r_amp_buf`, `rr_history`, or `noise_peaks_buf`; if `(accepted and (cp - accepted[-1]) > 1.66 * mean_rr) or (not accepted and cp > init_silence_samples)`, still allow the searchback/fallback branch to recover an earlier sub-`thr1` beat (M1).
     - In `thr2` searchback (`qrs.py:346-365`) and `1.4s` silence fallback (`qrs.py:403-424`):
       - Evaluate `if _sec_vetoes(cand_j): continue` **inside** `if v_j >= thr2 and v_j > sb_best_val:` (after `amp_j` and `_classify_soft_rejection`, right before assigning `sb_best_cp`/`fb_best_cp` — H3).

3. **Benchmark Runner Parity (`scripts/run_qrs_ablation.py`, Fixes H4, M2):**
   - Pre-initialize `sec_clean: np.ndarray | None = None` before the 2D branch; extract `sec_clean` via `pipeline._select_secondary_lead_name` before `del cond_chunk` in streaming mode (`>= 12 MB`) and pass `secondary_signal=sec_clean` into `_detect_chunk_qrs()`.
   - Keep `< 12 MB` non-streaming mode on single-lead `analyze_ecg(first_sig)` (except 12-lead `incartdb/I28` in Tier 1) for strict apples-to-apples parity with `stage_a_baseline`, and document explicitly in `docs/benchmarks/m2_qrs_ablation_log.md` that `edb` (`0/90` streamed) is unaffected in Tier 2 (M2).
   - Verify bit-exact parity via `--verify-parity` across all 5 parity records (`incartdb/I28`, `edb/e1301`, `sddb/41`, `ltafdb/103` Format 16 streamed, `ltdb/14134` Format 212 streamed).

---

## 3. Stage B — Lever E Tasks

- [x] **T1:** Pass fresh-context Goldfish Spec Review on this checklist before editing `src/repolaris/detection/qrs.py` or `pipeline.py` (resolved `B1`, `H1–H4`, `M1–M2`, `L1`).
- [x] **T2:** Implement Lever E in `src/repolaris/detection/qrs.py`, `src/repolaris/detection/pipeline.py`, and `scripts/run_qrs_ablation.py` + targeted unit tests in `tests/test_benchmark_fixes.py` (including post-Tier-1 `s_kurt >= 1.5` & `rapid_suspicious` refinement).
- [x] **T3:** Run Tier 1 gate (`ruff` clean, `mypy` `0` issues, `pytest` `237 passed`, `0` regressions on all 8 named canaries; Tier 1 gross `+4.738 pp +P` and `+0.165 pp Se` = `INF` trade-off, peak post-GC RSS `244.02 MB`).
- [x] **T4:** Run Tier 2 185-rec 3-DB sweep (`sddb` + `ltafdb` + `edb`): **`+0.751 pp +P`** (`98.415% -> 99.166%`, `-80,179 FP`) AND **`+0.026 pp Se`** (`99.504% -> 99.530%`, `-2,780 FN`) = **`INF` Pareto dominant** (`peak_post_gc_rss=195.60 MB`, `peak_process_rss=394.87 MB`, `0` crashes) → logged verdict **`KEEP`** in `docs/benchmarks/m2_qrs_ablation_log.md`.
- [x] **T5:** Ran final 3-regime streaming parity verification (`FINAL_PARITY_OK` on `sddb/34`, `ltafdb/01`, `edb/e1301`, `incartdb/I28`) and fresh-context Goldfish Diff Review (`0 BLOCKER`, `0 HIGH`; `2 MEDIUM` + `2 LOW` triaged and resolved).

---

## 4. Runnable Verification Commands

```bash
# 1. Lint & static type check (pipeline.py has 0 new Lever E issues alongside 4 pre-existing unrelated errors)
cd /numbecho/Repolaris && .venv/bin/ruff check src tests scripts/run_qrs_ablation.py
cd /numbecho/Repolaris && MYPYPATH=src .venv/bin/mypy --no-incremental --cache-dir=/dev/null src/repolaris/detection/qrs.py scripts/run_qrs_ablation.py

# 2. Full headless pytest suite
cd /numbecho/Repolaris && QT_QPA_PLATFORM=offscreen .venv/bin/pytest -q

# 3. Tier 1 (17-rec canaries + 5-record parity check vs c0349f1 baseline)
cd /numbecho/Repolaris && MPLCONFIGDIR=/tmp/mpl .venv/bin/python scripts/run_qrs_ablation.py \
  --datasets-dir /numbecho/repolaris_datasets --tier 1 --verify-parity \
  --baseline-json /tmp/m2_baseline_tier1.json \
  --out-json /tmp/m2_lever_e_tier1.json

# 4. Tier 2 (185-rec 3-DB subset)
cd /numbecho/Repolaris && MPLCONFIGDIR=/tmp/mpl .venv/bin/python scripts/run_qrs_ablation.py \
  --datasets-dir /numbecho/repolaris_datasets --tier 2 \
  --out-json /tmp/m2_lever_e_tier2.json
```
