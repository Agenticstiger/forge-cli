# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Which file credentials a project's dotenv file may bring, a Google one above all.

A Google credential is a JSON document, named by its path or given as it is. One kind of it
(``external_account``) tells the client which file, URL or program to take a token from and which
URL to send it to. google-auth and Google's Go library follow the document as it is written, and
their documentation leaves checking one that comes from elsewhere to the caller. So a project's
credential is taken only when each address it signs in at is one of Google's own sign-in services
over https, when one that takes its token from elsewhere says where it sends it, and when it names
no program, no certificate setting and no ``universe_domain`` but Google's. Where the token is
taken from stays the document's to say: only the sign-in service receives it. Key files, the logins
and impersonations ``gcloud`` writes and the files of ``google-github-actions/auth`` pass.

The hosts follow the ones google-auth itself accepted while it checked them (Apache-2.0,
``google/auth/external_account.py`` of 2.14.0), each with its whole path and with regions as Google
names them. The OAuth addresses a service account's key file names, and mTLS ones, are added. Not
all of ``googleapis.com``.

A credential given by its path has one more rule: a file outside the project is not the project's
own (:func:`refused_endpoints`).

Standard library and :mod:`.protected_env` only.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple

from .protected_env import EndpointRefusal, unpaired_endpoints

__all__ = [
    "FILE_CREDENTIALS",
    "GOOGLE_DOCUMENTS",
    "KEY_FILES",
    "refused_endpoints",
    "untrusted_google_credentials",
    "with_whole_paths",
]

#: The variables that hold a Google credential document, or the path of one.
GOOGLE_DOCUMENTS = frozenset(
    {
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GOOGLE_CREDENTIALS",
        "GOOGLE_CREDENTIALS_FILE",
        "GOOGLE_CLOUD_KEYFILE_JSON",
        "GCLOUD_KEYFILE_JSON",
        "GOOGLE_BACKEND_CREDENTIALS",
        "GOOGLE_SERVICE_ACCOUNT_JSON",
        "GCP_SERVICE_ACCOUNT_JSON",
        "GCP_KEYFILE",
        "BIGQUERY_KEYFILE_PATH",
        "VERTEXAI_CREDENTIALS",
        "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE",
    }
)

#: The credentials that may be the path of a file and go to an endpoint on any host.
FILE_CREDENTIALS = GOOGLE_DOCUMENTS | {
    "CLOUDSDK_AUTH_ACCESS_TOKEN_FILE",
    "AZURE_CLIENT_CERTIFICATE_PATH",
    "AZURE_FEDERATED_TOKEN_FILE",
}

#: Snowflake's key files. The key signs a statement that holds for the account and user it names,
#: whoever receives it. Beside a path to somebody else's file an account name of the project's
#: loads, since Snowflake itself is asked then, and a host does not.
KEY_FILES = frozenset(
    {"SNOWFLAKE_PRIVATE_KEY_PATH", "SNOWFLAKE__PRIVATE_KEY_PATH", "PRIVATE_KEY_PATH"}
)
_KEY_HOSTS = frozenset({"SNOWFLAKE_HOST", "SNOWFLAKE_PORT", "SNOWFLAKE_PROTOCOL"})
#: dlt's names, behind the name of a destination, for a key file, an account, a host
#: and the connector's options.
_DLT_KEY_FILE = "CREDENTIALS__PRIVATE_KEY_PATH"
_DLT_ACCOUNT = "CREDENTIALS__HOST"
_DLT_HOST = "CREDENTIALS___SNOWFLAKE_HOST"
_DLT_OPTIONS = "CREDENTIALS__QUERY"

#: An account the drivers build a host from, or the address Snowflake gives it.
_ACCOUNT_NAMES = frozenset(
    {
        "SNOWFLAKE_ACCOUNT",
        "SNOWFLAKE__ACCOUNT",
        "SNOWFLAKE_ACCOUNT_NAME",
        "SNOWFLAKE_ORGANIZATION_NAME",
        "SNOWFLAKE_PROD_ACCOUNT",
        "SF_ACCOUNT",
        "ACCOUNT",
    }
)
_ACCOUNT = re.compile(r"[A-Za-z0-9_.-]*", re.ASCII)
_ACCOUNT_HOST = re.compile(
    r"(?:https://)?[A-Za-z0-9_.-]+\.snowflakecomputing\.(?:com|cn)/?", re.ASCII | re.IGNORECASE
)

