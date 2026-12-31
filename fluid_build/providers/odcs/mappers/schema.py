# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Schema mapper.

ODCS v3.1.0 ``schema`` is an array of :class:`SchemaObject` (``logicalType:
"object"``) whose ``properties[]`` carry the actual field definitions. Each
SchemaObject becomes one FLUID expose; each SchemaProperty becomes one FLUID
field.

Object-level extras (``relationships``, object-level ``quality``,
``authoritativeDefinitions``, ``customProperties``, ``dataGranularityDescription``,
``physicalName``, ``businessName``, ``tags``) flow through
``expose.odcs_passthrough.*`` for round-trip.

Field-level extras (``physicalType``, ``physicalName``, ``businessName``,
``unique``, ``partitioned``, ``primaryKeyPosition``, ``logicalTypeOptions``,
``examples``, ``relationships``, ``synonyms``, ``encryptedName``,
``criticalDataElement``, ``authoritativeDefinitions``, ``customProperties``) flow
through ``field.odcs_passthrough.*``, except where a native slot holds a FLUID
value: ``classification`` is the column's ``sensitivity``, and ``examples``,
``relationships`` and ``synonyms`` its ``example``, ``references`` and
``synonyms`` labels, each in the one shape the two sides share. A string
column's one ``regex`` validation rule is its ``logicalTypeOptions.pattern``,
and from 3.2.0 the expose's ``ai-instructions`` semantics label is the schema
object's ``context.instructions``.

