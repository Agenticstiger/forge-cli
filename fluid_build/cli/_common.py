# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import copy
import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Union

# ``CLIError`` and the contract loader moved to the tier-0 shared leaf
# :mod:`fluid_build._contract_loader` so ``fluid_build.build_runners`` can load
# contracts and raise ``CLIError`` without inducing a ``build_runners → cli``
# edge (enforced by the ``[tool.importlinter]`` contracts). They are re-exported
# here so the many ``from ._common import CLIError, load_contract_with_overlay``
# sites across the CLI (and a couple of tests) keep working unchanged. ``F401``
# is globally ignored precisely because the codebase leans on re-export shims
# like this one.
from fluid_build._contract_loader import (
    _FIELD_ALIASES,
    CLIError,
    _imp,
    _is_bundle_path,
    _load_contract_from_bundle,
    _normalize_contract_aliases,
    _normalize_singular_build_key,
    load_contract_with_overlay,
    resolve_contract_env_templates,
)


def auto_find_contract(args: Any) -> bool:
    """Auto-find ``contract.fluid.yaml`` in CWD when ``args.contract`` is empty.

    UX hardening pass — every command that takes a positional ``contract``
    should accept the bare ``fluid <verb>`` invocation when CWD has a
    single contract. ``validate`` already does this; this helper makes
    the same behaviour available to ``bundle`` / ``plan`` / ``apply``
    / ``policy-apply`` / ``publish`` so the user doesn't have to type
    ``contract.fluid.yaml`` four times for one workflow.

    Mutates ``args.contract`` in place when a CWD contract is found.
    Returns ``True`` if it filled the slot, ``False`` if there was no
    contract to find (caller raises the canonical "contract required"
    error). Idempotent: a non-empty ``args.contract`` is left alone.

    SECURITY (S-014): rejects symlinks. ``Path.is_file()`` follows
    symlinks by default, so a malicious actor with write access to
    CWD could plant a symlink ``contract.fluid.yaml`` pointing at an
    out-of-tree file (``/etc/passwd``, ``../../../sensitive.yaml``)
    and have a subsequent ``fluid <verb>`` operate on that target.
    The auto-find path explicitly skips symlinks; the operator can
    still pass an explicit symlinked path via the positional arg if
    they really want one — that's an intentional choice, not an
    auto-resolution.
    """
    if getattr(args, "contract", None):
        return True
    cwd_contract = Path.cwd() / "contract.fluid.yaml"
    # Reject symlinks to prevent TOCTOU symlink-swap attacks on the
    # auto-find path. Operators who need symlinked contracts pass an
    # explicit path on the command line.
    if cwd_contract.is_symlink():
        return False
    if cwd_contract.is_file():
        args.contract = str(cwd_contract)
        return True
    return False


def load_yaml_json(path: Path) -> Any:
    """Load a YAML or JSON file by suffix. Single source of truth for the
    ``if .yaml then yaml.safe_load else json.load`` pattern that was
    previously duplicated across ``cli/opds.py``, ``cli/odcs.py``, and
    ``forge/core/artifact_fanout.py``.

    YAML goes through :func:`fluid_build.util.safe_yaml.load_yaml_safe`: the
    files it reads (ODCS contracts for ``fluid odcs``) come from other teams,
    so one over its caps raises ``UnsafeYamlError``.
    """
    import json as _json

    from fluid_build.util.safe_yaml import load_yaml_safe

    with open(path, encoding="utf-8") as f:
        if path.suffix.lower() in (".yaml", ".yml"):
            return load_yaml_safe(f)
        return _json.load(f)


_APPLY_RESOLVE_PURPOSE = (
    "The resolved contract is written to main.tf.json, to the OpenTofu state, and to the "
    "Snowflake table COMMENT"
)


