# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Runtime dbt ``profiles.yml`` generation for 6+ warehouses.

Distinct from ``fluid_build.engines.dbt.profiles`` which emits a *template*
profiles.yml at ``fluid generate speed-transformation`` time (pre-auth
placeholders for the user to fill in). This module emits a *concrete*
profiles.yml during ``fluid apply --build <id>`` with credentials resolved
from the environment, written to an 0o600 tempdir.

Pulled out of the main runner so per-platform profile logic can be
unit-tested without a dbt install.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import re
import stat
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Set, Tuple

import yaml

from fluid_build._build_region import (
    athena_region,
    bigquery_location,
    glue_region,
    redshift_region,
    redshift_uses_iam,
    redshift_workgroup,
)
from fluid_build._errors import FluidUserError, doc_url
from fluid_build._gcp_project import (
    DEFAULT_LOCATION,
    GCP_REGION_ENV,
    PROJECT_ENV,
    TOFU_PROJECT_ENV,
    SeveralLocations,
    datasets_of_the_build,
    location_of,
    project_from_env,
    tables_of_the_build,
)
from fluid_build.observability.secret_redactor import is_credential_variable_name
from fluid_build.util.binding_paths import ENV_PLACEHOLDER_RE
from fluid_build.util.contract import get_expose_id
from fluid_build.util.dbt_jinja import GeneratedJinja, inert
from fluid_build.util.env_templates import placeholder_names, render_contract

from .._path_safety import is_inside, repo_root_of, workspace_root_of
from ..base import _resolve_env_placeholders
from ._profile_hosts import check_profile_hosts

LOG = logging.getLogger("fluid.build_runners.dbt.profiles")

#: Platforms whose profile sends a credential from the environment to its
#: ``host``: the name in messages, the host variable, what is sent there, and
#: where the host comes from instead.
_ENV_HOST_PLATFORMS = {
    "databricks": ("Databricks", "DATABRICKS_HOST", "DATABRICKS_TOKEN", "DATABRICKS_HOST only"),
    "redshift": (
        "Redshift",
        "REDSHIFT_HOST",
        "REDSHIFT_PASSWORD or the IAM credentials",
        "REDSHIFT_HOST, or for Redshift Serverless over IAM without it, the endpoint of the "
        "workgroup, account and region",
    ),
    "postgres": ("Postgres", "PGHOST", "PGPASSWORD", "PGHOST only"),
}

#: The one dbt Jinja form a contract catalog or schema may take: the whole
#: value is ``{{ env_var('NAME') }}``, with an optional default that is a plain
#: identifier. Stricter than the template emitter's pattern
#: (``engines/dbt/profiles.py::_ENV_VAR_JINJA_RE``): matched against the whole
#: value, so dbt has nothing else to evaluate, and the default can hold no
#: quote, backslash or brace to end the call early or open a second one.
_ENV_VAR_CALL_RE = re.compile(
    r"\{\{\s*env_var\(\s*'([A-Za-z_][A-Za-z0-9_]*)'"
    r"\s*(?:,\s*'([A-Za-z_][A-Za-z0-9_]*)'\s*)?\)\s*\}\}"
)

#: The variables that call may read: named for a catalog or a schema (founder,
#: 2026-10-30). dbt reads the variable after this check, and no name rule can
#: say which of the others hold a credential.
_ENV_VAR_NAME_SUFFIXES = ("_CATALOG", "_SCHEMA")

#: The shortest environment value looked for inside a catalog or schema name:
#: the redactor's exact-match floor
#: (``observability/secret_redactor.py::_MIN_REGISTERED_SECRET_LEN``), below
#: which values occur inside ordinary words.
_MIN_CREDENTIAL_VALUE_LEN = 6

#: Unity Catalog caps every securable name at 255 characters ("Unity Catalog
#: requirements and limitations", docs.databricks.com). Checked before any value
#: is looked for, it also bounds how many guesses one name can hold.
_MAX_NAME_LEN = 255


@dataclass
class DbtProfileError(FluidUserError):
    """A contract value the generated dbt profile will not carry.

    Raised before the profile is written. The message names the field and any
    variable, never a value, which may be the credential itself.
    """

    code: str = "DbtProfileError"


def _refuse_contract_host(build: Dict[str, Any], raw_resources: Any, platform: str) -> None:
    """Refuse ``runtime.resources.host`` on a platform whose credential comes
    from the environment.

    The profile sends that credential to its host, so a host the contract names
    would choose where the credential goes (the #758 class). The host comes
    from the environment only, as on the IaC path
    (``iac/providers/databricks.py::_refuse_build_hosts``). Checked as written:
    a ``{{ env.* }}`` placeholder in the host is a contract-named host too.
    """
    host = raw_resources.get("host") if isinstance(raw_resources, Mapping) else None
    if host is None or not str(host).strip():
        return
    label, host_env, credential, source = _ENV_HOST_PLATFORMS[platform]
    raise DbtProfileError(
        what=(
            f"build '{build.get('id', 'unknown')}' names its own {label} host "
            "(execution.runtime.resources.host)"
        ),
        why=(
            f"The dbt profile sends {credential} from the environment to its host, so a "
            f"host in the contract would choose where that credential goes. The host "
            f"comes from {source}."
        ),
        fix=(
            f"Remove execution.runtime.resources.host and set {host_env} in the "
            "environment that runs the build."
        ),
        doc=doc_url(),
        extras={"field": "execution.runtime.resources.host", "variable": host_env},
    )


def _refuse_glue_text(resources: Mapping[str, Any]) -> None:
    """Refuse a glue ``schema``, ``glue_database`` or ``location`` dbt-glue cannot send: it
    hands each statement, with these in it, to its Glue session inside a Python string, and
    writes them into ``"..."`` Python strings for seeds, renames and Delta tables
    (``engines/dbt/_glue_text.py``). The message names the field, not the value."""
    from fluid_build.engines.dbt._glue_text import FIX, PROFILE_KEYS, RULE, WHY, glue_unsafe

    for key in PROFILE_KEYS:
        if glue_unsafe(resources.get(key), profile=True):
            field = f"execution.runtime.resources.{key}"
            raise DbtProfileError(
                what=f"{field} holds {RULE} or a double quote, which dbt-glue cannot send",
                why=f"{WHY}.",
                fix=FIX,
                doc=doc_url(),
                extras={"field": field},
            )


def _credentials_in(text: str, *, plan_resolvable: bool = False) -> Set[str]:
    """The credential variables in the environment whose value ``text`` holds.

    For text that carries a value and no name to read. ``fluid apply plan.json``
    leaves a credential-shaped ``{{ env.NAME }}`` as written
    (``is_credential_variable_name``), so this is the second look, at the names the
    suffix rule (``credentials/protected_env.py::CREDENTIAL_NAME_SUFFIXES``) knows and
    those of a service account's key file. The redactor's rule does not suit a scan of
    the whole environment: it matches ``auth`` inside ``GIT_AUTHOR_NAME``, and would
    refuse a schema ``airflow_staging`` because that variable holds ``airflow``.

    Values are compared stripped: the loader strips what it resolves, so a
    secret mounted from a file keeps its newline in the environment and loses
    it in the name.

    ``plan_resolvable`` narrows the scan to the names the redactor does not flag. Looking for the
    others refuses a file named after a service whose test password is a common word
    (``postgres_mirror.duckdb`` with ``POSTGRES_PASSWORD=postgres``).
    """
    from fluid_build.credentials.protected_env import CREDENTIAL_NAME_SUFFIXES
    from fluid_build.observability.secret_redactor import is_sensitive_key_name

    return {
        name
        for name, value in os.environ.items()
        if len(value.strip()) >= _MIN_CREDENTIAL_VALUE_LEN
        and value.strip() in text
        and is_credential_variable_name(name)
        and (name.upper().endswith(CREDENTIAL_NAME_SUFFIXES) or not is_sensitive_key_name(name))
        and not (plan_resolvable and is_sensitive_key_name(name))
    }


