#!/usr/bin/env python3
"""Quick EC57 V-class benchmark for unseen noisy databases (`sddb`, `ltafdb`) vs. v0.9.22 baseline."""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from repolaris.benchmarks.ec57 import evaluate_qrs_and_classification_ec57
from repolaris.detection.pipeline import analyze_ecg, analyze_ecg_stream
from repolaris.io.ecg_loader import load_ecg_dataset
from repolaris.io.wfdb_reader import read_wfdb_annotations

V0922_BASELINE = {
    "sddb": {"v_tp": 2671, "v_fp": 11594, "v_fn": 18867, "v_pp": 18.724, "v_se": 12.401},
    "ltafdb": {"v_tp": 10935, "v_fp": 17975, "v_fn": 113296, "v_pp": 37.824, "v_se": 8.802},
}


def main() -> None:
    parser = argparse.ArgumentParser(description="Benchmark Stage 2 PVC plugin on sddb & ltafdb vs. v0.9.22.")
    parser.add_argument("--datasets-dir", default="/home/repolaris_benchmarks/datasets")
    parser.add_argument("--dbs", nargs="+", default=["sddb", "ltafdb"])
    parser.add_argument("--pvc-support", default="gbdt")
    parser.add_argument("--stream-threshold-mb", type=float, default=12.0)
    parser.add_argument("--out-json", default="/home/repolaris_benchmarks/gbdt_sddb_ltafdb_comparison.json")
    args = parser.parse_args()

    root = Path(args.datasets_dir)
    results: dict[str, dict[str, float | int]] = {}
    t0 = time.time()

    for db in args.dbs:
        db_dir = root / db
        hea_files = sorted(db_dir.rglob("*.hea"))
        v_tp = v_fp = v_fn = evaluated = 0
        print(f"\n=== Benchmarking {db} ({len(hea_files)} records, pvc_support={args.pvc_support}) ===")
        for idx, hea in enumerate(hea_files, 1):
            atr = hea.with_suffix(".atr")
            if not atr.is_file():
                continue
            ref = read_wfdb_annotations(atr)
            if len(ref.get("r_peaks", [])) == 0:
                continue
            dat_size_mb = sum(
                p.stat().st_size for p in hea.parent.glob(f"{hea.stem}.*") if p.is_file()
            ) / (1024 * 1024)
            if dat_size_mb >= args.stream_threshold_mb:
                res = analyze_ecg_stream(str(hea), pvc_support=args.pvc_support)
            else:
                leads, fs, _ = load_ecg_dataset(hea)
                if not leads:
                    continue
                sig = next(iter(leads.values()))
                res = analyze_ecg(sig, fs=fs, pvc_support=args.pvc_support)

            beats = res.get("beats", [])
            fs_val = float(res.get("fs", 250.0))
            test_samples = [int(b["r_peak_sample"]) for b in beats]
            test_classes = [str(b.get("beat_class", "N")) for b in beats]
            ec = evaluate_qrs_and_classification_ec57(
                ref["r_peaks"],
                test_samples,
                fs=fs_val,
                ref_classes=ref.get("aami_classes"),
                test_classes=test_classes,
                learning_period_sec=300.0,
                clip_to_ref_span=True,
            )
            vm = ec["per_class_metrics"]["V"]
            v_tp += int(vm["tp"])
            v_fp += int(vm["fp"])
            v_fn += int(vm["fn"])
            evaluated += 1
            print(
                f"  [{idx}/{len(hea_files)}] {hea.stem}: "
                f"V_TP={int(vm['tp'])} V_FP={int(vm['fp'])} V_FN={int(vm['fn'])} V_+P={vm['positive_predictivity_pct']:.1f}%",
                flush=True,
            )

        v_pp = 100.0 * v_tp / max(v_tp + v_fp, 1)
        v_se = 100.0 * v_tp / max(v_tp + v_fn, 1)
        results[db] = {
            "records_evaluated": evaluated,
            "v_tp": v_tp,
            "v_fp": v_fp,
            "v_fn": v_fn,
            "v_pp": round(v_pp, 3),
            "v_se": round(v_se, 3),
        }

    print(f"\n=== Summary vs. v0.9.22 (No ML) ({time.time() - t0:.1f}s) ===")
    for db, cur in results.items():
        base = V0922_BASELINE.get(db, {})
        base_str = (
            f"v0.9.22 V_+P={base['v_pp']:.3f}% (FP={base['v_fp']})"
            if base
            else "no v0.9.22 baseline"
        )
        print(
            f"  {db:8s}: v0.9.23 ({args.pvc_support}) V_+P={cur['v_pp']:.3f}% V_Se={cur['v_se']:.3f}% "
            f"(TP={cur['v_tp']}, FP={cur['v_fp']}, FN={cur['v_fn']}) | {base_str}"
        )

    out_path = Path(args.out_json)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps({"pvc_support": args.pvc_support, "results": results, "v0922_baseline": V0922_BASELINE}, indent=2), encoding="utf-8")
    print(f"Saved comparison JSON: {out_path}")


if __name__ == "__main__":
    main()