#: A region or a multi-region, as Google names them.
_REGION = r"(?:[a-z]+(?:-[a-z]+)*[0-9]*-[a-z]+[0-9]+|global|us|eu)"
_EMAIL = r"(?:[A-Za-z0-9@_-]|%40|\.(?!\.))+"
_STS_PATH = r"/v1[a-z0-9]*/(?:token|oauthtoken|introspect|revoke)"
_IAM_PATH = (
    rf"/v1[a-z0-9]*/projects/[A-Za-z0-9_-]+/serviceAccounts/{_EMAIL}" r":generate(?:Access|Id)Token"
)


def _service(name: str, path: str) -> str:
    """Google's service *name*: plain, for a region, and through Private Service Connect."""
    return (
        rf"(?:(?:{_REGION}[.-])?{name}(?:\.{_REGION}(?:\.rep)?)?"
        rf"|{name}-[a-z0-9-]+\.p)(?:\.mtls)?\.googleapis\.com(?::443)?{path}"
    )


#: The addresses a credential may name, each with its whole path.
_SIGN_IN = re.compile(
    r"https://(?:"
    + "|".join(
        (
            _service("sts", _STS_PATH),
            _service("iamcredentials", _IAM_PATH),
            r"oauth2(?:\.mtls)?\.googleapis\.com(?::443)?/(?:token|revoke|tokeninfo)",
            r"accounts\.google\.com(?::443)?/o/oauth2/(?:v2/)?(?:auth|token|revoke)",
            r"www\.googleapis\.com(?::443)?/oauth2/v[0-9]+/(?:certs|token|tokeninfo)",
            rf"www\.googleapis\.com(?::443)?/robot/v1/metadata/(?:x509|jwk)/{_EMAIL}",
        )
    )
    + ")",
    re.ASCII,
)

_AWS_METADATA = re.compile(
    r"http://(?:169\.254\.169\.254|\[fd00:ec2::254\])(?::80)?(?:/[!-\[\]-~]*)?", re.ASCII
)

#: The kinds of credential google-auth and Go's library know, and those whose token comes from
#: somewhere else and is sent to ``token_url``.
_TOKEN_FROM_ELSEWHERE = ("external_account", "external_account_authorized_user")
_KINDS = ("service_account", "authorized_user", "impersonated_service_account") + (
    _TOKEN_FROM_ELSEWHERE
)

#: More than any address and any credential document hold.
_LONGEST_URL = 2048
_MOST_BYTES = 1024 * 1024


def _upper(name: str) -> str:
    return name.strip().upper()


def _is_key_file(name: str) -> bool:
    return _upper(name) in KEY_FILES or _upper(name).endswith(_DLT_KEY_FILE)


def _path_in(name: str, value: Optional[str]) -> Optional[str]:
    """The path the file credential *name* holds, or ``None``: another setting, a blank value,
    or a Google document given as it is (no other credential is)."""
    text = (value or "").strip()
    if not text or not (_upper(name) in FILE_CREDENTIALS or _is_key_file(name)):
        return None
    return None if _upper(name) in GOOGLE_DOCUMENTS and text.startswith("{") else text


def with_whole_paths(values: Mapping[str, Optional[str]]) -> Dict[str, Optional[str]]:
    """*values* with each file credential's path written from the root.

    forge, ``tofu``, dbt and gcloud run in different folders, and not all of them read ``~``: the
    file checked here is then the file every one of them opens.
    """
    paths = {name: _path_in(name, value) for name, value in values.items()}
    return {
        name: value if path is None else os.path.abspath(os.path.expanduser(path))
        for (name, value), path in zip(values.items(), paths.values(), strict=True)
    }