def _databricks_name(
    build: Dict[str, Any], raw_resources: Any, resources: Mapping[str, Any], key: str
) -> Optional[str]:
    """The contract's Databricks ``catalog`` or ``schema``; ``None`` for the
    environment default.

    dbt renders every profiles.yml value as Jinja, and prints the catalog and
    schema back (a "catalog not found" error, the run logs). So the name dbt
    ends with must be a plain identifier (``providers/_sql_safety.py``, the rule
    the IaC emitter applies to Unity Catalog names): written as one, a FLUID
    ``{{ env.NAME }}`` placeholder resolving to one, or exactly
    ``{{ env_var('NAME') }}`` with an identifier default, NAME ending in
    ``_CATALOG`` or ``_SCHEMA`` and the variable holding one. And no credential
    may reach it: no variable it reads is credential-named
    (:func:`is_credential_variable_name`), and it holds no credential variable's value.
    The allowlist of ``engines/dbt/profiles.py::_contract_expr``, refusing
    instead of falling back: a build must not run in a catalog the contract did
    not name.

    A placeholder is resolved in one of three places: the contract loader on a
    plan, all but credential-named ones; this runner
    (``_resolve_env_placeholders``), every one left; dbt, for ``env_var``. So
    the names are read from the value as written and from the emitted call, and
    the values from the name dbt ends with. A credential resolved here inside
    an ``env_var`` default is identifier-shaped, and a variable can resolve to
    Jinja of its own, such as a CI branch name.

    The checks run in that order, values last: a value that is no name is
    refused before any credential is looked for in it, so a refusal tells a
    contract which credential it matched only for a name of at most
    :data:`_MAX_NAME_LEN` characters. That bound covers the variable an
    ``env_var`` reads too: the scan reads the whole call, so a name of guesses
    would otherwise carry any number of them.
    """
    from fluid_build.providers._sql_safety import validate_ident

    raw = raw_resources.get(key) if isinstance(raw_resources, Mapping) else None
    written = "" if raw is None else str(raw)
    emitted = str(resources.get(key) or "").strip()
    call = _ENV_VAR_CALL_RE.fullmatch(emitted)
    names = set(ENV_PLACEHOLDER_RE.findall(written))
    # The name dbt ends with: as emitted, or for a call the variable as set now
    # (dbt runs in this environment), else the default. The default is a name
    # too: a containerized dbt sees only the forwarded variables, and falls back
    # to it for the rest.
    final = emitted
    if call:
        names.add(call.group(1))
        final = os.environ.get(call.group(1)) or call.group(2) or ""
    field = f"execution.runtime.resources.{key}"
    default_env = f"DATABRICKS_{key.upper()}"
    build_id = build.get("id", "unknown")

    def _carries(variables: List[str], *, by_value: bool) -> DbtProfileError:
        listed = ", ".join(variables)
        if by_value:
            what = f"{field} holds the value of {listed}, which looks like a credential"
            fix = (
                f"Read the {key} from a variable named for it (ending in _CATALOG or "
                f"_SCHEMA), or remove {field} and set {default_env} in the environment."
            )
        else:
            # The contract loader's rule too, so it leaves such a placeholder
            # unresolved elsewhere and asks for the same rename.
            what = f"{field} reads {listed}, which looks like a credential"
            fix = (
                f"If {listed} holds no secret, rename it outside the "
                "password/secret/token/key/auth family (an env_var() name must also end in "
                f"_CATALOG or _SCHEMA), or remove {field} and set {default_env} in the "
                "environment."
            )
        return DbtProfileError(
            what=f"build '{build_id}': {what}",
            why=(
                f"The Databricks {key} is sent to the workspace as a name and printed back in "
                "errors and run logs, so a credential there would be disclosed."
            ),
            fix=fix,
            doc=doc_url(),
            extras={"field": field, "variables": variables},
        )

    named = sorted(name for name in names if is_credential_variable_name(name))
    if named:
        raise _carries(named, by_value=False)
    if call and not call.group(1).upper().endswith(_ENV_VAR_NAME_SUFFIXES):
        raise DbtProfileError(
            what=(
                f"build '{build_id}': {field} reads {call.group(1)}, which is not a catalog or "
                "schema variable"
            ),
            why=(
                "dbt reads an env_var() when it runs, after this check, so only a variable named "
                "for a catalog or schema (ending in _CATALOG or _SCHEMA) may supply one: any "
                "other could hold a credential."
            ),
            fix=(
                f"Read a variable ending in _CATALOG or _SCHEMA, such as {default_env}, or remove "
                f"{field} and set {default_env} in the environment."
            ),
            doc=doc_url(),
            extras={"field": field, "variables": [call.group(1)]},
        )

    def _is_name(text: str) -> bool:
        try:
            validate_ident(text)
        except ValueError:
            return False
        return len(text) <= _MAX_NAME_LEN

    # An empty one is no value (the environment default applies), or a call to
    # an unset variable with no default, which dbt reports itself.
    parts = (final, call.group(2), call.group(1)) if call else (final,)
    if not all(_is_name(part) for part in parts if part):
        raise DbtProfileError(
            what=f"build '{build_id}': {field} is not a Databricks name the profile can carry",
            why=(
                "dbt evaluates profiles.yml as Jinja, so the name it ends with must be a plain "
                "identifier (letters, digits and underscores, not starting with a digit, at "
                f"most {_MAX_NAME_LEN} characters): written as one, a {{{{ env.NAME }}}} "
                "placeholder resolving to one, or exactly {{ env_var('NAME') }} with an "
                "identifier default, NAME ending in _CATALOG or _SCHEMA and itself at most "
                f"{_MAX_NAME_LEN} characters, and the variable holding one."
            ),
            fix=(
                "Rename it, read a _CATALOG or _SCHEMA variable with "
                f"{{{{ env_var('NAME') }}}}, or remove {field} and set {default_env} in the "
                "environment."
            ),
            doc=doc_url(),
            extras={"field": field},
        )
    held = sorted(_credentials_in(emitted) | _credentials_in(final))
    if held:
        raise _carries(held, by_value=True)
    # The one call checked above is Jinja dbt reads as such; every other name is text.
    return GeneratedJinja(emitted) if call else (emitted or None)


#: The fields a guard of their own reads, by platform: the Databricks catalog and schema
#: (:func:`_databricks_name`) and a DuckDB database path (:func:`_duckdb_database`).
_GUARDED_FIELDS = {"databricks": ("catalog", "schema"), "duckdb": ("path",), "local": ("path",)}


def _credential_placeholder(
    build: Mapping[str, Any], field: str, variables: List[str]
) -> DbtProfileError:
    """The refusal for a profile field that reads a credential variable: names the field and the
    variables, never a value."""
    listed = ", ".join(variables)
    return DbtProfileError(
        what=(
            f"build '{build.get('id', 'unknown')}': {field} reads {listed}, "
            "which looks like a credential"
        ),
        why=(
            "dbt prints the values of a profile back in its errors and run logs, so a "
            "credential written into one would appear there."
        ),
        fix=(
            f"If {listed} holds no secret, rename it outside the "
            f"password/secret/token/key/auth family, or remove {field} and set the matching "
            "variable in the environment that runs the build."
        ),
        doc=doc_url(),
        extras={"field": field, "variables": variables},
    )


#: dbt's prefix for a secret environment variable (``SECRET_ENV_PREFIX`` in dbt-core's
#: ``dbt_common/constants.py``). Once ``SecretRenderer`` (``dbt/config/renderer.py``) has rendered a
#: profile value, text that holds the prefix is a secret to it: ``$$$DBT_SECRET_START$$$
#: DBT_ENV_SECRET_NAME$$$DBT_SECRET_END$$$`` becomes that variable's value, which needs no Jinja, so
#: writing a value as a literal does not stop it, and any other text that holds the prefix renders
#: as nothing.
_SECRET_PREFIX = "DBT_ENV_SECRET"  # pragma: allowlist secret (a prefix, not a value)


def _refuse_secret_text(build: Mapping[str, Any], profile: Mapping[str, Any]) -> None:
    """Refuse a generated profile whose ``target`` or output holds text dbt reads as a secret
    variable (:data:`_SECRET_PREFIX`), whether it came from the contract, from a variable the
    contract names or from the environment: dbt would read a ``DBT_ENV_SECRET_`` variable into the
    field, and send it to the warehouse as a name. Names the field, never the value.

    ``profile`` is the finished text (:func:`inert` has run): a value of another type (a set or
    bytes from a YAML contract) is the text it is written as, and that is what dbt reads."""
    (entry,) = profile.values()
    (output,) = entry["outputs"].values()
    for field, value in {"target": entry["target"], **output}.items():
        if _SECRET_PREFIX in json.dumps(value, default=str, skipkeys=True):
            raise DbtProfileError(
                what=(
                    f"build '{build.get('id', 'unknown')}': the generated dbt profile's {field} "
                    "holds text dbt reads as a secret variable"
                ),
                why=(
                    "After it has rendered a profile, dbt replaces text written as "
                    "$$$DBT_SECRET_START$$$DBT_ENV_SECRET_NAME$$$DBT_SECRET_END$$$ with the value "
                    "of that variable, however the value is quoted, so the variable would be "
                    "sent to the warehouse as a name; any other text with DBT_ENV_SECRET in it "
                    "renders as nothing."
                ),
                fix=(
                    f"Remove DBT_ENV_SECRET from the {field} value: it comes from "
                    "execution.runtime.resources, the build's properties, a variable one of "
                    "them names, or the environment that runs the build."
                ),
                doc=doc_url(),
                extras={"field": field},
            )


