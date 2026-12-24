# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Where an acquisition build may name a credential: under a sign-in's own key.

A connector needs the operator's password, so an acquisition build is rendered with credentials
(``build_runners/base.py``), unlike a build that runs SQL. Most of its settings are no sign-in,
though. So a credential-shaped variable
(:func:`~fluid_build.observability.secret_redactor.is_credential_variable_name`) is filled in only
under a key that names a sign-in (``password``, ``token``, ``user``, ``headers`` ...) inside the
source's ``connection`` or an engine's block, and never under a setting that makes data
(:data:`_MAKES_DATA`). An alert's webhook address and file path take none either.
:func:`credential_variables_elsewhere` finds the others, which are refused, and
:func:`resolve_for_runner` leaves them as written.

Where a sign-in goes is judged elsewhere: by the pairing check for a block that names an endpoint
(``util/env_templates.py::check_env_pairing``), and by the deployment host policy for the server
of a ``deployment.auth``.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Iterator, List, Mapping, Tuple

_Path = Tuple[str, ...]

#: The engines' own blocks under ``properties``.
_ENGINES = ("airbyte", "debezium", "dlt", "duckdb", "kafka-connect", "meltano")

#: Settings whose value becomes data, a query or metadata of the output, under keys the contract
#: makes up: the single message transforms of Kafka Connect and Debezium, the stream maps of the
#: Singer SDK, and an Iceberg sink's table properties, per-table settings and tags. Read
#: with ``-`` as ``_``, and wherever they stand in a key (``iceberg.catalog.table-default.x``).
_MAKES_DATA = (
    "auto_create_props",
    "iceberg.table",
    "predicates",
    "snapshot.select.statement.overrides",
    "stream_map_config",
    "stream_maps",
    "table_default",
    "table_override",
    "tags",
    "transforms",
)

#: Sign-in keys that ``is_sensitive_key_name`` does not know: a name, an id, a header, a key file.
_ALSO_SIGN_IN = frozenset(
    {
        "access.key",
        "access_key",
        "access_key_id",
        "client_id",
        "client_key",
        "connection_string",
        "consumer.key",
        "consumer_key",
        "dsn",
        "key_id",
        "keyfile",
        "keyfile_json",
        "keystore.key",
        "login",
        "passcode",
        "service_account_info",
        "service_account_json",
        "ssh_key",
        "ssl.key",
        "ssl_key",
        "tls_key",
        "user",
        "username",
    }
)
_HEADER_KEYS = frozenset({"header", "headers"})

#: Where a sign-in belongs, for the messages.
SIGN_IN_PLACES = (
    "A sign-in belongs under its own key (password, token, user, headers) in "
    "properties.source.connection, in the engine's connector settings or in its deployment.auth. "
    "An Iceberg catalog's belongs in properties.sink.catalogAuth, which takes the variable's name "
    "(credentialEnv, tokenEnv), not a placeholder."
)

#: Where a dbt project's secret belongs: it has no sign-in of forge-cli's.
DBT_SECRET_PLACE = (
    "A dbt project reads a secret itself, with env_var() in its own profiles.yml. For dbt in a "
    "container, list the variable's name in FLUID_DBT_FORWARD_ENV where fluid apply runs."
)

