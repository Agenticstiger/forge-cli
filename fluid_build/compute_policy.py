# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The compute policy: ``fluid.compute.yaml``, a platform-owned file that maps compute classes
to warehouses.

A contract names a class (``builds[].execution.runtime.resources.computeClass``) instead of a
warehouse, and the file at the workspace root says which warehouse that class is in each
environment, how long a statement of the class may run and what a warehouse of the class may be::

    fluidComputePolicy: 1
    environments: [dev, prod]
    defaultEnvironment: dev
    snowflake:
      defaultClass: transform-small
      classes:
        transform-small:
          statementTimeoutSeconds: 3600
          limits: {type: STANDARD, maxSize: SMALL}
          warehouses: {dev: DEV_TRANSFORM_XS, prod: PRD_TRANSFORM_S}

This module reads the file, checks it and answers what a class is in an environment. It starts
no session and changes no run: which warehouse a build of a run uses is decided in
``compute_run``.

The file is input from disk, so it is read as such: it is found only at the root of the
workspace (:func:`policy_root`), a link that leads out of that root is refused, the file is
opened once and only a regular file with one name of at most :data:`MAX_POLICY_BYTES` is read
from that handle, it is parsed with the bounded loader (no aliases beyond a small budget, no key written
twice) and validated against ``schemas/compute-policy-1.json`` before anything reads a value. The
text of a refusal names the file and the field, and holds no more of the file than a name.

Standard library and ``yaml`` only at import, so any layer may import it; the schema check
loads ``schema_manager`` when a policy is read.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass, field
from functools import lru_cache
from importlib import resources as importlib_resources
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Tuple

from fluid_build._errors import spell
from fluid_build.util.ref_confinement import is_within
from fluid_build.util.safe_yaml import DuplicateKeyError, load_yaml_safe
from fluid_build.util.workspace_root import find_workspace_root

__all__ = [
    "MAX_POLICY_BYTES",
    "POLICY_FILENAME",
    "SCHEMA_RESOURCE",
    "ComputeClass",
    "ComputePolicy",
    "ComputePolicyError",
    "ContractWarehouse",
    "Decision",
    "build_decisions",
    "contract_warehouse",
    "contract_findings",
    "declared_classes",
    "unapplied_class_notes",
    "validation_findings",
    "locate",
    "load_policy",
    "parse_policy",
    "policy_root",
    "policy_schema",
    "read_policy",
    "resolve",
    "runs_on_snowflake",
    "snowflake_bindings",
]

#: The policy file's name, at the workspace root.
POLICY_FILENAME = "fluid.compute.yaml"
#: The JSON Schema the file is validated against, under ``fluid_build/schemas``.
SCHEMA_RESOURCE = "compute-policy-1.json"
#: The largest policy file read. A policy that maps classes is a few kilobytes.
MAX_POLICY_BYTES = 256 * 1024
#: The longest part of a schema problem a message quotes.
_QUOTE_LIMIT = 160
#: The names the file may hold, checked again after the schema (a ``$`` ends a pattern before a
#: trailing line break in some regex engines, so the schema alone lets ``"W\n"`` through).
_ENVIRONMENT_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,31}")
_CLASS_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,62}")
_WAREHOUSE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_$]{0,254}")


class ComputePolicyError(ValueError):
    """The policy file cannot be used. ``kind`` is a stable tag, ``remediation`` the fix."""

    def __init__(self, kind: str, message: str, remediation: str = "") -> None:
        super().__init__(message)
        self.kind = kind
        self.remediation = remediation


@dataclass(frozen=True)
class ComputeClass:
    """One Snowflake class: what it is called, how long a statement may run, what a warehouse
    of it may be, and the warehouse of each environment."""

    name: str
    description: str
    statement_timeout_seconds: Optional[int]
    statement_queued_timeout_seconds: Optional[int]
    limits: Mapping[str, Any]
    warehouses: Mapping[str, str]


