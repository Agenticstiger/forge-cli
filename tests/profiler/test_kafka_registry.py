# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The schema of a framed record comes from the operator's registry, once, or the read is refused."""

from __future__ import annotations

import contextlib
import json
import socket
import ssl
import threading
import time

import pytest

from fluid_build.build_runners import _deployment_host_policy
from fluid_build.profiler import _kafka_registry
from fluid_build.profiler._kafka_registry import Schemas, refuse_header_id, split_frame
from fluid_build.profiler.sources import SourceError
from fluid_build.schema_registry import clients
from fluid_build.util import _proxy_choice, safe_http
from tests._loopback_tls_support import self_signed
from tests.profiler import _registry

pytestmark = pytest.mark.unit

ENDPOINT, KEY, SECRET = _kafka_registry.ENDPOINT, _kafka_registry.KEY, _kafka_registry.SECRET
WHERE = "kafka:gym.visits partition 0 offset 3"
RECORD = {"type": "record", "name": "Visit", "fields": [{"name": "id", "type": "long"}]}


@pytest.fixture(autouse=True)
def no_operator_registry(monkeypatch):
    for name in (ENDPOINT, KEY, SECRET, "SSL_CERT_FILE", "SSL_CERT_DIR"):
        monkeypatch.delenv(name, raising=False)
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)


#: The attempts the clock below leaves room for: at 0, 1, 3, 5, 7 and 9 seconds.
ATTEMPTS = 6


class _Clock:
    """The clock of the attempts: it moves by the pauses, and by what a test adds."""

    now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    found = _Clock()
    monkeypatch.setattr(_kafka_registry, "time", found)
    monkeypatch.setattr(_kafka_registry, "PAUSE_SECONDS", 1.0)
    monkeypatch.setattr(_kafka_registry, "ANSWER_SECONDS", 10.0)
    return found


@pytest.fixture
def attempts(monkeypatch, clock):
    """How often the registry was asked, whether or not it was reached."""
    real, made = clients.ConfluentRegistry.get_schema, []

    def counted(self, schema_id, **given):
        made.append(schema_id)
        return real(self, schema_id, max_bytes=given["max_bytes"], seconds=30)

    monkeypatch.setattr(clients.ConfluentRegistry, "get_schema", counted)
    return made


@pytest.fixture
def held(monkeypatch):
    with _registry.registry() as found:
        monkeypatch.setenv(ENDPOINT, found.url)
        yield found


def _refused(schema_id=7):
    with Schemas() as schemas, pytest.raises(SourceError) as refused:
        schemas.of(schema_id, WHERE)
    assert refused.value.__cause__ is None
    return str(refused.value)


# --- The frame ----------------------------------------------------------------------------------


def test_a_frame_is_a_zero_byte_and_four_bytes_of_id():
    assert split_frame(b"\x00\x00\x01\x00\x02data", WHERE) == (65538, b"data")
    assert split_frame(b"\x00\xff\xff\xff\xff", WHERE) == (4294967295, b"")
    for plain in (None, b"", b'{"id": 1}', b" {}", b"\x01\x00\x00\x00\x01"):
        assert split_frame(plain, WHERE) is None


@pytest.mark.parametrize("cut", [1, 4])
def test_a_frame_that_ends_before_its_id_is_refused(cut):
    with pytest.raises(SourceError, match="offset 3 starts with the zero byte .* ends before"):
        split_frame(b"\x00\x00\x00\x00\x07"[:cut], WHERE)


class _Headed:
    def __init__(self, headers):
        self._headers = headers

    def headers(self):
        if self._headers is ValueError:
            raise ValueError("TOLD")
        return self._headers


def test_an_id_in_a_header_is_not_supported_yet():
    others = [("__key_schema_id", b"\x01"), ("trace", None)]
    for headers in (None, [], others, ValueError):
        refuse_header_id(_Headed(headers), WHERE)
    with pytest.raises(SourceError, match="header __value_schema_id, which is not supported yet"):
        refuse_header_id(_Headed([*others, ("__value_schema_id", b"\x01")]), WHERE)


