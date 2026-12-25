# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Input / output port mapping.

Each FLUID expose becomes one ``outputPorts[]`` entry; each FLUID expect
becomes one ``inputPorts[]`` entry. ``contractId`` is the one the expose names
for itself when it names one (``contract.id``, or the id an ODPS import
recorded), and otherwise follows the convention ``{productId}.{portName}``
(matches :mod:`fluid_build.providers.datamesh_manager.datamesh_manager`).
Either way it equals the ``id`` of the per-port ODCS contract the provider
emits as a sibling file — both sides resolve it through
:func:`fluid_build.util.contract.expose_contract_id`, and
:meth:`BitolOdpsProvider.render` refuses an export in which two ports would
resolve to one id. The equality is held by that refusal, not by the two call
sites happening to agree.

Per-port pass-throughs flow through ``expose.odps_passthrough.*`` /
``expect.odps_passthrough.*`` for round-trip:

  - ``sbom``, ``input_contracts``  (output-port only)
  - ``custom_properties``, ``authoritative_definitions``, ``tags``
  - ``port_type``                  (overrides the provider-derived type)
  - ``untyped_platform``           (the platform of a port whose document states no type)
  - ``port_name``                  (the port's own name, where the exposeId is not it:
    see :func:`expose_ids_for_ports`)
  - ``v1_1_0``                     (``id``, ``deprecated``, ``synonyms``, ``context``)
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any, Dict, List, Optional, Tuple

from fluid_build.policy._common import mapping_at
from fluid_build.util.contract import (
    builds_to_canonical_input_ports,
    consumes_to_canonical_ports,
    description_text,
)

from .base import (
    PASSTHROUGH_KEY,
    ExportCtx,
    ImportCtx,
    contract_id_for_expose,
    contract_id_for_port,
    expect_passthrough,
    expose_passthrough,
    fluid_id,
    get_expect_passthrough,
    get_expose_passthrough,
    keep_v110_fields,
    replay_v110_fields,
)
from .types import provider_to_port_type

# Bitol ``InputPort`` has no field for a version range — ``version`` names one
# exact version — so the FLUID consume's ``versionConstraint`` rides in the one
# open slot the closed object leaves, under a name that says whose it is.
VERSION_CONSTRAINT_PROPERTY = "fluidVersionConstraint"

# What v1.1.0 added to a port and FLUID has no field for (RFC 0051, 0041, 0038, optional ids).
INPUT_PORT_V110_FIELDS = ("id", "deprecated")
OUTPUT_PORT_V110_FIELDS = ("id", "deprecated", "synonyms", "context")


def _range_lower_bound(constraint: Any) -> Optional[str]:
    """The lowest version a semver range accepts, as an exact semver string.

    Only the forms ``$defs.semverRange`` documents: ``^1.2``, ``~1.4``,
    ``>=1.0.0`` and an exact version. Anything else returns ``None`` so the
    caller falls back rather than guesses — a wrong exact version in exported
    lineage is worse than the constant it replaces, because it reads as a fact
    somebody established. ``>1.0.0`` is among the refusals on purpose: it does
    not accept 1.0.0, and its true lower bound is the next version, which semver
    gives no way to name.

    Deliberately not a semver library: none of ``semver``,
    ``semantic_version`` or ``packaging`` is a declared dependency of this
    project, and the CLI's core is kept lean on purpose. ``schema_manager.VersionConstraint`` is also not reused: it rejects
    the caret outright ("Invalid FLUID version format"), does not normalise to
    three components, and is the FLUID *schema* version type — pointing it at an
    upstream data product's version would overload it and put ``--min-version``
    at risk for no gain.
    """
    if not isinstance(constraint, str):
        return None
    text = constraint.strip()
    if not text or "," in text or "||" in text or " " in text:
        return None
    for prefix in ("^", "~", ">=", "="):
        if text.startswith(prefix):
            text = text[len(prefix) :].strip()
            break
    if not text or any(c in text for c in "<>=*xX^~"):
        return None
    parts = text.split(".")
    # ``isascii()`` as well as ``isdigit()``: the latter is true for Arabic-Indic
    # digits and superscripts, so ``^١.٢`` would otherwise be read as a range and
    # its "lower bound" emitted verbatim into a version field. A leading zero is
    # refused for the same reason — ``^01.2`` is a schema-valid constraint
    # (``semverRange`` carries no pattern) but ``01.2.0`` matches neither
    # ``$defs.semver`` nor any resolver, so it is worse than the fallback.
    if not 1 <= len(parts) <= 3 or not all(
        p.isascii() and p.isdigit() and (p == "0" or not p.startswith("0")) for p in parts
    ):
        return None
    # ``^2.1`` and ``~1.4`` accept 2.1.0 and 1.4.0 as their lowest member; an
    # omitted component is zero, which is how npm's range grammar — the one
    # ``$defs.semverRange``'s examples come from — reads a partial version.
    while len(parts) < 3:
        parts.append("0")
    return ".".join(parts)


