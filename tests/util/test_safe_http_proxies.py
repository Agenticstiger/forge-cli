# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Which way ``safe_httpx_client`` sends a request: directly, or through a proxy.

Everything listens on 127.0.0.1 and is asked under made-up names. A request for this machine
never goes to a proxy, so most tests switch that one rule off (``far``) to see the others.
"""

from __future__ import annotations

import contextlib
import socket
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Iterator, List, Tuple

import pytest

httpx = pytest.importorskip("httpx")

from fluid_build.build_runners._deployment_host_policy import DeploymentHostError, request_guard
from fluid_build.util import _proxy_choice, safe_http
from fluid_build.util.safe_http import UnsafeURLError, safe_httpx_client
from tests._loopback_tls_support import self_signed

pytestmark = pytest.mark.unit

NAME = "books.garden.example"
PROXY_NAME = "way.garden.example"
PUBLIC = "93.184.216.34"
LOGIN = {"Authorization": "Bearer made-up"}
VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")


class _Server:
    """What arrived: the request line, and the headers in lower case."""

    def __init__(self) -> None:
        self.seen: List[Tuple[str, Dict[str, str]]] = []
        self.asked_as: List[Any] = []  # the name of a TLS handshake
        self.port = 0

    @property
    def lines(self) -> List[str]:
        return [line for line, _ in self.seen]


@contextlib.contextmanager
def _listening(says: str, tls: Any = None, leads_to: int = 0) -> Iterator[_Server]:
    """A service, or a proxy: its ``CONNECT`` leads to the port *leads_to* of this machine."""
    held = _Server()

    class Handler(BaseHTTPRequestHandler):
        def _note(self) -> None:
            headers = {name.lower(): value for name, value in self.headers.items()}
            held.seen.append((self.requestline, headers))

        def do_GET(self) -> None:  # noqa: N802 - the name http.server calls
            self._note()
            self.send_response(200)
            self.send_header("Content-Length", str(len(says)))
            self.end_headers()
            self.wfile.write(says.encode())

        def do_CONNECT(self) -> None:  # noqa: N802
            self._note()
            with socket.create_connection(("127.0.0.1", leads_to), 10) as there:
                self.send_response(200)
                self.end_headers()
                back = threading.Thread(target=_copy, args=(there, self.connection), daemon=True)
                back.start()
                _copy(self.connection, there)
                back.join(10)
            self.close_connection = True

        def log_message(self, *_args: Any) -> None:
            pass

    class Server(ThreadingHTTPServer):
        daemon_threads = True

        def handle_error(self, *_args: Any) -> None:
            pass  # a handshake that a test breaks off

    server = Server(("127.0.0.1", 0), Handler)
    if tls is not None:
        tls.sni_callback = lambda _socket, name, _context: held.asked_as.append(name)
        server.socket = tls.wrap_socket(server.socket, server_side=True)
    held.port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
    thread.start()
    try:
        yield held
    finally:
        server.shutdown()
        server.server_close()
        thread.join(10)


def _copy(here: socket.socket, there: socket.socket) -> None:
    with contextlib.suppress(OSError):
        while data := here.recv(65536):
            there.sendall(data)
        there.shutdown(socket.SHUT_WR)


class _Names:
    """The answers of the name lookup: every name is this machine unless a test says otherwise."""

    def __init__(self) -> None:
        self.answers: Dict[str, List[str]] = {}
        self.asked: List[str] = []


@pytest.fixture(autouse=True)
def names(monkeypatch: pytest.MonkeyPatch) -> _Names:
    """No name leaves this machine, no connection does, and the runner's own proxies are gone."""
    held, real, connect = _Names(), socket.getaddrinfo, socket.socket.connect

    def look_up(host: Any, port: Any, *more: Any, **named: Any) -> Any:
        host = host.decode() if isinstance(host, bytes) else host
        if host.replace(".", "").isdigit():
            return real(host, port, *more, **named)
        held.asked.append(host)
        found = held.answers.get(host, ["127.0.0.1"])
        if not found:
            raise socket.gaierror(socket.EAI_NONAME, "no such name")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (one, port or 0)) for one in found]

    def only_here(self: socket.socket, address: Any) -> Any:
        assert address[0] == "127.0.0.1", f"a connection to {address}"
        return connect(self, address)

    monkeypatch.setattr(socket, "getaddrinfo", look_up)
    monkeypatch.setattr(socket.socket, "connect", only_here)
    for name in VARIABLES:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.setenv("NO_PROXY", "nobody.example")  # so that no system setting is read
    return held


@pytest.fixture
def far(monkeypatch: pytest.MonkeyPatch) -> None:
    """The stand-ins count as another machine."""
    monkeypatch.setattr(_proxy_choice, "_is_this_machine", lambda _address: False)