Per-property ``quality[]`` is delegated to :mod:`.quality`, and is suppressed
along with every other quality surface when the provider's
``include_quality_checks`` is off.
"""

from __future__ import annotations

import copy
import functools
import re
from collections.abc import Mapping
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from fluid_build.util.contract import description_text

from ..versions import DEFAULT_VERSION, at_least
from .base import (
    ExportCtx,
    ImportCtx,
    expose_passthrough,
    field_passthrough,
    get_expose_passthrough,
    get_field_passthrough,
)
from .extras import native_from_fluid
from .types import (
    fluid_to_logical,
    fluid_to_physical,
    fluid_type_from_odcs,
    logical_type_options,
    physical_type_custom_properties,
    physical_type_to_platform,
)

# ----- ODCS → FLUID --------------------------------------------------------


def to_fluid(ctx: ImportCtx) -> None:
    schema = ctx.odcs.get("schema") or []
    if not isinstance(schema, list):
        return
    exposes = ctx.fluid.setdefault("exposes", [])
    # ``context.instructions`` is read as the expose's ``ai-instructions`` only where the document
    # says FLUID wrote it: a third party's text is not what an assistant is to be told.
    instructions_are_fluids = "context" in native_from_fluid(ctx.odcs, ctx.options)
    for schema_object in schema:
        if not isinstance(schema_object, Mapping):
            continue
        expose = _schema_object_to_expose(
            schema_object, ctx.odcs, read_instructions=instructions_are_fluids
        )
        if expose:
            exposes.append(expose)


def _schema_object_to_expose(
    schema_object: Mapping[str, Any], odcs: Mapping[str, Any], read_instructions: bool = False
) -> Optional[Dict[str, Any]]:
    expose_id = schema_object.get("name") or odcs.get("id") or "default"

    expose: Dict[str, Any] = {
        "id": expose_id,
        "exposeId": expose_id,
        "version": odcs.get("version", "1.0.0"),
    }
    text = description_text(schema_object.get("description"))
    if text:
        expose["description"] = text

    # The binding is *not* built here. ``physicalType`` alone says only what
    # kind of object this is — a "table" exists on every warehouse there is —
    # while ``servers[].type`` names the system it actually lives in. Deriving
    # the platform from physicalType made every imported table a BigQuery
    # table, Snowflake sources included. The binding is assembled in
    # :mod:`.normalize`, which sees the servers list and the extras bucket.

    # Properties → contract.schema (FLUID 0.7.1 layout)
    contract: Dict[str, Any] = {"schema": []}
    for prop in schema_object.get("properties") or []:
        if not isinstance(prop, Mapping):
            continue
        contract["schema"].append(_property_to_field(prop))
    expose["contract"] = contract

    # Object-level pass-throughs
    pt = expose_passthrough(expose)
    for src, dst in (
        ("physicalType", "physical_type"),
        ("physicalName", "physical_name"),
        ("businessName", "business_name"),
        ("dataGranularityDescription", "data_granularity"),
        ("tags", "tags"),
        ("relationships", "relationships"),
        ("quality", "object_quality"),
        ("authoritativeDefinitions", "authoritative_definitions"),
        ("customProperties", "custom_properties"),
    ):
        if src in schema_object:
            pt[dst] = schema_object[src]
    instructions = _instructions(schema_object.get("context")) if read_instructions else None
    if instructions is not None:
        expose["semantics"] = {"labels": {AI_INSTRUCTIONS_LABEL: instructions}}
    elif "context" in schema_object:
        pt["context"] = schema_object["context"]
    return expose


#: The ``semantics`` label FLUID states an expose's instructions for AI assistants in; ODCS
#: 3.2.0 states them as the schema object's ``context.instructions`` (RFC 0038).
AI_INSTRUCTIONS_LABEL = "ai-instructions"


def _instructions(context: Any) -> Optional[str]:
    """``context.instructions`` when that is all ``context`` states, else ``None``."""
    if (
        isinstance(context, Mapping)
        and set(context) == {"instructions"}
        and isinstance(context["instructions"], str)
    ):
        return context["instructions"]
    return None


def _property_to_field(prop: Mapping[str, Any]) -> Dict[str, Any]:
    # Recover the most specific type the ODCS property carries: physicalType
    # first (the source system's own spelling), then logicalType +
    # logicalTypeOptions. Reading logicalType alone flattened NUMBER(18,4) to
    # a bare ``double``.
    fld: Dict[str, Any] = {
        "name": prop.get("name", "unknown"),
        "type": fluid_type_from_odcs(
            prop.get("logicalType", "string"),
            prop.get("physicalType"),
            prop.get("logicalTypeOptions"),
        ),
    }
    recursive = [
        item.get("value")
        for item in prop.get("customProperties") or []
        if isinstance(item, Mapping) and item.get("property") == "fluid.recursiveType"
    ]
    if recursive:
        if len(recursive) != 1 or not isinstance(recursive[0], Mapping):
            raise ValueError("ODCS fluid.recursiveType must contain exactly one typed object")
        from fluid_build.streaming.types import parse_type

        parse_type(recursive[0], path=str(fld["name"]))
        fld.update(
            copy.deepcopy(
                {
                    key: value
                    for key, value in recursive[0].items()
                    if key in {"type", "fields", "element", "key", "value"}
                }
            )
        )
    text = description_text(prop.get("description"))
    if text:
        fld["description"] = text
    consumed = _read_native_slots(prop, fld)
    # ``businessName`` is first-class on BOTH sides — ODCS v3.1.0
    # SchemaProperty.businessName and FLUID $defs/column.businessName — so map
    # it directly instead of burying it in the pass-through. Without this the
    # FLUID column never carried one, which is what made the export side's
    # "reproduced by the schema mapper" claim false for hand-written contracts.
    if prop.get("businessName"):
        fld["businessName"] = prop["businessName"]

    # required (v3.1.0); fall back to legacy isNullable. Track whether the
    # source ODCS carried ``required`` *explicitly* so the export side can
    # reproduce an explicit ``required: false`` verbatim (a fresh FLUID export
    # always writes ``required``, so a re-export must too — see to_odcs).
    required_explicit = False
    if "required" in prop:
        fld["required"] = bool(prop["required"])
        required_explicit = True
    elif "isNullable" in prop:
        fld["required"] = not bool(prop["isNullable"])
        required_explicit = True
    else:
        fld["required"] = False

    # Preserve original tags verbatim (primaryKey lives in the pass-through, not in tags)
    if prop.get("tags"):
        fld["tags"] = list(prop["tags"])

    # Property-level quality preserved verbatim so export reproduces it exactly.
    # An empty list is meaningful here: it signals "original had no quality field
    # — do NOT auto-generate one on re-export".
    if "quality" in prop and isinstance(prop["quality"], list):
        fld["quality"] = list(prop["quality"])
    else:
        # Pass-through marker: "imported with no quality block".
        fld["quality"] = []

    # Field-level pass-through bucket — also marks the field as ODCS-sourced
    # so the export side knows to stay loss-less (no auto-defaults).
    pt = field_passthrough(fld)
    pt["imported"] = True
    if recursive:
        # The nested properties are rebuilt from FLUID's own type on export, so the lineage
        # an ODCS document states on them is kept here and put back (``_apply_nested_lineage``).
        nested = _nested_lineage(prop)
        if nested:
            pt["nested_lineage"] = nested
    if required_explicit:
        pt["required_present"] = True
    if prop.get("primaryKey"):
        pt["primary_key"] = True
    pt.update(
        {dst: prop[src] for src, dst in _FIELD_PASSTHROUGH if src in prop and src not in consumed}
    )
    if not pt:
        fld.pop("odcs_passthrough", None)
    return fld


#: ODCS property fields kept verbatim in a FLUID column's pass-through, as ``(ODCS, bucket key)``.
#: ``businessName`` is deliberately absent: it is mapped to the first-class FLUID column field.
#: Storing it here as well would let the two copies drift, and the pass-through (which export
#: reads first) would win, silently republishing a stale business name after someone edited
#: the contract. Property lineage is kept as written: FLUID derives it from a build's stream
#: mapping on export, and an imported contract carries no build.
_FIELD_PASSTHROUGH = (
    ("physicalType", "physical_type"),
    ("physicalName", "physical_name"),
    ("unique", "unique"),
    ("partitioned", "partitioned"),
    ("partitionKeyPosition", "partition_key_position"),
    ("primaryKeyPosition", "primary_key_position"),
    ("logicalTypeOptions", "logical_type_options"),
    ("examples", "examples"),
    ("relationships", "relationships"),
    ("synonyms", "synonyms"),
    ("encryptedName", "encrypted_name"),
    ("criticalDataElement", "critical_data_element"),
    ("authoritativeDefinitions", "authoritative_definitions"),
    ("customProperties", "custom_properties"),
    ("transformSourceObjects", "transform_source_objects"),
    ("transformLogic", "transform_logic"),
    ("transformDescription", "transform_description"),
)


def _read_native_slots(prop: Mapping[str, Any], fld: Dict[str, Any]) -> frozenset[str]:
    """Read ``classification`` and the native label slots of ``prop`` into ``fld``.

    FLUID's ``sensitivity`` is ODCS's ``classification`` in FLUID's own vocabulary; any other
    classification stays in the pass-through. Returns the ODCS fields that now have their home in
    the FLUID column, which the pass-through must not keep a second copy of: the two would drift,
    and the pass-through wins on export.
    """
    classification = prop.get("classification")
    if isinstance(classification, str) and classification in _sensitivity_levels():
        fld["sensitivity"] = classification
    elif classification:
        fld["classification"] = classification
    labels = _native_labels(prop)
    if labels:
        fld["labels"] = labels
    return frozenset(src for src, label in _SLOT_LABEL.items() if label in labels)


# ----- native slots of FLUID column labels ----------------------------------
#
# Three FLUID column labels have an ODCS property field of their own: ``example`` is
# ``examples``, ``references`` is a foreign-key ``relationships`` entry and, from 3.2.0,
# ``synonyms`` is ``synonyms``. A label is written there, and an ODCS value is read back
# into the label, only in the one shape the two sides share exactly (one string example,
# one foreign key with only ``type`` and ``to``, one synonym with only ``synonym``), so an
# import followed by an export gives the document back unchanged. Any other shape stays
# where it was: a FLUID label rides in ``fluidExtras``, an ODCS value in the pass-through.

#: The label each ODCS property field is read into.
_SLOT_LABEL = {"examples": "example", "relationships": "references", "synonyms": "synonyms"}


def _native_labels(prop: Mapping[str, Any]) -> Dict[str, str]:
    """The FLUID labels an ODCS property's native fields hold, in the shared shape only."""
    labels: Dict[str, str] = {}
    examples = prop.get("examples")
    if isinstance(examples, list) and len(examples) == 1 and isinstance(examples[0], str):
        labels["example"] = examples[0]
    relationships = prop.get("relationships")
    if (
        isinstance(relationships, list)
        and len(relationships) == 1
        and isinstance(relationships[0], Mapping)
        and set(relationships[0]) == {"type", "to"}
        and relationships[0]["type"] == "foreignKey"
        and isinstance(relationships[0]["to"], str)
    ):
        labels["references"] = relationships[0]["to"]
    synonyms = prop.get("synonyms")
    if (
        isinstance(synonyms, list)
        and len(synonyms) == 1
        and isinstance(synonyms[0], Mapping)
        and set(synonyms[0]) == {"synonym"}
        and isinstance(synonyms[0]["synonym"], str)
    ):
        labels["synonyms"] = synonyms[0]["synonym"]
    return labels


