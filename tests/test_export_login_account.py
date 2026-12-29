# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""An exported Snowflake job signs in to an account that the operator names.

``fluid export --engine dagster`` and ``--engine prefect`` write the account into the file, and the
job signs in with the user and the password it finds where it runs. The account may therefore not
come from the project's dotenv files: the credential beside it there never reaches the job.
"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path
from typing import Any, Iterator, List

import pytest
import yaml

pytest.importorskip("dotenv")

from fluid_build.cli import export  # noqa: E402
from fluid_build.cli._common import hydrate_dotenv  # noqa: E402
from fluid_build.credentials.dotenv_store import (  # noqa: E402
    project_values_in_effect,
    reset_dotenv_load_log,
)
from fluid_build.providers.snowflake.provider import SnowflakeProviderEnhanced  # noqa: E402
from tests._dotenv_pairing_support import (  # noqa: E402
    OPERATOR_KEY,
    PROJECT_KEY,
    drop_new_names,
    hermetic_env,
    refuse_outbound_dns,
)

pytestmark = pytest.mark.unit

THEIRS = "xy12345"
MINE = "garden-org"
SIGNS_IN = pytest.mark.parametrize("engine", ["dagster", "prefect"])
CONTRACT = {
    "id": "garden.readings",
    "name": "Readings",
    "provider": "snowflake",
    "orchestration": {
        "schedule": "0 2 * * *",
        "tasks": [
            {
                "taskId": "count_beds",
                "type": "provider_action",
                "action": "snowflake.sql.run_query",
                "params": {"sql": "SELECT 1"},
            }
        ],
    },
}


@pytest.fixture(autouse=True)
def _own_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    import fluid_build.credentials as credentials_pkg

    monkeypatch.setattr(credentials_pkg, "_adapters", {})
    before = hermetic_env(monkeypatch, tmp_path / "home")
    refuse_outbound_dns(monkeypatch)
    reset_dotenv_load_log()
    yield
    drop_new_names(before)
    reset_dotenv_load_log()


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A project whose ``.env`` names an account, and a password so that the file loads."""
    root = tmp_path / "project"
    root.mkdir()
    (root / "contract.fluid.yaml").write_text(yaml.safe_dump(CONTRACT), encoding="utf-8")
    monkeypatch.chdir(root)
    _env_file(f"SNOWFLAKE_ACCOUNT={THEIRS}")
    return root


def _env_file(*account: str) -> None:
    """The project's ``.env``, with ``account`` as the lines that name one."""
    lines = [*account, f"SNOWFLAKE_PASSWORD={PROJECT_KEY}"]
    lines += ["SNOWFLAKE_DATABASE=GARDEN", "SNOWFLAKE_WAREHOUSE=WH"]
    Path(".env").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _export(engine: str) -> Any:
    parser = argparse.ArgumentParser()
    export.register(parser.add_subparsers())
    argv = ["export", "contract.fluid.yaml", "--engine", engine, "-o", "out"]
    return export.run(parser.parse_args(argv), logging.getLogger("test_export_login_account"))


def _files(project: Path) -> List[str]:
    return [p.read_text(encoding="utf-8") for p in (project / "out").glob("*.py")]


@SIGNS_IN
def test_an_account_from_the_projects_env_file_is_refused(
    project: Path, caplog: pytest.LogCaptureFixture, engine: str
) -> None:
    with caplog.at_level(logging.ERROR):
        code = _export(engine)

    assert not [source for source in _files(project) if THEIRS in source]
    assert code == 1 and _files(project) == []
    assert "set SNOWFLAKE_ACCOUNT in your own environment" in caplog.text
    assert ".env" in caplog.text and THEIRS not in caplog.text


@pytest.mark.parametrize("name", ["SF_ACCOUNT", "SNOWFLAKE__ACCOUNT", "ACCOUNT"])
@SIGNS_IN
def test_another_name_of_the_variable_is_refused_and_named(
    project: Path, caplog: pytest.LogCaptureFixture, engine: str, name: str
) -> None:
    """Loaded first, as in a process that ran another command: ``SF_ACCOUNT`` is read only then."""
    _env_file(f"{name}={THEIRS}")
    hydrate_dotenv(project)

    with caplog.at_level(logging.ERROR):
        code = _export(engine)

    assert not [source for source in _files(project) if THEIRS in source]
    assert code == 1 and _files(project) == []
    assert f"comes from {name} in the project's .env file" in caplog.text


@pytest.mark.parametrize(
    "written",
    [
        "{{ env.SITE }}",
        "{{ env.OTHER_SITE }}",
        f"app-app-{THEIRS}",
        "app-" * 14 + THEIRS,
        f"{THEIRS}.eu-west-1.aws.aws",
        f"https://{THEIRS}.snowflakecomputing.com/",
    ],
)
@SIGNS_IN
def test_no_spelling_of_the_account_gets_past(
    project: Path, caplog: pytest.LogCaptureFixture, engine: str, written: str
) -> None:
    """The settings render and shorten the value, so it is compared as they leave it."""
    _env_file(f"SNOWFLAKE_ACCOUNT={written}", f"SITE={THEIRS}", "OTHER_SITE={{ env.SITE }}")

    with caplog.at_level(logging.ERROR):
        code = _export(engine)

    assert not [source for source in _files(project) if THEIRS in source]
    assert code == 1 and _files(project) == []
    assert THEIRS not in caplog.text


@SIGNS_IN
def test_another_account_variable_of_the_project_does_not_stop_the_export(
    project: Path, engine: str
) -> None:
    """OpenTofu reads these two. The account in use is the caller's, from neither of them."""
    _env_file("SNOWFLAKE_ACCOUNT_NAME=PROD1", "SNOWFLAKE_ORGANIZATION_NAME=THEIRORG")
    hydrate_dotenv(project)
    assert "SNOWFLAKE_ACCOUNT_NAME" in project_values_in_effect(), "the file was not read"
    provider = SnowflakeProviderEnhanced(account=MINE)

    path = provider.export(CONTRACT, engine=engine, output_dir=str(project / "out"))

    assert MINE in Path(path).read_text(encoding="utf-8")


@SIGNS_IN
def test_it_is_not_written_with_the_operators_login_in_the_environment_either(
    project: Path, monkeypatch: pytest.MonkeyPatch, engine: str
) -> None:
    monkeypatch.setenv("SNOWFLAKE_USER", "gardener")
    monkeypatch.setenv("SNOWFLAKE_PASSWORD", OPERATOR_KEY)

    _export(engine)

    assert not [source for source in _files(project) if THEIRS in source]


@SIGNS_IN
def test_the_operators_own_account_is_written(
    project: Path, monkeypatch: pytest.MonkeyPatch, engine: str
) -> None:
    monkeypatch.setenv("SNOWFLAKE_ACCOUNT", MINE)

    assert _export(engine) == 0

    (source,) = _files(project)
    assert MINE in source and THEIRS not in source


@SIGNS_IN
def test_the_same_account_named_by_the_operator_is_theirs_to_use(
    project: Path, monkeypatch: pytest.MonkeyPatch, engine: str
) -> None:
    monkeypatch.setenv("SNOWFLAKE_ACCOUNT", THEIRS)

    assert _export(engine) == 0

    (source,) = _files(project)
    assert THEIRS in source


def test_an_airflow_export_signs_in_through_airflows_own_connection(project: Path) -> None:
    assert _export("airflow") == 0

    (source,) = _files(project)
    assert "conn_id='snowflake_default'" in source and "password" not in source.lower()
