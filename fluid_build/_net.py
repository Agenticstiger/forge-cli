# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Tier-0 networking primitives.

Stdlib-only leaf module — must not import from any other
``fluid_build.*`` package. Lives at the bottom of the import graph so
both ``observability`` and ``build_runners`` (and ``cli``, and
``forge``) can depend on it without inducing a cycle. This invariant
is enforced by the ``fluid_build._net is tier-0`` contract in
``[tool.importlinter]`` (``pyproject.toml``).

Only contains the canonical SSRF post-DNS-resolution gate today; future
cross-cutting net helpers may be added here as long as they remain
stdlib-only.
"""

from __future__ import annotations

import contextlib
import contextvars
import ipaddress
import socket
from typing import Any, Callable, Iterator, List, Optional, Tuple

# CIDR ranges ``ipaddress.is_private`` does NOT flag but which are nonetheless
# non-routable / not safe to fetch from. Borrowed from requests-hardened
# (Saleor, BSD-3). Lives here, at tier-0, because BOTH the broad SSRF gate below
# and ``util.safe_http.is_public_address`` judge addresses and must agree: they
# did not before, and the acquisition deployment-host policy -- which allows
# internal hosts and questions public ones -- classified a Tailscale/CGNAT
# orchestrator as public and refused it with the wrong reason.
EXTRA_BLOCKED_NETWORKS = tuple(
    ipaddress.ip_network(cidr)
    for cidr in (
        "100.64.0.0/10",  # RFC 6598 — Carrier-Grade NAT (Tailscale, many ISPs)
        "192.0.0.0/24",  # RFC 6890 — IETF Protocol Assignments (CPython #113171 gap)
        "192.0.2.0/24",  # RFC 5737 — TEST-NET-1
        "192.88.99.0/24",  # RFC 7526 — 6to4 relay anycast (deprecated)
        "198.18.0.0/15",  # RFC 2544 — benchmarking
        "198.51.100.0/24",  # RFC 5737 — TEST-NET-2
        "203.0.113.0/24",  # RFC 5737 — TEST-NET-3
        "240.0.0.0/4",  # RFC 1112 — class E reserved
        "2001:20::/28",  # RFC 7343 — ORCHIDv2
        "2002::/16",  # RFC 3056 — 6to4
        "5f00::/16",  # RFC 9602 — IPv6 Segment Routing
        "64:ff9b::/96",  # RFC 6052 — Well-Known NAT64
        "64:ff9b:1::/48",  # RFC 8215 — Local-Use NAT64
    )
)

# Cloud metadata and credential endpoints that are NOT link-local, so the narrow
# gate below passed them as internal. They sit in ranges that are ordinary
# internal networks -- ULA for an IPv6 cluster, CGNAT for a Tailscale tailnet --
# so the ranges stay allowed and only these addresses are named, checked before
# any allowlist as rmcp-server-kit's ssrf.rs does.
CLOUD_METADATA_ADDRESSES = frozenset(
    ipaddress.ip_address(addr)
    for addr in (
        "fd00:ec2::254",  # AWS EC2 instance metadata over IPv6 (Nitro, opt-in)
        "fd00:ec2::23",  # AWS EKS Pod Identity agent, IPv6
        "fd20:ce::254",  # GCP metadata server, IPv6-only VMs
        "fd00:c1::a9fe:a9fe",  # Oracle Cloud instance metadata, IPv6 (cloud-init)
        "100.100.100.200",  # Alibaba Cloud metadata, inside CGNAT
    )
)

# RFC 6052: a well-known NAT64 address carries its IPv4 address in the low 32 bits.
_NAT64_WELL_KNOWN = ipaddress.ip_network("64:ff9b::/96")

# RFC 8215: a network picks its own translation prefix inside this one, of any length
# RFC 6052 allows, so where the IPv4 address sits is not known from the address alone.
_NAT64_LOCAL_USE = ipaddress.ip_network("64:ff9b:1::/48")


def _local_use_nat64_addresses(ip: ipaddress.IPv6Address) -> Tuple[ipaddress.IPv4Address, ...]:
    """The IPv4 address ``ip`` may carry, for each prefix length of 48 bits or more.

    RFC 6052, section 2.2: bits 64 to 71 are skipped, except after a /96 prefix. An address
    can hold a metadata address at one length and an ordinary one at another; the caller
    refuses it, since nothing in it says which length its network uses.
    """
    raw = ip.packed
    return tuple(
        ipaddress.IPv4Address(four)
        for four in (raw[6:8] + raw[9:11], raw[7:8] + raw[9:12], raw[9:13], raw[12:16])
    )


def is_public_address(addr: str) -> bool:
    """True iff ``addr`` is a routable public IP (v4 or v6).

    Handles three traps ``ipaddress`` alone does not:
      * IPv4-mapped IPv6 (``::ffff:a.b.c.d``) — on Python <3.12 the v6 form does
        NOT recurse ``is_private`` / ``is_loopback`` into the embedded v4
        (gh-87105 / bpo-44904, fixed only in 3.12).
      * Zone-id-bearing v6 (``fe80::1%eth0``) — strip the scope.
      * Extended CIDR deny-list (:data:`EXTRA_BLOCKED_NETWORKS`).

    An address that does not parse is not public. ``util.safe_http`` re-exports
    this; it used to own it, and the two judgements must not drift.
    """
    if "%" in addr:
        addr = addr.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return False
    for network in EXTRA_BLOCKED_NETWORKS:
        if ip.version == network.version and ip in network:
            return False
    return True


#: IPv6 ranges in which an address stands for an IPv4 address, and where its four bytes are. The
#: local-use NAT64 range is not here: see :func:`_local_use_nat64_addresses`.
_CARRYING_NETWORKS = tuple(
    (ipaddress.ip_network(cidr), first)
    for cidr, first in (
        ("64:ff9b::/96", 12),  # RFC 6052: Well-Known NAT64
        ("2002::/16", 2),  # RFC 3056: 6to4
        ("::ffff:0:0:0/96", 12),  # RFC 2765: IPv4-translated
        ("::/96", 12),  # RFC 4291: IPv4-compatible (deprecated); ``::1`` reads as 0.0.0.1
    )
)


def _carried_addresses(ip: ipaddress.IPv6Address) -> Tuple[ipaddress.IPv4Address, ...]:
    """The IPv4 addresses that a packet to ``ip`` may end at, through a gateway or a tunnel."""
    if ip.teredo is not None:  # RFC 4380: the server, and the client behind it
        return ip.teredo
    if ip in _NAT64_LOCAL_USE:
        return _local_use_nat64_addresses(ip)
    return tuple(
        ipaddress.IPv4Address(ip.packed[first : first + 4])
        for network, first in _CARRYING_NETWORKS
        if ip in network
    )


def leads_to_public_address(addr: str) -> bool:
    """Whether a connection to ``addr`` can end at a public address: ``addr`` itself, or an IPv4
    address it carries.

    For a gate that lets hosts through which are NOT public. A gate that refuses those asks
    :func:`is_public_address`, for which every address of such a range is not public. Each gate
    gets the answer that is safe for it.
    """
    if is_public_address(addr):
        return True
    ip = parsed_address(addr)
    return isinstance(ip, ipaddress.IPv6Address) and any(
        is_public_address(str(four)) for four in _carried_addresses(ip)
    )


#: Every host resolves into exactly one of these.
#:
#: ``"public"``     — resolved, and EVERY address is publicly routable.
#: ``"non_public"`` — resolved, and EVERY address is loopback, private,
#:                    link-local, unspecified, reserved or on the extended
#:                    deny-list above.
#: ``"mixed"``      — resolved to BOTH. Not a curiosity: an attacker who names
#:                    the host answers with one private record beside their
#:                    public one, and a gate that stops at the first non-public
#:                    address calls the host internal while the connection is
#:                    pinned to the public one.
#: ``"unresolved"`` — DNS failed, or an address came back unparseable.
HOST_SCOPES = ("public", "non_public", "mixed", "unresolved")


def parsed_address(value: object) -> Optional[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """``value`` as the IP address it spells, without its zone (IPv6 only), or ``None``.
    No lookup."""
    text = str(value)
    try:
        return ipaddress.ip_address(text.split("%", 1)[0] if ":" in text else text)
    except ValueError:
        return None


#: The names a :func:`without_lookups` block was asked about; ``None`` outside of one.
_NOT_LOOKED_UP: contextvars.ContextVar[Optional[List[str]]] = contextvars.ContextVar(
    "names_not_looked_up", default=None
)


@contextlib.contextmanager
def without_lookups() -> Iterator[List[str]]:
    """No name is looked up in this block; the list it gives holds those that would have been.

    For a check on behalf of someone who may write a host name and may not make this machine
    ask for it. An address is judged as always, and a name as one that does not resolve.

    Nothing in such a block may connect: a gate lets a name pass here that it refuses outside,
    one that leads to a metadata address, because it does not know where the name leads."""
    names: List[str] = []
    token = _NOT_LOOKED_UP.set(names)
    try:
        yield names
    finally:
        _NOT_LOOKED_UP.reset(token)


def _addresses(hostname: str) -> List[Any]:
    """``getaddrinfo`` of ``hostname``; in a :func:`without_lookups` block, of an address only."""
    names = _NOT_LOOKED_UP.get()
    if names is None:
        return socket.getaddrinfo(hostname, None)
    try:
        return socket.getaddrinfo(hostname, None, flags=socket.AI_NUMERICHOST)
    except socket.gaierror:
        names.append(hostname)
        raise


def hostname_scope(hostname: str, *, is_public: Callable[[str], bool] = is_public_address) -> str:
    """Which of :data:`HOST_SCOPES` ``hostname`` falls into, each address judged by ``is_public``.

    EVERY address in the answer is examined, and a mixed answer is reported as
    such. :func:`_hostname_is_private` cannot express that: it answers one
    question ("may I refuse this?") for which ``mixed`` and ``non_public`` are
    the same, while a gate with the opposite polarity -- one that ALLOWS
    internal hosts and asks the operator to name public ones -- must treat a
    mixed answer as public. Collapsing the two is a complete bypass of such a
    gate: one decoy AAAA record and the credential goes to the public A record
    ``safe_http`` then pins. Found by review of the deployment-host policy and
    reproduced before this existed.

    Kept here, beside :func:`is_public_address` and the range list it consults,
    rather than re-derived by a caller: this module's whole point is that the
    blocked set is written once.
    """
    try:
        addresses = _addresses(hostname)
    except (socket.gaierror, UnicodeError):  # UnicodeError: no lookup can be made for it
        return "unresolved"
    saw_public = False
    saw_non_public = False
    for entry in addresses:
        ip_str = entry[4][0]
        try:
            ipaddress.ip_address(ip_str.split("%", 1)[0])
        except ValueError:
            return "unresolved"
        if is_public(ip_str):
            saw_public = True
        else:
            saw_non_public = True
    if saw_public and saw_non_public:
        return "mixed"
    if saw_non_public:
        return "non_public"
    # No addresses at all lands here, as it did before: the old loop fell
    # through to "not private".
    return "public"


def _hostname_is_private(hostname: str) -> bool:
    """Return True when ``hostname`` resolves to a non-public IP.

    Considers loopback, private, link-local, and unspecified IPv4/IPv6
    ranges (this catches AWS/GCP metadata at 169.254.169.254 and
    on-host services). DNS resolution errors fall back to refusing the
    request (better to fail-closed than fan-out to unknowns).

    .. note::

        This is the canonical SSRF post-DNS-resolution gate for the
        whole codebase. It is deliberately re-used by the federation
        digest fetchers (:mod:`fluid_build.forge.federation`), the
        OpenLineage HTTP emitter (:mod:`fluid_build.build_runners._lineage`),
        the DLQ webhook alerter (:mod:`fluid_build.build_runners._alerter`),
        and the Command Center client/reporter
        (:mod:`fluid_build.cli._command_center`,
        :mod:`fluid_build.observability.reporter`) rather than each
        call site re-deriving its own private-range list. When
        extending the blocked set, extend it *here* so every consumer
        benefits.

        This module lives at tier-0 of the import graph (no
        ``fluid_build.*`` upstreams) so that ``observability`` can
        depend on it without re-introducing the
        ``observability → build_runners → cli → observability``
        cycle that previously broke ``cli/__init__.py`` import-time.

    Expressed in terms of :func:`hostname_scope` so the blocked range list is
    written once. ``unresolved``, ``non_public`` and ``mixed`` all answer True,
    which is what the old "any non-public address" loop did.

    One deliberate change: the extended deny-list is now consulted here too, so
    a CGNAT / 6to4 / NAT64 / TEST-NET host answers True where it used to answer
    False. That only ever refuses more, never allows more, and it matches what
    ``safe_http.resolve_and_validate`` already did for the same addresses --
    the two disagreed before.
    """
    return hostname_scope(hostname) != "public"


def _is_metadata_address(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Link-local, unspecified or a named metadata endpoint, seen through IPv6 wrappers.

    An IPv4-mapped address (``::ffff:169.254.169.254``) reaches the IPv4
    address from a dual-stack socket, and a NAT64 one (``64:ff9b::a9fe:a9fe``,
    or the local-use ``64:ff9b:1::/48``) reaches it through the gateway, so
    each is judged by the address it carries, and so is one of the other ranges
    (:func:`_carried_addresses`). ``is_link_local`` unwraps the mapped form only on interpreters with
    the CPython backport, so it is not relied on.
    """
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip in _NAT64_WELL_KNOWN:
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        elif ip in _NAT64_LOCAL_USE:
            # Not ``is_unspecified``: a reading at the wrong length is often all zeros.
            return any(
                four.is_link_local or four in CLOUD_METADATA_ADDRESSES
                for four in _local_use_nat64_addresses(ip)
            )
        elif any(
            four.is_link_local or four in CLOUD_METADATA_ADDRESSES
            for four in _carried_addresses(ip)
        ):
            return True
    return ip.is_link_local or ip.is_unspecified or ip in CLOUD_METADATA_ADDRESSES