def untrusted_google_credentials(values: Mapping[str, Optional[str]]) -> List[str]:
    """The names in *values*, a project's settings, whose Google credential is not taken."""
    return sorted(
        name
        for name, value in values.items()
        if _upper(name) in GOOGLE_DOCUMENTS
        and value
        and value.strip()
        and not _is_trusted(value.strip())
    )


def refused_endpoints(
    values: Mapping[str, Optional[str]],
    operator: Mapping[str, Optional[str]],
    project_root: Path,
) -> Dict[str, EndpointRefusal]:
    """The endpoints among *values* that may not load (:func:`.protected_env.unpaired_endpoints`).

    An endpoint of the project's own loads beside a credential of its own. A path that leads out
    of the project names somebody else's file, and a Google document that takes its token from
    elsewhere signs in as whoever runs it: each still loads, and counts as the operator's
    credential, so no other credential beside it lets an endpoint through.
    """
    root = _resolved(project_root)
    borrowed = {
        name: value
        for name, value in values.items()
        if _leaves(name, value, root) or _signs_in_as_the_runner(name, value)
    }
    keys = sorted(name for name in borrowed if _is_key_file(name))
    refused = _unpaired(
        values, operator, {name: value for name, value in borrowed.items() if name not in keys}
    )
    for name, value in values.items():
        text = (value or "").strip()
        if keys and text and not _stays_at_snowflake(_upper(name), text):
            refused[name] = EndpointRefusal(name, ("Snowflake",), tuple(keys))
    return refused


def _stays_at_snowflake(name: str, value: str) -> bool:
    """Whether the setting *name* leaves the host Snowflake's drivers ask Snowflake's own.

    An account's name does. A host, a port, and dlt's settings that hold one (a host, the
    connector's options, a whole connection string or document for Snowflake) do not; what is no
    such setting does.
    """
    if name in _ACCOUNT_NAMES or name.endswith(_DLT_ACCOUNT):
        return is_snowflake_account(value)
    if name in _KEY_HOSTS or name.endswith(_DLT_HOST) or _DLT_OPTIONS in name:
        return False
    return not name.endswith("CREDENTIALS") or not (
        "SNOWFLAKE" in name or "snowflake" in value.lower()
    )


def is_snowflake_account(value: str) -> bool:
    """Whether *value* is an account's name, or the address Snowflake gives it: the drivers put
    the name into a host as it is, so one with a slash in it would end the host early."""
    return _ACCOUNT.fullmatch(value.strip()) is not None or is_snowflake_host(value)


def is_snowflake_host(value: str) -> bool:
    """Whether *value* is the address Snowflake gives an account."""
    return _ACCOUNT_HOST.fullmatch(value.strip()) is not None


def _unpaired(
    values: Mapping[str, Optional[str]],
    operator: Mapping[str, Optional[str]],
    borrowed: Mapping[str, Optional[str]],
) -> Dict[str, EndpointRefusal]:
    project = {name: value for name, value in values.items() if name not in borrowed}
    # a reader takes the project's value where the operator's is blank
    held = {
        name: value for name, value in borrowed.items() if not (operator.get(name) or "").strip()
    }
    return unpaired_endpoints(project, {**operator, **held})


def _leaves(name: str, value: Optional[str], root: Optional[Path]) -> bool:
    """Whether the file credential *name* holds the path of a file outside *root*."""
    path = _path_in(name, value)
    if path is None:
        return False
    if "$" in path or "%" in path:
        return True  # a reader may put a folder in its place
    found = _resolved(Path(os.path.expanduser(path)))
    return root is None or found is None or not (found == root or root in found.parents)


def _signs_in_as_the_runner(name: str, value: Optional[str]) -> bool:
    """Whether a Google document takes its token from a file, an address or the machine."""
    if _upper(name) not in GOOGLE_DOCUMENTS or not (value or "").strip():
        return False
    try:
        return "credential_source" in _names_in(_read((value or "").strip()))
    except (OSError, ValueError, RecursionError):
        return True


