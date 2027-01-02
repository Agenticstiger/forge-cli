# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Where the extensions of privacy, placeholders, data profiles and outside producers go and do
not go: what leaves the process, what every command and every entry into the library refuses,
which place a message names, and what ``fluid diff`` says."""

from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path
from typing import Any, Callable, Dict, List

import pytest
import yaml

from fluid_build import _forge_extensions as ext
from fluid_build import _written_places
from fluid_build._extension_content import (
    expose_without_extensions,
    leave_out_of_actions,
    without_extensions,
)
from fluid_build.api.catalog_publication import CatalogPublicationPayload
from fluid_build.api.changelog import ContractValidationError, compare_contracts
from fluid_build.cli import main
from fluid_build.iac.contract_record import contract_record_yaml
from tests.protected_product import (
    MARKS,
    PREVIEW,
    SECRET,
    into_08,
    marks_in,
    new_product,
    old_product,
    write,
)

pytestmark = [pytest.mark.unit, pytest.mark.own_version]

ALL = {ext.PRIVACY, ext.PLACEHOLDERS, ext.PROFILES, ext.PRODUCERS}


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "home").mkdir()
    (tmp_path / "work").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.chdir(tmp_path / "work")
    monkeypatch.delenv("FLUID_PROVIDER", raising=False)
    monkeypatch.setenv("DMM_API_KEY", "example-key-not-real")
    monkeypatch.setenv("FLUID_DISTORTION_MARKERENV", SECRET)
    return tmp_path / "work"


def written(folder: Path) -> str:
    """The text of every file below ``folder`` but the contract and its data."""
    return "".join(
        path.read_text(encoding="utf-8", errors="replace")
        for path in sorted(folder.rglob("*"))
        if path.is_file() and path.name not in ("contract.fluid.yaml", "trips.csv")
    )


# ── what leaves the process ───────────────────────────────────────────────────


def test_each_part_has_its_mark_in_the_written_contract() -> None:
    assert ext.used(new_product()) == ALL
    assert marks_in(yaml.safe_dump(new_product())) == list(MARKS)


@pytest.mark.parametrize(
    "command",
    [
        "generate standard contract.fluid.yaml --format odps --out out/p.yaml",
        "generate standard contract.fluid.yaml --format odps-bitol --out out/p.yaml",
        "generate standard contract.fluid.yaml --format odcs --out out",
        "generate standard contract.fluid.yaml --format odps-v4.1 --out out/p.json",
        "generate standard contract.fluid.yaml --format opds --out out/p.json",
        "odcs export contract.fluid.yaml --out out/p.yaml",
        "odps-bitol export contract.fluid.yaml --out out/p.yaml",
        "docs --src . --out out",
        "datamesh-manager publish contract.fluid.yaml --dry-run --with-contract",
        "viz-graph contract.fluid.yaml --out out/graph.dot",
    ],
)
def test_no_export_holds_a_setting(
    work: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any, command: str
) -> None:
    (work / "old").mkdir()
    write(work / "old", old_product())
    with monkeypatch.context() as patched:
        patched.chdir(work / "old")
        before = main(command.split())
    made = {path.name for path in (work / "old" / "out").rglob("*")}
    shutil.rmtree(work / "old")
    capsys.readouterr()
    write(work, new_product())

    assert main(command.split()) == before

    out = capsys.readouterr()
    assert marks_in(out.out + out.err + written(work)) == []
    assert {path.name for path in (work / "out").rglob("*")} == made


def _facts(product: Dict[str, Any]) -> List[Any]:
    """What a text about ``product`` says of its protection: each mask, kind and outside writer."""
    return [
        (
            each["exposeId"],
            each["kind"],
            [
                (mask["column"], mask["strategy"])
                for mask in ((each.get("policy") or {}).get("privacy") or {}).get("masking", [])
            ],
            (each.get("producer") or {}).get("kind"),
        )
        for each in product["exposes"]
    ]


def test_what_others_read_says_as_much_about_protection_as_of_0_7_7() -> None:
    read = ext.for_engines(new_product())
    wanted = _facts(old_product())

    kept, left = without_extensions(read)
    from_the_file, _left = without_extensions(new_product())
    record = yaml.safe_load(contract_record_yaml(read, sort_keys=False))
    alone = [expose_without_extensions(read, expose) for expose in read["exposes"]]
    steps = leave_out_of_actions([{"expose": each} for each in new_product()["exposes"]], read, "")

    for said in (
        kept,
        from_the_file,
        record,
        {"exposes": alone},
        {"exposes": [step["expose"] for step in steps]},
    ):
        assert _facts(said) == wanted
        assert marks_in(json.dumps(said)) == []
    for said in (kept, from_the_file, record):
        assert said["privacy"] == old_product()["privacy"]
        assert said["consumers"] == old_product()["consumers"]
    assert {name for _place, names in left for name in names.split(", ")} == ALL
    payload = repr(CatalogPublicationPayload.from_contract(read))
    assert marks_in(payload) == []


def test_a_mask_that_a_step_of_a_plan_carries_is_told_without_its_settings() -> None:
    read = ext.for_engines(new_product())
    masks = copy.deepcopy(read["exposes"][0]["policy"]["privacy"]["masking"])

    (step,) = leave_out_of_actions([{"op": "materialize", "masking": masks}], read, "It")

    assert [(m["column"], m["strategy"]) for m in step["masking"]] == [
        ("fee", "scale"),
        ("trip_id", "mask"),
        ("day", "shift"),
    ]
    assert marks_in(json.dumps(step)) == []


def test_a_text_about_a_contract_is_no_contract_to_act_on() -> None:
    """Forge refuses it: what it says of a mask lacks the settings of the mask."""
    from fluid_build._contract_loader import contract_for_engines
    from fluid_build.cli._common import CLIError

    with pytest.raises(CLIError):
        contract_for_engines(without_extensions(new_product())[0])


def test_the_plan_holds_the_contract_as_written_and_its_page_no_setting(work: Path) -> None:
    write(work, new_product())

    assert main("plan contract.fluid.yaml --out plan.json --html plan.html".split()) == 0

    plan = Path("plan.json").read_text(encoding="utf-8")
    assert json.loads(plan)["contract"] == new_product()
    assert ext.READ_MARK not in plan and SECRET not in plan
    assert marks_in(Path("plan.html").read_text(encoding="utf-8")) == []


@pytest.mark.parametrize("key", ["salt", "key", "secret", "password", "secretEnv"])
def test_a_secret_written_by_mistake_is_masked_at_the_new_place_too(key: str) -> None:
    from fluid_build.util.masked_values import mask_published, mask_stored

    old = old_product()
    params = old["exposes"][0]["policy"]["privacy"]["masking"][0]["params"]
    params[key] = SECRET

    shown = []
    for contract in (old, into_08(old)):
        assert SECRET in json.dumps(contract)
        shown.append(
            [SECRET in json.dumps(mask(contract)) for mask in (mask_published, mask_stored)]
        )
    assert shown[0] == shown[1]
    if key in ("secret", "password"):
        assert not any(shown[1])


def test_a_wrong_name_of_a_secret_is_not_repeated(work: Path, capsys: Any) -> None:
    product = new_product()
    masks = product["exposes"][0]["extensions"][ext.PRIVACY]["masking"]
    masks[0]["params"]["secretEnv"] = SECRET
    write(work, product)

    for command in ("validate", "plan", "apply --yes", "test"):
        verb, *more = command.split()
        assert main([verb, "contract.fluid.yaml", *more]) != 0
    assert SECRET not in "".join(capsys.readouterr())


# ── refused, never passed over ────────────────────────────────────────────────


def _without_entry(product: Dict[str, Any], name: str) -> None:
    product["requiredExtensions"].remove(name)


def _misspelt(product: Dict[str, Any], name: str) -> None:
    for owner in (product, *product["consumers"], *product["exposes"]):
        held = owner.get("extensions", {})
        if name in held:
            held[name[:-2]] = held.pop(name)
    product["requiredExtensions"].remove(name)


def _at_a_wrong_object(product: Dict[str, Any], name: str) -> None:
    product["builds"][0]["extensions"] = {name: {"masking": []}}


def _unknown_member(product: Dict[str, Any], name: str) -> None:
    owner = next(o for o in product["exposes"] if name in o.get("extensions", {}))
    owner["extensions"][name]["maskings"] = []


WRONG: Dict[str, Callable[[Dict[str, Any], str], None]] = {
    "no entry": _without_entry,
    "a name nearly right": _misspelt,
    "a wrong object": _at_a_wrong_object,
    "an unknown member": _unknown_member,
}
COMMANDS = [
    "validate contract.fluid.yaml",
    "plan contract.fluid.yaml --out plan.json",
    "apply contract.fluid.yaml --yes",
    "apply contract.fluid.yaml --yes --mode amend-and-build",
    "test contract.fluid.yaml",
    "bundle contract.fluid.yaml --out b.tgz --format tgz",
    "generate artifacts contract.fluid.yaml --out out",
    "generate iac contract.fluid.yaml --out out",
    "generate schedule contract.fluid.yaml --scheduler airflow --out out",
    "generate standard contract.fluid.yaml --format odcs --out out",
    "policy-check contract.fluid.yaml",
    "policy-compile contract.fluid.yaml --out out/bindings.json",
    "mask contract.fluid.yaml --in in --out masked",
    "profile contract.fluid.yaml --allow-non-dp-release --source data/trips.csv --out p.json",
    "privacy-audit contract.fluid.yaml --source data/trips.csv --synthetic data/trips.csv "
    "--without-holdout --out a.json",
    "mcp output-port serve contract.fluid.yaml --expose-id trips",
    "mcp output-port list contract.fluid.yaml",
    "verify contract.fluid.yaml",
]


@pytest.mark.parametrize("name", [ext.PRIVACY, ext.PROFILES], ids=["privacy", "profiles"])
@pytest.mark.parametrize("wrong", WRONG)
@pytest.mark.parametrize("command", COMMANDS)
def test_every_command_refuses_it(
    work: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any, command: str, wrong: str, name: str
) -> None:
    started: List[Any] = []
    if "serve" in command:
        pytest.importorskip("mcp")
        monkeypatch.setattr(
            "fluid_build.output_ports.mcp.run_stdio", lambda **kwargs: started.append(kwargs) or 0
        )
    product = new_product()
    WRONG[wrong](product, name)
    write(work, product)

    try:
        code: Any = main(command.split())
    except SystemExit as stopped:
        code = stopped.code

    said = "".join("".join(capsys.readouterr()).split())
    assert code not in (0, None), said[-600:]
    assert started == []
    assert name[:-2] in said, said[-600:]
    for made in ("plan.json", "b.tgz", "masked", "p.json"):
        assert not (work / made).exists(), made


@pytest.mark.parametrize("wrong", WRONG)
def test_a_library_refuses_it(wrong: str) -> None:
    from fluid_build.policy.schema_engine import SchemaBasedPolicyEngine

    product = new_product()
    WRONG[wrong](product, ext.PRIVACY)

    for entry in (ext.for_engines, SchemaBasedPolicyEngine):
        with pytest.raises(ext.ExtensionNotRead):
            entry(product)


@pytest.mark.parametrize("value", [None, [], "text"], ids=["null", "list", "text"])
@pytest.mark.parametrize(
    "command",
    [
        "profile contract.fluid.yaml --allow-non-dp-release --consumer city --expose-id trips "
        "--source data/trips.csv --out p.json",
        "mcp output-port serve contract.fluid.yaml --expose-id trips --consumer city",
        "validate contract.fluid.yaml",
    ],
)
def test_a_consumer_whose_extensions_are_no_object_gets_nothing(
    work: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any, command: str, value: Any
) -> None:
    started: List[Any] = []
    monkeypatch.setattr(
        "fluid_build.output_ports.mcp.run_stdio", lambda **kwargs: started.append(kwargs) or 0
    )
    product = new_product()
    product["consumers"][0]["extensions"] = value
    write(work, product)

    assert main(command.split()) != 0

    said = "".join(capsys.readouterr())
    assert started == [] and not Path("p.json").exists()
    assert "consumers" in said and "extensions" in said


def test_a_program_gets_no_answer_about_such_a_consumer() -> None:
    from fluid_build.policy import clearance

    contract = {"fluidVersion": PREVIEW, "consumers": [{"name": "a", "extensions": None}]}

    with pytest.raises(clearance.ClearanceError) as caught:
        clearance.consumer(contract, "a")
    assert caught.value.event == "consumer_declaration_invalid"


@pytest.mark.parametrize("at", ["output", "consumer"])
@pytest.mark.parametrize("command", ["validate", "plan", "serve", "profile"])
def test_one_object_with_the_wrong_name_is_enough(
    work: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any, caplog: Any, command: str, at: str
) -> None:
    """The rest of the contract has the right name, and its list too."""
    monkeypatch.setattr("fluid_build.loader._NOTED_OVERLAY_MERGE_WARNINGS", set())
    started: List[Any] = []
    monkeypatch.setattr(
        "fluid_build.output_ports.mcp.run_stdio", lambda **kwargs: started.append(kwargs) or 0
    )
    product = new_product()
    owner = product["exposes"][0] if at == "output" else product["consumers"][0]
    owner["extensions"]["forge.privacy"] = owner["extensions"].pop(ext.PRIVACY)
    argv = {
        "validate": "validate contract.fluid.yaml",
        "plan": "plan contract.fluid.yaml --out plan.json",
        "serve": "mcp output-port serve contract.fluid.yaml --expose-id trips --consumer city",
        "profile": "profile contract.fluid.yaml --allow-non-dp-release --consumer city "
        "--expose-id trips --source data/trips.csv --out p.json",
    }[command].split()
    write(work, product)

    assert main(argv) != 0
    assert started == []
    assert f"Write{ext.PRIVACY}" in "".join("".join(capsys.readouterr()).split())

    owner["extensions"]["org.example.privacy"] = owner["extensions"].pop("forge.privacy")
    write(work, product)
    main(argv)
    said = "".join(capsys.readouterr()) + caplog.text
    assert "org.example.privacy" in said, "named, as it may be somebody's own"


def _without_its_entry(product: Dict[str, Any], name: str) -> None:
    product["requiredExtensions"].remove(name)


def _holders(node: Any, name: str) -> List[Dict[str, Any]]:
    """Each ``extensions`` of a product that holds the extension ``name``."""
    below = node.values() if isinstance(node, dict) else node if isinstance(node, list) else ()
    found = [held for each in below for held in _holders(each, name)]
    held = node.get("extensions") if isinstance(node, dict) else None
    return [*found, held] if isinstance(held, dict) and name in held else found


def _under_no_object(product: Dict[str, Any], name: str) -> None:
    for held in _holders(product, name):
        del held[name]


def _under_a_near_name(product: Dict[str, Any], name: str) -> None:
    for held in _holders(product, name):
        held[f"{name}s"] = held.pop(name)


def _with_a_wrong_member(product: Dict[str, Any], name: str) -> None:
    for held in _holders(product, name):
        held[name]["nothingReadsThis"] = 1


def _with_no_object_of_extensions(product: Dict[str, Any], name: str) -> None:
    product["consumers"][0]["extensions"] = None


@pytest.mark.parametrize("name", [ext.PRIVACY, ext.PROFILES, ext.PRODUCERS, ext.PLACEHOLDERS])
@pytest.mark.parametrize(
    "edit",
    [
        _without_its_entry,
        _under_no_object,
        _under_a_near_name,
        _with_a_wrong_member,
        _with_no_object_of_extensions,
    ],
)
def test_validate_says_why_it_cannot_read_a_contract_and_no_check_repeats_it(
    work: Path, capsys: Any, edit: Any, name: str
) -> None:
    """A check that meets the same reason has nothing to add: it is an error already."""
    product = new_product()
    edit(product, name)
    write(work, product)

    assert main("validate contract.fluid.yaml --report report.json".split()) != 0

    said = "".join(capsys.readouterr()) + Path("report.json").read_text(encoding="utf-8")
    assert "could not run" not in said and "ExtensionNotRead" not in said
    assert "NOT checked" not in said and ext.READ_MARK not in said


def _written_to_the_engines() -> Dict[str, Callable[[Dict[str, Any]], Any]]:
    """Entries that take a contract, or a piece of it, that nobody has read."""
    from fluid_build.build_runners._masking import masking_rules
    from fluid_build.data_profile import is_profile
    from fluid_build.forge_datamodel.privacy_policy import read_policy
    from fluid_build.iac.masking_gate import declared_masking_columns
    from fluid_build.policy import clearance
    from fluid_build.policy.column_selection import restricted_columns
    from fluid_build.util.contract import declares_external_producer

    return {
        "masks": lambda c: masking_rules(c["exposes"][0]),
        "columns": lambda c: set(restricted_columns(c["exposes"][0])),
        "gate": lambda c: declared_masking_columns(c["exposes"][0]),
        "profile": lambda c: is_profile(c["exposes"][1]),
        "producer": lambda c: declares_external_producer(c["exposes"][2]),
        "rules": read_policy,
        "consumer": lambda c: clearance.consumer(c, "city"),
    }


@pytest.mark.parametrize("entry", _written_to_the_engines())
def test_an_engine_refuses_a_contract_that_nobody_read(entry: str) -> None:
    read = _written_to_the_engines()[entry]

    with pytest.raises(ext.ExtensionNotRead):
        read(new_product())
    assert read(ext.for_engines(new_product())) == read(old_product())


def test_an_environment_that_changes_protection_is_refused(work: Path, capsys: Any) -> None:
    product = new_product()
    change = {"exposeId": "trips", "extensions": {ext.PRIVACY: {"contributorKey": ["station"]}}}
    product["environments"] = {"prod": {"exposes": [change]}}
    write(work, product)

    for command in (
        "plan contract.fluid.yaml --env prod --out plan.json",
        "plan contract.fluid.yaml --out plan.json",
        "mcp output-port list contract.fluid.yaml --env prod",
        "profile contract.fluid.yaml --env prod --allow-non-dp-release --source data/trips.csv",
    ):
        assert main(command.split()) != 0, command
        assert ext.PRIVACY in "".join("".join(capsys.readouterr()).split()), command
    assert not Path("plan.json").exists()


def test_a_bundle_takes_no_overlay_that_changes_the_owners_rules(work: Path, capsys: Any) -> None:
    write(work, new_product())
    (work / "overlays").mkdir()
    looser = {"extensions": {ext.PRIVACY: {"privacy": {"minimumCell": 10}}}}
    (work / "overlays" / "prod.yaml").write_text(yaml.safe_dump(looser), encoding="utf-8")

    code = main("bundle contract.fluid.yaml --env prod --out b.tgz --format tgz".split())

    assert code != 0 and not Path("b.tgz").exists()
    assert "changes the contract's privacy block" in " ".join("".join(capsys.readouterr()).split())


# ── the place a message names ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    "message, said",
    [
        (
            "exposes[trips].policy.privacy.masking[0].params: x",
            f"exposes[trips].extensions.{ext.PRIVACY}.masking[0].params: x",
        ),
        (
            "exposes[trips].policy.privacy.masking[1].params: x",
            "exposes[trips].policy.privacy.masking[0].params: x",
        ),
        (
            "/exposes/0/policy/privacy/masking/2/column: x",
            f"/exposes/0/extensions/{ext.PRIVACY}/masking/1/column: x",
        ),
        ("consumers[city].audience: x", f"consumers[city].extensions.{ext.PRIVACY}.audience: x"),
        ("/consumers/0/clearance: x", f"/consumers/0/extensions/{ext.PRIVACY}/clearance: x"),
        ("/privacy/minimumCell: x", f"/extensions/{ext.PRIVACY}/privacy/minimumCell: x"),
        ("privacy.maxRho: x", f"extensions.{ext.PRIVACY}.privacy.maxRho: x"),
        (
            "exposes[trips_profile].profile.source: x",
            f"exposes[trips_profile].extensions.{ext.PROFILES}.profile.source: x",
        ),
        ("the privacy block: x", "the privacy block: x"),
    ],
)
def test_a_finding_names_the_place_of_the_file(message: str, said: str) -> None:
    read = ext.for_engines(new_product())

    assert _written_places.text(message, read) == said
    assert _written_places.text(said, read) == said or "masking[0]" in said


def test_a_wrong_mask_is_named_where_it_stands() -> None:
    from fluid_build.build_runners._masking import MaskingPolicyError, masking_rules

    product = new_product()
    product["exposes"][0]["extensions"][ext.PRIVACY]["masking"][1]["params"]["maxDays"] = 1

    with pytest.raises(MaskingPolicyError) as caught:
        masking_rules(ext.for_engines(product)["exposes"][0])

    assert str(caught.value).startswith(f"exposes[trips].extensions.{ext.PRIVACY}.masking: ")


def test_a_column_that_a_port_leaves_out_names_its_mask() -> None:
    from fluid_build.policy.column_selection import restricted_columns

    found = restricted_columns(ext.for_engines(new_product())["exposes"][0])

    assert found == {
        "fee": f"extensions.{ext.PRIVACY}.masking[0]",
        "trip_id": "policy.privacy.masking[0]",
        "day": f"extensions.{ext.PRIVACY}.masking[1]",
    }


def test_validate_names_the_list_in_which_the_mask_stands(work: Path) -> None:
    write(work, new_product())

    assert main("validate contract.fluid.yaml --report report.json".split()) == 0

    issues = json.loads(Path("report.json").read_text(encoding="utf-8"))["issues"]
    (said,) = [i["message"] for i in issues if "protects against casual reading" in i["message"]]
    assert said.startswith(f"exposes[trips].extensions.{ext.PRIVACY}.masking: scale, shift ")
    (unnamed,) = [i["message"] for i in issues if "names no params.family" in i["message"]]
    assert unnamed.startswith(f"exposes[trips].extensions.{ext.PRIVACY}.masking: day (shift) ")
    held = f"/exposes/0/extensions/{ext.PRIVACY}/masking"
    at = {issue["message"]: issue["pointer"] for issue in issues}
    assert at[said] == held
    assert at[unnamed] == f"{held}/1", "the mask that the message names by its column"


@pytest.mark.parametrize(
    "params, old",
    [({"maxDays": 1}, False), ({"maxDays": 1}, True)],
    ids=["extension", "0.7.7"],
)
def test_validate_points_to_the_mask_that_is_refused(
    work: Path, params: Dict[str, Any], old: bool
) -> None:
    product = old_product() if old else new_product()
    trips = product["exposes"][0]
    masks = (
        trips["policy"]["privacy"]["masking"]
        if old
        else trips["extensions"][ext.PRIVACY]["masking"]
    )
    number = next(i for i, mask in enumerate(masks) if mask["column"] == "day")
    masks[number]["params"].update(params)
    write(work, product)

    assert main("validate contract.fluid.yaml --report report.json".split()) != 0

    issues = json.loads(Path("report.json").read_text(encoding="utf-8"))["issues"]
    (at,) = [i["pointer"] for i in issues if "is below" in i["message"]]
    if old:
        assert at == "/exposes/0/policy/privacy/masking", "as before"
    else:
        assert at == f"/exposes/0/extensions/{ext.PRIVACY}/masking/{number}"


# ── fluid diff ────────────────────────────────────────────────────────────────


def _no_mask(product: Dict[str, Any]) -> None:
    del product["exposes"][0]["policy"]["privacy"]["masking"][0]


def _no_protection(product: Dict[str, Any]) -> None:
    del product["exposes"][0]["policy"]["privacy"]
    del product["privacy"]
    for each in product["consumers"]:
        each.pop("audience", None), each.pop("clearance", None)


def _wider(product: Dict[str, Any]) -> None:
    product["consumers"][0].update(audience="internal", clearance="restricted")
    product["privacy"]["minimumCell"] = 10


def _no_profile(product: Dict[str, Any]) -> None:
    product["exposes"][1].update(kind="file", contract={"schema": []})
    del product["exposes"][1]["profile"]


def _another_writer(product: Dict[str, Any]) -> None:
    product["exposes"][2]["producer"]["system"] = "another"


EDITS = [_no_mask, _no_protection, _wider, _no_profile, _another_writer]


def _changes(edit: Callable[[Dict[str, Any]], None], moved: bool) -> List[Any]:
    before, after = old_product(), old_product()
    edit(after)
    sides = [into_08(each) if moved else each for each in (before, after)]
    report = compare_contracts(*sides, validate=False)
    found = (*report.breaking, *report.non_breaking, *report.info)
    return sorted((change.severity, change.kind, change.path) for change in found)


@pytest.mark.parametrize("edit", EDITS, ids=lambda edit: edit.__name__[1:])
def test_a_weaker_protection_has_the_same_grade(edit: Any) -> None:
    old, new = _changes(edit, moved=False), _changes(edit, moved=True)

    left = "protecting_extension_not_required"
    assert [each[:2] for each in new if each[1] != left] == [each[:2] for each in old]
    gone = {"_no_protection", "_no_profile"}
    assert [each[2] for each in new if each[1] == left] == ["requiredExtensions"] * (
        edit.__name__ in gone
    )


def test_a_change_names_the_place_in_the_extension() -> None:
    paths = [path for _severity, _kind, path in _changes(_no_mask, moved=True)]

    assert paths == [f"exposes[0].extensions.{ext.PRIVACY}"]


def test_a_part_whose_name_left_the_required_ones_is_no_contract_to_compare() -> None:
    new = new_product()
    new["requiredExtensions"].remove(ext.PRIVACY)

    with pytest.raises(ContractValidationError) as caught:
        compare_contracts(new_product(), new)

    assert f"add {ext.PRIVACY} to requiredExtensions" in str(caught.value.errors)


@pytest.mark.parametrize("back", [False, True], ids=["to 0.8", "to 0.7.7"])
def test_a_move_between_the_versions_weakens_nothing(back: bool) -> None:
    sides = (old_product(), new_product())

    report = compare_contracts(*(sides[::-1] if back else sides), validate=False)

    assert [change.path for change in (*report.breaking, *report.non_breaking, *report.info)] == []


def test_nothing_changes_the_product_that_came_in() -> None:
    product = new_product()
    before = copy.deepcopy(product)

    without_extensions(product)
    compare_contracts(product, product, validate=False)

    assert ext.as_written(ext.for_engines(product)) == before == product
    assert product["fluidVersion"] == PREVIEW
