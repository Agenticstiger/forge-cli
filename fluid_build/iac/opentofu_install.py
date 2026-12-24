# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Provision the OpenTofu (``tofu``) binary — pinned, SHA256-verified, no root.

``fluid apply`` on a cloud provider shells out to ``tofu`` via the OpenTofu
engine. Asking every CI runner / Dockerfile to install it is fragile — the
official standalone installer needs root (it writes ``/usr/local/bin``) and
``gpg``/``cosign`` to verify, which locked-down runners (e.g. a non-root
Jenkins agent) can't provide.

This installs ``tofu`` using only the Python standard library — which every
host running ``fluid`` has by definition, since ``fluid`` is a Python package —
so it works **without root, gpg, cosign, curl, or unzip**, on any OS/arch:

* download the pinned release zip + the release's ``SHA256SUMS`` over TLS from
  the official OpenTofu GitHub release,
* verify the zip's SHA-256 against the published sums (integrity) **before**
  extracting,
* extract only the ``tofu`` entry (no ``extractall`` — no zip-slip) into a
  writable dir (the console-scripts dir that already holds ``fluid``, else a
  user cache dir), and prepend that dir to this process's ``PATH`` so the
  engine's ``tofu`` lookup resolves it even when the dir isn't on the shell
  ``PATH``.

Idempotent: if a usable ``tofu`` is already on ``PATH`` (>= the engine's
floor), it is returned untouched — so a pre-baked runner image wins.

