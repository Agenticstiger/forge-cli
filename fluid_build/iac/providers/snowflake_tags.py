# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A contract's labels, classification and lineage as Snowflake object tags.

The OpenTofu emitter writes one ``snowflake_tag`` per tag name and associates it with every
table, view, task, stream and isolated warehouse the module creates. This module plans the
tags, so the emitter, the import list, ``fluid validate``, the plan notice and ``fluid verify``
all read one answer.

The keys follow the Databricks emitter's tags on Unity Catalog (``_uc_tags``, ``_product_tags``
and ``_claim_tags`` in ``iac/providers/databricks.py``, on the shared
``iac/governance_labels.py``), upper-cased as Snowflake names tags: the name, layer, type, owner
team and version keys are the same. ``fluid_contract_version``, ``fluid_managed_by`` and
``fluid_tags`` are Snowflake's own. Each object carries:

* the cost-attribution keys (``attribution.keys``), as before;
* the product's own tags: ``fluid_product_name``, ``fluid_layer``, ``fluid_product_type``,
  ``fluid_owner_team``, ``fluid_version`` (the contract's ``fluidVersion``),
  ``fluid_contract_version`` (its ``version``) and ``fluid_managed_by``;
* the contract's governance labels (its ``labels``, and the classification, jurisdiction,
  regulatory framework and residency it declares);
* ``fluid_tags``: the contract's ``tags``, sorted, comma separated.

An expose's own labels, ``policy.classification``, ``version`` (``fluid_product_version``) and
``tags`` go on its table or view only. A field the contract does not state makes no tag. A
value is kept as written, less surrounding whitespace, never cut: two labels that meet at one
tag name, a label that meets a tag the module writes, a value over 256 characters and more
than 50 tags on one object are refused, with what to change.

Association resources follow the provider's ``snowflake_tag_association`` (one tag, a value,
an object type and the objects it is set on; the value and the objects update in place, the
type and the tag force a new resource). The cost-attribution keys keep the grouped
associations they have always had, one per tag and object type, so a product that already
applied them sees no change. Every other tag has one association per object, so a new value
is one in-place change and no object moves between groups.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from ...attribution import keys as attribution_keys
from ...attribution.keys import tags_for
from ..base import UnsupportedBindingError
from ..governance_labels import governance_labels
from ..importer import ImportBlock
from ..naming import safe_ident, tofu_ref, unique_ident
from ..packaging import ContainerDecision, PackagingError, resolve_packaging
from ..provider_match import is_cloud
from .snowflake_platform import is_snowflake_cataloged, is_snowflake_iceberg

_LOG = logging.getLogger(__name__)

#: A Snowflake tag value holds at most this many characters.
MAX_TAG_VALUE = attribution_keys.SNOWFLAKE_VALUE_MAX
#: A Snowflake object holds at most this many tags.
MAX_TAGS_PER_OBJECT = 50

_PRODUCT_FIELDS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("fluid_product_name", ("name",)),
    ("fluid_layer", ("metadata", "layer")),
    ("fluid_product_type", ("metadata", "productType")),
    ("fluid_owner_team", ("metadata", "owner", "team")),
    ("fluid_version", ("fluidVersion",)),
    ("fluid_contract_version", ("version",)),
)
_KEY_MANAGED_BY = "fluid_managed_by"
_VALUE_MANAGED_BY = "forge"
_KEY_EXPOSE_VERSION = "fluid_product_version"
_KEY_TAGS = "fluid_tags"
#: The tags ``governance_labels`` writes besides the contract's own labels.
_GOVERNANCE_KEYS = (
    "fluid_classification",
    "fluid_jurisdiction",
    "fluid_regulation",
    "fluid_residency",
)

#: What a person may set on a tag object by hand, so a re-apply leaves it alone: the values a
#: tag may take, its comment, the masking policies on it, and how it propagates.
_IGNORED_ON_A_TAG: Tuple[str, ...] = (
    "allowed_values",
    "ordered_allowed_values",
    "comment",
    "masking_policies",
    "propagate",
    "on_conflict",
)


def _name(key: str) -> str:
    return attribution_keys.snowflake_tag_name(key)


def tag_key(cid: str, name: str) -> str:
    """The address of the ``snowflake_tag`` named ``name``. ``unique_ident`` adds a digest when
    folding changes the text, so ``TEAM`` and ``TEAM_`` never meet at one address (the
    cost-attribution keys need none and keep the address they have always had)."""
    return unique_ident(f"{cid}_tag_{name.lower()}")