def test_headers_are_asked_for_with_a_methodcaller(monkeypatch):
    asked = []

    def methodcaller(name):
        asked.append(name)
        return lambda _message: None

    monkeypatch.setattr(_kafka_registry.operator, "methodcaller", methodcaller)
    refuse_header_id(object(), WHERE)
    assert asked == ["headers"]


def test_the_limits_are_the_documented_ones():
    assert _kafka_registry.MAX_SCHEMAS == 100
    assert _kafka_registry.MAX_ANSWER_BYTES == 1024 * 1024
    assert _kafka_registry.ANSWER_SECONDS == 30
    assert (_kafka_registry.PAUSE_SECONDS, _kafka_registry.LONGEST_PAUSE_SECONDS) == (0.2, 2)


# --- What is asked, and how often ---------------------------------------------------------------


def test_a_schema_is_asked_for_once_and_its_first_answer_kept(held):
    held.holds(7, RECORD)
    # a JSON record is not read by its schema, so what the schema refers to does not matter
    refers = [{"name": "a", "subject": "a", "version": 1}]
    empty = {"domainRules": []}
    held.holds(8, {"type": "object"}, schemaType="JSON", references=refers, ruleSet=empty)
    with Schemas() as schemas:
        first = schemas.of(7, WHERE)
        held.holds(7, "changed", schemaType="PROTOBUF")
        assert schemas.of(7, WHERE) is first
        assert (first.data_format, json.loads(first.schema)) == ("AVRO", RECORD)
        assert schemas.of(8, WHERE).data_format == "JSON"
    assert held.asked == [("/schemas/ids/7", None), ("/schemas/ids/8", None)]


def test_a_path_in_the_address_is_kept(held, monkeypatch):
    held.holds(7, RECORD)
    monkeypatch.setenv(ENDPOINT, held.url + "/apis/ccompat/v7/")
    with Schemas() as schemas:
        schemas.of(7, WHERE)
    assert held.asked == [("/apis/ccompat/v7/schemas/ids/7", None)]


def test_the_login_goes_to_the_registry_as_basic_authentication(held, monkeypatch):
    held.holds(7, RECORD)
    monkeypatch.setenv(KEY, "reader")
    monkeypatch.setenv(SECRET, "p:w")  # pragma: allowlist secret - made up
    with Schemas() as schemas:
        schemas.of(7, WHERE)
    assert held.asked[0][1] == "Basic cmVhZGVyOnA6dw=="  # pragma: allowlist secret - made up


def test_a_read_asks_for_a_hundred_schemas_and_no_more(held, monkeypatch):
    monkeypatch.setattr(_kafka_registry, "MAX_SCHEMAS", 3)
    for schema_id in range(1, 6):
        held.holds(schema_id, RECORD)
    with Schemas() as schemas:
        for schema_id in (1, 2, 3, 1):
            schemas.of(schema_id, WHERE)
        with pytest.raises(SourceError) as refused:
            schemas.of(4, WHERE)
    assert "more than the 3 that one read asks" in str(refused.value)
    assert "a smaller range in --offsets" in str(refused.value)
    assert len(held.asked) == 3
    with Schemas() as another_read:
        another_read.of(4, WHERE)


def test_a_registry_that_is_busy_for_a_moment_is_asked_again(held, clock):
    turns = iter([(503, {}, b"starting"), (429, {}, b'{"error_code": 42901}')])
    held.answers[7] = lambda: next(turns, (200, {}, json.dumps({"schema": "{}"}).encode()))
    with Schemas() as schemas:
        assert schemas.of(7, WHERE).schema == "{}"
    assert len(held.asked) == 3


def _answers(monkeypatch, *codes):
    """A registry whose attempts fail with *codes*, and then gives a schema."""
    given = iter(codes)

    def get_schema(self, schema_id, seconds, **_named):
        assert seconds == 10 - _kafka_registry.time.now  # what is left, not all of it again
        code = next(given, None)
        if code is not None:
            raise clients.RegistryError("TOLD", code=code)
        return clients.RegisteredSchema(schema_id, "AVRO", "{}", False, False)

    monkeypatch.setenv(ENDPOINT, "http://127.0.0.1:9")
    monkeypatch.setattr(clients.ConfluentRegistry, "get_schema", get_schema)


