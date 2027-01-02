# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Public extension contract for forge-cli source-aligned acquisition.

This package is the **stable public API** that third-party runners and
providers target. SemVer applies to ``__api_version__``; a 2-minor-version
deprecation window is required for any breaking change.

Anything outside ``fluid_build.api`` is internal and may change without
notice. Anything inside is governed.

Consumers that need a contract exactly as ``fluid plan`` sees it (a
control plane comparing a contract to a plan, CI tooling, editors) use
:func:`load_contract` and its in-memory siblings from ``.contract``
(added in 1.1; ``overlay_dir=`` on the in-memory forms and
``LoadedContract.origin_of`` in 1.2).

A release ``fluid ship --release-dir`` sealed, on disk or where ``--release-to`` published it
in S3, is checked read-only by :func:`verify_release` from ``.release`` (added in 1.3).
A ``fluid verify --out`` report is judged by :func:`report_verdict` from ``.verify_report``
(added in 1.4), the check ``fluid runs receipt record`` makes.
``ReleaseVerification.bundle_digest`` (added in 1.5) is the digest of the bundle the
release sealed.

What an extension of Forge in a 0.8 contract says is read with :func:`expand_extensions` from
``.extensions``, which :func:`written_contract` and :func:`written_path` go back from; a refusal
is :class:`ExtensionNotRead`, and :func:`forge_extensions` lists what this version reads (all
added in 1.6). They are loaded when first asked for.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .catalog import CatalogRegistrar, RegistrationResult
from .contract import (
    ContractLoadError,
    ContractOrigin,
    LoadedContract,
    load_contract,
    load_contract_from_dict,
    load_contract_from_text,
)
from .cost import BudgetCap, ChargebackTag, CostTracker
from .hooks import HookChain, HookResult, PreLandHook
from .lineage import DatasetFacet, LineageEmitter, RunEvent
from .provider import ApplyResult, PlanAction, Provider
from .quality import AnomalyResult, AnomalySignal, QualityGate, QualityResult, QualityRule
from .release import ReleaseVerification, verify_release
from .runner import RunContext, Runner, RunnerCapability, RunPlan, RunResult, RunState
from .schema import SchemaEvolutionDecision, SchemaFingerprint, SchemaPolicy
from .security import ImageSignatureVerifier, SovereigntyChecker
from .source import (
    AcquisitionMode,
    ConnectionSpec,
    DeliveryGuarantee,
    SinkSpec,
    SourceSpec,
)
from .state import Cursor, RunLock, StateStore, Watermark
from .verify_report import report_verdict

if TYPE_CHECKING:
    from .extensions import (
        ExtensionNotRead,
        ForgeExtension,
        expand_extensions,
        forge_extensions,
        written_contract,
        written_path,
    )

__api_version__ = "1.6"

#: The names of ``.extensions``, which ``fluid --help`` does not load.
_EXTENSIONS = (
    "ExtensionNotRead",
    "ForgeExtension",
    "expand_extensions",
    "forge_extensions",
    "written_contract",
    "written_path",
)


def __getattr__(name: str) -> Any:
    if name in _EXTENSIONS:
        from . import extensions

        return getattr(extensions, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "__api_version__",
    # runner
    "Runner",
    "RunnerCapability",
    "RunResult",
    "RunContext",
    "RunPlan",
    "RunState",
    # provider
    "Provider",
    "PlanAction",
    "ApplyResult",
    # source / sink
    "SourceSpec",
    "SinkSpec",
    "AcquisitionMode",
    "ConnectionSpec",
    "DeliveryGuarantee",
    # state
    "StateStore",
    "Cursor",
    "Watermark",
    "RunLock",
    # lineage
    "LineageEmitter",
    "RunEvent",
    "DatasetFacet",
    # hooks
    "PreLandHook",
    "HookResult",
    "HookChain",
    # quality
    "QualityGate",
    "QualityResult",
    "QualityRule",
    "AnomalySignal",
    "AnomalyResult",
    # cost
    "CostTracker",
    "BudgetCap",
    "ChargebackTag",
    # catalog
    "CatalogRegistrar",
    "RegistrationResult",
    # schema
    "SchemaPolicy",
    "SchemaFingerprint",
    "SchemaEvolutionDecision",
    # security
    "ImageSignatureVerifier",
    "SovereigntyChecker",
    # contract loading (1.1)
    "LoadedContract",
    "ContractLoadError",
    "ContractOrigin",
    "load_contract",
    "load_contract_from_text",
    "load_contract_from_dict",
    # release verification (1.3)
    "ReleaseVerification",
    "verify_release",
    # verify report verdict (1.4)
    "report_verdict",
    # Forge's extensions of a 0.8 contract (added in 1.6)
    "ExtensionNotRead",
    "ForgeExtension",
    "expand_extensions",
    "forge_extensions",
    "written_contract",
    "written_path",
]
