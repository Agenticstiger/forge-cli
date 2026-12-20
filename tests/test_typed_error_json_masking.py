# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The JSON document of a typed error masks registered values and ``key=value`` secrets.

``FluidUserError.as_json`` is what the command line writes to stdout under ``--json``. Every
string in the document, the ``extras`` included and however deep they sit, is masked with the
redactor the console uses, as the error panel is; the error itself keeps its raw fields.
"""

from __future__ import annotations

import json

import pytest

from fluid_build._errors import FluidUserError

pytestmark = pytest.mark.unit

#: A value the registry masks by what it is, not by the key it follows.
HELD = "COL_Zq9vLx2mWp_held_value"  # pragma: allowlist secret
#: A secret that a ``key=value`` shape masks.
KEYED = "password=Hunter2value9"  # pragma: allowlist secret
KEYED_VALUE = "Hunter2value9"  # pragma: allowlist secret
FIELDS = ("what", "why", "fix", "doc", "where")


@pytest.fixture
def held(monkeypatch):
    """``HELD`` registered, with the process-wide registry put back when the test ends."""
    from fluid_build.observability import secret_redactor as redactor

    monkeypatch.setattr(redactor, "_known_secret_set", set(redactor._known_secret_set))
    monkeypatch.setattr(redactor, "_known_secrets", tuple(redactor._known_secrets))
    assert redactor.register_secret(HELD)


def _error(**fields) -> FluidUserError:
    base = {"what": "refused", "why": "w", "fix": "f", "doc": "d"}
    base.update(fields)
    return FluidUserError(**base)


@pytest.mark.parametrize("field", FIELDS)
def test_a_held_value_in_a_field_is_masked(held, field):
    document = _error(**{field: f"the value {HELD} was refused"}).as_json()

    assert HELD not in document, document
    assert "REDACTED" in json.loads(document)[field]


@pytest.mark.parametrize("field", FIELDS)
def test_a_key_value_secret_in_a_field_is_masked(field):
    document = _error(**{field: f"bad {KEYED} here"}).as_json()

    assert KEYED_VALUE not in document, document
    assert "REDACTED" in json.loads(document)[field]


@pytest.mark.parametrize(
    "extras",
    [
        {"detail": f"the value {HELD} was refused"},
        {"nested": {"deeper": [f"x {HELD} y", 3]}},
        {"rows": [{"note": f"bad {KEYED}"}]},
        {"password": "plain-looking-value-12345"},  # pragma: allowlist secret
    ],
    ids=["a string", "nested lists", "a mapping in a list", "a key that names a secret"],
)
def test_a_secret_in_extras_is_masked_however_deep(held, extras):
    document = _error(extras=extras).as_json()

    assert HELD not in document and KEYED_VALUE not in document, document
    assert "plain-looking-value-12345" not in document, document  # pragma: allowlist secret
    assert "REDACTED" in document


def test_the_error_keeps_its_raw_fields(held):
    error = _error(what=f"the value {HELD} was refused", extras={"detail": f"x {HELD}"})

    error.as_json()

    assert HELD in error.what and HELD in error.extras["detail"]
    assert HELD in error.args[0]


def test_a_document_with_nothing_to_mask_is_what_it_was(held):
    error = _error(
        what="refused: the orders table",
        where="exposes[0]",
        extras={"missing": ["A", "B"], "count": 2, "ok": None},
    )

    assert error.as_json() == json.dumps(
        {
            "code": error.code,
            "what": error.what,
            "where": error.where,
            "why": error.why,
            "fix": error.fix,
            "doc": error.doc,
            "extras": error.extras,
        },
        sort_keys=True,
    )


def test_the_document_is_valid_json_with_the_same_keys(held):
    document = json.loads(_error(what=f"{HELD}", extras={"a": f"{KEYED}"}).as_json())

    assert sorted(document) == ["code", "doc", "extras", "fix", "what", "where", "why"]


@pytest.mark.parametrize("field", ["what", "why", "fix"])
def test_the_command_line_writes_a_masked_document_under_json(held, monkeypatch, capsys, field):
    from fluid_build.cli import ProductionCLI, main

    def refuse(*_args, **_kwargs):
        raise _error(**{field: f"the value {HELD} was refused"}, extras={"detail": HELD})

    monkeypatch.setattr(ProductionCLI, "_execute_command", refuse)

    assert main(["--no-color", "secrets", "check", "contract.fluid.yaml", "--json"]) == 1

    out = capsys.readouterr().out
    assert HELD not in out, out
    assert "REDACTED" in json.loads(out.strip().splitlines()[-1])[field]


def test_a_key_of_extras_that_holds_a_secret_is_masked(held):
    document = _error(
        extras={HELD: ["a"], "nested": {f"x {HELD}": 1, KEYED: 2}, "rows": ({HELD: 1},)}
    ).as_json()

    assert HELD not in document and KEYED_VALUE not in document, document
    assert json.loads(document)["extras"]["nested"]


def test_a_registered_value_shorter_than_six_characters_is_left_alone_as_in_the_panel(monkeypatch):
    from fluid_build.observability import secret_redactor as redactor

    monkeypatch.setattr(redactor, "_known_secret_set", set(redactor._known_secret_set))
    monkeypatch.setattr(redactor, "_known_secrets", tuple(redactor._known_secrets))
    assert redactor.register_secret("abc12", credential_key=True)

    document = _error(what="bad abc12 here").as_json()

    assert json.loads(document)["what"] == "bad abc12 here"
    assert "abc12" in _error(what="bad abc12 here").render(color=False)


def test_the_value_under_a_key_that_names_a_secret_is_masked_whole():
    extras = {"fields": {"DB_HOST": ["exposes[0].host"], "API_TOKEN": ["exposes[0].auth"]}}

    fields = json.loads(_error(extras=extras).as_json())["extras"]["fields"]

    assert fields["DB_HOST"] == ["exposes[0].host"]
    assert fields["API_TOKEN"] == "***REDACTED***"