def _module_tag_names() -> frozenset[str]:
    """Every tag name the module writes, whether or not this contract sets it."""
    keys = [
        *attribution_keys.CANONICAL_KEYS,
        *(
            spelling.key
            for spelling in attribution_keys.LEGACY_SPELLINGS
            if spelling.cloud == "snowflake"
        ),
        *(key for key, _path in _PRODUCT_FIELDS),
        _KEY_MANAGED_BY,
        _KEY_EXPOSE_VERSION,
        _KEY_TAGS,
        *_GOVERNANCE_KEYS,
    ]
    return frozenset(_name(key) for key in keys)


# ---------------------------------------------------------------------------- refusals


@dataclass(frozen=True)
class _Finding:
    kind: str
    identity: Tuple[Any, ...]
    message: str
    remediation: str


def _refusal_of(findings: Sequence[_Finding]) -> Optional[UnsupportedBindingError]:
    """One refusal for ``findings``: the first, naming the rest in its message."""
    if not findings:
        return None
    first, rest = findings[0], findings[1:]
    message = first.message
    if rest:
        message += f" {len(rest)} more tag problem(s): " + " ".join(f.message for f in rest)
    remediation = tuple(dict.fromkeys(f.remediation for f in findings))
    return UnsupportedBindingError(first.kind, message, remediation)


def _once(findings: Iterable[_Finding]) -> List[_Finding]:
    seen: set[Tuple[Any, ...]] = set()
    out: List[_Finding] = []
    for finding in findings:
        identity = (finding.kind, finding.identity)
        if identity not in seen:
            seen.add(identity)
            out.append(finding)
    return out


# ---------------------------------------------------------------------------- the tags


def _text(raw: Any) -> str:
    """A contract value as written, less surrounding whitespace; ``""`` for none."""
    if raw is None or isinstance(raw, (Mapping, list)):
        return ""
    if isinstance(raw, bool):
        return "true" if raw else "false"
    try:
        return str(raw).strip()
    except (ValueError, RecursionError):  # an integer too long to print
        return ""


def _lookup(document: Mapping[str, Any], path: Tuple[str, ...]) -> Any:
    value: Any = document
    for part in path:
        value = value.get(part) if isinstance(value, Mapping) else None
    return value


def _label(raw_key: Any, raw_value: Any) -> Optional[Tuple[str, str]]:
    """``(tag name, value)`` of one label, or ``None`` when it makes no tag.

    ``governance_labels`` coerces the key; each ``-`` then reads as ``_``.
    """
    one = governance_labels({"labels": {raw_key: raw_value}}, {}, limit=None, verbatim_values=True)
    for key, value in one.items():
        return _name(key.replace("-", "_")), value
    return None


def _key_fits(raw_key: Any) -> bool:
    """Whether a label key becomes a tag name without losing characters: at most 63 characters
    (the length the shared label rules keep) and ASCII only."""
    text = str(raw_key)
    return len(text) <= 63 and text.isascii()


def _tags_list(*sources: Any) -> str:
    names: set[str] = set()
    for source in sources:
        if isinstance(source, (list, tuple)):
            names.update(_text(item) for item in source)
    names.discard("")
    return ",".join(sorted(names))


def _label_problem(raw_key: Any, raw_value: Any, where: str) -> Optional[_Finding]:
    """Why one label cannot become a tag, or ``None``."""
    label = str(raw_key)
    if not _key_fits(raw_key):
        return _Finding(
            "snowflake-tag-key-invalid",
            (label,),
            f"{where}: the label key {label!r} cannot become a Snowflake tag name without losing "
            "characters (it is longer than 63 characters or holds a character outside ASCII).",
            "Rename the label with ASCII letters, digits, '_' and '-', at most 63.",
        )
    if isinstance(raw_value, (Mapping, list, tuple, set)):
        return _Finding(
            "snowflake-tag-value-invalid",
            (label,),
            f"{where}: the label {label!r} is not text, and a Snowflake tag value is one string.",
            f"Write the value of the label {label!r} as a string.",
        )
    return None


