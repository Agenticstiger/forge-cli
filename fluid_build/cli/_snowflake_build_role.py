# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Before a build on Snowflake: whether the role it runs as reads what the masks and filters hide.

A column restriction or row filter of a Snowflake expose covers only the roles it names: every
other role reads the column and the rows as they are. A role that holds a covered role is
covered too, as a secondary role or through the role hierarchy: ``SYSADMIN`` holds each custom
role granted to it, as Snowflake advises granting them. A build that runs as such a role reads
the masked values and only the rows a filter lets through, and writes them into what it builds,
where its readers see them masked or missing with no policy to say why.

So before the build phase of ``fluid apply --mode amend-and-build`` or ``replace-and-build``,
``--dry-run`` included, :func:`warn_covered_build_roles` opens the Snowflake session each
selected build would run as, reads ``CURRENT_ROLE()``, and asks ``IS_ROLE_IN_SESSION`` for each
role a column restriction or row filter covers. It warns, naming each restriction the session
falls under, and never fails the apply. The builds checked are the ones forge's build runner
signs in for, the way it signs in (:func:`_session_of`): inline SQL on Snowflake with the
settings the contract and the environment give, and a dbt build on Snowflake with the profile
forge generates. A script, an acquisition or a job signs in on its own and is not checked, nor
is a dbt project's own ``profiles.yml``, which the warning says. No session is opened unless
the apply is on Snowflake, the contract restricts a Snowflake expose and a selected build is one
of those, and only a session that asks no one for anything: one forge's connection opens with a
key pair, an OAuth token or workload identity (:func:`_sign_in_that_asks`). Every other sign-in
is a password one there, whatever ``SNOWFLAKE_AUTHENTICATOR`` names, and Snowflake can send an
enrolled user an MFA approval for it, so the check would ask again on every build-mode apply:
it is not started, and the notice names it. A sign-in that does not answer in 10 seconds is not
waited for.
``fluid plan`` prints :func:`build_role_notes`, which needs no session.

