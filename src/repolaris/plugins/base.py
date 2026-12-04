"""Shared feature encoding, online normal-beat statistics, and CBOR/JSON weight I/O for Repolaris PVC plugins."""

from __future__ import annotations

import json
import logging
import math
import os
import stat
import struct
from pathlib import Path
from typing import Any

import numpy as np

from repolaris.detection.classifier import BeatClass
from repolaris.plugins import BeatContext

logger = logging.getLogger(__name__)

WEIGHTS_DIR: Path = Path(__file__).resolve().parent.parent / "weights"

FEATURE_NAMES: tuple[str, ...] = (
    "qrs_width_ratio",
    "qrs_dur_100ms",
    "best_corr",
    "corr_dissimilarity",
    "signed_area_ratio",
    "polarity_flipped",
    "log_p2p_ratio",
    "pre_ratio",
    "post_ratio",
    "comp_ratio",
    "is_irregular_rhythm",
    "hf_emg_ratio",
    "baseline_step_ratio",
    "local_non_flat_ratio",
    "crit_width",
    "crit_inv",
    "bin_0",
    "bin_1",
    "bin_2",
    "bin_3",
    "bin_4",
    "bin_5",
    "bin_6",
    "bin_7",
)
N_FEATURES: int = len(FEATURE_NAMES)

_UNSET: Any = object()

try:
    import cbor2 as _cbor2  # type: ignore[import-not-found]
except ImportError:
    _cbor2 = None


def _encode_cbor_uint(major: int, val: int) -> bytes:
    prefix = major << 5
    if val < 24:
        return bytes([prefix | val])
    if val < 0x100:
        return bytes([prefix | 24, val])
    if val < 0x10000:
        return struct.pack(">BH", prefix | 25, val)
    if val < 0x100000000:
        return struct.pack(">BI", prefix | 26, val)
    if val < 0x10000000000000000:
        return struct.pack(">BQ", prefix | 27, val)
    raise OverflowError(f"CBOR integer out of 64-bit range: {val}")


def _pure_cbor_encode(obj: Any, out: bytearray) -> None:
    if obj is None:
        out.append(0xF6)
    elif isinstance(obj, bool):
        out.append(0xF5 if obj else 0xF4)
    elif isinstance(obj, (int, np.integer)):
        iv = int(obj)
        if iv >= 0:
            out.extend(_encode_cbor_uint(0, iv))
        else:
            out.extend(_encode_cbor_uint(1, -1 - iv))
    elif isinstance(obj, (float, np.floating)):
        out.append(0xFB)
        out.extend(struct.pack(">d", float(obj)))
    elif isinstance(obj, (bytes, bytearray)):
        b = bytes(obj)
        out.extend(_encode_cbor_uint(2, len(b)))
        out.extend(b)
    elif isinstance(obj, str):
        b = obj.encode()
        out.extend(_encode_cbor_uint(3, len(b)))
        out.extend(b)
    elif isinstance(obj, (list, tuple)):
        out.extend(_encode_cbor_uint(4, len(obj)))
        for item in obj:
            _pure_cbor_encode(item, out)
    elif isinstance(obj, dict):
        out.extend(_encode_cbor_uint(5, len(obj)))
        for k, v in obj.items():
            _pure_cbor_encode(k, out)
            _pure_cbor_encode(v, out)
    else:
        raise TypeError(f"Unsupported type for CBOR encoding: {type(obj).__name__}")


