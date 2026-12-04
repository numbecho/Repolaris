"""Regression tests for v1.0.1 Goldfish audit fixes (API, CLI, Pipeline, I/O, GUI)."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from repolaris.api import AnalysisAPI, BatchAPI, ExportAPI, StudyAPI
from repolaris.cli import main as cli_main
from repolaris.detection.pipeline import analyze_ecg_stream
from repolaris.io.pecg_format import load_pecg, save_pecg


def test_pecg_nested_patient_roundtrip_and_nested_dir(tmp_path: Path) -> None:
    sig = np.sin(np.linspace(0, 10, 500)).astype(np.float32)
    out = tmp_path / "nested" / "sub" / "case.pecg"
    save_pecg(
        filepath=out,
        signals=sig,
        sampling_rate=250.0,
        lead_names=["Lead II"],
        patient_info={"patient": {"age": 64, "sex": "F", "pacemaker": "DDD", "indication": "LQTS"}},
        compression=None,
    )
    meta, loaded_sigs = load_pecg(out)
    assert meta["recording"]["sampling_rate"] == 250.0
    assert loaded_sigs.shape == (1, 500)
    assert meta["patient"]["age"] == 64
    assert meta["patient"]["sex"] == "F"
    assert meta["patient"]["pacemaker"] == "DDD"
    assert meta["patient"]["indication"] == "LQTS"


def test_stream_rejects_invalid_pvc_support_and_2d_lead_index() -> None:
    arr = np.zeros((2, 1000), dtype=np.float32)
    with pytest.raises(ValueError):
        analyze_ecg_stream(arr, fs=250.0, pvc_support="nonexistent_plugin")
    with pytest.raises(ValueError):
        analyze_ecg_stream(arr, fs=250.0, lead=5)


def test_batch_validates_pvc_support_upfront_and_skips_output_csv(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        BatchAPI.analyze_directory(tmp_path, pvc_support="invalid_plugin")

    sig = np.zeros(2500, dtype=np.float32)
    np.save(tmp_path / "rec1.npy", sig)
    out_csv = tmp_path / "summary.csv"
    rep1 = BatchAPI.analyze_directory(tmp_path, output_csv_path=out_csv)
    rep2 = BatchAPI.analyze_directory(tmp_path, output_csv_path=out_csv)
    assert rep1["total_files"] == 1
    assert rep2["total_files"] == 1


def test_cli_stream_export_rejected_and_exit_codes(tmp_path: Path) -> None:
    assert cli_main([]) == 2
    with pytest.raises(ValueError):
        cli_main(["analyze", "dummy.hea", "--stream", "--export", str(tmp_path / "out.pecg")])
    with pytest.raises(ValueError):
        cli_main(["benchmark", "--input", "only_in.hea"])
    assert ExportAPI is not None and StudyAPI is not None and AnalysisAPI is not None
