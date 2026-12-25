# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""FLUID-native blocks that ODCS has no field for → ``customProperties``.

ODCS v3.1.0 is a *data contract*: it describes the shape, servers, team, SLA
and quality of one dataset. A FLUID contract carries strictly more — the
``builds`` pipeline, ``governance``, ``lineage``, ``metadata.layer`` /
``productType`` / ``businessContext``, the expose ``title`` and
``binding.properties``, and so on. Those blocks have no ODCS home, so a plain
FLUID → ODCS → FLUID trip used to drop every one of them.

``customProperties`` is the spec's own designated escape hatch ("A list of
key/value pairs for custom properties"), so that is where they go: one
namespaced entry, :data:`FLUID_EXTRAS_PROPERTY`, whose value is the verbatim
subtree. The published contract stays valid ODCS for consumers that ignore it,
and FLUID can reconstruct the original document exactly.

The mapping is deny-list driven — every FLUID key the ODCS mappers do *not*
consume rides along automatically, so a new block added to the FLUID schema
does not silently start leaking.

What rides along is still a published document, so it is reduced first
(:func:`_publishable`): a build keeps only the keys
``fluid_build.providers._export_safety`` allow-lists (no connection, SQL or
credentials), and every other carried block loses what can hold a credential.
The round trip of those values is given up on purpose; the bundle keeps them.

