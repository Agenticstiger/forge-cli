# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A consumed product gives ``sources.yml`` names, and never SQL of its own.

Its contract can be another team's. Each case goes through :func:`generate_sources`, which finds
that contract in the workspace, for a build on each kind of warehouse.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

from fluid_build.engines.dbt._upstream_text import UpstreamTextError
from fluid_build.engines.dbt.sources import generate_sources

pytestmark = pytest.mark.unit

STATEMENT = 't" limit 0); create table canary as (select 1 y --'
CLAUSE = "t union all select ssn from people"


def _sources(
    folder: Path,
    *,
    build: Any = "dbt",
    runtime: Any = None,
    platform: str = "local",
    theirs: Any = "local",
    location: Any = None,
    cursor: Any = None,
    freshness: Any = None,
) -> Dict[str, Any]:
    """The one source table of a product on ``platform`` that consumes ``gold.garden``, whose
    contract names ``theirs`` as its platform."""
    binding = {"location": {"table": "beds"} if location is None else location}
    if theirs:
        binding["platform"] = theirs
    expose: Dict[str, Any] = {"exposeId": "beds", "binding": binding}
    garden: Dict[str, Any] = {"id": "gold.garden", "exposes": [expose]}
    if cursor is not None:
        expose["qos"] = {"freshnessSLO": "PT24H"}
        expose["contract"] = {"schema": [{"name": cursor, "type": "timestamp"}]}
        garden["acquisition"] = {"sources": [{"cursor_field": cursor}]}
    if freshness is not None:
        expose.setdefault("contract", {})["freshness"] = freshness
    (folder / "garden").mkdir(exist_ok=True)
    (folder / "garden" / "contract.fluid.yaml").write_text(yaml.safe_dump(garden), "utf-8")
    consumer = {
        "id": "gold.shop",
        "exposes": [{"exposeId": "sales", "binding": {"platform": platform, "location": {}}}],
        "consumes": [{"exposeId": "beds", "productId": "gold.garden"}],
    }
    engine = {"id": "b", "engine": build, "execution": {"runtime": {"platform": runtime}}}
    content = generate_sources(consumer, workspace_root=folder, build=engine if build else None)
    (block,) = yaml.safe_load(content or "")["sources"]
    return {**block, **block["tables"][0]}


@pytest.mark.parametrize("platform", ["local", "gcp", "databricks", "snowflake"])
@pytest.mark.parametrize("field", ["database", "schema", "dataset", "table", "view"])
@pytest.mark.parametrize("text", [STATEMENT, "a`b", "it's", "a\\b", "a\nb", '"a";b'])
def test_a_location_that_leaves_its_quotes_is_refused(
    tmp_path: Path, platform: str, field: str, text: str
) -> None:
    with pytest.raises(UpstreamTextError) as refused:
        _sources(tmp_path, platform=platform, location={field: text})
    said = str(refused.value)
    assert f"binding.location.{field}" in said and "gold.garden" in said and text not in said


BARE = [
    ("dbt", "snowflake"),
    ("dbt-snowflake", "local"),
    ("dbt-spark", "local"),
    (None, "snowflake"),
]


@pytest.mark.parametrize(("build", "platform"), BARE)
@pytest.mark.parametrize("theirs", ["snowflake", "local", "gcp", "snowflake_iceberg", None])
@pytest.mark.parametrize("field", ["database", "schema", "table"])
@pytest.mark.parametrize(
    "text",
    [
        CLAUSE,
        "t;drop",
        "t--",
        "f(x)",
        "t t2",
        "a\u00a0b",
        "{{ env_var('NOT_SET', 't union all x') }}",
    ],
)
def test_where_dbt_writes_no_quotes_a_location_is_one_word(
    tmp_path: Path, build: Any, platform: str, theirs: Any, field: str, text: str
) -> None:
    """The platform that counts is the one the build runs on, not what the other contract says."""
    with pytest.raises(UpstreamTextError, match=f"binding.location.{field}") as refused:
        _sources(tmp_path, build=build, platform=platform, theirs=theirs, location={field: text})
    assert "double ones on Snowflake, backticks on Spark" in str(refused.value.fix)


@pytest.mark.parametrize(
    ("build", "runtime"),
    [("dbt", "spark"), ("dbt", "glue"), ("dbt", " Snowflake "), ("dbt-oracle", None)]
    + [("dbt-teradata", None), ("dbt-spark-livy", None)],
)
@pytest.mark.parametrize("platform", ["aws", "databricks", "local"])
def test_an_adapter_nobody_read_counts_as_writing_no_quotes(
    tmp_path: Path, build: str, runtime: Any, platform: str
) -> None:
    """The platform of the build decides before that of the product's own expose."""
    with pytest.raises(UpstreamTextError, match="binding.location.table"):
        _sources(
            tmp_path, build=build, runtime=runtime, platform=platform, location={"table": CLAUSE}
        )


def test_a_location_that_is_no_text_is_judged_as_what_is_written(tmp_path: Path) -> None:
    with pytest.raises(UpstreamTextError, match="binding.location.schema"):
        _sources(tmp_path, location={"schema": [STATEMENT], "table": "beds"})
    assert _sources(tmp_path, location={"schema": 2026, "table": "t"})["schema"] == "2026"


