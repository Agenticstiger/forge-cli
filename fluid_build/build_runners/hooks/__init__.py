# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Built-in pre-land hooks. Each hook satisfies ``api.hooks.PreLandHook``
and is wired into the chain by name from ``properties.preLand``
(:func:`fluid_build.build_runners.hooks.start.start_pre_land_hooks`).

Nothing here is imported or built until it is asked for. The registry used to be built when
this package was first imported, the tokenize hook's key included, so importing one hook module
failed whenever that key could not be resolved, and a build that named only ``dlp_scan`` lost
its scan with it.
"""

from __future__ import annotations

import importlib
from functools import lru_cache
from typing import Any, Dict

from fluid_build.api.hooks import PreLandHook

#: Each hook class and the module that holds it, so ``from fluid_build.build_runners.hooks
#: import DlpScanHook`` keeps working without importing every hook for it.
_HOOK_MODULES = {
    "DlpScanHook": "dlp_scan",
    "EmitLineageInputHook": "emit_lineage_input",
    "QualityGateHook": "quality_gate",
    "TokenizePiiHook": "tokenize_pii",
}

#: The package's own modules, imported when someone reads one as an attribute
#: (``hooks.tokenize_pii``), which worked while the package imported them all.
_SUBMODULES = frozenset({*_HOOK_MODULES.values(), "start"})

__all__ = ["REGISTRY", *_HOOK_MODULES]


@lru_cache(maxsize=1)
def _registry() -> Dict[str, PreLandHook]:
    from .dlp_scan import DlpScanHook
    from .emit_lineage_input import EmitLineageInputHook
    from .quality_gate import QualityGateHook
    from .tokenize_pii import TokenizePiiHook

    return {
        "dlp_scan": DlpScanHook(),
        "tokenize_pii": TokenizePiiHook(),
        "quality_gate": QualityGateHook(),
        "emit_lineage_input": EmitLineageInputHook(),
    }


def __getattr__(name: str) -> Any:
    if name == "REGISTRY":
        return _registry()
    if name in _SUBMODULES:
        return importlib.import_module(f".{name}", __name__)
    module = _HOOK_MODULES.get(name)
    if module is not None:
        return getattr(importlib.import_module(f".{module}", __name__), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
