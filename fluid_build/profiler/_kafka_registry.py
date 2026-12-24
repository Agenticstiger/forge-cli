# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The schema of a record that was written through a schema registry, for the profiler.

Such a value starts with a frame, Confluent's wire format: a zero byte, which no JSON text starts
with, and the id of the schema its writer used, as four bytes. The schema is asked from the
registry the operator names in ``SCHEMA_REGISTRY_REST_ENDPOINT``, once for each id of a read, and
the first answer is kept for the whole read. A contract, a request, ``--source`` and a record name
no registry, and nothing is asked before the first framed record comes.

The schema of a JSON record is looked at for its type and for rules: the record is read as plain
JSON and not checked against it.

Not supported yet, and said so by name: Protobuf, an Avro schema that refers to others (it needs
more calls and more input), a schema with rules (they can encrypt fields and name a key service
to call), and an Avro value whose id stands in a record's header.

No message holds the registry's address, a login, a schema's text or anything the registry
answered but its error code. (The debug log of the HTTP client names the address.)
"""

from __future__ import annotations

import operator
import os
import time
from typing import Any, Dict, Mapping, NoReturn, Optional, Tuple, Union
from urllib.parse import urlsplit

from fluid_build.profiler.sources import SourceError
from fluid_build.schema_registry import clients
from fluid_build.schema_registry.clients import ConfluentRegistry, RegisteredSchema, RegistryError
from fluid_build.schema_registry.policy import TOFU_REGISTRY_ENDPOINT_ENV as ENDPOINT
from fluid_build.schema_registry.policy import TOFU_REGISTRY_KEY_ENV as KEY
from fluid_build.schema_registry.policy import TOFU_REGISTRY_SECRET_ENV as SECRET

__all__ = ["Schemas", "refuse_header_id", "split_frame"]

#: The header that holds a schema's id in the other form of the frame.
ID_HEADER = "__value_schema_id"

#: The bytes before the data: the zero byte and the id.
FRAME_BYTES = 5

#: The most schemas one read asks for, and the largest answer read for one, in bytes.
MAX_SCHEMAS = 100
MAX_ANSWER_BYTES = 1024 * 1024

#: How long the registry is given to answer for one id, how long one attempt waits, and the first
#: and the longest pause before it is asked again, in seconds. Each pause is twice the last. The
#: check of the address comes before, and takes as long as the system's lookup of its name.
ANSWER_SECONDS = 30.0
ATTEMPT_SECONDS = 5.0
PAUSE_SECONDS = 0.2
LONGEST_PAUSE_SECONDS = 2.0


def split_frame(value: Optional[bytes], where: str) -> Optional[Tuple[int, bytes]]:
    """The schema id and the data of a framed *value*; ``None`` for a value without a frame."""
    if not value or value[0] != 0:
        return None
    if len(value) < FRAME_BYTES:
        raise SourceError(
            f"{where} starts with the zero byte of a schema registry's frame and ends before the "
            "schema id"
        )
    return int.from_bytes(value[1:FRAME_BYTES], "big"), value[FRAME_BYTES:]


def refuse_header_id(message: Any, where: str) -> None:
    """Refuse a record whose schema id stands in its headers.

    Asked for the first record of each schema id, and for a value that is no JSON object: a value
    whose id is in a header has no frame, though its first bytes may look like one. A JSON object
    is read as it is, whatever its headers say. Asked at most once for each message.
    """
    try:
        # kept as a methodcaller, which a test holds to
        headers = operator.methodcaller("headers")(message) or ()
    except Exception:  # noqa: BLE001 - headers the client can't give: the value has to do
        return
    if any(name == ID_HEADER for name, _ in headers):
        raise SourceError(
            f"{where} names its schema in the record header {ID_HEADER}, which is not supported "
            "yet: only an id at the start of the value is"
        ) from None


class Schemas:
    """The schemas of one read, each asked for once."""

    def __init__(self) -> None:
        self._registry: Optional[ConfluentRegistry] = None
        self._has_login = False
        self._held: Dict[int, RegisteredSchema] = {}

    def __enter__(self) -> "Schemas":
        return self

    def __exit__(self, *_exc: object) -> None:
        if self._registry is not None:
            self._registry.close()

    def has(self, schema_id: int) -> bool:
        """Whether the schema under *schema_id* was asked for already."""
        return schema_id in self._held

    def of(self, schema_id: int, where: str) -> RegisteredSchema:
        """The schema under *schema_id*; *where* names the record that asks for it first."""
        if schema_id not in self._held:
            if len(self._held) >= MAX_SCHEMAS:
                raise SourceError(
                    f"{where} names one schema more than the {MAX_SCHEMAS} that one read asks the "
                    "registry for: read fewer records with a smaller range in --offsets"
                )
            self._held[schema_id] = _supported(self._asked(schema_id, where), where)
        return self._held[schema_id]

    def _asked(self, schema_id: int, where: str) -> RegisteredSchema:
        """What the registry answers, asked again while it cannot answer for the moment."""
        if self._registry is None:
            self._registry, self._has_login = _open(os.environ, where)
        until = time.monotonic() + ANSWER_SECONDS
        told: Optional[Union[int, str]] = None
        pause = PAUSE_SECONDS
        while True:
            try:
                return self._registry.get_schema(
                    schema_id,
                    max_bytes=MAX_ANSWER_BYTES,
                    seconds=max(until - time.monotonic(), 0.0),
                )
            except RegistryError as exc:
                # what cut the last attempt short says less than the answer before it
                code = told = told if told and exc.code == clients.TOO_SLOW else exc.code
            if not _is_passing(code) or time.monotonic() + pause >= until:
                self._refuse(schema_id, where, code)
            time.sleep(pause)
            pause = min(2 * pause, LONGEST_PAUSE_SECONDS)

    def _refuse(self, schema_id: int, where: str, code: Optional[Union[int, str]]) -> NoReturn:
        status = _status(code)
        if status in (401, 403):
            why = (
                f"the registry does not accept {KEY} and {SECRET} for it"
                if self._has_login
                else f"the registry wants a login: set {KEY} and {SECRET}"
            )
        elif code == 40403:
            why = f"the registry that {ENDPOINT} names has no schema with this id"
        elif status == 404:
            why = (
                f"what answers at {ENDPOINT} has no such page: check the address and the path in "
                "it, or the registry has no schema with this id"
            )
        elif 300 <= status < 400:
            why = (
                f"what answers at {ENDPOINT} sends on to another address, which is not followed: "
                "set the registry's own"
            )
        else:
            why = _MEANING.get(str(code), f"the registry that {ENDPOINT} names gave no schema")
        raise SourceError(f"{where} was written with schema id {schema_id}: {why} ({code})")


def _status(code: Optional[Union[int, str]]) -> int:
    """The HTTP status in a registry's *code*: 40403 is a 404 of its own kind."""
    return int(str(code)[:3]) if isinstance(code, int) else 0