Shown: ``CURRENT_ROLE()``, and the contract's own build ids, expose ids, columns and role
names. This module prints no account, user, warehouse or server message (a failure is named by
its exception's class); the Snowflake connection logs the account and role it signs in with at
INFO, as it does for every session forge opens.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from fluid_build._errors import spell

#: The event a covered build role is logged under (``cli/_logging.py``: ``--log-file`` JSON
#: sinks and DEBUG output), beside the printed warning.
EVENT = "snowflake_build_role_covered"

_DBT_CAVEAT = (
    "A dbt project's own profiles.yml can name another role: this checked the one the profile "
    "forge generates names (execution.runtime.resources.role, else SNOWFLAKE_ROLE, else the "
    "user's default role)."
)

#: Sign-ins that open a browser on this machine (``SNOWFLAKE_AUTHENTICATOR``, upper case).
_BROWSER_SIGN_INS = frozenset({"EXTERNALBROWSER", "OAUTH_AUTHORIZATION_CODE"})

#: A sign-in or read that takes longer leaves the check undone: it must not hold the apply up.
_TIMEOUT_S = 10

#: How a build signs in: inline SQL with forge's Snowflake settings, or dbt's generated profile.
SQL = "sql"
DBT = "dbt"


@dataclass(frozen=True)
class Restriction:
    """A column restriction or row filter of a Snowflake expose, and the roles it covers."""

    expose: str
    what: str
    roles: Tuple[str, ...]


@dataclass(frozen=True)
class Session:
    """How a build signs in to Snowflake: ``kind`` (:data:`SQL` or :data:`DBT`) and the role it
    names, ``None`` for the one its settings give."""

    kind: str
    role: Optional[str]


@dataclass(frozen=True)
class CoveredBuild:
    """Builds that run as one Snowflake session, its role, and the restrictions it falls under
    with the covered roles it holds."""

    builds: Tuple[str, ...]
    current_role: str
    held: Tuple[str, ...]
    restrictions: Tuple[Restriction, ...]
    dbt: bool = False


@dataclass(frozen=True)
class Unchecked:
    """Builds whose session could not be read, and why (an exception's class, or a sign-in this
    check does not start)."""

    builds: Tuple[str, ...]
    reason: str


class _SignInThatAsks(Exception):
    """The settings give a sign-in that can ask a person for something, which a check that only
    reads does not start. ``str()`` names it."""


def _sign_in_that_asks(params: Mapping[str, Any]) -> Optional[str]:
    """The sign-in the connection settings ``params`` give, named, when it can ask a person for
    something; ``None`` for one that asks no one. Read as forge's connection
    (``providers/snowflake/connection.py``) signs in: workload identity, else an OAuth token,
    else a key pair, else a password, whatever else ``authenticator`` names. Snowflake can
    answer a password sign-in with an MFA approval for an enrolled user."""
    authenticator = str(params.get("authenticator") or "").strip().upper()
    if authenticator == "WORKLOAD_IDENTITY" or params.get("oauth_token"):
        return None
    if params.get("private_key_path"):
        return None
    if authenticator in _BROWSER_SIGN_INS:
        return f"a browser sign-in ({authenticator.lower()})"
    if authenticator == "USERNAME_PASSWORD_MFA":
        return "an MFA sign-in (username_password_mfa), which asks for an approval"
    if authenticator in ("", "SNOWFLAKE") or params.get("password"):
        return (
            "a password sign-in, for which Snowflake can ask an enrolled user for an MFA approval"
        )
    return "a sign-in other than a key pair, an OAuth token or workload identity"


def restrictions(contract: Mapping[str, Any]) -> List[Restriction]:
    """Each column restriction and row filter of the contract's Snowflake exposes that covers a
    role. Raises ``UnresolvedPrincipal`` for a principal that names no role."""
    from fluid_build.cli._verify_snowflake_governance import covered_entries
    from fluid_build.iac.provider_match import is_cloud

    found: List[Restriction] = []
    for index, expose in enumerate(contract.get("exposes") or []):
        binding = expose.get("binding") if isinstance(expose, Mapping) else None
        if not isinstance(binding, Mapping) or not is_cloud(binding, "snowflake"):
            continue
        expose_id = str(expose.get("exposeId") or expose.get("id") or index)
        for _key, what, roles in covered_entries(expose):
            if roles:
                found.append(Restriction(expose_id, what, tuple(roles)))
    return found


def _resources_role(build: Mapping[str, Any]) -> Optional[str]:
    """``execution.runtime.resources.role`` as written: the build runner passes it as it is."""
    execution = build.get("execution")
    runtime = execution.get("runtime") if isinstance(execution, Mapping) else None
    resources = runtime.get("resources") if isinstance(runtime, Mapping) else None
    role = resources.get("role") if isinstance(resources, Mapping) else None
    return role if isinstance(role, str) and role else None


def _session_of(build: Mapping[str, Any]) -> Optional[Session]:
    """How forge's build runner signs in to Snowflake for ``build``, or ``None`` when it opens
    no session of its own there. Inline SQL on Snowflake: the settings the contract and the
    environment give, with the build's ``resources.role`` (``build_runners/base.py``). A dbt
    build on Snowflake: the profile forge generates, whose role is ``resources.role``, else
    ``SNOWFLAKE_ROLE``, else the user's default (``build_runners/dbt/profiles.py``). Neither a
    build on another platform, a job, a script nor an acquisition: they sign in on their own,
    if at all."""
    from fluid_build.build_runners.base import (
        embedded_sql_platform,
        is_dbt_build,
        is_embedded_sql_build,
    )
    from fluid_build.util.contract import (
        is_databricks_job_build,
        is_externally_run_build,
        is_spark_job_build,
    )

    build = dict(build)
    if is_databricks_job_build(build) or is_externally_run_build(build):
        return None
    if is_spark_job_build(build):  # the runner sends it to Spark ahead of inline SQL
        return None
    if embedded_sql_platform(build) != "snowflake":
        return None
    role = _resources_role(build)
    if is_embedded_sql_build(build):
        return Session(SQL, role)
    if is_dbt_build(build):
        return Session(DBT, role or os.getenv("SNOWFLAKE_ROLE") or None)
    return None


def _snowflake_builds(
    args: Any, logger: logging.Logger, contract: Mapping[str, Any]
) -> Tuple[Dict[str, Any], List[Mapping[str, Any]]]:
    """The contract as the apply resolved it, and the selected builds forge signs in to
    Snowflake for (as resolved, else as written), or ``[]`` when its provider is another one."""
    from fluid_build.build_runners._databricks_job_run import selected_builds
    from fluid_build.cli import _apply_opentofu_engine as engine
    from fluid_build.cli._snowflake_after_build import _binds_snowflake

    # The provider is read from the contract the apply holds, its templates resolved on a copy
    # (no file is read again), so a platform written as a template counts as it resolves; an
    # apply that is not on Snowflake stops here, before any session.
    assumed = "snowflake" if _binds_snowflake(contract) else "unknown"
    resolved, provider = engine.resolved_with_provider(args, logger, contract, assumed=assumed)
    if provider != "snowflake":
        return resolved, []
    build_id = getattr(args, "build_id", None)
    for candidate in (resolved, contract):
        builds = selected_builds(candidate, build_id, lambda b: _session_of(b) is not None)
        if builds:
            return resolved, builds
    return resolved, []


def _read_session(
    session: Session, contract: Mapping[str, Any], covered: Sequence[str]
) -> Tuple[str, Tuple[str, ...]]:
    """``(CURRENT_ROLE(), the covered roles held)`` of the session the build would open. The
    session is closed when the reads end, however they end."""
    from fluid_build.cli._verify_snowflake_governance import holds_role
    from fluid_build.providers.snowflake.connection import SnowflakeConnection
    from fluid_build.providers.snowflake.util.config import get_connection_params

    # ``schema=None``, as the SQL runner passes it. dbt's generated profile reads the
    # environment only, never the contract's settings.
    params = get_connection_params(contract=contract if session.kind == SQL else None, schema=None)
    asks = _sign_in_that_asks(params)
    if asks is not None:
        raise _SignInThatAsks(asks)
    # Only who the session is matters here. The database, schema and warehouse the build names
    # may not exist yet (a dry run, or a first apply), and a session that cannot use them
    # would not open; the reads below need none of them.
    for context in ("database", "schema", "warehouse"):
        params.pop(context, None)
    if session.kind == DBT:
        params.pop("role", None)  # the profile names only the role below, or none
    if session.role:
        params["role"] = session.role
    with SnowflakeConnection(
        **params, login_timeout=_TIMEOUT_S, network_timeout=_TIMEOUT_S
    ) as conn:
        rows = conn.execute("SELECT CURRENT_ROLE()")
        current = str(rows[0][0]) if rows and rows[0] and rows[0][0] is not None else "?"
        held = tuple(name for name in sorted(set(covered)) if holds_role(conn.execute, name))
    return current, held


def covered_builds(
    args: Any, logger: logging.Logger, contract: Mapping[str, Any]
) -> Tuple[List[CoveredBuild], List[Unchecked]]:
    """``(the build sessions that hold a covered role, the ones that could not be read)``.
    Opens no session unless a restriction covers a role and a selected build is one forge signs
    in to Snowflake for; one session per way of signing in. Raises only what resolving the
    contract and its restrictions raises."""
    from fluid_build.build_runners.base import is_dbt_build

    resolved, builds = _snowflake_builds(args, logger, contract)
    if not builds:
        return [], []
    found = restrictions(resolved)
    if not found:
        return [], []
    groups: Dict[Session, List[Mapping[str, Any]]] = {}
    for build in builds:
        session = _session_of(build)
        if session is not None:
            groups.setdefault(session, []).append(build)
    covered = [role for restriction in found for role in restriction.roles]
    sessions: List[CoveredBuild] = []
    unchecked: List[Unchecked] = []
    for session, members in sorted(groups.items(), key=lambda g: (g[0].kind, g[0].role or "")):
        ids = tuple(str(build.get("id") or "?") for build in members)
        try:
            current, held = _read_session(session, resolved, covered)
        except _SignInThatAsks as asks:
            unchecked.append(
                Unchecked(
                    ids,
                    f"{asks}, which this check does not start: it signs in only with a key pair, "
                    "an OAuth token or workload identity, which ask no one for anything",
                )
            )
            continue
        except Exception as exc:  # noqa: BLE001 - one session that cannot be read stops no other
            unchecked.append(Unchecked(ids, type(exc).__name__))
            continue
        hit = tuple(r for r in found if set(r.roles) & set(held))
        if hit:
            dbt = any(is_dbt_build(dict(build)) for build in members)
            sessions.append(CoveredBuild(ids, current, held, hit, dbt))
    return sessions, unchecked


#: Where a name from the contract or the server goes on after a line break it holds, in the
#: warning, its notes and the note ``fluid plan`` prints: deeper than their labels and than the
#: plan's own items (two columns in), so the name cannot pose as the next line of either.
_MARGIN = "    "


def _named(value: Any, indent: str = _MARGIN) -> str:
    """``value``, a name from the contract or the server, as typed errors show contract text
    (:func:`fluid_build._errors.spell`): a character a terminal would not show as written (a
    bidi control such as U+202E, a control character, a lone surrogate) spelled once the
    redactor has read it, and a line break kept, with ``indent`` after it."""
    return spell(value, indent)


def _listed(values: Sequence[Any], indent: str = _MARGIN) -> str:
    return ", ".join(_named(value, indent) for value in values)


def _warning(session: CoveredBuild) -> str:
    builds = _listed(session.builds)
    held = _listed(session.held)
    current_role = _named(session.current_role)
    lines = [
        f"Warning: build {builds} runs on Snowflake as {current_role}, which holds "
        f"{held}, a role the contract's column restrictions or row filters cover:"
    ]
    for restriction in session.restrictions:
        roles = _listed([role for role in restriction.roles if role in session.held])
        lines.append(
            f"  - exposes[{_named(restriction.expose)}] {_named(restriction.what)} "
            f"(covers {roles})"
        )
    lines.append(
        "  The build reads those values masked and only the rows the filters let through, and "
        "writes them that way into what it builds."
    )
    lines.append(
        "  Fix: run the build as a role no column restriction or row filter covers, or leave "
        f"{current_role} out of the grants of {held} (it may hold it through another "
        "role)."
    )
    if session.dbt:
        lines.append(f"  {_DBT_CAVEAT}")
    return "\n".join(lines)


def warn_covered_build_roles(
    args: Any, logger: logging.Logger, contract: Mapping[str, Any]
) -> List[CoveredBuild]:
    """Warn, before the build phase, about each build session that holds a role the contract's
    column restrictions or row filters cover. Never raises: a check that cannot run says so,
    naming its builds and the exception's class, and the apply goes on."""
    from fluid_build.cli._apply_opentofu_engine import cprint_literal
    from fluid_build.cli._logging import info

    try:
        sessions, unchecked = covered_builds(args, logger, contract)
    except Exception as exc:  # noqa: BLE001 - a notice never fails the apply
        cprint_literal(
            "\n  Note: whether the role a Snowflake build runs as reads masked values was not "
            f"checked: {type(exc).__name__}."
        )
        return []
    for session in sessions:
        cprint_literal(f"\n  {_warning(session)}")
        # Expose ids, what each restricts, the session's role and the covered roles it holds:
        # nothing of the connection or its credentials.
        info(
            logger,
            EVENT,
            current_role=session.current_role,
            held=list(session.held),
            restrictions=[
                {
                    "expose": r.expose,
                    "what": r.what,
                    "held": [role for role in r.roles if role in session.held],
                }
                for r in session.restrictions
            ],
        )
    for skipped in unchecked:
        cprint_literal(
            f"\n  Note: whether build {_listed(skipped.builds)} reads masked values on "
            f"Snowflake was not checked: {_named(skipped.reason)}."
        )
    return sessions


def build_role_notes(contract: Mapping[str, Any]) -> List[str]:
    """What ``fluid plan`` says, with no session: that a build-mode apply checks the build's
    role, when a Snowflake expose is restricted and a build is one forge signs in to Snowflake
    for. Text only: a contract this cannot read costs the note, never the plan."""
    try:
        restricted = restrictions(contract)
        builds = [
            build
            for build in contract.get("builds") or []
            if isinstance(build, Mapping) and _session_of(build) is not None
        ]
    except Exception:  # noqa: BLE001 - the schema gate refuses what this cannot read
        return []
    if not (restricted and builds):
        return []
    roles = sorted({role for restriction in restricted for role in restriction.roles})
    return [
        "a build that runs on Snowflake as a role holding "
        f"{_listed(roles)} (directly, or through another role such as SYSADMIN) "
        "reads the masked values and the filtered rows, and writes them that way. fluid apply in "
        "a build mode (amend-and-build, replace-and-build) checks the build's role before it "
        "runs it."
    ]


__all__ = [
    "DBT",
    "EVENT",
    "SQL",
    "CoveredBuild",
    "Restriction",
    "Session",
    "Unchecked",
    "build_role_notes",
    "covered_builds",
    "restrictions",
    "warn_covered_build_roles",
]
