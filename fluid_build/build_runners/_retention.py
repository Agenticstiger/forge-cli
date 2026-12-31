# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Retention sweeper.

Reads the top-level ``retention`` block: ``runState``, ``runLogs``, ``lineage``, ``dlq``
(each an ISO-8601 duration). ``fluid policy-apply`` writes a product's block to
``<state root>/policies/<product>/retention.json``; :func:`load_product_policies` reads it
back, and :func:`sweep_all` keeps each product's files to the horizons that product declared.
A product with no policy file, and a field a policy leaves out, keep the schema's defaults
(:data:`DEFAULTS`). Emits an audit log entry per deletion.

Where the state root keeps a product's files:

* ``logs/<product>/...`` (and ``lineage/<product>/...``, when a folder per product exists
  there) are swept at that product's horizon.
* ``runs/<product>/<build>/`` holds two kinds of file. The run records, in ``runs/``
  (``runs/<product>/<build>/runs/<run-id>.json``, and the ``<build>.publish`` folder an Iceberg
  publish keeps its record in), are history and are swept at the product's ``runState``
  horizon. The rest is what the next run resumes from: the ``cursors/`` and ``watermarks/`` of
  each stream, and the apply lock of a streaming build. A build that runs less often than the
  horizon needs its cursor to still be there, or the next run reads the whole source again, so
  none of it is ever aged, and neither is any file the sweep does not know to be a run record.
* ``dlq/<run-id>/...`` is keyed by run, not by product. The writer of the dead letters leaves
  ``dlq/<run-id>/.owner`` naming its product (:func:`read_owner`); a folder written before that
  is attributed through its run record, ``runs/<product>/<build>/runs/<run-id>.json``. A
  dead-letter folder with neither (run records are swept sooner than dead letters by default)
  has an unknown owner, so it is swept at the LONGEST dead-letter period any policy declares,
  and not at all while a policy cannot be read: a deletion cannot be taken back, and the owner
  may be the product that asked for the longest period. The marker is never aged beside the
  dead letters it describes: it goes with the last of them.
