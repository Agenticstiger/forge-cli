# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid plan`` refuses what ``fluid apply`` refuses in the OpenTofu emitter.

``apply`` builds the OpenTofu module from the contract and stops, before any ``tofu`` call, on
a binding the emitter will not turn into a resource. ``plan`` used to write a plan.json for
such a contract. The gate in ``cli/plan.py`` builds the same module in memory, offline, and
fails the plan with the error ``apply`` raises. A refusal that depends on the environment
(``DATABRICKS_WAREHOUSE_ID``, an operator allowlist, a ``{{ env.X }}`` the plan cannot read)
is a warning, because the plan and the apply may run with different variables.
"""

from __future__ import annotations

import argparse
import copy
import logging
import re
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest
import yaml

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli import plan as plan_cli
from fluid_build.cli._common import CLIError
from fluid_build.testing.cli import run_fluid

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[2]
LOG = logging.getLogger("test_plan_emitter_refusals")

sys.path.insert(0, str(REPO / "tests" / "iac"))
import test_iac_databricks_dbt_tests as dbt_base  # noqa: E402

_CLEARED_PREFIXES = (
    "AWS_",
    "GOOGLE_",
    "GCLOUD_",
    "CLOUDSDK_",
    "DATABRICKS_",
    "SNOWFLAKE_",
    "FLUID_",
)


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch, tmp_path):
    """No cloud variable of the developer's shell reaches the plan, and no network is allowed."""
    import os

    for name in list(os.environ):
        if name.startswith(_CLEARED_PREFIXES):
            monkeypatch.delenv(name)
    monkeypatch.setenv("FLUID_NO_TELEMETRY", "1")
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "no-aws-credentials"))
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "no-aws-config"))
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def connects(monkeypatch) -> List[Any]:
    """Every attempt to open a network connection, refused."""
    attempts: List[Any] = []

    def refuse(self, address, *args, **kwargs):
        attempts.append(address)
        raise OSError("network is off in this test")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    return attempts


# ── contracts ────────────────────────────────────────────────────────────────


def _write(root: Path, document: Dict[str, Any], name: str = "contract.fluid.yaml") -> str:
    path = root / name
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    return str(path)


def _aws_good_contract() -> Dict[str, Any]:
    text = (REPO / "examples" / "aws-s3-glue-athena" / "contract.fluid.yaml").read_text("utf-8")
    # The example names its account through the environment; write it out.
    return yaml.safe_load(text.replace("{{ env.AWS_ACCOUNT_ID }}", "123456789012"))


def _aws_contract(*, catalog: str = "glu") -> Dict[str, Any]:
    document = _aws_good_contract()
    binding = document["exposes"][0]["binding"]
    binding["format"] = "iceberg"
    binding["location"]["catalog"] = catalog
    return document


def _gcp_contract() -> Dict[str, Any]:
    return yaml.safe_load(
        (
            REPO
            / "examples"
            / "bitcoin-price-api-imperative-part-a"
            / "contract-bigquery.fluid.yaml"
        ).read_text("utf-8")
    )


def _snowflake_contract() -> Dict[str, Any]:
    return yaml.safe_load(
        (REPO / "examples" / "sovereignty-platform-swap" / "contract.snowflake.yaml").read_text(
            "utf-8"
        )
    )


def _dbx_dq_contract(root: Path) -> Dict[str, Any]:
    """A Databricks dbt job whose declared rule has no Databricks SQL: refused."""
    dbt_base._project(root)
    return _dbt_job_contract()


def _dbt_job_contract(*, rules: bool = True) -> Dict[str, Any]:
    drift = [{"id": "d", "type": "drift_detection", "selector": "*", "severity": "warn"}]
    document = dbt_base._contract(rules=drift if rules else None)
    document["metadata"] = {"layer": "Gold", "owner": {"team": "sales"}}
    build = document["builds"][0]
    build["pattern"] = "hybrid-reference"
    build["execution"]["trigger"] = {"type": "schedule", "cron": "0 2 * * *"}
    return document


def _dbx_plain_contract() -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "sales.orders",
        "name": "Orders",
        "domain": "Sales",
        "metadata": {"layer": "Silver", "owner": {"team": "sales"}},
        "exposes": [
            {
                "exposeId": "orders",
                "kind": "table",
                "binding": {
                    "platform": "databricks",
                    "format": "delta_table",
                    "location": {"database": "main", "schema": "sales", "table": "orders"},
                },
                "contract": {
                    "schema": [
                        {"name": "id", "type": "bigint", "required": True},
                        {"name": "status", "type": "string"},
                    ]
                },
            }
        ],
    }


