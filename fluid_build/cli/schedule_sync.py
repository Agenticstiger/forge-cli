# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid schedule-sync`` — pipeline stage 11 (Path A).

Pushes DAG files emitted by ``fluid generate schedule`` / ``fluid generate
artifacts`` to a scheduler backend. Dispatches via ``subprocess.run`` to
native scheduler CLIs that the deploying host must have installed
(``aws``, ``gcloud``, ``astro``, ``prefect``, ``dagster-cloud``, ``rsync``,
``scp``, ``gsutil``, ``az``).

Stage-11 is a **no-op for Path-B scheduling** (``orchestration.engine`` in
``eventbridge``, ``snowflake_tasks``, ``mwaa-native``): those engines embed
the schedule into ``plan.json`` so stage-7 apply executes them alongside
DDL. Stage-11 is only meaningful for DAG-push engines (``airflow``,
``prefect``, ``dagster``) and their hosted variants (``mwaa``,
``composer``, ``astronomer``).

Security posture (high level — detailed notes inline at each touchpoint):

* **Never** invokes the shell. Every dispatch builds ``argv`` as a list
  and calls ``subprocess.run(argv, shell=False, check=False)``.
* User-controlled strings that flow into ``argv`` (``--destination``,
  ``--environment-name``, ``--workspace``, ``--location``) are validated
  against a strict whitelist before reaching ``argv``. The whitelist
  rejects shell metacharacters and path separators where they do not
  belong.
* ``--dags-dir`` is resolved + validated via
  :func:`fluid_build.cli.security.validate_input_file` (extension
  whitelist, forbidden-path gate, depth cap). Directory contents are not
  individually scanned — that is the scheduler CLI's responsibility.
* Subprocess ``argv`` is logged through :func:`auth._sanitize_argv` so
  credential-bearing flags (e.g. ``--password``) are redacted — even
  though this command does not pass them itself, defence-in-depth
  protects against future regressions that add such flags.
* ``--dry-run`` short-circuits before subprocess invocation and emits
  the (redacted) planned argv. Nothing about the underlying system
  state changes.
* Deleting at the destination is scoped (``--delete-scope``, default
  ``product``). Each top-level directory of ``--dags-dir`` is one product's
  DAGs (``fluid generate artifacts`` writes ``schedule/<product-id>/``) and is
  mirrored into the same-named directory of the destination, so stale DAGs
  are removed there and nowhere else: a shared DAG root keeps every other
  product's files. ``destination`` mirrors the whole ``--dags-dir`` onto the
  destination and deletes everything else in it; ``none`` copies and
  deletes nothing. This applies to the transports that delete (file, ssh,
  git+ssh, s3 and gs for airflow; s3 for mwaa); az, scp, composer,
  astronomer, prefect and dagster never delete and ignore it.
* An env's DAGs are ``<product-id>__<env>/`` (dag ids
  ``<product>__<env>__<build>``); forge-cli 0.16.7 and earlier wrote them to
  ``<product-id>/`` as ``<product>__<build>``. Under ``--delete-scope product``
  the first sync after the upgrade retires those old DAGs, the ones rendered
  for the same product and env, where the destination can be read here (a
  local path, a git+ssh clone). Every other transport prints the one step
  left to do, and the report lists each case (``superseded_scopes``).
* ``--nothing-scheduled <product-id>`` pushes nothing. ``fluid ship`` passes it
  for a product that no longer has a build to schedule: its DAGs would stay and
  keep starting runs. Only files that carry forge's own mark for that product
  and ``--env`` go (``fluid_apply.rendered_dag_of``), from that product's
  directory, where the destination can be read as above.

CLI surface::

    fluid schedule-sync --scheduler {airflow|mwaa|composer|astronomer|prefect|dagster}
                        {--dags-dir <path> | --nothing-scheduled <product-id>}
                        [--destination <url-or-path>]        # airflow URL-scheme dispatch
                        [--environment-name <name>]          # mwaa / composer / astronomer
                        [--location <region>]                # composer GCP region
                        [--workspace <name>]                 # prefect / dagster-cloud
                        [--env <dev|stg|prd>]
                        [--delete-scope {product|destination|none}]  # default product
                        [--dry-run]
                        [--timeout <seconds>]                # per-subprocess, default 600, hard cap 3600
                        [--report <path>]                    # JSON result summary
                        [--airflow-url <url>]                # then wait until Airflow parsed them
                        [--airflow-api {auto|v1|v2}]         # REST dialect, default auto-detect
                        [--airflow-wait <seconds>]           # default 600, cap 3600
                        [--airflow-bundle <name>]            # Airflow 3 DAG bundle
                        [--airflow-bundle-version <version>] # default: the commit a git+ssh push made
                        [--check-only]                       # check, push nothing