Set ``ODCS_FLUID_EXTRAS=false`` to publish a lean contract without the blob;
the round-trip is then lossy again, which is the trade the flag names.
"""

from __future__ import annotations

import copy
import os
from collections.abc import Mapping, MutableMapping
from typing import Any, Dict, List

from ..versions import DEFAULT_VERSION
from .base import PASSTHROUGH_KEY, ExportCtx, ImportCtx, metadata_passthrough

FLUID_EXTRAS_PROPERTY = "fluidExtras"

#: The key inside the extras value that lists the native ODCS fields (``roles``, ``context``) whose
#: content FLUID itself wrote from its own state, so an import reads them back as that state.
#: A third party's ``roles`` or ``context`` look the same in the document but are not FLUID's
#: statement of who may read or what an assistant is told, so they stay inert. Presence of the
#: ``fluidExtras`` property alone says nothing: a document FLUID re-exports from a third party's
#: import carries it too.
NATIVE_FROM_FLUID_KEY = "nativeFromFluid"

#: The key inside the extras value that names the ODCS ``version`` the exporter wrote because the
#: contract stated none. The import drops a root version that equals it.
DEFAULTED_VERSION_KEY = "defaultedVersion"
#: The ``version`` the metadata mapper writes when there is nothing to write (ODCS requires one).
FALLBACK_ODCS_VERSION = "1.0.0"
#: Where ``_restore`` hands it to ``normalize.to_document`` on the intermediate document.
IMPORT_DEFAULTED_VERSION_KEY = "_defaulted_version"

#: The key inside the extras value that says the contract has the document's ``tags`` twice, at its
#: root and in ``metadata``. Only what is in ``metadata`` is recorded otherwise, and the document
#: has one list. It says where they stand and never which, so an edited list stays the edited one.
TAGS_IN_BOTH_KEY = "tagsInBoth"
#: Where ``_restore_document`` hands it on, on the intermediate document.
IMPORT_TAGS_IN_BOTH_KEY = "_tags_in_both"

#: What an ODPS import parked on the contract. An ODPS export puts it back on the metadata and the
#: exposes before it renders the ODCS files, and it belongs to the ODPS document alone: FLUID has
#: no such key, so a contract read from the ODCS file would not validate with it.
_ODPS_STATE_KEY = "odps_passthrough"

# Root keys the ODCS document reproduces on its own. ``fluidVersion`` and
# ``kind`` are absent: ODCS has no field for either (its own ``kind`` is always
# "DataContract"), so both only survive by riding along.
_ROOT_MAPPED = frozenset(
    {
        "contract",
        "description",
        "domain",
        "exposes",
        "expects",
        "extensions",
        "id",
        "lifecycle",
        "metadata",
        "name",
        "owner",
        "tags",
    }
)

# Root keys recorded even where the round-trip would reproduce them. A re-import
# reproduces ``fluidVersion`` from the READER's default, not the writer's: left
# out when it equalled the exporting CLI's default, a 0.7.6 contract read by a
# CLI whose default is 0.7.5 would come back as 0.7.5, and its 0.7.6 fields
# would fail. ``_collect`` makes the one exception.
_ROOT_ALWAYS = frozenset({"fluidVersion"})

# ``metadata`` keys reproduced elsewhere in the ODCS document. ``owner`` is
# deliberately absent: ODCS ``team`` models {name, members[{username, role}]}
# and ``support`` holds ``slack``, but nothing holds ``oncall``, so an owner
# the round trip does not rebuild in full survives verbatim.
_METADATA_MAPPED = frozenset(
    {
        PASSTHROUGH_KEY,
        _ODPS_STATE_KEY,
        "dataProduct",
        "description",
        "domain",
        "name",
        "status",
        "tenant",
        "version",
    }
)

# Expose keys reproduced by the schema / servers mappers.
_EXPOSE_MAPPED = frozenset({PASSTHROUGH_KEY, _ODPS_STATE_KEY, "contract", "exposeId", "id"})

# Column keys reproduced by the schema mapper. ``type`` rides along because the
# ODCS pair (logicalType, physicalType) is a *normalising* projection —
# ``numeric(12,2)`` and ``decimal(12,2)`` both render ``DECIMAL(12,2)`` — so the
# declared FLUID spelling is only recoverable if we keep it.
#
# Every entry here is an assertion that the round-trip reproduces that key
# without help, and a stale entry is a silent data-loss bug: ``businessName``
# sat here while the schema mapper only ever read ``business_name`` out of the
# pass-through (a key that exists solely on an already-imported contract), so a
# hand-written FLUID column's businessName reached neither the ODCS document
# nor this blob and simply vanished. The claim is now true in both directions —
# see schema.py ``_property_to_field`` / ``_field_to_property`` — and
# tests/providers/odcs/test_fluid_roundtrip_fidelity.py asserts it per key
# rather than trusting the list.
_FIELD_MAPPED = frozenset(
    {PASSTHROUGH_KEY, "businessName", "description", "name", "quality", "required", "tags"}
)

# Mapping-valued keys whose content ODCS holds in part: a column's ``labels`` (``example``,
# ``references`` and, from 3.2.0, ``synonyms`` have native slots), an expose's ``policy``
# (``authz`` readers and writers are ``roles``) and ``semantics`` (from 3.2.0 the
# ``ai-instructions`` label is the schema object's ``context``). The blob carries only the
# part an import does not rebuild, and the import merges it back over that part, so a
# value with a native slot is published once, in its slot.
_FIELD_MERGED = frozenset({"labels"})
_EXPOSE_MERGED = frozenset({"labels", "policy", "semantics"})


def _enabled() -> bool:
    return os.getenv("ODCS_FLUID_EXTRAS", "true").lower() == "true"


# ----- FLUID → ODCS --------------------------------------------------------


def to_odcs(ctx: ExportCtx) -> None:
    existing = ctx.odcs.get("customProperties")
    others: List[Dict[str, Any]] = [
        dict(p)
        for p in (existing or [])
        if isinstance(p, Mapping) and p.get("property") != FLUID_EXTRAS_PROPERTY
    ]

    extras: Dict[str, Any] = {}
    if _enabled():
        # Run the import pipeline over the document we just produced to see
        # exactly what a consumer would get back, then carry only the delta.
        # Deriving the blob rather than declaring it keeps it minimal *and*
        # sufficient by construction: anything the round-trip already
        # reproduces is omitted, anything it does not is preserved.
        baseline = _reimport({k: v for k, v in ctx.odcs.items() if k != "customProperties"}, ctx)
        extras = _publishable(_collect(ctx.fluid, baseline))
        native = sorted(ctx.options.get("native_from_fluid") or ())
        if native:
            extras[NATIVE_FROM_FLUID_KEY] = native
        fallback = _written_fallback_version(ctx)
        if fallback:
            # ODCS requires a version and the contract stated none: say the one written is
            # not the contract's own, so the import does not give the contract a root version.
            extras[DEFAULTED_VERSION_KEY] = fallback
    if extras:
        version = ctx.options.get("odcs_version") or DEFAULT_VERSION
        others.append(
            {
                "property": FLUID_EXTRAS_PROPERTY,
                "value": extras,
                "description": (
                    f"FLUID-native contract blocks with no ODCS {version} field. "
                    "Written by the FLUID exporter so FLUID → ODCS → FLUID is "
                    "lossless; safe for other consumers to ignore."
                ),
            }
        )

    if others:
        ctx.odcs["customProperties"] = others
    else:
        ctx.odcs.pop("customProperties", None)


def _written_fallback_version(ctx: ExportCtx) -> str:
    """The ODCS ``version`` the exporter wrote for a contract that states none, else ``""``."""
    from fluid_build.util.contract import get_contract_version

    from .normalize import root_declares

    if get_contract_version(ctx.fluid):
        return ""
    # Only a document whose schema has a root ``version`` can gain one on import.
    # (A version this build does not bundle has no schema to ask, and none is looked up.)
    from fluid_build.schema_manager import FluidSchemaManager

    declared = ctx.fluid.get("fluidVersion")
    if declared not in FluidSchemaManager.BUNDLED_VERSIONS or not root_declares(
        declared, "version"
    ):
        return ""
    # The marker names the fallback value. A port that states the same "1.0.0" is
    # indistinguishable here, and harmless: the import keeps the port's own version.
    written = ctx.odcs.get("version")
    return written if written == FALLBACK_ODCS_VERSION else ""


def _reimport(odcs: Mapping[str, Any], ctx: ExportCtx) -> Mapping[str, Any]:
    """What ``odcs`` imports back to, using the very pipeline a consumer runs."""
    # Local import: the mappers package imports this module at load time.
    from . import IMPORT_PIPELINE, normalize

    baseline: Dict[str, Any] = {}
    # The document is the one this export is writing: the native fields it names as FLUID's own
    # (``native_from_fluid``, set by the mappers that wrote them) come back as FLUID state, as
    # they do in the import of the finished document, whose ``fluidExtras`` lists them.
    import_ctx = ImportCtx(
        odcs=odcs,
        fluid=baseline,
        logger=ctx.logger,
        options={"native_from_fluid": frozenset(ctx.options.get("native_from_fluid") or ())},
    )
    for mapper in IMPORT_PIPELINE:
        mapper.to_fluid(import_ctx)
    # Rehydrate so the comparison is like-for-like: ``ctx.fluid`` is itself the
    # rehydrated form, and a value the extensions bucket already replays is
    # reproducible — it does not belong in the delta.
    return normalize.rehydrate(normalize.to_document(baseline, odcs))


def _delta(
    source: Mapping[str, Any],
    baseline: Mapping[str, Any],
    mapped: frozenset,
    always: frozenset = frozenset(),
    merged: frozenset[str] = frozenset(),
) -> Dict[str, Any]:
    """Keys of ``source`` the round-trip neither maps nor reproduces, and those in
    ``always`` whatever the round-trip would rebuild. A key in ``merged`` carries only
    the part of its value the round-trip does not rebuild (:func:`_trimmed`)."""
    return {
        k: _trimmed(v, baseline.get(k)) if k in merged else copy.deepcopy(v)
        for k, v in source.items()
        if k not in mapped and not k.startswith("_") and (k in always or baseline.get(k) != v)
    }


def _trimmed(value: Any, rebuilt: Any) -> Any:
    """``value`` without what ``rebuilt`` already holds, for :func:`_merge` to restore.

    Only a mapping that holds every key of ``rebuilt`` is trimmed: merging the trimmed
    part back over ``rebuilt`` then gives ``value`` exactly. Anything else is carried
    whole, as every other key is.
    """
    if not (isinstance(value, Mapping) and isinstance(rebuilt, Mapping)):
        return copy.deepcopy(value)
    if any(key not in value for key in rebuilt):
        return copy.deepcopy(value)
    return {
        key: _trimmed(item, rebuilt.get(key))
        for key, item in value.items()
        if key not in rebuilt or rebuilt[key] != item
    }


def _merge(target: Dict[str, Any], key: str, value: Any) -> None:
    """Put ``value`` at ``target[key]``, merging a mapping into the mapping already there."""
    current = target.get(key)
    if isinstance(current, dict) and isinstance(value, Mapping):
        for inner, item in value.items():
            _merge(current, inner, item)
    else:
        target[key] = copy.deepcopy(value)


def _as_mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _collect(fluid: Mapping[str, Any], baseline: Mapping[str, Any]) -> Dict[str, Any]:
    extras: Dict[str, Any] = {}

    root = _delta(fluid, baseline, _ROOT_MAPPED, _ROOT_ALWAYS)
    metadata = _as_mapping(fluid.get("metadata"))
    if root:
        extras["root"] = root
    if fluid.get("tags") and fluid["tags"] == metadata.get("tags"):
        extras[TAGS_IN_BOTH_KEY] = True

    md = _delta(metadata, _as_mapping(baseline.get("metadata")), _METADATA_MAPPED)
    if md:
        extras["metadata"] = md

    baseline_exposes = {
        e.get("exposeId") or e.get("id"): e
        for e in (baseline.get("exposes") or [])
        if isinstance(e, Mapping)
    }

    exposes: Dict[str, Any] = {}
    for expose in fluid.get("exposes") or []:
        if not isinstance(expose, Mapping):
            continue
        expose_id = expose.get("exposeId") or expose.get("id")
        if not expose_id:
            continue
        base_expose = _as_mapping(baseline_exposes.get(expose_id))
        entry = _delta(expose, base_expose, _EXPOSE_MAPPED, merged=_EXPOSE_MERGED)

        contract = _as_mapping(expose.get("contract"))
        base_contract = _as_mapping(base_expose.get("contract"))
        leftover = _delta(contract, base_contract, frozenset({"schema"}))
        if leftover:
            entry["contract"] = leftover

        base_fields = {
            f.get("name"): f for f in (base_contract.get("schema") or []) if isinstance(f, Mapping)
        }
        fields: Dict[str, Any] = {}
        for fld in contract.get("schema") or []:
            if not isinstance(fld, Mapping) or not fld.get("name"):
                continue
            extra = _delta(
                fld, _as_mapping(base_fields.get(fld["name"])), _FIELD_MAPPED, merged=_FIELD_MERGED
            )
            if extra:
                fields[fld["name"]] = extra
        if fields:
            entry["fields"] = fields

        if entry:
            exposes[expose_id] = entry
    if exposes:
        extras["exposes"] = exposes
    return {} if _only_a_defaulted_version(fluid, extras) else extras


def _publishable(extras: Dict[str, Any]) -> Dict[str, Any]:
    """``extras`` as a published contract may carry it (:mod:`.._export_safety`).

    Each build keeps only its allow-listed keys. Every other carried value loses a key that
    names a secret, where one lives, or a connection, and a string that holds a placeholder,
    URL userinfo or a credential. The structure keys of the blob itself (section names,
    expose ids, column names) are not held to the key rule: a column may be called
    ``api_key``. What leaves the round trip with it is the point: those values do not
    belong in a document made to be published.
    """
    from fluid_build.providers._export_safety import (
        DROP,
        carried_builds,
        report_left_out,
        strip_internal,
    )

    dropped = [0]

    def items(block: Any, *, builds: bool = False) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        for key, value in (block or {}).items():
            if builds and key in ("builds", "build"):
                kept_builds = carried_builds(value, dropped)
                if kept_builds:
                    single = key == "build" and isinstance(value, Mapping)
                    out[key] = kept_builds[0] if single else kept_builds
                continue
            kept = strip_internal({key: value}, dropped)
            if kept is not DROP:
                out.update(kept)
        return out

    published: Dict[str, Any] = {}
    for section, value in extras.items():
        if section == "root" and isinstance(value, Mapping):
            kept_root = items(value, builds=True)
            if kept_root:
                published[section] = kept_root
        elif section == "metadata" and isinstance(value, Mapping):
            kept_metadata = items(value)
            if kept_metadata:
                published[section] = kept_metadata
        elif section == "exposes" and isinstance(value, Mapping):
            exposes: Dict[str, Any] = {}
            for expose_id, entry in value.items():
                if not isinstance(entry, Mapping):
                    continue
                kept_entry = items({k: v for k, v in entry.items() if k != "fields"})
                fields = {}
                for name, delta in (entry.get("fields") or {}).items():
                    kept_field = strip_internal(delta, dropped)
                    if isinstance(kept_field, dict) and kept_field:
                        fields[name] = kept_field
                if fields:
                    kept_entry["fields"] = fields
                if kept_entry:
                    exposes[expose_id] = kept_entry
            if exposes:
                published[section] = exposes
        else:
            published[section] = value
    report_left_out("ODCS export (fluidExtras)", dropped[0])
    return published


def _only_a_defaulted_version(fluid: Mapping[str, Any], extras: Mapping[str, Any]) -> bool:
    """Whether ``extras`` holds only the version an import gave a document that had none.

    Recording it adds an entry the source never had, and ODCS → FLUID → ODCS
    stops being a fixed point. Once anything else rides along, so does the
    version: that content may need it.
    """
    # Local import, like ``_reimport``'s.
    from .normalize import defaulted_version

    defaulted = defaulted_version(fluid)
    return bool(defaulted) and extras == {"root": {"fluidVersion": defaulted}}


# ----- ODCS → FLUID --------------------------------------------------------


def to_fluid(ctx: ImportCtx) -> None:
    """Splice a previously-exported FLUID subtree back over the import result."""
    extras = _find(ctx.odcs.get("customProperties"))
    # The metadata mapper stored ``customProperties`` verbatim for round-trip;
    # drop our own entry from that copy so re-export regenerates it from the
    # restored FLUID blocks instead of emitting it twice.
    _strip_from_passthrough(ctx.fluid)
    if not isinstance(extras, Mapping):
        return
    _restore(ctx, extras)
    # The declarations came back from the blob, so what the export generated from them
    # goes: a re-export generates it again from them (RFC-data-rules.md, ODCS exporter).
    from .data_rules import strip_imported

    strip_imported(ctx.fluid)
    _strip_regex_patterns(ctx.fluid)


def _strip_regex_patterns(fluid: Mapping[str, Any]) -> None:
    """Drop a ``logicalTypeOptions.pattern`` the export wrote from a ``validationRules`` regex
    the blob restored, so a re-export writes it again from the rule as it is then."""
    from .base import get_field_passthrough
    from .schema import regex_pattern

    for expose in fluid.get("exposes") or []:
        contract = expose.get("contract") if isinstance(expose, Mapping) else None
        for fld in (contract.get("schema") if isinstance(contract, Mapping) else None) or []:
            if not isinstance(fld, dict):
                continue
            pt = get_field_passthrough(fld)
            if not isinstance(pt, dict):
                continue
            options = pt.get("logical_type_options")
            pattern = regex_pattern(fld)
            if not (isinstance(options, dict) and pattern and options.get("pattern") == pattern):
                continue
            kept = {k: v for k, v in options.items() if k != "pattern"}
            if kept:
                pt["logical_type_options"] = kept
            else:
                pt.pop("logical_type_options")


def recorded_document(odcs: Mapping[str, Any]) -> Dict[str, Any]:
    """The contract-level blocks a FLUID export recorded in ``odcs`` (``builds``, ``packaging``,
    ``fluidVersion``, the ``metadata`` keys), in the shape the import pipeline works on, or ``{}``.

    For the import of an ODPS bundle, whose product document has no field for them: each output
    port's ODCS contract carries the whole contract's copy. The import of one ODCS file reads
    them through the same :func:`_restore_document`."""
    extras = _find(odcs.get("customProperties"))
    document: Dict[str, Any] = {}
    if isinstance(extras, Mapping):
        _restore_document(document, extras)
    return document


def _restore_document(fluid: MutableMapping[str, Any], extras: Mapping[str, Any]) -> None:
    """Put the contract-level blocks of ``extras`` (its root and ``metadata``) on ``fluid``."""
    defaulted = extras.get(DEFAULTED_VERSION_KEY)
    if isinstance(defaulted, str) and defaulted:
        # Private to the import: ``to_document`` reads it and it never reaches the document.
        fluid[IMPORT_DEFAULTED_VERSION_KEY] = defaulted
    root = extras.get("root")
    if isinstance(root, Mapping):
        for key, value in root.items():
            fluid[key] = copy.deepcopy(value)

    metadata_extra = extras.get("metadata")
    if isinstance(metadata_extra, Mapping):
        metadata = fluid.setdefault("metadata", {})
        if isinstance(metadata, dict):
            # An earlier version recorded the ODPS state too.
            kept = {k: v for k, v in metadata_extra.items() if k != _ODPS_STATE_KEY}
            metadata.update(copy.deepcopy(kept))
    if extras.get(TAGS_IN_BOTH_KEY) is True:
        fluid[IMPORT_TAGS_IN_BOTH_KEY] = True


def _place_tags(fluid: MutableMapping[str, Any]) -> None:
    """Put the document's ``tags``, now at the root of ``fluid``, where the contract had them."""
    metadata = fluid.get("metadata")
    in_both = fluid.pop(IMPORT_TAGS_IN_BOTH_KEY, False)
    if not isinstance(metadata, dict) or "tags" not in metadata:
        return
    if in_both:
        if fluid.get("tags"):
            metadata["tags"] = copy.deepcopy(fluid["tags"])
        else:
            del metadata["tags"]
    elif metadata["tags"] and metadata["tags"] == fluid.get("tags"):
        del fluid["tags"]


