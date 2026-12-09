# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The rules and policies a managed Flink output declares, and what the job does with them.

A managed job writes the table in the clear and checks no column rule, so a rule is never
silently dropped. A rule declared at ``warn`` or ``info`` is reported as not enforced; one
declared at ``error`` or ``critical`` (or with no severity, as every ``validationRules`` entry)
refuses the build, and so does a policy: masking, privacy, row filters, column restrictions
and classification are never "not enforced".
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from fluid_build.severity import INFO_SEVERITIES, WARNING_SEVERITIES

#: Declared severities that may stay unenforced. Anything else, a missing or an unknown
#: severity included, is read as ``error``.
_ADVISORY = WARNING_SEVERITIES | INFO_SEVERITIES

#: The nested keys of a column that hold a type, walked for rules and policies.
_NESTED = ("fields", "element", "key", "value")


@dataclass(frozen=True)
class DeclaredRule:
    """One rule of a managed build's output or stream, where it is declared."""

    path: str  # for example exposes[0].contract.schema[2].quality[0]
    rule_id: str
    severity: str  # as declared; "error" when none is

    @property
    def advisory(self) -> bool:
        return self.severity.strip().lower() in _ADVISORY

    def label(self) -> str:
        return f"{self.rule_id!r} ({self.path})"


@dataclass(frozen=True)
class Declared:
    """What one managed build declares: its rules, and the policies it may not carry."""

    build_id: str
    rules: tuple[DeclaredRule, ...]
    policies: tuple[str, ...]

    @property
    def blocking(self) -> tuple[DeclaredRule, ...]:
        return tuple(r for r in self.rules if not r.advisory)

    @property
    def unenforced(self) -> tuple[DeclaredRule, ...]:
        return tuple(r for r in self.rules if r.advisory)


def declared_by(
    expose: Mapping[str, Any], expose_index: int, stream: Any, build_id: str
) -> Declared:
    """Every rule and policy on the managed output ``expose`` and on the build's ``stream``."""
    rules: list[DeclaredRule] = []
    policies: list[str] = []
    base = f"exposes[{expose_index}]"
    if expose.get("policy"):
        policies.append(f"{base}.policy")
    declared_contract = expose.get("contract")
    contract: Mapping[str, Any] = (
        declared_contract if isinstance(declared_contract, Mapping) else {}
    )
    for where, items in (
        (f"{base}.quality", expose.get("quality")),
        (f"{base}.contract.quality", contract.get("quality")),
    ):
        _inline_rules(items, where, rules)
    dq = contract.get("dq")
    if dq:
        if not isinstance(dq, Mapping):
            rules.append(DeclaredRule(f"{base}.contract.dq", "dq", "error"))
        else:
            found = dq.get("rules")
            if isinstance(found, list):
                for i, item in enumerate(found):
                    rules.append(_rule(item, f"{base}.contract.dq.rules[{i}]", i))
            elif found is not None:
                rules.append(DeclaredRule(f"{base}.contract.dq.rules", "rules", "error"))
            for key in sorted(set(dq) - {"rules", "monitoring", "tags", "labels"}):
                rules.append(DeclaredRule(f"{base}.contract.dq.{key}", str(key), "error"))
    _walk(contract.get("schema"), f"{base}.contract.schema", rules, policies)
    if isinstance(stream, Mapping):
        label = f"builds[{build_id}].properties.stream"
        _walk(stream.get("schema"), f"{label}.schema", rules, policies)
        key = stream.get("key")
        if isinstance(key, Mapping):
            _walk(key.get("schema"), f"{label}.key.schema", rules, policies)
    return Declared(build_id, tuple(rules), tuple(policies))


def _severity(item: Any) -> str:
    value = item.get("severity") if isinstance(item, Mapping) else None
    return value if isinstance(value, str) and value.strip() else "error"


#: The keys a rule may name itself with, in the order they are read: a dq rule's ``id``, an
#: ODCS check's ``name`` or ``metric``, a simplified SQL rule's ``rule``.
_ID_KEYS = ("id", "name", "rule", "metric")


def _rule(item: Any, path: str, index: int) -> DeclaredRule:
    ident = next(
        (
            item[k]
            for k in _ID_KEYS
            if isinstance(item, Mapping) and isinstance(item.get(k), str) and item[k]
        ),
        None,
    )
    return DeclaredRule(
        path, ident if isinstance(ident, str) and ident else f"#{index}", _severity(item)
    )


