# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What stands around a credential's name does not cut its value short, in any redactor: another
name before it, a JSON object behind it, a bracket inside it."""

from __future__ import annotations

import json
from importlib import import_module
from typing import List

import pytest

from fluid_build.observability import secret_redactor as redactor

pytestmark = pytest.mark.unit

MARK = "***REDACTED***"


@pytest.fixture(autouse=True)
def _nothing_known(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(redactor, "_known_secret_set", set())
    monkeypatch.setattr(redactor, "_known_secrets", ())


LAYERS: List[str] = ["aws", "gcp", "local", "snowflake"]


def _in_every_layer(text: str) -> List[str]:
    shown = [redactor.redact_secret_text(text)]
    for name in LAYERS:
        shown.append(
            import_module(f"fluid_build.providers.{name}.util.logging").redact_string(text)
        )
    return shown


LONG = "a" * 260
SHORT = "a" * 210
TOKEN = "Lq02" + "a" * 800
#: Texts in which the rules for more names or longer values take what another rule needs. None of
#: "Lq", "02", "correct" and "horse" may show.
TEXTS = [
    "InvalidPassword: Password=Lq02 correct horse;Server=garden",
    "RandomPassword: MasterUserPassword: Password=Lq02 correct horse;Server=garden",
    "'MasterUserPassword': Password=Lq02 correct horse;Server=garden",
    "InvalidPassword: Password =Lq02 correct horse;",
    f"InvalidPassword: Password={SHORT}Lq02 correct horse;",
    f"token={LONG}&Password=Lq02 correct;",
    "RandomPassword: token: secret: Password=Lq02 correct horse;",
    "token: secret: Password=Lq02 correct horse;",
    r"beds\npassword=Password=Lq02 correct horse;",
    'dbPassword={"session_token": ["Lq}02", "correct", "horse"], "body": 12};Uid=ann',
    'dbPassword={"password": "Lq}02 correct horse"}',  # pragma: allowlist secret
    '--token Password={"pin": "Lq02"}',
    'Password={"a": "x}; Pwd="Lq}02 correct horse"',  # pragma: allowlist secret
    'password={"pin": "12\napi_key="Lq}02 correct horse"',  # pragma: allowlist secret
    'Pwd={"a":1}}Lq02}',
    'secret="a\\\\", password:\nLq02 bed',  # pragma: allowlist secret
    # A name of several words by itself, a name over a name, two long values in one URL.
    'RandomPassword="Lq02 correct horse"',  # pragma: allowlist secret
    'MasterUserPassword="Lq;02,correct"',  # pragma: allowlist secret
    "MasterUserPassword={Lq02 correct horse}",
    r'beds\npassword="Lq02 correct horse"',  # pragma: allowlist secret
    "password=GardenPassword: Lq02",
    "credentials: password : Lq02",
    "'credentials': MasterUserPassword: Lq02",
    "token => secret: Lq02",
    "token=B'Lq02 correct'",
    "token: b'x, Pwd=' Lq02 correct'",
    "x;token=secret: Lq02 a=b",
    f"https://x.test/?X-Amz-Credential=ASIA4%2F2027%2Fs3&X-Amz-Date=1&X-Amz-Security-Token={TOKEN}&b=1",
    f"access_token={LONG}&client_secret={TOKEN}",
]


@pytest.mark.parametrize("text", TEXTS)
def test_what_follows_a_name_is_masked_to_its_end(text: str) -> None:
    for shown in _in_every_layer(text):
        for part in ("Lq", "02", "correct", "horse"):
            assert part not in shown, shown
        assert "RESTOFLINE" not in shown


@pytest.mark.parametrize("name", ["InvalidPassword", "AccessToken", "token: secret"])
@pytest.mark.parametrize("key", ["Password", "password", "db_password"])
def test_a_layer_reads_its_own_name_behind_another_one(name: str, key: str) -> None:
    for provider in ("gcp", "local"):
        log = import_module(f"fluid_build.providers.{provider}.util.logging")
        said = log.redact_string(f"{name}: {key}=Lq02,correct}}horse bed=3")
        assert "Lq02" not in said and "correct" not in said and "horse" not in said
        assert said.endswith("bed=3")


@pytest.mark.parametrize("sign", ["}", "]"])
def test_one_name_after_another_hides_the_value_whole_for_snowflake(sign: str) -> None:
    from fluid_build.providers.snowflake.util.logging import redact_string

    said = redact_string(f"MasterUserPassword: api_key: Lq02{sign}Kd83, bed=3")
    assert "Lq02" not in said and "Kd83" not in said and "bed=3" in said


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("password=Lq02 is wrong; try again", f"password={MARK}; try again"),
        ("InvalidPassword: Lq02 is wrong; try", f"InvalidPassword: {MARK} is wrong; try"),
        ("beds={'a': 1}; password={bed}", f"beds={{'a': 1}}; password={MARK}"),
        ('"x\\\\" REDACTEDRESTOFLINE0 of "beds"; x', '"x\\\\" REDACTEDRESTOFLINE0 of "beds"; x'),
        ("password: secret of the garden", f"password: {MARK} of the garden"),
        ("RandomPassword is Lq02", "RandomPassword is Lq02"),
        (r"beds\npass: true\nNextToken: 7", r"beds\npass: true\nNextToken: 7"),
    ],
)
def test_the_text_around_it_stays(text: str, shown: str) -> None:
    assert redactor.redact_secret_text(text) == shown


@pytest.mark.parametrize(
    "text",
    [
        # The end of the member stands in the object behind it, since a ``repr`` doubles a backslash.
        """{'DB_PASS': ['{"api_key": {"pin": "Lq\\\\"02", "note": "horse"}}'], 'path': 'correct'}\n"""
        """token={"pin": ["{\\"beds\\": \\"02\\"}", true], "note": {"api_key": "Lq"}};Uid=ann""",  # pragma: allowlist secret
        r"""'x\nExpiredRefreshToken={"password": "Lq", "session_token": ["Lq", "02\\"Lq"]}\ny'"""  # pragma: allowlist secret
        "\n"
        r"""Set-Cookie={{"pwd": {"credentials": "{\"note\": \"horse\"}", "name": "horse"}, """
        r""""SecretId": "correct", "pin": "{\"user\": \"correct\"}", "token": "Lq02"}};Server=x""",  # pragma: allowlist secret
    ],
)
def test_the_end_of_a_member_is_not_taken_away(text: str) -> None:
    for shown in _in_every_layer(text):
        for part in ("Lq", "02", "correct", "horse"):
            assert part not in shown, shown


def test_where_two_readings_differ_the_text_keeps_its_other_lines() -> None:
    """What either reading masks is masked in the text itself; no other line of it changes."""
    before, after = "planned 3 actions\nfor garden.beds", "bed=3 in 2 s\ntoken_count: 7"
    text = f"{before}\nInvalidPassword: Password=Lq02 correct horse;Server=x\n{after}"
    for shown in _in_every_layer(text):
        assert shown.startswith(before) and shown.endswith(f";Server=x\n{after}")
        assert "Lq02" not in shown and "horse" not in shown


def test_a_json_line_whose_readings_are_joined_still_parses() -> None:
    line = {
        "password": "Lq02",  # pragma: allowlist secret
        "message": "InvalidPassword: Password=Lq02 correct horse;",
        "n": 3,
    }  # pragma: allowlist secret
    said = json.loads(redactor.redact_secret_text(json.dumps(line)))
    assert said["password"] == MARK and said["n"] == 3
    assert "Lq02" not in said["message"] and "horse" not in said["message"]


def test_a_password_of_signs_only_is_masked() -> None:
    for shown in _in_every_layer("InvalidPassword: Password =!@#$% of the garden"):
        assert "!@#$%" not in shown and shown.endswith(" of the garden")


@pytest.mark.parametrize(
    ("readings", "joined"),
    [
        (["a=<M> c=2 d", "a=1 c=<M> d"], "a=<M> c=<M> d"),
        (['a="<M>" c=2 d', "a=1 c='<M>' d"], "a=<M> c=<M> d"),
        (["a=<M> d", "a=1 c=<M> d"], "a=<M> d"),
        # A reading that changed more than it masked: all goes between what is alike at both ends.
        (["a=<M> C=2 d"], "a=<M>=2 d"),
        (["a=1 c=2 d"], "a=1 c=2 d"),
    ],
)
def test_what_either_reading_masks_is_masked(readings: List[str], joined: str) -> None:
    from fluid_build.observability._terminal_text import mask_what_either_masks

    assert mask_what_either_masks("a=1 c=2 d", readings, "<M>") == joined
