"""Extensible Research Algorithm & Biomarker Plugin Registry for Repolaris.

Provides a thread-safe, fault-isolated hook architecture allowing clinical researchers
to register custom QRS detectors, T-end delineators, post-pipeline beat/study
biomarkers, and mutually exclusive Stage 2 PVC-support plugins without modifying
core Repolaris source files.
"""

from __future__ import annotations

import contextlib
import inspect
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal, Protocol

import numpy as np

logger = logging.getLogger(__name__)

QRSDetectorHook = Callable[[np.ndarray, float], np.ndarray]
TEndDelineatorHook = Callable[[np.ndarray, int, float], int]
BiomarkerHook = Callable[[np.ndarray, float, list[dict[str, Any]], dict[str, Any]], dict[str, Any]]

PVCSupportAction = Literal["KEEP", "VETO_PVC", "PROMOTE_PVC"]


@dataclass(frozen=True)
class BeatContext:
    """Read-only feature snapshot passed to Stage 2 PVC-support plugins."""

    # Morphology
    qrs_width_ratio: float
    qrs_dur_ms: float
    best_corr: float
    signed_area_ratio: float
    polarity_flipped: bool
    p2p_ratio: float
    unit_slice_8bin: tuple[float, ...]
    # Rhythm
    pre_ratio: float
    post_ratio: float
    comp_ratio: float
    is_irregular_rhythm: bool
    # Local 2s SQI
    hf_emg_ratio: float
    baseline_step_ratio: float
    local_non_flat_ratio: float
    # Stage 1 Hamilton OSEA proposal
    proposed_class: str
    crit_width: bool
    crit_inv: bool
    in_core: bool
    beat_index: int = -1


@dataclass(frozen=True)
class PVCSupportDecision:
    """Decision returned by a Stage 2 PVC-support plugin."""

    action: PVCSupportAction = "KEEP"
    confidence: float = 0.0
    rationale: str = ""


class PVCSupportPlugin(Protocol):
    """Uniform per-classifier interface for Stage 2 PVC-support plugins."""

    def on_reset(self) -> None:
        ...

    def on_normal_beat(self, ctx: BeatContext) -> None:
        ...

    def evaluate(self, ctx: BeatContext) -> PVCSupportDecision:
        ...


PVCSupportFactory = Callable[[], PVCSupportPlugin]


class _StatelessPVCSupportAdapter:
    """Adapts a 1-arg stateless callable `(BeatContext) -> PVCSupportDecision`."""

    def __init__(self, fn: Callable[[BeatContext], PVCSupportDecision]) -> None:
        self._fn = fn

    def on_reset(self) -> None:
        return None

    def on_normal_beat(self, ctx: BeatContext) -> None:
        return None

    def evaluate(self, ctx: BeatContext) -> PVCSupportDecision:
        return self._fn(ctx)


def _normalize_pvc_support_factory(hook: Any) -> PVCSupportFactory:
    """Normalizes a class, 0-arg factory, or 1-arg stateless callable into a 0-arg factory."""
    if isinstance(hook, type):
        return hook
    if not callable(hook):
        raise TypeError("PVC support plugin must be a class, 0-arg factory, or 1-arg callable.")

    with contextlib.suppress(ValueError, TypeError):
        sig = inspect.signature(hook)
        required_pos = [
            p
            for p in sig.parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
            and p.default is inspect.Parameter.empty
        ]
        if len(required_pos) == 0:
            return hook  # 0-arg factory

    def _factory() -> PVCSupportPlugin:
        return _StatelessPVCSupportAdapter(hook)

    return _factory


