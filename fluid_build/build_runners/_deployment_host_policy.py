# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Where an orchestrator may be, when the config sent to it carries a credential.

On the kafka_connect path, and on the DEFAULT ``bring-your-own`` / ``managed``
modes of debezium and airbyte, forge-cli never connects to the source database.
It resolves the contract's ``connection.secretRef``, puts the plaintext into the
connector config (``database.password``, ``connection.password``) and POSTs the
whole config to ``properties.<engine>.deployment.server_url`` -- a URL the
*contract* names. Nothing constrained that host, so a contract could have the
credential delivered anywhere on the internet, needing no allowlist entry and no
operator mistake. A loopback ``connection.host`` even made it look local.

The policy, chosen by the founder on 2026-10-27 after the options were laid out:

* A **public** host must be named in :data:`ALLOWLIST_ENV`.
* A **loopback or private** host needs no entry. An orchestrator on the cluster
  network (``kafka-connect.internal:8083``, a ``docker compose`` service name)
  is the ordinary deployment, and a credential that stays inside the
  organisation is not the leak this closes. Refusing it would have broken every
  working install on upgrade for no gain.
* An IPv6 address that stands for an IPv4 address (NAT64, 6to4, Teredo) is public when that one
  is (``_net.leads_to_public_address``).
* **Link-local and unspecified are refused outright**, allowlist or not. That is
  where cloud instance metadata lives (169.254.169.254), and it is never a
  legitimate orchestrator. So are the metadata endpoints outside link-local,
  such as AWS's IPv6 ``fd00:ec2::254`` and Alibaba's ``100.100.100.200``
  (``_net.CLOUD_METADATA_ADDRESSES``).
* A host that does **not resolve** passes the construction-time check and is
  judged again on every request. Refusing it outright was the first version and
  it was wrong: ``kafka-connect.internal`` does not resolve on a laptop, so a
  dry run against the ordinary cluster deployment failed with a security
  message when the truth was "that host is not here" -- the very confusion
  ``_net._hostname_is_link_local`` was written to avoid for ``docker compose``
  names. Nothing can be sent to a name that does not resolve
  (``safe_http.resolve_and_validate`` raises before the request leaves), so
  allowing it discloses nothing; :func:`request_guard` then classifies the host
  for real once it does resolve, which closes the resolve-later race rather
  than guessing at check time.

This gate's polarity is the inverse of the SSRF gates in the tree -- it allows
internal and questions public -- so ``unresolved`` cannot simply be folded into
"not public" the way :func:`fluid_build._net._hostname_is_private` folds it.
:func:`fluid_build._net.hostname_scope` keeps the three apart for exactly this.

Deliberately NOT modelled on ``FLUID_WEBHOOK_HOST_ALLOWLIST``,
``FLUID_FEDERATION_HOST_ALLOWLIST`` or ``FLUID_COMMAND_CENTER_HOST_ALLOWLIST``,
despite the matching name. Those are SSRF allowlists: unset, they *permit* any
public host and refuse private ones, and the Command Center gate still lets a
credential reach any public ``https`` endpoint unlisted. Mirroring them would
have reproduced the hole. The deny-unless-named shape comes from
``fluid_build/secrets/policy.py``, which answers the same question -- may this credential go
where the contract says? -- for ``connection.secretRef``.

:data:`ALLOWLIST_ENV` is operator-only, registered in
``credentials/protected_env.py``: ``fluid apply`` hydrates the environment from
``.env``, ``.env.<env>`` and ``FLUID_SECRETS_FILE``, which are committed beside
the contract, so without that a contract repository could grant itself the
allowlist meant to constrain it.

