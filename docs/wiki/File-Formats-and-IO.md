# File Formats, Out-of-Core Streaming & Clinical PDF Reporting

The [`repolaris.io`](https://github.com/numbecho/repolaris/blob/main/src/repolaris/io/__init__.py) package provides native parsers for nine ECG file format families, out-of-core `np.memmap` streaming via [`ecg_loader.py`](https://github.com/numbecho/repolaris/blob/main/src/repolaris/io/ecg_loader.py), and vector clinical PDF reporting via [`pdf_report.py`](https://github.com/numbecho/repolaris/blob/main/src/repolaris/io/pdf_report.py). Core I/O relies on `numpy` and `matplotlib`, with optional `pydicom` for DICOM metadata calibration and `zstandard` on Python `< 3.14` (Python `3.14+` uses stdlib `compression.zstd`).

For pipeline integration and beat classification, see [Architecture Overview](https://github.com/numbecho/repolaris/blob/main/docs/dev/Architecture-Overview.md), [Arrhythmia & AAMI EC57](Arrhythmia-and-AAMI-EC57), and [Getting Started](Getting-Started).

---

## 1. Supported Format Matrix

| Format | Waveform / Annotation Extensions | Origin / Hardware | Parser & Module |
| :--- | :--- | :--- | :--- |
| **DICOM Waveform** | `.dcm`, `.dicom` | Hospital PACS & 12-Lead Carts | [`dicom_reader.py`](https://github.com/numbecho/repolaris/blob/main/src/repolaris/io/dicom_reader.py): SOP Classes `1.2.840.10008.5.1.4.1.1.9.1.1` / `.9.1.2`, Tag `(5400, 1010)` multiplexed extraction. |
| **HL7 Annotated ECG** | `.xml`, `.aecg` | FDA Clinical Drug Trials (TQT) | [`hl7_reader.py`](https://github.com/numbecho/repolaris/blob/main/src/repolaris/io/hl7_reader.py): ANSI/HL7 aECG XML (`SLIST_PQ`, rhythm-vs-template filtering), `MDC_ECG_LEAD_*` codes, European comma decimals. |
| **SCP-ECG Standard** | `.scp` | Hospital & Holter Devices | [`scp_reader.py`](https://github.com/numbecho/repolaris/blob/main/src/repolaris/io/scp_reader.py): CEN EN 1064 / ISO 13713 uncompressed, 1st/2nd-difference, Default Huffman `19999`, Section 5 residuals, Table 8 lead IDs. |
| **Portable Clinical ECG** | `.pecg` | Repolaris Native Exchange | [`pecg_format.py`](https://github.com/numbecho/repolaris/blob/main/src/repolaris/io/pecg_format.py): 4-byte magic (`b"PECG"`), 12-byte container header (`<4sHBBI`), CBOR/JSON metadata, Zstandard/Deflate/raw `np.memmap`. |
| **ISHNE 1.0 Standard** | `.ecg` *(waveform)*, `.ann` *(annotations only)* | Commercial Holters (Mortara, GE, Rozinn) | [`ishne_reader.py`](https://github.com/numbecho/repolaris/blob/main/src/repolaris/io/ishne_reader.py): ISHNE 1.0 (1998), 522-byte header, nV integer scaling (`read_ishne`), binary `.ann` beat reader (`read_ishne_ann`). |
| **EXCORDE 3C** | `.e3c` | ICID (Cuba) Ambulatory Holters | [`e3c_reader.py`](https://github.com/numbecho/repolaris/blob/main/src/repolaris/io/e3c_reader.py): In-memory ZIP extractor, 2-channel `int16` stream, 25-byte QRS records (`<6IB`). |
| **European Data Format** | `.edf`, `.edf+` *(EDF-header `.bdf` only)* | Wearable Patches & Polysomnography | [`edf_reader.py`](https://github.com/numbecho/repolaris/blob/main/src/repolaris/io/edf_reader.py): EDF/EDF+ 256-byte header and per-channel physical dimension scaling. |
| **PhysioNet WFDB** | `.hea`, `.dat`, `.mat` *(waveform)*; `.atr`, `.q1c`, `.pu` *(annotations only)* | Clinical Research Benchmarks | [`wfdb_reader.py`](https://github.com/numbecho/repolaris/blob/main/src/repolaris/io/wfdb_reader.py): ASCII `.hea`, Format 16, `16+offset` `.mat`, Format 212, Format 310 (`read_wfdb`), and annotation reader (`read_wfdb_annotations`). |
| **Delimited Text / NumPy** | `.csv`, `.txt`, `.npy` | Community Sensors & Wearables (Shimmer3) | [`ecg_loader.py`](https://github.com/numbecho/repolaris/blob/main/src/repolaris/io/ecg_loader.py): Direct matrix ingestion and `"sep="` timestamped wearable CSV parsing. |

> **Note:** `read_ishne_ann`, `read_wfdb_annotations`, and `reconstruct_derived_leads` are exported from [`repolaris.io`](https://github.com/numbecho/repolaris/blob/main/src/repolaris/io/__init__.py).

---

## 2. Format Sniffing Engine (`sniff_ecg_format`)

[`sniff_ecg_format`](https://github.com/numbecho/repolaris/blob/main/src/repolaris/io/ecg_loader.py) inspects file magic bytes and XML headers (for files `>= 16` bytes), then falls back to `_EXT_FORMAT_MAP` extension lookup and returns `"unknown"` if unrecognized:

* **PECG**: `head16.startswith(b"PECG")` (4-byte magic at offset 0).
* **ISHNE**: `head16.startswith(b"ISHNE")` (full header/offset validation occurs later in `read_ishne()`).
* **NumPy**: `head16.startswith(b"\x93NUMPY")`.
* **EDF / EDF-header BDF**: `head16.startswith(b"0       ")` paired with `.edf` or `.bdf` extension (24-bit BioSemi BDF files do not carry this header and are not supported).
* **DICOM**: 128-byte preamble followed by `b"DICM"` at offset 128 (`is_dicom_file`).
* **SCP-ECG**: File size `>= 32` bytes and bytes 0–14 checking `sec_id == 0`, `sec_len > 16`, and `file_len <= st_size + 16` (`is_scp_file`; CRC fields are read without verification).
* **HL7 aECG**: First 2048 bytes matching `("<AnnotatedECG" in head or "urn:hl7-org:v3" in head) and ("<series" in head or "<sequence" in head)` (`is_hl7_xml`).

```python
from repolaris.io import sniff_ecg_format, load_ecg_dataset

fmt = sniff_ecg_format("patient_ecg_file")
print(f"Detected format: {fmt}")

signals, fs, meta = load_ecg_dataset("patient_ecg_file")
print(f"Sampling frequency: {fs} Hz | Channels: {list(signals.keys())}")
```

---

## 3. Out-of-Core Holter Streaming (`SignalBuffer` & `stream_ecg_chunks`)

For recordings exceeding `mmap_threshold_samples` (default `1_800_000` samples per channel, e.g., 2 hours at 250 Hz or 24h–48h Holters), [`open_ecg_buffer`](https://github.com/numbecho/repolaris/blob/main/src/repolaris/io/ecg_loader.py) backs lead arrays with on-disk `np.memmap` storage, and [`stream_ecg_chunks`](https://github.com/numbecho/repolaris/blob/main/src/repolaris/io/ecg_loader.py) yields overlapping windows (consumed by [`analyze_ecg_stream`](https://github.com/numbecho/repolaris/blob/main/src/repolaris/detection/pipeline.py)). Direct bounded-memory streaming without loading the full recording into RAM first applies to `.pecg` (`mmap=True`) and WFDB Format 16 (`iter_wfdb_chunks_format16`); other formats load via `load_ecg_dataset()` before spilling to temporary `np.memmap` files:

```python
from repolaris.io import open_ecg_buffer, stream_ecg_chunks
from repolaris.detection.pipeline import analyze_ecg_stream

# 1. Context-managed lead slicing (ISHNE code 6 maps to "Lead_II")
with open_ecg_buffer("24h_holter.ecg", mmap_threshold_samples=1_800_000) as buf:
    first_10s = buf.get_slice("Lead_II", start_sample=0, end_sample=int(10 * buf.fs))

# 2. Direct chunk generator vs. full streaming analysis (5-min chunks, 5-sec overlap)
for chunk in stream_ecg_chunks("24h_holter.ecg", lead_name_or_index="Lead_II", chunk_duration_sec=300.0, overlap_sec=5.0):
    _ = chunk["signal"]  # core slice bounded by chunk["core_start_sample"]:chunk["core_end_sample"]

results = analyze_ecg_stream("24h_holter.ecg", lead="Lead_II", chunk_duration_sec=300.0, overlap_sec=5.0)
print(f"Total Beats: {results['summary']['total_beats']} | AF Burden: {results['af_report']['af_burden_pct']:.2f}%")
```

---

## 4. Printable 2-Page Clinical PDF Reports (`pdf_report.py`)

[`generate_clinical_pdf_report`](https://github.com/numbecho/repolaris/blob/main/src/repolaris/io/pdf_report.py) renders vector PDFs via Matplotlib (`PdfPages`, `Figure`) without requiring a browser or LaTeX installation:

* **Page 1:** Patient & Study Demographics, Executive Repolarization & Arrhythmia KPI Summary Table, a 10-second calibrated ECG disclosure strip ($25\text{ mm/s}$, $10\text{ mm/mV}$) with R-peak, Q-onset, and T-end markers, and the Clinical Events Diary.
* **Page 2:** Hourly Holter Distribution Table, Poincaré Lorentz plot ($RR_n$ vs $RR_{n+1}$), and QT-RR Restitution & Hysteresis curve.

```python
from repolaris.io import generate_clinical_pdf_report

generate_clinical_pdf_report(
    filepath="patient_holter_report.pdf",
    analysis_results=results,
    patient_metadata={"patient_id": "PT-104", "age": 64, "sex": "Female", "indication": "Syncope"},
    fs=250.0,
    lead_name="Lead_II",
)
```

---

## 5. Format-Specific Notes & Operational Limits

### Calibration, Derived Leads & Metadata Details
* **DICOM (`read_dicom_waveform`):** When `pydicom` is installed, raw ADC integers from Tag `(5400, 1010)` are calibrated to millivolts using `ChannelBaseline` and `ChannelSensitivity`:

$$\text{Signal (mV)} = (\text{ADC} - \text{Baseline}) \times \text{Sensitivity}$$

  Without `pydicom`, `_read_native_dicom` falls back to 12 channels (or 1 if `< 12` samples), `500.0` Hz, and `200.0` LSB/mV.
* **HL7 aECG (`read_hl7_aecg`):** Converts European comma decimals (`0,005 mV`) to Python `float` values and maps IEEE 11073-10102 `MDC_ECG_LEAD_*` codes.
* **SCP-ECG (`read_scp_ecg`):** `read_scp_ecg()` returns decoded leads as recorded; call `reconstruct_derived_leads(signals)` from [`ecg_loader.py`](https://github.com/numbecho/repolaris/blob/main/src/repolaris/io/ecg_loader.py) explicitly to compute `III`, `aVR`, `aVL`, and `aVF` from `I` and `II` for 8-lead ECGs.
* **Portable `.pecg` (`save_pecg`, `load_pecg`):** `save_pecg()` supports preserving de-identified demographics (`Age`, `Sex`, `Race`, `Pacemaker Status`, `Clinical Indication`) as well as `"zstd"`, `"deflate"`/`"zlib"`, or `"none"` compression (enabling zero-copy `np.memmap`). *(Note: the desktop GUI sets biological sex to `"UNKNOWN"` during de-identified export, while the Python API lets callers pass `Sex` explicitly.)*
* **Unified Dataset Output & Lead Names:** `load_ecg_dataset()` returns `(signals, fs, meta)` where `signals` maps lead names to 1D `float` NumPy arrays (in mV), `fs` is the sampling rate (Hz), and `meta` is a metadata dictionary. Lead keys reflect source format conventions (e.g., `"Lead_II"` for ISHNE vs. `"Lead II"` for DICOM/HL7); `analyze_ecg_stream()` returns the standard pipeline dict including `summary` and `af_report`.

### Operational Limits & Failure Modes
* **Temp-File Cleanup:** `SignalBuffer` creates temporary `np.memmap` backing files when exceeding `mmap_threshold_samples`; always use `with open_ecg_buffer(...) as buf:` or call `buf.close()` to release file handles and unlink temp files.
* **Unsupported / Unknown Inputs:** `load_ecg_dataset()` raises `ValueError` when `sniff_ecg_format()` returns `"unknown"` or when given annotation-only files (`.ann`, `.atr`, `.q1c`, `.pu`).
* **`.pecg` Compression Fallback:** On Python `< 3.14` without `zstandard`, `save_pecg(..., compression="zstd")` falls back to `zlib` deflate, while `load_pecg()` on an existing `zstd`-compressed file raises `ImportError` until `zstandard` is installed.
* **Untrusted Input & Resource Ceilings (`v1.0.1`):**
  * **HL7 aECG XML (`hl7_reader.py`):** Uses a bounded stdlib Expat parser that rejects DTD/entity declarations (preventing XXE / Billion Laughs), checks regular files via `os.O_NONBLOCK` + `stat.S_ISREG` (blocking FIFO deadlocks), and caps cumulative reads at `250 MB` (`MAX_HL7_XML_BYTES`).
  * **Excorde 3C (`e3c_reader.py`):** Uses chunked bounded ZIP decompression (`_read_zip_member_bounded`) capping `current.ECG` at `2 GB` (`MAX_E3C_ECG_BYTES`) and `current.QRS` at `50 MB` (`MAX_E3C_QRS_BYTES`), with channel count validation (`1 <= channels <= 16`).
  * **Format Size Ceilings:** Global `2 GB` file size cap in `load_ecg_dataset()`, `500 MB` in `dicom_reader.py`, `250 MB` in `scp_reader.py`, and `.pecg` limits (`10 MB` metadata, `64` channels, `100,000,000` samples, `2 GB` uncompressed payload).
