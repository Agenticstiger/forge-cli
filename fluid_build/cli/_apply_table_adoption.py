# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``--adopt-tables`` in the OpenTofu engine (``cli/_apply_opentofu_engine.py``).

The rules are :mod:`fluid_build.iac.adoption`'s; this module applies them to a run of
``fluid apply`` or ``fluid plan --tofu``:

1. :func:`before_lookup`: with the flag, a table the contract names that the run cannot
   look for (no import id) is refused before anything is imported;
2. :func:`foreign_tables`, then :func:`refuse_unless_asked`: the brownfield look-up
   (``_adopt_existing``) found tables that exist and that the state does not hold;
   one forge made is re-attached as before, and for any other the run stops without
   the flag, naming them;
3. :func:`write_import_blocks`: with the flag, each found table goes into the module as
   an OpenTofu ``import`` block, so the plan shows its import and writes no state;
4. :func:`check_plan`: the saved plan must import each one unreplaced, and the plugin's
   comparison must find it matching the contract, or the run stops naming the differences;
5. an adopted table the plan would update in place that the plugin keeps as it is (a live
   Iceberg table on AWS) is held as any other such table is (``cli/_apply_table_hold.py``):
   planned again with those attributes in ``ignore_changes``, and then imported with no
   change at all.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Collection, Dict, List, Mapping, Optional, Sequence, Tuple

from fluid_build._contract_loader import CLIError
from fluid_build.cli.console import cprint_literal
from fluid_build.iac import runner
from fluid_build.iac.adoption import (
    ADOPT_TABLES_FLAG,
    REPLACE_CONSEQUENCE,
    TableReview,
    declared_resources,
    difference_lines,
    review_tables,
)
from fluid_build.iac.importer import ImportBlock, import_section
from fluid_build.iac.module import render_tofu_json, write_module

from ._logging import warn

_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class Adoption:
    """What a run's adoption check found: the reviews of the tables it adopts."""

    reviews: Tuple[TableReview, ...] = ()

    @property
    def addresses(self) -> Tuple[str, ...]:
        return tuple(review.address for review in self.reviews)


@dataclass(frozen=True)
class Foreign:
    """The found tables forge did not make for this product (``tables``: their import
    blocks), and the names (``<database>.<table>``) of those among them that carry forge's
    marker but name no product (``unnamed``): made before forge recorded the product id on
    a table, they may be this product's or another's."""

    tables: List[Any] = field(default_factory=list)
    unnamed: Tuple[str, ...] = ()
    #: ``{address: product}`` of the found tables whose marker names another product
    #: (``table_marked_for``), for a plugin that says whose a table is.
    owners: Mapping[str, str] = field(default_factory=dict)


#: The way on the catalog gives a refusal for tables (``_error_catalog``), without the part about
#: Glue tables, for a plugin that words its own refusal.
_REVIEW_FIRST = (
    "Review the take-over first: 'fluid plan <contract> --tofu --adopt-tables' checks each "
    "object and saves the plan",
    "Then apply that plan with 'fluid apply plan.json', or re-run this apply with "
    f"{ADOPT_TABLES_FLAG}",
)


#: The suggestion of a mismatch refusal in the words of a plugin that words its own.
_NOTHING_APPLIED = "Nothing was imported or applied: the objects are as they were"


def noun_of(plugin: Any) -> str:
    """What a plugin calls what it adopts (``adoption_noun``): ``table`` unless it says."""
    noun = getattr(plugin, "adoption_noun", None)
    return noun if isinstance(noun, str) and noun else "table"


def asked(args: Any) -> bool:
    """Did the run ask to adopt existing tables?"""
    return bool(getattr(args, "adopt_tables", False))


def tables_of(blocks: Sequence[Any]) -> List[Any]:
    """The imports among ``blocks`` that take over a table (``ImportBlock.table``)."""
    return [block for block in blocks if getattr(block, "table", None)]


