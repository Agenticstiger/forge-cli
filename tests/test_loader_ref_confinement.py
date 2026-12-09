# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``$ref`` targets are confined to the root contract's directory tree.

Before this, a relative ``$ref`` was joined to the contract's directory with
``../`` honoured, and only absolute paths and system directories were blocked,
so a contract could compose any dict-rooted YAML/JSON file on the host into
itself — and ``fluid bundle`` printed it back. Every test below builds the
layout on disk and goes through the public loader entry points (or the real
``fluid`` CLI), with a secret file sitting just outside the contract directory.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from fluid_build import contract_refs, loader
from fluid_build.loader import (
    REF_ROOT_ENV,
    RefConfinementError,
    RefResolutionError,
    compile_contract,
    load_contract,
    load_with_overlay,
)

SECRET = "SUPER-SECRET-VALUE"  # pragma: allowlist secret


def _write(path: Path, data) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


@pytest.fixture
def layout(tmp_path, monkeypatch):
    """``tmp/outside/secret.yaml`` next to ``tmp/proj/`` (the contract dir)."""
    monkeypatch.delenv(REF_ROOT_ENV, raising=False)
    _write(tmp_path / "outside" / "secret.yaml", {"api_key": SECRET})
    proj = tmp_path / "proj"
    proj.mkdir()
    return tmp_path, proj


def _contract(proj: Path, ref: str, name: str = "contract.fluid.yaml") -> Path:
    return _write(proj / name, {"id": "p", "labels": {"$ref": ref}})


def _symlink(link: Path, target: Path, *, is_dir: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=is_dir)
    except (OSError, NotImplementedError):  # Windows without symlink privilege
        pytest.skip("symlinks unavailable on this platform")


# ---------------------------------------------------------------------------
# Escapes are refused — by every entry point
# ---------------------------------------------------------------------------