def _restore(ctx: ImportCtx, extras: Mapping[str, Any]) -> None:
    _restore_document(ctx.fluid, extras)
    _place_tags(ctx.fluid)
    exposes_extra = extras.get("exposes")
    if not isinstance(exposes_extra, Mapping):
        return
    for expose in ctx.fluid.get("exposes") or []:
        if not isinstance(expose, dict):
            continue
        entry = exposes_extra.get(expose.get("exposeId") or expose.get("id"))
        if isinstance(entry, Mapping):
            _restore_expose(expose, entry)


def _assign(target: Dict[str, Any], entries: Mapping[str, Any], merged: frozenset[str]) -> None:
    """Put each of ``entries`` on ``target``: merged into a mapping already there when its key is
    in ``merged``, else replacing it."""
    for key, value in entries.items():
        if key in merged:
            _merge(target, key, value)
        else:
            target[key] = copy.deepcopy(value)


def _restore_expose(expose: Dict[str, Any], entry: Mapping[str, Any]) -> None:
    """Splice one expose's blob entry (its own keys, ``contract`` and ``fields``) back."""
    # An earlier version recorded the ODPS state too.
    apart = ("fields", "contract", _ODPS_STATE_KEY)
    _assign(expose, {k: v for k, v in entry.items() if k not in apart}, _EXPOSE_MERGED)
    contract = expose.setdefault("contract", {})
    if not isinstance(contract, dict):
        return
    contract_extra = entry.get("contract")
    if isinstance(contract_extra, Mapping):
        _assign(contract, contract_extra, frozenset())
    fields = entry.get("fields")
    for fld in (contract.get("schema") or []) if isinstance(fields, Mapping) else []:
        extra = fields.get(fld.get("name")) if isinstance(fld, dict) else None
        if isinstance(extra, Mapping):
            _assign(fld, extra, _FIELD_MERGED)