@functools.lru_cache(maxsize=None)
def _reference_patterns(version: str) -> Tuple["re.Pattern[str]", ...]:
    """The patterns a property relationship's ``to`` must match in ``version``, read from its
    vendored schema: 3.1.0's shorthand is ``table.column`` only, 3.2.0's takes more parts."""
    from ..validation import load_schema

    defs = (load_schema(version) or {}).get("$defs") or {}
    return tuple(
        re.compile(defs[name]["pattern"])
        for name in ("ShorthandReference", "FullyQualifiedReference")
        if isinstance(defs.get(name), Mapping) and isinstance(defs[name].get("pattern"), str)
    )


@functools.lru_cache(maxsize=1)
def _sensitivity_levels() -> frozenset[str]:
    """FLUID's ``sensitivityLevel`` vocabulary, from the newest bundled schema."""
    from fluid_build.schema_manager import FluidSchemaManager

    manager = FluidSchemaManager()
    schema = manager.get_schema(manager.latest_bundled_version()) or {}
    level = (schema.get("$defs") or {}).get("sensitivityLevel") or {}
    return frozenset(v for v in level.get("enum") or () if isinstance(v, str))


def _publishable_text(value: Any) -> bool:
    """Whether ``value`` is a string a published document may carry in a native field."""
    from fluid_build.providers._export_safety import publishable

    return isinstance(value, str) and publishable(value)


