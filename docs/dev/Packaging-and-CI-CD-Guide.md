# Packaging, Distribution & CI/CD Guide

This guide covers the native desktop packaging and continuous integration strategy for **Repolaris** using **[Briefcase (BeeWare)](https://briefcase.readthedocs.io/)**, which wraps the application into native platform installers (Windows `.msi`, macOS `.dmg`, Linux `.AppImage` / `.deb`) with system integration, desktop shortcuts, and clean uninstallation.

---

## 1. Strategy Overview

| Feature | BeeWare Briefcase Distribution |
| :--- | :--- |
| **Primary Goal** | Polished end-user installer for hospital clinics and research workstations |
| **Output Type** | Native platform installer (`.msi`, `.dmg`, `.AppImage`, `.deb`) |
| **Packaging Standard** | PEP 621 & PEP 639 (`pyproject.toml` `[tool.briefcase]`) |
| **OS Registration** | Full (Start Menu, Programs & Features, desktop icon) |
| **CI Automation** | GitHub Actions matrix (`.github/workflows/build-artifacts.yml`) |

---

## 2. Setting Up Required Build Tools

### Windows Build Environment

1. **Python $\ge 3.12$ (64-bit; CI pins `3.12` for Briefcase releases)**: Ensure Python is installed from [python.org](https://www.python.org/) with "Add to PATH" checked.
2. **Microsoft Visual C++ Build Tools**:
   - Download the [Visual Studio Build Tools](https://visualstudio.microsoft.com/visual-cpp-build-tools/).
   - In the installer, select **Desktop development with C++** (includes MSVC compiler and Windows SDK).
3. **WiX Toolset (for Briefcase MSI packaging)**:
   - Briefcase automatically downloads the WiX Toolset during its first run, or you can install it via:
     ```powershell
     dotnet tool install --global wix
     ```

### Linux (Ubuntu / Debian) Build Environment

Install the required C/C++ compiler, Python development headers, OpenGL/Qt runtime libraries, and Debian packaging utilities:

```bash
sudo apt-get update
sudo apt-get install -y \
    build-essential \
    python3-dev \
    python3-venv \
    patchelf \
    libgl1 \
    libegl1 \
    libxkbcommon-x11-0 \
    libgtk-3-dev \
    appstream \
    dpkg-dev \
    debhelper \
    fakeroot
```

### macOS Build Environment

Install the Apple Developer Command Line Tools (macOS `14.0+` (Sonoma) minimum deployment target (required by `PySide6>=6.12.0` `macosx_14_0` wheels), `universal_build = false` in `pyproject.toml`):

```bash
xcode-select --install
```

---

## 3. Local Build Instructions

Install the pinned Briefcase version used in CI (or the `[packaging]` extra declaring `briefcase>=0.3.20`):

```bash
pip install "briefcase==0.4.7"
```

Execute the 3-step Briefcase workflow:

```bash
# 1. Generate the platform-specific scaffold (add on Linux host builds)
briefcase create --no-input

# 2. Build the application code and dependencies (add on Linux host builds)
briefcase build --no-input

# (Windows only) Copy the repository's LICENSE.rtf into the generated WiX (*.wxs) directory
# before packaging the MSI installer.

# 3. Generate the distribution installer
#    - macOS:   briefcase package --no-input --adhoc-sign
#    - Linux:   briefcase package --no-input
#    - Windows: briefcase package --no-input
briefcase package --no-input
```

The resulting installers are located in `dist/` (matching version `1.0.1` in `pyproject.toml`):
- **Windows**: `dist/Repolaris-1.0.1.msi`
- **macOS**: `dist/Repolaris-1.0.1.dmg`
- **Linux**: `dist/Repolaris-1.0.1.deb` (or `.AppImage`)

---

## 4. Continuous Integration & CD Integration

Repolaris includes an automated multi-platform GitHub Actions workflow located at `.github/workflows/build-artifacts.yml` (scoped with `permissions: contents: read`, `QT_QPA_PLATFORM: offscreen`, `PYTHONUTF8: "1"`, and PR-only concurrency cancellation).

### Workflow Triggers
* **Push to `main` & Pull Requests**: Runs the `lint`, `test`, `uv-test`, and `security-audit` verification jobs across the full **229-test** pytest suite.
* **Release Tags (`v*`)**: Validates that the tag matches `project.version`, `tool.briefcase.version`, and `repolaris.__version__`, runs all CI checks, and builds cross-platform installers in `briefcase-release`.
* **Manual Dispatch (`workflow_dispatch`)**: Runs CI on demand; pass the boolean input `build_installers: true` (defaults to `false`) to also execute `briefcase-release`.

### Pipeline Jobs
1. **`lint` Job (`ubuntu-24.04`, Python `3.14`)**: Verifies tag-to-version parity on `v*` tags, syncs dev lint tooling via `uv sync --locked --no-install-project --only-group dev`, and runs `uv run ruff check src tests`.
2. **`test` Job (`ubuntu-24.04`, Python `3.12`)**: Installs headless Qt runtime libraries (`libgl1`, `libegl1`, `libxkbcommon-x11-0`, `libdbus-1-3`), installs `pip install -e ".[dev,gui,wfdb]"`, and runs `pytest -v` across all 229 tests.
3. **`uv-test` Job (`ubuntu-24.04`, matrix `3.12`, `3.13`, `3.14`, and experimental `3.15` with `continue-on-error: true`)**: Uses `astral-sh/setup-uv@v5` with `UV_PYTHON` set per matrix leg and per-version `cache-suffix`, runs `uv sync --locked --all-extras --dev`, and executes `uv run pytest -v`.
4. **`security-audit` Job (`ubuntu-24.04`, Python `3.12`)**: Exports locked dependencies via `uv export --locked --no-hashes --all-extras --all-groups --no-emit-project` and runs `uvx pip-audit -r ... --no-deps` to block releases on known CVEs.
5. **`briefcase-release` Job (`windows-2022`, `ubuntu-24.04`, `macos-15`)**: Gated on `needs: [lint, test, uv-test, security-audit]` and `refs/tags/v*` (or `workflow_dispatch` with `build_installers: true`). Installs `briefcase==0.4.7`, runs Linux builds inside a clean system Python 3.12 venv, copies `LICENSE.rtf` into the Windows WiX `*.wxs` directory, passes `--adhoc-sign` on macOS only, and uploads `repolaris-distribution-<matrix.os>` artifacts (`if-no-files-found: error`, 30-day retention).

---

## 5. Troubleshooting & Best Practices

* **Qt Display Failures on Headless Linux**: In CI/CD or Docker testing environments without an X11 server, set `QT_QPA_PLATFORM=offscreen` (configured by default in `.github/workflows/build-artifacts.yml`) and ensure `libgl1`, `libegl1`, `libxkbcommon-x11-0`, and `libdbus-1-3` are installed.
