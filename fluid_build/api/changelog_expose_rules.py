# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""An expose's own fields in the version diff: its version, its ``qos``, its quality rules.

:data:`EXPOSE_FIELDS` names every field an expose may carry and says what the
diff does with it: a function compares it (:class:`Compared`), its keys are
listed one by one (:class:`EachKey`), or nothing compares it
(:class:`NotCompared`, with the reason). A field of the last kind that changed
is still reported, by :func:`diff_not_compared`, as changed and not compared,
so a new version is never "No changes detected" while an expose field moved.
``tests/test_diff_expose_fields.py`` walks every bundled schema and fails on a
field this table does not name.

Directions follow the consumer: a service level that promises less, or a
quality rule that no longer runs, is breaking; one that promises more is not.
A value the diff cannot read (a duration in weeks or months, a free-text data
loss objective) is reported as changed and not compared, never dropped. The
idea of grading by direction, and of reporting what cannot be graded instead
of passing over it, follows datacontract-cli's ``breaking`` rules (MIT).
"""

from __future__ import annotations

import json
import math
import re
from datetime import timedelta
from typing import Any, Callable, List, Mapping, NamedTuple, Optional, Sequence, Tuple, Union

from fluid_build.policy._common import mapping_at

from .changelog_rules import QualityRuleSet, _rules_by_name, quality_rule_sets
from .changelog_types import SEV_BREAKING, SEV_INFO, SEV_NON_BREAKING, Change


class Compared(NamedTuple):
    """The field is compared by these functions, named as ``<module>.<function>`` of the api."""

    by: Tuple[str, ...]


class NotCompared(NamedTuple):
    """Nothing compares the field; a change to it is reported as changed, not compared."""

    why: str


class EachKey(NamedTuple):
    """The field's own keys are listed in the table one by one, as ``<field>.<key>``."""


_PROSE = "prose; a change is listed as documentation"
_ANNOTATION = "free-form annotations for people and tools"

#: Every field an expose may carry, in the bundled schemas, and what the diff does with it.
EXPOSE_FIELDS: Mapping[str, Union[Compared, NotCompared, EachKey]] = {
    "exposeId": Compared(("changelog_rules.iter_expose_pairs",)),
    "title": NotCompared(_PROSE),
    "description": NotCompared(_PROSE),
    "version": Compared(("changelog_expose_rules.diff_expose_version",)),
    "kind": NotCompared("what a reader can do with another kind of interface is not graded"),
    "producer": NotCompared("who writes the records is provenance, not the interface"),
    "extensions": NotCompared("what an extension holds is its own, and forge-cli reads none"),
    "tags": NotCompared(_ANNOTATION),
    "labels": NotCompared(_ANNOTATION),
    "contract": EachKey(),
    "contract.id": NotCompared("an identifier for catalogs, not part of the interface"),
    "contract.schemaSignature": NotCompared(
        "a digest of the schema, which is compared column by column"
    ),
    "contract.schemaPolicy": NotCompared("how a build treats schema drift, not what a reader sees"),
    "contract.schema": Compared(
        (
            "changelog_rules.diff_columns",
            "changelog_rules.diff_quality_severity",
            "changelog_expose_rules.diff_quality_rules",
        )
    ),
    "contract.openapiRef": NotCompared("the API document it points to is not read"),
    "contract.guarantees": NotCompared("a declared promise; the columns it governs are compared"),
    "contract.dq": EachKey(),
    "contract.dq.rules": Compared(
        ("changelog_rules.diff_quality_severity", "changelog_expose_rules.diff_quality_rules")
    ),
    "contract.dq.monitoring": NotCompared("how the rules are watched, not a rule"),
    "contract.dq.tags": NotCompared(_ANNOTATION),
    "contract.dq.labels": NotCompared(_ANNOTATION),
    "contract.quality": Compared(
        ("changelog_rules.diff_quality_severity", "changelog_expose_rules.diff_quality_rules")
    ),
    "contract.invariants": NotCompared("cross-row invariants are not graded yet"),
    "contract.tags": NotCompared(_ANNOTATION),
    "contract.labels": NotCompared(_ANNOTATION),
    "qos": EachKey(),
    "qos.availability": Compared(("changelog_expose_rules.diff_qos",)),
    "qos.freshnessSLO": Compared(("changelog_expose_rules.diff_qos",)),
    "qos.dataLossSLO": Compared(("changelog_expose_rules.diff_qos",)),
    "qos.latencyP95": Compared(("changelog_expose_rules.diff_qos",)),
    "qos.completenessTarget": Compared(("changelog_expose_rules.diff_qos",)),
    "qos.errorBudget": Compared(("changelog_expose_rules.diff_qos",)),
    "qos.tags": NotCompared(_ANNOTATION),
    "qos.labels": NotCompared(_ANNOTATION),
    "policy": EachKey(),
    "policy.agentPolicy": Compared(("changelog_policy_rules.diff_agent_policy",)),
    "policy.authn": NotCompared("how callers sign in is not graded"),
    "policy.authz": NotCompared(
        "who may read is not graded here; access grants are, with --impact"
    ),
    "policy.privacy": NotCompared("masking and row filters are not graded yet"),
    "policy.classification": NotCompared("a label; the columns it covers are compared"),
    "policy.tags": NotCompared(_ANNOTATION),
    "policy.labels": NotCompared(_ANNOTATION),
    "binding": NotCompared(
        "where the expose lands; --impact lists its platform, format, location and partitioning"
    ),
    "lifecycle": NotCompared("lifecycle states are not graded yet"),
    "observability": NotCompared("how the expose is watched, not what a reader sees"),
    "docs": NotCompared(_PROSE),
    "semantics": NotCompared("the semantic model is not graded yet"),
    "crawler": NotCompared("a catalog crawler's settings, not the interface"),
    "iceberg": NotCompared("table maintenance settings, not the interface"),
    "mcp": NotCompared("how clients reach the expose, not its data"),
    "profile": NotCompared("a statistical profile, compared by the profile tools"),
}

