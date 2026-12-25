# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A pre-land hook a build names must start, or the build fails before anything lands.

``execute_duckdb_build`` started each hook inside ``except Exception`` and logged only the
class name at DEBUG, so a hook that could not start left the build running without it: exit 0
and no PII scan. The hooks package also built its registry at import, key resolution included,
so the one hook that could not resolve its key took the others down with it. A tokenization
key that only a project ``.env`` holds (forge does not read it from there) and one that is not
UTF-8 text both ended that way.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build._errors import FluidUserError
from fluid_build.build_runners.hooks import tokenize_pii
from fluid_build.credentials import dotenv_store

duckdb = pytest.importorskip("duckdb")

pytestmark = pytest.mark.unit

KEY = "FLUID_PII_TOKENIZATION_KEY"

_CONTRACT = """\
fluidVersion: "0.7.5"
kind: DataProduct
id: library.members
name: Members
builds:
  - id: ingest
    pattern: acquisition
    engine: duckdb
    properties:
      preLand: {pre_land}
      source:
        kind: filesystem
        mode: full_refresh
        connection: {{uri: {source}}}
        reader: {{format: csv, options: {{all_varchar: true}}}}
        streams: [members]
      sink: {{format: parquet}}
    outputs: [members]
exposes:
  - exposeId: members
    kind: table
    binding:
      platform: local
      format: parquet
      location: {{path: ./out/members.parquet}}
    contract:
      schema:
        - {{name: id, type: VARCHAR}}
        - {{name: email, type: VARCHAR}}
"""


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv(KEY, raising=False)
    monkeypatch.setattr(dotenv_store, "_IGNORED_FROM_PROJECT", {})
    monkeypatch.chdir(tmp_path)


def _write_project(tmp_path: Path, pre_land: List[str]) -> Dict[str, Any]:
    source = tmp_path / "members.csv"
    source.write_text("id,email\n1,reader@example.com\n2,borrower@example.org\n", encoding="utf-8")
    text = _CONTRACT.format(pre_land=json.dumps(pre_land), source=source.as_posix())
    (tmp_path / "contract.fluid.yaml").write_text(text, encoding="utf-8")
    return dict(yaml.safe_load(text))


def _run(tmp_path: Path, pre_land: List[str]) -> int:
    from fluid_build.build_runners.duckdb.runner import execute_duckdb_build

    doc = _write_project(tmp_path, pre_land)
    return execute_duckdb_build(doc["builds"][0], doc, tmp_path)


_FRESH_PROCESS = """
import sys
from pathlib import Path

import yaml

from fluid_build.credentials import dotenv_store

root = Path(sys.argv[1])
dotenv_store.DotEnvCredentialStore(project_root=root).load()  # what the CLI does first
from fluid_build.build_runners.duckdb.runner import execute_duckdb_build

doc = yaml.safe_load((root / "contract.fluid.yaml").read_text(encoding="utf-8"))
print("exit", execute_duckdb_build(doc["builds"][0], doc, root))
"""


def _run_in_a_fresh_process(
    tmp_path: Path, pre_land: List[str]
) -> "subprocess.CompletedProcess[str]":
    """As ``fluid apply`` runs it: the ``.env`` is read first, and the hooks package is imported
    for the first time by the build that names a hook, not by an earlier test."""
    _write_project(tmp_path, pre_land)
    (tmp_path / ".env").write_text(f"{KEY}=a-project-key-of-some-length\n", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k != KEY}
    return subprocess.run(
        [sys.executable, "-c", _FRESH_PROCESS, str(tmp_path)],
        capture_output=True,
        text=True,
        env=env,
        cwd=tmp_path,
        timeout=300,
    )


def _landed(tmp_path: Path) -> bool:
    return (tmp_path / "out" / "members.parquet").exists()