class TestEscapesRefused:
    @pytest.mark.parametrize("entry", ["load_contract", "compile_contract", "load_with_overlay"])
    def test_dotdot_escape_refused_with_ref_and_pointer(self, layout, entry):
        _, proj = layout
        contract = _contract(proj, "../outside/secret.yaml")
        fn = {
            "load_contract": load_contract,
            "compile_contract": compile_contract,
            "load_with_overlay": load_with_overlay,
        }[entry]
        with pytest.raises(RefConfinementError) as excinfo:
            fn(contract)
        err = excinfo.value
        msg = str(err)
        assert "'../outside/secret.yaml'" in msg
        assert "JSON pointer '/labels'" in msg
        assert "escapes the ref root" in msg
        assert SECRET not in msg
        assert err.ref == "../outside/secret.yaml"
        assert err.pointer == "/labels"
        assert err.source == str(contract.resolve())
        # Still the loader's typed error, so existing handlers catch it.
        assert isinstance(err, RefResolutionError)

    def test_a_key_that_is_a_url_with_a_password_is_masked_in_the_message(self, layout):
        _, proj = layout
        key = "postgresql://gym:Zq7wvNk3pLm9@db.gym.example/members"  # pragma: allowlist secret
        contract = _write(
            proj / "contract.fluid.yaml",
            {"id": "p", "labels": {key: {"$ref": "../outside/secret.yaml"}}},
        )
        with pytest.raises(RefConfinementError) as excinfo:
            load_contract(contract)
        assert "Zq7wvNk3pLm9" not in str(excinfo.value)
        assert "JSON pointer '/labels/" in str(excinfo.value)
        # The attribute is for callers that read it: the pointer as written.
        assert excinfo.value.pointer == "/labels/" + key.replace("/", "~1")

    def test_absolute_path_refused_even_inside_root(self, layout):
        _, proj = layout
        inside = _write(proj / "frag.yaml", {"a": 1})
        contract = _contract(proj, str(inside.resolve()))
        with pytest.raises(RefConfinementError, match="must be a relative path"):
            load_contract(contract)

    @pytest.mark.parametrize(
        "ref",
        [
            "C:\\Windows\\win.ini",
            "C:relative-to-drive.yaml",
            "\\\\server\\share\\x.yaml",
            "\\rooted.yaml",
        ],
    )
    def test_windows_shaped_absolute_paths_refused(self, layout, ref):
        _, proj = layout
        with pytest.raises(RefConfinementError, match="must be a relative path"):
            load_contract(_contract(proj, ref))

    def test_file_url_refused_even_when_target_is_inside_root(self, layout):
        _, proj = layout
        inside = _write(proj / "frag.yaml", {"a": 1})
        contract = _contract(proj, inside.resolve().as_uri())
        with pytest.raises(RefConfinementError, match="is a URL"):
            load_contract(contract)

    @pytest.mark.parametrize(
        "ref",
        [
            "http://169.254.169.254/latest/meta-data/x.yaml",
            "https://example.com/frag.yaml#/x",
            "s3://bucket/frag.yaml",
            "FILE:///etc/hosts",
            "//example.com/frag.yaml",
        ],
    )
    def test_remote_refs_refused(self, layout, ref):
        _, proj = layout
        with pytest.raises(RefConfinementError, match="is a URL"):
            load_contract(_contract(proj, ref))

    def test_symlinked_file_pointing_out_is_refused(self, layout):
        tmp, proj = layout
        _symlink(proj / "innocent.yaml", tmp / "outside" / "secret.yaml")
        with pytest.raises(RefConfinementError, match="escapes the ref root"):
            load_contract(_contract(proj, "./innocent.yaml"))

    def test_symlinked_directory_pointing_out_is_refused(self, layout):
        tmp, proj = layout
        _symlink(proj / "shared", tmp / "outside", is_dir=True)
        with pytest.raises(RefConfinementError, match="escapes the ref root"):
            load_contract(_contract(proj, "./shared/secret.yaml"))

    def test_nested_ref_from_subdirectory_is_held_to_the_root(self, layout):
        """``sub/frag.yaml`` refs ``../../outside/...``: relative to the
        fragment that is only one level out of the root — still refused, and
        the error names the fragment and the pointer inside it."""
        _, proj = layout
        frag = _write(
            proj / "sub" / "frag.yaml",
            {"inner": [{"$ref": "../../outside/secret.yaml"}]},
        )
        contract = _contract(proj, "./sub/frag.yaml")
        with pytest.raises(RefConfinementError) as excinfo:
            load_contract(contract)
        assert excinfo.value.source == str(frag.resolve())
        assert excinfo.value.pointer == "/inner/0"

    def test_nested_ref_location_follows_the_fragment_pointer(self, layout):
        _, proj = layout
        _write(
            proj / "frag.yaml",
            {"section": {"deep": {"$ref": "../outside/secret.yaml"}}},
        )
        contract = _contract(proj, "./frag.yaml#/section")
        with pytest.raises(RefConfinementError) as excinfo:
            load_contract(contract)
        assert excinfo.value.pointer == "/section/deep"

    def test_refusal_does_not_reveal_whether_the_target_exists(self, layout):
        """Confinement runs before the existence check: an escaping ref to a
        file that does not exist fails the same way as one that does."""
        _, proj = layout
        with pytest.raises(RefConfinementError, match="escapes the ref root"):
            load_contract(_contract(proj, "../outside/no-such-file.yaml"))


# ---------------------------------------------------------------------------
# Legitimate composition keeps working
# ---------------------------------------------------------------------------


