# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The contract and the ``RunContext`` the conformance suite runs a runner against."""

from __future__ import annotations

import importlib
from pathlib import Path
from typing import Any, Dict


def contract_from_fixtures(fixtures: str, workdir: str) -> Dict[str, Any]:
    """The contract the module named ``fixtures`` returns, with its files under ``workdir``.

    The module must define ``minimal_acquisition_contract(workdir)`` and may define
    ``write_minimal_input(workdir)`` to put the files the contract reads in place.
    """
    module = importlib.import_module(fixtures)
    builder = getattr(module, "minimal_acquisition_contract", None)
    if builder is None:
        raise AttributeError(
            f"{fixtures} defines no minimal_acquisition_contract(workdir); "
            "name a fixture module that does, or override conformance_contract()."
        )
    writer = getattr(module, "write_minimal_input", None)
    if writer is not None:
        writer(workdir)
    return builder(workdir)


def build_context(contract: Dict[str, Any], workdir: Path, *, source: str) -> Any:
    """A ``RunContext`` for the first build of ``contract``, with no lineage emitter.

    ``source`` names where the contract came from, for the errors.
    """
    from fluid_build.build_runners._acquisition_common import build_acquisition_run_context
    from fluid_build.build_runners._lineage import NullLineageEmitter

    builds = contract.get("builds")
    if not builds:
        raise AssertionError(f"{source}: the contract has no builds, so no context")
    ctx = build_acquisition_run_context(builds[0], contract, Path(workdir))
    if ctx is None:
        raise AssertionError(f"{source}: the first build has no properties.source, so no context")
    # The suite stays offline: an OPENLINEAGE_URL in the author's environment must not
    # send events from tests that are not about lineage. The lineage test sets its own.
    object.__setattr__(ctx, "lineage", NullLineageEmitter())
    return ctx
