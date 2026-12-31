# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid import`` over a contract that is there keeps the ``fluidVersion`` it names.

An upgrade moves the default version. A contract an earlier release wrote, and nobody changed,
must then still be what the same import writes, and what ``--check`` compares with. So the upgrade
is played here as it happens: a contract is imported while one version is the default, and the
same command runs again while another one is.
"""

from __future__ import annotations

import json
import textwrap
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest
import yaml

from fluid_build import _schema_versions
from fluid_build.cli import main
from fluid_build.schema_manager import FluidSchemaManager
from tests.cli.test_dbt_manifest_importer import _CUSTOMERS_SM, _manifest_with_semantic_models
from tests.schema_registry.test_import_command import FakeRegistry

pytestmark = pytest.mark.unit

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "dbt_manifests"
_LATER = ("0.7.4", "0.7.5", "0.7.6", "0.7.7")
_HOST = "db.library.example"
_PASSWORD = "fake-Zq81xWv7Lp"  # pragma: allowlist secret (invented)


def _default(monkeypatch: pytest.MonkeyPatch, version: str) -> None:
    """Make ``version`` the default, as the release that had it did."""
    previews = frozenset(v for v in _LATER if v > version)
    for owner in (FluidSchemaManager, _schema_versions):
        monkeypatch.setattr(owner, "PREVIEW_VERSIONS", previews)
    assert _schema_versions.latest_bundled_version() == version


@pytest.fixture(autouse=True)
def _in_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FLUID_ACQUISITION_SECRET_REF_ALLOWLIST", raising=False)


def _fluid(capfd: pytest.CaptureFixture, *argv: str) -> Tuple[int, str]:
    capfd.readouterr()
    code = main(list(argv))
    return code, " ".join("".join(capfd.readouterr()).split())


# ── one contract from a configuration ──────────────────────────────────


def _singer(root: Path) -> List[str]:
    config = {"host": _HOST, "username": "reader", "password": _PASSWORD}
    (root / "tap-library.json").write_text(json.dumps(config), encoding="utf-8")
    return ["import", "singer", "tap-library.json", "--out", "out.fluid.yaml"]


def _meltano(root: Path) -> List[str]:
    config = {"host": _HOST, "username": "reader", "password": _PASSWORD}
    project = {"plugins": {"extractors": [{"name": "tap-library", "config": config}]}}
    (root / "meltano.yml").write_text(yaml.safe_dump(project), encoding="utf-8")
    return ["import", "meltano", ".", "--out", "out.fluid.yaml"]


def _airbyte(root: Path, monkeypatch: pytest.MonkeyPatch) -> List[str]:
    from fluid_build.build_runners.airbyte import runner

    class Client:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None: ...

        def list_sources(self, **_kwargs: Any) -> List[Dict[str, Any]]:
            config = {"host": _HOST, "username": "reader", "password": _PASSWORD}
            return [{"sourceName": "Postgres", "connectionConfiguration": config}]

        def close(self) -> None: ...

    monkeypatch.setattr(runner, "AirbyteRestClient", Client)
    url = "https://airbyte.library.example/api"
    return ["import", "airbyte", "library", "--server-url", url, "--out", "out.fluid.yaml"]


def _dlt(root: Path) -> List[str]:
    state = {"destination_type": "duckdb", "source_name": "loans", "schemas": {"loans": {}}}
    (root / "loans").mkdir()
    (root / "loans" / "state.json").write_text(json.dumps(state), encoding="utf-8")
    return ["import", "dlt", "./loans", "--out", "out.fluid.yaml"]


def _dbt(root: Path, *, percentile: bool = False) -> List[str]:
    manifest = json.loads((_FIXTURES / "manifest_v12.json").read_text(encoding="utf-8"))
    if not percentile:  # its measure's ``aggParams`` has no home before 0.7.6
        manifest["semantic_models"], manifest["metrics"] = {}, {}
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return ["import", "dbt", "manifest.json", "--out", "out.fluid.yaml"]


def _odcs(root: Path) -> List[str]:
    document = {
        "apiVersion": "v3.0.2",
        "kind": "DataContract",
        "id": "loans",
        "name": "loans",
        "version": "1.0.0",
        "status": "active",
        "schema": [{"name": "loans", "properties": [{"name": "id", "logicalType": "integer"}]}],
    }
    (root / "loans.odcs.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")
    return ["odcs", "import", "loans.odcs.yaml", "--output", "out.fluid.yaml"]


_TOOLS = {
    "singer": _singer,
    "meltano": _meltano,
    "airbyte": _airbyte,
    "dlt": _dlt,
    "dbt": _dbt,
    "odcs": _odcs,
}


def _prepare(tool: str, root: Path, monkeypatch: pytest.MonkeyPatch) -> List[str]:
    if tool == "airbyte":
        return _airbyte(root, monkeypatch)
    return _TOOLS[tool](root)


def _written(path: str = "out.fluid.yaml") -> Dict[str, Any]:
    return yaml.safe_load(Path(path).read_text(encoding="utf-8"))


@pytest.mark.parametrize("now", ["0.7.6", "0.7.7"])
@pytest.mark.parametrize("then", _LATER)
@pytest.mark.parametrize("tool", _TOOLS)
def test_the_same_import_run_again_after_an_upgrade_changes_nothing(
    tool: str,
    then: str,
    now: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture,
) -> None:
    argv = _prepare(tool, tmp_path, monkeypatch)
    _default(monkeypatch, then)
    code, said = _fluid(capfd, *argv)
    assert Path("out.fluid.yaml").is_file(), said
    before = Path("out.fluid.yaml").read_bytes()
    assert _written()["fluidVersion"] == then

    _default(monkeypatch, now)
    again, said_again = _fluid(capfd, *argv)

    assert again == code, said_again
    assert Path("out.fluid.yaml").read_bytes() == before
    assert "Unchanged" in said_again and "Kept fluidVersion" not in said_again


@pytest.mark.parametrize("tool", _TOOLS)
def test_a_new_file_declares_the_default(
    tool: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture
) -> None:
    argv = _prepare(tool, tmp_path, monkeypatch)
    _default(monkeypatch, "0.7.7")

    _fluid(capfd, *argv)

    assert _written()["fluidVersion"] == "0.7.7"


@pytest.mark.parametrize("tool", _TOOLS)
def test_force_keeps_the_version_of_the_file_and_says_so(
    tool: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture
) -> None:
    argv = _prepare(tool, tmp_path, monkeypatch)
    _default(monkeypatch, "0.7.5")
    _fluid(capfd, *argv)
    written = Path("out.fluid.yaml").read_text(encoding="utf-8")
    Path("out.fluid.yaml").write_text(written + "# a person's line\n", encoding="utf-8")
    _default(monkeypatch, "0.7.7")

    refused, said = _fluid(capfd, *argv)
    assert refused != 0 and "overwrite" in said
    _code, said = _fluid(capfd, *argv, "--force")

    assert Path("out.fluid.yaml").read_text(encoding="utf-8") == written
    assert "Kept fluidVersion 0.7.5 of out.fluid.yaml" in said


@pytest.mark.parametrize("held", ["9.9.9", "0.8.0-preview.1", "0.6.0", None])
def test_a_version_the_import_cannot_write_is_treated_as_before(
    held: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture
) -> None:
    argv = _singer(tmp_path)
    _default(monkeypatch, "0.7.6")
    _fluid(capfd, *argv)
    document = _written()
    if held is None:
        del document["fluidVersion"]
    else:
        document["fluidVersion"] = held
    Path("out.fluid.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")

    refused, said = _fluid(capfd, *argv)
    assert refused != 0 and "overwrite" in said
    _fluid(capfd, *argv, "--force")

    assert _written()["fluidVersion"] == "0.7.6"


def test_a_link_at_the_target_is_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture
) -> None:
    argv = _singer(tmp_path)
    Path("elsewhere.yaml").write_text('fluidVersion: "0.7.5"\n', encoding="utf-8")
    Path("out.fluid.yaml").symlink_to("elsewhere.yaml")
    _default(monkeypatch, "0.7.6")

    code, said = _fluid(capfd, *argv, "--dry-run")

    assert code == 0 and "not a regular file" in said
    assert Path("elsewhere.yaml").read_text(encoding="utf-8") == 'fluidVersion: "0.7.5"\n'


def test_a_dbt_project_with_relationships_is_not_written_as_an_older_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture
) -> None:
    """Only 0.7.7 and later hold them: the contract moves there, as it did before."""
    _manifest_with_semantic_models(tmp_path, _CUSTOMERS_SM)
    argv = ["import", "dbt", "manifest.json", "--out", "out.fluid.yaml"]
    _default(monkeypatch, "0.7.6")
    _code, first = _fluid(capfd, *argv)
    assert _written()["fluidVersion"] == "0.7.7"
    _code, second = _fluid(capfd, *argv)
    assert "Unchanged" in second and "because the contract carries" in second

    document = _written()
    document["fluidVersion"] = "0.7.5"
    Path("out.fluid.yaml").write_text(yaml.safe_dump(document, sort_keys=False), "utf-8")
    _fluid(capfd, *argv, "--force")

    assert _written()["fluidVersion"] == "0.7.7"


def test_a_dbt_project_an_older_version_cannot_say_is_written_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture
) -> None:
    argv = _dbt(tmp_path, percentile=True)
    _default(monkeypatch, "0.7.5")
    _fluid(capfd, *argv)
    _default(monkeypatch, "0.7.6")

    refused, said = _fluid(capfd, *argv)
    assert refused != 0 and "overwrite" in said
    _code, said = _fluid(capfd, *argv, "--force")

    assert _written()["fluidVersion"] == "0.7.6" and "Kept fluidVersion" not in said


# ── products proposed from code ────────────────────────────────────────

_DAG = """
    from airflow import DAG
    from airflow.providers.apache.spark.operators.spark_submit import SparkSubmitOperator

    with DAG("{dag}", schedule="@daily", default_args={{"owner": "shop"}}) as dag:
        SparkSubmitOperator(task_id="{task}", application="s3://shop-code/jobs/{job}.py")
    """
_JOB = """
    from pyspark.sql import SparkSession

    spark = SparkSession.builder.getOrCreate()
    spark.table("shop.{job}_raw").write.saveAsTable("shop.{job}")
    """


def _code(root: Path) -> None:
    (root / "dags").mkdir()
    (root / "jobs").mkdir()
    for dag, task, job in (("Orders_Daily", "Load_Orders", "orders"), ("Sales", "Load", "sales")):
        text = textwrap.dedent(_DAG.format(dag=dag, task=task, job=job))
        (root / "dags" / f"{job}.py").write_text(text, encoding="utf-8")
        (root / "jobs" / f"{job}.py").write_text(textwrap.dedent(_JOB.format(job=job)), "utf-8")


def _from_code(tool: str, *extra: str) -> List[str]:
    if tool == "pyspark":
        return ["import", "pyspark", "jobs", "--dags", "dags", "--out", "contracts", *extra]
    conventions = 'script_roots:\n  "s3://shop-code/jobs/": jobs\n'
    Path("conventions.yaml").write_text(conventions, encoding="utf-8")
    flags = ["--conventions", "conventions.yaml", "--out", "contracts"]
    return ["import", "airflow", "dags", *flags, *extra]


def _contracts() -> Dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted(Path("contracts").glob("*.yaml"))}


def _versions_and_dags() -> Dict[str, Tuple[str, str]]:
    found = {}
    for name, data in _contracts().items():
        document = yaml.safe_load(data)
        airflow = document["builds"][0]["execution"]["orchestration"]["airflow"]
        found[name] = (document["fluidVersion"], airflow["dagId"])
    return found


@pytest.mark.parametrize("split", ["table", "dag", "task"])
@pytest.mark.parametrize("tool", ["airflow", "pyspark"])
@pytest.mark.parametrize(
    "then, now", [("0.7.4", "0.7.6"), ("0.7.5", "0.7.7"), ("0.7.6", "0.7.7"), ("0.7.7", "0.7.6")]
)
def test_contracts_from_code_stay_in_sync_after_an_upgrade(
    then: str,
    now: str,
    tool: str,
    split: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture,
) -> None:
    _code(tmp_path)
    argv = _from_code(tool, "--split-by", split)
    _default(monkeypatch, then)
    code, said = _fluid(capfd, *argv)
    assert code == 0, said
    before = _contracts()
    assert len(before) == 2
    exact = then >= "0.7.7"
    assert {v for _v, v in _versions_and_dags().values()} == (
        {"Orders_Daily", "Sales"} if exact else {"orders_daily", "sales"}
    )

    _default(monkeypatch, now)
    checked, report = _fluid(capfd, *argv, "--check", "--strict")
    again, said_again = _fluid(capfd, *argv)

    assert checked == 0, report
    assert again == 0, said_again
    assert _contracts() == before


def test_each_product_is_proposed_for_its_own_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture
) -> None:
    _code(tmp_path)
    _default(monkeypatch, "0.7.7")
    assert _fluid(capfd, *_from_code("pyspark"))[0] == 0
    newer = _contracts()
    Path("contracts").rename("newer")
    _default(monkeypatch, "0.7.6")
    assert _fluid(capfd, *_from_code("pyspark"))[0] == 0
    orders = next(name for name in newer if "orders" in name)
    Path("contracts", orders).write_bytes(newer[orders])
    mixed = _contracts()
    assert sorted(_versions_and_dags().values()) == [
        ("0.7.6", "sales"),
        ("0.7.7", "Orders_Daily"),
    ]

    for now in ("0.7.6", "0.7.7"):
        _default(monkeypatch, now)
        checked, report = _fluid(capfd, *_from_code("pyspark", "--check", "--strict"))
        again, said = _fluid(capfd, *_from_code("pyspark"))

        assert (checked, again) == (0, 0), report + said
        assert _contracts() == mixed
    # the report names only the ids it recorded under another id
    assert "'Orders_Daily'" not in said and "'Sales'" in said


# ── the other doors ────────────────────────────────────────────────────


def test_the_directory_scan_keeps_the_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture
) -> None:
    (tmp_path / "loans.sql").write_text("select 1 as id\n", encoding="utf-8")
    argv = ["import", "--yes"]
    _default(monkeypatch, "0.7.5")
    code, said = _fluid(capfd, *argv)
    assert code == 0, said
    (written,) = sorted(tmp_path.glob("*.fluid.yaml"))
    before = written.read_bytes()
    assert b"0.7.5" in before

    _default(monkeypatch, "0.7.7")
    code, said = _fluid(capfd, *argv)

    assert code == 0, said
    assert written.read_bytes() == before


def test_a_registry_import_is_not_written_as_a_version_without_the_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture
) -> None:
    from fluid_build.schema_registry import clients

    class Registry(FakeRegistry):
        built: List[Any] = []
        versions: List[Any] = []
        text = json.dumps(
            {"type": "record", "name": "orders", "fields": [{"name": "id", "type": "long"}]}
        )

    monkeypatch.setattr(clients, "ConfluentRegistry", Registry)
    argv = ["import", "schema-registry", "orders-value", "--registry", "confluent"]
    argv += ["--url", "https://registry.shop.example", "--out", "out.fluid.yaml"]
    _default(monkeypatch, "0.7.6")
    code, said = _fluid(capfd, *argv)
    assert code == 0, said
    before = Path("out.fluid.yaml").read_bytes()
    assert _written()["fluidVersion"] == "0.7.7"
    _default(monkeypatch, "0.7.7")
    assert _fluid(capfd, *argv)[0] == 0
    assert Path("out.fluid.yaml").read_bytes() == before

    document = _written()
    document["fluidVersion"] = "0.7.6"
    Path("out.fluid.yaml").write_text(yaml.safe_dump(document, sort_keys=False), "utf-8")
    _default(monkeypatch, "0.7.6")
    _fluid(capfd, *argv, "--force")

    assert _written()["fluidVersion"] == "0.7.7"


# ── ``fluid odcs import``: the version is kept only when it can say as much ────


def _odcs_with_a_column_rule(root: Path, fluid_version: str) -> List[str]:
    argv = _odcs(root)
    document = yaml.safe_load((root / "loans.odcs.yaml").read_text(encoding="utf-8"))
    rule = {"type": "library", "metric": "nullValues", "mustBe": 0}
    document["schema"][0]["properties"].append(
        {"name": "st", "logicalType": "string", "quality": [rule]}
    )
    (root / "loans.odcs.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")
    assert main(argv) == 0
    contract = _written()
    contract["fluidVersion"] = fluid_version
    Path("out.fluid.yaml").write_text(yaml.safe_dump(contract, sort_keys=False), "utf-8")
    return argv


def _column_rules() -> List[Any]:
    return [c.get("quality") for c in _written()["exposes"][0]["contract"]["schema"]]


@pytest.mark.parametrize("held", ["0.7.1", "0.7.3", "0.7.4", "0.7.5"])
def test_an_odcs_import_over_an_older_contract_loses_no_column_rule(
    held: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture
) -> None:
    _default(monkeypatch, "0.7.6")
    argv = _odcs_with_a_column_rule(tmp_path, held)

    code, said = _fluid(capfd, *argv, "--force")

    assert code == 0, said
    assert _written()["fluidVersion"] == "0.7.6"
    assert _column_rules()[1], "the rule of column st is gone"
    assert f"out.fluid.yaml names {held}, which has no place for" in said
    assert "written for 0.7.6" in said and "Kept fluidVersion" not in said
    if held >= "0.7.3":
        assert "no place for column quality rules: written for 0.7.6" in said


@pytest.mark.parametrize("held, now", [("0.7.6", "0.7.6"), ("0.7.7", "0.7.6"), ("0.7.6", "0.7.7")])
def test_an_odcs_import_keeps_a_version_that_holds_the_column_rule(
    held: str,
    now: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture,
) -> None:
    _default(monkeypatch, held)
    argv = _odcs_with_a_column_rule(tmp_path, held)
    assert _fluid(capfd, *argv, "--force")[0] == 0
    before = Path("out.fluid.yaml").read_bytes()
    _default(monkeypatch, now)

    code, said = _fluid(capfd, *argv)

    assert code == 0 and "Unchanged" in said, said
    assert Path("out.fluid.yaml").read_bytes() == before
    assert _written()["fluidVersion"] == held and _column_rules()[1]
    assert "no place for" not in said


def test_an_odcs_document_that_records_its_version_wins_over_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture
) -> None:
    _default(monkeypatch, "0.7.6")
    argv = _odcs_with_a_column_rule(tmp_path, "0.7.6")
    assert _fluid(capfd, *argv, "--force")[0] == 0
    authored = _written()
    del authored["extensions"]  # a contract a person wrote: its export records its version
    Path("out.fluid.yaml").write_text(yaml.safe_dump(authored, sort_keys=False), "utf-8")
    export = ["generate", "standard", "out.fluid.yaml", "--format", "odcs", "--out", "back.yaml"]
    assert main(export) == 0
    document = yaml.safe_load(Path("back.yaml").read_text(encoding="utf-8"))
    assert "0.7.6" in yaml.safe_dump(document), "the export records its version"
    older = _written()
    older["fluidVersion"] = "0.7.5"
    Path("out.fluid.yaml").write_text(yaml.safe_dump(older, sort_keys=False), "utf-8")

    argv = ["odcs", "import", "back.yaml", "--output", "out.fluid.yaml", "--force"]
    code, said = _fluid(capfd, *argv)

    assert code == 0, said
    assert _written()["fluidVersion"] == "0.7.6"
    assert "Kept fluidVersion" not in said and "no place for" not in said


# ── a version that is not kept is said, once ─────────────────────────────────

_NOT_WRITTEN = {
    "0.8.0-preview.1": "which an import does not write yet",
    "9.9.9": "which this release does not know",
}


def _renamed(path: Path, version: str) -> None:
    """Name ``version`` in the contract at ``path``, which an import wrote."""
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    document["fluidVersion"] = version
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")


@pytest.mark.parametrize("held", _NOT_WRITTEN)
@pytest.mark.parametrize("tool", _TOOLS)
def test_an_import_over_a_version_it_does_not_write_says_so_once(
    tool: str,
    held: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture,
) -> None:
    argv = _prepare(tool, tmp_path, monkeypatch)
    _default(monkeypatch, "0.7.7")
    _fluid(capfd, *argv)
    _renamed(Path("out.fluid.yaml"), held)

    refused, said = _fluid(capfd, *argv)
    assert refused != 0 and "written for" not in said
    _code, said = _fluid(capfd, *argv, "--force")

    line = f"out.fluid.yaml names {held}, {_NOT_WRITTEN[held]}: written for 0.7.7."
    assert said.count(line) == 1 and said.count("written for") == 1, said
    assert "Kept fluidVersion" not in said and _written()["fluidVersion"] == "0.7.7"


@pytest.mark.parametrize("held", _NOT_WRITTEN)
def test_an_import_from_code_says_it_for_each_contract_and_shows_it_as_a_proposal(
    held: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture
) -> None:
    _code(tmp_path)
    _default(monkeypatch, "0.7.7")
    assert _fluid(capfd, *_from_code("pyspark"))[0] == 0
    for path in Path("contracts").glob("*.yaml"):
        _renamed(path, held)

    _code_, said = _fluid(capfd, *_from_code("pyspark", "--check"))
    assert "written for" not in said
    _code_, said = _fluid(capfd, *_from_code("pyspark", "--dry-run"))
    assert said.count(f"{_NOT_WRITTEN[held]}: would be written for 0.7.7.") == 2, said
    code, said = _fluid(capfd, *_from_code("pyspark", "--force"))

    assert code == 0 and said.count(f"{_NOT_WRITTEN[held]}: written for 0.7.7.") == 2, said
    assert "would be written for" not in said


def test_the_directory_scan_says_a_version_it_does_not_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture
) -> None:
    (tmp_path / "loans.sql").write_text("select 1 as id\n", encoding="utf-8")
    _default(monkeypatch, "0.7.7")
    assert _fluid(capfd, "import", "--yes")[0] == 0
    (written,) = sorted(tmp_path.glob("*.fluid.yaml"))
    _renamed(written, "0.8.0-preview.1")

    code, said = _fluid(capfd, "import", "--yes", "--force")

    assert code == 0, said
    assert said.count("which an import does not write yet: written for 0.7.7.") == 1, said


def test_an_import_says_why_a_known_version_is_not_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture
) -> None:
    argv = _dbt(tmp_path, percentile=True)
    _default(monkeypatch, "0.7.5")
    _fluid(capfd, *argv)
    _default(monkeypatch, "0.7.7")

    _code_, said = _fluid(capfd, *argv, "--force")

    line = "names 0.7.5, which has no place for part of what the source says: written for 0.7.7."
    assert said.count(line) == 1, said


def test_an_odcs_document_that_records_another_version_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture
) -> None:
    _default(monkeypatch, "0.7.6")
    argv = _odcs_with_a_column_rule(tmp_path, "0.7.6")
    assert _fluid(capfd, *argv, "--force")[0] == 0
    authored = _written()
    del authored["extensions"]
    Path("out.fluid.yaml").write_text(yaml.safe_dump(authored, sort_keys=False), "utf-8")
    export = ["generate", "standard", "out.fluid.yaml", "--format", "odcs", "--out", "back.yaml"]
    assert main(export) == 0
    _renamed(Path("out.fluid.yaml"), "0.7.5")

    argv = ["odcs", "import", "back.yaml", "--output", "out.fluid.yaml", "--force"]
    code, said = _fluid(capfd, *argv)

    assert code == 0, said
    line = "out.fluid.yaml names 0.7.5, but the source records its own version: written for 0.7.6."
    assert said.count(line) == 1, said


@pytest.mark.parametrize("there", [None, "id: loans\n", "- a list\n", "fluidVersion: [1]\n"])
def test_a_file_that_names_no_version_says_nothing(
    there: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture
) -> None:
    argv = _singer(tmp_path)
    _default(monkeypatch, "0.7.7")
    if there is not None:
        Path("out.fluid.yaml").write_text(there, encoding="utf-8")

    code, said = _fluid(capfd, *argv, "--force")

    assert code == 0, said
    assert "written for" not in said and "Kept fluidVersion" not in said