KIND_NOT_COMPARED = "expose_field_not_compared"

# ── version ──────────────────────────────────────────────────────────────────

#: ``$defs.semver`` of the bundled schemas; a test holds the two equal.
SEMVER_PATTERN = (
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$"
)
_SEMVER = re.compile(SEMVER_PATTERN, re.ASCII)  # the schema's ECMA ``\d`` is ASCII only


def _first_group(
    pattern: "re.Pattern[str]", convert: Callable[[str], Any], group: int = 1
) -> Callable[[Any], Any]:
    """A reader: ``convert`` of the pattern's first group, or of the ``group`` named, or None for
    text it does not match.

    The whole text must match: the schema's pattern ends in ``$``, which also matches before a
    final newline, and a block scalar in YAML ends in one.
    """

    def read(value: Any) -> Any:
        match = pattern.fullmatch(value) if isinstance(value, str) else None
        return convert(match.group(group)) if match else None

    return read


# A major version is compared as digits (no leading zero, by the pattern): the schema caps
# neither its length nor its value, and ``int`` refuses a string of over 4,300 digits.
_major = _first_group(_SEMVER, lambda digits: (len(digits), digits))
_minor = _first_group(_SEMVER, lambda digits: (len(digits), digits), group=2)

KIND_VERSION_NOT_BUMPED = "version_not_bumped"


def _announces_a_break(before: Any, after: Any) -> bool:
    """Whether ``after`` is the version a breaking change of ``before`` takes: a higher major
    one, or below 1.0.0, where SemVer promises nothing yet, a higher minor one."""
    old, new = _major(before), _major(after)
    if old == new == (1, "0"):
        return bool(_minor(after) > _minor(before))
    return bool(new > old)


def version_beside_a_break(path: str, what: str, before: Any, after: Any) -> List[Change]:
    """What to say of a version whose contract, or expose, broke: it did not move as far.

    Only for a report that holds a breaking change of ``what`` already, so this fails no gate
    that would have passed. Nothing to say of a version stated only now, or of one that is not
    semantic, which :func:`diff_expose_version` says already.
    """
    if before is None and after is None:
        return [
            Change(
                path=path,
                kind="version_not_stated",
                severity=SEV_INFO,
                description=(
                    f"{what} has a breaking change and no version in either contract, so no "
                    "version tells its consumers"
                ),
            )
        ]
    if before is None or _major(before) is None:
        return []
    if after is not None and (_major(after) is None or _announces_a_break(before, after)):
        return []
    needed = "minor" if _major(before) == (1, "0") else "major"
    moved = f"went from {before} to {after}" if after != before else f"stayed at {before}"
    return [
        Change(
            path=path,
            kind=KIND_VERSION_NOT_BUMPED,
            severity=SEV_BREAKING,
            description=(
                f"{what} has a breaking change, and its version "
                f"{moved if after is not None else f'{before} was taken out'}: "
                f"raise the {needed} version"
            ),
            before=before,
            after=after,
        )
    ]


