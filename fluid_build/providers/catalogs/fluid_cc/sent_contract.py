# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A contract as the Command Center gets it: with no login in it.

``fluid publish`` fills in the variables of a contract, and a variable can hold a login under a
name that does not say so (``DATABASE_URL``). The Command Center stores the contract for everybody
who may read the product, so a value that holds a login is sent as its author wrote it, with the
name of the variable. A login written into the contract itself has no name to send and is masked.
Everything else is sent filled in, and a contract without a login as it is.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple

import yaml

from fluid_build.observability.secret_redactor import is_password_entry
from fluid_build.observability.spoken_names import NO_VALUE
from fluid_build.util.credential_shapes import (
    _is_left_open,
    is_credential_entry,
    mask_shapes,
    open_header,
)
from fluid_build.util.env_templates import (
    ENV_TEMPLATE_RE,
    as_written,
    placeholder_names,
)
from fluid_build.util.masked_values import (
    _ENTRY_NAMES,
    _ENTRY_VALUES,
    _HELD,
    _PLACEHOLDER,
    _VALUE_KEYS,
    REDACTED,
    _holds_secret,
    _is_random,
    _is_reference,
    _is_secret_text,
    _key_of,
    _refers,
)
from fluid_build.util.prose_masking import hosted, mask_prose, own_secrets

#: Where a secret is kept, and no secret: ``vault://kv/library``, ``projects/p/secrets/s/...``.
_KEPT_AT = re.compile(
    r"(?!https?:)[a-z][a-z0-9+.\-]*://[^@?\s]+|projects/[^/\s]+/secrets/\S+",
    re.IGNORECASE,
)
#: What stands beside a variable and is no login: the scheme of a header, and signs.
_BESIDE = re.compile(
    r"\s*(?:(?:apikey|basic|bearer|digest|key|oauth|token)\s+(?:token=)?)?[\s:.,;'\"]*",
    re.IGNORECASE,
)
#: A placeholder of another kind, which forge fills nowhere: a default in it can be the login.
_OTHER_TEMPLATE = re.compile(r"\{\{(?!\s*(?:env|secrets?)\.[\w.\-]+\s*\}\})[^{}]*\}\}")
#: The settings of a connection that are no login, whatever they are set to.
_PLAIN_SETTINGS = frozenset(
    {"addr", "address", "catalog", "charset", "clientencoding", "database", "databasename", "db"}
    | {"dbname", "driver", "encrypt", "endpointsprotocol", "host", "hostname", "initialcatalog"}
    | {"port", "protocol", "provider", "role", "schema", "server", "servername", "ssl", "sslmode"}
    | {"timeout", "trustservercertificate", "uid", "user", "userid", "username", "warehouse"}
    | {"datasource", "defaultendpointsprotocol", "accountname", "endpointsuffix"}
)


@dataclass
class Withheld:
    """What was left out: the names of variables, and the fields that hold a login themselves."""

    variables: List[str] = field(default_factory=list)
    fields: List[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.variables or self.fields)

    def add(self, *variables: str, field: Optional[str] = None) -> None:
        self.variables.extend(name for name in variables if name not in self.variables)
        if field is not None and field not in self.fields:
            self.fields.append(field)

    def message(self) -> str:
        """One line for the operator. It holds names only."""
        sent = []
        if self.variables:
            names = ", ".join(f"{{{{ env.{name} }}}}" for name in self.variables)
            sent.append(f"{names} instead of the value")
        if self.fields:
            sent.append(f"{REDACTED} for the login written at {', '.join(self.fields)}")
        return (
            f"The Command Center gets no login from this contract: it is sent {' and '.join(sent)}. "
            "If the Command Center checks or deploys this product with that login, set up a "
            "connection there or use a secretRef in the contract."
        )


