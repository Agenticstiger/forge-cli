# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Whether a consumer's audience and clearance allow a table to be served at a tier.

A contract's ``consumers[]`` may state, for each consumer, who it is relative to the owning
organisation (``audience``: ``internal`` or ``external``) and the highest classification it is
cleared to read (``clearance``: ``public``, ``internal``, ``confidential`` or ``restricted``).
:func:`decide` answers, before any record is read, whether the tables asked for may be served
to that consumer at the tier asked for.

The comparison is the simple security property of the Bell-LaPadula model (no read up: a
subject reads an object only when the subject's level is at least the object's; Bell and
LaPadula, 1973), taken over FLUID's own ordered classification and with no policy rows, as in
the Casbin BLP model (apache/casbin, Apache-2.0: ``r.sub_level >= r.obj_level``). It is one
tuple index comparison, so no policy engine is needed.

The rules, for each table served, in this order:

0. **Asked for well.** Every table asked for is held once by the contract, and at least one is
   asked for; an id the contract lacks or holds twice, and an empty ask, are refused.
1. **Declared scope.** A consumer whose entry has no ``exposeIds`` is served any table; one that
   lists ``exposeIds`` is served those tables only, so an empty list serves none. A value that
   is not a list of names is refused as a declaration that is not stated well.
2. **Restricted never leaves.** An external consumer is served no tier of a table that is
   restricted or holds a restricted column: no tier of it leaves the organisation.