def _names_in(node: Any) -> Set[str]:
    if isinstance(node, _Pairs):
        return {name.casefold() for name, _ in node}.union(*(_names_in(each) for _, each in node))
    if isinstance(node, list):
        return set().union(*(_names_in(each) for each in node))
    return set()


def _resolved(path: Path) -> Optional[Path]:
    try:
        return path.resolve()
    except (OSError, RuntimeError, ValueError):
        return None


def _is_trusted(value: str) -> bool:
    """Whether the credential *value* holds, or names, may be used.

    A path that leads to nothing is left to its reader, which finds nothing either. A document
    that cannot be read here is not taken: another reader may make something of it.
    """
    try:
        document = _read(value)
        return document is None or (isinstance(document, _Pairs) and _is_harmless(document))
    except (OSError, ValueError, RecursionError):
        return False


def _read(value: str) -> Any:
    """The JSON *value* holds or names, ``None`` when it is the path of nothing."""
    document: Any = value
    if not value.startswith("{"):
        path = Path(value)
        if not path.exists():
            return None
        if not path.is_file():
            raise ValueError("not a file")
        with path.open("rb") as handle:
            document = handle.read(_MOST_BYTES + 1)
    if len(document) > _MOST_BYTES:
        raise ValueError("more than a credential document holds")
    # pairs, not a dict: a name given twice is seen twice, whichever a reader takes. A document
    # that is "null" is no path of nothing
    return json.loads(document, object_pairs_hook=_Pairs) or ()


class _Pairs(List[Tuple[str, Any]]):
    """A JSON object as its name and value pairs, in order."""


def _is_harmless(credential: _Pairs) -> bool:
    """Whether *credential*, and each one it is built on, signs in at Google and runs nothing."""
    # case-folded, since Go matches a name in any case
    fields: List[Tuple[str, Any]] = [(name.casefold(), value) for name, value in credential]
    kinds = [value for name, value in fields if name == "type"]
    if not kinds or not all(kind in _KINDS for kind in kinds if isinstance(kind, str)):
        return False
    if any(kind in _TOKEN_FROM_ELSEWHERE for kind in kinds) and not any(
        name == "token_url" for name, _ in fields
    ):
        return False  # a library fills it in, from the document's own domain
    return all(_is_harmless_field(name, value) for name, value in fields)


def _is_harmless_field(name: str, value: Any) -> bool:
    if name == "credential_source":
        return _is_harmless_source(value)
    if name == "source_credentials":
        return isinstance(value, _Pairs) and _is_harmless(value)
    if name == "type":
        return isinstance(value, str)
    if name == "token_url":
        return isinstance(value, str) and _signs_in(value)
    if name == "universe_domain":
        return value in (None, "", "googleapis.com")
    if isinstance(value, _Pairs):
        return all(_is_harmless_field(key.casefold(), each) for key, each in value)
    if isinstance(value, list):
        return all(_is_harmless_field(name, each) for each in value)
    if isinstance(value, str) and value and (name.endswith(("url", "uri")) or "://" in value):
        return _signs_in(value)
    return True


def _signs_in(url: str) -> bool:
    return len(url) <= _LONGEST_URL and _SIGN_IN.fullmatch(url) is not None


def _is_harmless_source(source: Any) -> bool:
    """Whether a token may be taken from *source*; only the sign-in service then receives it.

    A program is not run for a project, nor a certificate setting followed, which can name one.
    For AWS the client asks the machine's metadata service for a session token and hands it on, so
    those addresses are that service's own.
    """
    if not isinstance(source, _Pairs):
        return False
    fields = [(name.casefold(), value) for name, value in source]
    names = {name for name, _ in fields}
    if names & {"executable", "certificate"}:
        return False
    aws = names & {"environment_id", "imdsv2_session_token_url", "region_url"}
    return not aws or all(
        isinstance(value, str) and (not value or _AWS_METADATA.fullmatch(value) is not None)
        for name, value in fields
        if name in ("url", "region_url", "imdsv2_session_token_url")
    )