def _publishable_location_text(value: str) -> bool:
    """Whether ``value``, read from a binding's ``location``, may name an object in a published
    document: it holds no credential and does not start with ``user:password@``."""
    from fluid_build.providers._export_safety import holds_location_userinfo

    return _publishable_text(value) and not holds_location_userinfo(value)


def _classification(fld: Mapping[str, Any]) -> Optional[str]:
    """The column's ODCS ``classification``: its ``sensitivity``, FLUID's word for it.

    A ``classification`` outside FLUID's vocabulary only arrives with an imported document (in
    the pass-through), and the author's own ``sensitivity`` wins over it.
    """
    sensitivity, classification = fld.get("sensitivity"), fld.get("classification")
    if isinstance(sensitivity, str):
        return sensitivity
    return classification or None


def _add_label_slots(
    prop: Dict[str, Any], fld: Mapping[str, Any], pt: Mapping[str, Any], version: str
) -> None:
    """Write the column labels that have an ODCS field into it, unless the property already
    carries that field (an imported document's own value, which the round trip keeps).

    ``synonyms`` exists from 3.2.0: an imported 3.2.0 document's own list is written only at a
    version that has the field.
    """
    if "synonyms" in pt and at_least(version, "v3.2.0"):
        prop["synonyms"] = pt["synonyms"]
    labels = fld.get("labels")
    if not isinstance(labels, Mapping):
        return
    example = labels.get("example")
    if _publishable_text(example) and "examples" not in prop:
        prop["examples"] = [example]
    reference = labels.get("references")
    if (
        _publishable_text(reference)
        and "relationships" not in prop
        # ``fullmatch``: the schema's ``$`` also matches before a trailing newline.
        and any(p.fullmatch(reference) for p in _reference_patterns(version))
    ):
        prop["relationships"] = [{"type": "foreignKey", "to": reference}]
    synonym = labels.get("synonyms")
    if _publishable_text(synonym) and "synonyms" not in prop and at_least(version, "v3.2.0"):
        prop["synonyms"] = [{"synonym": synonym}]


def _add_regex_pattern(prop: Dict[str, Any], fld: Mapping[str, Any]) -> None:
    """A string column's one ``regex`` validation rule as ``logicalTypeOptions.pattern``.

    Several regex rules name no single pattern, so none is written; a column with an
    ``identifierFormat`` gets its pattern from that declaration (:mod:`.data_rules`).
    The rule's ODCS quality check is written as before.
    """
    if prop.get("logicalType") != "string" or "identifierFormat" in fld:
        return
    declared = fld.get("validationRules")
    rules = [
        r
        for r in (declared if isinstance(declared, list) else [])
        if isinstance(r, Mapping) and r.get("type") == "regex"
    ]
    if len(rules) != 1 or not isinstance(rules[0].get("constraint"), str):
        return
    existing = prop.get("logicalTypeOptions")
    if existing is not None and not isinstance(existing, Mapping):
        return  # an imported document's own value, which is not options to add a pattern to
    options = dict(existing or {})
    if "pattern" in options:
        return
    options["pattern"] = rules[0]["constraint"]
    prop["logicalTypeOptions"] = options


def regex_pattern(fld: Mapping[str, Any]) -> Optional[str]:
    """The pattern :func:`_add_regex_pattern` writes for ``fld``, if it writes one."""
    probe: Dict[str, Any] = {"logicalType": "string"}
    _add_regex_pattern(probe, fld)
    pattern = (probe.get("logicalTypeOptions") or {}).get("pattern")
    return pattern if isinstance(pattern, str) else None


# ----- FLUID → ODCS --------------------------------------------------------


def to_odcs(ctx: ExportCtx) -> None:
    """Emit ``odcs.schema`` from FLUID exposes.

    Always emits an array — required by the ODCS v3.1.0 schema.
    """
    ctx.odcs["schema"] = list(
        _extract_schema(
            ctx.fluid,
            include_quality=ctx.options.get("include_quality_checks", True),
            version=ctx.options.get("odcs_version") or DEFAULT_VERSION,
            native=ctx.options.setdefault("native_from_fluid", set()),
        )
    )


