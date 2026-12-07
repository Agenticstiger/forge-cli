# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The contract's ``privacy`` block (schema 0.7.7 preview), enforced on a profile.

The block is the data owner's rules for a release of the product's records, and a profile is
such a release. Each rule only tightens what forge does without it, except
``formalDpRequired: false``, the owner's opt-in to an output-checked profile:

* an output-checked profile (no differential privacy) is refused unless the block says
  ``formalDpRequired: false``; a contract without the block keeps the ``--allow-non-dp-release``
  opt-in;
* an output-checked profile withholds a cell of fewer than ``minimumCell`` records, the default
  check's threshold of 10 raised, and states the raised rule under its own name;
* an output-checked profile publishes nothing about a sensitive column: the profile is planned
  from the contract with the column taken out of its expose, so no statistic, relationship,
  fact, query, history or table released whole reads it, and the report names it as not
  profiled. The one read of such a column is as a contributor key
  (``policy.privacy.contributorKey``): its values only group the contributors of a table and
  are never published;
* a column the contract itself ties to a sensitive one is withheld with it, since its values are
  the sensitive column's: a relationship's ``fromColumns`` and ``toColumns`` hold the same
  values pair by pair, so does each of its ``sharedColumns`` with the target's column of that
  name, columns that carry one ``sharedAttribute`` hold one value, a validity window's end is
  the next version's start, an entity's ``lifecycle.activation`` is the start of its first
  version, a ``dependency`` invariant's ``to`` columns are a function of its ``from`` columns
  (and the reverse with ``bothWays``), and a ``derive`` invariant's target is a function of the
  columns its ``expr`` reads, through a relationship too (and the column itself when the
  ``expr`` is that one column bare). A tie of a tie is withheld too. Only equality and
  derivation the contract declares are followed; a correlation the records happen to show,
  and so one the contract does not declare, is out of scope, as is a statistic that is not a
  column's;
* a private release states at most ``maxRho`` and is made for the block's privacy unit.

The pattern is the one databases that hold the owner's policy next to the data follow:
BigQuery's analysis rules refuse a query whose epsilon is above the rule's
``max_epsilon_per_query`` and fix the ``privacy_unit_column``, Snowflake's aggregation and
projection policies set a minimum group size and keep a column from being projected, and
ACRO's ``safe_threshold`` is set by the environment's administrator, not by the analyst.

Every refusal fails closed, by name: it names the block's member and the flag, never a count
of records, and it comes before any record is read.
"""

from __future__ import annotations

import copy
from dataclasses import replace
from typing import Any, Dict, FrozenSet, Mapping, Optional, Sequence, Tuple

from fluid_build.forge_datamodel.privacy_policy import (
    SENSITIVE_REASON,
    TIED_REASON_PREFIX,
    PolicyBroken,
    PrivacyPolicy,
    read_policy,
)
from fluid_build.forge_datamodel.privacy_ties import withheld_columns, withheld_reasons
from fluid_build.policy._common import iter_exposes
from fluid_build.profiler import disclosure
from fluid_build.profiler.runner import ProfileError

#: The name an output check states when the block raises its minimum cell.
RAISED_RULE_NAME = "contract-privacy"

_NOTHING_READ = "nothing: no record was read"


__all__ = [
    "RAISED_RULE_NAME",
    "SENSITIVE_REASON",
    "TIED_REASON_PREFIX",
    "PolicyRefused",
    "check_release",
    "output_rule",
    "policy_of",
    "refuse_every_column_withheld",
    "refuse_output_checked",
    "withheld_columns",
    "withheld_reasons",
    "without_columns",
]


class PolicyRefused(ProfileError):
    """A profile the contract's ``privacy`` block does not allow. ``event`` is a stable code."""

    def __init__(self, event: str, message: str, context: Optional[Dict[str, str]] = None):
        super().__init__(event, message, {"read": _NOTHING_READ, **dict(context or {})})


def policy_of(contract: Mapping[str, Any]) -> Optional[PrivacyPolicy]:
    """The block, read; a block that cannot be enforced as written refuses the profile."""
    try:
        return read_policy(contract)
    except PolicyBroken as exc:
        raise PolicyRefused(
            "profile_privacy_policy_invalid",
            f"the contract's privacy block cannot be enforced: {exc}",
            {"next": "correct the block (`fluid validate` names what is wrong), then profile"},
        ) from None


def refuse_output_checked(policy: Optional[PrivacyPolicy]) -> None:
    """Refuse an output-checked profile when the block requires a formal guarantee."""
    if policy is not None and policy.formal_dp_required:
        raise PolicyRefused(
            "profile_policy_needs_formal_privacy",
            "the contract's privacy block requires a formal guarantee (formalDpRequired is "
            "true, or left to its default of true), and an output-checked profile holds none",
            {
                "next": (
                    "release it with --request, --privacy-unit, --rho and --release-record; or "
                    "the data owner sets privacy.formalDpRequired: false in the contract to opt "
                    "in to an output-checked profile"
                ),
            },
        )