def resolve_env_templates_in_contract(
    contract: Any,
    *,
    purpose: Optional[str] = None,
    unset: str = "error",
    stage: Optional[str] = None,
) -> Any:
    """Recursively resolve ``{{ env.VAR }}`` placeholders throughout a contract.

    Walks dicts and lists and renders every string through the one resolver,
    :func:`fluid_build.util.env_templates.render_contract`. A variable that is
    unset or empty is an error: :class:`~fluid_build.util.env_templates.EnvTemplateError`
    names every such variable and the fields that write it, so a contract never
    deploys with a bucket called ``{{ env.S3_BUCKET }}`` or a path missing its first
    half. ``unset="defer"`` is the named escape for a stage that leaves the
    placeholder for a later one (see that module for the sites that do).

    The OpenTofu emit path (``fluid apply`` / ``fluid generate iac``) reads
    the contract's ``exposes[]`` data-plane directly, so env templates must
    be resolved before the contract reaches the emitter — otherwise a literal
    ``{{ env.SNOWFLAKE_DATABASE }}`` lands in the ``.tf.json``.

    **Credential-shaped placeholders are NOT resolved.** A resolved contract
    on this path is serialized into ``main.tf.json``, into the OpenTofu state
    file, and (Snowflake) into the table ``COMMENT``, which every role with
    schema access can read via ``SHOW TABLES`` / ``INFORMATION_SCHEMA`` /
    Snowsight. So ``{{ env.MY_DB_PASSWORD }}`` written into a free-text field
    used to publish that password verbatim to all three sinks. A placeholder
    whose *name* looks like a credential is therefore left literal and a
    warning is emitted once per variable. It is not "missing": policy refuses
    it, the same rule the publish path applies. Real credentials reach the
    provider through its own environment variables, never through contract text.

    ``purpose`` names where this caller's resolved contract goes, for the warning; the
    default is the OpenTofu emit path's sinks (``fluid plan`` passes its own). ``stage``
    names the command, for the error.
    """
    from fluid_build.iac.published_texts import published_texts
    from fluid_build.util.env_templates import remember_filled, render_contract

    rendered = _render_keeping_job_vars(
        render_contract,
        contract,
        unset=unset,
        refusal=(
            "Refusing to resolve sensitive-looking env placeholder "
            "'{{ env.%s }}' in contract body; leaving it literal. "
            + (purpose or _APPLY_RESOLVE_PURPOSE).replace("%", "%%")
            + " \u2014 a credential must not ride along. If this value is not a "
            "secret, rename the variable outside the "
            "password/secret/token/key family."
        ),
        stage=stage,
        logger=logging.getLogger("fluid.cli"),
    )
    if isinstance(rendered, dict):
        rendered = published_texts(rendered)
        # The recorded contract gets its placeholders back from here, not a credential beside one.
        contract = published_texts(contract)
    remember_filled(contract, rendered)
    return rendered


def _render_keeping_job_vars(render_contract: Any, contract: Any, **options: Any) -> Any:
    """``render_contract(contract, **options)``, except that the ``properties.vars`` of a
    Databricks job build stay as written.

    The job's settings hold the ``dbt build --vars`` text in clear for everyone who can view
    the job, and a variable's name does not say whether its value is a secret (``DB_PASS``).
    So the template stays as written and the emitter refuses it on every path, as it does at
    ``fluid validate`` (``iac/providers/databricks_jobs.py``, ``vars-template``). A local
    dbt run renders its own vars where it runs.
    """
    from fluid_build.util.contract import is_databricks_job_build

    def render(value: Any) -> Any:
        return render_contract(value, **options)

    held = _held_build_vars(contract)
    if not held:
        return render(contract)
    rendered = render(_with_build_vars(contract, {index: {} for index in held}))
    # Which builds run as a Databricks job is decided on the rendered contract: a templated
    # engine or runtime.platform can make one. The others render their vars as before, at
    # the same paths, so an unset variable is still named where it is written.
    local = {
        index: value
        for index, value in held.items()
        if not is_databricks_job_build(rendered["builds"][index])
    }
    if local:
        skeleton: List[Dict[str, Any]] = [{} for _ in rendered["builds"]]
        for index, value in local.items():
            skeleton[index] = {"properties": {"vars": value}}
        builds = render({"builds": skeleton})["builds"]
        held = {**held, **{index: builds[index]["properties"]["vars"] for index in local}}
    return _with_build_vars(rendered, copy.deepcopy(held))