def _is_passing(code: Optional[Union[int, str]]) -> bool:
    return (
        code in (clients.UNREACHABLE, clients.NO_HTTP, clients.PROXY)
        or _status(code) == 429
        or _status(code) >= 500
    )


def _supported(schema: RegisteredSchema, where: str) -> RegisteredSchema:
    named = f"{where} was written with schema id {schema.schema_id}, which"
    if schema.data_format not in ("AVRO", "JSON"):
        kind = "Protobuf" if schema.data_format == "PROTOBUF" else "of another type"
        raise SourceError(f"{named} is {kind}: only Avro and JSON schemas are supported yet")
    if schema.has_rules:
        raise SourceError(f"{named} carries rules (a ruleSet): that is not supported yet")
    if schema.has_references and schema.data_format == "AVRO":  # JSON is not read by its schema
        raise SourceError(f"{named} refers to other schemas: that is not supported yet")
    return schema


def _open(environ: Mapping[str, str], where: str) -> Tuple[ConfluentRegistry, bool]:
    """The client of the registry *environ* names, and whether it has a login."""
    from fluid_build.build_runners._deployment_host_policy import host_verdict
    from fluid_build.secrets.policy import is_loopback

    url = str(environ.get(ENDPOINT) or "").strip()
    if not url:
        raise SourceError(
            f"{where} was written through a schema registry: set {ENDPOINT} to its address"
        )
    refused = host_verdict(url, operator_supplied=True)
    if refused is not None:
        raise SourceError(f"{ENDPOINT} {_ADDRESS.get(refused.code, _ADDRESS_NOT_READ)}")
    parts = urlsplit(url)
    try:
        parts.port  # noqa: B018 - reading it is what checks it
    except ValueError:
        raise SourceError(f"{ENDPOINT} {_ADDRESS_NOT_READ}") from None
    if "@" in parts.netloc or parts.query or parts.fragment:
        raise SourceError(
            f"{ENDPOINT} is an address alone, without a login, a query or a fragment: a login "
            f"goes in {KEY} and {SECRET}"
        )
    login = _login(environ)
    if login is not None and parts.scheme.lower() != "https" and not is_loopback(parts.hostname):
        raise SourceError(
            f"{ENDPOINT} must start with https:// when {KEY} is set: the login would be sent in "
            "plain text"
        )
    registry = ConfluentRegistry(
        url, timeout=ATTEMPT_SECONDS, credential=login, operator_supplied=True
    )
    return registry, login is not None


