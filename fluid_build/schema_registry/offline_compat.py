# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Does the schema a plan registers read what the previous version wrote? Offline.

``fluid plan`` reads the apply's state (a local file, or the backend the state lives in; never
the registry) and the module the contract emits: for each ``confluent_schema`` the state
holds (``before``) and the module asks for (``after``), with the subject's compatibility mode
from ``confluent_subject_config``. That is everything the BACKWARD, FORWARD and FULL rules
need, so the check opens no registry connection and reads no registry: it is
:func:`.compare.reader_changes` applied to two schemas the state and the module already name.
:func:`plan_against_state` puts them in the shape of a saved OpenTofu plan
(``tofu show -json``), which :func:`check_plan` reads, so a saved plan can be checked the same way.

* ``BACKWARD``: the new schema reads records the previous one wrote.
* ``FORWARD``: the previous schema reads records the new one writes.
* ``FULL``: both.
* ``NONE``: anything goes, nothing to check.

``*_TRANSITIVE`` asks the same of every earlier version, and state holds only the last. A
breaking change against the previous version is refused here, since the registry would
refuse it too. A change that passes is reported as checked against the previous version
only: the registry judges the older ones when the schema is registered, and says so.
A subject that is not in state yet (a first version), a deleted one and a change of
schema format have nothing to compare, and are left to the registry.

The rules are the ones ``fluid plan`` applies to a consumed subject (``compare.py``): a
required field added, a nullable field made required, a type the reader cannot read.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Mapping, Optional

#: The resource types the check reads. Both belong to the confluent provider.
_SCHEMA = "confluent_schema"
_CONFIG = "confluent_subject_config"
_BACKWARD = frozenset({"BACKWARD", "BACKWARD_TRANSITIVE", "FULL", "FULL_TRANSITIVE"})
_FORWARD = frozenset({"FORWARD", "FORWARD_TRANSITIVE", "FULL", "FULL_TRANSITIVE"})


@dataclass
class Verdict:
    """What the plan does to one subject's schema, as far as the plan alone can tell."""

    subject: str
    mode: Optional[str]
    #: ``compatible`` (with the previous version), ``incompatible``, ``not-checked``.
    result: str
    detail: str = ""
    errors: List[str] = field(default_factory=list)
    #: What forge's rules pass and the registry may still refuse (see :func:`_open_object_warning`).
    warning: str = ""

    def record(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"subject": self.subject, "result": self.result}
        if self.mode:
            out["mode"] = self.mode
        if self.detail:
            out["detail"] = self.detail
        return out


def _modules(root: Mapping[str, Any]) -> Iterator[Mapping[str, Any]]:
    stack = [root]
    while stack:
        module = stack.pop()
        yield module
        stack.extend(m for m in module.get("child_modules") or [] if isinstance(m, Mapping))


def _prior_modes(shown: Mapping[str, Any]) -> Dict[str, str]:
    """``subject -> mode`` of the subject configs the state holds."""
    root = ((shown.get("prior_state") or {}).get("values") or {}).get("root_module") or {}
    found: Dict[str, str] = {}
    for module in _modules(root):
        for resource in module.get("resources") or []:
            if isinstance(resource, Mapping) and resource.get("type") == _CONFIG:
                values = resource.get("values") or {}
                if values.get("subject_name") and values.get("compatibility_level"):
                    found[str(values["subject_name"])] = str(values["compatibility_level"])
    return found


def _planned_modes(shown: Mapping[str, Any]) -> Dict[str, str]:
    """``subject -> mode`` the plan sets (a mode change lands before the new schema)."""
    found: Dict[str, str] = {}
    for change in shown.get("resource_changes") or []:
        if not isinstance(change, Mapping) or change.get("type") != _CONFIG:
            continue
        after = (change.get("change") or {}).get("after")
        if isinstance(after, Mapping) and after.get("subject_name"):
            level = after.get("compatibility_level")
            if level:
                found[str(after["subject_name"])] = str(level)
    return found


def _columns(text: str, data_format: str) -> List[Dict[str, Any]]:
    from .clients import parse_schema
    from .schemas import writer_columns

    return writer_columns(parse_schema(text), data_format)[0]


def _changes(
    subject: str, before: Mapping[str, Any], after: Mapping[str, Any], mode: str
) -> List[str]:
    """The refusals for one schema update under ``mode``."""
    from .compare import describe, reader_changes

    data_format = str(after.get("format") or "").upper()
    old = _columns(str(before["schema"]), data_format)
    new = _columns(str(after["schema"]), data_format)
    errors: List[str] = []
    if mode in _BACKWARD:
        broken = reader_changes(new, old, data_format=data_format, topic=subject)
        if broken:
            errors.append(
                f"subject {subject!r} ({mode}): the new schema cannot read records the "
                f"previous version wrote: {describe(broken)}"
            )
    if mode in _FORWARD:
        broken = reader_changes(old, new, data_format=data_format, topic=subject)
        if broken:
            errors.append(
                f"subject {subject!r} ({mode}): the previous version cannot read records the "
                f"new schema writes: {describe(broken)}"
            )
    return errors


