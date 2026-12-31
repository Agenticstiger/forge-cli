# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What a build's Kafka Connect connectors are called, what each reads its changes as, and two
builds that would share either.

Kafka Connect knows a connector by its name alone, and a runner updates the one that is there.
The default names are made from the product, so two builds of one contract lead to the same
connectors: the build that runs last takes over the other's, and that stream stops without a word.

The runners read the names here, and :func:`name_clashes` is the check ``fluid validate``, ``plan``
and ``apply`` make (``schema_manager.py``). A clash is refused, not renamed: a build id in the
default name would leave the running connector behind as soon as a contract grows from one build to
two, unknown to forge and still writing.

A change-data-capture connector also takes a place in the database: a replication slot on
PostgreSQL, which serves one reader, and a server id on MySQL, where two readers with one id throw
each other out. :func:`settle_reader` gives a new connector its own and leaves one that exists with
what it has, because a new slot does not hold the changes since the old one's position.
"""

from __future__ import annotations

import hashlib
import re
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

#: Debezium's connector classes that take a place in the database, by the start of their name.
_DIALECTS = {
    "io.debezium.connector.postgresql.": "postgres",
    "io.debezium.connector.mysql.": "mysql",
    "io.debezium.connector.mariadb.": "mysql",
}

#: The connector settings of that place, each with its key in ``source.connection``.
_READER_SETTINGS = {
    "postgres": (("slot.name", "slot_name"), ("publication.name", "publication_name")),
    "mysql": (("database.server.id", "server_id"),),
}

#: PostgreSQL cuts a longer name (NAMEDATALEN).
_SLOT_NAME_LENGTH = 63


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


def _digest(product_id: Any, build_id: Any) -> str:
    return hashlib.sha256(f"{product_id}\x00{build_id}".encode()).hexdigest()


def own_slot_name(product_id: Any, build_id: Any) -> str:
    """The replication slot of a new connector: ``fluid_<product>_<build>_<digest>`` in
    ``[a-z0-9_]``. The digest tells apart what reads the same without it: ``orders`` with the
    build ``eu_cdc`` and ``orders_eu`` with ``cdc``, ``sales.eu`` and ``sales-eu``."""
    name = re.sub(r"[^a-z0-9_]", "_", f"fluid_{product_id}_{build_id}".lower())
    return f"{name[: _SLOT_NAME_LENGTH - 9]}_{_digest(product_id, build_id)[:8]}"


def own_server_id(product_id: Any, build_id: Any) -> int:
    """The MySQL server id of a new connector: above the ids servers are commonly given, and
    above Debezium's customary 184054."""
    low = 200_000
    return low + int(_digest(product_id, build_id)[:8], 16) % (2**31 - low)


def reader_dialect(connector_class: Any) -> Optional[str]:
    """``postgres`` or ``mysql`` for a Debezium connector class that takes a place there."""
    name = str(connector_class or "")
    return next((found for start, found in _DIALECTS.items() if name.startswith(start)), None)


def settle_reader(
    config: Dict[str, Any],
    *,
    connection: Mapping[str, Any],
    extra: Mapping[str, Any],
    existing: Optional[Mapping[str, Any]],
    product_id: Any,
    build_id: Any,
) -> None:
    """Set what the connector of ``config`` reads its changes as.

    What the contract names counts (``extra`` is ``debezium.extra_config``, already in
    ``config``). Otherwise a connector that exists (``existing``, its config) keeps what it has,
    none included, and a new one gets its own.
    """
    dialect = reader_dialect(config.get("connector.class"))
    if dialect is None:
        return
    if existing is not None and reader_dialect(existing.get("connector.class")) != dialect:
        existing = None  # a connector of another kind has no place in this database yet
    own = {
        "slot.name": lambda: own_slot_name(product_id, build_id),
        "database.server.id": lambda: str(own_server_id(product_id, build_id)),
    }
    if str(extra.get("publication.autocreate.mode") or "").lower() == "filtered":
        # Debezium sets the table list of a filtered publication to its own tables, so a
        # shared one loses the other reader's.
        own["publication.name"] = lambda: str(config["slot.name"])
    for key, written in _READER_SETTINGS[dialect]:
        if key in extra:
            continue
        if connection.get(written) not in (None, ""):
            config[key] = str(connection[written])
        elif existing is not None:
            if key in existing:
                config[key] = existing[key]
            else:
                config.pop(key, None)
        elif key in own:
            config[key] = own[key]()


