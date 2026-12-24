# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""An Avro record gives the values its writer put in, or is refused. fastavro is the comparison."""

from __future__ import annotations

import datetime
import io
import itertools
import json
import struct
import time
import tracemalloc
import uuid
from decimal import Decimal

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from fluid_build.profiler import _avro
from fluid_build.profiler._avro import Damaged, NoRecord, Reader, Unreadable

pytestmark = pytest.mark.unit

UTC = datetime.timezone.utc


def number(n):
    """A whole number as Avro writes it."""
    n = (n << 1) ^ (n >> 63)
    out = bytearray()
    while n > 0x7F:
        out.append((n & 0x7F) | 0x80)
        n >>= 7
    out.append(n)
    return bytes(out)


def text(held):
    return number(len(held)) + held


def record(*types, name="R"):
    """A record whose fields a, b, c, ... have *types*."""
    fields = [{"name": chr(97 + at), "type": each} for at, each in enumerate(types)]
    return {"type": "record", "name": name, "fields": fields}


def logical(kind, logical_type, **more):
    return {"type": kind, "logicalType": logical_type, **more}


def read(schema, data, columns=("a",)):
    return Reader(json.dumps(schema), list(columns)).read(data)


def unreadable(schema, columns=()):
    with pytest.raises(Unreadable) as refused:
        Reader(schema if isinstance(schema, str) else json.dumps(schema), list(columns))
    assert refused.value.__cause__ is None
    return str(refused.value)


ENUM = {"type": "enum", "name": "E", "symbols": ["LOW", "HIGH"]}
FIXED = {"type": "fixed", "name": "F", "size": 3}
MONEY = logical("bytes", "decimal", precision=6, scale=2)


# --- Values -------------------------------------------------------------------------------------

SAMPLES = [
    ("null", [None]),
    ("boolean", [True, False]),
    ("int", [0, -1, 63, 64, -64, -65, 2**31 - 1, -(2**31)]),
    ("long", [0, 2**31, 2**62, 2**63 - 1, -(2**63)]),
    ("string", ["", "a", "Zürich \U0001f600", "x" * 9000]),
    (ENUM, ["LOW", "HIGH"]),
    (MONEY, [Decimal("0.00"), Decimal("-0.01"), Decimal("9999.99"), Decimal("-9999.99")]),
    (
        logical("fixed", "decimal", name="D", size=16, precision=38, scale=9),
        [Decimal("9" * 29 + "." + "9" * 9), Decimal("-1.000000000")],
    ),
    (
        logical("fixed", "decimal", name="Wide", size=512, precision=10, scale=1),
        [Decimal("0.1"), Decimal("-0.1")],
    ),
    (logical("bytes", "decimal", precision=5), [Decimal("12"), Decimal("-99999")]),
    (
        logical("int", "date"),
        [datetime.date(1970, 1, 1), datetime.date(1, 1, 1), datetime.date(9999, 12, 31)],
    ),
    (
        logical("long", "timestamp-millis"),
        [
            datetime.datetime(1, 1, 1, tzinfo=UTC),
            datetime.datetime(1969, 12, 31, 23, 59, 59, 999000, tzinfo=UTC),
            datetime.datetime(9999, 12, 31, 23, 59, 59, 999000, tzinfo=UTC),
        ],
    ),
    (
        logical("long", "timestamp-micros"),
        [
            datetime.datetime(1, 1, 1, tzinfo=UTC),
            datetime.datetime(9999, 12, 31, 23, 59, 59, 999999, tzinfo=UTC),
        ],
    ),
    (logical("long", "local-timestamp-millis"), [datetime.datetime(2024, 2, 29, 1, 2, 3, 4000)]),
    (logical("long", "local-timestamp-micros"), [datetime.datetime(2024, 2, 29, 1, 2, 3, 4)]),
    (["null", "long"], [None, 5]),
    ([ENUM, "null"], ["HIGH", None]),
    (["null", MONEY], [None, Decimal("1.50")]),
]


