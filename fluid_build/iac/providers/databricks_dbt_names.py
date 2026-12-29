# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Refuse a dbt build that would write the rows of a Databricks table somewhere else.

dbt builds every model in the one catalog and schema of its profile (or of its Databricks job),
under the model's alias or name. The module puts the grants, the row filter and the column masks
on ``binding.location``. What the contract alone tells is refused here, and for a job what the
``schema.yml`` tells that forge wrote. Which tables a build on this machine fills is dbt's to say:
``fluid apply`` asks it before the run (``engines/dbt/_old_project.py``)."""

from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import Any, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

import yaml

from ...util.binding_paths import ENV_PLACEHOLDER_RE
from ...util.contract import build_models_expose, get_build_engine
from ...util.dbt_engine import (
    GENERATED_PROJECT_HEADER,
    GENERATED_SCHEMA_YML,
    adapter_for_build,
    is_dbt_engine,
)
from ..base import UnsupportedBindingError
from ..source import current_contract_source

#: What to do about a name that no dbt model can take.
NOT_PLAIN = (
    "Write binding.location.table plainly in the contract: letters, digits and _, no digit first."
)


def schemas_refusal(
    where: str, locations: Iterable[Tuple[Any, Any]], *, validating: bool, job: bool
) -> Optional[UnsupportedBindingError]:
    """The refusal of a build that writes to more than one of ``locations``, each a catalog and a
    schema. ``validating``: a templated one is not compared, which the apply path renders first."""
    schemas = sorted({f"{catalog}.{schema}".lower() for catalog, schema in locations})
    if len(schemas) < 2 or (
        validating and any(ENV_PLACEHOLDER_RE.search(schema) for schema in schemas)
    ):
        return None
    return UnsupportedBindingError(
        "databricks-job-multi-schema",
        f"{where} writes Databricks exposes in {', '.join(schemas)}; dbt runs in one catalog and "
        "schema, so the others would be built there.",
        (
            "List in builds[].outputs what each build writes. If this one writes to all of them, "
            "split it in two, one per schema"
            + (
                "."
                if job
                else ", each with a repository of its own and its catalog and schema in "
                "execution.runtime.resources."
            ),
        ),
    )


def _protected_elsewhere(
    kind: str, where: str, table: Any, why: str, fix: str
) -> UnsupportedBindingError:
    return UnsupportedBindingError(
        f"databricks-{kind}",
        f"{where} writes {table.full_name}, a table with a row filter or a column mask, but {why}. "
        "dbt would write its rows to a table without them.",
        (fix,),
    )


def templated_name_refusals(
    contract: Mapping[str, Any], tables: Sequence[Any]
) -> List[UnsupportedBindingError]:
    """For ``fluid validate``: each protected table whose name forge can give no dbt model,
    because it holds a ``{{ env.NAME }}``. ``fluid generate transformation`` refuses it too. A
    project that forge did not generate names its tables itself."""
    refusals = []
    for index, build in enumerate(contract.get("builds") or []):
        if (
            not isinstance(build, Mapping)
            or not is_dbt_engine(get_build_engine(build))
            or adapter_for_build(build, contract) != "databricks"
        ):
            continue
        for table in tables:
            if (
                table.enforcement is not None
                and ENV_PLACEHOLDER_RE.search(str(table.name))
                and build_models_expose(contract, build, table.exposure.get("exposeId"))
                and not _has_its_own_project(build)
            ):
                where = f"builds[{index}] ({build.get('id')})"
                why = "forge can give no dbt model that name: the name is not a plain one"
                refusals.append(_protected_elsewhere("dbt-name", where, table, why, NOT_PLAIN))
    return refusals


def _has_its_own_project(build: Mapping[str, Any]) -> bool:
    from ...build_runners.dbt.runner import resolve_dbt_project_path

    repository = str(build.get("repository") or "").strip()
    if "://" in repository or repository.startswith("git@"):
        return True
    source = current_contract_source()
    project = resolve_dbt_project_path(Path(source), dict(build)) if source else None
    if project is None:
        return False
    try:
        text = (project / "dbt_project.yml").read_text(encoding="utf-8")
    except (OSError, ValueError):  # dbt cannot read it either
        return False
    return not text.startswith(GENERATED_PROJECT_HEADER)


def job_name_refusals(
    where: str, tables: Sequence[Any], files: Sequence[Tuple[str, bytes]]
) -> List[UnsupportedBindingError]:
    """Each protected table that the project ``files`` of a Databricks job would build under
    another name, by the ``schema.yml`` that forge generated: an alias it does not have yet, or one
    that is left over. Nobody can ask dbt here, so a project is judged only where nothing else
    names a table: it has forge's header, forge's schema.yml has the entry of the model, no other
    file holds the word alias, no model file is named after the table, and there is no snapshot."""
    held = dict(files)
    if (
        not held.get("dbt_project.yml", b"").startswith(GENERATED_PROJECT_HEADER.encode("utf-8"))
        or any(name.startswith("snapshots/") for name in held)
        or any(b"alias" in data for name, data in files if name != GENERATED_SCHEMA_YML)
    ):
        return []
    models = [
        (PurePosixPath(name).stem.lower(), name)
        for name in held
        if name.startswith("models/") and name.endswith((".sql", ".py"))
    ]
    refusals = []
    for table in tables:
        expose_id, name = str(table.expose_id).lower(), str(table.name)
        if table.enforcement is None or ENV_PLACEHOLDER_RE.search(name):
            continue
        stems, built = _model_in_schema(held.get(GENERATED_SCHEMA_YML, b""), expose_id)
        own = [path for stem, path in models if stem in stems]
        if (
            not own
            or not built
            or name in built
            or any(stem == name and stem not in stems for stem, _ in models)
        ):
            continue
        refusals.append(
            _protected_elsewhere(
                "job-name",
                where,
                table,
                f"{GENERATED_SCHEMA_YML} gives {' and '.join(own)} the name "
                f"{' and '.join(sorted(built))}, not the alias {name}",
                "Keep the SQL of its models, generate the project again with fluid generate "
                "transformation --overwrite, and put the SQL back. Or give the model the "
                f"alias {name} in a config() of its own.",
            )
        )
    return refusals


def _model_in_schema(text: bytes, expose_id: str) -> Tuple[Set[str], Set[str]]:
    """What forge's schema.yml says of the model ``expose_id``, in lower case: the names of its
    file (dbt reads version 2 of ``loans`` from ``loans_v2`` too), and the tables dbt builds of
    it. None when the file does not tell: without an entry the author has it in another file,
    since forge writes one and dbt takes one for a model."""
    try:
        document = yaml.safe_load(text)
    except (ValueError, RecursionError, yaml.YAMLError):
        return {expose_id}, set()
    models = document.get("models") if isinstance(document, Mapping) else None

    def of(node: Any, key: str) -> Any:
        return node.get(key) if isinstance(node, Mapping) else None

    for model in models if isinstance(models, list) else ():
        if str(of(model, "name")).lower() != expose_id:
            continue
        versions = of(model, "versions")
        stems, built = {expose_id}, set()
        for version in versions if isinstance(versions, list) and versions else [None]:
            name = expose_id if version is None else f"{expose_id}_v{of(version, 'v')}".lower()
            stems.add(name)
            alias = of(of(version, "config"), "alias") or of(of(model, "config"), "alias")
            built.add(str(alias or name.replace(".", "_")).lower())
        return stems, set() if any("{{" in name for name in built) else built
    return {expose_id}, set()