def output_rule(
    policy: Optional[PrivacyPolicy], rule: disclosure.DisclosureRule
) -> disclosure.DisclosureRule:
    """*rule* with its minimum cell raised to the block's ``minimumCell``, never lowered."""
    if policy is None or policy.minimum_cell <= rule.minimum_cell:
        return rule
    return replace(rule, name=RAISED_RULE_NAME, minimum_cell=policy.minimum_cell)


def refuse_every_column_withheld(
    contract: Mapping[str, Any],
    withheld: Mapping[str, FrozenSet[str]],
    expose_ids: Sequence[str],
) -> None:
    """Refuse a profile of an expose whose every declared column the block withholds."""
    from fluid_build.forge_datamodel.semantics_builder import declared_columns

    for expose in iter_exposes(dict(contract)):
        expose_id = expose.get("exposeId")
        if expose_id not in expose_ids or not withheld.get(expose_id):  # type: ignore[arg-type]
            continue
        declared = set(declared_columns(expose))
        if declared and declared <= withheld[expose_id]:  # type: ignore[index]
            raise PolicyRefused(
                "profile_policy_withholds_every_column",
                f"the contract's privacy block lists, or ties to a column it lists, every column of "
                f"exposes[{expose_id}] in sensitiveColumns, so an output-checked profile has "
                "nothing it may read",
                {"next": "release it under differential privacy, or leave the expose out"},
            )


def without_columns(
    contract: Mapping[str, Any], withheld: Mapping[str, FrozenSet[str]]
) -> Mapping[str, Any]:
    """*contract* with each withheld column taken out of its expose's ``contract.schema``.

    The contract's own object is left as it is: the copy is what the profile plans from, so a
    column it does not declare is read by nothing.
    """
    if not withheld:
        return contract
    seen = copy.deepcopy(dict(contract))
    for expose in iter_exposes(seen):
        expose_id = expose.get("exposeId")
        held = withheld.get(expose_id) if isinstance(expose_id, str) else None
        body = expose.get("contract")
        if not held or not isinstance(body, Mapping):
            continue
        schema = body.get("schema")
        if not isinstance(schema, list):
            continue
        # A new dict, whatever mapping the loader gave: the column must be gone from the copy.
        expose["contract"] = {
            **body,
            "schema": [
                entry
                for entry in schema
                if not (
                    isinstance(entry, Mapping)
                    and isinstance(entry.get("name"), str)
                    and entry["name"] in held
                )
            ],
        }
    return seen


def _next_step(rederive: bool, rederived: str, direct: str) -> Dict[str, str]:
    """The ``next`` text of a refused release: a re-derived release takes its unit and loss from
    its release record, so the flags that name them do not apply and the step differs."""
    return {"next": rederived if rederive else direct}


def check_release(
    policy: Optional[PrivacyPolicy],
    *,
    rho: Any,
    unit: str,
    unit_key: Optional[Tuple[str, ...]],
    release_table: Optional[str],
    follows: bool,
    rederive: bool,
) -> None:
    """Refuse a private release the block does not allow: a loss above ``maxRho``, another unit.

    The unit is the block's when the release names its expose, and, when the block names a
    key, that one key column alone. Without a key, a release that takes an entity as several
    rows of the expose, or as a row with the rows that follow it, protects a larger unit than
    one row, so it is taken.
    """
    if policy is None:
        return
    source = "the release record states" if rederive else "--rho is"
    if policy.max_rho is not None and rho > policy.max_rho:
        raise PolicyRefused(
            "profile_release_rho_above_policy",
            f"{source} above the contract's privacy.maxRho {policy.max_rho_text}",
            _next_step(
                rederive,
                f"make a new release at --rho {policy.max_rho_text} or less, with a new "
                "release record",
                f"give --rho {policy.max_rho_text} or less",
            ),
        )
    if policy.unit_expose is None:
        return
    if unit != policy.unit_expose:
        raise PolicyRefused(
            "profile_release_unit_not_policy",
            f"the release's privacy unit {unit!r} is not the contract's privacy.unit.expose "
            f"{policy.unit_expose!r}",
            _next_step(
                rederive,
                f"make a new release with privacy unit {policy.unit_expose}, with a new "
                "release record, or change privacy.unit.expose in the contract",
                f"release with --privacy-unit {policy.unit_expose}",
            ),
        )
    if policy.unit_key is None:
        return
    if follows or release_table not in (None, unit) or unit_key != (policy.unit_key,):
        raise PolicyRefused(
            "profile_release_unit_not_policy",
            f"the contract's privacy unit is an entity of {policy.unit_expose!r} by its key "
            f"column {policy.unit_key!r}, and the release takes another entity",
            _next_step(
                rederive,
                f"make a new release of {policy.unit_expose} itself by its key column "
                f"{policy.unit_key}, with no release table and no follow, and a new release "
                "record, or change privacy.unit in the contract",
                f"release {policy.unit_expose} itself with --unit-key "
                f"{policy.unit_key}, with no --release-table and no --follow",
            ),
        )