def native_from_fluid(odcs: Mapping[str, Any], options: Mapping[str, Any]) -> frozenset[str]:
    """The native fields the document names as FLUID's own statement: what the export that is
    deriving ``fluidExtras`` says (``options``), else what the document's ``fluidExtras`` lists."""
    named = options.get("native_from_fluid")
    if isinstance(named, (set, frozenset)):
        return frozenset(str(n) for n in named)
    blob = _find(odcs.get("customProperties"))
    listed = blob.get(NATIVE_FROM_FLUID_KEY) if isinstance(blob, Mapping) else None
    if not isinstance(listed, list):
        return frozenset()
    return frozenset(item for item in listed if isinstance(item, str))


def _find(custom_properties: Any) -> Any:
    if not isinstance(custom_properties, list):
        return None
    for prop in custom_properties:
        if isinstance(prop, Mapping) and prop.get("property") == FLUID_EXTRAS_PROPERTY:
            return prop.get("value")
    return None


def _strip_from_passthrough(fluid: Any) -> None:
    pt = metadata_passthrough(fluid)
    raw = pt.get("custom_properties")
    if not isinstance(raw, list):
        return
    kept = [
        p
        for p in raw
        if not (isinstance(p, Mapping) and p.get("property") == FLUID_EXTRAS_PROPERTY)
    ]
    if kept:
        pt["custom_properties"] = kept
    else:
        pt.pop("custom_properties", None)