3. **No read up.** What is served may not be above the consumer's clearance. At a tier that does
   not lower what is served (full, or a distorted tier that leaves a sensitive column unmoved)
   that is the higher of the table's classification and the highest level of a sensitive column
   of it (``confidential`` or ``restricted``): a column's sensitivity counts, not only its
   table's class. A tier that lowers a table serves it one level below that higher level, and
   only when it is ``confidential`` or ``restricted`` (the table's class otherwise): a
   restricted column in a public table is served as confidential, not as public. A distorted tier alone lowers a table only when it moves
   every sensitive column of it: each one named by a ``scale``, ``shift`` or ``permute`` masking
   rule, or derived as a stated transform of moved columns (a derived column counts only when
   the columns it comes from are moved and an arm with no ``when`` recomputes every row: under a
   ``when`` alone, rows outside it keep their measured value). The distortion moves no other
   column, so the rest are
   released as measured; the table is then compared at the higher of its class and its
   columns, and refused with the unmoved columns named and ``coarse`` as the allowed tier.
   A column that states no sensitivity but is derived (a ``derive`` expression or a summary) from a
   sensitive column of another table counts at that column's level, and no tier lowers a table
   that holds one: label the column, and the label is the contract's word.
4. **No sensitive column leaves at full.** An external consumer is not served a table at full
   fidelity when it holds a sensitive column: one whose sensitivity is confidential or
   restricted, or any column of a table classified confidential or restricted. A table a
   distorted tier alone does not lower is served as measured in its unmoved columns, so this
   rule holds for it at that tier too.

A consumer that states neither ``audience`` nor ``clearance`` is allowed whatever it asks for,
so a contract that states none behaves as it did. A consumer with a ``clearance`` and no
``audience`` is internal; one with an ``audience`` and no ``clearance`` meets rules 1, 2 and 4.

An entry is read strictly: a key the schema does not know, a present ``audience`` or ``clearance``
that is null or is not spelled as the schema spells it (lower case, no folding), a ``consumers``
block that is not a list, and an entry that is not a mapping with a string ``name`` are each
refused (``consumer_declaration_invalid``), so a misspelt field never turns the gate off.

Nothing here reads a record, a file, the environment or the distortion secret, and no message
holds a value of the data: only the consumer's name, a table's id and column names,
classifications and tiers from the contract.
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple

__all__ = [
    "AUDIENCES",
    "CLEARANCES",
    "ClearanceError",
    "Consumer",
    "Decision",
    "TIER_FORMS",
    "consumer",
    "KNOWN_KEYS",
    "decide",
    "declares_clearance",
    "peaks",
    "understated",
    "Understated",
]

#: Who a consumer is, relative to the organisation that owns the data.
AUDIENCES: Tuple[str, ...] = ("internal", "external")

#: A classification, in rising order (the order of ``profiler.confidentiality.CLASSIFICATIONS``).
CLEARANCES: Tuple[str, ...] = ("public", "internal", "confidential", "restricted")

#: The tiers a request can name, as ``fluid profile --tier`` spells them.
TIER_FORMS: Tuple[Tuple[str, ...], ...] = (
    ("full",),
    ("coarse",),
    ("distorted",),
    ("coarse", "distorted"),
)

_SENSITIVE = ("confidential", "restricted")

#: The sensitivity labels that state a level, by rank (``none`` is below ``internal``). The other
#: labels a column may carry (``pii``, ``encrypted`` and the like) state no level.
_LABEL_RANK: Dict[str, int] = {"none": 0, "internal": 1, "confidential": 2, "restricted": 3}

#: The keys a ``consumers[]`` entry may hold (the schema's ``consumerRef`` allows no other).
KNOWN_KEYS: Tuple[str, ...] = (
    "name",
    "label",
    "type",
    "owner",
    "url",
    "maturity",
    "description",
    "exposeIds",
    "audience",
    "clearance",
)


class ClearanceError(ValueError):
    """A consumer the contract does not state well, or does not name; carries an event tag."""

    def __init__(self, event: str, message: str) -> None:
        super().__init__(message)
        self.event = event


class Consumer(NamedTuple):
    """One entry of the contract's ``consumers``, reduced to what clearance reads."""

    name: str
    audience: Optional[str] = None
    clearance: Optional[str] = None
    expose_ids: Optional[Tuple[str, ...]] = None

    @property
    def external(self) -> bool:
        return self.audience == "external"


class Decision(NamedTuple):
    """The answer for one consumer, the tables asked for and a tier."""

    allowed: bool
    event: str = ""
    reason: str = ""
    allowed_tiers: Tuple[str, ...] = ()


def declares_clearance(who: Consumer) -> bool:
    """Whether the contract states the consumer's audience or clearance (the opt-in)."""
    return who.audience is not None or who.clearance is not None


def require_schema(contract: Mapping[str, Any], who: Consumer) -> None:
    """Refuse a consumer's ``audience`` or ``clearance`` on a contract that declares a schema
    older than 0.7.7, which has neither field.

    ``fluid validate`` and ``fluid plan`` refuse such a contract with the declare-0.7.7 text; a
    command that reads the fields refuses with the same text (from ``schema_manager``) and does
    not run the check on a schema that does not have them. A consumer that states neither field
    passes on any version.
    """
    from fluid_build.data_rules import rules_apply

    if not declares_clearance(who) or rules_apply(contract):
        return
    from fluid_build.schema_manager import consumer_preview_text

    stated = [
        key for key, value in (("audience", who.audience), ("clearance", who.clearance)) if value
    ]
    raise ClearanceError(
        "consumer_fields_need_0_7_7", f"consumer {who.name!r}: {consumer_preview_text(stated)}"
    )


def _invalid(message: str) -> ClearanceError:
    return ClearanceError("consumer_declaration_invalid", message)


def _article(word: str) -> str:
    return "an" if word[:1] in "aeiou" else "a"


def _label(entry: Mapping[str, Any], key: str, allowed: Sequence[str], name: str) -> Optional[str]:
    """The value the entry states for *key*, ``None`` when it has no such key.

    A key that is present must hold one of *allowed*, spelled exactly: null, another type and
    another case are refused, as the schema refuses them.
    """
    if key not in entry:
        return None
    value = entry[key]
    if not isinstance(value, str) or value not in allowed:
        raise _invalid(
            f"consumer {name!r} states {_article(key)} {key} that is not one of {', '.join(allowed)} "
            "(lower case, as the schema spells them)"
        )
    return value


def _unknown_keys(entry: Mapping[str, Any], name: str, known: Sequence[str]) -> None:
    unknown = sorted(str(key) for key in entry if key not in known)
    if unknown:
        raise _invalid(
            f"consumer {name!r} holds a field the schema does not know ({', '.join(unknown)}): "
            f"a misspelt audience or clearance would leave the consumer unchecked"
        )


def _entry(contract: Mapping[str, Any], entry: Mapping[str, Any], name: str) -> Consumer:
    """One entry as clearance reads it. From FLUID 0.8 on a consumer may have ``extensions``; who
    it is then stands in the one of Forge, which has to be read before this."""
    from fluid_build._forge_extensions import refuse_unread
    from fluid_build._open_names import reads_open_names

    extensions = ("extensions",) if reads_open_names(contract) else ()
    _unknown_keys(entry, name, (*KNOWN_KEYS, *extensions))
    if not isinstance(entry.get("extensions", {}), Mapping):
        raise _invalid(
            f"consumer {name!r} states an extensions that is no object, where its audience and "
            "clearance would stand"
        )
    refuse_unread(entry)
    return Consumer(
        name=name,
        audience=_label(entry, "audience", AUDIENCES, name),
        clearance=_label(entry, "clearance", CLEARANCES, name),
        expose_ids=_expose_ids(entry, name),
    )


def _named_entries(contract: Mapping[str, Any]) -> List[Tuple[str, Mapping[str, Any]]]:
    """``(name, entry)`` of each ``consumers[]`` entry, in order.

    No block is no entries. A block that is not a list, or an entry that is not a mapping with a
    string name, is refused: such an entry might be the one meant, so it is never skipped.
    """
    if "consumers" not in contract:
        return []
    listed = contract["consumers"]
    if not isinstance(listed, list):
        raise _invalid("the contract's consumers block is malformed: it is not a list")
    named: List[Tuple[str, Mapping[str, Any]]] = []
    for position, entry in enumerate(listed):
        if not isinstance(entry, Mapping) or not isinstance(entry.get("name"), str):
            raise _invalid(
                f"the contract's consumers block is malformed: consumers[{position}] is not a "
                "mapping with a name"
            )
        named.append((entry["name"], entry))
    return named


def _expose_ids(entry: Mapping[str, Any], name: str) -> Optional[Tuple[str, ...]]:
    """``None`` when the entry has no ``exposeIds`` (every expose); else the names it lists."""
    if "exposeIds" not in entry:
        return None
    ids = entry["exposeIds"]
    if not isinstance(ids, list) or not all(isinstance(each, str) for each in ids):
        raise ClearanceError(
            "consumer_declaration_invalid",
            f"consumer {name!r} states an exposeIds that is not a list of names",
        )
    return tuple(ids)


def consumer(contract: Mapping[str, Any], name: str) -> Consumer:
    """The consumer the contract names *name*, matched exactly.

    ``consumer_unknown`` when no entry carries the name, ``consumer_ambiguous`` when more than
    one does (which entry is meant cannot be told, so none is picked). A block that is not a list,
    or an entry that is not a mapping with a string name, is refused
    (``consumer_declaration_invalid``). Only the entry that carries the name is read for its
    fields: another entry's field that is not stated well does not refuse this one.
    """
    named = [entry for each, entry in _named_entries(contract) if each == name]
    if len(named) > 1:
        raise ClearanceError(
            "consumer_ambiguous",
            f"the contract's consumers hold {len(named)} entries named {name!r}",
        )
    if not named:
        raise ClearanceError(
            "consumer_unknown", "the contract's consumers name no consumer by the name given"
        )
    return _entry(contract, named[0], name)


class _Table(NamedTuple):
    """One served table: its id, its class, whether it holds a sensitive column, and the
    sensitive columns a distorted tier leaves as measured, those of them it moves in only some
    rows, and whether the distortion plan could not be built. ``peak`` is the higher of its class
    and the highest level a sensitive column of it declares, or that an unlabelled column of it
    derives from a sensitive column of another table: what a tier that does not lower the table
    serves. ``inherited`` names those unlabelled columns; no tier lowers a table that holds one."""

    expose_id: str
    classification: str
    sensitive: bool
    unmoved: Tuple[str, ...]
    partial: Tuple[str, ...] = ()
    plan_failed: bool = False
    why: Tuple[str, ...] = ()
    peak: str = "public"
    inherited: Tuple[str, ...] = ()


def _lowers(tier: Optional[Tuple[str, ...]], table: _Table) -> bool:
    """Whether *tier* serves *table* below its measured class and without its sensitive columns.

    A coarse tier holds every sensitive column. A distorted tier alone holds only the ones the
    contract's rules move, so it lowers the table only when none is left unmoved. Neither holds
    an unlabelled column derived from a sensitive column of another table, so a table that has
    one is never lowered.
    """
    if tier is None or table.inherited:
        return False
    return "coarse" in tier or ("distorted" in tier and not table.unmoved)


def _lowered(classification: str) -> str:
    return CLEARANCES[CLEARANCES.index(classification) - 1]


def _tables(contract: Mapping[str, Any], expose_ids: Sequence[str]) -> List[_Table]:
    """The served tables, each with the sensitive columns no distortion rule moves."""
    import unicodedata

    from fluid_build.profiler import confidentiality, distorted

    try:
        _, own = confidentiality.table_classifications(contract, expose_ids)
        sensitive = confidentiality.sensitive_columns(contract, expose_ids)
        levels = {
            each: confidentiality.column_sensitivities(contract, each)
            for each in expose_ids
            if each in own
        }
    except confidentiality.ConfidentialityError as exc:
        raise ClearanceError(exc.event, str(exc)) from None
    inherited = _inherited(contract, expose_ids, own, levels)
    held = [each for each in expose_ids if each in own and sensitive.get(each)]
    reached = distorted.reach(contract, held) if held else distorted.Reach({}, {}, False)
    moved = reached.moved
    return [
        _Table(
            each,
            own[each],
            bool(sensitive.get(each)) or own[each] in _SENSITIVE or bool(inherited.get(each)),
            tuple(
                sorted(
                    name
                    for name in sensitive.get(each, ())
                    if unicodedata.normalize("NFC", name) not in moved.get(each, ())
                )
            ),
            tuple(
                sorted(
                    name
                    for name in sensitive.get(each, ())
                    if unicodedata.normalize("NFC", name) in reached.partial.get(each, ())
                )
            ),
            reached.plan_failed,
            tuple(
                dict.fromkeys(
                    _why(reached, each, name)
                    for name in sorted(sensitive.get(each, ()))
                    if unicodedata.normalize("NFC", name) not in moved.get(each, ())
                    and _why(reached, each, name)
                )
            ),
            _peak(own[each], levels[each], inherited.get(each, {})),
            tuple(sorted(inherited.get(each, {}))),
        )
        for each in expose_ids
        if each in own
    ]


def _sources(
    contract: Mapping[str, Any], served: Sequence[str], levels: Mapping[str, Mapping[str, str]]
) -> Dict[str, Dict[str, str]]:
    """For each table of the contract, its sensitive columns, each at the level it is served at:
    its own stated level when that is confidential or restricted, else its table's class.

    A table in *served* that is not stated well is refused (the caller reads its declaration);
    another that is not stated well is taken as restricted in every column, so nothing derived
    from it is under-counted.
    """
    from fluid_build.profiler import confidentiality, distorted

    every = [
        item["exposeId"]
        for item in (contract.get("exposes") if isinstance(contract.get("exposes"), list) else ())
        if isinstance(item, Mapping) and isinstance(item.get("exposeId"), str)
    ]
    sources: Dict[str, Dict[str, str]] = {}
    for each in dict.fromkeys(every):
        try:
            classes = confidentiality.table_classifications(contract, [each])[1]
            stated = (
                levels[each]
                if each in levels
                else confidentiality.column_sensitivities(contract, each)
            )
            held = confidentiality.sensitive_columns(contract, [each])[each]
            sources[each] = {
                name: (stated[name] if stated.get(name) in _SENSITIVE else classes[each])
                for name in held
            }
        except confidentiality.ConfidentialityError:
            if each in served:
                raise  # the table asked for: its own declaration is read by the caller
            sources[each] = {
                name: "restricted" for name in distorted._declared_types(contract, each)
            }
    return sources


def _inherited(
    contract: Mapping[str, Any],
    expose_ids: Sequence[str],
    own: Mapping[str, str],
    levels: Mapping[str, Mapping[str, str]],
) -> Dict[str, Dict[str, str]]:
    """For each served table, its columns that state no sensitivity and are derived from a
    sensitive column of another table, each with the highest level of the columns it comes from.

    The reading is the distortion plan's (``derived_from``): a ``derive`` expression, its
    condition or a summarised column, to a fixpoint. A column that states a level (``none``,
    ``internal``, ``confidential`` or ``restricted``) is the contract's own word and is not read;
    a label that states no level (``pii``, ``phi``, ``cleartext`` and the like) is not a level, so
    the column is read as one that states nothing. A model that cannot be built is refused:
    it cannot be told which columns are derived.
    """
    import unicodedata

    from fluid_build.distortion._apply import DistortionRefused, derived_from

    served = [each for each in expose_ids if each in own]
    sources = _sources(contract, served, levels)
    found: Dict[str, Dict[str, str]] = {}
    for table in served:
        elsewhere = [
            (other, name) for other, held in sources.items() if other != table for name in held
        ]
        if not elsewhere:
            continue
        labelled = {
            unicodedata.normalize("NFC", name)
            for name, label in levels[table].items()
            if label in _LABEL_RANK
        }
        for level in reversed(_SENSITIVE):
            reading = [(o, n) for o, n in elsewhere if sources[o][n] == level]
            if not reading:
                continue
            try:
                derived = derived_from(contract, reading)
            except DistortionRefused:
                raise ClearanceError(
                    "consumer_derivation_unreadable",
                    f"the contract's model cannot be built, so which columns of "
                    f"exposes[{table}] are derived from a sensitive column cannot be read",
                ) from None
            for expose_id, name in derived:
                if expose_id == table and unicodedata.normalize("NFC", name) not in labelled:
                    found.setdefault(table, {}).setdefault(name, level)
    return found


def _peak(
    classification: str, levels: Mapping[str, str], inherited: Optional[Mapping[str, str]] = None
) -> str:
    """The higher of a table's class, the highest ``confidential`` or ``restricted`` level a
    column declares, and the level an unlabelled column of it inherits."""
    top = classification
    for level in (*levels.values(), *(inherited or {}).values()):
        if level in _SENSITIVE and CLEARANCES.index(level) > CLEARANCES.index(top):
            top = level
    return top


def _why(reached: Any, expose_id: str, name: str) -> str:
    """Why a sensitive column a distorted tier leaves as measured is not moved, if the contract
    says: it is moved in only some rows, or a derivation cannot be stated."""
    import unicodedata

    if unicodedata.normalize("NFC", name) in reached.partial.get(expose_id, ()):
        return str(reached.why_partial(expose_id, name))
    return str(reached.why_unstated(expose_id, name) or "")


def _left_as_measured(table: _Table, tier: Any) -> str:
    """The clause of a refusal that says why a distorted tier alone does not lower the table."""
    if not table.unmoved or tier is None or "distorted" not in tier or "coarse" in tier:
        return ""
    if table.plan_failed:
        return (
            "; the distortion plan cannot be built from the contract's masking rules, so no "
            "distorted tier is offered for it"
        )
    why = "".join(f"; {each}" for each in table.why)
    return (
        "; the distorted tier moves only some of its sensitive columns, so it does not "
        f"lower it (unmoved: {', '.join(table.unmoved)}){why}"
    )


def _derived_clause(table: _Table) -> str:
    """The clause of a refusal that names the unlabelled columns a table derives from a
    sensitive column of another table."""
    if not table.inherited:
        return ""
    return (
        f"; {', '.join(table.inherited)} states no sensitivity and is derived from a sensitive "
        "column of another table, so no tier lowers it (label the column in the contract)"
    )


def _refusal(who: Consumer, tables: Sequence[_Table], tier: Any) -> Any:
    """``(event, reason)`` of the first rule the tier breaks, or ``None``."""
    for table in tables:
        expose_id, classification, sensitive = (
            table.expose_id,
            table.classification,
            table.sensitive,
        )
        protected = _lowers(tier, table)
        left = _left_as_measured(table, tier) + _derived_clause(table)
        if who.expose_ids is not None and expose_id not in who.expose_ids:
            return (
                "consumer_expose_not_declared",
                f"consumer {who.name!r} does not list exposes[{expose_id}] in its exposeIds",
            )
        if who.external and table.peak == "restricted":
            return (
                "consumer_restricted_never_leaves",
                f"exposes[{expose_id}] is restricted or holds a restricted column and consumer "
                f"{who.name!r} is external: no tier of it leaves the organisation",
            )
        # a tier that lowers the table serves its most sensitive level one lower (its class
        # when that level is neither confidential nor restricted); any other serves its columns
        # as measured, so the most sensitive of them counts
        served = (
            (_lowered(table.peak) if table.peak in _SENSITIVE else classification)
            if protected
            else table.peak
        )
        if who.clearance is not None and CLEARANCES.index(served) > CLEARANCES.index(who.clearance):
            return (
                "consumer_above_clearance",
                f"exposes[{expose_id}] is served as {served} and consumer {who.name!r} is "
                f"cleared {who.clearance}{left}",
            )
        if who.external and not protected and sensitive:
            return (
                "consumer_external_sensitive_full",
                f"exposes[{expose_id}] holds sensitive columns and consumer {who.name!r} is "
                f"external: they do not leave at full fidelity{left}",
            )
    return None


def _asked_badly(
    contract: Mapping[str, Any], who: Consumer, expose_ids: Sequence[str]
) -> Optional[Tuple[str, str]]:
    """``(event, reason)`` when the ask is empty or names an id held no or more than once."""
    if not expose_ids:
        return ("consumer_no_expose", f"no expose was asked for on behalf of {who.name!r}")
    listed = contract.get("exposes")
    held = [
        entry.get("exposeId")
        for entry in (listed if isinstance(listed, list) else ())
        if isinstance(entry, Mapping)
    ]
    for expose_id in expose_ids:
        count = held.count(expose_id)
        if count == 0:
            return (
                "consumer_expose_unknown",
                f"exposes[{expose_id}] is no expose of the contract, asked for consumer "
                f"{who.name!r}",
            )
        if count > 1:
            return (
                "consumer_expose_ambiguous",
                f"the contract holds {count} exposes with the id {expose_id!r}, asked for "
                f"consumer {who.name!r}",
            )
    return None


def decide(
    contract: Mapping[str, Any],
    who: Consumer,
    expose_ids: Sequence[str],
    tier: Optional[Tuple[str, ...]],
) -> Decision:
    """Whether *who* may be served the tables *expose_ids* at *tier* (``None`` is full).

    Pure: nothing is read but the contract. A refusal names the tiers that would be allowed.
    """
    if not declares_clearance(who):
        return Decision(True, allowed_tiers=tuple(",".join(form) for form in TIER_FORMS))
    badly = _asked_badly(contract, who, expose_ids)
    if badly is not None:
        return Decision(False, badly[0], badly[1])
    tables = _tables(contract, expose_ids)
    refused = _refusal(who, tables, tier)
    if refused is None:
        return Decision(True, allowed_tiers=_allowed(who, tables))
    return Decision(False, refused[0], refused[1], _allowed(who, tables))


def peaks(contract: Mapping[str, Any], expose_ids: Sequence[str]) -> Dict[str, str]:
    """The peak of each table of *expose_ids* the contract holds: the level :func:`decide` serves
    it at when no tier lowers it, and the level "restricted never leaves" is keyed on.

    The higher of the table's class, the confidential and restricted levels of its columns, and
    the level its unlabelled derived or summary columns inherit from other tables. Raises
    :class:`ClearanceError` when the contract states a classification or sensitivity FLUID does
    not know, or its model cannot be built.
    """
    return {table.expose_id: table.peak for table in _tables(contract, expose_ids)}


class Understated(NamedTuple):
    """A column whose stated sensitivity sits below the level of a column it derives from."""

    expose_id: str
    column: str
    label: str
    level: str


def states_level(label: str) -> bool:
    """Whether *label* states a level (``none``, ``internal``, ``confidential``, ``restricted``)."""
    return label in _LABEL_RANK


def understated(contract: Mapping[str, Any]) -> List[Understated]:
    """The columns of the contract that state a sensitivity below the level of a sensitive column
    they derive from, whichever table that column is in, in the order of the contract's exposes.

    Clearance takes a stated level as the contract's word, so such a column is served at its
    level: this names where that word is lower than the data it is computed from. A label that
    states no level (``pii``, ``phi`` and the like) is named too: it counts for no level, and the
    column is served as the level of what it derives from. The reading of
    what a column derives from is the distortion plan's (``derived_from``). Raises
    :class:`ClearanceError` when the contract states a classification or sensitivity FLUID does
    not know, or its model cannot be built.
    """
    import unicodedata

    from fluid_build.distortion._apply import DistortionRefused, derived_from
    from fluid_build.profiler import confidentiality

    listed = contract.get("exposes")
    every = list(
        dict.fromkeys(
            item["exposeId"]
            for item in (listed if isinstance(listed, list) else ())
            if isinstance(item, Mapping) and isinstance(item.get("exposeId"), str)
        )
    )
    try:
        levels = {each: confidentiality.column_sensitivities(contract, each) for each in every}
        sources = _sources(contract, every, levels)
    except confidentiality.ConfidentialityError as exc:
        raise ClearanceError(exc.event, str(exc)) from None
    stated = {
        (each, unicodedata.normalize("NFC", name)): (name, label)
        for each, labels in levels.items()
        for name, label in labels.items()
    }
    found: Dict[Tuple[str, str], Understated] = {}
    for level in reversed(_SENSITIVE):
        reading = [(o, n) for o, held in sources.items() for n, at in held.items() if at == level]
        if not reading:
            continue
        try:
            derived = derived_from(contract, reading)
        except DistortionRefused:
            raise ClearanceError(
                "consumer_derivation_unreadable",
                "the contract's model cannot be built, so which columns are derived from a "
                "sensitive column cannot be read",
            ) from None
        for key in derived:
            if key not in stated:
                continue
            name, label = stated[key]
            # a label that states no level reads as the lowest one: it is no level to serve at
            if _LABEL_RANK.get(label, 0) < _LABEL_RANK[level]:
                found.setdefault(key, Understated(key[0], name, label, level))
    order = {each: position for position, each in enumerate(every)}
    return sorted(found.values(), key=lambda item: (order[item.expose_id], item.column))


def _allowed(who: Consumer, tables: Sequence[_Table]) -> Tuple[str, ...]:
    return tuple(",".join(form) for form in TIER_FORMS if _refusal(who, tables, form) is None)
