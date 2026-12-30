# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The Open Data Product Specification 4.3 **development draft**, not released.

It is written only when asked for by name. The example of the specification repository
(``tests/fixtures/odps_interop``) says what the document states, where each value comes from
and what is left out; the export does the same.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import re
import shutil
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pytest
import yaml

from fluid_build.cli import main
from fluid_build.forge.core import odps_contract
from fluid_build.forge.core.standards_versions import StandardsVersions
from fluid_build.providers.base import ProviderError
from fluid_build.providers.opds.draft import DraftOptions
from fluid_build.providers.opds.opds import OdpsProvider
from fluid_build.providers.opds.versions import (
    DEFAULT_VERSION,
    NEWEST_VERSION,
    OpdsVersionError,
    normalize_version,
    version_of,
)
from fluid_build.util.contract import expose_contract_id

pytestmark = pytest.mark.unit

INTEROP = Path(__file__).resolve().parents[1] / "fixtures" / "odps_interop"
BASE = "https://example.org/contracts/"
ARCHIVE_URL = "https://example.org/builds/bike-trips.tgz"


def _fluid() -> Dict[str, Any]:
    return yaml.safe_load((INTEROP / "bike-trips.fluid.yaml").read_text(encoding="utf-8"))


def _expected(name: str) -> Dict[str, Any]:
    return yaml.safe_load((INTEROP / name).read_text(encoding="utf-8"))


def _options(**changes: Any) -> DraftOptions:
    values: Dict[str, Any] = {
        "contract_url": BASE + "bike-trips.fluid.yaml",
        "odcs_urls": {"trips": BASE + "trips.odcs.yaml"},
        "build": INTEROP / "bike-trips.tgz",
        "build_url": ARCHIVE_URL,
        "visibility": "organisation",
        "status": "draft",
        "product_type": "derived data",
        "language": "en",
    }
    values.update(changes)
    return DraftOptions(**values)


def _render(contract: Dict[str, Any], options: DraftOptions) -> Dict[str, Any]:
    provider = OdpsProvider(version="4.3-draft", odcs_version="3.1.0", draft=options)
    return provider.render(copy.deepcopy(contract))


def _output_of(document: Dict[str, Any], contract: Dict[str, Any], access: str) -> str:
    """The ``exposeId`` a data access profile leads to, found the way a reader finds it."""
    ref = document["product"]["dataAccess"][access]["contract"]["$ref"]
    profile = document["product"]["contract"][ref.rpartition("/")[2]]
    assert profile["scope"] == "data"
    found = [
        expose["exposeId"]
        for expose in contract["exposes"]
        if (expose["contract"].get("id") or f"{contract['id']}.{expose['exposeId']}")
        == profile["id"]
    ]
    assert len(found) == 1
    return found[0]


# ── asked for by name only ────────────────────────────────────────────────


@pytest.mark.parametrize("spelling", ["4.3", "v4.3", "4.3.0", "4.3-Draft", "4.3draft", "draft"])
def test_no_other_spelling_selects_the_draft(spelling: str) -> None:
    with pytest.raises(OpdsVersionError, match="4.3-draft"):
        normalize_version(spelling)


def test_the_draft_is_neither_the_default_nor_the_newest() -> None:
    assert normalize_version("4.3-draft") == "4.3-draft"
    assert normalize_version(None) == DEFAULT_VERSION == "4.1"
    assert NEWEST_VERSION == "4.2"


