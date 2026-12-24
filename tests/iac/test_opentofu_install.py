# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Tests for the no-root OpenTofu provisioner (``fluid apply --ensure-opentofu``).

The provisioner downloads a pinned OpenTofu release, verifies its SHA-256
against the published sums, and installs it without root / gpg / curl / unzip.
These tests pin: platform-tag resolution, SHA lookup + mismatch rejection, the
writable-vs-cache install-dir fallback (the non-root path), the idempotent skip
when a usable ``tofu`` is already present, the happy-path install (PATH is
updated in-process), and the ``apply`` gate wiring that invokes the provisioner
only when ``--ensure-opentofu`` is set.

No network: ``_download`` is monkeypatched to serve an in-memory zip + sums.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import os
import stat
import zipfile
import zlib

import pytest

from fluid_build.iac import opentofu_install as oti

pytestmark = [pytest.mark.unit, pytest.mark.provider]

_CACHE_ROOT = oti._cache_root


@pytest.fixture(autouse=True)
def _own_cache(monkeypatch, tmp_path):
    """No test reads or fills the cache of the account that runs it."""
    monkeypatch.setattr(oti, "_cache_root", lambda: str(tmp_path / "cache"))


# --------------------------------------------------------------------------- #
# _platform_tags                                                              #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "system,machine,expected",
    [
        ("Linux", "x86_64", ("linux", "amd64")),
        ("Linux", "aarch64", ("linux", "arm64")),
        ("Darwin", "arm64", ("darwin", "arm64")),
        ("Darwin", "x86_64", ("darwin", "amd64")),
        ("Windows", "AMD64", ("windows", "amd64")),
    ],
)
def test_platform_tags_known(monkeypatch, system, machine, expected):
    monkeypatch.setattr(oti.platform, "system", lambda: system)
    monkeypatch.setattr(oti.platform, "machine", lambda: machine)
    assert oti._platform_tags() == expected


def test_platform_tags_unsupported_raises(monkeypatch):
    monkeypatch.setattr(oti.platform, "system", lambda: "Plan9")
    monkeypatch.setattr(oti.platform, "machine", lambda: "sparc")
    with pytest.raises(oti.OpenTofuInstallError, match="unsupported platform"):
        oti._platform_tags()


# --------------------------------------------------------------------------- #
# _expected_sha                                                               #
# --------------------------------------------------------------------------- #
def test_expected_sha_finds_entry():
    sums = "deadbeef  other_file.zip\nabc123  tofu_1.2.3_linux_amd64.zip\n"
    assert oti._expected_sha(sums, "tofu_1.2.3_linux_amd64.zip") == "abc123"


def test_expected_sha_tolerates_binary_star_marker():
    # `sha256sum` text-vs-binary mode prefixes the name with '*'.
    sums = "abc123 *tofu_1.2.3_linux_amd64.zip\n"
    assert oti._expected_sha(sums, "tofu_1.2.3_linux_amd64.zip") == "abc123"


def test_expected_sha_missing_raises():
    with pytest.raises(oti.OpenTofuInstallError, match="not listed"):
        oti._expected_sha("abc123  some_other.zip\n", "tofu_1.2.3_linux_amd64.zip")


# --------------------------------------------------------------------------- #
# _install_dir — the non-root fallback                                        #
# --------------------------------------------------------------------------- #
def test_install_dir_prefers_writable_scripts_dir(monkeypatch, tmp_path):
    scripts = tmp_path / "venv-bin"
    scripts.mkdir()
    monkeypatch.setattr(oti.sysconfig, "get_path", lambda name: str(scripts))
    assert oti._install_dir() == str(scripts)


def test_install_dir_falls_back_to_cache_when_scripts_unwritable(monkeypatch, tmp_path):
    # Simulate a non-root runner whose venv/scripts dir is not writable.
    scripts = tmp_path / "ro-bin"
    scripts.mkdir()
    monkeypatch.setattr(oti.sysconfig, "get_path", lambda name: str(scripts))
    monkeypatch.setattr(oti.os, "access", lambda path, mode: False)
    monkeypatch.setattr(oti, "_cache_root", _CACHE_ROOT)
    fake_home = tmp_path / "home"
    monkeypatch.setattr(oti.os.path, "expanduser", lambda p: p.replace("~", str(fake_home)))
    got = oti._install_dir()
    assert got == str(fake_home / ".cache" / "fluid" / "opentofu" / "bin")
    assert os.path.isdir(got)  # created


# --------------------------------------------------------------------------- #
# ensure_opentofu                                                             #
# --------------------------------------------------------------------------- #
def _make_release_zip(bin_name: str = "tofu") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(bin_name, b"#!/bin/sh\necho OpenTofu v1.2.3\n")
    return buf.getvalue()