**The entry grammar matches the three siblings** (comma-separated host suffixes,
``connect.example.com`` or ``example.com`` to cover its subdomains) because an
operator who has configured one of those should not have to learn a second
spelling. A port is never part of a host, so an entry carrying one never
matches; the refusal says so.
"""

from __future__ import annotations

import os
import re
import socket
from dataclasses import dataclass
from typing import Any, Callable, List, Literal, Mapping, Optional, Tuple
from urllib.parse import urlsplit

from fluid_build._errors import FluidUserError, doc_url
from fluid_build._net import (
    _addresses,
    _hostname_is_link_local,
    _is_metadata_address,
    hostname_scope,
    is_public_address,
    leads_to_public_address,
    parsed_address,
)

#: Operator-only. Comma-separated host suffixes.
ALLOWLIST_ENV = "FLUID_ACQUISITION_DEPLOYMENT_HOST_ALLOWLIST"

_ALLOWED_SCHEMES = ("http", "https")


@dataclass
class DeploymentHostError(FluidUserError):
    """An orchestrator URL may not receive a credential-bearing config.

    Raised where each runner reads ``deployment.server_url`` -- before the
    connector config is built, and building it is what resolves the contract's
    ``secretRef`` -- so a refused deployment never fetches the password from
    its secret store. The REST client constructors check again, as the
    chokepoint for any other caller. The client check ALONE was not enough:
    the runners construct the client after the config, so the first version of
    this promised an ordering it did not have.
    """

    code: str = "DeploymentHostError"


def allowlist(environ: Optional[Mapping[str, str]] = None) -> List[str]:
    """The operator's host suffixes.

    Read from the environment, where ``credentials/protected_env.py`` has
    already dropped any value a project dotenv file tried to set.
    """
    env = os.environ if environ is None else environ
    return [s.strip() for s in (env.get(ALLOWLIST_ENV, "") or "").split(",") if s.strip()]


def _on_allowlist(host: str, suffixes: List[str]) -> bool:
    """Exact match or dotted suffix, as the three sibling allowlists do."""
    lowered = host.strip().lower().rstrip(".")
    for suffix in suffixes:
        candidate = suffix.strip().lower().rstrip(".")
        if not candidate:
            continue
        if lowered == candidate or lowered.endswith("." + candidate):
            return True
    return False


def is_listed(host: Optional[str], environ: Optional[Mapping[str, str]] = None) -> bool:
    """Whether the operator names ``host``, exactly or by a parent domain."""
    return bool(host) and _on_allowlist(str(host), allowlist(environ))


VerdictCode = Literal[
    "missing",
    "scheme",
    "no-host",
    "bad-name",
    "not-pinned",
    "link-local",
    "mixed",
    "public",
    "not-public",
    "unresolved",
]


#: What is wrong with a ``bad-name`` host, after "host 'x'", for every caller that words it.
BAD_NAME = (
    "is not a name that can be looked up: a label is empty or longer than 63 characters, or a "
    "name that is not ASCII has to be written in its xn-- form"
)


@dataclass(frozen=True)
class HostVerdict:
    """Why the policy refuses a URL, without wording.

    Each caller phrases ``code`` for its own case, so the decision has one home
    and only the message differs. ``pinned`` is the address a request was
    pinned to, when that address and not the name decided.
    """

    code: VerdictCode
    host: Optional[str] = None
    scheme: str = ""
    pinned: Optional[str] = None


def host_verdict(
    url: Optional[str],
    *,
    environ: Optional[Mapping[str, str]] = None,
    operator_supplied: bool = False,
) -> Optional[HostVerdict]:
    """The policy's decision for ``url``: ``None`` when it may be used.

    :func:`host_refusal` words it for an acquisition orchestrator; the managed
    Flink lane words it for an Iceberg catalog (``streaming/policy.py``).
    """
    if not url or not str(url).strip():
        return HostVerdict("missing")
    try:
        parts = urlsplit(str(url).strip())
        host = parts.hostname
    except ValueError:  # an unbalanced "[" in the netloc: no host can be read from it
        return HostVerdict("no-host")
    scheme = (parts.scheme or "").lower()
    if scheme not in _ALLOWED_SCHEMES:
        return HostVerdict("scheme", scheme=scheme)
    if not host:
        return HostVerdict("no-host", scheme=scheme)
    # First, and not overridable: this is where instance metadata lives, and no
    # orchestrator is ever legitimately there.
    try:
        metadata = _hostname_is_link_local(host)
    except UnicodeError:  # see BAD_NAME: no lookup can be made for it
        return HostVerdict("bad-name", host, scheme)
    if metadata:
        return HostVerdict("link-local", host, scheme)
    if operator_supplied or _on_allowlist(host, allowlist(environ)):
        return None
    scope = hostname_scope(host, is_public=leads_to_public_address)
    if scope == "non_public":
        return None
    if scope == "mixed":
        return HostVerdict("mixed", host, scheme)
    if scope == "unresolved":
        # Not this gate's refusal to make. A name that does not resolve cannot
        # receive anything, and refusing it here turns "that host is not
        # running" into a security error. Note what this does NOT buy: both
        # clients pass the URL to safe_httpx_client, whose resolve_and_validate
        # raises UnsafeURLError("cannot resolve hostname") at construction, so
        # an unresolvable host is still refused -- by the transport layer, with
        # an accurate message. This branch matters for a caller that reaches the
        # policy without that layer, and for the resolve-later race that
        # request_guard closes.
        return None
    return HostVerdict("public", host, scheme)


def pinned_verdict(
    url: Optional[str],
    pinned: Optional[str],
    *,
    environ: Optional[Mapping[str, str]] = None,
    operator_supplied: bool = False,
) -> Optional[HostVerdict]:
    """The decision for the address a request is actually pinned to.

    A request hook added to ``safe_httpx_client`` runs after its pinning hook,
    which has replaced the hostname with the IP the connection will use.
    Judging that IP closes two gaps that resolving the name again leaves open:
    DNS rebinding between the two lookups, and a parser differential, where
    ``socket.getaddrinfo`` encodes ``faß.de`` as IDNA2003 ``fass.de`` while
    httpx resolves IDNA2008 ``xn--fa-hia.de``. The name ``url`` carries still
    decides the allowlist; the pinned address decides the scope. A refusal
    names both, because the name is what an allowlist entry would list.

    ``pinned`` is read as an address and never looked up. A value that is not
    one means the pinning hook did not run, so where the connection goes is
    not known, and it is refused unless the operator chose or listed the host.
    Both guards check the name in ``url`` first (:func:`host_verdict`), which
    refuses a listed or chosen name that resolves to a metadata address.
    """
    if not pinned:
        return HostVerdict("no-host")
    try:
        host = urlsplit(str(url or "").strip()).hostname
    except ValueError:
        host = None
    address = parsed_address(pinned)
    if address is not None and _is_metadata_address(address):
        return HostVerdict("link-local", host or pinned, pinned=pinned)
    if operator_supplied or (host and _on_allowlist(host, allowlist(environ))):
        return None
    if address is None:
        return HostVerdict("not-pinned", host or pinned, pinned=pinned)
    if not leads_to_public_address(pinned):
        return None
    return HostVerdict("public", host or pinned, pinned=pinned)


#: An address that every client reads alike: no user part, no backslash, and a host of letters,
#: digits, '.', '-' and '_', or an IPv6 address in brackets.
_PLAIN_URL = re.compile(
    r"https?://(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9._-]+)(?::[0-9]{1,5})?(?:[/?#][^\s\\]*)?",
    re.IGNORECASE,
)

#: The last label of a host that is read as a number, so the host as an IPv4 address (WHATWG URL).
_NUMBER = re.compile(r"[0-9]+|0x[0-9a-f]*", re.IGNORECASE)


def caller_named_host(url: str) -> Optional[str]:
    """The host of ``url``, or ``None`` when two clients could read it as two hosts. So can they
    ``0177.0.0.1``, which is 127.0.0.1 to one system and 177.0.0.1 to another: an IPv4 address
    has to be in its plain form."""
    match = _PLAIN_URL.fullmatch(url)
    if match is None:
        return None
    host = match.group(1)
    if host.startswith("["):
        host = host.strip("[]")
        return host if ":" in host else None
    if _NUMBER.fullmatch(host.rstrip(".").rpartition(".")[2]) and parsed_address(host) is None:
        return None
    return host


def caller_named_verdict(
    host: str, *, environ: Optional[Mapping[str, str]] = None, pinned: Optional[str] = None
) -> Tuple[Optional[HostVerdict], Tuple[str, ...]]:
    """Whether a login that somebody else brought, with ``host``, may go there; and to which
    addresses.

    The other way round than :func:`host_verdict`. There a contract names the host and the
    operator's credential goes with it, so a public host is the question. Here the credential is
    the caller's own, and the question is whether this machine knocks on a door inside the network
    for them: an address that is not public needs the operator's entry, in the same list. A
    metadata address is refused with one too, and so is a name with no answer.

    ``host`` is looked up once, and the addresses of that answer are returned, for a connection to
    exactly them. ``pinned`` is the one address a client has chosen already, and nothing is looked
    up. Refused are all of them if one is: a decoy beside a public address changes nothing.
    """
    if pinned is not None:
        found: Tuple[str, ...] = (pinned,)
    else:
        try:
            found = tuple(dict.fromkeys(str(entry[4][0]) for entry in _addresses(host)))
        except (socket.gaierror, UnicodeError):
            found = ()
    read = [parsed_address(address) for address in found]
    if not read or None in read:
        return HostVerdict("unresolved", host), ()
    if any(address is not None and _is_metadata_address(address) for address in read):
        return HostVerdict("link-local", host), ()
    if is_listed(host, environ) or all(is_public_address(address) for address in found):
        return None, found
    return HostVerdict("not-public", host), ()


def host_refusal(
    url: Optional[str],
    *,
    engine: str,
    environ: Optional[Mapping[str, str]] = None,
    operator_supplied: bool = False,
) -> Optional[str]:
    """Why ``url`` may not receive a credential-bearing config, or ``None``.

    Split out from :func:`refuse_unless_host_allowed` so a caller that wants to
    report rather than raise -- ``fluid doctor``, a dry run -- asks the same
    question and cannot drift from the answer.

    ``operator_supplied`` says the URL came from a command-line flag or the
    environment rather than from a contract. That is the whole threat model
    here: the policy exists because a CONTRACT could choose where a credential
    goes. An operator who types ``--server-url`` has chosen it themselves, and
    refusing that would block a legitimate action while telling them to set an
    allowlist variable to permit what they just asked for -- which is what
    ``fluid import airbyte --server-url https://...`` did when this check was
    first written. The scheme and metadata-address rules still apply, because
    neither is ever what an operator meant."""
    verdict = host_verdict(url, environ=environ, operator_supplied=operator_supplied)
    if verdict is None:
        return None
    if verdict.code == "missing":
        return "no deployment.server_url is configured"
    if verdict.code == "scheme":
        return (
            f"its scheme is {verdict.scheme or 'missing'}; the {engine} orchestrator must be an "
            "http:// or https:// URL"
        )
    if verdict.code == "no-host":
        return "it has no host"
    host = verdict.host
    if verdict.code == "bad-name":
        return f"host {host!r} {BAD_NAME}"
    if verdict.code == "link-local":
        return (
            f"host {host!r} is link-local, unspecified or a known cloud metadata endpoint; "
            "no orchestrator is ever there, and this is refused even with an allowlist "
            "entry"
        )
    if verdict.code == "mixed":
        return (
            f"host {host!r} resolves to both public and non-public addresses, and the "
            "connection is pinned to a public one. One private record beside a public "
            "one is how an unnamed host is made to look internal, so a mixed answer "
            "needs an allowlist entry like any other public host"
        )
    return (
        f"host {host!r} is public, and the config posted to it carries the source "
        "credential in clear text"
    )


def refuse_unless_host_allowed(
    url: Optional[str],
    *,
    engine: str,
    environ: Optional[Mapping[str, str]] = None,
    operator_supplied: bool = False,
) -> str:
    """``url``, or raise :class:`DeploymentHostError` saying why not.

    The message depends on who chose the URL. Blaming a contract when the
    operator typed ``--server-url`` sends them looking for a contract field
    they never set, and offering the allowlist as the remedy is wrong when the
    refusal is a metadata address no entry can permit.
    """
    refusal = host_refusal(url, engine=engine, environ=environ, operator_supplied=operator_supplied)
    if refusal is None:
        return str(url).strip()
    raise _host_error(refusal, engine=engine, operator_supplied=operator_supplied)


def _host_error(refusal: str, *, engine: str, operator_supplied: bool) -> DeploymentHostError:
    """The :class:`DeploymentHostError` for ``refusal``, worded for whoever chose the URL."""
    if operator_supplied:
        return DeploymentHostError(
            what=f"the {engine} endpoint given on the command line cannot be used",
            why=f"Refused because {refusal}.",
            fix=(
                f"Point it at the {engine} API itself. A link-local or cloud metadata "
                "address is never a service endpoint, and is refused however it is "
                "configured."
            ),
            doc=doc_url(),
        )
    return DeploymentHostError(
        what=f"the {engine} orchestrator may not receive this product's credential",
        why=(
            f"forge-cli hands the whole connector config -- the resolved source password "
            f"included -- to properties.{engine}.deployment.server_url, which the contract "
            f"names. Refused because {refusal}."
        ),
        fix=(
            f"If that orchestrator is yours, name its host in the OPERATOR environment (a "
            f"shell or CI variable, not a project .env, which is ignored for this "
            f'setting): {ALLOWLIST_ENV}="connect.example.com", or the parent domain to '
            "cover its subdomains. A host written with a port never matches, so leave "
            "the port off. An orchestrator on this machine or on a private network needs "
            "no entry."
        ),
        doc=doc_url(),
    )


def _pinned_refusal(verdict: HostVerdict) -> str:
    """:func:`host_refusal`'s words for a :func:`pinned_verdict`, naming both.

    The host is what an allowlist entry would list. The address is where the
    connection was going, and the only part that tells a rebinding answer from
    a host that really is public.
    """
    if verdict.code == "no-host":
        return "the request has no address to check"
    if verdict.code == "not-pinned":
        return (
            f"the connection to host {verdict.host!r} was not pinned to an IP address, so where "
            "it goes cannot be checked"
        )
    named = f"host {verdict.host!r}"
    if verdict.pinned and verdict.pinned != verdict.host:
        named += f", connecting to {verdict.pinned!r},"
    if verdict.code == "link-local":
        return (
            f"{named} is link-local, unspecified or a known cloud metadata endpoint; "
            "no orchestrator is ever there, and this is refused even with an allowlist entry"
        )
    return (
        f"{named} is public, and the config posted to it carries the source credential "
        "in clear text"
    )


def request_guard(
    url: Optional[str], *, engine: str, operator_supplied: bool = False
) -> Callable[[Any], None]:
    """An httpx request hook that judges the address the request is pinned to.

    The authoritative check. :func:`host_refusal` runs once at construction to
    fail fast, but its verdict on a host that did not resolve yet is "allow",
    so the policy has to be asked again when the request actually goes out --
    by then the name resolves or the request fails on its own.

    ``safe_httpx_client`` inserts its DNS-pinning hook ahead of this one, and
    that hook rewrites ``request.url`` to the IP the connection will use. This
    judges that IP rather than resolving the name again: a second lookup can
    disagree with the first (DNS rebinding) or encode a non-ASCII name
    differently (Python's IDNA2003 against httpx's IDNA2008). The name in
    ``url``, closed over at construction, is still checked as it was there and
    still decides the allowlist, because the hostname is what an entry names.
    """

    def _guard(request: Any) -> None:
        refuse_unless_host_allowed(url, engine=engine, operator_supplied=operator_supplied)
        verdict = pinned_verdict(
            url,
            getattr(getattr(request, "url", None), "host", None),
            operator_supplied=operator_supplied,
        )
        if verdict is not None:
            raise _host_error(
                _pinned_refusal(verdict), engine=engine, operator_supplied=operator_supplied
            )

    return _guard
