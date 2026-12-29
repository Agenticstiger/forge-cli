# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

# tests/conftest.py
"""
Pytest configuration and shared fixtures for FLUID tests.
"""

import argparse
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
import warnings
from unittest.mock import MagicMock, Mock, patch

import pytest

from tests._infrastructure import aws_folder_watch

# ── DuckDB extensions: installed once, before the xdist workers start ──
#
# INSTALL writes an extension into the folder every DuckDB on the machine shares
# (~/.duckdb/extensions/<version>/<platform>), through a temporary file and its metadata, each
# locked while it is written. On DuckDB 1.5, a connection that lists the extensions meanwhile
# reads that metadata too, and fails with "Could not set lock on file
# ...duckdb_extension.tmp-<uuid>.duckdb_extension.info". The sandbox lists them
# (duckdb_extensions()) on every connection it opens, so under xdist one worker's first INSTALL
# failed an unrelated test on another. The controller installs the extensions the suite uses
# before any worker starts, and a test's INSTALL then finds the extension and writes nothing.
# The installs run in a child process with a deadline: the first one that fails (no network, no
# build for this platform) ends them, a repository that does not answer costs at most the
# deadline, and the tests install what they still need, as before.

#: The DuckDB extensions the suite's tests install. A test that installs another one adds it
#: here. A connection opened with a TimeZone option installs icu too, even where icu is built
#: in: pin the zone once connected instead (fluid_build/providers/_duckdb_compat.py).
_SUITE_DUCKDB_EXTENSIONS = ("httpfs", "sqlite", "postgres", "mysql", "azure", "aws")

#: How long the controller waits for those installs, in seconds.
_DUCKDB_INSTALL_DEADLINE_S = 60

#: Installs each extension named on its command line, and stops at the first that fails.
_DUCKDB_INSTALL_SCRIPT = """
import sys

import duckdb

con = duckdb.connect()
for name in sys.argv[1:]:
    con.execute(f"INSTALL {name}")
"""


def pytest_configure(config):
    """Install the suite's DuckDB extensions in the xdist controller (see above)."""
    _install_duckdb_extensions_before_workers(config)


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node):
    """xdist: tell each worker where the controller keeps the run's timeline.

    The hook belongs to the optional xdist plugin: marked optional, a run without xdist collects."""
    node.workerinput["fluid_test_timeline"] = _timeline_for(node.config)