def test_ensure_opentofu_idempotent_skip_when_present(monkeypatch):
    monkeypatch.setattr(oti, "tofu_path", lambda: "/usr/local/bin/tofu")
    monkeypatch.setattr(oti, "tofu_version", lambda: (1, 13, 0))  # >= floor (1,11,0)

    def _no_network(url):  # pragma: no cover - must never run
        raise AssertionError(f"download attempted despite usable tofu: {url}")

    monkeypatch.setattr(oti, "_download", _no_network)
    assert oti.ensure_opentofu() == "/usr/local/bin/tofu"


def test_ensure_opentofu_sha_mismatch_raises(monkeypatch, tmp_path):
    monkeypatch.setattr(oti, "tofu_path", lambda: None)  # force download
    monkeypatch.setattr(oti, "_platform_tags", lambda: ("linux", "amd64"))
    monkeypatch.setattr(oti, "_install_dir", lambda: str(tmp_path))
    zip_bytes = _make_release_zip()

    def _download(url):
        if url.endswith(".zip"):
            return zip_bytes
        # publish a WRONG sha for the zip → must be rejected pre-extract
        return b"0000000000000000000000000000000000000000000000000000000000000000  tofu_1.2.3_linux_amd64.zip\n"

    monkeypatch.setattr(oti, "_download", _download)
    with pytest.raises(oti.OpenTofuInstallError, match="SHA-256 mismatch"):
        oti.ensure_opentofu(version="1.2.3")
    # nothing installed
    assert not (tmp_path / "tofu").exists()


def test_ensure_opentofu_happy_path_installs_and_updates_path(monkeypatch, tmp_path):
    monkeypatch.setattr(oti, "tofu_path", lambda: None)  # force download
    monkeypatch.setattr(oti, "_platform_tags", lambda: ("linux", "amd64"))
    monkeypatch.setattr(oti, "_install_dir", lambda: str(tmp_path))
    zip_bytes = _make_release_zip()
    good_sha = hashlib.sha256(zip_bytes).hexdigest()

    def _download(url):
        if url.endswith(".zip"):
            return zip_bytes
        return f"{good_sha}  tofu_1.2.3_linux_amd64.zip\n".encode()

    monkeypatch.setattr(oti, "_download", _download)
    monkeypatch.setattr(oti.os, "environ", {"PATH": "/usr/bin"})

    dest = oti.ensure_opentofu(version="1.2.3")

    assert dest == str(tmp_path / "tofu")
    assert os.path.isfile(dest)
    # executable bit set
    assert os.stat(dest).st_mode & stat.S_IXUSR
    # install dir prepended to PATH so the engine's `tofu` lookup resolves it
    assert oti.os.environ["PATH"].split(os.pathsep)[0] == str(tmp_path)


class _Release:
    """The pinned release on a server that counts what is asked of it."""

    def __init__(self, monkeypatch, tmp_path, version=oti.PINNED_OPENTOFU_VERSION):
        self.zip, self.asked, self.version = _make_release_zip(), [], version
        self.dest = tmp_path / "bin" / "tofu"
        self.dest.parent.mkdir()
        self.name = f"tofu_{version}_linux_amd64.zip"
        self.kept = tmp_path / "cache" / "archives" / self.name
        sha = hashlib.sha256(self.zip).hexdigest()
        if version == oti.PINNED_OPENTOFU_VERSION:
            monkeypatch.setitem(oti._PINNED_SHA256, ("linux", "amd64"), sha)
        monkeypatch.setattr(oti, "tofu_path", lambda: None)  # a new process: not on its PATH
        monkeypatch.setattr(oti, "_platform_tags", lambda: ("linux", "amd64"))
        monkeypatch.setattr(oti, "_install_dir", lambda: str(self.dest.parent))
        monkeypatch.setenv("PATH", "/usr/bin")

        def download(url):
            self.asked.append(url.rsplit("/", 1)[1])
            return self.zip if url.endswith(".zip") else f"{sha}  {self.name}\n".encode()

        monkeypatch.setattr(oti, "_download", download)

    def ensure(self):
        """What this call asked the server for."""
        before = len(self.asked)
        assert oti.ensure_opentofu(version=self.version) == str(self.dest)
        assert b"OpenTofu v1.2.3" in self.dest.read_bytes() and os.access(self.dest, os.X_OK)
        return self.asked[before:]


def test_a_second_process_downloads_nothing(monkeypatch, tmp_path):
    release = _Release(monkeypatch, tmp_path)
    assert release.ensure() == [release.name]
    written = os.stat(release.dest)
    assert release.ensure() == []
    now = os.stat(release.dest)
    assert (now.st_ino, now.st_mtime_ns) == (written.st_ino, written.st_mtime_ns)


