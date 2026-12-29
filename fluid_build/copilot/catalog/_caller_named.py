# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Where a catalog login that a caller brought may lead.

A server started with ``--allow-inline-credentials`` takes the login and the catalog's address
from its caller. The address is judged by
:func:`~fluid_build.build_runners._deployment_host_policy.caller_named_verdict`: one that is not
public needs the operator's entry, a cloud metadata address is refused with one too.

One look before the call is not enough. The name may answer differently the next time, and a
server may send its client on to another one. The Databricks and DataHub SDKs open ``requests``
sessions of their own, some inside a constructor, and follow redirects, and neither takes a
session from outside. Every one of their connections passes ``urllib3``, so the judgement stands
there while such a call runs: a request looks its host up once, each address is judged, and the
connection goes to one of those addresses. The name stays what TLS and the Host header see.
``requests-hardened`` (Saleor, BSD-3) pins a session of its own the same way.

Judged is a connection made in the context of the call, and one to the server that a running call
names, whichever thread makes it. Any other connection of this process is somebody else's and
passes as it is.

One request to a metadata address passes: the one that google-auth makes itself, when the
operator allowed this host's identity with ``--allow-metadata-service``. It carries a header that
no redirect can add. google-auth on AWS asks without one, so such a login needs a saved source.

Through a proxy (``HTTPS_PROXY``) the proxy looks the name up itself. The name is judged before
each request all the same, but the address the proxy finds is not seen here.
"""

from __future__ import annotations

import contextlib
import contextvars
import re
import socket
from dataclasses import dataclass
from threading import Lock
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit

#: Which field of each login names a server; ``None`` where the caller names none: the endpoint
#: follows from a region, a project or, for Snowflake, an account (:data:`_ACCOUNT`).
SERVER_FIELD: Dict[str, Optional[str]] = {
    "DataHubCredentials": "server",
    "DataMeshManagerCredentials": "server",
    "UnityCredentials": "host",
    "SnowflakeCredentials": None,
    "GlueCredentials": None,
    "BigQueryCredentials": None,
    "DataplexCredentials": None,
}

#: A Snowflake account with its region. The connector puts it before ``.snowflakecomputing.com``,
#: so anything but a name could end the host early.
_ACCOUNT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*(?:\.[A-Za-z0-9][A-Za-z0-9_-]*)*")


#: The DataHub SDK reads the operator's own server for it. Without ``--allow-metadata-service``
#: such a login is refused before it comes here.
_FROM_ENV = "__from_env__"


class CallerNamedHostError(RuntimeError):
    """The login a caller brought may not go there. The text is for that caller.

    Not an ``OSError``: ``urllib3`` and the SDKs try those again."""


@dataclass(frozen=True)
class _Judged:
    host: str
    addresses: Tuple[str, ...]
    passes: bool  # to the operator's own proxy, or for this host's own identity


class CatalogCall:
    """One ``source_catalog`` call, and the server its caller named."""

    def __init__(self) -> None:
        self.catalog = "catalog"
        self.host: Optional[str] = None
        self.metadata_service = False

    def names_server_of(
        self, credentials: Any, catalog: str, *, metadata_service: bool = False
    ) -> None:
        """Judge the server that ``credentials``, brought by a caller, name, and hold the call
        to it. Raises :class:`CallerNamedHostError`. ``metadata_service``: the operator lets the
        login use this host's identity."""
        from fluid_build.build_runners._deployment_host_policy import caller_named_host

        self.catalog = catalog
        self.metadata_service = metadata_service
        kind = type(credentials).__name__
        if kind not in SERVER_FIELD:
            raise self._refuse("this server does not know whether it names a server")
        if kind == "SnowflakeCredentials" and not _ACCOUNT.fullmatch(credentials.account):
            raise self._refuse(
                "account must be a plain account identifier, such as myorg-myaccount"
            )
        field = SERVER_FIELD[kind]
        if field is None:
            return
        url = str(getattr(credentials, field)).strip()
        if kind == "DataHubCredentials" and url == _FROM_ENV:
            return
        if kind == "UnityCredentials" and "://" not in url:
            url = f"https://{url}"  # as the Databricks SDK reads it
        host = caller_named_host(url)
        if host is None:
            raise self._refuse(
                f"{field} must be an http:// or https:// address of a plain host name or IP "
                "address, with no user name in it"
            )
        try:
            self.judge(host)
        except socket.gaierror:
            raise self._refuse(
                f"it leads to {host!r}, which this server cannot look up. An entry of the "
                "operator does not change this, a source they saved (credentials.credential_id) may"
            ) from None
        _guard_urllib3()
        self.host = _plain(host)
        if _CALL.get() is self:  # nothing would take another one out again
            with _LOCK:
                _RUNNING.append(self)

    def asks_own_identity(self, host: str, headers: Any) -> bool:
        """Whether this is google-auth's request to the metadata service, and the operator lets
        the login use this host's identity. Such a header opens no other address."""
        from fluid_build.build_runners._deployment_host_policy import caller_named_verdict

        if not self.metadata_service or not isinstance(headers, Mapping):
            return False
        sent = {str(name).lower(): value for name, value in headers.items()}
        if sent.get("metadata-flavor") != "Google":
            return False
        verdict, _addresses = caller_named_verdict(host)
        return verdict is not None and verdict.code == "link-local"

    def judge(self, host: str, *, pinned: Optional[str] = None) -> Tuple[str, ...]:
        """The addresses of ``host`` when the login may go there, looked up once. ``pinned`` is
        the one address a client has chosen already. A name with no answer raises the error of a
        look-up: nothing can be sent there, and nobody has to list it."""
        from fluid_build.build_runners._deployment_host_policy import (
            ALLOWLIST_ENV,
            caller_named_verdict,
        )

        verdict, addresses = caller_named_verdict(host, pinned=pinned)
        if verdict is None:
            return addresses
        if verdict.code == "link-local":
            raise self._refuse(
                f"it leads to {host!r}, a link-local, unspecified or cloud metadata address. No "
                "catalog is there, and an entry of the operator does not change this"
            )
        if verdict.code == "unresolved":
            raise socket.gaierror(socket.EAI_NONAME, "the name has no address")
        raise self._refuse(
            f"it leads to {host!r}, which is not a public address and which the operator of this "
            f"server has not listed. If it is theirs, they name it in {ALLOWLIST_ENV} in the "
            "environment of the server (a project .env is not read for it) and start it again"
        )

    def judge_request(self, request: Any) -> None:
        """An ``httpx`` request hook, after the one of ``safe_httpx_client`` that puts the
        address in: judge that address."""
        from fluid_build.util.safe_http import NAMED_URL

        self.judge(request.extensions[NAMED_URL].host, pinned=request.url.host)

    def _refuse(self, reason: str) -> CallerNamedHostError:
        return CallerNamedHostError(
            # Not "credentials: ...": the masking of secrets takes the word after that for one.
            f"Source-catalog tools refused the inline {self.catalog} login: {reason}."
        )


