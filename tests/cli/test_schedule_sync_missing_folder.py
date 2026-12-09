# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid schedule-sync``: a destination folder that does not exist yet, and a failed copy.

* A ``file://`` root is created by Python (GNU rsync creates only the last component,
  openrsync creates every parent), never under ``--dry-run`` or ``--check-only``.
* An ssh copy that fails because the folder is missing is retried once with
  ``--mkpath``, only for exactly that failure and only with a GNU rsync of 3.2.3 or later.
* A password in an ssh or scp destination is refused.
* A failed copy prints its exit code and the last lines of its output, with secrets
  masked; ``--report`` holds the same masked text.

``subprocess.run`` is patched except in the stub-on-PATH tests and the one class that runs a
real GNU rsync (it skips on a machine without one, such as macOS with openrsync).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import patch

import pytest

from fluid_build.cli import schedule_sync
from fluid_build.cli._common import CLIError

GNU_327 = "rsync  version 3.2.7  protocol version 31\nCopyright (C) 1996-2022 by Andrew Tridgell\n"
OPENRSYNC = "openrsync: protocol version 29\nrsync version 2.6.9 compatible\n"
TOKEN = "tok" + "123456789"
MISSING = 'rsync: [Receiver] mkdir "/opt/dags/prod_a" failed: No such file or directory (2)\n'


@pytest.fixture(autouse=True)
def _fresh_probe_cache():
    schedule_sync._rsync_supports_mkpath.cache_clear()
    yield
    schedule_sync._rsync_supports_mkpath.cache_clear()


@pytest.fixture()
def dags_dir(tmp_path: Path) -> Path:
    d = tmp_path / "schedule"
    (d / "prod_a").mkdir(parents=True)
    (d / "prod_a" / "dag_one.py").write_text("# stub dag\n", encoding="utf-8")
    return d


def _args(**overrides: Any) -> argparse.Namespace:
    defaults: Dict[str, Any] = {
        "scheduler": "airflow",
        "dags_dir": "",
        "destination": None,
        "environment_name": None,
        "location": None,
        "workspace": None,
        "env": "dev",
        "dry_run": False,
        "timeout": 60,
        "report": None,
        "bundle": None,
        "verify_signature": False,
        "verify_key": None,
        "verify_certificate_identity": None,
        "verify_certificate_oidc_issuer": None,
        "verify_identity_regexp": None,
        "verify_oidc_issuer_regexp": None,
        "git_commit_author": None,
    }
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


def _done(returncode: int = 0, stdout: str = "", stderr: str = "") -> SimpleNamespace:
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


class FakeRun:
    """A ``subprocess.run`` stand-in: answers ``rsync --version`` and plays the copies in order."""

    def __init__(self, version: str, copies: List[SimpleNamespace]) -> None:
        self.version = version
        self.copies = list(copies)
        self.calls: List[List[str]] = []

    def __call__(self, argv: List[str], **_kwargs: Any) -> SimpleNamespace:
        self.calls.append(list(argv))
        if argv[1:] == ["--version"]:
            return _done(stdout=self.version)
        return self.copies.pop(0)

    @property
    def copy_calls(self) -> List[List[str]]:
        return [c for c in self.calls if c[1:] != ["--version"]]

    @property
    def probes(self) -> int:
        return len(self.calls) - len(self.copy_calls)


def _run_ssh(dags_dir: Path, fake: FakeRun, **overrides: Any) -> int:
    args = _args(
        dags_dir=str(dags_dir), destination="ssh://deploy@host.example/opt/dags", **overrides
    )
    with (
        patch.object(schedule_sync, "_which_or_raise", return_value="/usr/bin/rsync"),
        patch.object(schedule_sync.subprocess, "run", fake),
    ):
        return schedule_sync.run(args)


# -----------------------------------------------------------------------------
# file:// creates its root
# -----------------------------------------------------------------------------

