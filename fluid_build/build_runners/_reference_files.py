# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The file a reference rule reads: another product's expose, found as ``consumes[]`` finds it.

A column's ``labels.references: <product id>.<column>`` makes a ``valid_values`` rule check that
every non-null value exists in that product's column, the foreign-key convention (dbt's
``relationships`` test and Soda's reference check ignore NULL the same way). The local runner
passed no resolver for it, so the rule always read "not executed".

The lookup is the embedded-SQL build's own (``_embedded_sql_io``): the one contract of the
workspace (``fluid.workspace.yaml`` and ``FLUID_UPSTREAM_CONTRACTS``) that declares the product
id, loaded with the run's overlay, and the expose's location read as ``consumes[]`` reads it: the
same ``{{ env.* }}`` refusals (an unset variable, a credential-shaped name) and the local
provider's file name and format rule. What differs is how the expose is chosen. ``consumes[]``
names it; a reference names only a column, so the product's one expose that has the column is
read, and none or several is refused, naming the candidates.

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
from typing import Any, List, Mapping, Optional

from fluid_build.providers._sql_safety import quote_ansi_string_literal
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


def resolve_reference_file(
    workspace: _io._Workspace,
    product_id: str,
    column: str,
    *,
    env: Optional[str] = None,
    logger: Optional[logging.Logger] = None,
) -> ReferenceFile:
    """The file of the one expose of ``product_id`` that has ``column``.

    Raises ``LookupError`` (the message says why) when no contract of the workspace declares the
    product, two do, the product has no expose with the column or several, the expose is not a
    local parquet, CSV or JSON file, or its location cannot be resolved (an unset or
    credential-shaped ``{{ env.* }}``). Whether the file exists is :func:`require_present`'s,
    asked after the caller has confined the path.
    """
    where = f"reference {product_id}.{column}"
    try:
        upstream_path = _io._upstream_contract(workspace, product_id, None, where=where)
        upstream = _io._load_upstream(
            upstream_path, _io._validated_env(env), logger or LOG, where, by_hand=False
        )
        expose = _the_expose_with(upstream, product_id, column)
        expose_id = str(expose.get("exposeId") or expose.get("id") or "?")
        uri, fmt, platform, _region = _io._read_location(
            expose,
            upstream_path,
            where,
            contract_dir=workspace.contract_dir,
            local_provider=_io._landed_by_local_provider(upstream, expose),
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


def _the_expose_with(
    upstream: Mapping[str, Any], product_id: str, column: str
) -> Mapping[str, Any]:
    """The one expose of ``upstream`` with a column named ``column`` (any case), or ``LookupError``."""
    from fluid_build.providers.quality_engine import expose_columns

    raw = upstream.get("exposes")
    # The upstream is read as written, not schema-validated: a non-list has no exposes.
    exposes = [e for e in raw if isinstance(e, Mapping)] if isinstance(raw, list) else []
    names = [str(e.get("exposeId") or e.get("id") or "?") for e in exposes]
    having = [
        e
        for e in exposes
        if any(str(c.get("name") or "").lower() == column.lower() for c in expose_columns(e))
    ]
    if len(having) == 1:
        return having[0]
    if not having:
        raise LookupError(
            f"{product_id} has no expose with a column {column} "
            f"(it exposes {', '.join(names) or 'nothing'})"
        )
    both = ", ".join(str(e.get("exposeId") or e.get("id") or "?") for e in having)
    raise LookupError(
        f"{product_id} has {len(having)} exposes with a column {column} ({both}), and which one "
        "to read would be a guess"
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
        if not glob.glob(path):
            raise LookupError(
                f"{path} matches no file, so {product_id} has not been built here "
                f"(expose {expose_id})"
            )
        return
    raise LookupError(
        f"{path} does not exist, so {product_id} has not been built here (expose {expose_id})"
    )


def _clause(exc: _io.ConsumesResolutionError, where: str) -> str:
    """``exc`` as a clause for the engine's "but <why>, so nothing was checked" sentence."""
    what = exc.what[len(where) + 2 :] if exc.what.startswith(f"{where}: ") else exc.what
    return f"{what}. {exc.why}".rstrip(" .")


__all__: List[str] = [
    "ReferenceFile",
    "open_workspace",
    "require_present",
    "resolve_reference_file",
]