def diff_expose_version(
    base: Mapping[str, Any], new: Mapping[str, Any], expose_id: str, idx: int
) -> List[Change]:
    """The expose's ``version``: info, under a kind of its own when the major version rises.

    A higher major version is how a producer says the interface broke, which
    the diff may not see (a field it does not compare), so the bump is named
    for what it tells consumers. It stays info: the version is a declaration,
    and the changes behind it are graded where the diff can see them.
    """
    before, after = base.get("version"), new.get("version")
    if before == after:
        return []
    old_major, new_major = _major(before), _major(after)
    kind, note = "expose_version_changed", ""
    if old_major is not None and new_major is not None and new_major > old_major:
        kind = "expose_major_version_bumped"
        note = "; a new major version tells consumers to expect a breaking change"
    elif (before is not None and old_major is None) or (after is not None and new_major is None):
        note = "; not compared: not a semantic version"
    return [
        Change(
            path=f"exposes[{idx}].version",
            kind=kind,
            severity=SEV_INFO,
            description=f"version of expose '{expose_id}' changed from {before} to {after}{note}",
            before=before,
            after=after,
        )
    ]


# ── qos ──────────────────────────────────────────────────────────────────────

_PERCENT = re.compile(r"^(\d+(?:\.\d+)?)%$")
_percent = _first_group(_PERCENT, float)