def _pii_findings(tmp_path: Path) -> Dict[str, List[str]]:
    (record,) = (tmp_path / ".fluid" / "runs").rglob("*.json")
    return dict(json.loads(record.read_text(encoding="utf-8"))["facets"].get("pii_findings", {}))


def _project_dotenv_holds_the_key(tmp_path: Path) -> None:
    """What the loader does with a ``.env`` that sets the key: ignores it and remembers that."""
    (tmp_path / ".env").write_text(f"{KEY}=a-project-key-of-some-length\n", encoding="utf-8")
    dotenv_store.DotEnvCredentialStore(project_root=tmp_path).load()
    assert dotenv_store.ignored_from_project(KEY) == ".env"


# ── a hook that cannot start fails the build, before anything lands ─────


def test_a_tokenize_hook_whose_key_only_a_project_dotenv_holds_fails_the_build(
    tmp_path: Path,
) -> None:
    _project_dotenv_holds_the_key(tmp_path)

    with pytest.raises(FluidUserError) as raised:
        _run(tmp_path, ["dlp_scan", "tokenize_pii"])

    error = raised.value
    assert error.code == "pre_land_hook_cannot_start"
    assert "tokenize_pii" in error.what and "the build did not run" in error.what
    assert error.where == "builds[id=ingest].properties.preLand"
    # The hook's own words: where the key was found, why it does not count, where it can be set.
    assert ".env" in error.why and "cannot set it" in error.why
    assert "shell, CI or the secrets file" in error.why
    assert not _landed(tmp_path) and not (tmp_path / ".fluid").exists()


def test_the_error_text_the_build_prints(tmp_path: Path) -> None:
    """The refusal as a person reads it. The upgrade note quotes this, so a change is a decision."""
    _project_dotenv_holds_the_key(tmp_path)

    with pytest.raises(FluidUserError) as raised:
        _run(tmp_path, ["tokenize_pii"])

    assert (
        raised.value.what
        == "the pre-land hook 'tokenize_pii' cannot start, so the build did not run"
    )
    assert raised.value.why == (
        "tokenize_pii: FLUID_PII_TOKENIZATION_KEY is set in .env, and a project .env cannot set "
        "it. Set it in the shell, CI or the secrets file, or tokens would differ on every run."
    )
    assert raised.value.fix == "Fix the cause named above, then run the build again."


def test_a_key_that_is_not_utf8_text_fails_the_build_and_is_never_shown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.name == "nt":
        pytest.skip("a Windows environment holds text: its values cannot carry raw bytes")
    monkeypatch.setenv(KEY, os.fsdecode(b"\xff\xfe-not-text"))

    with pytest.raises(FluidUserError) as raised:
        _run(tmp_path, ["tokenize_pii"])

    error = raised.value
    assert "tokenize_pii" in error.what
    assert "FLUID_PII_TOKENIZATION_KEY is not valid UTF-8 text" in error.why
    assert error.__cause__ is None and error.__context__ is None  # nothing of the key in a chain
    assert "not-text" not in " ".join([error.what, error.why, error.fix, error.where or ""])
    assert not _landed(tmp_path)