def _login(environ: Mapping[str, str]) -> Optional[str]:
    key, secret = environ.get(KEY), environ.get(SECRET)
    if bool(key) != bool(secret):
        raise SourceError(f"{KEY} and {SECRET} go together: one of them is not set")
    if key and ":" in key:
        raise SourceError(f"{KEY} holds a colon, which a login's name cannot")
    return f"{key}:{secret}" if key else None


_ADDRESS_NOT_READ = "is not an address a registry can be asked at"

#: What is wrong with the operator's address, by the host policy's code.
_ADDRESS = {
    "scheme": "must start with https:// or http://",
    "no-host": "names no host",
    "link-local": "names a link-local or cloud metadata address, where no registry is",
}

_NO_PROXY = (
    "An https registry can't be read through a proxy yet: if one is set and the registry can be "
    "reached without it, name the registry's IP address in NO_PROXY (its name has no effect there)"
)

#: What a code of the client means here; the code itself is always shown too.
_MEANING = {
    clients.REFUSED_ADDRESS: f"{ENDPOINT} leads to an address where no registry is",
    clients.UNTRUSTED: (
        f"the certificate of the registry that {ENDPOINT} names is not trusted, or SSL_CERT_FILE "
        "could not be read: it names a file with the certificate of the authority that signed the "
        f"registry's. {_NO_PROXY}"
    ),
    clients.PROXY: f"the proxy of the environment did not pass the request on. {_NO_PROXY}",
    clients.NO_TLS: (
        f"no TLS connection to the registry that {ENDPOINT} names: check that it speaks https, and "
        "that it asks for no client certificate, which is not supported yet"
    ),
    clients.NO_HTTP: (
        f"the registry that {ENDPOINT} names did not answer with HTTP: check https:// or http:// "
        "in it"
    ),
    clients.UNREACHABLE: (
        f"the registry that {ENDPOINT} names does not answer: check the address, and https:// or "
        f"http:// in it. {_NO_PROXY}"
    ),
    clients.TOO_LARGE: (
        f"what the registry that {ENDPOINT} names answered has more than {MAX_ANSWER_BYTES} bytes"
    ),
    clients.TOO_SLOW: f"the registry that {ENDPOINT} names did not end its answer in time",
    clients.NO_SCHEMA: (
        f"what answers at {ENDPOINT} gave no schema: check the address and the path in it"
    ),
}