The verified archive is kept in the user's cache folder, so the next process needs no
download when the install dir is not on its ``PATH``. It is hashed again before each use, and
the installed binary is compared byte for byte with the archive's own entry, so one that was
changed in a restored cache folder does not stay.
"""

from __future__ import annotations

import hashlib
import io
import logging
import os
import platform
import secrets
import shutil
import stat
import sys
import sysconfig
import urllib.request
import zipfile
from contextlib import suppress
from typing import IO, Optional

from fluid_build.iac.runner import _MIN_REQUIRED_VERSION, tofu_path, tofu_version

# Pinned default — a recent OpenTofu stable at/above the engine's floor
# (``_MIN_REQUIRED_VERSION``). Override per-environment with
# ``FLUID_OPENTOFU_VERSION`` (e.g. to match an org-standardised tofu).
PINNED_OPENTOFU_VERSION = "1.13.11"

# SHA-256 of each release archive of the pinned version, from the release's SHA256SUMS
# (signed by the OpenTofu release key). The pinned version is checked against this table, so a
# changed archive and a changed sums file published beside it cannot agree. A version set with
# ``FLUID_OPENTOFU_VERSION`` has no entry here and is checked against that release's own sums.
# Moving the pin means moving this table in the same change.
# fmt: off
_PINNED_SHA256 = {
    ("darwin", "amd64"): "52cb9745f7d2c0c60429afa2f775c5462345baed6888168c1df42b8ac32d873e",  # pragma: allowlist secret
    ("darwin", "arm64"): "4566b9368d342ea4761705f2b617a05af78fac37970aa9e7b572bd5027c50449",  # pragma: allowlist secret
    ("linux", "amd64"): "3bbd03884e96daa05e11c94ae3d785ba4506d945993c636868eb9b847e3298ba",  # pragma: allowlist secret
    ("linux", "arm64"): "9ac9aba534832edfa9d667a818841374ec04c3355dd22d746fc3ca66a50f4c6a",  # pragma: allowlist secret
    ("windows", "amd64"): "69c12bbd6b32a1f65bf7450a81085beae105ba40a06fc9d71f3009eac91182f0",  # pragma: allowlist secret
    ("windows", "arm64"): "33e9dababe43f41d4a497e8a6c463a60776a3285fb7d99a4daa3b0a5ba2b36e0",  # pragma: allowlist secret
}
# fmt: on

# Fixed host + scheme — never user-derived, so there is no SSRF surface.
_RELEASE_BASE = "https://github.com/opentofu/opentofu/releases/download"

_OS_TAGS = {"linux": "linux", "darwin": "darwin", "windows": "windows"}
_ARCH_TAGS = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}


class OpenTofuInstallError(RuntimeError):
    """Raised when provisioning the ``tofu`` binary fails."""


def _platform_tags() -> tuple[str, str]:
    os_tag = _OS_TAGS.get(platform.system().lower())
    arch_tag = _ARCH_TAGS.get(platform.machine().lower())
    if not os_tag or not arch_tag:
        raise OpenTofuInstallError(
            f"unsupported platform {platform.system()}/{platform.machine()} for "
            "automatic OpenTofu provisioning — install `tofu` manually"
        )
    return os_tag, arch_tag


def _cache_root() -> str:
    return os.path.join(os.path.expanduser("~"), ".cache", "fluid", "opentofu")


def _install_dir() -> str:
    """A writable dir for the binary — the console-scripts dir (already on PATH,
    holds ``fluid``) when writable, else a user cache dir we add to PATH."""
    scripts = sysconfig.get_path("scripts") or os.path.dirname(sys.executable)
    if scripts and os.path.isdir(scripts) and os.access(scripts, os.W_OK):
        return scripts
    cache = os.path.join(_cache_root(), "bin")
    os.makedirs(cache, exist_ok=True)
    return cache


def _download(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "fluid-opentofu-installer"})
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:  # noqa: S310 - fixed HTTPS host
            return resp.read()
    except Exception as exc:  # noqa: BLE001 - surface any fetch failure uniformly
        raise OpenTofuInstallError(f"failed to download {url}: {exc}") from exc


def _expected_sha(sums_text: str, filename: str) -> str:
    for line in sums_text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("*") == filename:
            return parts[0].lower()
    raise OpenTofuInstallError(f"{filename} not listed in the release SHA256SUMS")


def _write_beside(path: str, source: IO[bytes], *, executable: bool = False) -> None:
    """Write ``source`` to a new file beside ``path`` and rename it over the name, so a run that
    uses the old file is not disturbed and no reader sees half of the new one."""
    temp = f"{os.path.dirname(path)}/.{os.path.basename(path)}.{secrets.token_hex(8)}"
    out = open(temp, "xb")  # a new file, with the rights the account's umask leaves
    try:
        with out:
            shutil.copyfileobj(source, out, 1024 * 1024)
        if executable:
            # Every account may run it, beside what the umask leaves: an image often installs it as
            # root and runs forge as another account.
            os.chmod(temp, os.stat(temp).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        os.replace(temp, path)
    except BaseException:
        with suppress(OSError):
            os.unlink(temp)
        raise


def _checked(data: bytes, name: str, expected: str) -> bytes:
    actual = hashlib.sha256(data).hexdigest()
    if actual != expected:
        raise OpenTofuInstallError(
            f"SHA-256 mismatch for {name}: expected {expected}, got {actual}; "
            "refusing to install a tampered or corrupt binary"
        )
    return data


def _verified_archive(url: str, name: str, expected: str) -> bytes:
    """The release archive whose SHA-256 is ``expected``: the kept one, else downloaded from
    ``url``, checked and kept. Not being able to keep it is no reason to stop."""
    kept = os.path.join(_cache_root(), "archives", name)
    if not os.path.isabs(kept):  # an account without a home folder: nowhere to keep it
        return _checked(_download(url), name, expected)
    with suppress(OSError):
        with open(kept, "rb") as archive:
            data = archive.read()
        if hashlib.sha256(data).hexdigest() == expected:
            return data
    data = _checked(_download(url), name, expected)
    with suppress(OSError):
        os.makedirs(os.path.dirname(kept), exist_ok=True)
        _write_beside(kept, io.BytesIO(data))
    return data


def _is_entry(path: str, archive: zipfile.ZipFile, entry: zipfile.ZipInfo) -> bool:
    """Whether the file at ``path`` holds, byte for byte, what ``entry`` unpacks to, up to the
    first difference. The entry is unpacked for it, as it was for the write each run used to
    make; a file that is right is left, so a run that uses it is not disturbed."""
    size = 1024 * 1024
    try:
        if os.path.getsize(path) != entry.file_size or not os.access(path, os.X_OK):
            return False
        with archive.open(entry) as wanted, open(path, "rb") as binary:
            while chunk := wanted.read(size):
                if binary.read(len(chunk)) != chunk:
                    return False
            return not binary.read(1)
    except OSError:
        return False


def ensure_opentofu(
    *, version: Optional[str] = None, logger: Optional[logging.Logger] = None
) -> str:
    """Ensure a usable ``tofu`` binary is available; return its path.

    Idempotent — returns an existing PATH ``tofu`` (>= the engine floor)
    untouched. Otherwise downloads the pinned release, verifies its SHA-256
    against the published sums, installs it to a writable dir, and prepends
    that dir to ``PATH`` for the current process.
    """
    log = logger or logging.getLogger(__name__)
    version = version or os.environ.get("FLUID_OPENTOFU_VERSION") or PINNED_OPENTOFU_VERSION
    # ``v1.13.11`` and `` 1.13.11`` name the pinned release too; compared as written they would
    # skip the committed hashes and trust the sums file served beside the archive.
    version = version.strip().removeprefix("v")

    existing = tofu_path()
    if existing:
        current = tofu_version()
        if current is None or current >= _MIN_REQUIRED_VERSION:
            log.debug("OpenTofu already present at %s — skipping provisioning.", existing)
            return existing

    os_tag, arch_tag = _platform_tags()
    zip_name = f"tofu_{version}_{os_tag}_{arch_tag}.zip"
    base = f"{_RELEASE_BASE}/v{version}"
    log.info("Provisioning OpenTofu v%s (%s/%s)…", version, os_tag, arch_tag)

    expected = (
        _PINNED_SHA256.get((os_tag, arch_tag)) if version == PINNED_OPENTOFU_VERSION else None
    )
    if expected is None:
        sums_text = _download(f"{base}/tofu_{version}_SHA256SUMS").decode("utf-8", "replace")
        expected = _expected_sha(sums_text, zip_name)
    zip_bytes = _verified_archive(f"{base}/{zip_name}", zip_name, expected)

    bin_name = "tofu.exe" if os_tag == "windows" else "tofu"
    dest_dir = _install_dir()
    dest = os.path.join(dest_dir, bin_name)
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        # Extract ONLY the tofu entry by name — never extractall (no zip-slip).
        if not _is_entry(dest, zf, zf.getinfo(bin_name)):
            with zf.open(bin_name) as src:
                _write_beside(dest, src, executable=True)

    # Make it resolvable in THIS process — the engine shells out to `tofu` via a
    # PATH lookup, and dest_dir may not be on the shell PATH (cache-dir case).
    path_parts = os.environ.get("PATH", "").split(os.pathsep)
    if dest_dir not in path_parts:
        os.environ["PATH"] = dest_dir + os.pathsep + os.environ.get("PATH", "")

    log.info("OpenTofu v%s installed at %s", version, dest)
    return dest