* A policy that cannot be read (not JSON, an unknown key, a period that is not an ISO-8601
  duration or is out of range, a file that is not a regular file, a folder or file the sweep may
  not open, a stray file where a product's folder should be, too big) means nothing of that
  product is swept. When ``policies/`` itself cannot be listed no product's declaration is
  known, so nothing is swept at all. Falling back to the defaults would delete what the
  contract may have asked to keep. A link under ``policies/`` is read through: reading a
  period cannot reach a file the sweep deletes.
* Deletion never leaves a product's own folder: a product folder that is a link is not entered,
  and the walk inside it follows no link. A link to a file is aged by its own time, and what
  goes is the link, never the file it points at. A category folder (``runs/``, ``logs/``,
  ``lineage/``, ``dlq/``) that is itself a link is followed when the operator named the state
  root, as it always was: that is their own arrangement (the state kept on another volume).
* A state root the operator did not name is the ``.fluid`` of the working folder, and a checkout
  decides what is in it. The sweep of that root keeps inside it: ``policies/`` or a category
  folder that is a link (whether it leads out of the root or into it) is not read or swept
  (:func:`linked_category_folders`), and every deletion is held to a file whose folder resolves
  inside the root (``inside`` of :func:`sweep_dir`). Naming the root lifts both.
"""

from __future__ import annotations

import json
import logging
import os
import re
import stat
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Optional, Sequence, Set, Tuple

from ._ids import IdentifierViolation, validate_identifier
from ._path_safety import is_inside

LOG = logging.getLogger("fluid.acquire.retention")

DEFAULTS = {
    "runState": "P30D",
    "runLogs": "P90D",
    "lineage": "P365D",
    "dlq": "P180D",
}

#: The folders under the state root that a sweep walks.
CATEGORY_FOLDERS = ("runs", "logs", "lineage", "dlq")

_ISO_DURATION_RE = re.compile(
    r"^P(?!$)(?:(\d+)Y)?(?:(\d+)M)?(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$"
)


class DurationOutOfRange(ValueError):
    """A well-formed ISO-8601 duration too long for a ``timedelta`` (``P99999999999Y``)."""


def parse_iso_duration(s: str) -> timedelta:
    m = _ISO_DURATION_RE.match(s)
    if not m:
        raise ValueError(f"invalid ISO-8601 duration: {s}")
    years, months, weeks, days, hours, minutes, seconds = (int(g or 0) for g in m.groups())
    # Approximate years/months as days. Acceptable for retention windows.
    total_days = years * 365 + months * 30 + weeks * 7 + days
    try:
        return timedelta(days=total_days, hours=hours, minutes=minutes, seconds=seconds)
    except OverflowError:  # a period no timedelta holds (P99999999999Y)
        raise DurationOutOfRange(f"ISO-8601 duration out of range: {s}") from None


@dataclass
class RetentionConfig:
    run_state: timedelta
    run_logs: timedelta
    lineage: timedelta
    dlq: timedelta

    @classmethod
    def from_dict(cls, d: Optional[Dict[str, str]]) -> "RetentionConfig":
        merged = dict(DEFAULTS)
        if d:
            merged.update({k: v for k, v in d.items() if v is not None})
        return cls(
            run_state=parse_iso_duration(merged["runState"]),
            run_logs=parse_iso_duration(merged["runLogs"]),
            lineage=parse_iso_duration(merged["lineage"]),
            dlq=parse_iso_duration(merged["dlq"]),
        )


@dataclass
class SweepResult:
    deleted_paths: List[Path]
    total_bytes: int


# ── The policy files ``fluid policy-apply`` writes ──────────────────────

#: Where a product's retention block lands under the state root.
POLICY_DIR = "policies"
POLICY_FILE = "retention.json"

#: A retention block is four short durations. A bigger file is not one, and is not read whole.
MAX_POLICY_BYTES = 64 * 1024


#: The ``problems`` key for ``policies/`` itself, when it cannot be listed. It is no product's name
#: (a folder name has no ``/``).
ROOT_PROBLEM = "policies/"


@dataclass
class ProductPolicies:
    """The retention each product declared, and the products whose policy could not be read."""

    #: product -> its horizons (a field the policy omits holds the default).
    configs: Dict[str, RetentionConfig] = field(default_factory=dict)
    #: product -> its horizons as ISO-8601 text, for the report.
    declared: Dict[str, Dict[str, str]] = field(default_factory=dict)
    #: product -> why its policy was refused. Nothing of these products is swept.
    problems: Dict[str, str] = field(default_factory=dict)
    #: product -> where its declaration came from (a contract, or its policy file).
    sources: Dict[str, str] = field(default_factory=dict)
    #: Some declaration cannot be known at all (``policies/`` cannot be listed, a contract that
    #: was asked for cannot be read), so no deletion is safe and nothing is swept.
    blocked: bool = False
    #: Every product something declared a retention for, readable or not: a folder whose name
    #: differs from one of these only in case may be that product's (:func:`with_case_conflicts`).
    names: Set[str] = field(default_factory=set)


def _read_policy_text(path: Path) -> str:
    with path.open("rb") as handle:
        raw = handle.read(MAX_POLICY_BYTES + 1)
    if len(raw) > MAX_POLICY_BYTES:
        raise ValueError(f"is bigger than {MAX_POLICY_BYTES} bytes")
    return raw.decode("utf-8")


def _parse_policy(text: str) -> Dict[str, str]:
    """The ISO-8601 periods a retention block declares, or ``ValueError`` saying why not."""
    try:
        block = json.loads(text)
    except (ValueError, RecursionError):
        raise ValueError("is not valid JSON") from None
    return declared_periods(block)


def declared_periods(block: Any) -> Dict[str, str]:
    """The ISO-8601 periods of a ``retention`` block (a policy file's, or a contract's), or
    ``ValueError`` saying why the block is refused."""
    if not isinstance(block, dict):
        raise ValueError("is not a JSON object")
    unknown = sorted(str(k) for k in block if k not in DEFAULTS)
    if unknown:
        shown = ", ".join(repr(key[:40]) for key in unknown[:5])
        raise ValueError(f"has an unknown key: {shown}")
    declared: Dict[str, str] = {}
    for key, value in block.items():
        if value is None:
            continue
        if not isinstance(value, str):
            raise ValueError(f"{key} is not an ISO-8601 duration string")
        try:
            period = parse_iso_duration(value)
        except DurationOutOfRange:
            raise ValueError(
                f"{key} is out of range: longer than any period a sweep compares"
            ) from None
        except ValueError:
            raise ValueError(f"{key} is not an ISO-8601 duration") from None
        if period <= timedelta(0):
            raise ValueError(f"{key} is a period of zero: declare how long to keep it")
        declared[key] = value
    return declared


def load_product_policies(
    state_root: Path, *, skip_categories: FrozenSet[str] = frozenset()
) -> ProductPolicies:
    """Read ``<state_root>/policies/<product>/retention.json`` for every product that has one.

    Anything that keeps a policy from being read is a problem of that product, never a reason
    to use the defaults for it: a refused file, a file or folder the sweep may not open, a
    link to nothing, a stray file where the product's folder should be (named only when the
    product has files to sweep). ``policies/`` that cannot be listed is a problem of every
    product (:attr:`ProductPolicies.blocked`). A link that points at a readable folder or file is
    read through.

    The folders named in ``skip_categories`` (:func:`linked_category_folders`) are not read:
    ``policies`` among them leaves every declaration unknown, so it blocks the sweep; the
    category folders are not listed for the products that have files.
    """
    out = ProductPolicies()
    if POLICY_DIR in skip_categories:
        out.problems[ROOT_PROBLEM] = f"{POLICY_DIR} is not read"
        out.blocked = True
        return out
    root = state_root / POLICY_DIR
    try:
        entries = sorted(os.scandir(root), key=lambda e: e.name)
    except FileNotFoundError:
        if os.path.islink(root):  # a link to nothing: the policies are somewhere that is gone
            out.problems[ROOT_PROBLEM] = f"{POLICY_DIR} is a link to nothing"
            out.blocked = True
        return out
    except OSError as exc:  # not a folder, or one this process may not list
        out.problems[ROOT_PROBLEM] = f"{POLICY_DIR} cannot be listed ({type(exc).__name__})"
        out.blocked = True
        return out
    products = {p.casefold() for p in product_folders(state_root, skip_categories)}
    for entry in entries:
        name = entry.name
        try:
            is_folder = entry.is_dir()
        except OSError:
            is_folder = False
        if not is_folder:
            if name.casefold() in products:
                out.problems[name] = f"{POLICY_DIR}/{name} is not a folder"
                out.names.add(name)
            continue
        path = Path(entry.path) / POLICY_FILE
        label = f"{POLICY_DIR}/{name}/{POLICY_FILE}"
        try:
            try:
                mode = os.stat(path).st_mode
            except FileNotFoundError:
                if os.path.islink(path):
                    out.names.add(name)
                    raise ValueError("is a link to nothing") from None
                continue  # the product has other policies (alerts, a budget) but no retention
            out.names.add(name)
            if not stat.S_ISREG(mode):
                raise ValueError("is not a regular file")
            declared = _parse_policy(_read_policy_text(path))
        except (OSError, UnicodeDecodeError) as exc:
            out.problems[name] = f"{label} cannot be read ({type(exc).__name__})"
            continue
        except ValueError as exc:
            out.problems[name] = f"{label} {exc}"
            continue
        out.configs[name] = RetentionConfig.from_dict(declared)
        out.declared[name] = {**DEFAULTS, **declared}
        out.sources[name] = label
    return out


def _periods(declared: Dict[str, str]) -> str:
    return ", ".join(f"{key} {declared[key]}" for key in DEFAULTS)


def with_contracts(base: ProductPolicies, paths: Sequence[Path]) -> ProductPolicies:
    """``base`` with the ``retention`` block of each contract in ``paths`` on top.

    A contract is the declaration of its product: its block's periods, the defaults when it
    declares none. A policy file (what ``fluid policy-apply`` wrote) is only a copy of it, so
    the two must agree: a contract and a policy file that disagree leave the product unswept
    (a stale file, or a contract read without its overlays), and the message says how to settle
    it. Two contracts for one product, a product whose policy file could not be read, and a
    contract that cannot be read are never settled by guessing: the first two leave that
    product unswept, the last leaves the declarations unknown and nothing is swept.
    """
    from fluid_build._schema_versions import why_not_act
    from fluid_build.loader import load_contract_fields

    out = ProductPolicies(
        configs=dict(base.configs),
        declared=dict(base.declared),
        problems=dict(base.problems),
        sources=dict(base.sources),
        blocked=base.blocked,
        names=set(base.names),
    )
    seen: Dict[str, Path] = {}
    for path in paths:
        try:
            # The one loader: it refuses a key given twice, follows a `$ref` the fields sit
            # behind and reads nothing else of the contract.
            contract = load_contract_fields(
                path, "id", "retention", "fluidVersion", "requiredExtensions"
            )
        except Exception as exc:  # noqa: BLE001 - unreadable, over its caps, not YAML, a key twice
            out.problems[str(path)] = f"{path} cannot be read ({type(exc).__name__})"
            out.blocked = True
            continue
        product = contract.get("id") if isinstance(contract, dict) else None
        if not isinstance(product, str) or not product:
            out.problems[str(path)] = f"{path} has no product id"
            out.blocked = True
            continue
        out.names.add(product)
        if product in seen:
            _refuse(
                out, product, f"{product} is declared by two contracts, {seen[product]} and {path}"
            )
            continue
        seen[product] = path
        unknown = why_not_act(contract)
        if unknown is not None:  # its retention block may not mean what it reads as
            upgrade = " Upgrade data-product-forge." if unknown[0].endswith("_unknown") else ""
            _refuse(
                out,
                product,
                f"{path}: {unknown[1]} Nothing of this product was deleted.{upgrade}",
            )
            continue
        if product in out.problems:
            continue  # its policy file could not be read: the contract does not settle that
        block = contract.get("retention")
        declared: Dict[str, str] = {}
        if block is not None:
            try:
                declared = declared_periods(block)
            except ValueError as exc:
                out.problems[product] = f"{path} retention {exc}"
                _drop(out, product)
                continue
        held = {**DEFAULTS, **declared}
        filed = out.declared.get(product)
        if filed is not None and filed != held:
            _refuse(
                out,
                product,
                f"{path} declares {_periods(held)} but {out.sources[product]} declares "
                f"{_periods(filed)}. Run fluid policy-apply again, or remove the file",
            )
            continue
        out.configs[product] = RetentionConfig.from_dict(declared)
        out.declared[product] = held
        out.sources[product] = str(path) if block is not None else f"{path} (declares no retention)"
    return out


def _drop(policies: ProductPolicies, product: str) -> None:
    for table in (policies.configs, policies.declared, policies.sources):
        table.pop(product, None)


def _refuse(policies: ProductPolicies, product: str, why: str) -> None:
    policies.problems[product] = why
    _drop(policies, product)


def with_case_conflicts(policies: ProductPolicies, folders: Iterable[str]) -> ProductPolicies:
    """``policies`` with a problem for each folder that matches a declared product only up to
    case, whether or not that product's declaration could be read. On a case-insensitive file
    system (macOS and Windows by default) ``runs/Foo`` and ``runs/foo`` are one folder, so the
    declaration of ``foo`` is the folder's, and matching names exactly would sweep it at the
    defaults; on a case-sensitive one they are two products. Either way a guess deletes data,
    so the folder is left unswept."""
    declared = {name.casefold(): name for name in policies.names | set(policies.configs)}
    out = ProductPolicies(
        configs=dict(policies.configs),
        declared=dict(policies.declared),
        problems=dict(policies.problems),
        sources=dict(policies.sources),
        blocked=policies.blocked,
        names=set(policies.names),
    )
    # Two declarations whose names differ only in case are one product on a case-insensitive
    # file system, and nothing says which is meant: neither is swept.
    spellings: Dict[str, List[str]] = {}
    for name in sorted(policies.names | set(policies.configs)):
        spellings.setdefault(name.casefold(), []).append(name)
    for names in spellings.values():
        if len(names) > 1:
            for name in names:
                out.problems[name] = (
                    f"{name} is declared under {' and '.join(names)}, which differ only in case: "
                    "not swept, so a deletion is never taken on a guess. Keep one spelling"
                )
                _drop(out, name)
    for folder in folders:
        other = declared.get(folder.casefold())
        if other is not None and other != folder and folder not in out.names | set(out.configs):
            out.problems.setdefault(
                folder,
                f"the folder {folder} matches the declared product {other} except for case: "
                "not swept, so a deletion is never taken on a guess. Rename one of them",
            )
    return out


# ── The sweep ───────────────────────────────────────────────────────────


def _is_older_than(path: Path, horizon: timedelta, now: datetime) -> bool:
    """Whether ``path`` was last modified more than ``horizon`` ago. A link is aged by its own
    time, never its target's (what ``systemd-tmpfiles`` does): the target may be a file the sweep
    never owned, and a new link to an old file is not an old link."""
    try:
        mtime = datetime.fromtimestamp(path.lstat().st_mtime, tz=timezone.utc)
    except (OSError, OverflowError, ValueError):
        # Gone, not statable (a path too long to follow), or a time no datetime holds: what
        # cannot be aged is kept.
        return False
    return (now - mtime) > horizon


def _sweep_file(
    f: Path, horizon: timedelta, now: datetime, into: SweepResult, inside: Optional[Path] = None
) -> None:
    if _is_older_than(f, horizon, now):
        if inside is not None and not is_inside(f.parent, inside):
            LOG.warning("retention.skip-outside path=%s", f)  # held to ``inside``: never deleted
            return
        try:
            size = f.lstat().st_size
            f.unlink()
            into.total_bytes += size
            into.deleted_paths.append(f)
            LOG.info("retention.delete path=%s", f)
        except OSError as exc:
            LOG.warning("retention.delete-failed path=%s err=%s", f, exc)


def sweep_dir(
    root: Path,
    horizon: timedelta,
    now: Optional[datetime] = None,
    inside: Optional[Path] = None,
    *,
    keep: FrozenSet[str] = frozenset(),
) -> SweepResult:
    """Recursively delete files older than ``horizon`` under ``root``. With ``inside``, a file is
    deleted only when the folder that holds it resolves inside that folder: whatever ``root``
    leads to, nothing outside ``inside`` is touched.

    A file of ``root`` itself (not of a folder below it) whose name is in ``keep`` is left."""
    now = now or datetime.now(timezone.utc)
    result = SweepResult([], 0)
    if inside is not None:
        inside = _resolved(inside)
        if inside is None:  # a folder that cannot be resolved holds nothing
            return result
    if not root.exists():
        return result
    try:
        for f in root.rglob("*"):
            if _is_file(f) and not (f.name in keep and f.parent == root):
                _sweep_file(f, horizon, now, result, inside)
    except OSError as exc:  # a tree nobody may list, or deeper than a path may be
        LOG.warning("retention.unreadable path=%s err=%s", root, type(exc).__name__)
    return result


def _children(root: Path) -> List[Path]:
    """What ``root`` holds, in name order. Nothing when it is missing, is not a folder, or may
    not be listed (said in the log): what cannot be listed is not swept, and the rest still is."""
    try:
        return sorted(root.iterdir(), key=lambda p: p.name)
    except (FileNotFoundError, NotADirectoryError):
        return []
    except OSError as exc:
        LOG.warning("retention.unreadable path=%s err=%s", root, type(exc).__name__)
        return []


def _is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:  # a link into a place nobody may enter, a path too long to follow
        return False


def _is_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def _real_dir(path: Path) -> bool:
    """A folder that is not a link: the only kind a sweep enters."""
    return _is_dir(path) and not path.is_symlink()


def _merge(into: SweepResult, other: SweepResult) -> None:
    into.deleted_paths.extend(other.deleted_paths)
    into.total_bytes += other.total_bytes


def _sweep_per_product(
    root: Path,
    horizon_of: Callable[[str], timedelta],
    default: timedelta,
    skip: FrozenSet[str],
    now: datetime,
    inside: Optional[Path] = None,
) -> SweepResult:
    """A category folder with one folder per product: each is swept at its own product's
    horizon. A product in ``skip`` is left alone, a link is not entered, and a file that lies
    directly in ``root`` belongs to no product, so it is held to ``default``. With ``inside``
    nothing is deleted outside that folder (:func:`sweep_dir`)."""
    result = SweepResult([], 0)
    for child in _children(root):
        if _real_dir(child):
            if child.name not in skip:
                _merge(result, sweep_dir(child, horizon_of(child.name), now, inside))
        elif not _is_dir(child) and _is_file(child):
            _sweep_file(child, default, now, result, inside)
    return result


#: The folder of a build that holds its run records (``FileStateStore``). Everything else in a
#: build's folder is state the build resumes from, or is not ours: none of it is aged.
RUN_RECORDS_FOLDER = "runs"


def _sweep_run_records(
    root: Path,
    horizon_of: Callable[[str], timedelta],
    skip: FrozenSet[str],
    now: datetime,
    inside: Optional[Path] = None,
) -> SweepResult:
    """``runs/<product>/<build>/runs/``: the run records of each build, at its product's horizon.

    The cursors and watermarks beside them are what a build resumes from, so they are never
    swept; nor is a file that lies elsewhere under ``runs/``, which nothing the sweep knows
    wrote as a record. A product in ``skip`` is left alone, and a product, build or record
    folder that is a link is not entered."""
    result = SweepResult([], 0)
    for product in _children(root):
        if not _real_dir(product) or product.name in skip:
            continue
        horizon = horizon_of(product.name)
        for build in _children(product):
            if not _real_dir(build):
                continue
            records = build / RUN_RECORDS_FOLDER
            if _real_dir(records):
                _merge(result, sweep_dir(records, horizon, now, inside))
    return result


def run_owners(runs_root: Path) -> Dict[str, str]:
    """run id -> product, from the run records ``runs/<product>/<build>/runs/<run-id>.json``.

    A run id two products both hold has no single owner and is left out."""
    owners: Dict[str, str] = {}
    shared: Set[str] = set()
    for product in _children(runs_root):
        if not _real_dir(product):
            continue
        for build in _children(product):
            if not _real_dir(build):
                continue
            try:
                with os.scandir(build / RUN_RECORDS_FOLDER) as listing:
                    stems = [
                        e.name[:-5] for e in listing if e.name.endswith(".json") and e.is_file()
                    ]
            except OSError:  # no run records here, or none this process may list
                continue
            for stem in stems:
                if owners.setdefault(stem, product.name) != product.name:
                    shared.add(stem)
    for run_id in shared:
        owners.pop(run_id, None)
    return owners


def _lazy_run_owners(runs_root: Path) -> Callable[[], Dict[str, str]]:
    """:func:`run_owners` of ``runs_root``, built on first use and then kept."""
    built: List[Dict[str, str]] = []

    def owners() -> Dict[str, str]:
        if not built:
            built.append(run_owners(runs_root))
        return built[0]

    return owners


#: The file a dead-letter writer leaves in ``dlq/<run-id>/``, naming the product behind it.
OWNER_FILE = ".owner"

#: A marker is a few dozen bytes. A bigger file is not one, and is not read whole.
MAX_OWNER_BYTES = 4 * 1024


def read_owner_marker(folder: Path) -> Tuple[str, Optional[str]]:
    """What ``folder/.owner`` says, as ``(state, product)``.

    ``("owner", product)``: a marker the sweep believes. It is a regular file (a link is never
    followed), is small, is a JSON object that names the folder's own run, and holds a
    ``product_id`` that is a plain identifier (the id grammar every runner enforces, so it can
    only be a lookup key). ``("shared", None)``: two products wrote dead letters under this run
    id, so no one owns the folder. ``("invalid", None)``: a file the sweep does not trust.
    ``("absent", None)``: there is none.

    Anything but ``owner`` is not a claim: the folder is attributed as before (its run record,
    then the longest period), because believing a marker that does not hold up could sweep a
    product's dead letters sooner than it declared.
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    flags |= getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(folder / OWNER_FILE, flags)
    except FileNotFoundError:
        return "absent", None
    except OSError:  # a link, or one this process may not open
        return "invalid", None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return "invalid", None
        raw = os.read(fd, MAX_OWNER_BYTES + 1)
    except OSError:
        return "invalid", None
    finally:
        os.close(fd)
    if len(raw) > MAX_OWNER_BYTES:
        return "invalid", None
    try:
        block = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):  # not UTF-8 or not JSON
        return "invalid", None
    if not isinstance(block, dict) or block.get("run_id") != folder.name:
        return "invalid", None
    if block.get("shared") is True:
        return "shared", None
    try:
        return "owner", validate_identifier(block.get("product_id"), kind="contract.id")
    except IdentifierViolation:
        return "invalid", None