class TestLegitimateRefsStillResolve:
    def test_sibling_and_subdirectory_refs(self, layout):
        _, proj = layout
        _write(proj / "owner.yaml", {"team": "data"})
        _write(proj / "fragments" / "builds" / "ingest.yaml", {"id": "ingest"})
        contract = _write(
            proj / "contract.fluid.yaml",
            {
                "owner": {"$ref": "./owner.yaml"},
                "builds": [{"$ref": "fragments/builds/ingest.yaml"}],
            },
        )
        result = load_contract(contract)
        assert result == {"owner": {"team": "data"}, "builds": [{"id": "ingest"}]}

    def test_nested_ref_climbing_back_inside_root(self, layout):
        """A fragment in ``sub/`` may ref ``../common.yaml``: relative to the
        fragment, inside the root — allowed."""
        _, proj = layout
        _write(proj / "common.yaml", {"tier": "gold"})
        _write(proj / "sub" / "frag.yaml", {"common": {"$ref": "../common.yaml"}})
        result = load_contract(_contract(proj, "./sub/frag.yaml"))
        assert result["labels"] == {"common": {"tier": "gold"}}

    def test_symlink_that_stays_inside_root(self, layout):
        _, proj = layout
        real = _write(proj / "real" / "frag.yaml", {"ok": True})
        _symlink(proj / "alias.yaml", real)
        assert load_contract(_contract(proj, "./alias.yaml"))["labels"] == {"ok": True}

    def test_contract_reached_through_a_symlinked_directory(self, tmp_path, monkeypatch):
        """The root is resolved too, so a contract opened via a symlinked
        path (``/tmp`` → ``/private/tmp`` on macOS) is not refused."""
        monkeypatch.delenv(REF_ROOT_ENV, raising=False)
        real = tmp_path / "real"
        _write(real / "frag.yaml", {"ok": True})
        _contract(real, "./frag.yaml")
        _symlink(tmp_path / "link", real, is_dir=True)
        result = load_contract(tmp_path / "link" / "contract.fluid.yaml")
        assert result["labels"] == {"ok": True}

    def test_same_document_refs_resolve_without_confinement(self, layout):
        """A ``#/`` pointer reads no file, so the ref root never applies to it."""
        _, proj = layout
        contract = _write(
            proj / "contract.fluid.yaml", {"defs": {"x": 1}, "use": {"$ref": "#/defs/x"}}
        )
        assert load_contract(contract)["use"] == 1

    def test_the_whole_document_inside_itself_is_a_cycle(self, layout):
        _, proj = layout
        contract = _write(proj / "contract.fluid.yaml", {"defs": {}, "whole": {"$ref": "#"}})
        with pytest.raises(RefResolutionError, match="Circular"):
            load_contract(contract)


# ---------------------------------------------------------------------------
# The explicit opt-in: a caller-set ref root
# ---------------------------------------------------------------------------


