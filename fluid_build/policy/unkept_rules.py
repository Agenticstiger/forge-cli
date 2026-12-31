# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""No access where a rule on rows or columns cannot be kept.

An expose can limit what its readers see: ``policy.privacy.rowLevelPolicy``,
``policy.authz.rowFilters`` and ``policy.authz.columnRestrictions``. ``fluid apply`` refuses
what its emitters cannot write; this covers the two other ways access is given.

``fluid policy compile``, for each kind of binding that would give access past a rule:

* A **Lakekeeper** grant covers the whole table, and ``fluid policy apply`` writes it: the
  contract is refused, whatever its version.
* A binding that ``policy apply`` does not write (an IAM statement on AWS, which reads the files
  past a Lake Formation filter; a Snowflake grant on a relation whose rule ``fluid apply``
  refuses to write) only describes access. From FLUID 0.8.0 it is left out, with a warning,
  so a contract that ``fluid apply`` holds to its rules keeps running.
* The Google Cloud entries are read from the module itself, so they hold the rules, and there
  is none for a contract ``fluid apply`` refuses.

``fluid mcp output-port serve`` gives rows to its callers. It applies row filters and column
restrictions itself, not ``rowLevelPolicy``, so it serves no expose that declares one.

A rule stands on one expose and means the table: a grant on another expose of that table reads
past it too. The output port serves each expose by its own rules, as for columns
(:mod:`fluid_build.policy.shared_table`), and says when another expose of the table limits rows.
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from .._schema_versions import at_least
from ..util.excerpt import excerpt
from ._common import iter_exposes

#: The first version whose descriptive bindings are left out; its own previews are included.
SINCE = "0.8.0-preview.1"

#: The first version whose expose with a ``rowLevelPolicy`` the gateway does not serve.
#: ``None`` is every version; ``SINCE`` here holds it for 0.8.0 and later only.
SERVED_SINCE: Optional[str] = None

_ROW_POLICY = "policy.privacy.rowLevelPolicy"


class UnkeptRuleError(ValueError):
    """A grant ``policy apply`` would write gives access past a rule on rows or columns."""


def declared_rules(exposure: Mapping[str, Any]) -> List[str]:
    """The rules on rows and columns ``exposure`` declares, by field."""
    policy = exposure.get("policy")
    policy = policy if isinstance(policy, Mapping) else {}
    found: List[str] = []
    for block, key in (
        ("privacy", "rowLevelPolicy"),
        ("authz", "rowFilters"),
        ("authz", "columnRestrictions"),
    ):
        held = policy.get(block)
        if isinstance(held, Mapping) and held.get(key):
            found.append(f"policy.{block}.{key}")
    return found


def _name(exposure: Mapping[str, Any]) -> str:
    return excerpt(str(exposure.get("exposeId") or exposure.get("id") or "?"))


def _rules_on_table(
    exposure: Mapping[str, Any], exposes: Sequence[Mapping[str, Any]]
) -> Dict[str, List[str]]:
    """The rules on the table of ``exposure``, by the text that says where they stand: its own,
    and those of every other of ``exposes`` that names the table."""
    from .shared_table import names_one_table

    found: Dict[str, List[str]] = {}
    if own := declared_rules(exposure):
        found["it declares"] = own
    for other in exposes:
        theirs = [] if other is exposure else declared_rules(other)
        if theirs and names_one_table(exposure, other):
            found[f"expose '{_name(other)}', on the same table, declares"] = theirs
    return found


def may_refuse(contract: Mapping[str, Any]) -> bool:
    """Whether ``contract`` has a Lakekeeper table with a rule, the one thing
    :func:`refuse_lakekeeper_grants` refuses."""
    from .lakekeeper import is_lakekeeper_binding

    return any(
        declared_rules(exposure) and is_lakekeeper_binding(exposure.get("binding"))
        for exposure in iter_exposes(dict(contract))
    )


def refuse_lakekeeper_grants(
    bindings: Sequence[Mapping[str, Any]], exposes: Sequence[Mapping[str, Any]]
) -> None:
    """Raise :class:`UnkeptRuleError` for each expose of ``exposes`` that declares a rule on a
    table one of the Lakekeeper ``bindings`` grants, through whichever expose it is granted."""
    from .lakekeeper import is_lakekeeper_binding, table_key_of

    granted = {table_key_of(binding) for binding in bindings}
    found: Dict[str, str] = {}
    for exposure in exposes:
        rules = declared_rules(exposure)
        binding = exposure.get("binding")
        if rules and is_lakekeeper_binding(binding) and table_key_of(binding) in granted:
            found[_name(exposure)] = ", ".join(rules)
    if found:
        listed = "; ".join(f"exposes[{name}] declares {rules}" for name, rules in found.items())
        raise UnkeptRuleError(
            f"{listed}, and Lakekeeper grants whole tables: fluid policy apply would give every "
            "row and column. Nothing was written. Enforce the rule in the query engine that "
            "reads the table and grant that engine's identity in Lakekeeper itself, or remove "
            "the rule from the expose if everybody who is granted may read everything."
        )


