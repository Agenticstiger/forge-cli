# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``--env`` applies the contract's own ``environments`` block, from FLUID 0.8 on.

FLUID 0.8.0: an object changes member by member, an output is found by its ``exposeId``, and
anything else, such as a list, is replaced by what is given there. The schemas before 0.8 do not
say how, so an older contract keeps the block unused and the warning that says so.
"""

from __future__ import annotations

import copy
import json
import logging
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build import loader
from fluid_build._contract_loader import CLIError, load_contract_with_overlay
from fluid_build.api.contract import (
    ContractLoadError,
    load_contract,
    load_contract_from_dict,
    load_contract_from_text,
)
from fluid_build.cli import main
from fluid_build.cli.apply import _refuse_env_other_than_the_plan
from fluid_build.cli.generate_ci import _contract_documents

NEW, OLD = "0.8.0-preview.1", "0.7.7"
LOG = logging.getLogger("test")


def _output(name: str, **more: Any) -> Dict[str, Any]:
    place = {"path": f"out/{name}.parquet", "region": "eu-central-1"}
    return {
        "exposeId": name,
        "kind": "table",
        "binding": {"platform": "local", "format": "parquet", "location": place},
        "contract": {"schema": [{"name": "trip_id", "type": "string"}]},
        **more,
    }


def _build(output: str) -> Dict[str, Any]:
    return {
        "id": f"make_{output}",
        "pattern": "embedded-logic",
        "engine": "sql",
        "properties": {"language": "sql", "sql": "select '1' as trip_id"},
        "outputs": [output],
    }


def _contract(version: str = NEW, **environments: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": version,
        "kind": "DataProduct",
        "id": "bike_trips",
        "name": "Bike trips",
        "domain": "mobility",
        "metadata": {"layer": "Gold", "owner": {"team": "bikes", "email": "bikes@example.org"}},
        "tags": ["base", "city"],
        "labels": {"cost": "1", "area": "north"},
        "builds": [_build("stations"), _build("trips")],
        "exposes": [_output("stations"), _output("trips", tags=["one", "two"])],
        "environments": environments,
    }


PROD = {
    "metadata": {"owner": {"team": "ops"}},
    "tags": ["live"],
    "labels": {"cost": "2"},
    "exposes": [
        {
            "exposeId": "trips",
            "tags": ["three"],
            # The schema of the preview asks for a whole binding in an environment.
            "binding": {
                "platform": "local",
                "format": "parquet",
                "location": {"path": "prod/trips.parquet"},
            },
        }
    ],
}


@pytest.fixture(autouse=True)
def _each_note_once_more(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(loader, "_NOTED_MISSING_OVERLAYS", set())


def _write(folder: Path, document: Any, name: str = "contract.fluid.yaml") -> Path:
    file = folder / name
    file.parent.mkdir(parents=True, exist_ok=True)
    text = document if isinstance(document, str) else yaml.safe_dump(document, sort_keys=False)
    file.write_text(text, encoding="utf-8")
    return file


def _composed(folder: Path, document: Any, env: Any = "prod") -> Dict[str, Any]:
    return loader.compose_contract(_write(folder, document), env).document


class TestTheRuleOfFluid:
    def test_an_object_changes_member_by_member_and_a_list_is_replaced(self, tmp_path):
        composed = _composed(tmp_path, _contract(prod=PROD))
        assert composed["metadata"] == {
            "layer": "Gold",
            "owner": {"team": "ops", "email": "bikes@example.org"},
        }
        assert composed["labels"] == {"cost": "2", "area": "north"}
        assert composed["tags"] == ["live"]

    def test_an_output_is_found_by_its_name_and_not_by_its_place(self, tmp_path):
        stations, trips = _composed(tmp_path, _contract(prod=PROD))["exposes"]
        assert stations == _output("stations")
        assert trips["tags"] == ["three"]
        assert trips["binding"]["location"] == {
            "path": "prod/trips.parquet",
            "region": "eu-central-1",
        }
        assert trips["contract"] == _output("trips")["contract"]

    def test_a_list_of_objects_is_replaced_whole(self, tmp_path):
        """An overlay file merges such a list by its places; the block does not."""
        name = "com.example.alerts"
        base = _contract(prod={"exposes": [{"exposeId": "trips"}]})
        base["exposes"][1]["extensions"] = {name: {"to": [{"a": 1, "b": 2}, {"c": 3}], "x": 1}}
        change = {name: {"to": [{"a": 9}]}}
        base["environments"]["prod"]["exposes"][0]["extensions"] = change
        composed = _composed(tmp_path, base)
        assert composed["exposes"][1]["extensions"] == {name: {"to": [{"a": 9}], "x": 1}}

    def test_what_is_not_there_yet_is_added(self, tmp_path):
        base = _contract(prod={"extensions": {"com.example.costs": {"centre": "47"}}})
        base.pop("labels")
        base["environments"]["prod"]["labels"] = {"cost": "2"}
        composed = _composed(tmp_path, base)
        assert composed["extensions"] == {"com.example.costs": {"centre": "47"}}
        assert composed["labels"] == {"cost": "2"}

    def test_parts_that_yaml_shares_change_only_where_they_are_named(self, tmp_path):
        text = yaml.safe_dump(_contract(prod=PROD), sort_keys=False)
        shared = "&place\n" + text.split("binding:\n")[1].split("    contract:")[0]
        text = text.replace("binding:\n" + shared.split("\n", 1)[1], "binding: " + shared, 1)
        text = text.replace(
            "binding:\n" + yaml.safe_dump(_output("trips")["binding"]), "binding: *place\n"
        )
        document = yaml.safe_load(text)
        document["exposes"][1]["binding"] = document["exposes"][0]["binding"]
        dumped = yaml.dump(document, sort_keys=False)
        assert "*id" in dumped
        stations, trips = _composed(tmp_path, dumped)["exposes"]
        assert stations["binding"]["location"]["path"] == "out/stations.parquet"
        assert trips["binding"]["location"]["path"] == "prod/trips.parquet"


class TestWhichEnvironment:
    def test_without_one_the_block_stays_and_changes_nothing(self, tmp_path):
        contract = _contract(prod=PROD)
        assert _composed(tmp_path, contract, None) == contract

    def test_the_contract_of_one_environment_has_no_block_left(self, tmp_path):
        """A reader that applied another entry to it would mix the two."""
        for env in ("dev", "prod"):
            composed = _composed(tmp_path, _contract(prod=PROD, dev={"tags": ["dev"]}), env)
            assert "environments" not in composed

    def test_dev_is_applied_too(self, tmp_path):
        assert _composed(tmp_path, _contract(dev={"tags": ["dev"]}), "dev")["tags"] == ["dev"]

    def test_the_overlay_file_comes_after_the_block(self, tmp_path):
        overlay = {
            "labels": {"cost": "3"},
            "exposes": [{"exposeId": "trips", "binding": {"location": {"region": "eu-west-1"}}}],
        }
        _write(tmp_path, overlay, "overlays/prod.yaml")
        composed = loader.compose_contract(_write(tmp_path, _contract(prod=PROD)), "prod")
        assert composed.environment and composed.overlay
        assert composed.document["labels"] == {"cost": "3", "area": "north"}
        assert composed.document["exposes"][1]["binding"]["location"] == {
            "path": "prod/trips.parquet",
            "region": "eu-west-1",
        }

    def test_an_overlay_file_alone_takes_the_block_out_too(self, tmp_path):
        _write(tmp_path, {"tags": ["live"]}, "overlays/prod.yaml")
        composed = _composed(tmp_path, _contract(dev={"tags": ["dev"]}))
        assert composed["tags"] == ["live"]
        assert "environments" not in composed

    def test_a_name_that_is_not_there_is_told_which_are(self, tmp_path, caplog):
        contract = _contract(prod=PROD, dev={})
        with caplog.at_level(logging.WARNING):
            assert _composed(tmp_path, contract, "prodd") == contract
        assert "The contract's environments block names prod, dev." in caplog.text

    def test_an_entry_that_changes_nothing_is_an_environment(self, tmp_path, caplog):
        with caplog.at_level(logging.WARNING):
            composed = loader.compose_contract(_write(tmp_path, _contract(prod={})), "prod")
        assert composed.environment
        assert not caplog.records

    def test_a_workspace_that_expects_it_is_content(self, tmp_path):
        _write(tmp_path, {"expected-environments": {"trips": ["prod"]}}, "fluid.workspace.yaml")
        folder = tmp_path / "trips"
        assert _composed(folder, _contract(prod=PROD))["tags"] == ["live"]
        with pytest.raises(CLIError, match="An entry 'prod' in the contract's environments"):
            _composed(folder, _contract(dev={}))

    @pytest.mark.parametrize(("written", "name"), [("1", "1"), ("on", "True")])
    def test_a_name_that_yaml_reads_as_something_else(self, tmp_path, monkeypatch, written, name):
        """``1`` is a number there, and ``on`` is true: the schema sees ``True``."""
        monkeypatch.chdir(tmp_path)
        text = yaml.safe_dump(_contract(prod=PROD), sort_keys=False)
        file = _write(tmp_path, text.replace("  prod:", f"  {written}:"))
        assert main(["validate", "contract.fluid.yaml"]) == 0
        assert loader.available_environments(file) == [name]
        assert loader.compose_contract(file, name).document["tags"] == ["live"]

    def test_norway_has_to_be_in_quotes(self, tmp_path, monkeypatch, capsys):
        """``no`` is false to YAML as it is read here. ``--env no`` found nothing and took the
        contract as it is."""
        monkeypatch.chdir(tmp_path)
        text = yaml.safe_dump(_contract(prod=PROD), sort_keys=False)
        file = _write(tmp_path, text.replace("  prod:", "  no:"))
        with pytest.raises(loader.EnvironmentMergeError, match='in quotes, such as "no"'):
            loader.compose_contract(file, "no")
        assert main(["validate", "contract.fluid.yaml"]) == 0
        assert "in quotes" in "".join(capsys.readouterr())
        file = _write(tmp_path, text.replace("  prod:", '  "no":'))
        assert main(["validate", "contract.fluid.yaml"]) == 0
        assert "in quotes" not in "".join(capsys.readouterr())
        assert loader.compose_contract(file, "no").document["tags"] == ["live"]

    @pytest.mark.parametrize("overlay", [{"fluidVersion": NEW}, {"$ref": "../raised.yaml"}])
    def test_an_overlay_that_raises_the_version_raises_it_for_the_block_too(
        self, tmp_path, overlay
    ):
        _write(tmp_path, {"fluidVersion": NEW}, "raised.yaml")
        _write(tmp_path, overlay, "overlays/prod.yaml")
        composed = _composed(tmp_path, _contract(OLD, prod=PROD))
        assert composed["tags"] == ["live"] and "environments" not in composed

    def test_an_overlay_that_lowers_the_version_lowers_it_for_the_block_too(self, tmp_path):
        _write(tmp_path, {"fluidVersion": OLD}, "overlays/prod.yaml")
        contract = _contract(prod=PROD)
        assert _composed(tmp_path, contract) == {**contract, "fluidVersion": OLD}

    def test_a_file_read_without_its_references_is_the_same(self, tmp_path):
        """And what YAML shares between two outputs changes in one of them only."""
        contract = _contract(prod=PROD)
        contract["exposes"][1]["binding"] = contract["exposes"][0]["binding"]
        file = _write(tmp_path, yaml.dump(contract, sort_keys=False))
        composed = loader.load_with_overlay(file, "prod", resolve_refs=False)
        assert composed == loader.load_with_overlay(file, "prod")
        stations, trips = (o["binding"]["location"]["path"] for o in composed["exposes"])
        assert (stations, trips) == ("out/stations.parquet", "prod/trips.parquet")


@pytest.mark.own_version
class TestBefore08:
    def test_nothing_is_applied_and_the_warning_says_so(self, tmp_path, caplog):
        contract = _contract(OLD, prod=PROD)
        with caplog.at_level(logging.WARNING):
            assert _composed(tmp_path, contract) == contract
        assert (
            "The contract's environments block names 'prod', but forge-cli applies nothing from "
            "that block; an overlay is what changes a binding." in caplog.text
        )

    def test_an_overlay_file_leaves_the_block_where_it_is(self, tmp_path):
        _write(tmp_path, {"tags": ["live"]}, "overlays/prod.yaml")
        contract = _contract(OLD, prod=PROD)
        assert _composed(tmp_path, contract) == {**contract, "tags": ["live"]}

    def test_its_names_are_no_environments(self, tmp_path):
        assert loader.available_environments(_write(tmp_path, _contract(OLD, prod=PROD))) == []


class TestAnEntryThatCannotBeApplied:
    @pytest.mark.parametrize(
        ("changes", "said"),
        [
            ([{"exposeId": "tripz"}], "'tripz', and the contract has none of that name"),
            ([{"tags": ["a"]}], "names no exposeId"),
            ([{"exposeId": "trips"}, {"exposeId": "trips"}], "'trips' a second time"),
        ],
    )
    def test_it_stops_and_says_where(self, tmp_path, changes, said):
        file = _write(tmp_path, _contract(prod={"exposes": changes}))
        with pytest.raises(loader.EnvironmentMergeError) as stopped:
            loader.compose_contract(file, "prod")
        assert said in str(stopped.value)
        assert str(file) in str(stopped.value) and "/environments/prod/exposes/" in str(
            stopped.value
        )

    def test_it_names_the_outputs_that_are_there(self, tmp_path):
        file = _write(tmp_path, _contract(prod={"exposes": [{"exposeId": "tripz"}]}))
        with pytest.raises(RuntimeError, match="it has stations, trips"):
            loader.load_with_overlay(file, "prod")

    def test_validate_tells_it_without_an_environment(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        _write(tmp_path, _contract(prod={"exposes": [{"exposeId": "tripz"}]}))
        assert main(["validate", "contract.fluid.yaml"]) == 0
        assert "environments.prod.exposes[0]" in capsys.readouterr().out
        assert main(["validate", "contract.fluid.yaml", "--strict"]) == 1
        assert main(["validate", "contract.fluid.yaml", "--env", "prod"]) == 1


class TestAnEntryTheSchemaRefuses:
    """``fluid validate`` refuses it without ``--env``, so no command may act on it with one. It
    took effect: an entry could lift a masking rule or the allowed regions, and pass."""

    @pytest.fixture(autouse=True)
    def _project(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / "pyproject.toml").touch()

    ENTRIES = [
        pytest.param({"sovereignty": {"jurisdiction": "Global"}}, "sovereignty", id="regions"),
        pytest.param({"id": "other_product"}, "id", id="another product"),
        pytest.param({"builds": []}, "builds", id="builds"),
        pytest.param({"accessPolicy": {"grants": []}}, "accessPolicy", id="grants"),
        pytest.param(
            {"exposes": [{"exposeId": "trips", "policy": {"privacy": {"masking": []}}}]},
            "policy",
            id="masking",
        ),
        pytest.param(
            {"exposes": [{"exposeId": "trips", "contract": {}}]}, "contract", id="columns"
        ),
        pytest.param({"metadata": {"layer": "Bronze"}}, "layer", id="layer"),
        pytest.param({"exposes": {"trips": {"tags": ["a"]}}}, "exposes", id="outputs by name"),
        pytest.param({"tags": "live"}, "tags", id="a text for a list"),
        # The contract of this environment is then one of 0.7.7, whose block nobody checks.
        pytest.param({"fluidVersion": OLD, "builds": []}, "fluidVersion", id="an older version"),
        pytest.param({"fluidVersion": "0.9.0"}, "fluidVersion", id="a version nobody knows"),
        pytest.param([], "environments", id="a list"),
        pytest.param(None, "environments", id="nothing"),
    ]

    @pytest.mark.parametrize(("entry", "named"), ENTRIES)
    def test_no_command_acts_on_it(self, tmp_path, capsys, entry, named):
        _write(tmp_path, _contract(prod=entry))
        assert main(["validate", "contract.fluid.yaml"]) == 1
        for argv in (
            ["validate", "contract.fluid.yaml"],
            ["plan", "contract.fluid.yaml", "--out", "p.json"],
            ["bundle", "contract.fluid.yaml", "--format", "tgz", "--out", "b.tgz"],
            ["policy-check", "contract.fluid.yaml"],
            ["apply", "contract.fluid.yaml", "--yes"],
        ):
            capsys.readouterr()
            assert main([*argv, "--env", "prod"]) != 0
            assert named in "".join(capsys.readouterr())
        assert not any((tmp_path / name).exists() for name in ("p.json", "b.tgz", "out", "prod"))

    def test_the_message_holds_no_value(self, tmp_path):
        entry = {"exposes": [{"exposeId": "trips", "binding": "s3cret-value"}], "tags": [7]}
        with pytest.raises(loader.EnvironmentMergeError) as stopped:
            _composed(tmp_path, _contract(prod=entry))
        assert "environments.prod.exposes.0.binding" in str(stopped.value)
        assert "s3cret" not in str(stopped.value)

    def test_an_overlay_does_not_repair_it(self, tmp_path):
        """What the overlay writes into the result is not taken for the entry, nor the reverse."""
        _write(tmp_path, {"tags": ["right"]}, "overlays/prod.yaml")
        with pytest.raises(loader.EnvironmentMergeError, match="environments.prod.tags"):
            _composed(tmp_path, _contract(prod={"tags": "wrong"}))
        _write(tmp_path, {"labels": {"cost": 3}}, "overlays/prod.yaml")
        assert _composed(tmp_path, _contract(prod=PROD))["labels"]["cost"] == 3

    @pytest.mark.parametrize("resolved", [True, False])
    def test_nor_does_an_overlay_hide_it(self, tmp_path, resolved):
        """What an overlay makes of the block is not what was applied."""
        _write(tmp_path, {"environments": {"prod": {"builds": None}}}, "overlays/prod.yaml")
        file = _write(tmp_path, _contract(prod={"builds": []}))
        with pytest.raises((RuntimeError, loader.EnvironmentMergeError), match="builds"):
            loader.load_with_overlay(file, "prod", resolve_refs=resolved)


class TestReferences:
    def test_an_entry_in_a_file_of_its_own(self, tmp_path):
        _write(tmp_path, PROD, "environments/prod.yaml")
        contract = _contract(prod={"$ref": "./environments/prod.yaml"})
        composed = loader.compose_contract(_write(tmp_path, contract), "prod")
        assert composed.document["exposes"][1]["tags"] == ["three"]
        # A mistake in it is found in that file.
        found = composed.origins.locate(("exposes", 1, "binding", "location", "path"))
        assert found is not None and found[0].name == "prod.yaml"

    def test_a_pointer_is_not_merged_into_an_object(self, tmp_path):
        place = {"$ref": "#/exposes/0/binding"}
        contract = _contract(prod={"exposes": [{"exposeId": "trips", "binding": place}]})
        with pytest.raises(loader.RefResolutionError, match="applying '/environments/prod'"):
            _composed(tmp_path, contract)

    def test_the_refusal_speaks_of_the_environment(self, tmp_path):
        """There is no overlay file here."""
        contract = _contract(prod=PROD, staging={"$ref": "#/environments/prod"})
        with pytest.raises(loader.RefResolutionError) as entry:
            _composed(tmp_path, contract, "staging")
        contract["exposes"][1]["binding"] = {"$ref": "#/exposes/0/binding"}
        with pytest.raises(loader.RefResolutionError, match="the environment patches") as output:
            _composed(tmp_path, contract)
        assert "overlay" not in str(output.value) and "overlay" not in str(entry.value)

    def test_a_block_that_is_a_pointer_is_refused_and_not_passed_over(self, tmp_path):
        contract = {**_contract(), "environments": {"$ref": "#/labels"}}
        with pytest.raises(loader.RefResolutionError, match="Write the block out"):
            _composed(tmp_path, contract)
        assert _composed(tmp_path, contract, None)["tags"] == ["base", "city"]

    def test_a_pointer_where_nothing_was_is_followed(self, tmp_path):
        contract = _contract(
            prod={"exposes": [{"exposeId": "stations", "tags": {"$ref": "#/tags"}}]}
        )
        assert _composed(tmp_path, contract)["exposes"][0]["tags"] == ["base", "city"]

    def test_a_pointer_into_the_block_still_finds_it(self, tmp_path):
        contract = _contract(prod=PROD)
        contract["exposes"][0]["tags"] = {"$ref": "#/environments/prod/tags"}
        composed = _composed(tmp_path, contract)
        assert composed["exposes"][0]["tags"] == ["live"] and "environments" not in composed


def test_a_value_is_found_where_it_was_written(tmp_path):
    file = _write(tmp_path, _contract(prod=PROD))
    lines = file.read_text(encoding="utf-8").splitlines()
    origins = loader.compose_contract(file, "prod").origins

    def line(*path: Any) -> str:
        found = origins.locate(path)
        assert found is not None and found[0] == file.resolve() and found[1]
        return lines[found[1] - 1].strip()

    assert line("exposes", 1, "binding", "location", "path") == "path: prod/trips.parquet"
    assert line("exposes", 1, "tags", 0) == "- three"
    assert line("metadata", "owner", "team") == "team: ops"
    assert line("labels", "cost") == "cost: '2'"
    # What the environment left alone stands where it stood.
    assert line("metadata", "owner", "email") == "email: bikes@example.org"
    assert line("exposes", 0, "binding", "location", "path") == "path: out/stations.parquet"
    assert line("exposes", 1, "binding", "location", "region") == "region: eu-central-1"


class TestTheResultIsCheckedAgain:
    def test_by_the_schema(self, tmp_path, monkeypatch, capsys):
        """Each entry is right by itself, and the two together are not."""
        contract = _contract(prod={"exposes": [{"exposeId": "trips", "binding": {}}]})
        contract["exposes"][1]["binding"]["location"] = "no object"
        monkeypatch.chdir(tmp_path)
        _write(tmp_path, contract)
        assert main(["validate", "contract.fluid.yaml", "--env", "prod"]) == 1

    def test_by_the_region_the_contract_allows(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        place = {"platform": "aws", "format": "parquet", "location": {"region": "us-east-1"}}
        contract = _contract(prod={"exposes": [{"exposeId": "trips", "binding": place}]})
        contract["sovereignty"] = {"jurisdiction": "EU"}
        for output in contract["exposes"]:
            output["binding"]["platform"] = "aws"
            output["binding"]["location"]["bucket"] = "trips"
        _write(tmp_path, contract)
        assert main(["validate", "contract.fluid.yaml"]) == 0
        capsys.readouterr()
        assert main(["validate", "contract.fluid.yaml", "--env", "prod"]) == 1
        assert "us-east-1" in capsys.readouterr().out


class TestWhatIsMadeForOneEnvironment:
    """A bundle and a plan hold one environment, and refuse to be taken for another."""

    @pytest.fixture(autouse=True)
    def _project(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / "pyproject.toml").touch()
        _write(tmp_path, _contract(prod=PROD, dev={"tags": ["dev"]}))

    def _place(self, contract: Dict[str, Any]) -> str:
        return contract["exposes"][1]["binding"]["location"]["path"]

    def _bundle(self, *env: str) -> None:
        argv = ["bundle", "contract.fluid.yaml", "--format", "tgz", "--out", "b.tgz"]
        assert main([*argv, *env]) == 0

    def test_a_bundle_says_where_its_environment_came_from(self, capsys):
        self._bundle("--env", "prod")
        assert "env: prod (environments.prod of the contract)" in capsys.readouterr().err
        contract = load_contract_with_overlay("b.tgz", "prod", LOG)
        assert self._place(contract) == "prod/trips.parquet"
        assert "environments" not in contract

    @pytest.mark.parametrize("made_for", ["prod", None])
    def test_a_bundle_is_not_taken_for_another_environment(self, made_for):
        """Also ``dev``, which is the base by convention, where the contract has an entry."""
        self._bundle(*(["--env", made_for] if made_for else []))
        with pytest.raises(CLIError) as refused:
            load_contract_with_overlay("b.tgz", "dev", LOG)
        assert refused.value.event == "bundle_env_mismatch"

    @pytest.mark.parametrize("source", [{}, {"env": "prod"}, {"env": None}, None])
    def test_a_bundle_is_taken_by_its_contract_and_not_by_its_word(self, monkeypatch, source):
        """MANIFEST.json says which environment it was built for, and is not part of its digest."""
        self._bundle()
        monkeypatch.setattr("fluid_build.forge.core.bundle.read_bundle_source", lambda _p: source)
        with pytest.raises(CLIError) as refused:
            load_contract_with_overlay("b.tgz", "prod", LOG)
        assert refused.value.event == "bundle_env_mismatch"
        assert "still has the entry environments.prod" in refused.value.context["hint"]

    def test_a_base_bundle_is_dev_where_the_contract_has_no_such_entry(self, tmp_path):
        _write(tmp_path, _contract(prod=PROD))
        self._bundle()
        assert self._place(load_contract_with_overlay("b.tgz", "dev", LOG)) == "out/trips.parquet"

    def test_a_plan_names_it_and_holds_its_contract(self, tmp_path):
        assert main(["plan", "contract.fluid.yaml", "--env", "prod", "--out", "p.json"]) == 0
        plan = json.loads((tmp_path / "p.json").read_text(encoding="utf-8"))
        assert plan["contract_metadata"]["env"] == "prod"
        assert self._place(plan["contract"]) == "prod/trips.parquet"
        assert "environments" not in plan["contract"]

    @pytest.mark.parametrize("made_for", ["prod", None])
    def test_a_plan_is_not_applied_for_another_one(self, tmp_path, capsys, made_for):
        env = ["--env", made_for] if made_for else []
        assert main(["plan", "contract.fluid.yaml", *env, "--out", "p.json"]) == 0
        capsys.readouterr()
        assert main(["apply", "p.json", "--env", "dev", "--yes"]) == 1
        said = "".join(capsys.readouterr())
        assert "apply_env_differs_from_plan" in said
        assert not (tmp_path / "out").exists() and not (tmp_path / "prod").exists()

    def test_a_plan_that_left_the_entry_out_is_not_applied(self):
        """As one of a release before 0.60.0 did, which names the environment all the same."""
        contract = _contract(prod=PROD)
        for planned, applied in (("prod", "prod"), ("prod", None), (None, "prod")):
            with pytest.raises(CLIError) as refused:
                _refuse_env_other_than_the_plan(planned, applied, "p.json", contract)
            assert refused.value.event == "apply_env_differs_from_plan"
        for planned, applied in ((None, None), ("dev", "dev"), (None, "dev")):
            _refuse_env_other_than_the_plan(planned, applied, "p.json", contract)

    def test_apply_writes_where_the_environment_is(self, tmp_path):
        assert main(["apply", "contract.fluid.yaml", "--env", "prod", "--yes"]) == 0
        assert (tmp_path / "prod" / "trips.parquet").exists()
        assert not (tmp_path / "out" / "trips.parquet").exists()


class TestEveryReader:
    """The public loader gives what a command reads, from a file and from memory."""

    def test_a_file_a_text_and_a_document_are_the_same(self, tmp_path):
        file = _write(tmp_path, _contract(prod=PROD))
        text = file.read_text(encoding="utf-8")
        loaded = load_contract(file, env="prod")
        assert loaded.env == "prod" and loaded.overlay is None
        assert loaded.contract["tags"] == ["live"] and "environments" not in loaded.contract
        for base_dir in (None, tmp_path):
            again = load_contract_from_text(text, base_dir=base_dir, env="prod")
            assert again.contract == loaded.contract and again.env == "prod"

    def test_an_overlay_comes_after_the_entry_in_memory_too(self, tmp_path):
        overlay = {"labels": {"cost": "3"}}
        document = _contract(prod=PROD)
        kept = copy.deepcopy(document)
        for base_dir in (None, tmp_path):
            contract = load_contract_from_dict(
                document, base_dir=base_dir, env="prod", overlay=overlay
            ).contract
            assert contract["labels"] == {"cost": "3", "area": "north"}
            assert contract["tags"] == ["live"]
        assert document == kept

    def test_an_entry_that_cannot_be_applied_is_a_load_error(self, tmp_path):
        document = _contract(prod={"exposes": [{"exposeId": "tripz"}]})
        for base_dir in (None, tmp_path):
            with pytest.raises(ContractLoadError, match="tripz") as failed:
                load_contract_from_dict(document, base_dir=base_dir, env="prod")
            assert failed.value.event == "contract_load_failed"

    @pytest.mark.parametrize("whole", [True, False])
    def test_files_are_not_guessed(self, whole):
        document = _contract(prod={"$ref": "./prod.yaml"})
        if whole:
            document["environments"] = {"$ref": "./environments.yaml"}
        with pytest.raises(ContractLoadError) as failed:
            load_contract_from_dict(document, env="prod")
        assert failed.value.event == "contract_overlay_needs_base_dir"

    @pytest.mark.parametrize(("version", "env"), [(NEW, "staging"), (OLD, "prod")])
    def test_files_are_no_matter_where_nothing_is_applied(self, version, env):
        document = {**_contract(version, prod=PROD), "builds": [{"$ref": "./build.yaml"}]}
        loaded = load_contract_from_dict(document, env=env)
        assert loaded.unresolved_refs and loaded.contract["tags"] == ["base", "city"]

    @pytest.mark.parametrize("env", ["../prod", "", "a/b", "pr-12"])
    def test_a_name_no_command_takes_is_refused_in_memory_too(self, tmp_path, env):
        document = _contract(**{env: {"tags": ["x"]}})
        events = []
        for load in (
            lambda: load_contract(_write(tmp_path, document), env=env),
            lambda: load_contract_from_dict(document, env=env),
        ):
            with pytest.raises(ContractLoadError) as failed:
                load()
            events.append(failed.value.event)
        assert events[0] == events[1]

    def test_a_pipeline_is_written_for_every_environment(self, tmp_path):
        """``fluid generate ci`` reads what each of them needs, such as the client of its cloud."""
        cloud = {"platform": "gcp", "format": "bigquery_table", "location": {"dataset": "trips"}}
        contract = _contract(
            prod={"exposes": [{"exposeId": "trips", "binding": cloud}]}, **{"a/b": {"tags": ["x"]}}
        )
        file = _write(tmp_path, contract)
        _write(tmp_path, {"tags": ["y"]}, "overlays/stage.yaml")
        assert loader.available_environments(file) == ["stage", "prod"]
        documents: List[Dict[str, Any]] = _contract_documents(str(file))
        platforms = [d["exposes"][1]["binding"]["platform"] for d in documents]
        assert platforms == ["local", "local", "gcp"]
