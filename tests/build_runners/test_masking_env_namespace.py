# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A hash, tokenize or encrypt rule names its salt or key in the ``FLUID_PII_`` namespace only.

A contract may be written by someone else, and the environment holds the operator's other
credentials: a rule that named ``AWS_SECRET_ACCESS_KEY`` as its salt would key a hash, a token or a
ciphertext on it. The name is refused at ``fluid validate`` and at the build, at the field, without
repeating the value. An unset, an empty and a too short secret read the same, so a contract cannot
learn whether an unrelated variable is set.
"""

from __future__ import annotations

import base64
from typing import Any, Dict

import pytest

from fluid_build.build_runners import _masking as m
from fluid_build.credentials.protected_env import DOTENV_LOADABLE, is_protected_env_key
from fluid_build.schema_manager import FluidSchemaManager
from tests.distortion import _gym

pytestmark = pytest.mark.unit

#: A variable name of the operator's, built at run time.
OTHER = "AWS_SECRET" + "_ACCESS_KEY"
OWN = "FLUID_PII_LIBRARY_SALT"
SALT = "library-salt-0123456789abcdef"  # pragma: allowlist secret
AES_B64 = base64.b64encode(bytes(range(32))).decode("ascii")

FIELDS = [("hash", "saltEnv"), ("tokenize", "keyEnv"), ("encrypt", "keyEnv")]


def _expose(rule: Dict[str, Any]) -> Dict[str, Any]:
    return {"exposeId": "members", "policy": {"privacy": {"masking": [rule]}}}


def _rule(strategy: str, field: str, name: Any) -> Dict[str, Any]:
    return {"column": "email", "strategy": strategy, "params": {field: name}}


@pytest.mark.parametrize(("strategy", "field"), FIELDS)
@pytest.mark.parametrize(
    "name",
    [
        OTHER,
        "OTHER_SALT",
        "fluid_pii_x",
    ],
)
def test_a_name_outside_the_namespace_is_refused_at_the_field(strategy, field, name):
    with pytest.raises(m.MaskingPolicyError) as caught:
        m.masking_rules(_expose(_rule(strategy, field, name)))
    text = str(caught.value)
    assert f"params.{field}" in text and "'email'" in text and "FLUID_PII_" in text
    assert name not in text


@pytest.mark.parametrize(("strategy", "field"), FIELDS)
def test_a_name_inside_the_namespace_and_the_defaults_are_accepted(strategy, field):
    (rule,) = m.masking_rules(_expose(_rule(strategy, field, OWN)))
    assert rule.secret_env == OWN
    (rule,) = m.masking_rules(_expose({"column": "email", "strategy": strategy}))
    assert rule.secret_env.startswith("FLUID_PII_")


def test_the_longest_name_is_accepted_and_one_more_character_is_refused():
    longest = "FLUID_PII_" + "A" * 118
    assert len(longest) == 128
    (rule,) = m.masking_rules(_expose(_rule("hash", "saltEnv", longest)))
    assert rule.secret_env == longest
    with pytest.raises(m.MaskingPolicyError):
        m.masking_rules(_expose(_rule("hash", "saltEnv", longest + "A")))


def _masker(strategy: str, env: Dict[str, str]) -> Any:
    return m.LandingMasker.for_expose(
        _expose(_rule(strategy, "saltEnv" if strategy == "hash" else "keyEnv", OWN)), environ=env
    )


@pytest.mark.parametrize("strategy", ["hash", "tokenize", "encrypt"])
def test_unset_empty_and_short_secrets_give_one_refusal_text(strategy):
    texts = set()
    weak = {"hash": "short", "tokenize": "short", "encrypt": "not base64 at all!"}[strategy]
    unusable = [{}, {OWN: ""}, {OWN: weak}]
    if strategy == "encrypt":
        unusable.append({OWN: base64.b64encode(b"x" * 20).decode()})  # a 20-byte key
    for env in unusable:
        with pytest.raises(m.MaskingSecretMissing) as caught:
            _masker(strategy, env)
        texts.add(str(caught.value))
        assert weak not in str(caught.value)
    assert len(texts) == 1
    (text,) = texts
    assert OWN in text and "email" in text


@pytest.mark.parametrize("strategy", ["hash", "tokenize", "encrypt"])
def test_a_usable_secret_still_builds_the_masker(strategy):
    good = {"hash": SALT, "tokenize": SALT * 2, "encrypt": AES_B64}[strategy]
    assert _masker(strategy, {OWN: good}) is not None


@pytest.fixture(scope="module")
def manager() -> FluidSchemaManager:
    return FluidSchemaManager()


def _contract(rule: Dict[str, Any]) -> Dict[str, Any]:
    doc = _gym.contract()
    _gym.expose(doc, "dues")["policy"]["privacy"]["masking"] = [rule]
    return doc


@pytest.mark.parametrize(("strategy", "field"), FIELDS)
def test_the_schema_refuses_a_name_outside_the_namespace_and_never_repeats_it(
    manager, strategy, field
):
    result = manager.validate_contract(_contract(_rule(strategy, field, OTHER)), offline_only=True)
    assert not result.is_valid
    text = " ".join(str(e) for e in result.errors) + repr(result.errors)
    assert field in text and OTHER not in text


@pytest.mark.parametrize(("strategy", "field"), FIELDS)
def test_the_schema_accepts_a_name_inside_the_namespace(manager, strategy, field):
    result = manager.validate_contract(_contract(_rule(strategy, field, OWN)), offline_only=True)
    assert result.is_valid, result.errors


@pytest.mark.parametrize(
    "name", ["FLUID_PII_HASH_SECRET", "FLUID_PII_TOKENIZATION_KEY", "FLUID_PII_LIBRARY_SALT"]
)
def test_a_project_dotenv_cannot_set_a_masking_salt_or_key(name, tmp_path, monkeypatch):
    """The salt or key is the operator's: a project file would let whoever writes the project
    choose the secret a hash, a token or a ciphertext is keyed on."""
    import os

    from fluid_build.cli._common import hydrate_dotenv
    from fluid_build.credentials import dotenv_store

    assert is_protected_env_key(name)
    assert name not in DOTENV_LOADABLE and "FLUID_PII_" not in DOTENV_LOADABLE
    monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("FLUID_SECRETS_FILE", raising=False)
    # What the loader records is process wide: give this test its own, restored when it ends, so
    # a later test never reads the name this one had a project file set.
    monkeypatch.setattr(dotenv_store, "_WARNED_PROTECTED_KEYS", set())
    monkeypatch.setattr(dotenv_store, "_IGNORED_FROM_PROJECT", {})
    monkeypatch.setattr(dotenv_store, "_PROJECT_EXPORTS", {})
    monkeypatch.setattr(dotenv_store, "_PROJECT_VALUES", {})
    (tmp_path / ".env").write_text(f"{name}={SALT}\n", encoding="utf-8")
    (tmp_path / ".env").chmod(0o600)

    hydrate_dotenv(tmp_path, environment=None)

    assert name not in os.environ


@pytest.mark.parametrize(("strategy", "field"), FIELDS)
def test_validate_refuses_an_older_contract_that_names_a_variable_outside_the_namespace(
    strategy, field, tmp_path
):
    """The 0.7.6 schema still takes any upper-case name, and the build refuses it whatever the
    contract's version, so ``fluid validate`` reads the rule too and names the field."""
    from fluid_build.cli.validate import _distortion_rule_check
    from fluid_build.schema_manager import ValidationResult

    contract = _contract(_rule(strategy, field, OTHER))
    contract["fluidVersion"] = "0.7.6"
    result = ValidationResult(is_valid=True)
    _distortion_rule_check(result, contract)

    assert not result.is_valid
    text = " ".join(result.errors)
    assert f"params.{field}" in text and "FLUID_PII_" in text and OTHER not in text


def test_the_tokenize_hook_says_a_project_dotenv_cannot_set_its_key(monkeypatch, caplog):
    """A key kept only in a project ``.env`` is no longer loaded, so the hook's fallback warning
    names where the key can come from."""
    import logging

    from fluid_build.build_runners.hooks.tokenize_pii import _resolve_default_key
    from fluid_build.credentials import dotenv_store

    monkeypatch.delenv("FLUID_PII_TOKENIZATION_KEY", raising=False)
    # No project file set the key in this process: the fallback, not the refusal, is what is read.
    monkeypatch.setattr(dotenv_store, "_IGNORED_FROM_PROJECT", {})
    with caplog.at_level(logging.WARNING):
        _resolve_default_key()

    assert "project .env cannot set it" in caplog.text