def refusal_behind(exc: Optional[BaseException]) -> Optional[CallerNamedHostError]:
    """The refusal that made a call fail with ``exc``, which an SDK or an adapter may have put
    into an error of its own. One that they went on without is not the reason of a failure."""
    seen = set()
    while exc is not None and id(exc) not in seen:
        if isinstance(exc, CallerNamedHostError):
            return exc
        seen.add(id(exc))
        exc = exc.__cause__ or exc.__context__
    return None


_CALL: contextvars.ContextVar[Optional[CatalogCall]] = contextvars.ContextVar(
    "caller_named_catalog_call", default=None
)
_JUDGED: contextvars.ContextVar[Optional[_Judged]] = contextvars.ContextVar(
    "caller_named_judged_host", default=None
)
_LOCK = Lock()
#: The calls that run now and whose caller named a server.
_RUNNING: List[CatalogCall] = []


@contextlib.contextmanager
def catalog_call() -> Iterator[CatalogCall]:
    """One catalog call. Until its caller names a server, nothing in it is judged."""
    call = CatalogCall()
    token = _CALL.set(call)
    try:
        yield call
    finally:
        _CALL.reset(token)
        with _LOCK:
            if call in _RUNNING:
                _RUNNING.remove(call)


def current_call() -> Optional[CatalogCall]:
    """The call of this context."""
    return _CALL.get()