@dataclass(frozen=True)
class ComputePolicy:
    """A parsed, validated policy. ``path`` is the file it was read from, when it was read from one."""

    source: str
    digest: str
    environments: Tuple[str, ...]
    default_environment: Optional[str]
    snowflake_default_class: Optional[str]
    snowflake_classes: Mapping[str, ComputeClass]
    path: Optional[Path] = field(default=None, compare=False)

    def class_names(self) -> List[str]:
        return list(self.snowflake_classes)


@dataclass(frozen=True)
class Decision:
    """What the policy says for one build: its class, where the class came from, and the
    warehouse and statement timeout it is in the environment."""

    build: str
    where: str
    class_name: Optional[str]
    source: str  # "contract" | "contract warehouse" | "policy default" | "none"
    environment: Optional[str]
    warehouse: Optional[str]
    statement_timeout_seconds: Optional[int]
    #: ``compute_run.runner_kind`` of the build: ``None`` when its runner applies no class.
    runner: Optional[str] = field(default=None, compare=False)


@dataclass(frozen=True)
class ContractWarehouse:
    """The warehouse a contract names for a build: the value as written, the field, and
    whether that field is deprecated."""

    value: Any
    where: str
    deprecated: bool


# ---------------------------------------------------------------------------- the file


@lru_cache(maxsize=1)
def policy_schema() -> Dict[str, Any]:
    """The JSON Schema of the policy file, as committed under ``fluid_build/schemas``."""
    text = (
        importlib_resources.files("fluid_build.schemas")
        .joinpath(SCHEMA_RESOURCE)
        .read_text(encoding="utf-8")
    )
    return json.loads(text)


# Why a workspace's policy is not read, in the words of the refusal. The first four keys are
# the answers of ``broad_root_reason``.
_NOT_TRUSTED = {
    "filesystem_root": "that folder is the filesystem root, and a policy there is never read",
    "home": "that folder is a home folder, and a policy there is never read",
    "user_home": "that folder is a home folder, and a policy there is never read",
    "home_ancestor": "that folder holds a home folder, and a policy there is never read",
    "temp_root": "that folder is a temp folder, and a policy there is never read",
    "switched_off": (
        "the contract is not inside a git repository, and FLUID_IGNORE_WORKSPACE_REF_ROOT is set"
    ),
    "ref_root_refused": (
        "the contract is not inside a git repository, and the ref_root in its "
        "fluid.workspace.yaml is not accepted"
    ),
    "no_ref_root": (
        "the contract is not inside a git repository, and its fluid.workspace.yaml names no "
        "ref_root"
    ),
    "outside_repository": "that folder is not inside the repository the contract is in",
}


def _unnamed_root_reason(directory: Path) -> Optional[str]:
    """``None`` when the workspace above ``directory`` declares a ``ref_root`` the loader
    accepts for it, else why not. The loader's own vetting: at or below the workspace file,
    holding the contract, and not the filesystem root, a home or a temp root."""
    from fluid_build import loader

    if os.environ.get(loader.IGNORE_WORKSPACE_REF_ROOT_ENV, "").strip():
        return "switched_off"
    found = loader._workspace_ref_root(directory)
    if found.refused:
        return "ref_root_refused"
    # With no ``ref_root`` the loader answers the plain directory.
    return "no_ref_root" if found.root == loader._RefRoot(directory) else None


