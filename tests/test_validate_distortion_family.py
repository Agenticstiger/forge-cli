# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid validate`` warns once per distortion rule that names no family."""

from __future__ import annotations

import copy

import pytest

from fluid_build.cli.validate import _distortion_family_check
from fluid_build.schema_manager import ValidationResult
from tests.distortion import _gym

pytestmark = pytest.mark.unit


def _warnings(doc):
    result = ValidationResult(True, [], [])
    _distortion_family_check(result, doc)
    return [w.message if hasattr(w, "message") else str(w) for w in result.warnings]


def test_one_warning_per_rule_without_a_family():
    doc = copy.deepcopy(_gym.CONTRACT)
    found = _warnings(doc)
    # dues.amount (scale), dues.paid_on (shift), account.plan_tier (permute)
    assert len(found) == 3
    assert all("params.family" in text for text in found)


def test_a_named_family_is_not_warned_about():
    doc = copy.deepcopy(_gym.CONTRACT)
    for expose in doc["exposes"]:
        for rule in expose.get("policy", {}).get("privacy", {}).get("masking", []):
            rule["params"] = {"family": "gym_family"}
    assert _warnings(doc) == []


def test_a_string_strategy_is_not_warned_about():
    doc = copy.deepcopy(_gym.CONTRACT)
    doc["exposes"][1]["policy"]["privacy"]["masking"] = [
        {"column": "plan_tier", "strategy": "hash"}
    ]
    found = _warnings(doc)
    assert len(found) == 2 and not any("plan_tier" in text for text in found)


def _errors(doc):
    from fluid_build.cli.validate import _distortion_rule_check

    result = ValidationResult(True, [], [])
    _distortion_rule_check(result, doc)
    return [e.message if hasattr(e, "message") else str(e) for e in result.errors]


def _with_params(strategy, params):
    doc = copy.deepcopy(_gym.CONTRACT)
    dues = next(e for e in doc["exposes"] if e["exposeId"] == "dues")
    for rule in dues["policy"]["privacy"]["masking"]:
        if rule["strategy"] == strategy:
            rule["params"] = params
    return doc


def test_a_scale_band_that_narrows_the_default_is_an_error():
    found = _errors(_with_params("scale", {"minPercent": 14, "maxPercent": 15}))
    assert len(found) == 1 and "amount" in found[0] and "never narrow" in found[0]


def test_a_shift_band_that_narrows_the_default_is_an_error():
    found = _errors(_with_params("shift", {"minDays": 10, "maxDays": 11}))
    assert len(found) == 1 and "paid_on" in found[0]


def test_a_band_that_widens_the_default_is_not_an_error():
    assert _errors(_with_params("scale", {"minPercent": 10, "maxPercent": 40})) == []


def test_the_default_bands_are_not_an_error():
    assert _errors(copy.deepcopy(_gym.CONTRACT)) == []


def test_validate_exits_non_zero_for_a_narrowed_band(tmp_path, monkeypatch):
    import yaml

    from fluid_build.cli import main

    monkeypatch.chdir(tmp_path)
    doc = _with_params("scale", {"minPercent": 14, "maxPercent": 15})
    (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(doc), "utf-8")
    assert main(["validate", "contract.fluid.yaml"]) != 0


def _threat_warnings(doc):
    from fluid_build.cli.validate import _distortion_threat_check

    result = ValidationResult(True, [], [])
    _distortion_threat_check(result, doc)
    assert not result.warnings
    return [n.message if hasattr(n, "message") else str(n) for n in result.notes]


def test_one_threat_model_note_per_expose_with_a_distortion_rule():
    doc = copy.deepcopy(_gym.CONTRACT)
    found = _threat_warnings(doc)
    # dues has scale and shift rules, account has a permute rule: two exposes, two notes
    assert len(found) == 2
    assert all("casual reading" in text for text in found)
    assert any("dues" in text for text in found) and any("account" in text for text in found)


def test_the_note_does_not_say_a_band_or_a_contributor_key_strengthens_a_permute():
    found = _threat_warnings(copy.deepcopy(_gym.CONTRACT))
    for text in found:
        assert "make scale and shift stronger, and permute has neither" in text
        assert "band and a contributorKey make it stronger" not in text