def read_owner(folder: Path) -> Optional[str]:
    """The product that ``folder/.owner`` names, or ``None`` when there is no marker to trust
    (:func:`read_owner_marker`)."""
    state, product = read_owner_marker(folder)
    return product if state == "owner" else None


def _sweep_dead_letter_folder(
    folder: Path, horizon: timedelta, now: datetime, inside: Optional[Path] = None
) -> SweepResult:
    """One run's dead letters, at ``horizon``. The ``.owner`` marker is not aged beside them: it
    is as old as the folder, so by itself it would go while a later stream's file stayed, and
    that file would lose its owner. It goes with the last of them."""
    result = sweep_dir(folder, horizon, now, inside, keep=frozenset({OWNER_FILE}))
    try:
        with os.scandir(folder) as listing:
            others = [entry for entry in listing if entry.name != OWNER_FILE]
    except OSError:
        return result
    if not others:
        _sweep_file(folder / OWNER_FILE, horizon, now, result, inside)
    return result


def _dead_letter_owner(
    child: Path, is_folder: bool, owners: Callable[[], Dict[str, str]], declared: Dict[str, str]
) -> Optional[str]:
    """The product a ``dlq/`` entry belongs to, or ``None`` when nobody can be named: the one the
    folder's ``.owner`` marker names, else the one whose run record names the run (not when the
    marker says that two products wrote under the run id). An owner that differs from a declared
    product only in case is not named either: on some file systems it is the same folder."""
    state, owner = read_owner_marker(child) if is_folder else ("absent", None)
    if owner is None and is_folder and state != "shared":
        owner = owners().get(child.name)
    if owner is not None and declared.get(owner.casefold(), owner) != owner:
        return None
    return owner


