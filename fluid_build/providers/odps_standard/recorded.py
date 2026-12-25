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
from typing import Any, Dict, List, NamedTuple, Optional

from fluid_build.forge.product_types import LAYER_TO_PRODUCT_TYPE
from fluid_build.providers.odcs.mappers.extras import (
    IMPORT_DEFAULTED_VERSION_KEY,
    IMPORT_TAGS_IN_BOTH_KEY,
    recorded_document,
)
from fluid_build.providers.odcs.mappers.team import _team_to_owner
from fluid_build.util.contract import (
    builds_to_canonical_input_ports,
    consumes_to_canonical_ports,
)

from .mappers.base import expect_passthrough
from .mappers.ports import (
    BESIDE_LINEAGE,
    OF_A_BUILD,
    consume_ports,
    port_key,
    port_objects,
    stream_of_port,
)
from .mappers.product import _odps_type_from_classification

LOG = logging.getLogger(__name__)

#: Facts about the ODCS document itself, not blocks of the contract: siblings may differ in them.
_PER_DOCUMENT = frozenset(
    {"fluidVersion", IMPORT_DEFAULTED_VERSION_KEY, IMPORT_TAGS_IN_BOTH_KEY, "version"}
)


class Record(NamedTuple):
    """What one ODCS contract of a bundle holds of the FLUID contract."""

    #: What to call it in a message: its expose, or its file.
    source: str
    odcs: Mapping[str, Any]
    #: The contract-level blocks, or ``{}`` for a document FLUID did not write.
    blocks: Mapping[str, Any]


def read_record(source: str, odcs: Mapping[str, Any]) -> Record:
    return Record(source, odcs, recorded_document(odcs))


def recorded_versions(records: Sequence[Record]) -> List[Any]:
    """The ``fluidVersion`` each contract recorded, raw, for those that recorded one."""
    found = [record.blocks.get("fluidVersion") for record in records]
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

    for source, _, blocks in records:
        for key, value in blocks.items():
            if key != "metadata":
                take(merged, key, value, key, source)
            elif isinstance(value, Mapping):
                for name, item in value.items():
                    take(metadata, name, item, f"metadata.{name}", source)
    if metadata:
        merged["metadata"] = metadata
    return merged


def apply_records(
    fluid: MutableMapping[str, Any],
    records: Sequence[Record],
    odps: Optional[Mapping[str, Any]],
    *,
    default_port_version: str,
) -> None:
    """Put the recorded blocks on ``fluid``, the document the import mappers built from ``odps``.

    The record fills what the product document has no field for. What the document does state may
    have been edited since the export, so there it wins, and a recorded block that no longer
    fits it is left out with a warning. ``odps`` is ``None`` when there is no such document.
    """
    blocks = merge_records(records)
    if not blocks:
        return
    for key, value in blocks.items():
        if key not in ("metadata", "fluidVersion", "version"):
            fluid.setdefault(key, value)

    metadata = fluid.setdefault("metadata", {})
    recorded = dict(blocks.get("metadata") or {})
    if odps is None:
        # No document states the contract's version, so the recorded one is the only one.
        if blocks.get("version"):
            metadata["version"] = blocks["version"]
        _settle_tags_of_files(fluid, recorded, records[0].odcs.get("tags"))
    else:
        beside = next(record.odcs for record in records if record.blocks)
        _settle_tags(fluid, metadata, recorded, beside.get("tags"))
        _settle_team(recorded, odps.get("team"), beside.get("team"))
        _settle_product_type(metadata, recorded, odps.get("type"))
        # First: the stubs and the document's ports pair up only until some are dropped.
        _mark_build_ports(fluid, odps, default_port_version)
        _settle_input_ports(fluid, odps, default_port_version)
    for key, value in recorded.items():
        # The owner and the roster read from the document's team are the recorded ones with
        # less in them.
        if key in ("owner", "team") or key not in metadata:
            metadata[key] = value


def apply_records_of_files(
    fluid: MutableMapping[str, Any], records: Sequence[Record], *, default_port_version: str
) -> None:
    """:func:`apply_records` for a folder of ODCS files with no product document.

    Nothing there says that the files belong to one product, so their blocks are put on the
    contract only while all of them record the same.
    """

    def contract_blocks(record: Record) -> Dict[str, Any]:
        return {k: v for k, v in record.blocks.items() if k not in _PER_DOCUMENT}

    if any(contract_blocks(record) != contract_blocks(records[0]) for record in records):
        LOG.warning(
            "ODPS import: the ODCS files %s record blocks of different contracts (builds, "
            "metadata and the like), so none of those is on the imported contract. Import each "
            "file by itself to get them.",
            ", ".join(repr(record.source) for record in records),
        )
        return
    apply_records(fluid, records, None, default_port_version=default_port_version)