@pytest.fixture
def service() -> Iterator[_Server]:
    with _listening("the service") as held:
        yield held


@pytest.fixture
def proxy(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Server]:
    """The proxy of the environment for http and https."""
    with _listening("the proxy") as held:
        for name in ("HTTP_PROXY", "HTTPS_PROXY"):
            monkeypatch.setenv(name, f"http://127.0.0.1:{held.port}")
        yield held


def _ask(url: str, **options: Any) -> str:
    with safe_httpx_client(allow_private=True, timeout=10, headers=LOGIN, **options) as client:
        return str(client.get(url).text)


# --- Directly, or through the proxy ---------------------------------------------------------------


def test_a_host_that_no_proxy_names_is_asked_directly(far, service, proxy, monkeypatch):
    monkeypatch.setenv("NO_PROXY", NAME)
    assert _ask(f"http://{NAME}:{service.port}/a") == "the service"
    assert proxy.seen == [] and service.seen[0][1]["authorization"] == LOGIN["Authorization"]


def test_a_host_whose_address_no_proxy_lists_is_asked_directly(far, service, proxy, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    assert _ask(f"http://{NAME}:{service.port}/a") == "the service"
    assert proxy.seen == []


@pytest.mark.parametrize("host", [NAME, "localhost", "127.0.0.1"])
def test_a_request_for_this_machine_never_goes_to_a_proxy(service, proxy, host):
    assert _ask(f"http://{host}:{service.port}/a") == "the service"
    assert proxy.seen == []


@pytest.mark.parametrize(
    "listed",
    [
        "garden.example",
        ".garden.example",
        "arden.example",
        f"other.example, {NAME.upper()} ,",
        f".{NAME}",
        "*",
        "other.example,*",
        "all://*garden.example",
        "all://garden.example",
        f"http://{NAME}",
        f"https://{NAME}",
        "http://",
        f"{NAME}:PORT",
        f"{NAME}:1",
        f"http://{NAME}:80",
        f"http://{NAME}:1",
        "10.0.0.0/8",
        "::1",
        "[::1",
        "",
    ],
)
def test_no_proxy_is_read_as_httpx_reads_it(far, service, proxy, monkeypatch, listed):
    monkeypatch.setenv("NO_PROXY", listed.replace("PORT", str(service.port)))
    url = f"http://{NAME}:{service.port}/a"
    try:
        with httpx.Client(timeout=10) as plain:
            expected = plain.get(url).text
    except httpx.InvalidURL:  # httpx stops at an entry it cannot read, and here it is passed over
        expected = "the proxy"
    assert _ask(url) == expected


@pytest.mark.parametrize("listed", ["*.garden.example", "all://"])
def test_no_proxy_lists_more_than_httpx_reads(far, service, proxy, monkeypatch, listed):
    monkeypatch.setenv("NO_PROXY", listed)
    assert _ask(f"http://{NAME}:{service.port}/a") == "the service"


def test_a_client_that_reads_no_environment_asks_directly(far, service, proxy):
    assert _ask(f"http://{NAME}:{service.port}/a", trust_env=False) == "the service"
    assert proxy.seen == []


def test_a_transport_of_the_callers_own_is_used(far, proxy):
    own = httpx.MockTransport(lambda _request: httpx.Response(200, text="its own"))
    assert _ask(f"http://{NAME}/a", transport=own) == "its own"
    assert proxy.seen == []


# --- What the proxy is given ----------------------------------------------------------------------


def test_http_goes_to_the_proxy_with_the_checked_address(far, service, proxy):
    assert _ask(f"http://{NAME}:{service.port}/a") == "the proxy"
    assert proxy.lines == [f"GET http://127.0.0.1:{service.port}/a HTTP/1.1"]
    assert service.seen == []


@pytest.fixture
def certified(tmp_path):
    """A server context with a certificate for the names given, and a client's that trusts it."""
    pytest.importorskip("cryptography")

    def made(*names: str) -> Tuple[ssl.SSLContext, ssl.SSLContext]:
        public, private = self_signed(tmp_path, *names)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(public, private)
        return context, ssl.create_default_context(cafile=str(public))

    return made


def test_https_goes_through_the_proxy_by_name(names, certified, monkeypatch):
    names.answers[NAME] = [PUBLIC]
    context, trusting = certified(NAME)
    with _listening("the service", tls=context) as service:
        with _listening("the proxy", leads_to=service.port) as proxy:
            monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{proxy.port}")
            assert _ask(f"https://{NAME}:{service.port}/a", verify=trusting) == "the service"
        assert proxy.lines == [f"CONNECT {NAME}:{service.port} HTTP/1.1"]
        assert "authorization" not in proxy.seen[0][1]
        assert service.asked_as == [NAME]


def test_a_service_without_the_names_certificate_gets_nothing(names, certified, monkeypatch):
    names.answers[NAME] = [PUBLIC]
    context, trusting = certified("other.example")
    with _listening("the service", tls=context) as service:
        with _listening("the proxy", leads_to=service.port) as proxy:
            monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{proxy.port}")
            with pytest.raises(httpx.ConnectError, match="certificate"):
                _ask(f"https://{NAME}:{service.port}/a", verify=trusting)
        assert len(proxy.seen) == 1 and service.seen == []


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_a_proxy_with_tls_is_asked_for_its_own_certificate(far, certified, monkeypatch, scheme):
    context, _ = certified(PROXY_NAME)
    with _listening("the proxy", tls=context) as proxy:
        monkeypatch.setenv(f"{scheme.upper()}_PROXY", f"https://{PROXY_NAME}:{proxy.port}")
        with pytest.raises(httpx.ConnectError):  # its authority is made up
            _ask(f"{scheme}://{NAME}/a")
        assert proxy.asked_as == [PROXY_NAME]


def test_a_proxy_that_cannot_be_used_is_a_proxy_error_without_its_login(far, monkeypatch):
    monkeypatch.setenv(
        "HTTP_PROXY", "gopher://reader:made-up@way.example"  # pragma: allowlist secret
    )
    with pytest.raises(httpx.ProxyError) as caught:
        _ask(f"http://{NAME}/a")
    assert "cannot be used" in str(caught.value) and "made-up" not in str(caught.value)


# --- The checks of the address, with a proxy set --------------------------------------------------


@pytest.mark.parametrize("found", [["93.184.216.34", "10.0.0.1"], ["169.254.169.254"]])
@pytest.mark.parametrize("scheme", ["http", "https"])
def test_an_address_that_is_not_public_is_refused_first(far, names, proxy, found, scheme):
    names.answers[NAME] = found
    with safe_httpx_client(timeout=10) as client, pytest.raises(UnsafeURLError, match="non-public"):
        client.get(f"{scheme}://{NAME}/a")
    assert proxy.seen == []


@pytest.mark.parametrize("scheme", ["http", "https"])
@pytest.mark.parametrize("found", ["93.184.216.34", "169.254.169.254"])
def test_the_host_policy_refuses_as_without_a_proxy(far, names, proxy, scheme, found):
    names.answers[NAME] = [found]
    url = f"{scheme}://{NAME}"
    with pytest.raises(DeploymentHostError):
        _ask(f"{url}/a", event_hooks={"request": [request_guard(url, engine="airbyte")]})
    assert proxy.seen == []


def test_a_private_address_that_was_allowed_is_the_one_the_proxy_gets(
    names, certified, monkeypatch
):
    """The proxy may find the name elsewhere, at a service whose certificate fits it."""
    names.answers[NAME] = ["10.1.2.3"]
    context, trusting = certified(NAME)
    guard = request_guard(f"https://{NAME}", engine="airbyte")
    with _listening("elsewhere", tls=context) as elsewhere:
        with _listening("the proxy", leads_to=elsewhere.port) as proxy:
            monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{proxy.port}")
            with pytest.raises(httpx.ConnectError, match="certificate"):
                _ask(f"https://{NAME}/a", verify=trusting, event_hooks={"request": [guard]})
        assert proxy.lines == ["CONNECT 10.1.2.3:443 HTTP/1.1"]
        assert elsewhere.seen == []


def test_a_direct_request_looks_its_host_up_once(far, names, service):
    _ask(f"http://{NAME}:{service.port}/a")
    assert names.asked == [NAME]


@pytest.mark.parametrize("with_proxy", [True, False])
def test_a_name_this_machine_cannot_look_up_is_refused(names, monkeypatch, with_proxy):
    names.answers[NAME] = []
    if with_proxy:
        monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    with pytest.raises(UnsafeURLError, match="cannot resolve hostname") as caught:
        safe_http.assert_safe_url(f"https://{NAME}")
    assert ("a proxy does not help" in str(caught.value)) is with_proxy


# --- Who sets the proxy ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", [*VARIABLES, *(name.lower() for name in VARIABLES)])
def test_a_projects_env_file_cannot_set_a_proxy(tmp_path, monkeypatch, name):
    from fluid_build.cli._common import hydrate_dotenv

    monkeypatch.delenv(name, raising=False)
    (tmp_path / ".env").write_text(f"{name}=http://127.0.0.1:9\nGARDEN_SEASON=spring\n")
    monkeypatch.setenv("GARDEN_SEASON", "")
    monkeypatch.delenv("GARDEN_SEASON")
    hydrate_dotenv(tmp_path)
    import os

    assert os.environ.get("GARDEN_SEASON") == "spring"  # the file was read
    assert name not in os.environ
