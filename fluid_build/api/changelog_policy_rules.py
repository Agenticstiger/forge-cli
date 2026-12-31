# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Who may use the data, and where it may lie, in the version diff.

Two blocks of a contract let callers or regions in and out by an allow list and a deny list:
``exposes[].policy.agentPolicy`` (AI models and use cases) and the root ``sovereignty``
(cloud regions). A changed list is not graded by what was written into it but by what it does:
each name either list holds, and any other name, is let in or not before and after. So a model
moved from "not allowed" to "denied" is no change of access, and a first allow list shuts out
everybody it does not name.

The two read an empty allow list differently, as the code that enforces them does. For AI it
lets nobody in (``output_ports/mcp/policy.py``, which a test holds this module to); for regions
it is no limit (``policy/sovereignty.py``).

Access to the data follows the reader: AI access lost is breaking, access gained is not, and is
named. Residency is a promise both ways. A tighter rule may make the data move, and a looser one
lets it leave the place a reader was told it stays in, so both are breaking, each under a kind
of its own. Only what refuses counts: a rule that ``enforcementMode`` audit or advisory merely
logs moves no data and keeps none in place, so a change of it is named and not breaking.

Compared are the two contracts as written: a rule that only an environment's overlay sets, and
the value behind a template such as ``{{ env.REGION }}``, are not seen.
"""

from __future__ import annotations

import math
from typing import (
    Any,
    Callable,
    Dict,
    FrozenSet,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Sequence,
    Tuple,
)

from fluid_build.policy._common import iter_exposes, mapping_at
from fluid_build.policy.agent_policy import (
    agent_policy_block,
    default_said,
    may_reason,
    may_store,
)
from fluid_build.policy.sovereignty import (
    DEFAULT_CROSS_BORDER_TRANSFER,
    DEFAULT_DATA_RESIDENCY,
    DEFAULT_ENFORCEMENT_MODE,
    UNCONSTRAINED_JURISDICTIONS,
    derive_caller_jurisdictions,
    region_placed_exposes,
    snowflake_region_code,
)

from .changelog_types import SEV_BREAKING, SEV_INFO, SEV_NON_BREAKING, Change


class Gate(NamedTuple):
    """An allow list and a deny list, and whom they let in. Deny wins."""

    allowed: Optional[FrozenSet[str]]  # None: no allow list, so everybody not denied
    denied: FrozenSet[str]

    def lets_in(self, name: str) -> bool:
        return name not in self.denied and (self.allowed is None or name in self.allowed)

    @property
    def names(self) -> FrozenSet[str]:
        return (self.allowed or frozenset()) | self.denied

    @property
    def lets_in_others(self) -> bool:
        """Whether a name neither list holds gets in."""
        return self.allowed is None


def _names(value: Any) -> Optional[FrozenSet[str]]:
    return frozenset(map(str, value)) if isinstance(value, (list, tuple)) else None


def _is_names(value: Any) -> bool:
    """Whether a list key is one a schema allows. Any other value is never graded, only said."""
    return value is None or isinstance(value, (list, tuple))


def _moved(old: Gate, new: Gate, others: str) -> Tuple[List[str], List[str]]:
    """``(lost, gained)``: who was let in and no longer is, and the reverse. ``others`` is how
    the names neither gate holds are called."""
    names = sorted(old.names | new.names)
    lost = [name for name in names if old.lets_in(name) and not new.lets_in(name)]
    gained = [name for name in names if new.lets_in(name) and not old.lets_in(name)]
    if old.lets_in_others and not new.lets_in_others:
        lost.append(others)
    if new.lets_in_others and not old.lets_in_others:
        gained.append(others)
    return lost, gained


def _lists(block: Mapping[str, Any], keys: Sequence[str]) -> Dict[str, Any]:
    return {key: block[key] for key in keys if key in block}


# ── AI access ────────────────────────────────────────────────────────────────


class _Agents(NamedTuple):
    """One pair of lists of ``agentPolicy``."""

    allow: str
    deny: str
    noun: str
    #: Whether a deny list alone shuts out a caller that does not say who it is. The gateway
    #: asks for the model then, and does not ask for the use case.
    deny_asks: bool

    def gate(self, policy: Mapping[str, Any]) -> Gate:
        return Gate(_names(policy.get(self.allow)), _names(policy.get(self.deny)) or frozenset())

    def lets_in_unnamed(self, policy: Mapping[str, Any]) -> bool:
        """Whether a caller that names no model (or use case) gets in."""
        gate = self.gate(policy)
        return gate.allowed is None and not (self.deny_asks and gate.denied)


MODELS = _Agents("allowedModels", "deniedModels", "model", deny_asks=True)
USE_CASES = _Agents("allowedUseCases", "deniedUseCases", "use case", deny_asks=False)

#: Permissions an ``agentPolicy`` block gives only by saying ``true``: one it leaves out counts
#: as FLUID's default, no (``policy/agent_policy.py``). An expose without the block gives both.
_PERMISSIONS = {
    "canReason": ("reason over the data", may_reason),
    "canStore": ("store the data", may_store),
}

#: Limits the gateway refuses a call by. One that is absent, or not a number above zero, is none.
_LIMITS = {
    "maxTokensPerDay": "tokens a day",
    "maxTokensPerRequest": "tokens a request",
}


def _limit(policy: Mapping[str, Any], key: str) -> float:
    value = policy.get(key)
    return value if type(value) is int and value > 0 else math.inf


def _lists_moved(
    agents: _Agents, before: Mapping[str, Any], after: Mapping[str, Any], path: str, expose_id: str
) -> List[Change]:
    """Whom one pair of lists lets in, before and after."""
    changes: List[Change] = []
    keys = (agents.allow, agents.deny)
    was, now = _lists(before, keys), _lists(after, keys)
    lost, gained = _moved(agents.gate(before), agents.gate(after), f"any other {agents.noun}")
    unnamed = f"callers that name no {agents.noun}"
    if agents.lets_in_unnamed(before) and not agents.lets_in_unnamed(after):
        lost.append(unnamed)
    if agents.lets_in_unnamed(after) and not agents.lets_in_unnamed(before):
        gained.append(unnamed)
    where = f"{path}.{_changed_key(was, now, keys)}"
    if lost:
        changes.append(
            Change(
                path=where,
                kind="agent_policy_narrowed",
                severity=SEV_BREAKING,
                description=(
                    f"AI access to expose '{expose_id}' taken away, by {agents.noun}: "
                    f"{', '.join(lost)}"
                ),
                before=was,
                after=now,
            )
        )
    if gained:
        changes.append(
            Change(
                path=where,
                kind="agent_policy_widened",
                severity=SEV_NON_BREAKING,
                description=(
                    f"AI access to expose '{expose_id}' given, by {agents.noun}: "
                    f"{', '.join(gained)}"
                ),
                before=was,
                after=now,
            )
        )
    if not lost and not gained and _as_sets(was) != _as_sets(now):
        changes.append(
            Change(
                path=where,
                kind="agent_policy_changed",
                severity=SEV_INFO,
                description=(
                    f"the {agents.noun} lists of expose '{expose_id}' changed and let in the "
                    "same callers"
                ),
                before=was,
                after=now,
            )
        )
    return changes


def _permissions_moved(
    before: Optional[Mapping[str, Any]],
    after: Optional[Mapping[str, Any]],
    path: str,
    expose_id: str,
) -> List[Change]:
    """A permission written out or left out, with the same effect, is not in the result.
    ``None`` is an expose without the block."""
    changes: List[Change] = []
    for key, (what, may) in _PERMISSIONS.items():
        had, has = (block is None or may(block) for block in (before, after))
        if had != has:
            # Say that nobody wrote ``false``, where the default is what takes it away.
            default = None if has or after is None else default_said(after, key)
            changes.append(
                Change(
                    path=f"{path}.{key}",
                    kind="agent_policy_narrowed" if had else "agent_policy_widened",
                    severity=SEV_BREAKING if had else SEV_NON_BREAKING,
                    description=(
                        f"AI systems may {'no longer' if had else 'now'} {what} of expose "
                        f"'{expose_id}'" + (f" ({default})" if default else "")
                    ),
                    before=(before or {}).get(key),
                    after=(after or {}).get(key),
                )
            )
    return changes


def _limits_moved(
    before: Mapping[str, Any], after: Mapping[str, Any], path: str, expose_id: str
) -> List[Change]:
    """A limit whose spelling changed and whose effect did not is not in the result."""
    changes: List[Change] = []
    for key, unit in _LIMITS.items():
        most, now_most = _limit(before, key), _limit(after, key)
        if most != now_most:
            less = now_most < most
            old_says, new_says = (
                "no limit" if n == math.inf else f"{n} {unit}" for n in (most, now_most)
            )
            changes.append(
                Change(
                    path=f"{path}.{key}",
                    kind="agent_policy_narrowed" if less else "agent_policy_widened",
                    severity=SEV_BREAKING if less else SEV_NON_BREAKING,
                    description=(
                        f"AI access to expose '{expose_id}' {'cut' if less else 'raised'} from "
                        f"{old_says} to {new_says}"
                    ),
                    before=before.get(key),
                    after=after.get(key),
                )
            )
    return changes


def diff_agent_policy(
    base: Mapping[str, Any], new: Mapping[str, Any], expose_id: str, idx: int
) -> List[Change]:
    """What AI systems may do with one expose: ``policy.agentPolicy``."""
    before, after = (mapping_at(expose, "policy", "agentPolicy") for expose in (base, new))
    path = f"exposes[{idx}].policy.agentPolicy"
    single = _permissions_moved(agent_policy_block(base), agent_policy_block(new), path, expose_id)
    single += _limits_moved(before, after, path, expose_id)
    audited = _audit_changed(base, new)
    if audited is not None:
        single.append(
            Change(
                path=f"{path}.auditRequired",
                kind="agent_policy_changed",
                severity=SEV_INFO,
                description=(
                    f"AI calls to expose '{expose_id}' are now served "
                    f"{'only with' if audited else 'without'} a required audit; an agentPolicy "
                    "block asks for one unless it says false"
                ),
                before=before.get("auditRequired"),
                after=after.get("auditRequired"),
            )
        )
    changes = _not_a_block(base.get("policy"), new.get("policy"), "agentPolicy", path)
    for agents in (MODELS, USE_CASES):
        changes += _lists_moved(agents, before, after, path, expose_id)
    changes += single
    graded = {change.path.rpartition(".")[2] for change in single}
    graded.update(
        key
        for agents in (MODELS, USE_CASES)
        for key in (agents.allow, agents.deny)
        if _is_names(before.get(key)) and _is_names(after.get(key))
    )
    return changes + _not_graded(before, after, frozenset(graded), path, "agent_policy_changed")


def _audit_changed(base: Mapping[str, Any], new: Mapping[str, Any]) -> Optional[bool]:
    """Whether the gateway requires an audit now, where that changed; else ``None``."""
    if base.get("policy") == new.get("policy"):
        return None
    # The gateway's package brings its drivers with it: only for a policy that changed.
    from fluid_build.output_ports.mcp.policy import audit_required

    was, is_now = audit_required(base), audit_required(new)
    return None if was == is_now else is_now


def _not_a_block(old: Any, new: Any, key: str, path: str) -> List[Change]:
    """One info line for a block that is no mapping, in a contract still being repaired."""
    was, now = (side.get(key) if isinstance(side, Mapping) else side for side in (old, new))
    if was == now or all(value is None or isinstance(value, Mapping) for value in (was, now)):
        return []
    return [
        Change(
            path=path,
            kind="agent_policy_changed" if key == "agentPolicy" else "sovereignty_changed",
            severity=SEV_INFO,
            description=f"{path} changed and is not a block of settings; not graded",
        )
    ]


def _changed_key(was: Mapping[str, Any], now: Mapping[str, Any], keys: Tuple[str, str]) -> str:
    """The list that changed, the allow list when both or neither did."""
    changed = [key for key in keys if _as_sets(was).get(key) != _as_sets(now).get(key)]
    return changed[0] if changed else keys[0]


def _as_sets(lists: Mapping[str, Any]) -> Dict[str, Any]:
    return {key: _names(value) for key, value in lists.items()}


def _not_graded(
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    graded: FrozenSet[str],
    path: str,
    kind: str,
) -> List[Change]:
    """One info line for each changed key that no rule here grades."""
    return [
        Change(
            path=f"{path}.{key}",
            kind=kind,
            severity=SEV_INFO,
            description=(
                f"{path}.{key} changed; nothing here grades that change, so review it in the "
                "contract"
            ),
            before=before.get(key),
            after=after.get(key),
        )
        for key in sorted({*before, *after} - graded, key=str)
        if before.get(key) != after.get(key)
    ]


# ── where the data may lie ───────────────────────────────────────────────────

_TIGHTENED = "sovereignty_regions_narrowed"
_LOOSENED = "sovereignty_residency_loosened"
_CALLERS_LOST = "sovereignty_callers_narrowed"
_SAYS = {
    _TIGHTENED: "the product's data may have to move",
    _LOOSENED: "the data may now leave the place it was promised to stay in",
    _CALLERS_LOST: "callers are shut out",
}
_REGION_KEYS = ("allowedRegions", "deniedRegions")
_BORDER_KEYS = ("crossBorderTransfer", "dataResidency")
_MODE_KEY = "enforcementMode"

#: The keys that decide something; what they decide is compared, not how they are written.
_DECIDING = frozenset({*_REGION_KEYS, *_BORDER_KEYS, "jurisdiction", _MODE_KEY})


class _Enforced(NamedTuple):
    """What refuses, of one ``sovereignty`` block. The policy check (``policy/sovereignty.py``)
    refuses under ``strict`` alone and warns or logs under the other modes, but for a denied
    region, which it refuses in all of them. The gateway's rule on callers knows no mode."""

    #: One gate for each reading of the lists (:func:`_readings`).
    regions: Tuple[Gate, ...]
    #: The jurisdiction every region has to be in.
    jurisdiction: Optional[str]
    #: All the data in one jurisdiction, whichever that is: so by default in any block.
    one_jurisdiction: bool
    #: A binding that names no region is refused.
    asks_for_a_region: bool
    #: Where callers of the MCP gateway have to be proven to be; empty for anywhere.
    callers: Tuple[str, ...]