def _slot_read(config: Mapping[str, Any]) -> Optional[Tuple[str, str, str, str]]:
    """``(host, port, database, slot)`` the connector of ``config`` reads, on PostgreSQL."""
    if reader_dialect(config.get("connector.class")) != "postgres":
        return None
    return (
        str(config.get("database.hostname") or "").strip().lower(),
        str(config.get("database.port") or 5432),
        str(config.get("database.dbname") or ""),
        str(config.get("slot.name") or "debezium"),  # Debezium's default
    )


def other_reader_of_slot(
    name: str, config: Mapping[str, Any], others: Mapping[str, Mapping[str, Any]]
) -> Optional[str]:
    """The first of ``others`` (name to config) that reads the slot ``config`` would read."""
    mine = _slot_read(config)
    if mine is None:
        return None
    return next((n for n in sorted(others) if n != name and _slot_read(others[n]) == mine), None)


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


def connect_address(server_url: str) -> str:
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
        yield _Deployed(position, key, connect_address(server_url), names, shown)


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


def _build_slot(build: Any, product_id: str) -> Optional[Tuple[Dict[str, Any], Any]]:
    """For a build that reads PostgreSQL through Debezium: host, port, database and slot as the
    contract writes them (or as a new connector gets them), and as the runner reads them."""
    from fluid_build.util.binding_paths import resolve_env_placeholders

    if not isinstance(build, Mapping):
        return None
    key = _ENGINES.get(str(build.get("engine") or "").strip().lower())
    if key is None:
        return None
    props = _mapping(build.get("properties"))
    source, own = _mapping(props.get("source")), _mapping(props.get(key))
    connector_class = own.get("connector_class")
    kind = str(source.get("kind") or "") if key == "debezium" else ""
    if connector_class:
        if reader_dialect(connector_class) != "postgres":
            return None
    elif "postgres" not in kind:
        return None
    connection = _mapping(source.get("connection"))
    written = {
        "database.hostname": connection.get("host", "localhost"),
        "database.port": connection.get("port", 5432),
        "database.dbname": connection.get("database", ""),
        "slot.name": connection.get("slot_name")
        or own_slot_name(product_id, build.get("id", "unknown")),
    }
    # Debezium Server gets no extra_config.
    if key == "debezium" and _mapping(own.get("deployment")).get("mode") != "embedded":
        extra = _mapping(own.get("extra_config"))
        written.update({name: extra[name] for name in written if name in extra})
    rendered = _mapping(resolve_env_placeholders(written, unset="defer"))
    postgres = "io.debezium.connector.postgresql.PostgresConnector"
    return written, _slot_read({**rendered, "connector.class": postgres})


def _slot_clashes(contract: Mapping[str, Any]) -> Iterator[Tuple[int, str]]:
    """``(position, message)`` for each build that would read the replication slot of an earlier
    one, on any Kafka Connect cluster and on Debezium Server: the slot is the database's."""
    builds = contract.get("builds")
    product_id = str(contract.get("id") or "")
    readers: Dict[Any, int] = {}
    for position, build in enumerate(builds if isinstance(builds, list) else []):
        found = _build_slot(build, product_id)
        if found is None:
            continue
        written, read = found
        first = readers.setdefault(read, position)
        if first != position:
            yield (
                position,
                f"builds[{position}]: it would read replication slot {written['slot.name']!r} of "
                f"database {written['database.dbname']!r} on {written['database.hostname']}:"
                f"{written['database.port']}, which builds[{first}] reads too. A slot serves one "
                "reader: the other gets its first copy and then no change. Give one of the two "
                "another source.connection.slot_name (debezium.extra_config slot.name, where "
                "that sets it). If one of them gets changes already, leave it as it is and "
                "change the other; a connector that exists also needs a new first copy.",
            )


def name_clashes(contract: Mapping[str, Any]) -> List[Tuple[int, str]]:
    """``(position, message)`` for each build of ``contract`` that would take over a connector, or
    the topics, of an earlier one on the same Kafka Connect cluster, or read its replication
    slot."""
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
    clashes.extend(_slot_clashes(contract))
    return clashes


__all__ = [
    "ConnectorNames",
    "connect_address",
    "debezium_names",
    "kafka_connect_names",
    "name_clashes",
    "other_reader_of_slot",
    "own_server_id",
    "own_slot_name",
    "reader_dialect",
    "settle_reader",
]