@dataclass(eq=False, repr=False)
class _ProfileFields(Mapping[str, Any]):
    """A build's runtime resources, or its properties, as the generated profile reads them.

    ``{{ env.NAME }}`` is filled in (:func:`_resolve_env_placeholders`). A field the profile
    writes may not read a credential, on any platform: a placeholder that names one
    (:func:`is_credential_variable_name`) is refused when the field is read, the way a Databricks catalog
    or a DuckDB path already refuses it, because dbt shows a profile's values (``dbt debug``, its
    errors and run logs). The ``guarded`` fields are left to their own guard. Only a field the
    profile reads is looked at, so a key it never writes is not refused.
    """

    build: Mapping[str, Any]
    where: str
    written: Mapping[str, Any]
    guarded: Tuple[str, ...]
    _filled: Dict[str, Any] = field(init=False)

    def __post_init__(self) -> None:
        self._filled = _resolve_env_placeholders(self.written)

    def __getitem__(self, key: str) -> Any:
        value = self._filled[key]
        if key not in self.guarded:
            named = sorted(
                name
                for name in placeholder_names(self.written.get(key))
                if is_credential_variable_name(name)
            )
            if named:
                raise _credential_placeholder(self.build, f"{self.where}.{key}", named)
        return value

    def __iter__(self) -> Iterator[str]:
        return iter(self._filled)

    def __len__(self) -> int:
        return len(self._filled)