Reading = Callable[[Any], Any]


def _readings(*contracts: Mapping[str, Any]) -> Tuple[Reading, ...]:
    """How the policy check reads an entry of the region lists: for an expose on Snowflake,
    Snowflake's own id (``AWS_EU_CENTRAL_1``) and the cloud's code are one region, for any other
    an entry is what is written. A contract with both is held to both. A local expose counts as
    another platform: an environment's overlay may put it on one, which is not seen here."""
    snowflake = frozenset({"snowflake"})
    there, elsewhere = False, False
    for contract in contracts:
        on_snowflake = region_placed_exposes(contract, snowflake)
        there |= bool(on_snowflake)
        elsewhere |= any(
            str(expose.get("exposeId", "unknown")) not in on_snowflake
            for expose in iter_exposes(dict(contract))
        )
    as_written: Tuple[Reading, ...] = (lambda region: region,)
    return ((snowflake_region_code,) if there else ()) + (
        as_written if elsewhere or not there else ()
    )


def _is_strict(sovereignty: Mapping[str, Any]) -> bool:
    mode = sovereignty.get(_MODE_KEY, DEFAULT_ENFORCEMENT_MODE)
    return bool(sovereignty) and mode == DEFAULT_ENFORCEMENT_MODE


def _enforced(contract: Mapping[str, Any], readings: Tuple[Reading, ...]) -> _Enforced:
    sovereignty = mapping_at(contract, "sovereignty")
    strict = _is_strict(sovereignty)
    allowed, denied = (_names(sovereignty.get(key)) or frozenset() for key in _REGION_KEYS)
    named = sovereignty.get("jurisdiction")
    binds = isinstance(named, str) and named not in ("", *UNCONSTRAINED_JURISDICTIONS)
    return _Enforced(
        # An empty allow list is no limit here.
        regions=tuple(
            Gate(
                frozenset(map(read, allowed)) or None if strict else None,
                frozenset(map(read, denied)),
            )
            for read in readings
        ),
        jurisdiction=str(named) if binds and strict else None,
        one_jurisdiction=(
            strict
            and bool(sovereignty.get("dataResidency", DEFAULT_DATA_RESIDENCY))
            and not sovereignty.get("crossBorderTransfer", DEFAULT_CROSS_BORDER_TRANSFER)
        ),
        asks_for_a_region=strict,
        callers=(derive_caller_jurisdictions(contract) or ()) if binds else (),
    )


