# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Where a dbt profile that forge did not write sends the operator's credentials.

A ``profiles.yml`` in the project names the host dbt connects to and reads the credentials for it
from the environment, which is the operator's. Each host of the output dbt uses has to be the
operator's choice, or near:

* the whole value is one ``env_var``, and the variable's value is not from a dotenv file of the
  project (``credentials.dotenv_store.project_value_in_effect``);
* it is the host the operator set for that platform (:data:`_OPERATOR_HOSTS`);
* it is this machine, a private address or a name without a dot (a container's);
* the operator lists it in ``FLUID_ACQUISITION_DEPLOYMENT_HOST_ALLOWLIST``;
* it is one of the warehouse's own sign-in addresses (:data:`_VENDOR_HOSTS`).

A name with a dot is not looked up to find out whether it is private: dbt looks it up itself,
later, so an answer here shows nothing. A link-local or cloud metadata address is never a
warehouse. An output that reads no variable and holds a password of its own sends only that one.

With dbt's artifact upload switched on, dbt sends ``DBT_CLOUD_TOKEN`` to the
``dbt_cloud.tenant_hostname`` of ``dbt_project.yml``: that host is judged the same way.

Run only dbt projects you trust: their Python code runs with the same environment."""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, NamedTuple, Optional, Set, Tuple
from urllib.parse import urlsplit

import yaml

from fluid_build._errors import FluidUserError, doc_url
from fluid_build._net import (
    _hostname_is_link_local,
    is_loopback_host,
    is_public_address,
    parsed_address,
)
from fluid_build.credentials.dotenv_store import project_value_in_effect

from .._deployment_host_policy import ALLOWLIST_ENV, is_listed

LOG = logging.getLogger("fluid.build_runners.dbt.profiles")

#: Whether a host the operator has not chosen stops the run or is named in a warning. The one
#: place that decides it: it stops since 0.57.0 (0.56.0 warned). A link-local or metadata
#: address stops the run in either case.
UNCHOSEN_HOST_STOPS = True

#: The operator's own host for the ``type`` of an output.
_OPERATOR_HOSTS = {
    "databricks": "DATABRICKS_HOST",
    "snowflake": "SNOWFLAKE_ACCOUNT",
    "redshift": "REDSHIFT_HOST",
    "postgres": "PGHOST",
}
#: Google's sign-in and API hosts, as a service account's key file names them.
_VENDOR_HOSTS = {
    "bigquery": re.compile(
        r"accounts\.google\.com|(?:www|oauth2|sts|iamcredentials)\.googleapis\.com"
        r"|(?:[a-z0-9-]+-)?bigquery\.googleapis\.com|bigquery\.[a-z0-9-]+\.rep\.googleapis\.com"
        r"|bigquery-[a-z0-9-]+\.p\.googleapis\.com"
    )
}
_HOST_KEY = re.compile(
    r"(?:(?:^|_)(?:host|hostname|server|endpoint|url|uri|address)s?|dsn|connection_string"
    r"|authenticator)\Z",
    re.I,
)
_PORT_KEY = re.compile(r"(?:^|_)port\Z", re.I)
#: A number, or one variable that dbt makes a number of.
_PORT = re.compile(r"\s*\d*\s*|\{\{-?\s*env_var\([^(){}]*\)\s*\|\s*(?:int|as_number)\s*-?\}\}")
#: Text that names no place, whatever stands in it.
_FREE_TEXT_KEY = re.compile(
    r"query_tag|application_name|query_group|description"
    r"|(?:.*_)?(?:password|pass|token|secret|passphrase|private_key)",
    re.I,
)
_URL = re.compile(r"\s*[a-z][a-z0-9+.:-]*://", re.I)
#: The keys of a host's name alone.
_NAME_KEY = re.compile(r"(?:^|_)(?:host|hostname|server)s?\Z", re.I)
#: Adapters that sign in with the profile's password and nothing else.
_PASSWORD_ONLY = ("postgres", "redshift")
_SQL_SERVER_KINDS = ("sqlserver", "fabric", "synapse")
#: SQL Server's own spelling: ``tcp:host\instance,port``.
_SQL_SERVER = re.compile(r"(?:tcp:)?([^\\,;]+)(?:\\[\w$]+)?(?:,\s*\d+)?")
#: A URI whose first part is a bucket or a file.
_NO_HOST_SCHEMES = ("s3", "s3a", "s3n", "gs", "abfs", "abfss", "wasbs", "file")
_ENV_VAR = re.compile(
    r"""\{\{-?\s*env_var\(\s*(['"])([A-Za-z_]\w*)\1\s*(?:,\s*(['"])([^'"\\{}]*)\3\s*)?\)\s*-?\}\}"""
)
_JINJA = re.compile(r"\{[{%#]")
_HOST = re.compile(r"[A-Za-z0-9_](?:[A-Za-z0-9._-]*[A-Za-z0-9_])?\.?")
_ACCOUNT = re.compile(r"[a-z0-9]+(?:[.-]+[a-z0-9]+)*")
_CONTAINER = re.compile(r"[a-z][a-z0-9_-]*")
#: What dbt's command line (click) reads as "off".
_OFF = frozenset({"", "0", "false", "f", "no", "n", "off"})
_UPLOAD_SWITCHES = (
    "DBT_UPLOAD_TO_ARTIFACTS_INGEST_API",
    "DBT_ENGINE_UPLOAD_TO_ARTIFACTS_INGEST_API",
)

#: The warnings of this run, each printed once.
_WARNED: Set[Tuple[str, str]] = set()


@dataclass
class DbtProfileHostError(FluidUserError):
    """The dbt project sends a credential to a host that the operator has not chosen."""

    code: str = "DbtProfileHostError"


class _Place(NamedTuple):
    """One host a project names: where it stands and, as ``host``, what dbt reads there
    (``None`` for text that cannot be read as a host). ``quiet`` is for a field that is not
    known to name a host: its text may be a secret, and no message shows it."""

    where: str
    host: Optional[str]
    quiet: bool = False
    unread: bool = False  # the whole file cannot be read


def _rendered(value: Any) -> Tuple[Any, bool]:
    """``value`` as dbt fills it in, and whether the operator chose it. Text with any other
    template stays as it is."""
    if not isinstance(value, str):
        return value, False
    call = _ENV_VAR.fullmatch(value.strip())
    if call is None:
        return value, False
    name, default = call.group(2), call.group(4)
    if name in os.environ:
        return os.environ[name], not project_value_in_effect(name)
    # With no value and no default dbt stops by itself, before it connects.
    return default, default is None


def _hosts(text: str, kind: str = "", key: str = "url") -> Iterator[Optional[str]]:
    """The hosts in ``text``, a host, a list of them or a URL; ``None`` for one that is none.
    Text is taken whole: what a check cuts off, a driver may read."""
    text = text.strip()
    if kind == "postgres" and text.startswith("/") and "," not in text:
        return  # a socket on this machine
    if kind in _SQL_SERVER_KINDS:
        match = _SQL_SERVER.fullmatch(text)
        text = match.group(1) if match else text
    # A field for a host holds no URL, but for Databricks, whose driver takes one there.
    if "://" in text and (kind == "databricks" or not _NAME_KEY.search(key)):
        try:
            parts = urlsplit(text)
        except ValueError:
            yield None
            return
        if parts.scheme.lower() in _NO_HOST_SCHEMES:
            return
        text = parts.netloc
        if "\\" in text or text.count("@") > 1:
            yield None  # and what a driver may read of it, below
        text = text.rpartition("@")[2]
    elif text.endswith("/"):
        text = text[:-1]
    for piece in text.split(","):
        yield _one_host(piece.strip())
        if "@" in piece:
            yield _one_host(piece.rpartition("@")[2].strip())


def _one_host(piece: str) -> Optional[str]:
    # A driver may read ``::1%@host`` as a name and a password before ``host``.
    if "%" in piece:
        return None
    bracketed = re.fullmatch(r"\[([0-9A-Fa-f:.]+)\](?::\d*)?", piece)
    address = bracketed.group(1) if bracketed else piece
    if parsed_address(address) is not None:
        return address.lower()
    name = re.sub(r":\d*\Z", "", piece)
    return name.rstrip(".").lower() if _HOST.fullmatch(name) else None


def _shown(text: str) -> str:
    """``text`` of the project in a message: no control character reaches a terminal."""
    return "".join(c if c.isprintable() else ascii(c)[1:-1] for c in text)


def _account_host(account: str) -> Optional[str]:
    """The host the Snowflake connector makes of ``account``."""
    account = account.strip().lower().replace("_", "-")  # as dbt-snowflake writes it
    if not _ACCOUNT.fullmatch(account):
        return None
    if re.search(r"\.snowflakecomputing\.(?:com|cn)\Z", account):
        return account
    return f"{account}.snowflakecomputing.com"


def _leaves(node: Any, path: str = "", key: str = "") -> Iterator[Tuple[str, str, Any]]:
    """``(path, key, value)`` for every value in ``node``, a list's under the key of the list."""
    if isinstance(node, Mapping):
        for name, item in node.items():
            yield from _leaves(item, f"{path}.{name}" if path else str(name), str(name))
    elif isinstance(node, (list, tuple)):
        for index, item in enumerate(node):
            yield from _leaves(item, f"{path}[{index}]", key)
    else:
        yield path, key, node


