# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The settings of a connector as an imported contract takes them: no credential in them.

A Meltano, Singer or Airbyte connector's config holds its sign-in as written. A contract is a file
that is committed, so each credential becomes a reference to a variable, ``{{ env.NAME }}``, at any
depth. From 0.7.7 on a contract holds no ``password``, so there the connection names that one
variable with ``secretRef``. What a credential is says :func:`fluid_build.util.masked_values.mask_published`, the judge
of a contract that others can read. It judges a finished contract and leaves a doubtful key alone;
here :func:`_says_secret` takes those keys too, since the settings come from a sign-in.
"""

from __future__ import annotations

import re
from typing import Any, Dict, FrozenSet, Iterator, List, Mapping, Optional, Set, Tuple, Union
from urllib.parse import urlsplit, urlunsplit

from fluid_build._schema_versions import at_least

from .registry import ImportReport

#: Keys, and the place in a list from 1.
_Path = Tuple[Union[str, int], ...]

#: What a key says of its value: nothing, perhaps a credential, or nothing but credentials.
_NOTHING, _PERHAPS, _CREDENTIALS = range(3)

#: What the first level of the settings has always been judged by: any key that holds one of these.
_WIDE = ("token", "password", "secret", "key", "credential")
#: The last word of a key whose value is a credential as a number too (``token_limit`` is none).
_LAST_WORDS = frozenset(
    {"key", "otp", "pass", "passcode", "passphrase", "passwd", "password", "pin", "pw", "pwd"}
    | {"secret", "token"}
)
#: The last word of a key that holds a collection of credentials, whatever each is called in it.
_COLLECTIONS = frozenset(f"{word}s" for word in _LAST_WORDS) | {"cookies"}
#: Keys that say "key" and name columns, as long as the value reads as a column's name.
_COLUMN_KEYS = frozenset(
    {"cursor_key", "dist_key", "foreign_key", "incremental_key", "join_key", "key_properties"}
    | {"partition_key", "primary_key", "primary_keys", "replication_key", "replication_keys"}
    | {"sort_key", "sort_keys", "unique_key", "unique_keys"}
)
_COLUMN = re.compile(r"[A-Za-z_]\w{0,62}(?:\.\w{1,63})?", re.ASCII)
#: No name anyone gives a column or a setting: letters and digits in one long run, or a UUID.
_MADE_UP = re.compile(
    r"(?<![A-Za-z0-9])(?:(?=[A-Za-z]*\d[A-Za-z]*\d)(?=\d*[A-Za-z])[A-Za-z0-9]{12,}"
    r"|[A-Za-z0-9]{32,}|[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})"
)
#: The words a member of such a collection is called by. Any other key could be the credential.
_MEMBER_WORDS = frozenset(
    {"access", "account", "admin", "api", "app", "auth", "bearer", "client", "database", "db"}
    | {"dev", "id", "key", "login", "name", "pass", "password", "primary", "private", "prod"}
    | {"production", "public", "read", "reader", "refresh", "root", "secondary", "secret"}
    | {"service", "session", "source", "staging", "target", "test", "token", "type", "user"}
    | {"username", "value", "write", "writer"}
)
#: Settings that are often the same word as the password (``user: postgres``) and are none.
_IDENTITY_WORDS = frozenset(
    {"catalog", "database", "db", "dbname", "host", "hostname", "login", "role", "schema"}
    | {"server", "user", "username", "warehouse"}
)
_PLAIN_WORD = re.compile(r"[a-z][a-z0-9_]*")
#: An address and nothing beside it: no sign-in, no parameter.
_ADDRESS = re.compile(r"(?:(?:[A-Za-z][\w+.:-]*://)?[\w.-]+(?::\d{1,5})?)?(?:/[\w./-]*)?", re.ASCII)
#: An address that is itself the credential: who knows it may post there.
_SECRET_ADDRESSES = frozenset({"hook", "secret", "signed", "webhook"})
#: An entry that names what its value is: ``{name: Authorization, value: ...}``.
_ENTRY_NAMES = frozenset({"header", "header_name", "key", "name", "variable"})
_ENTRY_VALUES = frozenset({"header_value", "val", "value", "values"})
#: The first schema whose ``password`` is write-only: a contract may hold no value there.
_SECRET_REF_FROM = "0.7.7"
#: The name in ``env://NAME``.
_VARIABLE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
#: A host that can stand in a line a shell runs: a name (in any letters), or an IPv6 address.
_HOST_NAME = re.compile(r"[\w.-]+|[0-9a-fA-F:]+")
_PASSWORD = "source.connection.password"  # pragma: allowlist secret (a setting's path)
#: ``$defs.identifier`` of the schema, and what it does not take.
_ID = re.compile(r"[A-Za-z0-9_](?:[A-Za-z0-9_.-]*[A-Za-z0-9_])?")
_NOT_IN_AN_ID = re.compile(r"[^A-Za-z0-9_.-]+")
#: Variables a shell sets itself.
_SHELL_VARIABLES = frozenset({"PWD", "OLDPWD"})
_KEY_WORDS = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")


def as_id(text: str) -> str:
    """``text`` as a contract's or a build's id: as it is where the schema takes it, else with
    ``_`` for what it does not. The names are the source tool's and can hold anything."""
    if _ID.fullmatch(text):
        return text
    return _NOT_IN_AN_ID.sub("_", text).rstrip(".-")