# ── running the plan ─────────────────────────────────────────────────────────


def _plan(capfd, contract: str, out: Path, *extra: str) -> Tuple[int, str]:
    code, stdout, stderr = run_fluid(capfd, "plan", contract, "--out", str(out), *extra)
    return code, stdout + stderr


def _plan_error(contract: str, out: Path) -> CLIError:
    args = plan_cli_args(contract, out)
    with pytest.raises(CLIError) as caught:
        plan_cli.run(args, LOG)
    return caught.value


def plan_cli_args(contract: str, out: Path, *extra: str) -> argparse.Namespace:
    from fluid_build.cli import build_parser

    return build_parser().parse_args(["plan", contract, "--out", str(out), *extra])


def _apply_refusal(contract: Dict[str, Any], provider: str, source: str) -> CLIError:
    """What apply's own ``emit_module`` raises for ``contract``."""
    from fluid_build.iac import get_iac_plugin
    from fluid_build.iac.source import contract_source

    target = argparse.Namespace(backend=None, encryption=None, migrate_encryption=False)
    with contract_source(Path(source)):
        with pytest.raises(CLIError) as caught:
            engine.emit_module(get_iac_plugin(provider), contract, target, LOG)
    return caught.value


def _warnings(caplog, needle: str) -> List[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno >= logging.WARNING and needle in r.getMessage()
    ]


# ── a bundle planned where its checkout is not ───────────────────────────────


def _bundle_of_a_dbt_job(tmp_path: Path, capfd) -> Tuple[Path, Path]:
    """A bundle of a Databricks dbt job contract with a local project, made in a checkout."""
    checkout, away = tmp_path / "checkout", tmp_path / "away"
    away.mkdir()
    checkout.mkdir()
    dbt_base._project(checkout)
    path = _write(checkout, _dbt_job_contract(rules=False))
    bundle = away / "orders.tgz"
    code, stdout, stderr = run_fluid(capfd, "bundle", path, "--format", "tgz", "--out", str(bundle))
    assert code == 0, stdout + stderr
    return checkout, bundle


def test_a_bundle_planned_away_from_its_checkout_warns_and_writes_the_plan(tmp_path, capfd):
    """The upload reads a bundle's local dbt project from the checkout it was made in, as
    apply does. Planned where that checkout is not, the check cannot tell what the project
    would be refused for, so each refusal is a warning naming that, and plan.json is
    written, as for a variable the plan cannot read."""
    import shutil

    checkout, bundle = _bundle_of_a_dbt_job(tmp_path, capfd)
    shutil.rmtree(checkout)
    out = bundle.parent / "plan.json"
    code, output = _plan(capfd, str(bundle), out)
    assert code == 0, output
    assert out.is_file()
    assert "apply refuses unless it runs in the checkout this bundle was made in" in output
    assert "databricks-job-source-unknown" in output


def test_a_bundle_planned_beside_its_checkout_is_checked_as_a_file_is(tmp_path, capfd):
    _checkout, bundle = _bundle_of_a_dbt_job(tmp_path, capfd)
    out = bundle.parent / "plan.json"
    code, output = _plan(capfd, str(bundle), out)
    assert code == 0, output
    assert "the checkout this bundle was made in" not in output
    assert "databricks-job-source-unknown" not in output


# ── (a) AWS ──────────────────────────────────────────────────────────────────


def test_an_aws_contract_the_emitter_refuses_fails_the_plan(tmp_path, capfd, connects):
    contract = _aws_contract()
    path = _write(tmp_path, contract)
    out = tmp_path / "plan.json"

    code, text = _plan(capfd, path, out)
    assert code == 1, text
    assert not out.exists()
    assert "unknown-iceberg-catalog" in text

    raised = _plan_error(path, out)
    assert not out.exists()
    # The plan stayed offline; apply's own emit looks the account up, so it comes after.
    assert connects == []
    applied = _apply_refusal(copy.deepcopy(contract), "aws", path)
    assert raised.event == applied.event == "unsupported_binding"
    assert raised.context["kind"] == applied.context["kind"] == "unknown-iceberg-catalog"
    assert raised.context["error"] == applied.context["error"]


# ── (b), (c) Databricks ──────────────────────────────────────────────────────


