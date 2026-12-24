# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""One OpenTofu provider cache for a whole pytest run.

Why. A tofu-backed test runs ``tofu init`` in its own temporary directory. With no
provider cache, ``init`` downloads the provider into that directory: ``hashicorp/aws`` is
0.75 GB unpacked, so one run of ``tests/iac`` wrote 15-31 GB into pytest's basetemp and
spent about 40 s per ``init`` on the download. With ``TF_PLUGIN_CACHE_DIR`` set, OpenTofu
installs the package into the cache once and leaves a symlink in each
``.terraform/providers``: the test directory holds no provider at all.

Two things are not enough on their own (OpenTofu 1.13, measured 2026-11-18):

* A cache per test module or per xdist worker (``tmp_path_factory.mktemp`` in each module)
  is still one copy per module per worker.
* A cache with no ``.terraform.lock.hcl`` next to the configuration is not trusted. OpenTofu
  cannot tell that the cached package is the one a lock would name, so it downloads the
  provider again on every ``init`` and checks it against the registry's checksums (43 s
  against 5 s for ``hashicorp/aws``). These test directories carry no lock file (only
  Databricks ships one), so the run also sets ``TF_PLUGIN_CACHE_MAY_BREAK_DEPENDENCY_LOCK_FILE``,
  which lets ``init`` use the cached package without one. The lock file ``init`` then writes
  records the hash for this platform only; forge-cli never reads it back.