def _label_tags(
    contract: Mapping[str, Any], expose: Mapping[str, Any], where: str, found: List[_Finding]
) -> Dict[str, str]:
    """The user's own labels as tags: the contract's, then the expose's. A label that cannot
    become a tag, or meets another label or a tag the module writes, is a finding."""
    reserved = _module_tag_names()
    labels: Dict[str, str] = {}
    source: Dict[str, Any] = {}
    for level in (contract.get("labels"), expose.get("labels")):
        if not isinstance(level, Mapping):
            continue
        for raw_key, raw_value in level.items():
            problem = _label_problem(raw_key, raw_value, where)
            if problem is None:
                try:
                    one = _label(raw_key, raw_value)
                except (ValueError, RecursionError):  # a value too large to print
                    problem = _Finding(
                        "snowflake-tag-value-invalid",
                        (str(raw_key),),
                        f"{where}: the label {str(raw_key)!r} holds a value that cannot be "
                        "written as text.",
                        f"Write the value of the label {str(raw_key)!r} as a short string.",
                    )
            if problem is not None:
                found.append(problem)
                continue
            if one is None:
                continue
            name, value = one
            earlier = source.get(name)
            if earlier is not None and earlier != raw_key:
                found.append(
                    _Finding(
                        "snowflake-tag-collision",
                        (name, "labels"),
                        f"{where}: the labels {str(earlier)!r} and {str(raw_key)!r} both become "
                        f"the Snowflake tag {name}, and one would silently replace the other.",
                        "Rename one label so the two differ once upper-cased, with '-' read as '_'.",
                    )
                )
            if name in reserved:
                found.append(
                    _Finding(
                        "snowflake-tag-collision",
                        (name, "module"),
                        f"{where}: the label {str(raw_key)!r} becomes the Snowflake tag {name}, "
                        "which forge sets itself from the contract.",
                        f"Rename the label; forge writes {name} on its own.",
                    )
                )
            source[name] = raw_key
            labels[name] = value
    return labels


def _limit_findings(tags: Mapping[str, str], where: str) -> List[_Finding]:
    """Values over what a tag holds, and more tags than an object holds."""
    found = [
        _Finding(
            "snowflake-tag-value-too-long",
            (name,),
            f"{where}: the value of the Snowflake tag {name} is {len(value)} characters, "
            f"and a tag value holds at most {MAX_TAG_VALUE}, so it would be cut.",
            f"Shorten it to {MAX_TAG_VALUE} characters or fewer.",
        )
        for name, value in sorted(tags.items())
        if len(value) > MAX_TAG_VALUE
    ]
    # The environment key counts even where no environment is chosen yet (``fluid validate``),
    # so validate and apply agree on the count.
    counted = set(tags) | {_name(attribution_keys.KEY_ENV)}
    if len(counted) > MAX_TAGS_PER_OBJECT:
        found.append(
            _Finding(
                "snowflake-tags-too-many",
                (),  # one report: the product's objects count first, an expose's repeat them
                f"{where} would carry {len(counted)} tags, and a Snowflake object holds at most "
                f"{MAX_TAGS_PER_OBJECT}, so the rest would be dropped without a word.",
                f"Remove labels from the contract (or the expose) until {MAX_TAGS_PER_OBJECT} or "
                "fewer tags remain in all; the cost-attribution keys, the product's own tags, "
                "the classification, jurisdiction, regulation and residency each count as one.",
            )
        )
    return found


def _scope(
    contract: Mapping[str, Any],
    exposure: Optional[Mapping[str, Any]],
    where: str,
    findings: Optional[List[_Finding]],
) -> Dict[str, str]:
    """The tags of one scope: the product (``exposure`` is ``None``: every object of it) or
    one expose's table or view. Problems go to ``findings`` when it is given."""
    expose: Mapping[str, Any] = exposure if isinstance(exposure, Mapping) else {}
    found: List[_Finding] = [] if findings is None else findings
    tags = _label_tags(contract, expose, where, found)

    # The labels are read one by one above; this call is for what the contract states besides.
    gov = governance_labels(
        {key: value for key, value in contract.items() if key != "labels"},
        {key: value for key, value in expose.items() if key != "labels"},
        limit=None,
        verbatim_values=True,
    )
    for key in _GOVERNANCE_KEYS:
        if key in gov:
            tags[_name(key)] = gov[key]

    for key, path in _PRODUCT_FIELDS:
        value = _text(_lookup(contract, path))
        if value:
            tags[_name(key)] = value
    tags[_name(_KEY_MANAGED_BY)] = _VALUE_MANAGED_BY
    version = _text(expose.get("version"))
    if expose and version:
        tags[_name(_KEY_EXPOSE_VERSION)] = version
    joined = _tags_list(contract.get("tags"), expose.get("tags"))
    if joined:
        tags[_name(_KEY_TAGS)] = joined

    # Last, so nothing the contract writes replaces a cost-attribution key.
    tags.update(tags_for("snowflake", contract))
    found.extend(_limit_findings(tags, where))
    return tags


