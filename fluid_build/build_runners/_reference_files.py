# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The file a reference rule reads: another product's expose, found as ``consumes[]`` finds it.

A column's ``labels.references: <product id>[.<expose id>].<column>`` makes a ``valid_values``
rule check that every non-null value exists in that product's column, the foreign-key convention
(dbt's ``relationships`` test and Soda's reference check ignore NULL the same way). The local
runner passed no resolver for it, so the rule always read "not executed".

The lookup is the embedded-SQL build's own (``_embedded_sql_io``): the one contract of the
workspace (``fluid.workspace.yaml`` and ``FLUID_UPSTREAM_CONTRACTS``) that declares the product
id, loaded with the run's overlay, and the expose's location read as ``consumes[]`` reads it: the
same ``{{ env.* }}`` refusals (an unset variable, a credential-shaped name) and the local
provider's file name and format rule. What differs is how the expose is chosen. ``consumes[]``
names it; a reference either names it (the three-part form) or names only a column, and then the
product's one expose that has the column **and that this check can open** is read: a topic or a
warehouse table beside the file is not a candidate, so adding a stream face to a product never
switches a consumer's check off. Two exposes this check can open, or none, are refused, naming
them (``util/column_reference.py`` reads the label).

Every refusal is a ``LookupError`` whose message says why. The quality engine reports the rule
as "not executed" with that text, never as passed, which is also what a file that does not exist
yet gets.
"""

from __future__ import annotations

import errno
import glob
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, List, Mapping, Optional, Tuple

from fluid_build._errors import spell
from fluid_build.providers._sql_safety import quote_ansi_string_literal
from fluid_build.util.column_reference import interpretations
from fluid_build.util.upstream_discovery import index_contract_paths

from . import _embedded_sql_io as _io

LOG = logging.getLogger("fluid.build_runners.reference_files")

#: The DuckDB reader for each file format an upstream expose can be read as.
_READERS = {"parquet": "read_parquet", "csv": "read_csv_auto", "json": "read_json_auto"}
_DATABASE_SUFFIXES = (".duckdb", ".db")
#: ``errno`` values that mean "no such file" rather than "cannot read it".
_ABSENT = (errno.ENOENT, errno.ENOTDIR, errno.EBADF, errno.ELOOP)


@dataclass(frozen=True)
class ReferenceFile:
    """The file one reference reads: where it is and how DuckDB reads it."""

    product_id: str
    expose_id: str
    column: str
    #: Absolute: a file, or ``<directory>/*.<ext>`` for a binding that names a directory.
    path: str
    format: str

    @property
    def table_ref(self) -> str:
        """The relation for the check's SQL: the reader over the path as an ANSI string literal."""
        return f"{_READERS[self.format]}({quote_ansi_string_literal(self.path)})"


def open_workspace(contract_dir: Path) -> _io._Workspace:
    """The workspace around ``contract_dir``: the roots to look in and the contracts they hold."""
    root, roots = _io._search_roots(Path(contract_dir))
    index, skipped = index_contract_paths(roots)
    return _io._Workspace(Path(contract_dir), root, roots, index, skipped)


@dataclass(frozen=True)
class ChosenExpose:
    """The expose a reference reads, before its location is resolved."""

    product_id: str
    upstream_path: Path
    upstream: Mapping[str, Any]
    expose: Mapping[str, Any]

    @property
    def expose_id(self) -> str:
        return str(self.expose.get("exposeId") or self.expose.get("id") or "?")