def _places(output: Mapping[str, Any], kind: str, where: str) -> Iterator[_Place]:
    """The hosts of an output that the project chose."""
    if _JINJA.search(kind):
        yield _Place(f"{where}.type", None)
    for path, key, written in _leaves(output):
        value, chosen = _rendered(written)
        if chosen or value is None or isinstance(value, bool) or not str(value).strip():
            continue
        text, place = str(value), _shown(f"{where}.{path}")
        if _PORT_KEY.search(key):
            if not _PORT.fullmatch(text):
                yield _Place(place, None)
            continue
        account = kind == "snowflake" and path == "account"
        known = account or _HOST_KEY.search(key) is not None
        if key.lower() == "authenticator" and not _JINJA.search(text) and "://" not in text:
            continue  # a sign-in method by its name
        if not known and (_FREE_TEXT_KEY.fullmatch(key) or not _URL.match(text)):
            continue
        if _JINJA.search(text):
            yield _Place(place, None, not known)
        elif account:
            yield _Place(place, _account_host(text))
        else:
            for host in _hosts(text, kind, key):
                yield _Place(place, host, not known)


def _own_password_only(output: Mapping[str, Any], kind: str) -> bool:
    """Whether the output holds its own password and reads nothing from the environment. Only
    for the adapters that sign in with that password and nothing else: others can take the
    operator's identity beside it, and so does Redshift with a ``method``."""
    if kind not in _PASSWORD_ONLY or output.get("method"):
        return False
    texts = [str(value) for _path, _key, value in _leaves(output) if value is not None]
    if any(_JINJA.search(text) for text in texts):
        return False
    return any(
        isinstance(output.get(key), str) and output[key].strip() for key in ("password", "pass")
    )


