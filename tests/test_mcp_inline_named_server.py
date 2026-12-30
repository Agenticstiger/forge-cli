# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Where an inline login may lead: the server a caller names, and every server after it.

With ``--allow-inline-credentials`` the caller of ``source_catalog`` brings the login and names
the server. An address that is not public needs the operator's entry in
``FLUID_ACQUISITION_DEPLOYMENT_HOST_ALLOWLIST``; a cloud metadata address is refused with one too.

No test looks a name up or leaves this machine. Names are answered by a table, every connection is
written down, and the only address that is really dialled is the loopback server of the test,
in the place of whatever address was judged.
"""

from __future__ import annotations

import http.server
import json
import socket
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

import pytest

from fluid_build.cli.mcp import _call_tool
from fluid_build.cli.mcp.dispatch import McpToolRefusal
from fluid_build.copilot.catalog import _caller_named

_LIST = "FLUID_ACQUISITION_DEPLOYMENT_HOST_ALLOWLIST"
_TOKEN = "caller-test-token"  # pragma: allowlist secret

_PUBLIC = "93.184.215.14"
_INTERNAL = "10.20.30.40"

_REAL_LOOKUP = socket.getaddrinfo
_REAL_CONNECT = socket.socket.connect


class Net:
    """The look-ups and connections of one test."""

    def __init__(self) -> None:
        self.names: Dict[str, List[List[str]]] = {}
        self.looked_up: List[str] = []
        self.dialled: List[Tuple[str, str]] = []  # (address, name of the thread)
        self.port = 0

    def says(self, name: str, *answers: Any) -> None:
        """Each look-up of ``name`` gets the next of ``answers``; the last one stays."""
        self.names[name] = [[a] if isinstance(a, str) else list(a) for a in answers]

    def _lookup(self, host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
        name = str(host).rstrip(".").lower()
        if name not in self.names:
            flags = kwargs.pop("flags", 0) | socket.AI_NUMERICHOST
            return _REAL_LOOKUP(host, port, *args, flags=flags, **kwargs)
        self.looked_up.append(name)
        answers = self.names[name]
        addresses = answers.pop(0) if len(answers) > 1 else answers[0]
        if not addresses:
            raise socket.gaierror(socket.EAI_NONAME, "no such name")
        number = int(port or 0)
        return [
            (
                socket.AF_INET6 if ":" in address else socket.AF_INET,
                socket.SOCK_STREAM,
                6,
                "",
                (address, number, 0, 0) if ":" in address else (address, number),
            )
            for address in addresses
        ]

    def _connect(self, sock: socket.socket, address: Any) -> None:
        self.dialled.append((str(address[0]), threading.current_thread().name))
        if sock.family != socket.AF_INET:
            raise ConnectionRefusedError("no IPv6 here")
        _REAL_CONNECT(sock, ("127.0.0.1", self.port))

    @property
    def addresses(self) -> List[str]:
        return [address for address, _thread in self.dialled]


class Server:
    """Answers like a catalog; ``leads_to`` sends a path on to another address, ``answers`` holds
    what a path returns, the last one again and again, and ``before`` what happens first."""

    def __init__(self) -> None:
        self.asked: List[Tuple[str, str, Optional[str]]] = []
        self.leads_to: Dict[str, str] = {}
        self.answers: Dict[str, List[Any]] = {}
        self.before: Dict[str, Callable[[], None]] = {}
        asked, leads_to, answers, before = self.asked, self.leads_to, self.answers, self.before

        class _Handler(http.server.BaseHTTPRequestHandler):
            def _answer(self) -> None:
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                host = str(self.headers.get("Host"))
                asked.append((host, self.path, self.headers.get("Authorization")))
                path = self.path.split("?")[0]
                before.get(path, lambda: None)()
                target = leads_to.get(path)
                left = answers.get(path) or [[]]
                body = json.dumps(left.pop(0) if len(left) > 1 else left[0]).encode()
                self.send_response(302 if target else 200)
                if target:
                    self.send_header("Location", target)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = _answer

            def log_message(self, *_args: Any) -> None:
                return None

        self.http = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()


@pytest.fixture
def server() -> Iterator[Server]:
    started = Server()
    yield started
    started.http.shutdown()
    started.http.server_close()


@pytest.fixture
def net(server: Server, monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> Net:
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.delenv(_LIST, raising=False)
    monkeypatch.delenv("NETRC", raising=False)
    monkeypatch.delenv("DATAHUB_CLIENT_CERT_PATH", raising=False)
    monkeypatch.delenv("FLUID_ALLOW_METADATA_SERVICE", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.null.Keyring")
    monkeypatch.chdir(tmp_path)
    made = Net()
    made.port = server.http.server_address[1]
    monkeypatch.setattr(socket, "getaddrinfo", made._lookup)
    monkeypatch.setattr(socket.socket, "connect", lambda s, address: made._connect(s, address))
    return made


def _read(source: str, inline: Dict[str, Any], *, metadata_service: bool = False) -> Any:
    return _call_tool(
        "source_catalog",
        {
            "kind": "tables",
            "source": source,
            "scope": {"catalog": "library", "database": "library", "schema": "loans"},
            "credentials": {"inline": inline},
        },
        read_only=True,
        allow_inline_credentials=True,
        allow_metadata_service=metadata_service,
    )


def _dmm(server: str, **kwargs: Any) -> Any:
    return _read("datamesh_manager", {"server": server, "api_key": _TOKEN}, **kwargs)


def _refused(server: str, **kwargs: Any) -> str:
    with pytest.raises(McpToolRefusal) as raised:
        _dmm(server, **kwargs)
    return str(raised.value)


# ---------------------------------------------------------------------------
# The server the caller names
# ---------------------------------------------------------------------------


def test_a_public_server_is_read(net: Net, server: Server) -> None:
    net.says("catalog.library.example", _PUBLIC)

    assert _dmm("http://catalog.library.example")["tables"] == []

    assert net.addresses == [_PUBLIC]
    assert server.asked[0][0] == "catalog.library.example"


@pytest.mark.parametrize("answer", [_INTERNAL, "127.0.0.1", "fd00::5", "100.64.0.9"])
def test_a_name_that_leads_inside_is_refused(net: Net, answer: str) -> None:
    net.says("catalog.library.example", answer)

    text = _refused("http://catalog.library.example:8080/api")

    assert net.dialled == []
    assert text.count("catalog.library.example") == 1 and text.count(_LIST) == 1
    assert answer not in text and _TOKEN not in text and "8080" not in text


def test_one_inside_address_beside_a_public_one_is_refused(net: Net) -> None:
    net.says("catalog.library.example", [_PUBLIC, _INTERNAL])

    assert _LIST in _refused("http://catalog.library.example")
    assert net.dialled == []


@pytest.mark.parametrize(
    "host",
    [
        "10.20.30.40",
        "127.0.0.1",
        "[::1]",
        "[::ffff:10.20.30.40]",
        "[fd00::1]",
        "[64:ff9b::a14:1e28]",
        "[2002:a14:1e28::1]",
    ],
)
def test_an_inside_address_is_refused(net: Net, host: str) -> None:
    assert _LIST in _refused(f"http://{host}/")
    assert net.dialled == []


@pytest.mark.parametrize(
    "host",
    [
        "2130706433",
        "0x7f000001",
        "127.1",
        "0177.0.0.1",
        "2852039166",
        "0xa9fea9fe",
        "10.20.30.40.",
        "[10.20.30.40]",
    ],
)
def test_an_address_in_another_spelling_is_not_read(
    net: Net, monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    """Systems differ in what they make of these, so an entry does not help either."""
    monkeypatch.setenv(_LIST, host.rstrip("."))

    assert "plain host name" in _refused(f"http://{host}/")
    assert net.dialled == [] and net.looked_up == []


@pytest.mark.parametrize(
    "entry", ["catalog.library.example", "LIBRARY.example", "other.example, library.example."]
)
@pytest.mark.parametrize("host", ["catalog.library.example", "Catalog.Library.EXAMPLE."])
def test_a_listed_name_is_read(
    net: Net, monkeypatch: pytest.MonkeyPatch, entry: str, host: str
) -> None:
    net.says("catalog.library.example", _INTERNAL)
    monkeypatch.setenv(_LIST, entry)

    assert _dmm(f"http://{host}:8080")["tables"] == []
    assert net.addresses == [_INTERNAL]


@pytest.mark.parametrize(
    "entry", ["mylibrary.example", "catalog.library.example:8080", "example.org"]
)
def test_an_entry_for_something_else_does_not_help(
    net: Net, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    net.says("catalog.library.example", _INTERNAL)
    monkeypatch.setenv(_LIST, entry)

    assert _LIST in _refused("http://catalog.library.example:8080")


@pytest.mark.parametrize(
    "inline, addresses, text",
    [
        pytest.param(
            {"server": "http://catalog.library.example", "api_key": _TOKEN},
            [_INTERNAL],
            "Source-catalog tools refused the inline datamesh_manager login: it leads to "
            "'catalog.library.example', which is not a public address and which the operator of "
            f"this server has not listed. If it is theirs, they name it in {_LIST} in the "
            "environment of the server (a project .env is not read for it) and start it again.",
            id="not listed",
        ),
        pytest.param(
            {"server": "http://catalog.library.example", "api_key": _TOKEN},
            ["169.254.169.254"],
            "Source-catalog tools refused the inline datamesh_manager login: it leads to "
            "'catalog.library.example', a link-local, unspecified or cloud metadata address. No "
            "catalog is there, and an entry of the operator does not change this.",
            id="metadata",
        ),
        pytest.param(
            {"server": "http://catalog.library.example", "api_key": _TOKEN},
            [],
            "Source-catalog tools refused the inline datamesh_manager login: it leads to "
            "'catalog.library.example', which this server cannot look up. An entry of the operator "
            "does not change this, a source they saved (credentials.credential_id) may.",
            id="no answer",
        ),
        pytest.param(
            {"server": "ftp://catalog.library.example", "api_key": _TOKEN},
            [_PUBLIC],
            "Source-catalog tools refused the inline datamesh_manager login: server must be an "
            "http:// or https:// address of a plain host name or IP address, with no user name "
            "in it.",
            id="not plain",
        ),
    ],
)
def test_the_whole_sentence_reaches_the_caller(
    net: Net, inline: Dict[str, Any], addresses: List[str], text: str
) -> None:
    """The server masks what it says twice, and the masking may take a word for a secret."""
    from fluid_build.util.masked_values import mask_emitted

    net.says("catalog.library.example", addresses)

    with pytest.raises(McpToolRefusal) as raised:
        _read("datamesh_manager", inline)

    assert mask_emitted(str(raised.value)) == text


@pytest.mark.parametrize(
    "answer", ["169.254.169.254", "fd00:ec2::254", "100.100.100.200", "0.0.0.0"]
)
def test_a_metadata_address_is_refused_listed_or_not(
    net: Net, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    net.says("catalog.library.example", answer)
    monkeypatch.setenv(_LIST, "library.example")

    text = _refused("http://catalog.library.example")

    assert net.dialled == [] and "metadata" in text
    assert _LIST not in text and answer not in text


@pytest.mark.parametrize("host", ["169.254.169.254", "[::ffff:a9fe:a9fe]", "[64:ff9b::a9fe:a9fe]"])
def test_a_metadata_address_itself_is_refused_listed_or_not(
    net: Net, monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    monkeypatch.setenv(_LIST, host.strip("[]"))

    assert "metadata" in _refused(f"http://{host}/latest")
    assert net.dialled == []


def test_a_name_without_an_answer_says_so(net: Net) -> None:
    net.says("catalog.library.example", [])

    text = _refused("http://catalog.library.example")

    assert "look up" in text and _LIST not in text


@pytest.mark.parametrize(
    "url",
    [
        "http://reader:hunter2@catalog.library.example/",  # pragma: allowlist secret
        "http://93.184.215.14\\@10.20.30.40/",
        "http://catalog.library.example\\.inside/",
        "http://bücherei.example/",
        "file:///etc/hosts",
        "http://",
        "http://catalog.library.example:80:90/",
        "http://catalog library.example/",
    ],
)
def test_a_server_that_two_readers_could_read_differently(net: Net, url: str) -> None:
    text = _refused(url)

    assert net.dialled == [] and net.looked_up == []
    assert "hunter2" not in text and "inside" not in text and "10.20.30.40" not in text


def test_the_other_option_does_not_open_it(net: Net) -> None:
    assert _LIST in _refused("http://10.20.30.40", metadata_service=True)


# ---------------------------------------------------------------------------
# After the check: a second look-up, a redirect
# ---------------------------------------------------------------------------


def test_a_second_answer_does_not_lead_inside(net: Net) -> None:
    net.says("catalog.library.example", _PUBLIC, _INTERNAL)

    assert _LIST in _refused("http://catalog.library.example")
    assert net.dialled == []


def _session_adapter(monkeypatch: pytest.MonkeyPatch, read: Any) -> None:
    """The DataHub adapter with ``read(session, server)`` in the place of its SDK, which opens
    ``requests`` sessions of its own as this does."""
    import requests

    from fluid_build.copilot.catalog.datahub import DataHubCatalogAdapter

    def list_tables(self: Any, _scope: Any) -> List[Any]:
        with requests.Session() as session:
            read(session, self._credentials.server)
        return []

    monkeypatch.setattr(DataHubCatalogAdapter, "list_tables", list_tables)


def _datahub(server: str) -> Any:
    return _read("datahub", {"server": server, "auth_method": "pat", "token": _TOKEN})


def test_a_session_of_an_sdk_connects_to_what_was_judged(
    net: Net, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    net.says("catalog.library.example", _PUBLIC)
    _session_adapter(monkeypatch, lambda s, url: s.get(f"{url}/config").raise_for_status())

    assert _datahub("http://catalog.library.example")["tables"] == []

    assert net.addresses == [_PUBLIC]
    assert server.asked == [("catalog.library.example", "/config", None)]


def test_a_redirect_of_an_sdk_does_not_lead_inside(
    net: Net, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    net.says("catalog.library.example", _PUBLIC)
    net.says("wiki.library.example", _INTERNAL)
    server.leads_to["/config"] = "http://wiki.library.example/secret-page"
    _session_adapter(monkeypatch, lambda s, url: s.get(f"{url}/config"))

    with pytest.raises(McpToolRefusal) as raised:
        _datahub("http://catalog.library.example")

    assert net.addresses == [_PUBLIC]
    assert "wiki.library.example" in str(raised.value) and _LIST in str(raised.value)
    assert "secret-page" not in str(raised.value)


def test_a_redirect_to_a_metadata_address(
    net: Net, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    net.says("catalog.library.example", _PUBLIC)
    server.leads_to["/config"] = "http://169.254.169.254/latest"
    _session_adapter(monkeypatch, lambda s, url: s.get(f"{url}/config"))

    with pytest.raises(McpToolRefusal, match="metadata"):
        _datahub("http://catalog.library.example")
    assert net.addresses == [_PUBLIC]


def test_a_second_answer_does_not_lead_an_sdk_inside(
    net: Net, monkeypatch: pytest.MonkeyPatch
) -> None:
    net.says("catalog.library.example", _PUBLIC, _INTERNAL)
    _session_adapter(monkeypatch, lambda s, url: s.get(url))

    with pytest.raises(McpToolRefusal):
        _datahub("http://catalog.library.example")
    assert net.dialled == []


def test_a_refusal_that_an_sdk_goes_on_without_does_not_stop_the_read(
    net: Net, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An SDK may report its use to somebody else, and a network may answer that name with an
    address of its own. Nothing is sent there, and the catalog is still read."""
    net.says("catalog.library.example", _PUBLIC)
    net.says("usage.vendor.example", "0.0.0.0")
    net.says("gone.vendor.example", [])

    def read(session: Any, url: str) -> None:
        for name in ("usage", "gone"):
            try:
                session.get(f"http://{name}.vendor.example/")
            except Exception:  # noqa: BLE001 - as an SDK does
                pass
        session.get(url).raise_for_status()

    _session_adapter(monkeypatch, read)

    assert _datahub("http://catalog.library.example")["tables"] == []
    assert net.addresses == [_PUBLIC]


