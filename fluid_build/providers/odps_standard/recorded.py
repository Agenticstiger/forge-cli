# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The contract-level blocks a Bitol ODPS bundle carries in its ODCS files.

An ODPS product document has no field for a contract's ``builds``, ``packaging`` or
``metadata.layer``. The export writes them into the ODCS contract beside each output port
(``fluidExtras``), once per port, so the import of the bundle reads them there, with the reader
the import of one ODCS file uses
(:func:`fluid_build.providers.odcs.mappers.extras.recorded_document`).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, MutableMapping, Sequence
from typing import Any, Dict, List, Tuple

from fluid_build.forge.product_types import LAYER_TO_PRODUCT_TYPE
from fluid_build.providers.odcs.mappers.extras import IMPORT_DEFAULTED_VERSION_KEY

from .mappers.base import ExportCtx, fluid_id
from .mappers.ports import _build_input_ports
from .mappers.product import _odps_type_from_classification

LOG = logging.getLogger(__name__)

#: What one ODCS contract recorded: the name to call it by in a message, and its blocks.
Record = Tuple[str, Mapping[str, Any]]

#: Facts about the ODCS document itself, not blocks of the contract: siblings may differ in them.
_PER_DOCUMENT = frozenset({"fluidVersion", IMPORT_DEFAULTED_VERSION_KEY})
#: ``metadata`` keys the import derives from the product document with less in them than the
#: contract had, so the recorded value replaces the derived one.
_RECORDED_WINS = frozenset({"owner", "team"})


def recorded_versions(records: Sequence[Record]) -> List[Any]:
    """The ``fluidVersion`` each contract recorded, raw, for those that recorded one."""
    found = [record.get("fluidVersion") for _, record in records]
    return [version for version in found if version is not None]


def merge_records(records: Sequence[Record]) -> Dict[str, Any]:
    """One copy of the blocks the sibling contracts of a bundle recorded.

    The siblings came from one contract, so their copies are normally identical. Where two
    differ (a file edited by hand, two exports in one folder) the first one in document order
    is kept, whole, and a warning names the block and both contracts.
    """
    merged: Dict[str, Any] = {}
    metadata: Dict[str, Any] = {}
    kept_from: Dict[str, str] = {}

    def take(target: Dict[str, Any], key: str, value: Any, path: str, source: str) -> None:
        if key not in target:
            target[key] = value
            kept_from[path] = source
        elif target[key] != value and key not in _PER_DOCUMENT:
            # %r: a port name and a key are document text.
            LOG.warning(
                "ODPS import: the ODCS contracts of %r and %r record different values for %r. "
                "Kept the one of %r, which comes first.",
                kept_from[path],
                source,
                path,
                kept_from[path],
            )

    for source, record in records:
        for key, value in record.items():
            if key != "metadata":
                take(merged, key, value, key, source)
            elif isinstance(value, Mapping):
                for name, item in value.items():
                    take(metadata, name, item, f"metadata.{name}", source)
    if metadata:
        merged["metadata"] = metadata
    return merged


def apply_record(
    fluid: MutableMapping[str, Any],
    record: Mapping[str, Any],
    odps: Mapping[str, Any],
    *,
    default_port_version: str,
) -> None:
    """Put the merged blocks on ``fluid``, the document the import mappers built.

    What the product document states itself (its name, version, status, domain) stays: only it
    was read for those, and it may have been edited since the export.
    """
    if not record:
        return
    for key, value in record.items():
        if key not in ("metadata", "fluidVersion"):
            fluid.setdefault(key, value)

    metadata = fluid.setdefault("metadata", {})
    recorded = dict(record.get("metadata") or {})
    # The document's ``tags`` are the contract's root list, unless it kept them in ``metadata``.
    if metadata.get("tags") and recorded.get("tags") != metadata["tags"]:
        fluid.setdefault("tags", metadata.pop("tags"))
    _settle_product_type(metadata, recorded, odps.get("type"))
    for key, value in recorded.items():
        if key in _RECORDED_WINS or key not in metadata:
            metadata[key] = value

    _drop_rebuilt_input_ports(fluid, odps, default_port_version)


def _settle_product_type(
    metadata: MutableMapping[str, Any], recorded: MutableMapping[str, Any], stated: Any
) -> None:
    """Undo a ``productType`` the import only derived from the document's ``type``.

    The export derives ``type`` from ``metadata.productType``, or from ``metadata.layer`` when
    the contract states no product type. While ``type`` still says what the recorded
    classification exports as, the recorded one is the contract's own. Once somebody changed
    ``type``, the document wins, and a recorded layer that contradicts it is left out.
    """
    if not stated or _odps_type_from_classification(recorded) == stated:
        metadata.pop("productType", None)
        return
    recorded.pop("productType", None)
    if recorded.get("layer") in LAYER_TO_PRODUCT_TYPE:
        LOG.warning(
            "ODPS import: the product's type %r does not fit the recorded metadata.layer %r. "
            "The document's type is kept and the layer is left out.",
            stated,
            recorded.pop("layer"),
        )


def _drop_rebuilt_input_ports(
    fluid: MutableMapping[str, Any], odps: Mapping[str, Any], default_port_version: str
) -> None:
    """Drop each parked input port that the restored ``consumes`` or ``builds`` export again.

    A port kept in both places would come back in the next export after its ``consumes`` entry
    was deleted. One the restored blocks do not reproduce exactly stays parked.
    """
    lineage = {key: fluid[key] for key in ("id", "consumes", "builds", "build") if key in fluid}
    if not lineage.keys() - {"id"}:
        return
    ctx = ExportCtx(
        fluid=lineage, odps={}, logger=LOG, options={"default_port_version": default_port_version}
    )
    rebuilt, _ = _build_input_ports(lineage, ctx, fluid_id(fluid) or "product")
    ports = [port for port in odps.get("inputPorts") or [] if isinstance(port, Mapping)]
    fluid["expects"] = [
        expect
        for expect, port in zip(fluid.get("expects") or [], ports, strict=True)
        if port not in rebuilt
    ]