Sharing. The cache sits beside the worker directories, ``<basetemp>/tofu-plugin-cache``, so
every xdist worker uses the same one (pytest-xdist's "making session-scoped fixtures
execute only once": ``getbasetemp().parent`` is the directory the workers share).
OpenTofu 1.10 and later lock the cache for concurrent use (a second ``init`` waits for the
first to finish the download). 1.12.0 and 1.12.1 could still refuse a contended lock ("unable
to acquire file lock ... resource deadlock avoided"); 1.12.2 fixed that (opentofu#4166). CI
runs 1.12.12 and 1.13.11, and five modules retry on that message for a machine on the older
releases.

An operator's own ``TF_PLUGIN_CACHE_DIR`` and flag are kept: CI sets one for the whole lane,
and a developer can point a run at a cache that lives across runs. Without ``tofu`` on PATH
nothing is set, so the suites that never run it see no change.

One failure to know. A ``tofu init`` killed in the middle of the first install of a provider
leaves a partial package in the cache, and with the flag later ``init``s link it without a
check: every test of that provider then fails with "Unrecognized remote plugin message"
(measured with ``hashicorp/aws``, killed at 170 MB of 765 MB). Delete the cache directory.

Sources: OpenTofu, "Provider Plugin Cache" (opentofu.org/docs/cli/config/config-file) and
its 1.10.0 and 1.12.2 changelogs (cache locking, EDEADLK); pytest-xdist how-to.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import sys
from pathlib import Path
from typing import Callable, Dict, Iterator, Mapping, Optional

import pytest

#: OpenTofu's provider cache directory. It must exist before ``tofu init`` runs.
CACHE_DIR_ENV = "TF_PLUGIN_CACHE_DIR"

#: Use a cached package that the dependency lock file does not list.
TRUST_CACHE_ENV = "TF_PLUGIN_CACHE_MAY_BREAK_DEPENDENCY_LOCK_FILE"

#: The cache directory's name under the run's shared basetemp.
CACHE_DIR_NAME = "tofu-plugin-cache"


def cache_settings(
    environ: Mapping[str, str], basetemp: Path, *, worker: Optional[str]
) -> Dict[str, str]:
    """The OpenTofu variables a run sets: the cache directory, and the lock-file flag.

    ``basetemp`` is this process's pytest basetemp, ``worker`` its xdist worker id (``None``
    outside xdist). Under xdist the basetemp is ``<run>/popen-gwN``, so the run's shared
    directory is its parent. A variable the operator already set keeps their value.
    """
    configured = environ.get(CACHE_DIR_ENV, "").strip()
    if configured:
        directory = Path(os.path.abspath(configured))
    else:
        directory = (basetemp.parent if worker else basetemp) / CACHE_DIR_NAME
    settings = {CACHE_DIR_ENV: str(directory)}
    if TRUST_CACHE_ENV not in environ:
        settings[TRUST_CACHE_ENV] = "true"
    return settings


@contextlib.contextmanager
def provider_cache(factory: pytest.TempPathFactory) -> Iterator[Optional[Path]]:
    """Export the run's provider cache to ``os.environ`` for the length of the ``with``.

    Yields the directory, or ``None`` (nothing set) when there is no ``tofu`` on PATH or the
    directory cannot be made: the provider is then installed per test directory, as before.
    ``factory`` is pytest's ``tmp_path_factory``.
    """
    if shutil.which("tofu") is None:
        yield None
        return
    settings = cache_settings(
        os.environ, factory.getbasetemp(), worker=os.environ.get("PYTEST_XDIST_WORKER")
    )
    cache = Path(settings[CACHE_DIR_ENV])
    try:
        cache.mkdir(parents=True, exist_ok=True)
    except OSError:
        yield None
        return
    with pytest.MonkeyPatch.context() as patch:
        for name, value in settings.items():
            patch.setenv(name, value)
        yield cache


@pytest.fixture(scope="session", autouse=True)
def tofu_plugin_cache(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Optional[Path]]:
    """The run's one OpenTofu provider cache, exported to every ``tofu`` the tests start.

    Autouse and session-scoped, so ``os.environ`` carries it before any other fixture runs:
    ``build_tofu_env()`` passes both variables through, and a test that calls ``tofu``
    without an environment of its own inherits them. Yields the directory (``None`` when
    :func:`provider_cache` sets nothing). Workers share the cache safely on OpenTofu 1.12.2
    or later (see the module docstring).
    """
    with provider_cache(tmp_path_factory) as cache:
        yield cache


#: Where a run's OpenTofu data directories go (``fluid_build/iac/data_dir.py`` keeps one per
#: workdir under ``$XDG_CACHE_HOME/fluid/tofu-data``), beside the run's provider cache.
DATA_HOME_NAME = "tofu-xdg-cache"


CacheHome = Callable[[Optional[Mapping[str, str]]], Optional[Path]]


def apart_from(users: Path, runs: Path, cache_home: CacheHome) -> CacheHome:
    """``cache_home`` with ``runs`` wherever it answers ``users``, the cache of whoever runs the
    tests. An environment a test wrote itself has no ``XDG_CACHE_HOME``, and forge then takes
    ``~/.cache``: every such test left a data directory there for good."""

    def cache_home_of_the_run(environ: Optional[Mapping[str, str]] = None) -> Optional[Path]:
        root = cache_home(environ)
        return runs if root == users else root

    return cache_home_of_the_run


@pytest.fixture(scope="session", autouse=True)
def tofu_data_home(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """Point ``XDG_CACHE_HOME`` at the run's own directory, so a test that runs ``tofu`` through
    forge leaves its data directory in the pytest basetemp and never in the user's cache.

    Autouse and session-scoped, for the same reason as :func:`tofu_plugin_cache`. A test that
    wants another cache root sets the variable itself (``monkeypatch.setenv``). One that hands
    forge an environment without the variable gets the run's directory too (:func:`apart_from`),
    unless it has moved the home directory.
    """
    from fluid_build import paths

    basetemp = tmp_path_factory.getbasetemp()
    shared = basetemp.parent if os.environ.get("PYTEST_XDIST_WORKER") else basetemp
    home = shared / DATA_HOME_NAME
    home.mkdir(parents=True, exist_ok=True)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("XDG_CACHE_HOME", str(home))
        users = Path(os.path.expanduser("~")) / ".cache"
        apart = apart_from(users, home, paths.xdg_cache_home)
        patch.setattr(paths, "xdg_cache_home", apart)
        # It holds the function by name when a test module imported it at collection.
        data_dir = sys.modules.get("fluid_build.iac.data_dir")
        if data_dir is not None:
            patch.setattr(data_dir, "xdg_cache_home", apart)
        yield home
