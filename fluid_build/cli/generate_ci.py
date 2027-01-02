# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid generate ci`` subcommand.

Generates CI/CD pipeline configurations for every supported CI system.
Backed by :class:`fluid_build.forge.core.pipeline_templates.PipelineTemplateGenerator`
— the same rich generator ``fluid forge`` auto-scaffolds from — so
users of ``fluid generate ci`` get the full deploy/airflow/publish
stage set, not the legacy stub templates.

Usage:
    fluid generate ci                                   # default: gitlab
    fluid generate ci --system github                   # GitHub Actions
    fluid generate ci --system jenkins                  # Jenkins (Jenkinsfile)
    fluid generate ci --system azure                    # Azure DevOps
    fluid generate ci --system bitbucket                # Bitbucket Pipelines
    fluid generate ci --system circleci                 # CircleCI
    fluid generate ci --system tekton                   # Tekton (2 files)
    fluid generate ci contract.fluid.yaml               # specify contract
    fluid generate ci --out .github/workflows/ci.yml    # custom output (single-file only)
    fluid generate ci --add security --add sbom         # + the security scan and SBOM jobs
"""

from __future__ import annotations

import argparse
import logging
import os
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ._common import CLIError
from ._io import atomic_write
from ._logging import info

#: The jobs ``--add`` puts beside the pipeline: pipeline_systems._thin.ADD_ONS,
#: copied so ``fluid --help`` does not import the templates (a test keeps them equal).
ADD_ONS = ("security", "compliance", "sbom", "import-drift")

#: ``--import-*`` flag -> ``ImportDrift`` field, in the order the command writes them.
_IMPORT_FLAGS = (
    ("import_tool", "--import-tool"),
    ("import_source", "--import-source"),
    ("import_out", "--import-out"),
    ("import_split_by", "--import-split-by"),
    ("import_conventions", "--import-conventions"),
    ("import_dags", "--import-dags"),
)

#: What ``--import-tool`` and ``--import-split-by`` take: pipeline_systems._thin.IMPORT_TOOLS
#: and IMPORT_SPLIT_BY, copied for the same reason as ADD_ONS.
IMPORT_TOOLS = ("airflow", "pyspark")
IMPORT_SPLIT_BY = ("table", "job", "dag", "task", "folder", "project")

#: ``fluid apply --mode`` values and stage-11 schedulers, for the option
#: choices (kept here so ``--help`` does not import the template modules).
APPLY_MODE_CHOICES = (
    "dry-run",
    "create-only",
    "amend",
    "amend-and-build",
    "replace",
    "replace-and-build",
)
SCHEDULER_CHOICES = ("airflow", "mwaa", "composer", "astronomer", "prefect", "dagster")

#: Reading the contract and its overlays for the pipeline's defaults is not
#: news: only the loader's warnings reach the console.
_SCAN_LOG = logging.getLogger("fluid_build.cli.generate_ci.contract_scan")
_SCAN_LOG.setLevel(logging.WARNING)

#: ``data-product-forge`` extra each binding platform (and engine) needs.
_PLATFORM_EXTRAS: Dict[str, str] = {
    "local": "local",
    "duckdb": "local",
    "aws": "aws",
    "s3": "aws",
    "glue": "aws",
    "athena": "aws",
    "gcp": "gcp",
    "bigquery": "gcp",
    "gcs": "gcp",
    "snowflake": "snowflake",
    "databricks": "databricks",
}

# Lazy-imported inside ``run`` so ``register_subcommand`` doesn't drag
# the full pipeline_templates module in for ``--help`` invocations.


# Public → internal enum mapping. The CLI surface uses short names; the
# PipelineProvider enum uses underscore_case for historical reasons.
_SYSTEM_ALIASES: Dict[str, str] = {
    # Canonical short names (what we recommend in docs).
    "github": "github_actions",
    "gitlab": "gitlab_ci",
    "jenkins": "jenkins",
    "azure": "azure_devops",
    "bitbucket": "bitbucket",
    "circleci": "circle_ci",
    "tekton": "tekton",
    # Long-form aliases so `--system github-actions` also works.
    "github-actions": "github_actions",
    "github_actions": "github_actions",
    "gitlab-ci": "gitlab_ci",
    "gitlab_ci": "gitlab_ci",
    "azure-devops": "azure_devops",
    "azure_devops": "azure_devops",
    "circle-ci": "circle_ci",
    "circle_ci": "circle_ci",
}

# Primary output path per system. Used only when ``--out`` is NOT
# supplied *and* the chosen system emits a single file. Multi-file
# systems (Tekton, GitHub Actions enterprise) ignore ``--out`` with a
# warning and keep their canonical paths so downstream tooling can find
# them by convention.
_PRIMARY_OUTPUT: Dict[str, str] = {
    "github_actions": ".github/workflows/fluid-pipeline.yml",
    "gitlab_ci": ".gitlab-ci.yml",
    "jenkins": "Jenkinsfile",
    "azure_devops": "azure-pipelines.yml",
    "bitbucket": "bitbucket-pipelines.yml",
    "circle_ci": ".circleci/config.yml",
    "tekton": "tekton/pipeline.yaml",
}


#: The ``--import-*`` flags of ``--add import-drift``, with what each takes: the options of the
#: import that wrote the contracts the gate checks.
_IMPORT_FLAG_SPECS: Tuple[Tuple[str, Dict[str, Any]], ...] = (
    (
        "--import-tool",
        {"choices": list(IMPORT_TOOLS), "help": "the importer whose contracts are checked"},
    ),
    (
        "--import-source",
        {"metavar": "DIR", "help": "the directory the import reads (DAGs or jobs)"},
    ),
    ("--import-out", {"metavar": "PATH", "help": "where the import wrote its contracts (--out)"}),
    (
        "--import-split-by",
        {"choices": list(IMPORT_SPLIT_BY), "help": "the product boundary it used (--split-by)"},
    ),
    ("--import-conventions", {"metavar": "FILE", "help": "the conventions file it used"}),
    ("--import-dags", {"metavar": "DIR", "help": "the DAGs directory (pyspark only)"}),
)


def _add_import_drift_arguments(p: argparse.ArgumentParser) -> None:
    for flag, spec in _IMPORT_FLAG_SPECS:
        p.add_argument(
            flag, default=None, **{**spec, "help": f"With --add import-drift: {spec['help']}."}
        )


def register_subcommand(subparsers: argparse._SubParsersAction):
    """Register as a subcommand of ``fluid generate``."""
    p = subparsers.add_parser(
        "ci",
        help="Generate CI/CD pipeline (GitHub, GitLab, Jenkins, Azure, Bitbucket, CircleCI, Tekton)",
        description=(
            "Generate CI/CD pipeline configuration for your FLUID project.\n"
            "Covers validate / plan / apply / airflow-sync / publish stages."
        ),
        epilog="""Examples:
  fluid generate ci                          # GitLab CI (default)
  fluid generate ci --system github          # GitHub Actions
  fluid generate ci --system jenkins         # Jenkins (Jenkinsfile)
  fluid generate ci --system azure           # Azure DevOps Pipelines
  fluid generate ci --system bitbucket       # Bitbucket Pipelines
  fluid generate ci --system circleci        # CircleCI
  fluid generate ci --system tekton          # Tekton (writes tekton/*.yaml)
  fluid generate ci --add security --add sbom   # + the security scan and SBOM jobs
  fluid generate ci --system jenkins --fluid-env-default aws   # FLUID_ENV defaults to aws
  fluid generate ci --out .github/workflows/ci.yml   # single-file systems only
        """,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("contract", nargs="?", default="contract.fluid.yaml", help="contract.fluid.yaml")
    p.add_argument(
        "--system",
        choices=sorted(_SYSTEM_ALIASES.keys()),
        default="gitlab",
        help="CI system (default: gitlab)",
    )
    p.add_argument(
        "--add",
        action="append",
        choices=list(ADD_ONS),
        default=None,
        metavar="ADD_ON",
        help=(
            "Add a job beside the pipeline; repeatable: security (a daily scan with "
            "OSV-Scanner and fluid policy-check), compliance (a weekly policy report "
            "and lineage check), sbom (an SBOM of the repository), import-drift (a gate on "
            "every pull request and push to the default branch: `fluid import <tool> "
            "<source> --check` fails when the committed contracts no longer match the "
            "code; needs --import-tool and --import-source)."
        ),
    )
    _add_import_drift_arguments(p)
    p.add_argument(
        "--default-branch",
        default=None,
        metavar="BRANCH",
        help=(
            "The branch whose pushes run apply (stages 7-11); pull requests against "
            "it run plan (stages 1-6). Default: the remote's default branch "
            "(origin/HEAD), else main. GitLab reads its own $CI_DEFAULT_BRANCH."
        ),
    )
    # Removed: one pipeline shape now; --add carries the jobs the tiers added.
    p.add_argument("--complexity", default=None, help=argparse.SUPPRESS)
    p.add_argument(
        "--out",
        help=(
            "Output path override (single-file systems only). "
            "Multi-file systems (tekton, enterprise GitHub) keep canonical paths."
        ),
    )
    p.add_argument(
        "--no-generate-artifacts",
        action="store_true",
        help=(
            "Turn stage 3 (`fluid generate artifacts`) off by default in the "
            "generated pipeline. Stage 4 then has nothing to check, and stages 8 "
            "and 11 run without the policy bindings and schedule it writes, so "
            "use it only when those come from elsewhere. Never inferred: a "
            "contract of reference builds still runs stage 3."
        ),
    )
    p.add_argument(
        "--install-mode",
        choices=["pypi", "dev-source"],
        default="pypi",
        help=(
            "How the generated pipeline installs fluid, on every system:\n"
            "  pypi (default)  production. The install step pip-installs\n"
            "                  FLUID_PACKAGE_SPEC (this forge-cli version, see\n"
            "                  --fluid-package-spec); Jenkins puts it in a venv\n"
            "                  in the workspace. Override it with the\n"
            "                  FLUID_PACKAGE_SPEC variable (a build parameter on\n"
            "                  Jenkins and Tekton).\n"
            "  dev-source      lab / contributor only. Installs the forge-cli\n"
            "                  checkout mounted at /forge-cli-src editable\n"
            "                  (pip install -e), and fails if the mount is\n"
            "                  missing (no fallback to PyPI). pip builds it, so\n"
            "                  the runner needs a package index, or setuptools\n"
            "                  and setuptools-scm installed with\n"
            "                  PIP_NO_BUILD_ISOLATION=0 (pip reads it inverted).\n"
            "                  Jenkins instead uses the agent's installed fluid\n"
            "                  with PYTHONPATH=/forge-cli-src."
        ),
    )
    p.add_argument(
        "--image",
        default=None,
        metavar="IMAGE",
        help=(
            "Container image the Tekton Task steps run (tekton only). Default:\n"
            "python:3.12-slim, pinned by digest. Pin yours by digest too\n"
            "(name:tag@sha256:<digest>): a tag can move."
        ),
    )
    p.add_argument(
        "--default-publish-target",
        default=None,
        metavar="TARGET",
        help=(
            "Default of the PUBLISH_TARGETS parameter, and the fallback\n"
            "Stage 10 reads when a build has no parameters (a Jenkins\n"
            "job's first build, or its first after a restart that\n"
            "re-seeded it). Default: datamesh-manager. Pick the value\n"
            "that matches your team's primary catalog (e.g.\n"
            "``fluid-command-center``, ``datamesh-manager``, ``horizon``,\n"
            "``datahub``, ``collibra``)."
        ),
    )
    p.add_argument(
        "--verify-strict-default",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Default value for Jenkins parameter VERIFY_STRICT. "
            "When omitted, generated Jenkinsfiles preserve the current "
            "default of true. Only the Jenkins template consumes this today."
        ),
    )
    p.add_argument(
        "--publish-stage-default",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Default value for Jenkins parameter RUN_STAGE_10_PUBLISH. "
            "When omitted, generated Jenkinsfiles preserve the current "
            "default of false. Only the Jenkins template consumes this today."
        ),
    )
    p.add_argument(
        "--fluid-package-spec",
        default=None,
        metavar="SPEC",
        help=(
            "Default of the pipeline's FLUID_PACKAGE_SPEC parameter (what stage 0 "
            "installs into the workspace venv). Default: this forge-cli version, "
            "with the extras the contract's bindings need across its base and "
            "every overlay, e.g. 'data-product-forge[aws,local]==X.Y.Z'."
        ),
    )
    p.add_argument(
        "--fluid-env-default",
        default=None,
        metavar="ENV",
        help=(
            "Default of the pipeline's FLUID_ENV parameter (the overlay every stage "
            "passes to --env) and the fallback every stage's read of it uses, so a "
            "build with no parameters (a Jenkins job's first build, its first after "
            "a restart, or one an upstream trigger starts, which Jenkins runs with "
            "the defaults) runs in ENV. An environment name: letters, digits, '.', "
            "'_' and '-', starting with a letter (default: dev)."
        ),
    )
    p.add_argument(
        "--apply-mode-default",
        choices=list(APPLY_MODE_CHOICES),
        default=None,
        help=(
            "Default of APPLY_MODE, the mode stage 6 plans and stage 7 applies. "
            "Default: dry-run for Jenkins, amend for the other systems."
        ),
    )
    p.add_argument(
        "--schedule-sync-default",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Default of RUN_STAGE_11_SCHEDULE_SYNC (default: false).",
    )
    p.add_argument(
        "--scheduler-default",
        choices=list(SCHEDULER_CHOICES),
        default=None,
        help="Default of SCHEDULER, stage 11's scheduler (default: blank, no-op).",
    )
    p.add_argument(
        "--scheduler-destination-default",
        default=None,
        metavar="URL",
        help=(
            "Default of SCHEDULER_DESTINATION: the shared DAG root (s3://, gs://, "
            "az://, ssh://, scp://, git+ssh://, file:// or an absolute path). "
            "Stage 11 writes this product into <root>/<contract id>/ and deletes "
            "only there (--delete-scope product), so every product's pipeline "
            "can share one root."
        ),
    )
    p.add_argument(
        "--diff-last-applied",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Jenkins: give stage 5 the plan the last successful build applied "
            "(fluid diff --last-applied), copied from that build's artifacts, so "
            "a schema change the contract makes is 'pending' rather than drift. "
            "Needs the copyartifact plugin (default: off)."
        ),
    )
    p.add_argument(
        "--runner-host-override",
        default="",
        metavar="HOST",
        help=(
            "Container-runtime loopback host override. Set to "
            "``host.docker.internal`` (Docker Desktop), the bridge IP "
            "(Linux Docker), ``host.containers.internal`` (Podman), or "
            "a Service name (Kubernetes) when the contract uses "
            "``host: localhost`` and the FLUID process runs inside a "
            "container that can't reach the operator's machine via "
            "localhost. Emitted as ``FLUID_RUNNER_HOST_OVERRIDE`` in "
            "the generated pipeline's environment block — the FLUID "
            "acquisition runner reads it via apply_loopback_host_override."
        ),
    )
    p.add_argument(
        "--list-engines",
        action="store_true",
        help=(
            "Print the supported acquisition / transformation engines + "
            "their per-source / per-sink pip-install plans, then exit. "
            "Useful when authoring a new contract — see what engine names "
            "the generator recognises and which source kinds / sink "
            "platforms have first-class pip-extras support. Adding new "
            "entries lives in fluid_build/forge/core/pipeline_systems/_engine_specs.py."
        ),
    )
    p.set_defaults(generate_sub="ci", func=_run_from_generate)


def _echo_install_mode_summary(install_mode: str, out_path: Optional[str]) -> None:
    """Print a single-line, human-readable summary of the install mode.

    Shows up AFTER the ``generate_ci_ok`` JSON log event, on stdout,
    unambiguous so an operator running ``fluid generate ci`` in a
    terminal sees at a glance which mode the generated Jenkinsfile
    expects. For programmatic consumers (CI wrapping CI), the JSON log
    event is still the source of truth; this echo is UX candy for
    humans.

    Uses ``print`` rather than ``console.cprint`` because cprint routes
    through Rich which treats ``[text]`` as style markup and silently
    strips the bracket. The whole point of this echo is to surface the
    mode tag unambiguously.
    """
    from fluid_build.cli.console import cprint

    dest = out_path or "<default path>"
    # markup=False tells Rich (via cprint) not to interpret "[text]" as
    # style markup — critical because our install-mode tag uses literal
    # square brackets.
    if install_mode == "pypi":
        cprint(f"[install-mode: pypi] Jenkinsfile written -> {dest}", markup=False)
        cprint(
            "  |- Jenkins installs FLUID_PACKAGE_SPEC into $WORKSPACE/.fluid-venv (stage 0)",
            markup=False,
        )
        cprint("  |  Override at build time via these Jenkins parameters:", markup=False)
        cprint(
            "  |    FLUID_PACKAGE_SPEC        = 'data-product-forge==X.Y.Z'  (another version)",
            markup=False,
        )
        cprint(
            "  |    FLUID_PIP_INDEX_URL       = 'https://test.pypi.org/simple/'  (TestPyPI)",
            markup=False,
        )
        cprint(
            "  |    FLUID_PIP_EXTRA_INDEX_URL = 'https://pypi.org/simple/'   (fallback)",
            markup=False,
        )
        cprint(
            "  |    FLUID_ALLOW_PRERELEASE    = true  (pip --pre, alpha/rc releases)",
            markup=False,
        )
    elif install_mode == "dev-source":
        cprint(f"[install-mode: dev-source] Jenkinsfile written -> {dest}", markup=False)
        cprint(
            "  |- Jenkins installs from /forge-cli-src bind mount (LAB ONLY)",
            markup=False,
        )
        cprint("  |  Requires docker-compose:", markup=False)
        cprint(
            "  |    - ${FORGE_CLI_REPO:-../../../forge-cli}:/forge-cli-src:ro",
            markup=False,
        )
        cprint("  |  Fails LOUD if the mount is missing - no silent fallback.", markup=False)
    else:
        # Defensive - template would have raised already, but log
        # something if it didn't.
        cprint(
            f"[install-mode: {install_mode}] Jenkinsfile written -> {dest}",
            markup=False,
        )


def _run_from_generate(args, logger: logging.Logger) -> int:
    """Entry point when called via ``fluid generate ci``."""
    return run(args, logger)


def _refuse_unresolved_refs(contract_path: str) -> None:
    """Raise for a ``$ref`` that does not resolve, in the contract or for any environment that
    ``available_environments`` lists: the pipeline would be written without what the contract
    decides (its extras, its build). Raise too for a contract Forge does not know.

    Only ``fluid generate ci`` asks. The readers below, which ``fluid ship`` uses too, fall back to
    their defaults, and so does this command for a file that cannot be read for another reason.
    """
    from fluid_build._contract_loader import contract_for_engines
    from fluid_build._forge_extensions import unused, without_unused
    from fluid_build.loader import (
        RefResolutionError,
        available_environments,
        load_overlay_fields,
        load_with_overlay,
    )

    documents = []
    for env in (None, *available_environments(contract_path)):
        try:
            load_overlay_fields(contract_path, env)
        except Exception:  # noqa: BLE001 - the overlay file itself: the default, as below
            continue
        try:
            document = load_with_overlay(contract_path, env, _SCAN_LOG)
        except RefResolutionError:
            raise
        except Exception:  # noqa: BLE001 - unreadable: the default, as below
            continue
        documents.append(document)
    # The pipeline runs one of them, and which one is chosen there. A name of the list that one of
    # them uses stands there for a reason; one that none of them uses is refused.
    nowhere = [{name for name, _path, _said in unused(document)} for document in documents]
    for document in documents:
        contract_for_engines(document if set.intersection(*nowhere) else without_unused(document))


def _composed_contract(contract_path: str) -> Dict[str, Any]:
    """The contract as every command reads it (fragments in, no env), or ``{}``
    when it cannot be read: the caller then falls back to its defaults."""
    try:
        from fluid_build.loader import load_contract

        contract = load_contract(contract_path)
    except Exception:  # noqa: BLE001 - unreadable: the legacy, engine-agnostic default
        return {}
    return contract if isinstance(contract, dict) else {}


def _extract_engine_context(contract_path: str) -> dict:
    """Read ``engine`` / ``source.kind`` / first ``binding.platform`` from contract.

    Returns a dict with ``engine``, ``source_kind``, ``sink_platform`` keys
    (any may be ``None``). The CI generator passes these into PipelineConfig
    so the per-engine pip-install plan in the bootstrap stage matches what
    the apply stage will actually invoke. Read errors return an empty dict
    (caller falls back to engine-agnostic bootstrap).
    """
    contract = _composed_contract(contract_path)
    if not contract:
        return {}

    builds = contract.get("builds") or []
    engine = None
    source_kind = None
    if isinstance(builds, list) and builds:
        first = builds[0] if isinstance(builds[0], dict) else {}
        engine = first.get("engine")
        properties = first.get("properties") or {}
        source = properties.get("source") or {}
        if isinstance(source, dict):
            source_kind = source.get("kind")

    sink_platform = None
    exposes = contract.get("exposes") or []
    if isinstance(exposes, list) and exposes:
        first_expose = exposes[0] if isinstance(exposes[0], dict) else {}
        binding = first_expose.get("binding") or {}
        if isinstance(binding, dict):
            sink_platform = binding.get("platform")

    return {
        "engine": engine,
        "source_kind": source_kind,
        "sink_platform": sink_platform,
    }


def _git_prefix() -> Optional[str]:
    """Return the current directory's path relative to the git repo root.

    Used by ``fluid generate ci`` so Jenkins-style pipelines (which run at
    the SCM checkout root, not the contract's folder) know to cd into the
    subfolder before executing fluid commands. Returns None when not inside
    a git repo or when git is unavailable.
    """
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-prefix"],
            capture_output=True,
            text=True,
            check=False,
        )
    except (FileNotFoundError, OSError):
        return None
    if result.returncode != 0:
        return None
    prefix = result.stdout.strip().rstrip("/")
    return prefix or None


def _git_toplevel(directory: Path) -> Optional[Path]:
    """The root of the git work tree holding ``directory``, or None."""
    try:
        result = subprocess.run(
            ["git", "-C", str(directory), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=False,
        )
    except (FileNotFoundError, OSError):
        return None
    if result.returncode != 0 or not result.stdout.strip():
        return None
    return Path(result.stdout.strip()).resolve()


def _pipeline_location(contract_arg: str) -> Tuple[Optional[str], str]:
    """``(workdir, contract)``: where the pipeline runs, and the contract from there.

    Jenkins (and every CI system) runs from the checkout root. When the
    contract is under the current directory, the pipeline ``cd``s to that
    directory (its path in the repository, ``git rev-parse --show-prefix``)
    and names the contract relative to it, so generating from the repository
    root and from the contract's own directory both give a pipeline that
    builds the contract given. When it is not (``../x/contract.fluid.yaml``,
    or an absolute path elsewhere), the pipeline runs from the root of the
    contract's repository and names it from there.
    """
    cwd = Path.cwd().resolve()
    given = Path(contract_arg)
    resolved = (given if given.is_absolute() else cwd / given).resolve()
    try:
        return _git_prefix(), resolved.relative_to(cwd).as_posix()
    except ValueError:
        pass
    top = _git_toplevel(resolved.parent)
    if top is None:
        raise CLIError(
            1,
            "generate_ci_contract_outside_workdir",
            {
                "contract": contract_arg,
                "hint": (
                    "the contract is neither under the current directory nor in a git "
                    "repository; run `fluid generate ci` from a directory that contains it"
                ),
            },
        )
    return None, resolved.relative_to(top).as_posix()


def _contract_documents(contract_path: str) -> List[Dict[str, Any]]:
    """The contract, and the contract for each of its environments."""
    try:
        from fluid_build.loader import available_environments, load_with_overlay

        documents = [load_with_overlay(contract_path, None, _SCAN_LOG)]
        for env in available_environments(contract_path):
            documents.append(load_with_overlay(contract_path, env, _SCAN_LOG))
    except Exception:
        # Unreadable contract: no extras beyond what the caller asks for.
        return []
    return [d for d in documents if isinstance(d, dict)]


def _contract_package_extras(contract_path: str) -> List[str]:
    """``data-product-forge`` extras the contract's bindings and engines need,
    across its base and every overlay (a pipeline can run any of them), and the
    custom-scaffold engine when it declares ``extensions.customScaffold``, so a pipeline
    that names ``custom-scaffold`` in ``GENERATE_EMIT`` has the engine stage 3 runs."""
    from fluid_build.forge.core.custom_scaffold_artifacts import ENGINE_EXTRA, scaffold_block

    extras = set()
    for document in _contract_documents(contract_path):
        if scaffold_block(document) is not None:
            extras.add(ENGINE_EXTRA)
        for expose in document.get("exposes") or []:
            binding = expose.get("binding") if isinstance(expose, dict) else None
            platform = binding.get("platform") if isinstance(binding, dict) else None
            if isinstance(platform, str) and platform.lower() in _PLATFORM_EXTRAS:
                extras.add(_PLATFORM_EXTRAS[platform.lower()])
        for build in document.get("builds") or []:
            engine = build.get("engine") if isinstance(build, dict) else None
            if isinstance(engine, str) and engine.lower() in _PLATFORM_EXTRAS:
                extras.add(_PLATFORM_EXTRAS[engine.lower()])
    return sorted(extras)


def _contract_cloud_auth(contract_path: str) -> Tuple[str, ...]:
    """The platforms a keyless pipeline authenticates to: the cloud bindings
    of the contract and of every overlay (a pipeline can run any of them), and
    ``openbao`` when a ``secretRef`` in any of them is ``vault://`` or
    ``openbao://`` (forge's vault resolver logs in with the job's OIDC token)."""
    from fluid_build.forge.core.pipeline_systems._keyless import CLOUD_AUTH_PLATFORMS
    from fluid_build.iac.provider_match import canonical_cloud, detect_clouds
    from fluid_build.secrets.contract import secret_ref_sites

    found = set()
    for document in _contract_documents(contract_path):
        if not isinstance(document, dict):
            continue
        # The clouds `fluid apply` would detect (aliases such as bigquery or s3, and
        # binding.provider, included), and every build's own runtime cloud, since a
        # build there needs a login too even beside another cloud's exposes. A
        # string where a mapping belongs is `fluid validate`'s to refuse: when
        # detection trips on one, it runs again without the builds (read one by one
        # below), so the rest of the contract still counts.
        for candidate in (document, {k: v for k, v in document.items() if k != "builds"}):
            try:
                found.update(detect_clouds(candidate))
                break
            except (AttributeError, TypeError):
                continue
        builds = document.get("builds")
        for build in builds if isinstance(builds, list) else []:
            if not isinstance(build, dict):
                continue
            execution = build.get("execution")
            runtime = execution.get("runtime") if isinstance(execution, dict) else None
            found.add(canonical_cloud(build.get("provider")))
            found.add(canonical_cloud(runtime.get("platform") if isinstance(runtime, dict) else ""))
        for site in secret_ref_sites(document):
            scheme = str(site.raw).partition("://")[0].lower() if "://" in str(site.raw) else ""
            if scheme in ("vault", "openbao"):
                found.add("openbao")
    return tuple(p for p in CLOUD_AUTH_PLATFORMS if p in found)


def _single_build_id(contract_path: str) -> str:
    """The contract's build id when it declares exactly one build, else ""."""
    documents = _contract_documents(contract_path)
    if not documents:
        return ""
    builds = documents[0].get("builds") or []
    if isinstance(builds, list) and len(builds) == 1 and isinstance(builds[0], dict):
        build_id = builds[0].get("id")
        if isinstance(build_id, str):
            return build_id
    return ""


def _check_scheduler_destination(raw: str, scheduler: str) -> str:
    """``--scheduler-destination-default``, refused at generation time the way
    ``fluid schedule-sync`` would refuse it at run time. A relative path would
    resolve against whichever directory the stage runs in, so it must be
    absolute or a URL."""
    from .schedule_sync import _validate_destination

    raw = raw.strip()
    if "://" not in raw and not raw.startswith("/"):
        raise CLIError(
            1,
            "generate_ci_scheduler_destination_relative",
            {"destination": raw, "hint": "give an absolute path or a URL (file:///...)"},
        )
    _validate_destination(raw, scheduler or "airflow")
    return raw


def _import_drift_from_args(args: Any, add_ons: Tuple[str, ...]) -> Optional[Any]:
    """The ``import-drift`` settings from the ``--import-*`` flags: ``None``
    without the add-on. The flags and the add-on go together."""
    given = {flag: getattr(args, dest, None) for dest, flag in _IMPORT_FLAGS}
    if "import-drift" not in add_ons:
        stray = [flag for flag, value in given.items() if value is not None]
        if stray:
            raise CLIError(
                1,
                "generate_ci_import_flags_without_add_on",
                {"flags": stray, "hint": "these belong to --add import-drift"},
            )
        return None
    missing = [flag for flag in ("--import-tool", "--import-source") if given[flag] is None]
    if missing:
        raise CLIError(
            1,
            "generate_ci_import_drift_incomplete",
            {"missing": missing, "hint": "--add import-drift needs the tool and the source"},
        )
    from fluid_build.forge.core.pipeline_systems._thin import ImportDrift

    try:
        return ImportDrift(
            tool=str(given["--import-tool"]),
            source=str(given["--import-source"]),
            out=given["--import-out"] or "",
            split_by=given["--import-split-by"] or "",
            conventions=given["--import-conventions"] or "",
            dags=given["--import-dags"] or "",
        )
    except ValueError as exc:
        raise CLIError(1, "generate_ci_invalid_option", {"error": str(exc)})


def _check_fluid_env_default(raw: Optional[str]) -> Optional[str]:
    """``--fluid-env-default``, refused at generation time when a stage would
    refuse it at run time. ``None`` when the option is not given: the pipeline
    keeps ``dev``. A blank value is refused rather than read as ``dev``.

    Every stage passes FLUID_ENV to ``--env``, and two of them hold it to a
    grammar: ``fluid generate artifacts`` (stage 3, whose scheduled DAGs run
    ``fluid apply --env``) and ``fluid publish`` (stage 10). A default one of
    the pipeline's own stages refuses would fail every build that runs on the
    defaults, so it must be a name both accept: letters, digits, '.', '_' and
    '-', starting with a letter, at most 64 characters. ``check_env_name``
    applies both stages' validators, the same check ``PipelineConfig`` makes
    whoever built it; this adds the refusal of blank and the CLI's error.
    """
    if raw is None:
        return None
    from fluid_build.forge.core.pipeline_systems._base import check_env_name

    value = raw.strip()
    try:
        if not value:
            raise ValueError("--fluid-env-default takes an environment name, not blank")
        return check_env_name("--fluid-env-default", value)
    except ValueError as exc:
        raise CLIError(
            1,
            "generate_ci_fluid_env_default_invalid",
            {
                "error": str(exc),
                "hint": (
                    "use letters, digits, '.', '_' and '-', starting with a letter "
                    "(at most 64 characters): every stage passes it to --env"
                ),
            },
        )


def _echo_pipeline_summary(config: Any, jenkins_plugins: Optional[List[str]]) -> None:
    """What the generated pipeline installs and, for Jenkins, the plugins it needs."""
    from fluid_build import __version__
    from fluid_build.cli.console import cprint
    from fluid_build.forge.core.pipeline_systems._base import default_fluid_package_spec

    spec = config.fluid_package_spec or default_fluid_package_spec(config.package_extras)
    cprint(f"  |- FLUID_PACKAGE_SPEC default: {spec}", markup=False)
    if not config.fluid_package_spec and _is_development_version(__version__):
        cprint(
            f"  |  NOTE: {__version__} is a development build, which PyPI does not have: "
            "pass --fluid-package-spec (a wheel, a VCS URL or a release) for a pipeline "
            "that can install it.",
            markup=False,
        )
    if jenkins_plugins is not None:
        cprint(f"  |- Jenkins plugins required: {', '.join(jenkins_plugins)}", markup=False)


def _is_development_version(version: str) -> bool:
    try:
        from packaging.version import Version

        parsed = Version(version)
    except Exception:
        return True
    return parsed.is_devrelease or parsed.local is not None


#: Why ``--complexity`` is refused: one pipeline shape replaced its tiers.
_COMPLEXITY_REMOVED = (
    "--complexity was removed: fluid generate ci writes one pipeline shape, every stage a "
    "`fluid ship --stage N` step. Add the jobs the advanced and enterprise tiers carried "
    "with --add security, --add compliance and --add sbom."
)


def run(args, logger: logging.Logger) -> int:
    try:
        from fluid_build.forge.core.pipeline_templates import (
            PipelineConfig,
            PipelineProvider,
            PipelineTemplateGenerator,
        )

        # ``--list-engines`` is a discovery short-circuit. Walks the
        # shared registry and prints what engine / source / sink combos
        # the generator can produce pip-extras for. Useful when authoring
        # a new contract and wondering what's supported.
        if getattr(args, "list_engines", False):
            from fluid_build.cli.console import cprint
            from fluid_build.forge.core.pipeline_systems._engine_specs import (
                _DBT_PLATFORM_ADAPTERS,
                _DLT_SINK_EXTRAS,
                _DLT_SOURCE_EXTRAS,
                _MELTANO_SINK_PACKAGES,
                _MELTANO_SOURCE_PACKAGES,
                resolve_engine_bootstrap,
            )

            cprint("Engines recognised by ``fluid generate ci`` bootstrap:", markup=False)
            cprint("", markup=False)
            for engine in (
                "dlt",
                "airbyte",
                "meltano",
                "dbt",
                "duckdb",
                "debezium",
                "kafka_connect",
            ):
                cprint(f"  {engine}:", markup=False)
                if engine == "dlt":
                    cprint(
                        f"    sources:  {', '.join(sorted(_DLT_SOURCE_EXTRAS))}",
                        markup=False,
                    )
                    cprint(
                        f"    sinks:    {', '.join(sorted(_DLT_SINK_EXTRAS))}",
                        markup=False,
                    )
                elif engine == "meltano":
                    cprint(
                        f"    sources:  {', '.join(sorted(_MELTANO_SOURCE_PACKAGES))}",
                        markup=False,
                    )
                    cprint(
                        f"    sinks:    {', '.join(sorted(_MELTANO_SINK_PACKAGES))}",
                        markup=False,
                    )
                elif engine == "dbt":
                    cprint(
                        f"    sinks:    {', '.join(sorted(_DBT_PLATFORM_ADAPTERS))}",
                        markup=False,
                    )
                # Sample resolution for the most common combo.
                sample = resolve_engine_bootstrap(
                    engine,
                    source_kind="postgres" if engine in ("dlt", "meltano") else None,
                    sink_platform="snowflake",
                )
                cprint(
                    f"    example pip: {' '.join(sample.packages) if sample.packages else '(none — JVM or runtime-only)'}",
                    markup=False,
                )
                cprint("", markup=False)
            cprint(
                "Add new entries in fluid_build/forge/core/pipeline_systems/_engine_specs.py",
                markup=False,
            )
            return 0

        system = getattr(args, "system", "gitlab")
        canonical = _SYSTEM_ALIASES.get(system, system)
        try:
            provider = PipelineProvider(canonical)
        except ValueError:
            raise CLIError(
                1,
                "generate_ci_unknown_system",
                {"system": system, "choices": sorted(_SYSTEM_ALIASES.keys())},
            )

        if getattr(args, "complexity", None) is not None:
            raise CLIError(2, "generate_ci_complexity_removed", {"message": _COMPLEXITY_REMOVED})
        add_ons = tuple(getattr(args, "add", None) or ())
        import_drift = _import_drift_from_args(args, add_ons)
        from fluid_build.cli._pipeline_files import detect_default_branch, warn_legacy_ci_files

        default_branch = getattr(args, "default_branch", None) or detect_default_branch()

        contract_path = getattr(args, "contract", None) or "contract.fluid.yaml"
        workdir, pipeline_contract = _pipeline_location(contract_path)
        _refuse_unresolved_refs(contract_path)
        # Stage 3 runs unless the operator turns it off. It is not inferred
        # from builds[].pattern: `fluid generate artifacts` succeeds on a
        # contract whose every build is a reference build and still writes the
        # policy bindings and schedule that stages 4, 8 and 11 read.
        generates_artifacts = not getattr(args, "no_generate_artifacts", False)

        install_mode = getattr(args, "install_mode", "pypi") or "pypi"
        # ``--default-publish-target`` is opt-in: None/empty → emit the
        # bare ``${PUBLISH_TARGETS}`` form (pre-flag behaviour). A
        # non-empty value activates the ``${PUBLISH_TARGETS:-<value>}``
        # shell fallback.
        raw_default_publish = getattr(args, "default_publish_target", None)
        default_publish_target = (
            raw_default_publish.strip()
            if isinstance(raw_default_publish, str) and raw_default_publish.strip()
            else None
        )
        verify_strict_default_arg = getattr(args, "verify_strict_default", None)
        publish_stage_default_arg = getattr(args, "publish_stage_default", None)

        # Engine context drives the bootstrap stage's per-engine pip
        # install. Parsing failures degrade gracefully — the bootstrap
        # falls back to "no engine extras" and the operator sets
        # FLUID_EXTRA_PIP_SPECS at build time.
        engine_context = _extract_engine_context(contract_path)

        # Operator can override the runner-host loopback target via CLI
        # flag. Default empty = don't emit the env var (fine for prod
        # CI runners where source.connection.host points at a real
        # hostname). Lab-style demos using ``host: localhost`` set this
        # to ``host.docker.internal`` (Docker Desktop) or the bridge IP.
        runner_host_override = getattr(args, "runner_host_override", "") or ""

        scheduler_default = getattr(args, "scheduler_default", None) or ""
        raw_destination = getattr(args, "scheduler_destination_default", None) or ""
        scheduler_destination = (
            _check_scheduler_destination(raw_destination, scheduler_default)
            if raw_destination.strip()
            else ""
        )
        raw_spec = getattr(args, "fluid_package_spec", None)
        fluid_package_spec = raw_spec.strip() if isinstance(raw_spec, str) else ""
        if raw_spec is not None and (not fluid_package_spec or fluid_package_spec[0] == "-"):
            raise CLIError(
                1,
                "generate_ci_package_spec_invalid",
                {"hint": "--fluid-package-spec takes a pip requirement, not blank or an option"},
            )
        image = getattr(args, "image", None)
        if image is not None and canonical != "tekton":
            raise CLIError(
                1,
                "generate_ci_image_unsupported",
                {"system": system, "hint": "--image sets the Tekton Task image (--system tekton)"},
            )
        schedule_sync_default_arg = getattr(args, "schedule_sync_default", None)
        fluid_env_default = _check_fluid_env_default(getattr(args, "fluid_env_default", None))

        config = PipelineConfig(
            provider=provider,
            add_ons=add_ons,
            import_drift=import_drift,
            default_branch=default_branch,
            workdir=workdir,
            contract_path=pipeline_contract,
            fluid_package_spec=fluid_package_spec or None,
            package_extras=_contract_package_extras(contract_path),
            cloud_auth=_contract_cloud_auth(contract_path),
            apply_mode_default=getattr(args, "apply_mode_default", None),
            apply_build_id_default=_single_build_id(contract_path),
            schedule_sync_default=bool(schedule_sync_default_arg),
            scheduler_default=scheduler_default,
            scheduler_destination_default=scheduler_destination,
            diff_last_applied=bool(getattr(args, "diff_last_applied", None)),
            fluid_env_default=fluid_env_default,
            generates_artifacts=generates_artifacts,
            image=image,
            install_mode=install_mode,
            default_publish_target=default_publish_target,
            engine=engine_context.get("engine"),
            source_kind=engine_context.get("source_kind"),
            sink_platform=engine_context.get("sink_platform"),
            runner_host_override=runner_host_override,
            verify_strict_default=(
                True if verify_strict_default_arg is None else bool(verify_strict_default_arg)
            ),
            publish_stage_default=(
                False if publish_stage_default_arg is None else bool(publish_stage_default_arg)
            ),
        )
        try:
            files = PipelineTemplateGenerator().generate_pipeline(config)
        except ValueError as exc:
            # A generator option (or the contract's path) the pipeline cannot
            # carry: refused before anything is written.
            raise CLIError(1, "generate_ci_invalid_option", {"error": str(exc)})
        if not files:
            raise CLIError(
                1,
                "generate_ci_empty",
                {"system": system, "hint": "Template returned no files."},
            )

        # ``--out`` rewrites the *primary* file's path. Non-primary
        # files (Tekton's ``tekton/tasks.yaml``, GitHub's
        # ``.env.ci.example``) keep their canonical paths so downstream
        # tooling finds them where expected. Log a hint when the system
        # emits multiple files so operators know the override only
        # touched the main one.
        out_override = getattr(args, "out", None)
        primary = _PRIMARY_OUTPUT.get(canonical)
        if out_override:
            if primary and primary in files:
                files = {
                    (out_override if rel == primary else rel): content
                    for rel, content in files.items()
                }
                if len(files) > 1:
                    info(
                        logger,
                        "generate_ci_out_secondary_files_retained",
                        system=system,
                        primary=out_override,
                    )
            elif len(files) == 1:
                only_key = next(iter(files))
                files = {out_override: files[only_key]}
            else:
                info(
                    logger,
                    "generate_ci_out_ignored_multifile",
                    system=system,
                    file_count=len(files),
                )
        for rel, content in sorted(files.items()):
            directory = os.path.dirname(rel)
            if directory:
                os.makedirs(directory, exist_ok=True)
            atomic_write(rel, content)
            info(
                logger,
                "generate_ci_ok",
                out=rel,
                system=system,
                primary=(rel == primary or rel == out_override),
            )

        # Human-readable terminal echo — unambiguous single line so
        # operators see at a glance which install mode the generated
        # CI file expects. Only emitted for systems that actually
        # consume the install-mode flag (currently Jenkins only); for
        # other systems it's a no-op.
        left = warn_legacy_ci_files(canonical, list(files))
        if left:
            info(logger, "generate_ci_legacy_files", files=left)

        if canonical == "jenkins":
            from fluid_build.forge.core.pipeline_systems.jenkins import JenkinsTemplate

            primary_path = out_override or primary
            _echo_install_mode_summary(install_mode, primary_path)
            _echo_pipeline_summary(config, JenkinsTemplate.required_plugins(config))

        return 0
    except CLIError:
        raise
    except Exception as e:
        raise CLIError(1, "generate_ci_failed", {"error": str(e)})