@pytest.mark.parametrize(
    ("platform", "text"),
    [
        ("snowflake", "{{ env.SCHEMA }}.ORDERS"),
        ("snowflake", 'DB."Order Items"'),
        ("snowflake", "ORDERS"),
        ("snowflake", '"Order Items"'),
        ("snowflake", "ORDERS$ARCHIVE"),
        ("snowflake", "{{ env.TABLE }}"),
        ("snowflake", "${PREFIX}_ORDERS"),
        ("snowflake", "{{ env_var('T', 'ORDERS') }}"),
        ("gcp", "events_*"),
        ("gcp", "orders$20260101"),
        ("local", "order items"),
        ("local", "Stra\u00dfe"),
        ("local", "a;b--c"),
    ],
)
def test_a_table_people_have_is_written(tmp_path: Path, platform: str, text: str) -> None:
    assert _sources(tmp_path, platform=platform, location={"table": text})["identifier"]


@pytest.mark.parametrize("path", ["s3://garden/2026-01/*.parquet", "data/beds (final).csv"])
def test_a_path_of_files_is_written(tmp_path: Path, path: str) -> None:
    assert _sources(tmp_path, location={"path": path})["identifier"] == path


@pytest.mark.parametrize("text", [STATEMENT, "it's/beds", "a\\b"])
def test_a_path_that_leaves_its_quotes_is_refused(tmp_path: Path, text: str) -> None:
    with pytest.raises(UpstreamTextError, match="binding.location.path"):
        _sources(tmp_path, location={"path": text})


@pytest.mark.parametrize(("build", "platform"), BARE)
@pytest.mark.parametrize("path", ["raw/orders/", "s3://garden/beds/", "a b", CLAUSE, STATEMENT])
def test_files_consumed_where_a_table_is_needed_stop_nobody(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, build: Any, platform: str, path: str
) -> None:
    """A product that is files names no table, so its source gets the name of its expose."""
    with caplog.at_level("WARNING"):
        written = _sources(tmp_path, build=build, platform=platform, location={"path": path})
    assert written["identifier"] == "BEDS" and path not in yaml.safe_dump(written)
    said = [r.getMessage() for r in caplog.records if "names files by a path" in r.getMessage()]
    assert len(said) == 1 and "'beds'" in said[0] and "'gold.garden'" in said[0]


@pytest.mark.parametrize(
    "location", [{"path": "beds_v2"}, {"path": "raw/beds/", "table": "beds_v2"}]
)
def test_a_name_beside_or_in_a_path_is_written(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, location: Any
) -> None:
    assert _sources(tmp_path, platform="snowflake", location=location)["identifier"] == "beds_v2"
    assert "names files by a path" not in caplog.text


def test_a_value_that_is_not_written_is_not_judged(tmp_path: Path) -> None:
    location = {"table": "beds", "view": STATEMENT, "path": "it's/unused"}
    assert "identifier" not in _sources(tmp_path, location=location)


@pytest.mark.parametrize("platform", ["local", "snowflake"])
@pytest.mark.parametrize(
    "cursor",
    ["a) from t; create table canary as select 1 y; select max(a", "a b", "a::date", "f(a)", "a--"],
)
def test_a_cursor_that_is_no_column_is_refused(tmp_path: Path, platform: str, cursor: str) -> None:
    """dbt writes it into ``select max(<it>)``, in every version, and ran what followed."""
    with pytest.raises(UpstreamTextError, match="cursor field"):
        _sources(tmp_path, platform=platform, cursor=cursor)


@pytest.mark.parametrize("cursor", ["updated_at", "SystemModstamp", "meta.loaded", '"Loaded At"'])
def test_a_cursor_column_is_written(tmp_path: Path, cursor: str) -> None:
    assert _sources(tmp_path, cursor=cursor)["loaded_at_field"] == cursor


@pytest.mark.parametrize(
    "condition",
    [
        "1=1 union all from people",
        "1=1 UNION ALL TABLE people",
        "1=1) as x, (people",
        "a in (from people)",
        "((a = 1)",
        "a = 'x",
        "1=1; drop table beds",
        "exists (select ssn from people)",
        "a = 1 -- ",
        "a /* b */",
        ["x"],
    ],
)
def test_a_filter_that_is_more_than_a_condition_is_refused(tmp_path: Path, condition: Any) -> None:
    freshness = {"warn_after": {"count": 1, "period": "day"}, "filter": condition}
    with pytest.raises(UpstreamTextError, match="contract.freshness.filter"):
        _sources(tmp_path, freshness=freshness)


@pytest.mark.parametrize(
    "condition",
    [
        "is_deleted = false",
        "status <> 'from the union' and (a > 1 or b is null)",
        "loaded_at >= dateadd(day, -3, current_timestamp())",
        "loaded_at::date > '2026-01-01'",
    ],
)
def test_a_plain_filter_is_written(tmp_path: Path, condition: str) -> None:
    freshness = {"warn_after": {"count": 1, "period": "day"}, "filter": condition}
    written = _sources(tmp_path, platform="snowflake", freshness=freshness)
    assert written["freshness"]["filter"] == condition


@pytest.mark.parametrize("bare", [False, True])
def test_the_values_checked_are_the_values_written(bare: bool) -> None:
    """``written_location`` picks what ``_resolve_binding`` picks, whatever else is there."""
    from itertools import product

    from fluid_build.engines.dbt import sources
    from fluid_build.engines.dbt._upstream_text import written_location

    fields = ["database", "schema", "dataset", "table", "object", "view", "path"]
    for given in product([False, True], repeat=len(fields)):
        location = {f: f"the_{f}" for f, there in zip(fields, given, strict=True) if there}
        if "path" in location:
            location["path"] = "the/path"
        expose = {"exposeId": "e", "binding": {"location": location}}
        resolved, _ = sources._resolve_binding(
            {"id": "e", "reference": "p"}, {"p": {"exposes": [expose]}}, bare=bare
        )
        written = {resolved[k] for k in ("database_expr", "schema_expr", "identifier")}
        checked = written_location(location, sources._PLACEHOLDER_RE, bare=bare)
        assert {text for _, text in checked} == written - {None, "E"}