def without_logins(contract: Mapping[str, Any], withheld: Optional[Withheld] = None) -> Any:
    """``contract``, rendered, as it is sent; what is left out is added to ``withheld``. A contract
    without a login is returned itself."""
    reader = _Reader(contract, Withheld() if withheld is None else withheld)
    sent = reader.sent(contract, as_written(contract, anywhere=False))
    if sent == contract:
        return contract
    # The product is found by its id, which is no login.
    return {**sent, "id": contract["id"]} if "id" in contract else sent


def fields_without_logins(fields: Dict[str, Any], contract: Mapping[str, Any]) -> Dict[str, Any]:
    """``fields``, made from ``contract`` and sent beside it, with no login in them."""
    written = as_written({"id": contract.get("id"), "fields": fields})["fields"]
    sent: Dict[str, Any] = _Reader(contract, Withheld()).sent(fields, written)
    return sent


def sent_text(contract: Mapping[str, Any]) -> str:
    """The YAML that is sent for ``contract``: what the Command Center makes its hash of."""
    return str(yaml.safe_dump(without_logins(contract), sort_keys=False))


#: What stands for a placeholder while the text around it is masked.
_VARIABLE = "filledbyvariable"


def _names_one(key: Optional[str], value: Any) -> bool:
    """Whether ``key`` names one login by its last word: ``password``, ``api_token``, ``db_pwd``."""
    return _holds_secret(key) or is_password_entry(key, value)


def _holds_one(key: Optional[str], value: Any) -> bool:
    """The same by any word of ``key`` that the exports or an import know: ``passcode``, ``sas``,
    ``access_key``. For these ``value`` has to read as a login too."""
    return _names_one(key, value) or is_credential_entry(key, value)


def _read_under(key: Optional[str], name: Any, block: Mapping[Any, Any]) -> Optional[str]:
    """The key ``block[name]`` is read under, ``block`` being under ``key``: its own, unless the
    key above (``access_key: {value: ...}``, ``cookies: {sid: ...}``) or the name beside it
    (``{name: passcode, value: ...}``) says that it is a login."""
    own, item = _key_of(key, name, block), block[name]
    if own is None or own != name:
        return own
    plain = re.sub(r"[\s_\-]", "", own).lower() in _PLAIN_SETTINGS or _is_reference(own)
    said = [key] if own in _VALUE_KEYS or (_is_random(own, item) and not plain) else []
    if own.lower() in _ENTRY_VALUES:
        said += [called for n, called in block.items() if str(n).lower() in _ENTRY_NAMES]
    return _HELD if any(is_credential_entry(called, item) for called in said) else own


def _says_where(text: str) -> bool:
    """Whether ``text`` says where a login is kept, or that there is none: ``${LIBRARY_PASSWORD}``."""
    return bool(re.fullmatch(NO_VALUE, text) or _KEPT_AT.fullmatch(text))


#: What another setting may be set to and be no login: ``true``, ``majority``, ``30``, ``rs0``.
_PLAIN_VALUE = re.compile(r"(?:[A-Za-z]{1,12}\d{0,2}|\d{1,6})?")
#: How the text of a Kafka login begins: ``org.apache...PlainLoginModule required``.
_LOGIN_MODULE = re.compile(r"(?:[a-z]+\.)+[A-Za-z]+LoginModule\s+[a-z]+")
#: The names of settings that are written in two or three words: ``User ID``, ``Connection Timeout``.
_NAME_IN_WORDS = re.compile(
    r"\b(?:connect(?:ion)? timeout|data source|initial catalog|integrated security"
    r"|persist security info|trust server certificate|user id)(?=\s*=)",
    re.IGNORECASE,
)
#: A user and the variable that holds the password: ``reader:{{ env.WORD }}``.
_USER_AND_VARIABLE = re.compile(rf"[\w.@+\-]{{1,64}}:{_VARIABLE}")