def test_a_databricks_dq_rule_on_a_dbt_build_fails_the_plan(tmp_path, capfd, monkeypatch, connects):
    monkeypatch.setenv("DATABRICKS_WAREHOUSE_ID", "wh-0123456789abcdef")
    path = _write(tmp_path, _dbx_dq_contract(tmp_path))
    out = tmp_path / "plan.json"

    code, text = _plan(capfd, path, out)
    assert code == 1, text
    assert not out.exists()
    assert "databricks-job-dq-rule" in text
    assert _plan_error(path, out).context["kind"] == "databricks-job-dq-rule"
    assert connects == []


def test_an_unset_warehouse_is_a_warning_not_a_failure(tmp_path, capfd, caplog, connects):
    path = _write(tmp_path, _dbx_plain_contract())
    out = tmp_path / "plan.json"
    caplog.set_level(logging.WARNING)

    code, text = _plan(capfd, path, out)
    assert code == 0, text
    assert out.exists()
    assert text.count("apply refuses unless DATABRICKS_WAREHOUSE_ID is set") == 1, text
    assert connects == []


def test_a_set_warehouse_gives_no_warning(tmp_path, capfd, monkeypatch, connects):
    monkeypatch.setenv("DATABRICKS_WAREHOUSE_ID", "wh-0123456789abcdef")
    path = _write(tmp_path, _dbx_plain_contract())
    code, text = _plan(capfd, path, tmp_path / "plan.json")
    assert code == 0, text
    assert "apply refuses unless" not in text
    assert connects == []


def test_a_hard_refusal_wins_over_an_unset_warehouse(tmp_path, capfd, connects):
    path = _write(tmp_path, _dbx_dq_contract(tmp_path))
    code, text = _plan(capfd, path, tmp_path / "plan.json")
    assert code == 1, text
    assert "databricks-job-dq-rule" in text


# ── (d) a placeholder the plan cannot read ───────────────────────────────────


def test_a_refusal_while_a_placeholder_is_unresolved_is_a_warning(tmp_path, capfd, connects):
    contract = _aws_contract()
    contract["exposes"][0]["binding"]["location"]["bucket"] = "{{ env.PLAN_TEST_BUCKET }}"
    path = _write(tmp_path, contract)
    out = tmp_path / "plan.json"

    code, text = _plan(capfd, path, out)
    assert code == 0, text
    assert out.exists()
    assert "apply refuses unless PLAN_TEST_BUCKET is set" in text
    assert connects == []


def test_the_plan_json_keeps_the_placeholder_as_written(tmp_path, capfd, monkeypatch, connects):
    monkeypatch.setenv("PLAN_TEST_BUCKET", "acme-bucket")
    contract = _aws_good_contract()
    contract["exposes"][0]["binding"]["location"]["bucket"] = "{{ env.PLAN_TEST_BUCKET }}"
    path = _write(tmp_path, contract)
    out = tmp_path / "plan.json"
    code, text = _plan(capfd, path, out)
    assert code == 0, text
    assert "PLAN_TEST_BUCKET" in out.read_text(encoding="utf-8")


def test_an_unlisted_operator_allowlist_entry_is_a_warning(tmp_path, capfd, monkeypatch):
    from fluid_build.spark.policy import SparkPolicyError

    def refuse(*args, **kwargs):
        raise SparkPolicyError(
            what="Spark build 'b' names a role the operator has not allowed",
            why="the role is not in FLUID_SPARK_EXECUTION_ROLE_ALLOWLIST.",
            fix="have the operator list it",
            doc="https://example.invalid/doc",
        )

    monkeypatch.setattr(engine, "emit_module", refuse)
    out = tmp_path / "plan.json"
    code, text = _plan(capfd, _write(tmp_path, _aws_good_contract()), out)
    assert code == 0, text
    assert out.exists()
    assert text.count("apply refuses unless FLUID_SPARK_EXECUTION_ROLE_ALLOWLIST allows") == 1


# ── (e) no network, for every cloud ──────────────────────────────────────────