def connection_settings(
    config: Any, report: ImportReport, *, version: Optional[str] = None
) -> Dict[str, Any]:
    """``config`` as ``source.connection``: every credential in it a ``{{ env.NAME }}``.

    ``NAME`` is the setting's path (``tunnel.password`` is ``TUNNEL_PASSWORD``), and no two are
    the same. A reference that is there already stays. ``report`` names each variable, and says
    where ``fluid apply`` fills none in. ``version`` is the ``fluidVersion`` of the contract:
    from 0.7.7 on its password is a ``secretRef`` (:func:`_by_secret_ref`)."""
    made = _Settings(config, report).written() if isinstance(config, Mapping) else {}
    if version is not None and at_least(version, _SECRET_REF_FROM):
        _by_secret_ref(made, report)
    if made:
        report.notes.append(
            "Settings under other names stay as written. Read source.connection before you commit "
            "the contract."
        )
    return made


def _by_secret_ref(connection: Dict[str, Any], report: ImportReport) -> None:
    """``connection`` as 0.7.7 takes it: the password's variable named by ``secretRef``, and the
    allowlist entry the secret policy asks for said as a line to copy."""
    _drop_what_is_no_reference(connection, (), report)
    if "password" not in connection:
        return
    password = connection["password"]
    _unsay(report, _PASSWORD)
    found = _reference_name(password)
    items = list(connection.items())
    connection.clear()
    for key, value in items:
        if key != "password":
            connection[key] = value
        elif found is not None:
            connection["secretRef"] = f"env://{found}"
    if found is None:
        report.required_defaults.append(
            f"{_PASSWORD} is left out, since a contract holds none. If the source needs one, "
            "write source.connection.secretRef by hand, such as env://PASSWORD"
        )
        return
    _say_how_to_allow(connection, found, report)


def _reference_name(value: Any) -> Optional[str]:
    """``NAME`` of a ``{{ env.NAME }}`` that ``env://NAME`` can name, else ``None``."""
    from fluid_build.util.env_templates import ENV_TEMPLATE_RE

    found = ENV_TEMPLATE_RE.fullmatch(value.strip()) if isinstance(value, str) else None
    return found.group(1) if found and _VARIABLE_NAME.fullmatch(found.group(1)) else None


def _unsay(report: ImportReport, where: str) -> None:
    """Take back what ``report`` says about the setting at ``where``, which is written anew."""
    report.required_defaults[:] = [
        line for line in report.required_defaults if not line.startswith((f"{where} ", f"{where}."))
    ]