def _ratio(value: Any) -> Optional[float]:
    """A number, but not a boolean, and not NaN or an infinity, which compare as nothing."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:  # an integer beyond any float
        return None
    return number if math.isfinite(number) else None


def _duration(value: Any) -> Optional[timedelta]:
    if not isinstance(value, str):
        return None
    # Imported here: ``fluid_build.build_runners`` loads the build runners, which
    # a diff with no duration to compare never needs.
    from fluid_build.build_runners._late_arrival import parse_iso_duration

    return parse_iso_duration(value)


#: The service levels the diff grades: how each is read, and whether a larger value is stronger.
_QOS_LEVELS: Tuple[Tuple[str, Callable[[Any], Any], bool, str], ...] = (
    ("availability", _percent, True, "availability"),
    ("completenessTarget", _ratio, True, "completeness target"),
    ("freshnessSLO", _duration, False, "freshness objective"),
    ("latencyP95", _duration, False, "p95 latency objective"),
    ("errorBudget", _ratio, False, "error budget"),
    ("dataLossSLO", lambda _value: None, False, "data loss objective"),
)


def _grade(
    before: Any, after: Any, read: Callable[[Any], Any], larger_is_stronger: bool
) -> Optional[Tuple[str, str, str]]:
    """``(kind, severity, what happened)`` for a service level that differs, or None.

    None when both values read as the same quantity (two spellings of one
    duration). A value that does not read as a quantity is changed, not compared.
    """
    if after is None:
        return "qos_removed", SEV_BREAKING, f"removed (was {before})"
    if before is None:
        return "qos_added", SEV_NON_BREAKING, f"set to {after}"
    old_value, new_value = read(before), read(after)
    if old_value is None or new_value is None:
        return (
            "qos_changed_not_compared",
            SEV_INFO,
            f"changed from {before} to {after}; not compared",
        )
    if old_value == new_value:
        return None
    if (new_value > old_value) == larger_is_stronger:
        return "qos_strengthened", SEV_NON_BREAKING, f"strengthened from {before} to {after}"
    return "qos_weakened", SEV_BREAKING, f"weakened from {before} to {after}"


def diff_qos(
    base: Mapping[str, Any], new: Mapping[str, Any], expose_id: str, idx: int
) -> List[Change]:
    """The expose's service levels, each graded by the direction it moved.

    For a reader, a weaker target is breaking and a stronger one is not; a
    level removed is no longer promised (breaking), and one added is promised
    now (non breaking). Two values the diff cannot read as numbers, such as a
    data loss objective in words or a duration in weeks, are reported as
    changed and not compared. Two spellings of one duration are no change.
    """
    old_qos, new_qos = mapping_at(base, "qos"), mapping_at(new, "qos")
    changes: List[Change] = []
    for key, read, larger_is_stronger, noun in _QOS_LEVELS:
        before, after = old_qos.get(key), new_qos.get(key)
        # ``1 == True`` in Python, and a boolean is not a service level.
        same = before == after and isinstance(before, bool) == isinstance(after, bool)
        graded = None if same else _grade(before, after, read, larger_is_stronger)
        if graded is None:
            continue
        kind, severity, what = graded
        changes.append(
            Change(
                path=f"exposes[{idx}].qos.{key}",
                kind=kind,
                severity=severity,
                description=f"{noun} of expose '{expose_id}' {what}",
                before=before,
                after=after,
            )
        )
    return changes


# ── quality rules added or removed ───────────────────────────────────────────


def _unnamed_key(rule: Mapping[str, Any]) -> str:
    """What an unnamed rule is matched by: its type and selector, or its metric.

    Two unnamed rules of the same type on the same selector are one name, so
    removing one of them while the other stays is not seen. A rule with
    nothing to match by is keyed by its whole text: it is reported removed or
    added when any of it changes, never dropped.
    """
    parts = [
        str(rule[key])
        for key in ("type", "selector", "metric")
        if isinstance(rule.get(key), (str, int, float)) and rule.get(key) != ""
    ]
    if parts:
        return " ".join(parts)
    return _text_of(rule)


def _text_of(value: Any) -> str:
    """``value`` as one stable text, whatever it holds.

    A rule is free-form YAML, so its keys can be dates, bytes or a mix of
    types that JSON cannot sort or write; those fall back to ``repr``, and a
    value nested past the recursion limit to a fixed marker.
    """
    try:
        return json.dumps(value, sort_keys=True, default=str)
    except (TypeError, ValueError, RecursionError):
        try:
            return repr(value)
        except RecursionError:
            return "<unreadable>"


#: Keys that do not change what a rule checks: how loudly it fails (the severity rule reports
#: a rise to a failing one, and a fall has never been reported) and its prose.
_NOT_THE_CHECK = frozenset({"severity", "description"})


def _body(rule: Mapping[str, Any]) -> str:
    """A rule's text without what does not change its check, so two rules compare by what they check."""
    return _text_of({k: v for k, v in rule.items() if k not in _NOT_THE_CHECK})


def _surplus(
    more: Sequence[Mapping[str, Any]], fewer: Sequence[Mapping[str, Any]]
) -> Mapping[str, Any]:
    """A rule of ``more`` that ``fewer`` has no rule of the same text for (else the last one)."""
    kept = {_body(rule) for rule in fewer}
    return next((rule for rule in more if _body(rule) not in kept), more[-1])


def _same_name(
    name: str,
    old: Sequence[Mapping[str, Any]],
    new: Sequence[Mapping[str, Any]],
    where: QualityRuleSet,
) -> List[Change]:
    """What changed under a name both versions use: how many rules carry it, or what they say.

    A name is not unique: two rules can share one, and an unnamed rule is keyed
    by its type, selector and metric, so removing one of two is a smaller count.
    The same number of rules saying something else is reported as changed and
    not graded, never dropped. Its severity and its prose are not what it
    checks: a severity that rose to a failing one is the severity rule's to
    report, and a fall has never been reported.
    """
    path = f"{where.path_prefix}.{name}"
    if len(new) != len(old):
        removed = len(new) < len(old)
        gone, kept = (old, new) if removed else (new, old)
        return [
            Change(
                path=path,
                kind="quality_rule_removed" if removed else "quality_rule_added",
                severity=SEV_BREAKING if removed else SEV_NON_BREAKING,
                description=(
                    f"{where.noun} '{name}' on {where.owner}: "
                    f"{len(new)} rule(s) now carry the name, {len(old)} did"
                ),
                before=dict(_surplus(gone, kept)) if removed else None,
                after=None if removed else dict(_surplus(gone, kept)),
            )
        ]
    if sorted(map(_body, old)) == sorted(map(_body, new)):
        return []
    return [
        Change(
            path=path,
            kind="quality_rule_changed",
            severity=SEV_INFO,
            description=(
                f"{where.noun} '{name}' on {where.owner} changed; not compared, "
                "so review the rule in the contract"
            ),
            before=dict(old[0]),
            after=dict(new[0]),
        )
    ]