def expose_tags(contract: Mapping[str, Any], exposure: Mapping[str, Any]) -> Dict[str, str]:
    """Every tag ``fluid apply`` sets on the expose's table or view, as written.

    Nothing is refused here: apply refuses (:func:`plan`), and a reader of the tags (the plan
    file, ``fluid verify``) shows what the contract says.
    """
    return _scope(contract, exposure, "", None)


def declares_tags(contract: Mapping[str, Any], exposure: Mapping[str, Any]) -> bool:
    """Whether the contract itself states a tag for the expose's table or view: a label, a
    classification, jurisdiction, regulation or residency, or tags. Never true for the keys
    apply always writes (the cost-attribution keys, the product's name and lineage)."""
    try:
        planned = _scope(contract, exposure, "", None)
    except (AttributeError, TypeError, ValueError, RecursionError):
        return False
    stated = {_name(key) for key in _GOVERNANCE_KEYS} | {_name(_KEY_TAGS)}
    own = _module_tag_names()
    return any(name in stated or name not in own for name in planned)


@dataclass
class TagPlan:
    """The tags of every scope of one product."""

    #: What every object of the product carries.
    product: Dict[str, str]
    #: ``(expose, tags)`` per Snowflake expose, in contract order.
    exposes: List[Tuple[Mapping[str, Any], Dict[str, str]]] = field(default_factory=list)
    findings: List[_Finding] = field(default_factory=list)