def _drop_what_is_no_reference(value: Any, path: _Path, report: ImportReport) -> None:
    """Leave out each ``secretRef`` of the source that is none: every one in a contract is
    checked, and a connection takes a reference, never a value."""
    from fluid_build.secrets import SecretError
    from fluid_build.secrets.ref import parse_secret_ref

    if isinstance(value, dict):
        if "secretRef" in value:
            try:
                parse_secret_ref(value["secretRef"])
            except SecretError:
                del value["secretRef"]
                where = _where((*path, "secretRef"))
                _unsay(report, where)
                report.required_defaults.append(
                    f"{where} of the source is left out: a contract takes a reference there, "
                    "such as env://NAME. Write one by hand if the connector needs it"
                )
        for key, item in value.items():
            _drop_what_is_no_reference(item, (*path, key), report)
    elif isinstance(value, list):
        for number, item in enumerate(value, start=1):
            _drop_what_is_no_reference(item, (*path, number), report)


def _say_how_to_allow(connection: Mapping[str, Any], name: str, report: ImportReport) -> None:
    """What the operator sets so that ``env://name`` goes where ``connection`` says. The secret
    policy itself is asked, so the line is the one ``fluid validate`` accepts."""
    from fluid_build.secrets import SecretError
    from fluid_build.secrets.policy import (
        ALLOWLIST_ENV,
        connection_hosts,
        destinations_rendered_at_apply,
        is_loopback,
        literal_destinations,
        refuse_unless_allowed,
    )
    from fluid_build.secrets.ref import parse_secret_ref

    ref = parse_secret_ref(f"env://{name}")
    rest = {key: value for key, value in connection.items() if key != "secretRef"}
    waiting = destinations_rendered_at_apply(rest)
    judged = literal_destinations(rest, waiting) if waiting else rest

    def allowed(entries: List[str]) -> bool:
        try:
            refuse_unless_allowed(
                ref, connection=judged, environ={ALLOWLIST_ENV: ",".join(entries)}
            )
        except SecretError:
            return False
        return True

    said = f"{_PASSWORD} is kept out of the contract: source.connection.secretRef reads {name}"
    entries: List[str] = []
    by_hand = False
    if not (waiting and not connection_hosts(judged)) and not allowed([]):
        named = [host for host in dict.fromkeys(connection_hosts(judged)) if host]
        hosts = [host for host in named if _HOST_NAME.fullmatch(host)]
        # Without this machine's own names first; behind a tunnel they are another machine's.
        for chosen in ([host for host in hosts if not is_loopback(host)], hosts):
            entries = [f"{name}@{host}" for host in chosen]
            if entries and allowed(entries):
                break
        else:
            # A host that no line can hold is no reason to allow every host. Several in one
            # setting are: the policy takes no other entry for them.
            parts = [part.strip() for host in named for part in host.split(",")]
            by_hand = not all(_HOST_NAME.fullmatch(part) for part in parts)
            entries = [] if by_hand else [name]
    if waiting:
        report.required_defaults.append(
            f"a host of the connection comes from a variable: add {name}@<that host> to "
            f"{ALLOWLIST_ENV} where fluid apply runs"
        )
    if by_hand:
        report.required_defaults.append(
            f"{said}. Set {name}, check source.connection for the host, and add {name}@<that "
            f"host> to {ALLOWLIST_ENV} where fluid validate and fluid apply run"
        )
        return
    if not entries:
        report.required_defaults.append(f"{said}. Set {name}")
        return
    if entries != [name]:
        where_to = "the connection's host"
    elif any("," in (host or "") for host in connection_hosts(judged)):
        where_to = "any host, since a setting of the connection names several"
    else:
        where_to = "any host, since the connection names none that can be checked"
    report.required_defaults.append(
        f"{said}. Set {name}, and allow it to be sent to {where_to}, where fluid validate and "
        "fluid apply run (add to the list if the variable is set already):"
    )
    report.required_defaults.append(f'export {ALLOWLIST_ENV}="{",".join(entries)}"')


def address_without_login(url: str, report: ImportReport) -> str:
    """``url`` less the ``user:password@`` in front of its host, and less its parameters."""
    parts = urlsplit(url)
    host = parts.netloc.rpartition("@")[2]
    if host == parts.netloc and not (parts.query or parts.fragment):
        return url
    report.required_defaults.append(
        "the sign-in or the parameters in the server's URL are kept out of the contract: "
        "give the server its credentials where it runs"
    )
    return urlunsplit((parts.scheme, host, parts.path, "", ""))