The Airflow check (``--airflow-url``, ``cli/_schedule_sync_airflow.py``) works on Airflow
2 (``/api/v1``, HTTP Basic or a bearer token) and Airflow 3 (``/api/v2``, a JWT from
``/auth/token`` or a bearer token). It runs a preflight before the push (version,
sign-in, one read), so a check that cannot run pushes nothing, then waits until each
pushed file is parsed with no import error: on an Airflow 3 Git bundle, its DAGs at the
pushed commit; otherwise two parses after the sync. Exit 1 when a file fails to import
or is not parsed in time; the report's ``airflow_check`` block names each file.
"""

from __future__ import annotations

import argparse
import ast
import functools
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from fluid_build.cli._common import CLIError, write_report
from fluid_build.cli.auth import _sanitize_argv
from fluid_build.cli.console import cprint
from fluid_build.observability.secret_redactor import redact_secret_text
from fluid_build.observability.tracing import traced_stage
from fluid_build.util.release_record import clean

COMMAND = "schedule-sync"
logger = logging.getLogger(__name__)

# -----------------------------------------------------------------------------
# Constants
# -----------------------------------------------------------------------------

_SCHEDULERS = ("airflow", "mwaa", "composer", "astronomer", "prefect", "dagster")

# Strict identifier for environment/workspace/location values that flow into
# argv. Matches what the scheduler CLIs themselves accept, and refuses
# anything that could be a shell-meta or path-separator injection vector
# (``;`` ``&`` ``|`` ``$`` `` `` ``\`` ``/`` etc.). Note that ``:`` and ``.``
# are allowed because GCP locations look like ``us-central1`` and MWAA bucket
# names can contain dots.
_SAFE_IDENT_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,128}$")

# URL schemes we accept for ``--destination`` with ``--scheduler airflow``.
# ``git+ssh`` is a two-token scheme that ``urlparse`` returns whole; we
# validate the URL shape before handing to ``git`` / ``rsync`` / ``scp``.
_AIRFLOW_URL_SCHEMES = {
    "s3",  # AWS S3 — dispatched to ``aws s3 sync``
    "gs",  # GCS — dispatched to ``gsutil -m rsync``
    "az",  # Azure Blob — dispatched to ``az storage blob upload-batch``
    "ssh",  # SSH rsync — ``rsync -av -e ssh``
    "scp",  # plain scp — ``scp -r``
    "file",  # local filesystem — ``rsync -av --delete``
    "git+ssh",  # git-over-ssh — clone / commit / push
}

_DEFAULT_TIMEOUT = 600
_MAX_TIMEOUT = 3600

# ``--airflow-*`` (the Airflow check). The env names are the ones
# ``cli/_airflow_api.py`` reads; that module is imported only when the check runs, so
# the help text spells them here (tests/cli/test_schedule_sync_airflow.py pins both).
_DEFAULT_AIRFLOW_WAIT = 600
_AIRFLOW_API_CHOICES = ("auto", "v1", "v2")
_AIRFLOW_TOKEN_REF_ENV = "FLUID_AIRFLOW_TOKEN_REF"
_AIRFLOW_CREDENTIAL_REF_ENV = "FLUID_AIRFLOW_CREDENTIAL_REF"

# ``--delete-scope`` values; see the module docstring.
_DELETE_SCOPES = ("product", "destination", "none")
_DEFAULT_DELETE_SCOPE = "product"

# A product directory's name is appended to the destination path or URL, so
# it gets the strict identifier grammar with no leading ``.`` (no ``..``, no
# hidden directories) and no leading ``-`` (no option smuggling).
_SCOPE_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\-]{0,127}$")
# Bytecode caches are not DAGs and are never mirrored.
_IGNORED_SCOPE_DIRS = frozenset({"__pycache__"})


# -----------------------------------------------------------------------------
# argparse registration
# -----------------------------------------------------------------------------


def register(subparsers: argparse._SubParsersAction) -> None:
    p = subparsers.add_parser(
        COMMAND,
        help="Push DAG files to a scheduler (pipeline stage 11, Path A)",
        description=(
            "Stage-11 of the 11-stage pipeline. Dispatches DAG files produced "
            "by ``fluid generate schedule`` to a scheduler backend. Stage-11 "
            "is a no-op for Path-B engines (eventbridge, snowflake_tasks) — "
            "those embed schedule actions into plan.json for stage-7 apply."
        ),
        epilog=(
            "Examples:\n"
            "  # Airflow, local filesystem destination (rsync). Each product directory\n"
            "  # under --dags-dir is mirrored into /opt/airflow/dags/<product-id>/;\n"
            "  # other products' DAGs in /opt/airflow/dags/ are left alone.\n"
            "  fluid schedule-sync --scheduler airflow --dags-dir dist/artifacts/schedule/ \\\n"
            "                      --destination /opt/airflow/dags/\n\n"
            "  # A destination this product owns alone: mirror onto all of it\n"
            "  fluid schedule-sync --scheduler airflow --dags-dir dags/ \\\n"
            "                      --destination /opt/airflow/dags/ --delete-scope destination\n\n"
            "  # Airflow, S3 destination (aws s3 sync)\n"
            "  fluid schedule-sync --scheduler airflow --dags-dir dist/artifacts/schedule/ \\\n"
            "                      --destination s3://my-airflow-bucket/dags/\n\n"
            "  # MWAA\n"
            "  fluid schedule-sync --scheduler mwaa --dags-dir dist/artifacts/schedule/ \\\n"
            "                      --destination s3://mwaa-env-bucket/dags/\n\n"
            "  # Composer\n"
            "  fluid schedule-sync --scheduler composer --dags-dir dist/artifacts/schedule/ \\\n"
            "                      --environment-name my-env --location us-central1\n\n"
            "  # Astronomer (uses astro CLI config in cwd)\n"
            "  fluid schedule-sync --scheduler astronomer --dags-dir dist/artifacts/schedule/\n\n"
            "  # Prefect\n"
            "  fluid schedule-sync --scheduler prefect --dags-dir dist/artifacts/schedule/ \\\n"
            "                      --workspace production\n\n"
            "  # Dagster Cloud\n"
            "  fluid schedule-sync --scheduler dagster --dags-dir dist/artifacts/schedule/ \\\n"
            "                      --workspace prod-deployment\n\n"
            "  # Push, then wait until Airflow (2 or 3, detected) has parsed the files; on an\n"
            "  # Airflow 3 Git DAG bundle, until their DAGs are at the pushed commit\n"
            "  fluid schedule-sync --scheduler airflow --dags-dir dags/ "
            "--airflow-url https://airflow.example.org \\\n"
            "                      --destination git+ssh://git@git.example.org/data/dags.git\n\n"
            "  # Your own deploy put the files in place: only check them\n"
            "  fluid schedule-sync --scheduler airflow --dags-dir dags/ --check-only \\\n"
            "                      --airflow-url https://airflow.example.org\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "--scheduler",
        required=True,
        choices=list(_SCHEDULERS),
        help="Target scheduler. mwaa/composer/astronomer are hosted Airflow variants.",
    )
    what = p.add_mutually_exclusive_group(required=True)
    what.add_argument(
        "--dags-dir",
        help="Directory containing DAG files to push (typically dist/artifacts/schedule/).",
    )
    what.add_argument(
        "--nothing-scheduled",
        metavar="PRODUCT_ID",
        help=(
            "Push nothing: the product has nothing to schedule any more, so retire the DAGs "
            "forge rendered for it and --env at the destination. Only a local path and "
            "git+ssh:// can be read here; for any other, the step that is left is printed."
        ),
    )
    p.add_argument(
        "--destination",
        default=None,
        help=(
            "Destination URL or path for airflow scheduler. Supports "
            "s3://, gs://, az://, file://, ssh://, scp://, git+ssh://, or a "
            "plain local path. Required when --scheduler=airflow or mwaa."
        ),
    )
    p.add_argument(
        "--environment-name",
        default=None,
        help="Environment/deployment name for composer / astronomer / mwaa.",
    )
    p.add_argument(
        "--location",
        default=None,
        help="GCP region for composer (e.g. us-central1, europe-west1).",
    )
    p.add_argument(
        "--workspace",
        default=None,
        help="Prefect workspace or dagster-cloud deployment name.",
    )
    p.add_argument(
        "--env",
        default=os.environ.get("FLUID_ENV", "dev"),
        help="Logical deployment env tag for logging/report (default: $FLUID_ENV or dev).",
    )
    p.add_argument(
        "--delete-scope",
        choices=list(_DELETE_SCOPES),
        default=_DEFAULT_DELETE_SCOPE,
        help=(
            "Where stale DAGs may be deleted at the destination. 'product' (default): "
            "every top-level directory of --dags-dir is one product's DAGs and is "
            "mirrored into the same-named directory of the destination; nothing "
            "outside those directories is touched, and loose files at the top of "
            "--dags-dir are refused. 'destination': mirror --dags-dir onto the whole "
            "destination, deleting everything else there (only for a destination "
            "this product owns alone). 'none': copy, delete nothing. Applies to "
            "file, ssh, git+ssh, s3 and gs destinations; the others never delete."
        ),
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Log the planned subprocess argv (with secrets redacted) without executing.",
    )
    p.add_argument(
        "--timeout",
        type=int,
        default=_DEFAULT_TIMEOUT,
        help=f"Per-subprocess timeout in seconds (default {_DEFAULT_TIMEOUT}, max {_MAX_TIMEOUT}).",
    )
    p.add_argument(
        "--report",
        default=None,
        help="Optional path to write a JSON result summary.",
    )
    # ── Supply-chain gate (opt-in) ────────────────────────────────────
    p.add_argument(
        "--bundle",
        default=None,
        help=(
            "Optional: path to the tgz bundle the DAGs were generated "
            "from. When paired with ``--verify-signature``, the bundle "
            "signature is verified BEFORE dispatching DAGs to the "
            "scheduler \u2014 unsigned / tampered bundles are refused. "
            "Unused when --verify-signature is not set."
        ),
    )
    p.add_argument(
        "--verify-signature",
        action="store_true",
        default=False,
        help=(
            "Before pushing DAGs to the scheduler, verify the bundle's "
            "Sigstore signature via ``cosign verify-blob``. Requires "
            "``--bundle <path>`` pointing at the signed tgz. Verification "
            "failure aborts the sync with exit 1 \u2014 production scheduler "
            "endpoints must never receive DAGs from an untrusted source. "
            "Supports both keyless (default) and keyed (``--verify-key``) "
            "verification to match the two ``bundle --sign`` modes."
        ),
    )
    p.add_argument(
        "--verify-key",
        default=None,
        help=(
            "Keyed-mode verification public key (path or KMS URI) for "
            "``--verify-signature``. Matches bundles signed with "
            "``bundle --sign --sign-key``. Selects keyed verification "
            "over the default keyless Fulcio-cert verification. "
            "Needs --verify-signature: given without it, schedule-sync exits 2."
        ),
    )
    p.add_argument(
        "--verify-certificate-identity",
        default=None,
        help=(
            "Keyless --verify-signature: the signer's exact certificate identity "
            "(with --verify-certificate-oidc-issuer). Keyless verification names its "
            "signer, exactly or by regexp: there is no default."
        ),
    )
    p.add_argument(
        "--verify-certificate-oidc-issuer",
        default=None,
        help="Keyless --verify-signature: the signer's exact OIDC issuer.",
    )
    p.add_argument(
        "--verify-identity-regexp",
        default=None,
        help=(
            "Keyless --verify-signature: a regexp the signer's certificate identity "
            "must match (e.g. 'https://github.com/<your-org>/.*'), instead of "
            "--verify-certificate-identity."
        ),
    )
    p.add_argument(
        "--verify-oidc-issuer-regexp",
        default=None,
        help=(
            "Keyless --verify-signature: a regexp the signer's OIDC issuer must match "
            "(e.g. 'https://token.actions.githubusercontent.com'), instead of "
            "--verify-certificate-oidc-issuer."
        ),
    )
    p.add_argument(
        "--git-commit-author",
        default=None,
        help=(
            "Override the git commit author for git+ssh:// destinations, "
            "in 'Name <email@host>' format. When unset, git uses the "
            "runner's user.name/user.email from git config. Recommended "
            "for CI / service-account use so commits are attributable to "
            "a deterministic identity (e.g., 'fluid-bot <bot@example.com>')."
        ),
    )
    _add_airflow_check_flags(p)
    p.set_defaults(func=run)


def _add_airflow_check_flags(p: argparse.ArgumentParser) -> None:
    """``--airflow-*`` and ``--check-only``: wait until Airflow parsed the pushed files."""
    check = p.add_argument_group(
        "Airflow check (Airflow 2 and 3)",
        "After the push, wait until Airflow has parsed the pushed files with no import error.",
    )
    check.add_argument(
        "--airflow-url",
        default=None,
        help=(
            "Airflow API server URL (on Airflow 2, the webserver). Checks version and sign-in "
            "before the push (nothing is pushed if that fails), then waits until Airflow has "
            "parsed the pushed files with no import error. Credentials are secret "
            f"references in the operator environment: {_AIRFLOW_TOKEN_REF_ENV} (an API "
            f"token) or {_AIRFLOW_CREDENTIAL_REF_ENV} (user:password; HTTP Basic on "
            "Airflow 2, a token from /auth/token on Airflow 3), e.g. env://NAME. https, or "
            "http to localhost (FLUID_AIRFLOW_ALLOW_INSECURE_HTTP=true allows other hosts)."
        ),
    )
    check.add_argument(
        "--airflow-api",
        choices=list(_AIRFLOW_API_CHOICES),
        default="auto",
        help="REST dialect: v2 (Airflow 3), v1 (Airflow 2), or auto to detect it.",
    )
    check.add_argument(
        "--airflow-wait",
        type=int,
        default=_DEFAULT_AIRFLOW_WAIT,
        help=(
            "Seconds to wait for the parse (at most 3600). "
            "Airflow lists new files every dag_dir_list_interval (Airflow 2) or "
            "refresh_interval (Airflow 3), 300 s by default."
        ),
    )
    check.add_argument(
        "--airflow-bundle",
        default=None,
        help="Airflow 3 DAG bundle the files belong to: DAGs and import errors of other bundles are ignored.",
    )
    check.add_argument(
        "--airflow-bundle-version",
        default=None,
        help=(
            "Wait until the pushed DAGs report this bundle version (Airflow 3, a versioned "
            "bundle; a commit may be abbreviated to 7 or more hex digits). Default: the "
            "commit a git+ssh push made, where the bundle is versioned."
        ),
    )
    check.add_argument(
        "--check-only",
        action="store_true",
        help="Push nothing; only check the files under --dags-dir in Airflow (after your own deploy).",
    )


# -----------------------------------------------------------------------------
# Input validation helpers
# -----------------------------------------------------------------------------


def _validate_safe_ident(value: str, field: str) -> str:
    """Reject anything that isn't a strict identifier.

    Shell-meta and path-separator chars are refused here — before the
    value reaches ``argv`` — because the underlying scheduler CLIs expect
    plain identifiers and a malicious value could otherwise bleed into
    subsequent argv positions if a future refactor ever switched to
    ``shell=True``.
    """
    if not _SAFE_IDENT_RE.fullmatch(value):
        raise CLIError(
            2,
            "schedule_sync_invalid_ident",
            {
                "field": field,
                "value": value,
                "hint": "must match ^[A-Za-z0-9_.-]{1,128}$",
            },
        )
    return value


def _validate_dags_dir(raw: str) -> Path:
    """Resolve, confirm-directory, and enforce the dir is non-empty.

    We deliberately do NOT walk the tree to enforce an extension whitelist —
    schedulers accept a mix of ``.py``, ``.yaml``, ``.json``, ``requirements.txt``
    and custom files. The downstream CLI (aws s3 sync, gsutil rsync, rsync,
    astro) has its own file validation. Our job is: directory exists, is
    readable, not empty.
    """
    path = Path(raw).resolve()
    if not path.exists():
        raise CLIError(2, "schedule_sync_dags_dir_missing", {"path": str(path)})
    if not path.is_dir():
        raise CLIError(2, "schedule_sync_dags_dir_not_directory", {"path": str(path)})
    # Refuse the root and well-known system dirs as a defence-in-depth
    # catch — a user typing ``--dags-dir /`` almost certainly means
    # something else, and a scheduler sync from ``/`` would be ruinous.
    sensitive = {Path("/"), Path("/etc"), Path("/private/etc"), Path("/usr"), Path("/var")}
    if path in sensitive:
        raise CLIError(
            2,
            "schedule_sync_dags_dir_refuses_system_path",
            {"path": str(path)},
        )
    # Empty dir is almost always a mistake (forgot to run generate schedule).
    # Fail loud rather than sync an empty tree that would delete all DAGs
    # on the destination (many sync tools default to ``--delete``).
    try:
        if not any(path.iterdir()):
            raise CLIError(
                2,
                "schedule_sync_dags_dir_empty",
                {
                    "path": str(path),
                    "hint": "run ``fluid generate schedule`` first",
                },
            )
    except PermissionError as exc:
        raise CLIError(
            2,
            "schedule_sync_dags_dir_not_readable",
            {"path": str(path), "error": str(exc)},
        ) from exc
    return path


def _netloc_holds_password(parsed: Any) -> bool:
    """True when an ssh or scp destination carries ``user:password@`` or a port.

    A ``/``, ``?`` or ``#`` inside the password ends the netloc early, so ``parsed.password``
    alone misses it: ``ssh://u:pa/ss@h/x`` has netloc ``u:pa``, and ``ssh://u:123/456@h/x`` has
    netloc ``u:123``, which reads as a port. A port is refused too: rsync and scp read
    ``host:2222:/path`` as host ``host``, so it never worked (set ``Port`` in ``~/.ssh/config``).
    """
    if parsed.password is not None:
        return True
    if parsed.netloc.rpartition("@")[2].endswith(":"):
        return True  # ``host:`` with an empty port reads as rsync's daemon syntax (``host::``)
    try:
        return parsed.port is not None  # a port that is not a number raises ValueError
    except ValueError:
        return True


def _validate_destination(raw: str, scheduler: str) -> Tuple[str, Optional[str]]:
    """Return ``(scheme, normalized)`` for airflow-family dispatch.

    A bare path with no scheme is treated as ``file://`` — convenient for
    local rsync against a bind-mounted airflow ``dags/`` dir. Any other
    unknown scheme is rejected.
    """
    if not raw:
        raise CLIError(
            2,
            "schedule_sync_destination_required",
            {"scheduler": scheduler},
        )

    # Strip wrapping quotes that some CI systems leak through.
    raw = raw.strip()
    if not raw:
        raise CLIError(
            2,
            "schedule_sync_destination_required",
            {"scheduler": scheduler, "note": "empty after strip"},
        )

    # Accept bare absolute / relative paths as file://
    if "://" not in raw:
        # rsync reads ``host:/path`` as a remote when a ``:`` comes before the
        # first ``/``. Resolved as a local path it would be created here and
        # the sync would "succeed" without reaching the host (and a password
        # in it would land in a folder name), so it is refused by name.
        if ":" in raw.split("/", 1)[0]:
            raise CLIError(
                2,
                "schedule_sync_destination_remote_without_scheme",
                {
                    "hint": (
                        "a destination with ':' before its first '/' reads as host:/path; "
                        "write ssh://user@host/path for a remote, or ./<name> for a local "
                        "folder whose name holds a ':'"
                    ),
                },
            )
        # Must be a path — resolve and coerce to file:// form so downstream
        # uses a consistent code path.
        local = Path(raw).resolve()
        return ("file", str(local))

    parsed = urlparse(raw)
    scheme = parsed.scheme.lower()
    if scheme not in _AIRFLOW_URL_SCHEMES:
        raise CLIError(
            2,
            "schedule_sync_destination_scheme_unsupported",
            {
                "scheduler": scheduler,
                "scheme": scheme,
                "allowed": sorted(_AIRFLOW_URL_SCHEMES),
            },
        )

    # A password in an ssh or scp destination would be printed in the argv
    # line and written to ``--report`` (rsync's ``user:pw@host:/path`` form
    # is not a URL, so no redactor reads it). Refuse it, as git+ssh does
    # (:func:`_git_ssh_clone_url`). The error never echoes the destination.
    if scheme in ("ssh", "scp") and _netloc_holds_password(parsed):
        raise CLIError(
            2,
            "schedule_sync_destination_embedded_credentials",
            {
                "scheme": scheme,
                "hint": (
                    "use ssh keys or the ssh agent instead of a password in the destination, "
                    "and set a non-default port as Port in ~/.ssh/config"
                ),
            },
        )

    # SECURITY: reject netloc beginning with a hyphen — scp/rsync argv
    # parsers treat any element starting with ``-`` as an option flag
    # regardless of shell quoting (this is argv-level parsing, not
    # shell-level), so ``scp://-oProxyCommand=…/path`` would smuggle
    # ``-oProxyCommand=<cmd>`` into the scp argv and OpenSSH would run
    # ``<cmd>`` locally to establish the connection (CVE-2020-15778
    # class). urlparse does NOT reject this; the whitelist further down
    # in :func:`_validate_safe_ident` never runs on netloc. This gate
    # plus the ``--`` end-of-options marker inserted in
    # :func:`_airflow_dispatch` / :func:`_mwaa_dispatch` form a
    # defence-in-depth pair — either alone is sufficient, but together
    # they close both the validation and the argv-construction sides of
    # the hole.
    if parsed.netloc.startswith("-"):
        raise CLIError(
            2,
            "schedule_sync_destination_hyphen_netloc",
            {
                "raw": raw,
                "netloc": parsed.netloc,
                "reason": (
                    "destination netloc may not start with '-' — this is a "
                    "scp/rsync/ssh option-smuggling vector (CVE-2020-15778 class)"
                ),
            },
        )

    # Any shell metacharacter past the scheme is suspicious. The
    # SCP / SSH forms accept ``user@host`` but not spaces or semicolons.
    if any(c in raw for c in (";", "|", "&", "`", "$", "\n", "\r")):
        raise CLIError(
            2,
            "schedule_sync_destination_shell_metacharacter",
            {"raw": raw},
        )

    if scheme == "file":
        # ``file://<host>/path`` has an authority the dispatch would strip as part of the path
        # (the root would become the relative ``<host>/path`` under the cwd, and be created).
        if parsed.netloc not in ("", "localhost"):
            raise CLIError(
                2,
                "schedule_sync_destination_file_host",
                {
                    "hint": (
                        "a file:// destination takes a path (file:///opt/airflow/dags), not a "
                        "host; use ssh://user@host/path for a remote folder"
                    ),
                },
            )
        if parsed.netloc:
            return (scheme, "file://" + parsed.path)

    return (scheme, raw)


def _delete_scope(args: argparse.Namespace) -> str:
    scope = getattr(args, "delete_scope", None) or _DEFAULT_DELETE_SCOPE
    if scope not in _DELETE_SCOPES:  # defensive: argparse choices enforce this
        raise CLIError(
            2,
            "schedule_sync_invalid_delete_scope",
            {"value": scope, "allowed": list(_DELETE_SCOPES)},
        )
    return str(scope)


def _product_scopes(dags_dir: Path) -> List[str]:
    """The product directories at the top of ``dags_dir``, sorted.

    Refuses a loose file (there is no product directory to confine its
    deletions to), a symlink (rsync would follow it on the way out) and a
    name that is not a plain identifier.
    """
    scopes: List[str] = []
    loose: List[str] = []
    for entry in sorted(dags_dir.iterdir(), key=lambda p: p.name):
        if entry.is_dir() and entry.name in _IGNORED_SCOPE_DIRS:
            continue
        if entry.is_symlink():
            raise CLIError(
                2,
                "schedule_sync_dags_dir_symlink",
                {"path": str(entry), "hint": "product directories must be real directories"},
            )
        if not entry.is_dir():
            loose.append(entry.name)
            continue
        if not _SCOPE_NAME_RE.fullmatch(entry.name):
            raise CLIError(
                2,
                "schedule_sync_invalid_product_dir",
                {
                    "name": entry.name,
                    "hint": "must match ^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$",
                },
            )
        scopes.append(entry.name)
    if loose or not scopes:
        raise CLIError(
            2,
            "schedule_sync_dags_dir_not_product_scoped",
            {
                "dags_dir": str(dags_dir),
                "loose_files": loose[:10],
                "hint": (
                    "--delete-scope product (the default) mirrors each top-level "
                    "directory of --dags-dir into the same-named directory of the "
                    "destination, so it never deletes another product's DAGs. Put the "
                    "files in a <product-id>/ directory (fluid generate artifacts does; "
                    "for fluid generate schedule use -o <dags-dir>/<product-id>/), "
                    "or pass --delete-scope none to copy without deleting, or "
                    "--delete-scope destination to mirror onto (and delete everything "
                    "else in) the whole destination"
                ),
            },
        )
    return scopes


def _sync_units(dags_dir: Path, args: argparse.Namespace) -> List[Tuple[str, str, bool]]:
    """``(source, destination suffix, delete)`` for each sync a deleting transport runs.

    The suffix is appended to the destination root: ``""`` for the whole
    destination, ``"<product-id>/"`` for a product directory.
    """
    source = str(dags_dir).rstrip("/") + "/"
    scope = _delete_scope(args)
    if scope == "destination":
        return [(source, "", True)]
    if scope == "none":
        return [(source, "", False)]
    return [(f"{source}{name}/", f"{name}/", True) for name in _product_scopes(dags_dir)]


def _local_path(destination: str) -> str:
    """The path of a local destination, which may be written as ``file://<path>``."""
    return destination[len("file://") :] if destination.startswith("file://") else destination