def names_a_server() -> bool:
    """Whether the caller of this context's call named the server it goes to."""
    call = _CALL.get()
    return call is not None and call.host is not None


def judged_client(timeout: float) -> Optional[Any]:
    """An ``httpx.Client`` held to the server a caller named; ``None`` when none was named."""
    call = _CALL.get()
    if call is None or call.host is None:
        return None
    from fluid_build.util.safe_http import safe_httpx_client

    return safe_httpx_client(
        allow_private=True, timeout=timeout, event_hooks={"request": [call.judge_request]}
    )


def _plain(host: Any) -> str:
    return str(host).strip("[]").rstrip(".").lower()


def _call_for(host: Any) -> Optional[CatalogCall]:
    """The call that a connection to ``host`` belongs to."""
    call = _CALL.get()
    if call is not None and call.host is not None:
        return call
    with _LOCK:
        return next((running for running in _RUNNING if running.host == _plain(host)), None)


_GUARDED = False


def _guard_urllib3() -> None:
    """Put the judgement into ``urllib3``, once for the process. It asks :func:`_call_for` at
    each request and does nothing for a connection that belongs to no call. Without ``urllib3``
    there is no SDK that connects with it."""
    global _GUARDED
    with _LOCK:
        if _GUARDED:
            return
        try:
            from urllib3.connectionpool import HTTPConnectionPool
            from urllib3.util import connection
        except ImportError:
            return

        urlopen, create_connection = HTTPConnectionPool.urlopen, connection.create_connection

        def judged_urlopen(pool: Any, method: str, url: str, *args: Any, **kwargs: Any) -> Any:
            proxied = getattr(pool, "proxy", None) is not None
            host = pool.host
            if proxied and url.lower().startswith("http://"):
                host = urlsplit(url).hostname or ""  # a proxy's own pool, for any http server
            call = _call_for(host)
            if call is None:
                return urlopen(pool, method, url, *args, **kwargs)
            host = _plain(host)
            # urllib3 tries a request again with its arguments by position: body, headers.
            headers = kwargs.get("headers", args[1] if len(args) > 1 else None)
            if call.asks_own_identity(host, headers):
                judged = _Judged(host, (), passes=True)
            else:
                judged = _Judged(host, call.judge(host), passes=proxied)
            token = _JUDGED.set(judged)
            try:
                return urlopen(pool, method, url, *args, **kwargs)
            finally:
                _JUDGED.reset(token)

        def judged_connection(address: Tuple[str, int], *args: Any, **kwargs: Any) -> Any:
            host, port = address[0], address[1]
            judged = _JUDGED.get()
            if judged is not None and judged.passes:
                return create_connection(address, *args, **kwargs)
            if judged is not None and judged.host == _plain(host):
                addresses: Sequence[str] = judged.addresses
            else:
                call = _call_for(host)
                if call is None:
                    return create_connection(address, *args, **kwargs)
                addresses = call.judge(_plain(host))
            failed: Optional[OSError] = None
            for found in addresses:
                try:
                    return create_connection((found, port), *args, **kwargs)
                except OSError as exc:
                    failed = exc
            raise failed or OSError("no address to connect to")

        HTTPConnectionPool.urlopen = judged_urlopen  # type: ignore[method-assign,assignment]
        connection.create_connection = judged_connection  # type: ignore[assignment]
        _GUARDED = True


__all__ = [
    "SERVER_FIELD",
    "CallerNamedHostError",
    "CatalogCall",
    "catalog_call",
    "current_call",
    "judged_client",
    "names_a_server",
    "refusal_behind",
]