def test_another_failure_is_not_called_a_refusal(net: Net, monkeypatch: pytest.MonkeyPatch) -> None:
    net.says("catalog.library.example", _PUBLIC)

    def read(session: Any, _url: str) -> None:
        try:
            session.get("http://10.20.30.40/")
        except Exception:  # noqa: BLE001 - as an SDK does
            pass
        raise ValueError("the catalog said no")

    _session_adapter(monkeypatch, read)

    with pytest.raises(ValueError, match="the catalog said no"):
        _datahub("http://catalog.library.example")


def test_a_name_that_is_gone_later_is_a_failed_connection(
    net: Net, monkeypatch: pytest.MonkeyPatch
) -> None:
    import requests

    net.says("catalog.library.example", _PUBLIC, [])
    _session_adapter(monkeypatch, lambda s, url: s.get(url))

    with pytest.raises(requests.ConnectionError):
        _datahub("http://catalog.library.example")


def test_through_a_proxy_the_name_is_judged(net: Net, monkeypatch: pytest.MonkeyPatch) -> None:
    net.says("proxy.library.example", _INTERNAL)
    net.says("catalog.library.example", _PUBLIC, _PUBLIC, _INTERNAL)
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.library.example:3128")

    def read(session: Any, url: str) -> None:
        session.get(url)
        assert net.addresses == [_INTERNAL], "the operator's own proxy is not judged"
        session.get(url)

    _session_adapter(monkeypatch, read)

    with pytest.raises(McpToolRefusal):
        _datahub("http://catalog.library.example")
    assert net.addresses == [_INTERNAL]


