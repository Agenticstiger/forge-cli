# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Every redaction layer masks a credential that a SQL statement sets, and leaves other SQL."""

from __future__ import annotations

import json
import logging
from typing import Any, Callable, Dict

import pytest

from fluid_build.iac.contract_record import contract_record_yaml
from fluid_build.observability.secret_redactor import SecretRedactingFilter, redact_secret_text
from fluid_build.util.masked_values import mask_published
from fluid_build.util.prose_masking import mask_prose
from tests._growth_support import assert_linear_growth
from tests.providers.test_redaction_layers_shared_core import LAYERS, MASK, SECRET

pytestmark = [pytest.mark.unit]

MASKED = [
    "ALTER ROLE gardener WITH PASSWORD '@'",
    "alter role gardener with login encrypted password '@' valid until '2027-01-01'",
    "CREATE SECRET store (TYPE s3, KEY_ID 'a', SECRET '@')",
    "CREATE SECRET store (\n  TYPE s3,\n  SECRET '@',\n  SESSION_TOKEN '@'\n)",
    "CREATE USER gardener IDENTIFIED BY '@'",
    "CREATE USER gardener IDENTIFIED WITH sha2_password BY '@'",
    'CREATE USER gardener IDENTIFIED BY "@"',
    json.dumps({"sql": 'CREATE USER gardener IDENTIFIED BY "@"'}),
    json.dumps({"sql": "ALTER ROLE gardener PASSWORD '@'"}),
    repr({"sql": "ALTER ROLE gardener PASSWORD '@' -- \""}),
    "ALTER ROLE gardener PASSWORD E'@'",
    "ALTER ROLE gardener PASSWORD $$@$$",
    "ALTER ROLE gardener PASSWORD 'it''s @'",
    "ALTER ROLE gardener PASSWORD '''@'",
    "sql: 'ALTER ROLE gardener PASSWORD ''@'''",
    "COPY beds FROM 's3://b/k' ACCESS_KEY_ID 'a' SECRET_ACCESS_KEY '@' CSV",
    "CREATE USER MAPPING FOR x SERVER s OPTIONS (user 'gardener', password '@')",
    "CREATE SECRET hub (TYPE huggingface, TOKEN '@')",
    "CREATE SECRET s (\n            SECRET '@'\n            )",
    json.dumps({"sql": "CREATE SECRET s (TYPE s3,\n  SECRET '@'\n)"}),
    "CREATE SECRET s (TYPE s3, SECRET '@' -- the store's\n)",
    "CREATE USER gardener IDENTIFIED BY\n            '@'",
    json.dumps({"sql": "CREATE USER gardener\nIDENTIFIED BY '@'"}),
    repr({"sql": "CREATE USER gardener\tIDENTIFIED BY '@' -- it's"}),
    json.dumps({"sql": "-- the new one\ncreate user gardener identified by '@'"}),
    "CREATE SECRET s (TYPE s3, -- the store\n SECRET '@')",
    json.dumps({"sql": "CREATE SECRET s (TYPE s3, -- the store\n SECRET '@')"}),
    json.dumps({"sql": "grant select on beds to gardener\nidentified by '@'"}),
    "ALTER ROLE gardener PASSWORD '||@'",
    "create user gardener identified by '@'",
    "grant select on beds to gardener identified by '@'",
    "ALTER ROLE gardener PASSWORD '$ecret@'",
    "ALTER ROLE gardener PASSWORD '$argon2id$v=19$m=65536$@$@'",
    "ALTER ROLE gardener PASSWORD $$Zq9$@$$",
    "ALTER ROLE gardener PASSWORD $pw$@$pw$",
    "sql: 'ALTER ROLE gardener PASSWORD ''it''''s-@'''",
    "ALTER ROLE gardener PASSWORD '@\\'",
    # as a generated one may start
    *(
        f"ALTER ROLE gardener PASSWORD '{value}'"
        for value in (
            "+@;Lq02vT",
            "+@(Lq02vT",
            "+8.3hs,@",
            "+ @",
            "+Rose,@",
            "+Ab12cd34+@/=",
            "+@+",
        )
    ),
]