def test_a_hook_that_fails_in_a_way_it_did_not_write_is_named_by_its_class_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An exception from elsewhere can carry a connection string: only its class is shown."""

    text = "text of the error that must not be shown"

    def broken() -> bytes:
        raise RuntimeError(text)

    monkeypatch.setattr(tokenize_pii, "_resolve_default_key", broken)

    with pytest.raises(FluidUserError) as raised:
        _run(tmp_path, ["tokenize_pii"])

    shown = " ".join([raised.value.what, raised.value.why, raised.value.fix])
    assert "RuntimeError" in raised.value.why
    assert "must not be shown" not in shown
    assert raised.value.__cause__ is None and raised.value.__context__ is None
    assert not _landed(tmp_path)


def test_a_dlp_scan_hook_that_cannot_be_built_fails_the_build_the_same_way(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fluid_build.build_runners.hooks import dlp_scan

    class Broken:
        def __init__(self) -> None:
            raise OSError("/home/someone/private/path")

    monkeypatch.setattr(dlp_scan, "DlpScanHook", Broken)

    with pytest.raises(FluidUserError) as raised:
        _run(tmp_path, ["dlp_scan"])

    assert "dlp_scan" in raised.value.what and "OSError" in raised.value.why
    assert "private/path" not in " ".join([raised.value.what, raised.value.why])
    assert not _landed(tmp_path)


def test_the_dispatcher_says_why_and_fails_that_build(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from fluid_build.build_runners import base

    _project_dotenv_holds_the_key(tmp_path)
    doc = _write_project(tmp_path, ["dlp_scan", "tokenize_pii"])

    assert base._execute_acquisition_build(doc["builds"][0], doc, tmp_path, dry_run=False) == 1

    shown = capsys.readouterr().out
    assert "the pre-land hook 'tokenize_pii' cannot start, so the build did not run" in shown
    assert "in: builds[id=ingest].properties.preLand" in shown
    assert "why: tokenize_pii: FLUID_PII_TOKENIZATION_KEY is set in .env" in shown
    assert "fix: Fix the cause named above, then run the build again." in shown
    assert not _landed(tmp_path)


def test_the_dispatcher_refuses_only_a_hook_that_cannot_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Any other failure of a runner is not turned into a printed line and a return code."""
    from fluid_build.build_runners import base
    from fluid_build.build_runners.duckdb import runner as duckdb_runner

    class Elsewhere(FluidUserError):
        pass

    def broken(*_args: Any, **_kwargs: Any) -> int:
        raise Elsewhere(what="w", why="y", fix="f", doc="d")

    monkeypatch.setattr(duckdb_runner, "execute_duckdb_build", broken)
    doc = _write_project(tmp_path, [])

    with pytest.raises(Elsewhere):
        base._execute_acquisition_build(doc["builds"][0], doc, tmp_path, dry_run=False)