def _hostname_is_link_local(hostname: str) -> bool:
    """Return True when ``hostname`` resolves to a link-local or metadata address.

    The narrow companion to :func:`_hostname_is_private`, for the callers
    that *deliberately* accept an operator-configured internal endpoint —
    an on-prem Marquez, a DataHub GMS on the cluster network, a
    ``docker compose`` service name — but must still refuse the
    credential-bearing-POST-to-``169.254.169.254`` shape. Link-local
    (169.254.0.0/16, fe80::/10) is where AWS/GCP/Azure instance metadata
    lives and is never a legitimate service endpoint, so it stays blocked
    even when private ranges are allowed. So do the metadata endpoints that
    are not link-local (:data:`CLOUD_METADATA_ADDRESSES`) and either kind
    wrapped in an IPv4-mapped or NAT64 address. Unspecified (0.0.0.0, ::) is
    refused for the same reason it is in the broad gate: on many stacks it
    routes to loopback.

    Unlike the broad gate this returns ``False`` on DNS failure. An
    unresolvable host cannot be reached at all, so the connection attempt
    fails on its own and the caller surfaces an accurate transport error
    instead of a misleading "address is private" refusal — which is what
    made a ``docker compose`` hostname like ``marquez`` look like a
    security block rather than "that container is not running".
    """
    try:
        addresses = _addresses(hostname)
    except socket.gaierror:
        return False
    for entry in addresses:
        ip_str = entry[4][0]
        try:
            # Without the zone, so fd00:ec2::254%eth0 is still the metadata address.
            ip = ipaddress.ip_address(str(ip_str).split("%", 1)[0])
        except ValueError:
            return True
        if _is_metadata_address(ip):
            return True
    return False


