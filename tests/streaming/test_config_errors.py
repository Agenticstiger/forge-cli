# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A managed Flink configuration error names the key and never repeats a value."""

import copy
import json

from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from fluid_build.streaming.compiler import compile_contract, managed_config, validation_errors


def _cfg(contract):
    return managed_config(contract["builds"][0])


def _message(contract) -> str:
    (message,) = validation_errors(contract)
    return message


def test_a_missing_key_is_named(contract):
    del _cfg(contract)["deployment"]
    assert "parameters.flink.deployment: required property is missing" in _message(contract)


def test_each_missing_key_is_named_once_across_objects(contract):
    cfg = _cfg(contract)
    del cfg["deployment"]["image"]
    del cfg["deployment"]["haUri"]
    del cfg["source"]["groupId"]
    message = _message(contract)
    for key in ("deployment.image", "deployment.haUri", "source.groupId"):
        assert message.count(f"parameters.flink.{key}: required property is missing") == 1


def test_an_unknown_key_is_named_with_the_known_ones(contract):
    _cfg(contract)["deployment"]["parallellism"] = 2
    message = _message(contract)
    assert "unknown key 'parallellism'" in message
    assert "did you mean 'parallelism'?" in message
    assert "known: " in message


def test_an_enum_lists_what_it_allows_and_not_what_was_given(contract):
    _cfg(contract)["source"]["startupMode"] = "latest-SECRETVALUE"
    message = _message(contract)
    assert "earliest-offset" in message and "group-offsets" in message
    assert "SECRETVALUE" not in message


def test_a_pattern_failure_does_not_echo_the_value(contract):
    _cfg(contract)["deployment"]["image"] = "registry.example/app:tag-SECRETVALUE"
    message = _message(contract)
    assert "parameters.flink.deployment.image: does not match" in message
    assert "SECRETVALUE" not in message


def test_a_hostile_key_name_is_cut_and_escaped(contract):
    _cfg(contract)["deployment"]["x" * 300 + "\n\x1b[31mred"] = 1
    message = _message(contract)
    assert "\n" not in message and "\x1b" not in message
    assert "x" * 100 not in message


def test_at_most_five_lines_then_a_count(contract):
    cfg = _cfg(contract)
    for name in "abcdefgh":
        cfg["deployment"][f"extra_{name}"] = 1
    message = _message(contract)
    assert message.count("unknown key") == 5
    assert "more" in message


@settings(max_examples=60, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(st.text(min_size=8, max_size=40, alphabet=st.characters(blacklist_categories=("Cs",))))
@example(value="(value n")  # words of forge's own "(value not shown)"
def test_no_random_value_in_any_leaf_reaches_the_message(contract, value):
    marker = "Z!" + value.replace("'", "") + "!Z"
    for leaf in (
        ("source", "startupMode"),
        ("source", "bootstrapServers"),
        ("deployment", "image"),
        ("deployment", "parallelism"),
        ("deployment", "state"),
    ):
        # What forge writes for this leaf without the drawn text. A drawn value can be words
        # of that message, and is a leak only where the message would not hold it anyway.
        control = copy.deepcopy(contract)
        _cfg(control)[leaf[0]][leaf[1]] = "Z!control!Z"
        try:
            compile_contract(control)
            forges_own = ""
        except ValueError as exc:
            forges_own = str(exc)
        broken = copy.deepcopy(contract)
        _cfg(broken)[leaf[0]][leaf[1]] = marker
        try:
            compile_contract(broken)
        except ValueError as exc:
            assert marker not in str(exc)
            assert value not in str(exc) or value in forges_own


def test_validate_json_carries_the_same_text(contract, tmp_path, capsys):
    import yaml

    from fluid_build.cli.__main__ import main

    del _cfg(contract)["deployment"]["image"]
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract))
    rc = main(["validate", str(path), "--format", "json"])
    out = capsys.readouterr().out
    assert rc != 0
    assert "parameters.flink.deployment.image: required property is missing" in json.dumps(
        json.loads(out[out.index("{") :])
    )