class TestRefRootOptIn:
    def _monorepo(self, tmp: Path) -> Path:
        _write(tmp / "shared" / "policy.yaml", {"classification": "Internal"})
        product = tmp / "products" / "orders"
        return _contract(product, "../../shared/policy.yaml")

    def test_ref_root_argument_widens_the_root(self, tmp_path, monkeypatch):
        monkeypatch.delenv(REF_ROOT_ENV, raising=False)
        contract = self._monorepo(tmp_path)
        with pytest.raises(RefConfinementError):
            load_contract(contract)
        result = load_contract(contract, ref_root=tmp_path)
        assert result["labels"] == {"classification": "Internal"}
        assert compile_contract(contract, ref_root=tmp_path)["labels"] == result["labels"]
        assert load_with_overlay(contract, ref_root=tmp_path)["labels"] == result["labels"]

    def test_env_var_widens_the_root(self, tmp_path, monkeypatch):
        contract = self._monorepo(tmp_path)
        monkeypatch.setenv(REF_ROOT_ENV, str(tmp_path))
        assert load_contract(contract)["labels"] == {"classification": "Internal"}

    def test_widened_root_still_confines(self, tmp_path, monkeypatch):
        _write(tmp_path / "secret.yaml", {"api_key": SECRET})
        repo = tmp_path / "repo"
        contract = _contract(repo / "products" / "orders", "../../../secret.yaml")
        monkeypatch.setenv(REF_ROOT_ENV, str(repo))
        with pytest.raises(RefConfinementError, match="escapes the ref root"):
            load_contract(contract)

    def test_blank_env_var_means_the_confined_default(self, tmp_path, monkeypatch):
        contract = self._monorepo(tmp_path)
        monkeypatch.setenv(REF_ROOT_ENV, "   ")
        with pytest.raises(RefConfinementError):
            load_contract(contract)

    def test_ref_root_argument_that_does_not_contain_the_contract_is_rejected(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.delenv(REF_ROOT_ENV, raising=False)
        contract = self._monorepo(tmp_path)
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        with pytest.raises(RefResolutionError, match="the ref root must contain the contract"):
            load_contract(contract, ref_root=elsewhere)

    def test_ref_root_argument_that_is_not_a_directory_is_rejected(self, tmp_path, monkeypatch):
        monkeypatch.delenv(REF_ROOT_ENV, raising=False)
        contract = self._monorepo(tmp_path)
        with pytest.raises(RefResolutionError, match="ref_root=.* is not a directory"):
            load_contract(contract, ref_root=tmp_path / "missing")

    def test_ref_root_argument_that_cannot_be_resolved_is_a_ref_resolution_error(
        self, tmp_path, monkeypatch, unresolvable_root
    ):
        """Not a raw RuntimeError / PermissionError that an
        ``except RefResolutionError`` handler would miss."""
        monkeypatch.delenv(REF_ROOT_ENV, raising=False)
        contract = self._monorepo(tmp_path)
        with pytest.raises(RefResolutionError, match="ref_root=.* cannot be resolved"):
            load_contract(contract, ref_root=unresolvable_root)

    def test_ref_root_argument_wins_over_a_usable_env_var(self, tmp_path, monkeypatch):
        contract = self._monorepo(tmp_path)
        monkeypatch.setenv(REF_ROOT_ENV, str(tmp_path))
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        with pytest.raises(RefResolutionError, match="the ref root must contain the contract"):
            load_contract(contract, ref_root=elsewhere)

    def test_stale_env_var_does_not_break_ref_free_contracts(self, tmp_path, monkeypatch):
        monkeypatch.setenv(REF_ROOT_ENV, str(tmp_path / "missing"))
        contract = _write(tmp_path / "c.yaml", {"id": "p", "same": {"$ref": "#/id"}})
        assert load_contract(contract)["id"] == "p"

    def test_url_refs_stay_refused_under_the_opt_in(self, tmp_path, monkeypatch):
        contract = _contract(tmp_path / "p", "file:///etc/hosts")
        monkeypatch.setenv(REF_ROOT_ENV, str(tmp_path))
        with pytest.raises(RefConfinementError, match="is a URL"):
            load_contract(contract)


# ---------------------------------------------------------------------------
# FLUID_REF_ROOT is process-wide: it must not break contracts outside it
# ---------------------------------------------------------------------------


@pytest.fixture(params=["unknown_user", "symlink_loop", "untraversable_parent"])
def unresolvable_root(request, tmp_path) -> str:
    """A ref-root value whose resolution raises (RuntimeError,
    PermissionError) rather than returning a path that merely is not a
    directory."""
    kind = request.param
    if kind == "unknown_user":
        if os.name == "nt":  # expanduser guesses a sibling profile dir there
            pytest.skip("~user expansion does not fail on Windows")
        return "~nosuchuser-fluid-ref-root-xyz/repo"
    if kind == "symlink_loop":
        _symlink(tmp_path / "loopA", tmp_path / "loopB", is_dir=True)
        _symlink(tmp_path / "loopB", tmp_path / "loopA", is_dir=True)
        return str(tmp_path / "loopA")
    if os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0):
        pytest.skip("chmod 000 does not deny traversal here")
    locked = tmp_path / "locked"
    (locked / "inner").mkdir(parents=True)
    locked.chmod(0)
    # Restore traversal so tmp_path cleanup can remove it.
    request.addfinalizer(lambda: locked.chmod(0o700))
    return str(locked / "inner")