def foreign_tables(
    plugin: Any, adopted: Sequence[Any], workdir: str, env: Any, contract: Mapping[str, Any]
) -> Foreign:
    """The tables among ``adopted`` that forge did not make for this product: the ones
    ``--adopt-tables`` is for, with those that carry forge's marker but name no product
    (``table_names_no_product``), for which the refusal names a remedy of their own.

    A table that carries forge's own marker for this contract (``table_made_by_forge``: on
    AWS the Glue parameters ``managed_by: fluid`` and ``fluid_product_id`` its module
    sets when it creates the table, kept by ``ignore_changes``) is this product's, met
    again because its state was lost or kept nowhere (a fresh workspace on every run). It
    is re-attached as before, without the flag and without the check, so such a run can
    still change the table to the contract. Read from the state the look-up imported the
    tables into; a plugin without the capability, or a state that cannot be read, makes
    every table foreign.
    """
    tables = tables_of(adopted)
    made_by_forge = getattr(plugin, "table_made_by_forge", None)
    if not tables or not callable(made_by_forge):
        return Foreign(tables)
    values: Dict[str, Any] = {
        str(resource.get("address") or ""): resource.get("values") or {}
        for resource in runner.tofu_state_resources(workdir, env=env)
        if isinstance(resource, Mapping)
    }
    foreign = [
        block
        for block in tables
        if not _answer(made_by_forge, values.get(block.to) or {}, contract, default=False)
    ]
    names_no_product = getattr(plugin, "table_names_no_product", None)
    unnamed = (
        tuple(
            sorted(
                str(block.table)
                for block in foreign
                if _answer(names_no_product, values.get(block.to) or {}, default=False)
            )
        )
        if callable(names_no_product)
        else ()
    )
    marked_for = getattr(plugin, "table_marked_for", None)
    owners = (
        {
            str(block.to): named
            for block in foreign
            if (named := _answer(marked_for, values.get(block.to) or {}, default=None))
        }
        if callable(marked_for)
        else {}
    )
    return Foreign(foreign, unnamed, owners)


def _answer(hook: Any, *args: Any, default: Any) -> Any:
    """What a plugin's hook says about one found table, or ``default`` when it raises: an object
    whose owner cannot be read is foreign, and the run is refused as for any foreign one."""
    try:
        return hook(*args)
    except Exception:  # noqa: BLE001 - fail closed, whatever the hook did
        _LOG.debug("a plugin hook of the table adoption check failed", exc_info=True)
        return default


def before_lookup(
    plugin: Any, provider: str, contract: Mapping[str, Any], actions: Any, args: Any
) -> None:
    """With ``--adopt-tables``: say so when the plugin adopts no table on request, and
    refuse a run that cannot look for a table the contract names."""
    if not asked(args):
        return
    named = getattr(plugin, "adoptable_tables", None)
    if not callable(named):
        cprint_literal(
            f"  adoption:    {ADOPT_TABLES_FLAG} changes nothing for {provider}: forge adopts "
            "no tables on request there, and adopts what it finds as before",
            soft_wrap=True,
        )
        return
    tables: Mapping[str, str] = named(contract)
    looked_for = {block.to for block in tables_of(plugin.discover_imports(contract, actions))}
    missing = sorted(name for address, name in tables.items() if address not in looked_for)
    if not missing:
        return
    hint = str(getattr(plugin, "table_adoption_hint", "") or "")
    raise CLIError(
        1,
        "table_adoption_unavailable",
        {
            "error": f"{ADOPT_TABLES_FLAG} could not look for {', '.join(missing)}: there "
            "is no import id for "
            + ("it" if len(missing) == 1 else "them")
            + (f". {hint}" if hint else ""),
            "tables": missing,
            "remediation": [hint] if hint else [],
        },
    )


def refuse_unless_asked(
    args: Any, found: Foreign, contract: Mapping[str, Any], plugin: Any = None
) -> None:
    """Stop a run that found existing tables the state does not hold, unless it asked
    to adopt them. Raised inside ``_imports_kept_only_by_an_apply``, or after it, so
    nothing the look-up imported stays in state.

    A table that carries forge's marker but names no product gets a message of its own,
    under the same event: forge cannot tell whose it is, and the remedy is to record the
    product id on it once (a run that keeps no state meets it again on every run, and
    adopting it does not write the id). A plugin that words its own refusal
    (``adoption_refusal(blocks, unnamed, contract, owners)``: the error and the way on) is not told
    this one.
    """
    if not found.tables or asked(args):
        return
    names = sorted(str(block.table) for block in found.tables)
    worded = _plugin_refusal(plugin, found, contract)
    error, remediation = worded or _table_refusal(names, found.unnamed, contract)
    context: Dict[str, Any] = {"error": error, "tables": names}
    if found.unnamed:
        context["unnamed"] = list(found.unnamed)
    context["remediation"] = list(remediation)
    err = CLIError(1, "table_adoption_requires_flag", context)
    if worded:
        err.suggestions = list(_REVIEW_FIRST)
    raise err