def _added_and_removed(
    old_rules: Mapping[str, Sequence[Mapping[str, Any]]],
    new_rules: Mapping[str, Sequence[Mapping[str, Any]]],
    where: QualityRuleSet,
) -> List[Change]:
    changes: List[Change] = []
    for name in sorted(set(old_rules) - set(new_rules)):
        changes.append(
            Change(
                path=f"{where.path_prefix}.{name}",
                kind="quality_rule_removed",
                severity=SEV_BREAKING,
                description=(
                    f"{where.noun} '{name}' removed from {where.owner}; "
                    "whoever relied on the check it ran loses it"
                ),
                before=dict(old_rules[name][0]),
                after=None,
            )
        )
    for name in sorted(set(new_rules) - set(old_rules)):
        changes.append(
            Change(
                path=f"{where.path_prefix}.{name}",
                kind="quality_rule_added",
                severity=SEV_NON_BREAKING,
                description=f"{where.noun} '{name}' added to {where.owner}",
                before=None,
                after=dict(new_rules[name][0]),
            )
        )
    for name in sorted(set(old_rules) & set(new_rules)):
        changes.extend(_same_name(name, old_rules[name], new_rules[name], where))
    return changes


def diff_quality_rules(
    base: Mapping[str, Any], new: Mapping[str, Any], expose_id: str, idx: int
) -> List[Change]:
    """A quality rule removed (breaking) or added (non breaking).

    Reads the places :func:`~.changelog_rules.quality_rule_sets` names, as the
    severity rule does. A rule is matched by name, and an unnamed one by
    :func:`_unnamed_key`; a renamed rule is one removed and one added, and so is
    an unnamed rule that is given an ``id`` (the diff cannot tell it is the same
    check). The same name on more or fewer rules, or on rules that say something
    else, is :func:`_same_name`'s.
    """
    changes: List[Change] = []
    for rules in quality_rule_sets(base, new, expose_id, idx):
        changes.extend(
            _added_and_removed(
                _rules_by_name(rules.old, rules.keys, unnamed=_unnamed_key),
                _rules_by_name(rules.new, rules.keys, unnamed=_unnamed_key),
                rules,
            )
        )
    return changes


# ── fields nothing compares ──────────────────────────────────────────────────

_ABSENT = object()


def _at(expose: Mapping[str, Any], dotted: str) -> Any:
    node: Any = expose
    for key in dotted.split("."):
        if not isinstance(node, Mapping) or key not in node:
            return _ABSENT
        node = node[key]
    return node


def diff_not_compared(
    base: Mapping[str, Any], new: Mapping[str, Any], expose_id: str, idx: int
) -> List[Change]:
    """A :class:`NotCompared` field whose value changed: info, saying it was not compared.

    The values are left out: the reader is sent to the contract, and a binding
    or a profile can be large.
    """
    changes: List[Change] = []
    for field, entry in EXPOSE_FIELDS.items():
        if not isinstance(entry, NotCompared) or _at(base, field) == _at(new, field):
            continue
        changes.append(
            Change(
                path=f"exposes[{idx}].{field}",
                kind=KIND_NOT_COMPARED,
                severity=SEV_INFO,
                description=(
                    f"{field} of expose '{expose_id}' changed; not compared ({entry.why}), "
                    "so review it in the contract"
                ),
            )
        )
    return changes


def diff_expose_fields(
    base: Mapping[str, Any], new: Mapping[str, Any], expose_id: str, idx: int
) -> List[Change]:
    """Every rule of this module for one expose both versions declare."""
    return [
        *diff_expose_version(base, new, expose_id, idx),
        *diff_qos(base, new, expose_id, idx),
        *diff_quality_rules(base, new, expose_id, idx),
        *diff_not_compared(base, new, expose_id, idx),
    ]