@pytest.mark.parametrize(
    "code", [clients.UNREACHABLE, clients.NO_HTTP, clients.PROXY, 429, 42901, 500, 50301]
)
def test_a_passing_failure_is_asked_again_until_the_time_is_over(monkeypatch, clock, code):
    _answers(monkeypatch, *[code] * 4)
    with Schemas() as schemas:
        assert schemas.of(7, WHERE).schema == "{}"
    assert clock.now == 1 + 2 + 2 + 2  # the pause doubles, up to its longest
    clock.now = 0.0
    _answers(monkeypatch, *[code] * 9)
    assert f"({code})" in _refused()


@pytest.mark.parametrize(
    "code",
    [clients.REFUSED_ADDRESS, clients.UNTRUSTED, clients.NO_TLS, clients.NO_SCHEMA]
    + [clients.TOO_LARGE, clients.TOO_SLOW, 302, 400, 401, 40101, 403, 404, 40403],
)
def test_a_refusal_is_said_at_once(monkeypatch, clock, code):
    _answers(monkeypatch, code)
    assert f"({code})" in _refused()
    assert clock.now == 0


def test_an_error_of_the_registry_is_said_though_the_last_attempt_ran_out_of_time(
    monkeypatch, clock
):
    monkeypatch.setattr(_kafka_registry, "PAUSE_SECONDS", 9.0)
    _answers(monkeypatch, 50001, clients.TOO_SLOW)
    message = _refused()
    assert "(50001)" in message and "too-slow" not in message


# --- What is refused ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "more, said",
    [
        ({"schemaType": "PROTOBUF"}, "is Protobuf: only Avro and JSON schemas are supported yet"),
        ({"schemaType": "THRIFT\x1b[2J"}, "is of another type: only Avro and JSON"),
        ({"references": [{"name": "a"}]}, "refers to other schemas: that is not supported yet"),
        ({"ruleSet": {"domainRules": [{"type": "ENCRYPT"}]}}, "carries rules (a ruleSet)"),
        ({"ruleSet": {"later": {"a": 1}}, "schemaType": "JSON"}, "carries rules (a ruleSet)"),
        ({"ruleSet": ["not", "read"]}, "carries rules (a ruleSet)"),
        ({"schemaType": 0}, "is of another type"),
        ({"schemaType": []}, "is of another type"),
        ({"schemaType": ""}, "is of another type"),
    ],
)
def test_a_schema_that_is_not_supported_yet_is_named_by_its_id(held, more, said):
    held.holds(7, "SCHEMA-TEXT", **more)
    message = _refused()
    assert f"{WHERE} was written with schema id 7, which" in message and said in message
    assert "SCHEMA-TEXT" not in message and "\x1b" not in message and "THRIFT" not in message


@pytest.mark.parametrize(
    "status, body, headers, said",
    [
        (404, {"error_code": 40403, "message": "TOLD"}, {}, "has no schema with this id (40403)"),
        (404, b"TOLD", {}, "has no such page: check the address and the path in it"),
        (404, {"error_code": 404, "message": "HTTP 404 Not Found"}, {}, "has no such page"),
        (401, b"TOLD", {}, "wants a login: set SCHEMA_REGISTRY_API_KEY and"),
        (403, {"error_code": 40301, "message": "TOLD"}, {}, "wants a login"),
        (400, {"error_code": "TOLD"}, {}, "gave no schema (400)"),
        (400, {"error_code": True}, {}, "gave no schema (400)"),
        (400, {"error_code": -7}, {}, "gave no schema (400)"),
        (
            302,
            b"TOLD",
            {"Location": "http://127.0.0.1:9/TOLD"},
            "sends on to another address, which is not followed",
        ),
        (200, b"<html>TOLD", {}, "gave no schema: check the address and the path in it"),
        (200, b"[" * 100_000, {}, "gave no schema: check the address"),
        (200, ["TOLD"], {}, "gave no schema: check the address"),
        (200, {"schema": {"TOLD": 1}}, {}, "gave no schema: check the address"),
        (500, {"error_code": 50001, "message": "TOLD"}, {}, "gave no schema (50001)"),
    ],
)
def test_a_registry_that_gives_no_schema_is_refused_by_its_code_alone(
    held, attempts, status, body, headers, said
):
    held.answers_with(7, status, body, **headers)
    message = _refused()
    assert f"{WHERE} was written with schema id 7: " in message and said in message
    assert "TOLD" not in message and "127.0.0.1" not in message
    assert len(attempts) == len(held.asked) == (ATTEMPTS if status == 500 else 1)
    assert ENDPOINT in message or KEY in message


