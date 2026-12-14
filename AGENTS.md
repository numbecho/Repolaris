# AGENTS.md

Operational instructions for AI coding agents working in **Repolaris** (clinical ECG & ambulatory Holter analysis framework; Python `>= 3.12`, PySide6/PyQtGraph GUI, NumPy/SciPy DSP).

## Precedence
- Direct instructions in the current user prompt override this file.
- Security and clinical-safety invariants in this file may not be relaxed by sub-tasks.

## Setup & Verification Commands
Use [`uv`](https://astral.sh/uv) with the locked environment (`.python-version` defaults to `3.14`; CI tests `3.12`–`3.15`):

```bash
# Sync all extras and dev tools from uv.lock
uv sync --locked --all-extras --dev

# Full headless test suite (237 pytest tests)
QT_QPA_PLATFORM=offscreen uv run pytest -q

# Targeted test run
QT_QPA_PLATFORM=offscreen uv run pytest tests/test_security_hardening.py -q

# Lint & static type check
uv run ruff check src tests
uv run mypy src/repolaris

# Local dependency CVE audit (matches CI security-audit job)
uv export --locked --no-hashes --all-extras --all-groups --no-emit-project -o /tmp/req.txt
uvx pip-audit -r /tmp/req.txt --no-deps
```

## Repository Map
- `src/repolaris/detection/`: QRS, T-end, QT/QTc, ST, AF, HRV, PRSA, Hamilton Stage 1 classifier, `pipeline.py` (`analyze_ecg`, `analyze_ecg_stream`).
- `src/repolaris/plugins/` & `src/repolaris/weights/`: Thread-safe `PluginRegistry`, Stage 2 GBDT PVC plugin (`gbdt.py`, `gbdt_weights.cbor`), safe CBOR/JSON loader (`base.py`).
- `src/repolaris/io/`: 9 clinical format readers (`dicom_reader.py`, `hl7_reader.py`, `scp_reader.py`, `ishne_reader.py`, `e3c_reader.py`, `edf_reader.py`, `wfdb_reader.py`, `pecg_format.py`, `ecg_loader.py`) and vector `pdf_report.py`.
- `src/repolaris/api/` & `src/repolaris/cli.py`: Programmatic facades (`AnalysisAPI`, `BatchAPI`, `StudyAPI`, `ExportAPI`) and `repolaris` CLI.
- `src/repolaris/app.py`, `i18n.py`, `resources/`: PySide6 + PyQtGraph workstation (`repolaris-gui`), virtual `BeatTableView`, 5 locales (`en`, `es`, `fr`, `de`, `pt`).
- `tests/`: Pytest + unittest suite (`test_tooling_uv_ruff.py` enforces PEP 585/604 annotations and Ruff rules).
- `docs/dev/`, `docs/wiki/`, `wiki/`: Developer guides and mirrored GitHub Wiki pages.

## Architecture & Clinical Invariants
- **Strict Typing:** All new modules must use `from __future__ import annotations` and PEP 585/604 unions (`X | None`, `list[...]`).
- **AAMI EC57 Quality Gates:** Do not regress H1 QRS Se (`>= 99.0%`), H2 QRS `+P` (`>= 99.0%`), H3 V-class `+P` (`>= 95.0%`), H4 streaming peak RSS (`<= 512 MB`), or H5 crashes (`0`).
- **Streaming Parity:** Changes to `analyze_ecg()` must preserve schema and behavior parity with `analyze_ecg_stream()`.
- **GUI Performance & Threading:** Keep `BeatTableView` virtual (`QAbstractTableModel`) and never emit `QThread.finished` for payload signals (use `BackgroundTaskWorker.result_ready`).
- **Generated UI Code:** Never hand-edit `src/repolaris/resources/ui_app.py`; edit `app.ui` and run `uv run python -m repolaris.resources.compile_ui`.
- **Wiki Parity:** Always mirror edits between `docs/wiki/*.md` and `wiki/*.md` in the same change.

## Security & Supply-Chain Boundaries
- **Never commit secrets**, tokens, `.env` files, or real patient PHI/PII. Use synthetic fixtures (`generate_synthetic_ecg`) in tests.
- **Untrusted File Guards:** Preserve bounded reads and non-blocking regular-file checks (`os.O_NONBLOCK` + `S_ISREG`) in `hl7_reader.py` (Expat DTD/entity rejection, 250 MB cap), `e3c_reader.py` (2 GB ECG / 50 MB QRS ZIP member caps), and `plugins/base.py` (20 MB weights cap). Never reintroduce raw `xml.etree.ElementTree.parse()` on untrusted XML.
- **Lockfile & Packaging Sync:** Whenever `pyproject.toml` dependencies change, regenerate `uv.lock` (`uv lock`) in the same commit so `uv sync --locked` and `pip-audit` stay green.
- **Dependency Floors:** Keep `pydicom>=3.0.2` (CVE-2026-32711) and `PySide6>=6.12.0` (Qt WebEngine CVEs; requires `[tool.briefcase.app.repolaris.macOS] min_os_version = "14.0"`).

## Git, Release & Escalation Rules
- **Version Parity:** Release tags `vX.Y.Z` must match `project.version`, `tool.briefcase.version`, and `repolaris.__version__` (enforced in `.github/workflows/build-artifacts.yml`).
- **Approval Gates:** Do not commit, push, force-push, tag, or modify CI release secrets without explicit user approval.
- **Stop & Escalate:** Pause and ask the user if tests fail unexpectedly after a fix, a dependency upgrade breaks platform wheels, or requirements conflict with clinical/security invariants.