def _sweep_dead_letters(
    children: List[Path],
    owners: Callable[[], Dict[str, str]],
    policies: ProductPolicies,
    config: RetentionConfig,
    now: datetime,
    inside: Optional[Path] = None,
) -> SweepResult:
    """``dlq/<run-id>/``: each folder is held to the dead-letter period of its run's product.

    The product is the one the folder's ``.owner`` marker names, else the one whose run record
    names the run (``owners`` builds that index, and only when a folder has no marker). A folder
    with neither has an owner nobody can name, and so has one that two products wrote under one
    run id (its marker says so, and a run record that is left names only one of them), and one
    whose owner differs from a declared product only in case (the same folder on some file
    systems). Each is swept at the longest dead-letter period any policy declares (never
    earlier than a declaration), and not at all while a policy is unreadable, since that policy
    may be the owner's."""
    result = SweepResult([], 0)
    unknown_owner: Optional[timedelta] = None
    if not policies.problems:
        unknown_owner = max([config.dlq, *(c.dlq for c in policies.configs.values())])
    declared = {name.casefold(): name for name in policies.names | set(policies.configs)}
    for child in children:
        if _is_dir(child) and child.is_symlink():
            continue
        is_folder = _is_dir(child)
        owner = _dead_letter_owner(child, is_folder, owners, declared)
        if owner is not None:
            if owner in policies.problems:
                continue
            horizon: Optional[timedelta] = policies.configs.get(owner, config).dlq
        else:
            horizon = unknown_owner
        if horizon is None:
            continue
        if is_folder:
            _merge(result, _sweep_dead_letter_folder(child, horizon, now, inside))
        elif _is_file(child):
            _sweep_file(child, horizon, now, result, inside)
    return result


