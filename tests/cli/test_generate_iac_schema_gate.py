# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid generate iac`` refuses what the contract schema refuses, as ``fluid plan`` does."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest
import yaml

from fluid_build.cli import main

pytestmark = [pytest.mark.unit]


def _contract(**changes: Any) -> Dict[str, Any]:
    location = {"account": "library-main", "database": "SHELF_DB", "schema": "LENDING"}
    contract: Dict[str, Any] = {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Loans",
        "domain": "library",
        "metadata": {
            "layer": "Silver",
            "owner": {"team": "desk", "email": "desk@library.example.org"},
        },
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "version": "1.0.0",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {**location, "table": "LOANS"},
                },
                "contract": {"schema": [{"name": "id", "type": "integer"}]},
            }
        ],
    }
    contract.update(changes)
    return {key: value for key, value in contract.items() if value is not None}


def _misspelled() -> Dict[str, Any]:
    contract = _contract()
    contract["exposes"][0]["polcy"] = {"classification": "PII"}
    return contract


def _with_an_alert_that_names_a_password() -> Dict[str, Any]:
    route = {"kind": "email", "to": ["ops:hunter2-hunter2@mail.example.org"]}
    return _contract(alerts={"routes": [route]})


@pytest.fixture(autouse=True)
def _an_account_in_the_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("SNOWFLAKE_ACCOUNT", "library-main")
    monkeypatch.chdir(tmp_path)


def _run(capsys: Any, contract: Dict[str, Any], *argv: str) -> Tuple[int, str, str]:
    path = Path("contract.fluid.yaml")
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    code = main(["--no-color", *argv[:-1], str(path), "--out", argv[-1]])
    shown = capsys.readouterr()
    return code, shown.out, shown.err


def _error_lines(out: str, err: str) -> List[str]:
    """What names the errors: the lines of the message, and the log's one per error."""
    lines = [line for line in out.splitlines() if re.match(r"\s+(errors|error_count): ", line)]
    logged = [line for line in err.splitlines() if "contract_schema_error" in line]
    assert logged
    # From the error on: the time and the command before it differ, whatever the log's format.
    return lines + [line[line.index("detail") :] for line in logged]


BROKEN = {
    "a misspelled field": _misspelled(),
    "a block the schema has not": _contract(security={"access_control": {"grants": []}}),
    "two errors": {**_misspelled(), "id": 7},
    "no id": _contract(id=None),
    "an alert route": _with_an_alert_that_names_a_password(),
}


class TestABrokenContract:
    @pytest.mark.parametrize("contract", BROKEN.values(), ids=BROKEN.keys())
    def test_gets_the_exit_code_and_the_error_lines_of_plan(self, capsys, contract):
        """A caller that shows plan's errors shows these with the code it has."""
        planned = _run(capsys, contract, "plan", "p.json")
        generated = _run(capsys, contract, "generate", "iac", "iac")
        assert generated[0] == planned[0] == 1
        lines = _error_lines(*generated[1:])
        assert lines and lines == _error_lines(*planned[1:])
        assert not Path("iac").exists() and not Path("p.json").exists()
        assert "hunter2" not in "".join(generated[1:])

    @pytest.mark.parametrize("argv", [("generate", "iac", "iac"), ("plan", "p.json")])
    def test_the_field_is_named(self, capsys, argv):
        _code, out, _err = _run(capsys, _misspelled(), *argv)
        lines = [line for line in out.splitlines() if line.strip()]
        assert lines[0].startswith("❌ ") and "ERR_" in lines[0]
        (errors,) = [line for line in lines if line.startswith("  errors: ")]
        assert "exposes[0]" in errors and "polcy" in errors

    def test_has_an_error_code_of_its_own(self, capsys):
        _code, out, _err = _run(capsys, _misspelled(), "generate", "iac", "iac")
        assert "generate_iac_contract_invalid" in out and "``fluid generate iac`` will not" in out

    def test_of_a_version_before_0_7_is_refused_too(self, capsys):
        old = _contract(fluidVersion="0.5.7")
        code, out, _err = _run(capsys, old, "generate", "iac", "iac")
        assert code == 1 and "contract_version_unsupported" in out
        assert not Path("iac").exists()