UNTOUCHED = [
    "SELECT password FROM gardeners WHERE name = 'ann'",
    "SELECT id, password, secret, token FROM gardeners WHERE password IS NOT NULL AND name = 'ann'",
    "SELECT split_part(token, '-', 1), concat(secret, 'x') FROM gardeners",
    "WHERE password LIKE 'a%' AND secret IN ('a', 'b') AND password IN ('c')",
    'SELECT password "Login word", secret "Other word" FROM gardeners',
    "ALTER TABLE gardeners ADD COLUMN password VARCHAR(20) COMMENT 'The word they sign in with'",
    "COMMENT ON COLUMN gardeners.password IS 'The word they sign in with'",
    "ALTER ROLE gardener PASSWORD NULL",
    "ALTER ROLE gardener PASSWORD '{{ env.GARDEN_PASSWORD }}'",
    "ALTER ROLE gardener PASSWORD '${GARDEN_PASSWORD}' VALID UNTIL '2027-01-01'",
    "CREATE USER gardener IDENTIFIED BY '<password>'",
    "The field password 'required' is not set",
    "Unexpected token 'SELECT', expected 'FROM'",
    "Secret 'garden/db' not found in region 'eu-west-1'",
    "The credentials 'garden-reader' were saved",
    "KEY_ID 'AKIDGARDENEXAMPLE' and the bucket 'garden'",
    "Each bed is identified by 'bed_id'.",
    'The table identified by "garden.beds" does not exist',
    "SELECT concat('Set your password ', first_name, ' today') FROM gardeners",
    "SELECT 'Your password ' || first_name || ' today' FROM gardeners",
    "Parser Error (line 3, token 'SELECT')",
    "Parser Error (line 3, token 'CREATE_TABLE')",
    "Parser Error (line 3, token 'from_date')",
    "SELECT 'Reset password '+name+'!' FROM gardeners",
    "SELECT 'Reset password ' + g.name + '!' FROM gardeners g",
    "SELECT 'Reset password ' + @first_name + ' today'",
    "SELECT 'Reset password '+firstName+'!' FROM gardeners",
    "SELECT 'Reset password '+name_2+'!' FROM gardeners",
    "SELECT 'Your password ' || g.first_name || ' today' FROM gardeners g",
    "SELECT 'Your password '||upper(name)||' today' FROM gardeners",
    "SELECT 'Your password ' || first_name FROM gardeners WHERE name = 'ann'",
    "Users we grant access to are identified by 'email'",
]


@pytest.mark.parametrize(
    "value",
    ["+Kd83hs;Lq02vT", "+Kd83hs(Lq02vT", "+Kd8.3hs,Lq02vT", "+ Kd83hsLq02vT", "+Rose,4471x"]
    + ["+Ab12cd34+EfGh/56ijKL78mnOP90qrST12uvWX3="],  # pragma: allowlist secret
)
def test_a_password_may_start_with_a_plus(value: str) -> None:
    for sql in (f"ALTER ROLE gardener PASSWORD '{value}'", f"SECRET_ACCESS_KEY '{value}' CSV"):
        assert value not in redact_secret_text(sql), sql


@pytest.mark.parametrize("rest", ["Ab12cd34+", "Rose+", "+", "Ab12cd34; x", "Ab12cd34, x"])
def test_a_password_may_go_on_with_an_at_sign(rest: str) -> None:
    sql = f"ALTER ROLE gardener PASSWORD '+@{rest}'"
    assert redact_secret_text(sql) == f"ALTER ROLE gardener PASSWORD '{MASK}'"


@pytest.mark.parametrize("layer", sorted(LAYERS))
@pytest.mark.parametrize("sql", MASKED)
def test_every_layer_masks_a_credential_that_sql_sets(layer: str, sql: str) -> None:
    out = LAYERS[layer](sql.replace("@", SECRET))
    assert "Qz7" not in out, (layer, out)


@pytest.mark.parametrize("layer", sorted(LAYERS))
@pytest.mark.parametrize("text", UNTOUCHED)
def test_every_layer_leaves_other_sql_as_written(layer: str, text: str) -> None:
    assert LAYERS[layer](text) == text


def test_a_listed_secret_of_words_is_masked() -> None:
    sql = "CREATE SECRET s (TYPE s3, SECRET 'correct_horse_battery')"
    assert redact_secret_text(sql) == f"CREATE SECRET s (TYPE s3, SECRET '{MASK}')"


