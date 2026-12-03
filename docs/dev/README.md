# Repolaris Developer Documentation

Technical architecture, contributor workflows, internationalization internals, and CI/CD packaging guides for **Repolaris** engineers and maintainers.

*(For physician, cardiologist, and clinical workstation guides, see the [Repolaris Clinical User Wiki](../wiki/Home.md).)*

## Developer Guides

| Guide | Scope |
| :--- | :--- |
| **[Architecture Overview](Architecture-Overview.md)** | Subpackage layout, 7-stage deterministic ECG pipeline, streaming buffers, and design boundaries. |
| **[Developer & Contributing Guide](Developer-Guide.md)** | Environment setup (`uv`/`pip`), Ruff linting, `pyside6-uic` UI compilation, plugin hooks (`@register_pvc_support`), typing, testing (`219` pytest tests), and wiki syncing. |
| **[Packaging & CI/CD Guide](Packaging-and-CI-CD-Guide.md)** | Native Briefcase installers (`.msi`, `.dmg`, `.deb`/`.AppImage`) and GitHub Actions workflow (`.github/workflows/build-artifacts.yml`). |
| **[Internationalization & Translation Guide](Internationalization-and-Translation-Guide.md)** | `i18n.py` architecture (`275` keys across base + 6 `_EXTRA_*` overlays), adding UI languages, and parity tests. |
| **[API Reference](../API_DOCUMENTATION.md)** | Python programmatic API documentation for `repolaris`. |