def _under(root: str, suffix: str) -> str:
    """``root`` itself for an empty suffix, else ``root/<suffix>``."""
    return root if not suffix else root.rstrip("/") + "/" + suffix


# -----------------------------------------------------------------------------
# Retiring the DAGs an env's scope replaced
# -----------------------------------------------------------------------------
#
# forge-cli 0.16.7 and earlier wrote a product's DAGs to ``<product>/`` with
# dag_id ``<product>__<build>``, whatever the ``--env``. Now an env's DAGs are
# ``<product>__<env>/`` with dag_id ``<product>__<env>__<build>``
# (``fluid_apply.schedule_scope_for`` / ``dag_id_for``). ``--delete-scope
# product`` mirrors only the new directory, so the first sync after the
# upgrade left the old DAG in place beside the new one: two DAGs applying the
# same product at the same minute (measured on the demo lab, whose Airflow
# unpauses a DAG as it parses it). The old ones are retired where this command
# can read the destination (a local path, and the clone of a git+ssh one), and
# named in a note everywhere else.

#: The module-level names a rendered DAG file assigns (``fluid_apply.render_dag``).
_DAG_FACT_NAMES = ("PRODUCT_ID", "BUILD_ID", "FLUID_ENV_NAME")
#: A DAG file name the retirement acts on: a plain module name.
_DAG_FILE_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\-]{0,127}\.py$")


def _dag_facts(path: Path) -> Optional[Dict[str, str]]:
    """``PRODUCT_ID``, ``BUILD_ID``, ``FLUID_ENV_NAME`` and ``dag_id`` of a rendered DAG.

    Read from the file's syntax tree, never by importing it. ``None`` for any
    file that is not one ``fluid generate`` renders.
    """
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 1_000_000:
            return None
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, ValueError):
        return None
    facts: Dict[str, str] = {}
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id in _DAG_FACT_NAMES
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            facts[node.targets[0].id] = node.value.value
        elif isinstance(node, ast.With):
            for item in node.items:
                call = item.context_expr
                if not (isinstance(call, ast.Call) and getattr(call.func, "id", None) == "DAG"):
                    continue
                for keyword in call.keywords:
                    value = keyword.value
                    if (
                        keyword.arg == "dag_id"
                        and isinstance(value, ast.Constant)
                        and isinstance(value.value, str)
                    ):
                        facts["dag_id"] = value.value
    return facts if set(_DAG_FACT_NAMES) | {"dag_id"} <= set(facts) else None


def _replaced_scopes(dags_dir: Path) -> List[Tuple[str, str, str]]:
    """``(env scope, the scope it replaced, env)`` for each ``<product>__<env>/`` directory.

    A directory is an env's scope when every DAG in it was rendered for that
    product and env, under the env's directory name and dag id.
    """
    out: List[Tuple[str, str, str]] = []
    for scope in sorted(p for p in dags_dir.iterdir() if p.is_dir() and not p.is_symlink()):
        dags = [_dag_facts(f) for f in sorted(scope.glob("*.py"))]
        if not dags or any(d is None for d in dags):
            continue
        products = {d["PRODUCT_ID"] for d in dags if d}
        envs = {d["FLUID_ENV_NAME"] for d in dags if d}
        if len(products) != 1 or len(envs) != 1:
            continue
        (product,), (env,) = products, envs
        if not env or scope.name != f"{product}__{env}":
            continue
        if all(d and d["dag_id"] == f"{product}__{env}__{d['BUILD_ID']}" for d in dags):
            out.append((scope.name, product, env))
    return out


def _superseded_dags(directory: Path, product: str, env: str) -> List[str]:
    """The files in ``directory`` that are ``product``'s DAGs for ``env`` under the old id.

    Only a DAG rendered for this product and this env, whose dag id carries no
    env, qualifies: an env-less DAG (``FLUID_ENV_NAME = ''``), another env's
    and any file that is not a rendered DAG stay.
    """
    if directory.is_symlink() or not directory.is_dir():
        return []
    out: List[str] = []
    for path in sorted(directory.iterdir()):
        if not _DAG_FILE_RE.fullmatch(path.name):
            continue
        facts = _dag_facts(path)
        if (
            facts is not None
            and facts["PRODUCT_ID"] == product
            and facts["FLUID_ENV_NAME"] == env
            and facts["dag_id"] == f"{product}__{facts['BUILD_ID']}"
        ):
            out.append(path.name)
    return out


