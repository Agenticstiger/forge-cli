# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Read-only registry clients: the Confluent REST API and the Glue Schema Registry.

Both read; neither registers. Registration is OpenTofu's (``iac/providers/``).

* :class:`ConfluentRegistry` speaks the Confluent Schema Registry v1 REST API, which
  Confluent Platform and Cloud, Karapace, Redpanda and Apicurio's ccompat endpoint all
  serve. It goes through ``safe_httpx_client`` (SSRF guard, DNS pinning, no redirects)
  plus the deployment host policy's request guard, which judges the address each
  request is pinned to. ``httpx`` is imported on first use.
* :class:`GlueRegistry` calls ``glue:GetSchemaVersion`` through boto3, imported on
  first use from the ``[aws]`` extra. It authenticates as the caller's IAM identity.

Errors are :class:`RegistryError`, which quotes the registry's own message, but for
:meth:`ConfluentRegistry.get_schema`: its errors have a code alone.
"""

from __future__ import annotations

import json
import re
import ssl
import threading
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple, Union
from urllib.parse import quote, urlsplit

from fluid_build._errors import spell

_ACCEPT = "application/vnd.schemaregistry.v1+json"
_MESSAGE_LIMIT = 500


_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


class RegistryError(Exception):
    """A registry request failed. ``code`` is the registry's error code, when it gave one.

    The message quotes the registry, so control characters (a terminal escape in an
    error body) are replaced before it is printed anywhere.
    """

    def __init__(self, message: str, *, code: Optional[Union[int, str]] = None) -> None:
        super().__init__(_CONTROL.sub("?", message))
        self.code = code


@dataclass(frozen=True)
class SubjectVersion:
    """One version of a subject: its number, schema type and schema text."""

    subject: str
    version: int
    data_format: str  # AVRO | JSON | PROTOBUF
    schema: str
    schema_id: Optional[str] = None


@dataclass(frozen=True)
class RegisteredSchema:
    """The schema a registry holds under one id, as a record's frame names it."""

    schema_id: int
    data_format: str  # AVRO | JSON | PROTOBUF
    schema: str
    has_references: bool
    has_rules: bool


#: The codes of :meth:`ConfluentRegistry.get_schema` for a failure the registry gave no code for.
REFUSED_ADDRESS = "refused-address"
UNTRUSTED = "untrusted-certificate"
NO_TLS = "no-tls"
NO_HTTP = "no-http"
PROXY = "proxy"
UNREACHABLE = "unreachable"
TOO_LARGE = "too-large"
TOO_SLOW = "too-slow"
NO_SCHEMA = "no-schema"


def _segment(text: Union[str, int]) -> str:
    return quote(str(text), safe="")


def _failure_code(failure: BaseException) -> str:
    """The code of a request that brought no answer: a refusal is never told as an outage."""
    import httpx

    from fluid_build._errors import FluidUserError
    from fluid_build.util.safe_http import UnsafeURLError

    if isinstance(failure, FluidUserError):  # the host policy, on the pinned address
        return REFUSED_ADDRESS
    if isinstance(failure, UnsafeURLError):  # a name that does not resolve may do so in a moment
        return UNREACHABLE if isinstance(failure.__cause__, OSError) else REFUSED_ADDRESS
    if isinstance(failure, OSError):  # httpx's own errors are none: SSL_CERT_FILE was not read
        return UNTRUSTED
    cause: Optional[BaseException] = failure
    while cause is not None:
        if isinstance(cause, ssl.SSLCertVerificationError):
            return UNTRUSTED
        if isinstance(cause, ssl.SSLError) and not isinstance(cause, ssl.SSLEOFError):
            return NO_TLS  # an end in the middle of it may be a registry that restarts
        cause = cause.__cause__ or cause.__context__
    if isinstance(failure, httpx.ProxyError):
        return PROXY
    return NO_HTTP if isinstance(failure, httpx.RemoteProtocolError) else UNREACHABLE