def is_loopback_host(host: object) -> bool:
    """Return True for any address that resolves to the local loopback.

    The one definition: the acquisition loopback override and the secret
    destination policy both call it, and must agree on what never leaves
    this machine. No DNS lookup: a name that resolves to loopback now can
    resolve elsewhere mid-run.

    Accepts:
    - The canonical hostname ``localhost`` (case-insensitive). We don't
      probe the OS resolver because that would couple the helper to whatever
      ``/etc/hosts`` the operator's machine happens to have configured —
      ``localhost`` is the one universally-understood loopback name.
    - Any address in the IPv4 loopback range ``127.0.0.0/8`` (so
      ``127.0.0.2``, ``127.1.2.3`` etc. are caught, not just ``127.0.0.1``).
    - The IPv6 loopback ``::1``.

    Anything else (real hostnames, public IPs, link-local addresses) is
    treated as non-loopback and left untouched by callers. So is an address
    with an IPv6 zone id (``::1%lo0``): :mod:`ipaddress` takes every character
    after the ``%`` as the zone, commas included, so ``::1%x,db.example.com``
    would read as loopback while libpq, which splits a host list on commas,
    connects to ``db.example.com``. Loopback needs no zone.
    """
    if not isinstance(host, str) or not host.strip():
        return False
    h = host.strip().lower()
    if h == "localhost":
        return True
    if "%" in h:
        return False
    # Strip ``[`` / ``]`` for bracketed IPv6 forms like ``[::1]``.
    candidate = h.lstrip("[").rstrip("]")
    try:
        return ipaddress.ip_address(candidate).is_loopback
    except ValueError:
        return False