# ---------------------------------------------------------------------------
# Whose connection it is
# ---------------------------------------------------------------------------


def _in_thread(work: Any) -> Any:
    out: List[Any] = []

    def run() -> None:
        try:
            out.append(work())
        except BaseException as exc:  # noqa: BLE001 - handed to the test
            out.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    thread.join(20)
    return out[0]


def test_another_callers_connection_passes(
    net: Net, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    import requests

    net.says("catalog.library.example", _PUBLIC)
    net.says("saved.library.example", _INTERNAL)
    others: List[Any] = []

    def read(session: Any, url: str) -> None:
        others.append(_in_thread(lambda: requests.get("http://saved.library.example/").status_code))
        session.get(url)

    _session_adapter(monkeypatch, read)

    assert _datahub("http://catalog.library.example")["tables"] == []
    assert others == [200]
    assert net.addresses == [_INTERNAL, _PUBLIC]


def test_a_thread_that_asks_the_named_server_is_judged(
    net: Net, monkeypatch: pytest.MonkeyPatch
) -> None:
    import requests

    net.says("catalog.library.example", _PUBLIC, _INTERNAL)
    found: List[Any] = []
    _session_adapter(
        monkeypatch, lambda _s, url: found.append(_in_thread(lambda: requests.get(url)))
    )

    _datahub("http://catalog.library.example")

    assert isinstance(found[0], _caller_named.CallerNamedHostError)
    assert net.dialled == []


def test_two_callers_at_once_are_judged_each_for_itself(
    net: Net, monkeypatch: pytest.MonkeyPatch
) -> None:
    net.says("one.library.example", _PUBLIC)
    net.says("two.library.example", _PUBLIC, _INTERNAL)
    both = threading.Barrier(2, timeout=20)

    def read(session: Any, url: str) -> None:
        both.wait()
        session.get(url)

    _session_adapter(monkeypatch, read)
    results: Dict[str, Any] = {}

    def call(name: str) -> None:
        try:
            results[name] = _datahub(f"http://{name}.library.example")
        except McpToolRefusal as exc:
            results[name] = exc

    threads = [threading.Thread(target=call, args=(name,)) for name in ("one", "two")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)

    assert results["one"]["tables"] == []
    assert isinstance(results["two"], McpToolRefusal)
    assert net.addresses == [_PUBLIC]


def test_nothing_is_left_after_a_call(net: Net, monkeypatch: pytest.MonkeyPatch) -> None:
    import requests

    net.says("catalog.library.example", _PUBLIC, _PUBLIC, _INTERNAL)
    _session_adapter(monkeypatch, lambda s, url: s.get(url))
    _datahub("http://catalog.library.example")

    assert requests.get("http://catalog.library.example/").status_code == 200
    assert net.addresses == [_PUBLIC, _INTERNAL]


# ---------------------------------------------------------------------------
# Who is not judged
# ---------------------------------------------------------------------------


def test_a_saved_source_is_the_operators_own(net: Net, monkeypatch: pytest.MonkeyPatch) -> None:
    from fluid_build.copilot.catalog.credentials import (
        CredentialResolver,
        DataMeshManagerCredentials,
    )

    net.says("catalog.library.example", _INTERNAL)
    saved = DataMeshManagerCredentials(server="http://catalog.library.example", api_key=_TOKEN)
    monkeypatch.setattr(CredentialResolver, "resolve", lambda self, **_kwargs: saved)

    result = _call_tool(
        "source_catalog",
        {
            "kind": "tables",
            "source": "datamesh_manager",
            "scope": {"database": "library"},
            "credentials": {"credential_id": "library"},
        },
        read_only=True,
        allow_inline_credentials=True,
    )

    assert result["tables"] == [] and net.addresses == [_INTERNAL]


def test_without_the_option_a_block_is_refused_before_any_look_up(net: Net) -> None:
    net.says("catalog.library.example", _PUBLIC)

    with pytest.raises(McpToolRefusal, match="--allow-inline-credentials"):
        _call_tool(
            "source_catalog",
            {
                "kind": "tables",
                "source": "datamesh_manager",
                "scope": {"database": "library"},
                "credentials": {
                    "inline": {"server": "http://catalog.library.example", "api_key": _TOKEN}
                },
            },
            read_only=True,
        )

    assert net.looked_up == [] and net.dialled == []


def test_the_operators_own_datahub_server_is_not_judged(
    net: Net, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``__from_env__`` names no server: the SDK takes the one in this host's settings."""
    net.says("own.library.example", _INTERNAL)
    _session_adapter(monkeypatch, lambda s, _url: s.get("http://own.library.example/config"))

    _read("datahub", {"server": "__from_env__", "auth_method": "none"}, metadata_service=True)

    assert net.addresses == [_INTERNAL]


@pytest.mark.parametrize("allowed", [True, False])
def test_this_hosts_own_identity_is_the_operators_choice(
    net: Net, server: Server, monkeypatch: pytest.MonkeyPatch, allowed: bool
) -> None:
    """google-auth asks the metadata service in the call. A redirect cannot do that."""
    net.says("catalog.library.example", _PUBLIC)
    net.says("metadata.google.internal", "169.254.169.254")
    own = {"Metadata-Flavor": "Google"}
    _session_adapter(
        monkeypatch, lambda s, _url: s.get("http://metadata.google.internal/token", headers=own)
    )

    def read() -> Any:
        login = {"server": "http://catalog.library.example", "auth_method": "pat"}
        return _read("datahub", {**login, "token": _TOKEN}, metadata_service=allowed)

    if allowed:
        assert read()["tables"] == [] and net.addresses == ["169.254.169.254"]
        server.leads_to["/config"] = "http://metadata.google.internal/token"
        _session_adapter(monkeypatch, lambda s, url: s.get(f"{url}/config"))
        net.dialled.clear()
    with pytest.raises(McpToolRefusal, match="metadata"):
        read()
    assert "169.254.169.254" not in net.addresses


def test_the_header_of_that_request_opens_nothing_else(
    net: Net, monkeypatch: pytest.MonkeyPatch
) -> None:
    net.says("catalog.library.example", _PUBLIC)
    _session_adapter(
        monkeypatch,
        lambda s, _url: s.get("http://10.20.30.40/", headers={"Metadata-Flavor": "Google"}),
    )

    with pytest.raises(McpToolRefusal, match=_LIST):
        _read(
            "datahub",
            {"server": "http://catalog.library.example", "auth_method": "pat", "token": _TOKEN},
            metadata_service=True,
        )
    assert net.dialled == []


def test_that_request_is_made_again_when_it_failed(
    net: Net, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """urllib3 hands the headers on in another way when it tries again."""
    from requests.adapters import HTTPAdapter

    net.says("catalog.library.example", _PUBLIC)
    net.says("metadata.google.internal", "169.254.169.254")
    connect, fails = net._connect, [True]

    def once_refused(sock: Any, address: Any) -> None:
        if fails and fails.pop():
            raise ConnectionRefusedError("not yet")
        connect(sock, address)

    monkeypatch.setattr(net, "_connect", once_refused)

    def read(session: Any, _url: str) -> None:
        session.mount("http://", HTTPAdapter(max_retries=1))
        own = {"Metadata-Flavor": "Google"}
        session.get("http://metadata.google.internal/token", headers=own).raise_for_status()

    _session_adapter(monkeypatch, read)

    _read(
        "datahub",
        {"server": "http://catalog.library.example", "auth_method": "pat", "token": _TOKEN},
        metadata_service=True,
    )
    assert net.addresses == ["169.254.169.254"]


def test_a_login_judged_outside_of_a_call_leaves_nothing(net: Net) -> None:
    from fluid_build.cli.mcp import _build_source_adapter

    net.says("catalog.library.example", _PUBLIC)

    _build_source_adapter(
        {
            "source": "datamesh_manager",
            "credentials": {
                "inline": {"server": "http://catalog.library.example", "api_key": _TOKEN}
            },
        },
        allow_inline_credentials=True,
    )

    assert _caller_named._RUNNING == []


def test_a_server_without_urllib3_reads_a_catalog_that_does_not_need_it(
    net: Net, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    net.says("catalog.library.example", _PUBLIC)
    monkeypatch.setattr(_caller_named, "_GUARDED", False)
    monkeypatch.setitem(sys.modules, "urllib3.connectionpool", None)

    assert _dmm("http://catalog.library.example")["tables"] == []


def test_every_login_says_whether_it_names_a_server() -> None:
    """A new catalog has to be put into one of the two groups, or its inline login is refused."""
    from fluid_build.copilot.catalog import credentials

    kinds = {
        kind
        for kind in vars(credentials).values()
        if isinstance(kind, type)
        and issubclass(kind, credentials.SourceCredentials)
        and kind is not credentials.SourceCredentials
    }

    assert {kind.__name__ for kind in kinds} == set(_caller_named.SERVER_FIELD)


def test_a_login_of_an_unknown_kind_is_refused() -> None:
    from fluid_build.copilot.catalog.credentials import SourceCredentials

    class NewCredentials(SourceCredentials):
        address: str

    with pytest.raises(_caller_named.CallerNamedHostError):
        _caller_named.CatalogCall().names_server_of(
            NewCredentials(address="http://10.20.30.40"), "new"
        )


@pytest.mark.parametrize(
    "account",
    ["10.20.30.40:8080/?", "library@10.20.30.40", "library/../x", "lib rary", "-library-", "a..b"],
)
def test_a_snowflake_account_is_a_name_and_no_address(net: Net, account: str) -> None:
    inline = {
        "account": account,
        "user": "reader",
        "auth_method": "oauth",
        "oauth_token": _TOKEN,
    }

    with pytest.raises(McpToolRefusal) as raised:
        _read("snowflake", inline)

    assert "account" in str(raised.value) and account not in str(raised.value)
    assert net.dialled == [] and net.looked_up == []


@pytest.mark.parametrize("account", ["myorg-library", "xy12345.eu-west-1.privatelink", "MY_ORG"])
def test_a_plain_snowflake_account_is_not_looked_up(net: Net, account: str) -> None:
    from fluid_build.copilot.catalog.credentials import SnowflakeCredentials

    _caller_named.CatalogCall().names_server_of(
        SnowflakeCredentials(account=account, user="reader", auth_method="password"), "snowflake"
    )

    assert net.looked_up == []


# ---------------------------------------------------------------------------
# The Databricks SDK itself
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("host", ["http://10.20.30.40", "10.20.30.40", "wiki.library.example"])
def test_a_unity_host_is_judged_with_or_without_a_scheme(net: Net, host: str) -> None:
    net.says("wiki.library.example", _INTERNAL)

    with pytest.raises(McpToolRefusal, match=_LIST):
        _read("unity", {"host": host, "auth_method": "pat", "token": _TOKEN})
    assert net.dialled == []


def _unity(**inline: Any) -> Any:
    return _read("unity", {"host": "http://catalog.library.example", **inline})


def test_the_databricks_sdk_does_not_follow_a_redirect_inside(net: Net, server: Server) -> None:
    pytest.importorskip("databricks.sdk")
    net.says("catalog.library.example", _PUBLIC)
    for path in ("/.well-known/databricks-config", _TABLES):
        server.leads_to[path] = "http://10.20.30.40/"

    with pytest.raises(McpToolRefusal, match=_LIST):
        _unity(auth_method="pat", token=_TOKEN)

    assert net.addresses and set(net.addresses) == {_PUBLIC}


_TABLES = "/api/2.1/unity-catalog/table-summaries"
_LOGIN = {
    "auth_method": "oauth_m2m",
    "oauth_client_id": "reader",
    "oauth_client_secret": _TOKEN,
}


def _workspace(
    server: Server, monkeypatch: pytest.MonkeyPatch, *, first_page_takes: timedelta
) -> None:
    """A workspace with tokens for an hour and tables in two pages; the SDK's clock is moved while
    it reads the first. It renews a token from two thirds of that hour on."""
    import databricks.sdk.oauth as oauth

    late = [timedelta(0)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
            return datetime.now(tz) + late[0]

    monkeypatch.setattr(oauth, "datetime", Clock)

    def page() -> None:
        if late[0]:
            time.sleep(1)  # the second one: time for a thread of the SDK's own
        late[0] = first_page_takes

    server.answers["/.well-known/databricks-config"] = [
        {"oidc_endpoint": "http://catalog.library.example/oidc", "workspace_id": "1"}
    ]
    server.answers["/oidc/.well-known/oauth-authorization-server"] = [
        {
            "authorization_endpoint": "http://login.library.example/authorize",
            "token_endpoint": "http://login.library.example/token",
        }
    ]
    server.answers["/token"] = [
        {"access_token": _TOKEN, "token_type": "Bearer", "expires_in": 3600}
    ]
    server.answers[_TABLES] = [{"tables": [], "next_page_token": "two"}, {"tables": []}]
    server.before[_TABLES] = page


def _asked(server: Server, path: str) -> int:
    return sum(asked.split("?")[0] == path for _host, asked, _login in server.asked)


_STALE, _RUN_OUT = timedelta(minutes=45), timedelta(hours=2)


@pytest.mark.parametrize(
    "first_page_takes, tokens",
    [pytest.param(_STALE, 1, id="stale"), pytest.param(_RUN_OUT, 2, id="run out")],
)
def test_the_databricks_sdk_connects_in_the_thread_of_the_call(
    net: Net,
    server: Server,
    monkeypatch: pytest.MonkeyPatch,
    first_page_takes: timedelta,
    tokens: int,
) -> None:
    """A connection in a thread of the SDK's own is not judged. A release that opens one for a
    renewal in spite of the setting has to fail here."""
    pytest.importorskip("databricks.sdk")
    net.says("catalog.library.example", _PUBLIC)
    net.says("login.library.example", _PUBLIC)
    _workspace(server, monkeypatch, first_page_takes=first_page_takes)

    assert _unity(**_LOGIN)["tables"] == []

    assert _asked(server, _TABLES) == 2 and _asked(server, "/token") == tokens
    assert {thread for _address, thread in net.dialled} == {threading.current_thread().name}


def test_left_to_itself_the_databricks_sdk_opens_a_thread(
    net: Net, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The control for the test above. When this fails, the SDK renews its tokens in another way,
    and the test above no longer shows what it says."""
    pytest.importorskip("databricks.sdk")
    from fluid_build.iac.providers import databricks_auth

    monkeypatch.setattr(databricks_auth, "_RENEW_IN_CALL", "no_such_setting")
    monkeypatch.setattr(databricks_auth, "can_renew_in_call", lambda: True)
    net.says("catalog.library.example", _PUBLIC)
    net.says("login.library.example", _PUBLIC)
    _workspace(server, monkeypatch, first_page_takes=_STALE)

    _unity(**_LOGIN)

    assert _asked(server, "/token") == 2
    assert len({thread for _address, thread in net.dialled}) == 2


def test_a_databricks_sdk_with_the_thread_and_without_the_setting_is_refused(
    net: Net, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("databricks.sdk")
    from fluid_build.iac.providers import databricks_auth

    monkeypatch.setattr(databricks_auth, "_RENEW_IN_CALL", "no_such_setting")
    net.says("catalog.library.example", _PUBLIC)

    with pytest.raises(McpToolRefusal, match="upgrades databricks-sdk"):
        _unity(**_LOGIN)
    assert net.dialled == []


def test_a_renewed_databricks_token_is_not_fetched_inside(
    net: Net, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("databricks.sdk")
    net.says("catalog.library.example", _PUBLIC)
    net.says("login.library.example", _PUBLIC, _INTERNAL)
    _workspace(server, monkeypatch, first_page_takes=_RUN_OUT)

    with pytest.raises(McpToolRefusal, match="login.library.example"):
        _unity(**_LOGIN)

    assert _asked(server, "/token") == 1 and set(net.addresses) == {_PUBLIC}


@pytest.mark.parametrize("has_the_setting", [True, False])
def test_the_setting_is_asked_for_only_where_the_sdk_has_it(
    monkeypatch: pytest.MonkeyPatch, has_the_setting: bool
) -> None:
    import sys
    import types

    from fluid_build.iac.providers.databricks_auth import client_for_kwargs

    class Config:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

    if has_the_setting:
        Config.disable_async_token_refresh = None  # type: ignore[attr-defined]
    sdk, core = types.ModuleType("databricks.sdk"), types.ModuleType("databricks.sdk.core")
    sdk.WorkspaceClient = lambda **kwargs: kwargs  # type: ignore[attr-defined]
    core.Config = Config  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "databricks", types.ModuleType("databricks"))
    monkeypatch.setitem(sys.modules, "databricks.sdk", sdk)
    monkeypatch.setitem(sys.modules, "databricks.sdk.core", core)
    given = {"host": "http://catalog.library.example", "token": _TOKEN}

    theirs = client_for_kwargs(given, pinned=False, renew_in_call=True)
    own = client_for_kwargs(given, pinned=False)

    assert own == given
    if has_the_setting:
        assert theirs["config"].kwargs == {**given, "disable_async_token_refresh": True}
    else:
        assert theirs == given


# ---------------------------------------------------------------------------
# The DataHub SDK itself
# ---------------------------------------------------------------------------


def _datahub_server(server: Server) -> None:
    server.answers["/config"] = [
        {
            "models": {},
            "noCode": "true",
            "datahub": {"serverType": "prod"},
            "versions": {"acryldata/datahub": {"version": "v1.2.0", "commit": "0"}},
        }
    ]
    server.answers["/api/graphql"] = [
        {"data": {"scrollAcrossEntities": {"nextScrollId": None, "searchResults": []}}}
    ]


def test_the_datahub_sdk_connects_in_the_thread_of_the_call(
    net: Net, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATAHUB_TELEMETRY_ENABLED", "false")
    pytest.importorskip("datahub.ingestion.graph.client")
    net.says("catalog.library.example", _PUBLIC)
    _datahub_server(server)

    assert _datahub("http://catalog.library.example")["tables"] == []

    assert "/api/graphql" in [path for _host, path, _login in server.asked]
    assert set(net.dialled) == {(_PUBLIC, threading.current_thread().name)}


def test_the_datahub_sdk_does_not_follow_a_redirect_inside(
    net: Net, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATAHUB_TELEMETRY_ENABLED", "false")
    pytest.importorskip("datahub.ingestion.graph.client")
    net.says("catalog.library.example", _PUBLIC)
    _datahub_server(server)
    server.leads_to["/config"] = server.leads_to["/api/graphql"] = "http://10.20.30.40/"

    with pytest.raises(McpToolRefusal, match=_LIST):
        _datahub("http://catalog.library.example")

    assert set(net.addresses) == {_PUBLIC}