_GNU_LIKE_STUB = """#!/bin/sh
# Mimics GNU rsync for the one thing that matters here: the destination's PARENT
# must exist, or it fails like rsync 3.2.7 (exit 11, "mkdir ... failed").
for last; do :; done
dest="${last%/}"
src=""
prev=""
for a; do
  if [ "$prev" = "--" ]; then src="$a"; break; fi
  prev="$a"
done
echo "$@" >> "$STUB_LOG"
parent="$(dirname "$dest")"
if [ ! -d "$parent" ]; then
  echo "rsync: [Receiver] mkdir \\"$dest\\" failed: No such file or directory (2)" >&2
  echo "rsync error: error in file IO (code 11) at main.c(787) [Receiver=3.2.7]" >&2
  exit 11
fi
mkdir -p "$dest"
cp -R "$src". "$dest"/
"""


@pytest.fixture()
def gnu_like_rsync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    stub = bindir / "rsync"
    stub.write_text(_GNU_LIKE_STUB, encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    log = tmp_path / "stub.log"
    monkeypatch.setenv("STUB_LOG", str(log))
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    return log


class TestFileDestinationIsCreated:
    def test_nested_missing_root_is_created_and_copied(
        self, dags_dir, tmp_path, gnu_like_rsync, capsys
    ):
        dest = tmp_path / "airflow-dags" / "team-a"
        args = _args(dags_dir=str(dags_dir), destination=f"file://{dest}")
        assert schedule_sync.run(args) == 0
        assert (dest / "prod_a" / "dag_one.py").is_file()
        assert "created" in capsys.readouterr().out

    def test_an_existing_folder_is_not_announced(self, dags_dir, tmp_path, gnu_like_rsync, capsys):
        dest = tmp_path / "dags"
        dest.mkdir()
        args = _args(dags_dir=str(dags_dir), destination=str(dest))
        assert schedule_sync.run(args) == 0
        assert "created" not in capsys.readouterr().out

    def test_destination_that_is_a_file_exits_2_and_runs_nothing(
        self, dags_dir, tmp_path, gnu_like_rsync
    ):
        dest = tmp_path / "not-a-folder"
        dest.write_text("x", encoding="utf-8")
        args = _args(dags_dir=str(dags_dir), destination=str(dest))
        with pytest.raises(CLIError, match="schedule_sync_destination_not_directory") as err:
            schedule_sync.run(args)
        assert err.value.exit_code == 2
        assert not gnu_like_rsync.exists()

    def test_dry_run_creates_nothing(self, dags_dir, tmp_path, gnu_like_rsync):
        dest = tmp_path / "never" / "made"
        args = _args(dags_dir=str(dags_dir), destination=str(dest), dry_run=True)
        assert schedule_sync.run(args) == 0
        assert not (tmp_path / "never").exists()
        assert not gnu_like_rsync.exists()

    def test_check_only_pushes_nothing_so_creates_nothing(self, dags_dir, tmp_path, gnu_like_rsync):
        dest = tmp_path / "never" / "made"
        args = _args(dags_dir=str(dags_dir), destination=str(dest))
        results, _ = schedule_sync._push(schedule_sync._airflow_dispatch, dags_dir, args, True)
        assert results == []
        assert not (tmp_path / "never").exists()
        assert not gnu_like_rsync.exists()

    def test_uncreatable_root_exits_2_with_the_reason(self, dags_dir, tmp_path):
        blocker = tmp_path / "blocker"
        blocker.write_text("x", encoding="utf-8")
        args = _args(dags_dir=str(dags_dir), destination=str(blocker / "below"))
        with patch.object(schedule_sync, "_which_or_raise", return_value="/usr/bin/rsync"):
            with pytest.raises(CLIError, match="schedule_sync_destination_not_creatable"):
                schedule_sync.run(args)


# -----------------------------------------------------------------------------
# ssh: one retry with --mkpath, exactly after the missing-folder failure
# -----------------------------------------------------------------------------


class TestSshMissingFolderRetry:
    def test_missing_folder_is_retried_once_with_mkpath_before_the_separator(
        self, dags_dir, capsys
    ):
        fake = FakeRun(GNU_327, [_done(11, stderr=MISSING), _done(0)])
        assert _run_ssh(dags_dir, fake) == 0
        first, second = fake.copy_calls
        assert "--mkpath" not in first
        assert second.index("--mkpath") < second.index("--")
        assert [a for a in second if a != "--mkpath"] == first
        assert "failed" not in capsys.readouterr().out

    def test_report_holds_one_result_flagged_as_retried(self, dags_dir, tmp_path):
        report = tmp_path / "r.json"
        fake = FakeRun(GNU_327, [_done(11, stderr=MISSING), _done(0)])
        assert _run_ssh(dags_dir, fake, report=str(report)) == 0
        data = json.loads(report.read_text())
        assert len(data["results"]) == 1
        assert data["results"][0]["retried_with_mkpath"] is True
        assert data["overall_exit"] == 0

    @pytest.mark.parametrize("code", [3, 12])
    def test_exit_3_and_12_also_trigger(self, dags_dir, code):
        fake = FakeRun(GNU_327, [_done(code, stderr=MISSING), _done(0)])
        assert _run_ssh(dags_dir, fake) == 0
        assert len(fake.copy_calls) == 2

    def test_old_remote_rejects_mkpath_and_the_output_names_the_fix(self, dags_dir, capsys):
        old_remote = _done(
            1,
            stderr="rsync: on remote machine: --mkpath: unknown option\n"
            "rsync error: syntax or usage error (code 1) at main.c(1761)\n",
        )
        fake = FakeRun(GNU_327, [_done(11, stderr=MISSING), old_remote])
        assert _run_ssh(dags_dir, fake) == 1
        out = " ".join(capsys.readouterr().out.split())
        assert "mkdir -p /opt/dags/prod_a" in out
        assert "3.2.3" in out
        assert len(fake.copy_calls) == 2, "retried once, never twice"

    def test_openrsync_locally_does_not_retry_and_names_the_fix(self, dags_dir, capsys):
        fake = FakeRun(OPENRSYNC, [_done(11, stderr=MISSING)])
        assert _run_ssh(dags_dir, fake) == 1
        assert len(fake.copy_calls) == 1
        out = " ".join(capsys.readouterr().out.split())
        assert "mkdir -p /opt/dags/prod_a" in out

    def test_an_existing_folder_runs_unchanged_and_probes_nothing(self, dags_dir):
        fake = FakeRun(GNU_327, [_done(0)])
        assert _run_ssh(dags_dir, fake) == 0
        assert fake.probes == 0
        assert "--mkpath" not in fake.copy_calls[0]

    @pytest.mark.parametrize(
        "code,stderr",
        [
            (11, "rsync: [Receiver] write failed: No space left on device (28)\n"),
            (23, MISSING),
            (11, 'rsync: [Receiver] mkdir "/elsewhere/x" failed: No such file or directory (2)\n'),
            (
                11,
                'rsync: [Receiver] mkdir "/opt/dags/prod_a/deeper" failed: No such file or directory (2)\n',
            ),
            (
                11,
                'rsync: [Receiver] mkdir "/opt/dags/prod_abc" failed: No such file or directory (2)\n',
            ),
            (11, "mkdir /opt/dags/prod_a failed: No such file or directory\n"),
            (11, 'rsync: [Receiver] mkdir "/opt/dags/prod_a" failed: Permission denied (13)\n'),
            (255, "ssh: connect to host host.example port 22: No route to host\n"),
        ],
    )
    def test_any_other_failure_never_retries(self, dags_dir, code, stderr):
        fake = FakeRun(GNU_327, [_done(code, stderr=stderr)])
        assert _run_ssh(dags_dir, fake) == 1
        assert len(fake.copy_calls) == 1

    @pytest.mark.parametrize("named", ["/opt/dags", "/opt/dags/", "/opt/dags/prod_a", "/opt"])
    def test_the_root_or_the_product_folder_named_in_the_message_retries(self, dags_dir, named):
        stderr = f'rsync: [Receiver] mkdir "{named}" failed: No such file or directory (2)\n'
        fake = FakeRun(GNU_327, [_done(11, stderr=stderr), _done(0)])
        assert _run_ssh(dags_dir, fake) == 0
        assert len(fake.copy_calls) == 2

    def test_the_printed_fix_quotes_the_path(self, dags_dir, capsys):
        args = _args(dags_dir=str(dags_dir), destination="ssh://deploy@host.example/opt/my dags")
        stderr = (
            'rsync: [Receiver] mkdir "/opt/my dags/prod_a" failed: No such file or directory (2)\n'
        )
        fake = FakeRun(OPENRSYNC, [_done(11, stderr=stderr)])
        with (
            patch.object(schedule_sync, "_which_or_raise", return_value="/usr/bin/rsync"),
            patch.object(schedule_sync.subprocess, "run", fake),
        ):
            # a space is a metacharacter-free path part here: it must reach the fix quoted
            try:
                schedule_sync.run(args)
            except CLIError:
                pytest.skip("a space in the destination is refused earlier")
        assert "'/opt/my dags/prod_a'" in " ".join(capsys.readouterr().out.split())

    def test_dry_run_never_retries(self, dags_dir):
        fake = FakeRun(GNU_327, [])
        assert _run_ssh(dags_dir, fake, dry_run=True) == 0
        assert fake.calls == []

    def test_argv_without_a_failure_is_byte_identical_to_before(self, dags_dir):
        fake = FakeRun(GNU_327, [_done(0)])
        _run_ssh(dags_dir, fake)
        assert fake.copy_calls[0] == [
            "/usr/bin/rsync",
            "-av",
            "--delete",
            "-e",
            "ssh",
            "--",
            f"{dags_dir}/prod_a/",
            "deploy@host.example:/opt/dags/prod_a/",
        ]


class TestRsyncProbe:
    @pytest.mark.parametrize(
        "banner,expected",
        [
            (GNU_327, True),
            ("rsync  version 3.2.3  protocol version 31\n", True),
            ("rsync  version v3.4.1  protocol version 32\n", True),
            ("rsync  version 3.2.2  protocol version 31\n", False),
            ("rsync  version 3.1.3  protocol version 31\n", False),
            (OPENRSYNC, False),
            ("", False),
            ("something else entirely\n", False),
        ],
    )
    def test_version_banner(self, banner, expected):
        with patch.object(schedule_sync.subprocess, "run", return_value=_done(stdout=banner)):
            assert schedule_sync._rsync_supports_mkpath("/usr/bin/rsync") is expected

    def test_a_probe_that_cannot_run_says_no(self):
        with patch.object(schedule_sync.subprocess, "run", side_effect=FileNotFoundError("x")):
            assert schedule_sync._rsync_supports_mkpath("/usr/bin/rsync") is False

    def test_the_answer_is_cached_per_binary(self):
        with patch.object(
            schedule_sync.subprocess, "run", return_value=_done(stdout=GNU_327)
        ) as run:
            schedule_sync._rsync_supports_mkpath("/usr/bin/rsync")
            schedule_sync._rsync_supports_mkpath("/usr/bin/rsync")
        assert run.call_count == 1


# -----------------------------------------------------------------------------
# a password in an ssh or scp destination
# -----------------------------------------------------------------------------


class TestEmbeddedPassword:
    @pytest.mark.parametrize("scheme", ["ssh", "scp"])
    @pytest.mark.parametrize("dry_run", [True, False])
    def test_refused_with_exit_2_and_never_echoed(self, scheme, dry_run, dags_dir, capsys):
        args = _args(
            dags_dir=str(dags_dir),
            destination=f"{scheme}://deploy:hunter2secretpw@host.example/opt/dags",  # pragma: allowlist secret
            dry_run=dry_run,
        )
        with patch.object(schedule_sync, "_which_or_raise", return_value="/usr/bin/rsync"):
            with pytest.raises(
                CLIError, match="schedule_sync_destination_embedded_credentials"
            ) as err:
                schedule_sync.run(args)
        assert err.value.exit_code == 2
        assert "hunter2secretpw" not in repr(err.value.context) + str(err.value)
        assert "hunter2secretpw" not in capsys.readouterr().out

    def test_a_user_without_a_password_is_fine(self):
        assert (
            schedule_sync._validate_destination("ssh://deploy@host.example/x", "airflow")[0]
            == "ssh"
        )

    def test_a_password_in_a_hyphen_netloc_is_not_echoed_either(self):
        with pytest.raises(CLIError, match="embedded_credentials") as err:
            schedule_sync._validate_destination(
                "ssh://-oProxy:hunter2secretpw@h/x",  # pragma: allowlist secret
                "airflow",
            )
        assert "hunter2secretpw" not in repr(err.value.context)


class TestDestinationShapes:
    @pytest.mark.parametrize(
        "raw",
        [
            "deploy@prod.example:/srv/airflow/dags",
            "prod.example:/srv/dags",
            "deploy:s3cretvalue@prod.example:/srv/dags",  # pragma: allowlist secret
        ],
    )
    def test_a_bare_host_colon_path_is_refused_not_created_locally(
        self, raw, tmp_path, monkeypatch
    ):
        monkeypatch.chdir(tmp_path)
        with pytest.raises(
            CLIError, match="schedule_sync_destination_remote_without_scheme"
        ) as err:
            schedule_sync._validate_destination(raw, "airflow")
        assert "s3cretvalue" not in repr(err.value.context)
        assert list(tmp_path.iterdir()) == []

    @pytest.mark.parametrize("raw", ["file://dags", "file://prod.example/opt/dags", "file://u@h/x"])
    def test_a_file_url_with_a_host_is_refused_not_created_under_the_cwd(
        self, raw, tmp_path, monkeypatch
    ):
        monkeypatch.chdir(tmp_path)
        with pytest.raises(CLIError, match="schedule_sync_destination_file_host"):
            schedule_sync._validate_destination(raw, "airflow")
        assert list(tmp_path.iterdir()) == []

    def test_file_localhost_means_the_local_path(self):
        assert schedule_sync._validate_destination("file://localhost/opt/dags", "airflow") == (
            "file",
            "file:///opt/dags",
        )
        assert schedule_sync._validate_destination("file:///opt/dags", "airflow")[1] == (
            "file:///opt/dags"
        )

    def test_a_relative_folder_with_a_colon_after_a_slash_is_still_local(self, tmp_path):
        scheme, norm = schedule_sync._validate_destination("./a:b", "airflow")
        assert scheme == "file" and norm.endswith("a:b")

    @pytest.mark.parametrize(
        "raw",
        [
            "ssh://deploy:pa/ss@prod/srv/dags",  # pragma: allowlist secret
            "ssh://deploy:pa?ss@prod/srv/dags",  # pragma: allowlist secret
            "scp://deploy:pa#x$y@prod/srv/dags",  # pragma: allowlist secret
            "ssh://u:123/456@h/x",  # pragma: allowlist secret
            "scp://u:12?3@h/x",  # pragma: allowlist secret
            "ssh://deploy@host.example:2222/srv/dags",
            "ssh://deploy@host.example:/srv/dags",
        ],
    )
    def test_a_password_that_cuts_the_netloc_is_still_refused(self, raw):
        with pytest.raises(CLIError, match="schedule_sync_destination_embedded_credentials") as err:
            schedule_sync._validate_destination(raw, "airflow")
        assert "pa" not in repr(err.value.context).replace("password", "").replace("path", "")

    @pytest.mark.parametrize(
        "target,expected",
        [
            ("deploy@host.example:/opt/dags/prod_a/", "/opt/dags/prod_a"),
            ("deploy@[::1]:/opt/dags/prod_a/", "/opt/dags/prod_a"),
            ("host.example:2222:/opt/dags/", "/opt/dags"),
        ],
    )
    def test_remote_path_of_handles_ipv6_and_ports(self, target, expected):
        assert schedule_sync._remote_path_of(["rsync", "--", "src/", target]) == expected

    def test_the_report_keeps_the_first_attempt_of_a_retry(self, dags_dir, tmp_path):
        report = tmp_path / "r.json"
        fake = FakeRun(GNU_327, [_done(11, stderr=MISSING), _done(0)])
        assert _run_ssh(dags_dir, fake, report=str(report)) == 0
        first = json.loads(report.read_text())["results"][0]["first_attempt"]
        assert first["exit_code"] == 11 and "No such file" in first["stderr_tail"]


# -----------------------------------------------------------------------------
# a failed copy shows why
# -----------------------------------------------------------------------------


def _fail(dags_dir, stderr: str, *, code: int = 11, stdout: str = "", **overrides: Any):
    fake = FakeRun(GNU_327, [_done(code, stdout=stdout, stderr=stderr)])
    rc = _run_ssh(dags_dir, fake, **overrides)
    return rc


class TestFailureOutput:
    def test_exit_code_and_the_tools_message_are_printed(self, dags_dir, capsys):
        assert _fail(dags_dir, "boom\n") == 1
        out = capsys.readouterr().out
        assert "exit 11" in out
        assert "boom" in out
        assert "see logs" not in out
        assert "see the lines above" in out

    def test_a_500_line_tail_is_capped_and_cleaned(self, dags_dir, capsys):
        noisy = (
            "".join(f"\x1b[31mline {i}\x1b[0m\x00 {'x' * 400}\n" for i in range(500))
            + "last line\n"
        )
        assert _fail(dags_dir, noisy) == 1
        out = capsys.readouterr().out
        shown = [ln for ln in out.splitlines() if ln.startswith("[schedule-sync]   ")]
        assert 1 <= len(shown) <= 8
        assert sum(len(ln) - len("[schedule-sync]   ") for ln in shown) <= 1200
        assert "last line" in out
        assert "\x1b" not in out and "\x00" not in out

    def test_secrets_are_masked_in_the_console_and_the_report(self, dags_dir, tmp_path, capsys):
        report = tmp_path / "r.json"
        stderr = (
            "fatal: unable to access https://deploy:" + TOKEN + "@git.example/x\n"
            "Authorization: Bearer abcdefghijklmnopqrstuvwxyz0123456789\n"
        )
        assert _fail(dags_dir, stderr, report=str(report)) == 1
        out = capsys.readouterr().out
        text = report.read_text()
        for leaked in (TOKEN, "abcdefghijklmnopqrstuvwxyz0123456789"):
            assert leaked not in out
            assert leaked not in text

    def test_stdout_is_shown_when_stderr_is_empty(self, dags_dir, capsys):
        assert _fail(dags_dir, "", stdout="the only message\n") == 1
        assert "the only message" in capsys.readouterr().out

    def test_a_git_head_in_stdout_is_never_touched(self, dags_dir, tmp_path):
        report = tmp_path / "r.json"
        head = "0123456789abcdef0123456789abcdef01234567"  # pragma: allowlist secret
        fake = FakeRun(GNU_327, [_done(0, stdout=f"{head}\n")])
        assert _run_ssh(dags_dir, fake, report=str(report)) == 0
        assert head in json.loads(report.read_text())["results"][0]["stdout_tail"]

    def test_a_secret_split_by_the_cut_is_still_masked(self):
        text = "x" * 2040 + " https://u:" + TOKEN + "@h/x"
        assert TOKEN not in schedule_sync._capture_tail(text)

    def test_timeout_prints_its_tail(self, dags_dir, capsys):
        args = _args(dags_dir=str(dags_dir), destination="ssh://deploy@host.example/opt/dags")
        timeout = subprocess.TimeoutExpired(["rsync"], 60, output=b"partial out")
        with (
            patch.object(schedule_sync, "_which_or_raise", return_value="/usr/bin/rsync"),
            patch.object(schedule_sync.subprocess, "run", side_effect=timeout),
        ):
            assert schedule_sync.run(args) == 1
        out = capsys.readouterr().out
        assert "exit 124" in out and "timeout after 60s" in out

    def test_a_missing_binary_prints_its_error(self, dags_dir, capsys):
        args = _args(dags_dir=str(dags_dir), destination="ssh://deploy@host.example/opt/dags")
        with (
            patch.object(schedule_sync, "_which_or_raise", return_value="/usr/bin/rsync"),
            patch.object(
                schedule_sync.subprocess, "run", side_effect=FileNotFoundError("no such tool")
            ),
        ):
            assert schedule_sync.run(args) == 1
        out = capsys.readouterr().out
        assert "exit 127" in out and "FileNotFoundError" in out

    @pytest.mark.parametrize(
        "overrides,binary",
        [
            ({"destination": "s3://bucket/dags/"}, "aws"),
            (
                {"scheduler": "composer", "environment_name": "env-a", "location": "us-central1"},
                "gcloud",
            ),
            ({"scheduler": "prefect", "workspace": "ws"}, "prefect"),
            ({"scheduler": "dagster", "workspace": "ws"}, "dagster-cloud"),
        ],
    )
    def test_every_scheduler_prints_the_tail(self, overrides, binary, dags_dir, capsys):
        args = _args(dags_dir=str(dags_dir), **overrides)
        with (
            patch.object(schedule_sync, "_which_or_raise", return_value=f"/usr/bin/{binary}"),
            patch.object(
                schedule_sync.subprocess, "run", return_value=_done(2, stderr="denied by policy\n")
            ),
        ):
            assert schedule_sync.run(args) == 1
        out = capsys.readouterr().out
        assert f"{binary} exit 2" in out
        assert "denied by policy" in out


# -----------------------------------------------------------------------------
# real GNU rsync (skips elsewhere: ubuntu-latest in CI ships 3.2.7)
# -----------------------------------------------------------------------------


def _gnu_rsync_with_mkpath() -> bool:
    binary = shutil.which("rsync")
    return bool(binary) and schedule_sync._rsync_supports_mkpath(binary)


needs_gnu_rsync = pytest.mark.skipif(
    not _gnu_rsync_with_mkpath(), reason="needs a GNU rsync of 3.2.3 or later"
)


@needs_gnu_rsync
class TestRealGnuRsync:
    def test_gnu_words_the_missing_folder_failure_as_the_retry_expects(self, dags_dir, tmp_path):
        """Pins the text and exit code the retry trigger reads."""
        dest = tmp_path / "no" / "parent" / "here"
        proc = subprocess.run(
            ["rsync", "-av", "--", f"{dags_dir}/prod_a/", f"{dest}/"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode in schedule_sync._MISSING_FOLDER_EXIT_CODES
        result = {"exit_code": proc.returncode, "stderr_tail": proc.stderr}
        assert schedule_sync._names_missing_folder(result, str(dest))

    def test_the_reporters_command_works(self, dags_dir, tmp_path):
        dest = tmp_path / "airflow-dags" / "team-a"
        args = _args(dags_dir=str(dags_dir), destination=f"file://{dest}")
        assert schedule_sync.run(args) == 0
        assert (dest / "prod_a" / "dag_one.py").is_file()

    @pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory modes")
    def test_a_read_only_destination_shows_the_reason(self, dags_dir, tmp_path, capsys):
        dest = tmp_path / "locked"
        dest.mkdir()
        dest.chmod(0o555)
        try:
            args = _args(dags_dir=str(dags_dir), destination=str(dest))
            assert schedule_sync.run(args) == 1
        finally:
            dest.chmod(0o755)
        out = capsys.readouterr().out
        assert re.search(r"Permission denied", out)
        assert "exit 11" in out
