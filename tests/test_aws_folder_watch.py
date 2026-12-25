# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""No test reads the login in the real ``~/.aws``: the fixture that keeps them away, and the watcher.

The runs in a child process have a home folder of their own, so nothing here reads the real one.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Dict

import pytest

from tests import conftest
from tests._infrastructure import aws_folder_watch

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = aws_folder_watch.__name__


def _child(home: Path, *command: str) -> "subprocess.CompletedProcess[str]":
    kept: Dict[str, str] = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
    env = {**kept, "HOME": str(home), "USERPROFILE": str(home), "PYTHONPATH": str(ROOT)}
    env["AWS_EC2_METADATA_DISABLED"] = "true"
    return subprocess.run(
        [sys.executable, *command], cwd=home, env=env, capture_output=True, text=True, timeout=120
    )


def _home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    (home / ".aws" / "sso" / "cache").mkdir(parents=True)
    (home / ".aws" / "cli" / "cache").mkdir(parents=True)
    (home / ".aws" / "config").write_text("[default]\n", encoding="utf-8")
    (home / ".aws" / "credentials").write_text("", encoding="utf-8")
    return home


REACHES = {
    "open": "open(home / '.aws' / 'config').read()",
    "bytes": "open(os.fsencode(home / '.aws' / 'config')).close()",
    "open, nothing there": "tried(home / '.aws' / 'x')",
    "list": "os.listdir(home / '.aws')",
    "scan": "list(os.scandir(home / '.aws' / 'sso' / 'cache'))",
    "a relative path": "os.chdir(home); open('.aws/config').close()",
    "from inside": "os.chdir(home / '.aws'); open('config').close()",
    "list from inside": "os.chdir(home / '.aws' / 'sso'); os.listdir('.')",
    "list right here": "os.chdir(home / '.aws'); os.listdir()",
    "scan right here": "os.chdir(home / '.aws'); list(os.scandir())",
    "in a thread": "run_in_a_thread(os.listdir, home / '.aws')",
    # What the fixture prevents: forge's own look for an identity, with nothing set.
    "forge": "from fluid_build.providers import _s3_credentials as c; c.resolve_s3_credentials()",
}
BODY = """
import os, shutil, threading
from pathlib import Path
import pytest

home = Path(os.path.expanduser("~"))

def tried(path):
    try:
        open(path)
    except FileNotFoundError:
        pass

def run_in_a_thread(what, *args):
    thread = threading.Thread(target=what, args=args)
    thread.start()
    thread.join()

{at_import}

{mark}
def test_first():
    here = os.getcwd()
    {in_test}
    os.chdir(here)

def test_second():
    open(__file__).close()
"""


def _watched_run(
    tmp_path: Path, *files: str, in_test: str = "pass", at_import: str = "", mark: str = ""
) -> "subprocess.CompletedProcess[str]":
    """Run a test file under the plugin alone, without ``tests/conftest.py``. ``files``: where it
    lies, after files that do nothing."""
    home = _home(tmp_path)
    paths = [home / name for name in files or ("test_it.py",)]
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("def test_nothing(): pass\n", encoding="utf-8")
    body = BODY.format(in_test=in_test, at_import=at_import, mark=mark)
    paths[-1].write_text(body, encoding="utf-8")
    command = ("-m", "pytest", "-p", PLUGIN, "-p", "no:cacheprovider", "-p", "no:randomly", "-q")
    return _child(home, *command, "--import-mode=importlib", *map(str, paths))


@pytest.mark.parametrize("reaches", list(REACHES.values()), ids=list(REACHES))
def test_the_watcher_turns_the_test_red_that_reaches_the_folder(
    tmp_path: Path, reaches: str
) -> None:
    """A watcher that catches nothing looks like a clean run."""
    done = _watched_run(tmp_path, in_test=reaches)
    said = done.stdout + done.stderr
    assert done.returncode == 1, said
    assert "test_it.py::test_first reached the real AWS folder" in said and "~/.aws" in said
    assert "test_second reached" not in said


def test_a_file_that_reads_it_at_its_import_is_red(tmp_path: Path) -> None:
    done = _watched_run(tmp_path, at_import="open(home / '.aws' / 'config').close()")
    assert done.returncode == 1
    assert "test_it.py, while it was imported, reached the real AWS folder" in done.stdout


def test_a_file_that_reads_it_at_its_import_is_red_after_an_iac_test_too(tmp_path: Path) -> None:
    read = "open(home / '.aws' / 'config').close()"
    done = _watched_run(tmp_path, "tests/iac/test_a.py", "tests/test_b.py", at_import=read)
    assert done.returncode == 1 and "tests/test_b.py, while it was imported" in done.stdout


def test_the_file_is_named_and_not_the_test_that_happens_to_run_next(tmp_path: Path) -> None:
    """An IaC test may use a real login, but its file must not ask for one at its import."""
    home = _home(tmp_path)
    (home / "tests/iac").mkdir(parents=True)
    asks = "from pathlib import Path\nopen(Path.home() / '.aws/config').close()\n"
    (home / "tests/iac/test_asks.py").write_text(asks + "def test_a(): pass\n", encoding="utf-8")
    (home / "tests/test_innocent.py").write_text("def test_b(): pass\n", encoding="utf-8")
    command = ("-m", "pytest", "-p", PLUGIN, "-p", "no:cacheprovider", "-p", "no:randomly", "-q")
    done = _child(home, *command, "--import-mode=importlib", "tests")

    assert done.returncode == 1
    assert "tests/iac/test_asks.py, while it was imported" in done.stdout
    assert "test_innocent.py::test_b reached" not in done.stdout