class TestEnvRootOutsideTheContract:
    """A ``FLUID_REF_ROOT`` set once (a shell, a service container) applies to
    every contract the process loads. One that does not contain the contract,
    or is not a directory, is ignored for that contract with a WARNING, and
    the contract gets the default root. ``ref_root=`` stays strict (above)."""

    @pytest.fixture(autouse=True)
    def _fresh_warning_state(self):
        loader._NOTED_REF_ROOT_ENV_IGNORED.clear()
        yield
        loader._NOTED_REF_ROOT_ENV_IGNORED.clear()

    @staticmethod
    def _fragment_contract(tmp: Path) -> Path:
        """A contract whose only ref stays in its own directory, like the
        ``examples/0.7.1/bitcoin-multifile`` contract."""
        proj = tmp / "uploads" / "c1"
        _write(proj / "fragments" / "labels.yaml", {"team": "orders"})
        return _contract(proj, "./fragments/labels.yaml")

    @pytest.mark.parametrize("env_root", ["elsewhere", "missing"])
    @pytest.mark.parametrize("entry", ["load_contract", "compile_contract", "load_with_overlay"])
    def test_contract_outside_the_env_root_loads_with_the_default_root(
        self, tmp_path, monkeypatch, caplog, entry, env_root
    ):
        (tmp_path / "elsewhere").mkdir()
        contract = self._fragment_contract(tmp_path)
        monkeypatch.setenv(REF_ROOT_ENV, str(tmp_path / env_root))
        with caplog.at_level(logging.WARNING, logger="fluid.loader"):
            result = getattr(loader, entry)(contract)
        assert result["labels"] == {"team": "orders"}
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert [getattr(r, "event", None) for r in warnings] == ["ref_root_env_ignored"]
        message = warnings[0].getMessage()
        assert f"{REF_ROOT_ENV}=" in message
        assert str(contract.resolve().parent) in message

    def test_a_neighbours_ignored_env_root_is_a_debug_line_inside_a_quiet_block(
        self, tmp_path, monkeypatch, caplog
    ):
        """The warning names the contract's directory: for another product's contract, read for
        a few values, that is a DEBUG line and the warn-once record is left for its own author."""
        (tmp_path / "elsewhere").mkdir()
        contract = self._fragment_contract(tmp_path)
        monkeypatch.setenv(REF_ROOT_ENV, str(tmp_path / "elsewhere"))
        why = "a test reads this contract for another product"

        with caplog.at_level(logging.DEBUG, logger="fluid.loader"):
            with contract_refs.quiet_ref_warnings(why):
                assert loader.load_contract(contract)["labels"] == {"team": "orders"}
        (said,) = [r for r in caplog.records if getattr(r, "event", None) == "ref_root_env_ignored"]
        assert said.levelno == logging.DEBUG
        assert f"A DEBUG line, not a WARNING: {why}." in said.getMessage()
        assert loader._NOTED_REF_ROOT_ENV_IGNORED == set()

        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger="fluid.loader"):
            loader.load_contract(contract)  # its own author, composing it for themselves
        (own,) = [r for r in caplog.records if getattr(r, "event", None) == "ref_root_env_ignored"]
        assert own.levelno == logging.WARNING

    def test_fallback_is_the_default_root_not_a_wider_one(self, tmp_path, monkeypatch):
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        _write(tmp_path / "outside" / "secret.yaml", {"api_key": SECRET})
        contract = _contract(tmp_path / "proj", "../outside/secret.yaml")
        monkeypatch.setenv(REF_ROOT_ENV, str(elsewhere))
        with pytest.raises(RefConfinementError, match="escapes the ref root") as exc:
            load_contract(contract)
        assert Path(exc.value.root) == contract.resolve().parent
        assert SECRET not in str(exc.value)

    @pytest.mark.parametrize("env_root", ["elsewhere", "missing"])
    @pytest.mark.parametrize("entry", ["load_contract", "compile_contract", "load_with_overlay"])
    def test_every_escape_error_explains_the_ignored_env_root(
        self, tmp_path, monkeypatch, caplog, entry, env_root
    ):
        """The WARNING is logged once per process, and a service's log is not
        its caller. So each escape error says the variable was ignored and
        why, and does not tell the user to set a variable that is set."""
        (tmp_path / "elsewhere").mkdir()
        _write(tmp_path / "outside" / "secret.yaml", {"api_key": SECRET})
        proj = tmp_path / "proj"
        # The escape is in a fragment: the explanation follows nested refs.
        _write(proj / "fragments" / "labels.yaml", {"$ref": "../../outside/secret.yaml"})
        contract = _contract(proj, "./fragments/labels.yaml")
        value = str(tmp_path / env_root)
        monkeypatch.setenv(REF_ROOT_ENV, value)
        errors = []
        with caplog.at_level(logging.WARNING, logger="fluid.loader"):
            for _ in range(2):
                with pytest.raises(RefConfinementError, match="escapes the ref root") as exc:
                    getattr(loader, entry)(contract)
                errors.append(exc.value)
        # The second load logged nothing, so its error is the only explanation.
        events = [getattr(r, "event", None) for r in caplog.records]
        assert events.count("ref_root_env_ignored") == 1
        for err in errors:
            message = str(err)
            assert f"{REF_ROOT_ENV} is set but was ignored for this contract" in message
            assert f"{REF_ROOT_ENV}={value!r}" in message
            reason = "is not a directory" if env_root == "missing" else "is outside"
            assert reason in message
            assert f"set {REF_ROOT_ENV} to that directory" not in message
            assert err.ignored_ref_root_env == value
            assert Path(err.root) == contract.resolve().parent
            assert SECRET not in message

    def test_escape_without_a_fallback_keeps_the_widening_hint(self, tmp_path, monkeypatch):
        _write(tmp_path / "outside" / "secret.yaml", {"api_key": SECRET})
        contract = _contract(tmp_path / "proj", "../outside/secret.yaml")
        monkeypatch.delenv(REF_ROOT_ENV, raising=False)
        with pytest.raises(RefConfinementError) as unset:
            load_contract(contract)
        # Set and applied: it widened the root, so it was not ignored.
        repo = tmp_path / "proj"
        monkeypatch.setenv(REF_ROOT_ENV, str(repo))
        with pytest.raises(RefConfinementError) as applied:
            load_contract(contract)
        for err in (unset.value, applied.value):
            assert f"set {REF_ROOT_ENV} to that directory" in str(err)
            assert "was ignored" not in str(err)
            assert err.ignored_ref_root_env is None

    def test_warning_is_emitted_once_per_value(self, tmp_path, monkeypatch, caplog):
        (tmp_path / "elsewhere").mkdir()
        contract = self._fragment_contract(tmp_path)
        monkeypatch.setenv(REF_ROOT_ENV, str(tmp_path / "elsewhere"))
        with caplog.at_level(logging.WARNING, logger="fluid.loader"):
            load_contract(contract)
            load_with_overlay(contract)
            compile_contract(contract)
        events = [getattr(r, "event", None) for r in caplog.records]
        assert events.count("ref_root_env_ignored") == 1

    def test_uploads_in_fresh_directories_warn_once_and_stay_bounded(
        self, tmp_path, monkeypatch, caplog
    ):
        """A service with ``FLUID_REF_ROOT`` set once loads each upload from a
        fresh temp directory. One WARNING per value, and one remembered key,
        however many uploads; each escape error still explains itself."""
        (tmp_path / "elsewhere").mkdir()
        _write(tmp_path / "outside" / "secret.yaml", {"api_key": SECRET})
        value = str(tmp_path / "elsewhere")
        monkeypatch.setenv(REF_ROOT_ENV, value)
        with caplog.at_level(logging.WARNING, logger="fluid.loader"):
            for i in range(5):
                upload = tmp_path / "uploads" / f"upload-{i}"
                _write(upload / "fragments" / "labels.yaml", {"team": f"t{i}"})
                ok = _contract(upload, "./fragments/labels.yaml")
                assert load_contract(ok)["labels"] == {"team": f"t{i}"}
                bad = _contract(upload, "../../../outside/secret.yaml", name="bad.yaml")
                with pytest.raises(RefConfinementError) as exc:
                    load_contract(bad)
                assert f"{REF_ROOT_ENV} is set but was ignored for this contract" in str(exc.value)
                assert exc.value.ignored_ref_root_env == value
        events = [getattr(r, "event", None) for r in caplog.records]
        assert events.count("ref_root_env_ignored") == 1
        assert len(loader._NOTED_REF_ROOT_ENV_IGNORED) == 1

    def test_env_root_that_cannot_be_resolved_falls_back(
        self, tmp_path, monkeypatch, caplog, unresolvable_root
    ):
        """A stale value can be broken past "not a directory": resolving it
        raises (RuntimeError / PermissionError). It must still be ignored
        with the warning, not fail every contract with a file ``$ref``."""
        value = unresolvable_root
        contract = self._fragment_contract(tmp_path)
        monkeypatch.setenv(REF_ROOT_ENV, value)
        for entry in ("load_contract", "compile_contract", "load_with_overlay"):
            loader._NOTED_REF_ROOT_ENV_IGNORED.clear()
            caplog.clear()
            with caplog.at_level(logging.WARNING, logger="fluid.loader"):
                result = getattr(loader, entry)(contract)
            assert result["labels"] == {"team": "orders"}
            warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
            assert [getattr(r, "event", None) for r in warnings] == ["ref_root_env_ignored"]
            assert f"{REF_ROOT_ENV}={value!r}" in warnings[0].getMessage()

    def test_unresolvable_env_root_escape_error_explains_it(
        self, tmp_path, monkeypatch, unresolvable_root
    ):
        value = unresolvable_root
        _write(tmp_path / "outside" / "secret.yaml", {"api_key": SECRET})
        contract = _contract(tmp_path / "proj", "../outside/secret.yaml")
        monkeypatch.setenv(REF_ROOT_ENV, value)
        with pytest.raises(RefConfinementError, match="escapes the ref root") as exc:
            load_contract(contract)
        assert f"{REF_ROOT_ENV} is set but was ignored for this contract" in str(exc.value)
        assert exc.value.ignored_ref_root_env == value
        assert Path(exc.value.root) == contract.resolve().parent
        assert SECRET not in str(exc.value)

    def test_env_root_containing_the_contract_still_widens_without_warning(
        self, tmp_path, monkeypatch, caplog
    ):
        _write(tmp_path / "shared" / "policy.yaml", {"classification": "Internal"})
        contract = _contract(tmp_path / "products" / "orders", "../../shared/policy.yaml")
        monkeypatch.setenv(REF_ROOT_ENV, str(tmp_path))
        with caplog.at_level(logging.WARNING, logger="fluid.loader"):
            assert load_contract(contract)["labels"] == {"classification": "Internal"}
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


