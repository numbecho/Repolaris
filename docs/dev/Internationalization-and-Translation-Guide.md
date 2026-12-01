# Internationalization (i18n) and Translation Guide

Welcome to the **Repolaris Internationalization (i18n) Guide**. This document outlines how localized translations are structured and provides step-by-step instructions for contributors who want to add a new language to the desktop GUI and the wiki documentation.

---

## 1. Core Architectural Policy

To maintain long-term maintainability across a global biomedical engineering community, Repolaris adheres to a strict two-tier localization policy:

1. **Source Code & Algorithmic Core (Strictly English):**
   * All Python variable names, class names, function signatures, internal logic, algorithmic comments, and docstrings **must remain in English**.
   * Scientific formulas, math models (e.g., Berger QTVI, Bazett/Fridericia, Pan-Tompkins), and internal database schemas remain untranslated.
2. **User Interface (UI) & Documentation (Fully Internationalized):**
   * All patient-facing and clinician-facing visual elements (GUI buttons, KPI cards, table headers, diagnostic override dialogs, and event alert descriptions) are externalized into localized translation dictionaries.
   * Documentation wiki pages can be translated into any language.

---

## 2. Supported Languages

| Language Code | Language Name | Native Name | Status |
| :--- | :--- | :--- | :--- |
| **`en`** | English | English | Default / Baseline |
| **`es`** | Spanish | Español | Complete (100%) |
| **`fr`** | French | Français | Complete (100%) |
| **`de`** | German | Deutsch | Complete (100%) |
| **`pt`** | Portuguese | Português | Complete (100%) |

---

## 3. How the UI Translation Engine Works

The internationalization engine resides in `src/repolaris/i18n.py`:

```
src/repolaris/
├── i18n.py                   # Central translation dictionary (275 keys) and locale helpers
├── app.py                    # GUI workstation importing tr(), set_locale()
```

### Key Components

* **`SUPPORTED_LANGUAGES`:** `dict[str, str]` mapping ISO 639-1 language codes (`"en"`, `"es"`, `"fr"`, `"de"`, `"pt"`) to their native display names.
* **`TRANSLATIONS`:** Nested dictionary mapping language codes to key-value string pairs. At module load time, `src/repolaris/i18n.py` merges **107 additional keys** (out of 275 total keys) into `TRANSLATIONS` from six overlay dictionaries: `_EXTRA_QTRR_TRANSLATIONS` (21), `_EXTRA_UI_AUDIT_TRANSLATIONS` (36), `_EXTRA_V080_TRANSLATIONS` (21), `_EXTRA_V090_TRANSLATIONS` (19), `_EXTRA_V090_PHASE2_TRANSLATIONS` (8), and `_EXTRA_V096_TRANSLATIONS` (2).
* **`tr(key, **kwargs)`:** Looks up the translated string for the active locale, automatically falling back to the English baseline if a key is missing.
* **`set_locale(locale)` / `get_current_locale()` / `get_supported_locales()`:** Public helpers to switch and inspect active or available locales.

```python
from repolaris.i18n import tr, set_locale

# Switch active language
set_locale("es")

# Retrieve localized string
label = tr("btn_open")  # Returns "Importar"

# Formatting with dynamic arguments
msg = tr("adv_total_cycles", count=142)  # Returns "Total de Ciclos Analizados: 142"
```

---

## 4. How to Add a New Language to the UI (Step-by-Step)

Want to add Italian (`it`), Japanese (`ja`), or another language? Follow these four steps:

### Step 1: Register Language Code in `src/repolaris/i18n.py`

Open `src/repolaris/i18n.py` and add your language to `SUPPORTED_LANGUAGES`:

```python
SUPPORTED_LANGUAGES: dict[str, str] = {
    "en": "English",
    "es": "Español",
    "fr": "Français",
    "de": "Deutsch",
    "pt": "Português",
    "it": "Italiano",      # <-- Add your new language
}
```

