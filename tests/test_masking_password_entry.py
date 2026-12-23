# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A name whose last word is ``pwd`` holds a password in every layer that masks, unless its value
is a path. ``cwd`` and names that hold the letters inside a word keep their values."""

from __future__ import annotations

import json
import logging
import time
from typing import Any, Callable, Dict

import pytest

from fluid_build._console import _redact_json_text
from fluid_build.observability import secret_redactor
from fluid_build.observability.secret_redactor import (
    SecretRedactingFilter,
    is_password_entry,
    is_sensitive_key_name,
    redact_secret_text,
    redact_value,
)
from fluid_build.providers.aws.util.logging import redact_dict as aws
from fluid_build.providers.gcp.util.logging import redact_dict as gcp
from fluid_build.providers.local.util.logging import redact_dict as local
from fluid_build.providers.snowflake.util.logging import redact_dict as snowflake
from fluid_build.util.masked_values import mask_emitted, mask_printed, mask_stored

pytestmark = pytest.mark.unit

VALUE = "placeholder-value"
NAMES = ["pwd", "PWD", "db_pwd", "DB_PWD", "DB-PWD", "db.pwd", "dbPwd", "DbPwd", "myDbPwd"]
NAMES += ["userPWD", "MYSQL_PWD"]
OTHERS = ["cwd", "CWD", "OLDPWD", "pwd_file", "PWD_DIR", "pwdPath", "pwdx", "xpwdy", "upwd"]
#: The names a working directory has, and a word before ``pwd`` that says nothing.
DIRECTORIES = ["OLD_PWD", "oldPwd", "work_pwd"]
PATHS = ["/home/ada/loans", "~/loans", "./loans", "../loans", "C:\\Users\\ada", "D:/loans"]


def _json(document: Dict[str, Any]) -> Any:
    return json.loads(_redact_json_text(json.dumps(document)))


def _logged(template: str, args: Any) -> str:
    record = logging.LogRecord("forge", logging.INFO, __file__, 1, template, args, None)
    SecretRedactingFilter().filter(record)
    return record.getMessage()


LAYERS: Dict[str, Callable[[Dict[str, Any]], Any]] = {
    "logs": redact_value,
    "emitted": mask_emitted,
    "printed": mask_printed,
    "stored": mask_stored,
    "json": _json,
    "aws": aws,
    "gcp": gcp,
    "local": local,
    "snowflake": snowflake,
}


@pytest.mark.parametrize("layer", LAYERS)
@pytest.mark.parametrize("name", NAMES)
def test_the_value_is_masked(layer: str, name: str) -> None:
    shown = LAYERS[layer]({name: VALUE, "table": "loans"})
    assert VALUE not in str(shown)
    assert shown["table"] == "loans"


@pytest.mark.parametrize("layer", LAYERS)
@pytest.mark.parametrize("name", OTHERS)
def test_another_name_keeps_its_value(layer: str, name: str) -> None:
    assert LAYERS[layer]({name: VALUE}) == {name: VALUE}


@pytest.mark.parametrize("layer", LAYERS)
@pytest.mark.parametrize("name", DIRECTORIES)
@pytest.mark.parametrize("path", PATHS)
def test_a_path_is_kept(layer: str, name: str, path: str) -> None:
    assert LAYERS[layer]({name: path}) == {name: path}


@pytest.mark.parametrize("layer", ["emitted", "printed", "stored"])
def test_a_list_under_the_name_is_masked_item_by_item(layer: str) -> None:
    shown = LAYERS[layer]({"db_pwd": [VALUE, "/home/ada/loans", 3]})
    assert VALUE not in str(shown)
    assert shown["db_pwd"][1:] == ["/home/ada/loans", 3]


@pytest.mark.parametrize("name", [n for n in NAMES if n != "db.pwd"])
@pytest.mark.parametrize("text", ["{}={}", "{}: {}", '"{}": "{}"', "{}='{}'"])
def test_an_assignment_in_text_is_masked(name: str, text: str) -> None:
    shown = redact_secret_text(f"connect {text.format(name, VALUE)} table=loans")
    assert VALUE not in shown
    assert shown.endswith("table=loans") and name in shown


@pytest.mark.parametrize(
    "text",
    [
        "dbPwd:\n  pwd: {}",
        "dbPwd: {{pwd: {}}}",
        "dbPwd: [{{'pwd': '{}'}}]",
        "dbPwd:\nDB_PWD: {}",
        "dbPwd:\ndbPwd: {}",
        "dbPwd=\npassword={}",
        "db_pwd:\n  pwd: {}",
    ],
)
def test_a_key_with_no_value_of_its_own_leaves_the_next_one_masked(text: str) -> None:
    assert VALUE not in redact_secret_text(text.format(VALUE))


@pytest.mark.parametrize("name", ["pwd", "db_pwd", "dbPwd"])
@pytest.mark.parametrize("value", ["MadeUpPwd", "made_up_pwd", "pwd"])
@pytest.mark.parametrize("after", [": refused", "=refused", " refused", ""])
def test_a_password_that_ends_in_the_word_is_masked(name: str, value: str, after: str) -> None:
    shown = redact_secret_text(f"login failed {name}={value}{after}")
    assert shown.startswith(f"login failed {name}=***REDACTED***"), shown


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("template", ["{}=%s", "{}: %s", "{}='%s'", "a=%s {}=%s"])
def test_the_argument_of_a_log_call_is_masked(name: str, template: str) -> None:
    args = ("x", VALUE) if template.count("%s") == 2 else (VALUE,)
    assert VALUE not in _logged(template.format(name), args)


def test_the_named_argument_of_a_log_call_is_masked() -> None:
    assert VALUE not in _logged("db_pwd=%(it)s", ({"it": VALUE},))
    assert VALUE not in _logged("%(db_pwd)s", ({"db_pwd": VALUE},))


@pytest.mark.parametrize("name", ["PWD", "OLD_PWD", "cwd"])
def test_a_path_in_the_argument_of_a_log_call_is_kept(name: str) -> None:
    assert _logged(f"{name}=%s", ("/home/ada/loans",)) == f"{name}=/home/ada/loans"


@pytest.mark.parametrize("name", OTHERS)
def test_another_assignment_is_kept(name: str) -> None:
    assert redact_secret_text(f"{name}={VALUE}") == f"{name}={VALUE}"


@pytest.mark.parametrize("name", ["PWD", *DIRECTORIES])
@pytest.mark.parametrize("path", PATHS)
def test_a_path_in_text_is_kept(name: str, path: str) -> None:
    assert redact_secret_text(f"{name}={path}") == f"{name}={path}"


@pytest.mark.parametrize("name", ["OLD_PWD", "INIT_PWD", "DB_PWD"])
def test_an_environment_name_is_judged_as_before(name: str) -> None:
    """The value of an environment variable is masked wherever it stands, so a working directory
    must not be read as a password by its name."""
    assert not is_sensitive_key_name(name)


@pytest.mark.parametrize("key", [None, 3, "", " ", ("pwd",)])
def test_a_key_that_is_no_name_is_none(key: Any) -> None:
    assert not is_password_entry(key, VALUE)


@pytest.mark.parametrize("text", ["aB" * 50_000, "aP" * 50_000 + "wd=", "dbPwd" * 20_000])
def test_a_long_run_of_letters_is_read_in_linear_time(text: str) -> None:
    def cost(run: str) -> float:
        started = time.process_time()
        redact_secret_text(run)
        is_password_entry(run, VALUE)
        return time.process_time() - started

    cost(text[:1000])
    half = min(cost(text[: len(text) // 2]) for _ in range(3))
    whole = min(cost(text) for _ in range(3))
    assert whole < max(half, 0.05) * 6


def test_the_readings_are_compiled_for_a_text_that_needs_them() -> None:
    """Most commands print no such name, and pay nothing for the rule."""
    rules = secret_redactor._first_pwd_rules
    patterns = [
        rules,
        secret_redactor._pwd_name_re,
        secret_redactor._no_path_re,
        secret_redactor._preceding_pwd_re,
    ]
    for pattern in patterns:
        pattern.cache_clear()
    assert VALUE not in redact_secret_text(f"password={VALUE} in cwd")
    assert mask_emitted({"owner": VALUE, "cwd": VALUE}) == {"owner": VALUE, "cwd": VALUE}
    assert not secret_redactor._scan_sensitive_placeholders("%s rows in %s", (3, VALUE))[0]
    assert [pattern.cache_info().misses for pattern in patterns] == [0, 0, 0, 0]
    assert VALUE not in redact_secret_text(f"dbPwd={VALUE}")
    assert rules.cache_info().misses == 2


def test_a_line_the_rule_reads_alone_runs_no_other_reading() -> None:
    """Each more reading costs as much as the rule, on a text that is nothing but such keys."""
    rules = secret_redactor._first_pwd_rules
    rules.cache_clear()
    assert VALUE not in redact_secret_text(
        f"login failed db_pwd={VALUE}; PWD='{VALUE}' table=loans"
    )
    assert rules.cache_info().misses == 0


@pytest.mark.parametrize("mark", ["[REDACTED]", "***REDACTED***"])
def test_a_key_right_after_a_masked_value_is_read_as_a_key(mark: str) -> None:
    text = f"pwd={VALUE} Pwd={VALUE}"
    shown = secret_redactor._redact_secret_text(text, extra_secrets=(), placeholder=mark)
    assert shown == f"pwd={mark} Pwd={mark}"


def test_a_value_that_fits_once_the_key_inside_it_is_masked_is_masked() -> None:
    first, second = "a" * 200, "b" * 200
    shown = redact_secret_text(f"pwd={first}-pwd={second} table=loans")
    assert first not in shown and second not in shown
    assert shown.endswith(" table=loans")


@pytest.mark.parametrize("key", ["db_p\u200bwd", "db_P\u00adwd", "dbPw\u2060d"])
def test_a_character_that_shows_nothing_does_not_hide_the_name(key: str) -> None:
    assert is_password_entry(key, VALUE)
    assert VALUE not in redact_secret_text(f"{key}={VALUE}")