class PluginRegistry:
    """Thread-safe registry for custom QRS detectors, T-end delineators, biomarkers, and PVC support."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._qrs_detectors: dict[str, QRSDetectorHook] = {}
        self._t_end_delineators: dict[str, TEndDelineatorHook] = {}
        self._biomarkers: dict[str, BiomarkerHook] = {}
        self._pvc_support: dict[str, PVCSupportFactory] = {}
        self._builtin_pvc_support: dict[str, PVCSupportFactory] = {}
        self._builtins_loaded: bool = False

    def register_qrs_detector(self, name: str, fn: QRSDetectorHook) -> QRSDetectorHook:
        """Registers a custom QRS detector function `(signal, fs) -> r_peaks_array`."""
        key = name.strip().lower()
        if not key:
            raise ValueError("Plugin name cannot be empty.")
        with self._lock:
            self._qrs_detectors[key] = fn
        return fn

    def register_t_end_delineator(self, name: str, fn: TEndDelineatorHook) -> TEndDelineatorHook:
        """Registers a custom T-end delineator function `(signal, r_peak, fs) -> t_end_sample`."""
        key = name.strip().lower()
        if not key:
            raise ValueError("Plugin name cannot be empty.")
        with self._lock:
            self._t_end_delineators[key] = fn
        return fn

    def register_biomarker(self, name: str, fn: BiomarkerHook) -> BiomarkerHook:
        """Registers a custom study/beat biomarker hook `(signal, fs, beats, summary) -> dict`."""
        key = name.strip().lower()
        if not key:
            raise ValueError("Plugin name cannot be empty.")
        with self._lock:
            self._biomarkers[key] = fn
        return fn

    def register_pvc_support(self, name: str, hook: Any, *, builtin: bool = False) -> Any:
        """Registers a Stage 2 PVC-support plugin (class, 0-arg factory, or 1-arg callable)."""
        key = name.strip().lower()
        if not key:
            raise ValueError("Plugin name cannot be empty.")
        if key in {"none", "hamilton"} or "," in key:
            raise ValueError(f"Reserved or invalid PVC support plugin name: {name!r}.")
        factory = _normalize_pvc_support_factory(hook)
        with self._lock:
            if builtin:
                self._builtin_pvc_support[key] = factory
                self._pvc_support.setdefault(key, factory)
            else:
                self._pvc_support[key] = factory
        return hook

    def unregister_biomarker(self, name: str) -> bool:
        """Removes a registered biomarker hook by name."""
        key = name.strip().lower()
        with self._lock:
            return self._biomarkers.pop(key, None) is not None

    def unregister_pvc_support(self, name: str) -> bool:
        """Removes a custom registered PVC-support plugin by name (preserves built-ins)."""
        key = name.strip().lower()
        with self._lock:
            if key in self._builtin_pvc_support:
                return False
            return self._pvc_support.pop(key, None) is not None

    def clear_all(self) -> None:
        """Clears all custom registered plugins while preserving built-in delineators and PVC plugins."""
        with self._lock:
            self._qrs_detectors.clear()
            self._t_end_delineators.clear()
            self._biomarkers.clear()
            self._pvc_support.clear()
            self._t_end_delineators["phasor"] = _phasor_t_end_plugin
            self._pvc_support.update(self._builtin_pvc_support)

    def get_qrs_detector(self, name: str) -> QRSDetectorHook | None:
        with self._lock:
            return self._qrs_detectors.get(name.strip().lower())

    def get_t_end_delineator(self, name: str) -> TEndDelineatorHook | None:
        with self._lock:
            return self._t_end_delineators.get(name.strip().lower())

    def _ensure_builtin_pvc_plugins(self) -> None:
        if self._builtins_loaded:
            return
        # Import outside self._lock to prevent AB-BA deadlock with Python's module import lock
        from repolaris.plugins.registry import register_builtin_pvc_plugins

        with self._lock:
            if self._builtins_loaded:
                return
            register_builtin_pvc_plugins(self)
            self._builtins_loaded = True

    def get_pvc_support(self, name: str) -> PVCSupportFactory | None:
        self._ensure_builtin_pvc_plugins()
        with self._lock:
            return self._pvc_support.get(name.strip().lower())

    def list_plugins(self) -> dict[str, list[str]]:
        """Returns a dictionary listing all registered plugin names by category."""
        self._ensure_builtin_pvc_plugins()
        with self._lock:
            return {
                "qrs_detectors": sorted(self._qrs_detectors.keys()),
                "t_end_delineators": sorted(self._t_end_delineators.keys()),
                "biomarkers": sorted(self._biomarkers.keys()),
                "pvc_support": sorted(self._pvc_support.keys()),
            }

    def execute_biomarkers(
        self,
        signal: np.ndarray,
        fs: float,
        beats: list[dict[str, Any]],
        summary: dict[str, Any],
    ) -> dict[str, dict[str, Any]]:
        """Executes all registered biomarker plugins with strict fault isolation."""
        with self._lock:
            items = list(self._biomarkers.items())

        results: dict[str, dict[str, Any]] = {}
        for name, hook in items:
            try:
                out = hook(signal, float(fs), beats, summary)
                if isinstance(out, dict):
                    results[name] = {"status": "OK", **out}
                else:
                    results[name] = {"status": "OK", "value": out}
            except Exception as exc:
                logger.warning("Custom biomarker plugin %r raised an exception: %s", name, exc)
                results[name] = {
                    "status": "PLUGIN_ERROR",
                    "error": str(exc),
                }
        return results


GLOBAL_PLUGIN_REGISTRY = PluginRegistry()


def register_qrs_detector(name: str) -> Callable[[QRSDetectorHook], QRSDetectorHook]:
    """Decorator to register a custom QRS detector in the global plugin registry."""
    def _decorator(fn: QRSDetectorHook) -> QRSDetectorHook:
        return GLOBAL_PLUGIN_REGISTRY.register_qrs_detector(name, fn)
    return _decorator


def register_t_end_delineator(name: str) -> Callable[[TEndDelineatorHook], TEndDelineatorHook]:
    """Decorator to register a custom T-end delineator in the global plugin registry."""
    def _decorator(fn: TEndDelineatorHook) -> TEndDelineatorHook:
        return GLOBAL_PLUGIN_REGISTRY.register_t_end_delineator(name, fn)
    return _decorator


def register_biomarker(name: str) -> Callable[[BiomarkerHook], BiomarkerHook]:
    """Decorator to register a custom post-pipeline biomarker in the global plugin registry."""
    def _decorator(fn: BiomarkerHook) -> BiomarkerHook:
        return GLOBAL_PLUGIN_REGISTRY.register_biomarker(name, fn)
    return _decorator


def register_pvc_support(name: str) -> Callable[[Any], Any]:
    """Decorator to register a Stage 2 PVC-support plugin in the global plugin registry."""
    def _decorator(hook: Any) -> Any:
        return GLOBAL_PLUGIN_REGISTRY.register_pvc_support(name, hook)
    return _decorator


def get_registered_plugins() -> dict[str, list[str]]:
    """Lists all registered plugins across QRS detectors, T-end delineators, biomarkers, and PVC support."""
    return GLOBAL_PLUGIN_REGISTRY.list_plugins()


def clear_registered_plugins() -> None:
    """Clears all registered plugins from the global registry."""
    GLOBAL_PLUGIN_REGISTRY.clear_all()


def _phasor_t_end_plugin(signal: np.ndarray, r_peak: int, fs: float) -> int:
    """Built-in Martínez et al. (2010) Phasor Transform T-end delineator plugin."""
    from repolaris.detection.t_end import detect_t_end

    _, t_end_idx = detect_t_end(signal, r_peak, fs, method="phasor")
    return int(t_end_idx)


GLOBAL_PLUGIN_REGISTRY.register_t_end_delineator("phasor", _phasor_t_end_plugin)
