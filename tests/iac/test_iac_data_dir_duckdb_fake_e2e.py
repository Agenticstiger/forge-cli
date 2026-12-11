# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A workspace that ran ``fluid apply`` through OpenTofu with a shared plugin cache, then a
local DuckDB connection in it, through the real ``fluid`` CLI and ``tofu`` against the
in-process Databricks stand-in (``_fake_databricks.py``).

With ``TF_PLUGIN_CACHE_DIR`` set, OpenTofu links each installed provider into
``<workdir>/.terraform/providers``, and the DuckDB link walk refuses a granted folder holding a link
that leads outside it. forge keeps OpenTofu's data outside the project
(``fluid_build/iac/data_dir.py``), so the workspace holds no link and the connection opens. The
upgrade row plays an older release (its data in the workdir's own ``.terraform``, which
``TF_DATA_DIR=.terraform`` gives, relative to the workdir): that workspace is refused, and the
next apply under this release leaves it with no old folder, no link and an open connection.

The DuckDB version is the one installed; CI runs this file on both ends of the supported range
(the DuckDB floor job).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterator, List

import pytest

pytest.importorskip("duckdb")

from fluid_build.iac import runner  # noqa: E402
from fluid_build.iac.providers import databricks_enforce  # noqa: E402
from fluid_build.providers import _duckdb_sandbox as sandbox  # noqa: E402
from fluid_build.providers._duckdb_sandbox import (  # noqa: E402
    DuckDBAllowlist,
    DuckDBSandboxError,
    secure_duckdb_connect,
)

from ._databricks_cli import (  # noqa: E402,F401 -- plugin_cache is a fixture
    apply_contract,
    isolate_workspace,
    make_contract,
    plugin_cache,
    write_contract,
)
from ._fake_databricks import FakeDatabricks  # noqa: E402

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.databricks,
    pytest.mark.skipif(runner.tofu_path() is None, reason="tofu binary not installed"),
    pytest.mark.skipif(
        not hasattr(os, "symlink") or os.name == "nt", reason="needs POSIX symbolic links"
    ),
]


@pytest.fixture(autouse=True)
def _no_earlier_check_stands() -> None:
    sandbox._CLEAN_CHECKS.clear()


@pytest.fixture
def fake() -> Iterator[FakeDatabricks]:
    server = FakeDatabricks().start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture
def workspace(monkeypatch, tmp_path: Path, fake: FakeDatabricks, plugin_cache: str) -> Path:
    root = tmp_path / "workspace"
    root.mkdir()
    system_tmp = os.environ.get("TMPDIR")
    isolate_workspace(
        monkeypatch,
        root,
        host=fake.endpoint,
        warehouse_id=fake.warehouse_id,
        plugin_cache=plugin_cache,
    )
    monkeypatch.setattr(databricks_enforce, "default_client", fake.client)
    # The isolated environment puts HOME (and TMPDIR) inside the workspace, which makes the folder a
    # broad one that the link walk never lists; a real project keeps both elsewhere.
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    if system_tmp is None:
        monkeypatch.delenv("TMPDIR", raising=False)
    else:
        monkeypatch.setenv("TMPDIR", system_tmp)
    # The user cache, outside the workspace the connection is granted.
    cache_home = tmp_path / "user-cache"
    cache_home.mkdir()
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache_home))
    monkeypatch.delenv("TF_DATA_DIR", raising=False)
    return root


def _links_under(root: Path) -> List[str]:
    found = []
    for base, dirs, files in os.walk(root, followlinks=False):
        found += [
            os.path.relpath(os.path.join(base, n), root)
            for n in (*dirs, *files)
            if os.path.islink(os.path.join(base, n))
        ]
    return found


def _open(workspace: Path):
    return secure_duckdb_connect(":memory:", allow=DuckDBAllowlist.none().with_dirs(workspace))


def test_a_workspace_that_applied_with_a_shared_plugin_cache_opens_a_local_connection(
    workspace, fake, capfd
):
    assert os.environ.get("TF_PLUGIN_CACHE_DIR"), "the run's shared cache is set"
    path = write_contract(workspace, make_contract())
    rc, out = apply_contract(capfd, path)
    assert rc == 0, out
    assert list(fake.tables), "the apply ran"

    assert _links_under(workspace) == []
    assert not list(workspace.rglob(".terraform"))
    _open(workspace).close()


def test_an_older_release_s_workspace_is_refused_and_the_next_apply_leaves_it_open(
    workspace, fake, capfd, monkeypatch
):
    path = write_contract(workspace, make_contract())
    # An older release: tofu's data in the workdir's own .terraform (relative to the workdir).
    monkeypatch.setenv("TF_DATA_DIR", ".terraform")
    rc, out = apply_contract(capfd, path)
    assert rc == 0, out
    old = list(workspace.rglob(".terraform"))
    assert old and _links_under(workspace), "the old layout holds provider links"
    sandbox._CLEAN_CHECKS.clear()  # a clean check stands for 15 seconds, and the apply may have made one
    with pytest.raises(DuckDBSandboxError) as refused:
        _open(workspace).close()
    assert ".terraform" in refused.value.what

    # This release: no TF_DATA_DIR of the operator's, the same contract, applied again.
    monkeypatch.delenv("TF_DATA_DIR")
    sandbox._CLEAN_CHECKS.clear()
    rc, out = apply_contract(capfd, path)
    assert rc == 0, out
    assert not list(workspace.rglob(".terraform"))
    assert _links_under(workspace) == []
    sandbox._CLEAN_CHECKS.clear()
    _open(workspace).close()
    assert fake.tables, "the state carried over: the second apply changed nothing"
