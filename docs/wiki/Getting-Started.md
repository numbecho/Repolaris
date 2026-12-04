# Getting Started with Repolaris

This guide walks you through installing Repolaris, setting up your environment, running automated checks, and analyzing your first electrocardiogram recording.

---

## 1. System Requirements

* **Operating System:** Linux (Ubuntu 20.04+, Debian 11+, Fedora 38+, Arch), macOS (13.0+ Ventura, Apple Silicon & Intel), Windows 10/11 (64-bit).
* **Python Runtime:** Python `>= 3.12` (tested across `3.12`, `3.13`, `3.14`, and experimental `3.15`; `.python-version` defaults `uv` workflows to `3.14`).
* **Hardware Acceleration:** OpenGL-compatible graphics card recommended for desktop GUI 60fps rendering.

---

## 2. Installation

### Option A: Using Astral `uv` (Recommended — Fastest)
[Astral `uv`](https://astral.sh/uv) provides instant virtual environment creation and deterministic dependency resolution:

```bash
# Clone the repository
git clone https://github.com/numbecho/repolaris.git
cd repolaris

# Provision Python 3.14 (default in .python-version) and sync all extras & dev groups
uv python install 3.14
uv sync --all-extras --dev

# Or create a virtual environment manually with uv pip
uv venv .venv
source .venv/bin/activate       # On Windows: .venv\Scripts\activate
uv pip install -e ".[gui,wfdb,dev]"
```

### Option B: Using Standard Python `pip`
```bash
# Clone the repository
git clone https://github.com/numbecho/repolaris.git
cd repolaris

# Create and activate virtual environment (Python 3.12+)
python3 -m venv .venv
source .venv/bin/activate       # On Windows: .venv\Scripts\activate

# Install core signal processing and I/O engine
pip install -e .

# Install with PyQtGraph desktop GUI support
pip install -e ".[gui]"

# Install optional PhysioNet WFDB & DICOM waveform readers
pip install -e ".[wfdb]"

# Install development and testing tools (pytest, ruff, mypy)
pip install -e ".[dev]"

# Install Briefcase native installer packaging tools
pip install -e ".[packaging]"
```

---

## 3. Verify Installation

Run the **225-test** automated pytest verification suite to confirm that all signal decoders, QTc formulas, autonomic modules, streaming buffers, plugin hooks, and PDF report generators function properly:

```bash
# Recommended: Full pytest suite (225 tests) + Ruff lint
uv run ruff check src tests
QT_QPA_PLATFORM=offscreen uv run pytest -v

# Or via standard pip environment
QT_QPA_PLATFORM=offscreen pytest -v
```

*(Note: `python3 -m unittest discover tests` executes only the 137 `unittest.TestCase` methods and skips 88 pytest-native tests; always prefer `pytest` for full verification.)*

---

## 4. Command Line Interface (CLI)

Repolaris provides two console entry points defined in `pyproject.toml`: `repolaris` (for headless analysis, streaming, batching, benchmarking, and PDF/container export) and `repolaris-gui` (for the interactive desktop workstation).

### Run a Synthetic Demo
Generate a realistic 10-second synthetic ECG, execute the full analysis pipeline, and optionally export both a `.pecg` study bundle and a 2-page printable clinical PDF report:

```bash
repolaris demo --duration 10 --fs 500 --hr 72 --export demo_study.pecg --pdf demo_report.pdf
```

The CLI prints a structured summary including heart rate, total beats, raw QT, all four population QTc formulas (Bazett, Fridericia, Framingham, Hodges), FDA CiPA sub-intervals (`J-Tpeakc`, `Tpe`), Poincaré `STV_QT`, T-wave morphology, PVC/PAC counts, QTVI, QT-RR slope, hysteresis $\lambda^*$ / $t_{90}$, HRV, PRSA `DC/AC`, ST-segment (`J+80`), PR/AV conduction, respiration (`EDR`), pacemaker guard, circadian day/night summary, TWA, SQI status, AF burden, Holter pauses, and detected clinical events.

### Analyze a Clinical Recording File (In-Memory or Streamed)
Analyze any clinical recording format from your terminal:

```bash
# Analyze an ISHNE Holter file in memory
repolaris analyze patient_record.ecg --fs 200 --lead 0

# Stream a 24h-48h Holter recording out-of-core and generate a 2-page PDF report
repolaris analyze long_holter.ecg --lead 0 --stream --pdf holter_report.pdf

# Analyze a DICOM 12-Lead Waveform, HL7 aECG XML, or SCP-ECG file
repolaris analyze clinical_12lead.dcm --lead "Lead II" --pdf dicom_report.pdf

# Export and de-identify a recording into a portable .pecg container
repolaris export patient_record.ecg anonymized_case.pecg --compression zstd

# Batch-analyze a cohort folder (recursively) of mixed ECG/Holter files to CSV/JSON
repolaris batch ./cohort_records --recursive --stream-threshold-mb 50 --csv cohort.csv --json cohort.json

# Run ANSI/AAMI EC57 beat-by-beat benchmarking on a real record + .atr/.ann file
repolaris benchmark --input 100.hea --reference 100.atr

# Or run synthetic EC57 self-certification (no input file required)
repolaris benchmark --fs 500 --duration 60 --hr 72
```

---

## 5. Launching the Interactive GUI Workstation

Start the hardware-accelerated desktop viewer:

```bash
repolaris-gui
```

### Quick GUI Workflow
1. Click **`Import`** (`Ctrl+O`) in the top toolbar to load any clinical recording (`.dcm`, `.dicom`, `.xml`, `.aecg`, `.scp`, `.pecg`, `.ecg`, `.e3c`, `.edf`, `.edf+`, `.hea`, `.dat`, `.mat`, `.csv`, `.txt`, `.npy`).
2. Observe the continuous waveform with detected R-peaks (color-coded markers), Q-onset (gold caliper), and T-end (purple caliper).
3. Drag the calipers along any beat to recalculate $QT$ and $QT_c$ in real time.
4. Review the **`Events Diary`** and **`Holter Triage`** tabs on the right: click any flagged episode, hourly epoch, or AF episode to center the viewport directly on that timestamp.
5. Click **`Export Case (.pecg)`** (`Ctrl+E`) to package the de-identified study for colleague consultation, or **`PDF Report`** (`Ctrl+P`) to generate a 2-page printable clinical PDF report.
