# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The objects a Snowflake module creates that an apply adopts when they already exist.

An apply that lost its state, or a product whose objects were made by hand or by an older
release, would fail at ``tofu apply`` with "already exists" for each object the module
creates. ``tofu import`` of the object first records it in state, and the plan then updates it
in place when its attributes differ.

The blocks are read from the resources :meth:`SnowflakeIacPlugin.emit` returns, so an address
is the one the emitter wrote and cannot drift from it. Each id is the quoted path the provider
takes for the type (``"DB"."SCHEMA"."NAME"``); a name that cannot be quoted gets no block.

What is adopted: a task and a row access policy, and only in a database and a schema the module
creates. In a database or a schema the product only references, another product may own an
object of that name, and adopting it would let this one rewrite it, so an apply stops on it
instead. A database or a schema this state already holds says nothing about an object in it
either, so each block names its object, and the engine asks it: the module writes the product's
marker on every task and row access policy it creates (:func:`mark_adopted`), one that carries
it is re-attached, and any other is taken over only with ``--adopt-tables``
(:mod:`snowflake_ownership`). A task takes the run state the contract declares: the plan
suspends an adopted task that is running when the contract does not resume it, and starts one
that is suspended when it does.

What is not, and why:

* A view of the ``views`` list. The provider re-creates a view after an import (``CREATE OR
  REPLACE VIEW``), and a tag or a row access policy set on it outside forge does not survive
  that, so the apply stops on it and :mod:`snowflake_brownfield` says how to go on.
* A warehouse. The ownership check that runs before every apply reads the import candidates
  to see whether a container changed hands, and a warehouse candidate that does not exist yet
  looks like a change from referenced to owned, so a product with state that adds an owned
  warehouse would be stopped.
* A stream. After an import the provider's plan updates it, and it runs that as a re-create,
  which drops the changes the stream has not delivered yet.
* A masking policy. After an import the provider's plan replaces it.
* An external volume and a Glue catalog integration. They are account level, and what the
  plan does after an import has not been checked.
* A procedure and a function (their import id carries the argument signature, and Snowflake
  does not return every attribute, so most of their settings would force a re-create after an
  import) and the column masking application (the provider has no import for it).
  :mod:`snowflake_brownfield` says so when an apply fails on one of them.
* Grants and tag associations, which an apply creates again without error.
* What ``discover_imports`` already adopts by itself.
"""

from __future__ import annotations

import contextlib
import logging
import re
from contextvars import ContextVar
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Set, Tuple

from ..._errors import spell
from ..naming import TofuExpr
from .snowflake_identifiers import identifier_problem, quoted_path
from .snowflake_ownership import marker_line, with_marker

_LOG = logging.getLogger(__name__)

#: The types adopted: the id is the quoted database, schema and name.
ADOPTED_TYPES = (
    "snowflake_task",
    "snowflake_row_access_policy",
)

_NAME_REFERENCE = re.compile(r"\$\{(snowflake_\w+)\.(\w+)\.name\}")
_READING: ContextVar[bool] = ContextVar("snowflake_adoption_reading", default=False)


@contextlib.contextmanager
def reading_addresses() -> Iterator[None]:
    """Mark the module as emitted only to read its addresses. The apply emits it for real, so
    what no address reads is left out of the read: the warning that emit logs for a
    reference-only view is not logged again for each read, and a table's comment, which dumps the
    whole contract, is not built (:func:`is_reading_addresses`). Whatever is emitted under the
    mark is for reading addresses only, never for writing a module."""
    token = _READING.set(True)
    try:
        yield
    finally:
        _READING.reset(token)


def is_reading_addresses() -> bool:
    """Whether the module is being emitted only to read its addresses."""
    return _READING.get()


def _text(value: Any) -> str:
    """The name as text, or ``""`` for a value that is not a name."""
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return ""
    return str(value)


def _resolved(resources: Mapping[str, Any], value: Any) -> str:
    """The name a body holds for its database or schema: the literal, or, for the emitter's own
    reference (a ``TofuExpr``: ``${snowflake_schema.<key>.name}``), the ``name`` of the resource
    it points at. A string of that shape that comes from the contract is a literal, and so is
    an emitter reference of a shape this module does not read, which names nothing (``""``)."""
    text = _text(value)
    if not isinstance(value, TofuExpr):
        return text
    match = _NAME_REFERENCE.fullmatch(text)
    if not match:
        return ""
    section = resources.get(match.group(1))
    body = section.get(match.group(2)) if isinstance(section, Mapping) else None
    return _text(body.get("name")) if isinstance(body, Mapping) else ""


def _created_database(resources: Mapping[str, Any], value: Any) -> str:
    """The name of the database ``value`` points at when it is the emitter's own reference to
    a database the module creates (``${snowflake_database.<key>.name}``), else ``""``. A literal
    names a database the module only references, and a string of that shape that comes from the
    contract is a literal too: only the emitter's own ``TofuExpr`` is a reference."""
    if not isinstance(value, TofuExpr) or not value.startswith("${snowflake_database."):
        return ""
    return _resolved(resources, value)