def _held_build_vars(contract: Any) -> Dict[int, Any]:
    """``{build index: properties.vars}`` of each build that sets vars and is a Databricks
    job build, or may become one once its templated engine or runtime.platform renders."""
    if not isinstance(contract, Mapping) or not isinstance(contract.get("builds"), list):
        return {}
    held: Dict[int, Any] = {}
    for index, build in enumerate(contract["builds"]):
        props = build.get("properties") if isinstance(build, Mapping) else None
        if isinstance(props, Mapping) and props.get("vars") and _may_run_as_job(build):
            held[index] = props["vars"]
    return held


def _may_run_as_job(build: Mapping[str, Any]) -> bool:
    """Whether ``build`` is a Databricks job build, or may become one once its templated
    engine or runtime.platform renders."""
    from fluid_build.util.contract import is_databricks_job_build
    from fluid_build.util.env_templates import ENV_TEMPLATE_RE

    execution = build.get("execution")
    runtime = execution.get("runtime") if isinstance(execution, Mapping) else None
    platform = runtime.get("platform") if isinstance(runtime, Mapping) else None
    templated = any(
        isinstance(value, str) and ENV_TEMPLATE_RE.search(value)
        for value in (build.get("engine"), platform)
    )
    return templated or is_databricks_job_build(build)


def _with_build_vars(contract: Any, held: Mapping[int, Any]) -> Any:
    """A shallow copy of ``contract`` whose builds at ``held``'s indexes carry its vars; the
    contract passed in is not changed."""
    builds = list(contract["builds"])
    for index, value in held.items():
        build = dict(builds[index])
        build["properties"] = {**build["properties"], "vars": value}
        builds[index] = build
    return {**contract, "builds": builds}


#: Where the attribution render logs: nowhere. A refused credential-shaped placeholder is
#: named once by the stage that writes the contract (``fluid apply``, ``fluid generate iac``);
#: the block writes no contract text, and ``fluid plan`` keeps the stderr #869 gave it. Built
#: outside the logging registry, so no logging configuration can give it a handler or a level.
_ATTRIBUTION_RENDER_LOG = logging.Logger("fluid.cli.attribution_render", logging.CRITICAL + 1)
_ATTRIBUTION_RENDER_LOG.addHandler(logging.NullHandler())
_ATTRIBUTION_RENDER_LOG.propagate = False


def contract_for_attribution(contract: Any, *, stage: Optional[str] = None) -> Any:
    """``contract`` as the attribution block's emitters read it: rendered as ``fluid apply``
    renders it before the emit (:func:`resolve_env_templates_in_contract`: a credential-shaped
    placeholder stays literal, a Databricks job build's ``vars`` stay as written), so a field
    written as ``{{ env.X }}`` does not make an emitter refuse what apply then tags.

    The result feeds the emitters only and is never written: the block records the product's
    keys and the resources' addresses and keys, as apply writes them. An unset variable stays as
    written (``unset=defer``: apply names it, and the block then says the emitter refused), and
    the render logs nothing. ``contract`` is not changed.
    """
    from fluid_build.util.env_templates import UNSET_DEFER, render_contract

    try:
        return _render_keeping_job_vars(
            render_contract,
            copy.deepcopy(contract),
            unset=UNSET_DEFER,
            stage=stage,
            logger=_ATTRIBUTION_RENDER_LOG,
        )
    except Exception:  # noqa: BLE001 - the block then says the emitter refused, as before
        return contract


def write_json(path: str, obj: Any) -> None:
    """Write ``obj`` as JSON at ``path``, making its folders; never through a link
    (``util/own_files``)."""
    from fluid_build.util.own_files import write_text

    write_text(path, json.dumps(obj, indent=2))