def _inline_rules(items: Any, path: str, rules: list[DeclaredRule]) -> None:
    if not items:
        return
    if not isinstance(items, list):
        rules.append(DeclaredRule(path, "quality", "error"))
        return
    for i, item in enumerate(items):
        rules.append(_rule(item, f"{path}[{i}]", i))


def _walk(node: Any, path: str, rules: list[DeclaredRule], policies: list[str]) -> None:
    """Collect rules and policies of a column list, or of a nested type, at any depth."""
    if isinstance(node, list):
        for i, child in enumerate(node):
            name = child.get("name") if isinstance(child, Mapping) else None
            _walk(
                child,
                f"{path}[{i}]" if not isinstance(name, str) else f"{path}.{name}",
                rules,
                policies,
            )
        return
    if not isinstance(node, Mapping):
        return
    if node.get("policy"):
        policies.append(f"{path}.policy")
    quality = node.get("quality")
    if quality:
        if isinstance(quality, list):
            for i, item in enumerate(quality):
                rules.append(_rule(item, f"{path}.quality[{i}]", i))
        else:
            rules.append(DeclaredRule(f"{path}.quality", "quality", "error"))
    validation = node.get("validationRules")
    if validation:
        if isinstance(validation, list):
            for i, item in enumerate(validation):
                kind = item.get("type") if isinstance(item, Mapping) else None
                label = f"{kind}" if isinstance(kind, str) else f"#{i}"
                rules.append(DeclaredRule(f"{path}.validationRules[{i}]", label, "error"))
        else:
            rules.append(DeclaredRule(f"{path}.validationRules", "validationRules", "error"))
    for key in _NESTED:
        child = node.get(key)
        if child is not None:
            _walk(child, f"{path}.{key}", rules, policies)


def refuse_unenforced(declared: Declared) -> None:
    """Refuse a policy, and a rule the job would have to enforce, naming the fix.

    The fixes are those that work today: declare a rule at ``warn`` severity, so it is
    reported as not enforced, or declare it on an expose a batch build writes.
    """
    if declared.policies:
        raise ValueError(
            f"Managed Flink build {declared.build_id}: {declared.policies[0]} is a policy "
            "(privacy, masking, row filters, column restrictions or classification), and the "
            "job writes the table in the clear, so it is refused rather than left unenforced. "
            "Remove it from the managed output, or serve those columns from an expose a batch "
            "build writes"
        )
    if declared.blocking:
        first = declared.blocking[0]
        more = f" (and {len(declared.blocking) - 1} more)" if len(declared.blocking) > 1 else ""
        raise ValueError(
            f"Managed Flink build {declared.build_id} does not enforce the rule {first.label()}"
            f"{more}, and it is declared at {first.severity} severity, which must block. "
            "Declare it at warn severity, so it is reported as not enforced, or move the rule "
            "to an expose a batch build writes"
        )


def unenforced_rules(contract: Mapping[str, Any]) -> dict[str, tuple[DeclaredRule, ...]]:
    """The rules each managed build leaves unenforced, by build id; builds with none are absent.

    Only the rules that compile (``refuse_unenforced`` passed) can be asked for here, so every
    rule returned is advisory.
    """
    from fluid_build.streaming.compiler import managed_builds

    found: dict[str, tuple[DeclaredRule, ...]] = {}
    for build in managed_builds(contract):
        outputs = build.get("outputs")
        if not isinstance(outputs, list) or len(outputs) != 1:
            continue
        for index, expose in enumerate(contract.get("exposes") or []):
            if isinstance(expose, Mapping) and expose.get("exposeId") == outputs[0]:
                props = build.get("properties")
                stream = props.get("stream") if isinstance(props, Mapping) else None
                declared = declared_by(expose, index, stream, str(build.get("id")))
                if declared.unenforced:
                    found[str(build.get("id"))] = declared.unenforced
    return found