def test_another_version_asks_for_its_sums_only(monkeypatch, tmp_path):
    release = _Release(monkeypatch, tmp_path, version="1.12.12")
    assert sorted(release.ensure()) == ["tofu_1.12.12_SHA256SUMS", release.name]
    assert release.ensure() == ["tofu_1.12.12_SHA256SUMS"]


def test_a_changed_archive_in_the_cache_is_downloaded_again(monkeypatch, tmp_path):
    release = _Release(monkeypatch, tmp_path)
    release.ensure()
    release.kept.write_bytes(b"something else")
    assert release.ensure() == [release.name]
    assert release.kept.read_bytes() == release.zip


@pytest.mark.parametrize("found", [b"half of it", b"x" * 31, None])
def test_a_binary_that_is_not_the_archive_s_is_replaced(monkeypatch, tmp_path, found):
    """Cut short, changed at the same length, or gone: unpacked again, without a download."""
    release = _Release(monkeypatch, tmp_path)
    release.ensure()
    assert found is None or len(found) != 31 or release.dest.stat().st_size == 31
    release.dest.unlink()
    if found is not None:
        release.dest.write_bytes(found)
        release.dest.chmod(0o755)
    assert release.ensure() == []


def test_a_changed_binary_of_the_same_size_and_checksum_is_replaced(monkeypatch, tmp_path):
    release = _Release(monkeypatch, tmp_path)
    release.ensure()
    was = release.dest.read_bytes()
    # The polynomial of CRC-32 itself: laid over any bytes it leaves their checksum as it is.
    mask = (1 | 0xEDB88320 << 1).to_bytes(5, "little")
    changed = bytes(a ^ b for a, b in zip(was, mask, strict=False)) + was[5:]
    assert changed != was and zlib.crc32(changed) == zlib.crc32(was)
    release.dest.write_bytes(changed)
    assert release.ensure() == [] and release.dest.read_bytes() == was


@pytest.mark.skipif(os.name != "posix", reason="Windows has no umask for these rights")
@pytest.mark.parametrize("umask, rights", [(0o022, 0o755), (0o077, 0o711)])
def test_everybody_may_run_it_and_the_umask_says_who_may_read_it(
    monkeypatch, tmp_path, umask, rights
):
    release = _Release(monkeypatch, tmp_path)
    before = os.umask(umask)
    try:
        release.ensure()
    finally:
        os.umask(before)
    assert stat.S_IMODE(release.dest.stat().st_mode) == rights


def test_a_cache_that_cannot_be_written_does_not_stop_the_install(monkeypatch, tmp_path):
    release = _Release(monkeypatch, tmp_path)
    (tmp_path / "cache").write_text("a file where the folder would go")
    assert release.ensure() == [release.name]
    assert [p.name for p in release.dest.parent.iterdir()] == ["tofu"]


def test_pinned_version_has_a_hash_for_every_platform():
    expected = {
        (os_tag, arch_tag)
        for os_tag in ("linux", "darwin", "windows")
        for arch_tag in ("amd64", "arm64")
    }
    assert set(oti._PINNED_SHA256) == expected
    for digest in oti._PINNED_SHA256.values():
        assert len(digest) == 64 and set(digest) <= set("0123456789abcdef")


def test_pinned_hash_matches_the_hash_the_workflows_pin():
    """The installer and the CI lanes install the same archive of the pinned release."""
    import pathlib
    import re

    text = (
        pathlib.Path(__file__).resolve().parents[2] / ".github" / "workflows" / "iac-tests.yml"
    ).read_text(encoding="utf-8")
    pins = dict(re.findall(r'version:\s*"([\d.]+)"\s+sha256:\s*([0-9a-f]{64})', text))
    # By version: a pin that moves without its table, or without the workflow, fails here.
    assert pins.get(oti.PINNED_OPENTOFU_VERSION) == oti._PINNED_SHA256[("linux", "amd64")]


@pytest.mark.parametrize("spelling", ["{v}", "v{v}", " {v} ", " v{v}"])
def test_pinned_version_is_checked_against_the_committed_hash(monkeypatch, tmp_path, spelling):
    """A changed archive with a matching changed sums file beside it is still refused, however
    the pinned version is spelled."""
    monkeypatch.setattr(oti, "tofu_path", lambda: None)
    monkeypatch.setattr(oti, "_platform_tags", lambda: ("linux", "amd64"))
    monkeypatch.setattr(oti, "_install_dir", lambda: str(tmp_path))
    zip_bytes = _make_release_zip()
    forged = hashlib.sha256(zip_bytes).hexdigest()
    name = f"tofu_{oti.PINNED_OPENTOFU_VERSION}_linux_amd64.zip"
    seen = []

    def _download(url):
        seen.append(url)
        if url.endswith(".zip"):
            return zip_bytes
        return f"{forged}  {name}\n".encode()

    monkeypatch.setattr(oti, "_download", _download)
    with pytest.raises(oti.OpenTofuInstallError, match="SHA-256 mismatch"):
        oti.ensure_opentofu(version=spelling.format(v=oti.PINNED_OPENTOFU_VERSION))
    assert not any("SHA256SUMS" in u for u in seen)
    assert not (tmp_path / "tofu").exists()


