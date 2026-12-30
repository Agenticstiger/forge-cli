# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""DDL emission for forged logical models.

H3 fix (Snowflake e2e finding 06-snowflake-e2e.md): the DV2 DDL
emitter used to hard-code ``STRING`` for every column, throwing
away the source-system data types the catalog adapter populated
on :attr:`OSIField.data_type`. Operators saw ``AMOUNT_CHF STRING``,
``INVOICE_DATE STRING`` etc. instead of the correct
``NUMBER(15,2)`` / ``TIMESTAMP_TZ``. The pipeline KNEW the right
answer (every type is in ``.model.json`` under
``osi.datasets[].fields[]``) — it just discarded it at the DDL
emit boundary.

This module now builds a name → ``data_type`` lookup map from the
OSI sidecar (which the modeler populated from ``ColumnDefinition
.logical_type`` — itself populated from ``CatalogColumn.data_type``)
and honours it for every emitted column. Fallback is still
``STRING`` so callers that wire a logical draft without OSI fields
(rare in practice; only some unit tests) keep working.

The names and the types come from a catalog, a DDL file or a model's
answer, and people run these files. So a name that is not one plain
identifier is written in double quotes, and a name no quotes can hold,
or a type that is not one type, is refused with its field.
"""

from __future__ import annotations

import re
from functools import partial
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from fluid_build.copilot.schemas.data_model import (
    DimensionTable,
    FactTable,
    FieldDefinition,
    HubDefinition,
    LinkDefinition,
    SatelliteDefinition,
)
from fluid_build.copilot.schemas.stage_outputs import LogicalDraft
from fluid_build.util.dbt_jinja import QUOTED_PLAIN_NAME

_FALLBACK_TYPE = "STRING"

#: One plain identifier: written bare, as people write DDL.
_PLAIN = re.compile(r"[^\W\d][\w$]*")
#: A Google Cloud project before its dataset and table: hyphens in it need no quotes there.
_PROJECT = re.compile(r"[^\W\d]\w*(-\w+)*")
#: A table's name up to a dot that is not in quotes.
_TABLE_PART = re.compile(r"""("[^"]*"|`[^`]*`|[^."`]*)(?:\.|\Z)""")
#: The parts of a type: a word, a number, a text (``ENUM('it''s')``), the name of a field in its
#: quotes, a bracket, and what stands between two parts of a nested one.
_TYPE_PART = re.compile(r"[^\W\d]\w*|-?\d+|'(?:[^'\\]|'')*'|`[\w -]+`|\"[\w -]+\"|[()<>\[\],:.]| +")
_CLOSES = {")": "(", ">": "<", "]": "["}
#: The words that follow the first one in the types of the warehouses. Every other word there
#: (DEFAULT, AS, CHECK, ...) starts a clause of the column, which can call a function.
_TYPE_WORDS = frozenset(
    "array binary bit byte char character collate data day double for hour large local long minute "
    "month national not null object precision raw second set signed text time timestamp to unsigned "
    "varchar varying with without year zerofill zone".split()
)


def _unwritable(message: str) -> ValueError:
    from fluid_build.copilot.agents._sql_names import UnwritableName

    return UnwritableName(message)


def _name(value: str, field: str) -> str:
    """``value`` as one identifier: bare when it is a plain one, else in double quotes."""
    from fluid_build.copilot.agents._sql_names import Name, why_unwritable

    value = value.strip()
    if _PLAIN.fullmatch(value) or QUOTED_PLAIN_NAME.fullmatch(value):
        return value
    why = why_unwritable(Name(field, value, is_column=True)) if value else "it is empty"
    if why is not None:
        raise _unwritable(f"the model's {field} {value!r} cannot be written into DDL: {why}")
    return '"' + value.replace('"', '""') + '"'


def _table_name(value: str, field: str) -> str:
    """``value`` as a table, with its schema or its database and schema when it has them."""
    value = value.strip()
    parts, at = [], 0
    while at < len(value) and (found := _TABLE_PART.match(value, at)):
        parts.append(found.group(1))
        at = found.end()
    if at < len(value) or not parts or value.endswith("."):
        parts = value.split(".")
    project = len(parts) == 3 and _PROJECT.fullmatch(parts[0])
    return ".".join(
        part if project and at == 0 else _name(part, field) for at, part in enumerate(parts)
    )


def _type(value: str, column: str) -> str:
    """``value`` when it reads as one type, on one line.

    Its brackets close. Outside them stand a name and the few words that go with one, so it is no
    clause of the column and ends neither the column nor the table. It opens no string that a name
    or a type after it could close: no ``$``, and no three apostrophes in a row."""
    text = re.sub(r"\s*[\t\r\n]\s*", " ", value).strip()
    open_brackets: List[str] = []
    at, named, dotted, last = 0, False, False, ""
    for found in _TYPE_PART.finditer(text):
        part = found.group()
        if found.start() != at or "'''" in part:
            break
        if part in _CLOSES:
            if not open_brackets or open_brackets.pop() != _CLOSES[part]:
                break
        elif part in ("(", "<", "["):
            if not named:
                break
            open_brackets.append(part)
        elif not open_brackets and part.strip():
            if part == ".":
                if not named or dotted:
                    break
                dotted = True
            elif not named or dotted:
                if not (part[0].isalpha() or part[0] in '_"'):
                    break
                named, dotted = True, False
            elif part.lower() not in _TYPE_WORDS and not (last == "collate" and part[0].isalpha()):
                break
            last = "" if last == "collate" else part.lower()
        at = found.end()
    if at != len(text) or open_brackets or dotted or not named:
        raise _unwritable(
            f"the model's type {value!r} of the column {column!r} cannot be written into DDL: it "
            "does not read as one data type"
        )
    return text


def _table(name: str, field: str, columns: List[str]) -> str:
    body = ",\n  ".join(columns)
    return f"create table {_table_name(name, field)} (\n  {body}\n);\n"


def _build_type_lookup(logical: LogicalDraft) -> Dict[str, str]:
    """Index OSI field types by lower-cased column name.

    The DV2 IR (:class:`HubDefinition` / :class:`SatelliteDefinition`
    / :class:`LinkDefinition`) carries only column *names*, no
    types. The types live on :attr:`OSIField.data_type` which the
    modeler populated from ``ColumnDefinition.logical_type``.
    Index them once so the emitter can do O(1) lookups instead of
    re-walking the OSI tree for every hub/link/sat.

    Case-folded keys: catalog APIs upper-case identifiers
    (Snowflake's ``INFORMATION_SCHEMA`` returns ``CUSTOMER_ID``)
    while DV2-IR-side identifiers from the modeler are often
    lower-case (``customer_id``). Case-folding lets the lookup
    work across both shapes without forcing the modeler to
    normalise.

    The map only carries non-empty types — a missing entry should
    fall through to the ``STRING`` default, not look up an empty
    string and emit ``column ``.
    """
    out: Dict[str, str] = {}
    osi = getattr(logical, "osi", None)
    if osi is None:
        return out
    for dataset in osi.datasets or []:
        for field in dataset.fields or []:
            if not field.data_type:
                continue
            out[field.name.lower()] = field.data_type
    return out


def _columns_with_types(
    column_names: Iterable[str],
    type_lookup: Dict[str, str],
    field: str,
    *,
    default: str = _FALLBACK_TYPE,
) -> list[str]:
    """Render ``name <type>`` pairs, honouring the OSI type map."""
    rendered: list[str] = []
    for column in column_names:
        data_type = type_lookup.get(column.lower(), default)
        rendered.append(f"{_name(column, field)} {_type(data_type, column)}")
    return rendered


def emit_ddl_files(logical: LogicalDraft, *, refused: Optional[List[str]] = None) -> Dict[str, str]:
    """``{file: create table ...}`` for each table of the model.

    A table whose name, column or type cannot be written, and a second one of the same name,
    raises ``UnwritableName`` (a ``ValueError``). With ``refused``, it is left out instead, and a
    sentence on it goes in there.
    """
    files: Dict[str, str] = {}
    for name, write in _tables(logical):
        try:
            if f"{name}.sql" in files:
                raise _unwritable("the model has two tables of this name")
            files[f"{name}.sql"] = write()
        except ValueError as exc:
            if refused is None:
                raise
            refused.append(f"{name}: {exc}")
    return files


def _tables(logical: LogicalDraft) -> Iterable[Tuple[str, Callable[[], str]]]:
    """Each table's name, and what writes it."""
    types = _build_type_lookup(logical)
    if logical.technique == "data_vault_2" and logical.dv2 is not None:
        for hub in logical.dv2.hubs:
            yield hub.hub_table_name, partial(_hub, hub, types)
        for link in logical.dv2.links:
            yield link.link_table_name, partial(_link, link)
        for sat in logical.dv2.satellites:
            yield sat.satellite_table_name, partial(_satellite, sat, types)
    elif logical.dimensional is not None:
        for dimension in logical.dimensional.dimensions:
            yield dimension.name, partial(_dimension, dimension)
        for fact in logical.dimensional.facts:
            yield fact.name, partial(_fact, fact)


def _hub(hub: HubDefinition, types: Dict[str, str]) -> str:
    columns = _columns_with_types(
        hub.business_key_columns, types, "hubs[].business_key_columns"
    ) or [f"hub_id {_FALLBACK_TYPE}"]
    return _table(hub.hub_table_name, "hubs[].hub_table_name", columns)


def _link(link: LinkDefinition) -> str:
    # Link tables store hash-keys for each member hub; the
    # canonical DV2 convention is ``<hub>_hk STRING``. Hash
    # keys are fixed-width hex digests so the source-column
    # type is irrelevant — STRING / VARCHAR / TEXT all work
    # and the type_lookup wouldn't carry ``<hub>_hk`` anyway.
    columns = [
        f"{_name(f'{hub}_hk', 'links[].hubs_involved')} {_FALLBACK_TYPE}"
        for hub in link.hubs_involved
    ] or [f"link_id {_FALLBACK_TYPE}"]
    return _table(link.link_table_name, "links[].link_table_name", columns)


def _satellite(sat: SatelliteDefinition, types: Dict[str, str]) -> str:
    columns = _columns_with_types(sat.attributes, types, "satellites[].attributes") or [
        f"hash_diff {_FALLBACK_TYPE}"
    ]
    return _table(sat.satellite_table_name, "satellites[].satellite_table_name", columns)


def _dimension(dimension: DimensionTable) -> str:
    columns = _fields(dimension.attributes, "dimensions[].attributes[].name") or ["id STRING"]
    return _table(dimension.name, "dimensions[].name", columns)


def _fact(fact: FactTable) -> str:
    keys = [f"{_name(key, 'facts[].foreign_keys')} STRING" for key in fact.foreign_keys]
    columns = _fields(fact.measures, "facts[].measures[].name") + keys or ["id STRING"]
    return _table(fact.name, "facts[].name", columns)


def _fields(fields: Iterable[FieldDefinition], field: str) -> List[str]:
    return [f"{_name(one.name, field)} {_type(one.data_type, one.name)}" for one in fields]