def refuse_ungranted_access(contract: Mapping[str, Any], expose_id: str, build_id: str) -> None:
    """Refuse a root ``accessPolicy`` grant that covers the managed output, or one unreadable.

    The job cannot grant on the table it writes: every catalog this lane reaches is an
    Iceberg REST one and none has a grant API forge calls, so a grant covering the table
    would go unapplied. A grant scoped to other exposes does not touch it. Root
    ``governance`` may carry Lake Formation settings (they act on Glue, not on a REST
    table); any other key of it is refused by name.
    """
    from fluid_build.providers._access_grants import parse_grant_scope

    governance = contract.get("governance")
    if governance:
        if not isinstance(governance, Mapping):
            raise ValueError(f"Managed Flink build {build_id}: governance is not readable")
        extra = sorted(str(key) for key in set(governance) - {"lakeFormation"})
        if extra:
            raise ValueError(
                f"Managed Flink build {build_id} cannot enforce governance.{extra[0]}; only "
                "governance.lakeFormation, which does not touch an Iceberg REST table, may stay"
            )
    policy = contract.get("accessPolicy")
    if not policy:
        return
    grants = policy.get("grants") if isinstance(policy, Mapping) else None
    unknown = (
        sorted(str(key) for key in set(policy) - {"grants"}) if isinstance(policy, Mapping) else []
    )
    if not isinstance(policy, Mapping) or unknown or not isinstance(grants, list):
        raise ValueError(
            f"Managed Flink build {build_id}: accessPolicy is not readable as a list of grants"
            + (f" (unknown key {unknown[0]!r})" if unknown else "")
            + ", so it cannot be checked against the managed output"
        )
    for position, grant in enumerate(grants):
        resources = grant.get("resources") if isinstance(grant, Mapping) else None
        if not isinstance(grant, Mapping) or not (
            resources is None
            or (isinstance(resources, list) and all(isinstance(r, str) for r in resources))
        ):
            raise ValueError(
                f"Managed Flink build {build_id}: accessPolicy.grants[{position}] is not "
                "readable, so it cannot be checked against the managed output"
            )
        scope = parse_grant_scope(resources or ())
        who = grant.get("principal") if isinstance(grant.get("principal"), str) else "a principal"
        if scope.unevaluable:
            raise ValueError(
                f"Managed Flink build {build_id}: accessPolicy.grants[{position}] for {who} "
                f"scopes itself with {scope.unevaluable[0]!r}, which cannot be placed on an "
                "expose. Name each expose by id with resources, for example "
                "$.exposes[?(@.exposeId=='<id>')]"
            )
        if scope.covers(expose_id):
            raise ValueError(
                f"Managed Flink build {build_id}: accessPolicy.grants[{position}] gives {who} "
                f"access to {expose_id}, the table this job writes, and its Iceberg REST "
                "catalog has no grant API forge calls, so the grant would not be applied. "
                f"Scope the grant to the batch exposes with resources, or grant on {expose_id} "
                "through a catalog that has a grant API, with fluid policy apply"
            )


def rule_findings(contract: Mapping[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """What ``fluid verify`` reports for each rule a managed build leaves unenforced.

    One entry per rule, at the severity it was declared with: it did not pass, and it was
    not executed. A rule nothing enforces never reads as satisfied.
    """
    return {
        build_id: [
            {
                "rule": rule.rule_id,
                "path": rule.path,
                "severity": rule.severity,
                "passed": False,
                "actual": "not executed",
            }
            for rule in found
        ]
        for build_id, found in unenforced_rules(contract).items()
    }


def not_enforced_notes(contract: Mapping[str, Any]) -> list[str]:
    """The notes ``fluid validate`` shows for those rules: they never fail ``--strict``."""
    return [
        f"Managed Flink build {build_id}: the rule {rule.label()} is declared at "
        f"{rule.severity} severity and the job does not enforce it; fluid verify reports it "
        "as not executed"
        for build_id, found in unenforced_rules(contract).items()
        for rule in found
    ]


def without_rules(schema: Any) -> Any:
    """The column list with its rules taken out, as the digest of a job should read it.

    A rule the job does not enforce changes nothing the job does, so adding, editing or
    removing one must not roll the deployment. Everything else is kept as written.
    """
    if isinstance(schema, list):
        return [without_rules(item) for item in schema]
    if isinstance(schema, Mapping):
        return {
            key: without_rules(value)
            for key, value in schema.items()
            if key not in ("quality", "validationRules")
        }
    return schema