@pytest.mark.parametrize(
    "kind, values", SAMPLES, ids=[json.dumps(kind)[:40] for kind, _ in SAMPLES]
)
def test_each_type_gives_the_value_that_was_written(kind, values):
    fastavro = pytest.importorskip("fastavro")
    schema = record("string", kind, "int")
    parsed = fastavro.parse_schema(schema)
    for value in values:
        out = io.BytesIO()
        fastavro.schemaless_writer(out, parsed, {"a": "before", "b": value, "c": 7})
        got = read(schema, out.getvalue(), ("c", "b", "a"))
        theirs = fastavro.schemaless_reader(io.BytesIO(out.getvalue()), parsed, None)
        assert got == [7, value, "before"] == [theirs["c"], theirs["b"], theirs["a"]]
        assert type(got[1]) is type(value) and str(got[1]) == str(value)


def test_a_uuid_is_its_text():
    held = str(uuid.uuid4())
    fixed = record(logical("fixed", "uuid", name="U", size=16))
    assert read(fixed, uuid.UUID(held).bytes) == [held]
    assert Reader(json.dumps(record(FIXED | {"logicalType": "uuid"})), ["a"]).refused == {
        "a": "bytes"
    }
    kind = record(logical("string", "uuid"))
    assert read(kind, text(held.encode())) == [held]
    assert read(kind, text(held.upper().encode())) == [held]


def test_a_logical_type_that_does_not_fit_is_the_type_under_it():
    for kind in (
        logical("string", "date"),
        logical("string", "of-our-own"),
        logical("string", ["date"]),
    ):
        assert read(record(kind), b"\x02x") == ["x"]
    for stated in (
        {},
        {"precision": 0},
        {"precision": 2, "scale": 3},
        {"precision": "9"},
        {"precision": True},
        {"precision": 1001},
    ):
        kind = record(logical("bytes", "decimal", **stated))
        assert Reader(json.dumps(kind), ["a"]).refused == {"a": "bytes"}


# --- Random schemas and records, against fastavro -----------------------------------------------

