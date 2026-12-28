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

A column of a table or a Snowflake-cataloged Iceberg table carries its own tags, and nothing from
the table or the contract: ``fluid_sensitivity`` (the column's ``sensitivity``), its ``labels``
(by the same rules as the contract's) and ``fluid_tags`` (its ``tags``). They are set on the column
by the name the module writes for it (a plain name in upper case, any other as written:
``snowflake_bindings.snowflake_column_name``), so a column that holds a double quote, a control character or more than 255 characters
is refused when it carries a tag. A column holds no fixed number of tags, so none is counted.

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

A contract's certification is the user-defined tag ``FLUID_CERTIFICATION`` on an expose's table
or view, as Databricks sets Unity Catalog's certification tag: ``certified`` for the label
``certification: certified`` (the expose's, else the product's), ``deprecated`` for
``lifecycle.state: deprecated`` (the expose's, else the product's), which wins. Any other label
value is refused. The label does not also become a tag named ``CERTIFICATION``. Snowflake's own
tag ``SNOWFLAKE.TAGS.CERTIFICATION_STATUS`` is not used: setting it needs the application role
``SNOWFLAKE.OOB_TAG_APPLY`` (without it the error is 42501), and that grant is not made for now.
"""

from __future__ import annotations

import hashlib
import logging
import re
import unicodedata
from dataclasses import dataclass, field, replace
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from ...attribution import keys as attribution_keys
from ...attribution.keys import tags_for
from ..base import UnsupportedBindingError
from ..governance_labels import governance_labels
from ..importer import ImportBlock
from ..naming import TofuExpr, safe_ident, tofu_ref, unique_ident
from ..packaging import ContainerDecision, PackagingError, resolve_packaging
from ..provider_match import is_cloud
from . import snowflake_public
from .snowflake_bindings import snowflake_column_name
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
_KEY_SENSITIVITY = "fluid_sensitivity"
_KEY_CERTIFICATION = "fluid_certification"
#: The label that certifies a product; its one accepted value. ``lifecycle.state: deprecated``
#: gives the other (the same two the Databricks emitter reads).
CERTIFICATION_LABEL = "certification"
_CERTIFIED = "certified"
_DEPRECATED = "deprecated"
#: A column name is at most this long, and may hold no double quote or control character.
MAX_COLUMN_NAME = 255
#: The relations whose columns the module writes (and so tags).
_COLUMN_RELATIONS = frozenset({"snowflake_table", "snowflake_iceberg_table"})
#: A name Snowflake reads the same quoted or unquoted, but for its case.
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


def attribution_tag_names() -> frozenset[str]:
    """The tag names that only say which product an object belongs to: the cost-attribution keys
    and the product's own tags. Not among them: a tag whose value says how sensitive or regulated
    the data is, or that repeats a label or a tag of the contract (``fluid_tags``,
    ``fluid_certification``), since a masking policy is meant to hang on such a tag."""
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
    ]
    return frozenset(_name(key) for key in keys)


def _module_tag_names() -> frozenset[str]:
    """Every tag name the module writes, whether or not this contract sets it."""
    others = (_KEY_TAGS, _KEY_SENSITIVITY, _KEY_CERTIFICATION, *_GOVERNANCE_KEYS)
    return attribution_tag_names() | {_name(key) for key in others}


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


def _label_key(raw_key: Any) -> str:
    """The key ``governance_labels`` reads a label key as (lower case, coerced); ``""`` for a key
    it cannot read, which is then no certification label."""
    try:
        for key in governance_labels({"labels": {raw_key: "x"}}, {}, limit=None):
            return key
    except (TypeError, ValueError, RecursionError):  # an integer too long to print
        return ""
    return ""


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
    """The user's own labels as tags: the contract's, then the expose's."""
    return _labels_as_tags(
        (contract.get("labels"), expose.get("labels")), where, found, (CERTIFICATION_LABEL,)
    )


def _certification(
    contract: Mapping[str, Any], expose: Mapping[str, Any], where: str, found: List[_Finding]
) -> Optional[str]:
    """The certification of an expose's table or view: ``deprecated`` when the expose's
    ``lifecycle.state`` (else the product's) says so, else ``certified`` when the label
    ``certification`` (the expose's, else the product's) says so, else ``None``.

    A deprecated product is never shown as certified, whatever its label says: the state
    decides, and the label is not read (as the Databricks emitter reads it). Otherwise any label
    value other than ``certified`` is a finding: the tag takes only those two values. Two
    spellings of the label (``Certification`` and ``certification``), in the product or the
    expose, are a collision as any two labels that make one tag name are.
    """
    state = _text(_lookup(expose, ("lifecycle", "state"))) or _text(
        _lookup(contract, ("lifecycle", "state"))
    )
    if state.lower() == _DEPRECATED:
        return _DEPRECATED
    raw: Any = None
    earlier: Any = None
    for source in (contract.get("labels"), expose.get("labels")):  # the expose's replaces
        if isinstance(source, Mapping):
            for raw_key, raw_value in source.items():
                blank = raw_value is None or (isinstance(raw_value, str) and not raw_value.strip())
                if blank or _label_key(raw_key) != CERTIFICATION_LABEL:
                    continue
                if earlier is not None and earlier != raw_key:
                    found.append(
                        _Finding(
                            "snowflake-tag-collision",
                            (_name(_KEY_CERTIFICATION), "labels", "spellings"),
                            f"{where}: the labels {str(earlier)!r} and {str(raw_key)!r} both "
                            f"name the certification, and one would silently replace the other.",
                            "Keep one spelling of the label certification.",
                        )
                    )
                earlier, raw = raw_key, raw_value
    if raw is None:
        return None
    text = _text(raw)
    if text.lower() != _CERTIFIED:
        # A value that is not text (a list, a mapping, an integer too long to print) is no
        # label to read, but it is refused as the label path refused it before. The value is
        # cut where a message shows it.
        said = repr(text if len(text) <= 60 else text[:60] + "...") if text else "not text"
        found.append(
            _Finding(
                "snowflake-certification-invalid",
                (where, said),
                f"{where}: the label {CERTIFICATION_LABEL} is {said}, and the tag "
                f"{_name(_KEY_CERTIFICATION)} takes '{_CERTIFIED}' or '{_DEPRECATED}'.",
                f"Set labels.{CERTIFICATION_LABEL}: {_CERTIFIED}, or remove it; a deprecated "
                "product is declared with lifecycle.state: deprecated.",
            )
        )
        return None
    return _CERTIFIED


def certification_findings(contract: Mapping[str, Any]) -> List[_Finding]:
    """What is wrong with the certification each Snowflake expose declares, whether or not the
    product has a schema of its own to hold the tag: a contract that declares a certification the
    tag cannot take is refused in both cases."""
    found: List[_Finding] = []
    for exposure in _snowflake_exposes(contract):
        _certification(contract, exposure, _expose_label(exposure), found)
    return _once(found)


def _labels_as_tags(
    levels: Sequence[Any], where: str, found: List[_Finding], skip: Sequence[str] = ()
) -> Dict[str, str]:
    """``levels`` of labels (a later one replaces an earlier one's value) as tags. A label that
    cannot become a tag, or meets another label or a tag the module writes, is a finding. A
    label named in ``skip`` is no tag of its own (the certification label)."""
    reserved = _module_tag_names()
    labels: Dict[str, str] = {}
    source: Dict[str, Any] = {}
    for level in levels:
        if not isinstance(level, Mapping):
            continue
        for raw_key, raw_value in level.items():
            if _label_key(raw_key) in skip:
                continue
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


def _length_findings(tags: Mapping[str, str], where: str) -> List[_Finding]:
    """Values over what a tag holds."""
    return [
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


def _limit_findings(tags: Mapping[str, str], where: str) -> List[_Finding]:
    """Values over what a tag holds, and more tags than an object holds."""
    found = _length_findings(tags, where)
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

    if exposure is not None:
        certification = _certification(contract, expose, where, found)
        if certification is not None:
            tags[_name(_KEY_CERTIFICATION)] = certification

    # Last, so nothing the contract writes replaces a cost-attribution key.
    tags.update(tags_for("snowflake", contract))
    found.extend(_limit_findings(tags, where))
    return tags


def shown_name(name: Any) -> str:
    """A column name as a message shows it: as written when it prints, else quoted and cut."""
    text = name if isinstance(name, str) else repr(name)
    if len(text) > 60:
        text = text[:60] + "..."
    return text if text.isprintable() else repr(text)


def _column_name_problem(name: Any, where: str) -> Optional[_Finding]:
    """Why a column cannot be named in a tag association, or ``None``."""
    if not isinstance(name, str) or not name:
        reason = "is not a non-empty string"
    elif '"' in name:
        reason = "contains a double quote"
    elif any(unicodedata.category(char) == "Cc" for char in name):
        reason = "contains a control character"
    elif len(name) > MAX_COLUMN_NAME:
        reason = f"is longer than {MAX_COLUMN_NAME} characters"
    else:
        return None
    return _Finding(
        "snowflake-tag-column-invalid",
        (shown_name(name),),
        f"{where}: the column name {reason}, so its tags cannot be set on it by name.",
        f"Rename the column (a name of 1 to {MAX_COLUMN_NAME} characters with no double quote or "
        "control character), or remove its sensitivity, labels and tags.",
    )


def _schema_columns(exposure: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    inner = exposure.get("contract")
    schema = inner.get("schema") if isinstance(inner, Mapping) else None
    if not isinstance(schema, (list, tuple)):
        return []
    return [column for column in schema if isinstance(column, Mapping)]


def _column_scope(
    exposure: Mapping[str, Any],
    where: str,
    findings: Optional[List[_Finding]],
) -> Dict[str, Dict[str, str]]:
    """``{column name: {tag: value}}`` of the columns of ``exposure`` that state a sensitivity,
    labels or tags, in contract order, by the name the module writes for it
    (:func:`snowflake_column_name`). A column inherits nothing from its table or the contract.
    Problems go to ``findings`` when it is given."""
    found: List[_Finding] = [] if findings is None else findings
    out: Dict[str, Dict[str, str]] = {}
    for column in _schema_columns(exposure):
        name = column.get("name")
        here = f"{where} column {shown_name(name)}"
        mine: List[_Finding] = []
        tags = _labels_as_tags((column.get("labels"),), here, mine)
        sensitivity = column.get("sensitivity")
        if isinstance(sensitivity, (Mapping, list, tuple, set)):
            mine.append(
                _Finding(
                    "snowflake-tag-value-invalid",
                    ("sensitivity",),
                    f"{here}: the sensitivity is not text, and a Snowflake tag value is one string.",
                    "Write the sensitivity of the column as a string.",
                )
            )
        elif _text(sensitivity):
            tags[_name(_KEY_SENSITIVITY)] = _text(sensitivity)
        joined = _tags_list(column.get("tags"))
        if joined:
            tags[_name(_KEY_TAGS)] = joined
        if not tags and not mine:
            continue
        problem = _column_name_problem(name, here)
        if problem is not None:
            mine.append(problem)
        mine.extend(_length_findings(tags, here))
        # One column's problem is its own: the same label on two columns is two findings.
        found.extend(replace(f, identity=(here, *f.identity)) for f in mine)
        if tags and isinstance(name, str):
            out[snowflake_column_name(name)] = tags
    return out


def expose_tags(contract: Mapping[str, Any], exposure: Mapping[str, Any]) -> Dict[str, str]:
    """Every tag ``fluid apply`` sets on the expose's table or view, as written.

    Nothing is refused here: apply refuses (:func:`plan`), and a reader of the tags (the plan
    file, ``fluid verify``) shows what the contract says.
    """
    return _scope(contract, exposure, "", None)


def declares_tags(contract: Mapping[str, Any], exposure: Mapping[str, Any]) -> bool:
    """Whether the contract itself states a tag for the expose's table or view: a label, a
    classification, jurisdiction, regulation or residency, or tags, or a column's sensitivity,
    labels or tags. Never true for the keys apply always writes (the cost-attribution keys, the
    product's name and lineage)."""
    try:
        planned = _scope(contract, exposure, "", None)
        columns = expose_column_tags(contract, exposure)
    except (AttributeError, TypeError, ValueError, RecursionError):
        return False
    stated = {_name(key) for key in _GOVERNANCE_KEYS} | {
        _name(_KEY_TAGS),
        _name(_KEY_CERTIFICATION),
    }
    own = _module_tag_names()
    return bool(columns) or any(name in stated or name not in own for name in planned)


def expose_column_tags(
    contract: Mapping[str, Any], exposure: Mapping[str, Any]
) -> Dict[str, Dict[str, str]]:
    """Every tag ``fluid apply`` sets on the columns of the expose's table:
    ``{column name as the module writes it: {TAG: value}}``, in contract order. Empty for a relation whose columns the
    module does not write (a view, a Glue or REST Iceberg table). Nothing is refused here."""
    if _relation_type(exposure) not in _COLUMN_RELATIONS:
        return {}
    return _column_scope(exposure, "", None)


@dataclass
class TagPlan:
    """The tags of every scope of one product."""

    #: What every object of the product carries.
    product: Dict[str, str]
    #: ``(expose, tags)`` per Snowflake expose, in contract order.
    exposes: List[Tuple[Mapping[str, Any], Dict[str, str]]] = field(default_factory=list)
    #: ``{column: tags}`` of each expose in ``exposes`` (same order); empty for a relation whose
    #: columns the module does not write.
    columns: List[Dict[str, Dict[str, str]]] = field(default_factory=list)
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
        where = _expose_label(exposure)
        plan.exposes.append((exposure, _scope(contract, exposure, where, findings)))
        writes_columns = _relation_type(exposure) in _COLUMN_RELATIONS
        plan.columns.append(_column_scope(exposure, where, findings) if writes_columns else {})
    plan.findings = _once(findings)
    return plan


def plan(contract: Mapping[str, Any]) -> TagPlan:
    """:func:`plan_all`, or the refusal it finds (``snowflake-tag-collision``,
    ``snowflake-tag-value-too-long``, ``snowflake-tags-too-many`` and the like)."""
    planned = plan_all(contract)
    refusal = _refusal_of(planned.findings)
    if refusal is not None:
        raise refusal
    return planned


def validate_snowflake_tags(contract: Mapping[str, Any]) -> Tuple[List[str], List[str]]:
    """``(errors, warnings)`` for the tags of the contract's Snowflake objects: the refusals
    :func:`plan` raises. ``fluid validate`` runs this, so ``generate iac`` finds nothing new. A
    product with no schema of its own gets no tag, so only a certification the tag cannot take is
    refused.
    """
    try:
        if not has_tag_home(contract):
            # Nothing is tagged, but a certification the tag cannot take is refused all the same.
            return [
                f"{f.message} {f.remediation}".strip() for f in certification_findings(contract)
            ], []
        planned = plan_all(contract)
        errors = [f"{f.message} {f.remediation}".strip() for f in planned.findings]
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
    """What a product is told about tags it declares and the module does not apply: with no
    schema of its own, its labels and the like are not tags; with one, the columns of a relation
    the module does not write (a view, a Glue or REST Iceberg table) are not tagged.

    Empty when every tag it declares is applied, or it declares none beyond the
    cost-attribution keys and ``fluid_managed_by``.
    """
    if not _snowflake_exposes(contract):
        return []
    try:
        resolve_packaging(contract)
    except PackagingError:  # apply refuses it with its own reason
        return []
    try:
        planned = plan_all(contract)
        raw = []
        for exposure in _snowflake_exposes(contract):
            raw.append((exposure, _column_scope(exposure, "", None)))
    except (AttributeError, TypeError, ValueError, RecursionError):
        return []  # a contract that is not the shape the schema asks for
    if has_tag_home(contract):
        out: List[str] = []
        for exposure, columns in raw:
            if _relation_type(exposure) not in _COLUMN_RELATIONS and columns:
                out.append(
                    f"{_expose_label(exposure)}: its columns belong to its build, so the "
                    "sensitivity, labels and tags its columns declare are not applied"
                )
        return out
    declared = set(planned.product)
    for _exposure, tags in planned.exposes:
        declared.update(tags)
    for _exposure, columns in raw:
        for tags in columns.values():
            declared.update(tags)
    declared -= set(tags_for("snowflake", contract))
    declared.discard(_name(_KEY_MANAGED_BY))
    if not declared:
        return []
    # The certification is named whatever else is declared: it sorts among many labels' names.
    certification = _name(_KEY_CERTIFICATION)
    names = sorted(declared - {certification})
    if certification in declared:
        names.insert(0, certification)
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
    created in; ``None`` when the module owns no schema, and then nothing is tagged (a
    certification the tag cannot take is refused all the same).
    ``object_types`` is ``(resource type, Snowflake object type)`` of each kind of object
    that takes a tag: a database or schema is shared between products, so a tag on it would
    name whichever applied last.
    """
    if home is None:
        refusal = _refusal_of(certification_findings(contract))
        if refusal is not None:
            raise refusal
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

    exposes, column_tags = _emitted_scopes(planned, resources, cid)

    registry = tags_for("snowflake", contract)
    per_object: List[Tuple[str, str, str, Dict[str, str]]] = []
    names = set(registry)
    for rtype, object_type, key in objects:
        tags = exposes.get((rtype, key), planned.product)
        extra = {name: value for name, value in tags.items() if name not in registry}
        names.update(extra)
        per_object.append((rtype, object_type, key, extra))
    names.update(
        name for by_column in column_tags.values() for t in by_column.values() for name in t
    )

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
    _emit_column_associations(associations, column_tags, tag_keys)


def _emitted_scopes(
    planned: TagPlan, resources: Mapping[str, Any], cid: str
) -> Tuple[Dict[Tuple[str, str], Dict[str, str]], Dict[Tuple[str, str], Dict[str, Dict[str, str]]]]:
    """``(tags per table or view, column tags per table)`` of the exposes whose relation the
    emitter wrote into ``resources``, keyed by ``(resource type, resource key)``."""
    exposes: Dict[Tuple[str, str], Dict[str, str]] = {}
    column_tags: Dict[Tuple[str, str], Dict[str, Dict[str, str]]] = {}
    for (exposure, tags), by_column in zip(planned.exposes, planned.columns, strict=True):
        located = _expose_object(exposure, cid)
        if located is not None and located[1] in (resources.get(located[0]) or {}):
            exposes[located] = tags
            # Only a column the emitted table lists can be tagged: the others do not exist.
            listed = {c.get("name") for c in resources[located[0]][located[1]].get("column") or []}
            wanted = {c: t for c, t in by_column.items() if c in listed}
            if wanted and located[0] in _COLUMN_RELATIONS:
                column_tags.setdefault(located, {}).update(wanted)
    return exposes, column_tags


def _emit_column_associations(
    associations: Dict[str, Any],
    column_tags: Mapping[Tuple[str, str], Mapping[str, Mapping[str, str]]],
    tag_keys: Mapping[str, str],
) -> None:
    """One association per tag and column: the tag's value set on the column by name."""
    for (rtype, key), by_column in sorted(column_tags.items()):
        for column, tags in by_column.items():
            for name, value in sorted(tags.items()):
                address = unique_ident(f"{tag_keys[name]}_on_{key}_col_{_column_part(column)}")
                if address in associations:
                    raise _address_refusal(f"the tag {name} on the column {shown_name(column)}")
                associations[address] = {
                    "object_identifiers": [_column_identifier(rtype, key, column)],
                    "object_type": _column_object_type(rtype),
                    "tag_id": tofu_ref(f"snowflake_tag.{tag_keys[name]}.fully_qualified_name"),
                    "tag_value": value,
                }


def _column_part(column: str) -> str:
    """A column name as part of a resource address: every character outside ``[A-Za-z0-9_]``
    (``str.isalnum`` accepts more than OpenTofu does) becomes ``_``, and a digest of the name
    follows whenever one was replaced, so two names that fold alike keep two addresses."""
    folded = re.sub(r"[^A-Za-z0-9_]", "_", column)
    if folded == column:
        return folded
    return f"{folded}_{hashlib.sha256(column.encode('utf-8')).hexdigest()[:8]}"


def _column_object_type(rtype: str) -> str:
    """The provider cannot tag an Iceberg table's column as a ``COLUMN``."""
    return "ICEBERG TABLE COLUMN" if rtype == "snowflake_iceberg_table" else "COLUMN"


def _column_identifier(rtype: str, key: str, column: str) -> TofuExpr:
    """``<table's fully qualified name>."<column>"``. The name is contract text inside an
    expression the renderer leaves alone, so it is escaped here."""
    escaped = column.replace("${", "$${").replace("%{", "%%{")
    return TofuExpr(str(tofu_ref(f"{rtype}.{key}.fully_qualified_name")) + f'."{escaped}"')


def _address_refusal(what: str) -> UnsupportedBindingError:
    return UnsupportedBindingError(
        "snowflake-tag-collision",
        f"{what} would share its resource address with another tag or object, so one of them "
        "would silently not be applied.",
        ("Rename a label or an object so the two differ once folded to letters, digits and '_'.",),
    )


def _relation_type(exposure: Mapping[str, Any]) -> Optional[str]:
    """The resource type of the relation the emitter writes for an expose, or ``None``."""
    located = _expose_object(exposure, "x")
    return located[0] if located is not None else None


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
    ``other_objects`` whether planned objects (a task) come with them; with no schema,
    or neither, nothing is tagged. The tags are the ones :func:`emit_tags` writes, planned from the
    contract alone, so adoption never runs the emitter, and never fails the apply: a contract
    this cannot plan is the emitter's to refuse. Creating a tag over an existing one fails, so
    each is imported once the schema that holds it is in state (``id_from``): its
    ``fully_qualified_name`` completes the id. Associations are never imported: creating one sets
    the tag, which is idempotent. In the product's own ``PUBLIC`` the database completes
    the id, and in a shared database's there is no import (:mod:`snowflake_public`).
    """
    if not schema_keys or (not exposes and not other_objects):
        return []
    try:
        registry = set(tags_for("snowflake", contract))
        names = registry | set(_scope(contract, None, "", None))
        for exposure in exposes:
            names.update(_scope(contract, exposure, "", None))
            for tags in expose_column_tags(contract, exposure).values():
                names.update(tags)
    except Exception:  # noqa: BLE001 - adoption is best effort; apply reports a real problem
        _LOG.warning("snowflake: no tag import candidates", exc_info=True)
        return []
    home = min(schema_keys)
    holder, prefix = f"snowflake_schema.{home}", "{}."
    public = snowflake_public.owned(contract).get(home)
    if public is not None:
        database, referenced = public
        if referenced:  # another product's tag may sit there: take none over
            return []
        holder = f"snowflake_database.{safe_ident(f'{cid}_{database}')}"
        prefix = f'{{}}."{snowflake_public.PUBLIC}".'
    return [
        ImportBlock(
            to=f"snowflake_tag.{tag_key(cid, name)}",
            id=f'{prefix}"{name}"',
            best_effort=True,
            id_from=(holder, "fully_qualified_name"),
        )
        for name in sorted(names)
    ]