def choose_expose(
    workspace: _io._Workspace,
    head: str,
    column: str,
    *,
    env: Optional[str] = None,
    logger: Optional[logging.Logger] = None,
) -> ChosenExpose:
    """The one expose a reference to ``<head>.<column>`` reads, or ``LookupError`` saying why.

    ``head`` is a product id, or a product id, a dot and an expose id. It is read against the
    products the workspace holds, and a head that two products could own is refused, never settled
    by length (adding a product must not change what an existing label means). With the expose
    named, that one is read. Without it, the candidates are the product's exposes that have the
    column; of those, the ones this check can open (judged on the binding alone: no file system
    call, no environment variable), and exactly one must be left. No file is looked at here.
    """
    where = f"reference {head}.{column}"
    try:
        owners = sorted(p for p in workspace.index if head == p or head.startswith(p + "."))
        if not owners:
            # The workspace's own refusal: no contract declares it (or it is declared twice).
            _io._upstream_contract(workspace, head, None, where=where)
            raise LookupError(f"no contract in the workspace declares id {head!r}")
        loaded: dict = {}
        skipped: List[Tuple[str, LookupError]] = []
        for product in owners:
            try:
                path = _io._upstream_contract(workspace, product, None, where=where)
                loaded[product] = (
                    path,
                    _io._load_upstream(
                        path, _io._validated_env(env), logger or LOG, where, by_hand=False
                    ),
                )
            except _io.ConsumesResolutionError as exc:
                if product == head:
                    raise
                skipped.append((product, LookupError(_clause(exc, where))))
        readings = interpretations(
            head, {p: _expose_ids(upstream) for p, (_, upstream) in loaded.items()}
        )
    except _io.ConsumesResolutionError as exc:
        raise LookupError(_clause(exc, where) + _dotted_hint(head)) from exc
    except OSError as exc:
        raise LookupError(
            f"the location of {head} cannot be read ({os.strerror(exc.errno or 0)})"
        ) from exc
    if not readings:
        if skipped:
            raise skipped[0][1]
        product = max(loaded, key=len)
        rest = head[len(product) + 1 :]
        exposes = ", ".join(sorted(_expose_ids(loaded[product][1]))) or "nothing"
        raise LookupError(
            f"{product} has no expose {rest!r} (it exposes {exposes}), and no contract of the "
            f"workspace declares id {head!r}"
        )
    if len(readings) > 1:
        named = " or ".join(f"expose {e} of {p}" if e else f"the product {p}" for p, e in readings)
        raise LookupError(
            f"{head} could mean more than one product ({named}), and which one this reference "
            "names would be a guess; give the products ids that no other product's id and "
            "expose id spell together"
        )
    if skipped:
        # A product that could not be read might have owned this head: the reading that did load
        # is not trusted over it, so breaking a product never changes what a label means.
        broken = ", ".join(p for p, _ in skipped)
        raise LookupError(
            f"{head} could also name an expose of {broken}, which could not be read "
            f"({skipped[0][1]}), so which product this reference names would be a guess"
        )
    product, expose_id = readings[0]
    path, upstream = loaded[product]
    exposes = _exposes_of(upstream)
    if expose_id is not None:
        expose = next(e for e in exposes if _id_of(e) == expose_id)
        if not _has_column(expose, column):
            raise LookupError(
                f"expose {expose_id} of {product} has no column {column} "
                f"(it has {', '.join(_column_names(expose)) or 'none declared'})"
            )
        return ChosenExpose(product, path, upstream, expose)
    return ChosenExpose(product, path, upstream, _the_expose_with(exposes, product, column))


def resolve_reference_file(
    workspace: _io._Workspace,
    head: str,
    column: str,
    *,
    env: Optional[str] = None,
    logger: Optional[logging.Logger] = None,
) -> ReferenceFile:
    """The file of the one expose that ``<head>.<column>`` names (see :func:`choose_expose`).

    Raises ``LookupError`` (the message says why) when no contract of the workspace declares the
    product, two do, the head is ambiguous, the product has no expose with the column or none
    this check can open or several, the expose is not a local parquet, CSV or JSON file, or its
    location cannot be resolved (an unset or credential-shaped ``{{ env.* }}``). Whether the file
    exists is :func:`require_present`'s, asked after the caller has confined the path.
    """
    chosen = choose_expose(workspace, head, column, env=env, logger=logger)
    product_id, expose_id = chosen.product_id, chosen.expose_id
    where = f"reference {head}.{column}"
    try:
        uri, fmt, platform, _region = _io._read_location(
            chosen.expose,
            chosen.upstream_path,
            where,
            contract_dir=workspace.contract_dir,
            local_provider=_io._landed_by_local_provider(chosen.upstream, chosen.expose),
        )
    except _io.ConsumesResolutionError as exc:
        raise LookupError(_clause(exc, where)) from exc
    except OSError as exc:
        # ``Path.is_dir`` re-raises "permission denied" and "name too long" before Python 3.14.
        raise LookupError(
            f"the location of {product_id} cannot be read ({os.strerror(exc.errno or 0)})"
        ) from exc
    if platform != "local" or _io.is_remote_uri(uri):
        raise LookupError(
            f"expose {expose_id} of {product_id} is bound to {platform or 'no platform'} ({uri}), "
            "and a local check reads files on this machine only"
        )
    if fmt not in _READERS or Path(uri).suffix.lower() in _DATABASE_SUFFIXES:
        raise LookupError(
            f"expose {expose_id} of {product_id} is {uri}, which is not a parquet, CSV or JSON "
            "file a reference check can read"
        )
    return ReferenceFile(product_id, expose_id, column, os.path.abspath(uri), fmt)


def require_present(ref: ReferenceFile) -> None:
    """``LookupError`` naming ``ref.path`` when the upstream has not written it (yet).

    A step of its own so the caller confines the path first: a contract names the path, and what
    the file system says about one outside the allowed roots (there, not there, not readable) is
    not for a check to report.
    """
    _require_present(ref.path, ref.product_id, ref.expose_id)


def _id_of(expose: Mapping[str, Any]) -> str:
    return str(expose.get("exposeId") or expose.get("id") or "?")


