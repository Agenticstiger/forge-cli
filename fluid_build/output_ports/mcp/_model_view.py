# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The view of a contract or expose that a connected model may read.

The ``describe`` tool and the ``contract.yaml`` and ``expose.json`` resources hand contract
content to a model through :func:`_model_facing`. It shows a binding as ``platform``, ``format``
and ``tableReference``, shows ``<omitted>`` under a credential-named key, and masks every string
that holds a registered secret, a ``key=value`` secret or a URL password.

This module imports nothing from ``server`` or ``_handlers``; both import it.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Mapping, Optional

from ._expose_utils import _format_table_reference

#: Connection keys whose value is shown as ``<omitted>`` whatever it holds (compared in lower
#: case, without surrounding blanks). Credential-named keys (``password``, ``client_secret``,
#: ``accessToken``, ``x-api-key`` ...) follow the key-name rule of
#: :mod:`fluid_build.util.masked_values`.
_CONNECTION_KEYS = frozenset(
    {
        "connection",
        "connectionstring",
        "connection_string",
        "connectionurl",
        "connection_url",
        "jdbcurl",
        "jdbc_url",
        "dsn",
        "conn",
    }
)
_OMITTED = "<omitted>"

#: The last word of a key that names a credential itself (``password``, ``accessToken``,
#: ``x-api-key``), in the singular; :func:`_names_credentials` reads a plural (``passwords``,
#: ``apiKeys``) like it. A budget (``maxTokensPerDay``), a mode (``auth``) or a policy keeps its
#: value; strings inside them are still masked, and credential-named keys inside them are still
#: omitted.
_CREDENTIAL_NOUNS = frozenset(
    {
        "password",
        "passwd",
        "pwd",
        "passphrase",
        "secret",
        "secrets",
        "token",
        "key",
        "credential",
        "credentials",
        "apikey",
    }
)

_BINDING_FIELDS = frozenset({"platform", "provider", "format", "location"})
_DRIVE_LETTER = re.compile(r"^[A-Za-z]:[\\/]")
#: The plural of a name in capitals, written with a small ``s`` (``API_KEYs``).
_CAPITALS_IN_PLURAL = re.compile(r"[A-Z]{2}s$")


def _names_a_place(reference: str) -> bool:
    """Whether ``reference`` is a path or a URL rather than a table name."""
    return (
        "://" in reference
        or reference.startswith(("/", "~", "\\"))
        or bool(_DRIVE_LETTER.match(reference))
    )


def _as_text(value: Any) -> Optional[str]:
    return value if isinstance(value, str) else None


def _table_reference(binding: Mapping[str, Any], location: Mapping[str, Any]) -> Optional[str]:
    """The table a model queries: the helper's reference, or the table name when that reference
    is the file path or any other path or URL. ``None`` when no table name exists."""
    reference = _format_table_reference(binding, location)
    path = location.get("path")
    if reference != path and not _names_a_place(reference):
        return reference
    for name in (location.get("table"), location.get("name")):
        if isinstance(name, str) and name and not _names_a_place(name):
            return name
    return None


def _binding_summary(binding: Mapping[str, Any]) -> Dict[str, Any]:
    """The part of a binding a model may read, as the ``describe`` tool shows it:
    ``platform``, ``format`` and ``tableReference``. The location (a host, a path, options) and
    every other field stay out; the table reference is the table's name, for BigQuery and
    Snowflake with the project or database and the schema, and one that is a file path or a URL
    reads as the table name."""
    location = binding.get("location")
    return {
        "platform": _as_text(binding.get("platform") or binding.get("provider")),
        "format": _as_text(binding.get("format")),
        "tableReference": _table_reference(
            binding, location if isinstance(location, Mapping) else {}
        ),
    }


def _hides_value(key: Any, item: Any) -> bool:
    """Whether the value under ``key`` is shown as ``<omitted>``: a credential or connection key
    holding anything but a flag, ``null`` or an empty string, which say nothing a model should
    not read."""
    if not isinstance(key, str) or isinstance(item, bool) or item is None:
        return False
    if isinstance(item, str) and not item:
        return False
    return key.strip().lower() in _CONNECTION_KEYS or _names_credentials(key, item)


