# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What a build's Kafka Connect connectors are called, and two builds that would share one.

Kafka Connect knows a connector by its name alone, and a runner updates the one that is there.
The default names are made from the product, so two builds of one contract lead to the same
connectors: the build that runs last takes over the other's, and that stream stops without a word.

The runners read the names here, and :func:`name_clashes` is the check ``fluid validate``, ``plan``
and ``apply`` make (``schema_manager.py``). A clash is refused, not renamed: a build id in the
default name would leave the running connector behind as soon as a contract grows from one build to
two, unknown to forge and still writing.
"""

from __future__ import annotations

from typing import Any, Dict, Iterator, List, Mapping, NamedTuple, Optional, Tuple
from urllib.parse import urlsplit

#: ``properties`` key of each engine that deploys to Kafka Connect.
_ENGINES = {
    "kafka-connect": "kafka-connect",
    "kafka_connect": "kafka-connect",
    "debezium": "debezium",
}


#: What two ``debezium`` builds must not share either; their runner has a default for both.
_OWN_READER = (
    " Two builds that read one database also need a reader each there: "
    "source.connection.slot_name on PostgreSQL, source.connection.server_id on MySQL."
)


class ConnectorNames(NamedTuple):
    """The names one build takes on a Kafka Connect cluster."""

    source: str
    #: The companion sink connector; ``None`` when the build deploys none.
    sink: Optional[str] = None
    #: Debezium's logical server name: the prefix of its topics, and of its schema history.
    server: Optional[str] = None


def kafka_connect_names(
    props: Mapping[str, Any], product_id: str, *, has_sink: bool
) -> ConnectorNames:
    """For a ``kafka-connect`` build; ``props`` is ``properties.kafka-connect``."""
    source = props.get("connector_name") or f"forge-{product_id.replace('.', '-')}"
    sink = (props.get("sink_connector_name") or f"{source}-sink") if has_sink else None
    return ConnectorNames(str(source), None if sink is None else str(sink))


def debezium_names(props: Mapping[str, Any], product_id: str) -> ConnectorNames:
    """For a ``debezium`` build that is not embedded; ``props`` is ``properties.debezium``."""
    source = props.get("connector_name") or f"forge-debezium-{product_id.replace('.', '-')}"
    server = props.get("server_name") or product_id.replace(".", "_")
    return ConnectorNames(str(source), server=str(server))


class _Deployed(NamedTuple):
    position: int
    key: str
    address: str
    #: As the runner takes them, each ``{{ env.X }}`` rendered where the variable is set.
    names: ConnectorNames
    #: As the contract writes them, for a message: a rendered value is not the contract's text.
    written: ConnectorNames


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _address(server_url: str) -> str:
    """The Connect cluster ``server_url`` names, without credentials or a final slash."""
    try:
        parts = urlsplit(server_url.strip())
    except ValueError:  # the runner refuses it; two alike are still one address
        return server_url.strip()
    scheme = parts.scheme.lower()
    host = parts.netloc.rpartition("@")[2].lower()
    if (scheme, host.rpartition(":")[2]) in {("http", "80"), ("https", "443")}:
        host = host.rpartition(":")[0]
    return f"{scheme}://{host}{parts.path.rstrip('/')}"


def _deployed(contract: Mapping[str, Any]) -> Iterator[_Deployed]:
    """The builds of ``contract`` that deploy to Kafka Connect, of any shape."""
    builds = contract.get("builds")
    product_id = str(contract.get("id") or "")
    for position, build in enumerate(builds if isinstance(builds, list) else []):
        if not isinstance(build, Mapping):
            continue
        key = _ENGINES.get(str(build.get("engine") or "").strip().lower())
        if key is None:
            continue
        written = _mapping(_mapping(build.get("properties")).get(key))
        props = _rendered(written)
        deployment = _mapping(props.get("deployment"))
        server_url = deployment.get("server_url")
        if not isinstance(server_url, str) or not server_url.strip():
            continue
        if key == "debezium" and deployment.get("mode", "bring-your-own") == "embedded":
            continue
        names, shown = (_names(key, build, p, product_id) for p in (props, written))
        yield _Deployed(position, key, _address(server_url), names, shown)


def _rendered(props: Mapping[str, Any]) -> Mapping[str, Any]:
    """The settings that decide a name or an address, as the runner gets them. An unset variable
    stays as written: what it will be is not known here."""
    from fluid_build.util.binding_paths import resolve_env_placeholders

    decide = ("deployment", "connector_name", "sink_connector_name", "server_name", "extra_config")
    given = {key: props[key] for key in decide if key in props}
    return {**props, **_mapping(resolve_env_placeholders(given, unset="defer"))}


def _names(
    key: str, build: Mapping[str, Any], props: Mapping[str, Any], product_id: str
) -> ConnectorNames:
    if key != "debezium":
        return kafka_connect_names(props, product_id, has_sink=_has_sink(build, props))
    names = debezium_names(props, product_id)
    # The runner merges extra_config last, so its prefix is the one the connector gets.
    prefix = _mapping(props.get("extra_config")).get("topic.prefix")
    return names._replace(server=str(prefix)) if prefix else names


def _has_sink(build: Mapping[str, Any], props: Mapping[str, Any]) -> bool:
    """Whether a ``kafka-connect`` build deploys a sink connector: one it writes out, or an Iceberg
    sink the runner derives. The second is ``iceberg_sink_plan(build).derives``, asked here without
    the runners' package, which this module may not import; a test holds the two together."""
    written = props.get("sink_connector_config")
    # A sink of another shape is the schema's to refuse.
    sink = _mapping(_mapping(build.get("properties")).get("sink"))
    iceberg = str(sink.get("format") or "").lower() == "iceberg"
    return bool(written) or (iceberg and bool(props.get("iceberg_sink_enabled", written is None)))