def _is_plain_connection(text: str) -> bool:
    """Whether ``text`` is a connection whose written settings are all plain ones: a host, a user.
    ``Server={{ env.HOST }};Uid=reader;Pwd={{ env.WORD }}``, or a URL without a query of its own."""
    text = _PLACEHOLDER.sub(_VARIABLE, ENV_TEMPLATE_RE.sub(_VARIABLE, text)).strip()
    if "://" in text and re.match(r"(?!https?:)[\w+.\-:]+://\S*\Z", text, re.IGNORECASE) is None:
        return False  # a web address can hold the login in its path
    if _USER_AND_VARIABLE.fullmatch(text):
        return True
    address, _, settings = text.partition("?") if "://" in text else ("", "", text)
    if address and not settings:
        return True
    settings = _NAME_IN_WORDS.sub(lambda name: name.group().replace(" ", ""), settings)
    parts = [part for part in re.split(r"[;&]|\s(?=[\w.\-]+\s*=)", settings) if part.strip()]
    for part in parts:
        name, sign, value = part.partition("=")
        if not sign and not _LOGIN_MODULE.fullmatch(part.strip()):
            return False
        if sign and re.sub(r"[\s_\-]", "", name).lower() not in _PLAIN_SETTINGS:
            if _PLAIN_VALUE.fullmatch(value.replace(_VARIABLE, "").strip(" '\"{}")) is None:
                return False
    return bool(parts)


def _hides_variables_only(masked: str, written: str) -> bool:
    """Whether the mask over ``masked``, the filled-in text, hides nothing the author wrote. If it
    does, a login stands beside a variable that names it (``{{ env.HEADER }}: ...``) or in one text
    with a variable (``{{ env.PART }}...``), and ``written`` would show it."""
    lines, texts = masked.split("\n"), written.split("\n")
    if len(lines) != len(texts):
        lines, texts = [masked], [written]
    return all(
        _is_all_in(line, text) or _is_open_behind_the_mask(line, text)
        for line, text in zip(lines, texts, strict=True)
    )


def _is_all_in(masked: str, written: str) -> bool:
    """Whether all that stands around the variables of ``written`` can be read in ``masked``."""
    position = 0
    for part in ENV_TEMPLATE_RE.sub("\0", written).split("\0"):
        position = masked.find(part, position)
        if position < 0:
            return False
        position += len(part)
    return True


def _is_open_behind_the_mask(masked: str, written: str) -> bool:
    """Whether ``written`` has only variables where ``masked`` has a mask, with the scheme of a
    header or the name and the attributes of a cookie: ``Bearer {{ env.TOKEN }}``."""
    first, *others = masked.split(REDACTED)
    if not others or not written.startswith(first):
        return False
    rest = written[len(first) :]
    for place, shown in enumerate(others, start=1):
        end = len(rest) if place == len(others) and not shown else rest.find(shown)
        if end < 0 or not shown and place < len(others):
            return False
        hidden, rest = rest[:end], rest[end + len(shown) :]
        if hidden != REDACTED and not _is_left_open(hidden):
            return False
    return not rest