def test_a_refused_build_does_not_stop_the_builds_after_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Refused like a template that cannot render: that build fails, and the loop, the summary
    and the other builds go on. Before, an unstartable hook was skipped and every build ran."""
    import argparse

    from fluid_build.build_runners import base

    _project_dotenv_holds_the_key(tmp_path)
    for name in ("members", "visits"):
        (tmp_path / f"{name}.csv").write_text("id,email\n1,reader@example.com\n", encoding="utf-8")

    def build(name: str, pre_land: List[str]) -> Dict[str, Any]:
        return {
            "id": f"ingest_{name}",
            "pattern": "acquisition",
            "engine": "duckdb",
            "properties": {
                "preLand": pre_land,
                "source": {
                    "kind": "filesystem",
                    "mode": "full_refresh",
                    "connection": {"uri": (tmp_path / f"{name}.csv").as_posix()},
                    "reader": {"format": "csv", "options": {"all_varchar": True}},
                    "streams": [name],
                },
                "sink": {"format": "parquet"},
            },
            "outputs": [name],
        }

    def expose(name: str) -> Dict[str, Any]:
        return {
            "exposeId": name,
            "kind": "table",
            "binding": {
                "platform": "local",
                "format": "parquet",
                "location": {"path": f"./out/{name}.parquet"},
            },
            "contract": {"schema": [{"name": "id", "type": "VARCHAR"}]},
        }

    contract = {
        "fluidVersion": "0.7.5",
        "kind": "DataProduct",
        "id": "library.members",
        "name": "Members",
        "builds": [build("members", ["tokenize_pii"]), build("visits", [])],
        "exposes": [expose("members"), expose("visits")],
    }
    args = argparse.Namespace(
        contract=str(tmp_path / "contract.fluid.yaml"),
        build_id=None,
        dry_run=False,
        fail_fast=False,
        delay=0,
        no_output=True,
        sample_rows=None,
        env=None,
        mode="amend-and-build",
        allow_skipped_builds=False,
    )
    (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")

    assert base.run_builds_from_args(args, logging.getLogger("t"), contract=contract) == 1

    captured = capsys.readouterr()
    shown = captured.out + captured.err  # the summary prints a failure count on stderr
    assert "cannot start, so the build did not run" in shown
    assert "Executed: 1" in shown and "Failed: 1" in shown
    assert (tmp_path / "out" / "visits.parquet").exists()
    assert not (tmp_path / "out" / "members.parquet").exists()


def test_a_dry_run_refuses_too_so_the_plan_is_not_a_false_all_clear(tmp_path: Path) -> None:
    from fluid_build.build_runners.duckdb.runner import execute_duckdb_build

    _project_dotenv_holds_the_key(tmp_path)
    doc = yaml.safe_load(
        _CONTRACT.format(pre_land='["tokenize_pii"]', source=(tmp_path / "x.csv").as_posix())
    )

    with pytest.raises(FluidUserError):
        execute_duckdb_build(doc["builds"][0], doc, tmp_path, dry_run=True)


# ── the hooks that can start still run ───────────────────────────────────


def test_dlp_scan_alone_still_runs_when_the_key_is_only_in_a_project_dotenv(
    tmp_path: Path,
) -> None:
    """Only the tokenize hook reads the key: a build that does not name it is not affected.

    A fresh process, because the package's first import is where the key used to be read.
    """
    done = _run_in_a_fresh_process(tmp_path, ["dlp_scan"])

    assert done.returncode == 0 and "exit 0" in done.stdout, done.stderr[-600:]
    assert _landed(tmp_path)
    assert _pii_findings(tmp_path) == {"members": ["email"]}


def test_a_fresh_process_that_names_the_tokenize_hook_refuses_with_the_hooks_words(
    tmp_path: Path,
) -> None:
    done = _run_in_a_fresh_process(tmp_path, ["dlp_scan", "tokenize_pii"])

    assert done.returncode != 0 and "exit 0" not in done.stdout
    assert "cannot start" in done.stderr and "tokenize_pii" in done.stderr
    assert not _landed(tmp_path)


def test_no_key_anywhere_keeps_the_random_key_fallback_and_warns_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        assert _run(tmp_path, ["dlp_scan", "tokenize_pii"]) == 0

    assert _landed(tmp_path)
    assert _pii_findings(tmp_path) == {"members": ["email"]}
    assert caplog.text.count("ephemeral random key") == 1


def test_the_operators_key_starts_the_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _project_dotenv_holds_the_key(tmp_path)
    monkeypatch.setenv(KEY, "an-operator-key-of-some-length")

    with caplog.at_level(logging.WARNING):
        assert _run(tmp_path, ["tokenize_pii"]) == 0

    assert _landed(tmp_path) and "ephemeral random key" not in caplog.text


@pytest.mark.parametrize("hook_id", ["future_hook", "emit_lineage_input", "quality_gate"])
def test_an_id_the_runner_does_not_start_is_skipped_as_before(tmp_path: Path, hook_id: str) -> None:
    """``quality_gate`` is read per row elsewhere, ``emit_lineage_input`` has no place in this
    runner and an id nobody knows may come from a later release: none of them stops a build."""
    _project_dotenv_holds_the_key(tmp_path)

    assert _run(tmp_path, [hook_id]) == 0
    assert _landed(tmp_path)


def test_an_alias_and_a_capital_letter_name_the_same_hook(tmp_path: Path) -> None:
    _project_dotenv_holds_the_key(tmp_path)

    with pytest.raises(FluidUserError) as raised:
        _run(tmp_path, [" Tokenize "])

    assert "'tokenize_pii'" in raised.value.what


# ── the hooks no longer depend on one another's key ──────────────────────


def test_importing_one_hook_does_not_resolve_another_hooks_key() -> None:
    """In a fresh interpreter, as a build starts: the registry was built at import, key included."""
    code = (
        "from fluid_build.credentials import dotenv_store\n"
        f"dotenv_store._IGNORED_FROM_PROJECT[{KEY!r}] = '.env'\n"
        "import fluid_build.build_runners.hooks.dlp_scan\n"
        "from fluid_build.build_runners.hooks import REGISTRY\n"
        "print(sorted(REGISTRY))\n"
    )
    env = {k: v for k, v in os.environ.items() if k != KEY}

    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=120
    )

    assert done.returncode == 0, done.stderr[-600:]
    assert "['dlp_scan', 'emit_lineage_input', 'quality_gate', 'tokenize_pii']" in done.stdout


def test_the_package_imports_no_hook_until_one_is_used() -> None:
    """A fresh interpreter: the package holds no hook module until a name asks for it, and the
    names it always had (a class, a module, ``REGISTRY``) still work."""
    code = (
        "import sys\n"
        "import fluid_build.build_runners.hooks as hooks\n"
        "names = ['dlp_scan', 'emit_lineage_input', 'quality_gate', 'tokenize_pii', 'start']\n"
        "loaded = [n for n in names if f'fluid_build.build_runners.hooks.{n}' in sys.modules]\n"
        "assert loaded == [], loaded\n"
        "assert hooks.tokenize_pii.TokenizePiiHook is hooks.TokenizePiiHook\n"
        "from fluid_build.build_runners.hooks import DlpScanHook\n"
        "assert hooks.dlp_scan.DlpScanHook is DlpScanHook\n"
        "assert sorted(hooks.REGISTRY) == ['dlp_scan', 'emit_lineage_input', "
        "'quality_gate', 'tokenize_pii']\n"
        "try:\n"
        "    hooks.nothing_here\n"
        "except AttributeError:\n"
        "    print('ok')\n"
    )
    env = {k: v for k, v in os.environ.items() if k != KEY}

    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=120
    )

    assert done.returncode == 0 and done.stdout.strip() == "ok", done.stderr[-600:]


def test_the_package_builds_its_registry_without_reading_a_key() -> None:
    import fluid_build.build_runners.hooks as hooks
    from fluid_build.build_runners.hooks import dlp_scan

    dotenv_store._IGNORED_FROM_PROJECT[KEY] = ".env"  # a key that cannot be used

    assert sorted(hooks.REGISTRY) == [
        "dlp_scan",
        "emit_lineage_input",
        "quality_gate",
        "tokenize_pii",
    ]
    assert hooks.DlpScanHook is dlp_scan.DlpScanHook
    with pytest.raises(AttributeError):
        hooks.nothing_here  # noqa: B018


@pytest.mark.parametrize(
    "ids, names",
    [
        (["tokenize_pii"], ["dlp_scan", "tokenize_pii"]),
        (["tokenize"], ["dlp_scan", "tokenize_pii"]),
        (["dlp_scan", "tokenize_pii"], ["dlp_scan", "tokenize_pii"]),
        (["tokenize_pii", "dlp_scan"], ["tokenize_pii", "dlp_scan"]),
        (["dlp_scan"], ["dlp_scan"]),
        (["quality_gate"], []),
    ],
    ids=lambda value: "+".join(value) or "none",
)
def test_the_tokenizer_brings_the_scan_it_works_on(ids: List[str], names: List[str]) -> None:
    """``tokenize_pii`` recognises nothing itself. The scan comes with it, once."""
    from fluid_build.build_runners.hooks.start import start_pre_land_hooks

    assert [hook.name for hook in start_pre_land_hooks(ids)] == names


def test_a_scan_that_cannot_start_refuses_the_build_when_the_tokenizer_brought_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fluid_build.build_runners.hooks import start

    def broken() -> Any:
        raise OSError("/a/private/path")

    monkeypatch.setitem(start._STARTERS, "dlp_scan", broken)

    with pytest.raises(start.PreLandHookError) as raised:
        start.start_pre_land_hooks(["tokenize_pii"], build_id="ingest")

    assert "'dlp_scan'" in raised.value.what and "OSError" in str(raised.value.why)
    assert "/a/private/path" not in str(raised.value)


def test_started_hooks_come_back_in_the_order_the_contract_names_them() -> None:
    from fluid_build.build_runners.hooks.start import start_pre_land_hooks

    started = start_pre_land_hooks(["tokenize", "quality_gate", "future_hook", " DLP_SCAN "])

    assert [hook.name for hook in started] == ["tokenize_pii", "dlp_scan"]


def test_a_control_character_in_a_build_id_is_spelled_out_in_the_error() -> None:
    from fluid_build.build_runners.hooks.start import start_pre_land_hooks

    dotenv_store._IGNORED_FROM_PROJECT[KEY] = ".env"

    with pytest.raises(FluidUserError) as raised:
        start_pre_land_hooks(["tokenize_pii"], build_id="ingest\x1b[31m")

    assert "\x1b" not in (raised.value.where or "")
    assert raised.value.where == "builds[id=ingest\\x1b[31m].properties.preLand"


def test_the_error_names_no_build_when_the_build_has_no_id() -> None:
    from fluid_build.build_runners.hooks.start import start_pre_land_hooks

    dotenv_store._IGNORED_FROM_PROJECT[KEY] = ".env"

    with pytest.raises(FluidUserError) as raised:
        start_pre_land_hooks(["tokenize_pii"])

    assert raised.value.where == "properties.preLand"


@pytest.mark.skipif(os.name == "nt", reason="a Windows environment holds text")
def test_the_refusal_of_a_key_that_is_not_text_carries_no_chain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ``UnicodeEncodeError`` it replaces holds the key itself."""
    monkeypatch.setenv(KEY, os.fsdecode(b"\xff\xfe-not-text"))

    with pytest.raises(ValueError) as raised:
        tokenize_pii._resolve_default_key()

    assert raised.value.__cause__ is None and raised.value.__context__ is None


