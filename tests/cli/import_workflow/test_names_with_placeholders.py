# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""No name or text of a source brings a placeholder into a contract.

A table or column whose name holds one is left out and named; in every other name and text the
braces are written apart. What may mean a placeholder keeps it: SQL, a connection, a task's
arguments.

``fluid init --discover`` has the same check (``tests/cli/discover/test_discover_names.py``).
Singer and Airbyte bring no table or column names, and the PySpark and Airflow importers take
none that holds a brace.
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build.cli._import_workflow_handler import _run_importer
from fluid_build.cli.discover._jdbc_introspect import (
    IntrospectedCheckConstraint,
    IntrospectedColumn,
    IntrospectedDatabase,
    IntrospectedForeignKey,
    IntrospectedTable,
)
from fluid_build.cli.import_workflow.dbt import (
    DbtManifestImporter,
    _flag_sql_jinja,
    _scrub_display_text,
)
from fluid_build.cli.import_workflow.dlt import DltImporter
from fluid_build.cli.import_workflow.meltano import MeltanoImporter
from fluid_build.cli.import_workflow.registry import ImportReport
from fluid_build.cli.import_workflow.schema_registry import SchemaRegistryImporter
from fluid_build.copilot.agents.logical_agent import LogicalAgent
from fluid_build.copilot.catalog.models import (
    CatalogColumn,
    CatalogForeignKey,
    CatalogLineage,
    CatalogScope,
    CatalogTable,
    LineageRef,
)
from fluid_build.util.env_templates import ENV_TEMPLATE_RE
from fluid_build.util.source_names import as_plain_text, usable_table, without_env_reference

pytestmark = pytest.mark.unit

_BAD = "{{ shelf }}"


@pytest.fixture(autouse=True)
def _own_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COLUMNS", "1000")
    monkeypatch.delenv("FLUID_RUN_ID", raising=False)


def _model(name: str, columns: Dict[str, str], **more: Any) -> Dict[str, Any]:
    return {
        "resource_type": "model",
        "package_name": "library",
        "name": name,
        "alias": name,
        "schema": "main",
        "database": "library",
        "path": f"marts/{name}.sql",
        "original_file_path": f"models/marts/{name}.sql",
        "config": {"materialized": "table"},
        "columns": {c: {"name": c, "data_type": t} for c, t in columns.items()},
        "depends_on": {"nodes": []},
        **more,
    }


def _imported(importer: Any, source: Path) -> Any:
    """What ``fluid import`` writes: the importer's contracts after the check every one passes."""
    return _run_importer(importer, "tool", str(source), {})


def test_dbt(tmp_path: Path) -> None:
    loans = _model(
        "loans", {"loan_id": "integer", _BAD: "integer", "shelf": f"struct<{_BAD}: int>"}
    )
    loans["depends_on"] = {"nodes": [f"model.library.{_BAD}", "model.library.books"]}
    nodes = {
        "model.library.loans": loans,
        "model.library.books": _model("books", {"title": "varchar"}),
        f"model.library.{_BAD}": _model(_BAD, {"title": "varchar"}),
        "model.library.members": _model("members", {"name": "varchar"}, schema=_BAD),
        "model.library.shelves": _model("shelves", {"name": "varchar"}, database=_BAD),
        "test.library.relationships": {
            "resource_type": "test",
            "package_name": "library",
            "name": "relationships_loans",
            "column_name": "loan_id",
            "attached_node": "model.library.loans",
            "test_metadata": {
                "name": "relationships",
                "kwargs": {"column_name": "loan_id", "to": f"ref('{_BAD}')", "field": _BAD},
            },
            "depends_on": {"nodes": ["model.library.loans"]},
        },
        "test.library.unique": {
            "resource_type": "test",
            "package_name": "library",
            "name": "unique_loans",
            "column_name": _BAD,
            "attached_node": "model.library.loans",
            "test_metadata": {"name": "unique", "kwargs": {"column_name": _BAD}},
            "depends_on": {"nodes": ["model.library.loans"]},
        },
    }
    semantic = {
        "name": "loans",
        "model": "ref('loans')",
        "depends_on": {"nodes": ["model.library.loans"]},
        "node_relation": {"alias": "loans", "schema_name": "main", "database": "library"},
        "entities": [{"name": "loan", "type": "primary", "expr": "loan_id"}],
        "dimensions": [{"name": _BAD, "type": "categorical"}],
        "measures": [{"name": "loans", "agg": "count", "expr": "loan_id"}],
    }
    manifest = {
        "metadata": {"project_name": "library", "adapter_type": "duckdb", "dbt_version": _BAD},
        "nodes": nodes,
        "sources": {},
        "semantic_models": {"semantic_model.library.loans": semantic},
        "metrics": {f"metric.library.{_BAD}": {"name": _BAD, "type": "simple"}},
    }
    catalog = {
        "nodes": {
            "model.library.books": {
                "metadata": {"name": "books"},
                "columns": {"title": {"type": "varchar"}, _BAD: {"type": "varchar"}},
            }
        }
    }
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (tmp_path / "catalog.json").write_text(json.dumps(catalog), encoding="utf-8")

    contracts, report = _imported(DbtManifestImporter(), tmp_path / "manifest.json")

    assert "{{" not in yaml.safe_dump(contracts)
    assert "{ { shelf }}" in yaml.safe_dump(contracts)
    schemas = {
        expose["binding"]["location"]["table"]: [c["name"] for c in expose["contract"]["schema"]]
        for expose in contracts[0]["exposes"]
    }
    assert schemas == {"loans": ["loan_id"], "books": ["title"]}
    said = "\n".join(report.unsupported)
    for name in ("'{{ shelf }}'", "'members'", "'shelves'"):
        assert f"left out the table {name}" in said
    assert "left out the column '{{ shelf }}' of 'loans': its name holds a placeholder" in said
    assert "left out the column 'shelf' of 'loans': its type" in said
    assert "left out the column '{{ shelf }}' of 'books'" in said


