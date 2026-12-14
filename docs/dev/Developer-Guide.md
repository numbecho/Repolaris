# Developer and Contributing Guide

This guide describes development workflows, coding standards, plugin extension hooks, automated testing, and wiki synchronization procedures for Repolaris.

---

## 1. Development Environment Setup

Repolaris supports Python `>= 3.12` (CI tests `3.12`, `3.13`, `3.14`, and experimental `3.15`; `.python-version` pins `3.14` as the default `uv` interpreter). We recommend using [Astral `uv`](https://astral.sh/uv) for fast environment setup:

```bash
# Clone the repository
git clone https://github.com/numbecho/repolaris.git
cd repolaris

# Provision Python 3.14 and sync environment
uv python install 3.14
uv sync --all-extras --dev
```

---

## 2. Code Quality & Formatting (`ruff`)

Repolaris adheres to modern Python packaging (PEP 517/621/639) and uses [Astral `ruff`](https://astral.sh/ruff) for linting and formatting.

### Run Linter
```bash
uv run ruff check src tests
```

### Auto-Fix Formatting
```bash
uv run ruff check --fix src tests
uv run ruff format src tests
```

### Configuration (`pyproject.toml`)
```toml
[tool.ruff]
line-length = 100
target-version = "py314"
src = ["src", "tests"]

[tool.ruff.lint]
select = ["E", "W", "F", "I", "UP", "B", "SIM", "C4", "PIE", "RET"]
ignore = [
    "E402", "E501", "I001", "B007", "B017", "B904", "B905",
    "RET503", "RET504", "RET505", "RET506", "RET507", "RET508",
    "SIM102", "SIM108", "SIM114", "SIM117", "UP015", "UP031", "UP032",
]
```

---

## 3. UI Layout & Precompilation (`app.ui`)

The workstation graphical layout is designed in Qt 6 Designer and stored in XML format at `src/repolaris/resources/app.ui`. For fast startup and static IDE type safety, it is precompiled to native Python at `src/repolaris/resources/ui_app.py` for **PySide6**.

### Recompiling UI Layouts
Whenever you modify `app.ui` in Qt Designer, recompile the Python presentation module using either method:

```bash
# Automated compiler (auto-detects pyside6-uic or falls back to built-in generator)
python -m repolaris.resources.compile_ui

# Or using the PySide6 uic CLI directly
pyside6-uic src/repolaris/resources/app.ui -o src/repolaris/resources/ui_app.py
```

---

## 4. Plugin Architecture (`src/repolaris/plugins/` & `src/repolaris/weights/`)

Built-in Stage 2 PVC support (`"gbdt"`) is implemented in `src/repolaris/plugins/gbdt.py`, registered via `src/repolaris/plugins/registry.py`, trained via `src/repolaris/plugins/trainer.py`, benchmarked via `benchmarks/compare_gbdt_unseen.py`, and backed by `src/repolaris/weights/gbdt_weights.cbor`.

Repolaris exposes a thread-safe `PluginRegistry` (`GLOBAL_PLUGIN_REGISTRY`) with four decorator extension points:

* **`@register_qrs_detector(name)`**: Custom R-peak detectors.
* **`@register_t_end_delineator(name)`**: Custom T-wave offset delineators (includes built-in `"phasor"`).
* **`@register_biomarker(name)`**: Custom downstream repolarization/autonomic biomarkers.
* **`@register_pvc_support(name)`**: Mutually exclusive Stage 2 PVC-support plugins layered over always-on Stage 1 Hamilton OSEA (`pvc_support: str = "none"` on `HamiltonBeatClassifier`, `analyze_ecg`, and `analyze_ecg_stream`; `"none"` / `"hamilton"` bypass Stage 2). Plugins implement `PVCSupportPlugin` (`on_reset`, `on_normal_beat`, `evaluate(BeatContext) -> PVCSupportDecision`) returning `"KEEP"`, `"VETO_PVC"`, or `"PROMOTE_PVC"`, or can be registered as 0-arg factories, classes, or 1-arg stateless callables. A deterministic 2-second local SQI veto runs before `evaluate()`, and plugin exceptions fall back safely to `"KEEP"`.

---

## 5. Strict Type Safety (PEP 484 / 585 / 604)

All new code must include static type annotations:
* Use modern PEP 604/585 syntax (`int | float | None`, `list[...]`, `dict[...]`) with `from __future__ import annotations` (enforced by `tests/test_tooling_uv_ruff.py`).
* Verify with `mypy`:
  ```bash
  uv run mypy src/repolaris
  ```

---

## 6. Automated Testing

All pull requests must pass the complete **237-test** pytest verification suite and Ruff checks:

```bash
# Recommended: Full pytest suite (237 tests, headless-safe)
QT_QPA_PLATFORM=offscreen uv run pytest -v

# Run dedicated uv & ruff tooling verification suite
QT_QPA_PLATFORM=offscreen uv run pytest tests/test_tooling_uv_ruff.py -v
```

*(Note: `python3 -m unittest discover tests` only executes `unittest.TestCase` methods and skips pytest-native tests; use `pytest` for full verification.)*

### Adding New Test Cases
Place unit tests in `tests/test_*.py`. Use synthetic ECG generators (`repolaris.utils.signal.generate_synthetic_ecg` or `StudyAPI.generate_demo_study`) to create reproducible test fixtures with known heart rates and QT durations.

---

## 7. Syncing Wiki with GitHub

The canonical wiki documentation lives in `docs/wiki/` and is mirrored in `wiki/` for GitHub Wiki publishing. Always sync `docs/wiki/` into `wiki/` before pushing:

```bash
# Mirror docs/wiki/ into wiki/
cp docs/wiki/*.md wiki/

# Clone your repository's wiki git repository
git clone https://github.com/numbecho/repolaris.wiki.git

# Copy all wiki files from the repository's wiki/ directory
cp -r wiki/* repolaris.wiki/

# Commit and push
cd repolaris.wiki
git add .
git commit -m "Update Repolaris documentation wiki"
git push origin master
```