def test_a_login_that_is_not_accepted_is_said_without_it(held, monkeypatch):
    monkeypatch.setenv(KEY, "reader")
    monkeypatch.setenv(SECRET, "hunter2")  # pragma: allowlist secret - made up
    held.answers_with(7, 401, {"error_code": 40101})
    message = _refused()
    assert f"does not accept {KEY} and {SECRET} for it (40101)" in message
    assert "reader" not in message and "hunter2" not in message


def test_an_answer_is_cut_off_at_its_largest_size(held, monkeypatch):
    held.holds(7, RECORD)
    size = len(held.answers[7]()[2])
    monkeypatch.setattr(_kafka_registry, "MAX_ANSWER_BYTES", size)
    with Schemas() as schemas:
        schemas.of(7, WHERE)
    monkeypatch.setattr(_kafka_registry, "MAX_ANSWER_BYTES", size - 1)
    assert "(too-large)" in _refused()


def test_a_packed_answer_is_not_unpacked(held):
    import gzip

    packed = gzip.compress(b"[" + b" " * 50_000_000 + b"]")
    held.answers_with(7, 200, packed, **{"Content-Encoding": "gzip"})
    assert "gave no schema" in _refused()


@pytest.mark.parametrize("part", ["body", "head"])
def test_an_answer_that_comes_too_slowly_is_given_up(held, monkeypatch, part):
    monkeypatch.setattr(_kafka_registry, "ANSWER_SECONDS", 1.0)
    held.holds(7, RECORD)
    held.pause, held.slow = 0.05, part  # each byte comes long before the client's own timeout
    started = time.monotonic()
    assert "did not end its answer in time (too-slow)" in _refused()
    assert time.monotonic() - started < 4


def test_a_registry_that_is_not_there_is_named_by_its_variable(monkeypatch, attempts):
    with _registry.registry() as gone:
        pass
    monkeypatch.setenv(ENDPOINT, gone.url)
    message = _refused()
    assert f"the registry that {ENDPOINT} names does not answer: check the address" in message
    assert len(attempts) == ATTEMPTS
    assert "127.0.0.1" not in message


# --- The operator's address and login -----------------------------------------------------------


@pytest.mark.parametrize(
    "address, said",
    [
        (None, "was written through a schema registry: set SCHEMA_REGISTRY_REST_ENDPOINT"),
        ("ftp://told.example", "must start with https:// or http://"),
        ("https://", "names no host"),
        ("http://169.254.169.254", "names a link-local or cloud metadata address"),
        ("https://told.example:port", "is not an address a registry can be asked at"),
        (
            "https://user:told@registry.example",  # pragma: allowlist secret - made up
            "is an address alone, without a login",
        ),
        ("https://registry.example/?told=1", "is an address alone, without a login"),
        ("https://registry.example/#told", "is an address alone, without a login"),
    ],
)
def test_an_address_that_is_not_a_registrys_is_refused_unread(monkeypatch, address, said):
    if address:
        monkeypatch.setenv(ENDPOINT, address)
    message = _refused()
    assert said in message and "told" not in message


@pytest.fixture
def leads_to_metadata(monkeypatch):
    answers = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 0))]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_args, **_named: answers)
    monkeypatch.setenv(ENDPOINT, "https://registry.example")


def test_a_public_registry_the_operator_names_is_asked_without_an_allowlist_entry(
    monkeypatch, attempts
):
    monkeypatch.delenv("FLUID_ACQUISITION_DEPLOYMENT_HOST_ALLOWLIST", raising=False)
    answers = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_args, **_named: answers)
    asked = []

    def connect(address, *_args, **_named):  # nothing leaves this machine
        asked.append(address)
        raise OSError("no network in a test")

    monkeypatch.setattr(socket, "create_connection", connect)
    monkeypatch.setenv(ENDPOINT, "https://registry.example")
    assert "(unreachable)" in _refused()
    assert set(asked) == {("93.184.216.34", 443)} and len(asked) == len(attempts)