@pytest.mark.parametrize("cloud", ["aws", "gcp", "databricks", "snowflake"])
def test_the_gate_reaches_no_network(tmp_path, capfd, monkeypatch, connects, cloud):
    seen: List[str] = []
    real = engine.emit_module

    def spy(plugin, contract, target, logger, **kwargs):
        seen.append(plugin.name)
        return real(plugin, contract, target, logger, **kwargs)

    monkeypatch.setattr(engine, "emit_module", spy)
    if cloud == "aws":
        document = _aws_good_contract()
    elif cloud == "gcp":
        document = _gcp_contract()
    elif cloud == "snowflake":
        document = _snowflake_contract()
    else:
        document = _dbx_plain_contract()
    path = _write(tmp_path, document)
    _plan(capfd, path, tmp_path / "plan.json")
    assert cloud in seen, f"the gate did not run for {cloud}"
    assert connects == []


def test_the_gcp_gate_does_not_look_for_application_default_credentials(
    tmp_path, capfd, monkeypatch, connects
):
    from types import ModuleType

    from fluid_build._gcp_project import PROJECT_ENV

    looked: List[str] = []
    google, auth = ModuleType("google"), ModuleType("google.auth")
    google.__path__, google.auth = [], auth
    auth.default = lambda *_a, **_k: looked.append("adc") or (object(), "somebodys-own-project")
    monkeypatch.setitem(sys.modules, "google", google)
    monkeypatch.setitem(sys.modules, "google.auth", auth)
    for name in PROJECT_ENV:
        monkeypatch.delenv(name, raising=False)
    document = _gcp_contract()
    for expose in document.get("exposes", []):
        expose.get("binding", {}).get("location", {}).pop("project", None)
    path = _write(tmp_path, document)
    _plan(capfd, path, tmp_path / "plan.json")
    assert looked == []


# ── (f) a crash in the gate ──────────────────────────────────────────────────


def test_a_crash_in_the_gate_is_a_warning(tmp_path, capfd, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("emitter exploded")

    monkeypatch.setattr(engine, "emit_module", boom)
    path = _write(tmp_path, _aws_good_contract())
    out = tmp_path / "plan.json"
    code, text = _plan(capfd, path, out)
    assert code == 0, text
    assert out.exists()
    assert text.count("could not check the OpenTofu module at plan time: RuntimeError") == 1, text


# ── (g) skipped where apply does not emit ────────────────────────────────────


def test_a_tofu_plan_skips_the_gate(tmp_path, monkeypatch):
    calls: List[str] = []
    monkeypatch.setattr(engine, "emit_module", lambda *a, **k: calls.append("emit"))
    monkeypatch.setattr(plan_cli, "_plan_tofu", lambda *a, **k: {"skipped": True})
    path = _write(tmp_path, _aws_contract())
    args = plan_cli_args(path, tmp_path / "plan.json", "--tofu")
    assert plan_cli.run(args, LOG) == 0
    assert calls == []


def test_a_streaming_plan_skips_the_gate(tmp_path, monkeypatch):
    calls: List[str] = []
    monkeypatch.setattr(engine, "emit_module", lambda *a, **k: calls.append("emit"))
    from types import SimpleNamespace

    import fluid_build.streaming.compiler as streaming

    artifact = SimpleNamespace(plan_action=lambda step: {"action_id": "s", "op": "stream"})
    monkeypatch.setattr(streaming, "compile_contract", lambda contract: [artifact])
    path = _write(tmp_path, _aws_contract())
    args = plan_cli_args(path, tmp_path / "plan.json")
    assert plan_cli.run(args, LOG) == 0
    assert calls == []


# ── (h) a local contract never reaches the emitter ───────────────────────────


def test_a_local_contract_never_imports_the_emitter(tmp_path):
    contract = {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "local.orders",
        "name": "Orders",
        "domain": "Sales",
        "metadata": {"layer": "Silver", "owner": {"team": "sales"}},
        "exposes": [
            {
                "exposeId": "orders",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "csv",
                    "location": {"path": "out/orders.csv"},
                },
                "contract": {"schema": [{"name": "id", "type": "string"}]},
            }
        ],
    }
    path = _write(tmp_path, contract)
    code = f"""
import sys, logging
from fluid_build.cli import build_parser
from fluid_build.cli import plan
args = build_parser().parse_args(["plan", {path!r}, "--out", {str(tmp_path / "plan.json")!r}])
rc = plan.run(args, logging.getLogger("t"))
assert rc == 0, rc
assert "fluid_build.cli._apply_opentofu_engine" not in sys.modules
print("OK")
"""
    done = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=str(tmp_path),
        timeout=180,
    )
    assert done.returncode == 0 and "OK" in done.stdout, done.stdout + done.stderr


# ── the capability, and what a plugin without it does ────────────────────────