#: The schedulers that read a folder of Airflow DAG files.
_AIRFLOW_SCHEDULERS = ("airflow", "mwaa", "composer", "astronomer")
#: The transports whose destination this command can read, and so retire in.
_RETIRING_SCHEMES = ("file", "git+ssh")
#: The transports that mirror with deletion (``--delete-scope destination``
#: deletes the old directory itself there).
_DELETING_SCHEMES = ("s3", "gs", "file", "ssh", "git+ssh")


def _report_superseded_scopes(dags_dir: Path, args: argparse.Namespace) -> List[Dict[str, Any]]:
    """Each env directory that replaced an old one, and whether the old DAGs were retired.

    Where this command cannot read the destination, the one step that is left
    to do is printed: without it the old DAG keeps running beside the new one.
    """
    try:
        replaced = _replaced_scopes(dags_dir)
    except OSError:
        return []
    if not replaced:
        return []
    scope = _delete_scope(args)
    scheme = None
    if args.scheduler in ("airflow", "mwaa") and args.destination:
        try:
            scheme, _dest = _validate_destination(args.destination, args.scheduler)
        except CLIError:
            scheme = None
    if args.scheduler == "mwaa":
        scheme = "s3"
    retired_here = (
        args.scheduler == "airflow" and scheme in _RETIRING_SCHEMES and scope == "product"
    )
    mirrored = scope == "destination" and scheme in _DELETING_SCHEMES
    out: List[Dict[str, Any]] = []
    for current, product, env in replaced:
        handled = retired_here or mirrored
        out.append({"scope": current, "replaces": product, "env": env, "old_dags_retired": handled})
        if handled:
            continue
        cprint(
            f"[schedule-sync] note: {current}/ now holds {product}'s DAGs for env {env}. "
            f"forge-cli 0.16.7 and earlier synced them to {product}/ with dag ids "
            f"{product}__<build>, and this destination cannot be read here to retire "
            f"those. Delete {product}/'s DAG files for env {env} at the destination once "
            f"(each is a DAG whose FLUID_ENV_NAME is {env!r}), or Airflow runs "
            f"{product}__<build> beside {product}__{env}__<build>.",
            markup=False,
        )
    return out


def _stale_dags(
    root: Path, dags_dir: Optional[Path], args: argparse.Namespace
) -> List[Tuple[str, List[str]]]:
    """``(directory, file names)`` of the DAGs to retire below ``root``, where the destination
    can be read (a local path, or the git+ssh clone): the ones an env's directory replaced,
    or, without a ``dags_dir``, all that forge rendered for a product with nothing to schedule."""
    if dags_dir is not None:
        if _delete_scope(args) != "product":
            return []
        replaced = _replaced_scopes(dags_dir)
        return [(p, _superseded_dags(root / p, p, env)) for _scope, p, env in replaced]
    from fluid_build.schedulers.airflow import fluid_apply

    product, env = args.nothing_scheduled, args.env or ""
    if not root.is_dir():
        cprint(f"[schedule-sync] note: {root} does not exist: nothing to read", markup=False)
        return []
    scope = fluid_apply.schedule_scope_for(product, env)
    stale = [(scope, _rendered_dags(root / scope, product, env))]
    if env:
        # The old dag ids of 0.16.7 and earlier, and forge's mark as well: nothing is deleted
        # here on the names in the file alone.
        marked = _rendered_dags(root / product, product, env, name_others=False)
        old = _superseded_dags(root / product, product, env) if marked else []
        stale.append((product, [name for name in old if name in marked]))
    return stale


def _rendered_dags(
    directory: Path, product: str, env: str, *, name_others: bool = True
) -> List[str]:
    """The files in ``directory`` that carry forge's mark for ``product`` and ``env``. Any other
    ``.py`` file there is someone's own, or cannot be told: it stays, and is named. So does all
    that a link in the directory's place leads to."""
    from fluid_build.schedulers.airflow import fluid_apply

    if directory.is_symlink():
        cprint(
            f"[schedule-sync] note: {directory} is a link, so nothing behind it is deleted: "
            f"remove the DAGs of {product} there yourself",
            markup=False,
        )
        return []
    try:
        inside = sorted(directory.iterdir()) if directory.is_dir() else []
    except OSError as exc:
        cprint(
            f"[schedule-sync] note: {directory} cannot be read ({exc.strerror}): look there for "
            f"DAGs of {product} yourself",
            markup=False,
        )
        return []
    found = [p for p in inside if _DAG_FILE_RE.fullmatch(p.name)]
    ours = [p.name for p in found if fluid_apply.rendered_dag_of(p) == (product, env)]
    others = [p.name for p in found if p.name not in ours]
    if others and name_others:
        cprint(
            f"[schedule-sync] note: left in {directory.name}/, with no mark of forge's that "
            f"could be read for {product} and env {env or '(none)'}: {', '.join(others)}",
            markup=False,
        )
    return ours


def _retire_argvs(
    rsync: str, dest_root: str, stale: List[Tuple[str, List[str]]], empty: str
) -> List[List[str]]:
    """An ``rsync --delete`` from an empty directory, filtered to the ``stale`` DAGs.

    ``dest_root`` is how rsync names the destination. Only the files
    :func:`_stale_dags` names are deleted: everything else in the directory
    is excluded, and rsync never deletes an excluded file. ``-r``,
    not ``-a``: the old directory keeps its own mode and times, not the
    empty source's (a private temporary directory).
    """
    argvs: List[List[str]] = []
    for directory, names in stale:
        if not names:
            continue
        argvs.append(
            [
                rsync,
                "-rv",
                "--delete",
                *[f"--include=/{name}" for name in names],
                "--exclude=*",
                "--",
                empty.rstrip("/") + "/",
                _under(dest_root, f"{directory}/"),
            ]
        )
    return argvs


def _run_units(
    argvs: List[List[str]], args: argparse.Namespace, *, retry_missing_folder: bool = False
) -> List[Dict[str, Any]]:
    """Run each argv in turn; stop at the first failure.

    ``retry_missing_folder`` (the ssh rsync) re-runs a unit once with ``--mkpath``
    when it failed because the destination folder is missing, see
    :func:`_retry_with_mkpath`.
    """
    results: List[Dict[str, Any]] = []
    for argv in argvs:
        result = _run_subprocess(argv, timeout=args.timeout, dry_run=args.dry_run)
        if retry_missing_folder and result["exit_code"] != 0:
            result = _retry_with_mkpath(argv, result, args)
        results.append(result)
        if result["exit_code"] != 0:
            break
    return results


# -----------------------------------------------------------------------------
# A destination folder that does not exist yet
# -----------------------------------------------------------------------------
#
# rsync creates only the last component of its destination, so a root whose
# parent is missing fails: GNU rsync exits 11 (3 or 12 on other versions) and
# says ``mkdir "<path>" failed: No such file or directory (2)`` (rsync bug
# 8162, the Red Hat knowledge base article on the same message). rsync 3.2.3
# added ``--mkpath`` (rsync NEWS, 2020-08-06), a receiver option that an older
# remote rejects, so it is never passed up front: a sync that works today must
# keep working. It is the one retry of a failure that names the missing folder.
# macOS's openrsync (``mkpath.c``, ISC) creates the parents itself and has no
# ``--mkpath``. forge never runs ``mkdir`` on the remote: the path is operator
# text, and the remote login shell would parse it (CVE-2020-15778 class).

#: rsync's exit codes for a file or directory it could not create.
_MISSING_FOLDER_EXIT_CODES = frozenset({3, 11, 12})

_GNU_RSYNC_VERSION_RE = re.compile(r"^rsync\s+version\s+v?(\d+)\.(\d+)\.(\d+)")

#: The first GNU rsync with ``--mkpath``.
_MKPATH_MIN_VERSION = (3, 2, 3)


def _ensure_local_root(root: Path) -> None:
    """Create the local destination root (and its parents), once, before the copy.

    GNU rsync does not create parents, openrsync does: the same command
    must work on both, so Python makes the folder. A path that exists and
    is not a folder is refused with nothing run.
    """
    if root.exists():
        if not root.is_dir():
            raise CLIError(
                2,
                "schedule_sync_destination_not_directory",
                {"path": str(root), "hint": "the destination exists and is not a folder"},
            )
        return
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise CLIError(
            2,
            "schedule_sync_destination_not_creatable",
            {"path": str(root), "error": f"{type(exc).__name__}: {exc.strerror or exc}"},
        ) from exc
    cprint(f"[schedule-sync] created {root}", markup=False)


