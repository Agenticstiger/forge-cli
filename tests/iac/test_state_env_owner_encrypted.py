# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The environment's state move when ``FLUID_STATE_ENCRYPTION`` is on.

The directories that read and copy state outside the apply's own workdir carry the run's
``terraform.encryption`` block. Without it a copy of a plaintext state is written in plaintext
under a setting that asks for encrypted state, and an encrypted old state cannot be read at all.
These rows prove both with real ``tofu`` (1.13, which state encryption needs): an encrypted old
state is asked about and copied encrypted, a plaintext one is refused before anything is written
until ``--migrate-state-encryption``, and the copy an earlier answer made is recognised through
the encryption.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Dict

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli._common import CLIError
from fluid_build.iac import encryption as enc
from fluid_build.iac import runner
from fluid_build.iac import state_migration as mig

from .test_state_env_owner import _CONTRACT, _LOG, _OLD, _Workspace

_PASSPHRASE = "correct-horse-battery-staple-for-tests"  # pragma: allowlist secret


def _supports_encryption() -> bool:
    return (
        runner.tofu_path() is not None and (runner.tofu_version() or (0,)) >= enc.MIN_TOFU_VERSION
    )


pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.databricks,
    pytest.mark.skipif(not _supports_encryption(), reason="needs OpenTofu 1.13 or newer"),
]


@pytest.fixture(autouse=True)
def _operator_settings(monkeypatch):
    for name in ("FLUID_STATE_BACKEND", "TF_WORKSPACE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("FLUID_STATE_ENCRYPTION", "pbkdf2+env://FLUID_TEST_STATE_PASSPHRASE")
    monkeypatch.setenv("FLUID_TEST_STATE_PASSPHRASE", _PASSPHRASE)


def _tofu_env() -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != "TF_WORKSPACE"}
    env[f"TF_VAR_{enc.PASSPHRASE_VARIABLE}"] = _PASSPHRASE
    return env


def _encryption_module(target, *, backend=None) -> str:
    args = engine._encryption_args(target)
    terraform = {"encryption": args["encryption"]}
    if backend:
        terraform["backend"] = backend
    return json.dumps({"terraform": terraform, "variable": args["variables"]})


class _Encrypted(_Workspace):
    """The workspace of the plain rows, whose apply workdir carries the encryption block."""

    def target(self, env: str, owner=None, *, migrate_encryption: bool = False):
        args = self.args(env, owner)
        args.migrate_state_encryption = migrate_encryption
        target = engine.resolve_state_target(args, _CONTRACT, "databricks")
        target.workdir.mkdir(parents=True, exist_ok=True)
        (target.workdir / "main.tf.json").write_text(_encryption_module(target), encoding="utf-8")
        assert runner.tofu_init(str(target.workdir), backend=False, env=_tofu_env()).ok
        return target

    def run(self, env, owner=None, *, migrate=True, migrate_encryption=False):
        target = self.target(env, owner, migrate_encryption=migrate_encryption)
        return target, engine.reconcile_state_key(
            target, "databricks", _tofu_env(), _LOG, migrate=migrate
        )

    def seed_old_encrypted(self) -> Path:
        """``_OLD`` at the environment-less location, encrypted by OpenTofu's own migration."""
        plain = self.write(self.root / "seed" / "plain.tfstate", _OLD)
        out = self.parent / "terraform.tfstate"
        out.parent.mkdir(parents=True, exist_ok=True)
        mover = self.root / "seed" / "mover"
        mover.mkdir()
        settings = enc.configured_state_encryption()
        module = {
            "terraform": {
                "encryption": enc.encryption_block(settings, migrate=True),
                "required_providers": mig.plugin_pins("databricks", {"databricks/databricks"}),
            },
            "variable": enc.encryption_variables(settings),
        }
        for path, extra in ((plain, {}), (out, {"force_copy": True})):
            module["terraform"]["backend"] = {"local": {"path": str(path)}}
            (mover / "main.tf.json").write_text(json.dumps(module), encoding="utf-8")
            init = runner.tofu_init(str(mover), env=_tofu_env(), **extra)
            assert init.ok, init.stderr
        assert _is_encrypted(out)
        return out


