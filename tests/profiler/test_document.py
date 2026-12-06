# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The profile document's envelope, canonical bytes and digest."""

from __future__ import annotations

import hashlib
import json

import jsonschema
import pytest
import rfc8785

from fluid_build.profiler.disclosure import ACRO_DEFAULT
from fluid_build.profiler.document import (
    SCHEMA_URL,
    SCHEMA_URL_1_1_0,
    SCHEMA_URL_1_2_0,
    SCHEMA_URL_1_3_0,
    SCHEMA_URL_1_4_0,
    SCHEMA_URL_1_5_0,
    SCHEMA_URL_1_6_0,
    DocumentError,
    build_document,
    canonical_bytes,
    digest_of,
    producer_uri,
    schema_url_for,
)
from tests.profiler._fake_backend import FIXTURES, SCHEMA_PATH, SCHEMA_SHA256

pytestmark = pytest.mark.unit


def _table():
    return {
        "rowCount": 1000,
        "columns": {
            "amount": {
                "domain": "number",
                "metrics": {
                    "sum": {
                        "definition": "sum/1",
                        "status": "F",
                        "sampleSize": {"min": 998, "max": 1002},
                        "disclosure": "acro-default",
                        "value": "1234.50",
                    },
                    "min": {
                        "definition": "min/1",
                        "status": "A",
                        "sampleSize": {"min": 998, "max": 1002},
                        "disclosure": "acro-default",
                    },
                },
            }
        },
    }


def _document(**overrides):
    fields = dict(producer=producer_uri("0.31.0"), rule=ACRO_DEFAULT, tables={"orders": _table()})
    fields.update(overrides)
    return build_document(**fields)


def test_the_vendored_schema_is_the_pinned_flux_engine_file():
    assert hashlib.sha256(SCHEMA_PATH.read_bytes()).hexdigest() == SCHEMA_SHA256
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    assert schema["$id"] == SCHEMA_URL