def test_a_name_that_leads_to_a_metadata_address_is_refused(leads_to_metadata):
    assert "link-local or cloud metadata address" in _refused()


def test_the_address_a_request_goes_to_is_judged_too(leads_to_metadata, monkeypatch):
    # as when the name led elsewhere while the address was first checked
    monkeypatch.setattr(_deployment_host_policy, "host_verdict", lambda *_a, **_n: None)
    asked = []
    monkeypatch.setattr(socket.socket, "connect", lambda *given: asked.append(given))
    assert "leads to an address where no registry is (refused-address)" in _refused()
    assert asked == []


def test_a_refusal_of_the_safe_client_is_not_told_as_an_outage(held, monkeypatch):
    def refuse(*_args, **_named):
        raise safe_http.UnsafeURLError("TOLD")

    monkeypatch.setattr(safe_http, "assert_safe_url", refuse)
    message = _refused()
    assert "(refused-address)" in message and "TOLD" not in message


def test_a_name_that_does_not_resolve_is_an_outage(monkeypatch, attempts):
    def unknown(*_args, **_named):
        raise socket.gaierror(socket.EAI_NONAME, "TOLD")

    monkeypatch.setattr(socket, "getaddrinfo", unknown)
    monkeypatch.setenv(ENDPOINT, "https://registry.example")
    message = _refused()
    assert "does not answer: check" in message and "(unreachable)" in message
    assert "TOLD" not in message
    assert len(attempts) == ATTEMPTS


def test_a_login_for_this_machine_does_not_go_to_a_proxy(held, monkeypatch):
    held.holds(7, RECORD)
    with _registry.registry() as proxy:
        for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY"):
            monkeypatch.setenv(name, proxy.url)
        monkeypatch.setenv(KEY, "reader")
        monkeypatch.setenv(SECRET, "hunter2")  # pragma: allowlist secret - made up
        with Schemas() as schemas:
            schemas.of(7, WHERE)
        assert proxy.asked == [] and len(held.asked) == 1


@pytest.mark.parametrize("only", [KEY, SECRET])
def test_half_a_login_is_refused(held, monkeypatch, only):
    monkeypatch.setenv(only, "told")
    message = _refused()
    assert "go together: one of them is not set" in message and "told" not in message
    assert held.asked == []


def test_a_login_is_not_sent_in_plain_text(monkeypatch):
    monkeypatch.setenv(ENDPOINT, "http://registry.example")
    monkeypatch.setenv(KEY, "reader")
    monkeypatch.setenv(SECRET, "hunter2")  # pragma: allowlist secret - made up
    assert f"{ENDPOINT} must start with https:// when {KEY} is set" in _refused()


def test_a_colon_in_the_key_is_refused(held, monkeypatch):
    monkeypatch.setenv(KEY, "a:b")
    monkeypatch.setenv(SECRET, "c")
    assert f"{KEY} holds a colon" in _refused()


# --- A registry with a certificate of a private authority ---------------------------------------


@pytest.fixture
def certificate(tmp_path):
    """A certificate for 127.0.0.1 that no public authority signed: its file, and its context."""
    pytest.importorskip("cryptography")
    public, private = self_signed(tmp_path)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(public, private)
    return public, context