def _workspace_of(contract_path: Any) -> Tuple[Path, Optional[Path], Optional[str]]:
    """``(the contract's directory, the workspace directory above it that is not trusted,
    why)``. The last two are ``None`` when there is nothing to refuse.

    The workspace is the nearest ``fluid.workspace.yaml`` above the contract. Its directory is
    never trusted when it is the filesystem root, a home or a temp root. In a repository (a
    ``.git`` folder, or a file in a worktree or a submodule) it is trusted at or below the
    repository root. In none, a container image or an unpacked archive, it is trusted only when
    the workspace file names a root (:func:`_unnamed_root_reason`)."""
    start = Path(str(contract_path)).resolve()
    directory = start if start.is_dir() else start.parent
    workspace = find_workspace_root(directory)
    if workspace is None or workspace == directory:
        return directory, None, None
    # The vetting the workspace ``ref_root`` and the DuckDB sandbox use (loader.py).
    from fluid_build.providers._duckdb_sandbox import _VCS_MARKERS, broad_root_reason

    reason = broad_root_reason(workspace)
    if reason is None:
        repository = next(
            (
                candidate
                for candidate in [directory, *directory.parents]
                if any(os.path.lexists(candidate / marker) for marker in _VCS_MARKERS)
            ),
            None,
        )
        if repository is None:
            reason = _unnamed_root_reason(directory)
        elif workspace != repository and repository not in workspace.parents:
            reason = "outside_repository"
    if reason is None:
        return directory, None, None
    return directory, workspace, reason


def policy_root(contract_path: Any) -> Path:
    """The workspace root a contract's policy lives at: the directory of the nearest trusted
    ``fluid.workspace.yaml`` above the contract (:func:`_workspace_of`), else the contract's
    own directory."""
    directory, untrusted, _ = _workspace_of(contract_path)
    if untrusted is not None:
        return directory
    return find_workspace_root(directory) or directory


def locate(contract_path: Any) -> Tuple[Path, Optional[Path]]:
    """``(root, policy file or None)`` for a contract. The file is the one at the root, and only
    that one: a link that leads out of the root is refused (:class:`ComputePolicyError`), and so
    is a file at a workspace above the contract that is not trusted (:func:`_workspace_of`)."""
    directory, untrusted, reason = _workspace_of(contract_path)
    root = policy_root(contract_path)
    candidate = root / POLICY_FILENAME
    try:
        if not (candidate.exists() or candidate.is_symlink()):
            if untrusted is not None and os.path.lexists(untrusted / POLICY_FILENAME):
                beside = f"Put {POLICY_FILENAME} beside the contract in {directory}."
                if reason == "outside_repository":
                    remediation = (
                        "Move the workspace inside the git repository, or put the file beside "
                        f"the contract in {directory}."
                    )
                elif reason == "no_ref_root":
                    remediation = (
                        "Run inside the git repository that holds the workspace, or set "
                        "ref_root: . in its fluid.workspace.yaml."
                    )
                else:
                    remediation = beside
                raise ComputePolicyError(
                    "compute-policy-outside-repository",
                    f"{POLICY_FILENAME} in {untrusted} is not read: {_NOT_TRUSTED[reason]}.",
                    remediation,
                )
            return root, None
        real = candidate.resolve()  # RuntimeError for a link that leads back to itself, before 3.13
        if real.is_symlink():  # from 3.13 on, such a link resolves to a link
            raise OSError("a link that leads back to itself")
        inside = is_within(real, root.resolve())
    except (OSError, RuntimeError):
        raise ComputePolicyError(
            "compute-policy-unreadable",
            f"{POLICY_FILENAME} at the workspace root is a link that cannot be followed.",
            "Replace the link with the file.",
        ) from None
    if not inside:
        raise ComputePolicyError(
            "compute-policy-outside-root",
            f"{POLICY_FILENAME} at the workspace root is a link that leads out of the workspace.",
            f"Keep the file inside the workspace ({root}), or replace the link with the file.",
        )
    return root, real


def _quote(text: str) -> str:
    text = str(text)
    return text if len(text) <= _QUOTE_LIMIT else text[:_QUOTE_LIMIT] + "..."


def _where(path: Any) -> str:
    return ".".join(str(part) for part in path) or "the file"


