# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The columns of one Avro record, read with the schema its writer used, for the profiler.

Follows the Avro specification 1.12.0 (https://avro.apache.org/docs/1.12.0/specification/); each
part below names the section it follows. :class:`Reader` turns a schema into a list of
steps once, and runs it on each record. A column nobody asked for is read over, not built. No
default and no alias is applied: only what the record holds becomes a value.

Written here, for the few types the profiler reads, and compared with fastavro (MIT) in the tests.
A record and a schema are foreign input, and a record that does not fit its schema must not become a
value in a profile: a check in front of a general reader could not see that without decoding
everything before it. So a schema has a largest depth and size here, each step moves on by at least
one byte, and a record that does not fit its schema to the last byte is refused.

No message holds a value or the schema's text: a refusal names the column, or says what the
schema is.
"""

from __future__ import annotations

import json
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

__all__ = ["Damaged", "NoRecord", "Reader", "Unreadable"]

#: The deepest nesting of a schema, and the most types it holds with every name written out.
MAX_DEPTH = 32
MAX_TYPES = 10_000

#: The longest name of a type (its namespace with it), a field or an enum's symbol, in characters:
#: a schema of 1 MiB would otherwise take gigabytes, by a long name used again and again.
MAX_NAME = 1000

#: The most digits a decimal may state (``sources._MOST_DIGITS``).
MOST_DIGITS = 1000

#: Reads one value: from the record and the place it starts at, to the value and the place after it.
Read = Callable[[bytes, int], Tuple[Any, int]]


class Unreadable(Exception):
    """A schema this reader does not take; the text says why, as the end of a sentence."""


class Damaged(Exception):
    """A record that does not fit its schema."""


class NoRecord(Damaged):
    """A null where a record could be."""


@dataclass(frozen=True)
class _Type:
    """One type of a schema: how to read it, and why a column can't be profiled as it, if so."""

    read: Optional[Read]  # None when it takes no byte: a null, or a record of nothing else
    refused: Optional[str] = None
    depth: int = 1
    types: int = 1
    #: How to read over it, when reading it asks for more than that its bytes fit: a column nobody
    #: asked for may hold a date past the year 9999.
    over: Optional[Read] = None

    @property
    def skip(self) -> Optional[Read]:
        return self.over or self.read


class Reader:
    """Reads *columns*, in their order, from the records written with the schema *text*."""

    def __init__(self, text: str, columns: Sequence[str]) -> None:
        try:
            schema = json.loads(text)
        except (ValueError, RecursionError):
            raise Unreadable("is not JSON that can be read") from None
        #: The record's place in a union of a null and it: how Kafka Connect writes an optional one.
        self._branch: Optional[int] = None
        if isinstance(schema, list) and len(schema) == 2 and "null" in schema:
            self._branch = 1 - schema.index("null")
            schema = schema[self._branch]
        if not isinstance(schema, dict) or schema.get("type") not in ("record", "error"):
            raise Unreadable("is not a record")
        fields = _Compiler().fields(schema)
        found: Dict[str, _Type] = {}
        for name, each in fields:
            held = unicodedata.normalize("NFC", name)
            if held in found:
                raise Unreadable("names one field twice")
            found[held] = each
        #: The columns the schema has no field for; no record of it can be read.
        self.absent = [name for name in columns if name not in found]
        #: Why each column that can't be profiled can't be, by its name.
        self.refused = {
            name: str(found[name].refused)
            for name in columns
            if name in found and found[name].refused
        }
        places = {name: at for at, name in enumerate(columns)}
        self._width = len(columns)
        self._steps = [
            (read, places.get(name, self._width))
            for name, each in found.items()
            if (read := each.read if name in places else each.skip) is not None
        ]

    def read(self, data: bytes) -> List[Any]:
        """The columns' values in the record *data*; refuses one that does not fit (Damaged)."""
        cells: List[Any] = [None] * (self._width + 1)  # the last takes what nobody asked for
        at = 0
        try:
            if self._branch is not None:
                index, at = _long(data, at)
                if index != self._branch:
                    raise NoRecord if index == 1 - self._branch and at == len(data) else Damaged
            for read, place in self._steps:
                cells[place], at = read(data, at)
        except (IndexError, UnicodeDecodeError, OverflowError, ValueError):
            raise Damaged from None
        if at != len(data):
            raise Damaged
        cells.pop()
        return cells


# ---------------------------------------------------------------------------
# The parts of a record: "Binary Encoding". Each moves on by at least one byte.
# ---------------------------------------------------------------------------


def _long(data: bytes, at: int) -> Tuple[int, int]:
    """Primitive Types, int and long: seven bits a byte, the lowest first, zigzag coded."""
    byte = data[at]
    at += 1
    if byte < 0x80:
        return (byte >> 1) ^ -(byte & 1), at
    number, shift = byte & 0x7F, 7
    while True:
        byte = data[at]
        at += 1
        number |= (byte & 0x7F) << shift
        if byte < 0x80:
            break
        shift += 7
        if shift > 63:
            raise Damaged
    if number >> 64:
        raise Damaged
    return (number >> 1) ^ -(number & 1), at


def _int(data: bytes, at: int) -> Tuple[int, int]:
    """Primitive Types, int: written as a long, and holds 32 bits."""
    number, at = _long(data, at)
    if not -(2**31) <= number < 2**31:
        raise Damaged
    return number, at


def _boolean(data: bytes, at: int) -> Tuple[bool, int]:
    """Primitive Types, boolean: one byte, 0 or 1."""
    if data[at] > 1:
        raise Damaged
    return data[at] == 1, at + 1


def _bytes(data: bytes, at: int) -> Tuple[bytes, int]:
    """Primitive Types, bytes: a long, and as many bytes."""
    length, at = _long(data, at)
    end = at + length
    if length < 0 or end > len(data):
        raise Damaged
    return data[at:end], end


def _string(data: bytes, at: int) -> Tuple[str, int]:
    """Primitive Types, string: as bytes, of UTF-8 text."""
    held, at = _bytes(data, at)
    return held.decode("utf-8"), at


def _over(size: int) -> Read:
    """Reads over *size* bytes: a float has 4, a double 8, a fixed what its schema states."""

    def read(data: bytes, at: int) -> Tuple[None, int]:
        if at + size > len(data):
            raise Damaged
        return None, at + size

    return read


def _over_all(reads: Sequence[Read]) -> Read:
    """Complex Types, records: reads over one value of each of *reads*, in turn."""

    def read(data: bytes, at: int) -> Tuple[None, int]:
        for each in reads:
            _, at = each(data, at)
        return None, at

    return read


def _over_blocks(item: Optional[Read]) -> Read:
    """Complex Types, arrays and maps: blocks of a count and that many items, up to a count of 0.

    A negative count is followed by the block's size in bytes. An item that takes no byte is only
    counted, so the count of a small record cannot ask for much work.
    """

    def read(data: bytes, at: int) -> Tuple[None, int]:
        while True:
            count, at = _long(data, at)
            if count == 0:
                return None, at
            end = None
            if count < 0:
                count = -count
                size, at = _long(data, at)
                end = at + size
            if item is not None:
                if count > len(data) - at:
                    raise Damaged
                for _ in range(count):
                    _, at = item(data, at)
            if end is not None and at != end:
                raise Damaged

    return read


def _enum(symbols: Sequence[str]) -> Read:
    """Complex Types, enums: an int, the symbol's place in the schema from 0."""

    def read(data: bytes, at: int) -> Tuple[str, int]:
        index, at = _int(data, at)
        if not 0 <= index < len(symbols):
            raise Damaged
        return symbols[index], at

    return read


def _union(branches: Sequence[Optional[Read]]) -> Read:
    """Complex Types, unions: the branch's place in the schema from 0, and its value."""

    def read(data: bytes, at: int) -> Tuple[Any, int]:
        index, at = _long(data, at)
        if not 0 <= index < len(branches):
            raise Damaged
        branch = branches[index]
        return (None, at) if branch is None else branch(data, at)

    return read


# ---------------------------------------------------------------------------
# "Logical Types": the values a Parquet file gives for them
# ---------------------------------------------------------------------------


def _then(first: Read, made: Callable[[Any], Any]) -> _Type:
    """The type whose value *made* gives for what *first* reads."""

    def read(data: bytes, at: int) -> Tuple[Any, int]:
        held, at = first(data, at)
        return made(held), at

    return _Type(read, over=first)


_DAY = date(1970, 1, 1)
_START = datetime(1970, 1, 1, tzinfo=timezone.utc)
_LOCAL_START = datetime(1970, 1, 1)


def _day(days: int) -> date:
    return _DAY + timedelta(days=days)


def _moment(start: datetime, unit: str) -> Callable[[int], datetime]:
    return lambda count: start + timedelta(**{unit: count})


def _uuid(text: str) -> str:
    held = str(uuid.UUID(text))
    if held != text.lower():  # another way to write one, which a file's UUID column has no room for
        raise Damaged
    return held


def _decimal(precision: int, scale: int) -> Callable[[bytes], Decimal]:
    limit = 10**precision

    def made(held: bytes) -> Decimal:
        if not held:
            raise Damaged
        unscaled = int.from_bytes(held, "big", signed=True)
        if not -limit < unscaled < limit:
            raise Damaged
        return Decimal(f"{unscaled}E-{scale}")

    return made


#: The types of one word, by whether a column can be profiled as each.
_PLAIN: Mapping[str, _Type] = {
    "null": _Type(None),
    "boolean": _Type(_boolean),
    "int": _Type(_int),
    "long": _Type(_long),
    "string": _Type(_string),
    "bytes": _Type(_over_all([_bytes]), "bytes"),
    "float": _Type(_over(4), "a float, which holds no exact number"),
    "double": _Type(_over(8), "a double, which holds no exact number"),
}

#: The logical types that stand for a value of their own, by the type under them.
_LOGICAL: Mapping[Tuple[str, str], _Type] = {
    ("int", "date"): _then(_int, _day),
    ("long", "timestamp-millis"): _then(_long, _moment(_START, "milliseconds")),
    ("long", "timestamp-micros"): _then(_long, _moment(_START, "microseconds")),
    ("long", "local-timestamp-millis"): _then(_long, _moment(_LOCAL_START, "milliseconds")),
    ("long", "local-timestamp-micros"): _then(_long, _moment(_LOCAL_START, "microseconds")),
    ("string", "uuid"): _then(_string, _uuid),
    ("int", "time-millis"): _Type(_int, "a time of day"),
    ("long", "time-micros"): _Type(_long, "a time of day"),
    ("long", "timestamp-nanos"): _Type(_long, "a timestamp in nanoseconds"),
    ("long", "local-timestamp-nanos"): _Type(_long, "a timestamp in nanoseconds"),
}


class _Compiler:
    """Turns the parts of one schema into types ("Schema Declaration"), and holds the names it has
    defined ("Names")."""

    def __init__(self) -> None:
        self._named: Dict[str, Optional[_Type]] = {}  # None while a name is being defined

    def fields(self, schema: Mapping[str, Any]) -> List[Tuple[str, _Type]]:
        """The name and type of each field of the record at the top."""
        full, space = _name_of(schema, "")
        self._named[full] = None
        return self._fields(schema, space, 1)

    def _fields(self, schema: Mapping[str, Any], space: str, depth: int) -> List[Tuple[str, _Type]]:
        fields = schema.get("fields")
        if not isinstance(fields, list):
            raise Unreadable("holds a record without a list of fields")
        names: List[str] = []
        for each in fields:
            if not isinstance(each, dict) or not isinstance(each.get("name"), str):
                raise Unreadable("holds a field without a name")
            names.append(_short(each["name"]))
        held = self._types([each.get("type") for each in fields], space, depth + 1)
        return list(zip(names, held, strict=True))

    def _types(self, schemas: Sequence[Any], space: str, depth: int) -> List[_Type]:
        """The types of the parts of one schema, given up as soon as they are too many."""
        found: List[_Type] = []
        types = 0
        for each in schemas:
            found.append(self._type(each, space, depth))
            types += found[-1].types
            if types > MAX_TYPES:
                raise Unreadable(f"holds more than {MAX_TYPES} types")
        return found

    def _type(self, schema: Any, space: str, depth: int) -> _Type:
        found = self._made(schema, space, depth)
        # a name used again brings the depth of what it names
        if depth + found.depth - 1 > MAX_DEPTH:
            raise Unreadable(f"nests more than {MAX_DEPTH} deep")
        if found.types > MAX_TYPES:
            raise Unreadable(f"holds more than {MAX_TYPES} types")
        return found

    def _made(self, schema: Any, space: str, depth: int) -> _Type:
        if depth > MAX_DEPTH:
            raise Unreadable(f"nests more than {MAX_DEPTH} deep")
        if isinstance(schema, str):
            return _PLAIN[schema] if schema in _PLAIN else self._by_name(schema, space)
        if isinstance(schema, list):
            return self._union(self._types(schema, space, depth + 1))
        kind = schema.get("type") if isinstance(schema, dict) else None
        if not isinstance(kind, str):
            raise Unreadable("holds a type that is not one of Avro's")
        if kind in _PLAIN:
            return _with_logical(kind, schema)
        if kind == "array":
            return _around(
                "a list", self._type(schema.get("items"), space, depth + 1), _over_blocks
            )
        if kind == "map":
            return _around(
                "a map",
                self._type(schema.get("values"), space, depth + 1),
                lambda value: _over_blocks(_over_all([_string, value] if value else [_string])),
            )
        if kind in ("record", "error", "enum", "fixed"):
            return self._defined(kind, schema, space, depth)
        return self._by_name(kind, space)

    def _by_name(self, name: str, space: str) -> _Type:
        full = name if "." in name or not space else _short(space, ".", name)
        if full not in self._named:
            full = name  # as Java reads one: a name without a namespace is written like this
        if full not in self._named:
            raise Unreadable("names a type it does not define")
        found = self._named[full]
        if found is None:
            raise Unreadable("refers to itself, which is not supported yet")
        return found

    def _defined(self, kind: str, schema: Mapping[str, Any], space: str, depth: int) -> _Type:
        full, inner = _name_of(schema, space)
        if full in self._named or full in _PLAIN:
            raise Unreadable("defines one name twice")
        self._named[full] = None
        if kind == "enum":
            made = _Type(_enum(_symbols(schema.get("symbols"))))
        elif kind == "fixed":
            made = _fixed(schema)
        else:
            held = [each for _, each in self._fields(schema, inner, depth)]
            reads = [each.skip for each in held if each.skip is not None]
            made = _Type(
                _over_all(reads) if reads else None,
                "a nested record",
                1 + max((each.depth for each in held), default=0),
                1 + sum(each.types for each in held),
            )
        self._named[full] = made
        return made

    def _union(self, branches: Sequence[_Type]) -> _Type:
        valued = [each for each in branches if each is not _PLAIN["null"]]
        refused = next((each.refused for each in valued if each.refused), None)
        if len(valued) > 1:
            refused = "a union of more than one type beside null"
        return _Type(
            _union([each.read for each in branches]),
            refused,
            1 + max((each.depth for each in branches), default=0),
            1 + sum(each.types for each in branches),
            _union([each.skip for each in branches]),
        )


def _around(what: str, inner: _Type, over: Callable[[Optional[Read]], Read]) -> _Type:
    return _Type(over(inner.skip), what, 1 + inner.depth, 1 + inner.types)


def _name_of(schema: Mapping[str, Any], space: str) -> Tuple[str, str]:
    """Names: the full name a schema defines, and the namespace of the names inside it."""
    name, given = schema.get("name"), schema.get("namespace", space)
    if not isinstance(name, str) or not name or not isinstance(given, (str, type(None))):
        raise Unreadable("defines a type without a name")
    if "." in name:
        return _short(name), name.rpartition(".")[0]
    return (_short(given, ".", name) if given else _short(name)), given or ""


def _short(*parts: str) -> str:
    """*parts* as one name; refuses a long one before it is made."""
    if sum(map(len, parts)) > MAX_NAME:
        raise Unreadable(f"holds a name of more than {MAX_NAME} characters")
    return "".join(parts)


def _symbols(symbols: Any) -> List[str]:
    if not isinstance(symbols, list) or not all(isinstance(each, str) for each in symbols):
        raise Unreadable("holds an enum without a list of symbols")
    # each record holds a symbol by its number alone, and the profile's rows hold its whole text
    if len({_short(each) for each in symbols}) < len(symbols):
        raise Unreadable("holds an enum that names one symbol twice")
    try:
        "".join(symbols).encode("utf-8")
    except UnicodeEncodeError:
        raise Unreadable("holds an enum whose symbols are not text") from None
    return symbols


def _fixed(schema: Mapping[str, Any]) -> _Type:
    size = schema.get("size")
    if type(size) is not int or size < 0:
        raise Unreadable("holds a fixed type without a size")
    if schema.get("logicalType") == "uuid" and size == 16:
        return _then(_taken(size), lambda held: str(uuid.UUID(bytes=held)))
    if schema.get("logicalType") == "decimal" and size:
        held = _decimal_type(schema, _taken(size))
        if held is not None:
            return held
    return _Type(_over(size) if size else None, "bytes")


def _taken(size: int) -> Read:
    def read(data: bytes, at: int) -> Tuple[bytes, int]:
        if at + size > len(data):
            raise Damaged
        return data[at : at + size], at + size

    return read


def _with_logical(kind: str, schema: Mapping[str, Any]) -> _Type:
    """Logical Types: a type of one word with its logical type; one that does not fit is ignored."""
    logical = schema.get("logicalType")
    if kind == "bytes" and logical == "decimal":
        return _decimal_type(schema, _bytes) or _PLAIN[kind]
    return (_LOGICAL.get((kind, logical)) if isinstance(logical, str) else None) or _PLAIN[kind]


def _decimal_type(schema: Mapping[str, Any], held: Read) -> Optional[_Type]:
    """The decimal *schema* states over *held*; ``None`` when what it states is no decimal."""
    precision, scale = schema.get("precision"), schema.get("scale", 0)
    if type(precision) is not int or type(scale) is not int or not 0 <= scale <= precision:
        return None
    if not 0 < precision <= MOST_DIGITS:
        return None
    return _then(held, _decimal(precision, scale))