LEAVES = {
    "null": st.none(),
    "boolean": st.booleans(),
    "int": st.integers(-(2**31), 2**31 - 1),
    "long": st.integers(-(2**63), 2**63 - 1),
    "float": st.floats(width=32, allow_nan=False),
    "double": st.floats(allow_nan=False),
    "bytes": st.binary(max_size=9),
    "string": st.text(max_size=9),
    "decimal": st.integers(-999_999, 999_999).map(lambda held: Decimal(f"{held}E-2")),
    "date": st.dates(),
    "timestamp-millis": st.datetimes(timezones=st.just(UTC)).map(
        lambda held: held.replace(microsecond=held.microsecond // 1000 * 1000)
    ),
    "timestamp-micros": st.datetimes(timezones=st.just(UTC)),
    "local-timestamp-micros": st.datetimes(),
    "uuid": st.uuids().map(str),
}
_leaf = st.sampled_from(
    ["null", "boolean", "int", "long", "float", "double", "bytes", "string", MONEY]
    + [logical("int", "date"), logical("string", "uuid")]
    + [logical("long", name) for name in LEAVES if "timestamp" in name]
) | st.sampled_from(
    [
        {"type": "enum", "symbols": ["A", "B", "C"]},
        {"type": "fixed", "size": 3},
        {"type": "fixed", "size": 4, "logicalType": "decimal", "precision": 6, "scale": 2},
    ]
)


def _holding(inner):
    return st.one_of(
        inner.map(lambda each: {"type": "array", "items": each}),
        inner.map(lambda each: {"type": "map", "values": each}),
        st.lists(inner, max_size=3).map(lambda each: record(*each)),
        st.sampled_from(["int", "string", "boolean", MONEY, logical("int", "date")]).map(
            lambda each: ["null", each]
        ),
        st.just(["null", "long", "string"]),
    )


KINDS = st.recursive(_leaf, _holding, max_leaves=6)


def _named(kind, names):
    """*kind* with a name of its own for each type that needs one."""
    if isinstance(kind, list):
        return [_named(each, names) for each in kind]
    if isinstance(kind, str):
        return kind
    kind = dict(kind)
    if kind["type"] in ("record", "enum", "fixed"):
        kind["name"] = f"N{next(names)}"
    for part in ("items", "values"):
        if part in kind:
            kind[part] = _named(kind[part], names)
    if "fields" in kind:
        kind["fields"] = [{**each, "type": _named(each["type"], names)} for each in kind["fields"]]
    return kind


def _values(kind):
    if isinstance(kind, list):
        return st.one_of(*map(_values, kind))
    if isinstance(kind, str):
        return LEAVES[kind]
    if kind.get("logicalType"):
        return LEAVES[kind["logicalType"]]
    if kind["type"] == "record":
        return st.fixed_dictionaries(
            {each["name"]: _values(each["type"]) for each in kind["fields"]}
        )
    if kind["type"] == "array":
        return st.lists(_values(kind["items"]), max_size=3)
    if kind["type"] == "map":
        return st.dictionaries(st.text(max_size=3), _values(kind["values"]), max_size=3)
    if kind["type"] == "enum":
        return st.sampled_from(kind["symbols"])
    return st.binary(min_size=kind["size"], max_size=kind["size"])


@st.composite
def _written(draw):
    """A schema with five columns, and one record of it."""
    schema = _named(record(*draw(st.lists(KINDS, min_size=5, max_size=5))), itertools.count())
    return schema, draw(_values(schema))


def _reader(schema):
    """A reader of every column that can be profiled, and their names."""
    every = Reader(json.dumps(schema), list("abcde"))
    taken = [name for name in "abcde" if name not in every.refused]
    return Reader(json.dumps(schema), taken), taken


def _takes_no_byte(kind):
    if isinstance(kind, dict) and kind["type"] == "record":
        return all(_takes_no_byte(each["type"]) for each in kind["fields"])
    return kind == "null"


def _counts_nothing(kind):
    """Whether a list in *kind* has items that take no byte: the two readers are not compared on
    those."""
    if isinstance(kind, list):
        return any(map(_counts_nothing, kind))
    if isinstance(kind, str):
        return False
    if kind["type"] == "array" and _takes_no_byte(kind["items"]):
        return True
    parts = [
        kind.get("items"),
        kind.get("values"),
        *(each["type"] for each in kind.get("fields", [])),
    ]
    return any(_counts_nothing(each) for each in parts if each is not None)


def _without_logical(kind):
    """*kind* as it is read over: a date nobody asked for may lie past the year 9999."""
    if isinstance(kind, list):
        return [_without_logical(each) for each in kind]
    if isinstance(kind, str):
        return kind
    kind = {name: held for name, held in kind.items() if name != "logicalType"}
    for part in ("items", "values"):
        if part in kind:
            kind[part] = _without_logical(kind[part])
    if "fields" in kind:
        kind["fields"] = [
            {**each, "type": _without_logical(each["type"])} for each in kind["fields"]
        ]
    return kind


def _as_ours(value):
    return str(value) if isinstance(value, uuid.UUID) else value


@settings(max_examples=400, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(_written(), st.data())
def test_a_record_is_read_as_fastavro_reads_it_or_refused(written, data):
    """What was written comes back, a record cut short or with a byte too many is refused, and
    whatever is read from a damaged one is what fastavro reads."""
    fastavro = pytest.importorskip("fastavro")
    schema, row = written
    parsed = fastavro.parse_schema(schema)
    reader, taken = _reader(schema)
    out = io.BytesIO()
    fastavro.schemaless_writer(out, parsed, row)
    held = out.getvalue()
    assert reader.read(held) == [row[name] for name in taken]
    with pytest.raises(Damaged):
        reader.read(held + b"\x00")
    if not held:
        return
    with pytest.raises(Damaged):
        reader.read(held[: data.draw(st.integers(0, len(held) - 1))])
    at = data.draw(st.integers(0, len(held) - 1))
    damaged = held[:at] + data.draw(st.binary(min_size=1, max_size=1)) + held[at + 1 :]
    try:
        ours = reader.read(damaged)
    except Damaged:
        return
    if not _counts_nothing(schema):
        for each in schema["fields"]:
            if each["name"] not in taken:
                each["type"] = _without_logical(each["type"])
        parsed = fastavro.parse_schema(schema)
        theirs = fastavro.schemaless_reader(io.BytesIO(damaged), parsed, None)
        assert ours == [_as_ours(theirs[name]) for name in taken]


@pytest.mark.parametrize(
    "kind, data, theirs, why",
    [
        (ENUM, number(-1), "HIGH", "an index of -1 is no symbol, and not the last one"),
        (["null", "long"], number(-1) + number(7), 7, "an index of -1 is no branch"),
        ("boolean", b"\x07", True, "a boolean is the byte 0 or 1"),
        ("int", number(2**40), 2**40, "an int has 32 bits"),
        ("long", b"\xfe" + b"\xff" * 9 + b"\x01", None, "a long has 64 bits"),
        (
            MONEY,  # 123456.78, which fastavro rounds to the six digits stated
            text((12_345_678).to_bytes(4, "big")),
            Decimal("123457"),
            "a decimal holds no more digits than its type states",
        ),
        ("int", number(1) + b"\x00", 1, "a byte is left over after the last field"),
    ],
    ids=lambda each: each if isinstance(each, str) and " " in each else "",
)
def test_what_fastavro_reads_and_this_reader_refuses(kind, data, theirs, why):
    fastavro = pytest.importorskip("fastavro")
    with pytest.raises(Damaged):
        read(record(kind), data)
    parsed = fastavro.parse_schema(record(kind))
    held = fastavro.schemaless_reader(io.BytesIO(data), parsed, None)["a"]
    assert theirs is None or held == theirs, why


# --- Records that do not fit --------------------------------------------------------------------


@pytest.mark.parametrize(
    "kind, data",
    [
        (ENUM, number(-1)),  # the last symbol, to a reader that counts from the end
        (ENUM, number(2)),
        (["null", "long"], number(-1) + number(7)),
        (["null", "long"], number(2) + number(7)),
        ([], number(0)),
        ("boolean", b"\x02"),
        ("int", number(2**31)),
        ("int", number(-(2**31) - 1)),
        ("long", b"\xff" * 9 + b"\x02"),  # 65 bits
        ("long", b"\xff" * 10 + b"\x01"),
        ("long", b"\x80" * 40 + b"\x00"),
        ("string", number(-1) + b"x"),
        ("string", number(2) + b"x"),
        ("string", number(2**62) + b"x"),
        ("string", b"\x02\xff"),
        ("bytes", number(-1)),
        (FIXED, b"ab"),
        ("float", b"abc"),
        ("double", b"abcdefg"),
        ({"type": "array", "items": "int"}, number(1)),
        ({"type": "array", "items": "int"}, number(2**62) + b"\x00"),
        ({"type": "array", "items": "int"}, number(-1) + number(2) + number(5) + number(0)),
        ({"type": "array", "items": "int"}, number(-1) + number(-1) + number(5) + number(0)),
        ({"type": "map", "values": "int"}, number(1) + text(b"\xff") + number(5) + number(0)),
        ({"type": "map", "values": "int"}, number(1) + number(-1) + number(5) + number(0)),
    ],
    ids=lambda each: each.hex()[:24] if isinstance(each, bytes) else json.dumps(each)[:30],
)
def test_a_damaged_record_is_refused_never_read_as_another_value(kind, data):
    """Whether the column is asked for or read over."""
    can_be_asked = not Reader(json.dumps(record(kind)), ["a"]).refused
    for columns in [(), ("a",)][: 1 + can_be_asked]:
        with pytest.raises(Damaged) as refused:
            read(record(kind), data, columns)
        assert refused.value.args == () and refused.value.__cause__ is None


@pytest.mark.parametrize(
    "kind, data",
    [
        (MONEY, text(b"")),
        (MONEY, text((1_000_000).to_bytes(4, "big"))),  # seven digits, and it states six
        (logical("int", "date"), number(2_932_897)),  # the first day of the year 10000
        (logical("int", "date"), number(-719_163)),
        (logical("long", "timestamp-millis"), number(253_402_300_800_000)),
        (logical("long", "timestamp-micros"), number(-(2**63))),
        (logical("string", "uuid"), text(b"")),
        (logical("string", "uuid"), text(b"{" + b"0" * 32 + b"}")),
        (logical("string", "uuid"), text(b"0" * 36)),
    ],
    ids=lambda each: each.hex()[:24] if isinstance(each, bytes) else each["logicalType"],
)
def test_a_value_its_type_cannot_hold_is_refused_only_where_it_is_asked_for(kind, data):
    with pytest.raises(Damaged):
        read(record(kind, "int"), data + number(3))
    assert read(record(kind, "int"), data + number(3), "b") == [3]
    listed = {"type": "array", "items": ["null", kind]}
    assert read(record(listed, "int"), number(1) * 2 + data + number(0) + number(3), "b") == [3]


def test_an_optional_record_is_a_union_of_it_and_a_null():
    for schema, null, held in (
        (["null", record("int")], number(0), number(1) + number(7)),
        ([record("int"), "null"], number(1), number(0) + number(7)),
    ):
        assert read(schema, held) == [7]
        with pytest.raises(NoRecord):
            read(schema, null)
        for data in (null + b"\x00", number(2) + number(7), number(-1) + number(7), b""):
            with pytest.raises(Damaged) as refused:
                read(schema, data)
            assert not isinstance(refused.value, NoRecord)
    assert "is not a record" in unreadable(["null", record("int"), record("int", name="S")])
    assert "is not a record" in unreadable(["null", "null"])


def test_a_list_in_blocks_with_their_sizes_is_read_over():
    items = number(5) + number(600)
    blocks = number(-2) + number(len(items)) + items + number(1) + number(7) + number(0)
    assert read(record({"type": "array", "items": "int"}, "int"), blocks + b"\x0e", "b") == [7]


def test_a_count_of_items_that_take_no_byte_asks_for_no_work():
    for item in ("null", {"type": "record", "name": "Nothing", "fields": []}):
        started = time.process_time()
        data = number(2**62) + number(0)
        assert read(record({"type": "array", "items": item}, "null"), data, "b") == [None]
        assert time.process_time() - started < 0.5


def test_many_fields_that_take_no_byte_cost_a_list_nothing():
    fields = [{"name": f"f{at}", "type": "null"} for at in range(5000)]
    item = {"type": "record", "name": "Wide", "fields": [*fields, {"name": "x", "type": "boolean"}]}
    reader = Reader(json.dumps(record({"type": "array", "items": item})), [])
    data = number(200_000) + b"\x01" * 200_000 + number(0)
    started = time.process_time()
    reader.read(data)
    assert time.process_time() - started < 5  # 200,000 steps, not a thousand million


# --- Schemas that are not read ------------------------------------------------------------------


def _nested(depth, inner="int"):
    for _ in range(depth):
        inner = {"type": "array", "items": inner}
    return inner


@pytest.mark.parametrize(
    "schema, said",
    [
        ("", "is not JSON"),
        ("[" * 200_000, "is not JSON"),
        ('"string"', "is not a record"),
        ([record("int")], "is not a record"),
        ({"type": "record", "name": "R"}, "a record without a list of fields"),
        ({"type": "record", "fields": []}, "a type without a name"),
        ({"type": "record", "name": "R", "fields": [{"type": "int"}]}, "a field without a name"),
        (record("later"), "names a type it does not define"),
        (record("R"), "refers to itself, which is not supported yet"),
        (record(["null", "R"]), "refers to itself"),
        (record(record({"type": "map", "values": "S"}, name="S")), "refers to itself"),
        (record(FIXED, FIXED), "defines one name twice"),
        (record({**FIXED, "size": -1}), "a fixed type without a size"),
        (record({**FIXED, "size": True}), "a fixed type without a size"),
        (record({**ENUM, "symbols": "AB"}), "an enum without a list of symbols"),
        (record({**ENUM, "symbols": ["\ud800"]}), "symbols are not text"),
        (record({**ENUM, "symbols": ["A", "B", "A"]}), "names one symbol twice"),
        (record({**ENUM, "symbols": ["A" * 1001]}), "a name of more than 1000 characters"),
        (record("int", name="N" * 1001), "a name of more than 1000 characters"),
        ({**record("int", name="N" * 500), "namespace": "s" * 500}, "a name of more than 1000"),
        ({**record("x" * 500), "namespace": "s" * 500}, "a name of more than 1000"),
        ({"type": "record", "name": "R", "fields": [{"name": "n" * 1001, "type": "int"}]}, "1000"),
        (record(None), "a type that is not one of Avro's"),
        (record({"type": ["int"]}), "a type that is not one of Avro's"),
        (record(_nested(31)), "nests more than 32 deep"),
        ({"type": "record", "name": "R", "fields": record("int")["fields"] * 2}, "one field twice"),
    ],
    ids=lambda each: str(each)[:40],
)
def test_a_schema_that_cannot_be_read_is_refused(schema, said):
    assert said in unreadable(schema)


def test_the_largest_depth_and_size_are_read():
    read(record(_nested(30)), number(0), ())
    schema = record(*["int"] * 3)
    schema["fields"] = [{"name": f"f{at}", "type": "int"} for at in range(_avro.MAX_TYPES)]
    assert read(schema, b"\x02" * _avro.MAX_TYPES, ["f9999"]) == [1]
    schema["fields"].append({"name": "one", "type": "int"})
    assert "holds more than 10000 types" in unreadable(schema)


def test_too_many_branches_are_given_up_before_they_are_all_made():
    started = time.process_time()
    assert "more than 10000 types" in unreadable(record(["R2", *["null"] * 200_000][1:]))
    assert time.process_time() - started < 2


def test_a_long_namespace_is_not_held_for_every_type():
    enums = [{"type": "enum", "name": f"e{at}", "symbols": []} for at in range(3000)]
    tracemalloc.start()
    try:
        assert "a name of more than" in unreadable({**record(enums), "namespace": "s" * 100_000})
        assert tracemalloc.get_traced_memory()[1] < 20_000_000  # 300 MB, were each name held
    finally:
        tracemalloc.stop()


def test_a_name_used_again_counts_each_time():
    """Twenty types that each hold the one before twice would be a million types written out."""
    kind = {"type": "record", "name": "T0", "fields": [{"name": "x", "type": "int"}]}
    for at in range(1, 20):
        fields = [{"name": "x", "type": kind}, {"name": "y", "type": f"T{at - 1}"}]
        kind = {"type": "record", "name": f"T{at}", "fields": fields}
    assert "holds more than 10000 types" in unreadable(record(kind))


def test_a_name_used_again_brings_its_depth():
    deep = {"type": "record", "name": "Deep", "fields": [{"name": "x", "type": _nested(20)}]}
    assert "nests more than 32 deep" in unreadable(record(deep, _nested(15, "Deep")))


def test_names_are_found_in_their_namespace():
    inner = {**FIXED, "namespace": "one"}
    used = {"type": "record", "name": "two.U", "fields": [{"name": "x", "type": "one.F"}]}
    own = {"type": "record", "name": "V", "fields": [{"name": "x", "type": "F"}]}
    schema = {**record(inner, used, "int"), "namespace": "one"}
    assert read(schema, b"abcdef\x04", "c") == [2]
    assert read({**record(inner, own, "int"), "namespace": "one"}, b"abcdef\x04", "c") == [2]
    assert "does not define" in unreadable({**record(inner, own), "namespace": "three"})
    # Java writes a type without a namespace, inside one, and names it so again
    bare = {**record({**FIXED, "namespace": ""}, "F", "int"), "namespace": "one"}
    assert read(bare, b"abcdef\x04", "c") == [2]


# --- Columns ------------------------------------------------------------------------------------


def test_a_column_that_cannot_be_profiled_says_why_and_the_others_are_read():
    kinds = {
        "bytes": "bytes",
        "float": "float",
        "double": "double",
        "list": {"type": "array", "items": "int"},
        "map": {"type": "map", "values": "int"},
        "record": record("int", name="Inner"),
        "time": logical("int", "time-millis"),
        "nanos": logical("long", "timestamp-nanos"),
        "two": ["null", "int", "string"],
        "maybe": ["null", "double"],
        "fixed": FIXED,
    }
    fields = [{"name": name, "type": kind} for name, kind in kinds.items()]
    schema = {"type": "record", "name": "R", "fields": [*fields, {"name": "id", "type": "int"}]}
    reader = Reader(json.dumps(schema), [*kinds, "id", "gone"])
    assert reader.absent == ["gone"]
    assert reader.refused == {
        "bytes": "bytes",
        "float": "a float, which holds no exact number",
        "double": "a double, which holds no exact number",
        "list": "a list",
        "map": "a map",
        "record": "a nested record",
        "time": "a time of day",
        "nanos": "a timestamp in nanoseconds",
        "two": "a union of more than one type beside null",
        "maybe": "a double, which holds no exact number",
        "fixed": "bytes",
    }
    data = (
        text(b"xy")
        + struct.pack("<fd", 1.5, 2.5)
        + number(0) * 2
        + number(3)
        + number(4)
        + number(5)
        + number(2)
        + text(b"z")
        + number(0)
        + b"abc"
        + number(9)
    )
    assert read(schema, data, ["id"]) == [9]


def test_a_default_and_an_alias_give_no_value():
    field = {"name": "new", "aliases": ["old"], "type": "int", "default": 5}
    schema = {"type": "record", "name": "R", "fields": [field]}
    assert Reader(json.dumps(schema), ["new", "old"]).absent == ["old"]
    with pytest.raises(Damaged):
        read(schema, b"", ["new"])


def test_a_column_is_found_by_its_normalised_name():
    schema = {"type": "record", "name": "R", "fields": [{"name": "cafe\u0301", "type": "int"}]}
    assert read(schema, number(4), ["caf\u00e9"]) == [4]