def write_report(path: str, text: str, *, atomic: bool = False) -> None:
    """Write a report, or another file an operator names, at ``path`` where it is named: a link
    at the name is replaced, never written through, and an existing file is written in place
    (``util/own_files``).
    ``atomic`` writes a new file under a name no one can know in advance and renames it over
    the name instead, so a reader never sees half of it.

    Its folder is reached first, as ``validate_cli_path`` reaches an output's folder: one that
    a link on the way leads outside the working folder is refused with the same
    ``output_path_leads_outside`` error, and a missing one is made.
    """
    from fluid_build.util.own_files import OwnFileRefused, make_folder, write_text

    try:
        make_folder(path)
    except OwnFileRefused as refused:
        from .security import output_path_leads_outside

        raise output_path_leads_outside(refused, path) from None
    write_text(path, text, atomic=atomic)


def check_output_folders(*paths: Optional[str]) -> None:
    """Refuse, before any file is written, the first of ``paths`` whose folder
    :func:`write_report` would refuse: a link on the way, below the working folder, that leads
    outside it. Nothing is made; ``None`` is skipped. For a command that writes several files,
    so a refusal leaves none of them behind."""
    from fluid_build.util.own_files import OwnFileRefused, check_folder

    for path in paths:
        if path is None:
            continue
        try:
            check_folder(path)
        except OwnFileRefused as refused:
            from .security import output_path_leads_outside

            raise output_path_leads_outside(refused, path) from None


def check_run_records(*workspaces: Union[str, Path], folder: str = "") -> None:
    """Refuse a workspace whose ``.fluid``, or the runs' folder in it, or ``folder`` in that, is a
    link that leads outside the project (``util/run_files``), before a run writes its records
    there or ``fluid agents prune`` moves or deletes one. Nothing is made."""
    from fluid_build.util import run_files
    from fluid_build.util.own_files import OwnFileRefused

    for workspace in workspaces:
        try:
            run_files.check(workspace, *([folder] if folder else []))
        except OwnFileRefused as refused:
            from .security import output_path_leads_outside

            raise output_path_leads_outside(
                refused,
                refused.path,
                suggestions=[
                    "Remove the link, or point it at a folder inside the project",
                    "Move the runs the link leads to into the project's .fluid/agents to keep them",
                    "Or name the folder whose .fluid holds the records: FLUID_WORKSPACE_ROOT",
                ],
            ) from None


def say_not_recorded(what: str, refused: OSError, way_on: str) -> None:
    """Say on stderr that ``what`` of a finished run was not written, with the link that is the
    reason (``refused``) and the ``way_on``. The run itself goes on: a record never fails one."""
    from rich.console import Console

    from fluid_build._console import _redact_error_str, literal_text

    text = f"{what} was not written: {refused}. {way_on}"
    Console(stderr=True).print(literal_text(_redact_error_str(text), "yellow"))


def resolve_edited_file(path: str) -> Path:
    """The file a command edits in place, its links followed while they stay inside the
    working folder; one that leads outside it is refused with ``output_path_leads_outside``
    (``util/own_files``)."""
    from fluid_build.util.own_files import OwnFileRefused, resolve_inside

    try:
        return Path(resolve_inside(path))
    except OwnFileRefused as refused:
        from .security import output_path_leads_outside

        raise output_path_leads_outside(refused, path) from None


def read_json(path: str) -> Any:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def print_cli_error_to_stderr(error: CLIError) -> int:
    """Show a typed ``CLIError`` on stderr, as the top-level handler shows it on stdout, and
    return its exit code.

    For a command that writes a machine-readable document (``--format json``) on stdout: the
    handler's box would land in that stream and ``| jq`` would stop at its first line. The
    message, the context values and the suggestions are data, so they are redacted and printed
    literally (no markup, control characters spelled out).
    """
    from rich.console import Console
    from rich.text import Text

    from fluid_build._console import _redact_error_str, _redact_str, literal_text
    from fluid_build.observability.secret_redactor import redact_secret_text

    console = Console(stderr=True)
    slug = getattr(error, "error_slug", None)
    message = literal_text(_redact_error_str(f"❌ {error.message}"), "red")
    if slug:
        message.append(f"  [{slug}]", style="dim")
    console.print(message)
    for key, value in (error.context or {}).items():
        console.print(
            Text.assemble(
                "  ",
                (f"{key}:", "dim"),
                literal_text(_redact_str(redact_secret_text(f" {value}", short_values=False))),
            ),
            soft_wrap=True,
        )
    suggestions = getattr(error, "suggestions", None) or []
    if suggestions:
        console.print(Text("\n💡 Suggestions:", style="yellow"))
        for suggestion in suggestions:
            console.print(
                literal_text(
                    _redact_str(redact_secret_text(f"  • {suggestion}", short_values=False))
                )
            )
    docs_url = getattr(error, "docs_url", None)
    if docs_url:
        console.print(Text(f"\n📖 Documentation: {docs_url}", style="cyan"), soft_wrap=True)
    return int(error.exit_code)