#: What stands before ``tokens`` when they are counted, and when they are credentials.
_COUNTED_TOKENS = frozenset(
    {"max", "min", "input", "output", "prompt", "completion", "total", "used", "daily"}
)
_CREDENTIAL_TOKENS = frozenset(
    {"access", "refresh", "api", "auth", "bearer", "session", "id", "service", "client", "secret"}
)


def _names_credentials(key: str, item: Any) -> bool:
    """Whether the last word of ``key`` is a credential noun, or the plural of one, and ``item``
    is no amount (:func:`_counts_tokens`). ``key`` also names other things (``primaryKey``), so
    the shared rule decides about the whole key; ``pwd`` names nothing else, and that rule knows
    the bare word only."""
    from fluid_build.util.masked_values import _KEY_WORDS, _is_credential_key

    name = key.strip()
    if _CAPITALS_IN_PLURAL.search(name):  # API_KEYs: the words of API_KEYS
        name = name[:-1] + "S"
    words = _KEY_WORDS.findall(name)
    if not words:
        return False
    last = words[-1].lower()
    if last not in _CREDENTIAL_NOUNS:
        if last[-1] != "s" or last[:-1] not in _CREDENTIAL_NOUNS:
            return False
        if last == "tokens" and _counts_tokens(words[-2].lower() if words[1:] else "", item):
            return False
        before, _, after = name.rpartition(words[-1])
        name, last = before + words[-1][:-1] + after, last[:-1]
    return last == "pwd" or _is_credential_key(name)


def _counts_tokens(before: str, item: Any) -> bool:
    """Whether ``tokens`` after the word ``before`` is an amount: ``maxTokens`` always is,
    ``accessTokens`` never, and any other (``tokens``) when ``item`` holds numbers alone."""
    if before in _COUNTED_TOKENS:
        return True
    return before not in _CREDENTIAL_TOKENS and not _holds_text(item)


def _holds_text(item: Any) -> bool:
    """Whether ``item`` is, or holds at any depth, a value that is no number and no flag."""
    if isinstance(item, Mapping):
        return any(_holds_text(value) for value in item.values())
    if isinstance(item, (list, tuple, set, frozenset)):
        return any(_holds_text(value) for value in item)
    return not (item is None or item == "" or isinstance(item, (bool, int, float)))


def _is_binding_key(key: Any) -> bool:
    return isinstance(key, str) and key.strip().lower() in ("binding", "bindings")


def _summarised(item: Any) -> Any:
    """``item`` of a ``binding`` or ``bindings`` key, reduced to the summary."""
    if isinstance(item, Mapping):
        if _BINDING_FIELDS & {str(k).strip().lower() for k in item} or not any(
            isinstance(v, Mapping) for v in item.values()
        ):
            return _binding_summary(item)
        return {k: _summarised(v) for k, v in item.items()}
    if isinstance(item, (list, tuple)):
        return [_summarised(v) for v in item]
    return _model_facing_walk(item)


def _model_facing_walk(value: Any) -> Any:
    if isinstance(value, Mapping):
        shown: Dict[Any, Any] = {}
        for key, item in value.items():
            if _is_binding_key(key) and isinstance(item, (Mapping, list, tuple)):
                shown[key] = _summarised(item)
            elif _hides_value(key, item):
                shown[key] = _OMITTED
            else:
                shown[key] = _model_facing_walk(item)
        return shown
    if isinstance(value, (list, tuple)):
        return [_model_facing_walk(item) for item in value]
    return value


def _model_facing(document: Any) -> Any:
    """``document`` as a model may read it: a binding as the ``describe`` tool shows it.

    A ``binding`` shows only ``platform``, ``format`` and ``tableReference``. A value under a
    credential-named key (``credentials``, ``password``, ``token``, ``connection``, ...) reads
    ``<omitted>``. Every string is masked for registered secrets, ``key=value`` secrets and URL
    passwords first, so the omitted marker is what stays under a credential key."""
    from fluid_build.util.masked_values import mask_emitted

    return _model_facing_walk(mask_emitted(document))