def test_databricks_lists_its_refusals_without_an_emit(tmp_path, monkeypatch):
    from fluid_build.iac import get_iac_plugin

    plugin = get_iac_plugin("databricks")
    refusals = list(plugin.emit_refusals(_dbx_plain_contract()))
    assert [r.kind for r in refusals] == ["databricks-warehouse-unset"]
    monkeypatch.setenv("DATABRICKS_WAREHOUSE_ID", "wh-1")
    assert list(plugin.emit_refusals(_dbx_plain_contract())) == []


def test_hard_refusals_come_before_environment_ones(tmp_path):
    from fluid_build.iac import get_iac_plugin
    from fluid_build.iac.source import contract_source

    plugin = get_iac_plugin("databricks")
    with contract_source(tmp_path / "contract.fluid.yaml"):
        dbt_base._project(tmp_path)
        kinds = [r.kind for r in plugin.emit_refusals(_dbt_job_contract())]
    assert kinds[0] == "databricks-job-dq-rule"
    assert kinds[-1] == "databricks-warehouse-unset"


# ── credential stores stay closed during the gate ────────────────────────────


def test_a_snowflake_plan_reads_no_keyring_and_no_secret_store(
    tmp_path, capfd, monkeypatch, connects
):
    from fluid_build.credentials.resolver import BaseCredentialResolver

    monkeypatch.setenv("FLUID_CREDENTIAL_STORE", "vault://kv/fluid/credentials")
    asked: List[str] = []
    monkeypatch.setattr(
        BaseCredentialResolver, "_get_from_keyring", lambda self, key: asked.append("keyring")
    )
    monkeypatch.setattr(
        BaseCredentialResolver,
        "_get_from_secret_store",
        lambda self, key: asked.append("store"),
    )
    seen: List[str] = []
    real = engine.emit_module

    def spy(plugin, contract, target, logger, **kwargs):
        seen.append(plugin.name)
        return real(plugin, contract, target, logger, **kwargs)

    monkeypatch.setattr(engine, "emit_module", spy)
    path = _write(tmp_path, _snowflake_contract())
    _plan(capfd, path, tmp_path / "plan.json")
    assert "snowflake" in seen
    assert asked == []
    assert connects == []


# ── environment_refusals name refusals that exist ────────────────────────────


_PREFIX = re.compile(r'UnsupportedBindingError\(f"([a-z-]*)\{kind\}"')
_HELPER_KIND = re.compile(r'\b_refusal\(\s*"([a-z0-9-]+)"')
_DIRECT_KIND = re.compile(r'UnsupportedBindingError\(\s*"([a-z0-9-]+)"')


def _raisable_kinds() -> set:
    """Every refusal kind a provider module raises with a literal kind: the module's
    ``_refusal`` prefix joined to each literal passed to it, and each literal given to
    ``UnsupportedBindingError`` itself. The tables under test name kinds; they are not
    raise sites, so they are left out."""
    kinds = set()
    for path in sorted((REPO / "fluid_build" / "iac" / "providers").glob("*.py")):
        text = re.sub(
            r"environment_refusals = \{.*?\n    \}", "", path.read_text("utf-8"), flags=re.S
        )
        prefixes = set(_PREFIX.findall(text))
        assert len(prefixes) <= 1, f"{path.name}: one _refusal prefix expected: {prefixes}"
        for prefix in prefixes:
            kinds |= {prefix + kind for kind in _HELPER_KIND.findall(text)}
        kinds |= set(_DIRECT_KIND.findall(text))
    return kinds


def test_every_environment_refusal_key_is_a_kind_some_refusal_raises():
    from fluid_build.iac import get_iac_plugin
    from fluid_build.iac.registry import reserved_iac_names

    kinds = _raisable_kinds()
    # The prefix counts: the run-as refusal is a job refusal, so this kind is raised nowhere.
    assert "databricks-job-run-as-unlisted" in kinds
    assert "databricks-run-as-unlisted" not in kinds
    for provider in sorted(reserved_iac_names()):
        plugin = get_iac_plugin(provider)
        for kind in getattr(plugin, "environment_refusals", None) or {}:
            assert kind in kinds, f"{provider}: {kind!r} is not a refusal kind anything raises"