def _pure_cbor_decode(buf: memoryview, pos: int) -> tuple[Any, int]:
    if pos >= len(buf):
        raise ValueError("Truncated CBOR payload.")
    initial = buf[pos]
    pos += 1
    major = initial >> 5
    ai = initial & 0x1F

    def _read_arg(ai_val: int, p: int) -> tuple[int, int]:
        if ai_val < 24:
            return ai_val, p
        if ai_val == 24:
            if p + 1 > len(buf):
                raise ValueError("Truncated CBOR 1-byte argument.")
            return buf[p], p + 1
        if ai_val == 25:
            if p + 2 > len(buf):
                raise ValueError("Truncated CBOR 2-byte argument.")
            return struct.unpack_from(">H", buf, p)[0], p + 2
        if ai_val == 26:
            if p + 4 > len(buf):
                raise ValueError("Truncated CBOR 4-byte argument.")
            return struct.unpack_from(">I", buf, p)[0], p + 4
        if ai_val == 27:
            if p + 8 > len(buf):
                raise ValueError("Truncated CBOR 8-byte argument.")
            return struct.unpack_from(">Q", buf, p)[0], p + 8
        raise ValueError(f"Unsupported CBOR additional info: {ai_val}")

    if major == 0:
        return _read_arg(ai, pos)
    if major == 1:
        val, pos = _read_arg(ai, pos)
        return -1 - val, pos
    if major == 2:
        n, pos = _read_arg(ai, pos)
        if pos + n > len(buf):
            raise ValueError("Truncated CBOR byte string.")
        return bytes(buf[pos : pos + n]), pos + n
    if major == 3:
        n, pos = _read_arg(ai, pos)
        if pos + n > len(buf):
            raise ValueError("Truncated CBOR text string.")
        return bytes(buf[pos : pos + n]).decode("utf-8"), pos + n
    if major == 4:
        n, pos = _read_arg(ai, pos)
        items: list[Any] = []
        for _ in range(n):
            item, pos = _pure_cbor_decode(buf, pos)
            items.append(item)
        return items, pos
    if major == 5:
        n, pos = _read_arg(ai, pos)
        mapping: dict[Any, Any] = {}
        for _ in range(n):
            k, pos = _pure_cbor_decode(buf, pos)
            v, pos = _pure_cbor_decode(buf, pos)
            mapping[k] = v
        return mapping, pos
    if major == 7:
        if ai == 20:
            return False, pos
        if ai == 21:
            return True, pos
        if ai == 22:
            return None, pos
        if ai == 25:
            if pos + 2 > len(buf):
                raise ValueError("Truncated CBOR float16.")
            return struct.unpack_from(">e", buf, pos)[0], pos + 2
        if ai == 26:
            if pos + 4 > len(buf):
                raise ValueError("Truncated CBOR float32.")
            return struct.unpack_from(">f", buf, pos)[0], pos + 4
        if ai == 27:
            if pos + 8 > len(buf):
                raise ValueError("Truncated CBOR float64.")
            return struct.unpack_from(">d", buf, pos)[0], pos + 8
    raise ValueError(f"Unsupported CBOR major={major} ai={ai}.")


def cbor_dumps(obj: Any) -> bytes:
    """Serializes a Python mapping/list structure to RFC 8949 CBOR bytes."""
    if _cbor2 is not None:
        return bytes(_cbor2.dumps(obj))
    out = bytearray()
    _pure_cbor_encode(obj, out)
    return bytes(out)


def cbor_loads(data: bytes) -> Any:
    """Deserializes RFC 8949 CBOR bytes to Python objects."""
    if _cbor2 is not None:
        return _cbor2.loads(data)
    view = memoryview(data)
    obj, pos = _pure_cbor_decode(view, 0)
    if pos != len(view):
        raise ValueError("Trailing bytes in CBOR payload.")
    return obj


