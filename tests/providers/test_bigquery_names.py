# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""One rule for BigQuery names, where a name goes into a statement or a request path.

BigQuery takes a hyphen, a space and any script in a table name, and a project id may be
scoped to a domain (``example.com:my-project``). The planner, ``fluid rollback`` and the live
checks each held a rule that allowed letters, digits and underscores only, so ``fluid diff``
failed on such a contract and ``fluid rollback`` refused the table. The list stays closed:
nothing that could end a quoted name or change a path passes.
"""

from __future__ import annotations

import json
import logging
import unicodedata
from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

from fluid_build.cli import main, rollback
from fluid_build.cli._common import CLIError
from fluid_build.cli._diff_live import _is_bigquery_id
from fluid_build.providers import bigquery_validation
from fluid_build.providers.gcp.plan.planner import plan_actions
from fluid_build.providers.gcp.util.names import (
    validate_bq_dataset,
    validate_bq_project,
    validate_bq_table,
    validated_bq_fqn,
)

pytestmark = pytest.mark.unit

PROJECT = "library-prod"
SCOPED = "example.com:library-prod"

TABLES = [
    "loans",
    "daily-loans",
    "-loans",
    "loans 01",
    "00_loans",
    "étudiant-01",
    "お客様",
    "ग्राहक",
]

#: One name for each group the closed list leaves out.
REFUSED = {
    "backtick": "loans`x",
    "backslash": "loans\\x",
    "single-quote": "loans'x",
    "double-quote": 'loans"x',
    "dot": "loans.x",
    "slash": "loans/x",
    "colon": "loans:x",
    "semicolon": "loans; DROP TABLE x",
    "percent": "loans%2e",
    "question-mark": "loans?x",
    "hash": "loans#x",
    "wildcard": "loans_*",
    "partition": "loans$20261223",
    "newline": "loans\n",
    "tab": "loans\tx",
    "null": "loans\x00",
    "escape": "loans\x1b[2J",
    "zero-width": "loans\u200bx",
    "direction-mark": "loans\u202ex",
    "line-separator": "loans\u2028x",
    "surrogate": "loans\ud800",
    "unassigned": "loans\u0378",
    "symbol": "loans+x",
    "emoji": "loans\U0001f600",
    "empty": "",
    "not-text": 7,
}


@pytest.mark.parametrize("table", TABLES)
def test_a_table_name_bigquery_documents_is_taken(table):
    assert validate_bq_table(table) == table


@pytest.mark.parametrize("table", REFUSED.values(), ids=REFUSED)
def test_anything_else_in_a_table_name_is_refused(table):
    with pytest.raises(ValueError, match="Invalid BigQuery table name"):
        validate_bq_table(table)
    assert not _is_bigquery_id(PROJECT, "library", table)


def test_the_length_of_a_table_name_is_counted_in_bytes():
    assert validate_bq_table("é" * 512)
    for table in ("é" * 513, "a" * 1025):
        with pytest.raises(ValueError, match="Invalid BigQuery table name"):
            validate_bq_table(table)


@pytest.mark.parametrize("dataset", ["library", "_hidden", "2026_loans", "Library"])
def test_a_dataset_holds_letters_digits_and_underscores(dataset):
    assert validate_bq_dataset(dataset) == dataset


@pytest.mark.parametrize(
    "dataset", ["my-library", "my library", "bücher", "a.b", "a`b", "a\n", "", 7]
)
def test_a_dataset_holds_nothing_else(dataset):
    with pytest.raises(ValueError, match="Invalid BigQuery dataset name"):
        validate_bq_dataset(dataset)


@pytest.mark.parametrize("project", [PROJECT, SCOPED, "a.b-c.example:library-prod", "Library-Test"])
def test_a_project_id_may_be_scoped_to_a_domain(project):
    assert validate_bq_project(project) == project


@pytest.mark.parametrize(
    "project",
    [
        "example:library-prod",
        "example.com:",
        ":library-prod",
        "example..com:library-prod",
        "example.com:x:library-prod",
        "example.com`:library-prod",
        "example.com/x:library-prod",
        "Example.com:library-prod",
        "a." * 127 + "com:library-prod",
        "example.com:library-prod\n",
        "library.prod",
        "library-prod-",
        "-library-prod",
        "short",
        None,
    ],
)
def test_no_other_project_id_is_taken(project):
    with pytest.raises(ValueError, match="Invalid BigQuery project id"):
        validate_bq_project(project)


def test_an_ordinary_name_keeps_its_text_and_a_scoped_project_is_quoted_alone():
    assert validated_bq_fqn(PROJECT, "library", "loans") == "`library-prod.library.loans`"
    assert validated_bq_fqn(PROJECT, "library", "-loans") == "`library-prod.library.-loans`"
    assert validated_bq_fqn(SCOPED, "library", "loans") == f"`{SCOPED}`.`library`.`loans`"


NAMES = [(PROJECT, "daily-loans"), (SCOPED, "loans"), (PROJECT, "-loans")]


def _contract(project: str, table: str) -> Dict[str, Any]:
    location = {"project": project, "dataset": "library", "table": table, "region": "EU"}
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "silver.library.loans_v1",
        "name": "Library loans",
        "domain": "library",
        "metadata": {"layer": "Silver", "owner": {"team": "library"}},
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {"platform": "gcp", "format": "bigquery_table", "location": location},
                "contract": {"schema": [{"name": "loan_id", "type": "string"}]},
            }
        ],
        "builds": [
            {
                "id": "load",
                "pattern": "embedded-logic",
                "engine": "sql",
                "properties": {"sql": "SELECT 'a' AS loan_id"},
                "outputs": ["loans"],
            }
        ],
    }


@pytest.mark.parametrize(("project", "table"), NAMES)
class TestWhereANameGoes:
    @pytest.mark.parametrize("mode", ["amend", "replace"])
    def test_the_planner_plans_the_build(self, project, table, mode):
        actions = plan_actions(
            _contract(project, table), project, "europe-west1", logging.getLogger("t"), mode=mode
        )
        (build,) = [action for action in actions if action.get("phase") == "build"]
        if mode == "amend":
            target = validated_bq_fqn(project, "library", table)
            assert build["sql"].startswith(f"INSERT INTO {target}\n")
        else:
            wanted = {"project": project, "dataset": "library", "table": table}
            assert build["destination"] == wanted

    def test_plan_and_diff_take_the_contract(self, project, table, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("FLUID_PROVIDER", raising=False)
        path = tmp_path / "contract.fluid.yaml"
        text = yaml.safe_dump(_contract(project, table), sort_keys=False, allow_unicode=True)
        path.write_text(text, encoding="utf-8")
        assert main(["plan", str(path), "--out", str(tmp_path / "plan.json")]) == 0
        assert main(["diff", str(path), "--no-live", "--out", str(tmp_path / "diff.json")]) == 0

    def test_rollback_restores_the_table(self, project, table, tmp_path, capsys):
        backup = f"BACKUP_{table}_1"
        state = self._state(tmp_path, project, table, backup)
        argv = ["rollback", "--state-file", str(state), "--env", "dev"]
        assert main([*argv, "--product", "silver.library.loans_v1", "--dry-run"]) == 0
        shown = capsys.readouterr().out.replace("\n", "")
        assert validated_bq_fqn(project, "library", backup) in shown

    def test_the_live_checks_name_the_table(self, project, table):
        reference = bigquery_validation._build_bq_table_ref(f"{project}.library.{table}", None)
        assert reference == f"`{project}`.`library`.`{table}`"
        assert bigquery_validation._build_bq_table_ref(f"library.{table}", project) == reference
        assert _is_bigquery_id(project, "library", table)

    @staticmethod
    def _state(folder: Path, project: str, table: str, backup: str) -> Path:
        location = {"database": project, "schema": "library", "table": table}
        snapshot = {
            "timestamp": "2026-12-23T00:00:00Z",
            "env": "dev",
            "product_id": "silver.library.loans_v1",
            "backup_name": backup,
            "provider": "gcp",
            "location": {**location, "backup_table": backup},
        }
        path = folder / "rollback-state.json"
        path.write_text(json.dumps({"version": "1", "snapshots": [snapshot]}), encoding="utf-8")
        return path


#: Without the empty name: an expose with none is named by the build's output.
WRITTEN = {group: name for group, name in REFUSED.items() if name}


@pytest.mark.parametrize("table", WRITTEN.values(), ids=WRITTEN)
def test_a_refused_name_reaches_no_statement(table):
    contract = _contract(PROJECT, "loans")
    contract["exposes"][0]["binding"]["location"]["table"] = table
    with pytest.raises(ValueError, match="Invalid BigQuery table name"):
        plan_actions(contract, PROJECT, "europe-west1", logging.getLogger("t"), mode="replace")
    if isinstance(table, str):
        with pytest.raises(ValueError):
            bigquery_validation._build_bq_table_ref(f"{PROJECT}.library.{table}", None)
    location = {"database": PROJECT, "schema": "library", "table": table}
    snapshot = {"backup_name": "b", "location": {**location, "backup_table": "b"}}
    with pytest.raises(CLIError, match="rollback_bigquery_invalid_identifier"):
        rollback._restore_bigquery(snapshot, dry_run=True)


@pytest.mark.parametrize("table", WRITTEN.values(), ids=WRITTEN)
def test_the_additive_plan_quotes_a_refused_name(table):
    """The module is built with such a name, and a planner that fails stops the command. So the
    planner's SQL holds the name between backticks that nothing in it can close."""
    contract = _contract(PROJECT, "loans")
    contract["exposes"][0]["binding"]["location"]["table"] = table
    try:
        actions = plan_actions(contract, PROJECT, "europe-west1", logging.getLogger("t"))
    except ValueError:
        assert any(unicodedata.category(char) == "Cc" for char in str(table))
        return
    (build,) = [action for action in actions if action.get("phase") == "build"]
    quoted = str(table).replace("\\", "\\\\").replace("`", "\\`")
    assert build["sql"] == f"INSERT INTO `{PROJECT}`.`library`.`{quoted}`\nSELECT 'a' AS loan_id"