def test_meltano_and_dlt_streams(tmp_path: Path) -> None:
    extractor = {
        "name": f"tap-{_BAD}",
        "select": ["public.loans.*", f"public.{_BAD}.*"],
        "config": {"host": "{{ env.DB_HOST }}", "password": "x"},  # pragma: allowlist secret
    }
    project = {"default_environment": _BAD, "plugins": {"extractors": [extractor]}}
    (tmp_path / "meltano.yml").write_text(yaml.safe_dump(project), encoding="utf-8")
    pipeline = tmp_path / "library"
    pipeline.mkdir()
    state = {"schemas": {"loans": {}, _BAD: {}}, "source_name": _BAD, "dataset_name": _BAD}
    (pipeline / "state.json").write_text(json.dumps(state), encoding="utf-8")

    for importer, source in ((MeltanoImporter(), tmp_path), (DltImporter(), pipeline)):
        (contract,), report = _imported(importer, source)
        found = contract["builds"][0]["properties"]["source"]
        assert found["streams"] == ["loans"]
        connection = found.pop("connection")
        assert "{{" not in yaml.safe_dump(contract)
        if connection:  # an operator's own settings may mean theirs
            assert connection["host"] == "{{ env.DB_HOST }}"
        assert "left out the stream '{{ shelf }}'" in "\n".join(report.unsupported)


def test_a_subject_of_a_schema_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    from fluid_build.schema_registry import clients
    from fluid_build.schema_registry.clients import SubjectVersion

    schema = {
        "title": "loans",
        "type": "object",
        "properties": {
            "loan_id": {"type": "string", "description": f"see {_BAD}"},
            _BAD: {"type": "string"},
        },
    }

    class Registry:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None: ...

        def get_version(self, *_args: Any) -> SubjectVersion:
            return SubjectVersion("loans-value", 1, "JSON", json.dumps(schema))

        def close(self) -> None: ...

    monkeypatch.setattr(clients, "ConfluentRegistry", Registry)

    (contract,), report = _run_importer(
        SchemaRegistryImporter(),
        "schema-registry",
        "loans-value",
        {"registry": "confluent", "url": "https://sr.example.com"},
    )

    assert "{{" not in yaml.safe_dump(contract)
    assert [c["name"] for c in contract["exposes"][0]["contract"]["schema"]] == ["loan_id"]
    assert "left out the column '{{ shelf }}' of 'loans'" in "\n".join(report.unsupported)


