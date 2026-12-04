# FAQ and Troubleshooting

Frequently asked questions, troubleshooting steps, and academic reference information for Repolaris.

---

## 1. Frequently Asked Questions

### What is the relationship between PyECG and Repolaris?
**Repolaris** is the modernized, rebranded evolution of PyECG (originally developed under DrC. Alexander Suárez León at Universidad de Oriente and KU Leuven STADIUS). Repolaris refactors the original research codebase into modular Python 3.12+ subpackages (`repolaris.io`, `repolaris.detection`, `repolaris.preprocessing`, `repolaris.api`, `repolaris.benchmarks`, `repolaris.utils`, `repolaris.resources`, `repolaris.plugins`, `repolaris.weights`), adds universal open clinical format readers (DICOM, HL7 aECG, SCP-ECG, ISHNE, Excorde 3C, EDF, WFDB), implements ANSI/AAMI EC57 and Patrick Hamilton (2002) OSEA beat classification, introduces the `.pecg` exchange container, supports out-of-core 24h–48h Holter streaming and printable 2-page PDF reports, and upgrades GUI rendering to 60fps via PyQtGraph.

### Can I run Repolaris headlessly on a Linux server without a display?
**Yes.** All signal processing routines, core format loaders, streaming buffers, metric calculators, beat classifiers, and PDF report generators are decoupled from desktop GUI dependencies. You can install core dependencies without GUI packages (`pip install repolaris`, or `pip install "repolaris[wfdb]"` if you also need `wfdb` and `pydicom` for WFDB/DICOM records) and run `repolaris analyze record.ecg --stream --pdf report.pdf` in automated Docker containers, CI pipelines, or Linux compute clusters.

### Which QTc formula should I use?
Repolaris computes four population rate-correction formulations (`compute_qtc`) alongside an individualized restitution estimate (`QTc,ind`):
* **Bazett (1920):** $QT_c = QT_{\text{ms}} / \sqrt{RR}$ — Traditional clinical standard, but overcorrects during tachycardia ($> 85\text{ BPM}$) and undercorrects during bradycardia ($< 60\text{ BPM}$).
* **Fridericia (1920):** $QT_c = QT_{\text{ms}} / \sqrt[3]{RR}$ — Preferred by the FDA (ICH E14 Thorough QT guidance) because it maintains physiological stability across elevated heart rates.
* **Framingham (1992):** $QT_c = QT_{\text{ms}} + 154 \cdot (1 - RR)$ — Linear regression formulation (with $QT_{\text{ms}}$ in ms and $RR$ in seconds) derived from the Framingham Heart Study for broad population screening.
* **Hodges (1983):** $QT_c = QT_{\text{ms}} + 1.75 \cdot (\text{HR} - 60)$ — Linear heart-rate adjustment (with $QT_{\text{ms}}$ in ms and $\text{HR}$ in BPM) widely used in hospital telemetry.
* **Individualized $QT_{c,\text{ind}}$ (Pueyo et al., 2004):** Evaluates the patient's own biparametric QT-RR restitution curve (after multi-beat hysteresis compensation) at $RR = 1.0\text{ s}$ ($60\text{ BPM}$), eliminating population-formula rate distortion in long-term Holter recordings.

---

## 2. Troubleshooting

### Issue: "GUI dependencies not installed" error when launching `repolaris-gui`
**Solution:** Install GUI optional dependencies:
```bash
# From PyPI
pip install "repolaris[gui]"

# Or from a local editable checkout
pip install -e ".[gui]"
```
Ensure `PySide6` and `pyqtgraph` are installed in your active virtual environment. On minimal or headless Linux systems, also install the Qt/OpenGL runtime libraries (`sudo apt-get install -y libgl1 libegl1 libxkbcommon-x11-0 libdbus-1-3`) and set `QT_QPA_PLATFORM=offscreen` when running without an X11 display.

### Issue: Corrupted or missing T-waves in noisy Holter recordings
**Solution:** Evaluate the Two-Stage Signal Quality Index (SQI) via `evaluate_lead_quality` (or multi-lead `rank_leads_two_stage`) before running delineation. `evaluate_lead_quality` sets `passed_absolute_gate=True` for leads meeting `ACCEPTABLE` (`psqi >= 0.30`, `bassqi >= 0.40`, `non_flat_ratio >= 0.50`, `ksqi >= 1.5`, `snr_db >= 3.0`) and `verdict="EXCELLENT"` when `psqi >= 0.50`, `bassqi >= 0.70`, `non_flat_ratio >= 0.80`, `ksqi >= 3.0`, and `snr_db >= 10.0`:
```python
from repolaris.detection.sqi import evaluate_lead_quality

sqi = evaluate_lead_quality(lead_signal, fs=500.0)
if not sqi["passed_absolute_gate"]:
    print(f"Warning: Lead quality ({sqi['verdict']}) failed Stage 1 gate: {sqi['failed_criteria']}")
```

### Issue: Incompatible ISHNE `.ecg` or compressed SCP-ECG `.scp` files
**Solution:**
* For ISHNE `.ecg`, Repolaris automatically inspects the `ISHNE1.0` magic bytes and variable-length header block offset.
* For SCP-ECG `.scp`, Repolaris decodes uncompressed Section 0, 3, and 6 rhythm waveforms, 1st- and 2nd-order difference encoding, Section 2 **CEN EN 1064 Default Huffman Table (`n_huff_tables == 19999`)**, and Section 4 + Section 5 reference-beat residual reconstruction. It raises a descriptive `NotImplementedError` only for **custom** Section 2 Huffman tables (`n_tables != 19999`) or when Section 3 flags reference-beat subtraction while Section 5 is missing.

---

## 3. Academic Attribution and Citations

If you use Repolaris in academic research, clinical studies, or software applications, please cite the foundational publication from Universidad de Oriente and KU Leuven:

> **Suárez-León, A. A., Varon, C., Willems, R., Van Huffel, S., & Vázquez-Seisdedos, C. R. (2018).**  
> *PyECG: A software tool for the analysis of the QT interval in the electrocardiogram.*  
> Revista Ingeniería Electrónica, Automática y Comunicaciones (RIELAC), 39(2), 54-69.  
> [https://rielac.cujae.edu.cu/index.php/rie/article/view/498](https://rielac.cujae.edu.cu/index.php/rie/article/view/498)

### BibTeX Citation:
```bibtex
@article{suarez2018herramienta,
  title = {PyECG: A software tool for the analysis of the QT interval in the electrocardiogram},
  author = {Suárez-León, Alexander A. and Varon, Carolina and Willems, Rik and Van Huffel, Sabine and Vázquez-Seisdedos, Carlos R.},
  journal = {Revista Ingeniería Electrónica, Automática y Comunicaciones (RIELAC)},
  volume = {39},
  number = {2},
  pages = {54--69},
  year = {2018},
  url = {https://rielac.cujae.edu.cu/index.php/rie/article/view/498}
}
```