class _Settings:
    """One connector's config on its way into a contract."""

    def __init__(self, config: Mapping[Any, Any], report: ImportReport) -> None:
        from fluid_build.util.env_templates import placeholder_names
        from fluid_build.util.masked_values import contract_secrets

        self.config: Dict[str, Any] = _plain(config)
        self.report = report
        self.taken: Set[str] = {n for text in _texts(self.config) for n in placeholder_names(text)}
        self.held = contract_secrets(self.config)

    def written(self) -> Dict[str, Any]:
        from fluid_build.util.masked_values import mask_published

        made: Dict[str, Any] = self._block(self.config, mask_published(self.config), (), _NOTHING)
        return made

    def _block(
        self, block: Dict[str, Any], masked: Mapping[str, Any], path: _Path, above: int
    ) -> Dict[str, Any]:
        named = _names_a_secret(block)
        made: Dict[str, Any] = {}
        for number, ((key, item), (hidden_key, hidden)) in enumerate(
            zip(block.items(), masked.items(), strict=True), start=1
        ):
            says = _CREDENTIALS if named and key.lower() in _ENTRY_VALUES else _NOTHING
            if not (path and _is_entry_name(key, block)):
                says = max(says, _what_it_says(key, item, first=not path))
            if above and not _is_plain_detail(key, item, path, above):
                says = max(says, above)
            shown = self._key(key, hidden_key, number, path, above)
            while shown in made or (shown != key and shown in block):
                shown += "_"
            # The path has the keys as the contract has them: a variable's name stands there too.
            made[shown] = self._setting(item, hidden, (*path, shown), says)
        return made

    def _key(self, key: str, masked: str, number: int, path: _Path, above: int) -> str:
        """``key`` as the contract has it: another one where it is a credential, or can be one."""
        member = above == _CREDENTIALS and not _is_entry(path)
        if (member and not _MEMBER_WORDS.issuperset(_words(key) or [key])) or (
            above and _made_up(key)
        ):
            masked = f"entry_{number}"  # ``tokens: {<token>: alice}``
        if masked != key:
            self.report.required_defaults.append(
                f"key {number} of {_where(path)} can be a credential and is {masked} in the "
                "contract: give it the name the connector knows"
            )
        return masked

    def _setting(self, value: Any, masked: Any, path: _Path, says: int) -> Any:
        """``value`` at ``path`` with its credentials replaced. ``masked`` is its masked copy;
        ``says`` is what the keys down to it say."""
        if isinstance(value, dict) and isinstance(masked, Mapping):
            return self._block(value, masked, path, says)
        if isinstance(value, list) and isinstance(masked, list):
            pairs = enumerate(zip(value, masked, strict=True), start=1)
            return [self._setting(v, m, (*path, number), says) for number, (v, m) in pairs]
        if value is None or isinstance(value, bool) or value == "" or _is_reference(value):
            return value
        judged = masked != value and not self._only_a_word(value, path)
        kept = says == _NOTHING or (says == _PERHAPS and _is_address(value, path))
        if kept and not judged and not isinstance(value, bytes):
            return value
        return self._reference(value, masked, path, judged, says)

    def _only_a_word(self, value: Any, path: _Path) -> bool:
        """Whether ``value`` is masked for no reason but that a password is the same word:
        ``{user: postgres, password: postgres, dbname: postgres}``."""
        from fluid_build.util.masked_values import mask_published

        if not (isinstance(value, str) and _PLAIN_WORD.fullmatch(value)) or _made_up(value):
            return False
        if _IDENTITY_WORDS.isdisjoint(_words(_last_key(path))[-1:]):
            return False
        alone: Any = value
        for part in reversed(path):
            alone = [alone] if isinstance(part, int) else {part: alone}
        return any(word in value for word in self.held) and bool(mask_published(alone) == alone)

    def _reference(self, value: Any, masked: Any, path: _Path, judged: bool, says: int) -> str:
        """What stands in the contract for the credential at ``path``, or for the one in its URL."""
        from fluid_build.observability.secret_redactor import is_credential_variable_name
        from fluid_build.util.env_templates import is_host_field
        from fluid_build.util.masked_values import REDACTED

        before, _, after = str(masked).partition(REDACTED)
        login = "://" in before and after.startswith("@") and REDACTED not in after
        in_url = (
            judged
            and isinstance(value, str)
            and login
            # Under a key that names a credential the rest of the address can be one as well.
            and (
                says == _NOTHING
                or (
                    is_host_field(_last_key(path))
                    and "?" not in after
                    and not (_made_up(before) or _made_up(after))
                )
            )
        )
        name = _variable(path)
        sure = judged or says == _CREDENTIALS
        if in_url:
            name += "_PASSWORD"
        elif name in _SHELL_VARIABLES or (sure and not is_credential_variable_name(name)):
            name += "_SECRET"  # so that no reader takes it for an ordinary variable
        base, number = name, 2
        while name in self.taken:
            name, number = f"{base}_{number}", number + 1
        self.taken.add(name)
        written = f"{{{{ env.{name} }}}}"
        if in_url:
            written = f"{before}{written}{after}"
        said = (
            f"{'the password inside ' if in_url else ''}{_where(path)} is kept out of the contract"
        )
        self.report.required_defaults.append(said + _what_to_do(name, written, path))
        return written