### Step 2: Add Base & Overlay Translation Entries

Copy the `TRANSLATIONS["en"]` dictionary block under your new language code (e.g., `"it"`), **and** add matching entries for your language code in all six `_EXTRA_*_TRANSLATIONS` overlay dictionaries in `src/repolaris/i18n.py` (275 keys total). Translate all values while **preserving exact dictionary keys and `{placeholder}` tokens**:

```python
TRANSLATIONS["it"] = {
    "app_title": "Repolaris",
    "demo_filename": "Demo del Ritmo Sintetico (72 BPM)",
    "channel_label": "Canale:",
    "language_label": "Lingua:",
    "btn_open": "Importa",
    "btn_export": "Esporta Caso (.pecg)",
    # ... translate remaining base keys + all 6 _EXTRA_*_TRANSLATIONS overlays ...
}
```

### Step 3: Register in `SettingsDialog` (`src/repolaris/app.py`)

The `QMenuBar` Languages submenu reads `SUPPORTED_LANGUAGES` dynamically, but `SettingsDialog.__init__` maintains an explicit list `self.lang_codes` in `src/repolaris/app.py`. Add your new code there:

```python
self.lang_codes = ["en", "es", "fr", "de", "pt", "it"]
```

### Step 4: Register & Verify in `tests/test_i18n.py`

Add your new language code to the parity check tuple in `tests/test_i18n.py` (`test_dictionary_key_parity`, which currently checks `("es", "fr", "de", "pt")`), then run the test suite:

```bash
uv run pytest tests/test_i18n.py -v
```

If any of the 275 keys is missing, the test output will list the exact missing keys so you can fill them in.

---

## 5. How to Translate the Wiki Documentation

To translate wiki pages:

1. Duplicate the target markdown file in `docs/wiki/` (and mirror to `wiki/`) with the language code suffix (e.g., `Getting-Started.es.md`, `Workstation-GUI-Guide.fr.md`, or inside `docs/wiki/i18n/<lang>/`).
2. Translate the narrative text while keeping code snippets, CLI commands, and LaTeX math formulas (`$QT_c$`, `QTVI`) intact.
3. Link the translation in `_Sidebar.md` under a **Languages / Idiomas** section.

---

## 6. Medical Terminology Guidelines

When translating clinical terms, adhere to standard electrophysiology conventions:

| English Term | Spanish (es) | French (fr) | German (de) | Portuguese (pt) |
| :--- | :--- | :--- | :--- | :--- |
| **Normal Sinus Rhythm** | Ritmo Sinusal Normal | Rythme Sinusal Normal | Normaler Sinusrhythmus | Ritmo Sinusal Normal |
| **Premature Ventricular Contraction (PVC)** | Contracción Ventricular Prematura (CVP) | Extrasystole Ventriculaire (ESV) | Ventrikuläre Extrasystole (VES) | Contração Ventricular Prematura (CVP / PVC) |
| **Premature Atrial Contraction (PAC)** | Contracción Auricular Prematura (CAP) | Extrasystole Auriculaire (ESA) | Supraventrikuläre Extrasystole (SVES) | Contração Atrial Prematura (CAP / PAC) |
| **Ventricular Repolarization** | Repolarización Ventricular | Repolarisation Ventriculaire | Ventrikuläre Repolarisation | Repolarização Ventricular |
| **Rate-Corrected QT (QTc)** | QT Corregido (QTc) | QT Corrigé (QTc) | Frequenzkorrigiertes QT (QTc) | QT Corrigido (QTc) |
| **Signal-to-Noise Ratio (SNR)** | Relación Señal-Ruido (SNR) | Rapport Signal sur Bruit (RSB) | Signal-Rausch-Verhältnis (SNR) | Relação Sinal-Ruído (SNR) |
| **Digital Calipers** | Calibradores Digitales | Pied à coulisse digital | Digitale Messzange | Calibradores Digitais |