def _operator_hosts(kind: str) -> Set[str]:
    name = _OPERATOR_HOSTS.get(kind)
    value = os.environ.get(name, "") if name else ""
    if not name or not value.strip() or project_value_in_effect(name):
        return set()
    if kind == "snowflake":
        # The connector's own spelling of an account: a full host name, or a URL of one.
        own = [_account_host(host or "") for host in _hosts(value)]
    else:
        own = list(_hosts(value))
    return {host for host in own if host}


def _is_near(host: str) -> bool:
    address = parsed_address(host)
    if address is not None:
        return not is_public_address(host)
    # A number alone (``134744072``) is an address too, so a name starts with a letter.
    return is_loopback_host(host) or _CONTAINER.fullmatch(host) is not None


def _never(host: str) -> bool:
    try:
        return host in ("metadata", "metadata.google.internal") or _hostname_is_link_local(host)
    except UnicodeError:
        return False


#: The parser dbt reads the file with: the one in Python refuses some texts that it takes.
_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def _outputs(path: Path, profile: str, target: Optional[str]) -> Dict[str, Mapping[str, Any]]:
    """The outputs of ``profile`` that dbt may use, by name: the one of its target (dbt fills in
    no other), or all when the target cannot be told."""
    document = yaml.load(path.read_text(encoding="utf-8"), Loader=_LOADER)  # nosec B506 - safe
    block = document.get(profile) if isinstance(document, Mapping) else None
    outputs = block.get("outputs") if isinstance(block, Mapping) else None
    if not isinstance(block, Mapping) or not isinstance(outputs, Mapping):
        return {}
    found = {str(name): each for name, each in outputs.items() if isinstance(each, Mapping)}
    if target not in found:
        target = str(_rendered(block.get("target", "default"))[0])
    return {target: found[target]} if target in found else found


