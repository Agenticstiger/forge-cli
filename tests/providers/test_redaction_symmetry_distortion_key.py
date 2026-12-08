# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The distortion key is masked by every redaction layer, in every way it is written.

The secret a keyed distortion draws its parameters from is held under ``distortion_key`` or
``distortionKey``. The global redactor and the Snowflake logger mask it; the local, GCP and AWS
provider loggers must too, so a log record from any of them cannot carry it. The value is built
at run time so no source line holds a literal a scanner takes for a secret.
"""

from __future__ import annotations

import json
from typing import Callable, Dict

import pytest

from fluid_build.observability.secret_redactor import redact_secret_text
from fluid_build.providers.aws.util import logging as aws_logging
from fluid_build.providers.gcp.util import logging as gcp_logging
from fluid_build.providers.local.util import logging as local_logging
from fluid_build.providers.snowflake.util import logging as snowflake_logging

pytestmark = pytest.mark.unit

VALUE = "dk" + "-Q7f3" * 4

STRING_LAYERS: Dict[str, Callable[[str], str]] = {
    "global": redact_secret_text,
    "snowflake": snowflake_logging.redact_string,
    "local": local_logging.redact_string,
    "gcp": gcp_logging.redact_string,
    "aws": aws_logging.redact_string,
}

SHAPES = {
    "assignment": "distortion_key=" + VALUE,
    "assignment with a hyphen": "distortion-key=" + VALUE,
    "assignment, camel case": "distortionKey=" + VALUE,
    "assignment in a sentence": "run failed with distortion_key=" + VALUE + " set, retrying",
    "upper case": "DISTORTION_KEY=" + VALUE,
    "json": '{"distortionKey": "' + VALUE + '"}',
    "json, snake case": '{"distortion_key": "' + VALUE + '"}',
    "json with spaces in the value": '{"distortionKey": "' + VALUE + " tail" + '"}',
    "yaml": "distortion_key: " + VALUE,
    "yaml, camel case": "distortionKey: " + VALUE,
    "yaml, in a block": "params:\n  distortionKey: " + VALUE + "\n  family: money\n",
    "repr": "{'distortion_key': '" + VALUE + "'}",
}


@pytest.mark.parametrize("shape", SHAPES.values(), ids=SHAPES.keys())
@pytest.mark.parametrize("layer", STRING_LAYERS.values(), ids=STRING_LAYERS.keys())
def test_every_layer_masks_the_distortion_key_in_every_shape(layer, shape):
    out = layer(shape)
    assert VALUE not in out, out
    assert "tail" not in out, out


def test_the_text_around_a_masked_key_survives():
    for name, layer in STRING_LAYERS.items():
        out = layer("start " + SHAPES["assignment in a sentence"] + " end")
        assert out.startswith("start run failed with"), (name, out)
        assert "retrying" in out and out.endswith(" end"), (name, out)


DICT_LAYERS = {
    "snowflake": snowflake_logging.redact_dict,
    "local": local_logging.redact_dict,
    "gcp": gcp_logging.redact_dict,
    "aws": aws_logging.redact_dict,
}


@pytest.mark.parametrize("key", ["distortion_key", "distortionKey", "distortionkey"])
@pytest.mark.parametrize("layer", DICT_LAYERS.values(), ids=DICT_LAYERS.keys())
def test_every_dict_layer_masks_a_distortion_key_entry(layer, key):
    out = layer({key: VALUE, "family": "money", "nested": {key: VALUE}})
    assert VALUE not in repr(out), out
    assert out["family"] == "money"


def test_the_twins_hold_the_key_in_their_key_tables():
    for module in (local_logging, gcp_logging, snowflake_logging):
        assert {"distortion_key", "distortionkey"} <= set(module.SENSITIVE_KEYS), module


@pytest.mark.parametrize("name", ["local", "gcp", "aws"])
def test_a_masked_json_member_is_still_json_and_holds_no_value(name):
    """Only the value is replaced: the quotes stay, so a log line that is JSON still parses."""
    line = '{"distortionKey": "' + VALUE + '", "family": "money"}'
    out = STRING_LAYERS[name](line)
    parsed = json.loads(out)
    assert parsed["family"] == "money"
    assert VALUE not in out
    assert "REDACTED" in parsed["distortionKey"]


_SECRET = "SEC" + "RET" + "value123"  # pragma: allowlist secret
_NUMBER = "1234567890" + "1234"

# (text, what of the value must not remain, whether the text parsed as JSON before it was masked)
_HARD_SHAPES = {
    "an escaped quote inside the value": (
        '{"distortionKey": "SEC\\"RETvalue123"}'.replace("SECRETvalue123", _SECRET),
        ["RETvalue123", "SEC\\"],
        True,
    ),
    "a value on the next line": (
        "distortionKey:\n  " + _SECRET,
        [_SECRET, "RETvalue123"],
        False,
    ),
    "a value in a braced list": (
        "params={distortion_key: " + _SECRET + "}",
        [_SECRET, "RETvalue123"],
        False,
    ),
    "a bare number as the member's value": (
        '{"distortion_key": ' + _NUMBER + "}",
        [_NUMBER, "12345678"],
        True,
    ),
    "a bare number with a member after it": (
        '{"distortion_key": ' + _NUMBER + ', "family": "money"}',
        [_NUMBER, "12345678"],
        True,
    ),
    "a bare true": ('{"distortionKey": true, "family": "money"}', [": true"], True),
}


@pytest.mark.parametrize("shape", _HARD_SHAPES.values(), ids=_HARD_SHAPES.keys())
@pytest.mark.parametrize("name", ["local", "gcp", "aws"])
def test_a_twin_masks_the_key_as_the_global_layer_does(name, shape):
    text, leftovers, was_json = shape
    out = STRING_LAYERS[name](text)
    for leftover in leftovers:
        assert leftover not in out, (name, out)
    assert "REDACTED" in out
    if was_json:
        json.loads(out)
    # The line around the value stays: the key name, and a braced list's closing brace.
    assert "distortion" in out.lower()
    if text.rstrip().endswith("}"):
        assert out.rstrip().endswith("}"), out