def test_an_artifact_run_that_names_no_version_writes_no_draft(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("ODPS_VERSION", "OPDS_VERSION"):
        monkeypatch.delenv(name, raising=False)
    assert StandardsVersions().lf_version() == "4.2"
    assert StandardsVersions(odps_lf="4.3-draft").lf_version() == "4.3-draft"


def test_a_document_that_declares_4_3_is_checked_against_the_draft() -> None:
    assert version_of({"version": "4.3"}) == "4.3-draft"


# ── the example of the specification repository ──────────────────────────


def test_the_document_states_what_the_agreed_example_states() -> None:
    rendered = _render(_fluid(), _options())
    assert rendered["validation"] == {"valid": True, "errors": []}
    document = copy.deepcopy(rendered["artifacts"])
    assert document == _expected("bike-trips.odps.yaml")


def test_each_value_is_marked_as_the_agreed_example_marks_it() -> None:
    values = _render(_fluid(), _options())["values"]
    expected = _expected("bike-trips.origin.yaml")["bike-trips.odps.yaml"]["values"]
    mine = {(v["at"], v["mark"], v.get("from")) for v in values}
    assert mine == {(v["at"], v["mark"], v.get("from")) for v in expected}
    assert {v["mark"] for v in values} <= {"declared", "inferred", "supplied"}


def test_the_same_parts_are_left_out_as_in_the_agreed_example() -> None:
    left_out = [e["from"] for e in _render(_fluid(), _options())["left_out"]]
    origin = _expected("bike-trips.origin.yaml")["bike-trips.odps.yaml"]["leftOut"]
    patterns = [e["from"] for e in origin]

    def covers(pattern: str, path: str) -> bool:
        parts, steps = pattern.split("/"), path.split("/")
        return len(steps) >= len(parts) and all(
            p in ("*", s) for p, s in zip(parts, steps, strict=False)
        )

    assert [p for p in patterns if not any(covers(p, path) for path in left_out)] == []
    assert [path for path in left_out if not any(covers(p, path) for p in patterns)] == []


def test_each_access_profile_leads_to_its_output() -> None:
    contract = _fluid()
    document = _render(contract, _options())["artifacts"]
    assert _output_of(document, contract, "default") == "trips"
    assert _output_of(document, contract, "station_use") == "station_use"


def test_the_checksum_is_of_the_bytes_of_the_file() -> None:
    document = _render(_fluid(), _options())["artifacts"]
    profile = document["product"]["contract"]["default"]
    digest = hashlib.sha256((INTEROP / "bike-trips.tgz").read_bytes()).hexdigest()
    assert (profile["hashType"], profile["checksum"]) == ("SHA-256", digest)


# ── nothing is made up ────────────────────────────────────────────────────


def test_without_addresses_no_address_is_written() -> None:
    contract = _fluid()
    options = DraftOptions()
    rendered = _render(contract, options)
    assert rendered["validation"]["valid"], rendered["validation"]
    profiles = rendered["artifacts"]["product"]["contract"]
    assert not {"url", "buildURL", "checksum"} & {key for p in profiles.values() for key in p}
    assert [p["type"] for p in profiles.values()] == ["FLUID", "FLUID", "FLUID"]
    assert "/" in {e["from"] for e in rendered["left_out"]}


def test_what_the_specification_requires_and_the_contract_does_not_say_is_marked() -> None:
    rendered = _render(_fluid(), DraftOptions())
    marks = {v["at"]: v["mark"] for v in rendered["values"]}
    for key in ("visibility", "status", "type"):
        assert marks[f"/product/details/en/{key}"] == "default"
    details = rendered["artifacts"]["product"]["details"]["en"]
    assert not {"created", "updated", "productVersion", "categories"} & set(details)


def test_an_output_without_an_odcs_address_points_to_the_fluid_contract() -> None:
    contract = _fluid()
    options = DraftOptions(contract_url=BASE + "bike-trips.fluid.yaml")
    profiles = _render(contract, options)["artifacts"]["product"]["contract"]
    outputs = [p for p in profiles.values() if p["scope"] == "data"]
    assert [p["id"] for p in outputs] == [
        expose_contract_id(contract, expose) for expose in contract["exposes"]
    ]
    for profile in outputs:
        assert profile["type"] == "FLUID"
        assert profile["version"] == contract["fluidVersion"]
        assert profile["url"] == BASE + "bike-trips.fluid.yaml"


def test_a_bucket_is_no_address_and_a_base_url_is() -> None:
    contract = _fluid()
    contract["exposes"][0]["binding"] = {
        "platform": "aws",
        "format": "parquet",
        "location": {"bucket": "bikes", "path": "trips/"},
    }
    contract["exposes"][1]["binding"] = {
        "platform": "rest",
        "format": "http_api",
        "location": {"baseUrl": "https://api.example.org/station-use"},
    }
    access = _render(contract, _options())["artifacts"]["product"]["dataAccess"]
    assert "accessURL" not in access["default"]
    assert access["station_use"]["accessURL"] == "https://api.example.org/station-use"


def test_an_output_named_default_keeps_the_product_profile_apart() -> None:
    contract = _fluid()
    contract["exposes"][0]["exposeId"] = "default"
    contract["builds"][0]["outputs"] = ["default"]
    document = _render(contract, _options(odcs_urls={}))["artifacts"]
    profiles = document["product"]["contract"]
    assert profiles["default"]["scope"] == "product"
    assert _output_of(document, contract, "default") == "default"


def test_two_outputs_with_one_contract_id_are_refused() -> None:
    contract = _fluid()
    contract["exposes"][1]["contract"]["id"] = "mobility.bike_trips.trips"
    with pytest.raises(ProviderError, match="same contract id"):
        _render(contract, _options())


@pytest.mark.parametrize(
    "changes",
    [
        {"contract_url": "https://user:hunter2@example.org/c.yaml"},  # pragma: allowlist secret
        {"contract_url": "c.yaml"},
        {"contract_url": "file:///etc/passwd"},
        {"build_url": "https://example.org/a.tgz?token=abc123"},
        {"build_url": None},
        {"build": INTEROP / "bike-trips.fluid.yaml"},
        {"build": INTEROP / "missing.tgz"},
        {"odcs_urls": {"rides": BASE + "rides.odcs.yaml"}},
    ],
)
def test_an_option_that_cannot_be_written_as_given_is_refused(changes: Dict[str, Any]) -> None:
    with pytest.raises(ProviderError) as refused:
        _render(_fluid(), _options(**changes))
    assert "hunter2" not in str(refused.value)


# ── the command ───────────────────────────────────────────────────────────


def _cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    monkeypatch.chdir(tmp_path)
    for name in ("bike-trips.fluid.yaml", "bike-trips.tgz"):
        if not (tmp_path / name).exists():
            shutil.copy(INTEROP / name, tmp_path / name)
    return main(list(argv))


def _export(spec: str, *more: str) -> List[str]:
    return ["odps", "export", "bike-trips.fluid.yaml", "--spec", spec, *more]


_DRAFT_FLAGS = (
    "--contract-url",
    BASE + "bike-trips.fluid.yaml",
    "--odcs-url",
    f"trips={BASE}trips.odcs.yaml",
    "--odcs-version",
    "3.1.0",
    "--build",
    "bike-trips.tgz",
    "--build-url",
    ARCHIVE_URL,
    "--visibility",
    "organisation",
    "--product-status",
    "draft",
    "--product-type",
    "derived data",
    "--out",
    "product.json",
)


def test_the_command_writes_the_document_and_its_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = _export("odps-4.3-draft", *_DRAFT_FLAGS, "--report", "origin.yaml")
    assert _cli(tmp_path, monkeypatch, *argv) == 0
    captured = capsys.readouterr()
    assert "not released" in " ".join(captured.out.split())
    assert "/exposes/0/qos/freshnessSLO" in captured.err
    document = json.loads((tmp_path / "product.json").read_text(encoding="utf-8"))
    assert document["version"] == "4.3"
    report = yaml.safe_load((tmp_path / "origin.yaml").read_text(encoding="utf-8"))
    assert report["document"] == "product.json"
    assert report["values"] and report["leftOut"]


@pytest.mark.parametrize("spec", ["odps-4.1", "bitol-1.0.0"])
def test_a_flag_of_the_draft_is_refused_for_another_spec(
    spec: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    argv = _export(spec, "--contract-url", BASE + "c.yaml", "--out", "x.json")
    assert _cli(tmp_path, monkeypatch, *argv) == 2
    assert "--contract-url" in capsys.readouterr().err
    assert not (tmp_path / "x.json").exists()


# ── fluid plan --odps ─────────────────────────────────────────────────────


def _document(tmp_path: Path) -> Path:
    path = tmp_path / "product.json"
    path.write_text(json.dumps(_render(_fluid(), _options())["artifacts"]), encoding="utf-8")
    return path


def test_the_pinned_archive_is_accepted() -> None:
    document = _render(_fluid(), _options())["artifacts"]
    digest = odps_contract.verify_archive(document, INTEROP / "bike-trips.tgz")
    assert digest == document["product"]["contract"]["default"]["checksum"]


def test_an_uppercase_checksum_is_the_same_checksum() -> None:
    document = _render(_fluid(), _options())["artifacts"]
    profile = document["product"]["contract"]["default"]
    profile["checksum"] = profile["checksum"].upper()
    odps_contract.verify_archive(document, INTEROP / "bike-trips.tgz")


@pytest.mark.parametrize(
    ("change", "event"),
    [
        ({"checksum": "0" * 64}, "odps_contract_checksum_mismatch"),
        ({"checksum": "0" * 63}, "odps_contract_profile_invalid"),
        ({"hashType": "MD5"}, "odps_contract_profile_invalid"),
        ({"type": "ODCS"}, "odps_contract_profile_invalid"),
    ],
)
def test_a_profile_that_does_not_pin_the_archive_is_refused(
    change: Dict[str, str], event: str
) -> None:
    document = _render(_fluid(), _options())["artifacts"]
    document["product"]["contract"]["default"].update(change)
    with pytest.raises(odps_contract.OdpsContractError) as refused:
        odps_contract.verify_archive(document, INTEROP / "bike-trips.tgz")
    assert refused.value.event == event


def test_plan_stops_on_an_archive_the_document_does_not_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    changed = tmp_path / "bike-trips.tgz"
    changed.write_bytes((INTEROP / "bike-trips.tgz").read_bytes() + b"\0")
    _document(tmp_path)
    caplog.set_level(logging.ERROR)
    argv = ["plan", "bike-trips.tgz", "--odps", "product.json", "--out", "plan.json"]
    assert _cli(tmp_path, monkeypatch, *argv) == 1
    assert not (tmp_path / "plan.json").exists()


def test_plan_takes_the_archive_the_document_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _document(tmp_path)
    argv = ["plan", "bike-trips.tgz", "--odps", "product.json", "--out", "plan.json"]
    assert _cli(tmp_path, monkeypatch, *argv) == 0
    assert (tmp_path / "plan.json").exists()


def test_plan_with_a_contract_file_and_odps_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _document(tmp_path)
    argv = ["plan", "bike-trips.fluid.yaml", "--odps", "product.json", "--out", "plan.json"]
    assert _cli(tmp_path, monkeypatch, *argv) == 1
    assert not (tmp_path / "plan.json").exists()


# ── what is dropped is listed ─────────────────────────────────────────────

_SECRET_TEXT = "Connect with password=hunter2supersecret"  # pragma: allowlist secret


@pytest.mark.parametrize("field", ["description", "tags"])
def test_a_value_that_can_hold_a_secret_is_listed_as_left_out(field: str) -> None:
    contract = _fluid()
    contract[field] = _SECRET_TEXT if field == "description" else [_SECRET_TEXT]
    rendered = _render(contract, _options())
    assert "hunter2supersecret" not in json.dumps(rendered)
    assert f"/{field}" in {e["from"] for e in rendered["left_out"]}
    assert f"/{field}" not in {v.get("from") for v in rendered["values"]}


@pytest.mark.parametrize(
    "binding",
    [
        None,
        {"platform": "other", "format": "other", "location": {"database": "mobility"}},
    ],
)
def test_an_output_without_a_data_access_profile_is_listed(binding: Any) -> None:
    contract = _fluid()
    if binding is None:
        del contract["exposes"][1]["binding"]
    else:
        contract["exposes"][1]["binding"] = binding
    rendered = _render(contract, _options())
    assert list(rendered["artifacts"]["product"]["dataAccess"]) == ["default"]
    assert "/exposes/1" in {e["from"] for e in rendered["left_out"]}


def test_a_contract_id_the_document_would_cut_is_not_written() -> None:
    contract = _fluid()
    contract["exposes"][0].setdefault("contract", {})["id"] = "https://example.org/c?v=1"
    contract["exposes"][1]["contract"]["id"] = "https://example.org/c?v=2"
    rendered = _render(contract, _options(odcs_urls={}))
    profiles = rendered["artifacts"]["product"]["contract"]
    assert list(profiles) == ["default"]
    assert {"/exposes/0", "/exposes/1"} <= {e["from"] for e in rendered["left_out"]}


def test_a_key_that_can_hold_a_secret_is_not_quoted_in_the_report() -> None:
    contract = _fluid()
    contract["postgres://bob:Sup3rPassw0rd@db.internal/x"] = 1  # pragma: allowlist secret
    contract["password=hunter2hunter2"] = 2  # pragma: allowlist secret
    rendered = _render(contract, _options())
    text = json.dumps(rendered)
    assert "Sup3rPassw0rd" not in text
    assert "hunter2hunter2" not in text


@pytest.mark.parametrize("held", [{"a": 1}, [2024], 2024, True])
def test_a_date_that_is_no_date_is_not_written(held: Any) -> None:
    contract = _fluid()
    contract["metadata"]["updated_at"] = held
    rendered = _render(contract, _options())
    assert "updated" not in rendered["artifacts"]["product"]["details"]["en"]
    assert "/metadata/updated_at" in {e["from"] for e in rendered["left_out"]}


# ── no input is overwritten, no check is skipped ──────────────────────────


@pytest.mark.parametrize(
    "outputs",
    [
        ("--out", "bike-trips.tgz"),
        ("--out", "bike-trips.fluid.yaml"),
        ("--out", "a.json", "--report", "bike-trips.fluid.yaml"),
        ("--out", "a.json", "--report", "a.json"),
        ("--out", "a.json", "--report", "."),
    ],
)
def test_the_command_writes_over_no_input(
    outputs: tuple, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    flags = _DRAFT_FLAGS[: _DRAFT_FLAGS.index("--out")]
    argv = _export("odps-4.3-draft", *flags, *outputs)
    assert _cli(tmp_path, monkeypatch, *argv) == 2
    for name in ("bike-trips.fluid.yaml", "bike-trips.tgz"):
        assert (tmp_path / name).read_bytes() == (INTEROP / name).read_bytes()
    assert not (tmp_path / "a.json").exists()


def test_an_empty_odps_path_does_not_skip_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    argv = ["plan", "bike-trips.tgz", "--odps", "", "--out", "plan.json"]
    assert _cli(tmp_path, monkeypatch, *argv) != 0
    assert not (tmp_path / "plan.json").exists()


@pytest.mark.parametrize("name", ["default", "trips"])
def test_a_profile_named_without_a_document_is_refused(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    argv = ["plan", "bike-trips.tgz", "--odps-contract", name, "--out", "plan.json"]
    assert _cli(tmp_path, monkeypatch, *argv) == 1
    seen = capsys.readouterr()
    assert "plan_odps_contract_needs_odps" in seen.out + seen.err
    assert not (tmp_path / "plan.json").exists()


@pytest.mark.parametrize("value", ["", "  "])
@pytest.mark.parametrize("flag", ["--build", "--build-url", "--contract-url", "--report"])
def test_an_empty_value_of_a_flag_is_refused(
    flag: str,
    value: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    flags = list(_DRAFT_FLAGS)
    if flag in flags:
        flags[flags.index(flag) + 1] = value
    else:
        flags += [flag, value]
    assert _cli(tmp_path, monkeypatch, *_export("odps-4.3-draft", *flags)) == 2
    seen = capsys.readouterr()
    assert f"{flag} is empty" in seen.out + seen.err
    assert not (tmp_path / "product.json").exists()


# ── what nobody states is marked as a default ─────────────────────────────


def _example() -> Dict[str, Any]:
    return yaml.safe_load((INTEROP / "bike-trips.fluid.yaml").read_text(encoding="utf-8"))


def _rendered(contract: Dict[str, Any], **options: Any) -> Dict[str, Any]:
    provider = OdpsProvider(version="4.3-draft", draft=DraftOptions(**options))
    return provider.render(contract)


def _marks(rendered: Dict[str, Any]) -> Dict[str, Tuple[str, Any]]:
    return {
        entry["at"].rsplit("/", 1)[-1]: (entry["mark"], entry.get("from"))
        for entry in rendered["values"]
        if entry["at"].startswith("/product/details/")
    }


def test_a_required_value_nobody_states_is_marked_default_and_named() -> None:
    contract = _example()
    contract.pop("lifecycle", None)
    for key in ("status", "visibility"):
        contract["metadata"].pop(key, None)
    rendered = _rendered(contract)
    marks = _marks(rendered)
    for key in ("visibility", "status", "type"):
        assert marks[key] == ("default", None)
    assert {entry["field"]: entry["value"] for entry in rendered["defaulted"]} == {
        "visibility": "private",
        "status": "draft",
        "type": "dataset",
        "language": "en",
    }


def test_the_lifecycle_state_gives_the_status_and_the_flag_wins() -> None:
    contract = _example()
    contract["lifecycle"] = {"state": "retired"}
    read = _rendered(contract)
    assert _marks(read)["status"] == ("inferred", "/lifecycle/state")
    assert "/lifecycle/state" not in {entry["from"] for entry in read["left_out"]}

    given = _rendered(contract, status="announcement")
    (details,) = given["artifacts"]["product"]["details"].values()
    assert details["status"] == "announcement"
    assert _marks(given)["status"] == ("supplied", None)
    assert "/lifecycle/state" in {entry["from"] for entry in given["left_out"]}


@pytest.mark.parametrize(
    ("fmt", "mark"),
    [("delta_table", "inferred"), ("postgres_table", "declared"), ("http_api", "declared")],
)
def test_a_port_type_is_declared_only_when_the_format_says_it(fmt: str, mark: str) -> None:
    contract = _example()
    contract["exposes"] = contract["exposes"][:1]
    contract["exposes"][0]["binding"] = {"platform": "other", "format": fmt, "location": {}}
    (found,) = [
        entry["mark"]
        for entry in _rendered(contract)["values"]
        if entry["at"].endswith("/outputPortType")
    ]
    assert found == mark


# ── no part is lost without a word ────────────────────────────────────────

EVERY_PART = INTEROP.parent / "odps_draft" / "every-part.fluid.json"


def _every_part() -> Dict[str, Any]:
    return json.loads(EVERY_PART.read_text(encoding="utf-8"))


def _leaves(node: Any, at: str = "") -> Iterator[str]:
    if isinstance(node, dict) and node:
        for key, value in node.items():
            yield from _leaves(value, f"{at}/{str(key).replace('~', '~0').replace('/', '~1')}")
    elif isinstance(node, list) and node:
        for index, value in enumerate(node):
            yield from _leaves(value, f"{at}/{index}")
    else:
        yield at


@pytest.mark.parametrize("contract", [_every_part(), _fluid()], ids=["every-part", "bike-trips"])
def test_every_part_of_a_contract_is_written_or_listed(contract: Dict[str, Any]) -> None:
    rendered = _rendered(copy.deepcopy(contract), contract_url=BASE + "c.yaml")
    places = {entry.get("from") for entry in rendered["values"]}
    places |= {entry["from"] for entry in rendered["left_out"]}
    places -= {None, "", "/"}
    lost = [
        at
        for at in _leaves(contract)
        # The id of an output names its profiles.
        if not at.endswith("/exposeId")
        and not any(at == place or at.startswith(f"{place}/") for place in places)
    ]
    assert lost == []


def test_a_part_of_a_written_rule_or_location_is_listed() -> None:
    left_out = {entry["from"] for entry in _rendered(_every_part())["left_out"]}
    rule = "/exposes/0/contract/dq/rules/0"
    assert {f"{rule}/tags", f"{rule}/labels", f"{rule}/id", f"{rule}/severity"} <= left_out
    assert rule not in left_out
    assert {
        "/exposes/0/binding/location/path",
        "/exposes/0/binding/location/region",
        "/exposes/0/contract/dq/monitoring",
        "/exposes/0/qos/labels",
        "/metadata/tags",
    } <= left_out


def test_the_reason_for_createdat_does_not_deny_the_field() -> None:
    reasons = {e["from"]: e["why"] for e in _rendered(_every_part())["left_out"]}
    assert reasons["/metadata/createdAt"] == "FLUID does not say what was created."


def test_an_owner_with_a_legal_name_is_named_part_by_part() -> None:
    contract = _every_part()
    contract["metadata"]["owner"] = {"organization": "Example AG", "team": "trips"}
    rendered = _rendered(contract)
    sources = {e.get("from") for e in rendered["values"] if "/dataHolder/" in e["at"]}
    assert sources == {"/metadata/owner/organization"}
    assert "/metadata/owner/team" in {e["from"] for e in rendered["left_out"]}


def test_a_compression_is_named_where_the_contract_holds_it() -> None:
    rendered = _rendered(_every_part())
    (found,) = [e["from"] for e in rendered["values"] if e["at"].endswith("/compression")]
    assert found == "/exposes/0/binding/properties/compression"
    assert not [e for e in rendered["left_out"] if e["from"] == "/exposes/0/binding/properties"]


# ── the language and the ODCS version ─────────────────────────────────────


def _marked(rendered: Dict[str, Any], at: str) -> str:
    (mark,) = [e["mark"] for e in rendered["values"] if e["at"] == at]
    return mark


def test_a_language_nobody_states_is_marked_default_and_named() -> None:
    rendered = _rendered(_every_part())
    assert _marked(rendered, "/product/details/en") == "default"
    assert "language" in {entry["field"] for entry in rendered["defaulted"]}


def test_the_language_given_is_the_language_of_names_and_descriptions() -> None:
    contract = _every_part()
    contract["exposes"][0]["description"] = "Alle Fahrten"
    rendered = _rendered(contract, language="de")
    product = rendered["artifacts"]["product"]
    assert rendered["validation"]["valid"], rendered["validation"]
    assert list(product["details"]) == ["de"]
    access = product["dataAccess"]["default"]
    assert list(access["name"]) == list(access["description"]) == ["de"]
    assert "language" not in {entry["field"] for entry in rendered["defaulted"]}
    assert _marked(rendered, "/product/details/de") == "supplied"


@pytest.mark.parametrize("language", ["", "deu", "DE", "d1", "de\n"])
def test_a_language_that_is_not_two_small_letters_is_refused(language: str) -> None:
    with pytest.raises(ProviderError, match="--language"):
        _rendered(_every_part(), language=language)


@pytest.mark.parametrize(("given", "mark"), [(None, "default"), ("3.2.0", "supplied")])
def test_the_version_of_an_odcs_profile_says_who_states_it(given: Optional[str], mark: str) -> None:
    options = DraftOptions(odcs_urls={"api": BASE + "api.odcs.yaml"})
    provider = OdpsProvider(version="4.3-draft", odcs_version=given, draft=options)
    rendered = provider.render(_every_part())
    assert _marked(rendered, "/product/contract/api/version") == mark
    assert _marked(rendered, "/product/contract/lake/version") == "declared"
    named = [e for e in rendered["defaulted"] if "ODCS" in e["field"]]
    assert bool(named) is (given is None)


def test_the_command_takes_a_language(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = _export("odps-4.3-draft", "--language", "de", "--out", "product.json")
    assert _cli(tmp_path, monkeypatch, *argv) == 0
    document = json.loads((tmp_path / "product.json").read_text(encoding="utf-8"))
    assert list(document["product"]["details"]) == ["de"]


@pytest.mark.parametrize(
    ("owner", "why"),
    [
        ({"team": "t", "email": "t@example.org"}, "legal name of an organization"),
        ({"organization": "Example AG", "email": "no address"}, "not an email address"),
    ],
)
def test_the_reason_for_an_email_that_is_not_written(owner: Dict[str, str], why: str) -> None:
    contract = _every_part()
    contract["metadata"]["owner"] = owner
    reasons = {e["from"]: e["why"] for e in _rendered(contract)["left_out"]}
    assert why in reasons["/metadata/owner/email"]


#: Parts of a document that say what kind of thing it is, or that the export words itself.
_OF_THE_EXPORT = re.compile(
    r"/(schema|version)"
    r"|/product/contract/[^/]+/(scope|type|hashType)"
    r"|/product/dataAccess/[^/]+/contract/\$ref"
    r"|/product/(SLA|dataQuality)/declarative/[^/]+/description/en"
    r"|/product/(SLA|dataQuality)/declarative/[^/]+/dimensions/\d+/(dimension|unit|description)"
)


@pytest.mark.parametrize("language", [None, "de"])
def test_every_value_of_the_contract_or_a_flag_is_marked(language: Optional[str]) -> None:
    rendered = _render(_fluid(), _options(language=language))
    # The mark of the language is of the key alone, not of what stands under it.
    marked = [
        entry["at"]
        for entry in rendered["values"]
        if not re.fullmatch(r"/product/details/[a-z]{2}", entry["at"])
    ]
    unmarked = [
        at
        for at in _leaves(rendered["artifacts"])
        if not _OF_THE_EXPORT.fullmatch(at)
        and not any(at == place or at.startswith(f"{place}/") for place in marked)
    ]
    assert unmarked == []


def test_each_default_is_named_on_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = _export("odps-4.3-draft", "--odcs-url", "trips=" + BASE + "t.yaml", "--out", "p.json")
    assert _cli(tmp_path, monkeypatch, *argv) == 0
    said = " ".join(capsys.readouterr().err.split())
    for default in (
        "visibility: private",
        "language: en",
        "version of the ODCS profiles: 3.1.0",
    ):
        assert default in said


@pytest.mark.parametrize("name", ["a@b", "orders/daily", "a[bold]b"])
def test_the_report_points_at_a_name_as_the_document_holds_it(name: str) -> None:
    contract = _every_part()
    contract["exposes"][1]["exposeId"] = name
    contract["metadata"]["$note"] = "kept"
    rendered = _rendered(contract)
    plain = name.replace("/", "~1")
    assert _marked(rendered, f"/product/contract/{plain}/id") == "declared"
    listed = {entry["from"]: entry["why"] for entry in rendered["left_out"]}
    assert "/metadata/$note" in listed
    assert not [why for why in listed.values() if "credential" in why]
    reference = rendered["artifacts"]["product"]["dataAccess"]
    assert all("$ref" in item["contract"] for item in reference.values())