@functools.lru_cache(maxsize=8)
def _rsync_supports_mkpath(binary: str) -> bool:
    """True for a GNU rsync of 3.2.3 or later, from ``rsync --version``'s first line.

    openrsync, an unreadable answer and a probe that fails all say no.
    """
    try:
        completed = subprocess.run(  # noqa: S603  # argv is a list, shell=False
            [binary, "--version"],
            shell=False,
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    first = next((ln for ln in (completed.stdout or "").splitlines() if ln.strip()), "")
    match = _GNU_RSYNC_VERSION_RE.match(first.strip())
    if match is None:
        return False
    return tuple(int(part) for part in match.groups()) >= _MKPATH_MIN_VERSION


def _remote_path_of(argv: List[str]) -> str:
    """The path part of an rsync argv's ``user@host:/path`` destination."""
    # The path always starts with "/", so ":/" is where it begins, whatever the host holds
    # (an IPv6 literal or a port has colons too).
    head, sep, tail = argv[-1].partition(":/")
    return ("/" + tail).rstrip("/") if sep else ""


#: The path rsync names in ``mkdir "<path>" failed``.
_MKDIR_FAILURE_RE = re.compile(r'mkdir "([^"]+)" failed: No such file or directory')


def _names_missing_folder(result: Dict[str, Any], remote_path: str) -> bool:
    """True when ``result`` is the missing-destination-folder failure.

    Exactly: exit 3, 11 or 12, and a stderr line ``mkdir "<path>" failed: No such file or
    directory`` whose path is the destination or one of its parents (the root, or the root and
    the product folder under it): the folder ``--mkpath`` would create. A line about any other
    path never retries.
    """
    if result.get("exit_code") not in _MISSING_FOLDER_EXIT_CODES or not remote_path:
        return False
    for line in str(result.get("stderr_tail") or "").splitlines():
        match = _MKDIR_FAILURE_RE.search(line)
        if match is None:
            continue
        named = match.group(1).rstrip("/")
        if named and (remote_path == named or remote_path.startswith(named + "/")):
            return True
    return False


def _retry_with_mkpath(
    argv: List[str], result: Dict[str, Any], args: argparse.Namespace
) -> Dict[str, Any]:
    """The result of ``argv`` re-run once with ``--mkpath``, or ``result`` with a hint.

    Only for the missing-folder failure of a real run, and only with a local
    rsync that has the option. A remote older than 3.2.3 rejects it and the
    retry fails too; both ways the result names the fix.
    """
    remote_path = _remote_path_of(argv)
    if args.dry_run or not _names_missing_folder(result, remote_path):
        return result
    fix = (
        f"create {shlex.quote(remote_path)} on the host (ssh <host> mkdir -p "
        f"{shlex.quote(remote_path)}), or use rsync 3.2.3 or later on both ends"
    )
    if not _rsync_supports_mkpath(argv[0]):
        return {
            **result,
            "hint": f"the destination folder is missing and this rsync cannot create it: {fix}",
        }
    dashdash = argv.index("--")
    retry = _run_subprocess(
        [*argv[:dashdash], "--mkpath", *argv[dashdash:]],
        timeout=args.timeout,
        dry_run=False,
    )
    retry["retried_with_mkpath"] = True
    retry["first_attempt"] = {
        "exit_code": result.get("exit_code"),
        "stderr_tail": result.get("stderr_tail"),
    }
    if retry["exit_code"] != 0 and re.search(
        r"mkpath|unrecogni[sz]ed option|unknown option", str(retry.get("stderr_tail") or "")
    ):
        retry["hint"] = f"the host's rsync rejected --mkpath: {fix}"
    return retry


def _clamp_timeout(raw: int) -> int:
    if raw < 1:
        raise CLIError(2, "schedule_sync_timeout_nonpositive", {"value": raw})
    if raw > _MAX_TIMEOUT:
        logger.warning("timeout_clamped", extra={"requested": raw, "max": _MAX_TIMEOUT})
        return _MAX_TIMEOUT
    return raw


# -----------------------------------------------------------------------------
# Subprocess helper
# -----------------------------------------------------------------------------


def _which_or_raise(binary: str) -> str:
    """Resolve a scheduler CLI on PATH or fail loud with install guidance."""
    resolved = shutil.which(binary)
    if not resolved:
        raise CLIError(
            2,
            "schedule_sync_binary_not_on_path",
            {
                "binary": binary,
                "hint": "install the scheduler CLI before running schedule-sync",
            },
        )
    return resolved


def _git_ssh_clone_url(dest: str) -> str:
    """Normalize the advertised git+ssh URL into a URL git can clone safely."""
    parsed = urlparse(dest)
    if parsed.scheme != "git+ssh":
        raise CLIError(2, "schedule_sync_git_ssh_invalid_scheme", {"destination": dest})
    if not parsed.netloc:
        raise CLIError(2, "schedule_sync_git_ssh_missing_host", {"destination": dest})
    if not parsed.path or parsed.path == "/":
        raise CLIError(2, "schedule_sync_git_ssh_missing_repo_path", {"destination": dest})
    if parsed.password is not None:
        raise CLIError(
            2,
            "schedule_sync_git_ssh_embedded_credentials",
            {"hint": "use SSH keys/agent config instead of embedding passwords in URLs"},
        )
    if parsed.query or parsed.fragment or parsed.params:
        raise CLIError(
            2,
            "schedule_sync_git_ssh_unsupported_url_component",
            {"destination": dest},
        )
    return f"ssh://{parsed.netloc}{parsed.path}"


def _require_dispatch_destination(dest: Optional[str], scheme: str) -> str:
    if dest is None:
        raise CLIError(
            2,
            "schedule_sync_destination_required",
            {"scheduler": "airflow", "scheme": scheme},
        )
    return dest


# ``Name <email@host>`` — the email part forbids angle brackets, whitespace, and
# the @ separator. Name is intentionally permissive (international names allowed)
# but control characters are rejected explicitly below.
_COMMIT_AUTHOR_PATTERN = re.compile(r"^(.+?)\s*<([^<>@\s]+@[^<>@\s]+)>$")


def _parse_commit_author(value: str) -> Tuple[str, str]:
    """Parse a ``Name <email@host>`` author string. Raises ``CLIError`` if invalid.

    Used by ``--git-commit-author`` for the git+ssh dispatch path so a deterministic
    identity (typically a service account) lands in the destination repo's history
    instead of whatever the runner's ``git config user.*`` happens to be.
    """
    cleaned = (value or "").strip()
    if not cleaned:
        raise CLIError(2, "schedule_sync_commit_author_empty", {})
    # Reject ASCII control characters and DEL outright — they could break the
    # commit metadata format and have no business in an author identity.
    for ch in cleaned:
        if ord(ch) < 0x20 or ord(ch) == 0x7F:
            raise CLIError(
                2,
                "schedule_sync_commit_author_control_char",
                {"reason": "commit author may not contain control characters"},
            )
    match = _COMMIT_AUTHOR_PATTERN.match(cleaned)
    if not match:
        raise CLIError(
            2,
            "schedule_sync_commit_author_invalid",
            {"value": value, "expected_format": "Name <email@host>"},
        )
    name = match.group(1).strip()
    email = match.group(2).strip()
    if not name:
        raise CLIError(
            2,
            "schedule_sync_commit_author_invalid",
            {"value": value, "reason": "name part is empty"},
        )
    return name, email


#: The most of a subprocess's output a result keeps (after redaction).
_TAIL_KEEP = 2048
#: What a failed result prints: the last lines of its output, each cut, in all at most this.
_FAILURE_LINES = 8
_FAILURE_LINE_CHARS = 240
_FAILURE_TOTAL_CHARS = 1200


def _capture_tail(text: Any) -> str:
    """The last ``_TAIL_KEEP`` characters of a subprocess's output, secrets masked.

    The mask runs on the whole text before it is cut, so a secret the cut would
    split is still seen. Every tail a result holds (and so every tail the
    console prints and ``--report`` writes) goes through here: ssh, aws and
    gsutil echo URLs and tokens in their error text.
    """
    if text is None:
        return ""
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    return redact_secret_text(str(text))[-_TAIL_KEEP:]


def _run_subprocess(argv: List[str], *, timeout: int, dry_run: bool) -> Dict:
    """Execute ``argv`` with redacted logging and dry-run short-circuit.

    Returns a result dict ``{argv, exit_code, stdout_tail, stderr_tail,
    duration_s}``. Never raises on non-zero exit — the caller decides
    whether a non-zero status is fatal for the overall stage (some
    scheduler CLIs use exit codes for "nothing to sync", which is fine).
    """
    redacted = _sanitize_argv(argv)
    logger.info(
        "schedule_sync_subprocess",
        extra={"argv": redacted, "dry_run": dry_run, "timeout": timeout},
    )
    cprint(f"[schedule-sync] → {' '.join(redacted)}", markup=False)

    if dry_run:
        return {
            "argv": redacted,
            "exit_code": 0,
            "stdout_tail": "(dry-run)",
            "stderr_tail": "",
            "duration_s": 0.0,
            "dry_run": True,
        }

    import time

    start = time.monotonic()
    try:
        completed = subprocess.run(  # noqa: S603  # argv is list, shell=False, inputs are validated
            argv,
            shell=False,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        duration = time.monotonic() - start
        logger.error(
            "schedule_sync_timeout",
            extra={"argv": redacted, "timeout": timeout, "duration": duration},
        )
        return {
            "argv": redacted,
            "exit_code": 124,  # conventional "timeout" code
            "stdout_tail": _capture_tail(exc.stdout),
            "stderr_tail": f"timeout after {timeout}s",
            "duration_s": round(duration, 2),
            "dry_run": False,
        }
    except (FileNotFoundError, PermissionError) as exc:
        duration = time.monotonic() - start
        logger.error(
            "schedule_sync_exec_error",
            extra={"argv": redacted, "error": str(exc)},
        )
        return {
            "argv": redacted,
            "exit_code": 127,
            "stdout_tail": "",
            "stderr_tail": _capture_tail(f"{type(exc).__name__}: {exc}"),
            "duration_s": round(duration, 2),
            "dry_run": False,
        }

    duration = time.monotonic() - start
    return {
        "argv": redacted,
        "exit_code": completed.returncode,
        "stdout_tail": _capture_tail(completed.stdout),
        "stderr_tail": _capture_tail(completed.stderr),
        "duration_s": round(duration, 2),
        "dry_run": False,
    }


# -----------------------------------------------------------------------------
# Per-scheduler dispatchers
# -----------------------------------------------------------------------------


def _airflow_dispatch(dags_dir: Optional[Path], args) -> List[Dict]:
    """URL-scheme dispatch for vanilla Airflow destinations.

    Without a ``dags_dir`` nothing is pushed: only the DAGs :func:`_stale_dags`
    finds are retired (:func:`_retire_unscheduled`).

    Only validated schemes reach this function (see
    :func:`_validate_destination`). Each branch builds a plain ``argv``
    and delegates to :func:`_run_subprocess`.
    """
    scheme, dest = _validate_destination(args.destination or "", args.scheduler)

    trailing_slash_src = str(dags_dir).rstrip("/") + "/"
    # Refuse an unscoped --dags-dir before anything runs, for every
    # transport that deletes at the destination.
    mirrors = dags_dir is not None and scheme in _DELETING_SCHEMES
    units = _sync_units(dags_dir, args) if mirrors else []

    def _git_ssh_dispatch(dest: str) -> List[Dict]:
        git = _which_or_raise("git")
        rsync = _which_or_raise("rsync")
        clone_url = _git_ssh_clone_url(dest)
        commit_message = "sync Airflow DAGs from fluid schedule-sync"

        commit_author_raw = getattr(args, "git_commit_author", None)
        commit_author_argv: List[str] = []
        if commit_author_raw:
            author_name, author_email = _parse_commit_author(commit_author_raw)
            # ``git -c key=value`` injects per-process config without persisting it.
            # Each ``-c`` value goes after the ``-c`` flag as a single argv element,
            # so the user-supplied name/email are positional values (not flag-shaped),
            # and git resolves them as configuration regardless of leading hyphens.
            commit_author_argv = [
                "-c",
                f"user.name={author_name}",
                "-c",
                f"user.email={author_email}",
            ]
        commit_argv = [git, *commit_author_argv, "commit", "-m", commit_message]
        # The Airflow check waits for the commit the push leaves the branch at (an
        # Airflow 3 Git bundle reports it as each DAG's bundle_version).
        head_argvs = [[git, "rev-parse", "HEAD"]] if getattr(args, "airflow_url", None) else []
        rsync_argvs = [
            [
                rsync,
                "-av",
                *(["--delete"] if delete else []),
                "--exclude",
                ".git/",
                "--",
                source,
                _under("./", suffix),
            ]
            for source, suffix, delete in units
        ]

        def _planned(clone_dir: str) -> List[Dict]:
            return [
                _run_subprocess(
                    [git, "clone", "--", clone_url, clone_dir],
                    timeout=args.timeout,
                    dry_run=True,
                ),
                *(
                    _run_subprocess_with_cwd(
                        argv,
                        cwd=clone_dir,
                        timeout=args.timeout,
                        dry_run=True,
                    )
                    for argv in rsync_argvs
                ),
                _run_subprocess_with_cwd(
                    [git, "add", "--", "."],
                    cwd=clone_dir,
                    timeout=args.timeout,
                    dry_run=True,
                ),
                _run_subprocess_with_cwd(
                    [git, "status", "--porcelain"],
                    cwd=clone_dir,
                    timeout=args.timeout,
                    dry_run=True,
                ),
                _run_subprocess_with_cwd(
                    commit_argv,
                    cwd=clone_dir,
                    timeout=args.timeout,
                    dry_run=True,
                ),
                _run_subprocess_with_cwd(
                    [git, "push"],
                    cwd=clone_dir,
                    timeout=args.timeout,
                    dry_run=True,
                ),
                *(
                    _run_subprocess_with_cwd(
                        argv, cwd=clone_dir, timeout=args.timeout, dry_run=True
                    )
                    for argv in head_argvs
                ),
            ]

        if args.dry_run:
            return _planned("<schedule-sync-git-ssh-clone>")

        results: List[Dict] = []
        with tempfile.TemporaryDirectory(prefix="fluid-schedule-sync-") as tmp:
            clone_dir = str(Path(tmp) / "repo")
            clone_result = _run_subprocess(
                [git, "clone", "--", clone_url, clone_dir],
                timeout=args.timeout,
                dry_run=False,
            )
            results.append(clone_result)
            if clone_result["exit_code"] != 0:
                return results

            empty = str(Path(tmp) / "empty")
            Path(empty).mkdir()
            retire = _retire_argvs(rsync, "./", _stale_dags(Path(clone_dir), dags_dir, args), empty)
            for argv in (
                *rsync_argvs,
                *retire,
                [git, "add", "--", "."],
            ):
                result = _run_subprocess_with_cwd(
                    argv,
                    cwd=clone_dir,
                    timeout=args.timeout,
                    dry_run=False,
                )
                results.append(result)
                if result["exit_code"] != 0:
                    return results

            status = _run_subprocess_with_cwd(
                [git, "status", "--porcelain"],
                cwd=clone_dir,
                timeout=args.timeout,
                dry_run=False,
            )
            results.append(status)
            if status["exit_code"] != 0:
                return results
            if status.get("stdout_tail", "").strip():
                for argv in (
                    commit_argv,
                    [git, "push"],
                ):
                    result = _run_subprocess_with_cwd(
                        argv,
                        cwd=clone_dir,
                        timeout=args.timeout,
                        dry_run=False,
                    )
                    results.append(result)
                    if result["exit_code"] != 0:
                        return results
            results.extend(
                _run_subprocess_with_cwd(argv, cwd=clone_dir, timeout=args.timeout, dry_run=False)
                for argv in head_argvs
            )
        return results

    # SECURITY: every argv below that positions user-controlled strings
    # (remote_target, local_dest, dest) AFTER the ``rsync`` / ``scp`` /
    # ``aws`` binary and its option flags inserts ``--`` as the
    # end-of-options marker. This forces the target tool to treat all
    # subsequent positional elements as pathnames — even if a future
    # regex gap lets a leading-hyphen value slip past
    # :func:`_validate_destination`. This is defence-in-depth paired
    # with the netloc-hyphen rejection there.
    #
    # Tool-specific notes:
    # - rsync: supports ``--`` end-of-options universally.
    # - scp:   supports ``--`` since OpenSSH 8.2 (Feb 2020). Any hosts
    #          running an older sshd on the SENDING side (where scp is
    #          invoked) would ignore ``--`` and still parse options —
    #          which is exactly why we also reject hyphen-netloc at
    #          validation time above.
    # - aws s3 sync / gsutil rsync: the user-controlled element is a
    #          ``s3://`` / ``gs://`` URL whose shape (bucket-name rules)
    #          already excludes a leading hyphen on the AWS/GCS side,
    #          but the netloc-hyphen rejection above makes this
    #          structural — not a coincidence — so ``--`` is added
    #          anyway.
    if scheme == "s3":
        binary = _which_or_raise("aws")
        # aws s3 sync accepts --delete as a flag; the positional args
        # are src + dest. Inserting ``--`` would make aws treat
        # ``--delete`` itself as a pathname, so DO NOT add it here.
        # The hyphen-netloc rejection above is the sole defence for this
        # branch (s3:// bucket names never start with '-' per AWS rules).
        dest = _require_dispatch_destination(dest, scheme)
        return _run_units(
            [
                [
                    binary,
                    "s3",
                    "sync",
                    source,
                    _under(dest, suffix),
                    *(["--delete"] if delete else []),
                ]
                for source, suffix, delete in units
            ],
            args,
        )
    elif scheme == "gs":
        binary = _which_or_raise("gsutil")
        # gsutil rsync: same analysis as aws s3. gs:// bucket names per
        # Google rules never start with '-'; netloc-hyphen rejection
        # covers this branch.
        dest = _require_dispatch_destination(dest, scheme)
        return _run_units(
            [
                [
                    binary,
                    "-m",
                    "rsync",
                    "-r",
                    *(["-d"] if delete else []),
                    source,
                    _under(dest, suffix),
                ]
                for source, suffix, delete in units
            ],
            args,
        )
    elif scheme == "az":
        binary = _which_or_raise("az")
        # az://<container>/<path> → --destination <container> --destination-path <path>
        dest = _require_dispatch_destination(dest, scheme)
        parsed = urlparse(dest)
        container = parsed.netloc
        blob_path = parsed.path.lstrip("/")
        if not container:
            raise CLIError(
                2,
                "schedule_sync_az_missing_container",
                {"destination": dest},
            )
        # Azure container and blob names are the user-controlled
        # values. Azure storage naming rules forbid leading '-' (see
        # the netloc-hyphen rejection above); the blob_path is after a
        # '/'. Each value flows through a named flag (--destination /
        # --destination-path) rather than a positional argument, so
        # even a leading-'-' value would be consumed as the flag's
        # argument — not re-parsed as a new option.
        argv = [
            binary,
            "storage",
            "blob",
            "upload-batch",
            "--destination",
            container,
            "--destination-path",
            blob_path,
            "--source",
            str(dags_dir),
            "--overwrite",
        ]
    elif scheme == "file":
        # Strip "file://" prefix for rsync (it doesn't understand the URL form).
        local_dest = _local_path(_require_dispatch_destination(dest, scheme))
        # --delete is deliberate: Airflow expects DAG removal to propagate,
        # inside the scope ``--delete-scope`` allows (see _sync_units).
        # ``--`` end-of-options before the positional src / dest so a
        # future change to _validate_destination that lets a leading-'-'
        # path slip through still doesn't smuggle an rsync option.
        root = local_dest.rstrip("/") + "/"
        stale = _stale_dags(Path(root), dags_dir, args)
        if dags_dir is None and not any(names for _directory, names in stale):
            return []  # nothing to retire: no rsync is needed either
        binary = _which_or_raise("rsync")
        if not args.dry_run and dags_dir is not None:
            _ensure_local_root(Path(root))
        with tempfile.TemporaryDirectory(prefix="fluid-schedule-sync-empty-") as empty:
            # The DAGs an env's directory replaced, once each env's own
            # directory is in place (see _replaced_scopes).
            retire = _retire_argvs(binary, root, stale, empty)
            return _run_units(
                [
                    [
                        binary,
                        "-av",
                        *(["--delete"] if delete else []),
                        "--",
                        source,
                        _under(root, suffix),
                    ]
                    for source, suffix, delete in units
                ]
                + retire,
                args,
            )
    elif scheme == "ssh":
        binary = _which_or_raise("rsync")
        # rsync over ssh: ssh://user@host/path → user@host:/path
        dest = _require_dispatch_destination(dest, scheme)
        parsed = urlparse(dest)
        if not parsed.netloc:
            raise CLIError(2, "schedule_sync_ssh_missing_host", {"destination": dest})
        remote_target = f"{parsed.netloc}:{parsed.path or '/'}"
        root = remote_target.rstrip("/") + "/"
        return _run_units(
            [
                [
                    binary,
                    "-av",
                    *(["--delete"] if delete else []),
                    "-e",
                    "ssh",
                    "--",
                    source,
                    _under(root, suffix),
                ]
                for source, suffix, delete in units
            ],
            args,
            retry_missing_folder=True,
        )
    elif scheme == "scp":
        binary = _which_or_raise("scp")
        # scp://user@host/path → user@host:/path
        dest = _require_dispatch_destination(dest, scheme)
        parsed = urlparse(dest)
        if not parsed.netloc:
            raise CLIError(2, "schedule_sync_scp_missing_host", {"destination": dest})
        remote_target = f"{parsed.netloc}:{parsed.path or '/'}"
        # ``--`` is supported by scp since OpenSSH 8.2 (Feb 2020). On
        # older sshd on the sending side the ``--`` would be passed
        # through as a literal path and the transfer would fail — which
        # is a safer failure mode than option smuggling. Combined with
        # the netloc-hyphen rejection in _validate_destination, this
        # closes CVE-2020-15778-class attacks across all supported scp
        # versions.
        argv = [binary, "-r", "--", trailing_slash_src, remote_target]
    elif scheme == "git+ssh":
        dest = _require_dispatch_destination(dest, scheme)
        return _git_ssh_dispatch(dest)
    else:  # defensive — _validate_destination should have refused already
        raise CLIError(2, "schedule_sync_unhandled_scheme", {"scheme": scheme})

    return [_run_subprocess(argv, timeout=args.timeout, dry_run=args.dry_run)]


def _mwaa_dispatch(dags_dir: Path, args) -> List[Dict]:
    """MWAA is S3-backed airflow — use aws s3 sync to the MWAA bucket.

    The bucket path is supplied via ``--destination s3://<mwaa-bucket>/dags/``.
    """
    scheme, dest = _validate_destination(args.destination or "", args.scheduler)
    if scheme != "s3":
        raise CLIError(
            2,
            "schedule_sync_mwaa_requires_s3",
            {
                "actual_scheme": scheme,
                "hint": "MWAA reads DAGs from a managed S3 bucket",
            },
        )
    units = _sync_units(dags_dir, args)
    binary = _which_or_raise("aws")
    dest = _require_dispatch_destination(dest, scheme)
    return _run_units(
        [
            [binary, "s3", "sync", source, _under(dest, suffix), *(["--delete"] if delete else [])]
            for source, suffix, delete in units
        ],
        args,
    )


def _composer_dispatch(dags_dir: Path, args) -> List[Dict]:
    """GCP Composer — gcloud composer environments storage dags import."""
    if not args.environment_name:
        raise CLIError(
            2,
            "schedule_sync_composer_missing_env_name",
            {"hint": "--environment-name is required for --scheduler composer"},
        )
    if not args.location:
        raise CLIError(
            2,
            "schedule_sync_composer_missing_location",
            {"hint": "--location (GCP region) is required for --scheduler composer"},
        )
    _validate_safe_ident(args.environment_name, "--environment-name")
    _validate_safe_ident(args.location, "--location")

    binary = _which_or_raise("gcloud")
    argv = [
        binary,
        "composer",
        "environments",
        "storage",
        "dags",
        "import",
        "--environment",
        args.environment_name,
        "--location",
        args.location,
        f"--source={dags_dir}",
    ]
    return [_run_subprocess(argv, timeout=args.timeout, dry_run=args.dry_run)]


def _astronomer_dispatch(dags_dir: Path, args) -> List[Dict]:
    """Astronomer — ``astro deploy --dags`` from the dags directory.

    The ``astro`` CLI reads its workspace/deployment config from
    ``./astro.yaml`` in the working directory, so we ``cd`` into
    ``dags_dir.parent`` before dispatch. No credential flags flow through
    argv — astro auth is via ``astro login`` session token.
    """
    binary = _which_or_raise("astro")
    if args.environment_name:
        _validate_safe_ident(args.environment_name, "--environment-name")
        argv = [
            binary,
            "deploy",
            args.environment_name,
            "--dags",
        ]
    else:
        argv = [binary, "deploy", "--dags"]

    # Run from the parent of dags_dir so astro.yaml (if present) is in cwd.
    return [
        _run_subprocess_with_cwd(
            argv,
            cwd=str(dags_dir.parent),
            timeout=args.timeout,
            dry_run=args.dry_run,
        )
    ]


def _prefect_dispatch(dags_dir: Path, args) -> List[Dict]:
    """Prefect — ``prefect deploy --all`` against a ``prefect.yaml`` in dags_dir."""
    binary = _which_or_raise("prefect")
    argv = [binary, "deploy", "--all"]
    if args.workspace:
        _validate_safe_ident(args.workspace, "--workspace")
        # Workspace selection: ``prefect cloud workspace set``. Keeping
        # scope tight — we invoke the deploy in the current workspace. A
        # future extension can prepend a ``workspace set`` call.
        logger.info(
            "prefect_workspace_noted",
            extra={
                "workspace": args.workspace,
                "note": "caller must prefect cloud workspace set first",
            },
        )
    return [
        _run_subprocess_with_cwd(
            argv,
            cwd=str(dags_dir),
            timeout=args.timeout,
            dry_run=args.dry_run,
        )
    ]


def _dagster_dispatch(dags_dir: Path, args) -> List[Dict]:
    """Dagster Cloud — ``dagster-cloud deploy`` with --deployment."""
    binary = _which_or_raise("dagster-cloud")
    argv = [binary, "deploy"]
    if args.workspace:
        _validate_safe_ident(args.workspace, "--workspace")
        argv.extend(["--deployment", args.workspace])
    argv.extend(["--location-file", "dagster_cloud.yaml"])
    return [
        _run_subprocess_with_cwd(
            argv,
            cwd=str(dags_dir),
            timeout=args.timeout,
            dry_run=args.dry_run,
        )
    ]


# -----------------------------------------------------------------------------
# cwd-aware subprocess helper
# -----------------------------------------------------------------------------


def _run_subprocess_with_cwd(argv: List[str], *, cwd: str, timeout: int, dry_run: bool) -> Dict:
    """Thin cwd wrapper around _run_subprocess.

    We keep this distinct rather than adding a cwd kwarg to
    ``_run_subprocess`` because the astronomer/prefect/dagster branches
    genuinely need a cwd and the s3/gs/az branches genuinely must not
    (any cwd change would change relative path semantics and could bleed
    into the argv). Keeping the two helpers prevents accidental misuse.
    """
    redacted = _sanitize_argv(argv)
    logger.info(
        "schedule_sync_subprocess_cwd",
        extra={"argv": redacted, "cwd": cwd, "dry_run": dry_run, "timeout": timeout},
    )
    cprint(f"[schedule-sync] (cwd={cwd}) → {' '.join(redacted)}", markup=False)

    if dry_run:
        return {
            "argv": redacted,
            "cwd": cwd,
            "exit_code": 0,
            "stdout_tail": "(dry-run)",
            "stderr_tail": "",
            "duration_s": 0.0,
            "dry_run": True,
        }

    import time

    start = time.monotonic()
    try:
        completed = subprocess.run(  # noqa: S603  # argv list, shell=False, cwd validated
            argv,
            cwd=cwd,
            shell=False,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        duration = time.monotonic() - start
        return {
            "argv": redacted,
            "cwd": cwd,
            "exit_code": 124,
            "stdout_tail": "",
            "stderr_tail": f"timeout after {timeout}s",
            "duration_s": round(duration, 2),
            "dry_run": False,
        }
    except (FileNotFoundError, PermissionError) as exc:
        duration = time.monotonic() - start
        return {
            "argv": redacted,
            "cwd": cwd,
            "exit_code": 127,
            "stdout_tail": "",
            "stderr_tail": _capture_tail(f"{type(exc).__name__}: {exc}"),
            "duration_s": round(duration, 2),
            "dry_run": False,
        }

    duration = time.monotonic() - start
    return {
        "argv": redacted,
        "cwd": cwd,
        "exit_code": completed.returncode,
        "stdout_tail": _capture_tail(completed.stdout),
        "stderr_tail": _capture_tail(completed.stderr),
        "duration_s": round(duration, 2),
        "dry_run": False,
    }


# -----------------------------------------------------------------------------
# Dispatcher map
# -----------------------------------------------------------------------------


_DISPATCHERS = {
    "airflow": _airflow_dispatch,
    "mwaa": _mwaa_dispatch,
    "composer": _composer_dispatch,
    "astronomer": _astronomer_dispatch,
    "prefect": _prefect_dispatch,
    "dagster": _dagster_dispatch,
}


# -----------------------------------------------------------------------------
# Entry point
# -----------------------------------------------------------------------------


_VERIFY_FLAG_DESTS = (
    "verify_key",
    "verify_certificate_identity",
    "verify_certificate_oidc_issuer",
    "verify_identity_regexp",
    "verify_oidc_issuer_regexp",
)

# The flags a keyless signer is named with here, for the not-pinned error.
_VERIFY_PIN_FLAGS = {
    "certificate-identity": ("--verify-certificate-identity", "--verify-identity-regexp"),
    "certificate-oidc-issuer": (
        "--verify-certificate-oidc-issuer",
        "--verify-oidc-issuer-regexp",
    ),
}


def _require_gate_for_verify_flags(args: argparse.Namespace) -> None:
    """Exit 2 when a ``--verify-*`` flag is given without ``--verify-signature``.

    Without the gate those flags would be ignored and unsigned DAGs pushed as if checked.
    A flag is given when its value is not None: an empty string counts. Prior art: the
    ``--require-signed`` rule in ``cli/ops/_cli.py::_signer`` (a dependent flag without its
    enabler is a usage error), the shape of cloup's ``If(IsSet(...), then=require_all)``.
    """
    if getattr(args, "verify_signature", False):
        return
    given = [
        "--" + dest.replace("_", "-")
        for dest in _VERIFY_FLAG_DESTS
        if getattr(args, dest, None) is not None
    ]
    if given:
        raise CLIError(
            2,
            "schedule_sync_verify_flags_need_gate",
            {
                "flags": given,
                "hint": (
                    f"{', '.join(given)} only apply with --verify-signature; without it the "
                    "bundle is not checked. Add --verify-signature, or drop the flags"
                ),
            },
        )


@traced_stage("schedule-sync")
def run(args, _logger: Optional[logging.Logger] = None) -> int:
    """Entry point wired to ``func=run`` in :func:`register`.

    Returns an exit code: 0 on success, 1 on any non-zero subprocess
    exit, 2 on validation error. Validation errors are raised as
    :class:`CLIError` which the bootstrap catches and renders.
    """
    # Clamp + validate inputs first. Fails here are exit-2 (config error),
    # not exit-1 (transient scheduler failure).
    args.timeout = _clamp_timeout(args.timeout)
    if getattr(args, "nothing_scheduled", None) is not None:
        return _retire_unscheduled(args)
    dags_dir = _validate_dags_dir(args.dags_dir)

    if args.scheduler not in _DISPATCHERS:  # defensive — argparse choices enforces this
        raise CLIError(
            2,
            "schedule_sync_unknown_scheduler",
            {"scheduler": args.scheduler, "supported": list(_DISPATCHERS.keys())},
        )

    # Flags of the Airflow check first: a bad combination is exit 2 before anything runs.
    airflow_check = _airflow_check(args, dags_dir)
    check_only = bool(getattr(args, "check_only", False))
    _require_gate_for_verify_flags(args)

    # ── Supply-chain gate: verify bundle signature BEFORE dispatching ──
    # Opt-in via --verify-signature. When set, the bundle signature is
    # verified before any DAG reaches the scheduler. Rationale: DAGs
    # pushed to production schedulers (MWAA, Composer, etc.) execute
    # arbitrary code in a privileged env. A tampered bundle that
    # survives the 11-stage pipeline would be a serious supply-chain
    # incident — the signature check is the last opportunity to stop
    # it before the scheduler runs the code. Failure aborts the sync
    # with exit 1 so CI stops; no DAGs land in the scheduler.
    if getattr(args, "verify_signature", False):
        bundle = getattr(args, "bundle", None)
        if not bundle:
            raise CLIError(
                2,
                "schedule_sync_verify_signature_missing_bundle",
                {
                    "hint": (
                        "--verify-signature requires --bundle <path> pointing "
                        "at the signed tgz (the same bundle whose DAGs are in "
                        "--dags-dir). Re-run with --bundle /path/to/bundle.tgz."
                    )
                },
            )
        from fluid_build.cli._signing import cosign_available, stderr_last_line, verify_bundle

        if not cosign_available():
            raise CLIError(
                2,
                "schedule_sync_verify_signature_cosign_missing",
                {
                    "hint": (
                        "cosign not on PATH. Install from "
                        "https://docs.sigstore.dev/cosign/installation/ "
                        "or drop --verify-signature to skip verification."
                    )
                },
            )
        verify_result = verify_bundle(
            bundle,
            key_ref=getattr(args, "verify_key", None),
            certificate_identity=getattr(args, "verify_certificate_identity", None),
            certificate_oidc_issuer=getattr(args, "verify_certificate_oidc_issuer", None),
            identity_regexp=getattr(args, "verify_identity_regexp", None),
            oidc_issuer_regexp=getattr(args, "verify_oidc_issuer_regexp", None),
            pin_flags=_VERIFY_PIN_FLAGS,
            timeout=args.timeout,
        )
        if verify_result["exit_code"] != 0:
            cprint(
                "[schedule-sync] \u2718 bundle signature verification FAILED "
                f"(exit {verify_result['exit_code']}): "
                f"{stderr_last_line(verify_result)}",
                markup=False,
            )
            logger.error(
                "schedule_sync_signature_verify_failed",
                extra={
                    "bundle": bundle,
                    "exit_code": verify_result["exit_code"],
                    "key_mode": verify_result.get("key_mode"),
                },
            )
            # Hard-abort: do not dispatch DAGs.
            return 1
        cprint(
            f"[schedule-sync] \u2714 bundle signature valid "
            f"(mode: {verify_result.get('key_mode', 'unknown')}) \u2014 "
            "proceeding to dispatch DAGs.",
            markup=False,
        )

    dispatcher = _DISPATCHERS[args.scheduler]
    delete_scope = _delete_scope(args)
    cprint(
        f"[schedule-sync] scheduler={args.scheduler} "
        f"dags-dir={dags_dir} env={args.env} delete-scope={delete_scope} "
        f"dry-run={args.dry_run}",
        markup=False,
    )

    # The Airflow check signs in and reads once BEFORE the push: a check that cannot
    # run (wrong URL, credential or major) must not leave a pushed, unchecked deploy.
    if airflow_check is not None:
        airflow_check.before_push(dry_run=args.dry_run)
    results, superseded = _push(dispatcher, dags_dir, args, check_only)
    # No Airflow check, so nobody ensures the pools the DAG files use: say how.
    pool_commands = [] if airflow_check is not None else _pool_commands(dags_dir)
    for command in pool_commands:
        cprint(f"[schedule-sync] pool: {command}", markup=False)

    # ── Acquisition pattern: emit per-orchestrator artifacts ────────────
    # When the contract carries a Bronze ``pattern: acquisition`` build,
    # we ALSO emit deterministic Airflow/Dagster/Prefect/cron artifacts
    # into ``.fluid/artifacts/<contract-id>/schedule/`` via the
    # acquisition stage extension. These are validated, sandbox-safe
    # files; they do not replace the dispatcher above (which talks to
    # the scheduler API), but they make the schedule visible as code
    # for review + version control.
    try:
        from fluid_build.cli._acquisition_stage_ext import (
            is_acquisition_contract,
            schedule_sync_acquisition,
        )
        from fluid_build.cli._common import load_contract_with_overlay

        for cp in getattr(args, "contracts", []) or []:
            try:
                contract = load_contract_with_overlay(str(cp), getattr(args, "env", None), logger)
            except Exception:
                continue
            if not is_acquisition_contract(contract):
                continue
            picked = (
                [args.scheduler]
                if args.scheduler
                in (
                    "airflow",
                    "dagster",
                    "prefect",
                )
                else ["airflow", "cron"]
            )
            artifacts = schedule_sync_acquisition(contract, Path.cwd(), orchestrators=picked)
            for a in artifacts:
                cprint(
                    f"[schedule-sync] acquisition emitted {a.orchestrator} → {a.artifact_path}",
                    markup=False,
                )
    except Exception as exc:  # noqa: BLE001 — schedule-sync must not crash on this
        logger.warning(f"acquisition schedule emission skipped: {exc}")

    # Aggregate exit code: any non-zero → overall failure.
    overall_exit = 0
    for r in results:
        if r.get("exit_code", 1) != 0:
            overall_exit = 1
            _print_failure(r)
            logger.error(
                "schedule_sync_subprocess_failed",
                extra={
                    "exit_code": r.get("exit_code"),
                    "stderr_tail": r.get("stderr_tail", "")[-512:],
                },
            )

    airflow_report: Optional[Dict[str, Any]] = None
    if airflow_check is not None:
        airflow_report = airflow_check.after_push(
            results, pushed=overall_exit == 0, dry_run=args.dry_run
        )
    if airflow_report is not None and airflow_report.get("result") == "failed":
        overall_exit = 1

    report = {
        "command": COMMAND,
        "scheduler": args.scheduler,
        "env": args.env,
        "dags_dir": str(dags_dir),
        "delete_scope": delete_scope,
        "dry_run": args.dry_run,
        "results": results,
        "superseded_scopes": superseded,
        "overall_exit": overall_exit,
    }
    if airflow_report is not None:
        report["airflow_check"] = airflow_report
    if pool_commands:
        report["pools"] = {"commands": pool_commands}

    if args.report:
        # Written where it is named, never where a link there leads (``write_report``).
        write_report(args.report, json.dumps(report, indent=2, sort_keys=True) + "\n")
        cprint(f"[schedule-sync] report → {Path(args.report).resolve()}", markup=False)

    cprint(
        _outcome_line(
            args.scheduler,
            len(results),
            overall_exit,
            airflow_report,
            check_only,
            planned=airflow_check is not None and args.dry_run,
            failed_exit=next(
                (r.get("exit_code") for r in results if r.get("exit_code", 1) != 0), None
            ),
        ),
        markup=False,
    )
    return overall_exit


def _refuse_nothing_scheduled(args: argparse.Namespace, scope: str) -> None:
    """Exit 2 for what ``--nothing-scheduled`` gives no meaning to."""
    if args.scheduler not in _AIRFLOW_SCHEDULERS:
        raise CLIError(
            2,
            "schedule_sync_nothing_scheduled_scheduler",
            {"scheduler": args.scheduler, "supported": list(_AIRFLOW_SCHEDULERS)},
        )
    if getattr(args, "verify_signature", False) or _airflow_flags_given(args):
        raise CLIError(
            2,
            "schedule_sync_nothing_scheduled_flags",
            {
                "hint": "--verify-signature and the --airflow-* flags are about files that are pushed"
            },
        )
    # The id as well: an empty one with an env makes a folder name that looks like one.
    if not (_SCOPE_NAME_RE.fullmatch(args.nothing_scheduled) and _SCOPE_NAME_RE.fullmatch(scope)):
        raise CLIError(2, "schedule_sync_invalid_product_dir", {"name": scope})


def _retire_unscheduled(args: argparse.Namespace) -> int:
    """``--nothing-scheduled``: retire the product's DAGs, or say which step is left."""
    from fluid_build.schedulers.airflow import fluid_apply

    product, env = args.nothing_scheduled, args.env or ""
    scope = fluid_apply.schedule_scope_for(product, env)
    _refuse_nothing_scheduled(args, scope)
    delete_scope = _delete_scope(args)
    scheme, dest = None, None
    if args.scheduler == "airflow":
        scheme, dest = _validate_destination(args.destination or "", args.scheduler)
    cprint(
        f"[schedule-sync] scheduler={args.scheduler} nothing scheduled for {product} "
        f"env={env or '(none)'} delete-scope={delete_scope} dry-run={args.dry_run}",
        markup=False,
    )
    results: List[Dict[str, Any]] = []
    retired: List[str] = []
    if scheme in _RETIRING_SCHEMES and delete_scope != "none":
        results = _airflow_dispatch(None, args)
        retired = _say_retired(results, args.dry_run, unread=args.dry_run and scheme == "git+ssh")
    elif scheme == "file" and dest:
        _say_kept(product, _stale_dags(Path(_local_path(dest)), None, args))
    else:
        _say_step_left(product, env, scope, delete_scope)
    failed = any(r.get("exit_code", 1) != 0 for r in results)
    if args.report:
        report = {
            "command": COMMAND,
            "scheduler": args.scheduler,
            "env": args.env,
            "nothing_scheduled": product,
            "delete_scope": delete_scope,
            "dry_run": args.dry_run,
            "results": results,
            "retired": retired,
            "overall_exit": int(failed),
        }
        write_report(args.report, json.dumps(report, indent=2, sort_keys=True) + "\n")
        cprint(f"[schedule-sync] report → {Path(args.report).resolve()}", markup=False)
    return int(failed)


def _say_retired(results: List[Dict[str, Any]], dry_run: bool, *, unread: bool) -> List[str]:
    """Print the DAGs the rsyncs of ``results`` name, and why one failed. Returns the retired
    ones: none on a dry run, or when the run did not finish."""
    failed = [r for r in results if r.get("exit_code", 1) != 0]
    for result in failed:
        _print_failure(result)
    planned = dry_run or bool(failed)
    prefix = "--include=/"
    named = [
        f"{Path(r['argv'][-1]).name}/{a[len(prefix):]}"
        for r in results
        for a in r["argv"]
        if a.startswith(prefix)
    ]
    said = ", ".join(named) or "none found"
    if unread:
        said = "read from the clone, which a dry run does not make"
    cprint(f"[schedule-sync] DAGs {'to retire' if planned else 'retired'}: {said}", markup=False)
    return [] if planned else named


def _say_kept(product: str, stale: List[Tuple[str, List[str]]]) -> None:
    """``--delete-scope none``, where the files can be read: name the DAGs that stay."""
    kept = ", ".join(f"{directory}/{name}" for directory, names in stale for name in names)
    if kept:
        said = (
            f"note: {product} has nothing that forge schedules, and --delete-scope none deletes "
            f"nothing. These DAGs of it stay, and the scheduler still runs them: {kept}. Delete "
            "them if it should not."
        )
    else:
        said = f"no DAG of {product} that forge deployed could be read there"
    cprint(f"[schedule-sync] {said}", markup=False)


def _say_step_left(product: str, env: str, scope: str, delete_scope: str) -> None:
    """Print what forge does not do itself: the files to delete, and how to know them."""
    where = f"{scope}/"
    if env:
        where += f" and, for DAGs of forge-cli 0.16.7 and earlier, from {product}/"
    why = "this destination cannot be read here"
    if delete_scope == "none":
        why = "--delete-scope none deletes nothing"
    cprint(
        f"[schedule-sync] note: {product} has nothing to schedule, and {why}. If DAGs of it "
        f"were deployed, delete them from {where} at the destination (each is a file whose "
        f"PRODUCT_ID is {product!r} and FLUID_ENV_NAME is {env!r}), or the scheduler keeps "
        "starting them.",
        markup=False,
    )


def _failure_lines(result: Dict[str, Any]) -> List[str]:
    """The last lines of a failed result's output: stderr, else stdout.

    At most ``_FAILURE_LINES`` non-empty lines of ``_FAILURE_LINE_CHARS``
    characters each, the earliest dropped first until the lot fits in
    ``_FAILURE_TOTAL_CHARS``. Control characters are replaced
    (:func:`clean`), so a tool's output cannot rewrite the terminal.
    """
    text = str(result.get("stderr_tail") or "").strip() or str(result.get("stdout_tail") or "")
    lines = [
        clean(line.strip(), _FAILURE_LINE_CHARS)
        for line in text.replace("\r", "\n").splitlines()
        if line.strip()
    ][-_FAILURE_LINES:]
    while lines and sum(len(line) for line in lines) > _FAILURE_TOTAL_CHARS:
        lines.pop(0)
    return lines


def _print_failure(result: Dict[str, Any]) -> None:
    """Print why one subprocess failed: its exit code, the tail of its output, a hint."""
    argv = result.get("argv") or []
    binary = clean(Path(str(argv[0])).name, 40) if argv else "subprocess"
    cprint(f"[schedule-sync] ✘ {binary} exit {result.get('exit_code')}:", markup=False)
    for line in _failure_lines(result):
        cprint(f"[schedule-sync]   {line}", markup=False)
    hint = result.get("hint")
    if hint:
        cprint(f"[schedule-sync]   hint: {clean(hint, 300)}", markup=False)


def _pool_commands(dags_dir: Path) -> List[str]:
    """The ``airflow pools set`` lines for the pools the DAG files under ``dags_dir`` use
    (``FLUID_TABLE_POOLS``, written when a contract sets ``poolPerOutputTable``)."""
    from fluid_build.util import airflow_pools

    pools: Dict[str, str] = {}
    for path in sorted(dags_dir.rglob("*.py")):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            if path.stat().st_size > 2_000_000:
                continue
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if airflow_pools.CONSTANT in text:
            pools.update(airflow_pools.declared_pools(text))
    return airflow_pools.set_commands(pools)


def _push(
    dispatcher: Any, dags_dir: Path, args: argparse.Namespace, check_only: bool
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """The dispatch and its superseded-scope report; nothing under ``--check-only``."""
    if check_only:
        cprint("[schedule-sync] --check-only: nothing is pushed", markup=False)
        return [], []
    return dispatcher(dags_dir, args), _report_superseded_scopes(dags_dir, args)


def _outcome_line(
    scheduler: str,
    subprocesses: int,
    overall_exit: int,
    airflow_report: Optional[Dict[str, Any]],
    check_only: bool,
    *,
    planned: bool = False,
    failed_exit: Optional[int] = None,
) -> str:
    """The stage's last line: the push, and the Airflow check when one ran."""
    failed_with = (
        f" (exit {failed_exit}; see the lines above)"
        if failed_exit is not None
        else " (see the lines above)"
    )
    result = (airflow_report or {}).get("result")
    if overall_exit == 0 and planned:
        what = "nothing pushed" if check_only else f"{scheduler} sync planned"
        return f"[schedule-sync] ✔ dry run: {what}; the Airflow check was not run"
    unproven = " (not proven to be these files; see above)" if result == "unproven" else ""
    if overall_exit == 0 and check_only:
        return f"[schedule-sync] ✔ Airflow check passed{unproven}"
    if overall_exit == 0:
        checked = (
            f"; Airflow parsed the pushed files{unproven}"
            if result in ("passed", "unproven")
            else ""
        )
        return (
            f"[schedule-sync] ✔ {scheduler} sync complete ({subprocesses} subprocess(es)){checked}"
        )
    if result == "failed":
        what = (
            "Airflow check failed"
            if check_only
            else f"{scheduler} sync pushed, but the Airflow check failed"
        )
        return f"[schedule-sync] ✘ {what} (see above; the report's airflow_check block names each file)"
    return f"[schedule-sync] ✘ {scheduler} sync failed{failed_with}"


def _airflow_flags_given(args: argparse.Namespace) -> bool:
    return bool(
        getattr(args, "airflow_url", None)
        or getattr(args, "check_only", False)
        or getattr(args, "airflow_bundle", None)
        or getattr(args, "airflow_bundle_version", None)
        or getattr(args, "airflow_api", "auto") not in (None, "auto")
        or getattr(args, "airflow_wait", _DEFAULT_AIRFLOW_WAIT) != _DEFAULT_AIRFLOW_WAIT
    )


def _airflow_check(args: argparse.Namespace, dags_dir: Path) -> Any:
    """The ``--airflow-url`` check, or ``None``; the module is imported only when it is asked for."""
    if not _airflow_flags_given(args):
        return None
    from fluid_build.cli._schedule_sync_airflow import AirflowCheck

    scheme: Optional[str] = None
    if (
        args.scheduler == "airflow"
        and getattr(args, "destination", None)
        and not getattr(args, "check_only", False)
    ):
        scheme = _validate_destination(args.destination, args.scheduler)[0]
    return AirflowCheck.from_args(args, dags_dir, scheme=scheme, default_wait=_DEFAULT_AIRFLOW_WAIT)