#: The expose pass-through keys written as they were read, and the schema object key of each.
_SCHEMA_OBJECT_PASSTHROUGH = (
    ("business_name", "businessName"),
    ("data_granularity", "dataGranularityDescription"),
    ("tags", "tags"),
    ("relationships", "relationships"),
    ("object_quality", "quality"),
    ("authoritative_definitions", "authoritativeDefinitions"),
    ("custom_properties", "customProperties"),
)


def _extract_schema(
    fluid: Mapping[str, Any],
    include_quality: bool = True,
    version: str = DEFAULT_VERSION,
    native: Optional[Set[str]] = None,
) -> List[Dict[str, Any]]:
    """The schema objects of ``fluid``'s exposes. ``native`` collects the native fields whose
    content FLUID wrote from its own state (``context`` when each one written is an expose's
    ``ai-instructions`` and none is an imported document's own)."""
    odcs_schema: List[Dict[str, Any]] = []
    derived_context = foreign_context = 0
    for expose in fluid.get("exposes") or []:
        if not isinstance(expose, Mapping):
            continue
        columns = _expose_columns(expose)
        if not columns:
            continue
        schema_object = _schema_object(fluid, expose, columns, include_quality, version)
        if schema_object is None:
            continue
        if "context" in schema_object:
            if "context" in get_expose_passthrough(expose):
                foreign_context += 1
            else:
                derived_context += 1
        odcs_schema.append(schema_object)
    if native is not None and derived_context and not foreign_context:
        native.add("context")
    return odcs_schema