def parse_policy(data: bytes, *, source: str = POLICY_FILENAME) -> ComputePolicy:
    """The policy in ``data``, the bytes of a policy file.

    Raises :class:`ComputePolicyError` for a document that is no policy: not UTF-8 text, over
    the size cap, not YAML the bounded loader reads (too many aliases, a key written twice), not
    valid against the schema, or valid but inconsistent (a default class or environment that is
    not defined, a class mapped for an environment the policy does not list).
    """
    from fluid_build.schema_manager import schema_validator

    if len(data) > MAX_POLICY_BYTES:
        raise ComputePolicyError(
            "compute-policy-too-large",
            f"{source} is larger than {MAX_POLICY_BYTES // 1024} KB.",
            "A compute policy maps classes to warehouses; split what else it holds out.",
        )
    try:
        text = data.decode("utf-8")
        document = load_yaml_safe(text, max_bytes=MAX_POLICY_BYTES, unique_keys=True, name=source)
    except (UnicodeDecodeError, DuplicateKeyError, ValueError, RecursionError) as exc:
        raise ComputePolicyError(
            "compute-policy-unreadable",
            f"{source} cannot be read as a YAML document: {_quote(type(exc).__name__)}.",
            "Write the file as UTF-8 YAML, with each key once and few or no aliases.",
        ) from None
    except Exception as exc:  # noqa: BLE001 - the YAML library's own error classes
        raise ComputePolicyError(
            "compute-policy-unreadable",
            f"{source} cannot be read as a YAML document: {_quote(type(exc).__name__)}.",
            "Write the file as UTF-8 YAML.",
        ) from None
    if not isinstance(document, dict):
        raise ComputePolicyError(
            "compute-policy-invalid",
            f"{source} must be a mapping with fluidComputePolicy and environments.",
            "See the compute policy format: fluidComputePolicy: 1, environments: [...].",
        )
    problems = sorted(
        schema_validator(policy_schema()).iter_errors(document),
        key=lambda error: [str(part) for part in error.absolute_path],
    )
    if problems:
        first = problems[0]
        raise ComputePolicyError(
            "compute-policy-invalid",
            f"{source}: {_where(first.absolute_path)}: {_quote(first.message)}"
            + (f" ({len(problems) - 1} more problem(s))" if len(problems) > 1 else ""),
            "Fix the field named; compute-policy-1.json describes the file.",
        )
    return _policy_of(document, data, source)


def _check_names(source: str, what: str, names: List[Any], pattern: "re.Pattern[str]") -> None:
    """Refuse a name that is not a whole match of ``pattern``: the schema's own patterns let a
    name with a trailing line break through, and a name reaches a session setting later."""
    for name in names:
        if name is not None and not (isinstance(name, str) and pattern.fullmatch(name)):
            raise ComputePolicyError(
                "compute-policy-invalid",
                f"{source}: {what} is not a plain name (letters, digits and a few separators, "
                "with no line break or space).",
                "Write the name on one line, with no trailing space or line break.",
            )


def _whole(value: Any) -> Optional[int]:
    """A timeout as the whole number the schema promises (an integral float such as ``3600.0``
    passes the schema's ``integer`` type)."""
    return None if value is None else int(value)


def _policy_of(document: Mapping[str, Any], data: bytes, source: str) -> ComputePolicy:
    environments = tuple(document["environments"])
    _check_names(source, "an environment", environments, _ENVIRONMENT_NAME)
    default_environment = document.get("defaultEnvironment")
    _check_names(source, "defaultEnvironment", [default_environment], _ENVIRONMENT_NAME)
    if default_environment is not None and default_environment not in environments:
        raise ComputePolicyError(
            "compute-policy-invalid",
            f"{source}: defaultEnvironment is not one of environments ({', '.join(environments)}).",
            "Name one of the environments, or remove defaultEnvironment.",
        )
    section = document.get("snowflake") or {}
    classes: Dict[str, ComputeClass] = {}
    _check_names(source, "a class name", list(section.get("classes") or {}), _CLASS_NAME)
    _check_names(source, "defaultClass", [section.get("defaultClass")], _CLASS_NAME)
    for name, body in (section.get("classes") or {}).items():
        _check_names(source, "a warehouse name", list(body["warehouses"].values()), _WAREHOUSE_NAME)
        _check_names(source, "a warehouse environment", list(body["warehouses"]), _ENVIRONMENT_NAME)
        unknown = sorted(set(body["warehouses"]) - set(environments))
        if unknown:
            raise ComputePolicyError(
                "compute-policy-invalid",
                f"{source}: class {name} maps {', '.join(unknown)}, which environments does not list.",
                "List the environment under environments, or remove the mapping.",
            )
        classes[name] = ComputeClass(
            name=name,
            description=str(body.get("description") or ""),
            statement_timeout_seconds=_whole(body.get("statementTimeoutSeconds")),
            statement_queued_timeout_seconds=_whole(body.get("statementQueuedTimeoutSeconds")),
            limits=dict(body.get("limits") or {}),
            warehouses=dict(body["warehouses"]),
        )
    default_class = section.get("defaultClass")
    if default_class is not None and default_class not in classes:
        raise ComputePolicyError(
            "compute-policy-invalid",
            f"{source}: snowflake.defaultClass {default_class} is not a class the file defines.",
            "Name a class under snowflake.classes, or remove defaultClass.",
        )
    return ComputePolicy(
        source=source,
        digest="sha256:" + hashlib.sha256(data).hexdigest(),
        environments=environments,
        default_environment=default_environment,
        snowflake_default_class=default_class,
        snowflake_classes=classes,
    )