def _judge(build_id: str, places: List[_Place], *, kind: str, sent: str) -> None:
    operator = _operator_hosts(kind)
    vendor = _VENDOR_HOSTS.get(kind)
    for where, host, quiet, unread in places:
        never = host is not None and _never(host)
        if host is not None and not never:
            if host in operator or _is_near(host) or is_listed(host):
                continue
            if vendor is not None and vendor.fullmatch(host):
                continue
        error = _error(build_id, where, None if quiet else host, never=never, sent=sent)
        if unread:
            error.what = f"build '{build_id}': forge cannot read {where}, a file of the dbt project"
            error.why = "It names the host dbt signs in to, so forge cannot tell which one that is."
            error.fix = f"Correct the YAML of {where}, and let the user of the build read it."
        if never or UNCHOSEN_HOST_STOPS:
            raise error
        if (where, str(host)) not in _WARNED:
            _WARNED.add((where, str(host)))
            LOG.warning("dbt_profile_host_not_chosen: %s", _words(error))


def _error(
    build_id: str, where: str, host: Optional[str], *, never: bool, sent: str
) -> DbtProfileHostError:
    if host is None:
        what, entry = f"a value that is no host the operator chose ({where})", None
    else:
        what, entry = f"host {host!r} ({where})", host
    if never:
        fix = f"Correct {where}: a link-local or cloud metadata address is never a warehouse."
    elif entry is None:
        fix = (
            f"Write one plain host in {where} and list it in {ALLOWLIST_ENV}, or write one "
            "{{ env_var('NAME') }} for the whole value and set NAME, in the shell or CI "
            "environment that runs the build."
        )
    else:
        fix = (
            f"If the host is yours, add it to the list in the shell or CI environment that runs "
            f'the build (a project .env is not read for it): {ALLOWLIST_ENV}="{entry}". Entries '
            "are separated by commas."
        )
    return DbtProfileHostError(
        what=f"build '{build_id}': the dbt project sends {sent} to {what}",
        why=(
            "The project names the host, and the credentials come from the environment that runs "
            "the build. Whoever can change the project could send them anywhere."
        ),
        fix=fix,
        doc=doc_url(),
        extras={"field": where},
    )


def _words(error: DbtProfileHostError) -> str:
    return f"{error.what}. {error.why} {error.fix}"


def check_profile_hosts(
    build: Mapping[str, Any], path: Path, profile: str, target: Optional[str]
) -> None:
    """Judge the hosts of ``path``, a ``profiles.yml`` the project supplies."""
    build_id, places = str(build.get("id", "unknown")), []
    sent = "the credentials of its profile"
    try:
        for name, output in _outputs(path, profile, target).items():
            kind = str(_rendered(output.get("type"))[0]).strip().lower()
            if kind != "duckdb" and not _own_password_only(output, kind):
                where = f"{path.name}: {profile}.outputs.{name}"
                places.append((kind, list(_places(output, kind, where))))
    except (FileNotFoundError, NotADirectoryError):
        return
    except (OSError, ValueError, yaml.YAMLError, RecursionError):
        places = [("", [_Place(path.name, None, unread=True)])]
    for kind, found in places:
        _judge(build_id, found, kind=kind, sent=sent)


def check_artifact_upload(build: Mapping[str, Any], project_config: Mapping[str, Any]) -> None:
    """Judge the host dbt uploads its artifacts to, when the operator switched that on."""
    if all(os.environ.get(name, "").strip().lower() in _OFF for name in _UPLOAD_SWITCHES):
        return
    cloud = project_config.get("dbt-cloud", project_config.get("dbt_cloud"))
    tenant = cloud.get("tenant_hostname") if isinstance(cloud, Mapping) else None
    if not tenant or not os.environ.get("DBT_CLOUD_TOKEN"):
        return
    where = "dbt_project.yml: dbt-cloud.tenant_hostname"
    # dbt renders this key too, so a variable is judged as in a profile.
    text, chosen = _rendered(str(tenant))
    if chosen:
        return
    # dbt puts it into ``https://<tenant_hostname>/api/...`` as it is.
    host = text.lower() if _HOST.fullmatch(text) else None
    _judge(
        str(build.get("id", "unknown")),
        [_Place(where, host)],
        kind="dbt-cloud",
        sent="DBT_CLOUD_TOKEN",
    )