def test_ensure_opentofu_url_is_pinned_official_host(monkeypatch, tmp_path):
    """No user-derived host/scheme — the release base is a fixed HTTPS constant."""
    monkeypatch.setattr(oti, "tofu_path", lambda: None)
    monkeypatch.setattr(oti, "_platform_tags", lambda: ("linux", "amd64"))
    monkeypatch.setattr(oti, "_install_dir", lambda: str(tmp_path))
    zip_bytes = _make_release_zip()
    good_sha = hashlib.sha256(zip_bytes).hexdigest()
    seen = []

    def _download(url):
        seen.append(url)
        if url.endswith(".zip"):
            return zip_bytes
        return f"{good_sha}  tofu_9.9.9_linux_amd64.zip\n".encode()

    monkeypatch.setattr(oti, "_download", _download)
    monkeypatch.setattr(oti.os, "environ", {"PATH": "/usr/bin"})
    oti.ensure_opentofu(version="9.9.9")
    assert all(
        u.startswith("https://github.com/opentofu/opentofu/releases/download/") for u in seen
    )
    assert any(u.endswith("tofu_9.9.9_linux_amd64.zip") for u in seen)


# --------------------------------------------------------------------------- #
# apply gate wiring (cli/_apply_opentofu_engine.py)                           #
# --------------------------------------------------------------------------- #
def _gate_args(**kw):
    base = dict(ensure_opentofu=False, provider="aws", env="dev", mode="amend")
    base.update(kw)
    return argparse.Namespace(**base)


def _patch_engine_up_to_gate(monkeypatch):
    from fluid_build.cli import _apply_opentofu_engine as engine

    monkeypatch.setattr(engine, "_verify_plan_binding_for_opentofu", lambda *a, **k: None)
    monkeypatch.setattr(engine, "_load_contract", lambda *a, **k: {})
    monkeypatch.setattr(engine, "_resolve_provider", lambda *a, **k: "aws")
    monkeypatch.setattr(engine, "get_iac_plugin", lambda *a, **k: object())
    monkeypatch.setattr(engine.runner, "tofu_path", lambda: None)  # tofu missing
    return engine


def test_apply_gate_invokes_provisioner_when_flag_set(monkeypatch):
    import logging

    engine = _patch_engine_up_to_gate(monkeypatch)
    calls = []
    monkeypatch.setattr(
        "fluid_build.iac.opentofu_install.ensure_opentofu",
        lambda **k: calls.append(k) or "/cache/tofu",
    )
    # tofu_path stays None even after provisioning (mock), so the gate still
    # raises — but the provisioner MUST have been invoked first.
    with pytest.raises(engine.CLIError) as ei:
        engine.apply_via_opentofu(_gate_args(ensure_opentofu=True), logging.getLogger("t"))
    assert ei.value.event == "opentofu_engine_no_tofu"
    assert len(calls) == 1  # provisioner was called exactly once


def test_apply_gate_does_not_provision_without_flag(monkeypatch):
    import logging

    engine = _patch_engine_up_to_gate(monkeypatch)

    def _must_not_run(**k):  # pragma: no cover
        raise AssertionError("provisioner ran without --ensure-opentofu")

    monkeypatch.setattr("fluid_build.iac.opentofu_install.ensure_opentofu", _must_not_run)
    with pytest.raises(engine.CLIError) as ei:
        engine.apply_via_opentofu(_gate_args(ensure_opentofu=False), logging.getLogger("t"))
    assert ei.value.event == "opentofu_engine_no_tofu"


def test_floor_constants_agree_and_pin_meets_floor():
    """The three floor sites must say the same thing, and the pinned
    install must satisfy it (D8: floor 1.12, pinned 1.13.x)."""
    from fluid_build.iac.runner import _MIN_REQUIRED_VERSION
    from fluid_build.iac.versions import REQUIRED_TOFU_VERSION

    floor = tuple(int(p) for p in REQUIRED_TOFU_VERSION.removeprefix(">=").split("."))
    assert _MIN_REQUIRED_VERSION[: len(floor)] == floor == (1, 12)
    pinned = tuple(int(p) for p in oti.PINNED_OPENTOFU_VERSION.split("."))
    assert pinned >= _MIN_REQUIRED_VERSION