def test_the_databricks_run_as_allowlist_refusal_is_a_warning(tmp_path, capfd, monkeypatch):
    monkeypatch.setenv("DATABRICKS_WAREHOUSE_ID", "wh-0123456789abcdef")
    dbt_base._project(tmp_path)
    document = _dbt_job_contract()
    document["exposes"][0]["contract"]["dq"] = {"rules": []}
    document["builds"][0]["execution"]["runtime"][
        "serviceAccount"
    ] = "abcdef01-2345-6789-abcd-ef0123456789"
    path = _write(tmp_path, document)
    out = tmp_path / "plan.json"
    code, text = _plan(capfd, path, out)
    assert code == 0, text
    assert out.exists()
    assert "apply refuses unless FLUID_DATABRICKS_RUN_AS_ALLOWLIST" in text


def test_the_aws_unset_jar_prefix_refusal_is_listed():
    from fluid_build.iac import get_iac_plugin
    from fluid_build.iac.providers import aws_glue_jars

    needs = get_iac_plugin("aws").environment_refusals["spark-glue-jars-unset"]
    assert aws_glue_jars.JARS_URL_ENV in needs


def _aws_glue_avro_contract(monkeypatch) -> Dict[str, Any]:
    """A Glue build that decodes Confluent Avro, with every operator list set but the jar
    prefix: the one setting left for apply."""
    from test_iac_aws_spark_infra import CONTRACT

    from fluid_build.streaming.policy import HOST_ALLOWLIST_ENV

    registry = "aws-sm://commerce/registry-secret"  # pragma: allowlist secret
    _spark_operator(monkeypatch)
    monkeypatch.setenv(HOST_ALLOWLIST_ENV, "example.internal")
    monkeypatch.setenv(
        "FLUID_ACQUISITION_SECRET_REF_ALLOWLIST", f"{registry}@registry.example.internal"
    )
    document = copy.deepcopy(CONTRACT)
    properties = document["builds"][0]["properties"]
    spark = properties["parameters"]["spark"]
    spark["runtime"] = "glue"
    del spark["applicationId"]
    properties["stream"]["format"] = "avro-confluent"
    properties["stream"]["registry"] = {
        "kind": "confluent",
        "url": "https://registry.example.internal",
        "auth": {"secretRef": registry},
    }
    return document


def test_an_unset_aws_jar_prefix_alone_is_a_warning(tmp_path, capfd, monkeypatch, connects):
    path = _write(tmp_path, _aws_glue_avro_contract(monkeypatch))
    code, output = _plan(capfd, path, tmp_path / "plan.json")
    assert code == 0, output
    assert (tmp_path / "plan.json").exists()
    assert "apply refuses unless FLUID_SPARK_GLUE_JARS_URL names the jar prefix" in output


def test_a_hard_refusal_wins_over_an_unset_aws_jar_prefix(tmp_path, capfd, monkeypatch, connects):
    document = _aws_glue_avro_contract(monkeypatch)
    other = copy.deepcopy(document["exposes"][0])
    other["exposeId"] = "order_returns"
    other["binding"]["location"].update(
        table="order_returns", path="iceberg/commerce/order_returns/", catalog="glu"
    )
    document["exposes"].append(other)
    path = _write(tmp_path, document)
    code, output = _plan(capfd, path, tmp_path / "plan.json")
    assert code == 1, output
    assert not (tmp_path / "plan.json").exists()
    assert "unknown-iceberg-catalog" in output
    assert "plan_emitter_refusal_depends_on_environment" not in output


# ── refusals no operator list or variable clears ─────────────────────────────


def _spark_contract(**spark: Any) -> Dict[str, Any]:
    from test_iac_aws_spark_infra import CONTRACT

    document = copy.deepcopy(CONTRACT)
    document["builds"][0]["properties"]["parameters"]["spark"].update(spark)
    return document


def _spark_operator(monkeypatch) -> None:
    """The operator lists the runtimes and the cluster the Spark contract names."""
    from test_iac_aws_spark_infra import MSK_ARN, VIRTUAL_CLUSTER

    from fluid_build.iac.providers import aws_identity

    monkeypatch.setenv(
        aws_identity.TARGET_ALLOWLIST_ENV,
        f"emr-serverless:00fabc123def,emr-ec2:j-1ABCDEF,emr-eks:{VIRTUAL_CLUSTER},msk:{MSK_ARN}",
    )