class TestAContractTheSchemaTakes:
    def test_gets_its_module(self, capsys):
        code, out, err = _run(capsys, _contract(), "generate", "iac", "iac")
        assert code == 0, out + err
        assert "snowflake_table" in Path("iac/main.tf.json").read_text(encoding="utf-8")

    def test_is_read_with_its_fragments_and_its_overlay(self, capsys):
        """Checked after both are in place: neither the base nor the overlay is whole."""
        contract = _contract()
        (expose,) = contract["exposes"]
        Path("binding.yaml").write_text(yaml.safe_dump(expose["binding"]), encoding="utf-8")
        expose["binding"] = {"$ref": "./binding.yaml"}
        del contract["name"]
        Path("overlays").mkdir()
        Path("overlays/prod.yaml").write_text("name: Loans\n", encoding="utf-8")
        path = Path("contract.fluid.yaml")
        path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
        assert main(["generate", "iac", str(path), "--env", "prod", "--out", "iac"]) == 0
        assert main(["generate", "iac", str(path), "--out", "other"]) == 1
        assert "'name' is a required property" in capsys.readouterr().out

    def test_with_a_variable_that_is_not_set_says_which(self, capsys, monkeypatch):
        monkeypatch.delenv("LIBRARY_TABLE", raising=False)
        contract = _contract()
        contract["exposes"][0]["binding"]["location"]["table"] = "{{ env.LIBRARY_TABLE }}"
        code, out, err = _run(capsys, contract, "generate", "iac", "iac")
        assert code == 1 and "LIBRARY_TABLE" in out + err
        assert "contract_invalid" not in out


class TestATopLevelTrigger:
    """``execution`` at the top level is in no schema. Only this command makes a Cloud Run service
    and its schedule from it, so on Google Cloud it goes on with a warning."""

    TRIGGER = {
        "trigger": {
            "type": "schedule",
            "cron": "0 6 * * *",
            "properties": {"image": "europe-west1-docker.pkg.dev/library/run/loans:1"},
        }
    }
    PLACES = {
        "gcp": ("bigquery_table", {"project": "library-prod", "dataset": "desk", "table": "loans"}),
        "aws": ("glue_table", {"bucket": "library-loans", "database": "desk", "table": "loans"}),
        "snowflake": (
            "snowflake_table",
            {"account": "a-b", "database": "D", "schema": "S", "table": "LOANS"},
        ),
    }

    def _on(self, cloud: str, **changes: Any) -> Dict[str, Any]:
        contract = _contract(execution=self.TRIGGER, **changes)
        fmt, location = self.PLACES[cloud]
        location = {**location, **({} if cloud == "snowflake" else {"region": "europe-west1"})}
        contract["exposes"][0]["binding"] = {
            "platform": cloud,
            "format": fmt,
            "location": location,
        }
        return contract

    @pytest.mark.parametrize("asked", [[], ["--provider", "gcp"]], ids=["detected", "asked"])
    def test_on_google_cloud_it_is_read_with_one_warning(self, capsys, asked):
        code, out, err = _run(capsys, self._on("gcp"), "generate", "iac", *asked, "out")
        assert code == 0, out + err
        module = json.loads(Path("out/main.tf.json").read_text(encoding="utf-8"))["resource"]
        assert module["google_cloud_run_v2_service"] and module["google_cloud_scheduler_job"]
        assert (out + err).count("which no version of the schema knows") == 1

    def test_another_fault_is_refused_for_itself(self, capsys):
        contract = self._on("gcp")
        contract["exposes"][0]["polcy"] = {"classification": "PII"}
        code, out, err = _run(capsys, contract, "generate", "iac", "out")
        assert code == 1 and not Path("out").exists()
        assert "polcy" in out and "a later version may stop" not in out + err

    @pytest.mark.parametrize("cloud", ["aws", "snowflake"])
    def test_on_another_cloud_it_is_refused(self, capsys, cloud):
        code, out, _err = _run(capsys, self._on(cloud), "generate", "iac", "out")
        assert code == 1 and not Path("out").exists()
        assert "'execution' was unexpected" in out

    def test_a_contract_without_one_says_nothing_of_it(self, capsys):
        contract = {k: v for k, v in self._on("gcp").items() if k != "execution"}
        code, out, err = _run(capsys, contract, "generate", "iac", "out")
        assert code == 0 and "execution" not in out + err, out + err

    def test_plan_refuses_it(self, capsys):
        code, out, _err = _run(capsys, self._on("gcp"), "plan", "plan.json")
        assert code == 1 and not Path("plan.json").exists()
        assert "'execution' was unexpected" in out
