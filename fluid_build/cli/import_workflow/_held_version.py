# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The FLUID version of the contract that is already where an import writes.

A new contract declares the default version. Where a contract stands at the path an import writes,
and names a version this package knows, the proposal is made for that version instead: its ids,
how it holds a password, everything. So an upgrade of the package changes nothing in a contract
nobody changed: the same import run again says what it said, ``--check`` compares like with like,
and ``--force`` keeps the version a person chose.

A version whose schema does not take what the import has to say is not kept, and neither is one of
0.8 or later, where names and quality rules mean something else than the importers write.
"""

from __future__ import annotations

import json
import os
import stat
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Mapping, Optional, Sequence

import yaml

from fluid_build._schema_versions import from_08_on, is_known
from fluid_build.util.safe_yaml import MAX_YAML_BYTES, load_yaml_safe, read_bounded_file

from ._pysource import clean_chars
from .registry import ImportReport

#: The name the lookup travels under in an importer's ``options``: called with a contract's id and
#: the number of contracts of the run, which together say where the contract is written.
OPTION = "held_version"

_SCHEMAS = Path(__file__).resolve().parents[2] / "schemas"


def named_version(path: Path) -> Optional[str]:
    """The ``fluidVersion`` of the contract at ``path``; ``None`` when nothing is there, when it
    is no regular file (a link is not followed), cannot be read, or names none."""
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return None
        data = read_bounded_file(path, MAX_YAML_BYTES)
        document = None if data is None else load_yaml_safe(data)
    except (OSError, ValueError, yaml.YAMLError):  # what is there is judged where it is written
        return None
    version = document.get("fluidVersion") if isinstance(document, Mapping) else None
    return (version.strip() or None) if isinstance(version, str) else None


def held_version(path: Path) -> Optional[str]:
    """The version of the contract at ``path``, when a proposal can be made for it: one this
    package bundles, before 0.8."""
    version = named_version(path)
    if version is None or not is_known(version) or from_08_on(version):
        return None
    return version


def version_for(
    options: Optional[Mapping[str, Any]], contract_id: object, count: int
) -> Optional[str]:
    """The version held where the contract ``contract_id``, one of ``count``, is written."""
    look: Optional[Callable[[str, int], Optional[str]]] = (options or {}).get(OPTION)
    return look(str(contract_id), count) if look is not None else None


@lru_cache(maxsize=8)
def _validator(version: str) -> Any:
    from fluid_build.schema_manager import schema_validator

    text = (_SCHEMAS / f"fluid-schema-{version}.json").read_text(encoding="utf-8")
    return schema_validator(json.loads(text))


def schema_takes(contract: Mapping[str, Any]) -> bool:
    """Whether the schema of the version ``contract`` names accepts it."""
    return bool(_validator(str(contract["fluidVersion"])).is_valid(contract))


def keep_versions(
    contracts: Iterable[Dict[str, Any]], options: Optional[Mapping[str, Any]]
) -> None:
    """Give each contract the version held where it is written, when its schema takes it. For
    an importer whose contract says the same in every version."""
    contracts = list(contracts)
    for contract in contracts:
        held = version_for(options, contract.get("id"), len(contracts))
        if held is not None and held != contract.get("fluidVersion"):
            if schema_takes({**contract, "fluidVersion": held}):
                contract["fluidVersion"] = held


def built_for_held_version(
    options: Optional[Mapping[str, Any]],
    contract_id: str,
    default: str,
    build: Callable[[str, ImportReport], Dict[str, Any]],
    report: ImportReport,
) -> Dict[str, Any]:
    """``build(version, report)`` for the version held where the one contract is written, else for
    ``default``. For an importer whose contract depends on the version."""
    held = version_for(options, contract_id, 1)
    if held is not None and held != default:
        trial = ImportReport()
        contract = build(held, trial)
        if schema_takes(contract):
            report.mapped_one_to_one.extend(trial.mapped_one_to_one)
            report.required_defaults.extend(trial.required_defaults)
            report.unsupported.extend(trial.unsupported)
            report.notes.extend(trial.notes)
            return contract
    return build(default, report)


def version_line(
    path: Path, written: object, *, recorded: bool = False, proposed: bool = False
) -> Optional[str]:
    """What to say when the contract at ``path`` is replaced by one for ``written``: that its
    version is kept, or why not. ``None`` where it names none. ``recorded``: the source records
    a version of its own. ``proposed``: nothing is written, and keeping a version is not said."""
    named = named_version(path)
    if named is None:
        return None
    if named == written:
        return None if proposed else kept_line(path, named)
    if not is_known(named):
        why = "which this release does not know"
    elif from_08_on(named):
        why = "which an import does not write yet"
    elif recorded:
        why = "but the source records its own version"
    else:
        why = "which has no place for part of what the source says"
    verb = "would be written" if proposed else "written"
    return f"{path} names {clean_chars(named)[:64]}, {why}: {verb} for {written}."


def kept_line(path: object, version: str) -> str:
    """What is said when ``--force`` replaced a contract and kept its version."""
    return (
        f"Kept fluidVersion {version} of {path}. To change it, write that version in the "
        "contract and run the import again with --force."
    )


def not_kept_line(path: object, version: str, lost: Sequence[str], written: str) -> str:
    """What is said when the version of the contract that is there was not kept."""
    what = ", ".join(lost[:3]) or "part of what the source says"
    if len(lost) > 3:
        what += f" and {len(lost) - 3} more"
    return f"{path} names {version}, which has no place for {what}: written for {written}."