def _snowflake_refusal(contract: Mapping[str, Any], exposure: Mapping[str, Any]) -> Optional[str]:
    """What ``fluid apply`` refuses this Snowflake expose with, or ``None``."""
    from ..iac.base import UnsupportedBindingError
    from ..iac.providers.snowflake import SnowflakeIacPlugin

    try:
        SnowflakeIacPlugin().emit({**contract, "exposes": [exposure]}, ())
    except UnsupportedBindingError as exc:
        return str(exc)
    return None


def _why_not_kept(
    contract: Mapping[str, Any], exposure: Mapping[str, Any], provider: str
) -> Optional[str]:
    """Why a binding of ``provider`` gives access past the rules of ``exposure``, or ``None``."""
    if provider == "gcp":
        return None
    if provider == "snowflake":
        refusal = _snowflake_refusal(contract, exposure)
        return None if refusal is None else f"fluid apply cannot write the rule there ({refusal})"
    if provider == "aws":
        return "an IAM statement reads the files and the table past it"
    return f"a {excerpt(provider)} binding holds no rule"


def leave_out_unkept(
    contract: Mapping[str, Any],
    bindings: List[Dict[str, Any]],
    granted: Sequence[Tuple[Mapping[str, Any], Mapping[str, Any]]],
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """``(bindings to write, warnings)``: from FLUID 0.8.0 without those of ``granted``
    (``(exposure, binding)``) that would give access past a rule, with one warning for each
    reader of each expose."""
    if not at_least(contract.get("fluidVersion"), SINCE):
        return bindings, []
    left: Set[int] = set()
    warnings: Dict[Tuple[str, str], str] = {}
    reasons: Dict[Tuple[int, str], Optional[str]] = {}
    exposes = iter_exposes(dict(contract))
    ruled: Dict[int, Dict[str, List[str]]] = {}
    for exposure, binding in granted:
        rules = ruled.get(id(exposure))
        if rules is None:
            rules = ruled[id(exposure)] = _rules_on_table(exposure, exposes)
        if not rules:
            continue
        provider = str(binding.get("provider"))
        key = (id(exposure), provider)
        if key not in reasons:
            reasons[key] = _why_not_kept(contract, exposure, provider)
        why = reasons[key]
        if why is None:
            continue
        left.add(id(binding))
        reader, name = excerpt(str(binding.get("principal"))), _name(exposure)
        declared = "; ".join(f"{where} {', '.join(fields)}" for where, fields in rules.items())
        warnings.setdefault(
            (reader, name),
            f"No binding was written for {reader} on expose '{name}': {declared}, and {why}. "
            "fluid apply gives the access where it can keep the rule (Lake Formation, for "
            "example).",
        )
    return [b for b in bindings if id(b) not in left], list(warnings.values())


def served_refusal(contract: Mapping[str, Any], exposure: Mapping[str, Any]) -> Optional[str]:
    """Why ``fluid mcp output-port serve`` serves nothing of ``exposure``, or ``None``.

    The gateway applies ``policy.authz.rowFilters`` and ``columnRestrictions`` itself. It does
    not apply ``policy.privacy.rowLevelPolicy``: every caller would read every row.
    """
    if SERVED_SINCE is not None and not at_least(contract.get("fluidVersion"), SERVED_SINCE):
        return None
    if _ROW_POLICY not in declared_rules(exposure):
        return None
    return (
        f"expose {_name(exposure)!r} declares {_ROW_POLICY}, which the gateway does not apply, "
        "so nothing is served. Write the rule as policy.authz.rowFilters, which the gateway "
        "applies, or serve a table that holds only the rows every caller may read."
    )


def served_beside_a_rule(contract: Mapping[str, Any], exposure: Mapping[str, Any]) -> Optional[str]:
    """What the person who serves ``exposure`` is told when it limits no rows and another expose
    of its table does; ``None`` otherwise."""
    from .shared_table import names_one_table

    def row_rules(each: Mapping[str, Any]) -> List[str]:
        return [rule for rule in declared_rules(each) if not rule.endswith("columnRestrictions")]

    if row_rules(exposure):
        return None
    for other in iter_exposes(dict(contract)):
        if other is not exposure and row_rules(other) and names_one_table(exposure, other):
            return (
                f"exposes[{_name(other)}] and exposes[{_name(exposure)}] name one table. "
                f"exposes[{_name(other)}] limits its rows ({', '.join(row_rules(other))}), and "
                f"exposes[{_name(exposure)}] does not, so every caller of this port reads every "
                f"row. Write the rule in exposes[{_name(exposure)}] too, or bind it to a view "
                "that holds only the rows every caller may read."
            )
    return None