def test_a_spark_setting_no_list_can_allow_fails_the_plan(tmp_path, capfd, monkeypatch, connects):
    from fluid_build.iac.providers import aws_identity

    _spark_operator(monkeypatch)
    monkeypatch.setenv(aws_identity.SPARK_CONF_ALLOWLIST_ENV, "spark.*")
    path = _write(tmp_path, _spark_contract(sparkConf={"spark.jars": "s3://library-jars/x.jar"}))
    code, output = _plan(capfd, path, tmp_path / "plan.json")
    assert code == 1
    assert not (tmp_path / "plan.json").exists()
    assert "plan_emitter_refusal_depends_on_environment" not in output
    assert "plan_spark_refused" in output
    assert "cannot be listed" in output


def test_a_spark_build_the_operator_has_not_listed_is_a_warning(tmp_path, capfd, connects):
    path = _write(tmp_path, _spark_contract())
    code, output = _plan(capfd, path, tmp_path / "plan.json")
    assert code == 0, output
    assert (tmp_path / "plan.json").exists()
    assert "FLUID_SPARK_TARGET_ALLOWLIST allows what the contract names" in output


def test_a_plan_the_providers_validator_rejects_fails_the_plan(tmp_path, capfd, connects):
    document = _aws_good_contract()
    document["exposes"][0]["binding"]["location"]["bucket"] = "Library_Web_Lake"
    path = _write(tmp_path, document)
    code, output = _plan(capfd, path, tmp_path / "plan.json")
    assert code == 1
    assert not (tmp_path / "plan.json").exists()
    assert "Library_Web_Lake" in output
    assert "plan_emitter_check_skipped" not in output


def test_a_rejected_plan_with_an_unset_variable_is_a_warning(tmp_path, capfd, connects):
    text = (REPO / "examples" / "aws-s3-glue-athena" / "contract.fluid.yaml").read_text("utf-8")
    document = yaml.safe_load(text)
    document["exposes"][0]["binding"]["location"]["bucket"] = "Library_Web_Lake"
    path = _write(tmp_path, document)
    code, output = _plan(capfd, path, tmp_path / "plan.json")
    assert code == 0, output
    assert "apply refuses unless AWS_ACCOUNT_ID is set" in output
    assert "plan_emitter_check_skipped" not in output


def _genie_contract(**policy: Any) -> Dict[str, Any]:
    from tests.iac.test_iac_databricks_genie import site_contract

    document = site_contract()
    document["metadata"] = {"layer": "Gold", "owner": {"team": "sales"}}
    document["exposes"][0]["policy"]["agentPolicy"].update(policy)
    return document


def test_a_genie_refusal_is_not_hidden_by_an_unset_warehouse(tmp_path, capfd, connects):
    path = _write(tmp_path, _genie_contract(allowedModels=[]))
    code, output = _plan(capfd, path, tmp_path / "plan.json")
    assert code == 1
    assert not (tmp_path / "plan.json").exists()
    assert "databricks-genie-policy" in output


def test_a_genie_space_with_an_unset_warehouse_is_a_warning(tmp_path, capfd, connects):
    path = _write(tmp_path, _genie_contract())
    code, output = _plan(capfd, path, tmp_path / "plan.json")
    assert code == 0, output
    assert "apply refuses unless DATABRICKS_WAREHOUSE_ID is set" in output


@pytest.mark.parametrize("cloud", ["aws", "gcp", "snowflake"])
def test_the_check_adds_nothing_to_the_plans_output(tmp_path, capfd, connects, cloud):
    document = {"aws": _aws_good_contract, "gcp": _gcp_contract, "snowflake": _snowflake_contract}
    path = _write(tmp_path, document[cloud]())
    code, output = _plan(capfd, path, tmp_path / "plan.json")
    assert code == 0
    for line in ("provider_initialized", "planning_completed", "plan_completed"):
        assert line not in output


@pytest.mark.parametrize(
    ("servers", "fails"),
    [("169.254.169.254:9092", True), ("5.6.7.8:9092", False)],
    ids=["a-link-local-broker", "an-unlisted-public-broker"],
)
def test_only_a_broker_no_list_can_allow_fails_the_plan(
    tmp_path, capfd, monkeypatch, connects, servers, fails
):
    _spark_operator(monkeypatch)
    path = _write(tmp_path, _spark_contract(source={"bootstrapServers": servers}))
    code, output = _plan(capfd, path, tmp_path / "plan.json")
    assert code == (1 if fails else 0), output
    assert (tmp_path / "plan.json").exists() is not fails
    assert ("plan_emitter_refusal_depends_on_environment" in output) is not fails
    assert connects == []