def _install_duckdb_extensions_before_workers(config) -> None:
    if hasattr(config, "workerinput") or not getattr(config.option, "numprocesses", 0):
        return  # a worker, which the controller served, or a run with no workers to race
    try:
        subprocess.run(
            [sys.executable, "-c", _DUCKDB_INSTALL_SCRIPT, *_SUITE_DUCKDB_EXTENSIONS],
            capture_output=True,
            timeout=_DUCKDB_INSTALL_DEADLINE_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        pass  # the tests install what they still need, as before


# ── Root-logger isolation: no test may leak global logging state ──────
#
# Several production entry points (structured_logging.configure_structured_logging,
# structured_logging.configure_structured_logging, the CLI's main()) replace the ROOT logger's
# handlers wholesale.  A test that exercises them used to leak that
# configuration into every later test on the same worker — including a
# StreamHandler bound to the (soon closed) captured stderr.  Combined with
# the mcp SDK's per-message warning recording, a leaked utcnow-warning
# formatter produced an unbounded warning-amplification loop that hung CI
# workers for the full pytest-timeout budget (the "[gwN] node down" flake).
# Snapshot and restore root handlers/level/filters around every test so the
# leak class is dead regardless of which test forgets to clean up.
@pytest.fixture(autouse=True)
def _restore_root_logging():
    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    saved_filters = list(root.filters)
    yield
    root.handlers[:] = saved_handlers
    root.setLevel(saved_level)
    root.filters[:] = saved_filters


@pytest.fixture
def mock_logger():
    """Provide a mock logger for testing."""
    logger = MagicMock()
    logger.info = Mock()
    logger.debug = Mock()
    logger.warning = Mock()
    logger.error = Mock()
    logger.exception = Mock()
    return logger


@pytest.fixture
def make_cli_args():
    """Factory fixture: build an argparse.Namespace with sensible defaults.

    Usage::

        def test_something(make_cli_args):
            args = make_cli_args(contract="my.yaml", dry_run=True)
    """

    def _factory(**overrides):
        return argparse.Namespace(**overrides)

    return _factory


@pytest.fixture
def sample_contract():
    """Provide a sample FLUID contract for testing."""
    return {
        "id": "test-product",
        "version": "0.5.7",
        "name": "Test Data Product",
        "description": "A test data product",
        "exposes": [
            {
                "id": "customers",
                "name": "Customer Data",
                "location": {
                    "format": "bigquery_table",
                    "properties": {
                        "project": "test-project",
                        "dataset": "analytics",
                        "table": "customers",
                    },
                },
                "schema": {
                    "columns": [
                        {"name": "customer_id", "type": "STRING"},
                        {"name": "email", "type": "STRING"},
                        {"name": "created_at", "type": "TIMESTAMP"},
                    ]
                },
            }
        ],
        "consumes": [],
        "accessPolicy": {
            "rules": [
                {
                    "role": "roles/bigquery.dataViewer",
                    "members": ["group:analytics-team@example.com"],
                }
            ]
        },
    }


@pytest.fixture
def sample_aws_contract():
    """Provide a sample AWS-specific contract."""
    return {
        "id": "aws-product",
        "version": "0.5.7",
        "name": "AWS Data Product",
        "exposes": [
            {
                "id": "raw-data",
                "location": {
                    "format": "s3",
                    "properties": {"bucket": "my-data-bucket", "prefix": "raw/"},
                },
            }
        ],
    }


@pytest.fixture
def sample_plan():
    """Provide a sample execution plan."""
    return {
        "provider": "gcp",
        "actions": [
            {
                "id": "action_1",
                "op": "bigquery.ensure_dataset",
                "dataset": "analytics",
                "location": "us",
            },
            {
                "id": "action_2",
                "op": "bigquery.ensure_table",
                "dataset": "analytics",
                "table": "customers",
            },
        ],
    }


@pytest.fixture
def mock_boto3_client():
    """Provide a mock boto3 client."""
    with patch("boto3.client") as mock_client:
        yield mock_client


@pytest.fixture
def mock_bigquery_client():
    """Provide a mock BigQuery client."""
    with patch("google.cloud.bigquery.Client") as mock_client:
        yield mock_client


@pytest.fixture
def deterministic_welcome_scan(monkeypatch):
    """Make ``run_welcome_scan`` return every probe's result, however slow the runner.

    The scan runs its probes in threads and discards any result that misses its
    1.0s wall-clock budget: right for a CLI prompt, wrong for a test that asserts
    on what a probe reports (workspace products, sample data, ...). On a loaded
    runner (coverage, ``-n auto``) a probe can overrun, its field keeps the
    "nothing detected" default, and the mode picker falls back to ``ai`` where
    the test expects ``from_product`` or ``refine``.

    The budget is lifted so nothing is dropped. The scan still returns as soon
    as every probe has finished, so wall-clock assertions are unaffected. The dbt
    probe is pointed at "no dbt installed" so the result does not depend on the
    host's dbt; tests of the dbt probe patch ``_resolve_dbt_executable`` themselves.

    Opt in with ``pytestmark = pytest.mark.usefixtures("deterministic_welcome_scan")``.
    """
    monkeypatch.setattr("fluid_build.cli._welcome_scan._TOTAL_TIMEOUT_S", 60.0)
    monkeypatch.setattr(
        "fluid_build.build_runners.dbt.runner._resolve_dbt_executable", lambda: None
    )


@pytest.fixture(autouse=True)
def _forget_filled_in_contract_text():
    """Take back what a test filled into a contract, for the tests after it.

    ``fluid_build.util.env_templates`` keeps for the process which text stands for which
    ``{{ env.NAME }}``, and a contract nobody rendered gets back what was filled into any other.
    A command has one contract. A test run has thousands: one that fills in ``snowflake`` for a
    platform would change the module a later test compares byte for byte. The module is not
    imported for this, since some tests look at what an import loads."""
    name = "fluid_build.util.env_templates"
    before = dict(getattr(sys.modules.get(name), "_FILLED", {}))
    yield
    filled = getattr(sys.modules.get(name), "_FILLED", None)
    if filled is not None:
        filled.clear()
        filled.update(before)


@pytest.fixture(autouse=True)
def _restore_policy_blocked_providers():
    """Take back the provider names a test's plugin policy removed.

    ``fluid_build.providers.POLICY_BLOCKED`` is kept for the process: a test that discovered
    providers under a blocklist left the names blocked for the tests after it. The module is
    not imported for this, as above."""
    name = "fluid_build.providers"
    before = set(getattr(sys.modules.get(name), "POLICY_BLOCKED", ()))
    yield
    blocked = getattr(sys.modules.get(name), "POLICY_BLOCKED", None)
    if blocked is not None and blocked != before:
        blocked.clear()
        blocked.update(before)


@pytest.fixture(autouse=True)
def _stop_leaked_monitoring_threads():
    """Drain every MonitoringSystem's background worker threads after each
    test.

    ``fluid_build.forge.core.monitoring.MonitoringSystem`` starts FOUR
    daemon workers (metric/log/alert processors + aggregator) in its
    ``__init__`` and only stops them on an explicit ``shutdown()``. Tests
    that construct instances directly — and never shut them down — leak
    4 threads each. Across the full suite that compounds into thousands of
    threads, each reserving ~8MB of virtual stack, which exhausts virtual
    address space and gets the process OOM-killed on Linux (this is what
    silently hung the 3.13/3.14 CI jobs at ~95% — low RSS, ~11GB VSZ,
    SIGKILL). Draining per-test keeps the live-thread count flat. Only
    acts when monitoring was actually imported during the test, so it
    costs nothing for the vast majority that never touch it.
    """
    import sys

    yield
    module = sys.modules.get("fluid_build.forge.core.monitoring")
    if module is not None:
        try:
            module._shutdown_all_monitors()
        except Exception:  # pragma: no cover — never fail teardown
            pass


@pytest.fixture(scope="session")
def _no_aws_folder(tmp_path_factory):
    """A folder with no AWS file in it."""
    return tmp_path_factory.mktemp("no-aws")


def _point_aws_at(folder, monkeypatch) -> None:
    from fluid_build.providers import _s3_credentials

    monkeypatch.setenv("AWS_CONFIG_FILE", str(folder / "config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(folder / "credentials"))
    # The token directories the resolver's lookup memory stamps.
    monkeypatch.setattr(
        _s3_credentials,
        "_WATCHED_DIRECTORIES",
        (str(folder / "sso-cache"), str(folder / "cli-cache")),
    )
    # The folder is the same for every test, so what one looked for in vain is not kept for the next.
    monkeypatch.setattr(_s3_credentials, "_nothing_found", {})


@pytest.fixture(autouse=True)
def _never_the_real_aws_folder(monkeypatch, _no_aws_folder):
    """No test reads the login in ``~/.aws``: not its two files, and not the token folders.

    These four are what leads forge and botocore to it (botocore's own SSO folders only through a
    profile in the two files), so the home folder stays where it is: many tests use it for something
    else, such as DuckDB's extensions. A test that needs a file of its own names it after this. A
    fixture of a module or a session runs before it. ``tests/iac`` replaces it, because some tests
    there use a real identity on purpose. ``_infrastructure/aws_folder_watch.py`` watches it.
    """
    _point_aws_at(_no_aws_folder, monkeypatch)


@pytest.fixture
def no_ambient_aws_identity(monkeypatch, _no_aws_folder):
    """No AWS identity from this machine: no keys, no profile, no config file, no metadata call.

    forge resolves the AWS chain itself (``providers/_s3_credentials.py``), so a test that builds
    an S3 secret would otherwise sign with whatever the host's profile or credential process
    gives, and print it in an assertion. A test that wants an identity sets one after this.
    """
    for var in (
        "AWS_PROFILE",
        "AWS_DEFAULT_PROFILE",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_SECURITY_TOKEN",
        "AWS_REGION",
        "AWS_DEFAULT_REGION",
        "AWS_ROLE_ARN",
        "AWS_WEB_IDENTITY_TOKEN_FILE",
        "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
        "AWS_CONTAINER_CREDENTIALS_FULL_URI",
        "AWS_DATA_PATH",
        "AWS_CSM_ENABLED",
        "AWS_CSM_HOST",
        "AWS_CREDENTIAL_FILE",
    ):
        monkeypatch.delenv(var, raising=False)
    _point_aws_at(_no_aws_folder, monkeypatch)
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")


@pytest.fixture(autouse=True)
def _hermetic_keyring():
    """Swap the OS keyring for a fresh in-memory backend in EVERY test.

    A unit test must never touch the real system keyring, for two
    reasons that bit us in CI:

    * **It can BLOCK INDEFINITELY.** On macOS the real backend's
      ``SecItemCopyMatching`` hangs on a locked/headless keychain — it
      *blocks*, it does not raise, so the ``try/except KeyringError`` in
      ``KeyringCredentialStore.get_credential`` cannot save us. Several
      code paths probe the keyring for a saved LLM key
      (``resolve_llm_config`` → ``_infer_provider_from_keyring``), so any
      test that exercises the copilot/judge stack could wedge. This is
      exactly what silently hung the 3.13/3.14 CI jobs for ~10 min until
      the runner cancelled them — and only intermittently, because
      ``pytest-randomly`` has to order such a test *before* any test that
      sets a provider env var (which would short-circuit the probe).
    * **It is non-deterministic.** A key saved on the contributor's real
      keychain would leak into ``_infer_provider_from_keyring`` and
      change behaviour between machines.

    A *fresh* in-memory backend per test makes keyring reads instant,
    credential-free, and isolated — no cross-test leakage. We use
    keyring's documented extension point (``set_keyring`` + a
    ``KeyringBackend`` subclass), the same isolation pattern keyring's
    own test suite and downstream tools (twine, poetry) use. Tests that
    patch ``...keyring_store.keyring`` directly are unaffected (they
    replace a different reference); tests that genuinely save+load a key
    get a working in-memory round-trip.
    """
    try:
        import keyring
        from keyring.backend import KeyringBackend
    except Exception:  # pragma: no cover — keyring not installed: nothing to block on
        yield
        return

    class _InMemoryKeyring(KeyringBackend):
        # ``priority`` is keyring's required backend-ranking attribute;
        # irrelevant here since we install this backend explicitly.
        priority = 1  # type: ignore[assignment]

        def __init__(self) -> None:
            super().__init__()
            self._store: dict = {}

        def get_password(self, service, username):
            return self._store.get((service, username))

        def set_password(self, service, username, password):
            self._store[(service, username)] = password

        def delete_password(self, service, username):
            self._store.pop((service, username), None)

    previous = keyring.get_keyring()
    keyring.set_keyring(_InMemoryKeyring())
    try:
        yield
    finally:
        keyring.set_keyring(previous)


@pytest.fixture(scope="session")
def _empty_fluid_home(tmp_path_factory):
    return tmp_path_factory.mktemp("no-fluid-home")


@pytest.fixture(autouse=True)
def _hermetic_saved_ai_config(monkeypatch, _empty_fluid_home):
    """No test reads the developer's saved ``fluid ai setup`` choice.

    Provider selection and ``fluid doctor`` read it through
    ``_ai_config_shared.load_ai_config``: the ``llm:`` section of the unified
    ``~/.fluid/config.yaml``, then ``~/.fluid/ai_config.json``. A contributor's
    own saved provider would change what a test resolves, as the OS keyring
    would without ``_hermetic_keyring``. Both default paths point into a
    per-test directory that does not exist, so nothing one test saves reaches
    another. A test that wants a saved choice patches ``load_ai_config`` or
    ``_CONFIG_FILE`` itself, or sets ``FLUID_CONFIG`` / ``FLUID_HOME``, which
    ``unified_config_path`` reads before the home default.
    """
    import os
    import sys
    import uuid

    home = _empty_fluid_home / uuid.uuid4().hex
    config_file = home / "ai_config.json"
    monkeypatch.setattr("fluid_build._ai_config_shared._CONFIG_FILE", config_file)
    ai_setup = sys.modules.get("fluid_build.cli.ai_setup")
    if ai_setup is not None:
        # The same object: ``ai_setup`` re-exports the constant, and its write
        # path reads it there.
        monkeypatch.setattr(ai_setup, "_CONFIG_FILE", config_file)
    if not (os.environ.get("FLUID_CONFIG") or os.environ.get("FLUID_HOME")):
        monkeypatch.setenv("FLUID_CONFIG", str(home / "config.yaml"))


#: ``FLUID_USER_HOME`` as the test run was started with; a test that sets it differently has set
#: its own home.
_OUTER_USER_HOME = os.environ.get("FLUID_USER_HOME")


@pytest.fixture(autouse=True)
def _hermetic_record_key(monkeypatch, _empty_fluid_home):
    """No test keeps the key that signs run records in the developer's ``~/.fluid``.

    A run that lands files under a masking rule signs its run record with a key made on first
    use (``fluid_build.util.record_trust``). Whatever the environment says, the key folder is a
    per-test one, so a test that runs such a build leaves nothing in the real home and an
    exported ``FLUID_USER_HOME`` does not take it there. A test that sets ``FLUID_USER_HOME``
    itself (to another value than the run started with) keeps the key folder that home names.
    """
    import uuid

    from fluid_build.util import record_trust

    real = record_trust._key_folder
    scratch = _empty_fluid_home / uuid.uuid4().hex / "trust"

    def key_folder():
        if os.environ.get("FLUID_USER_HOME") != _OUTER_USER_HOME:
            return real()
        return scratch

    monkeypatch.setattr(record_trust, "_key_folder", key_folder)


@pytest.fixture(autouse=True)
def _hermetic_schema_cache(monkeypatch, _empty_fluid_home):
    """No test reads or writes the developer's ``~/.fluid/schema_cache``.

    A schema manager built without a cache folder uses ``default_cache_dir()``, the
    machine-wide folder of schema downloads. A test that asked for a version forge does not
    bundle fetched it into the real home, and the next run served that download to every
    other tool. The default points into a per-test folder (made only when a schema is
    written), so nothing one test downloads reaches another test or the home. A test that
    needs the real default imports ``default_cache_dir`` at module scope, which binds the
    function before this fixture runs, and patches it back.
    """
    import uuid

    import fluid_build.schema_manager as schema_manager

    folder = _empty_fluid_home / uuid.uuid4().hex / "schema_cache"
    monkeypatch.setattr(schema_manager, "default_cache_dir", lambda: folder)


@pytest.fixture(autouse=True)
def _hermetic_composition_cache(monkeypatch, _empty_fluid_home):
    """No test reads or writes the developer's ``~/.fluid/cache/composition-index``.

    The composition rule keeps what its workspace scan parsed there, one file per workspace. A
    test's workspace would leave a file in the real home on every run, and a file one test kept
    would serve the next. The folder is a per-test one (made only when a scan keeps a cache).
    """
    import uuid

    from fluid_build.forge import _composition_cache

    folder = _empty_fluid_home / uuid.uuid4().hex / "composition-index"
    monkeypatch.setattr(_composition_cache, "default_cache_dir", lambda: folder)


# What interactive setup writes straight into ``os.environ``: ``set_session_env``
# exports the provider key it found (``PROVIDER_ENV_VARS``), and a saved Ollama
# choice sets ``OLLAMA_HOST``. Monkeypatch cannot undo a direct assignment.
_SESSION_ENV_VARS = (
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GOOGLE_API_KEY",
    "GEMINI_API_KEY",
    "GITHUB_API_KEY",
    "OLLAMA_HOST",
)


@pytest.fixture(autouse=True)
def _environ_and_secrets_are_restored():
    """No test sees an environment variable or a secret another test left behind.

    The redactor masks every literal it has registered in every later line of the
    process, and a short credential is masked as a whole word. A dotenv test left
    ``SECRET=42`` in ``os.environ``; a later ``fluid validate`` registered it from the
    environment, and a ``42`` in that test's validation message read as a secret. So the
    environment is put back as the test found it, and the registered secrets are
    forgotten.
    """
    saved = dict(os.environ)
    yield
    if dict(os.environ) != saved:
        os.environ.clear()
        os.environ.update(saved)
    from fluid_build.observability import secret_redactor

    secret_redactor.forget_known_secrets()


@pytest.fixture(autouse=True)
def _session_env_is_restored(monkeypatch):
    """No test leaves a provider key or ``OLLAMA_HOST`` behind for the next one.

    A key one test exports (the import tests' canary, for one) made a later
    test in the same worker select that provider: interactive setup reads the
    key variables from ``os.environ``. The values are put back as the test found
    them. Requesting ``monkeypatch`` tears this down first, so what monkeypatch
    set is then undone by monkeypatch itself.
    """
    import os

    found = {name: os.environ.get(name) for name in _SESSION_ENV_VARS}
    yield
    for name, value in found.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


#: The working directory each test started in, read back after its teardown.
_STARTED_IN = pytest.StashKey[str]()


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):
    """Note the working directory before any fixture of the test runs."""
    item.stash[_STARTED_IN] = os.getcwd()


def _move_back(item) -> "str | None":
    """Put the process back where ``item`` started; return where it was, if elsewhere."""
    started = item.stash.get(_STARTED_IN, None)
    if started is None:
        return None
    try:
        now = os.getcwd()
    except FileNotFoundError:
        now = "a directory that no longer exists"
    except OSError as error:
        now = f"a directory it cannot read ({error.strerror})"
    if now == started:
        return None
    os.chdir(started)
    return now


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_teardown(item, nextitem):
    """No test leaves the process in another working directory.

    Code reads paths against the working directory (the MCP output port's
    readable paths default to it), so a test that moved it and did not move it
    back failed whichever unrelated test came next on that worker. This wraps the
    whole teardown, so it runs after every fixture's, monkeypatch's included:
    monkeypatch moves back to the directory it saw at its first ``chdir``, which
    can be one an autouse fixture had moved to and has since left. The directory
    is put back first, also when a teardown raised, so only that test fails.

    The directory is noted before any fixture runs, so a fixture of module, class
    or wider scope must not move it for its whole scope either (none does): that
    move is reported at the first test that uses the fixture.
    """
    try:
        result = yield
    except BaseException:
        _move_back(item)  # the teardown's own error is the report
        raise
    left = _move_back(item)
    if left is not None:
        pytest.fail(
            f"{item.nodeid} left the working directory at {left}, not "
            f"{item.stash[_STARTED_IN]} where it started. Move it with monkeypatch.chdir, or "
            "inside pytest.MonkeyPatch.context() when an autouse fixture moves it too; a "
            "fixture wider than a function must not move it.",
            pytrace=False,
        )
    return result


def _fluid_dir_state(root: str, every_file: bool = False) -> "dict[str, tuple]":
    """Modification times of ``<root>/.fluid``: every directory, and the files directly in it.

    A new or changed file changes its parent directory's modification time, so the
    directories show every file written below them. A file rewritten in place changes no
    directory, so the files at the top of ``.fluid`` (``run-id.txt``, ``team-memory.yaml``)
    are read too. That is cheap enough to take twice around every test, and it names the
    test. With ``every_file`` each file below is read as well, which sees a run's
    checkpoint rewritten in place under ``.fluid/agents/<run-id>/`` but costs a ``stat`` per
    file: a checkout whose ``.fluid`` holds thousands of files takes that once per run.
    A missing ``.fluid`` is one ``stat``.
    """
    top = os.path.join(root, ".fluid")
    try:
        if not os.path.isdir(top):
            return {}
    except OSError:
        return {}
    state: dict = {}
    pending = [top]
    while pending:
        folder = pending.pop()
        try:
            state[folder] = (os.stat(folder).st_mtime_ns,)
            with os.scandir(folder) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(entry.path)
                    elif every_file or folder == top:
                        info = entry.stat(follow_symlinks=False)
                        state[entry.path] = (info.st_mtime_ns, info.st_size)
        except OSError:
            continue
    return state


def _strict_cwd_guard() -> bool:
    """Whether a write into the working directory fails the run.

    On by default. ``FLUID_STRICT_CWD_GUARD=0`` (or ``false``, ``no``, ``off``) turns it back
    into a warning for each write, to list the writers of a tree that has some.
    """
    return os.environ.get("FLUID_STRICT_CWD_GUARD", "").lower() not in {"0", "false", "no", "off"}


_HOW_TO_STOP_WRITING = (
    "A test must not write into the working directory. Use the in_a_scratch_directory fixture, "
    "or call monkeypatch.chdir(tmp_path) and monkeypatch.delenv('FLUID_RUN_ID', raising=False), "
    "before the code under test runs."
)

#: The most paths one report names; the rest are counted, so a long list never hides itself.
_REPORTED_PATHS = 50


def _listing(paths: "list[str]", root: str) -> str:
    """``paths`` relative to ``root``, one per line, with a count of those past the limit."""
    shown = [os.path.relpath(path, root) for path in paths[:_REPORTED_PATHS]]
    if len(paths) > _REPORTED_PATHS:
        shown.append(f"... and {len(paths) - _REPORTED_PATHS} more")
    return "\n  ".join(shown)


@pytest.fixture
def in_a_scratch_directory(tmp_path_factory, monkeypatch):
    """Run the test in an empty working directory of its own, with no run id carried in.

    Code that starts a run keeps a run id and checkpoints under ``.fluid`` in the working
    directory. A test that reaches it without moving away from the checkout would leave them
    there, and ``_no_write_into_the_working_directory`` fails it. The directory is not
    ``tmp_path``, so a test that checks what ``tmp_path`` holds still sees only its own files.
    A module whose tests all do so says ``pytestmark =
    pytest.mark.usefixtures("in_a_scratch_directory")``.
    """
    scratch = tmp_path_factory.mktemp("cwd")
    monkeypatch.chdir(scratch)
    monkeypatch.delenv("FLUID_RUN_ID", raising=False)
    return scratch


@pytest.fixture(autouse=True)
def _no_write_into_the_working_directory(request):
    """A test that creates or changes anything under the ``.fluid`` of its starting directory.

    Run ids, run folders (``.fluid/agents/<run-id>/``) and team memory are written under
    ``.fluid`` relative to the working directory whenever it holds ``.fluid/run-id.txt`` or
    ``FLUID_RUN_ID`` is set. A test that does not move into its own directory leaves those
    files in the checkout, where the next run reads them back. The test is compared with
    the directory it started in (noted in ``pytest_runtest_setup``), so a test that moved
    into ``tmp_path`` is never reported.
    """
    started = request.node.stash.get(_STARTED_IN, None)
    if started is None or os.environ.get("PYTEST_XDIST_WORKER"):
        # Under xdist every worker shares the one working directory, so a write seen
        # during this test may be another worker's: ``pytest_sessionfinish`` reports it.
        yield
        return
    before = _fluid_dir_state(started)
    yield
    after = _fluid_dir_state(started)
    if after == before:
        return
    touched = sorted(
        path for path in set(before) | set(after) if before.get(path) != after.get(path)
    )
    message = (
        f"{request.node.nodeid} created or changed paths under {started}/.fluid while it ran:"
        f"\n  {_listing(touched, started)}\n{_HOW_TO_STOP_WRITING}"
    )
    if _strict_cwd_guard():
        pytest.fail(message, pytrace=False)
    warnings.warn(message, UserWarning, stacklevel=1)


#: The folder in which each process of the run (every xdist worker, or the one serial process)
#: appends a line per test: when it started and ended, in nanoseconds since the epoch, and its
#: node id. A run that leaves a file behind can then say which tests were running when the file
#: last changed, with no test named by a per-test check (which xdist workers sharing one
#: directory cannot make, and which a fixture of a wider scope escapes).
_TIMELINE = pytest.StashKey[str]()

#: The open timeline file of this process, by worker name.
_timeline_files: "dict[str, object]" = {}

#: How far either side of a test's run a file's modification time may fall and still count as
#: written during it: the kernel stamps a file with a clock that lags the real one by a few
#: milliseconds.
_TIMELINE_SLACK_NS = 50_000_000


def _timeline_for(config) -> str:
    """The controller's timeline folder, made on first use (the first worker's start, or the
    start of a run with no workers)."""
    folder = config.stash.get(_TIMELINE, None)
    if folder is None:
        folder = config.stash[_TIMELINE] = tempfile.mkdtemp(prefix="fluid-test-timeline-")
    return folder


def _timeline_folder(config) -> "str | None":
    workerinput = getattr(config, "workerinput", None)
    if workerinput is not None:
        return workerinput.get("fluid_test_timeline")
    return config.stash.get(_TIMELINE, None)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item, nextitem):
    """Note when the test ran, in every phase, for ``_who_was_running``."""
    folder = _timeline_folder(item.config)
    started = time.time_ns()
    yield
    if not folder:
        return
    worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
    try:
        handle = _timeline_files.get(worker)
        if handle is None:
            handle = open(os.path.join(folder, f"{worker}.log"), "a", buffering=1, encoding="utf-8")
            _timeline_files[worker] = handle
        handle.write(f"{started} {time.time_ns()} {item.nodeid}\n")  # type: ignore[attr-defined]
    except OSError:
        pass  # a report without the names is still a report


def _who_was_running(folder: "str | None", paths: "list[str]", root: str) -> "list[str]":
    """One line per file in ``paths`` (the first ten): the tests that were running when it last changed."""
    if not folder:
        return []
    runs = []
    try:
        for name in sorted(os.listdir(folder)):
            with open(os.path.join(folder, name), encoding="utf-8") as handle:
                for line in handle:
                    start, _, rest = line.partition(" ")
                    end, _, nodeid = rest.partition(" ")
                    if start.isdigit() and end.isdigit():
                        runs.append(
                            (int(start), int(end), nodeid.rstrip("\n"), name[: -len(".log")])
                        )
    except OSError:
        return []
    lines = []
    for path in paths[:10]:
        try:
            moment = os.lstat(path).st_mtime_ns
        except OSError:
            continue  # gone again
        # The tests whose run holds the moment; only when none does (the file's clock lags by a
        # few milliseconds), those that ran just before or after it.
        inside = [run for run in runs if run[0] <= moment <= run[1]]
        near = [
            run
            for run in runs
            if run[0] - _TIMELINE_SLACK_NS <= moment <= run[1] + _TIMELINE_SLACK_NS
        ]
        running = sorted({f"{nodeid} ({worker})" for _, _, nodeid, worker in inside or near})
        lines.append(
            f"{os.path.relpath(path, root)}: " + (", ".join(running) or "no test was running")
        )
    return lines


_FLUID_AT_START = pytest.StashKey["dict[str, tuple]"]()


def pytest_sessionstart(session):
    """Note ``.fluid`` of the directory the run started in, once, in the controlling process, and
    watch the real AWS folder when the run asks for it."""
    if aws_folder_watch.is_on():
        session.config.pluginmanager.register(aws_folder_watch, aws_folder_watch.__name__)
    if not os.environ.get("PYTEST_XDIST_WORKER"):
        _timeline_for(session.config)
        session.config.stash[_FLUID_AT_START] = (
            os.getcwd(),
            _fluid_dir_state(os.getcwd(), every_file=True),
        )


def pytest_sessionfinish(session, exitstatus):
    """Report (strictly: fail) a run that left files under the starting directory's ``.fluid``.

    One serial test is named by ``_no_write_into_the_working_directory``. The run is also
    compared as a whole, because with xdist the workers share the directory, and a fixture
    of a wider scope writes before that check starts. The report lists the paths and, from the
    timeline of the run, the tests that were running when each file last changed (more than
    one under xdist: say which, from the file). The whole-run comparison reads every file, so
    a file rewritten in place below a run folder is reported here: the per-test check reads
    only directories.
    """
    if os.environ.get("PYTEST_XDIST_WORKER"):
        return
    folder = session.config.stash.get(_TIMELINE, None)
    try:
        _report_what_the_run_left(session, folder)
    finally:
        if folder:
            shutil.rmtree(folder, ignore_errors=True)


def _report_what_the_run_left(session, folder: "str | None") -> None:
    noted = session.config.stash.get(_FLUID_AT_START, None)
    if noted is None:
        return
    root, before = noted
    after = _fluid_dir_state(root, every_file=True)
    if after == before:
        return
    touched = sorted(
        path for path in set(before) | set(after) if before.get(path) != after.get(path)
    )
    changed = [path for path in touched if path in after]
    files = [path for path in changed if os.path.isfile(path)] or changed
    who = _who_was_running(folder, files, root)
    last = "\nLast changed while these ran:\n  " + "\n  ".join(who) if who else ""
    sys.stderr.write(
        f"\nThe run created or changed paths under {root}/.fluid:\n  {_listing(touched, root)}"
        f"{last}\n{_HOW_TO_STOP_WRITING}\n"
    )
    if _strict_cwd_guard() and session.exitstatus == pytest.ExitCode.OK:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


@pytest.fixture(autouse=True)
def _no_cached_boto3_session():
    """No test sees the boto3 session another test's credentials were cached in.

    ``boto3.client(...)`` builds ``boto3.DEFAULT_SESSION`` on first use and keeps it, with
    the credentials that were in the environment then. A later test that signs through the
    default session (the Snowflake login test, for one) used the earlier test's key. The
    session is dropped before and after every test, only when boto3 is already imported:
    importing it here would put it on the start-up path of every run.
    """
    import sys

    def drop() -> None:
        boto3 = sys.modules.get("boto3")
        # ``vars``, not ``getattr``: a test may stand in a module that refuses any attribute read.
        if boto3 is not None and vars(boto3).get("DEFAULT_SESSION") is not None:
            boto3.DEFAULT_SESSION = None

    drop()
    yield
    drop()


@pytest.fixture(autouse=True)
def _not_a_change_request_build(monkeypatch):
    """No CI change-request marker is set (``fluid_build.util.change_request``).

    CI runs this suite on pull requests too, where GitHub sets
    ``GITHUB_EVENT_NAME=pull_request``; ``fluid ship`` and ``fluid generate
    artifacts`` treat such a build differently, so every test starts from a
    default-branch build and one that needs a change request sets it.
    """
    from fluid_build.util.change_request import CHANGE_REQUEST_VARIABLES

    for name in CHANGE_REQUEST_VARIABLES:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def no_llm_key_variables(monkeypatch):
    """No provider key variable or LLM selector is set.

    Provider selection reads the key variables (``OPENAI_API_KEY``,
    ``ANTHROPIC_API_KEY``, ``GEMINI_API_KEY`` / ``GOOGLE_API_KEY``,
    ``OLLAMA_HOST``) and the named selectors from the environment. A test that
    needs none of them set asks for this fixture.
    """
    for name in (
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "OLLAMA_HOST",
        "FLUID_LLM_PROVIDER",
        "FLUID_FORGE_AGENT",
    ):
        monkeypatch.delenv(name, raising=False)


def _noop_assert_safe_url(url, *, allow_private=False):  # noqa: ARG001
    """Replacement for safe_http.assert_safe_url used in unit tests.

    Returns a sentinel ``(hostname, pinned_ip)`` so callers that unpack
    the tuple keep working without doing a real DNS lookup. Synthetic
    test hostnames like ``airbyte.test`` / ``databricks.test`` /
    ``kafka-connect.test`` are NOT in any DNS, so the real function
    would raise UnsafeURLError on every test that constructs a
    safe_httpx_client.
    """
    from urllib.parse import urlparse

    parsed = urlparse(url)
    return parsed.hostname or "test", "127.0.0.1"


def _noop_pin_hook_factory(*, allow_private: bool = False):  # noqa: ARG001
    def _hook(request) -> None:  # noqa: ARG001
        return None

    return _hook


@pytest.fixture(autouse=True)
def _disable_ssrf_guard_for_unit_tests(request):
    """Replace the SSRF guard primitives with no-ops for the unit-test
    suite so respx-mocked synthetic hostnames work without real DNS.

    The guard itself is tested explicitly in ``tests/util/test_safe_http.py``
    — we DON'T noop there. Detection by path so the policy stays local
    to one file even if new tests land for the guard later.

    A test marked ``emulated_heavy`` keeps the guard too: it talks to a real
    service at an address that resolves, and the clients of a schema registry,
    of Kafka Connect and of a catalog refuse a request that was not pinned.
    """
    fspath = str(getattr(request.node, "fspath", "") or "")
    # Files that exercise the SSRF guard end-to-end and therefore need the
    # REAL implementation (they stub ``socket.getaddrinfo`` themselves to
    # stay offline). Detection by path keeps the policy local.
    _real_guard_files = (
        "tests/util/test_safe_http.py",
        "tests/util/test_safe_http_proxies.py",
        "tests/build_runners/test_deployment_host_policy_real_pin_hook.py",
        "tests/profiler/test_kafka_registry.py",
        "tests/forge/test_federation_address.py",
        # Their endpoints are on this machine, and what reaches them is what is tested.
        "tests/test_mcp_inline_named_server.py",
        "tests/test_mcp_inline_host_material.py",
        "tests/test_mcp_inline_sdk_host_config.py",
    )
    live = request.node.get_closest_marker("emulated_heavy") is not None
    if live or any(marker in fspath for marker in _real_guard_files):
        yield
        return

    with (
        patch(
            "fluid_build.util.safe_http.assert_safe_url",
            side_effect=_noop_assert_safe_url,
        ),
        patch(
            "fluid_build.util.safe_http._make_request_pin_hook",
            side_effect=_noop_pin_hook_factory,
        ),
    ):
        yield


# ── Catalog registrar registry isolation: no test may leak a registrar ──
#
# ``fluid_build.build_runners._catalog._REGISTRY`` is a process-global dict
# with a public writer (``register_registrar``) and no un-register. It is the
# FIRST thing both dispatchers consult — ``register_all`` and
# ``register_all_payload`` return whatever is in it before they ever look at
# env vars, ``target_configs`` or the backend spec. So membership in this dict
# IS the definition of "this catalog target is configured", and it outranks
# every knob a test can set.
#
# One test seeding it and forgetting to clean up therefore reconfigures every
# later test in the same worker. That is not hypothetical: a test that seeded
# an OpenMetadata registrar pointing at the respx placeholder host
# ``https://openmetadata.test`` left it behind, and
# ``test_unconfigured_publish_names_the_missing_setting`` — which configures
# nothing and asserts the operator is told which setting is missing — resolved
# that leaked registrar instead, issued a real HTTP PUT and failed with
# ``[Errno 8] nodename nor servname provided, or not known``. The respx router
# that made the host safe was function-scoped and had already been torn down.
# It only showed up under some pytest-randomly orderings, because alphabetical
# collection happens to run the victim first.
#
# Every cleanup for this registry in the suite is hand-written per test
# (``orch._REGISTRY.pop(...)`` in a finally), so the invariant held only by
# author discipline. Snapshot and restore around every test and the leak class
# is dead regardless of which test forgets. Costs nothing for the vast
# majority of tests, which never import the module.
@pytest.fixture(autouse=True)
def _isolate_catalog_registrar_registry():
    import sys

    module_name = "fluid_build.build_runners._catalog"
    module = sys.modules.get(module_name)
    # None means "not imported yet"; the registry is empty at import time, so
    # a test that imports it mid-run must leave it empty again.
    before = dict(module._REGISTRY) if module is not None else None

    yield

    module = sys.modules.get(module_name)
    if module is None:  # pragma: no cover — nothing could have been seeded
        return
    try:
        module._REGISTRY.clear()
        module._REGISTRY.update(before or {})
    except Exception:  # pragma: no cover — never fail teardown
        pass


# ── Source-aligned acquisition test infrastructure (Slice A) ────────────
#
# Re-export the shared fixtures from tests/_infrastructure/ so individual
# test files can pull them by name without an explicit import. Lazy import
# guarded against missing optional dependencies (testcontainers, respx).

try:  # pragma: no cover — exercised at collection time
    from tests._infrastructure.respx_fixtures import (  # noqa: F401
        airbyte_mock,
        datahub_mock,
        glue_mock,
        kafka_connect_mock,
        marquez_mock,
        openmetadata_mock,
        snowflake_horizon_mock,
    )
except ImportError:
    pass

try:  # pragma: no cover
    from tests._infrastructure.testcontainers_fixtures import (  # noqa: F401
        minio_container,
        mongodb_container,
        mysql_container,
        postgres_container,
        redpanda_container,
        seeded_postgres,
    )
except ImportError:
    pass

# One OpenTofu provider cache for the whole run (autouse, session-scoped): every
# tofu-backed test links its provider from it instead of installing a copy of its
# own. See tests/_infrastructure/tofu_cache.py.
from tests._infrastructure.tofu_cache import tofu_data_home, tofu_plugin_cache  # noqa: E402, F401

# Keyless emulator fixtures (moto / fakesnow) for the `emulated`-marked
# provider integration tests. Optional dependency: the `test-emulators`
# extra. Absent it, the import is skipped and the emulator tests skip.
try:  # pragma: no cover — exercised at collection time
    from tests._infrastructure.emulator_fixtures import (  # noqa: F401
        bigquery_emulator_client,
        fakesnow_patch,
        fakesnow_server,
        fakesnow_server_target,
        moto_glue_client,
    )
except ImportError:
    pass
