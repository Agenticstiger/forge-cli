# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A session build checks the table it writes to before it starts a job."""

import pytest

from fluid_build.streaming.compiler import compile_contract
from fluid_build.streaming.runtime import StreamingError
from fluid_build.streaming.target_schema import differences, physical_sql
from fluid_build.streaming.types import parse_fields

from .fake_gateway import FakeGateway
from .test_session_submit import _apply, _old_job, gateway, session, table_rows  # noqa: F401


def _inserts(gateway):
    return [s for s in gateway.statements if s.lstrip().upper().startswith("INSERT")]


def test_the_example_table_reads_as_flink_1_20_prints_it_after_iceberg(session):
    """Literals measured on a real cluster (1.18, 1.19 and 1.20 print the same text)."""
    assert table_rows(session) == [
        ("event_id", "STRING", False),
        (
            "customer",
            "ROW<`id` STRING, `address` ROW<`country` STRING, `geo` ROW<`location` "
            "ROW<`coordinates` ROW<`latitude` DOUBLE, `longitude` DOUBLE>>>>>",
            True,
        ),
        ("items", "ARRAY<ROW<`sku` STRING, `price` DECIMAL(18, 2)>>", True),
        ("attributes", "MAP<STRING NOT NULL, STRING>", True),
        ("event_time", "TIMESTAMP_LTZ(6)", True),
    ]


def test_a_matching_table_lets_the_job_start(session, gateway, tmp_path):
    (result,) = _apply(session, tmp_path)
    assert result["status"] == "running" and len(_inserts(gateway)) == 1


def _drift(rows, name, **change):
    """A copy of ``rows`` with one column's type or nullability changed."""
    out = []
    for column, kind, null in rows:
        if column == name:
            kind, null = change.get("kind", kind), change.get("null", null)
        out.append((column, kind, null))
    return out


@pytest.mark.parametrize(
    ("make", "expect"),
    [
        (lambda r: _drift(r, "event_id", kind="BIGINT"), "column 'event_id' is BIGINT"),
        (lambda r: _drift(r, "event_id", null=True), "column 'event_id' is optional"),
        (lambda r: _drift(r, "event_time", null=False), "column 'event_time' is required"),
        (
            lambda r: _drift(r, "attributes", kind="MAP<STRING NOT NULL, BIGINT>"),
            "column 'attributes' is MAP<STRING NOT NULL, BIGINT>",
        ),
        (lambda r: _drift(r, "event_time", kind="TIMESTAMP(6)"), "column 'event_time'"),
        (lambda r: r[:-1], "the table has no column 'event_time'"),
        (lambda r: r + [("extra", "INT", True)], "the table has column 'extra' the contract lacks"),
        (lambda r: [r[1], r[0], *r[2:]], "the columns are in another order"),
    ],
)
def test_a_table_that_differs_is_refused_before_any_job_starts(
    session, gateway, tmp_path, make, expect
):
    gateway.describe_rows = make(table_rows(session))
    with pytest.raises(StreamingError, match="differs from the contract") as refused:
        _apply(session, tmp_path)
    assert expect in str(refused.value)
    assert "Migrate the table" in str(refused.value)
    assert _inserts(gateway) == [] and gateway.jobs == []


def test_a_changed_plan_leaves_the_running_job_alone_when_the_table_drifted(
    session, gateway, tmp_path
):
    old = _old_job(session, gateway)
    gateway.describe_rows = _drift(table_rows(session), "event_id", kind="BIGINT")
    with pytest.raises(StreamingError, match="differs from the contract"):
        _apply(session, tmp_path)
    assert old["status"] == "RUNNING" and gateway.stopped == [] and _inserts(gateway) == []


def test_a_describe_that_cannot_be_read_is_refused_not_trusted(session, gateway, tmp_path):
    gateway.on("DESCRIBE", columns=["name", "type"], rows=[["event_id", "STRING"]])
    with pytest.raises(StreamingError, match="could not be checked") as refused:
        _apply(session, tmp_path)
    assert "No job was started" in str(refused.value)
    assert _inserts(gateway) == []


@pytest.mark.parametrize("flink", ["1.17.2", "2.0.0"])
def test_a_flink_whose_describe_was_not_read_gets_no_submit_at_all(session, tmp_path, flink):
    with FakeGateway(flink=flink) as other:
        managed = session["builds"][0]["properties"]["parameters"]["flink"]
        managed["session"]["gateway"] = other.url
        other.describe_rows = table_rows(session)
        with pytest.raises(StreamingError, match=f"Flink {flink[:4]}.*DESCRIBE"):
            _apply(session, tmp_path)
        assert _inserts(other) == [] and not other.settings


def test_the_message_holds_names_and_types_never_a_value(session, gateway, tmp_path):
    gateway.describe_rows = _drift(table_rows(session), "event_id", kind="BIGINT")
    with pytest.raises(StreamingError) as refused:
        _apply(session, tmp_path)
    text = str(refused.value)
    assert "STRING" in text and "BIGINT" in text and "token" not in text.lower()


def test_every_kind_of_type_is_written_as_describe_prints_it():
    """The same fields were created in a real Iceberg catalog and read back (see the live
    test); this pins the text for each kind."""
    fields = parse_fields(
        [
            {"name": "a", "type": "timestamp(3)", "required": True},
            {"name": "b", "type": "binary"},
            {"name": "c", "type": "decimal(38,0)"},
            {
                "name": "d",
                "type": "array",
                "element": {
                    "type": "struct",
                    "required": True,
                    "fields": [{"name": "x", "type": "date"}],
                },
            },
            {
                "name": "e",
                "type": "map",
                "required": True,
                "key": {"type": "string", "required": True},
                "value": {"type": "long", "required": True},
            },
        ]
    )
    assert [physical_sql(t) for _, t in fields] == [
        "TIMESTAMP(6)",
        "BYTES",
        "DECIMAL(38, 0)",
        "ARRAY<ROW<`x` DATE> NOT NULL>",
        "MAP<STRING NOT NULL, BIGINT NOT NULL>",
    ]
    rows = [{"name": n, "type": physical_sql(t), "null": not t.required} for n, t in fields]
    assert differences(fields, rows) == []


def test_boolean_text_in_the_null_column_is_read(session):
    (artifact,) = compile_contract(session)
    rows = [
        {"name": n, "type": physical_sql(t), "null": "FALSE" if t.required else "TRUE"}
        for n, t in artifact.target_fields
    ]
    assert differences(artifact.target_fields, rows) == []


def test_a_null_column_that_is_neither_true_nor_false_is_unreadable(session):
    (artifact,) = compile_contract(session)
    rows = [
        {"name": n, "type": physical_sql(t), "null": "maybe"} for n, t in artifact.target_fields
    ]
    with pytest.raises(ValueError, match="name, type and null"):
        differences(artifact.target_fields, rows)