def test_from_source_with_a_database_uri(monkeypatch: pytest.MonkeyPatch, tmp_path, capfd) -> None:
    from fluid_build.cli import _forge_data_model_jdbc as jdbc
    from fluid_build.cli.discover import _jdbc_introspect

    def column(name: str) -> IntrospectedColumn:
        return IntrospectedColumn(name=name, type_name="integer")

    loans = IntrospectedTable(
        schema="main",
        name="loans",
        columns=[column("loan_id"), column(_BAD)],
        primary_key_columns=["loan_id", _BAD],
        foreign_keys=[IntrospectedForeignKey(None, ["loan_id"], "main", _BAD, ["id"])],
        checks=[IntrospectedCheckConstraint(_BAD, "loan_id > 0", ["loan_id"])],
    )
    found = IntrospectedDatabase(
        "postgres",
        "library",
        [
            loans,
            IntrospectedTable("main", _BAD, [column("id")]),
            IntrospectedTable(_BAD, "books", [column("id")]),
        ],
    )
    monkeypatch.setattr(_jdbc_introspect, "introspect_jdbc", lambda **_kwargs: found)
    out = tmp_path / "library.fluid.yaml"
    args = argparse.Namespace(
        source="postgres", uri="postgresql://db.library.example/library", name="library",
        output=str(out), schema_name=None, tables=None, dry_run=False, quiet=False,
    )  # fmt: skip

    assert jdbc._run_from_jdbc_source(args, logging.getLogger("test")) == 0

    text = out.read_text(encoding="utf-8")
    assert "{{" not in text
    (expose,) = yaml.safe_load(text)["exposes"]
    assert [c["name"] for c in expose["contract"]["schema"]] == ["loan_id"]
    assert capfd.readouterr().out.count("left out the") == 3