def check_plan(shown: Mapping[str, Any]) -> List[Verdict]:
    """One :class:`Verdict` per ``confluent_schema`` the saved plan updates in place or replaces."""
    modes = {**_prior_modes(shown), **_planned_modes(shown)}
    verdicts: List[Verdict] = []
    for change in shown.get("resource_changes") or []:
        if not isinstance(change, Mapping) or change.get("type") != _SCHEMA:
            continue
        detail = change.get("change") or {}
        before, after = detail.get("before"), detail.get("after")
        if not isinstance(before, Mapping) or not isinstance(after, Mapping):
            continue  # a first version or a deletion: nothing to compare
        if not before.get("schema") or not after.get("schema"):
            continue
        if before.get("schema") == after.get("schema"):
            continue
        subject = str(after.get("subject_name") or before.get("subject_name") or "")
        mode = modes.get(subject)
        if mode is None or mode.upper() == "NONE":
            verdicts.append(
                Verdict(
                    subject,
                    mode,
                    "not-checked",
                    (
                        "no compatibility rule is set on the subject"
                        if mode is None
                        else "the subject's mode is NONE: every change is allowed"
                    ),
                )
            )
            continue
        mode = mode.upper()
        if str(before.get("format") or "").upper() != str(after.get("format") or "").upper():
            verdicts.append(
                Verdict(
                    subject,
                    mode,
                    "not-checked",
                    "the schema format changes, which the registry judges",
                )
            )
            continue
        try:
            if _columns(str(before["schema"]), str(before.get("format") or "")) == _columns(
                str(after["schema"]), str(after.get("format") or "")
            ):
                continue  # the same columns, however the registry spells them
            errors = _changes(subject, before, after, mode)
            warning = "" if errors else _open_object_warning(before, after, mode)
        except Exception as exc:  # noqa: BLE001 - an unreadable schema is the registry's to judge
            verdicts.append(
                Verdict(
                    subject,
                    mode,
                    "not-checked",
                    f"a schema could not be read here ({type(exc).__name__}); the registry decides",
                )
            )
            continue
        if errors:
            verdicts.append(Verdict(subject, mode, "incompatible", errors=errors))
            continue
        note = (
            "compatible with the previous version; the registry checks the earlier ones "
            f"when it registers the schema ({mode})"
            if mode.endswith("_TRANSITIVE")
            else "compatible with the previous version"
        )
        verdicts.append(Verdict(subject, mode, "compatible", note, warning=warning))
    return verdicts


def _open_object_warning(before: Mapping[str, Any], after: Mapping[str, Any], mode: str) -> str:
    """A warning for a JSON Schema change that forge's reader rules pass and the registry's
    rules for an open content model may refuse.

    forge reads a JSON subject as its columns: a column added is readable by the new schema, a
    column removed no longer read. Confluent's JSON Schema checker also asks what an object
    that is open (no ``additionalProperties: false``) allows: a property added to it is a
    FORWARD-compatible change only, and one removed from it a BACKWARD-compatible change only.
    So a BACKWARD subject gets a warning for a column added, a FORWARD one for a column removed,
    and FULL for either; Avro has no such case.
    """
    data_format = str(after.get("format") or "").upper()
    if data_format != "JSON":
        return ""
    old = {str(c["name"]) for c in _columns(str(before["schema"]), data_format)}
    new = {str(c["name"]) for c in _columns(str(after["schema"]), data_format)}
    changed = []
    if mode in _BACKWARD and new - old:
        changed.append(f"added {', '.join(repr(n) for n in sorted(new - old))}")
    if mode in _FORWARD and old - new:
        changed.append(f"removed {', '.join(repr(n) for n in sorted(old - new))}")
    if not changed:
        return ""
    return (
        f"the schema {' and '.join(changed)} on an object that is open to other properties; "
        "the registry's JSON Schema rules decide for an open object and may refuse it where "
        "forge's rules pass it: run `fluid plan` against the registry (tofu plan) to confirm"
    )


def errors_of(verdicts: List[Verdict]) -> List[str]:
    return [message for verdict in verdicts for message in verdict.errors]


def plan_against_state(
    state: List[Mapping[str, Any]], emitted: Mapping[str, Mapping[str, Any]]
) -> Dict[str, Any]:
    """A saved-plan shaped document: what ``state`` holds (``tofu show -json`` resources) against
    the ``emitted`` module's resources, for the subjects the module registers."""

    def held(kind: str) -> Dict[str, Mapping[str, Any]]:
        found: Dict[str, Mapping[str, Any]] = {}
        for resource in state:
            values = resource.get("values") if isinstance(resource, Mapping) else None
            if (
                isinstance(resource, Mapping)
                and resource.get("type") == kind
                and isinstance(values, Mapping)
            ):
                found[str(values.get("subject_name"))] = values
        return found

    changes: List[Dict[str, Any]] = []
    for kind in (_CONFIG, _SCHEMA):
        previous = held(kind)
        for body in (emitted.get(kind) or {}).values():
            subject = str(body.get("subject_name"))
            changes.append(
                {
                    "type": kind,
                    "change": {"before": previous.get(subject), "after": dict(body)},
                }
            )
    return {"resource_changes": changes}
