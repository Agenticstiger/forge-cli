# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Section mapper protocol + pass-through namespace for the Bitol ODPS provider.

Mirrors the design of :mod:`fluid_build.providers.odcs.mappers.base` — both
modules share the same accessor protocol via
:mod:`fluid_build.providers._mapper_common`. Per-level pass-through
namespaces:

- contract-level → ``metadata.odps_passthrough.*``
- per-expose    → ``expose.odps_passthrough.*``
- per-expect    → ``expect.odps_passthrough.*``
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, MutableMapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

from fluid_build.providers._mapper_common import (
    fluid_id,
    make_passthrough_helpers,
    resolve_status,
)
from fluid_build.util.contract import (
    derived_contract_id,
    explicit_expose_contract_id,
    expose_contract_id,
)

PASSTHROUGH_KEY = "odps_passthrough"
API_V100 = "v1.0.0"

(
    metadata_passthrough,
    get_metadata_passthrough,
    expose_passthrough,
    get_expose_passthrough,
    expect_passthrough,
    get_expect_passthrough,
) = make_passthrough_helpers(PASSTHROUGH_KEY)


#: The pass-through key that holds the fields v1.1.0 added and FLUID has no home for.
V110_FIELDS_KEY = "v1_1_0"
#: The option an export lists those fields in when it writes v1.0.0, which has no slot for them.
LEFT_OUT_OPTION = "left_out"


def keep_v110_fields(
    bucket: MutableMapping[str, Any], source: Mapping[str, Any], fields: Sequence[str]
) -> None:
    """Park each of ``fields`` that ``source`` (an ODPS product or port) states."""
    stated = {name: source[name] for name in fields if name in source}
    if stated:
        bucket[V110_FIELDS_KEY] = stated


@dataclass
class ImportCtx:
    """Mutable context threaded through ODPS → FLUID mappers."""

    odps: Mapping[str, Any]
    fluid: MutableMapping[str, Any]
    logger: logging.Logger
    options: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ExportCtx:
    """Mutable context threaded through FLUID → ODPS mappers."""

    fluid: Mapping[str, Any]
    odps: MutableMapping[str, Any]
    logger: logging.Logger
    options: Dict[str, Any] = field(default_factory=dict)


def replay_v110_fields(
    ctx: ExportCtx, target: MutableMapping[str, Any], bucket: Mapping[str, Any], where: str
) -> None:
    """Write the fields :func:`keep_v110_fields` parked back on ``target``.

    v1.0.0 closes its objects without them, so an export of that version lists them under
    :data:`LEFT_OUT_OPTION` instead, for the provider to report.
    """
    stated = bucket.get(V110_FIELDS_KEY)
    if not isinstance(stated, Mapping):
        return
    if str(ctx.options.get("api_version") or API_V100) == API_V100:
        ctx.options.setdefault(LEFT_OUT_OPTION, []).extend(f"{where}{name}" for name in stated)
    else:
        target.update(stated)


def contract_id_for_port(product_id: str, port_name: str) -> str:
    """Convention used by export + datamesh-manager: ``{productId}.{portName}``.

    Delegates to :func:`fluid_build.util.contract.derived_contract_id` rather
    than spelling the f-string again: ``fluid validate`` has to derive the same
    string to catch a pinned id that collides with a derived one, and two
    copies of the convention are two things to keep in step.
    """
    return derived_contract_id(product_id, port_name)


def contract_id_for_expose(
    expose: Mapping[str, Any],
    product_id: str,
    port_name: str,
    contract: Optional[Mapping[str, Any]] = None,
) -> str:
    """The contract id for one output port: the one the expose names, else derived.

    Deriving it unconditionally meant an id could not be pinned and an
    imported one did not survive: a port imported with a catalog's own
    contractId re-exported as ``{productId}.{portName}``, and renaming either
    half renamed the contract. The lookup is
    :func:`fluid_build.util.contract.expose_contract_id`, the same one the ODCS
    per-port render resolves through, which is what keeps the two ids equal and
    the fragments-mode linking invariant intact.

    ``contract`` is optional only because the output-port mapper runs
    exclusively inside :meth:`BitolOdpsProvider.render`, which rehydrates an
    imported contract's ``extensions.odps`` onto each expose before any mapper
    sees it — so the inline bucket is already populated on this path. Pass it
    when you have it; a caller outside that path that omits it would re-derive
    an imported id.
    """
    return expose_contract_id(
        contract if contract is not None else {"id": product_id},
        expose,
        expose_id=port_name,
    ) or contract_id_for_port(product_id, port_name)


__all__ = [
    "API_V100",
    "LEFT_OUT_OPTION",
    "PASSTHROUGH_KEY",
    "V110_FIELDS_KEY",
    "keep_v110_fields",
    "replay_v110_fields",
    "metadata_passthrough",
    "get_metadata_passthrough",
    "expose_passthrough",
    "get_expose_passthrough",
    "expect_passthrough",
    "get_expect_passthrough",
    "ImportCtx",
    "ExportCtx",
    "fluid_id",
    "resolve_status",
    "contract_id_for_port",
    "contract_id_for_expose",
    "explicit_expose_contract_id",
    "expose_contract_id",
]