def test_no_threat_model_note_without_a_distortion_rule():
    doc = copy.deepcopy(_gym.CONTRACT)
    for expose in doc["exposes"]:
        expose.get("policy", {}).get("privacy", {}).pop("masking", None)
    assert _threat_warnings(doc) == []


@pytest.mark.parametrize("policy", ["open", ["privacy"], 5, {"privacy": "none"}, {"privacy": []}])
def test_a_policy_that_is_not_a_mapping_is_not_a_traceback(policy):
    from fluid_build.cli.validate import _distortion_rule_check

    doc = copy.deepcopy(_gym.CONTRACT)
    doc["exposes"][0]["policy"] = policy
    for check in (_distortion_family_check, _distortion_rule_check):
        check(ValidationResult(True, [], []), doc)


@pytest.mark.parametrize("exposes", [5, "dues", {"exposeId": "dues"}, None])
def test_exposes_that_is_not_a_list_is_not_a_traceback(exposes):
    from fluid_build.cli.validate import _distortion_rule_check, _distortion_threat_check

    doc = copy.deepcopy(_gym.CONTRACT)
    doc["exposes"] = exposes
    for check in (_distortion_family_check, _distortion_rule_check, _distortion_threat_check):
        check(ValidationResult(True, [], []), doc)


def test_strict_validate_of_a_valid_distortion_contract_exits_zero_and_prints_the_note(
    tmp_path, monkeypatch, capsys
):
    import yaml

    from fluid_build.cli import main

    monkeypatch.chdir(tmp_path)
    doc = copy.deepcopy(_gym.CONTRACT)
    for expose in doc["exposes"]:
        for rule in expose.get("policy", {}).get("privacy", {}).get("masking", []):
            rule["params"] = {"family": "gym_family"}
    # One plain table: the gym's links and checks raise their own warnings, not this test's.
    doc["exposes"] = [e for e in doc["exposes"] if e["exposeId"] == "account"]
    doc["exposes"][0].pop("semantics")
    doc["exposes"][0]["contract"].pop("invariants")
    doc["exposes"][0]["policy"]["privacy"].pop("contributorKey", None)
    (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(doc), "utf-8")
    code = main(["validate", "contract.fluid.yaml", "--strict"])
    out = capsys.readouterr()
    assert code == 0, out.out + out.err
    assert "casual reading" in out.out + out.err


def _two_level_doc():
    doc = copy.deepcopy(_gym.CONTRACT)
    account = next(e for e in doc["exposes"] if e["exposeId"] == "account")
    for column in account["contract"]["schema"]:
        if column["name"] == "plan_tier":
            column["type"] = "enum('basic','plus')"
    return doc


def _level_notes(doc):
    from fluid_build.cli.validate import _distortion_levels_check

    result = ValidationResult(True, [], [])
    _distortion_levels_check(result, doc)
    assert not result.warnings and not result.errors
    return [n.message if hasattr(n, "message") else str(n) for n in result.notes]


def test_a_permute_on_two_levels_gets_a_note_naming_the_column_and_no_value():
    found = _level_notes(_two_level_doc())
    assert len(found) == 1
    assert "plan_tier" in found[0] and "fewer than three" in found[0]
    assert "basic" not in found[0] and "plus" not in found[0]


def test_a_permute_on_three_levels_gets_no_levels_note():
    assert _level_notes(copy.deepcopy(_gym.CONTRACT)) == []


@pytest.mark.parametrize("exposes", [5, None, "x"])
def test_levels_check_survives_malformed_exposes(exposes):
    doc = copy.deepcopy(_gym.CONTRACT)
    doc["exposes"] = exposes
    assert _level_notes(doc) == []


def test_strict_validate_does_not_fail_on_the_levels_note(tmp_path, monkeypatch, capsys):
    import yaml

    from fluid_build.cli import main

    monkeypatch.chdir(tmp_path)
    doc = _two_level_doc()
    for expose in doc["exposes"]:
        for rule in expose.get("policy", {}).get("privacy", {}).get("masking", []):
            rule["params"] = {"family": "gym_family"}
    (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(doc), "utf-8")
    main(["validate", "contract.fluid.yaml", "--strict"])
    assert "fewer than three" in capsys.readouterr().out
