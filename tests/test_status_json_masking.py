# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The JSON that ``fluid doctor`` and the forge events write is masked.

``fluid doctor --json`` writes the secret setup of the machine, which quotes the text of the
errors of the files and stores it asked, ``--env --json`` the values of the environment it
reads, and ``--scope --json`` the text of its findings; the ``forge.error`` events carry the docs
link of the error. All of it is masked with the redactor the console uses, as the error panel
and the error document of ``--json`` are.
"""

from __future__ import annotations

import json

import pytest

from fluid_build._errors import FluidUserError

pytestmark = pytest.mark.unit

#: A value the registry masks by what it is, not by the key it follows.
HELD = "COL_Zq9vLx2mWp_held_value"  # pragma: allowlist secret


@pytest.fixture
def held(monkeypatch):
    """``HELD`` registered, with the process-wide registry put back when the test ends."""
    from fluid_build.observability import secret_redactor as redactor

    monkeypatch.setattr(redactor, "_known_secret_set", set(redactor._known_secret_set))
    monkeypatch.setattr(redactor, "_known_secrets", tuple(redactor._known_secrets))
    assert redactor.register_secret(HELD)


def test_doctor_json_masks_the_error_of_a_run_secrets_file(held, tmp_path, monkeypatch, capsys):
    from fluid_build.cli import main
    from fluid_build.secrets import handoff
    from fluid_build.secrets.errors import SecretError

    def refuse(_path):
        raise SecretError(what="refused", why=f"the file holds {HELD}", fix="f", doc="d")

    monkeypatch.setenv(handoff.RUN_SECRETS_ENV, str(tmp_path / "run-secrets.json"))
    monkeypatch.setattr(handoff, "_read_run_file", refuse)

    main(["doctor", "--json"])

    out = capsys.readouterr().out
    assert HELD not in out, out
    document = json.loads(out)
    assert document["secrets"]["run_secrets_file"]["ok"] is False
    assert "REDACTED" in document["secrets"]["run_secrets_file"]["error"]


def test_doctor_json_masks_the_error_of_a_store(held, monkeypatch, capsys):
    from fluid_build.cli import main
    from fluid_build.secrets import status

    real = status.secrets_status

    def with_a_store_error():
        document = real()
        document["vault"] = {"configured": True, "error": f"the store answered {HELD}"}
        return document

    monkeypatch.setattr(status, "secrets_status", with_a_store_error)

    main(["doctor", "--json"])

    out = capsys.readouterr().out
    assert HELD not in out, out
    assert "REDACTED" in json.loads(out)["secrets"]["vault"]["error"]


def test_doctor_json_with_nothing_to_mask_keeps_its_values(monkeypatch, capsys):
    from fluid_build.cli import main

    monkeypatch.setenv("FLUID_SECRET_SCHEMES", "env,openbao")
    for name in ("BAO_ADDR", "VAULT_ADDR", "BAO_TOKEN", "VAULT_TOKEN", "FLUID_RUN_SECRETS_FILE"):
        monkeypatch.delenv(name, raising=False)

    main(["doctor", "--json"])

    secrets = json.loads(capsys.readouterr().out)["secrets"]
    assert secrets["schemes_enabled"] == ["env", "vault"]
    assert secrets["stages_that_resolve"] == ["apply"]
    assert secrets["vault"] == {"configured": False}
    assert secrets["run_secrets_file"] == {"set": False}


def test_a_forge_failure_masks_the_docs_link(held):
    from fluid_build.cli._forge_mode_errors import describe_forge_failure

    error = FluidUserError(
        what="refused", why="w", fix="f", doc=f"https://example.net/docs/{HELD}#section"
    )

    fields = describe_forge_failure(error)

    assert HELD not in json.dumps(fields), fields
    assert "REDACTED" in fields["docs_url"]


def test_a_forge_failure_keeps_a_plain_docs_link():
    from fluid_build.cli._forge_mode_errors import describe_forge_failure

    error = FluidUserError(what="refused", why="w", fix="f", doc="https://example.net/docs/a#b")

    assert describe_forge_failure(error)["docs_url"] == "https://example.net/docs/a#b"


def test_doctor_json_keeps_the_name_of_the_variable_the_vault_token_comes_from(monkeypatch, capsys):
    from fluid_build.cli import main

    monkeypatch.setenv("BAO_ADDR", "http://127.0.0.1:1")
    monkeypatch.setenv("BAO_TOKEN", "s.fake-token-for-the-test-12345")  # pragma: allowlist secret
    monkeypatch.delenv("VAULT_ADDR", raising=False)

    main(["doctor", "--json"])

    out = capsys.readouterr().out
    assert json.loads(out)["secrets"]["vault"]["auth_method"] == "token:BAO_TOKEN"
    assert "s.fake-token-for-the-test-12345" not in out  # pragma: allowlist secret


@pytest.mark.parametrize("value", [f"x-{HELD}", f"X-{HELD}"], ids=["lower case", "upper case"])
def test_doctor_json_masks_a_backend_name_in_every_field_that_quotes_it(
    held, monkeypatch, capsys, value
):
    from fluid_build.cli import main

    monkeypatch.setenv("FLUID_STORE_BACKEND", value)

    main(["doctor", "--json"])

    out = capsys.readouterr().out
    assert HELD not in out and HELD.lower() not in out, out
    backend = json.loads(out)["store_backend"]
    assert "REDACTED" in backend["env"] and "REDACTED" in backend["status"]


def test_doctor_env_json_masks_the_value_of_a_variable(held, monkeypatch, capsys):
    from fluid_build.cli import main

    monkeypatch.setenv("FLUID_OBJECT_STORE_ALLOWLIST", f"s3://user:{HELD}@bucket")

    main(["doctor", "--env", "--json"])

    out = capsys.readouterr().out
    assert HELD not in out, out
    assert json.loads(out)["env"]


def test_doctor_scope_json_masks_the_text_of_a_finding(held, monkeypatch, capsys):
    from types import SimpleNamespace

    from fluid_build.cli import main
    from fluid_build.cli.ops import doctor as ops_doctor

    finding = SimpleNamespace(
        name="engine",
        severity=SimpleNamespace(value="error"),
        detail=f"import failed: {HELD} password=abc12345xyz",  # pragma: allowlist secret
        fix=None,
        doc=None,
    )
    report = SimpleNamespace(
        scope=SimpleNamespace(value="infra"), ok=False, results=[finding], errors=[finding]
    )
    monkeypatch.setattr(ops_doctor, "run_doctor", lambda _scope: report)

    main(["doctor", "--scope", "infra", "--json"])

    out = capsys.readouterr().out
    assert HELD not in out and "abc12345xyz" not in out, out  # pragma: allowlist secret
    assert json.loads(out)["results"][0]["name"] == "engine"


@pytest.mark.parametrize("variable", ["FLUID_STORE_ROOT", "FLUID_STORE_PATH"])
def test_doctor_json_masks_a_password_in_a_url_that_names_the_store(monkeypatch, capsys, variable):
    from fluid_build.cli import main

    password = "Sup3rPassw0rd"  # pragma: allowlist secret
    host = "host.example.net"
    monkeypatch.setenv(
        "FLUID_STORE_BACKEND", "file" if variable == "FLUID_STORE_ROOT" else "sqlite"
    )
    monkeypatch.setenv(variable, f"https://bob:{password}@{host}/store")

    main(["doctor", "--json"])

    out = capsys.readouterr().out
    assert password not in out, out
    assert host in json.loads(out)["store_backend"]["location"]


def test_doctor_json_shows_a_plain_store_path_as_a_path(monkeypatch, capsys, tmp_path):
    from fluid_build.cli import main

    monkeypatch.setenv("FLUID_STORE_BACKEND", "file")
    monkeypatch.setenv("FLUID_STORE_ROOT", str(tmp_path / "store"))

    main(["doctor", "--json"])

    assert json.loads(capsys.readouterr().out)["store_backend"]["location"] == str(
        tmp_path / "store"
    )


def test_doctor_json_masks_a_token_shaped_auth_method(held, monkeypatch, capsys):
    from fluid_build.cli import main
    from fluid_build.secrets import status

    real = status.secrets_status

    def with_a_token_in_the_method():
        document = real()
        document["vault"] = {"configured": True, "auth_method": f"token:{HELD}"}
        return document

    monkeypatch.setattr(status, "secrets_status", with_a_token_in_the_method)

    main(["doctor", "--json"])

    out = capsys.readouterr().out
    assert HELD not in out, out
    assert json.loads(out)["secrets"]["vault"]["auth_method"] == "token:***REDACTED***"


def test_the_fixed_auth_method_names_are_the_ones_the_vault_code_returns(monkeypatch):
    from fluid_build.cli.doctor import _AUTH_METHODS
    from fluid_build.secrets import _vault

    seen = set()
    for env, expected in (
        ("BAO_TOKEN", "token:BAO_TOKEN"),
        ("VAULT_TOKEN", "token:VAULT_TOKEN"),
    ):
        for name in ("BAO_TOKEN", "VAULT_TOKEN", _vault.WRAPPED_TOKEN_ENV, _vault.JWT_ROLE_ENV):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv(env, "x")
        seen.add(_vault.auth_method())
        assert _vault.auth_method() == expected
    monkeypatch.delenv("BAO_TOKEN", raising=False)
    monkeypatch.delenv("VAULT_TOKEN", raising=False)
    monkeypatch.setenv(_vault.WRAPPED_TOKEN_ENV, "x")
    seen.add(_vault.auth_method())
    monkeypatch.delenv(_vault.WRAPPED_TOKEN_ENV)
    monkeypatch.setenv(_vault.JWT_ROLE_ENV, "x")
    seen.add(_vault.auth_method())

    assert seen <= _AUTH_METHODS


def test_doctor_env_json_masks_a_key_value_secret_in_a_value(monkeypatch, capsys):
    from fluid_build.cli import main

    monkeypatch.setenv(
        "FLUID_OBJECT_STORE_ALLOWLIST", "s3://bucket?password=Hunter2value9&x=1"
    )  # pragma: allowlist secret

    main(["doctor", "--env", "--json"])

    out = capsys.readouterr().out
    assert "Hunter2value9" not in out, out  # pragma: allowlist secret