def _plugin_refusal(
    plugin: Any, found: Foreign, contract: Mapping[str, Any]
) -> Optional[Tuple[str, List[str]]]:
    """The plugin's own words for the refusal (``adoption_refusal``), ``None`` when it has none
    or they cannot be had: the refusal then stands in the engine's words."""
    words = getattr(plugin, "adoption_refusal", None)
    if not callable(words):
        return None
    try:
        error, remediation = words(found.tables, found.unnamed, contract, found.owners)
        return str(error), [str(line) for line in remediation]
    except Exception:  # noqa: BLE001 - the run is refused whatever the words are
        _LOG.debug("adoption_refusal of the plugin failed", exc_info=True)
        return None


def _table_refusal(
    names: Sequence[str], unnamed: Sequence[str], contract: Mapping[str, Any]
) -> Tuple[str, List[str]]:
    """The error and the way on for tables forge did not make for this product."""
    error = (
        f"{len(names)} table(s) the contract names already exist, and this OpenTofu state "
        f"does not manage them: {', '.join(names)}. forge takes over an existing table only "
        "when asked"
    )
    remediation = [
        f"To bring them under forge, re-run with {ADOPT_TABLES_FLAG}: each is adopted "
        "only if it matches the contract (its columns, location and format), and "
        "one that differs is refused with its differences",
        "If a state that manages them was lost or moved, point --state-backend at it",
        "To leave a table outside forge, remove it from the contract's exposes",
    ]
    if unnamed:
        error += (
            f". forge made {', '.join(unnamed)} but recorded no product id on it "
            "(a table made from a contract over 50 KB before forge recorded one), so it "
            "cannot tell whether it is this product's"
        )
        remediation = [
            _record_the_product_id(str(contract.get("id") or "<product id>")),
            "Or, where the run can pass flags and keeps its OpenTofu state, run once with "
            f"{ADOPT_TABLES_FLAG}: the table is adopted only if it matches the contract",
            *remediation[1:],
        ]
    return error, remediation


def _record_the_product_id(product: str) -> str:
    """The one-time remedy for a forge-made table that names no product: the id written as
    a table parameter, with the write bound to the version it read."""
    return (
        "If it is this product's, record the id on it once: with the table's writers "
        f"paused, read it with 'aws glue get-table', add fluid_product_id={product} to its "
        "Parameters, and write it back with 'aws glue update-table --table-input <the "
        "table, without its read-only fields> --version-id <the VersionId it read>', so a "
        "commit that lands in between fails the update instead of being reverted. Every "
        "later run re-attaches the table"
    )


def write_import_blocks(module_path: Path, blocks: Sequence[ImportBlock]) -> None:
    """Add an ``import`` block per entry of ``blocks`` to the module at ``module_path``.

    Through the module renderer (``iac.module.render_tofu_json``): an import id carries
    contract text (a Glue database or table name), and OpenTofu reads a ``${...}`` or
    ``%{...}`` in a ``.tf.json`` string as a template, so ``file("...")`` there would
    read the host's files into the plan. Escaped, it is the literal id. The module is
    written again where it is named (``iac.module.write_module``).
    """
    if not blocks:
        return
    rendered = json.loads(render_tofu_json(import_section(list(blocks))))
    document = json.loads(module_path.read_text(encoding="utf-8"))
    document.setdefault("import", []).extend(rendered.get("import", []))
    write_module(module_path, json.dumps(document, indent=2))


