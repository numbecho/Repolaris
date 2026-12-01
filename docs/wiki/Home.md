# Welcome to the Repolaris Clinical Wiki

**Repolaris** is an open-source clinical and research workstation for continuous electrocardiogram (ECG) waveform review, automated arrhythmia triage, and high-precision ventricular repolarization (QT interval) analysis.

Originally introduced as **PyECG** (*Suárez-León et al., 2018; Universidad de Oriente / KU Leuven STADIUS*), Repolaris provides cardiologists, electrophysiologists, clinical research organizations (CROs), and biomedical teams with a vendor-neutral workstation for reviewing hospital 12-lead ECGs and 24h–48h ambulatory Holter recordings—complete with 60fps interactive digital calipers, rate-corrected QT ($QT_c$), Berger QTVI, 10-model QT-RR restitution and hysteresis compensation, spatial QT dispersion ($QT_d$), microvolt T-wave alternans (TWA), heart rate turbulence (HRT), HRV, atrial fibrillation burden screening, ANSI/AAMI EC57 beat classification, de-identified `.pecg` case exchange, and printable 2-page clinical PDF reports.

```
+----------------------------------------------------------------------------------------------------+
|                                REPOLARIS CLINICAL WORKFLOW                                         |
+----------------------------------------------------------------------------------------------------+
|  [Open Clinical Record]  -->  [Signal Quality & Filtering]  -->  [Measurements & Triage]  -->  [Review & Report]  |
|  - DICOM Waveform             - 50/60 Hz Notch & Bandpass        - R-Peaks, Q-Onset, J-Pt     - 60fps Calipers    |
|  - HL7 aECG XML               - Baseline Wander Removal          - T-End (5 built-in modes)   - Events Diary      |
|  - SCP-ECG (EN 1064)          - Stage 1 Absolute SQI             - QTc (4 pop. + QTc,ind)     - Holter Triage     |
|  - ISHNE 1.0 (.ecg)           - Stage 2 Multi-Lead Voting        - 10 Pueyo Restitution       - QT-RR Dynamics    |
|  - Excorde 3C (.e3c)          - Automatic Optimal Lead           - Berger QTVI, QTd, TWA      - Butterfly & T-PCA |
|  - EDF / EDF+ (.edf)                                             - HRT, HRV, Hysteresis       - 2-Page PDF Report |
|  - WFDB (.hea/.dat/.mat)                                         - AF Burden & Hourly Trends  - .pecg Case Export |
+----------------------------------------------------------------------------------------------------+
```

---

## Clinical & User Navigation

| Guide | What You'll Find |
| :--- | :--- |
| **[Getting Started](Getting-Started)** | Installing Repolaris, launching the desktop workstation (`repolaris-gui`), and running quick analyses or PDF exports. |
| **[Workstation GUI Guide](Workstation-GUI-Guide)** | Using the interactive 60fps viewer, dragging Q-onset/T-end calipers, reclassifying beats (`N`/`V`/`S`/`F`/`Q`), navigating the 7 clinical inspector tabs, and exporting PDFs or `.pecg` cases. |
| **[File Formats & Clinical I/O](File-Formats-and-IO)** | Supported hospital and Holter formats (DICOM Waveform, HL7 aECG XML, SCP-ECG, ISHNE 1.0, Excorde 3C, EDF/EDF+, WFDB, `.pecg`) and 24h–48h streaming. |
| **[Electrophysiology & Algorithms](Electrophysiology-and-Algorithms)** | Clinical definitions and equations for $QT_c$ (Bazett, Fridericia, Framingham, Hodges, $QT_{c,\text{ind}}$), FDA CiPA sub-intervals, AF burden, Berger QTVI, $QT_d$, TWA, HRT, HRV, hysteresis, and Two-Stage SQI. |
| **[Arrhythmia & AAMI EC57](Arrhythmia-and-AAMI-EC57)** | ANSI/AAMI EC57 beat classes (`N`, `V`, `S`, `F`, `Q`), Patrick Hamilton (2002) OSEA template matching, rhythm sequences, hourly Holter histograms, clinical event alerts, and physician overrides. |
| **[FAQ & Troubleshooting](FAQ-and-Troubleshooting)** | Selecting the right $QT_c$ formula, handling noisy Holters or compressed SCP-ECG files, workstation troubleshooting, and academic citation guidelines. |

---

## Clinical Highlights (Repolaris 0.9.20)

* **Vendor-Neutral Hospital & Holter Ingestion:** Open DICOM Waveform (`.dcm`/`.dicom`), HL7 Annotated ECG XML (`.xml`/`.aecg`), SCP-ECG (CEN EN 1064 `.scp`, including default Huffman `19999` and Section 5 reference beats), ISHNE 1.0 `.ecg`, Excorde 3C `.e3c`, EDF/EDF+ `.edf`/`.edf+`, PhysioNet WFDB `.hea`/`.dat`/`.mat`, `.pecg`, and `.csv`/`.txt`/`.npy` without proprietary vendor software.
* **24h–48h Long-Term Holter Review:** Out-of-core disk-backed streaming processes multi-day Holter studies smoothly and aggregates 1-hour epochs (HR extrema, PVCs, PACs, couplets, VT runs, pauses $\ge 2.0\text{ s}$, and hourly AF burden) in the **`Holter Triage`** tab.
* **Printable 2-Page Clinical PDF Reports:** Export vector PDF summaries with patient metadata, executive KPIs, calibrated 10-second ECG strips ($25\text{ mm/s}$, $10\text{ mm/mV}$), Events Diary, hourly Holter tables, Poincaré plots, and QT-RR restitution curves.
* **Interactive Digital Calipers & Physician Overrides:** Drag Q-onset and T-end calipers at 60fps for real-time $QT$ and $QT_c$ recalculation, or press `N`, `V`, `S`, `F`, `Q` to reclassify beats with immediate burden, HRV, and HRT updates.
* **Comprehensive Repolarization & Autonomic Suite:** Includes FDA CiPA sub-intervals ($J\text{–}T_{\text{peak}}c$, $T_{pe}$, $T_{pe}/QT$), Poincaré $STV_{QT}/LTV_{QT}$, 3D SVD T-wave morphology (`Butterfly & T-PCA`), 10-model Pueyo (2004) QT-RR restitution with hysteresis lag compensation, multi-lead QT dispersion ($QT_d$, $T_{pe,d}$), Spectral & MMA T-wave alternans, Heart Rate Turbulence ($TO$, $TS$), full HRV, PRSA ($DC/AC$), ST-segment ischemia screening, AF-gated P-wave/AV conduction, ECG-Derived Respiration (`EDR`/`CVHR`), circadian day/night stratification, and a `fs >= 1000 Hz` pacemaker spike guard.
* **De-Identified Case Exchange (`.pecg`) & Multilingual UI:** Share anonymized multi-lead studies with calipers and annotations in a single compressed `.pecg` file, and switch the desktop interface live between English, Español, Français, Deutsch, and Português.

---

*Looking for software architecture, contributor setup, plugin hooks, i18n internals, or CI/CD packaging guides? See the **[Developer Documentation](https://github.com/numbecho/repolaris/tree/main/docs/dev)** (`docs/dev/` in the repository).*