def diff_sovereignty(baseline: Mapping[str, Any], new: Mapping[str, Any]) -> List[Change]:
    """Where the product's data may lie: the root ``sovereignty`` block, by what it enforces."""
    before, after = mapping_at(baseline, "sovereignty"), mapping_at(new, "sovereignty")
    readings = _readings(baseline, new)
    was, now = _enforced(baseline, readings), _enforced(new, readings)
    #: What changed in effect, under the kind and the key that says it.
    found: Dict[Tuple[str, str], List[str]] = {}
    graded = set()

    def add(kind: str, keys: Sequence[str], why: str) -> None:
        """``keys`` could have done it. None changed: the mode did, or the block as a whole."""
        named = _changed(before, after, keys) or _changed(before, after, (_MODE_KEY,))
        graded.update(named)
        found.setdefault((kind, named[0] if named else ""), []).append(why)

    gates = zip(was.regions, now.regions, strict=True)
    moved = [_moved(old, cur, "any other region") for old, cur in gates]
    lost, gained = (list(dict.fromkeys(n for side in moved for n in side[k])) for k in (0, 1))
    if lost:
        add(_TIGHTENED, _REGION_KEYS, f"no longer allowed: {', '.join(lost)}")
    if gained:
        add(_LOOSENED, _REGION_KEYS, f"now allowed: {', '.join(gained)}")
    if was.jurisdiction != now.jurisdiction:
        said = f"jurisdiction {was.jurisdiction or 'any'}, now {now.jurisdiction or 'any'}"
        if now.jurisdiction:
            add(_TIGHTENED, ("jurisdiction",), said)
        if was.jurisdiction:
            add(_LOOSENED, ("jurisdiction",), said)
    if was.one_jurisdiction != now.one_jurisdiction:
        rule = (
            "has to lie in one jurisdiction now" if now.one_jurisdiction else "may lie in several"
        )
        add(_TIGHTENED if now.one_jurisdiction else _LOOSENED, _BORDER_KEYS, f"it {rule}")
    if was.asks_for_a_region != now.asks_for_a_region:
        asks = "has to name its region" if now.asks_for_a_region else "need not name its region"
        add(
            _TIGHTENED if now.asks_for_a_region else _LOOSENED,
            (),
            f"an expose on a cloud {asks} now",
        )
    if was.callers != now.callers:
        serves = f"the MCP gateway serves {_callers(now)} now, not {_callers(was)}"
        by = ("jurisdiction", "crossBorderTransfer")
        if now.callers:
            add(_CALLERS_LOST, by, serves)
        if was.callers:
            add(_LOOSENED, by, serves)

    changes = _not_a_block(baseline, new, "sovereignty", "sovereignty") + [
        Change(
            path=f"sovereignty.{key}" if key else "sovereignty",
            kind=kind,
            severity=SEV_BREAKING,
            description=f"{_SAYS[kind]}: {'; '.join(whys)}",
            before=before.get(key) if key else dict(before) or None,
            after=after.get(key) if key else dict(after) or None,
        )
        for (kind, key), whys in found.items()
    ]
    rest = _not_graded(before, after, frozenset(graded), "sovereignty", "sovereignty_changed")
    return changes + [_without_effect(change) for change in rest]


def _changed(before: Mapping[str, Any], after: Mapping[str, Any], keys: Sequence[str]) -> List[str]:
    return [key for key in keys if before.get(key) != after.get(key)]


def _callers(rules: _Enforced) -> str:
    if not rules.callers:
        return "callers from anywhere"
    return f"only callers proven to be in {', '.join(rules.callers)}"


def _without_effect(change: Change) -> Change:
    """Say of a key that decides something that its change decides nothing here."""
    if change.path.rpartition(".")[2] in _DECIDING:
        change.description = (
            f"{change.path} changed; nothing that the policy check or the MCP gateway enforces "
            "changes with it"
        )
    return change