def resolve_provider_from_contract(contract: Dict[str, Any]) -> tuple[str, Dict[str, Any]]:
    """Extract provider name and location from the contract's binding.

    Reads exposes[].binding.platform and exposes[].binding.location,
    falls back to top-level binding.platform (Snowflake-style), then
    builds[].execution.runtime.platform.

    A retired provider name used as a platform (``redshift``) resolves to its
    successor provider (``aws``).

    Returns:
        (provider_name, location_dict) where location may contain
        project, region, dataset, bucket, etc.
    """
    from fluid_build.providers import resolve_retired_platform

    for exp in contract.get("exposes", []):
        binding = exp.get("binding", {})
        platform = binding.get("platform", "")
        if platform:
            return resolve_retired_platform(platform), binding.get("location", {})
    # Top-level binding (Snowflake-style contracts)
    top_binding = contract.get("binding", {})
    if isinstance(top_binding, dict) and top_binding.get("platform"):
        return resolve_retired_platform(top_binding["platform"]), top_binding.get("location", {})
    for build in contract.get("builds", []):
        platform = (build.get("execution") or {}).get("runtime", {}).get("platform", "")
        if platform:
            return resolve_retired_platform(platform), {}
    return "", {}


def build_provider(
    provider_name: Optional[str],
    project: Optional[str],
    region: Optional[str],
    logger: logging.Logger,
):
    from fluid_build import providers as registry

    registry.discover_providers(logger)
    name = (provider_name or os.getenv("FLUID_PROVIDER") or "").strip().lower().replace("-", "_")
    if not name:
        raise CLIError(2, "provider_not_specified", {})
    prov_cls = registry.PROVIDERS.get(name)
    if not prov_cls:
        # Distinguish "no such provider" from "the operator's allow/block
        # policy removed it". Both end up absent from the registry, but only
        # one is fixed by editing an env var — reporting a deliberately
        # blocked provider as "unknown" sends the operator hunting for a
        # typo or a missing extra.
        from fluid_build.plugin_manager import is_allowed
        from fluid_build.providers import retired_provider_hint

        hint = retired_provider_hint(name)
        if hint:
            raise CLIError(2, "provider_retired", {"error": hint})
        if not is_allowed(name):
            raise CLIError(2, "provider_blocked_by_policy", {"requested": name})
        failure = registry.provider_load_failure(name)
        if failure is not None:
            raise CLIError(
                2,
                "provider_load_failed",
                {
                    "requested": name,
                    "error": failure["error"],
                    "distribution": failure["distribution"],
                },
            )
        raise CLIError(
            2, "provider_unknown", {"requested": name, "available": sorted(registry.PROVIDERS)}
        )
    try:
        return prov_cls(project=project, region=region, logger=logger)  # type: ignore
    except TypeError as exc:
        # Only fall back for a genuine signature mismatch (a provider
        # class that doesn't accept keyword-only args). Don't swallow
        # unrelated TypeErrors.
        msg = str(exc)
        if "unexpected keyword argument" in msg or "takes" in msg and "positional" in msg:
            logger.debug("build_provider_signature_fallback: %s — using setattr shim", msg)
            inst = prov_cls()  # type: ignore
            for k, v in (("project", project), ("region", region), ("logger", logger)):
                if hasattr(inst, k):
                    setattr(inst, k, v)
            return inst
        raise  # Re-raise real TypeErrors (wrong types, missing deps, etc.)


