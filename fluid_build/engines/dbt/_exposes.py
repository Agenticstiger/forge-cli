# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Which exposes of a contract a generated dbt project has a model of.

A build's generation writes the models of that build. Another dbt build may use the same folder,
and an author may add models: those are on disk then, and stay in the project.
"""

from __future__ import annotations

import posixpath
from pathlib import Path, PurePosixPath
from typing import Any, Container, Dict, FrozenSet, List, Mapping, Optional, Tuple

from fluid_build.util.contract import (
    build_models_expose,
    get_build_engine,
    get_expose_id,
    get_exposes,
)
from fluid_build.util.dbt_engine import is_dbt_engine

from .._stages import stage_model_names


def not_of(contract: Mapping[str, Any], build: Mapping[str, Any]) -> FrozenSet[str]:
    """The ids of the exposes that ``build`` does not write."""
    ids = (get_expose_id(expose) for expose in get_exposes(contract) if isinstance(expose, Mapping))
    return frozenset(
        expose_id
        for expose_id in ids
        if isinstance(expose_id, str) and not build_models_expose(contract, build, expose_id)
    )


def _dbt_writers(
    contract: Mapping[str, Any], build: Mapping[str, Any], own_folder: bool
) -> Dict[str, str]:
    """The id of another dbt build for each expose that one writes and ``build`` does not; none
    in a folder that ``build`` has to itself."""
    if own_folder:
        return {}
    # A build without an engine is generated as a dbt one.
    others = [
        other
        for other in contract.get("builds") or []
        if isinstance(other, Mapping) and is_dbt_engine(get_build_engine(other) or "dbt")
    ]
    return {
        expose_id: str(other.get("id") or "without an id")
        for expose_id in not_of(contract, build)
        for other in others
        if build_models_expose(contract, other, expose_id)
    }


def dbt_builds_beside(
    contract: Mapping[str, Any], build: Mapping[str, Any]
) -> List[Mapping[str, Any]]:
    """The other dbt builds with the same ``repository`` as ``build``, or with none, as it."""

    def folder(each: Mapping[str, Any]) -> Optional[str]:
        repository = each.get("repository")
        return posixpath.normpath(repository) if isinstance(repository, str) else None

    build_id = build.get("id")
    return [
        other
        for other in contract.get("builds") or []
        if isinstance(other, Mapping)
        and other != build
        and (build_id is None or other.get("id") != build_id)
        and is_dbt_engine(get_build_engine(other) or "dbt")
        and folder(other) == folder(build)
    ]


def written_beside(
    contract: Mapping[str, Any], build: Mapping[str, Any], own_folder: bool
) -> FrozenSet[str]:
    """The exposes whose model in the project's folder is that of the dbt build which writes them.
    It is not when a build of this project has a model of that name and writes another expose.
    For Databricks only: a governed table of BigQuery must not lose its name to a doubt."""
    beside = dbt_builds_beside(contract, build)
    theirs = set()
    for expose_id in _dbt_writers(contract, build, own_folder):
        named = [b for b in beside if expose_id in _stage_writers({"builds": [b]}, build)]
        if not named or any(build_models_expose(contract, b, expose_id) for b in beside):
            theirs.add(expose_id)
    return frozenset(theirs)


def _stage_writers(contract: Mapping[str, Any], build: Mapping[str, Any]) -> Dict[str, str]:
    """The id of another dbt build for each model that is named after one of its stages, or after
    itself where its SQL stands in the contract."""
    writers = {}
    for other in contract.get("builds") or []:
        if (
            not isinstance(other, Mapping)
            or other is build
            or other.get("id") == build.get("id")
            or not is_dbt_engine(get_build_engine(other) or "dbt")
        ):
            continue
        properties = other.get("properties") or {}
        stages = [stage for stage in properties.get("stages") or [] if isinstance(stage, dict)]
        models = stage_model_names(stages)
        for name in [
            str(other.get("id")),
            *(models.get(s.get("name"), s.get("name")) for s in stages),
        ]:
            writers[str(name)] = str(other.get("id") or "without an id")
    return writers


def models_beside(
    contract: Mapping[str, Any],
    build: Mapping[str, Any],
    project: Optional[Path],
    *,
    own_folder: bool = False,
) -> FrozenSet[str]:
    """The exposes ``build`` does not write whose model is in the folder ``project`` all the
    same: another dbt build writes them, or the author wrote the file. ``own_folder`` says that
    no other build is generated there (``fluid generate transformation --all-builds``)."""
    if project is None or not (project / "models").is_dir():
        return frozenset()
    from .models import _HEADER

    absent, writers = not_of(contract, build), _dbt_writers(contract, build, own_folder)
    return frozenset(
        path.stem
        for path in (project / "models").rglob("*.sql")
        if path.stem in absent and (path.stem in writers or not _starts_with(path, _HEADER))
    )


def models_named_like_exposes(
    contract: Mapping[str, Any],
    build: Mapping[str, Any],
    project: Optional[Path],
    *,
    own_folder: bool = False,
) -> FrozenSet[str]:
    """The exposes ``build`` does not write that a model of another dbt build in the folder
    ``project`` is named after, whoever writes them. Without its entry in ``schema.yml`` such a
    model would lose the version of the expose and build a table of the bare name."""
    if own_folder or project is None or not (project / "models").is_dir():
        return frozenset()
    named = not_of(contract, build) & _stage_writers(contract, build).keys()
    return frozenset(
        path.stem for path in (project / "models").rglob("*.sql") if path.stem in named
    )


def _starts_with(path: Path, header: str) -> bool:
    try:
        return path.read_text(encoding="utf-8").startswith(header)
    except (OSError, ValueError):  # not there, or not text
        return False


def left_over_files(
    contract: Mapping[str, Any],
    build: Mapping[str, Any],
    project: Path,
    files: Container[str],
    *,
    own_folder: bool = False,
) -> List[Tuple[str, Optional[str]]]:
    """The generated models in ``project`` that this run did not write, by their path below the
    project, each with the other dbt build of the contract that writes it, if one does.
    ``files`` are those this run wrote.

    Generation replaces files and deletes none, so dbt still reads these. A file without the
    generated header is the author's own and is not listed. ``semantic_models.yml`` refers to
    the models by name, so one that this run did not write again goes with them."""
    from .models import _HEADER as sql_header
    from .semantic_models import _HEADER as yaml_header

    def left(path: str, header: str) -> bool:
        return path not in files and _starts_with(project / path, header)

    writers = _dbt_writers(contract, build, own_folder)
    found = [
        (f"models/marts/{name}.sql", writers.get(name))
        for name in sorted(not_of(contract, build))
        # An id that is no file name was never written.
        if Path(name).name == name and left(f"models/marts/{name}.sql", sql_header)
    ]
    # A model of an expose the contract has no more, or of a layout forged under other names.
    named = {path for path, _ in found}
    writers.update({} if own_folder else _stage_writers(contract, build))
    on_disk = sorted(
        path.relative_to(project).as_posix() for path in (project / "models").rglob("*.sql")
    )
    found += [
        (path, writers.get(PurePosixPath(path).stem))
        for path in on_disk
        if path not in named and left(path, sql_header)
    ]
    semantic = "models/semantic_models.yml"
    if any(writer is None for _, writer in found) and left(semantic, yaml_header):
        found.append((semantic, None))
    return found
