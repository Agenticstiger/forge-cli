# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Generated pipelines and jobs ask for the names of what they create or read.

A pipeline whose contract leaves one out is refused. A job template, which the user completes,
stops with a sentence until its paths are filled in.
"""

from __future__ import annotations

import json
import logging
import re
import sys
from pathlib import Path
from types import ModuleType
from typing import Any, Dict
from unittest.mock import MagicMock

import pytest

from fluid_build._contract_loader import resolve_contract_env_templates
from fluid_build.cli.init_scan import generate_contracts_from_scan
from fluid_build.engines import get_engine
from fluid_build.providers.base import ProviderError
from fluid_build.providers.gcp.provider import GcpProvider
from fluid_build.providers.gcp.util import config as gcp_config
from fluid_build.schedulers import get_scheduler
from fluid_build.schedulers.airflow._config import resolve_provider_config

pytestmark = pytest.mark.unit

NAMED = [
    ("gcp.bigquery.create_dataset", "dataset_id"),
    ("gcp.gcs.create_bucket", "bucket"),
    ("gcp.gcs.ensure_bucket", "bucket"),
    ("gcp.pubsub.create_topic", "topic"),
]


def _pipeline(action: str, params: Any) -> Dict[str, Any]:
    task = {
        "taskId": "make-beds",
        "type": "provider_action",
        "action": action,
        "params": params,
    }
    return {
        "id": "garden.readings",
        "name": "Readings",
        "provider": "gcp",
        "orchestration": {"schedule": "0 2 * * *", "tasks": [task]},
    }


@pytest.mark.parametrize("engine", ["airflow", "dagster", "prefect"])
@pytest.mark.parametrize(("action", "setting"), NAMED)
def test_an_export_needs_the_name_of_what_it_makes(
    tmp_path: Path, engine: str, action: str, setting: str
) -> None:
    provider = GcpProvider(project="garden-dev", region="europe-west1")
    for unset in (None, {}, {setting: None}, {setting: ""}):
        with pytest.raises(ProviderError) as refused:
            provider.export(_pipeline(action, unset), engine=engine, output_dir=str(tmp_path))
        assert "'make-beds'" in str(refused.value) and f"params.{setting}" in str(refused.value)
    assert not list(tmp_path.iterdir()), "nothing is written"
    named = _pipeline(action, {setting: "garden_beds"})
    source = Path(provider.export(named, engine=engine, output_dir=str(tmp_path))).read_text(
        encoding="utf-8"
    )
    compile(source, "exported.py", "exec")
    assert "garden_beds" in source


@pytest.mark.parametrize("name", ["dagster", "prefect"])
def test_a_generated_schedule_needs_its_names(name: str) -> None:
    scheduler = get_scheduler(name)
    project = {"project": "garden-dev", "region": "europe-west1"}
    unnamed = _pipeline("gcp.bigquery.create_dataset", {})
    with pytest.raises(ValueError, match=r"make-beds .*params\.dataset_id"):
        scheduler.generate(unnamed, provider="gcp", provider_config=project)
    complete = _pipeline("gcp.bigquery.create_dataset", {"dataset_id": "garden_beds"})
    with pytest.raises(ValueError, match="GOOGLE_CLOUD_PROJECT"):
        scheduler.generate(complete, provider="gcp", provider_config={"region": "europe-west1"})
    [source] = scheduler.generate(complete, provider="gcp", provider_config=project).values()
    compile(source, "schedule.py", "exec")
    assert "garden-dev" in source and "garden_beds" in source


def _at(*projects: Any) -> Dict[str, Any]:
    bindings = [{"platform": "gcp", "location": {"project": name}} for name in projects]
    return {"exposes": [{"binding": binding} for binding in bindings]}


#: An account of another cloud, which an expose names under the same key.
_ELSEWHERE = {"binding": {"platform": "aws", "location": {"project": "123456789012"}}}


@pytest.mark.parametrize(
    ("contract", "project"),
    [
        (_at("garden-dev"), "garden-dev"),
        (_at("garden-dev", "garden-dev", None), "garden-dev"),
        (_at("garden-dev", "garden-prod"), None),  # which of them runs the file is not known
        (_at("{{ env.GARDEN }}"), None),
        ({"exposes": [_ELSEWHERE]}, None),
        ({"exposes": [*_at("garden-dev")["exposes"], _ELSEWHERE]}, "garden-dev"),
        ({"exposes": [{"binding": None}, None]}, None),
        ({}, None),
    ],
)
def test_the_project_of_a_schedule_comes_from_the_contract_when_no_setting_names_one(
    contract: Dict[str, Any], project: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("GOOGLE_CLOUD_PROJECT", "FLUID_PROJECT", "GCLOUD_PROJECT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(gcp_config, "_get_adc_project", lambda: None)
    assert resolve_provider_config("gcp", contract).get("project") == project
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "garden-ops")
    assert resolve_provider_config("gcp", contract)["project"] == "garden-ops"


# Job templates.

JOB = {
    "id": "garden.readings",
    "name": "Readings",
    "exposes": [
        {"exposeId": "readings", "contract": {"schema": [{"name": "bed_id", "type": "string"}]}}
    ],
}


def _job(engine: str) -> Dict[str, str]:
    build = {"id": "load", "pattern": "embedded-logic", "engine": engine, "properties": {}}
    return get_engine(engine).generate(JOB, build)


@pytest.fixture()
def cloud(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """The libraries the jobs import, recorded: any use of them is a call on this mock."""
    used = MagicMock()
    for name in (
        "pyspark pyspark.sql pyspark.sql.types pyspark.context awsglue awsglue.context "
        "awsglue.job awsglue.transforms awsglue.utils awsglue.dynamicframe apache_beam "
        "apache_beam.options apache_beam.options.pipeline_options"
    ).split():
        module = ModuleType(name)
        module.__getattr__ = lambda attr: getattr(used, attr)  # type: ignore[method-assign]
        module.__all__ = ["ApplyMapping"]  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, name, module)
    used.DoFn = object
    monkeypatch.setattr(sys, "argv", ["job.py"])
    return used


def _run(source: str) -> None:
    exec(compile(source, "job.py", "exec"), {"__name__": "__main__"})


@pytest.mark.parametrize(
    ("engine", "file", "settings"),
    [
        ("spark", "spark_job.py", ("INPUT_PATH", "OUTPUT_PATH")),
        ("glue", "glue_job.py", ("OUTPUT_PATH",)),
        ("dataflow", "pipeline.py", ("--input", "--output")),
    ],
)
def test_a_job_stops_until_its_paths_are_filled_in(
    engine: str,
    file: str,
    settings: Any,
    cloud: MagicMock,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as stopped:
        _run(_job(engine)[file])
    said = f"{stopped.value} {capsys.readouterr().err}"
    assert stopped.value.code not in (0, None)
    assert all(setting in said for setting in settings)
    assert not cloud.mock_calls, "nothing was read, written or started"


@pytest.mark.parametrize(("engine", "file"), [("spark", "spark_job.py"), ("glue", "glue_job.py")])
def test_a_job_with_its_paths_filled_in_uses_them(engine: str, file: str, cloud: MagicMock) -> None:
    _run(_job(engine)[file].replace("<your-bucket>", "garden-dev"))
    assert "garden-dev/" in str(cloud.mock_calls)


def test_a_dataform_project_without_a_project_names_none() -> None:
    [config] = [text for name, text in _job("dataform").items() if name.endswith("dataform.json")]
    assert json.loads(config)["defaultDatabase"] == "<your-project>"
    build = {"id": "load", "pattern": "embedded-logic", "properties": {"project": "garden-dev"}}
    named = get_engine("dataform").generate(JOB, build)
    assert '"defaultDatabase": "garden-dev"' in "\n".join(named.values())


@pytest.mark.parametrize("found", [{}, {"target_database": None}, {"target_database": ""}])
def test_a_scanned_contract_reads_the_project_from_the_users_setting(
    found: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    results = {
        "project_type": "sql",
        "metadata": {"target_schema": "garden", "target_table": "beds", **found},
    }
    [contract] = generate_contracts_from_scan(results, "gcp", logging.getLogger("test"))
    location = contract["exposes"][0]["binding"]["location"]
    assert location["project"] == "{{ env.GOOGLE_CLOUD_PROJECT }}"
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "garden-dev")
    filled = resolve_contract_env_templates(contract)
    assert filled["exposes"][0]["binding"]["location"]["project"] == "garden-dev"


@pytest.mark.parametrize("engine", ["spark", "glue", "dataflow"])
def test_a_bucket_in_a_template_cannot_exist(engine: str) -> None:
    text = "\n".join(_job(engine).values())
    buckets = set(re.findall(r"(?:s3a?|gs)://([^/\s\"']+)", text))
    assert buckets == {"<your-bucket>"}