def _what_to_do(name: str, written: str, path: _Path) -> str:
    """How the operator gives the credential back, as the two checks of ``fluid apply`` have it."""
    from fluid_build.observability.secret_redactor import is_credential_variable_name
    from fluid_build.util.acquisition_credentials import _signs_in
    from fluid_build.util.env_templates import EnvTemplateError, check_host_templates

    try:
        check_host_templates({_last_key(path): written}, environ={})
    except EnvTemplateError:
        return (
            ". fluid apply fills no credential in inside a URL or a host: write the address without "
            "it, and give the credential a setting of its own"
        )
    if is_credential_variable_name(name) and not _signs_in(
        ("source", "connection", *map(str, path))
    ):
        return (
            f", set {name}. fluid apply fills it in only under a sign-in's own key, such as "
            "a password or a token: move it there"
        )
    return f", set {name}"


def _plain(value: Any) -> Any:
    """``value`` as JSON holds it: text for a key, a list for a tuple or a set."""
    if isinstance(value, Mapping):
        made: Dict[str, Any] = {}
        for key, item in value.items():
            text = str(key)
            while text in made:  # ``{1: ..., "1": ...}``
                text += "_"
            made[text] = _plain(item)
        return made
    if isinstance(value, (set, frozenset)):
        return [_plain(item) for item in sorted(value, key=str)]
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def _texts(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, (dict, list)):
        for item in value.values() if isinstance(value, dict) else value:
            yield from _texts(item)


def _is_reference(value: Any) -> bool:
    """Whether ``value`` is one ``{{ env.NAME }}`` and nothing else."""
    from fluid_build.util.env_templates import ENV_TEMPLATE_RE

    return isinstance(value, str) and ENV_TEMPLATE_RE.fullmatch(value.strip()) is not None


def _where(path: _Path) -> str:
    return ".".join(["source.connection", *map(str, path)])


def _last_key(path: _Path) -> str:
    return next((part for part in reversed(path) if isinstance(part, str)), "")


def _is_entry(path: _Path) -> bool:
    """Whether the block at ``path`` is one of a list: its keys are fields, not names."""
    return bool(path) and isinstance(path[-1], int)


def _variable(path: _Path) -> str:
    """``("tunnel", "password")`` is ``TUNNEL_PASSWORD``: a name a shell can set."""
    name = re.sub(r"\W+", "_", "_".join(map(str, path)), flags=re.ASCII).strip("_").upper()
    return f"_{name}" if name[:1].isdigit() else name or "SETTING"