def _resolved(path: Path) -> Optional[Path]:
    try:
        return path.resolve()
    except (OSError, RuntimeError):  # a link loop, or a path no file system will follow
        return None


def linked_category_folders(state_root: Path) -> Dict[str, str]:
    """The folders under ``state_root`` that a sweep must not read, each with why, keyed by the
    folder and a ``/`` (``runs/``; no product's name has one): the category folders and
    ``policies``, when one does not resolve to itself, because it is a link (out of
    ``state_root`` or into it) or cannot be resolved.

    For a state root the operator did not name, which is the checkout's own. A link there is
    the checkout's arrangement, not the operator's, and a sweep that followed it would age the
    files of whatever it points at: outside the root, or in the root's other folders (policy
    files, cursors). A named root keeps following its links, as it always did."""
    root = _resolved(state_root)
    refused: Dict[str, str] = {}
    for folder in (*CATEGORY_FOLDERS, POLICY_DIR):
        target = _resolved(state_root / folder)
        if root is not None and target == root / folder:
            continue
        where = f"{target}" if target is not None else "a place that cannot be resolved"
        effect = "nothing is swept" if folder == POLICY_DIR else "not swept"
        refused[f"{folder}/"] = (
            f"{folder} is a link to {where}: {effect}, because a bare command does not follow a "
            f"link in its own state folder. Pass --state-root {state_root} to sweep it as it is; "
            "the contract in the working folder is then not read, so name it as an argument"
        )
    return refused


