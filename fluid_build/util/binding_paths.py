# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The one anchoring rule for a relative ``binding.location.path``.

A relative ``location.path`` in a contract is relative to the directory of
the SOURCE contract file, never to the process working directory. That is
the rule Compose applies to the paths in a compose file ("relative to the
location of the Compose file"), and it is the only rule under which the
stage that WRITES a local file and the stage that READS it back agree
regardless of where each was launched from.

Before this module there were three answers in the tree: the acquisition
runner anchored at the contract directory, the local provider (and so every
embedded-SQL build) wrote relative to the working directory, and ``fluid
verify`` read relative to the working directory. A pipeline that built from
``contracts/x/contract.fluid.yaml`` and verified from the repo root therefore
looked for ``out/x.parquet`` in a directory the build never wrote to.

Remote URIs (``s3://``, ``gs://``, ``azure://``, ``file://`` ...) and
absolute paths are returned unchanged. Stdlib only: imported by the local
provider, the build runners and ``fluid verify``.
"""

from __future__ import annotations

import copy
import re
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple, Union

from fluid_build.util.location_scheme import lower_scheme, url_scheme

PathLike = Union[str, Path]

#: ``{{ env.NAME }}`` in a contract string. The build runners resolve these
#: before they write (``build_runners/base.py`` imports this pattern), so a
#: path is resolved the same way here before it is anchored: the stage that
#: writes a local file and the stages that read it back (``fluid verify``,
#: ``fluid diff``, the local provider) must name the same file.
ENV_PLACEHOLDER_RE = re.compile(r"\{\{\s*env\.([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")


def resolve_env_placeholders_in_path(path: str, *, unset: str = "error") -> str:
    """``path`` with each ``{{ env.NAME }}`` replaced by the variable's value.

    A variable that is unset or empty is an error, as it is when the build
    runner resolves the contract before it writes, so reader and writer still
    agree and a path never loses its first half and names a different file.
    ``unset="defer"`` is the named escape (see
    :func:`fluid_build.util.env_templates.render_contract`).

    A credential-shaped variable is an error too: a path is printed, logged and
    becomes a file's name.
    """
    from fluid_build._errors import doc_url
    from fluid_build.observability.secret_redactor import is_credential_variable_name
    from fluid_build.util.env_templates import EnvTemplateError, placeholder_names

    named = [name for name in placeholder_names(path) if is_credential_variable_name(name)]
    if named:
        raise EnvTemplateError(
            what=f"A location's path names {', '.join(named)}, which looks like a credential",
            where="binding.location.path",
            why="A path is printed, logged and becomes a file's name.",
            fix=(
                "If the value is not a secret, rename the variable outside the "
                "password/secret/token/key family, or write the path in the contract."
            ),
            doc=doc_url(),
            extras={"variables": named},
        )
    return resolve_env_placeholders(path, unset=unset)


def resolve_env_placeholders(value: Any, *, unset: str = "error") -> Any:
    """``value`` with every ``{{ env.NAME }}`` in its strings rendered, through lists and dicts.

    How ``fluid apply`` renders a contract before a runner reads it, by the one
    resolver (:func:`fluid_build.util.env_templates.render_contract`): a variable
    that is unset or empty raises :class:`~fluid_build.util.env_templates.EnvTemplateError`
    naming every one, and any value other than a string, a list or a dict is
    returned as it is. A credential-shaped name renders like any other (a
    connection's ``password: "{{ env.PGPASSWORD }}"`` reaches the engine that
    connects), and nothing is stripped.
    """
    from fluid_build.util.env_templates import SENSITIVE_RENDER, render_contract

    return render_contract(value, unset=unset, sensitive=SENSITIVE_RENDER, strip=False)


def is_remote_uri(path: str) -> bool:
    """True when ``path`` carries a URI scheme (``s3://``, ``gs://`` ...)."""
    return "://" in str(path)


def resolve_binding_path(path: Any, anchor_dir: Optional[PathLike]) -> Any:
    """Anchor a relative ``location.path`` at ``anchor_dir``.

    ``{{ env.NAME }}`` placeholders are resolved first, as the build runner
    resolves them before it writes. Then the path is returned as it is when it
    is empty or not a string, when it is a remote URI or already absolute, or
    when no anchor is known (``None`` keeps the historical working-directory
    semantics for callers that have no source contract to anchor to).
    Otherwise returns ``str(anchor_dir / path)``.
    """
    if not path or not isinstance(path, str):
        return path
    path = resolve_env_placeholders_in_path(path)
    if is_remote_uri(path):
        # One spelling of the scheme for every reader (``S3://`` is ``s3://``).
        path = lower_scheme(path)
    if anchor_dir is None or is_remote_uri(path) or Path(path).is_absolute():
        return path
    return str(Path(anchor_dir) / path)


def anchor_binding_paths(
    contract: Mapping[str, Any], anchor_dir: Optional[PathLike]
) -> Dict[str, Any]:
    """Return a copy of ``contract`` whose relative expose paths are anchored.

    Rewrites ``exposes[].binding.location.path`` (and the legacy
    ``exposes[].location.path``) through :func:`resolve_binding_path`. The
    input is never mutated; with ``anchor_dir=None`` the copy is identical to
    the input.
    """
    anchored: Dict[str, Any] = copy.deepcopy(dict(contract))
    if anchor_dir is None:
        return anchored
    for expose in anchored.get("exposes") or []:
        if not isinstance(expose, dict):
            continue
        binding = expose.get("binding")
        locations = []
        if isinstance(binding, dict) and isinstance(binding.get("location"), dict):
            locations.append(binding["location"])
        if isinstance(expose.get("location"), dict):
            locations.append(expose["location"])
        for loc in locations:
            if "path" in loc:
                loc["path"] = resolve_binding_path(loc["path"], anchor_dir)
    return anchored


_PARQUET_ALIASES = frozenset({"parquet", "pq"})
_PARQUET_SUFFIXES = frozenset({".parquet", ".pq"})


def local_provider_landing(path: str, declared_format: Any) -> Tuple[str, str]:
    """``(path, format)`` of the file the local provider writes for a local binding.

    The one statement of the local provider's rule, used by the writer
    (``LocalProvider._derive_actions_from_contract``, which every embedded-SQL
    build on DuckDB lands through) and by the reader that reads that file back
    as an upstream (``build_runners._embedded_sql_io``). They used to carry
    their own copies and disagreed: ``format: parquet`` at ``out/orders`` was
    written to ``out/orders.parquet`` and read at ``out/orders``, and
    ``format: json`` was written as CSV and read as JSON.

    * ``parquet`` (or ``pq``) is written as parquet, and a path without a
      ``.parquet`` / ``.pq`` suffix gets ``.parquet`` in place of its suffix.
    * An Iceberg format is written the same way: that file is what the writer
      publishes into the table, and what a downstream build reads.
    * Anything else, an unset format included, is written as CSV at the path
      as declared, whatever its suffix.

    ``path`` is already anchored (``resolve_binding_path``); this decides only
    the file name and the format. A URL is returned as declared, the object a
    reader looks for: ``Path`` folds ``s3://`` to ``s3:/``, which every check
    after it took for a local folder.
    """
    fmt = str(declared_format or "").strip().lower()
    if fmt not in _PARQUET_ALIASES:
        # Function-local: this module is stdlib-only at import.
        from fluid_build.providers._iceberg_catalog import is_iceberg_format

        if not is_iceberg_format(declared_format):
            return path, "csv"
    if Path(path).suffix.lower() in _PARQUET_SUFFIXES:
        return path, "parquet"
    if url_scheme(path.strip()) is not None:  # `` s3://`` too, so the writer can refuse it
        return path, "parquet"
    return str(Path(path).with_suffix(".parquet")), "parquet"


def asks_local_provider_for_iceberg(binding: Any) -> bool:
    """Whether ``binding`` is a local binding (platform unset or ``local``) of an Iceberg format.

    The local engine writes files (:func:`local_provider_landing`). An Iceberg table
    lives in a catalog, so such a binding needs the writer that publishes the landed
    file into it (``providers.local.iceberg_publish``); one that writer cannot
    publish is refused (``iceberg_publish.local_refusal``), because the file alone
    is not the table the contract names. The format is read as
    every Iceberg consumer reads it (``_iceberg_catalog.is_iceberg_format``: any
    case, ``iceberg`` or ``iceberg-table``).

    A local binding written by another engine (a Spark build with
    ``parameters.spark.runtime: local`` writes its table through a REST catalog
    on platform local) is no request to this provider: the callers decide which
    exposes the provider writes, and ask this only of those.
    """
    if not isinstance(binding, Mapping):
        return False
    if str(binding.get("platform") or "").strip().lower() not in {"", "local"}:
        return False
    # Function-local: this module is stdlib-only at import, and the verify and
    # build-runner paths that import it never need the catalog table.
    from fluid_build.providers._iceberg_catalog import is_iceberg_format

    return is_iceberg_format(binding.get("format"))


def local_iceberg_why_and_fix(binding: Mapping[str, Any]) -> Tuple[str, str]:
    """``(why, fix)`` for a binding :func:`asks_local_provider_for_iceberg` is true of
    and the writer cannot publish.

    The start of the one text every refusing place says
    (``iceberg_publish.local_refusal`` adds what the publish lacks). They name
    the binding, the table the writer would write, and the two ways out.
    """
    from fluid_build.providers._iceberg_catalog import iceberg_namespace

    loc = binding.get("location") if isinstance(binding.get("location"), Mapping) else {}
    detail = [
        f"platform {str(binding.get('platform') or '').strip() or 'unset'}",
        f"format {str(binding.get('format') or '').strip()}",
    ]
    catalog = str(loc.get("catalog") or "").strip()
    if catalog:
        detail.append(f"catalog {catalog}")
    # The table as the writer names it: the shared resolver's namespace
    # (location.database), never location.schema.
    table = str(loc.get("table") or binding.get("table") or "").strip()
    if table:
        namespace = iceberg_namespace({**binding, "location": loc})
        detail.append(f"table {f'{namespace}.{table}' if namespace else table}")
    why = (
        f"The binding ({', '.join(detail)}) asks for an Iceberg table, which lives in a "
        "catalog. The local Iceberg publish writes it there only from a complete binding, "
        "and this one is not."
    )
    fix = (
        "Set binding.format: parquet to write a file, or land the table with a Spark build "
        "whose properties.parameters.spark.runtime is local, which writes it through the catalog."
    )
    return why, fix


__all__ = [
    "ENV_PLACEHOLDER_RE",
    "anchor_binding_paths",
    "asks_local_provider_for_iceberg",
    "is_remote_uri",
    "local_iceberg_why_and_fix",
    "local_provider_landing",
    "resolve_binding_path",
    "resolve_env_placeholders_in_path",
]