def _created_schemas(resources: Mapping[str, Any]) -> Set[Tuple[str, str]]:
    """``(database, schema)`` of every schema the module creates in a database it creates."""
    found: Set[Tuple[str, str]] = set()
    section = resources.get("snowflake_schema")
    for body in (section or {}).values() if isinstance(section, Mapping) else ():
        if isinstance(body, Mapping):
            pair = (_created_database(resources, body.get("database")), _text(body.get("name")))
            if all(pair):
                found.add(pair)
    return found


def mark_adopted(resources: Mapping[str, Any], product: Any) -> None:
    """Write ``product``'s marker on the comment of each resource of :data:`ADOPTED_TYPES`, ahead
    of a comment the body holds; an id that cannot be written as a marker writes none."""
    if marker_line(product) is None:
        return
    for kind in ADOPTED_TYPES:
        for body in (resources.get(kind) or {}).values():
            if isinstance(body, dict):
                body["comment"] = with_marker(_text(body.get("comment")), product)


def import_ids(resources: Mapping[str, Any]) -> Iterator[Tuple[str, str]]:
    """``(address, import id)`` for each adoptable object in ``resources``, in a stable order:
    those of :data:`ADOPTED_TYPES` that sit in a database and a schema the module creates and
    whose names Snowflake can take quoted (``identifier_problem``)."""
    created = _created_schemas(resources)
    for kind in ADOPTED_TYPES:
        section: Dict[str, Any] = resources.get(kind) or {}
        for key in sorted(section):
            body = section[key]
            if not isinstance(body, Mapping):
                continue
            parts = (
                _resolved(resources, body.get("database")),
                _resolved(resources, body.get("schema")),
                _text(body.get("name")),
            )
            if not all(parts) or parts[:2] not in created:
                continue
            if any(identifier_problem(part) for part in parts):
                continue
            yield f"{kind}.{key}", quoted_path(*parts)


def imports_of(
    emit: Callable[[Mapping[str, Any], Iterable[Mapping[str, Any]]], Mapping[str, Any]],
    contract: Mapping[str, Any],
    actions: Iterable[Mapping[str, Any]],
) -> List[Tuple[str, str]]:
    """:func:`import_ids` of the module ``emit`` writes for ``contract`` and ``actions``.

    Best effort, like the tags: a contract the emitter refuses is refused by the apply itself,
    so a failure here logs and returns nothing, and the apply reports the real problem."""
    try:
        with reading_addresses():
            resources = emit(contract, actions)
        return list(import_ids(resources))
    except Exception as exc:  # noqa: BLE001 - adoption is best effort; apply reports a real problem
        # The text of the failure can carry the contract's: it is spelled, and the traceback
        # goes to the debug log only.
        _LOG.warning(
            "snowflake: no import candidates from the module: %s",
            spell(f"{type(exc).__name__}: {exc}"),
        )
        _LOG.debug("snowflake: the failure behind the line above", exc_info=True)
        return []
