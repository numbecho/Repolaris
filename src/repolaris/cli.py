"""Command-line interface (CLI) for the Repolaris analysis workstation."""

from __future__ import annotations

import argparse
import sys
from typing import Any

import numpy as np

from repolaris.api import AnalysisAPI, BatchAPI, ExportAPI, StudyAPI


def print_cli_progress(fraction: float, message: str) -> None:
    """Renders a standard terminal progress bar with status message."""
    clamped = min(max(fraction, 0.0), 1.0)
    percent = int(clamped * 100)
    bar_len = 24
    filled = int(bar_len * clamped)
    bar = "█" * filled + "░" * (bar_len - filled)
    line = f"\r[{bar}] {percent:3d}% — {message:<48}"
    try:
        sys.stdout.write(line)
    except UnicodeEncodeError:
        ascii_bar = "#" * filled + "-" * (bar_len - filled)
        sys.stdout.write(f"\r[{ascii_bar}] {percent:3d}% - {message:<48}".encode("ascii", "replace").decode("ascii"))
    sys.stdout.flush()
    if fraction >= 1.0:
        sys.stdout.write("\n")
        sys.stdout.flush()


def _build_parser() -> argparse.ArgumentParser:
    """Constructs the Repolaris CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="repolaris",
        description="Repolaris: Modern ECG, QT interval, and ventricular repolarization CLI",
    )
    subparsers = parser.add_subparsers(dest="command", help="Command to run")

    demo_p = subparsers.add_parser("demo", help="Run analysis on a synthetic ECG")
    demo_p.add_argument("--duration", type=float, default=10.0, help="Duration in seconds")
    demo_p.add_argument("--fs", type=float, default=500.0, help="Sampling frequency (Hz)")
    demo_p.add_argument("--hr", type=float, default=72.0, help="Heart rate (BPM)")
    demo_p.add_argument("--export", help="Optional target .pecg path to export the study after analysis")
    demo_p.add_argument("--pdf", help="Optional target .pdf path to generate a clinical PDF report")

    ana_p = subparsers.add_parser("analyze", help="Analyze an ECG recording file")
    ana_p.add_argument(
        "file",
        help="Path to ECG file (.pecg, .ecg, .dcm, .dicom, .xml, .aecg, .scp, .e3c, .edf, .hea, .csv, .npy)",
    )
    ana_p.add_argument(
        "--fs",
        type=float,
        default=None,
        help="Optional sampling frequency override (Hz); auto-detected from file header by default",
    )
    ana_p.add_argument("--lead", default=0, help="Lead index or channel name")
    ana_p.add_argument("--export", help="Optional target .pecg path to export the study after analysis")
    ana_p.add_argument("--pdf", help="Optional target .pdf path to generate a clinical PDF report")
    ana_p.add_argument("--stream", action="store_true", help="Use chunked out-of-core streaming for multi-hour Holters")
    ana_p.add_argument("--pvc-support", default="none", help="Optional Stage 2 PVC-support plugin (none, hamilton, gbdt, or custom)")

    exp_p = subparsers.add_parser("export", help="Convert and export an ECG recording to .pecg format")
    exp_p.add_argument("file", help="Path to input ECG recording")
    exp_p.add_argument("output", help="Target .pecg output path")
    exp_p.add_argument("--compression", default="zstd", choices=["zstd", "deflate", "none"], help="Compression mode")

    batch_p = subparsers.add_parser("batch", help="Batch-analyze a directory of ECG/Holter files to CSV/JSON")
    batch_p.add_argument("directory", help="Input directory containing ECG/Holter files")
    batch_p.add_argument("--csv", help="Optional output CSV path for trial summary table")
    batch_p.add_argument("--json", help="Optional output JSON path for cohort summary")
    batch_p.add_argument("--recursive", action="store_true", help="Recursively scan subdirectories")
    batch_p.add_argument("--stream-threshold-mb", type=float, default=25.0, help="File size threshold (MB) for out-of-core streaming")
    batch_p.add_argument("--pvc-support", default="none", help="Optional Stage 2 PVC-support plugin (none, hamilton, gbdt, or custom)")

    bench_p = subparsers.add_parser("benchmark", help="Run ANSI/AAMI EC57 & CSE fiducial self-certification suite")
    bench_p.add_argument("--input", dest="input_file", help="Optional real ECG file (.hea, .ecg, .pecg) to benchmark")
    bench_p.add_argument("--reference", dest="reference_file", help="Optional ground-truth annotation file (.atr or .ann)")
    bench_p.add_argument("--lead", default=0, help="Lead index or name when using --input")
    bench_p.add_argument("--fs", type=float, default=500.0, help="Sampling frequency (Hz)")
    bench_p.add_argument("--duration", type=float, default=25.0, help="Synthetic reference duration (sec)")
    bench_p.add_argument("--hr", type=float, default=72.0, help="Reference heart rate (BPM)")
    bench_p.add_argument("--pvc-support", default="none", help="Optional Stage 2 PVC-support plugin (none, hamilton, gbdt, or custom)")

    return parser


def _run_demo(args: argparse.Namespace) -> dict[str, Any]:
    """Executes synthetic benchmark generation, analysis, and optional exports."""
    print(f"Generating synthetic ECG ({args.duration}s, {args.hr} BPM, {args.fs} Hz)...")
    _, sig, _ = StudyAPI.generate_demo_study(
        duration_sec=args.duration,
        fs=args.fs,
        heart_rate_bpm=args.hr,
        progress_callback=print_cli_progress,
    )
    print("Executing diagnostic analysis pipeline...")
    results = AnalysisAPI.analyze_signal(sig, fs=args.fs, progress_callback=print_cli_progress)

    if args.export:
        print(f"Exporting benchmark study container to {args.export}...")
        ann_mgr = results.get("annotations")
        ExportAPI.export_study_pecg(
            filepath=args.export,
            signals=sig,
            sampling_rate=args.fs,
            lead_names=["Lead II"],
            patient_info={"indication": "Synthetic Demo Study"},
            annotations={"beats": ann_mgr.to_dict_list()} if ann_mgr else {},
            events=results.get("events", []),
            progress_callback=print_cli_progress,
        )
    if args.pdf:
        print(f"Generating clinical PDF report at {args.pdf}...")
        ExportAPI.export_clinical_pdf(
            filepath=args.pdf,
            analysis_results=results,
            patient_metadata={"patient_id": "DEMO-001", "indication": "Synthetic Demo Study"},
            fs=args.fs,
            lead_name="Lead II",
            progress_callback=print_cli_progress,
        )
    return results


def _parse_lead_arg(raw_lead: Any) -> str | int:
    s = str(raw_lead).strip()
    if s.startswith("-") and s[1:].isdigit():
        raise ValueError(f"Lead index must be non-negative, got {s}")
    return int(s) if s.isdigit() else s


def _resolve_lead_signal(signals_dict: dict[str, np.ndarray], lead_param: str | int) -> tuple[str, np.ndarray]:
    if not signals_dict:
        raise ValueError("No ECG leads found in study file.")
    lead_keys = list(signals_dict.keys())
    if isinstance(lead_param, int):
        if lead_param < 0 or lead_param >= len(lead_keys):
            raise ValueError(f"Lead index {lead_param} out of range (0..{len(lead_keys) - 1}).")
        name = lead_keys[lead_param]
        return name, signals_dict[name]
    if lead_param in signals_dict:
        return lead_param, signals_dict[lead_param]
    raise ValueError(f"Lead '{lead_param}' not found. Available leads: {', '.join(lead_keys)}")


def _run_analyze(args: argparse.Namespace) -> dict[str, Any]:
    """Executes file-based or streamed ECG analysis and optional exports."""
    if args.stream and args.export:
        raise ValueError("Cannot combine --stream with --export (.pecg requires full waveform); use 'repolaris export' instead.")
    print(f"Loading {args.file}...")
    lead_param = _parse_lead_arg(args.lead)

    meta: dict[str, Any] = {}
    resolved_lead_name = str(args.lead)
    if args.stream:
        fs_init = float(args.fs) if args.fs is not None else 500.0
        print("Executing chunked streaming Holter pipeline...")
        results = AnalysisAPI.analyze_stream(
            args.file,
            fs=fs_init,
            lead=lead_param,
            progress_callback=print_cli_progress,
            pvc_support=getattr(args, "pvc_support", "none"),
        )
        fs = float(results.get("fs", fs_init))
        meta = dict(results.get("metadata") or {})
        sig = results.get("clean_signal")
        lead_names_meta = meta.get("lead_names")
        if isinstance(lead_param, int) and isinstance(lead_names_meta, list) and 0 <= lead_param < len(lead_names_meta):
            resolved_lead_name = str(lead_names_meta[lead_param])
    else:
        signals_dict, detected_fs, meta = StudyAPI.load_study_dataset(
            args.file,
            progress_callback=print_cli_progress,
        )
        lead_keys = list(signals_dict.keys())
        resolved_lead_name, sig = _resolve_lead_signal(signals_dict, lead_param)
        fs = float(args.fs) if args.fs is not None else float(detected_fs)
        multi_sigs = signals_dict if len(signals_dict) >= 2 else None
        print("Executing diagnostic analysis pipeline...")
        results = AnalysisAPI.analyze_signal(
            sig,
            fs=fs,
            metadata=meta,
            progress_callback=print_cli_progress,
            multi_lead_signals=multi_sigs,
            lead_names=lead_keys if multi_sigs is not None else None,
            pvc_support=getattr(args, "pvc_support", "none"),
        )

    if args.export and sig is not None:
        print(f"Exporting study container to {args.export}...")
        ann_mgr = results.get("annotations")
        ExportAPI.export_study_pecg(
            filepath=args.export,
            signals=sig,
            sampling_rate=fs,
            lead_names=[resolved_lead_name],
            patient_info=meta,
            annotations={"beats": ann_mgr.to_dict_list()} if ann_mgr else {},
            events=results.get("events", []),
            progress_callback=print_cli_progress,
        )
    if args.pdf:
        print(f"Generating clinical PDF report at {args.pdf}...")
        ExportAPI.export_clinical_pdf(
            filepath=args.pdf,
            analysis_results=results,
            patient_metadata=meta,
            fs=fs,
            lead_name=resolved_lead_name,
            progress_callback=print_cli_progress,
        )
    return results


def _run_export(args: argparse.Namespace) -> None:
    """Converts any clinical ECG file into a compressed .pecg study archive."""
    from pathlib import Path as _Path

    if _Path(args.file).resolve() == _Path(args.output).resolve():
        raise ValueError("Output path must differ from input file path.")
    print(f"Loading {args.file} for export packaging...")
    signals, fs, meta = StudyAPI.load_study_dataset(args.file, progress_callback=print_cli_progress)
    if not signals:
        raise ValueError(f"No ECG leads decoded from {args.file}.")
    lead_names = list(signals.keys())
    min_len = min(len(signals[k]) for k in lead_names)
    lead_matrix = np.vstack([np.asarray(signals[k][:min_len], dtype=np.float32) for k in lead_names])
    print(f"Packaging {len(lead_names)} channels to {args.output}...")
    ExportAPI.export_study_pecg(
        filepath=args.output,
        signals=lead_matrix,
        sampling_rate=fs,
        lead_names=lead_names,
        patient_info=meta,
        annotations=meta.get("annotations") if isinstance(meta.get("annotations"), dict) else None,
        events=meta.get("events") if isinstance(meta.get("events"), list) else None,
        compression=args.compression,
        progress_callback=print_cli_progress,
    )
    print(f"Export complete: {args.output}")


def _print_report(results: dict[str, Any]) -> None:
    """Formats and prints the diagnostic repolarization report to stdout."""
    summary = results["summary"]
    ectopic = results.get("ectopic_summary", {})
    qtvi = results.get("qtvi")
    stv_qt = results.get("stv_qt") or {}
    t_morph = results.get("t_morphology") or {}
    qtrr = results.get("qtrr")
    sqi = results.get("sqi", {})
    hrv = results.get("hrv")
    twa = results.get("twa")
    hyst = results.get("hysteresis")
    events = results.get("events", [])
    af_report = results.get("af_report")
    trends = results.get("trends")

    print("========================================")
    print("    Repolaris Repolarization Report     ")
    print("========================================")
    print(f"Heart Rate:          {summary['mean_hr_bpm']:.1f} BPM")
    print(f"Total Beats:         {summary['total_beats']}")
    print(f"Mean QT:             {summary['mean_qt_ms']:.1f} ms")
    print(f"Mean QTc Bazett:     {summary['mean_qtc_bazett_ms']:.1f} ms")
    print(f"Mean QTc Fridericia: {summary['mean_qtc_fridericia_ms']:.1f} ms")
    if "mean_qtc_framingham_ms" in summary:
        print(f"Mean QTc Framingham: {summary['mean_qtc_framingham_ms']:.1f} ms")
    if "mean_qtc_hodges_ms" in summary:
        print(f"Mean QTc Hodges:     {summary['mean_qtc_hodges_ms']:.1f} ms")
    if summary.get("mean_jt_peak_c_ms", 0.0) > 0:
        print(f"FDA CiPA J-Tpeakc:   {summary['mean_jt_peak_c_ms']:.1f} ms")
        print(
            f"Transmural Tpe:      {summary.get('mean_tpe_ms', 0.0):.1f} ms "
            f"(Tpe/QT: {summary.get('mean_tpe_qt_ratio', 0.0):.3f})"
        )
    if stv_qt:
        print(
            f"Poincaré STV_QT:     {stv_qt.get('stv_qt_ms', 0.0):.2f} ms "
            f"(LTV_QT: {stv_qt.get('ltv_qt_ms', 0.0):.2f} ms, {stv_qt.get('risk_category', 'NORMAL')})"
        )
    if t_morph:
        svd_3d = t_morph.get("svd_3d") or {}
        t2t1 = svd_3d.get("t2_t1_ratio")
        tcrt = svd_3d.get("tcrt")
        svd_str = f" | T2/T1: {t2t1:.3f}, TCRT: {tcrt:.2f}" if (t2t1 is not None and tcrt is not None) else ""
        print(
            f"T-Wave Morphology:   Asym={t_morph.get('mean_asymmetry_ratio', 1.0):.2f}, "
            f"Flat={t_morph.get('mean_flatness_score', 0.0):.2f}{svd_str} ({t_morph.get('verdict', 'NORMAL')})"
        )
    if ectopic:
        print(f"PVC Count:           {ectopic.get('pvc_count', 0)} ({ectopic.get('pvc_percentage', 0.0):.1f}%)")
        print(f"PAC Count:           {ectopic.get('pac_count', 0)}")
    if qtvi is not None:
        print(f"QTVI:                {qtvi:.2f}")
    if qtrr:
        slope_val = qtrr.get("slope", qtrr.get("linear_slope", 0.0))
        print(f"QT-RR Slope (Beta):  {slope_val:.4f}")
    if hyst:
        print(f"Hysteresis Lambda*:  {hyst.get('optimal_lambda', 0.0):.4f} (t90: {hyst.get('t90_sec', 0.0):.1f}s)")
    if hrv and "time_domain" in hrv:
        td = hrv["time_domain"]
        print(f"HRV (SDNN / RMSSD):  {td.get('sdnn', 0.0):.1f} ms / {td.get('rmssd', 0.0):.1f} ms")
    if twa and "mma" in twa:
        print(f"Peak MMA TWA:        {twa['mma'].get('max_v_mma_uv', 0.0):.1f} uV ({twa['mma'].get('risk_level', 'NORMAL')})")
    if sqi:
        print(f"SQI (pSQI/basSQI):   {sqi.get('psqi', 0):.2f} / {sqi.get('bassqi', 0):.2f}")
        print(f"Quality Status:      {sqi.get('verdict', sqi.get('status', 'Unknown'))}")
    prsa = results.get("prsa") or {}
    st_seg = results.get("st_segment") or {}
    p_wave = results.get("p_wave") or {}
    edr = results.get("edr") or {}
    pm = results.get("pacemaker") or {}
    if prsa and prsa.get("valid"):
        print(f"PRSA DC / AC:        {prsa.get('dc_ms', 0.0):.2f} ms / {prsa.get('ac_ms', 0.0):.2f} ms ({prsa.get('risk_category', 'LOW_RISK')})")
    if st_seg:
        print(f"ST Segment (J+80):   {st_seg.get('mean_st_level_uv', 0.0):.1f} uV (Episodes: {st_seg.get('num_episodes', 0)}, {st_seg.get('verdict', 'NORMAL')})")
    if p_wave and p_wave.get("mean_pr_ms", 0.0) > 0:
        print(f"PR Interval / AV:    {p_wave.get('mean_pr_ms', 0.0):.1f} ms ({p_wave.get('av_conduction_verdict', 'NORMAL_AV_CONDUCTION')})")
    if edr and edr.get("valid"):
        print(f"Respiration (EDR):   {edr.get('respiratory_rate_brpm', 0.0):.1f} br/min ({edr.get('apnea_screening_verdict', 'NORMAL_RESPIRATION')})")
    if pm:
        print(f"Pacemaker Guard:     {'ACTIVE (>=1000Hz)' if pm.get('raw_spike_detection_enabled') else 'METADATA-ONLY (<1000Hz)'} (Spikes: {pm.get('spike_count', 0)})")
    circ = results.get("circadian") or {}
    if circ:
        print(
            f"Circadian Day/Night: Dip={circ.get('hr_dip_pct', 0.0):.1f}% | "
            f"dQTcF={circ.get('delta_qtcf_night_minus_day_ms', 0.0):+.1f} ms ({circ.get('verdict', 'SINGLE_EPOCH_RECORDING')})"
        )
    if af_report:
        print(f"AF Burden:           {af_report.get('af_burden_pct', 0.0):.2f}% ({af_report.get('num_episodes', 0)} episodes)")
    if trends:
        print(f"Holter Pauses:       {trends.get('total_pauses', 0)} (max {trends.get('max_pause_sec', 0.0):.2f}s)")
    if events:
        print(f"Clinical Events:     {len(events)} detected")
        for ev in events[:5]:
            if isinstance(ev, dict):
                t_sec = ev.get("timestamp_sec", ev.get("time_offset_sec", ev.get("time_sec", 0.0)))
                etype = ev.get("event_type", "Event")
                desc = ev.get("description", "")
            else:
                t_sec = getattr(ev, "timestamp_sec", getattr(ev, "time_offset_sec", 0.0))
                etype = getattr(ev, "event_type", "Event")
                desc = getattr(ev, "description", "")
            etype_str = etype.value if hasattr(etype, "value") else str(etype)
            print(f"  - [{t_sec:.1f}s] {etype_str}: {desc}")
        if len(events) > 5:
            print(f"  ... and {len(events) - 5} more")
    print("========================================")


def main(argv: list[str] | None = None) -> int:
    """Entry point for the Repolaris command-line interface."""
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "demo":
        results = _run_demo(args)
        _print_report(results)
    elif args.command == "analyze":
        results = _run_analyze(args)
        _print_report(results)
    elif args.command == "export":
        _run_export(args)
    elif args.command == "batch":
        report = BatchAPI.analyze_directory(
            input_dir=args.directory,
            output_csv_path=args.csv,
            output_json_path=args.json,
            recursive=args.recursive,
            stream_threshold_mb=args.stream_threshold_mb,
            progress_callback=print_cli_progress,
            pvc_support=getattr(args, "pvc_support", "none"),
        )
        print(
            f"Batch Cohort Summary: {report['succeeded_count']}/{report['total_files']} succeeded "
            f"({report['failed_count']} errors)."
        )
        return 1 if report["failed_count"] > 0 else 0
    elif args.command == "benchmark":
        has_in = bool(getattr(args, "input_file", None))
        has_ref = bool(getattr(args, "reference_file", None))
        if has_in != has_ref:
            raise ValueError("Both --input and --reference must be provided together for real-record benchmarking.")
        if has_in and has_ref:
            from pathlib import Path as _Path
            from repolaris.benchmarks.ec57 import evaluate_qrs_and_classification_ec57
            from repolaris.io.ishne_reader import read_ishne_ann
            from repolaris.io.wfdb_reader import read_wfdb_annotations

            sigs, det_fs, b_meta = StudyAPI.load_study_dataset(args.input_file)
            lkeys = list(sigs.keys())
            lparam = _parse_lead_arg(args.lead)
            _, sig = _resolve_lead_signal(sigs, lparam)
            ana_kwargs: dict[str, Any] = {"pvc_support": getattr(args, "pvc_support", "none")}
            if b_meta:
                ana_kwargs["metadata"] = b_meta
            if len(sigs) >= 2:
                ana_kwargs["multi_lead_signals"] = sigs
                ana_kwargs["lead_names"] = lkeys
            res = AnalysisAPI.analyze_signal(sig, fs=det_fs, **ana_kwargs)
            ref_path = _Path(args.reference_file)
            ref_data = read_ishne_ann(ref_path) if ref_path.suffix.lower() == ".ann" else read_wfdb_annotations(ref_path)
            pred_peaks = [int(b["r_peak_sample"]) for b in res["beats"]]
            pred_cls = [str(b.get("beat_class", "N")) for b in res["beats"]]
            ev = evaluate_qrs_and_classification_ec57(
                ref_samples=ref_data["r_peaks"],
                test_samples=pred_peaks,
                fs=det_fs,
                ref_classes=ref_data["aami_classes"],
                test_classes=pred_cls,
            )
            print("========================================")
            print("  ANSI/AAMI EC57 Real-Record Benchmark  ")
            print("========================================")
            print(f"Record:               {ref_path.stem} ({det_fs:.1f} Hz)")
            print(f"Matched Beats (bxb):  TP={ev['tp']}, FP={ev['fp']}, FN={ev['fn']}")
            print(f"QRS Detection:        Se={ev['sensitivity_pct']:.2f}% | +P={ev['positive_predictivity_pct']:.2f}% | F1={ev['f1_score_pct']:.2f}%")
            v_m = (ev.get("per_class_metrics") or {}).get("V") or {}
            print(f"V-Class (PVC):        Se={v_m.get('sensitivity_pct', 0.0):.2f}% | +P={v_m.get('positive_predictivity_pct', 0.0):.2f}% | V_TP={int(v_m.get('tp', 0))} V_FP={int(v_m.get('fp', 0))} V_FN={int(v_m.get('fn', 0))}")
            print("========================================")
            return 0
        cert = AnalysisAPI.run_self_certification(
            fs=args.fs,
            duration_sec=args.duration,
            heart_rate_bpm=args.hr,
        )
        qrs_b = cert["ec57_qrs"]
        cse_b = cert["cse_fiducials"]
        print("========================================")
        print("  ANSI/AAMI EC57 & CSE Benchmark Report ")
        print("========================================")
        print(f"Certification Status: {cert['status']}")
        print(
            f"QRS Detection (bxb):  Se={qrs_b['sensitivity_pct']:.2f}% | "
            f"+P={qrs_b['positive_predictivity_pct']:.2f}% | F1={qrs_b['f1_score_pct']:.2f}%"
        )
        print(f"CSE Fiducial Limits:  {'ALL PASSED' if cse_b['all_within_cse_limits'] else 'EXCEEDED'}")
        for fid_k, fid_v in cse_b["fiducials"].items():
            print(
                f"  - {fid_k:<10}: m={fid_v['mean_error_ms']:+.2f} ms, "
                f"SD={fid_v['sd_error_ms']:.2f} ms (CSE limit <= {fid_v['cse_tolerance_sd_ms']:.1f} ms)"
            )
        print("========================================")
        return 0 if (cert["status"] == "PASSED" and cse_b["all_within_cse_limits"]) else 1
    else:
        parser.print_help()
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
