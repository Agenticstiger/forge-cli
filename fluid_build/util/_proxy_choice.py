# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Which way a request of :func:`fluid_build.util.safe_http.safe_httpx_client` goes.

That client puts the checked address of a host in place of its name before a request leaves,
and ``httpx`` would then choose the proxy by the address: a name in ``NO_PROXY`` had no effect,
and an https service could not be reached through a proxy, because its certificate was checked
against the address. So the choice is made here, by the name:

* A request for a loopback address is never sent to a proxy, as in Go's ``httpproxy``.
* Nor is one whose host ``NO_PROXY`` lists, by name or by address.
* Any other goes to the proxy that ``httpx`` would choose for the name.

An http(s) proxy is given the *name* of an https service that was found at a public address, and
its certificate then has to fit the name. In every other case the proxy is given the checked
*address*: an http service has no certificate, and a host that is allowed because its address is
private (``_deployment_host_policy``) is allowed at that address only. The proxy may find the same
name somewhere else, with a certificate that fits. So an https service at a private address is not
reached through a proxy: its host belongs in ``NO_PROXY``.

The variables are read as ``httpx`` reads them (``get_environment_proxies``, BSD-3, which has no
public equivalent), but the port of ``name:443`` counts, ``*.name`` lists what is below the name,
and a bare ``all://`` lists every host. Imports ``httpx``: import this module lazily.
"""

from __future__ import annotations

from threading import Lock
from typing import Any, Dict, Optional
from urllib.parse import urlsplit
from urllib.request import getproxies

import httpx

from fluid_build import _net
from fluid_build.util.safe_http import NAMED_URL

_PORTS = {"http": 80, "https": 443}


def _is_this_machine(address: str) -> bool:
    return _net.is_loopback_host(address)


def _is_public(address: str) -> bool:
    return _net.is_public_address(address)


def _is_listed(no_proxy: str, named: httpx.URL, address: str) -> bool:
    """Whether ``NO_PROXY`` lists the host, by its name or by the address it was found at."""
    names = {named.host.lower(), named.raw_host.decode("ascii").lower()}
    port = named.port or _PORTS.get(named.scheme)
    for entry in no_proxy.lower().split(","):
        scheme, with_scheme, host = entry.strip().rpartition("://")
        if with_scheme and scheme not in ("all", named.scheme):
            continue
        if host.count(":") > 1 and not host.startswith("["):
            host = f"[{host}]"  # an IPv6 address, which needs no brackets here
        try:
            parts = urlsplit(f"//{host}")
            host, only_port = parts.hostname or "", parts.port
        except ValueError:
            continue
        if with_scheme and only_port == _PORTS.get(scheme):
            only_port = None  # as in httpx: a scheme's own port is no port
        if only_port not in (None, port):
            continue
        if host == "*" or (with_scheme and not host):
            return True
        # ``garden.example`` lists what is below it too, ``.garden.example`` only that.
        below = not with_scheme or host.startswith("*")
        host = host.lstrip("*")
        if not host:
            continue
        if host in names or host == address.lower():
            return True
        if below and any(name.endswith(f".{host.lstrip('.')}") for name in names):
            return True
    return False


class ByName(httpx.BaseTransport):
    """Sends each request directly or through a proxy of the environment, chosen by name."""

    def __init__(self, **options: Any) -> None:
        self._options = options
        self._direct = httpx.HTTPTransport(**options)
        self._proxies = getproxies() if options.get("trust_env", True) else {}
        self._through: Dict[str, httpx.HTTPTransport] = {}
        self._lock = Lock()

    def _proxy(self, named: httpx.URL, address: str) -> Optional[str]:
        proxy = self._proxies.get(named.scheme) or self._proxies.get("all")
        if not proxy or _is_this_machine(address):
            return None
        if _is_listed(self._proxies.get("no", ""), named, address):
            return None
        return proxy if "://" in proxy else f"http://{proxy}"

    def _transport(self, proxy: str) -> httpx.HTTPTransport:
        with self._lock:
            transport = self._through.get(proxy)
            if transport is None:
                try:
                    transport = httpx.HTTPTransport(proxy=proxy, **self._options)
                except (ValueError, ImportError, httpx.InvalidURL) as exc:
                    # Without the address, which may hold a login. ImportError: SOCKS needs socksio.
                    raise httpx.ProxyError(
                        f"the proxy of the environment cannot be used ({type(exc).__name__})"
                    ) from None
                self._through[proxy] = transport
            return transport

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        named = request.extensions.get(NAMED_URL)
        proxy = None if named is None else self._proxy(named, request.url.host)
        if named is None or proxy is None:
            return self._direct.handle_request(request)
        transport = self._transport(proxy)
        if not proxy.lower().startswith("http"):  # SOCKS: to the address, as a direct one
            return transport.handle_request(request)
        # ``sni_hostname`` would go to the proxy too, whose certificate is for its own name.
        extensions = {
            name: value
            for name, value in request.extensions.items()
            if name not in (NAMED_URL, "sni_hostname")
        }
        by_name = named.scheme == "https" and _is_public(request.url.host)
        return transport.handle_request(
            httpx.Request(
                request.method,
                named if by_name else request.url,
                headers=request.headers,
                stream=request.stream,
                extensions=extensions,
            )
        )

    def close(self) -> None:
        self._direct.close()
        with self._lock:
            through = list(self._through.values())
        for transport in through:
            transport.close()