@pytest.mark.parametrize("listed", ["registry.example", "127.0.0.1"])
def test_a_registry_past_a_proxy_is_read_once_no_proxy_lists_it(
    tmp_path, attempts, monkeypatch, listed
):
    """By its name, or by its address."""
    pytest.importorskip("cryptography")
    public, private = self_signed(tmp_path, "registry.example")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(public, private)
    monkeypatch.setenv("SSL_CERT_FILE", str(public))
    local = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0))]
    real = socket.getaddrinfo
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, *more, **named: (
            local if host == "registry.example" else real(host, *more, **named)
        ),
    )
    # The registry is on this machine, which no proxy is asked for: here it counts as another.
    monkeypatch.setattr(_proxy_choice, "_is_this_machine", lambda _address: False)
    with _registry.registry(tls=context) as held, _registry.registry() as proxy:
        held.holds(7, RECORD)
        monkeypatch.setenv(ENDPOINT, held.url.replace("127.0.0.1", "registry.example"))
        for name in ("HTTPS_PROXY", "https_proxy"):
            monkeypatch.setenv(name, proxy.url)  # it knows no CONNECT
        message = _refused()
        assert "did not pass the request on" in message and "(proxy)" in message
        assert "name the registry's host in NO_PROXY" in message
        assert "registry.example" not in message and held.asked == []
        for name in ("NO_PROXY", "no_proxy"):
            monkeypatch.setenv(name, listed)
        with Schemas() as schemas:
            assert schemas.of(7, WHERE).schema_id == 7
    assert proxy.asked == []


def test_a_registry_without_tls_is_told_from_one_that_is_not_there(held, attempts, monkeypatch):
    monkeypatch.setenv(ENDPOINT, held.url.replace("http:", "https:"))
    assert "check that it speaks https" in _refused()
    assert len(attempts) == 1


def test_a_connection_that_ends_in_the_handshake_is_asked_again(attempts, monkeypatch):
    with socket.create_server(("127.0.0.1", 0)) as server:

        def hang_up():
            with contextlib.suppress(OSError):  # the test ends by closing the server
                while True:
                    asked, _ = server.accept()
                    with asked:
                        asked.recv(4096)

        threading.Thread(target=hang_up, daemon=True).start()
        monkeypatch.setenv(ENDPOINT, f"https://127.0.0.1:{server.getsockname()[1]}")
        assert "(unreachable)" in _refused()
    assert len(attempts) == ATTEMPTS


def test_plain_http_to_a_registry_with_tls_names_the_scheme(certificate, attempts, monkeypatch):
    with _registry.registry(tls=certificate[1]) as held:
        monkeypatch.setenv(ENDPOINT, held.url.replace("https:", "http:"))
        # what comes back is TLS's own answer or a closed connection, as the server has it
        assert "https:// or http:// in it" in _refused()


def test_an_answer_that_is_not_http_names_the_scheme(attempts, monkeypatch):
    with socket.create_server(("127.0.0.1", 0)) as server:

        def answer():
            with contextlib.suppress(OSError):  # the test ends by closing the server
                while True:
                    asked, _ = server.accept()
                    with asked:
                        asked.recv(4096)
                        asked.sendall(b"\x15\x03\x01\x00\x02\x02\x46")  # an alert of TLS

        threading.Thread(target=answer, daemon=True).start()
        monkeypatch.setenv(ENDPOINT, f"http://127.0.0.1:{server.getsockname()[1]}")
        assert "did not answer with HTTP: check https:// or http:// in it (no-http)" in _refused()


def test_a_registry_that_asks_for_a_client_certificate_is_named(certificate, attempts, monkeypatch):
    public, context = certificate
    context.verify_mode = ssl.CERT_REQUIRED
    context.load_verify_locations(public)
    with _registry.registry(tls=context) as held:
        monkeypatch.setenv(ENDPOINT, held.url)
        monkeypatch.setenv("SSL_CERT_FILE", str(public))
        assert "it asks for no client certificate, which is not supported yet" in _refused()
    assert len(attempts) == 1


def test_a_private_authority_is_trusted_through_ssl_cert_file(certificate, attempts, monkeypatch):
    public, context = certificate
    with _registry.registry(tls=context) as held:
        held.holds(7, RECORD)
        monkeypatch.setenv(ENDPOINT, held.url)
        assert "is not trusted, or SSL_CERT_FILE could not be read" in _refused()
        assert len(attempts) == 1 and held.asked == []
        monkeypatch.setenv("SSL_CERT_FILE", str(public) + ".gone")
        assert "SSL_CERT_FILE could not be read" in _refused()
        monkeypatch.setenv("SSL_CERT_FILE", str(public))
        with Schemas() as schemas:
            assert schemas.of(7, WHERE).schema_id == 7
