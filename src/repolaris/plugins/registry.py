"""Built-in Stage 2 PVC plugin registration helper."""

from __future__ import annotations

from repolaris.plugins import GLOBAL_PLUGIN_REGISTRY, PluginRegistry
from repolaris.plugins.gbdt import GBDTPVCSupport


def register_builtin_pvc_plugins(registry: PluginRegistry = GLOBAL_PLUGIN_REGISTRY) -> None:
    """Registers the built-in Stage 2 PVC-support plugin (`gbdt`)."""
    registry.register_pvc_support("gbdt", GBDTPVCSupport, builtin=True)