def test_a_tokenize_hook_resolves_its_key_when_it_starts_not_when_it_is_built() -> None:
    dotenv_store._IGNORED_FROM_PROJECT[KEY] = ".env"
    hook = tokenize_pii.TokenizePiiHook()

    with pytest.raises(ValueError, match="cannot set it"):
        hook.start()
    with pytest.raises(ValueError, match="cannot set it"):
        hook.apply([{"email": "reader@example.com"}], {"classifications": {"email": ["email"]}})


def test_the_key_is_read_at_first_use_and_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = {"classifications": {"email": ["email"]}}
    hook = tokenize_pii.TokenizePiiHook()
    monkeypatch.setenv(KEY, "key-at-first-use")

    first = hook.apply([{"email": "reader@example.com"}], ctx).records[0]["email"]
    monkeypatch.setenv(KEY, "a-key-set-later")
    second = hook.apply([{"email": "reader@example.com"}], ctx).records[0]["email"]

    assert (
        first == second == tokenize_pii._hmac_token("reader@example.com", key=b"key-at-first-use")
    )


def test_threads_that_first_use_a_hook_together_share_one_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def slow_random_key() -> bytes:
        time.sleep(0.02)  # wide enough for every thread to be inside it at once, unguarded
        return secrets.token_bytes(32)

    monkeypatch.setattr(tokenize_pii, "_resolve_default_key", slow_random_key)
    hook = tokenize_pii.TokenizePiiHook()
    ctx = {"classifications": {"email": ["email"]}}
    barrier = threading.Barrier(8)
    tokens: List[Any] = []

    def work() -> None:
        barrier.wait()
        tokens.append(hook.apply([{"email": "reader@example.com"}], ctx).records[0]["email"])

    threads = [threading.Thread(target=work) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(tokens) == 8 and len(set(tokens)) == 1