def _words(key: str) -> List[str]:
    return [word.lower() for word in _KEY_WORDS.findall(key)]


def _last_word(key: str) -> FrozenSet[str]:
    """The word that says what ``key`` holds: ``pin`` of ``pin_code``."""
    words = _words(key)
    return frozenset(words[-2:-1] if words[-1:] == ["code"] and words[1:] else words[-1:])


def _made_up(text: str) -> bool:
    from fluid_build.util.masked_values import _RANDOM

    return _RANDOM.fullmatch(text) is not None or _MADE_UP.search(text) is not None


def _what_it_says(key: str, value: Any, *, first: bool) -> int:
    """What ``key`` says of ``value``. Wide on purpose: a setting that is no credential costs a
    person one line, and a credential in a committed file costs more."""
    from fluid_build.observability.secret_key_names import ALSO_SECRET_WORDS
    from fluid_build.observability.secret_redactor import ORDINARY_WORDS, is_sensitive_key_name

    lowered, last = key.lower(), _last_word(key)
    if lowered.replace("-", "_") in _COLUMN_KEYS and _names_columns(value):
        return _NOTHING
    wide = first and any(word in lowered for word in _WIDE)
    if not wide and (_is_mode(key, value) or not ORDINARY_WORDS.isdisjoint(last)):
        return _NOTHING
    if isinstance(value, (str, bytes, dict, list)):
        named = is_sensitive_key_name(key) or not ALSO_SECRET_WORDS.isdisjoint(_words(key))
        if not (wide or named or not _LAST_WORDS.isdisjoint(last)):
            return _NOTHING
        held = isinstance(value, (dict, list)) and not _COLLECTIONS.isdisjoint(last)
        return _CREDENTIALS if held else _PERHAPS
    return _PERHAPS if wide or not _LAST_WORDS.isdisjoint(last) else _NOTHING


def _names_columns(value: Any) -> bool:
    return all(
        isinstance(name, str) and _COLUMN.fullmatch(name) and not _made_up(name)
        for name in (value if isinstance(value, list) else [value])
    )


def _is_address(value: Any, path: _Path) -> bool:
    """Whether ``value`` only says where one signs in: ``oauth: {token_url: ...}``. On the first
    level a key that sounds like a credential is taken for one, an address too."""
    from fluid_build.util.env_templates import is_host_field

    key = _last_key(path)
    if len(path) == 1 and any(word in key.lower() for word in _WIDE):
        return False
    return (
        isinstance(value, str)
        and is_host_field(key)
        and _ADDRESS.fullmatch(value) is not None
        and not _made_up(value)
        and _SECRET_ADDRESSES.isdisjoint(word for part in path for word in _words(str(part)))
    )


def _is_mode(key: str, value: Any) -> bool:
    """``auth_type: oauth2``: how one signs in, not with what."""
    from fluid_build.observability.secret_redactor import is_auth_mode_key_name, is_auth_mode_word

    return isinstance(value, str) and is_auth_mode_key_name(key) and is_auth_mode_word(value)


def _is_plain_detail(key: str, value: Any, path: _Path, above: int) -> bool:
    """Whether ``key`` in a block of credentials says something else: a mode, a port, a name."""
    called = (
        key.lower() in _ENTRY_NAMES - {"key"} and isinstance(value, str) and not _made_up(value)
    )
    if above == _CREDENTIALS:
        return called and _is_entry(path)
    if isinstance(value, (str, bytes, dict, list)):
        return called or _is_mode(key, value)
    return _LAST_WORDS.isdisjoint(_last_word(key))


def _is_entry_name(key: str, block: Mapping[str, Any]) -> bool:
    """Whether ``key`` holds the name of what stands beside it in ``block``, an entry."""
    values = {other.lower() for other in block}
    return key.lower() in _ENTRY_NAMES and not _ENTRY_VALUES.isdisjoint(values)


def _names_a_secret(block: Mapping[str, Any]) -> bool:
    return any(
        _is_entry_name(key, block)
        and isinstance(name, str)
        and _what_it_says(name, "", first=False) != _NOTHING
        for key, name in block.items()
    )