def test_only_the_value_goes() -> None:
    sql = "CREATE SECRET s (TYPE s3, KEY_ID 'garden-id', SECRET '@', REGION 'eu-west-1')"
    assert redact_secret_text(sql.replace("@", SECRET)) == sql.replace("@", MASK)


@pytest.mark.parametrize("sql", MASKED)
def test_the_recorded_contract_and_a_description_hold_none(sql: str) -> None:
    sql = sql.replace("@", SECRET)
    contract: Dict[str, Any] = {
        "id": "garden.beds",
        "builds": [{"id": "load", "properties": {"sql": sql}}],
    }
    assert "Qz7" not in contract_record_yaml(contract, sort_keys=False)
    assert "Qz7" not in str(mask_published(contract))
    assert "Qz7" not in mask_prose(f"Run once: {sql}")
    assert "Qz7" not in mask_prose(sql)


def test_the_log_filter_masks_an_argument_that_brings_its_quotes() -> None:
    for template, given in (("PASSWORD %r", SECRET), ("PASSWORD %s", f"'{SECRET}'")):
        record = logging.LogRecord("fluid", 20, __file__, 1, template, (given,), None)
        SecretRedactingFilter().filter(record)
        assert record.getMessage() == f"PASSWORD '{MASK}'"


@pytest.mark.parametrize("text", ["API keys: ['a1b2c3d4', '@']", 'API key: "@ orchard @"'])
def test_a_published_text_is_read_as_the_redactor_reads_it(text: str) -> None:
    assert "Qz7" not in mask_prose(text.replace("@", SECRET))
    assert "orchard" not in mask_prose(text.replace("@", SECRET))
    assert "Qz7" not in mask_prose(f"API key: Zx81kL9mN2,Secret key: {SECRET}")
    assert "aaa" not in mask_prose("API key: Zq9" + "a" * 300)


@pytest.mark.parametrize(
    "template",
    [
        "ALTER ROLE gardener PASSWORD '%s'",
        "ALTER ROLE gardener PASSWORD $$%s$$",
        'CREATE USER gardener IDENTIFIED BY "%s"',
        "CREATE SECRET s (TYPE s3, SECRET '%s')",
        "Running: ALTER ROLE gardener PASSWORD 'x%s' now",
    ],
)
def test_the_log_filter_masks_an_argument_that_sql_sets(template: str) -> None:
    named = template.replace("%s", "%(it)s")
    for text, args in ((template, (SECRET,)), (named, ({"it": SECRET},))):
        record = logging.LogRecord("fluid", 20, __file__, 1, text, args, None)
        SecretRedactingFilter().filter(record)
        assert "Qz7" not in record.getMessage()
        assert record.getMessage() == template.replace("x%s", "%s").replace("%s", MASK)


@pytest.mark.parametrize("text", UNTOUCHED)
def test_a_published_document_keeps_other_sql(text: str) -> None:
    assert mask_published({"sql": text}) == {"sql": text}


HOSTILE: Dict[str, Callable[[int], str]] = {
    "many open values": lambda n: "password '" * (300 * n),
    "a value with no end": lambda n: "PASSWORD '" + "a" * (1_000 * n),
    "many listed words": lambda n: "(secret " * (400 * n) + "'x'",
    "many doubled quotes": lambda n: "PASSWORD '" + "''" * (500 * n),
    "a long name": lambda n: "a_" * (1_000 * n) + "password 'x",
    "many spaces": lambda n: "password" + " " * (1_000 * n) + "'x'",
    "many grants": lambda n: "grant " * (300 * n) + "identified by 'x",
    "many dollars": lambda n: "PASSWORD $a$" + "$b" * (1_000 * n),
    "many written line breaks": lambda n: "password" + "\\n" * (1_000 * n) + "'x'",
    "many users": lambda n: "identified with x " * (200 * n) + "'",
    "many names after a plus": lambda n: "password '+ name( " * (200 * n),
    "a long name between two pluses": lambda n: "password '+" + "aB1_" * (1_000 * n) + "+'",
    "a long name after a plus": lambda n: "password '+" + "a.b_" * (1_000 * n) + " x'",
}


@pytest.mark.parametrize("shape", sorted(HOSTILE))
def test_the_cost_grows_with_the_text(shape: str) -> None:
    assert_linear_growth(HOSTILE[shape], redact_secret_text, small=1, rounds=3)