class _Reader:
    """Reads a contract as it was filled in beside the same as its author wrote it.

    The credentials this process knows decide nothing: the text and its hash are the same on every
    machine. Nor does a login that is an ordinary word (``password: postgres``) hide that word
    elsewhere."""

    def __init__(self, contract: Mapping[str, Any], withheld: Withheld) -> None:
        with hosted():
            self._secrets = tuple(s for s in own_secrets(contract) if not _says_where(s))
        self._withheld = withheld
        #: Where the author's text shows a login that only the filled-in one names.
        self._not_as_written: Set[str] = set()

    def sent(self, value: Any, written: Any) -> Any:
        """``value`` as it is sent. A login that its place names and its own key does not
        (``?sslpassword=...``, ``["--password", ...]``) is taken out first, of both texts, so the
        second reading can bring none back."""
        masked, written_masked = mask_shapes(value), mask_shapes(written)
        if masked != value:
            value = self._taken_out(value, masked, written, written_masked)
        return self.read(value, written_masked)

    def _place(self, at: str, name: Any) -> str:
        shown = mask_prose(name, self._secrets) if isinstance(name, str) else name
        return f"{at}.{shown}" if at else str(shown)

    def _taken_out(
        self, value: Any, masked: Any, written: Any, written_masked: Any, at: str = ""
    ) -> Any:
        """``value`` with the name of the variable, or the mask, where ``masked`` differs from it.
        The four have one structure: ``mask_shapes`` and ``as_written`` change texts only."""
        if masked == value:
            return value
        if isinstance(value, dict):
            return {
                name: self._taken_out(
                    item, masked[name], written[name], written_masked[name], self._place(at, name)
                )
                for name, item in value.items()
            }
        if isinstance(value, (list, tuple)):
            texts = zip(value, masked, written, written_masked, strict=True)
            return type(value)(
                self._taken_out(*four, f"{at}[{place}]") for place, four in enumerate(texts)
            )
        names = placeholder_names(written_masked) if written != value else []
        if names and _hides_variables_only(masked, written_masked):
            self._withheld.add(*names)
            if written_masked != written:
                self._withheld.add(field=at)
            return written_masked
        self._withheld.add(field=at)
        self._not_as_written.add(at)
        return masked

    def read(self, value: Any, written: Any, key: Optional[str] = None, at: str = "") -> Any:
        if isinstance(value, dict):
            out = {}
            for name, item in value.items():
                shown = mask_prose(name, self._secrets) if isinstance(name, str) else name
                place = self._place(at, name)
                if shown != name:
                    self._withheld.add(field=place)
                before = written.get(name) if isinstance(written, dict) else None
                out[shown] = self.read(item, before, _read_under(key, name, value), place)
            return out
        if isinstance(value, list):
            texts = written if isinstance(written, list) and len(written) == len(value) else value
            return [
                self.read(item, before, key, f"{at}[{place}]")
                for place, (item, before) in enumerate(zip(value, texts, strict=True))
            ]
        shown = self._judged(value, key)
        if shown == value:
            return value
        names = placeholder_names(written) if written != value else []
        if at in self._not_as_written:
            names = []
        if names:
            shown = self._judged(written, key)
            self._withheld.add(*(name for name in names if name in placeholder_names(shown)))
        if not names or shown != written:
            self._withheld.add(field=at)
        return shown

    def _in_place(self, text: str) -> str:
        """``text`` with each login in it masked and its placeholders kept, where they stand apart."""
        header = open_header(text)
        if header is not None:
            return header[0] + self._in_place(header[1])  # behind ``Cookie:`` all would go
        shown = mask_prose(text, self._secrets)
        if shown != text and _OTHER_TEMPLATE.search(text):
            return REDACTED
        placeholders = ENV_TEMPLATE_RE.findall(text)
        if shown != REDACTED or not placeholders:
            return shown
        apart = mask_prose(ENV_TEMPLATE_RE.sub(_VARIABLE, text), self._secrets).split(_VARIABLE)
        if len(apart) != len(placeholders) + 1:
            return shown  # a placeholder was hidden with what stands beside it
        kept = [match.group() for match in ENV_TEMPLATE_RE.finditer(text)]
        return "".join(part + mark for part, mark in zip(apart, [*kept, ""], strict=True))

    def _judged(self, value: Any, key: Optional[str]) -> Any:
        """``value`` under ``key`` with the login in it masked; itself when it holds none."""
        if not isinstance(value, str):
            # A count (``first_pass: 1``) is shorter than a password or a PIN.
            number = isinstance(value, (int, float)) and abs(value) >= 1000
            return REDACTED if number and _holds_one(key, value) else value
        shown = self._in_place(value)
        rest = _PLACEHOLDER.sub("", ENV_TEMPLATE_RE.sub("", value))
        if not (_holds_one(key, value) or _is_secret_text(key, value)) or _BESIDE.fullmatch(rest):
            return shown
        if _says_where(value) or _refers(key, value):
            return shown
        if rest != value and not _names_one(key, value) and _is_plain_connection(value):
            return shown  # its login is a variable, or is masked in it
        return REDACTED