def hydrate_dotenv(project_root: Path, environment: Optional[str] = None) -> None:
    """Hydrate ``os.environ`` from project dotenv files and ``FLUID_SECRETS_FILE``.

    ``fluid apply`` hydrates env as a side effect of the Snowflake credential
    resolver chain; commands that don't traverse that chain (``verify``,
    ``publish``) rely on this helper to mirror the same behavior. Without it,
    a subprocess that only sources a launchpad script (and not the secrets
    file it points at) sees empty ``DMM_API_KEY`` / ``SNOWFLAKE_*`` vars even
    though the user "set them up".

    Load order (later sources override earlier ones):
        1. ``{project_root}/.env``
        2. ``{project_root}/.env.{environment}``
        3. ``{project_root}/.env.local``
        4. ``$FLUID_SECRETS_FILE`` (if set and the path is a file)

    Files 1-3 may not set the ``credentials.protected_env`` names (skipped with
    one warning), nor a third-party endpoint such as ``OPENAI_BASE_URL`` or
    ``PGHOST`` unless they also supply its credential and the operator has not
    set one in the shell or in the secrets file. ``FLUID_SECRETS_FILE`` counts
    only when exported before this call, so the file it names is the
    operator's and every key in it loads. Once a project file is read,
    ``PYTHON_DOTENV_DISABLED`` is set (unless the operator set it), so dbt and
    litellm do not load the project's ``.env`` again on their own.

    Best-effort: missing ``python-dotenv``, missing files, and read errors are
    DEBUG-logged and skipped — this is convenience hydration, not a gate.
    """
    env_logger = logging.getLogger("fluid.cli.env")

    try:
        from fluid_build.credentials.dotenv_store import (
            DOTENV_SWITCH,
            DotEnvCredentialStore,
            operator_set_dotenv_switch,
        )
    except ImportError:
        env_logger.debug("python-dotenv not installed; skipping env hydration")
        return

    # Resolved before the project files load: only an operator-exported path
    # counts, and ``~`` in it is the operator's home, not one a project
    # file supplied after the fact.
    secrets_file = os.environ.get("FLUID_SECRETS_FILE")
    secrets_path: Optional[Path] = None
    if secrets_file:
        try:
            secrets_path = Path(secrets_file).expanduser()
        except RuntimeError as exc:  # no home directory to expand ``~`` against
            env_logger.debug("Cannot resolve FLUID_SECRETS_FILE=%s: %s", secrets_file, exc)

    # The secrets file loads last and wins, so its credentials are the
    # operator's even before they reach os.environ: a project endpoint must
    # not be paired with them (``protected_env.unpaired_endpoints``).
    operator_values: Dict[str, Optional[str]] = {}
    if secrets_path is not None and secrets_path.is_file():
        try:
            from dotenv import dotenv_values

            operator_values = dict(dotenv_values(secrets_path))
        except (ImportError, OSError, ValueError) as exc:
            env_logger.debug("Cannot pre-read FLUID_SECRETS_FILE %s: %s", secrets_path, exc)

    try:
        DotEnvCredentialStore(
            project_root=project_root, environment=environment, operator_env=operator_values
        ).load()
    except ImportError:
        env_logger.debug("python-dotenv not available; skipping project dotenv hydration")
    except (OSError, ValueError) as exc:
        env_logger.debug("Skipping project dotenv hydration: %s", exc)
    except Exception as exc:  # pragma: no cover - defensive
        env_logger.warning("Unexpected error hydrating project dotenv: %s", exc)

    if secrets_path is None:
        return

    if not secrets_path.is_file():
        env_logger.debug("FLUID_SECRETS_FILE=%s does not point at a file; skipping", secrets_path)
        return

    # Exported from the values read above rather than with ``load_dotenv``:
    # the project files switched python-dotenv's loader off
    # (PYTHON_DOTENV_DISABLED, so dbt and litellm cannot re-read them), and
    # values read before the project files loaded expand ``${VAR}`` against
    # the operator's environment only.
    for key, value in operator_values.items():
        if value is not None:
            os.environ[key] = value
            if key.strip().upper() == DOTENV_SWITCH:
                operator_set_dotenv_switch()
    env_logger.debug("Hydrated os.environ from FLUID_SECRETS_FILE=%s", secrets_path)