def check_plan(
    plugin: Any,
    module: str,
    tables: Sequence[Any],
    shown: Optional[Mapping[str, Any]],
    logger: logging.Logger,
    held: Collection[str] = (),
    owners: Optional[Mapping[str, str]] = None,
) -> Adoption:
    """Review each table the saved plan adopts; refuse the run on any difference.

    ``shown`` is the saved plan as ``tofu show -json`` prints it, ``module`` the module
    text the tables are declared in, ``held`` the addresses the run leaves as they are
    (``_apply_table_hold``), which say what they keep themselves. A plugin whose review
    compares nothing with the contract words the line of each itself
    (``adoption_review_line(name, other)``, ``other`` the product ``owners`` names for it by
    address). Returns what a run that goes on adopts.
    """
    if not tables:
        return Adoption()
    named: Dict[str, str] = {block.to: str(block.table) for block in tables}
    review = getattr(plugin, "review_table_adoption", None)
    noun = noun_of(plugin)
    own = getattr(plugin, "adoption_mismatch_remediation", None)
    own_lines = [str(line) for line in own] if isinstance(own, (list, tuple)) else None
    words_its_own = own_lines is not None
    if shown is None:
        raise _unchecked(
            named, "`tofu show -json` could not read the saved plan", noun, words_its_own
        )
    if not callable(review):
        raise _unchecked(
            named, "the provider plugin cannot compare them with the contract", noun, words_its_own
        )
    declared = declared_resources(module)
    consequence = getattr(plugin, "replace_consequence", None)
    reviews = review_tables(
        shown,
        named,
        declared,
        review,
        consequence if isinstance(consequence, str) and consequence else REPLACE_CONSEQUENCE,
    )
    refused = [entry for entry in reviews if not entry.matches]
    if refused:
        err = CLIError(
            1,
            "table_adoption_mismatch",
            {
                "error": f"{len(refused)} of the {len(reviews)} {noun}(s) to adopt differ from "
                "the contract, so none was adopted and nothing was applied:\n"
                + "\n".join(difference_lines(refused)),
                "tables": [entry.as_event() for entry in refused],
                "remediation": (
                    own_lines
                    if own_lines is not None
                    else [
                        "Change the contract to describe each table as it is (its schema and "
                        f"binding), or change the table, then re-run with {ADOPT_TABLES_FLAG}",
                        "To leave a table outside forge, remove it from the contract's exposes",
                    ]
                ),
            },
        )
        if words_its_own:
            err.suggestions = [_NOTHING_APPLIED]
        raise err
    words = getattr(plugin, "adoption_review_line", None)
    for entry in reviews:
        if callable(words):
            other = (owners or {}).get(entry.address)
            said = _answer(words, entry.table, other, default=f"{entry.table}: imported")
        else:
            said = f"{entry.table} matches the contract: the plan imports it"
        # soft_wrap: a piped run (a CI log) keeps each line whole, as Rich would cut it at 80.
        cprint_literal(f"  adoption:    {said}", soft_wrap=True)
        if entry.updates and entry.address not in held:
            cprint_literal(
                "               and changes in place: " + "; ".join(entry.updates), soft_wrap=True
            )
    return Adoption(tuple(reviews))


def audit_take_over(logger: logging.Logger, tables: Sequence[Any]) -> None:
    """The run is about to apply a plan that takes ``tables`` over (reviews, or the names a
    saved plan recorded). An ownership change, audited at WARNING as the other ownership
    and data-loss overrides are (``packaging_adoption_override``); never for a run that
    applies nothing (a dry run, a refusal)."""
    if not tables:
        return
    described = [t.as_event() if isinstance(t, TableReview) else {"table": str(t)} for t in tables]
    warn(logger, "table_adoption_accepted", tables=described)


def _unchecked(
    named: Mapping[str, str], why: str, noun: str = "table", words_its_own: bool = False
) -> CLIError:
    """The tables could not be compared with the contract, so none is adopted."""
    err = CLIError(
        1,
        "table_adoption_mismatch",
        {
            "error": f"{why}, so the {noun}s to adopt ({', '.join(sorted(named.values()))}) "
            "could not be checked against the contract; nothing was adopted",
            "tables": [{"table": name, "address": a} for a, name in sorted(named.items())],
        },
    )
    if words_its_own:
        err.suggestions = [_NOTHING_APPLIED]
    return err


def say_bound(record: Mapping[str, Any]) -> None:
    """``fluid apply plan.json``: name the tables its saved plan adopts."""
    adopted = record.get("adoptedTables")
    if isinstance(adopted, list) and adopted:
        cprint_literal(
            "  adoption:    the saved plan adopts " + ", ".join(str(t) for t in adopted),
            soft_wrap=True,
        )