def _read_once(path: Path) -> Optional[bytes]:
    """The bytes of the regular file at ``path``, checked and read through one handle: no link
    is followed, the handle is the file the name stands for, and it has no second name.
    ``None`` over the size cap, :class:`OSError` for anything else."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags | getattr(os, "O_BINARY", 0)), "rb") as handle:
        opened = os.fstat(handle.fileno())
        named = os.lstat(path)
        if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
            raise OSError("not a regular file with one name")
        if (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino):
            raise OSError("the file changed while it was opened")
        if opened.st_size > MAX_POLICY_BYTES:
            return None
        data = handle.read(MAX_POLICY_BYTES + 1)
    return None if len(data) > MAX_POLICY_BYTES else data


def read_policy(path: Path) -> Tuple[bytes, ComputePolicy]:
    """``(bytes, policy)`` of the file at ``path`` (as :func:`locate` found it). The policy is
    parsed from exactly the bytes returned, so what a bundle packs is what was checked."""
    try:
        data = _read_once(path)
    except OSError:
        raise ComputePolicyError(
            "compute-policy-unreadable",
            f"{POLICY_FILENAME} is not a plain file that can be read.",
            "Make it a plain file at the workspace root, not a link or a hard link.",
        ) from None
    if data is None:
        raise ComputePolicyError(
            "compute-policy-too-large",
            f"{POLICY_FILENAME} is larger than {MAX_POLICY_BYTES // 1024} KB.",
            "A compute policy maps classes to warehouses; split what else it holds out.",
        )
    policy = parse_policy(data, source=POLICY_FILENAME)
    return data, ComputePolicy(**{**policy.__dict__, "path": path})


def load_policy(path: Path) -> ComputePolicy:
    """The policy at ``path`` (:func:`read_policy`)."""
    return read_policy(path)[1]


# ---------------------------------------------------------------------------- the contract


def _build_resources(
    contract: Mapping[str, Any],
) -> Iterator[Tuple[str, str, Any, Mapping[str, Any], bool]]:
    """``(build id, field path, platform, resources, runs on Snowflake)`` of every build. The
    platform is ``runtime.platform`` as declared, and ``resources`` is empty for a build that
    has none."""
    builds = contract.get("builds")
    for index, build in enumerate(builds if isinstance(builds, list) else []):
        if not isinstance(build, Mapping):
            continue
        execution = build.get("execution")
        runtime = execution.get("runtime") if isinstance(execution, Mapping) else None
        resources = runtime.get("resources") if isinstance(runtime, Mapping) else None
        build_id = str(build.get("id") or index)
        yield (
            build_id,
            f"builds[{build_id}].execution.runtime.resources",
            runtime.get("platform") if isinstance(runtime, Mapping) else None,
            resources if isinstance(resources, Mapping) else {},
            runs_on_snowflake(build),
        )


def runs_on_snowflake(build: Mapping[str, Any]) -> bool:
    """Whether a build runs on Snowflake: its ``runtime.platform`` says so, or it declares none
    and its engine is ``dbt-snowflake``."""
    execution = build.get("execution")
    runtime = execution.get("runtime") if isinstance(execution, Mapping) else None
    platform = runtime.get("platform") if isinstance(runtime, Mapping) else None
    if platform:
        return str(platform).lower() == "snowflake"
    return str(build.get("engine") or "").strip().lower() == "dbt-snowflake"


def declared_classes(contract: Mapping[str, Any]) -> List[Tuple[str, str, Any]]:
    """``(build id, field path, value)`` of each build that sets ``computeClass``, as written."""
    return [
        (build_id, where, resources["computeClass"])
        for build_id, where, _platform, resources, _runs in _build_resources(contract)
        if "computeClass" in resources
    ]


def unapplied_class_notes(contract: Mapping[str, Any]) -> List[str]:
    """One note for each Snowflake build that names a ``computeClass`` its runner does not
    apply (``compute_run.runner_kind``), so the note says which settings still choose."""
    from fluid_build.compute_run import runner_kind

    builds = contract.get("builds")
    mappings = [b for b in (builds if isinstance(builds, list) else []) if isinstance(b, Mapping)]
    return [
        f"Build {spell(build_id)}: compute class {spell(resources['computeClass'])} is checked "
        "by fluid validate but not applied yet. The build's warehouse still comes from the "
        "binding's warehouse, SNOWFLAKE_WAREHOUSE, your dbt profile or your saved sign-in."
        for build, (build_id, _where, platform, resources, _runs) in zip(
            mappings, _build_resources(contract), strict=True
        )
        if "computeClass" in resources
        and str(platform or "").lower() == "snowflake"
        and runner_kind(build) is None
    ]


def snowflake_bindings(
    contract: Mapping[str, Any],
) -> List[Tuple[Mapping[str, Any], Mapping[str, Any]]]:
    """``(binding, location)`` of the contract's own Snowflake binding and of each expose's."""
    exposes = contract.get("exposes")
    held = [contract] + list(exposes if isinstance(exposes, list) else [])
    found: List[Tuple[Mapping[str, Any], Mapping[str, Any]]] = []
    for holder in held:
        binding = holder.get("binding") if isinstance(holder, Mapping) else None
        if not isinstance(binding, Mapping) or binding.get("platform") != "snowflake":
            continue
        location = binding.get("location") or (
            holder.get("location") if holder is not contract else None
        )
        found.append((binding, location if isinstance(location, Mapping) else {}))
    return found


def _names_a_warehouse(value: Any) -> bool:
    from fluid_build.util.env_templates import render_text

    return bool(render_text(value).strip() if isinstance(value, str) else value)


def contract_warehouse(
    contract: Mapping[str, Any], build: Mapping[str, Any]
) -> Optional[ContractWarehouse]:
    """The warehouse the contract names for ``build`` where a policy is: the build's own
    ``resources.warehouse``, then ``binding.location.warehouse``, then
    ``binding.properties.warehouse``. An Iceberg binding's ``location.warehouse`` names its
    catalog's warehouse, not compute, and is not read. A value that is blank, or renders to
    nothing from its ``{{ env.* }}`` templates, names no warehouse."""
    from fluid_build.providers._iceberg_catalog import is_iceberg_format

    execution = build.get("execution")
    runtime = execution.get("runtime") if isinstance(execution, Mapping) else None
    resources = runtime.get("resources") if isinstance(runtime, Mapping) else None
    if isinstance(resources, Mapping) and _names_a_warehouse(resources.get("warehouse")):
        return ContractWarehouse(
            resources["warehouse"], "builds[].execution.runtime.resources.warehouse", True
        )
    bindings = snowflake_bindings(contract)
    for binding, location in bindings:
        if _names_a_warehouse(location.get("warehouse")) and not is_iceberg_format(
            binding.get("format")
        ):
            return ContractWarehouse(location["warehouse"], "binding.location.warehouse", False)
    for binding, _location in bindings:
        properties = binding.get("properties")
        if isinstance(properties, Mapping) and _names_a_warehouse(properties.get("warehouse")):
            return ContractWarehouse(properties["warehouse"], "binding.properties.warehouse", True)
    return None


def _class_name_problem(value: Any) -> Optional[str]:
    if isinstance(value, str) and value and value == value.strip():
        if _CLASS_NAME.fullmatch(value):
            return None
    return "is not a class name (letters, digits, - and _, starting with a letter)"


def _environment_problems(
    policy: ComputePolicy, klass: ComputeClass, environment: Optional[str]
) -> List[str]:
    """The environments ``klass`` has no warehouse for: the one given, else every environment
    the policy lists."""
    if environment is not None:
        if environment not in policy.environments:
            return [
                f"The environment '{_quote(environment)}' is not one {policy.source} maps "
                f"({', '.join(policy.environments)}). Run with --env "
                + " or --env ".join(policy.environments)
                + "."
            ]
        wanted: Tuple[str, ...] = (environment,)
    else:
        wanted = policy.environments
    missing = [env for env in wanted if env not in klass.warehouses]
    return [
        f"Class '{klass.name}' has no warehouse for '{env}' in {policy.source}. Add "
        f"warehouses.{env}, or run with --env {' or --env '.join(sorted(klass.warehouses))}."
        for env in missing
    ]


def contract_findings(
    contract: Mapping[str, Any],
    *,
    policy: Optional[ComputePolicy],
    policy_problem: Optional[ComputePolicyError],
    where: str,
    environment: Optional[str] = None,
) -> List[str]:
    """What is wrong with the compute classes ``contract`` names, one message each: a class that is
    no name, one on a build that does not run on Snowflake, a build that sets both a class and a
    warehouse, no policy file (``where`` names the directory searched), a policy that cannot be used,
    a class the policy does not define, and an environment a class has no warehouse for (the
    ``environment`` given, else every environment the policy lists). A contract that names no
    class has none of these, and its policy is not read."""
    findings: List[str] = []
    named: List[Tuple[str, str]] = []
    for _build_id, field_path, platform, resources, _runs in _build_resources(contract):
        if "computeClass" not in resources:
            continue
        label = f"{field_path}.computeClass"
        value = resources["computeClass"]
        problem = _class_name_problem(value)
        if problem is not None:
            findings.append(f"{label} {problem}.")
            continue
        if str(platform or "").lower() != "snowflake":
            findings.append(
                f"{label} names a class of the Snowflake section of {POLICY_FILENAME}, and "
                f"this build's runtime.platform is {platform if platform else 'not set'}. Set "
                "runtime.platform: snowflake, or remove computeClass."
            )
            continue
        if resources.get("warehouse"):
            findings.append(
                f"{field_path} sets warehouse and computeClass, which cannot be used together: "
                "the class chooses the warehouse. Remove one of them."
            )
        named.append((label, value))
    if not named:
        return findings
    if policy_problem is not None:
        findings.append(f"{_quote(str(policy_problem))} {policy_problem.remediation}".strip())
        return findings
    if policy is None:
        findings.append(
            f"computeClass needs {POLICY_FILENAME} at the workspace root (none found from "
            f"{where}). Add one or name a warehouse."
        )
        return findings
    for label, value in named:
        klass = policy.snowflake_classes.get(value)
        if klass is None:
            defined = ", ".join(policy.snowflake_classes) or "none"
            findings.append(
                f"{label} '{value}' is not in {policy.source}. Defined: {defined}. Add it "
                "there or pick one."
            )
            continue
        findings.extend(_environment_problems(policy, klass, environment))
    return list(dict.fromkeys(findings))


def validation_findings(
    contract: Mapping[str, Any], contract_path: Any, environment: Optional[str] = None
) -> List[str]:
    """What ``fluid validate`` says about the compute classes of ``contract``, which lives at
    ``contract_path``: :func:`contract_findings` with the policy found from the contract. A
    contract that names no class reads no file."""
    if not declared_classes(contract):
        return []
    policy: Optional[ComputePolicy] = None
    problem: Optional[ComputePolicyError] = None
    where = str(Path(str(contract_path)).resolve().parent) if contract_path else str(Path.cwd())
    try:
        root, path = locate(contract_path or Path.cwd())
        where = str(root)
        policy = load_policy(path) if path is not None else None
    except ComputePolicyError as exc:
        problem = exc
    return contract_findings(
        contract, policy=policy, policy_problem=problem, where=where, environment=environment
    )


def resolve(
    policy: ComputePolicy, class_name: Optional[str], environment: Optional[str]
) -> Tuple[ComputeClass, str]:
    """``(class, environment)``: the class named, else the policy's default, in ``environment``,
    else the policy's default environment. Raises :class:`ComputePolicyError` for a class the
    policy does not define, no class and no default, an environment it does not list, or a class
    with no warehouse for the environment."""
    chosen = class_name or policy.snowflake_default_class
    if chosen is None:
        raise ComputePolicyError(
            "compute-class-none",
            f"No computeClass is named and {policy.source} has no snowflake.defaultClass.",
            "Name a class in the build, or set snowflake.defaultClass in the policy.",
        )
    klass = policy.snowflake_classes.get(chosen)
    if klass is None:
        raise ComputePolicyError(
            "compute-class-unknown",
            f"computeClass '{chosen}' is not in {policy.source}. Defined: "
            f"{', '.join(policy.snowflake_classes) or 'none'}.",
            "Add it there or pick one.",
        )
    env = environment or policy.default_environment
    if env is None:
        raise ComputePolicyError(
            "compute-environment-none",
            f"No environment was given and {policy.source} has no defaultEnvironment.",
            f"Run with --env {' or --env '.join(policy.environments)}.",
        )
    problems = _environment_problems(policy, klass, env)
    if problems:
        raise ComputePolicyError("compute-environment-unmapped", problems[0])
    return klass, env


def build_decisions(
    contract: Mapping[str, Any],
    policy: ComputePolicy,
    environment: Optional[str],
    *,
    applied_only: bool = False,
) -> List[Decision]:
    """What the policy says for each build that runs on Snowflake: the class it names, else the
    warehouse the contract names for it (:func:`contract_warehouse`, with no class and no
    timeout), else the policy's default class with its warehouse and statement timeout in the
    environment. A build with none of these is listed with none. With ``applied_only``, a build
    whose runner applies no class is left out before its class is resolved. Raises
    :class:`ComputePolicyError` when a class or environment cannot be resolved."""
    from fluid_build.compute_run import runner_kind

    builds = contract.get("builds")
    mappings = [b for b in (builds if isinstance(builds, list) else []) if isinstance(b, Mapping)]
    decisions: List[Decision] = []
    for build, (build_id, where, _platform, resources, on_snowflake) in zip(
        mappings, _build_resources(contract), strict=True
    ):
        if not on_snowflake:
            continue
        runner = runner_kind(build)
        if applied_only and runner is None:
            continue
        named = resources.get("computeClass")
        own = contract_warehouse(contract, build) if named is None else None
        if own is not None:
            decisions.append(
                Decision(
                    build_id,
                    where,
                    None,
                    "contract warehouse",
                    None,
                    str(own.value),
                    None,
                    runner,
                )
            )
            continue
        if named is None and policy.snowflake_default_class is None:
            decisions.append(Decision(build_id, where, None, "none", None, None, None, runner))
            continue
        klass, env = resolve(policy, named, environment)
        decisions.append(
            Decision(
                build=build_id,
                where=where,
                class_name=klass.name,
                source="contract" if named is not None else "policy default",
                environment=env,
                warehouse=klass.warehouses[env],
                statement_timeout_seconds=klass.statement_timeout_seconds,
                runner=runner,
            )
        )
    return decisions