def linked_categories(state_root: Path) -> Dict[str, str]:
    """The category folders (``runs/``, ``logs/``, ``lineage/``, ``dlq/``) that are links, and
    where each points. A sweep of a named root follows them (state kept on another volume is
    the operator's own arrangement), so it says which ones it went through."""
    out: Dict[str, str] = {}
    for category in CATEGORY_FOLDERS:
        folder = state_root / category
        try:
            if folder.is_symlink():
                out[category] = os.readlink(folder)
        except OSError:
            continue
    return out


def product_folders(state_root: Path, skip_categories: FrozenSet[str] = frozenset()) -> Set[str]:
    """The products that have files under ``runs/``, ``logs/`` or ``lineage/`` (less the
    category folders in ``skip_categories``, which are not entered)."""
    names: Set[str] = set()
    for category in ("runs", "logs", "lineage"):
        if category not in skip_categories:
            names.update(c.name for c in _children(state_root / category) if _real_dir(c))
    return names


def sweep_all(
    state_root: Path,
    config: RetentionConfig,
    policies: Optional[ProductPolicies] = None,
    *,
    skip_categories: FrozenSet[str] = frozenset(),
    confine: bool = False,
) -> Dict[str, SweepResult]:
    """Sweep ``state_root``. ``config`` holds the horizons of a product with no policy;
    ``policies`` (:func:`load_product_policies`) holds what the others declared. The category
    folders named in ``skip_categories`` (``runs``, ``logs``, ``lineage``, ``dlq``) are not
    entered: see :func:`linked_category_folders`. With ``confine`` every deletion is held to a
    file whose folder resolves inside ``state_root`` (:func:`sweep_dir`)."""
    now = datetime.now(timezone.utc)
    policies = policies or ProductPolicies()
    inside = _resolved(state_root) if confine else None
    if policies.blocked or (confine and inside is None):
        return {
            category: SweepResult([], 0) for category in ("run_state", "run_logs", "lineage", "dlq")
        }
    skip = frozenset(policies.problems)
    runs = state_root / "runs"

    def of(field_name: str) -> Callable[[str], timedelta]:
        return lambda product: getattr(policies.configs.get(product, config), field_name)

    def per_product(category: str, field_name: str, default: timedelta) -> SweepResult:
        if category in skip_categories:
            return SweepResult([], 0)
        return _sweep_per_product(state_root / category, of(field_name), default, skip, now, inside)

    def run_state() -> SweepResult:
        if "runs" in skip_categories:
            return SweepResult([], 0)
        return _sweep_run_records(runs, of("run_state"), skip, now, inside)

    # Dead letters first. A folder its writer marked needs no index; the others are attributed
    # through the run records, which the run state sweep below deletes, so the index is built
    # (once, the first time a folder has no marker) before that sweep runs. A refused ``runs``
    # folder is not read for it.
    owner_index = (lambda: {}) if "runs" in skip_categories else _lazy_run_owners(runs)
    dead_letters = _sweep_dead_letters(
        [] if "dlq" in skip_categories else _children(state_root / "dlq"),
        owner_index,
        policies,
        config,
        now,
        inside,
    )
    return {
        "run_state": run_state(),
        "run_logs": per_product("logs", "run_logs", config.run_logs),
        "lineage": per_product("lineage", "lineage", config.lineage),
        "dlq": dead_letters,
    }