# ----- FLUID → ODPS --------------------------------------------------------


def to_odps(ctx: ExportCtx) -> None:
    fluid = ctx.fluid
    product_id = fluid_id(fluid) or "product"

    # Input ports are resolved first because an output port's ``inputContracts``
    # names them: deriving that list from the already-resolved
    # ``(contractId, version)`` pairs is what keeps the two halves of one
    # document agreeing, instead of two sites each deciding a version. Only the
    # authored subset feeds the derivation — see ``_build_input_ports``. The
    # ``ctx.odps`` keys are still assigned outputPorts-first below, so the
    # emitted key order is unchanged.
    input_ports, authored_ports = _build_input_ports(fluid, ctx, product_id)
    derived_input_contracts = _input_contracts_from_ports(authored_ports)

    output_ports = []
    for expose in fluid.get("exposes") or []:
        if not isinstance(expose, Mapping):
            continue
        port = _expose_to_output_port(expose, product_id, ctx, derived_input_contracts)
        if port:
            output_ports.append(port)
    if output_ports:
        ctx.odps["outputPorts"] = output_ports

    if input_ports:
        ctx.odps["inputPorts"] = input_ports


def _input_contracts_from_ports(
    input_ports: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """The ``outputPorts[].inputContracts`` a product's own consumes imply.

    Takes the *authored* input ports only (``_build_input_ports``' second
    return value), never the full list.

    Every output port receives the same entries. ODPS models the key per port,
    but FLUID's ``consumes[]`` is product-level — ``$defs.consumeRef`` has no
    expose selector — so there is no per-expose upstream mapping to narrow it
    with, and claiming one would be invention.

    Bitol ``$defs.InputContract`` is ``additionalProperties: false`` with
    ``required: [id, version]`` and no other properties, so an entry is exactly
    the input port's resolved ``contractId`` and ``version`` — read from the
    ports rather than recomputed, so the lineage cannot name a contract or a
    version the document's own input ports do not.

    Until this existed, ``inputContracts`` came only from an imported ODPS
    document's pass-through, so a contract written in FLUID exported output
    ports that named none of their upstreams and a catalog reading lineage
    there saw a product with no dependencies at all.
    """
    contracts: List[Dict[str, Any]] = []
    seen: set = set()
    for port in input_ports:
        contract_id = port.get("contractId")
        version = port.get("version")
        if not contract_id or not version:
            continue
        key = (str(contract_id), str(version))
        if key in seen:
            continue
        seen.add(key)
        contracts.append({"id": str(contract_id), "version": str(version)})
    return contracts


def _consume_to_input_port(
    canonical: Mapping[str, Any], name: str, contract_id: Optional[str]
) -> Dict[str, Any]:
    """One Bitol ODPS ``InputPort`` from one normalized ``consumes[]`` entry.

    The version is resolved in a chain: the exact version the author states
    (``contractVersion``) wins; failing that, the lowest version the declared
    range accepts; failing that, the consume's own ``version`` or the provider
    default. The chain ENDS at that constant rather than omitting the field,
    because ODPS v1.0.0 — the default emit target — has ``version`` in
    ``InputPort``'s ``required``, so an omission would make every such export
    invalid. Before the middle step existed, a consume stating only a range had
    neither of the other two and every such export claimed ``version: 1.0.0`` —
    a pin the contract never made.

    ``versionConstraint`` itself has no field in that closed object, so it rides
    along as a ``customProperties`` entry. Dropping it left an export claiming
    the upstream is pinned to exactly one version when the contract said
    "any 1.x".
    """
    constraint = canonical.get("version_constraint")
    resolved_version = (
        canonical.get("contract_version") or _range_lower_bound(constraint) or canonical["version"]
    )
    port: Dict[str, Any] = {
        "name": name,
        "version": str(resolved_version),
        "contractId": contract_id or name,
    }
    if constraint:
        port["customProperties"] = [
            {
                "property": VERSION_CONSTRAINT_PROPERTY,
                "value": str(constraint),
                "description": (
                    "FLUID consumes[].versionConstraint — the semver range "
                    "this product accepts from the upstream contract."
                ),
            }
        ]
    return port


def consume_ports(canonicals: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """The input port of each normalized ``consumes[]`` entry, in order.

    Entries that name one upstream port get the same object. Two that share only its name get a
    name each."""
    by_upstream: Dict[Tuple[str, Optional[str]], Dict[str, Any]] = {}
    taken: set = set()

    def unique_name(base: str, ref: Optional[str]) -> str:
        """Return ``base`` if not yet used, otherwise a disambiguated form
        derived from ``ref`` (the upstream productId). Falls back to a
        numeric suffix when ``ref`` is missing or already collides too."""
        if base not in taken:
            return base
        if ref:
            # productId is dot-segmented; take the tail segment as the
            # disambiguator so the resulting name stays readable.
            tail = str(ref).rsplit(".", 1)[-1]
            candidate = f"{tail}__{base}" if tail and tail != base else f"{ref}__{base}"
            if candidate not in taken:
                return candidate
        # Last resort: numeric suffix.
        i = 2
        while f"{base}_{i}" in taken:
            i += 1
        return f"{base}_{i}"

    ports: List[Dict[str, Any]] = []
    for canonical in canonicals:
        contract_id = input_port_contract_id(canonical)
        upstream = (canonical["name"], contract_id)
        if upstream not in by_upstream:
            name = unique_name(canonical["name"], canonical.get("reference"))
            taken.add(name)
            by_upstream[upstream] = _consume_to_input_port(canonical, name, contract_id)
        ports.append(by_upstream[upstream])
    return ports


def _build_input_ports(
    fluid: Mapping[str, Any], ctx: ExportCtx, product_id: str
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Assemble Bitol ODPS v1.0.0 ``InputPort`` list from any FLUID lineage.

    Three lineage sources are handled, in priority order:

    1. ``consumes[]`` (FLUID 0.7.2+ canonical lineage) — normalized via
       :func:`consumes_to_canonical_ports`. Strips FLUID-specific fields
       (``id``, ``description``, ``reference``, ``required``, ``sourceSystemId``)
       since v1.0.0 ``InputPort`` is ``additionalProperties: false``, and
       carries ``versionConstraint`` — which that closed object has no field
       for — as a ``customProperties`` entry. ``contractId`` comes from
       :func:`input_port_contract_id`.
    2. ``builds[].properties.source`` (SDP convention) — normalized via
       :func:`builds_to_canonical_input_ports`. Emits per-source-stream
       ports with synthetic ``contractId`` and ``customProperties`` for
       downstream DMM source-system lineage.
    3. ``expects[]`` (FLUID 0.7.1 legacy) — handled inline via
       :func:`_expect_to_input_port` for back-compat.

    De-duped by ``(name, contract_id)`` so authors who wire both ``consumes``
    and ``builds.source`` for the same upstream get one InputPort, not two —
    but two ``consumes[]`` that target *different* upstream products with the
    same ``exposeId`` (e.g. both ``silver.b1`` and ``silver.b2`` expose
    ``data_analytics_platform``) each produce their own InputPort with a
    disambiguating name (``b1__data_analytics_platform`` / ``b2__…``). Before
    this dedup keyed by name alone, the second consume was silently dropped
    and downstream catalogs lost half the lineage.

    Returns ``(input_ports, authored_ports)``. ``authored_ports`` is the path-1
    subset — the upstream *contracts* this contract names, and the only lineage
    ``outputPorts[].inputContracts`` may be derived from.

    Path 2 is excluded because its ``contractId`` is synthesized as
    ``<kind>://<database>/<stream>`` for a source that has no contract at all
    (see :func:`builds_to_canonical_input_ports`). That synthesis exists to
    populate ``inputPorts[].contractId``, which ODPS v1.0.0 requires;
    ``inputContracts`` is optional, so naming an id no catalog can resolve is
    worse than naming nothing — the failure
    :func:`input_port_contract_id` describes: an id that resolves in no
    catalog following the reference.

    Path 3 is excluded because ``expects[]`` is also the carrier an imported
    ODPS document's input ports arrive on, and an imported document's
    output-port lineage is whatever that document said — including nothing.
    Deriving it there made import → export add a dependency the author never
    wrote, which the round-trip tests caught.
    """
    logger = getattr(ctx, "logger", None)
    default_version = (ctx.options or {}).get("default_port_version", "1.0.0")

    # Path 1: consumes[]
    authored_ports: List[Dict[str, Any]] = []
    for consume_port in consume_ports(
        consumes_to_canonical_ports(fluid, default_version=default_version, logger=logger)
    ):
        # Two consumes of one upstream share one port object.
        if not any(consume_port is port for port in authored_ports):
            authored_ports.append(consume_port)
    input_ports = list(authored_ports)
    seen_names = {port["name"] for port in input_ports}

    # Path 2 — builds[].properties.source (SDP source streams)
    canonicals = builds_to_canonical_input_ports(
        fluid, default_version=default_version, logger=logger
    )

    for canonical in _not_said_by_an_import(fluid, canonicals):
        name = canonical["name"]
        if name in seen_names:
            continue
        seen_names.add(name)
        port: Dict[str, Any] = {
            "name": name,
            "version": canonical["version"],
            "contractId": str(canonical["contract_id"]),
        }
        custom_props: List[Dict[str, Any]] = []
        sys_id = canonical.get("source_system_id")
        if sys_id:
            custom_props.append({"property": "sourceSystem", "value": sys_id})
        kind = canonical.get("kind")
        if kind:
            custom_props.append({"property": "sourceKind", "value": kind})
        if custom_props:
            port["customProperties"] = custom_props
        input_ports.append(port)

    # Path 3: expects[] (FLUID 0.7.1 legacy, and the input ports an ODPS import parked)
    _add_expected_ports(input_ports, fluid, ctx, product_id, canonicals)

    return input_ports, authored_ports


#: What makes two input ports the same one: name, version and contract.
PortKey = Tuple[str, str, str]
#: On a parked input port that ``consumes`` also states: it holds only what the
#: document said beyond them, and is no port of its own once they no longer state it.
BESIDE_LINEAGE = "beside_lineage"
#: On a parked input port that is a source stream of a build: which one (:func:`stream_of_port`).
#: The port goes when no build reads it.
OF_A_BUILD = "of_a_build"
#: The option an export lists such a leftover in, for the provider to report.
UNPLACED_OPTION = "unplaced"


def _add_expected_ports(
    input_ports: List[Dict[str, Any]],
    fluid: Mapping[str, Any],
    ctx: ExportCtx,
    product_id: str,
    canonicals: Sequence[Mapping[str, Any]],
) -> None:
    """Add the ports of ``expects[]`` to ``input_ports``, which holds what the lineage gave.
    ``canonicals`` are the source streams the builds read."""
    names = {port["name"] for port in input_ports}
    placed: Dict[PortKey, List[Dict[str, Any]]] = {}
    for port in input_ports:
        placed.setdefault(port_key(port), []).append(port)
    for expect in fluid.get("expects") or []:
        expected = (
            _expect_to_input_port(expect, product_id, ctx) if isinstance(expect, Mapping) else None
        )
        if not expected:
            continue
        if PASSTHROUGH_KEY not in expect:
            # Written by hand: it repeats an upstream above by its name.
            if expected["name"] not in names:
                names.add(expected["name"])
                input_ports.append(expected)
            continue
        # Imported: the same port is the one with its name, version and contract. One name can
        # carry several versions, so a name alone pairs nothing.
        partners = placed.get(port_key(expected))
        lost = _builds_of(expect, canonicals) == []
        if partners and not lost:
            _add_what_the_document_said(partners.pop(0), expected)
        elif lost or get_expect_passthrough(expect).get(BESIDE_LINEAGE):
            ctx.options.setdefault(UNPLACED_OPTION, []).append(
                f"inputPorts[{expected['name']}] version {expected['version']}"
            )
        else:
            input_ports.append(expected)


def _not_said_by_an_import(
    fluid: Mapping[str, Any], canonicals: Sequence[Mapping[str, Any]]
) -> List[Mapping[str, Any]]:
    """``canonicals`` without those an input port parked by an ODPS import stands for.

    That port says what the document said. A build restored beside it was published without its
    connection, so the port derived from it would say less."""
    names: set = set()
    said: List[Mapping[str, Any]] = []
    for expect in fluid.get("expects") or []:
        if not isinstance(expect, Mapping) or PASSTHROUGH_KEY not in expect:
            continue
        builds = _builds_of(expect, canonicals)
        if get_expect_passthrough(expect).get(BESIDE_LINEAGE) or builds == []:
            continue
        names.add(expect.get("id"))
        said += builds or []
    return [c for c in canonicals if c["name"] not in names and not any(c is one for one in said)]


def stream_of_port(
    port: Mapping[str, Any], canonicals: Sequence[Mapping[str, Any]]
) -> Optional[Dict[str, Any]]:
    """What :data:`OF_A_BUILD` holds for ``port``, a port of an imported document: the kind and the
    stream an export made it of, ``None`` as the stream for a source that names none. ``None`` for
    a port that is of none of ``canonicals``, which are the ports the restored builds give."""
    stated = {
        item.get("property"): item.get("value")
        for item in port.get("customProperties") or []
        if isinstance(item, Mapping) and isinstance(item.get("property"), str)
    }
    kind, name = stated.get("sourceKind"), port.get("name")
    streams = [name, None] if name == stated.get("sourceSystem") else [name]
    for stream in streams:
        found = {"kind": kind, "stream": stream}
        contract_id = port.get("contractId")
        if any(_reads(canonical, found, name, contract_id) for canonical in canonicals):
            return found
    return None


def _reads(
    canonical: Mapping[str, Any], stream: Mapping[str, Any], name: Any, contract_id: Any
) -> bool:
    """Whether the build that gives ``canonical`` reads ``stream``, of which a port ``name`` with
    ``contract_id`` was made. A published build no longer states its database, so only one that
    does state it can be told to read another: by the name of the port of a whole source, else by
    the contract id, unless somebody gave the port one of its own."""
    kind, own = canonical["kind"], None if canonical["whole_source"] else canonical["name"]
    if kind != stream.get("kind") or own != stream.get("stream"):
        return False
    if canonical["database"] is None:
        return True
    if own is None:
        return bool(canonical["name"] == name)
    derived = str(contract_id).startswith(f"{kind}://")
    return not derived or canonical["contract_id"] == contract_id


def _builds_of(
    expect: Mapping[str, Any], canonicals: Sequence[Mapping[str, Any]]
) -> Optional[List[Mapping[str, Any]]]:
    """Those of ``canonicals`` the parked port ``expect`` was made of: none once its build is gone,
    and ``None`` for a port that is of no build."""
    stream = get_expect_passthrough(expect).get(OF_A_BUILD)
    if not isinstance(stream, Mapping):
        return None
    name, contract_id = expect.get("id"), expect.get("contractId")
    return [c for c in canonicals if _reads(c, stream, name, contract_id)]


def port_key(port: Mapping[str, Any]) -> PortKey:
    return (str(port.get("name")), str(port.get("version", 1)), str(port.get("contractId")))


def _add_what_the_document_said(port: Dict[str, Any], imported: Mapping[str, Any]) -> None:
    """Add to ``port``, which the contract's own lineage gave, what the imported one has more.

    What the lineage states wins, so an edit to the contract is never undone. The range a
    consume accepts is the contract's alone: a document's older copy of it is not brought back.
    """
    for key, value in imported.items():
        if key != "customProperties":
            port.setdefault(key, value)
            continue
        own = port.get(key) or []
        stated = {VERSION_CONSTRAINT_PROPERTY, *(item.get("property") for item in own)}
        more = [
            item
            for item in value
            if not (isinstance(item, Mapping) and item.get("property") in stated)
        ]
        if own or more:
            port[key] = [*own, *more]


def input_port_contract_id(canonical: Mapping[str, Any]) -> Optional[str]:
    """The contract an upstream consume points at.

    An explicit ``consumes[].contractId`` wins: that is an upstream which has
    an id of its own — a product not built with FLUID, registered under
    something FLUID did not derive. Otherwise the id is the one forge itself
    gives that upstream port's ODCS contract, ``<productId>.<exposeId>``.
    Exporting the bare ``productId`` named a contract that exists nowhere, so
    lineage between two FLUID products resolved in no catalog that follows the
    reference.
    """
    explicit = canonical.get("contract_id")
    if explicit:
        return str(explicit)
    reference = canonical.get("reference")
    upstream_port = canonical.get("id")
    if reference and upstream_port:
        return contract_id_for_port(str(reference), str(upstream_port))
    if reference:
        return str(reference)
    name = canonical.get("name")
    return str(name) if name else None


def _expose_to_output_port(
    expose: Mapping[str, Any],
    product_id: str,
    ctx: ExportCtx,
    derived_input_contracts: Optional[List[Dict[str, Any]]] = None,
) -> Optional[Dict[str, Any]]:
    from fluid_build.providers.base import ProviderError

    # Bitol ODPS v1.0.0 OutputPort requires ``name``. Accept any of
    # FLUID's three name-bearing fields (LLM-generated contracts vary
    # by template): ``exposeId`` (canonical), ``id`` (FLUID 0.7.1
    # legacy), ``name`` (forge AI default when neither is set).
    expose_id = expose_port_key(expose)
    if not expose_id:
        raise ProviderError(
            "FLUID expose has no usable name — Bitol ODPS v1.0.0 "
            "OutputPort requires a stable port name. Set expose.exposeId, "
            "expose.id, or expose.name."
        )

    pt = get_expose_passthrough(expose)
    # The contract id is resolved by exposeId, as the ODCS contract beside the port is: two
    # versions of one port share the name and never the id.
    name = pt.get("port_name") or expose_id
    port: Dict[str, Any] = {
        "name": name,
        "version": str(expose.get("version", 1)),
        "contractId": contract_id_for_expose(expose, product_id, expose_id),
    }
    text = description_text(expose.get("description"))
    if text:
        port["description"] = text

    port_type = pt.get("port_type")
    platform = mapping_at(expose, "binding").get("platform")
    if not port_type and not (platform and platform == pt.get("untyped_platform")):
        port_type = _port_type_from_expose(expose)
    if port_type:
        port["type"] = port_type

    if "sbom" in pt:
        port["sbom"] = list(pt["sbom"])
    if "input_contracts" in pt:
        # An imported ODPS document's own lineage wins, so import → export stays
        # a fixed point: the upstream stated these, and re-deriving them from our
        # consumes could name different contracts.
        port["inputContracts"] = list(pt["input_contracts"])
    elif derived_input_contracts:
        # Otherwise the product's own consumes ARE its lineage. A
        # FLUID-authored contract used to export output ports naming no
        # upstreams at all.
        port["inputContracts"] = [dict(entry) for entry in derived_input_contracts]

    if expose.get("tags"):
        port["tags"] = list(expose["tags"])
    elif "tags" in pt:
        port["tags"] = list(pt["tags"])
    if "custom_properties" in pt:
        port["customProperties"] = list(pt["custom_properties"])
    if "authoritative_definitions" in pt:
        port["authoritativeDefinitions"] = list(pt["authoritative_definitions"])
    replay_v110_fields(ctx, port, pt, f"outputPorts[{name}].")
    return port


def expose_port_key(expose: Mapping[str, Any]) -> Any:
    """What an expose is called as an output port: the first name-bearing field it has."""
    return next((expose[key] for key in ("exposeId", "id", "name") if expose.get(key)), None)


def _expect_to_input_port(
    expect: Mapping[str, Any], product_id: str, ctx: ExportCtx
) -> Optional[Dict[str, Any]]:
    name = expect.get("id")
    if not name:
        return None

    pt = get_expect_passthrough(expect)

    # Prefer an explicit contractId (set when imported); otherwise mint one
    # consistent with the product. Bitol input ports must reference an
    # existing contract — for a fresh FLUID we synthesise a placeholder.
    contract_id = (
        expect.get("contractId")
        or pt.get("contract_id")
        or contract_id_for_port(product_id, f"input.{name}")
    )

    port: Dict[str, Any] = {
        "name": name,
        "version": str(expect.get("version", pt.get("version", 1))),
        "contractId": contract_id,
    }
    if expect.get("tags"):
        port["tags"] = list(expect["tags"])
    elif "tags" in pt:
        port["tags"] = list(pt["tags"])
    if "custom_properties" in pt:
        port["customProperties"] = list(pt["custom_properties"])
    if "authoritative_definitions" in pt:
        port["authoritativeDefinitions"] = list(pt["authoritative_definitions"])
    replay_v110_fields(ctx, port, pt, f"inputPorts[{name}].")
    return port


def _port_type_from_expose(expose: Mapping[str, Any]) -> Optional[str]:
    binding = expose.get("binding")
    if isinstance(binding, Mapping):
        platform = binding.get("platform") or binding.get("provider")
        if platform:
            return provider_to_port_type(platform)
    provider = expose.get("provider")
    if provider:
        return provider_to_port_type(provider)
    return None


# ----- ODPS → FLUID (Phase 3) ---------------------------------------------


def to_fluid(ctx: ImportCtx) -> None:
    """Skeleton expose/expect generation.

    The full ODCS-resolution step (which actually populates each expose's
    schema/quality/qos) lives in the provider's ``import_contract`` method —
    it needs the :class:`ContractResolver` instance. Here we just stub each
    port with its identifying fields and pass-through metadata, so the
    resolver step can fill in the rest.
    """
    odps = ctx.odps
    fluid = ctx.fluid

    exposes = fluid.setdefault("exposes", [])
    output_ports = port_objects(odps, "outputPorts")
    for port, expose_id in zip(output_ports, expose_ids_for_ports(output_ports), strict=True):
        exposes.append(_output_port_to_expose_stub(port, expose_id))

    expects = fluid.setdefault("expects", [])
    for port in port_objects(odps, "inputPorts"):
        expects.append(_input_port_to_expect_stub(port))


def with_expose_ids_as_port_names(fluid: Mapping[str, Any]) -> Mapping[str, Any]:
    """``fluid`` for a catalog that knows an output port by its name alone.

    There two versions of one port would be one entry, so each goes out under its exposeId.
    ``fluid`` itself when no import kept a port name apart from the exposeId.
    """
    exposes = mapping_at(fluid, "extensions", "odps", "exposes")
    renamed = {
        expose_id: {**entry, "expose": {k: v for k, v in parked.items() if k != "port_name"}}
        for expose_id, entry in exposes.items()
        if "port_name" in (parked := mapping_at(entry, "expose"))
    }
    if not renamed:
        return fluid
    extensions = fluid["extensions"]
    odps = {**extensions["odps"], "exposes": {**exposes, **renamed}}
    return {**fluid, "extensions": {**extensions, "odps": odps}}


def port_objects(odps: Mapping[str, Any], key: str) -> List[Mapping[str, Any]]:
    """The ports an import reads, in order: one stub is made for each of them."""
    return [port for port in odps.get(key) or [] if isinstance(port, Mapping)]


def expose_ids_for_ports(ports: Sequence[Mapping[str, Any]]) -> List[str]:
    """One exposeId per output port, in order.

    A port name can carry several versions in ODPS and an exposeId is unique in FLUID. A name
    one port has is its exposeId. Where ports share a name, each of them is
    ``<name>_v<version>`` (``loans_v1_0_0``), the first one too, so the ids do not depend on
    the order of the document (only versions spelt alike, ``1.0.0`` and ``v1.0.0``, are told
    apart by a number). Two ports with one name and one version cannot be told apart by
    a reader of the document, so they are refused.
    """
    from fluid_build.providers.base import ProviderError

    names = [port.get("name") or "output" for port in ports]
    shared = {name for name, count in Counter(names).items() if count > 1}
    taken = set(names) - shared
    seen: set = set()
    expose_ids: List[str] = []
    for name, port in zip(names, ports, strict=True):
        if name not in shared:
            expose_ids.append(name)
            continue
        version = str(port.get("version", 1))
        if (name, version) in seen:
            raise ProviderError(
                f"Two output ports are both named {name!r} with version {version!r}. A data "
                "product can offer one port name in several versions, but each version once: "
                "give one of the two its own version or its own name."
            )
        seen.add((name, version))
        suffix = re.sub(r"[^A-Za-z0-9]+", "_", version).strip("_")
        base = f"{name}_{suffix}" if suffix[:1] in ("v", "V") else f"{name}_v{suffix}"
        expose_id, number = base, 2
        while expose_id in taken:
            expose_id, number = f"{base}_{number}", number + 1
        taken.add(expose_id)
        expose_ids.append(expose_id)
    return expose_ids


def _output_port_to_expose_stub(port: Mapping[str, Any], expose_id: str) -> Dict[str, Any]:
    stub: Dict[str, Any] = {
        "id": expose_id,
        "exposeId": expose_id,
        "version": str(port.get("version", 1)),
    }
    text = description_text(port.get("description"))
    if text:
        stub["description"] = text
    if port.get("tags"):
        stub["tags"] = list(port["tags"])

    pt = expose_passthrough(stub)
    pt["contract_id"] = port.get("contractId")
    if port.get("name") and port["name"] != expose_id:
        pt["port_name"] = port["name"]
    if port.get("type"):
        pt["port_type"] = port["type"]
    if port.get("sbom"):
        pt["sbom"] = list(port["sbom"])
    if port.get("inputContracts"):
        pt["input_contracts"] = list(port["inputContracts"])
    if port.get("customProperties"):
        pt["custom_properties"] = list(port["customProperties"])
    if port.get("authoritativeDefinitions"):
        pt["authoritative_definitions"] = list(port["authoritativeDefinitions"])
    keep_v110_fields(pt, port, OUTPUT_PORT_V110_FIELDS)
    return stub


def _input_port_to_expect_stub(port: Mapping[str, Any]) -> Dict[str, Any]:
    name = port.get("name") or "input"
    stub: Dict[str, Any] = {
        "id": name,
        "version": str(port.get("version", 1)),
        "contractId": port.get("contractId"),
    }
    if port.get("tags"):
        stub["tags"] = list(port["tags"])
    pt = expect_passthrough(stub)
    if port.get("customProperties"):
        pt["custom_properties"] = list(port["customProperties"])
    if port.get("authoritativeDefinitions"):
        pt["authoritative_definitions"] = list(port["authoritativeDefinitions"])
    keep_v110_fields(pt, port, INPUT_PORT_V110_FIELDS)
    return stub