def _load_dbt_project_config(project_dir: Path) -> Dict[str, Any]:
    with (project_dir / "dbt_project.yml").open("r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    return data if isinstance(data, dict) else {}


def _resolve_dbt_profile_name(props: Mapping[str, Any], project_config: Dict[str, Any]) -> str:
    return str(
        props.get("profile")
        or os.getenv("DBT_PROFILE")
        or project_config.get("profile")
        or "default"
    )


def _resolve_dbt_target_name(props: Mapping[str, Any]) -> str:
    return str(props.get("target") or os.getenv("DBT_TARGET") or "dev")


def _list_profile_targets(
    profiles_dir: Optional[Path], profile_name: Optional[str]
) -> Optional[set]:
    """Return the set of target names defined under ``profile_name`` in the
    ``profiles.yml`` at ``profiles_dir``.

    Returns ``None`` (not an empty set) when we can't determine the targets
    — e.g. profiles_dir is None, profiles.yml doesn't exist, or the file
    doesn't have the expected ``<profile>: outputs: { ... }`` shape.
    Callers treat ``None`` as "don't second-guess the operator's
    requested target" — pass ``--target`` through unchanged.

    Used by the runner to detect operator-set ``DBT_TARGET=snowflake``
    against an AI-generated dbt project whose profile only declares
    ``dev``, and gracefully fall back to the profile's default target
    rather than failing with ``does not have a target named 'snowflake'``.
    """
    if profiles_dir is None or not profile_name:
        return None
    profiles_path = Path(profiles_dir) / "profiles.yml"
    if not profiles_path.exists():
        return None
    try:
        with profiles_path.open("r", encoding="utf-8") as handle:
            data = yaml.safe_load(handle) or {}
    except (OSError, yaml.YAMLError) as exc:
        LOG.debug("could not read profiles.yml at %s: %s", profiles_path, exc)
        return None
    if not isinstance(data, dict):
        return None
    profile_block = data.get(profile_name)
    if not isinstance(profile_block, dict):
        return None
    outputs = profile_block.get("outputs")
    if not isinstance(outputs, dict):
        return None
    return set(outputs.keys())


# ── The DuckDB database a generated profile names ──────────────────────────────

#: The database a DuckDB profile gets when the build names none: a file under the dbt project's
#: own ``target`` directory (dbt-duckdb passes ``path`` to ``duckdb.connect`` unchanged, and
#: DuckDB creates the file but not the directories above it).
_DUCKDB_DEFAULT = "target/dev.duckdb"

#: ``name:`` at the start of a value, as DuckDB reads it (``ExtensionHelper::
#: ExtractExtensionPrefixFromPath``): two or more letters, digits or underscores before the first
#: colon name an extension or a URL scheme. ``sqlite:x.db`` opens ``x.db`` through the sqlite
#: extension, from the working directory, and ``s3://b/k`` is a URL, so neither is a file this
#: module can confine. One letter before the colon (``C:\``) is a Windows drive, and a ``.`` or a
#: ``/`` before it (``a.b:c``, ``dir/a:b``) makes the whole value a file name.
_SCHEME_RE = re.compile(r"[A-Za-z0-9_]{2,}:")

#: An in-memory database: ``:memory:``, or ``:memory:<name>`` for one connections can share.
_MEMORY_RE = re.compile(r":memory:[A-Za-z0-9_.-]{0,128}")

#: A MotherDuck database a contract may name: ``md:<name>`` (dbt-duckdb reads the ``md`` and
#: ``motherduck`` schemes), with no connection options.
_MOTHERDUCK_RE = re.compile(r"(?:md|motherduck):(?:[A-Za-z0-9_][A-Za-z0-9_.-]{0,254})?")

#: What dbt reads as Jinja: it renders every string of a profile after forge wrote it, so
#: ``{{ '..' }}`` is ``..`` and ``{{ env_var('NAME') }}`` is a variable's value, whatever the path
#: looked like when forge checked it. (``{{ env.NAME }}`` is forge's own placeholder, filled in
#: before this point.)
_JINJA_RE = re.compile(r"\{[{%#]")


@dataclass(frozen=True)
class DuckDBSite:
    """Where a generated DuckDB profile will be used, so a path it names has one meaning.

    On the host dbt runs in the contract's directory (``base``), so a relative path means a
    file there, and the default is a file under the dbt project, which a relative ``target/``
    would miss unless the contract sits in it. In a container the project is mounted as the
    working directory, so the relative default is right and a path stays as written.
    """

    project_dir: Path
    #: The directory dbt runs in on the host: the contract's directory.
    base: Path
    #: Where a file the project names may sit (:func:`_profile_workspace`).
    workspace: Path
    #: Whether dbt runs in a container, asked for a DuckDB profile and a Snowflake key file.
    in_container: Callable[[], bool]
    #: Create the directory the file goes in. Off for a dry run, which writes nothing.
    prepare: bool = True


def _on_the_host() -> bool:
    return False


@dataclass(frozen=True)
class DbtRun:
    """How a build's dbt will run, which decides where the profile forge writes builds."""

    #: Asked for a DuckDB profile and a Snowflake key file: whether dbt runs in a container.
    #: Default: on the host.
    in_container: Callable[[], bool] = _on_the_host
    #: Create the directory the database goes in. Off for a dry run, which writes nothing.
    prepare: bool = True
    #: The contract of the build, whose exposes name the BigQuery project.
    contract: Optional[Mapping[str, Any]] = None
    #: What a generated Snowflake profile takes over the contract and the environment: the
    #: warehouse and query tag the run decided (``compute_run``).
    snowflake: Mapping[str, str] = field(default_factory=dict)


def _duckdb_error(
    build: Mapping[str, Any], field: str, what: str, why: str, fix: str
) -> DbtProfileError:
    """The refusal for a DuckDB database path: the field is named, never the value."""
    return DbtProfileError(
        what=f"build '{build.get('id', 'unknown')}' {what} ({field})",
        why=why,
        fix=fix,
        doc=doc_url(),
        extras={"field": field},
    )


#: The longest database path forge takes: macOS's PATH_MAX, which no real database file's name
#: comes near. The value check below tells a path that holds a credential's value from one that
#: does not, so a path of any length would let a contract carry many guesses at a credential in one
#: run; a path past this is refused before anything is compared with the environment.
_MAX_DUCKDB_PATH = 1024


def _refuse_credentials_in_path(
    build: Mapping[str, Any], field: str, written: str, resolved: str
) -> None:
    """Refuse a DuckDB path that carries a credential. dbt prints the path back (errors, run
    logs) and forge records it in the apply log, and a MotherDuck name is sent to the service, so a
    ``{{ env.NAME }}`` for a credential-shaped variable (:func:`is_credential_variable_name`), or a path
    that already holds a credential's value (:func:`_credentials_in`), is not resolved into it. Names the variable,
    never the value. The names are read the way the resolver reads them (``placeholder_names``: any
    run of non-space characters, so ``{{ env.MD-TOKEN }}`` and ``{{ env.a.password }}`` count), not
    as identifiers, which is what lets a variable of such a name through. A path past
    :data:`_MAX_DUCKDB_PATH` is refused first, whatever it holds."""
    if len(resolved) > _MAX_DUCKDB_PATH:
        raise _duckdb_error(
            build,
            field,
            f"is longer than {_MAX_DUCKDB_PATH} characters",
            "No database file has a path that long, and a long value would let a contract test "
            "many guesses at a credential in one run.",
            "Name a shorter path, or leave it out for target/dev.duckdb under the dbt project.",
        )
    named = sorted({n for n in placeholder_names(written) if is_credential_variable_name(n)})
    held = [] if named else sorted(_credentials_in(resolved, plan_resolvable=True))
    if named or held:
        listed = ", ".join(named or held)
        raise _duckdb_error(
            build,
            field,
            (
                f"reads {listed}, which looks like a credential"
                if named
                else f"holds the value of {listed}, which looks like a credential"
            ),
            "The database path is printed in dbt's errors and run logs and recorded in the apply "
            "log, and a MotherDuck name is sent to the service, so a credential in it would be "
            "disclosed.",
            "Name the location with a variable outside the password/secret/token/key family, or "
            "leave the path out for target/dev.duckdb under the dbt project; for MotherDuck write "
            "md:<database> and export motherduck_token in the environment that runs the build.",
        )


_DUCKDB_KEEP_INSIDE = (
    "Keep the database file inside the project (leave the path out for target/dev.duckdb under "
    "the dbt project), list its directory in FLUID_DUCKDB_ALLOWED_DIRS in the shell or CI "
    "environment that runs the build, or export DBT_PROFILES_DIR there to use a profile kept "
    "outside it."
)


def _operator_dirs(build: Mapping[str, Any], field: str) -> Tuple[Path, ...]:
    """The directories the operator lists in ``FLUID_DUCKDB_ALLOWED_DIRS``: the DuckDB sandbox's
    own list (``providers/_duckdb_sandbox.py``), set in the shell or CI environment and never by
    a project ``.env`` (``credentials/protected_env.py``), so a file there is the operator's to
    allow. An entry the sandbox refuses (a relative one, or ``/``) is refused here too."""
    from fluid_build.providers._duckdb_sandbox import OPERATOR_DIRS_ENV, operator_allowed_dirs

    try:
        return tuple(Path(entry) for entry in operator_allowed_dirs())
    except FluidUserError as exc:
        raise DbtProfileError(
            what=f"build '{build.get('id', 'unknown')}' cannot read {OPERATOR_DIRS_ENV} ({field})",
            why=exc.why,
            fix=exc.fix,
            doc=doc_url(),
            extras={"field": field, "variable": OPERATOR_DIRS_ENV},
        ) from None


def _refuse_jinja(build: Mapping[str, Any], field: str, *, resolved: bool) -> DbtProfileError:
    """The refusal for a DuckDB path dbt would evaluate: written by the contract, or (``resolved``)
    holding the delimiters in the directories above the database file."""
    if resolved:
        return _duckdb_error(
            build,
            field,
            "has a database path that dbt would read as Jinja",
            "dbt renders every value of a profile as Jinja before it opens the file, and a "
            "directory name in this path holds '{{', '{%' or '{#'.",
            "Move the project, or the database file, to a path without them.",
        )
    return _duckdb_error(
        build,
        field,
        "gives its DuckDB database a path with Jinja",
        "dbt renders every value of a profile as Jinja after forge has checked the path as text: "
        "{{ '..' }} becomes .. and {{ env_var('NAME') }} puts a variable's value into the file "
        "name, so such a path could name a file other than the one that was checked. "
        "{{ env.NAME }} is filled in by forge first and is fine.",
        "Write a plain path inside the project, or leave the path out for target/dev.duckdb "
        "under the dbt project.",
    )


def _is_directory(path: Path) -> bool:
    """Whether ``path`` is a directory. ``os.stat`` answers for one it cannot look into
    (anything but a clear yes is a no, and dbt reports the rest): ``Path.is_dir()`` raised for
    it up to Python 3.13 and answers False from 3.14."""
    try:
        return stat.S_ISDIR(os.stat(path).st_mode)
    except OSError:
        return False


def _prepare_duckdb_directory(
    build: Mapping[str, Any], field: str, directory: Path, site: DuckDBSite
) -> None:
    """Create ``directory``, where the database file goes: DuckDB makes the file and not the
    directories above it, so a first run fails with "No such file or directory" without this."""
    if not site.prepare:
        return
    try:
        os.makedirs(directory, exist_ok=True)
    except OSError as exc:
        raise _duckdb_error(
            build,
            field,
            "cannot create the directory for its DuckDB database: "
            + errno.errorcode.get(exc.errno or 0, "OSError"),
            "DuckDB creates the database file but not the directories above it, so forge "
            "creates them inside the project before dbt starts, and the operating system "
            "refused.",
            "Create the directory yourself and make it writable, or choose a path inside a "
            "directory dbt can write.",
        ) from None


def _refuse_backslash(build: Mapping[str, Any], field: str, *paths: Any) -> None:
    """Refuse a DuckDB database with a backslash in its path, on macOS and Linux: dbt's DuckDB
    would write it into another folder from DuckDB 2 on."""
    if os.sep == "/" and any("\\" in str(path) for path in paths):
        raise _duckdb_error(
            build,
            field,
            "has a DuckDB database with a backslash in its path",
            "On macOS and Linux a backslash is a letter of a name. DuckDB 2 takes it for the "
            "separator of folders, so dbt would write another file than the one that is named.",
            "Write the path with '/': it works on Windows too. A folder with a backslash in its "
            "own name has to be renamed.",
        )


def _host_duckdb_file(build: Mapping[str, Any], field: str, text: str, site: DuckDBSite) -> str:
    """A database file a contract names, for a host run: where DuckDB would open it, confined
    to the project's workspace, or to a directory the operator lists in
    ``FLUID_DUCKDB_ALLOWED_DIRS``, before any directory is made."""
    try:
        candidate = Path(text).expanduser()  # DuckDB expands a leading ~ itself
        if not candidate.is_absolute():
            candidate = site.base / candidate
        resolved = Path(os.path.realpath(candidate))
    except (ValueError, OSError, RuntimeError):
        raise _duckdb_error(
            build,
            field,
            "names a DuckDB database path that cannot be used",
            "The value is not a file path the operating system can resolve.",
            "Write a plain path inside the project, or leave the path out.",
        ) from None
    _refuse_backslash(build, field, candidate, resolved)
    if not is_inside(resolved, site.workspace) and not any(
        is_inside(resolved, root) for root in _operator_dirs(build, field)
    ):
        raise _duckdb_error(
            build,
            field,
            "names a DuckDB database outside its project",
            "dbt creates that file, so a path the contract names would choose which file on "
            "this machine is created or overwritten (a leading ~ and symlinks count).",
            _DUCKDB_KEEP_INSIDE,
        )
    if _JINJA_RE.search(str(resolved)):
        raise _refuse_jinja(build, field, resolved=True)
    if _is_directory(resolved):
        raise _duckdb_error(
            build,
            field,
            "names a directory, not a DuckDB database file",
            "DuckDB opens the path as one file.",
            "Name a file, such as target/dev.duckdb.",
        )
    _prepare_duckdb_directory(build, field, resolved.parent, site)
    return str(resolved)


def _duckdb_output(
    build: Mapping[str, Any],
    raw_resources: Mapping[str, Any],
    resources: Mapping[str, Any],
    props: Mapping[str, Any],
    site: Optional[DuckDBSite],
) -> Dict[str, Any]:
    """The DuckDB output of a profile: its database path (:func:`_duckdb_database`) and threads.
    ``raw_resources`` is what the contract wrote, before its ``{{ env.NAME }}`` was filled in."""
    if resources.get("path"):
        field, written = "execution.runtime.resources.path", raw_resources.get("path")
    else:
        field, written = "build.properties.path", (build.get("properties") or {}).get("path")
    return {
        "type": "duckdb",
        "path": _duckdb_database(
            build, field, resources.get("path") or props.get("path"), site, written
        ),
        "threads": int(resources.get("threads") or props.get("threads") or 4),
    }


def _default_duckdb_path(build: Mapping[str, Any], site: Optional[DuckDBSite]) -> str:
    """The database of a build that names none: ``<dbt project>/target/dev.duckdb`` on the host,
    its directory made (:func:`_prepare_duckdb_directory`); a container run, or a caller that does
    not say where dbt runs, keeps the relative default, as the mounted project is its working
    directory."""
    if site is None or site.in_container():
        return _DUCKDB_DEFAULT
    target = site.project_dir / "target"
    default_field = "the default database under the dbt project"
    if _JINJA_RE.search(str(target)):
        raise _refuse_jinja(build, default_field, resolved=True)
    _refuse_backslash(build, default_field, target, os.path.realpath(target))
    _prepare_duckdb_directory(build, default_field, target, site)
    return str(target / "dev.duckdb")


def _duckdb_database(
    build: Mapping[str, Any],
    field: str,
    value: Any,
    site: Optional[DuckDBSite],
    written: Any,
) -> str:
    """The ``path`` of the DuckDB output for ``build``; ``value`` is the contract's, with its
    ``{{ env.NAME }}`` filled in, and ``written`` as it was written.

    No credential reaches it (:func:`_refuse_credentials_in_path`). ``:memory:`` (named or not)
    and ``md:<name>`` (MotherDuck) are not files and pass as written; a MotherDuck
    value with options is refused, because its connection string can carry the token
    (``md:<name>?motherduck_token=...``, MotherDuck's documented form), which belongs in the
    ``motherduck_token`` environment variable and not in a contract. Any other URL is refused.
    A file the contract names is confined to the project's workspace (:class:`DuckDBSite`); with
    no ``site`` (the caller does not say where dbt runs) and in a container, a path is kept as
    written.
    """
    if not value:
        return _default_duckdb_path(build, site)
    text = str(value)
    _refuse_credentials_in_path(build, field, str(written), text)
    if _JINJA_RE.search(text):
        raise _refuse_jinja(build, field, resolved=False)
    if _MEMORY_RE.fullmatch(text):
        return text
    scheme = _SCHEME_RE.match(text)
    if scheme:
        if scheme.group(0)[:-1].lower() in ("md", "motherduck"):
            if _MOTHERDUCK_RE.fullmatch(text):
                return text
            raise _duckdb_error(
                build,
                field,
                "gives its MotherDuck database more than a name",
                "A MotherDuck connection string can carry options, among them the token, so a "
                "contract that writes one commits a credential and chooses how it is sent.",
                "Write md:<database> and export motherduck_token in the environment that runs "
                "the build.",
            )
        raise _duckdb_error(
            build,
            field,
            "names its DuckDB database by URL or extension prefix",
            "The database dbt writes is a file inside the project, ':memory:' or a MotherDuck "
            "database (md:<name>). Another 'name:' prefix is a URL (s3://...) or an extension "
            "(sqlite:x.db opens x.db from the working directory), which would reach storage the "
            "contract chooses.",
            _DUCKDB_KEEP_INSIDE,
        )
    _refuse_backslash(build, field, text)
    if site is None or site.in_container():
        return text
    return _host_duckdb_file(build, field, text, site)


def _env_reference(name: str, *, default: Optional[str] = None) -> str:
    """dbt's reference to the environment variable ``name`` (``{{ env_var('NAME') }}``), so the
    secret it holds is read by dbt when it runs and never written into the generated profile.

    dbt runs in this process's environment (the local subprocess inherits it, and a container
    gets every ``SNOWFLAKE_``, ``REDSHIFT_``, ``DATABRICKS_`` and ``PG*`` variable by name), so it
    reads the value the profile used to copy. ``default`` is what an unset variable reads as.
    """
    if default is None:
        return GeneratedJinja("{{ env_var('" + name + "') }}")
    return GeneratedJinja("{{ env_var('" + name + "', '" + default + "') }}")


def _snowflake_sign_in(build: Mapping[str, Any], site: Optional[DuckDBSite]) -> Dict[str, str]:
    """The sign-in fields of a generated Snowflake profile, each secret by reference.

    One method, as the provider's own connection chooses it
    (``providers/snowflake/util/config.py::get_connection_params``): a workload identity, a key
    pair (the key file ``SNOWFLAKE_PRIVATE_KEY_PATH`` names), an OAuth token, another
    authenticator (with the password when one is set), a password. When dbt runs in a
    container, the key file on this machine is not there: the same key is named by its text in
    ``SNOWFLAKE_PRIVATE_KEY`` (PEM, or base64 of the DER key), and a key file without it is
    refused with what to set. A key pair needs no ``authenticator`` (``SNOWFLAKE_JWT``): the
    connector signs in with the key it is given, and so does the provider. A blank variable is
    unset.
    """
    authenticator = _set("SNOWFLAKE_AUTHENTICATOR")
    if authenticator.upper() == "WORKLOAD_IDENTITY":
        return _snowflake_workload_identity()
    if _set("SNOWFLAKE_PRIVATE_KEY_PATH"):
        return _snowflake_key_pair(build, site)
    if _set("SNOWFLAKE_OAUTH_TOKEN"):
        return {"authenticator": "oauth", "token": _env_reference("SNOWFLAKE_OAUTH_TOKEN")}
    fields: Dict[str, str] = {}
    if authenticator and authenticator.lower() != "snowflake":
        fields["authenticator"] = authenticator
    if _set("SNOWFLAKE_PASSWORD"):
        fields["password"] = _env_reference("SNOWFLAKE_PASSWORD")
    return fields


def _snowflake_workload_identity() -> Dict[str, str]:
    """A workload identity sign-in: no secret, the provider named when one is set."""
    fields = {"authenticator": "workload_identity"}
    provider = _set("SNOWFLAKE_WORKLOAD_IDENTITY_PROVIDER")
    if provider:
        fields["workload_identity_provider"] = provider
    return fields


def _snowflake_key_pair(build: Mapping[str, Any], site: Optional[DuckDBSite]) -> Dict[str, str]:
    """A key-pair sign-in with the key file ``SNOWFLAKE_PRIVATE_KEY_PATH`` names, or in a
    container, where that file is not, the same key by its text."""
    fields: Dict[str, str] = {}
    if site is not None and site.in_container():
        if not _set("SNOWFLAKE_PRIVATE_KEY"):
            raise _key_file_not_in_the_container(build)
        # the same key, by its text, which reaches the container as a variable
        fields["private_key"] = _env_reference("SNOWFLAKE_PRIVATE_KEY")
    else:
        # a path, not a secret: dbt reads the key from the file
        fields["private_key_path"] = _set("SNOWFLAKE_PRIVATE_KEY_PATH")
    if _set("SNOWFLAKE_PRIVATE_KEY_PASSPHRASE"):
        fields["private_key_passphrase"] = _env_reference("SNOWFLAKE_PRIVATE_KEY_PASSPHRASE")
    return fields


def _set(name: str) -> str:
    """The environment's value of ``name`` with surrounding spaces taken off; a blank one is unset."""
    return (os.getenv(name) or "").strip()


def _key_file_not_in_the_container(build: Mapping[str, Any]) -> DbtProfileError:
    """The refusal for a Snowflake key file when dbt runs in a container: the container gets the
    environment by name, not this machine's files."""
    return DbtProfileError(
        what=(
            f"build '{build.get('id', 'unknown')}' signs in to Snowflake with the key file "
            "SNOWFLAKE_PRIVATE_KEY_PATH names, and dbt runs in a container"
        ),
        why=(
            "No dbt with the Snowflake adapter answered on this machine, so dbt runs in a "
            "container, which receives the environment by name but not the files of this "
            "machine: the key file is not there."
        ),
        fix=(
            "Set SNOWFLAKE_PRIVATE_KEY to the key's text (PEM, or base64 of the DER key); it "
            "reaches the container as a variable and the profile names it, never writes it. Or "
            "install dbt-snowflake here (pip install dbt-snowflake) so dbt runs on this machine."
        ),
        doc=doc_url(),
        extras={"variable": "SNOWFLAKE_PRIVATE_KEY_PATH"},
    )


def _build_generated_dbt_profile(
    build: Dict[str, Any],
    project_config: Dict[str, Any],
    *,
    site: Optional[DuckDBSite] = None,
    contract: Optional[Mapping[str, Any]] = None,
    snowflake: Optional[Mapping[str, str]] = None,
) -> Optional[Dict[str, Any]]:
    """The profile for ``build``'s platform, credentials from the environment.

    Raises :class:`DbtProfileError` for a contract value that would choose where
    an environment credential goes, or what dbt evaluates around it. A DuckDB profile
    needs ``site`` to give its database a place (:class:`DuckDBSite`), and creates the
    directory the file goes in.

    dbt renders every string of a profile as Jinja, so what the contract chose (and what a
    variable it names holds) is written as the text it is: :func:`inert` writes a string with
    ``{{``, ``{%`` or ``{#`` in it as a Jinja literal of itself, which dbt renders back to the same
    text, and leaves every other string as written. The only Jinja the profile keeps is what forge
    built from literals (:class:`GeneratedJinja`): its references to the environment
    (:func:`_env_reference`) and a Databricks catalog or schema that is exactly
    ``{{ env_var('NAME') }}`` (:func:`_databricks_name`). dbt also reads a variable out of text
    written in its secret marker, with no Jinja at all (:data:`_SECRET_PREFIX`), so a value that
    holds it is refused.
    """
    profile = _profile_for_runtime(
        build, project_config, site=site, contract=contract, snowflake=snowflake
    )
    if profile is None:
        return None
    text: Dict[str, Any] = inert(profile)
    _refuse_secret_text(build, text)
    return text


def _projects_of_the_tables(build: Mapping[str, Any], contract: Mapping[str, Any]) -> List[str]:
    """The projects OpenTofu creates this build's BigQuery tables and views in. A binding without
    a project takes the environment's."""
    from_env = next((os.environ[name] for name in TOFU_PROJECT_ENV if os.environ.get(name)), None)
    projects = set()
    for table in tables_of_the_build(contract, build):
        written = table.get("project")
        project = render_contract(written) if written else from_env
        if project:
            projects.add(str(project))
    return sorted(projects)


def _bigquery_project(
    build: Dict[str, Any], resources: "_ProfileFields", contract: Mapping[str, Any]
) -> str:
    """The project dbt builds in: the build's own, else the one its tables are in, else what the
    environment names."""
    named = resources.get("project")
    if named:
        return str(named)
    projects = _projects_of_the_tables(build, contract)
    if len(projects) == 1:
        return projects[0]
    project = project_from_env() or os.getenv("GCP_PROJECT")
    if project:
        return project
    raise DbtProfileError(
        what=(
            f"build '{build.get('id', 'unknown')}': "
            + (
                f"its BigQuery tables are in several projects ({', '.join(projects)})"
                if projects
                else "nothing names the BigQuery project for dbt"
            )
        ),
        why="dbt runs in one project, and the project of your credentials is not used.",
        fix=(
            "Set execution.runtime.resources.project on the build"
            + ("" if projects else ", binding.location.project on the contract's exposes")
            + f", or one of {', '.join((*PROJECT_ENV, 'GCP_PROJECT'))}."
        ),
        doc=doc_url(),
    )


def _bigquery_location(
    build: Dict[str, Any], resources: "_ProfileFields", contract: Mapping[str, Any]
) -> str:
    """The location dbt runs its jobs in, and creates a dataset in: the build's own, else the one
    the module of ``fluid apply`` gives the datasets of its tables, else ``GCP_REGION``."""
    named = bigquery_location(resources)
    if named and named.by_build:
        return str(named.region)
    datasets = datasets_of_the_build(contract, build, lambda written: str(render_contract(written)))
    try:
        found = location_of(datasets)
    except SeveralLocations as several:
        raise DbtProfileError(
            what=f"build '{build.get('id', 'unknown')}': {several.what}",
            why="dbt runs in one location, and BigQuery reads a dataset from its own only.",
            fix=f"{several.fix} Or set execution.runtime.resources.location on the build.",
            doc=doc_url(),
        ) from None
    location = found or (str(named.region) if named else DEFAULT_LOCATION)
    unsure = [each.name for each in datasets if not (each.created or each.region)]
    if unsure:
        LOG.warning(
            "dbt_bigquery_location: build=%s: no binding names the region of dataset %s, which "
            "is shared and not created here. dbt runs in %s. Set binding.location.region.",
            build.get("id", "unknown"),
            ", ".join(unsure),
            location,
        )
    elif datasets and not found and location.lower() != DEFAULT_LOCATION.lower():
        LOG.warning(
            "dbt_bigquery_location: build=%s: no binding of its tables names a region, so forge "
            "creates their dataset in %s, and dbt runs in %s, which %s names. Set "
            "binding.location.region.",
            build.get("id", "unknown"),
            DEFAULT_LOCATION,
            location,
            GCP_REGION_ENV,
        )
    return location


def bigquery_of_the_run(build: Dict[str, Any], contract: Mapping[str, Any], field: str) -> str:
    """The ``project`` or the ``location`` for a run whose profiles.yml forge does not write. The
    contract may write a variable as ``${NAME}`` or as dbt's ``env_var`` too: ``fluid generate``
    turns both into a call in that file, so both are read here."""
    from fluid_build.engines.dbt.profiles import filled_in

    runtime = (build.get("execution") or {}).get("runtime") or {}
    written = {field: (runtime.get("resources") or {}).get(field)}
    resources = _ProfileFields(build, "execution.runtime.resources", written, ())
    choose = {"project": _bigquery_project, "location": _bigquery_location}[field]
    value = choose(build, resources, contract)
    read = filled_in(value)
    if read:
        return read
    raise DbtProfileError(
        what=(
            f"build '{build.get('id', 'unknown')}': the BigQuery {field} {value!r} reads an "
            "environment variable that is not set"
        ),
        why=f"dbt would build in the {field} that the profiles.yml was generated with.",
        fix=f"Set the variable, or name the {field} in execution.runtime.resources.{field}.",
        doc=doc_url(),
    )


def _profile_for_runtime(
    build: Dict[str, Any],
    project_config: Dict[str, Any],
    *,
    site: Optional[DuckDBSite] = None,
    contract: Optional[Mapping[str, Any]] = None,
    snowflake: Optional[Mapping[str, str]] = None,
) -> Optional[Dict[str, Any]]:
    """The profile of :func:`_build_generated_dbt_profile`, before its strings are made text."""
    execution = build.get("execution") or {}
    runtime = execution.get("runtime") or {}
    platform = str(runtime.get("platform", "local")).strip().lower()
    raw_resources = runtime.get("resources") or {}
    resources = _ProfileFields(
        build,
        "execution.runtime.resources",
        raw_resources,
        _GUARDED_FIELDS.get(platform, ()),
    )
    props = _ProfileFields(build, "build.properties", build.get("properties") or {}, ("path",))
    profile_name = _resolve_dbt_profile_name(props, project_config)
    target_name = _resolve_dbt_target_name(props)
    from fluid_build.engines.dbt._glue_text import targets_glue

    if targets_glue(build):
        # A dbt-glue engine on another platform gets that platform's profile, but its
        # values are what a glue target written in its place would carry.
        _refuse_glue_text(resources)

    if platform == "snowflake":
        output: Dict[str, Any] = {
            "type": "snowflake",
            "account": os.getenv("SNOWFLAKE_ACCOUNT", ""),
            "user": os.getenv("SNOWFLAKE_USER", ""),
            "database": resources.get("database") or os.getenv("SNOWFLAKE_DATABASE", ""),
            "warehouse": resources.get("warehouse") or os.getenv("SNOWFLAKE_WAREHOUSE", ""),
            "schema": resources.get("schema") or os.getenv("SNOWFLAKE_FLUID_SCHEMA", "PUBLIC"),
            "threads": int(resources.get("threads") or props.get("threads") or 4),
        }

        role = resources.get("role") or os.getenv("SNOWFLAKE_ROLE")
        if role:
            output["role"] = role

        output.update(snowflake or {})
        output.update(_snowflake_sign_in(build, site))
        return {profile_name: {"target": target_name, "outputs": {target_name: output}}}

    if platform in {"gcp", "bigquery"}:
        output = {
            "type": "bigquery",
            "project": _bigquery_project(build, resources, contract or {}),
            "dataset": resources.get("dataset") or "analytics",
            "threads": int(resources.get("threads") or props.get("threads") or 4),
            "location": _bigquery_location(build, resources, contract or {}),
        }

        # Auth method precedence: inline JSON > keyfile path > oauth (ADC).
        keyfile_json_raw = os.getenv("GCP_SERVICE_ACCOUNT_JSON") or os.getenv(
            "GOOGLE_SERVICE_ACCOUNT_JSON"
        )
        keyfile_path = os.getenv("GOOGLE_APPLICATION_CREDENTIALS") or os.getenv("GCP_KEYFILE")
        if keyfile_json_raw:
            try:
                output["method"] = "service-account-json"
                output["keyfile_json"] = json.loads(keyfile_json_raw)
            except json.JSONDecodeError:
                # Fall back to oauth rather than emitting a malformed profile.
                output["method"] = "oauth"
        elif keyfile_path:
            output["method"] = "service-account"
            output["keyfile"] = keyfile_path
        else:
            output["method"] = "oauth"

        impersonate = os.getenv("GCP_IMPERSONATE_SERVICE_ACCOUNT") or os.getenv(
            "GOOGLE_IMPERSONATE_SERVICE_ACCOUNT"
        )
        if impersonate:
            output["impersonate_service_account"] = impersonate

        return {profile_name: {"target": target_name, "outputs": {target_name: output}}}

    if platform in {"athena", "aws-athena"}:
        # dbt-athena-community. Iceberg materialization is *per-model* config
        # (``{{ config(materialized='table', table_type='iceberg') }}``) and
        # stays out of the profile entirely. ``database`` defaults to the
        # AWS-default Glue catalog; ``schema`` is the data product's Glue
        # database (the mesh interface). Credentials follow the boto3 chain
        # — set ``AWS_PROFILE`` or attach an instance role.
        output: Dict[str, Any] = {
            "type": "athena",
            "s3_staging_dir": (
                resources.get("s3_staging_dir")
                or props.get("s3_staging_dir")
                or os.getenv("ATHENA_S3_STAGING_DIR")
                or os.getenv("S3_STAGING_DIR")
                or ""
            ),
            "region_name": found.region if (found := athena_region(resources)) else "",
            "database": resources.get("database") or "awsdatacatalog",
            "schema": resources.get("schema") or resources.get("glue_database") or "default",
            "threads": int(resources.get("threads") or props.get("threads") or 4),
        }
        # Iceberg writes need a separate data prefix from the staging dir.
        data_dir = (
            resources.get("s3_data_dir")
            or props.get("s3_data_dir")
            or os.getenv("ATHENA_S3_DATA_DIR")
            or os.getenv("S3_DATA_DIR")
        )
        if data_dir:
            output["s3_data_dir"] = data_dir
        # boto3 resolves credentials; ``aws_profile_name`` is the cleanest
        # explicit path. Instance roles / IRSA need no profile key.
        aws_profile = os.getenv("AWS_PROFILE") or resources.get("aws_profile_name")
        if aws_profile:
            output["aws_profile_name"] = aws_profile
        work_group = resources.get("work_group") or os.getenv("ATHENA_WORK_GROUP")
        if work_group:
            output["work_group"] = work_group
        return {profile_name: {"target": target_name, "outputs": {target_name: output}}}

    if platform in {"glue", "aws-glue"}:
        # dbt-glue (aws-samples). Workers / worker_type follow the canonical
        # ``sample_profiles.yml``. ``session_provisioning_timeout_in_seconds``
        # is bumped to 240 — the upstream default of 20 is too low for cold
        # interactive sessions.
        output = {
            "type": "glue",
            "role_arn": (
                resources.get("role_arn")
                or os.getenv("GLUE_ROLE_ARN")
                or os.getenv("AWS_GLUE_ROLE_ARN")
                or ""
            ),
            "region": found.region if (found := glue_region(resources)) else "",
            "workers": int(resources.get("workers") or props.get("workers") or 5),
            "worker_type": str(resources.get("worker_type") or props.get("worker_type") or "G.1X"),
            "schema": resources.get("schema") or resources.get("glue_database") or "default",
            "session_provisioning_timeout_in_seconds": int(
                resources.get("session_provisioning_timeout_in_seconds")
                or props.get("session_provisioning_timeout_in_seconds")
                or 240
            ),
            "threads": int(resources.get("threads") or props.get("threads") or 4),
        }
        if resources.get("glue_version"):
            output["glue_version"] = str(resources["glue_version"])
        if resources.get("location"):
            output["location"] = str(resources["location"])
        return {profile_name: {"target": target_name, "outputs": {target_name: output}}}

    if platform in {"aws", "redshift"}:
        _refuse_contract_host(build, raw_resources, "redshift")
        cluster_id = resources.get("cluster_id") or os.getenv("REDSHIFT_CLUSTER_ID")
        iam_profile = os.getenv("REDSHIFT_IAM_PROFILE") or os.getenv("AWS_PROFILE")
        # Redshift Serverless: contract carries a workgroup (and optionally
        # a namespace) instead of a provisioned cluster_id. dbt-redshift
        # 1.9+ talks to Serverless via ``method: iam`` +
        # ``is_serverless: true`` + ``serverless_work_group`` — no static
        # admin password needed; AWS_PROFILE-based IAM auth resolves
        # temporary creds via ``redshift-serverless:GetCredentials``.
        workgroup = redshift_workgroup(resources)
        use_iam = redshift_uses_iam(resources)

        output = {
            "type": "redshift",
            "host": os.getenv("REDSHIFT_HOST", ""),
            "user": resources.get("user") or os.getenv("REDSHIFT_USER", ""),
            "port": int(resources.get("port") or os.getenv("REDSHIFT_PORT") or 5439),
            "dbname": resources.get("database") or os.getenv("REDSHIFT_DATABASE", ""),
            "schema": resources.get("schema") or "public",
            "threads": int(resources.get("threads") or props.get("threads") or 4),
            # Retry the initial connection: when forge-cli's amend-and-build
            # provisions a fresh Redshift Serverless workgroup and then
            # dispatches the dbt build in one go, the workgroup is
            # AVAILABLE in the AWS API but its VPC-internal DNS entry
            # can take ~10-60 s to propagate. The default ``retries: 1``
            # gives up before propagation finishes; ``5`` is enough
            # in practice without dragging out genuinely broken setups.
            "retries": int(
                resources.get("retries")
                or props.get("retries")
                or os.getenv("REDSHIFT_RETRIES")
                or 5
            ),
            "connect_timeout": int(
                resources.get("connect_timeout") or props.get("connect_timeout") or 60
            ),
        }

        if use_iam:
            output["method"] = "iam"
            if iam_profile:
                output["iam_profile"] = iam_profile
            found = redshift_region(resources)
            region = found.region if found else None
            if region:
                output["region"] = region
            if workgroup:
                # Serverless: dbt-redshift's ``__base_kwargs`` passes
                # ``host`` straight through to ``redshift_connector``,
                # which then parses the host string for serverless
                # detection (``is_serverless_host`` flag set by
                # ``"redshift-serverless" in host``). An empty host
                # breaks that detection and the connect raises
                # ``gaierror`` even when ``is_serverless: true`` is set
                # in the profile. So derive the canonical endpoint
                # hostname here when we have everything needed
                # (workgroup + acct + region) and REDSHIFT_HOST is unset.
                output["is_serverless"] = True
                output["serverless_work_group"] = str(workgroup)
                acct = (
                    resources.get("account_id")
                    or resources.get("serverless_acct_id")
                    or os.getenv("AWS_ACCOUNT_ID")
                )
                if acct:
                    output["serverless_acct_id"] = str(acct)
                if not output["host"] and acct and region:
                    output["host"] = (
                        f"{workgroup}.{acct}.{region}" ".redshift-serverless.amazonaws.com"
                    )
                # Serverless has no cluster_id; clear any stale value.
                output.pop("cluster_id", None)
            elif cluster_id:
                output["cluster_id"] = cluster_id
        else:
            output["password"] = _env_reference("REDSHIFT_PASSWORD", default="")

        return {profile_name: {"target": target_name, "outputs": {target_name: output}}}

    if platform in {"postgres", "postgresql"}:
        _refuse_contract_host(build, raw_resources, "postgres")
        output = {
            "type": "postgres",
            "host": os.getenv("PGHOST", ""),
            "user": resources.get("user") or os.getenv("PGUSER", ""),
            "password": _env_reference("PGPASSWORD", default=""),
            "port": int(resources.get("port") or os.getenv("PGPORT") or 5432),
            "dbname": resources.get("database") or os.getenv("PGDATABASE", ""),
            "schema": resources.get("schema") or "public",
            "threads": int(resources.get("threads") or props.get("threads") or 4),
        }
        sslmode = resources.get("sslmode") or os.getenv("PGSSLMODE")
        if sslmode:
            output["sslmode"] = sslmode
        return {profile_name: {"target": target_name, "outputs": {target_name: output}}}

    if platform == "databricks":
        _refuse_contract_host(build, raw_resources, "databricks")
        catalog = _databricks_name(build, raw_resources, resources, "catalog")
        schema = _databricks_name(build, raw_resources, resources, "schema")
        output = {
            "type": "databricks",
            "host": os.getenv("DATABRICKS_HOST", ""),
            "http_path": resources.get("http_path") or os.getenv("DATABRICKS_HTTP_PATH", ""),
            "token": _env_reference("DATABRICKS_TOKEN", default=""),
            "catalog": catalog or os.getenv("DATABRICKS_CATALOG", ""),
            "schema": schema or os.getenv("DATABRICKS_SCHEMA", "default"),
            "threads": int(resources.get("threads") or props.get("threads") or 4),
        }
        return {profile_name: {"target": target_name, "outputs": {target_name: output}}}

    if platform in {"duckdb", "local"}:
        output = _duckdb_output(build, raw_resources, resources, props, site)
        return {profile_name: {"target": target_name, "outputs": {target_name: output}}}

    return None


def _writes_databricks_output(profile: Mapping[str, Any]) -> bool:
    """Whether the generated ``profile`` has a Databricks output."""
    return any(
        isinstance(output, Mapping) and output.get("type") == "databricks"
        for entry in profile.values()
        if isinstance(entry, Mapping)
        for output in (entry.get("outputs") or {}).values()
    )


def _refuse_databricks_auth(build: Dict[str, Any]) -> None:
    """Refuse to write a Databricks profile this environment may not sign in with as
    ``fluid apply`` would (``iac/providers/databricks_auth.py::resolve_workspace_auth``).

    The profile sends ``DATABRICKS_TOKEN`` to ``DATABRICKS_HOST``, and dbt-databricks signs
    in through databricks-sdk, which fills every setting the profile leaves unset from the
    environment: the ``auth_type`` and CLI path of the profile ``DATABRICKS_CONFIG_PROFILE``
    names too. So a profile named next to the token is refused as ambiguous, by variable
    name, before the profile is written and dbt starts.
    """
    from fluid_build.iac.base import UnsupportedBindingError
    from fluid_build.iac.providers.databricks_auth import resolve_workspace_auth

    try:
        resolve_workspace_auth(os.environ)
    except UnsupportedBindingError as exc:
        raise DbtProfileError(
            what=(
                f"build '{build.get('id', 'unknown')}' cannot sign in to Databricks with this "
                f"environment ({exc.kind})"
            ),
            why=str(exc),
            fix=" ".join(exc.remediation),
            doc=doc_url(),
            extras={"kind": exc.kind},
        ) from None


def _create_temp_dbt_profiles_dir(
    build: Dict[str, Any],
    project_config: Dict[str, Any],
    *,
    site: Optional[DuckDBSite] = None,
    contract: Optional[Mapping[str, Any]] = None,
    snowflake: Optional[Mapping[str, str]] = None,
) -> Tuple[Optional[Path], Optional["tempfile.TemporaryDirectory[str]"]]:
    generated_profile = _build_generated_dbt_profile(
        build, project_config, site=site, contract=contract, snowflake=snowflake
    )
    if not generated_profile:
        return None, None
    if _writes_databricks_output(generated_profile):
        _refuse_databricks_auth(build)

    temp_dir = tempfile.TemporaryDirectory(prefix="fluid-dbt-profiles-")
    profiles_path = Path(temp_dir.name) / "profiles.yml"
    profiles_path.write_text(
        yaml.safe_dump(
            generated_profile,
            default_flow_style=False,
            sort_keys=False,
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    # The profile names its secrets by reference (``env_var``), but a key path and the
    # account still say where to sign in. The tempdir is 0o700 by default, and the file
    # inherits the process umask: force 0o600 so another local user cannot read it while
    # the run lasts.
    try:
        os.chmod(profiles_path, 0o600)
    except OSError:
        pass
    return Path(temp_dir.name), temp_dir


def resolve_dbt_profiles_dir(
    build: Dict[str, Any],
    project_dir: Path,
    project_config: Dict[str, Any],
    *,
    contract_dir: Optional[Path] = None,
    run: DbtRun = DbtRun(),
) -> Tuple[Optional[Path], Optional["tempfile.TemporaryDirectory[str]"]]:
    """The directory whose ``profiles.yml`` dbt reads for *build*, and the
    temporary directory to clean up when forge wrote the profile itself.

    In order: the build's ``properties.profiles_dir`` (no schema has it, so
    only a caller that runs builds without schema validation passes one), the
    operator's ``DBT_PROFILES_DIR`` (a project dotenv file cannot set it:
    ``credentials/protected_env.py``), a ``profiles.yml`` in the dbt project's
    ``config/dbt/`` or root, else a profile forge writes. With none of those,
    dbt reads a ``profiles.yml`` in its working directory, the contract's
    directory, else the operator's ``~/.dbt``. A profile names the host dbt
    connects to and the credentials it sends there, so every profile location
    the project supplies must resolve inside the project
    (:func:`_refuse_profile_outside_the_project`). A relative ``profiles_dir``
    is read from the contract's directory, where dbt runs. The hosts in a profile
    the project supplies are judged too (:mod:`._profile_hosts`).

    A profile forge writes with a DuckDB database also gets the place that database lives
    (:class:`DuckDBSite`, from ``run``).
    """
    props = build.get("properties") or {}
    base = contract_dir if contract_dir is not None else project_dir
    workspace = _profile_workspace(base, build)
    written = props.get("profiles_dir")
    if written:
        chosen = base / Path(str(written)).expanduser()
        _refuse_profile_outside_the_project(
            build, chosen, workspace, "build.properties.profiles_dir"
        )
        _refuse_profile_outside_the_project(
            build, chosen / "profiles.yml", workspace, "profiles.yml"
        )
        _check_hosts(build, chosen, project_config)
        return chosen.resolve(), None
    operator = os.getenv("DBT_PROFILES_DIR")
    if operator:
        return Path(operator).expanduser(), None

    embedded_candidates = [project_dir / "config" / "dbt", project_dir]
    for candidate in embedded_candidates:
        if _present(candidate / "profiles.yml"):
            _refuse_profile_outside_the_project(
                build, candidate / "profiles.yml", workspace, "profiles.yml"
            )
            _check_hosts(build, candidate, project_config)
            return candidate, None

    site = DuckDBSite(project_dir, base, workspace, run.in_container, run.prepare)
    generated = _create_temp_dbt_profiles_dir(
        build, project_config, site=site, contract=run.contract, snowflake=run.snowflake
    )
    if generated[0] is None:
        # No --profiles-dir: dbt reads profiles.yml from its working directory.
        _refuse_profile_outside_the_project(build, base / "profiles.yml", workspace, "profiles.yml")
        _check_hosts(build, base, project_config)
    return generated


def _check_hosts(build: Mapping[str, Any], folder: Path, project_config: Dict[str, Any]) -> None:
    """Judge the hosts of the project's own ``profiles.yml`` in ``folder``, if there is one."""
    props = build.get("properties") or {}
    target = props.get("target") or os.getenv("DBT_TARGET")
    check_profile_hosts(
        build,
        folder / "profiles.yml",
        _resolve_dbt_profile_name(props, project_config),
        str(target) if target else None,
    )


#: What a lookup reports for an entry that is not there, as ``Path.exists()``
#: read it up to Python 3.13. Any other error, such as an unreadable
#: directory above the entry, counts as there.
_NOT_THERE = frozenset({errno.ENOENT, errno.ENOTDIR, errno.EBADF, errno.ELOOP})


def _present(path: Path, *, follow_links: bool = True) -> bool:
    """Whether a ``profiles.yml`` is there for dbt, counting one that cannot be
    looked at (a directory above it is unreadable) as there: dbt then reports
    what it cannot read.

    ``Path.exists()`` raised for an unreadable directory up to Python 3.13 and
    returns False from 3.14 on, so the entry is looked up directly. With
    ``follow_links=False`` a link counts whether or not its target exists.
    """
    try:
        if follow_links:
            os.stat(path)
        else:
            os.lstat(path)
    except OSError as exc:
        return exc.errno not in _NOT_THERE
    return True


def _profile_workspace(base: Path, build: Mapping[str, Any]) -> Path:
    """Where a profile the project supplies may sit: the dbt project's own
    workspace (``_path_safety.workspace_root_of``), except that a repository
    holding the operator's home directory (a dotfiles repository) does not
    count, so a hybrid-reference build cannot reach ``~/.dbt`` through it: the
    nearest repository around the contract stands in when it does not hold the
    home directory, else the contract's directory.
    """
    root = workspace_root_of(base, build)
    if root == base:
        return root
    try:
        home = Path.home()
    except (RuntimeError, OSError, KeyError):
        return base
    if not is_inside(home, root):
        return root
    inner = repo_root_of(base)
    return inner if inner is not None and not is_inside(home, inner) else base


_PROFILE_FIXES = {
    "profiles.yml": (
        "Keep profiles.yml inside the project as a file of its own, not a link to one "
        "elsewhere, or export DBT_PROFILES_DIR in the shell or CI environment that runs "
        "the build to use a profile kept outside it."
    ),
    "build.properties.profiles_dir": (
        "Keep profiles.yml inside the project (in config/dbt/ or next to "
        "dbt_project.yml), or remove build.properties.profiles_dir and export "
        "DBT_PROFILES_DIR in the shell or CI environment that runs the build."
    ),
}


def _refuse_profile_outside_the_project(
    build: Mapping[str, Any], path: Path, workspace: Path, field: str
) -> None:
    """Refuse a profile location the project supplied that resolves outside it.

    The workspace comes from :func:`_profile_workspace`. Symlinks are followed,
    so a committed link to ``~/.dbt/profiles.yml`` is outside. A
    ``profiles.yml`` that does not exist is left to dbt to report; one that
    cannot be looked at (an unreadable directory) is judged by its path. The
    message names the field, never the path.
    """
    if field == "profiles.yml" and not _present(path, follow_links=False):
        return
    if is_inside(path, workspace):
        return
    raise DbtProfileError(
        what=(
            f"build '{build.get('id', 'unknown')}' reads its dbt profile from outside the "
            f"project ({field})"
        ),
        why=(
            "A dbt profile chooses the host dbt connects to and the credentials it sends "
            "there, so a profile outside the project or bundle is not the project's to choose."
        ),
        fix=_PROFILE_FIXES[field],
        doc=doc_url(),
        extras={"field": field},
    )