def save_weights_cbor(path: str | Path, payload: dict[str, Any]) -> Path:
    """Writes a weight dictionary to disk in CBOR format."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(cbor_dumps(payload))
    return target


MAX_WEIGHTS_BYTES = 20 * 1024 * 1024


def load_weights_file(path: str | Path) -> dict[str, Any]:
    """Loads a weight dictionary from a `.cbor` or `.json` file with regular-file and 20 MB bounds."""
    target = Path(path)
    suffix = target.suffix.lower()
    if suffix not in {".cbor", ".json"}:
        raise ValueError(f"Unsupported weights file extension '{target.suffix}'; expected '.cbor' or '.json'.")
    open_flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(target, open_flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Security Alert: Weights path '{target}' is not a regular file.")
        if st.st_size > MAX_WEIGHTS_BYTES:
            raise ValueError(
                f"Security Alert: Weights file '{target}' ({st.st_size} B) exceeds {MAX_WEIGHTS_BYTES} B ceiling."
            )
    except Exception:
        os.close(fd)
        raise
    with os.fdopen(fd, "rb") as fh:
        raw = fh.read(MAX_WEIGHTS_BYTES + 1)
    if len(raw) > MAX_WEIGHTS_BYTES:
        raise ValueError(f"Security Alert: Weights file '{target}' exceeds {MAX_WEIGHTS_BYTES} B ceiling.")
    if suffix == ".json":
        data = json.loads(raw.decode("utf-8"))
    else:
        data = cbor_loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"Weight payload in {target} must decode to a mapping.")
    return data


def _is_proposed_pvc(proposed_class: str) -> bool:
    """Returns True when Stage 1 proposed a ventricular ectopic beat (`BeatClass.PVC.value` or `'PVC'`)."""
    return proposed_class in (BeatClass.PVC.value, "PVC")


def _safe_float(val: float, default: float = 0.0) -> float:
    try:
        f = float(val)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def _require_finite_scalar(val: Any, name: str) -> float:
    """Strict scalar validation for model configs: rejects None, bool, non-numeric, NaN, Inf."""
    if val is None or isinstance(val, bool):
        raise ValueError(f"{name} must be a finite numeric scalar, got {type(val).__name__}.")
    f = float(val)
    if not math.isfinite(f):
        raise ValueError(f"{name} must be finite, got {val!r}.")
    return f


def _get_optional_field(data: dict[str, Any], key: str, default: Any) -> Any:
    """Returns `default` only when `key` is absent; preserves explicit `None` so validation rejects it."""
    if key not in data:
        return default
    return data[key]


def _sigmoid(x: float) -> float:
    x_clip = max(-35.0, min(35.0, x))
    return 1.0 / (1.0 + math.exp(-x_clip))


def beat_context_to_vector(ctx: BeatContext) -> np.ndarray:
    """Converts a `BeatContext` into a bounded, finite 24-D float64 feature vector."""
    width_ratio = float(np.clip(_safe_float(ctx.qrs_width_ratio, 1.0), 0.3, 4.0))
    qrs_dur_100ms = float(np.clip(_safe_float(ctx.qrs_dur_ms, 90.0) / 100.0, 0.3, 3.0))
    best_corr = float(np.clip(_safe_float(ctx.best_corr, 0.0), -1.0, 1.0))
    corr_dissim = 1.0 - best_corr
    signed_area = float(np.clip(_safe_float(ctx.signed_area_ratio, 1.0), -5.0, 5.0))
    pol_flip = 1.0 if ctx.polarity_flipped else 0.0
    p2p = max(0.05, min(20.0, _safe_float(ctx.p2p_ratio, 1.0)))
    log_p2p = math.log(p2p)
    pre_r = float(np.clip(_safe_float(ctx.pre_ratio, 1.0), 0.2, 3.0))
    post_r = float(np.clip(_safe_float(ctx.post_ratio, 1.0), 0.2, 3.0))
    comp_r = float(np.clip(_safe_float(ctx.comp_ratio, 1.0), 0.2, 3.0))
    irreg = 1.0 if ctx.is_irregular_rhythm else 0.0
    hf_emg = float(np.clip(_safe_float(ctx.hf_emg_ratio, 0.0), 0.0, 2.0))
    b_step = float(np.clip(_safe_float(ctx.baseline_step_ratio, 0.0), 0.0, 2.0))
    non_flat = float(np.clip(_safe_float(ctx.local_non_flat_ratio, 1.0), 0.0, 1.0))
    crit_w = 1.0 if ctx.crit_width else 0.0
    crit_i = 1.0 if ctx.crit_inv else 0.0

    raw_bins = ctx.unit_slice_8bin if ctx.unit_slice_8bin else ()
    bins = [0.0] * 8
    for i in range(min(8, len(raw_bins))):
        bins[i] = float(np.clip(_safe_float(raw_bins[i], 0.0), -1.0, 1.0))

    return np.array(
        [
            width_ratio,
            qrs_dur_100ms,
            best_corr,
            corr_dissim,
            signed_area,
            pol_flip,
            log_p2p,
            pre_r,
            post_r,
            comp_r,
            irreg,
            hf_emg,
            b_step,
            non_flat,
            crit_w,
            crit_i,
            *bins,
        ],
        dtype=np.float64,
    )


class _OnlineNormalStats:
    """Welford online tracker for patient normal-beat QRS duration and correlation."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.count: int = 0
        self.qrs_mean: float = 90.0
        self.qrs_m2: float = 0.0
        self.corr_mean: float = 0.92
        self.corr_m2: float = 0.0

    def update(self, ctx: BeatContext) -> None:
        qrs = _safe_float(ctx.qrs_dur_ms, float("nan"))
        corr = _safe_float(ctx.best_corr, float("nan"))
        if not (math.isfinite(qrs) and qrs > 0.0 and math.isfinite(corr)):
            return
        qrs = float(np.clip(qrs, 40.0, 250.0))
        corr = float(np.clip(corr, -1.0, 1.0))
        self.count += 1
        eff_n = float(min(self.count, 200))
        if self.count == 1:
            self.qrs_mean = qrs
            self.qrs_m2 = 0.0
            self.corr_mean = corr
            self.corr_m2 = 0.0
            return
        dq = qrs - self.qrs_mean
        self.qrs_mean += dq / eff_n
        self.qrs_m2 = (
            self.qrs_m2 * ((eff_n - 1.0) / eff_n) + dq * (qrs - self.qrs_mean)
            if self.count > 200
            else self.qrs_m2 + dq * (qrs - self.qrs_mean)
        )
        dc = corr - self.corr_mean
        self.corr_mean += dc / eff_n
        self.corr_m2 = (
            self.corr_m2 * ((eff_n - 1.0) / eff_n) + dc * (corr - self.corr_mean)
            if self.count > 200
            else self.corr_m2 + dc * (corr - self.corr_mean)
        )

    @property
    def qrs_std(self) -> float:
        if self.count < 4:
            return 12.0
        denom = float(min(self.count, 200) - 1)
        return max(8.0, math.sqrt(max(self.qrs_m2 / max(denom, 1.0), 0.0)))

    def qrs_zscore(self, qrs_ms: float) -> float:
        return (qrs_ms - self.qrs_mean) / self.qrs_std