@pytest.mark.parametrize(
    ("project", "dataset", "table"),
    [
        ("example", "com:other-project", "library.loans"),
        ("example", "com:other-project.library", "loans"),
        (PROJECT, "library.loans", "x"),
    ],
)
def test_the_live_checks_never_read_one_field_as_part_of_the_next(project, dataset, table):
    class NoQuery:
        def query(self, sql: str, **kwargs: Any) -> Any:
            raise AssertionError(f"a statement was run: {sql}")

    provider = bigquery_validation.BigQueryValidationProvider({"project_id": PROJECT})
    provider._client = NoQuery()
    expose = _contract(PROJECT, "loans")["exposes"][0]
    expose["binding"]["location"] = {"project": project, "dataset": dataset, "table": table}
    rules = [{"id": "r", "type": "completeness", "selector": "loan_id", "threshold": 1.0}]
    (issue,) = provider.run_quality_checks(expose, rules)
    assert "refusing to execute query" in issue.message


@pytest.mark.parametrize(
    ("project", "table", "written"),
    [
        (PROJECT, "loans", "library-prod.library.loans"),
        (PROJECT, "- daily loans", "'library-prod.library.- daily loans'"),
        # bq reads the project up to the last colon
        (SCOPED, "loans", "example.com:library-prod:library.loans"),
    ],
)
def test_the_suggested_command_names_the_table_in_one_argument(project, table, written):
    """The one place a name is written into a shell command, for a person to run."""
    provider = bigquery_validation.BigQueryValidationProvider({"project_id": project})
    result = provider.validate_resource(_contract(project, table)["exposes"][0], None)
    assert result.issues[0].suggestion.endswith(f"bq mk --table {written}")


def test_an_id_already_in_the_form_bq_reads_is_suggested_as_written():
    provider = bigquery_validation.BigQueryValidationProvider({"project_id": PROJECT})
    for written in ("library-prod:library.loans", f"{SCOPED}:library.loans"):
        result = provider.validate_resource({"binding": {"resource": written}}, None)
        assert result.issues[0].suggestion.endswith(f"bq mk --table {written}")


def test_a_recorded_name_cannot_start_a_line_of_its_own(monkeypatch):
    """The state file can be edited by hand, and its names are printed before any check."""
    name = "b\u3000c\n\x1b[1E[rollback] ok"  # the wide space is part of a valid name
    snapshot = {"timestamp": "t", "env": "dev", "product_id": "p", "backup_name": name}
    printed = []
    monkeypatch.setattr(rollback, "cprint", lambda text, **kwargs: printed.append((text, kwargs)))
    rollback._print_snapshot_list([snapshot], env_filter=None, product_filter=None)
    ((row, how),) = [line for line in printed if "[rollback] ok" in line[0]]
    assert row.endswith("b\u3000c??[1E[rollback] ok")
    assert row.replace("\u3000", "").isprintable()
    assert how["soft_wrap"] is True
