# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A contract with privacy rules, distorting masks, placeholders, a data profile or an outside
producer in FLUID 0.7.7, and the same one with them in the extensions of 0.8.0: the same consumers
may read, the same columns are left out, the same values land and the same plan is made."""

from __future__ import annotations

import copy
import itertools
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest
import yaml

from fluid_build import _forge_extensions as ext
from fluid_build.build_runners._masking import MaskingPolicyError, masking_rules
from fluid_build.cli import main
from fluid_build.data_rules._compile import compile_rules
from fluid_build.policy import clearance
from fluid_build.policy.column_selection import restricted_columns
from tests.policy import _consumers
from tests.protected_product import PREVIEW, SECRET, into_08, new_product, old_product, write

pytestmark = [pytest.mark.unit, pytest.mark.own_version]

ROOT = Path(__file__).parents[1]
AUDIENCES = (None, "internal", "external")
CLEARANCES = (None, "public", "internal", "confidential", "restricted")
CLASSES = ("Public", "Internal", "Confidential", "Restricted")
TIERS = (None, ("full",), ("coarse",), ("distorted",), ("coarse", "distorted"))
#: Which columns of ``dues`` a mask moves: none, a mask of the core, some, and every sensitive one.
MASKS: Dict[str, List[Dict[str, Any]]] = {
    "none": [],
    "core": [{"column": "region", "strategy": "hash"}],
    "some": [{"column": "amount", "strategy": "scale"}],
    "mixed": [
        {"column": "amount", "strategy": "scale"},
        {"column": "region", "strategy": "hash"},
        {"column": "paid_on", "strategy": "shift"},
    ],
    "every": [
        {"column": "amount", "strategy": "scale"},
        {"column": "paid_on", "strategy": "shift"},
        {"column": "club", "strategy": "permute"},
    ],
}


def _gym(classification: str, masks: List[Dict[str, Any]]) -> Dict[str, Any]:
    consumers = []
    for number, (audience, level) in enumerate(itertools.product(AUDIENCES, CLEARANCES)):
        who: Dict[str, Any] = {"name": f"reader_{number}", "type": "application"}
        if audience is not None:
            who["audience"] = audience
        if level is not None:
            who["clearance"] = level
        consumers.append(who)
    contract = _consumers.contract(consumers)
    policy: Dict[str, Any] = {"classification": classification}
    if masks:
        policy["privacy"] = {"masking": copy.deepcopy(masks)}
    contract["exposes"][0]["policy"] = policy
    return contract


@pytest.mark.parametrize("masks", MASKS)
@pytest.mark.parametrize("classification", CLASSES)
def test_every_consumer_gets_the_same_answer(classification: str, masks: str) -> None:
    old = _gym(classification, MASKS[masks])
    read = ext.for_engines(into_08(old))

    answers = []
    for who in old["consumers"]:
        name = who["name"]
        assert clearance.consumer(read, name) == clearance.consumer(old, name)
        for expose, tier in itertools.product(("dues", "members", "clubs"), TIERS):
            given = [
                clearance.decide(each, clearance.consumer(each, name), [expose], tier)
                for each in (old, read)
            ]
            assert given[0] == given[1], (who, expose, tier)
            answers.append(given[0].allowed)
    assert {True, False} == set(answers), "a matrix with one answer shows nothing"
    for before, after in zip(old["exposes"], read["exposes"], strict=True):
        assert restricted_columns(after).keys() == restricted_columns(before).keys()


def test_a_consumer_of_0_7_7_still_takes_no_extensions() -> None:
    contract = {"fluidVersion": "0.7.7", "consumers": [{"name": "a", "extensions": {}}]}

    with pytest.raises(clearance.ClearanceError) as caught:
        clearance.consumer(contract, "a")

    assert caught.value.event == "consumer_declaration_invalid"


@pytest.mark.parametrize(
    "more",
    [
        {"column": "trip_id", "strategy": "shift"},
        {"column": "fee", "strategy": "hash"},
        {"column": "FEE", "strategy": "permute"},
        {"column": "day", "strategy": "k_anonymity"},
        {"column": "nobody", "strategy": "shift"},
        {"column": "station", "strategy": "shift", "params": {"minDays": 1}},
    ],
    ids=lambda mask: f"{mask['column']}-{mask['strategy']}",
)
def test_a_mask_of_the_core_and_one_of_the_extension_are_judged_together(
    more: Dict[str, Any],
) -> None:
    old = old_product()
    old["exposes"][0]["policy"]["privacy"]["masking"].append(more)
    read = ext.for_engines(into_08(old))

    found = []
    for contract in (old, read):
        try:
            rules = masking_rules(contract["exposes"][0])
            found.append([rule.describe() | {"column": rule.column} for rule in rules])
        except MaskingPolicyError as exc:
            found.append([exc.code, exc.column, exc.strategy])
    assert found[0] == found[1]


def test_the_same_placeholders_are_bounded() -> None:
    old = old_product()
    station = old["exposes"][0]["contract"]["schema"][2]
    station["placeholders"].update({"mustBeLessOrEqualTo": 10, "unit": "percent"})

    found = [
        [
            (rule.id, rule.kind, rule.status, rule.band, rule.reads)
            for rule in compile_rules(contract, dialect="duckdb")
        ]
        for contract in (old, into_08(old))
    ]

    assert found[0] == found[1]
    assert any("placeholders" in rule[0] for rule in found[0])


# ── the commands ──────────────────────────────────────────────────────────────


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.delenv("FLUID_PROVIDER", raising=False)
    for name in ("FLUID_DISTORTION_MARKERENV", "FLUID_DISTORTION_SECRET"):
        monkeypatch.setenv(name, SECRET)
    return tmp_path


def _landing(old: Dict[str, Any]) -> Dict[str, Any]:
    """The product with its one landed output, and each secret in the environment."""
    old["exposes"] = old["exposes"][:1]
    masks = old["exposes"][0]["policy"]["privacy"]["masking"]
    del masks[2]["params"]["secretKeyring"]
    return old


def _forms(old: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {"old": old, "new": into_08(old)}


def _in_folder(
    work: Path, monkeypatch: pytest.MonkeyPatch, form: str, contract: Dict[str, Any]
) -> Path:
    folder = work / form / "product"
    folder.mkdir(parents=True)
    write(folder, contract)
    (folder / "data" / "trips.csv").unlink()
    monkeypatch.chdir(folder)
    return folder


@pytest.mark.parametrize("source", ["file", "plan", "bundle"])
def test_the_same_values_land(work: Path, monkeypatch: pytest.MonkeyPatch, source: str) -> None:
    landed: Dict[str, Tuple[int, Optional[str]]] = {}
    for form, contract in _forms(_landing(old_product())).items():
        folder = _in_folder(work, monkeypatch, form, contract)
        given = "contract.fluid.yaml"
        if source == "bundle":
            assert main(f"bundle {given} --out b.tgz --format tgz".split()) == 0
            given = "b.tgz"
        if source == "plan":
            assert main(f"plan {given} --mode amend-and-build --out plan.json".split()) == 0
            given = "plan.json"
        rc = main(f"apply {given} --yes --mode amend-and-build".split())
        path = folder / "data" / "trips.csv"
        landed[form] = (rc, path.read_text(encoding="utf-8") if path.exists() else None)

    assert landed["old"] == landed["new"]
    rc, text = landed["old"]
    assert rc == 0 and text is not None
    assert "T-0001" not in text and "2026-01-05" not in text and ",250.5" not in text


def test_a_build_that_masks_nothing_is_refused_in_both_forms(
    work: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    old = _landing(old_product())
    old["builds"] = [
        {
            "id": "land",
            "pattern": "embedded-logic",
            "engine": "sql",
            "outputs": ["trips"],
            "properties": {
                "sql": "SELECT * FROM trips_in",
                "parameters": {"inputs": [{"name": "trips_in", "path": "in/trips.csv"}]},
            },
        }
    ]
    for form, contract in _forms(old).items():
        folder = _in_folder(work, monkeypatch, form, contract)
        for command in (
            "plan contract.fluid.yaml --out plan.json",
            "apply contract.fluid.yaml --yes",
        ):
            assert main(command.split()) != 0, (form, command)
            said = "".join(capsys.readouterr())
            assert "masking" in said and "fee" in said, (form, command)
        assert not (folder / "data" / "trips.csv").exists() and not (folder / "plan.json").exists()


def test_the_same_records_are_masked_by_hand(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    found = {}
    for form, contract in _forms(_landing(old_product())).items():
        folder = _in_folder(work, monkeypatch, form, contract)
        rc = main("mask contract.fluid.yaml --in in --out masked".split())
        found[form] = (
            rc,
            {
                path.name: path.read_text(encoding="utf-8")
                for path in sorted((folder / "masked").glob("*"))
                if path.suffix == ".csv"
            },
        )
    assert found["old"] == found["new"]


def _alike(text: str) -> str:
    return text.replace(PREVIEW, "0.7.7")


def _put_back(node: Any) -> Any:
    """A piece of a plan with each part at its place of 0.7.7 and no extension: a step repeats
    parts of the contract, which the plan holds as written."""
    if isinstance(node, list):
        return [_put_back(item) for item in node]
    if not isinstance(node, dict):
        return node
    if "exposes" in node and "fluidVersion" in node:  # a step may carry the whole contract
        node = ext.at_old_places_only(ext.for_findings(node))
        node.pop("requiredExtensions", None)
    elif "exposeId" in node and "extensions" in node:
        alone = {"fluidVersion": PREVIEW, "exposes": [node]}
        node = ext.at_old_places_only(ext.for_findings(alone))["exposes"][0]
    elif "extensions" in node and {"name", "type"} <= set(node):  # a column by itself
        alone = {"fluidVersion": PREVIEW, "exposes": [{"contract": {"schema": [node]}}]}
        read = ext.at_old_places_only(ext.for_findings(alone))
        node = read["exposes"][0]["contract"]["schema"][0]
    return {key: _put_back(value) for key, value in node.items()}


def test_the_same_steps_of_a_plan(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    steps = {}
    for form, contract in _forms(old_product()).items():
        folder = _in_folder(work, monkeypatch, form, contract)
        assert main("plan contract.fluid.yaml --out plan.json".split()) == 0
        plan = (folder / "plan.json").read_text(encoding="utf-8")
        assert ext.READ_MARK not in plan
        actions = json.dumps(_put_back(json.loads(plan)["actions"]), sort_keys=True)
        steps[form] = _alike(actions).replace(str(folder.resolve()), "<folder>")
    assert steps["new"] == steps["old"]


@pytest.mark.parametrize("consumer", [None, "city", "desk", "plain"])
def test_the_port_starts_for_the_same_consumers(
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    consumer: Optional[str],
) -> None:
    from tests.output_ports._serve_harness import serve_runner

    found = {}
    for form, contract in _forms(old_product()).items():
        folder = _in_folder(work, monkeypatch, form, contract)
        serve = serve_runner(
            folder, monkeypatch, capsys, folder / "contract.fluid.yaml", expose_id="trips"
        )
        rc, err, started = serve(consumer=consumer)
        found[form] = (rc, "consumer_" in err, len(started))
        for given in started:
            left_out = set(restricted_columns(given["expose"]))
            assert left_out == {"fee", "day", "trip_id"}, form
    assert found["old"] == found["new"]
    assert found["old"][0] == (1 if consumer == "city" else 0)


@pytest.mark.parametrize("written", [True, False], ids=["as written", "for the engines"])
@pytest.mark.usefixtures("in_a_scratch_directory")
def test_the_port_answers_the_same_in_a_program(tmp_path: Path, written: bool) -> None:
    pytest.importorskip("mcp")
    from fluid_build.output_ports.mcp import OutputPortMcpServer, OutputPortPolicy
    from fluid_build.output_ports.mcp._handlers import tool_sample

    answers = []
    for contract in (old_product(), new_product()):
        path = str(write(tmp_path, contract).parent / "data" / "trips.csv")
        contract["exposes"][0]["binding"]["location"]["path"] = path
        given = contract if written else ext.for_engines(contract)
        server = OutputPortMcpServer(
            contract=given,
            expose=given["exposes"][0],
            policy=OutputPortPolicy(readable_paths=(tmp_path.resolve(),)),
        )
        answers.append(tool_sample(server.state, {"limit": 10}))
        server.state.close_driver()

    assert answers[0] == answers[1]
    shown = json.dumps(answers[0], default=str)
    assert "north" in shown
    assert "T-0001" not in shown and "250.5" not in shown and "2026-02-07" not in shown


@pytest.mark.parametrize("formal", [True, False])
def test_the_same_profile_is_released(
    work: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], formal: bool
) -> None:
    pytest.importorskip("flux_stats")
    rows = "trip_id,rider,station,fee,day\n" + "".join(
        f"T-{n:04},r{n % 40},{'north' if n % 2 else 'south'},{n % 90}.50,2026-01-{n % 27 + 1:02}\n"
        for n in range(400)
    )
    found = {}
    for form, contract in _forms(_landing(old_product())).items():
        block = (
            contract["privacy"] if form == "old" else contract["extensions"][ext.PRIVACY]["privacy"]
        )
        block["formalDpRequired"] = formal
        folder = work / form / "product"
        folder.mkdir(parents=True)
        write(folder, contract, rows)
        monkeypatch.chdir(folder)
        argv = "profile contract.fluid.yaml --expose-id trips --allow-non-dp-release"
        rc = main([*argv.split(), "--source", "data/trips.csv", "--out", "profile.json"])
        said = "".join(capsys.readouterr())
        path = folder / "profile.json"
        held = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
        found[form] = (rc, held if held is None else sorted(held), "rider" in said)
        if held is not None:
            assert "r17" not in json.dumps(held), "a listed column is withheld"
            found[form] = (*found[form], held.get("columns"), held.get("exposes"))
    assert found["old"] == found["new"]
    assert (found["old"][0] == 0) is not formal


def _cloud(platform: str, masks: bool) -> Dict[str, Any]:
    """The landed output in a cloud, and the topic that something else writes."""
    old = old_product()
    trips, _profile, events = old["exposes"]
    places: Dict[str, Dict[str, Any]] = {
        "aws": {
            "platform": "aws",
            "format": "parquet",
            "location": {"bucket": "bike-data", "path": "trips/", "database": "bikes"},
        },
        "gcp": {
            "platform": "gcp",
            "format": "bigquery_table",
            "location": {"project": "bike-data", "dataset": "bikes", "table": "trips"},
        },
    }
    trips["binding"] = places[platform]
    trips["binding"]["location"].setdefault("table", "trips")
    if not masks:
        del trips["policy"]["privacy"]["masking"]
    old["exposes"] = [trips, events]
    return old


@pytest.mark.parametrize("masks", [True, False], ids=["masks", "no mask"])
@pytest.mark.parametrize("platform", ["aws", "gcp"])
def test_the_same_opentofu(
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    platform: str,
    masks: bool,
) -> None:
    for variable, value in (
        ("AWS_EC2_METADATA_DISABLED", "true"),
        ("AWS_CONFIG_FILE", "/dev/null"),
        ("AWS_SHARED_CREDENTIALS_FILE", "/dev/null"),
        ("AWS_REGION", "eu-west-1"),
    ):
        monkeypatch.setenv(variable, value)
    modules = {}
    for form, contract in _forms(_cloud(platform, masks)).items():
        folder = _in_folder(work, monkeypatch, form, contract)
        rc = main(f"generate iac contract.fluid.yaml --provider {platform} --out tofu".split())
        capsys.readouterr()
        texts = [
            _without_copies(json.loads(path.read_text(encoding="utf-8")))
            for path in sorted((folder / "tofu").rglob("*.tf.json"))
        ]
        modules[form] = (rc, _alike(json.dumps(texts, sort_keys=True)))
    assert modules["new"] == modules["old"]
    assert modules["old"][0] == 0, "nothing was compared"


def _without_copies(node: Any) -> Any:
    """``node`` without the copy of the contract beside a table, which holds no setting of an
    extension."""
    if isinstance(node, list):
        return [_without_copies(item) for item in node]
    if not isinstance(node, dict):
        return node
    return {key: _without_copies(value) for key, value in node.items() if key != "fluid_contract"}


@pytest.mark.parametrize("outputs", [None, ["trips"]], ids=["no outputs", "outputs"])
def test_what_writes_a_file_beside_a_profile_is_judged_alike(
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    outputs: Optional[List[str]],
) -> None:
    """A build that names no output is refused beside a profile, and for that: the format of the
    profile's states is none of a build's."""
    old = old_product()
    old["exposes"] = old["exposes"][:2]
    del old["exposes"][0]["policy"]
    build: Dict[str, Any] = {"id": "land", "pattern": "embedded-logic", "engine": "sql"}
    build["properties"] = {"sql": "SELECT 1 AS trip_id"}
    old["builds"] = [build if outputs is None else {**build, "outputs": outputs}]
    for form, contract in _forms(old).items():
        folder = _in_folder(work, monkeypatch, form, contract)
        rc = main("plan contract.fluid.yaml --out plan.json".split())
        said = "".join(capsys.readouterr())
        assert (rc == 0) is (outputs is not None), (form, said[-500:])
        assert ("data_profile_binding_refused" in said) is (outputs is None), form
        assert (folder / "plan.json").exists() is (outputs is not None)


def test_the_same_dbt_tests() -> None:
    from fluid_build.exporters.dbt_tests import render_dbt_tests

    old = old_product()
    old["exposes"][0]["contract"]["schema"][2]["placeholders"]["mustBe"] = 1
    old["exposes"][0]["contract"]["schema"][2]["validationRules"] = [
        {"type": "enum", "constraint": "north,south"}
    ]

    texts = [render_dbt_tests(each) for each in (old, ext.for_engines(into_08(old)))]

    assert texts[0] == texts[1] and "MARKERtbd" in str(texts[0])


# ── the contracts of the repository ───────────────────────────────────────────

HELD = {ext.PRIVACY, ext.PLACEHOLDERS, ext.PROFILES, ext.PRODUCERS}
LIBRARY = "tests/fixtures/contracts/data_profile/library_loans_077.yaml"


def test_every_contract_with_a_part_is_listed() -> None:
    found = set()
    for folder in ("examples", "tests/fixtures"):
        for path in (ROOT / folder).rglob("*.y*ml"):
            try:
                document = yaml.safe_load(path.read_text(encoding="utf-8"))
            except (UnicodeDecodeError, yaml.YAMLError):
                continue  # a template, or several documents
            if not isinstance(document, dict) or document.get("fluidVersion") != "0.7.7":
                continue
            if any(move.target[1] in HELD for move in ext.moves(document)):
                found.add(str(path.relative_to(ROOT)))
    assert found == {LIBRARY}


@pytest.mark.parametrize("name", ["library", "bikes"])
def test_validate_says_nothing_new(work: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    old = old_product()
    if name == "library":
        old = yaml.safe_load((ROOT / LIBRARY).read_text(encoding="utf-8"))
    said: Dict[str, Any] = {}
    for form, contract in _forms(old).items():
        folder = work / form / "product"
        folder.mkdir(parents=True)
        write(folder, contract)
        monkeypatch.chdir(folder)
        rc = main("validate contract.fluid.yaml --report report.json".split())
        report = json.loads((folder / "report.json").read_text(encoding="utf-8"))
        found = [each for each in report["issues"] if each["severity"] in ("error", "warning")]
        said[form] = (rc, sorted((each["severity"], each["code"]) for each in found))
    assert said["new"] == said["old"]