_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_SHELL_NAME = re.compile(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?")

#: Logs nothing: a placeholder that stays was refused already, or is another build's. Built
#: outside the logging registry, so no logging configuration can give it a handler or a level.
_SILENT_LOG = logging.Logger("fluid.acquisition_credentials.silent", logging.CRITICAL + 1)
_SILENT_LOG.addHandler(logging.NullHandler())
_SILENT_LOG.propagate = False


def is_acquisition(build: Any) -> bool:
    """Whether ``build`` lands a source: it has a ``properties.source`` block."""
    properties = build.get("properties") if isinstance(build, Mapping) else None
    return isinstance(properties, Mapping) and isinstance(properties.get("source"), Mapping)


def _signs_in(path: _Path) -> bool:
    """Whether a credential may stand at ``path``, the keys below ``properties``."""
    from fluid_build.observability.secret_redactor import is_sensitive_key_name

    if path[:2] == ("source", "connection"):
        below = path[2:]
    elif path and path[0] in _ENGINES:
        below = path[1:]
    else:
        return False
    keys = [_CAMEL.sub("_", key.strip()).lower().replace("-", "_") for key in below]
    # First: the contract makes up the names in these settings, ``transforms.password`` too.
    dotted = f".{'.'.join(keys)}."
    if any(f".{root}." in dotted for root in _MAKES_DATA):
        return False
    return any(
        is_sensitive_key_name(key.replace(".", "_"))
        or not _HEADER_KEYS.isdisjoint(key.split("."))
        or any(key == name or key.endswith(f".{name}") for name in _ALSO_SIGN_IN)
        for key in keys
    )


def _leaves(node: Any, path: _Path, where: str) -> Iterator[Tuple[_Path, str, str]]:
    if isinstance(node, str):
        yield path, where, node
    elif isinstance(node, Mapping):
        for key, item in node.items():
            yield from _leaves(item, (*path, str(key)), f"{where}.{key}")
    elif isinstance(node, (list, tuple)):
        for index, item in enumerate(node):
            yield from _leaves(item, path, f"{where}[{index}]")


def _channels(contract: Any) -> List[Any]:
    """``observability.alert.channels`` of ``contract``, or ``[]``."""
    for key in ("observability", "alert", "channels"):
        contract = contract.get(key) if isinstance(contract, Mapping) else None
    return contract if isinstance(contract, list) else []


def shell_credentials(text: Any) -> List[str]:
    """The credential-shaped variables ``text`` names as ``$NAME`` or ``${NAME}``: an alert's file
    path is expanded that way (``build_runners/_alerter.py``)."""
    from fluid_build.observability.secret_redactor import is_credential_variable_name

    found = _SHELL_NAME.findall(text) if isinstance(text, str) else []
    return [name for name in found if is_credential_variable_name(name)]


def dbt_vars(contract: Mapping[str, Any]) -> Iterator[Tuple[str, Any]]:
    """``(field, vars)`` for each build of ``contract`` that hands ``properties.vars`` to
    ``dbt --vars``. A Databricks job build refuses any placeholder
    there in its own words (``iac/providers/databricks_jobs.py``, ``vars-template``)."""
    from fluid_build.util.contract import is_databricks_job_build

    builds = contract.get("builds")
    for index, build in enumerate(builds if isinstance(builds, list) else []):
        properties = build.get("properties") if isinstance(build, Mapping) else None
        if not isinstance(properties, Mapping) or is_acquisition(build):
            continue
        if properties.get("vars") and not is_databricks_job_build(build):
            yield f"builds[{index}].properties.vars", properties["vars"]


def credential_variables_elsewhere(contract: Mapping[str, Any]) -> List[Tuple[str, str]]:
    """``(field, variable)`` for each setting of an acquisition build of ``contract``, of a dbt
    build's ``vars`` or of an alert's channel, that names a credential-shaped variable and is no
    sign-in."""
    from fluid_build.observability.secret_redactor import is_credential_variable_name
    from fluid_build.util.env_templates import placeholder_names

    def held(text: Any) -> List[str]:
        return [name for name in placeholder_names(text) if is_credential_variable_name(name)]

    builds = contract.get("builds")
    found: List[Tuple[str, str]] = []
    for index, build in enumerate(builds if isinstance(builds, list) else []):
        if is_acquisition(build):
            for path, where, text in _leaves(
                build["properties"], (), f"builds[{index}].properties"
            ):
                if not _signs_in(path):
                    found += [(where, name) for name in held(text)]
    for field, variables in dbt_vars(contract):
        # Under any key: ``api_token`` there is a name the project made up.
        found += [
            (where, name)
            for _path, where, text in _leaves(variables, (), field)
            for name in held(text)
        ]
    for index, channel in enumerate(_channels(contract)):
        if isinstance(channel, Mapping):
            where = f"observability.alert.channels[{index}]"
            found += [(f"{where}.url", name) for name in held(channel.get("url"))]
            named = [*held(channel.get("path")), *shell_credentials(channel.get("path"))]
            found += [(f"{where}.path", name) for name in named]
    return found


def _pick(held: Any, filled: Any, path: _Path) -> Any:
    """``filled`` where a sign-in stands, else ``held``: two renders of one value."""
    if isinstance(held, Mapping):
        return {key: _pick(item, filled[key], (*path, str(key))) for key, item in held.items()}
    if isinstance(held, list):
        return [_pick(item, other, path) for item, other in zip(held, filled, strict=True)]
    return filled if _signs_in(path) else held


def _held_back(value: Any) -> Any:
    from fluid_build.util.env_templates import render_contract

    return render_contract(value, strip=False, logger=_SILENT_LOG)


def resolve_source(source: Any) -> Any:
    """An acquisition's ``properties.source`` with its placeholders filled in, a credential-shaped
    one only under a sign-in's key."""
    from fluid_build.util.binding_paths import resolve_env_placeholders

    everything = resolve_env_placeholders(source)  # first, so its error names every unset variable
    return _pick(_held_back(source), everything, ("source",))


def resolve_for_runner(value: Mapping[str, Any]) -> Any:
    """A build, or a whole contract, with its placeholders filled in for a runner: a
    credential-shaped one only under a sign-in's key of an acquisition build. An unset variable
    raises as in :func:`~fluid_build.util.env_templates.render_contract`."""
    from fluid_build.util.binding_paths import resolve_env_placeholders

    everything = resolve_env_placeholders(value)  # first, so its error names every unset variable
    held = _held_back(value)

    def build_for(written: Any, kept: Any, filled: Any) -> Any:
        if not is_acquisition(written):
            return kept
        return {**kept, "properties": _pick(kept["properties"], filled["properties"], ())}

    builds = value.get("builds")
    if not isinstance(builds, list):
        return build_for(value, held, everything)
    triples = zip(builds, held["builds"], everything["builds"], strict=True)
    return {**held, "builds": [build_for(*triple) for triple in triples]}