def _expose_columns(expose: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    """The field list of an expose: FLUID 0.7.1 puts it at ``expose.contract.schema``, 0.5.7 at
    ``expose.schema.fields``."""
    contract = expose.get("contract")
    if isinstance(contract, Mapping) and isinstance(contract.get("schema"), list):
        return contract["schema"]
    schema_obj = expose.get("schema")
    if isinstance(schema_obj, Mapping) and isinstance(schema_obj.get("fields"), list):
        return schema_obj["fields"]
    return []


def _schema_object(
    fluid: Mapping[str, Any],
    expose: Mapping[str, Any],
    columns: List[Mapping[str, Any]],
    include_quality: bool,
    version: str,
) -> Optional[Dict[str, Any]]:
    """The ODCS schema object of one expose, or ``None`` when none of its fields is a mapping."""
    provider = _expose_provider(expose)
    dialect = _rule_dialect(expose)
    properties = [
        _field_to_property(
            fld, provider, include_quality, dialect, version, fluid.get("fluidVersion")
        )
        for fld in columns
        if isinstance(fld, Mapping)
    ]
    if not properties:
        return None

    expose_id = expose.get("exposeId") or expose.get("id") or "dataset"
    grain = _add_stream_lineage(fluid, expose_id, columns, properties)
    pt = get_expose_passthrough(expose)

    physical_type = pt.get("physical_type") or _platform_to_physical_type(provider)
    schema_object: Dict[str, Any] = {
        "name": expose_id,
        "logicalType": "object",
        "physicalType": physical_type,
        "properties": properties,
    }
    _describe_schema_object(schema_object, expose, pt, grain, version)
    return schema_object


def _describe_schema_object(
    schema_object: Dict[str, Any],
    expose: Mapping[str, Any],
    pt: Mapping[str, Any],
    grain: Optional[str],
    version: str,
) -> None:
    """Add what an expose says about its object: the real name, the description, the row grain,
    the pass-through extras and the ``context``."""
    # ODCS ``physicalName`` is the real object name in the source system —
    # the piece that, with servers[].{account,database,schema}, lets a
    # consumer address the table. ``name`` is the logical exposeId, which on
    # Snowflake is not interchangeable with the (case-sensitive) object name.
    physical_name = pt.get("physical_name") or _binding_object_name(expose)
    if physical_name:
        schema_object["physicalName"] = physical_name
    text = description_text(expose.get("description"))
    if text:
        schema_object["description"] = text
    if grain:
        schema_object["dataGranularityDescription"] = grain

    for src, dst in _SCHEMA_OBJECT_PASSTHROUGH:
        if src in pt:
            schema_object[dst] = pt[src]
    context = _expose_context(expose, pt, version)
    if context is not None:
        schema_object["context"] = context


def _expose_context(
    expose: Mapping[str, Any], pt: Mapping[str, Any], version: str
) -> Optional[Any]:
    """The schema object's ``context`` (ODCS 3.2.0): an imported document's own, else the
    expose's ``ai-instructions`` semantics label as ``instructions``. ``None`` before 3.2.0,
    which has no such field (the label then rides in ``fluidExtras``)."""
    if not at_least(version, "v3.2.0"):
        return None
    if "context" in pt:
        return pt["context"]
    semantics = expose.get("semantics")
    labels = semantics.get("labels") if isinstance(semantics, Mapping) else None
    text = labels.get(AI_INSTRUCTIONS_LABEL) if isinstance(labels, Mapping) else None
    return {"instructions": text} if _publishable_text(text) and text else None


def _add_stream_lineage(
    fluid: Mapping[str, Any],
    expose_id: Any,
    columns: List[Mapping[str, Any]],
    properties: List[Dict[str, Any]],
) -> Optional[str]:
    """Mark each property read from a build's ``properties.stream`` with its source.

    ODCS v3's property lineage: the topic as ``transformSourceObjects`` and the path the
    column (or a nested field mapped on its own) is read from as ``transformLogic``.
    Returns the row grain an explode sets, for ``dataGranularityDescription``.
    """
    builds = [
        build
        for build in fluid.get("builds") or []
        if isinstance(build, Mapping)
        and expose_id in (build.get("outputs") or [])
        and isinstance(build.get("properties"), Mapping)
    ]
    if len(builds) != 1:
        return None
    lineage = _stream_lineage(builds[0]["properties"], columns)
    if lineage is None:
        return None
    topic, paths, grain = lineage

    def mark(prefix: str, props: List[Dict[str, Any]]) -> None:
        for prop in props:
            name = f"{prefix}{prop.get('name')}"
            if name in paths:
                prop["transformSourceObjects"] = [topic]
                prop["transformLogic"] = paths[name]
            elif isinstance(prop.get("properties"), list):
                mark(name + ".", prop["properties"])

    mark("", properties)
    return grain


def _stream_lineage(
    properties: Mapping[str, Any], target: Sequence[Any]
) -> tuple[str, dict[str, str], str | None] | None:
    """Where each output column, and each nested field mapped on its own, is read from.

    For catalogs (ODCS ``transformSourceObjects``/``transformLogic``): the stream's topic,
    ``{output path: source path}`` and the row grain an explode sets. It describes the
    contract and does not compile it, so `fluid validate` still reports a mapping that
    cannot be compiled; a build that runs its own SQL has no lineage to report.
    """
    stream = properties.get("stream")
    mapping = properties.get("mapping") or {}
    if properties.get("sql") is not None or not isinstance(stream, Mapping):
        return None
    topic = stream.get("topic")
    if not isinstance(topic, str) or not isinstance(mapping, Mapping):
        return None
    overrides = {
        entry["name"]: entry["from"]
        for entry in mapping.get("columns") or []
        if isinstance(entry, Mapping)
        and isinstance(entry.get("name"), str)
        and isinstance(entry.get("from"), str)
    }
    paths: dict[str, str] = {}

    def walk(prefix: str, fields: Any) -> None:
        for field in fields if isinstance(fields, list) else []:
            if not isinstance(field, Mapping) or not isinstance(field.get("name"), str):
                continue
            name = prefix + field["name"]
            if name in overrides:
                paths[name] = overrides[name]
            elif any(key.startswith(name + ".") for key in overrides):
                walk(name + ".", field.get("fields"))
            else:
                paths[name] = name

    walk("", target)
    explode = mapping.get("explode")
    grain = None
    if isinstance(explode, Mapping) and isinstance(explode.get("path"), str):
        grain = f"One row per element of {explode['path']} in each record of topic {topic}"
    return topic, paths, grain


def _expose_provider(expose: Mapping[str, Any]) -> Optional[str]:
    binding = expose.get("binding")
    if isinstance(binding, Mapping):
        prov = binding.get("platform") or binding.get("provider")
        if prov:
            return prov
    return expose.get("provider")


def _rule_dialect(expose: Mapping[str, Any]) -> Optional[str]:
    """The SQL dialect a generated quality query of this expose is written in, if any."""
    from fluid_build.data_rules._compile import platform_dialect

    return platform_dialect(expose)[0]


def _platform_to_physical_type(provider: Optional[str]) -> str:
    if not provider:
        return "table"
    p = provider.lower()
    if p == "kafka":
        return "topic"
    return "table"


def _binding_object_name(expose: Mapping[str, Any]) -> Optional[str]:
    """The real object name the expose binds to, from ``binding.location``."""
    binding = expose.get("binding")
    if not isinstance(binding, Mapping):
        return None
    location = binding.get("location")
    if not isinstance(location, Mapping):
        return None
    for key in ("table", "topic", "path", "stream"):
        value = location.get(key)
        # What is published as the object's name is held to what a server may copy from the
        # binding: no credential-named placeholder, no URL userinfo, no user and password.
        if value and _publishable_location_text(str(value)):
            return str(value)
    return None


def _field_to_property(
    fld: Mapping[str, Any],
    provider: Optional[str],
    include_quality: bool = True,
    dialect: Optional[str] = None,
    version: str = DEFAULT_VERSION,
    fluid_version: Any = None,
) -> Dict[str, Any]:
    prop: Dict[str, Any] = {
        "name": fld.get("name", "unknown"),
        "logicalType": fluid_to_logical(fld.get("type", "string")),
    }

    pt = get_field_passthrough(fld)
    is_imported = bool(pt.get("imported"))

    # physicalType:
    #   - pass-through wins (verbatim round-trip),
    #   - fresh-FLUID export synthesises from provider context,
    #   - imported-without-physicalType skips emission so round-trip is lossless.
    if pt.get("physical_type"):
        prop["physicalType"] = pt["physical_type"]
    elif provider and not is_imported:
        phys = fluid_to_physical(fld.get("type", "string"), provider)
        if phys:
            prop["physicalType"] = phys
        # A physical type whose name cannot carry its own parameters needs them
        # somewhere: an Avro decimal is ``bytes`` + logicalType ``decimal`` +
        # precision + scale, and physicalType is a bare string. Only written on
        # a fresh export — an imported field reproduces the source document's
        # own ``customProperties`` verbatim through the pass-through loop below,
        # which must stay the round-trip fixed point.
        if "custom_properties" not in pt:
            custom = physical_type_custom_properties(fld.get("type", "string"), provider)
            if custom:
                prop["customProperties"] = custom

    # logicalTypeOptions: ODCS keeps the type *parameters* here because
    # logicalType is a nine-value enum with nowhere to put precision/scale/
    # length. Without this a `decimal(18,4)` money column and a `decimal(38,0)`
    # key are indistinguishable in the published contract.
    if "logical_type_options" not in pt:
        options = logical_type_options(fld.get("type", "string"))
        if options:
            prop["logicalTypeOptions"] = options

    text = description_text(fld.get("description"))
    if text:
        prop["description"] = text

    # required: ODCS default is False. Emit True whenever the field is
    # required. Otherwise emit an explicit ``required: false`` in two cases so
    # export stays a round-trip fixed point:
    #   - fresh FLUID exports always write it (downstream consumers expect it);
    #   - imported fields whose source ODCS carried ``required`` explicitly
    #     (``required_present``) reproduce it verbatim — a FLUID-emitted ODCS
    #     always has ``required``, so its re-export must too.
    if fld.get("required"):
        prop["required"] = True
    elif not is_imported or pt.get("required_present"):
        prop["required"] = False

    classification = _classification(fld)
    if classification:
        prop["classification"] = classification
    # First-class on both sides. Written before the pass-through loop below so
    # a legacy ``business_name`` bucket (contracts exported by a build that
    # stored it there) still wins, but a hand-written FLUID column no longer
    # loses its businessName on the way out.
    if fld.get("businessName"):
        prop["businessName"] = fld["businessName"]
    if fld.get("tags"):
        prop["tags"] = list(fld["tags"])

    # Property-level quality: delegated to mappers.quality.to_odcs_property
    # which reads field.quality and synthesises auto-checks when needed.
    #
    # ``include_quality`` is the provider's ``include_quality_checks``
    # (ODCS_INCLUDE_QUALITY / ``fluid generate standard --no-quality``), threaded
    # down from ``to_odcs`` the same way ``provider`` is. The call used to be
    # unconditional, so the switch suppressed only the contract-level block and
    # the declared-quality pass in the quality mapper: a user who turned quality
    # off still got a derived not-null rule on every required column and a
    # uniqueness rule on every primary key. Off now means off everywhere.
    if include_quality:
        from . import quality as quality_mapper  # local import to avoid cycle

        qchecks = quality_mapper.to_odcs_property(fld, dialect, fluid_version)
        if qchecks:
            prop["quality"] = qchecks

    # Pass-through extras (excluding physical_type which was applied above)
    for src, dst in (
        ("physical_name", "physicalName"),
        ("business_name", "businessName"),
        ("unique", "unique"),
        ("partitioned", "partitioned"),
        ("partition_key_position", "partitionKeyPosition"),
        ("primary_key_position", "primaryKeyPosition"),
        ("logical_type_options", "logicalTypeOptions"),
        ("examples", "examples"),
        ("relationships", "relationships"),
        ("encrypted_name", "encryptedName"),
        ("critical_data_element", "criticalDataElement"),
        ("authoritative_definitions", "authoritativeDefinitions"),
        ("custom_properties", "customProperties"),
        ("transform_source_objects", "transformSourceObjects"),
        ("transform_logic", "transformLogic"),
        ("transform_description", "transformDescription"),
    ):
        if src in pt:
            prop[dst] = pt[src]

    _add_label_slots(prop, fld, pt, version)
    _add_regex_pattern(prop, fld)

    # primaryKey: prefer the verbatim pass-through, else infer from FLUID tag
    if pt.get("primary_key"):
        prop["primaryKey"] = True
    elif fld.get("tags") and any(t in ("primary-key", "primaryKey") for t in fld["tags"]):
        prop["primaryKey"] = True

    _add_canonical_type(prop, fld, provider, include_quality, version, fluid_version)
    return prop


#: The property lineage fields of ODCS v3 (``transformSourceObjects`` and the rest).
_LINEAGE_FIELDS = ("transformSourceObjects", "transformLogic", "transformDescription")


def _nested_children(node: Mapping[str, Any], prefix: str) -> List[Tuple[str, Mapping[str, Any]]]:
    """``(dotted path, property)`` of each property directly inside ``node``: the fields of a
    struct (``properties``) and the element of an array (``items``)."""
    children: List[Tuple[str, Mapping[str, Any]]] = []
    for child in node.get("properties") or []:
        if isinstance(child, Mapping) and isinstance(child.get("name"), str):
            children.append((prefix + child["name"], child))
    items = node.get("items")
    if isinstance(items, Mapping) and isinstance(items.get("name"), str):
        children.append((prefix + items["name"], items))
    return children


def _nested_lineage(prop: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    """The lineage fields an ODCS property states on the properties nested in it, by path."""
    found: Dict[str, Dict[str, Any]] = {}

    def walk(node: Mapping[str, Any], prefix: str) -> None:
        for path, child in _nested_children(node, prefix):
            kept = {key: copy.deepcopy(child[key]) for key in _LINEAGE_FIELDS if key in child}
            if kept:
                found[path] = kept
            walk(child, path + ".")

    walk(prop, "")
    return found


def _apply_nested_lineage(prop: Dict[str, Any], lineage: Any) -> None:
    """Put back the nested lineage :func:`_nested_lineage` kept, on the rebuilt properties."""
    if not isinstance(lineage, Mapping) or not lineage:
        return

    def walk(node: Mapping[str, Any], prefix: str) -> None:
        for path, child in _nested_children(node, prefix):
            stated = lineage.get(path)
            if isinstance(stated, Mapping) and isinstance(child, dict):
                for key, value in stated.items():
                    child.setdefault(key, copy.deepcopy(value))
            walk(child, path + ".")

    walk(prop, "")


def _add_canonical_type(
    prop: Dict[str, Any],
    fld: Mapping[str, Any],
    provider: Optional[str],
    include_quality: bool,
    version: str = DEFAULT_VERSION,
    fluid_version: Any = None,
) -> None:
    """Add the native ODCS tree and the canonical FLUID type of a nested column.

    A scalar column exports as it always has, whatever its type: ``fluid.recursiveType``
    is for nested types, which ODCS cannot hold as FLUID declares them.
    """
    if not {"fields", "element", "key", "value"} & fld.keys():
        return
    from fluid_build.streaming.types import parse_type

    dtype = parse_type(fld, path=str(fld.get("name")))
    if dtype.kind == "struct":
        prop["properties"] = [
            _field_to_property(
                child, provider, include_quality, version=version, fluid_version=fluid_version
            )
            for child in fld["fields"]
        ]
    elif dtype.kind == "array":
        prop["items"] = _field_to_property(
            {"name": "element", **fld["element"]},
            provider,
            include_quality,
            version=version,
            fluid_version=fluid_version,
        )
    _apply_nested_lineage(prop, get_field_passthrough(fld).get("nested_lineage"))
    # ODCS has native object/array trees, but no typed-map/key nullability
    # model. Preserve the canonical FLUID type alongside that native view.
    extension = {
        "property": "fluid.recursiveType",
        "value": copy.deepcopy(
            {
                key: value
                for key, value in fld.items()
                if key in {"type", "fields", "element", "key", "value"}
            }
        ),
    }
    custom = [
        item
        for item in prop.get("customProperties") or []
        if item.get("property") != "fluid.recursiveType"
    ]
    prop["customProperties"] = [*custom, extension]
