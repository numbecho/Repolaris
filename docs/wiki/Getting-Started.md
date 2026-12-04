# Getting Started with Repolaris

This guide walks you through installing Repolaris, setting up your environment, running automated checks, and analyzing your first electrocardiogram recording.

---

## 1. System Requirements

* **Operating System:** Linux (Ubuntu 20.04+, Debian 11+, Fedora 38+, Arch), macOS (14.0+ Sonoma, Apple Silicon & Intel), Windows 10/11 (64-bit).
* **Python Runtime:** Python `>= 3.12` (tested across `3.12`, `3.13`, `3.14`, and experimental `3.15`; `.python-version` defaults `uv` workflows to `3.14`).
* **Display / Graphics:** Standard desktop display for `repolaris-gui`; headless Linux servers can run all CLI/API workflows without a display (or set `QT_QPA_PLATFORM=offscreen` for headless GUI tests).

---

## 2. Installation

### Option A: Using Astral `uv` (Recommended)
[Astral `uv`](https://astral.sh/uv) provides fast virtual environment creation and locked dependency resolution:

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

# Install Briefcase native installer packaging tools (see docs/dev/Packaging-and-CI-CD-Guide.md)
pip install -e ".[packaging]"

# Note: Running the full 229-test suite via pip requires gui, wfdb, and dev extras:
pip install -e ".[gui,wfdb,dev]"
```

---

## 3. Verify Installation

Run the **229-test** pytest suite to verify signal decoders, QTc formulas, autonomic modules, streaming buffers, plugin hooks, and PDF report generation:

```bash
# Recommended: Full pytest suite (229 tests) + Ruff lint
uv run ruff check src tests
QT_QPA_PLATFORM=offscreen uv run pytest -v

# Or via standard pip environment (macOS / Linux)
QT_QPA_PLATFORM=offscreen pytest -v

# On Windows PowerShell:
$env:QT_QPA_PLATFORM="offscreen"; uv run pytest -v
```

*(Note: `QT_QPA_PLATFORM=offscreen` runs Qt widget tests without requiring an X11/Wayland display. `python3 -m unittest discover tests` executes only the 139 `unittest.TestCase` methods and skips 90 pytest-native tests; use `pytest` for full verification.)*

---

## 4. Command Line Interface (CLI)

Repolaris provides two console entry points defined in `pyproject.toml`: `repolaris` (headless analysis, streaming, batching, benchmarking, and PDF/container export) and `repolaris-gui` (interactive desktop workstation). Running `python -m repolaris` with no arguments also launches the GUI, while passing CLI flags delegates to the CLI. If you installed with `uv sync`, prefix commands below with `uv run` (or activate `.venv` first).

### Run a Synthetic Demo
Generate a 10-second synthetic ECG, run the full analysis pipeline, and optionally export a `.pecg` study bundle and a 2-page vector clinical PDF report:

```bash
repolaris demo --duration 10 --fs 500 --hr 72 --export demo_study.pecg --pdf demo_report.pdf
```

The CLI prints a structured summary covering heart rate and beat counts, QT/QTc and FDA CiPA intervals, repolarization variability/restitution (`QTVI`, `STV_QT`, QT-RR slope, hysteresis), autonomic and Holter metrics (`HRV`, `PRSA`, `EDR`, `AF` burden, pauses), SQI status, and detected clinical events (see [Electrophysiology & Algorithms](Electrophysiology-and-Algorithms) for definitions).

### Analyze a Clinical Recording File (In-Memory or Streamed)
Analyze any supported clinical recording format from your terminal:

```bash
# Analyze an ISHNE Holter file in memory
repolaris analyze patient_record.ecg --fs 200 --lead 0

# Stream a 24h-48h Holter recording and generate a 2-page PDF report
# (Direct bounded-memory streaming applies to .pecg and WFDB Format 16; other formats load into RAM before spilling to np.memmap)
# Note: --stream cannot be combined with --export
repolaris analyze long_holter.ecg --lead 0 --stream --pdf holter_report.pdf

# Enable built-in Stage 2 Gradient-Boosted Decision Tree (GBDT) PVC support (supported on analyze, batch, and benchmark; default: none; see Arrhythmia-and-AAMI-EC57)
repolaris analyze patient_record.ecg --lead 0 --pvc-support gbdt

# Analyze a DICOM 12-Lead Waveform, HL7 aECG XML, or SCP-ECG file
repolaris analyze clinical_12lead.dcm --lead "Lead II" --pdf dicom_report.pdf

# Export and de-identify a recording into a portable .pecg container
repolaris export patient_record.ecg anonymized_case.pecg --compression zstd

# Batch-analyze a cohort folder (recursively) of mixed ECG/Holter files to CSV/JSON
repolaris batch ./cohort_records --recursive --stream-threshold-mb 50 --csv cohort.csv --json cohort.json

# Run ANSI/AAMI EC57 beat-by-beat benchmarking on a real record + .atr/.ann file
repolaris benchmark --input 100.hea --reference 100.atr

# Or run a synthetic EC57 benchmark check (no input file required)
repolaris benchmark --fs 500 --duration 60 --hr 72
```

---

## 5. Launching the Interactive GUI Workstation

Start the interactive PyQtGraph desktop viewer:

```bash
repolaris-gui
```

### Quick GUI Workflow
1. Click **`Import`** (`Ctrl+O`) in the top toolbar to load a clinical recording (`.dcm`, `.dicom`, `.xml`, `.aecg`, `.scp`, `.pecg`, `.ecg`, `.e3c`, `.edf`, `.hea`, `.dat`, `.csv`, `.npy`; switch the dialog filter to **`All Files (*)`** to open `.edf+`, `.mat`, or `.txt` files).
2. Observe the continuous waveform with detected R-peaks (color-coded markers), Q-onset (gold caliper), and T-end (purple caliper).
3. Drag the calipers along any beat to recalculate $QT$ and $QT_c$ in real time.
4. Review the **`Events Diary`** and **`Holter Triage`** tabs on the right: click any flagged episode, hourly epoch, or AF episode to center the viewport on that timestamp.
5. Click **`Export Case (.pecg)`** (`Ctrl+E`) to package the de-identified study for colleague consultation, or **`PDF Report`** (`Ctrl+P`) to generate a 2-page printable clinical PDF report.