def test_the_vendored_example_validates_against_the_vendored_schema():
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    example = json.loads((FIXTURES / "profile-example.json").read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator(schema).validate(example)


def test_a_built_document_is_format_1_0_0():
    document = _document()
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator(schema).validate(document)
    assert document["_schemaURL"] == SCHEMA_URL
    assert document["encoding"] == {"fractionalBits": 16, "rounding": "floor"}
    assert document["disclosureRules"] == {"acro-default": ACRO_DEFAULT.to_document()}


def _with_statistic(definition):
    table = _table()
    table["columns"]["amount"]["statistics"] = [{"definition": definition, "groups": []}]
    return table


def test_a_quantile_with_bins_needs_format_1_1_0_and_nothing_else_does():
    assert _document(tables={"orders": _with_statistic("quantile/2")})["_schemaURL"] == (
        SCHEMA_URL_1_1_0
    )
    for definition in ("mean/1", "marginalHistogram/1", "levelHistogram/1", "quantile/1"):
        document = _document(tables={"orders": _with_statistic(definition)})
        assert document["_schemaURL"] == SCHEMA_URL
    assert _document()["_schemaURL"] == SCHEMA_URL


def test_a_document_with_invariants_needs_format_1_2_0():
    fact = {"name": "orders.rule", "statistics": []}
    built = build_document(
        producer="p",
        rule=ACRO_DEFAULT,
        tables={"orders": _with_statistic("quantile/2")},
        invariants=[fact],
    )
    assert built["_schemaURL"] == SCHEMA_URL_1_2_0 and built["invariants"] == [fact]
    assert "invariants" not in _document()


def _with_pair(*definitions):
    table = _table()
    table["columnPairs"] = [
        {
            "columns": ["a", "b"],
            "statistics": [{"definition": each, "groups": []} for each in definitions],
        }
    ]
    return table


def _with_grouping(**grouping):
    table = _table()
    table["columns"]["amount"]["statistics"] = [
        {"definition": "levelHistogram/1", "groups": [], **grouping}
    ]
    return table


_LINK = {"parent": {"table": "p", "columns": ["k"]}, "columns": ["k"], "column": "c"}
_BINS = {"column": "c", "bins": ["0", "1"]}


@pytest.mark.parametrize(
    ("tables", "relationships", "expected"),
    [
        ({"orders": _with_pair("correlation/1")}, [], SCHEMA_URL),
        ({"orders": _with_pair("kendallTau/1")}, [], SCHEMA_URL_1_4_0),
        ({"orders": _with_pair("correlation/1", "spearmanRho/1")}, [], SCHEMA_URL_1_4_0),
        ({"orders": _with_grouping(groupBy="c")}, [], SCHEMA_URL),
        ({"orders": _with_grouping(groupByLink=_LINK)}, [], SCHEMA_URL_1_3_0),
        ({"orders": _with_grouping(groupByBins=_BINS)}, [], SCHEMA_URL_1_4_0),
        ({"orders": _with_grouping(rowFloor=5)}, [], SCHEMA_URL_1_4_0),
        ({"orders": {**_table(), "cliqueSelection": {}}}, [], SCHEMA_URL_1_4_0),
        (
            {"orders": {**_table(), "cliques": [{"definition": "cliqueMarginal/2"}]}},
            [],
            SCHEMA_URL_1_4_0,
        ),
        (
            {"orders": {**_table(), "cliques": [{"definition": "cliqueMarginal/1"}]}},
            [],
            SCHEMA_URL,
        ),
        (
            {"orders": _table()},
            [{"statistics": [{"definition": "marginalHistogram/1"}]}],
            SCHEMA_URL,
        ),
        ({"orders": _table()}, [{"statistics": [{"groupBy": "c"}]}], SCHEMA_URL_1_4_0),
        ({"orders": _table()}, [{"statistics": [{"groupByBins": _BINS}]}], SCHEMA_URL_1_4_0),
        ({"orders": _with_statistic("nullCount/2")}, [], SCHEMA_URL_1_5_0),
        (
            {"orders": _with_grouping(groupByLink=_LINK, definition="nullCount/2")},
            [],
            SCHEMA_URL_1_5_0,
        ),
        # Each format holds the ones before it, so the least is the latest any form needs.
        ({"orders": _with_statistic("quantile/2")}, [], SCHEMA_URL_1_1_0),
        (
            {"orders": _with_grouping(groupByLink=_LINK, definition="quantile/2")},
            [],
            SCHEMA_URL_1_3_0,
        ),
    ],
)
def test_a_document_names_the_least_format_that_holds_it(tables, relationships, expected):
    assert schema_url_for(tables, relationships=relationships) == expected
    assert schema_url_for(tables, relationships=relationships, invariants=True) == (
        expected if expected not in (SCHEMA_URL, SCHEMA_URL_1_1_0) else SCHEMA_URL_1_2_0
    )


def _with_history(**members):
    table = _table()
    table["history"] = {"entity": ["k"], "start": "s", "end": "e", **members}
    return table


_EXACT_MEMBER = {"definition": "levelHistogram/1", "disclosure": "acro-default", "groups": []}
_NOISY_MEMBER = {**_EXACT_MEMBER, "disclosure": "noisy", "noise": {"mechanism": "gaussian"}}


def test_an_exact_history_names_format_1_3_0_and_a_noisy_member_names_1_5_0():
    exact = _with_history(chain=_EXACT_MEMBER, columns={"c": {"initial": _EXACT_MEMBER}})
    assert schema_url_for({"orders": exact}) == SCHEMA_URL_1_3_0
    for noisy in (
        _with_history(chain=_NOISY_MEMBER),
        _with_history(chain=_EXACT_MEMBER, columns={"c": {"initial": _NOISY_MEMBER}}),
        _with_history(columns={"c": {"initial": _EXACT_MEMBER, "transitions": _NOISY_MEMBER}}),
        _with_history(reasons=_NOISY_MEMBER),
    ):
        assert schema_url_for({"orders": noisy}) == SCHEMA_URL_1_5_0


def test_a_tracked_column_s_structural_pairs_name_format_1_6_0_and_nothing_else_does():
    pairs = [{"from": "a", "to": "b"}]
    column = {"initial": _EXACT_MEMBER, "transitions": _EXACT_MEMBER}
    structural = _with_history(columns={"c": {**column, "structural": pairs}})
    assert schema_url_for({"orders": structural}) == SCHEMA_URL_1_6_0
    noisy = {"initial": _NOISY_MEMBER, "transitions": _NOISY_MEMBER, "structural": pairs}
    assert schema_url_for({"orders": _with_history(columns={"c": noisy})}) == SCHEMA_URL_1_6_0
    assert schema_url_for({"orders": _with_history(columns={"c": column})}) == SCHEMA_URL_1_3_0


def test_a_query_with_noise_or_a_unit_names_format_1_5_0():
    plain = {"name": "q", "statistics": [{"definition": "levelHistogram/1", "groups": []}]}
    grouped = {"name": "q", "statistics": [{"groupBy": "c", "groups": []}]}
    noisy = {"name": "q", "statistics": [{"noise": {"mechanism": "gaussian"}, "groups": []}]}
    unit = {"name": "q", "unit": {"table": "orders"}, "statistics": [{"groups": []}]}
    tables = {"orders": _table()}
    assert schema_url_for(tables, queries=[plain]) == SCHEMA_URL
    assert schema_url_for(tables, queries=[grouped]) == SCHEMA_URL_1_3_0
    assert schema_url_for(tables, queries=[noisy]) == SCHEMA_URL_1_5_0
    assert schema_url_for(tables, queries=[unit]) == SCHEMA_URL_1_5_0
    assert schema_url_for(tables, queries=[grouped, noisy]) == SCHEMA_URL_1_5_0


def test_the_formats_are_the_ones_flux_stats_reads():
    profile = pytest.importorskip("flux_stats.profile")
    assert SCHEMA_URL == profile.SCHEMA_URL
    assert SCHEMA_URL_1_1_0 == profile.SCHEMA_URL_1_1_0
    assert SCHEMA_URL_1_2_0 == profile.SCHEMA_URL_1_2_0
    assert SCHEMA_URL_1_3_0 == profile.SCHEMA_URL_1_3_0


def test_the_newest_formats_are_the_ones_flux_stats_reads():
    profile = pytest.importorskip("flux_stats.profile")
    assert SCHEMA_URL_1_4_0 == profile.SCHEMA_URL_1_4_0
    assert SCHEMA_URL_1_5_0 == profile.SCHEMA_URL_1_5_0
    assert SCHEMA_URL_1_6_0 == profile.SCHEMA_URL_1_6_0


def test_the_producer_names_this_repository_at_the_release():
    assert producer_uri("0.31.0") == (
        "https://github.com/Agenticstiger/forge-cli/tree/v0.31.0/fluid_build/profiler"
    )


def test_canonical_bytes_are_rfc_8785_and_the_digest_is_their_sha256():
    document = _document()
    canonical = canonical_bytes(document)
    assert canonical == rfc8785.dumps(document)
    assert b": " not in canonical and b", " not in canonical  # no insignificant whitespace
    assert digest_of(canonical) == "sha256:" + hashlib.sha256(canonical).hexdigest()


def test_reordering_keys_keeps_the_digest_and_changing_a_value_moves_it():
    document = _document()
    shuffled = json.loads(json.dumps(document), object_pairs_hook=lambda p: dict(reversed(p)))
    assert digest_of(canonical_bytes(shuffled)) == digest_of(canonical_bytes(document))
    changed = _document()
    changed["tables"]["orders"]["rowCount"] = 1005
    assert digest_of(canonical_bytes(changed)) != digest_of(canonical_bytes(document))


@pytest.mark.parametrize(
    "mutate, where",
    [
        (lambda d: d["tables"]["orders"].__setitem__("rowCount", 12.5), "tables.orders.rowCount"),
        (lambda d: d["tables"]["orders"].__setitem__("rowCount", 2**53), "tables.orders.rowCount"),
        (lambda d: d["tables"]["orders"]["columns"].__setitem__("café", {}), "columns"),
        (lambda d: d.__setitem__("_producer", "é"), "_producer"),
        (lambda d: d["tables"]["orders"].__setitem__("rowCount", object()), "rowCount"),
    ],
)
def test_what_the_format_cannot_carry_is_refused_naming_where(mutate, where):
    document = _document()
    mutate(document)
    with pytest.raises(DocumentError) as raised:
        canonical_bytes(document)
    assert where in str(raised.value)
    assert "12.5" not in str(raised.value)


@pytest.mark.parametrize("bits", [-1, 129, True, "16"])
def test_the_grid_lies_from_0_to_128_bits(bits):
    with pytest.raises(DocumentError):
        _document(fractional_bits=bits)


def test_a_document_needs_a_table():
    with pytest.raises(DocumentError):
        _document(tables={})


_NOISY_HISTORY = {"history": {"versionsPerEntity": {"noise": {}}}}
_NULL_COUNT_TABLE = _with_statistic("nullCount/2")
_NOISY_QUERY = {"statistics": [{"noise": {}}]}


def _with_forms(base, **forms):
    return {**base, **forms}


@pytest.mark.parametrize(
    ("tables", "queries"),
    [
        ({"t": _with_forms(_table(), **_NOISY_HISTORY, cliqueSelection={})}, ()),
        (
            {
                "t": _with_forms(
                    _table(), **_NOISY_HISTORY, cliques=[{"definition": "cliqueMarginal/2"}]
                )
            },
            (),
        ),
        (
            {
                "t": _with_forms(
                    _table(),
                    **_NOISY_HISTORY,
                    columnPairs=_with_pair("kendallTau/1")["columnPairs"],
                )
            },
            (),
        ),
        (
            {
                "t": _with_forms(
                    _NULL_COUNT_TABLE, columnPairs=_with_pair("kendallTau/1")["columnPairs"]
                )
            },
            (),
        ),
        ({"t": _with_forms(_NULL_COUNT_TABLE, cliqueSelection={})}, ()),
        ({"t": _with_forms(_table(), cliqueSelection={})}, [_NOISY_QUERY]),
    ],
)
def test_a_form_of_format_1_4_0_never_lowers_a_form_of_format_1_5_0(tables, queries):
    assert schema_url_for(tables, queries=queries) == SCHEMA_URL_1_5_0


# -- the cover of a release (format 1-6-0) -------------------------------------------------------


def _private(**privacy):
    return {
        "_schemaURL": SCHEMA_URL_1_6_0,
        "privacy": {
            "measure": "zeroConcentratedDP",
            "privacyLoss": {"rho": "1"},
            "privacyUnit": {"expose": "orders"},
            **privacy,
        },
    }


def test_a_1_6_0_document_with_a_privacy_block_and_no_cover_is_refused():
    with pytest.raises(DocumentError, match="covers"):
        canonical_bytes(_private())


@pytest.mark.parametrize(
    "privacy",
    [
        {"covers": "full", "leavesOut": ["the invariants"]},
        {"covers": "partial"},
        {"leavesOut": ["the invariants"]},
        {"covers": "everything"},
        {"covers": "partial", "leavesOut": []},
        {"covers": "partial", "leavesOut": ["the invariants", "the invariants"]},
        {"covers": "partial", "leavesOut": [""]},
        {"covers": "partial", "leavesOut": ["a\ttab"]},
        {"covers": "partial", "leavesOut": ["x" * 257]},
        {"covers": "partial", "leavesOut": [f"part {n}" for n in range(65)]},
        {"covers": "partial", "leavesOut": "the invariants"},
    ],
)
def test_a_cover_whose_parts_do_not_agree_is_refused(privacy):
    with pytest.raises(DocumentError):
        canonical_bytes(_private(**privacy))


def test_a_stated_cover_and_a_document_that_holds_no_privacy_block_pass():
    canonical_bytes(_private(covers="full"))
    canonical_bytes(_private(covers="partial", leavesOut=["the invariants"]))
    canonical_bytes({"_schemaURL": SCHEMA_URL_1_6_0})
    # an earlier format states no cover, and is not asked to
    canonical_bytes({**_private(), "_schemaURL": SCHEMA_URL_1_5_0})