def _snowflake_exposes(contract: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    exposes = contract.get("exposes")
    out = []
    for exposure in exposes if isinstance(exposes, (list, tuple)) else []:
        if isinstance(exposure, Mapping) and is_cloud(exposure.get("binding") or {}, "snowflake"):
            out.append(exposure)
    return out


def _expose_label(exposure: Mapping[str, Any]) -> str:
    return f"expose {exposure.get('exposeId') or exposure.get('id') or '?'}"


def plan_all(contract: Mapping[str, Any]) -> TagPlan:
    """The tags of the product and of each of its Snowflake exposes, with every problem found."""
    findings: List[_Finding] = []
    plan = TagPlan(product=_scope(contract, None, "the product's objects", findings))
    for exposure in _snowflake_exposes(contract):
        plan.exposes.append(
            (exposure, _scope(contract, exposure, _expose_label(exposure), findings))
        )
    plan.findings = _once(findings)
    return plan


def plan(contract: Mapping[str, Any]) -> TagPlan:
    """:func:`plan_all`, or the refusal it finds (``snowflake-tag-collision``,
    ``snowflake-tag-value-too-long`` or ``snowflake-tags-too-many``)."""
    planned = plan_all(contract)
    refusal = _refusal_of(planned.findings)
    if refusal is not None:
        raise refusal
    return planned


def validate_snowflake_tags(contract: Mapping[str, Any]) -> Tuple[List[str], List[str]]:
    """``(errors, warnings)`` for the tags of the contract's Snowflake objects: the refusals
    :func:`plan` raises. ``fluid validate`` runs this, so ``generate iac`` finds nothing new.
    A product with no schema of its own gets no tag, so nothing to refuse."""
    try:
        if not has_tag_home(contract):
            return [], []
        errors = [f"{f.message} {f.remediation}".strip() for f in plan_all(contract).findings]
    except (AttributeError, TypeError, ValueError, RecursionError):
        # A contract that is not the shape the schema asks for: its shape is reported elsewhere.
        return [], []
    return errors, []


# ---------------------------------------------------------------------------- the tag home


def has_tag_home(contract: Mapping[str, Any]) -> bool:
    """Whether the module creates a schema of its own, the home of the tags.

    Tags have fixed names, so a schema another product also uses (a pooled or referenced
    one) is never their home: two products would declare one tag object. The emitter's own
    answer is ``_tag_home`` in ``snowflake.py``; this one needs no resources.
    """
    exposes = _snowflake_exposes(contract)
    if not exposes:
        return False
    try:
        resolution = resolve_packaging(contract)
    except PackagingError:  # ``fluid validate`` reports it; there is no tag home to speak of
        return False
    for exposure in exposes:
        location = (exposure.get("binding") or {}).get("location")
        if not isinstance(location, Mapping):
            continue
        if not (location.get("database") and location.get("schema")):
            continue
        if resolution.is_legacy:
            return True
        raw = exposure.get("exposeId") or exposure.get("id")
        expose_id = raw if isinstance(raw, str) and raw else None
        try:
            decision = resolution.decision_for("schema", expose_id)
        except PackagingError:
            return False
        if decision is not ContainerDecision.REFERENCED:
            return True
    return False


def notices(contract: Mapping[str, Any]) -> List[str]:
    """What a product with no schema of its own is told: its labels and the like are not tags.

    Empty when the product has a home for its tags, or declares no tag beyond the
    cost-attribution keys and ``fluid_managed_by``.
    """
    if not _snowflake_exposes(contract):
        return []
    try:
        resolve_packaging(contract)
    except PackagingError:  # apply refuses it with its own reason
        return []
    if has_tag_home(contract):
        return []
    try:
        planned = plan_all(contract)
    except (AttributeError, TypeError, ValueError, RecursionError):
        return []  # a contract that is not the shape the schema asks for
    declared = set(planned.product)
    for _exposure, tags in planned.exposes:
        declared.update(tags)
    declared -= set(tags_for("snowflake", contract))
    declared.discard(_name(_KEY_MANAGED_BY))
    if not declared:
        return []
    names = sorted(declared)
    shown = ", ".join(names[:5]) + (f" and {len(names) - 5} more" if len(names) > 5 else "")
    product = contract.get("id") or contract.get("name") or "the product"
    return [
        f"{product}: the product has no schema of its own (its schemas are shared or "
        f"referenced), so no Snowflake tag is applied and these were not: {shown}. Give it a "
        "schema of its own (packaging mode isolated) to have them applied."
    ]


# ---------------------------------------------------------------------------- emit


def _tag_body(
    name: str,
    database: Any,
    schema: Any,
    deps: Sequence[str],
    masking_policies: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """One ``snowflake_tag``. A person may set allowed values, a comment and the rest of
    :data:`_IGNORED_ON_A_TAG` on the tag, so none of them is managed here; a caller that
    attaches masking policies to the tag passes them, and they are then managed."""
    ignored = list(_IGNORED_ON_A_TAG)
    body: Dict[str, Any] = {"name": name, "database": database, "schema": schema}
    if deps:
        body["depends_on"] = list(deps)
    if masking_policies is not None:
        body["masking_policies"] = list(masking_policies)
        ignored.remove("masking_policies")
    body["lifecycle"] = {"ignore_changes": ignored}
    return body


def emit_tags(
    resources: Dict[str, Any],
    contract: Mapping[str, Any],
    cid: str,
    home: Optional[Tuple[Any, Any, List[str], str]],
    object_types: Sequence[Tuple[str, str]],
) -> None:
    """The tags and their associations, for every taggable object in ``resources``.

    ``home`` is ``(database, schema, depends_on, schema key)`` of the schema the tags are
    created in; ``None`` when the module owns no schema, and then nothing is tagged.
    ``object_types`` is ``(resource type, Snowflake object type)`` of each kind of object
    that takes a tag: a database or schema is shared between products, so a tag on it would
    name whichever applied last.
    """
    if home is None:
        return
    database, schema, deps, _schema_key = home
    objects = [
        (rtype, object_type, key)
        for rtype, object_type in object_types
        for key in sorted(resources.get(rtype) or {})
    ]
    if not objects:
        return
    planned = plan(contract)

    exposes: Dict[Tuple[str, str], Dict[str, str]] = {}
    for exposure, tags in planned.exposes:
        located = _expose_object(exposure, cid)
        if located is not None and located[1] in (resources.get(located[0]) or {}):
            exposes[located] = tags

    registry = tags_for("snowflake", contract)
    per_object: List[Tuple[str, str, str, Dict[str, str]]] = []
    names = set(registry)
    for rtype, object_type, key in objects:
        tags = exposes.get((rtype, key), planned.product)
        extra = {name: value for name, value in tags.items() if name not in registry}
        names.update(extra)
        per_object.append((rtype, object_type, key, extra))

    tag_keys = {name: tag_key(cid, name) for name in names}
    if len(set(tag_keys.values())) != len(tag_keys):
        raise _address_refusal("a Snowflake tag")
    for name in sorted(names):
        resources.setdefault("snowflake_tag", {})[tag_keys[name]] = _tag_body(
            name, database, schema, deps
        )

    associations = resources.setdefault("snowflake_tag_association", {})
    for tag_name, tag_value in sorted(registry.items()):
        for rtype, object_type in object_types:
            members = sorted(resources.get(rtype) or {})
            if members:
                associations[
                    safe_ident(f"{cid}_tagged_{tag_name.lower()}_{object_type.lower()}")
                ] = {
                    "object_identifiers": [
                        tofu_ref(f"{rtype}.{member}.fully_qualified_name") for member in members
                    ],
                    "object_type": object_type,
                    "tag_id": tofu_ref(f"snowflake_tag.{tag_keys[tag_name]}.fully_qualified_name"),
                    "tag_value": tag_value,
                }
    for rtype, object_type, key, extra in per_object:
        for name, value in sorted(extra.items()):
            address = safe_ident(f"{tag_keys[name]}_on_{key}")
            if address in associations:
                raise _address_refusal(f"the tag {name} on {rtype}.{key}")
            associations[address] = {
                "object_identifiers": [tofu_ref(f"{rtype}.{key}.fully_qualified_name")],
                "object_type": object_type,
                "tag_id": tofu_ref(f"snowflake_tag.{tag_keys[name]}.fully_qualified_name"),
                "tag_value": value,
            }


def _address_refusal(what: str) -> UnsupportedBindingError:
    return UnsupportedBindingError(
        "snowflake-tag-collision",
        f"{what} would share its resource address with another tag or object, so one of them "
        "would silently not be applied.",
        ("Rename a label or an object so the two differ once folded to letters, digits and '_'.",),
    )


def _expose_object(exposure: Mapping[str, Any], cid: str) -> Optional[Tuple[str, str]]:
    """``(resource type, resource key)`` of the table or view the emitter writes for an expose."""
    binding = exposure.get("binding") or {}
    location = binding.get("location")
    if not isinstance(location, Mapping):
        return None
    database, schema = location.get("database"), location.get("schema")
    table = location.get("table") or location.get("view")
    if not (database and schema and table):
        return None
    if binding.get("format") == "snowflake_view":
        rtype = "snowflake_view"
    elif is_snowflake_iceberg(binding):
        # A Glue or REST table is the build's: the emitter writes no relation for it.
        if not is_snowflake_cataloged(binding):
            return None
        rtype = "snowflake_iceberg_table"
    else:
        rtype = "snowflake_table"
    return rtype, safe_ident(f"{cid}_{database}_{schema}_{table}")


# ---------------------------------------------------------------------------- adoption


def import_blocks(
    contract: Mapping[str, Any],
    cid: str,
    schema_keys: Sequence[str],
    exposes: Sequence[Mapping[str, Any]],
    other_objects: bool = False,
) -> List[ImportBlock]:
    """One best-effort import per tag the emitter writes, so a tag that already exists is adopted.

    ``schema_keys`` are the schemas the module creates (the home of the tags is the first, as in
    ``_tag_home``), ``exposes`` the exposes whose table or view the emitter writes, and
    ``other_objects`` whether planned objects (a task, a stream) come with them; with no schema,
    or neither, nothing is tagged. The tags are the ones :func:`emit_tags` writes, planned from the
    contract alone, so adoption never runs the emitter, and never fails the apply: a contract
    this cannot plan is the emitter's to refuse. Creating a tag over an existing one fails, so
    each is imported once the schema that holds it is in state (``id_from``): its
    ``fully_qualified_name`` completes the id. Associations are never imported: creating one sets
    the tag, which is idempotent.
    """
    if not schema_keys or (not exposes and not other_objects):
        return []
    try:
        registry = set(tags_for("snowflake", contract))
        names = registry | set(_scope(contract, None, "", None))
        for exposure in exposes:
            names.update(_scope(contract, exposure, "", None))
    except Exception:  # noqa: BLE001 - adoption is best effort; apply reports a real problem
        _LOG.warning("snowflake: no tag import candidates", exc_info=True)
        return []
    home = min(schema_keys)
    return [
        ImportBlock(
            to=f"snowflake_tag.{tag_key(cid, name)}",
            id='{}."' + name + '"',
            best_effort=True,
            id_from=(f"snowflake_schema.{home}", "fully_qualified_name"),
        )
        for name in sorted(names)
    ]
