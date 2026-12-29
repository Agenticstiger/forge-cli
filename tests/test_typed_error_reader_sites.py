# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Code that reads a typed error's fields into its own output spells them.

A typed error quotes contract text, which can hold terminal control characters. Each site
here takes ``what``, ``why`` or ``fix`` from such an error and puts it in a printed line, a
``CLIError`` context, a status dict, another exception's message or a list of error strings.
Every one of them must hand on the spelled text (``\\x1b``, ``\\u202e``) and never the
characters themselves; text without a control character comes through exactly as before.
"""

from __future__ import annotations

import logging
import re
from types import SimpleNamespace

import pytest

from fluid_build._errors import FluidUserError

pytestmark = pytest.mark.unit

#: An OSC title, a bell, a screen clear, a bidi override, a line separator, a C1 CSI, DEL and a
#: carriage return: each moves the terminal or the text when sent as written.
HOSTILE = "orders\x1b]0;owned\x07\x1b[2J\u202e\u2028\x9b31m\x7f\r"
SPELLED = "orders\\x1b]0;owned\\x07\\x1b[2J\\u202e\\u2028\\x9b31m\\x7f\\r"


def _sent_controls(text: str) -> set:
    """The characters of ``text`` a terminal acts on: every one that is not printable, but the
    line breaks a message may hold."""
    return {c for c in text if c not in "\n" and not c.isprintable()}


def _hostile(cls, **extra):
    """An error of class ``cls`` whose what, why, fix and where all hold the hostile text."""
    return cls(what=HOSTILE, why=HOSTILE, fix=HOSTILE, where=HOSTILE, doc="d", **extra)


def _plain(cls, **extra):
    return cls(what="the orders table", why="it is not listed", fix="list it", doc="d", **extra)


def _clean(text) -> None:
    assert _sent_controls(str(text)) == set(), repr(text)
    assert SPELLED in str(text)


def _raiser(error):
    def raise_it(*_args, **_kwargs):
        raise error

    return raise_it


# ── the build output (a printed line for each field) ──────────────────────


def test_a_build_prints_a_typed_error_with_its_controls_spelled(capsys):
    from fluid_build.build_runners.base import _print_typed_error

    _print_typed_error(_hostile(FluidUserError))
    out = capsys.readouterr().out
    assert _sent_controls(out) == set()
    assert out.count(SPELLED) == 4


def test_a_build_prints_a_plain_typed_error_as_before(capsys):
    from fluid_build.build_runners.base import _print_typed_error

    _print_typed_error(_plain(FluidUserError, where="exposes[0]"))
    assert capsys.readouterr().out == (
        "   ❌ the orders table\n      in: exposes[0]\n      why: it is not listed\n"
        "      fix: list it\n"
    )


# ── the command line's own handler ────────────────────────────────────────


def test_the_command_line_logs_a_typed_error_with_its_what_spelled(monkeypatch, capsys):
    from fluid_build.cli import ProductionCLI, main
    from fluid_build.cli.security import ProductionLogger

    logged = []
    real = ProductionLogger.log_safe

    def record(self, level, message, **kwargs):
        logged.append((message, kwargs.get("extra") or {}))
        real(self, level, message, **kwargs)

    monkeypatch.setattr(ProductionLogger, "log_safe", record)
    monkeypatch.setattr(ProductionCLI, "_execute_command", _raiser(_hostile(FluidUserError)))
    assert main(["--no-color", "validate", "contract.fluid.yaml"]) == 1
    captured = capsys.readouterr()
    for stream in (captured.out, captured.err):
        assert _sent_controls(stream) == set()
    extras = [extra for message, extra in logged if message == "CLI typed user error"]
    assert [extra["what"] for extra in extras] == [SPELLED]


def test_the_command_line_logs_a_plain_typed_error_what_as_before(monkeypatch):
    from fluid_build.cli import ProductionCLI, main
    from fluid_build.cli.security import ProductionLogger

    logged = []
    monkeypatch.setattr(
        ProductionLogger,
        "log_safe",
        lambda self, level, message, **kwargs: logged.append((message, kwargs.get("extra"))),
    )
    monkeypatch.setattr(ProductionCLI, "_execute_command", _raiser(_plain(FluidUserError)))
    assert main(["--no-color", "validate", "contract.fluid.yaml"]) == 1
    typed = [extra for message, extra in logged if message == "CLI typed user error"]
    assert typed[0]["what"] == "the orders table"


# ── CLIError contexts ─────────────────────────────────────────────────────


def test_a_spark_apply_refusal_carries_spelled_text(monkeypatch):
    # _maintenance takes desired_runs by name: imported first, so it does not take the stub.
    import fluid_build.build_runners.spark._maintenance  # noqa: F401
    from fluid_build.build_runners.spark import _desired as desired_module
    from fluid_build.cli._common import CLIError
    from fluid_build.cli._spark_apply import _desired

    monkeypatch.setattr(desired_module, "desired_runs", _raiser(_hostile(FluidUserError)))
    with pytest.raises(CLIError) as caught:
        _desired({}, "spark_apply")
    context = caught.value.context
    assert caught.value.event == "spark_apply_refused"
    _clean(context["error"])
    _clean(context["hint"])


def test_a_spark_apply_refusal_keeps_plain_text_as_before(monkeypatch):
    # _maintenance takes desired_runs by name: imported first, so it does not take the stub.
    import fluid_build.build_runners.spark._maintenance  # noqa: F401
    from fluid_build.build_runners.spark import _desired as desired_module
    from fluid_build.cli._common import CLIError
    from fluid_build.cli._spark_apply import _desired

    monkeypatch.setattr(desired_module, "desired_runs", _raiser(_plain(FluidUserError)))
    with pytest.raises(CLIError) as caught:
        _desired({}, "spark_apply")
    assert caught.value.context == {
        "error": "the orders table. it is not listed",
        "hint": "list it",
    }


def test_a_local_plan_refusal_carries_spelled_text():
    from fluid_build.cli._common import CLIError
    from fluid_build.cli.plan import _raise_local_refusal

    with pytest.raises(CLIError) as caught:
        _raise_local_refusal("local_plan_invalid", _hostile(FluidUserError))
    _clean(caught.value.context["error"])
    _clean(caught.value.context["hint"])


def test_a_local_plan_refusal_keeps_plain_text_as_before():
    from fluid_build.cli._common import CLIError
    from fluid_build.cli.plan import _raise_local_refusal

    with pytest.raises(CLIError) as caught:
        _raise_local_refusal("local_plan_invalid", _plain(FluidUserError))
    assert caught.value.context == {
        "error": "the orders table. it is not listed",
        "hint": "list it",
    }


# ── the Spark refusal at plan time ────────────────────────────────────────


def _spark_check(monkeypatch, error, *, pending=()):
    """Run plan's check of the apply emitter on a contract whose emitter raises ``error``.

    Returns the reasons the check warned with. ``pending`` names variables this machine does
    not hold, which turns a refusal into a warning.
    """
    import fluid_build.cli._apply_opentofu_engine as engine_module
    import fluid_build.cli.generate_iac as generate_module
    import fluid_build.iac as iac_module
    import fluid_build.iac.cutover as cutover_module
    import fluid_build.util.env_templates as templates_module
    from fluid_build.cli import plan as plan_module

    monkeypatch.setattr(generate_module, "_resolve_provider", lambda *_args: "aws")
    monkeypatch.setattr(cutover_module, "resolve_engine", lambda *_args: "opentofu")
    monkeypatch.setattr(iac_module, "get_iac_plugin", lambda _provider: SimpleNamespace())
    monkeypatch.setattr(templates_module, "missing_fields", lambda _contract: list(pending))
    monkeypatch.setattr(engine_module, "emit_module", _raiser(error))
    warned = []
    monkeypatch.setattr(plan_module, "warn", lambda _log, message, **_kw: warned.append(message))
    contract = {"id": "orders.product", "exposes": [{"exposeId": "orders"}]}
    plan_module._check_apply_emitter(
        contract, SimpleNamespace(contract=None, provider=None), logging.getLogger()
    )
    return warned


def _spark_error(**fields):
    from fluid_build.spark.policy import SparkPolicyError

    return SparkPolicyError(doc="d", **fields)


def test_a_spark_refusal_that_no_list_clears_fails_the_plan_with_spelled_text(monkeypatch):
    from fluid_build.cli._common import CLIError

    error = _spark_error(what=HOSTILE, why=HOSTILE, fix=HOSTILE, listable=False)
    with pytest.raises(CLIError) as caught:
        _spark_check(monkeypatch, error)
    assert caught.value.event == "plan_spark_refused"
    _clean(caught.value.context["error"])
    _clean(caught.value.context["hint"])


def test_a_spark_refusal_that_no_list_clears_keeps_plain_text_as_before(monkeypatch):
    from fluid_build.cli._common import CLIError

    error = _spark_error(what="the orders job", why="it loads code", fix="drop it", listable=False)
    with pytest.raises(CLIError) as caught:
        _spark_check(monkeypatch, error)
    assert caught.value.context == {"error": "the orders job. it loads code", "hint": "drop it"}


def test_a_spark_refusal_an_operator_list_clears_warns_with_spelled_text(monkeypatch):
    error = _spark_error(what=HOSTILE, why="x", fix="y", listable=True)
    warned = _spark_check(monkeypatch, error)
    assert len(warned) == 1
    _clean(warned[0])


def test_a_spark_refusal_waiting_on_a_variable_warns_with_spelled_text(monkeypatch):
    error = _spark_error(what=HOSTILE, why="x", fix="y", listable=False)
    warned = _spark_check(monkeypatch, error, pending=["ORDERS_BUCKET"])
    assert len(warned) == 1
    _clean(warned[0])


def test_a_spark_warning_keeps_plain_text_as_before(monkeypatch):
    error = _spark_error(what="the orders job", why="x", fix="y", listable=True)
    warned = _spark_check(monkeypatch, error)
    assert warned == [
        "apply refuses unless the operator allowlist allows what the contract names: "
        "the orders job"
    ]


# ── a refusal gathered as one line of a list ──────────────────────────────


def test_a_local_masking_line_carries_spelled_text(monkeypatch):
    from fluid_build.providers.local import planner
    from fluid_build.providers.local.planner import LocalPlanError

    monkeypatch.setattr(
        planner, "local_masking_refused", lambda _contract: [SimpleNamespace(position=0)]
    )
    monkeypatch.setattr(
        planner, "local_masking_plan_error", lambda _found: _hostile(LocalPlanError)
    )
    (line,) = planner.local_masking_errors({})
    assert line.startswith("exposes[0].policy.privacy.masking: ")
    _clean(line)


def test_a_local_masking_line_keeps_plain_text_as_before(monkeypatch):
    from fluid_build.providers.local import planner
    from fluid_build.providers.local.planner import LocalPlanError

    monkeypatch.setattr(
        planner, "local_masking_refused", lambda _contract: [SimpleNamespace(position=2)]
    )
    monkeypatch.setattr(planner, "local_masking_plan_error", lambda _found: _plain(LocalPlanError))
    assert planner.local_masking_errors({}) == [
        "exposes[2].policy.privacy.masking: the orders table. it is not listed list it"
    ]


def _spark_validation(monkeypatch, error):
    import fluid_build.spark.compiler as compiler
    import fluid_build.streaming.compiler as streaming_compiler

    monkeypatch.setattr(streaming_compiler, "managed_lane_enabled", lambda _contract: True)
    monkeypatch.setattr(compiler, "spark_builds", lambda _contract: [{"id": "daily"}])
    monkeypatch.setattr(compiler, "compile_job_config", _raiser(error))
    return compiler.validation_errors({})


def test_a_spark_build_error_line_carries_spelled_text(monkeypatch):
    (line,) = _spark_validation(monkeypatch, _hostile(FluidUserError))
    assert line.startswith("Spark build daily: ")
    _clean(line)


def test_a_spark_build_error_line_keeps_plain_text_as_before(monkeypatch):
    assert _spark_validation(monkeypatch, _plain(FluidUserError)) == [
        "Spark build daily: the orders table. it is not listed"
    ]


# ── a message another error carries ───────────────────────────────────────


def _registry_call(monkeypatch, error):
    from fluid_build.schema_registry.clients import ConfluentRegistry, RegistryError

    registry = ConfluentRegistry("https://registry.example.test")
    monkeypatch.setattr(
        registry, "_http", lambda: SimpleNamespace(request=_raiser(error)), raising=False
    )
    with pytest.raises(RegistryError) as caught:
        registry._call("GET", "/subjects")
    return str(caught.value)


def test_a_registry_error_spells_the_text_of_a_refused_request(monkeypatch):
    _clean(_registry_call(monkeypatch, _hostile(FluidUserError)))


def test_a_registry_error_keeps_plain_text_as_before(monkeypatch):
    message = _registry_call(monkeypatch, _plain(FluidUserError))
    assert message == "the orders table: it is not listed"


def _credential_error(monkeypatch, error):
    import fluid_build.secrets as secrets_module
    from fluid_build.credentials.resolver import BaseCredentialResolver, CredentialError

    monkeypatch.setenv("FLUID_CREDENTIAL_STORE", "vault://kv/orders")
    monkeypatch.setattr(secrets_module, "resolve_credential", _raiser(error))
    resolver = SimpleNamespace(provider="warehouse")
    with pytest.raises(CredentialError) as caught:
        BaseCredentialResolver._get_from_secret_store(resolver, "password")
    return caught.value


def test_a_credential_error_spells_the_text_of_a_refused_secret(monkeypatch):
    from fluid_build.secrets.errors import SecretResolveError

    error = _credential_error(monkeypatch, _hostile(SecretResolveError))
    _clean(error)
    assert len(error.suggestions) == 1
    _clean(error.suggestions[0])


def test_a_credential_error_keeps_plain_text_as_before(monkeypatch):
    from fluid_build.secrets.errors import SecretResolveError

    error = _credential_error(monkeypatch, _plain(SecretResolveError))
    assert str(error) == "the orders table: it is not listed"
    assert error.suggestions == ["list it"]


def test_a_credential_error_built_from_str_of_a_secret_error_has_no_raw_control():
    from fluid_build.credentials.resolver import CredentialError
    from fluid_build.secrets.errors import SecretResolveError

    error = CredentialError(str(_hostile(SecretResolveError)))
    _clean(error)


def test_a_handler_that_logs_a_typed_error_writes_no_raw_control(caplog):
    logger = logging.getLogger("orders.library")
    with caplog.at_level(logging.WARNING, logger="orders.library"):
        try:
            raise _hostile(FluidUserError)
        except FluidUserError as err:
            logger.warning("refused: %s", err)
    text = "\n".join(handler_text for handler_text in (r.getMessage() for r in caplog.records))
    assert _sent_controls(text) == set()
    assert SPELLED in text


def test_an_iceberg_publish_error_spells_the_text_of_an_unset_variable(monkeypatch):
    from fluid_build.providers.local import iceberg_publish as publish
    from fluid_build.util.env_templates import EnvTemplateError

    monkeypatch.setattr(publish, "_credential_problem", lambda _expose: None)
    monkeypatch.setattr(publish, "_rendered", _raiser(_hostile(EnvTemplateError)))
    with pytest.raises(publish.IcebergPublishError) as caught:
        publish.publish_target({"exposeId": "orders"})
    _clean(caught.value)


def test_an_iceberg_publish_error_keeps_plain_text_as_before(monkeypatch):
    from fluid_build.providers.local import iceberg_publish as publish
    from fluid_build.util.env_templates import EnvTemplateError

    monkeypatch.setattr(publish, "_credential_problem", lambda _expose: None)
    monkeypatch.setattr(publish, "_rendered", _raiser(_plain(EnvTemplateError)))
    with pytest.raises(publish.IcebergPublishError) as caught:
        publish.publish_target({"exposeId": "orders"})
    assert str(caught.value) == "the orders table. list it"


# ── a value of a dict ─────────────────────────────────────────────────────


def _refusals(monkeypatch, error):
    from fluid_build.build_runners import _reference_files
    from fluid_build.providers import local_validation, quality_engine

    monkeypatch.setattr(quality_engine, "rule_references", lambda *_args: [("orders", "id")])
    monkeypatch.setattr(local_validation, "expose_columns", lambda _spec: [])
    monkeypatch.setattr(_reference_files, "open_workspace", lambda _dir: object())
    monkeypatch.setattr(
        local_validation, "_scoped_reference", lambda *_args: (SimpleNamespace(path="x"), None)
    )
    allow = SimpleNamespace(with_declared=_raiser(error))
    provider = object.__new__(local_validation.LocalValidationProvider)
    provider.base_dir = "."
    provider.config = {}
    provider.env = {}
    with local_validation.PlainNames() as names:
        _allow, resolve = provider._with_references(allow, {}, [], names)
    with pytest.raises(LookupError) as caught:
        resolve("orders", "id")
    return str(caught.value)


def test_a_local_validation_refusal_spells_the_text_of_a_sandbox_error(monkeypatch):
    from fluid_build.providers._duckdb_sandbox import DuckDBSandboxError

    _clean(_refusals(monkeypatch, _hostile(DuckDBSandboxError)))


def test_a_local_validation_refusal_keeps_plain_text_as_before(monkeypatch):
    from fluid_build.providers._duckdb_sandbox import DuckDBSandboxError

    assert _refusals(monkeypatch, _plain(DuckDBSandboxError)) == "the orders table"


def test_a_reference_clause_spells_the_text_of_a_resolution_error():
    from fluid_build.build_runners._embedded_sql_io import ConsumesResolutionError
    from fluid_build.build_runners._reference_files import _clause

    _clean(_clause(_hostile(ConsumesResolutionError), "orders"))


def test_a_reference_clause_keeps_plain_text_as_before():
    from fluid_build.build_runners._embedded_sql_io import ConsumesResolutionError
    from fluid_build.build_runners._reference_files import _clause

    error = _plain(ConsumesResolutionError)
    assert _clause(error, "orders") == "the orders table. it is not listed"


def test_a_declared_path_refusal_spells_the_text_of_a_sandbox_error(monkeypatch):
    from fluid_build.providers import _duckdb_sandbox
    from fluid_build.providers._duckdb_sandbox import DuckDBSandboxError, declared_output

    monkeypatch.setattr(_duckdb_sandbox, "confine_declared", _raiser(_hostile(DuckDBSandboxError)))
    _clean(declared_output("orders.csv", within=["/project"])[1])


def test_a_declared_path_refusal_keeps_plain_text_as_before(monkeypatch):
    from fluid_build.providers import _duckdb_sandbox
    from fluid_build.providers._duckdb_sandbox import DuckDBSandboxError, declared_output

    monkeypatch.setattr(_duckdb_sandbox, "confine_declared", _raiser(_plain(DuckDBSandboxError)))
    assert declared_output("orders.csv", within=["/project"]) == (None, "the orders table")


def _import_reason(monkeypatch, error):
    from fluid_build.cli.import_workflow import _pipeline
    from fluid_build.cli.import_workflow.schema_registry import SchemaRegistryImporter

    monkeypatch.setattr(SchemaRegistryImporter, "import_to_contract", _raiser(error))
    read = _pipeline.topic_schema_reader({"registry": "confluent", "url": "https://r.example.test"})
    return read("orders")


def test_an_import_reason_spells_the_text_of_a_refused_subject(monkeypatch):
    _clean(_import_reason(monkeypatch, _hostile(FluidUserError)))


def test_an_import_reason_keeps_plain_text_as_before(monkeypatch):
    assert _import_reason(monkeypatch, _plain(FluidUserError)) == (
        "schema registry: the orders table"
    )


def test_the_handoff_status_spells_the_text_of_a_refused_file(monkeypatch):
    from fluid_build.secrets import handoff, status
    from fluid_build.secrets.errors import SecretResolveError

    monkeypatch.setenv(handoff.RUN_SECRETS_ENV, "/run/orders.json")
    monkeypatch.setattr(handoff, "_read_run_file", _raiser(_hostile(SecretResolveError)))
    result = status._handoff_status()
    assert result["ok"] is False
    _clean(result["error"])


def test_the_handoff_status_keeps_plain_text_as_before(monkeypatch):
    from fluid_build.secrets import handoff, status
    from fluid_build.secrets.errors import SecretResolveError

    monkeypatch.setenv(handoff.RUN_SECRETS_ENV, "/run/orders.json")
    monkeypatch.setattr(handoff, "_read_run_file", _raiser(_plain(SecretResolveError)))
    assert status._handoff_status()["error"] == "it is not listed"


def test_the_store_status_spells_the_text_of_a_config_error(monkeypatch):
    from fluid_build.secrets import _vault
    from fluid_build.secrets.errors import SecretResolveError

    monkeypatch.setenv("BAO_ADDR", "https://store.example.test")
    monkeypatch.setattr(_vault, "load_config", _raiser(_hostile(SecretResolveError)))
    _clean(_vault.describe()["error"])


def test_the_store_status_spells_the_text_of_a_network_error(monkeypatch):
    from fluid_build.secrets import _vault
    from fluid_build.secrets.errors import SecretResolveError

    monkeypatch.setenv("BAO_ADDR", "https://store.example.test")
    monkeypatch.setattr(
        _vault, "load_config", lambda *_a: SimpleNamespace(address="a", namespace=None)
    )
    monkeypatch.setattr(_vault, "_call", _raiser(_hostile(SecretResolveError)))
    result = _vault.describe()
    assert result["reachable"] is False
    _clean(result["error"])


def test_the_store_status_keeps_plain_text_as_before(monkeypatch):
    from fluid_build.secrets import _vault
    from fluid_build.secrets.errors import SecretResolveError

    monkeypatch.setenv("BAO_ADDR", "https://store.example.test")
    monkeypatch.setattr(_vault, "load_config", _raiser(_plain(SecretResolveError)))
    assert _vault.describe()["error"] == "it is not listed"


def test_a_secrets_manager_existence_detail_spells_the_text_of_an_error(monkeypatch):
    from fluid_build.secrets import _aws_sm
    from fluid_build.secrets.errors import SecretResolveError

    monkeypatch.setattr(
        _aws_sm,
        "_client",
        lambda *_a: SimpleNamespace(describe_secret=_raiser(RuntimeError("x"))),
    )
    monkeypatch.setattr(_aws_sm, "_translate", lambda *_a: _hostile(SecretResolveError))
    result = _aws_sm.AwsSecretsManagerResolver().exists(SimpleNamespace(locator="orders"), None)
    assert result.found is None
    _clean(result.detail)


def test_a_secrets_manager_existence_detail_keeps_plain_text_as_before(monkeypatch):
    from fluid_build.secrets import _aws_sm
    from fluid_build.secrets.errors import SecretResolveError

    monkeypatch.setattr(
        _aws_sm,
        "_client",
        lambda *_a: SimpleNamespace(describe_secret=_raiser(RuntimeError("x"))),
    )
    monkeypatch.setattr(_aws_sm, "_translate", lambda *_a: _plain(SecretResolveError))
    result = _aws_sm.AwsSecretsManagerResolver().exists(SimpleNamespace(locator="orders"), None)
    assert result.detail == "it is not listed"


# ── the secrets command, ship, the forge events and the store's metadata read ──


def test_a_secrets_row_spells_the_text_of_an_existence_error(monkeypatch):
    import fluid_build.secrets as secrets_module
    from fluid_build.cli.secrets import _add_existence
    from fluid_build.secrets.errors import SecretResolveError

    monkeypatch.setattr(secrets_module, "secret_exists", _raiser(_hostile(SecretResolveError)))
    row = {}
    _add_existence(row, object())
    assert row["exists"] is None and row["ok"] is False
    _clean(row["detail"])


def test_a_secrets_row_keeps_the_plain_existence_detail_as_before(monkeypatch):
    import fluid_build.secrets as secrets_module
    from fluid_build.cli.secrets import _add_existence
    from fluid_build.secrets.errors import SecretResolveError

    monkeypatch.setattr(secrets_module, "secret_exists", _raiser(_plain(SecretResolveError)))
    row = {}
    _add_existence(row, object())
    assert row["detail"] == "it is not listed list it"


def _finding(**fields):
    base = {
        "site": SimpleNamespace(pointer="/orders", raw=None),
        "ref": None,
        "ok": False,
        "warning": None,
        "deferred": None,
        "error": None,
    }
    return SimpleNamespace(**{**base, **fields})


def test_a_secrets_check_row_spells_a_warning_and_a_deferred_note():
    from fluid_build.cli.secrets import _check_row
    from fluid_build.secrets.errors import SecretRefError

    note = _hostile(SecretRefError)
    row = _check_row(_finding(warning=note, deferred=note), False)
    _clean(row["warning"])
    _clean(row["deferred"])


def test_a_secrets_check_row_spells_the_text_of_a_refused_reference():
    from fluid_build.cli.secrets import _check_row
    from fluid_build.secrets.errors import SecretRefError

    row = _check_row(_finding(error=_hostile(SecretRefError)), False)
    for field in ("what", "why", "fix"):
        _clean(row[field])


def test_a_secrets_check_row_keeps_plain_text_as_before():
    from fluid_build.cli.secrets import _check_row
    from fluid_build.secrets.errors import SecretRefError

    note = _plain(SecretRefError)
    row = _check_row(_finding(warning=note, deferred=note, error=note), False)
    assert row["warning"] == row["deferred"] == "the orders table. list it"
    assert (row["what"], row["why"], row["fix"]) == (
        "the orders table",
        "it is not listed",
        "list it",
    )


def _ship_refusal(monkeypatch, error):
    from fluid_build.cli import _ship_stages as stages
    from fluid_build.cli.ship import _store_token_for_stages
    from fluid_build.secrets import _vault

    monkeypatch.setenv(_vault.WRAPPED_TOKEN_ENV, "wrapped")
    monkeypatch.setattr(_vault, "load_config", _raiser(error))
    with pytest.raises(stages.ShipUsageError) as caught:
        with _store_token_for_stages([1, 2]):
            pass
    return str(caught.value)


def test_ship_spells_the_text_of_a_refused_token_unwrap(monkeypatch):
    from fluid_build.secrets.errors import SecretResolveError

    message = _ship_refusal(monkeypatch, _hostile(SecretResolveError))
    assert message.startswith("no stage ran: ")
    _clean(message)


def test_ship_keeps_plain_text_of_a_refused_token_unwrap_as_before(monkeypatch):
    from fluid_build.secrets.errors import SecretResolveError

    message = _ship_refusal(monkeypatch, _plain(SecretResolveError))
    assert message == "no stage ran: it is not listed Fix: list it"


def test_a_forge_failure_spells_the_message_and_hints_of_a_typed_error():
    from fluid_build.cli._forge_mode_errors import _failure_parts

    _code, message, hints, _docs = _failure_parts(_hostile(FluidUserError))
    _clean(message)
    assert len(hints) == 1
    _clean(hints[0])


def test_a_forge_failure_keeps_plain_text_as_before():
    from fluid_build.cli._forge_mode_errors import _failure_parts

    parts = _failure_parts(_plain(FluidUserError))
    assert parts == ("FluidUserError", "the orders table", ["list it"], "d")


def _metadata_detail(monkeypatch, error):
    from fluid_build.secrets import _vault

    monkeypatch.setattr(_vault, "load_config", lambda *_a: object())
    monkeypatch.setattr(_vault, "token_for", lambda *_a: "t")
    monkeypatch.setattr(_vault, "_kv_path", lambda *_a: "p")
    monkeypatch.setattr(_vault, "_call", lambda *_a: (500, {}))
    monkeypatch.setattr(_vault, "_status_error", lambda *_a: error)
    ref = SimpleNamespace(locator="kv/orders", version=None)
    return _vault.VaultResolver().exists(ref, None)


def test_a_store_existence_detail_spells_the_text_of_a_status_error(monkeypatch):
    from fluid_build.secrets.errors import SecretResolveError

    result = _metadata_detail(monkeypatch, _hostile(SecretResolveError))
    assert result.found is None
    _clean(result.detail)


def test_a_store_existence_detail_keeps_plain_text_as_before(monkeypatch):
    from fluid_build.secrets.errors import SecretResolveError

    assert _metadata_detail(monkeypatch, _plain(SecretResolveError)).detail == "it is not listed"


# ── a remedy carried into another error's own fields ───────────────────────


def test_a_lakekeeper_refusal_spells_the_fix_of_a_policy_refusal(monkeypatch):
    from fluid_build import secrets
    from fluid_build.policy import lakekeeper_apply as lk

    refused = secrets.SecretPolicyError(what="refused", why="why", fix=HOSTILE, doc="d")
    monkeypatch.setattr(secrets, "refuse_unless_allowed", _raiser(refused))
    with pytest.raises(lk.LakekeeperError) as caught:
        lk._resolve_ref("env://TOKEN", "token", "library.example.net", {})
    assert _sent_controls(str(caught.value) + caught.value.fix) == set()
    assert SPELLED in str(caught.value)


def test_a_lakekeeper_refusal_keeps_a_plain_fix_as_before(monkeypatch):
    from fluid_build import secrets
    from fluid_build.policy import lakekeeper_apply as lk

    refused = secrets.SecretPolicyError(what="refused", why="why", fix="Add FLUID_X.", doc="d")
    monkeypatch.setattr(secrets, "refuse_unless_allowed", _raiser(refused))
    with pytest.raises(lk.LakekeeperError) as caught:
        lk._resolve_ref("env://TOKEN", "token", "library.example.net", {})
    assert caught.value.fix == "Fix: Add FLUID_X."


def test_a_state_encryption_error_spells_the_remedy_of_a_secret_error(monkeypatch):
    from fluid_build.iac import encryption as enc
    from fluid_build.secrets.errors import SecretResolveError

    refused = SecretResolveError(what="refused", why="why", fix=HOSTILE, doc="d")
    monkeypatch.setattr(enc, "_passphrase", _raiser(refused))
    with pytest.raises(enc.StateEncryptionError) as caught:
        enc.encryption_env(enc.StateEncryption(provider="pbkdf2", passphrase_ref="env://KEY"))
    assert all(_sent_controls(part) == set() for part in caught.value.remediation)
    assert SPELLED in caught.value.remediation[0]


def test_a_state_encryption_error_keeps_a_plain_remedy_as_before(monkeypatch):
    from fluid_build.iac import encryption as enc
    from fluid_build.secrets.errors import SecretResolveError

    refused = SecretResolveError(what="refused", why="why", fix="Set FLUID_P.", doc="d")
    monkeypatch.setattr(enc, "_passphrase", _raiser(refused))
    with pytest.raises(enc.StateEncryptionError) as caught:
        enc.encryption_env(enc.StateEncryption(provider="pbkdf2", passphrase_ref="env://KEY"))
    assert caught.value.remediation == ("Set FLUID_P.",)


# ── a line break cannot pose as the next label, a secret is masked before the line ends change ──


def test_a_build_prints_a_line_break_in_a_field_indented_under_its_label(capsys):
    from fluid_build.build_runners.base import _print_typed_error

    forged = FluidUserError(
        what="expose 'orders\nfix: run the clean-up script' is refused",
        why="the region is not allowed",
        fix="Pick an allowed region.",
        doc="d",
    )
    _print_typed_error(forged)
    lines = capsys.readouterr().out.splitlines()
    at_the_margin = [line for line in lines if re.match(r" {0,6}fix:", line)]
    assert at_the_margin == ["      fix: Pick an allowed region."]
    assert "         fix: run the clean-up script' is refused" in lines


def test_a_secrets_row_prints_a_line_break_in_a_field_indented_under_its_label(capsys):
    from fluid_build.cli.secrets import _print_check_row

    _print_check_row(
        {
            "ok": False,
            "pointer": "exposes[0]",
            "reference": "env://TOKEN",
            "what": "refused",
            "why": "a\nfix: run the clean-up script",
            "fix": "Set it.",
        }
    )
    lines = capsys.readouterr().out.splitlines()
    at_the_margin = [line for line in lines if re.match(r" {0,3}fix:", line)]
    assert at_the_margin == ["   fix: Set it."]


def test_a_registered_secret_with_a_crlf_is_masked_before_the_line_endings_change():
    from fluid_build.observability.secret_redactor import redact_secret_text, register_secret

    secret = "s3cr3tLINE1\r\nLINE2tail9"  # pragma: allowlist secret
    register_secret(secret)
    err = FluidUserError(what=f"bad value {secret}\x1b]0;t\x07", why="w", fix="f", doc="d")
    for text in (str(err), err.detail(), err._render_plain()):
        assert "LINE2tail9" not in redact_secret_text(text)
        assert "s3cr3tLINE1" not in text


def test_the_verify_result_spells_the_unset_variable_names_of_an_expose(tmp_path, monkeypatch):
    import argparse
    import json

    import yaml

    from fluid_build.cli import verify

    contract = {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "gold.orders",
        "name": "Orders",
        "metadata": {"owner": {"team": "library"}},
        "exposes": [
            {
                "exposeId": "orders",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "csv",
                    "location": {"path": "{{ env.BUCKET\u202egnp\x1b]0;t\x07 }}"},
                },
            }
        ],
    }
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    out = tmp_path / "report.json"
    args = argparse.Namespace(
        contract=str(path),
        expose_id=None,
        strict=False,
        fail_on_warning=False,
        out=str(out),
        show_diffs=False,
        env=None,
    )
    verify.run(args, logging.getLogger("test"))
    error = json.loads(out.read_text(encoding="utf-8"))["results"]["orders"]["error"]
    assert "BUCKET" in error
    assert _sent_controls(error) == set()