def test_from_source_with_a_catalog(monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    def table(name: str, columns: List[str], **more: Any) -> CatalogTable:
        return CatalogTable(
            fqn=f"LIBRARY.CIRC.{name}",
            database="LIBRARY",
            schema="CIRC",
            name=name,
            columns=[CatalogColumn(name=c, data_type="VARCHAR") for c in columns],
            **more,
        )

    loans = table(
        "LOANS",
        ["LOAN_ID", _BAD],
        primary_key_columns=["LOAN_ID", _BAD],
        foreign_keys=[CatalogForeignKey(from_columns=["LOAN_ID"], to_table=_BAD, to_columns=["X"])],
        lineage=CatalogLineage(
            upstream=[LineageRef(fqn=n, kind="upstream") for n in ("RAW.LOANS", _BAD)]
        ),
    )
    tables = {t.fqn: t for t in (loans, table(_BAD, ["ID"]))}
    adapter = SimpleNamespace(
        name="snowflake", list_tables=lambda _scope: list(tables.values()), get_table=tables.get
    )
    modelled: Dict[str, Any] = {}
    agent = LogicalAgent()

    def from_tables(_session: Any, **asked: Any) -> Any:
        modelled.update(asked)
        osi = SimpleNamespace(relationships=[], datasets=[])
        return SimpleNamespace(source_summary={}, dv2=None, dimensional=None, osi=osi)

    monkeypatch.setattr(agent._modeler, "from_tables", from_tables)
    with caplog.at_level(logging.WARNING):
        logical = agent.from_catalog(
            None, name="library", adapter=adapter, scope=CatalogScope(), technique="dimensional"
        )

    assert "{{" not in repr(modelled["tables"]) and "{{" not in repr(logical.source_summary)
    assert [t.name for t in modelled["tables"]] == ["LOANS"]
    assert logical.source_summary["lineage_upstream"] == ["RAW.LOANS"]
    assert caplog.text.count("left out the") == 2


def test_the_texts_of_a_catalog_are_plain_in_the_written_contract() -> None:
    from fluid_build.cli.forge_data_model import _finalize_contract

    contract = {
        "name": "library",
        "description": f"Loans of {_BAD}",
        "metadata": {"owner": {"team": _BAD}},
        "labels": {"sensitivityTags": _BAD},
        "exposes": [{"semantics": {"dimensions": [{"name": "x", "expr": _BAD}]}}],
    }
    for kind, plain in (
        ("catalog", True),
        ("ddl", True),
        (None, True),  # a model an LLM made of DDL need not say so
        ("intent", False),
        ("custom", False),
    ):
        written = _finalize_contract(
            logical=SimpleNamespace(source_summary={"source_kind": kind}),
            output_path=Path("c.yaml"),
            engine="dbt",
            contract=contract,
        )
        assert ("{{" not in yaml.safe_dump(written)) is plain, kind


_DDL = """CREATE TABLE loans (loan_id INT PRIMARY KEY, "{{ env.SHELF }}" VARCHAR(10), book INT);
CREATE TABLE "{{ env.SHELF }}" (id INT PRIMARY KEY);"""


@pytest.mark.parametrize("technique", ["data_vault_2", "dimensional", "flat"])
def test_from_ddl(technique: str, tmp_path: Path, capfd) -> None:
    from fluid_build.cli import main

    (tmp_path / "library.sql").write_text(_DDL, encoding="utf-8")
    made = tmp_path / "library.fluid.yaml"

    argv = ["forge", "data-model", "from-ddl", "--ddl", "library.sql", "-o", str(made)]
    assert main([*argv, "--modeling-technique", technique, "--deterministic"]) == 0

    assert "env.SHELF" not in made.read_text(encoding="utf-8")
    said = "".join(capfd.readouterr())
    assert "left out the column '{{ env.SHELF }}' of 'loans'" in said
    assert "left out the table '{{ env.SHELF }}'" in said


def test_a_logical_model_of_your_own_keeps_its_placeholders(tmp_path: Path) -> None:
    from fluid_build.cli import main
    from fluid_build.cli.mcp.dispatch import _call_tool

    (tmp_path / "library.sql").write_text(
        "CREATE TABLE loans (loan_id INT PRIMARY KEY, book INT);", encoding="utf-8"
    )
    first = ["forge", "data-model", "from-ddl", "--ddl", "library.sql", "-o", "a.fluid.yaml"]
    assert main([*first, "--deterministic"]) == 0
    model = json.loads((tmp_path / "a.fluid.yaml.model.json").read_text(encoding="utf-8"))
    model["source_summary"].update(
        source_catalog_name="snowflake", source_database="{{ env.DB }}", source_schema="PUBLIC"
    )
    (tmp_path / "own.model.json").write_text(json.dumps(model), encoding="utf-8")

    own = ["--modeling-technique", "custom", "--logical-model", "own.model.json"]
    argv = ["forge", "data-model", "from-ddl", "--ddl", "library.sql", *own, "-o", "b.fluid.yaml"]
    assert main(argv) == 0

    again = {"path": "b.fluid.yaml.model.json", "contract_path": "c.fluid.yaml"}
    _call_tool("regenerate_physical", again, read_only=False)  # from the sidecar just written

    for name in ("b.fluid.yaml", "c.fluid.yaml"):
        text = (tmp_path / name).read_text(encoding="utf-8")
        assert "'{{ env.DB }}'" in text and "{ {" not in text


def test_the_mcp_tool_that_writes_the_contract_again(tmp_path: Path) -> None:
    from fluid_build.cli.mcp.dispatch import _call_tool
    from fluid_build.copilot.agents.modeler_agent import ModelerAgent
    from fluid_build.copilot.schemas.stage_outputs import LogicalDraft
    from fluid_build.forge_datamodel.from_ddl.parser import DDLParser

    agent, tables = ModelerAgent(), DDLParser().parse_ddl_content(_DDL)
    draft = agent._logical_from_tables(
        name="library",
        conceptual=agent._conceptual_from_tables(name="library", tables=tables),
        tables=tables,
        technique="data_vault_2",
        source_type=None,
    )
    assert isinstance(draft, LogicalDraft) and "env.SHELF" in draft.model_dump_json()
    path, made = tmp_path / "library.model.json", tmp_path / "library.fluid.yaml"
    path.write_text(draft.model_dump_json(by_alias=True), encoding="utf-8")

    _call_tool(
        "regenerate_physical", {"path": str(path), "contract_path": str(made)}, read_only=False
    )

    assert "{ { env.SHELF }}" in made.read_text(encoding="utf-8")
    assert "{{" not in made.read_text(encoding="utf-8")


def test_the_project_a_scan_does_not_know_is_still_read_from_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The scan of a Terraform project takes no name from it, and writes this one itself."""
    from fluid_build.cli import main
    from fluid_build.util.binding_paths import resolve_env_placeholders

    (tmp_path / "main.tf").write_text(
        'resource "google_bigquery_dataset" "library" {\n  dataset_id = "{{ env.SHELF }}"\n}\n',
        encoding="utf-8",
    )
    assert main(["import", "--dir", str(tmp_path), "--yes"]) == 0

    (made,) = tmp_path.glob("*.fluid.yaml")
    text = made.read_text(encoding="utf-8")
    assert "env.SHELF" not in text
    where = yaml.safe_load(text)["exposes"][0]["binding"]["location"]
    assert where["project"] == "{{ env.GOOGLE_CLOUD_PROJECT }}"
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "library-dev")
    assert resolve_env_placeholders(where)["project"] == "library-dev"


def test_only_forges_own_reference_is_written_apart_in_the_sql_of_a_metric() -> None:
    kept = "{{ Dimension('loan__shelf') }} = 'A' and x = '{{ env_var('DAY') }}'"
    assert without_env_reference(kept) == kept
    found = _flag_sql_jinja("{{ env.DAY }}", field_desc="x", report=ImportReport())
    assert found == "{ { env.DAY }}"
    assert not ENV_TEMPLATE_RE.search(without_env_reference("{{ env.{{env.DAY}} }} {{{env.DAY}}}"))


def test_what_may_mean_a_placeholder_keeps_it_and_a_key_of_that_name_elsewhere_does_not() -> None:
    build = {
        "properties": {
            "sql": "SELECT '{{ env.DAY }}'",
            "source": {"connection": {"options": {"password": "{{ env.PGPASSWORD }}"}}},
        },
        "execution": {
            "orchestration": {
                "airflow": {
                    "dagConfig": {"schedule": "{{ var.value.cron }}"},
                    "tasks": [{"taskId": "load", "params": {"args": ["--date", "{{ ds }}"]}}],
                }
            }
        },
    }
    metric = {"name": "loans", "filter": "{{ Dimension('loan__shelf') }} = 'A'"}
    meant = {"builds": [build], "exposes": [{"semantics": {"metrics": [metric]}}]}
    assert as_plain_text(meant) == meant

    names = ("args", "connection", "expr", "filter", "params", "query", "schedule", "sql")
    labels = {name: _BAD for name in names}
    text = {
        "labels": labels,
        "tags": [_BAD],
        "metadata": {"owner": {"team": _BAD}, "connection": _BAD},
        "builds": [{"labels": labels, "properties": {"model": _BAD, "source": {"kind": _BAD}}}],
        "exposes": [
            {
                "labels": labels,
                "contract": {"schema": [{"name": "x", "labels": labels}]},
                "semantics": {"metrics": [{"name": _BAD, "labels": labels}]},
            }
        ],
    }
    assert "{{" not in yaml.safe_dump(as_plain_text(text))
    assert as_plain_text({"name": "{{{{ a }}}}", "n": 3}) == {"name": "{ { { { a }}}}", "n": 3}


def test_only_the_values_of_a_mapping_are_filled_in(monkeypatch: pytest.MonkeyPatch) -> None:
    """Why :func:`as_plain_text` leaves the keys: this fails should apply fill them in as well."""
    from fluid_build.util.binding_paths import resolve_env_placeholders

    monkeypatch.setenv("SHELF", "fern")
    found = resolve_env_placeholders({"{{ env.SHELF }}": ["{{ env.SHELF }}"]})
    assert found == {"{{ env.SHELF }}": ["fern"]}


@pytest.mark.parametrize("previews", [{"0.7.7"}, set()], ids=["0.7.6", "0.7.7"])
@pytest.mark.parametrize("tool", ["meltano", "singer", "airbyte"])
def test_the_reference_in_place_of_a_credential_is_in_the_written_contract(
    tool: str, previews: set, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fluid_build import _schema_versions
    from fluid_build.build_runners.airbyte import runner
    from fluid_build.cli import main

    monkeypatch.setattr(_schema_versions, "PREVIEW_VERSIONS", frozenset(previews))

    settings = {"host": "db.library.example", "password": "x"}  # pragma: allowlist secret
    source, flags = "tap-library.json", []
    (tmp_path / source).write_text(json.dumps(settings), encoding="utf-8")
    if tool == "meltano":
        source = "."
        project = {"plugins": {"extractors": [{"name": "tap-library", "config": settings}]}}
        (tmp_path / "meltano.yml").write_text(yaml.safe_dump(project), encoding="utf-8")
    elif tool == "airbyte":
        source, flags = "library", ["--server-url", "https://airbyte.library.example"]

        class Client:
            def __init__(self, *_args: Any, **_kwargs: Any) -> None: ...

            def list_sources(self, **_kwargs: Any) -> List[Dict[str, Any]]:
                return [{"sourceName": "Postgres", "connectionConfiguration": settings}]

            def close(self) -> None: ...

        monkeypatch.setattr(runner, "AirbyteRestClient", Client)

    assert main(["import", tool, source, *flags, "--out", "library.fluid.yaml"]) == 0

    contract = yaml.safe_load((tmp_path / "library.fluid.yaml").read_text(encoding="utf-8"))
    connection = contract["builds"][0]["properties"]["source"]["connection"]
    as_written = {"password": "{{ env.PASSWORD }}"}  # pragma: allowlist secret (a name)
    by_reference = {"secretRef": "env://PASSWORD"}  # pragma: allowlist secret (a name)
    reference = as_written if previews else by_reference
    assert connection == {"host": "db.library.example", **reference}


def test_the_cleaning_of_a_dbt_description_joins_no_new_placeholder() -> None:
    text = "{{a}} {}}{ env.SHELF }{{}"
    assert "{{" not in _scrub_display_text(text, field_desc="x", report=ImportReport())


def test_a_table_with_no_column_left_is_left_out() -> None:
    said: List[str] = []
    assert usable_table(["loans"], [(_BAD, "integer")], said.append) is None
    assert usable_table(["loans"], [], said.append) == []
    assert len(said) == 2 and "it has no other column" in said[1]
