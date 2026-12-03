"""Pure-NumPy Gradient Boosted Decision Tree (GBDT) Stage 2 PVC-support plugin."""

from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from repolaris.plugins import BeatContext, PVCSupportDecision
from repolaris.plugins.base import (
    _UNSET,
    FEATURE_NAMES,
    N_FEATURES,
    _clean_sqi_and_morph,
    _get_optional_field,
    _is_proposed_pvc,
    _load_optional_weights,
    _OnlineNormalStats,
    _require_finite_scalar,
    _safe_float,
    _sigmoid,
    beat_context_to_vector,
    cbor_dumps,
    load_weights_file,
    save_weights_cbor,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class FlatDecisionTree:
    """Compact array-indexed binary decision tree for fast zero-dependency inference.

    Internal nodes have ``0 <= feature[i] < N_FEATURES`` and branch to ``left[i]``
    when ``x[feature[i]] <= threshold[i]``, else ``right[i]`` (with ``0 <= child < n``).
    Leaf nodes have ``feature[i] == -1``, ``left[i] == -1``, ``right[i] == -1``,
    and return ``value[i]``.
    """

    feature: tuple[int, ...]
    threshold: tuple[float, ...]
    left: tuple[int, ...]
    right: tuple[int, ...]
    value: tuple[float, ...]

    def __post_init__(self) -> None:
        n = len(self.feature)
        if n == 0:
            raise ValueError("FlatDecisionTree arrays must be non-empty.")
        if not (len(self.threshold) == len(self.left) == len(self.right) == len(self.value) == n):
            raise ValueError("FlatDecisionTree arrays must have equal length.")

        for i in range(n):
            f = self.feature[i]
            if not math.isfinite(self.threshold[i]) or not math.isfinite(self.value[i]):
                raise ValueError(f"FlatDecisionTree node {i} has non-finite threshold or value.")
            if f == -1:
                if self.left[i] != -1 or self.right[i] != -1:
                    raise ValueError(f"Leaf node {i} must have left == right == -1.")
            elif 0 <= f < N_FEATURES:
                if not (0 <= self.left[i] < n and 0 <= self.right[i] < n):
                    raise ValueError(
                        f"Internal node {i} has out-of-bounds child index (left={self.left[i]}, right={self.right[i]}, n={n})."
                    )
            else:
                raise ValueError(f"Node {i} has invalid feature index {f} (expected -1 or 0..{N_FEATURES - 1}).")

        # Verify acyclicity from root node 0 via iterative 3-color DFS
        state = [0] * n  # 0=unvisited, 1=visiting, 2=visited
        stack: list[tuple[int, bool]] = [(0, False)]
        while stack:
            node, expanded = stack.pop()
            if expanded:
                state[node] = 2
                continue
            if state[node] == 1:
                raise ValueError(f"FlatDecisionTree contains a cycle involving node {node}.")
            if state[node] == 2:
                continue
            state[node] = 1
            stack.append((node, True))
            if self.feature[node] >= 0:
                for child in (self.left[node], self.right[node]):
                    if state[child] == 1:
                        raise ValueError(f"FlatDecisionTree contains a cycle at edge {node} -> {child}.")
                    if state[child] == 0:
                        stack.append((child, False))

    def predict(self, x: np.ndarray) -> float:
        idx = 0
        feat = self.feature
        thresh = self.threshold
        left = self.left
        right = self.right
        max_steps = len(feat)
        for _ in range(max_steps):
            f_idx = feat[idx]
            if f_idx < 0:
                return self.value[idx]
            idx = left[idx] if float(x[f_idx]) <= thresh[idx] else right[idx]
        raise RuntimeError("FlatDecisionTree traversal exceeded node count.")

    def to_dict(self) -> dict[str, Any]:
        return {
            "feature": list(self.feature),
            "threshold": list(self.threshold),
            "left": list(self.left),
            "right": list(self.right),
            "value": list(self.value),
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> FlatDecisionTree:
        if not isinstance(d, dict):
            raise ValueError("FlatDecisionTree specification must be a dict.")
        try:
            return cls(
                feature=tuple(int(v) for v in d["feature"]),
                threshold=tuple(float(v) for v in d["threshold"]),
                left=tuple(int(v) for v in d["left"]),
                right=tuple(int(v) for v in d["right"]),
                value=tuple(float(v) for v in d["value"]),
            )
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"Invalid FlatDecisionTree dict: {exc}") from exc


def _build_default_gbdt_trees() -> tuple[FlatDecisionTree, ...]:
    """Electrophysiology-calibrated 8-tree ensemble targeting H3 V-+P & V-Se."""
    # Feature index shortcuts matching FEATURE_NAMES:
    # 0=qrs_width_ratio, 1=qrs_dur_100ms, 2=best_corr, 4=signed_area_ratio,
    # 5=polarity_flipped, 7=pre_ratio, 8=post_ratio, 9=comp_ratio,
    # 10=is_irregular_rhythm, 11=hf_emg_ratio, 12=baseline_step_ratio
    return (
        FlatDecisionTree(
            feature=(0, -1, 2, -1, -1),
            threshold=(1.22, 0.0, 0.72, 0.0, 0.0),
            left=(1, -1, 3, -1, -1),
            right=(2, -1, 4, -1, -1),
            value=(0.0, -0.55, 0.0, 1.35, 0.15),
        ),
        FlatDecisionTree(
            feature=(7, 9, -1, -1, -1),
            threshold=(0.84, 0.90, 0.0, 0.0, 0.0),
            left=(1, 2, -1, -1, -1),
            right=(4, 3, -1, -1, -1),
            value=(0.0, 0.0, 0.45, 1.25, -0.45),
        ),
        FlatDecisionTree(
            feature=(5, -1, 2, -1, -1),
            threshold=(0.5, 0.0, 0.65, 0.0, 0.0),
            left=(1, -1, 3, -1, -1),
            right=(2, -1, 4, -1, -1),
            value=(0.0, -0.15, 0.0, 1.20, 0.25),
        ),
        FlatDecisionTree(
            feature=(10, -1, 5, 0, -1, -1, -1),
            threshold=(0.5, 0.0, 0.5, 1.45, 0.0, 0.0, 0.0),
            left=(1, -1, 3, 4, -1, -1, -1),
            right=(2, -1, 6, 5, -1, -1, -1),
            value=(0.0, 0.10, 0.0, 0.0, -1.30, 0.20, 0.40),
        ),
        FlatDecisionTree(
            feature=(11, 12, -1, -1, -1),
            threshold=(0.28, 0.30, 0.0, 0.0, 0.0),
            left=(1, 2, -1, -1, -1),
            right=(4, 3, -1, -1, -1),
            value=(0.0, 0.0, 0.20, -1.15, -1.40),
        ),
        FlatDecisionTree(
            feature=(1, -1, 0, -1, -1),
            threshold=(1.15, 0.0, 1.18, 0.0, 0.0),
            left=(1, -1, 3, -1, -1),
            right=(2, -1, 4, -1, -1),
            value=(0.0, -0.25, 0.0, -1.10, 0.65),
        ),
        FlatDecisionTree(
            feature=(4, 8, -1, -1, -1),
            threshold=(0.0, 1.10, 0.0, 0.0, 0.0),
            left=(1, 2, -1, -1, -1),
            right=(4, 3, -1, -1, -1),
            value=(0.0, 0.0, 0.35, 0.85, -0.10),
        ),
        FlatDecisionTree(
            feature=(2, 1, -1, -1, -1),
            threshold=(0.45, 1.20, 0.0, 0.0, 0.0),
            left=(1, 2, -1, -1, -1),
            right=(4, 3, -1, -1, -1),
            value=(0.0, 0.0, 0.25, 1.15, -0.20),
        ),
    )


_DEFAULT_GBDT_TREES: tuple[FlatDecisionTree, ...] = _build_default_gbdt_trees()


class GBDTPVCSupport:
    """Pure-NumPy Gradient Boosted Decision Tree Stage 2 PVC-support plugin."""

    def __init__(
        self,
        trees: list[FlatDecisionTree] | tuple[FlatDecisionTree, ...] | None = None,
        base_score: float | None = None,
        learning_rate: Any = _UNSET,
        veto_threshold: Any = _UNSET,
        promote_threshold: Any = _UNSET,
        drift_z_veto: Any = _UNSET,
        *,
        use_env: bool = True,
    ) -> None:
        all_defaults = (
            trees is None
            and base_score is None
            and learning_rate is _UNSET
            and veto_threshold is _UNSET
            and promote_threshold is _UNSET
            and drift_z_veto is _UNSET
        )
        eff_lr = 0.65 if learning_rate is _UNSET else learning_rate
        eff_veto = 0.52 if veto_threshold is _UNSET else veto_threshold
        eff_promote = 0.86 if promote_threshold is _UNSET else promote_threshold
        eff_drift = 1.30 if drift_z_veto is _UNSET else drift_z_veto

        env_loaded = False
        if use_env and all_defaults:
            env_cfg, _env_set = _load_optional_weights("REPOLARIS_PVC_GBDT_WEIGHTS", "gbdt_weights.cbor")
            if env_cfg is not None:
                try:
                    raw_trees = env_cfg.get("trees")
                    if not isinstance(raw_trees, list) or not raw_trees:
                        raise ValueError("GBDT env weights must contain a non-empty 'trees' list.")
                    parsed_trees = tuple(FlatDecisionTree.from_dict(t) for t in raw_trees)
                    self._init_validated(
                        trees=parsed_trees,
                        base_score=_get_optional_field(env_cfg, "base_score", -0.35),
                        learning_rate=_get_optional_field(env_cfg, "learning_rate", 0.65),
                        veto_threshold=_get_optional_field(env_cfg, "veto_threshold", 0.52),
                        promote_threshold=_get_optional_field(env_cfg, "promote_threshold", 0.86),
                        drift_z_veto=_get_optional_field(env_cfg, "drift_z_veto", 1.30),
                    )
                    env_loaded = True
                except Exception as exc:
                    logger.warning("Invalid GBDT env weights; falling back to defaults: %s", exc)

        if not env_loaded:
            self._init_validated(
                trees=_DEFAULT_GBDT_TREES if trees is None else tuple(trees),
                base_score=-0.35 if base_score is None else base_score,
                learning_rate=eff_lr,
                veto_threshold=eff_veto,
                promote_threshold=eff_promote,
                drift_z_veto=eff_drift,
            )
        self._normal_stats = _OnlineNormalStats()

    def _init_validated(
        self,
        *,
        trees: tuple[FlatDecisionTree, ...],
        base_score: Any,
        learning_rate: Any,
        veto_threshold: Any,
        promote_threshold: Any,
        drift_z_veto: Any,
    ) -> None:
        if not trees:
            raise ValueError("GBDTPVCSupport requires at least one FlatDecisionTree.")
        self.trees = trees
        self.base_score = _require_finite_scalar(base_score, "base_score")
        self.learning_rate = _require_finite_scalar(learning_rate, "learning_rate")
        self.veto_threshold = _require_finite_scalar(veto_threshold, "veto_threshold")
        self.promote_threshold = _require_finite_scalar(promote_threshold, "promote_threshold")
        self.drift_z_veto = _require_finite_scalar(drift_z_veto, "drift_z_veto")

    def on_reset(self) -> None:
        self._normal_stats.reset()

    def on_normal_beat(self, ctx: BeatContext) -> None:
        self._normal_stats.update(ctx)

    def predict_proba(self, ctx: BeatContext) -> float:
        x = beat_context_to_vector(ctx)
        score = self.base_score
        lr = self.learning_rate
        for tree in self.trees:
            score += lr * tree.predict(x)

        if self._normal_stats.count >= 8:
            z_qrs = self._normal_stats.qrs_zscore(_safe_float(ctx.qrs_dur_ms, self._normal_stats.qrs_mean))
            if z_qrs < self.drift_z_veto and not ctx.polarity_flipped:
                score -= 0.80 * max(0.0, self.drift_z_veto - z_qrs)
        return _sigmoid(score)

    def evaluate(self, ctx: BeatContext) -> PVCSupportDecision:
        prob = self.predict_proba(ctx)

        if _is_proposed_pvc(ctx.proposed_class):
            if prob < self.veto_threshold:
                return PVCSupportDecision(
                    action="VETO_PVC",
                    confidence=round(1.0 - prob, 4),
                    rationale=f"GBDT Stage 2: Vetoed low-probability PVC (p={prob:.3f} < {self.veto_threshold:.2f})",
                )
            return PVCSupportDecision(
                action="KEEP",
                confidence=round(prob, 4),
                rationale=f"GBDT Stage 2: Confirmed PVC (p={prob:.3f})",
            )

        clean_sqi, morph_support = _clean_sqi_and_morph(ctx, corr_max=0.72)
        if prob >= self.promote_threshold and clean_sqi and morph_support:
            return PVCSupportDecision(
                action="PROMOTE_PVC",
                confidence=round(prob, 4),
                rationale=f"GBDT Stage 2: Promoted high-confidence PVC (p={prob:.3f} >= {self.promote_threshold:.2f})",
            )
        return PVCSupportDecision(action="KEEP", confidence=round(1.0 - prob, 4), rationale="")

    def to_dict(self) -> dict[str, Any]:
        return {
            "plugin": "gbdt",
            "version": 1,
            "feature_names": list(FEATURE_NAMES),
            "base_score": float(self.base_score),
            "learning_rate": float(self.learning_rate),
            "veto_threshold": float(self.veto_threshold),
            "promote_threshold": float(self.promote_threshold),
            "drift_z_veto": float(self.drift_z_veto),
            "trees": [t.to_dict() for t in self.trees],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GBDTPVCSupport:
        if not isinstance(data, dict):
            raise ValueError("GBDT model payload must be a JSON object.")
        raw_trees = data.get("trees")
        if not isinstance(raw_trees, list) or not raw_trees:
            raise ValueError("GBDT dict must contain a non-empty 'trees' list.")
        try:
            trees = tuple(FlatDecisionTree.from_dict(t) for t in raw_trees)
            return cls(
                trees=trees,
                base_score=_get_optional_field(data, "base_score", -0.35),
                learning_rate=_get_optional_field(data, "learning_rate", 0.65),
                veto_threshold=_get_optional_field(data, "veto_threshold", 0.52),
                promote_threshold=_get_optional_field(data, "promote_threshold", 0.86),
                drift_z_veto=_get_optional_field(data, "drift_z_veto", 1.30),
                use_env=False,
            )
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"Invalid GBDT model dict: {exc}") from exc

    def to_cbor(self) -> bytes:
        return cbor_dumps(self.to_dict())

    def save_cbor(self, path: str | Path) -> Path:
        return save_weights_cbor(path, self.to_dict())

    @classmethod
    def from_cbor(cls, path: str | Path) -> GBDTPVCSupport:
        return cls.from_dict(load_weights_file(path))

    @classmethod
    def from_json(cls, path: str | Path) -> GBDTPVCSupport:
        return cls.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))