def _is_encrypted(path: Path) -> bool:
    return "encrypted_data" in json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture
def ws(tmp_path) -> _Encrypted:
    return _Encrypted(tmp_path)


def _refusal(ws: _Encrypted, env: str, owner=None, **kw) -> CLIError:
    with pytest.raises(CLIError) as raised:
        ws.run(env, owner, **kw)
    return raised.value


def test_an_encrypted_old_state_is_asked_about_not_reported_as_unset(ws):
    old = ws.seed_old_encrypted()
    before = old.read_bytes()

    err = _refusal(ws, "prod")

    assert err.event == "state_env_owner_unknown"
    assert old.read_bytes() == before
    assert not (ws.parent / "prod" / "terraform.tfstate").exists()


def test_the_copy_of_an_encrypted_state_is_encrypted(ws):
    old = ws.seed_old_encrypted()
    before = old.read_bytes()

    target, outcome = ws.run("prod", "prod")

    new = ws.parent / "prod" / "terraform.tfstate"
    assert outcome.outcome == mig.MIGRATED and outcome.resources == 2
    assert _is_encrypted(new) and old.read_bytes() == before
    read = mig.read_state(target.workdir, _tofu_env())
    assert mig._managed_ids(read.resources) == mig._managed_ids(_OLD["resources"])


def test_a_copy_is_recognised_through_the_encryption(ws):
    ws.seed_old_encrypted()
    ws.run("prod", "prod")
    _, outcome = ws.run("dev")
    assert outcome.outcome == mig.SIBLING
    assert [name for name, _ in outcome.holders] == ["prod"]


def test_a_plaintext_old_state_is_never_copied_in_plaintext(ws):
    old = ws.seed_old()  # written before encryption was switched on
    before = old.read_bytes()

    err = _refusal(ws, "prod", "prod")

    assert err.event == "opentofu_state_not_encrypted"
    assert "--migrate-state-encryption" in " ".join(err.suggestions)
    assert not (ws.parent / "prod" / "terraform.tfstate").exists()
    assert old.read_bytes() == before


def test_migrating_the_encryption_writes_the_copy_encrypted(ws):
    old = ws.seed_old()
    before = old.read_bytes()

    _, outcome = ws.run("prod", "prod", migrate_encryption=True)

    assert outcome.outcome == mig.MIGRATED
    assert _is_encrypted(ws.parent / "prod" / "terraform.tfstate")
    assert old.read_bytes() == before


def test_the_question_about_a_plaintext_state_is_answered_on_apply_not_plan(ws):
    old = ws.seed_old()  # written before encryption was switched on
    before = old.read_bytes()
    new = ws.parent / "prod" / "terraform.tfstate"

    # The apply that carries the flag reads the plaintext state, so it can ask whose it is.
    err = _refusal(ws, "prod", migrate_encryption=True)

    assert err.event == "state_env_owner_unknown"
    answer = "fluid apply <contract> --env prod --migrate-state-encryption --state-owner-env"
    assert f"If it is prod's, run: {answer} prod (" in " ".join(err.suggestions)
    assert not [line for line in err.suggestions if "fluid plan <contract>" in line]
    assert old.read_bytes() == before and not new.exists()

    # The `fluid plan` the question used to name has no flag to read it with: the same answer
    # there meets the plaintext state and refuses, which is why the question names the apply.
    assert _refusal(ws, "prod", "prod").event == "opentofu_state_not_encrypted"
    assert not new.exists()

    # The answer on the apply copies it, encrypted.
    _, outcome = ws.run("prod", "prod", migrate_encryption=True)
    assert outcome.outcome == mig.MIGRATED
    assert _is_encrypted(new) and old.read_bytes() == before


def test_a_kept_answer_is_encrypted_too(ws):
    ws.seed_old_encrypted()
    ws.run("prod", "default")
    assert _is_encrypted(ws.parent / "prod" / "terraform.tfstate")
    _, outcome = ws.run("prod")
    assert outcome.outcome == mig.LEFT and outcome.recorded