def _exposes_of(upstream: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    """The upstream's exposes, read as written (a non-list has none: it is not validated)."""
    raw = upstream.get("exposes")
    return [e for e in raw if isinstance(e, Mapping)] if isinstance(raw, list) else []


def _expose_ids(upstream: Mapping[str, Any]) -> set:
    return {_id_of(e) for e in _exposes_of(upstream)}


def _column_names(expose: Mapping[str, Any]) -> List[str]:
    from fluid_build.providers.quality_engine import expose_columns

    return [str(c.get("name") or "") for c in expose_columns(expose) if c.get("name")]


def _has_column(expose: Mapping[str, Any], column: str) -> bool:
    return any(name.lower() == column.lower() for name in _column_names(expose))


def unreadable_reason(expose: Mapping[str, Any]) -> Optional[str]:
    """Why a local check can never open ``expose``, read from its binding alone, or ``None``.

    No file system call and no environment variable: a table whose path names an unset
    variable is still a candidate (and says so itself, when it is chosen), so a hostile contract
    gets no earlier probe of the file system than before.
    """
    raw = expose.get("binding")
    binding: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
    platform = str(binding.get("platform") or "").strip().lower()
    if platform not in _io._LOCAL_PLATFORMS:
        return f"bound to {platform}, and a local check reads files on this machine only"
    location = binding.get("location")
    path = location.get("path") if isinstance(location, Mapping) else None
    if isinstance(path, str) and "{{" not in path:
        if _io.is_remote_uri(path):
            return f"bound to {path}, and a local check reads files on this machine only"
        if Path(path).suffix.lower() in _DATABASE_SUFFIXES:
            return f"{path} is a DuckDB database, not a parquet, CSV or JSON file"
    # A format is not judged here: the local provider lands an Iceberg or other expose as a
    # parquet file, which only the contract's builds can say. An expose it cannot read is
    # refused by its own message once chosen.
    return None


def _the_expose_with(
    exposes: List[Mapping[str, Any]], product_id: str, column: str
) -> Mapping[str, Any]:
    """The one expose of ``product_id`` that has ``column`` (any case) and that a local check can
    open, or ``LookupError``. One expose with the column is it, as before: its own refusal
    says why it cannot be read. Of several, those a local check cannot open are not candidates."""
    names = [_id_of(e) for e in exposes]
    having = [e for e in exposes if _has_column(e, column)]
    if len(having) == 1:
        return having[0]
    if not having:
        raise LookupError(
            f"{product_id} has no expose with a column {column} "
            f"(it exposes {', '.join(names) or 'nothing'})"
        )
    readable = [e for e in having if unreadable_reason(e) is None]
    both = ", ".join(_id_of(e) for e in having)
    if len(readable) == 1:
        return readable[0]
    if not readable:
        why = "; ".join(f"{_id_of(e)}: {unreadable_reason(e)}" for e in having)
        raise LookupError(
            f"{product_id} has {len(having)} exposes with a column {column} ({both}), and a "
            f"local check can open none of them ({why})"
        )
    ones = ", ".join(_id_of(e) for e in readable)
    first = _id_of(readable[0])
    cannot = (
        ""
        if len(readable) == len(having)
        else f" (the other {len(having) - len(readable)} cannot be opened by a local check)"
    )
    raise LookupError(
        f"{product_id} has {len(readable)} exposes with a column {column} ({ones}){cannot}, "
        f"and which one to read would be a guess; name one, as in {product_id}.{first}.{column}"
    )


def _require_present(path: str, product_id: str, expose_id: str) -> None:
    """``LookupError`` naming ``path`` when the upstream has not written it (yet)."""
    try:
        # The literal name first: ``Proj [old]/b.parquet`` is a file in a folder of that name,
        # not a pattern, and only a name that is not there can be a pattern.
        os.stat(path)
        return
    except OSError as exc:
        # Decided by errno, not ``Path.exists()``, which on Python 3.14 reads an unreadable
        # directory as "not there".
        if exc.errno not in _ABSENT:
            raise LookupError(f"{path} cannot be read ({os.strerror(exc.errno or 0)})") from exc
    except ValueError as exc:
        # A NUL after a wildcard passes the sandbox's grant (it cuts the path before the
        # wildcard), and no file system call takes it.
        raise LookupError(f"{path!r} cannot be read ({exc})") from exc
    if any(ch in path for ch in "*?["):
        from fluid_build.providers._duckdb_names import directory_as_named

        if not glob.glob(directory_as_named(path)):
            raise LookupError(
                f"{path} matches no file, so {product_id} has not been built here "
                f"(expose {expose_id})"
            )
        return
    raise LookupError(
        f"{path} does not exist, so {product_id} has not been built here (expose {expose_id})"
    )


def _dotted_hint(head: str) -> str:
    """A reference whose head holds dots may name an expose of a product that is not in the
    workspace; say so beside the refusal."""
    if "." not in head:
        return ""
    return (
        ". If the product id is a prefix of this, followed by an expose id, no contract of the "
        "workspace declares that product either"
    )


def _clause(exc: _io.ConsumesResolutionError, where: str) -> str:
    """``exc`` as a clause for the engine's "but <why>, so nothing was checked" sentence."""
    what = exc.what[len(where) + 2 :] if exc.what.startswith(f"{where}: ") else exc.what
    return f"{spell(what)}. {spell(exc.why)}".rstrip(" .")


__all__: List[str] = [
    "ChosenExpose",
    "ReferenceFile",
    "choose_expose",
    "unreadable_reason",
    "open_workspace",
    "require_present",
    "resolve_reference_file",
]