# ---------------------------------------------------------------------------
# The real CLI
# ---------------------------------------------------------------------------


def _fluid(*args: str, cwd: Path, env_extra: dict | None = None) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env.pop(REF_ROOT_ENV, None)
    env.update(env_extra or {})
    return subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )


_VALID_CONTRACT = {
    "fluidVersion": "0.7.5",
    "kind": "DataProduct",
    "id": "example.ref_confinement",
    "name": "Ref confinement",
    "domain": "example",
    "metadata": {"layer": "Bronze", "owner": {"team": "t", "email": "t@example.com"}},
    "labels": {"$ref": "../outside/secret.yaml"},
    "exposes": [
        {
            "exposeId": "out",
            "kind": "table",
            "binding": {
                "platform": "local",
                "format": "csv",
                "location": {"path": "runtime/out/x.csv"},
            },
            "contract": {"schema": [{"name": "message", "type": "string"}]},
        }
    ],
}


@pytest.mark.integration
class TestCli:
    def test_validate_refuses_an_escaping_contract(self, layout):
        _, proj = layout
        contract = _write(proj / "contract.fluid.yaml", _VALID_CONTRACT)
        result = _fluid("validate", str(contract), cwd=proj)
        # The Rich error panel wraps long lines; compare whitespace-normalised.
        out = " ".join((result.stdout + result.stderr).split())
        assert result.returncode != 0, out
        assert "../outside/secret.yaml" in out
        assert "escapes the ref root" in out
        assert SECRET not in out

    def test_bundle_does_not_print_the_outside_file(self, layout):
        _, proj = layout
        contract = _write(proj / "contract.fluid.yaml", _VALID_CONTRACT)
        result = _fluid("bundle", str(contract), cwd=proj)
        out = result.stdout + result.stderr
        assert result.returncode == 2, out
        assert "escapes the ref root" in out
        assert SECRET not in out

    def test_validate_accepts_it_under_the_documented_opt_in(self, layout):
        tmp, proj = layout
        contract = _write(proj / "contract.fluid.yaml", _VALID_CONTRACT)
        result = _fluid("validate", str(contract), cwd=proj, env_extra={REF_ROOT_ENV: str(tmp)})
        assert result.returncode == 0, result.stdout + result.stderr

    def test_env_root_elsewhere_does_not_break_a_contract_with_local_fragments(self, layout):
        """``FLUID_REF_ROOT`` set for another tree (e.g. once, in a service
        container) must not fail an unrelated contract whose refs stay in its
        own directory."""
        tmp, proj = layout
        _write(proj / "fragments" / "labels.yaml", {"team": "orders"})
        contract = _write(
            proj / "contract.fluid.yaml",
            {**_VALID_CONTRACT, "labels": {"$ref": "./fragments/labels.yaml"}},
        )
        result = _fluid(
            "validate", str(contract), cwd=proj, env_extra={REF_ROOT_ENV: str(tmp / "outside")}
        )
        out = " ".join((result.stdout + result.stderr).split())
        assert result.returncode == 0, out
        assert "contract_load_failed" not in out