def _settle_tags(
    fluid: MutableMapping[str, Any],
    metadata: MutableMapping[str, Any],
    recorded: MutableMapping[str, Any],
    exported: Any,
) -> None:
    """Put the document's ``tags`` where the contract had them: in ``metadata`` when the tags the
    export wrote (``exported``) are recorded from there, else at the root."""
    in_both = fluid.pop(IMPORT_TAGS_IN_BOTH_KEY, False)
    if "tags" in recorded and recorded["tags"] == exported:
        del recorded["tags"]
        if in_both and metadata.get("tags"):
            fluid["tags"] = list(metadata["tags"])
    elif metadata.get("tags"):
        fluid.setdefault("tags", metadata.pop("tags"))


def _settle_tags_of_files(
    fluid: MutableMapping[str, Any], recorded: MutableMapping[str, Any], stated: Any
) -> None:
    """Put ``stated``, the ``tags`` of the first of some ODCS files, in both places where the
    contract had the same ones in both."""
    if not fluid.pop(IMPORT_TAGS_IN_BOTH_KEY, False):
        return
    recorded.pop("tags", None)
    if stated:
        fluid["tags"], recorded["tags"] = list(stated), list(stated)


def _settle_team(recorded: MutableMapping[str, Any], stated: Any, exported: Any) -> None:
    """Drop the recorded owner and roster once the document's team is not the one the export
    wrote (``exported``, which the ODCS contract still has).

    An imported team goes out as it came in, so the two can differ with no edit where the owner
    was completed after the import. An owner the document's team does not contradict stays.
    """
    team = _team_to_owner(stated)
    if team == _team_to_owner(exported):
        return
    recorded.pop("team", None)
    owner = recorded.get("owner")
    if isinstance(owner, Mapping) and team:
        if all(owner.get(key) == team[key] for key in ("team", "email") if key in team):
            return
    if recorded.pop("owner", None) is not None:
        LOG.warning(
            "ODPS import: the product's team was changed after the export. The contract's owner "
            "is read from it, and the owner recorded before (with any on-call contact) is left "
            "out."
        )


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
    layer = recorded.get("layer")
    if isinstance(layer, str) and layer in LAYER_TO_PRODUCT_TYPE:
        LOG.warning(
            "ODPS import: the product's type %r does not fit the recorded metadata.layer %r. "
            "The document's type is kept and the layer is left out.",
            stated,
            recorded.pop("layer"),
        )


def _mark_build_ports(
    fluid: Mapping[str, Any], odps: Mapping[str, Any], default_port_version: str
) -> None:
    """Mark each parked input port that is a source stream of a restored build, so that it goes
    with the build."""
    streams = builds_to_canonical_input_ports(fluid, default_version=default_port_version)
    for expect, port in zip(
        fluid.get("expects") or [], port_objects(odps, "inputPorts"), strict=True
    ):
        stream = stream_of_port(port, streams)
        if stream is not None:
            expect_passthrough(expect)[OF_A_BUILD] = stream


def _settle_input_ports(
    fluid: MutableMapping[str, Any], odps: Mapping[str, Any], default_port_version: str
) -> None:
    """Bring the restored ``consumes`` and the document's input ports together.

    Each upstream is stated once. A port the ``consumes`` give exactly is not parked as well,
    or it would come back after its entry was deleted; one they give with less in it is
    parked as an addition to theirs; any other stays a port of its own. An entry whose port the
    document no longer has was edited there or deleted, so the entry goes.
    """
    consumes = fluid.get("consumes")
    if not isinstance(consumes, list):
        return
    given = [
        consumes_to_canonical_ports({"consumes": [consume]}, default_version=default_port_version)
        for consume in consumes
    ]
    own_ports = iter(consume_ports([port for found in given for port in found]))
    # ``None`` for an entry that is no consume: it stays, and validation names it.
    port_of: List[Optional[Dict[str, Any]]] = [
        next(own_ports) if found else None for found in given
    ]

    unmatched = {id(port): port for port in port_of if port is not None}
    parked: List[Any] = []
    # The stubs were made from these ports a moment ago, one each and in order.
    for expect, port in zip(
        fluid.get("expects") or [], port_objects(odps, "inputPorts"), strict=True
    ):
        partner = next((own for own in unmatched.values() if port_key(own) == port_key(port)), None)
        if partner is not None:
            del unmatched[id(partner)]
            if partner == port:
                continue
            expect_passthrough(expect)[BESIDE_LINEAGE] = True
        parked.append(expect)
    fluid["expects"] = parked
    if unmatched:
        LOG.warning(
            "ODPS import: the document no longer has the input ports %s as they were exported. "
            "Its ports are kept, and the consumes entries recorded for those are left out.",
            ", ".join(f"{port['name']!r} {port['version']}" for port in unmatched.values()),
        )
        fluid["consumes"] = [
            consume
            for consume, port in zip(consumes, port_of, strict=True)
            if port is None or id(port) not in unmatched
        ]
        if not fluid["consumes"]:
            del fluid["consumes"]