def _load_optional_weights(env_var: str, bundled_filename: str | None = None) -> tuple[dict[str, Any] | None, bool]:
    """Loads weights from `env_var` if set, else optionally from bundled `WEIGHTS_DIR / bundled_filename`."""
    raw_path = os.environ.get(env_var, "").strip()
    if raw_path:
        try:
            path = Path(raw_path)
            if not path.is_file():
                logger.warning("PVC weight file configured in %s not found: %s", env_var, raw_path)
                return None, True
            return load_weights_file(path), True
        except Exception as exc:
            logger.warning("Failed to load PVC weights from %s (%s): %s", env_var, raw_path, exc)
            return None, True

    if bundled_filename:
        bundled = WEIGHTS_DIR / bundled_filename
        if bundled.is_file():
            try:
                return load_weights_file(bundled), False
            except Exception as exc:
                logger.warning("Failed to load bundled PVC weights %s: %s", bundled, exc)
    return None, False


def _clean_sqi_and_morph(ctx: BeatContext, corr_max: float) -> tuple[bool, bool]:
    """Strict NaN-safe SQI and morphology guard used before Stage 2 PROMOTE_PVC."""
    hf_emg = _safe_float(ctx.hf_emg_ratio, 1.0)
    b_step = _safe_float(ctx.baseline_step_ratio, 1.0)
    non_flat = _safe_float(ctx.local_non_flat_ratio, 0.0)
    qrs_w = _safe_float(ctx.qrs_width_ratio, 0.0)
    b_corr = _safe_float(ctx.best_corr, 1.0)
    clean_sqi = hf_emg < 0.35 and b_step < 0.40 and non_flat >= 0.75
    morph_support = (qrs_w >= 1.25 or ctx.polarity_flipped) and b_corr < corr_max
    return clean_sqi, morph_support
