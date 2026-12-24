# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Text built from a child process or a record is masked where it leaves.

The state-migration messages, the Singer stderr logs, the deployment record, the audit event
and the log line of a generated scheduler task carry no registered value, ``key=value`` secret
or URL password. The raw attributes a library caller reads (``TofuResult.stderr``) stay as they
are; only the text that is raised, written or sent is masked.
"""

from __future__ import annotations

import ast
import json
import os
import stat
import sys
import textwrap

import pytest

pytestmark = pytest.mark.unit

#: A value the registry masks by what it is, not by the key it follows.
HELD = "held_value_k7Qx2m"  # pragma: allowlist secret
KEYED = "password=Hunter2value9"  # pragma: allowlist secret
URLED = "postgres://svc:Hunter2value9@db.example.net/app"  # pragma: allowlist secret
LEAKY = f"refused {HELD} {KEYED} at {URLED}"


def _assert_masked(text: str) -> None:
    assert HELD not in text, text
    assert "Hunter2value9" not in text, text


@pytest.fixture
def held(monkeypatch):
    """``HELD`` registered, with the process-wide registry put back when the test ends."""
    from fluid_build.observability import secret_redactor as redactor

    monkeypatch.setattr(redactor, "_known_secret_set", set(redactor._known_secret_set))
    monkeypatch.setattr(redactor, "_known_secrets", tuple(redactor._known_secrets))
    assert redactor.register_secret(HELD)


# -- state migration ---------------------------------------------------------------------


def test_state_pull_error_message_is_masked(held, monkeypatch):
    from fluid_build.iac import state_migration
    from fluid_build.iac.runner import TofuResult

    raw = TofuResult(command="state", returncode=1, stdout="", stderr=LEAKY)
    monkeypatch.setattr(state_migration.runner, "tofu_state_pull", lambda *a, **k: raw)

    with pytest.raises(state_migration.StateMigrationError) as caught:
        state_migration.read_state(__import__("pathlib").Path("."), {})

    _assert_masked(str(caught.value))
    assert "refused" in str(caught.value)
    assert HELD in raw.stderr, "the result keeps its raw stderr"


def test_tail_masks_and_keeps_clean_text():
    from fluid_build.iac.state_migration import _tail

    _assert_masked(_tail(f"init failed {KEYED} {URLED}"))
    assert _tail("  plain failure text\n") == "plain failure text"
    assert _tail("x" * 700) == "x" * 600


# -- Singer logs -------------------------------------------------------------------------


def _stub(tmp_path, body):
    script = tmp_path / "stub_singer"
    script.write_text(f"#!{sys.executable}\n" + textwrap.dedent(body))
    script.chmod(0o755)
    return str(script)


def _mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def test_tap_discover_stderr_log_is_masked_and_private(held, tmp_path):
    from fluid_build.build_runners.meltano import runner

    binary = _stub(
        tmp_path,
        f"""
        import sys
        sys.stderr.write({LEAKY!r})
        sys.exit(3)
        """,
    )
    workdir = tmp_path / "work"
    workdir.mkdir()
    stale = workdir / "tap_discover_stderr.log"
    stale.write_text("old")
    stale.chmod(0o644)

    assert runner.discover_tap_catalog(binary, config={}, workdir=workdir) is None

    text = stale.read_text()
    _assert_masked(text)
    assert "refused" in text
    assert _mode(stale) == 0o600


def test_target_stderr_log_is_masked_and_private(held, tmp_path):
    from fluid_build.build_runners.meltano import runner

    binary = _stub(
        tmp_path,
        f"""
        import sys
        sys.stdin.read()
        sys.stderr.write({LEAKY!r})
        sys.exit(2)
        """,
    )
    workdir = tmp_path / "work"

    result = runner.invoke_target(
        binary, config={}, schemas={}, records={}, state=None, workdir=workdir
    )

    assert result["exit_code"] == 2
    assert HELD in result["stderr"], "the returned stderr is the child's own"
    log = workdir / "target_stderr.log"
    _assert_masked(log.read_text())
    assert "refused" in log.read_text()
    assert _mode(log) == 0o600


# -- deployment --------------------------------------------------------------------------


def test_deployment_result_and_record_mask_the_error(held, tmp_path, monkeypatch):
    from fluid_build.forge.core import deployment as dep

    deployer = dep.ProjectDeployer(tmp_path)

    def refuse():
        raise RuntimeError(LEAKY)

    monkeypatch.setattr(deployer, "_prepare_deployment_package", refuse)

    result = deployer.deploy(dep.DeploymentConfig(target=dep.DeploymentTarget.LOCAL))

    _assert_masked(result.error)
    assert "refused" in result.error
    _assert_masked(" ".join(result.logs))
    record = (deployer.deployment_dir / f"{result.deployment_id}.json").read_text()
    _assert_masked(record)
    assert json.loads(record)["deployment_id"] == result.deployment_id


def test_deployment_clean_error_is_unchanged(tmp_path):
    from fluid_build.forge.core import deployment as dep

    result = dep.DeploymentResult(
        status=dep.DeploymentStatus.FAILED,
        deployment_id="d-1",
        target=dep.DeploymentTarget.LOCAL,
        error="Failed to install dependencies: no matching distribution",
        logs=["Copied project to /tmp/x"],
    )

    assert result.error == "Failed to install dependencies: no matching distribution"
    assert result.logs == ["Copied project to /tmp/x"]


# -- scheduler task log lines ------------------------------------------------------------


def _task():
    return {
        "taskId": "t1",
        "type": "provider_action",
        "action": "custom.vendor.run",
        "params": {"api_key": f"{HELD}", "dsn": URLED, "mode": "full"},
    }


@pytest.mark.parametrize("params", [_task()["params"], {"dataset_id": "beds", "token": HELD}])
@pytest.mark.parametrize(
    ("provider", "config"),
    [
        ("aws", {"region": "eu-west-1"}),
        ("gcp", {"project": "garden-dev", "region": "europe-west1"}),
        ("snowflake", {"account": "garden", "database": "BEDS", "warehouse": "WH"}),
    ],
)
@pytest.mark.parametrize("engine", ["dagster", "prefect"])
def test_no_log_call_of_a_generated_file_holds_a_parameter_value(engine, provider, config, params):
    """A task that runs reads its values from the file; the run log never gets one."""
    from fluid_build.schedulers import get_scheduler

    tasks = [{**_task(), "params": params}]
    if provider == "gcp" and "dataset_id" in params:
        tasks[0]["action"] = "gcp.bigquery.create_dataset"
    contract = {"id": "garden.beds", "name": "Beds", "orchestration": {"tasks": tasks}}
    [code] = (
        get_scheduler(engine)
        .generate(contract, provider=provider, provider_config={**config, "allow_unmapped": True})
        .values()
    )

    logged = [
        ast.unparse(node)
        for node in ast.walk(ast.parse(code))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in ("debug", "info", "warning", "error", "exception")
    ]
    assert logged
    assert not [call for call in logged if HELD in call or "Hunter2value9" in call]


@pytest.mark.parametrize(
    ("engine", "action", "params"),
    [
        (engine, action, params)
        for action, params in (
            ("snowflake.sql.execute", {"sql": f"ALTER USER beds SET PASSWORD = '{HELD}'"}),
            ("gcp.bigquery.run_query", {"query": f"SELECT '{HELD}'"}),
            ("aws.athena.query", {"query": f"SELECT '{HELD}'", "output_location": "s3://beds/"}),
            ("aws.lambda.invoke", {"function": "water", "payload": {"key": HELD}}),
            ("aws.redshift.execute_sql", {"sql": HELD, "cluster": "beds", "database": "beds"}),
        )
        for engine in ("dagster", "prefect")
        if (engine, action) != ("dagster", "aws.redshift.execute_sql")
    ],
)
def test_a_failed_call_of_a_generated_file_prints_no_parameter_value(engine, action, params):
    """A run log shows the statement that failed as the file has it, so a value stands only in a
    statement that cannot fail."""
    from fluid_build.schedulers import get_scheduler

    provider = action.split(".")[0]
    config = {"region": "eu-west-1", "project": "garden-dev", "account": "garden"}
    config.update({"database": "BEDS", "warehouse": "WH"})
    task = {"taskId": "t1", "type": "provider_action", "action": action, "params": params}
    contract = {"id": "garden.beds", "name": "Beds", "orchestration": {"tasks": [task]}}
    [code] = (
        get_scheduler(engine).generate(contract, provider=provider, provider_config=config).values()
    )

    holding = [
        node
        for node in ast.walk(ast.parse(code))
        if isinstance(node, ast.stmt) and not hasattr(node, "body") and HELD in ast.unparse(node)
    ]
    assert holding
    for node in holding:
        assert isinstance(node, ast.Assign), ast.unparse(node)
        value = node.value
        if isinstance(value, ast.Call) and ast.unparse(value.func) == "json.loads":
            (value,) = value.args  # forge wrote this text as JSON
        assert isinstance(value, ast.Constant), ast.unparse(node)


# -- audit trail -------------------------------------------------------------------------


def test_audit_event_file_store_copy_and_webhook_copy_are_masked(held, tmp_path, monkeypatch):
    from fluid_build.copilot.store import audit_trail

    seen = {}
    monkeypatch.setattr(audit_trail, "_route_to_store", lambda e, d, n: seen.setdefault("s", d))
    monkeypatch.setattr(audit_trail, "_maybe_forward_to_webhook", lambda d: seen.setdefault("w", d))

    path = audit_trail.write_audit_event(
        "tool_call",
        payload={
            "run_id": "run-77",
            "error": LEAKY,
            "args": {"note": KEYED},
            "calls": 3,
        },
        root=tmp_path,
        mirror_to_store=True,
    )

    written = path.read_text()
    _assert_masked(written)
    _assert_masked(json.dumps(seen, default=str))
    doc = json.loads(written)
    assert doc["event"] == "tool_call"
    assert doc["payload"]["run_id"] == "run-77"
    assert doc["payload"]["calls"] == 3
    assert "refused" in doc["payload"]["error"]
    assert set(seen) == {"s", "w"}