def name_clashes(contract: Mapping[str, Any]) -> List[Tuple[int, str]]:
    """``(position, message)`` for each build of ``contract`` that would take over a connector, or
    the topics, of an earlier one on the same Kafka Connect cluster."""
    clashes: List[Tuple[int, str]] = []
    connectors: Dict[Tuple[str, str], int] = {}
    servers: Dict[Tuple[str, str], int] = {}
    for build in _deployed(contract):
        setting = f"properties.{build.key}"
        here = f"builds[{build.position}]"
        for name, shown in (
            (build.names.source, build.written.source),
            (build.names.sink, build.written.sink),
        ):
            if name is None:
                continue
            first = connectors.setdefault((build.address, name), build.position)
            if first == build.position:
                continue
            clashes.append(
                (
                    build.position,
                    f"{here}: its connector {shown!r} has the name of one of builds[{first}] on "
                    "the same Kafka Connect cluster. The build that runs last takes over the "
                    "other's connector, and that stream stops. If one of the two runs already, "
                    "the connector is the one of the build that ran last: leave that build as it "
                    f"is, and set {setting}.connector_name on the other."
                    + (_OWN_READER if build.key == "debezium" else ""),
                )
            )
            break
        if build.names.server is None:
            continue
        first = servers.setdefault((build.address, build.names.server), build.position)
        if first != build.position:
            clashes.append(
                (
                    build.position,
                    f"{here}: its Debezium server name {build.written.server!r} is that of "
                    f"builds[{first}] on the same Kafka Connect cluster. It is the prefix of the "
                    "topics, so the two would write into each other's. Leave the build that runs "
                    f"already as it is, and set {setting}.server_name (or topic.prefix, where "
                    "extra_config sets it) on the other. If both run, the other gets topics of "
                    "its own with the new name, and probably a new snapshot: move its readers "
                    "to them.",
                )
            )
    return clashes


__all__ = ["ConnectorNames", "debezium_names", "kafka_connect_names", "name_clashes"]