def test_the_iac_tests_are_left_out(tmp_path: Path) -> None:
    done = _watched_run(tmp_path, "tests/iac/test_it.py", in_test="os.listdir(home / '.aws')")
    assert done.returncode == 0, done.stdout + done.stderr


def test_a_run_that_stays_away_is_green(tmp_path: Path) -> None:
    done = _watched_run(tmp_path, in_test="open(home / 'x.aws', 'w').close()")
    assert done.returncode == 0, done.stdout + done.stderr


@pytest.mark.skipif(sys.platform == "win32", reason="a folder in use cannot be removed there")
def test_a_call_from_a_folder_that_is_gone_works_as_before(tmp_path: Path) -> None:
    """``rmtree`` opens the folders inside by their bare names, and that needs no working folder."""
    gone = "(home / 'x').mkdir(); os.chdir(home / 'x'); os.rmdir(home / 'x')"
    removes = "(home / 'y' / 'z').mkdir(parents=True); shutil.rmtree(home / 'y')"
    done = _watched_run(tmp_path, in_test=f"{gone}; {removes}")
    assert done.returncode == 0, done.stdout + done.stderr


def test_the_descriptions_of_services_are_no_login(tmp_path: Path) -> None:
    models = "(home / '.aws' / 'models').mkdir(); os.listdir(home / '.aws' / 'models')"
    done = _watched_run(tmp_path, in_test=models)
    assert done.returncode == 0, done.stdout + done.stderr


def test_a_test_that_is_expected_to_fail_is_red_when_it_reaches_the_folder(tmp_path: Path) -> None:
    reaches = "os.listdir(home / '.aws'); assert False"
    done = _watched_run(tmp_path, in_test=reaches, mark="@pytest.mark.xfail")
    assert done.returncode == 1 and "reached the real AWS folder" in done.stdout


def test_the_error_of_a_teardown_stays_readable(tmp_path: Path) -> None:
    fixture = "@pytest.fixture\ndef broken():\n    yield\n    raise RuntimeError('its own error')\n"
    done = _watched_run(
        tmp_path,
        in_test="os.listdir(home / '.aws')",
        at_import=fixture,
        mark="@pytest.mark.usefixtures('broken')",
    )
    assert done.returncode == 1 and "its own error" in done.stdout
    assert "reached the real AWS folder" in done.stdout


def test_the_watcher_does_not_run_where_it_would_show_nothing(tmp_path: Path) -> None:
    """Where a file is not there, forge and botocore only look for it, and nobody hears of it."""
    done = _child(tmp_path, "-m", "pytest", "-p", PLUGIN, "-p", "no:cacheprovider", "-q")
    assert done.returncode == 4 and "~/.aws/config, ~/.aws/credentials" in done.stderr


def test_the_run_is_watched_when_ci_asks_for_it(pytestconfig: pytest.Config) -> None:
    assert pytestconfig.pluginmanager.has_plugin(PLUGIN) is aws_folder_watch.is_on()


def test_ci_makes_what_the_watcher_needs() -> None:
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert f"{aws_folder_watch.VARIABLE}: ${{{{ matrix.python-version == '3.12'" in workflow
    made = [line.strip() for line in workflow.splitlines() if "~/.aws/" in line]
    assert made == [
        "mkdir -p ~/.aws/sso/cache ~/.aws/cli/cache",
        "touch ~/.aws/config ~/.aws/credentials",
    ]


def test_no_path_of_the_lookup_key_is_below_the_real_folder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The key is made of ``stat`` calls, which the watcher cannot see. No fixture for it is asked
    for: this is what every test gets."""
    from fluid_build.providers._s3_credentials import _environment_key

    monkeypatch.delenv("AWS_WEB_IDENTITY_TOKEN_FILE", raising=False)
    names = [name for name, _ in _environment_key() if name.startswith("file:")]
    assert len(names) == 4
    real = os.path.realpath(aws_folder_watch.FOLDER)
    for name in names:
        path = os.path.realpath(os.path.expanduser(name.removeprefix("file:")))
        assert not path.startswith(real), path


def test_a_test_starts_without_what_another_one_looked_for_in_vain(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """forge keeps "no credentials found" for 30 seconds, by the folder's name among others."""
    from fluid_build.providers import _s3_credentials

    _s3_credentials._nothing_found[()] = (0.0, None)
    conftest._point_aws_at(tmp_path, monkeypatch)
    assert _s3_credentials._nothing_found == {}


def test_forge_watches_both_token_folders_of_the_aws_tools(tmp_path: Path) -> None:
    """The defaults, read in a process that no fixture has touched."""
    script = (
        "from fluid_build.providers import _s3_credentials as c\n"
        "print(*c._WATCHED_DIRECTORIES)\n"
        "print(*(name for name, _ in c._environment_key() if name.startswith('file:')))\n"
    )
    done = _child(_home(tmp_path), "-c", script)
    folders, files = done.stdout.splitlines()
    assert folders.split() == ["~/.aws/sso/cache", "~/.aws/cli/cache"], done.stderr
    assert files.split() == [
        f"file:~/.aws/{name}" for name in ("credentials", "config", "sso/cache", "cli/cache")
    ]