def _within(seconds: float, ask: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
    """What *ask* gives, or a :data:`TOO_SLOW` error after *seconds*.

    A client's own timeout is for one read of the socket: an answer that comes a byte at a time
    never meets it, and a name lookup has none. So *ask* runs beside, on a daemon thread, which
    holds up neither this call nor the end of the process.
    """
    answer: "Future[Dict[str, Any]]" = Future()

    def run() -> None:
        try:
            answer.set_result(ask())
        except BaseException as exc:  # noqa: BLE001 - handed to the caller
            answer.set_exception(exc)

    threading.Thread(target=run, name="schema-registry", daemon=True).start()
    try:
        return answer.result(timeout=seconds)
    except FutureTimeout:
        raise RegistryError("the registry's answer took too long", code=TOO_SLOW) from None


class ConfluentRegistry:
    """A Confluent-API registry at ``url``.

    ``credential`` is the resolved ``user:password`` (an API key and secret), sent as
    HTTP Basic auth, the way Confluent's own clients send ``basic.auth.user.info``.
    ``fluid apply`` passes one after the secrets policy cleared the host
    (``verify.py::verify_at_apply``), and ``fluid profile`` passes the operator's own to the
    registry the operator named; the client then refuses a non-https URL, except on loopback.

    ``operator_supplied`` says that the operator's environment named ``url``, not a contract:
    the host needs no allowlist entry then, and a metadata address stays refused.
    """

    def __init__(
        self,
        url: str,
        *,
        timeout: float = 10.0,
        credential: Optional[str] = None,
        operator_supplied: bool = False,
    ) -> None:
        self.url = url
        self.timeout = timeout
        self._credential = credential
        self._operator_supplied = operator_supplied
        self._client: Any = None

    def _http(self) -> Any:
        if self._client is None:
            from fluid_build.build_runners._deployment_host_policy import request_guard
            from fluid_build.secrets.policy import is_loopback
            from fluid_build.util.safe_http import safe_httpx_client

            headers = {"Accept": _ACCEPT}
            if self._credential is not None:
                import base64

                token = base64.b64encode(self._credential.encode()).decode()
                headers["Authorization"] = f"Basic {token}"
            host = urlsplit(self.url).hostname
            guard = request_guard(
                self.url, engine="schema registry", operator_supplied=self._operator_supplied
            )
            more: Dict[str, Any] = {}
            if (
                self._operator_supplied
                and self.url.lower().startswith("http:")
                and is_loopback(host)
            ):
                # nothing for this machine goes by way of a proxy, a login in plain text least of all
                more["trust_env"] = False
            self._client = safe_httpx_client(
                base_url=self.url.rstrip("/") + "/",
                allow_private=True,
                require_https=self._credential is not None and not is_loopback(host),
                timeout=self.timeout,
                headers=headers,
                event_hooks={"request": [guard]},
                **more,
            )
        return self._client

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def __enter__(self) -> "ConfluentRegistry":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def _call(self, method: str, path: str, **kwargs: Any) -> Any:
        from fluid_build._errors import FluidUserError

        try:
            response = self._http().request(method, path, **kwargs)
        except FluidUserError as exc:  # the host policy refused the pinned address
            raise RegistryError(f"{spell(exc.what)}: {spell(exc.why)}") from None
        except Exception as exc:  # noqa: BLE001 - httpx, DNS and SSRF errors alike
            raise RegistryError(
                f"{self.url} could not be reached ({type(exc).__name__}: {exc})"
            ) from None
        if response.status_code >= 400:
            code: Optional[Union[int, str]] = response.status_code
            message = response.text
            try:
                body = response.json()
                code = body.get("error_code", code)
                message = str(body.get("message", message))
            except (ValueError, AttributeError):
                pass  # no JSON error body: the status and raw text above stand
            raise RegistryError(
                f"HTTP {response.status_code} ({code}): {message[:_MESSAGE_LIMIT]}", code=code
            )
        try:
            body = response.json()
        except ValueError:
            raise RegistryError(f"{self.url} answered {path} with no JSON") from None
        if not isinstance(body, (dict, list)):
            raise RegistryError(f"{self.url} answered {path} with JSON that is no object")
        return body

    def _object(self, method: str, path: str, **kwargs: Any) -> Dict[str, Any]:
        body = self._call(method, path, **kwargs)
        if not isinstance(body, dict):
            raise RegistryError(f"{self.url} answered {path} with JSON that is no object")
        return body

    def get_version(self, subject: str, version: Union[str, int] = "latest") -> SubjectVersion:
        """``GET /subjects/{subject}/versions/{version}``."""
        body = self._object("GET", f"subjects/{_segment(subject)}/versions/{_segment(version)}")
        return SubjectVersion(
            subject=str(body.get("subject", subject)),
            version=int(body["version"]),
            data_format=str(body.get("schemaType") or "AVRO"),
            schema=str(body["schema"]),
            schema_id=str(body.get("id")) if body.get("id") is not None else None,
        )

    def get_schema(self, schema_id: int, *, max_bytes: int, seconds: float) -> RegisteredSchema:
        """``GET /schemas/ids/{id}``: the schema a record's frame names.

        The answer is asked for uncompressed, cut off past ``max_bytes`` while it is read, and
        given up on after ``seconds``. Every :class:`RegistryError` it raises has a ``code``: the
        registry's own, the HTTP status, or one of the codes named beside this class.
        """
        path = f"schemas/ids/{int(schema_id)}"
        try:
            body = _within(seconds, lambda: self._capped(path, max_bytes))
        except RegistryError as exc:
            # closes what is open; a thread still in a name lookup may send its one request yet
            if exc.code == TOO_SLOW:
                self.close()
            raise
        schema, kind = body.get("schema"), body.get("schemaType")
        if not isinstance(schema, str):
            raise RegistryError("the registry's answer holds no schema", code=NO_SCHEMA)
        rules = body.get("ruleSet")
        return RegisteredSchema(
            schema_id=int(schema_id),
            # a registry leaves the type out for Avro; anything but a text is no type
            data_format="AVRO" if kind is None else kind if isinstance(kind, str) else "",
            schema=schema,
            has_references=bool(body.get("references")),
            # {"domainRules": []} holds none; anything but an object is not understood, so it counts
            has_rules=any(rules.values()) if isinstance(rules, dict) else bool(rules),
        )

    def _capped(self, path: str, max_bytes: int) -> Dict[str, Any]:
        """The JSON object at ``path``, of at most ``max_bytes``."""
        held = bytearray()
        try:
            with self._http().stream(
                "GET", path, headers={"Accept-Encoding": "identity"}
            ) as response:
                for chunk in response.iter_raw():
                    held += chunk
                    if len(held) > max_bytes:
                        raise RegistryError("the registry's answer is too large", code=TOO_LARGE)
        except RegistryError:
            raise
        except Exception as exc:  # noqa: BLE001 - httpx, DNS, TLS and policy errors alike
            raise RegistryError(
                f"the registry could not be asked ({type(exc).__name__})", code=_failure_code(exc)
            ) from None
        try:
            body = json.loads(held)
        except (ValueError, RecursionError):
            body = None
        if response.status_code != 200:  # a redirect is not followed, so it is no answer either
            code = body.get("error_code") if isinstance(body, dict) else None
            raise RegistryError(
                f"the registry answered with HTTP {response.status_code}",
                # its codes are a status, or one with two more digits (40403); no other number is one
                code=code if type(code) is int and 400 <= code <= 59999 else response.status_code,
            )
        if not isinstance(body, dict):
            raise RegistryError("the registry's answer is no JSON object", code=NO_SCHEMA)
        return body

    def check_compatibility(
        self, subject: str, version: Union[str, int], schema: str, data_format: str
    ) -> Tuple[bool, List[str]]:
        """``POST /compatibility/subjects/{subject}/versions/{version}?verbose=true``.

        The registry judges ``schema`` against ``version`` under the subject's own
        compatibility mode, and registers nothing.
        """
        body = self._object(
            "POST",
            f"compatibility/subjects/{_segment(subject)}/versions/{_segment(version)}",
            params={"verbose": "true"},
            headers={"Content-Type": _ACCEPT},
            json={"schema": schema, "schemaType": data_format},
        )
        messages = body.get("messages") or []
        return bool(body.get("is_compatible")), [_CONTROL.sub("?", str(m)) for m in messages]

    def compatibility_level(self, subject: str) -> Optional[str]:
        """The subject's mode, falling back to the registry's global one."""
        for path in (f"config/{_segment(subject)}", "config"):
            try:
                body = self._object("GET", path, params={"defaultToGlobal": "true"})
            except RegistryError as exc:
                if exc.code in (404, 40401, 40408):
                    continue
                raise
            level = body.get("compatibilityLevel") or body.get("compatibility")
            if level:
                return str(level)
        return None

    def subjects(self) -> List[str]:
        """``GET /subjects``."""
        return [str(s) for s in self._call("GET", "subjects")]


class GlueRegistry:
    """The Glue Schema Registry of the caller's AWS account and region (IAM, no secret)."""

    def __init__(self, *, region: Optional[str] = None, client: Any = None) -> None:
        self.region = region
        self._client = client

    def _glue(self) -> Any:
        if self._client is None:
            try:
                import boto3
            except ImportError:
                raise RegistryError(
                    "reading the Glue Schema Registry needs boto3: "
                    "pip install 'data-product-forge[aws]'"
                ) from None
            self._client = boto3.client("glue", region_name=self.region)
        return self._client

    def get_version(
        self, registry: str, schema: str, version: Union[str, int] = "latest"
    ) -> SubjectVersion:
        """``glue:GetSchemaVersion`` for ``registry``/``schema`` at ``latest`` or N."""
        number = {"LatestVersion": True} if version == "latest" else {"VersionNumber": int(version)}
        try:
            body = self._glue().get_schema_version(
                SchemaId={"RegistryName": registry, "SchemaName": schema},
                SchemaVersionNumber=number,
            )
        except RegistryError:
            raise
        except Exception as exc:  # noqa: BLE001 - botocore ClientError, credentials, network
            response = getattr(exc, "response", None) or {}
            error = response.get("Error") or {}
            code = error.get("Code") or type(exc).__name__
            message = error.get("Message") or str(exc)
            raise RegistryError(f"{code}: {message[:_MESSAGE_LIMIT]}", code=code) from None
        if body.get("Status") not in (None, "AVAILABLE"):
            raise RegistryError(
                f"schema version {body.get('VersionNumber')} is {body.get('Status')}, not AVAILABLE"
            )
        return SubjectVersion(
            subject=schema,
            version=int(body["VersionNumber"]),
            data_format=str(body.get("DataFormat") or "AVRO"),
            schema=str(body["SchemaDefinition"]),
            schema_id=body.get("SchemaVersionId"),
        )

    def schemas(self, registry: str) -> List[str]:
        """The schema names in ``registry`` (``glue:ListSchemas``, paginated)."""
        names: List[str] = []
        token: Optional[str] = None
        while True:
            kwargs: dict = {"RegistryId": {"RegistryName": registry}}
            if token:
                kwargs["NextToken"] = token
            try:
                page = self._glue().list_schemas(**kwargs)
            except Exception as exc:  # noqa: BLE001
                error = (getattr(exc, "response", None) or {}).get("Error") or {}
                raise RegistryError(
                    f"{error.get('Code') or type(exc).__name__}: {error.get('Message') or exc}"
                ) from None
            names.extend(str(s["SchemaName"]) for s in page.get("Schemas") or [])
            token = page.get("NextToken")
            if not token:
                return names


def parse_schema(text: str) -> Any:
    """A schema's text as JSON; a registry's Avro or JSON Schema is always JSON."""
    try:
        return json.loads(text)
    except ValueError:
        raise RegistryError("the subject's schema is not JSON") from None
