#!/usr/bin/env python3
# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The OpenTofu providers forge pins, for CI.

``mirror DIR`` fills DIR with ``tofu providers mirror``: every provider of each
committed lock file in the version it records, and every other provider of
``PROVIDER_PINS`` (fluid_build/iac/versions.py) in the newest its constraint allows. ``config DIR FILE`` writes a
CLI configuration that makes DIR the only place ``tofu init`` looks, so a lane does
not depend on the registry, and fails, naming it, on a provider DIR lacks.

``direct`` runs ``tofu init`` and ``tofu validate`` for each of them against the
registry, the way a person who installed forge does.

Standard library only: it runs before anything is installed.
"""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[2]
VERSIONS = ROOT / "fluid_build" / "iac" / "versions.py"
LOCKS = ROOT / "fluid_build" / "iac" / "providers" / "locks"
LOCK_NAME = ".terraform.lock.hcl"
#: Seconds to wait before the second, third and fourth try of a command that asks the registry.
BACKOFF = (15, 30, 60)


def pins(versions: Path = VERSIONS) -> Dict[str, Dict[str, str]]:
    """``PROVIDER_PINS``, read from the file alone: importing fluid_build needs its install."""
    spec = importlib.util.spec_from_file_location("_forge_iac_versions", versions)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.PROVIDER_PINS


def locked(lock: Path) -> Dict[str, Dict[str, str]]:
    """The providers a lock file records, as ``required_providers`` entries. A lock may hold
    more than the one it is named after: Kafka's holds Confluent's too."""
    text = lock.read_text(encoding="utf-8")
    found = {}
    for address, version in re.findall(
        r'^provider "registry\.opentofu\.org/([^"]+)" \{\s*version\s*=\s*"([^"]+)"', text, re.M
    ):
        name = address.rsplit("/", 1)[1]
        found[name] = {"source": address, "version": version}
    return found


Module = Tuple[str, Dict[str, Dict[str, str]], Optional[Path]]


def modules(locks: Path = LOCKS) -> Iterator[Module]:
    """What to ask ``tofu`` for, as ``(label, required_providers, lock file)``: each lock file
    with every provider it records, then each pinned provider no lock is named after. One
    that a lock records without being named after it (Confluent) is asked for both ways,
    since a module without that lock takes the newest."""
    named = set()
    for lock in sorted(locks.glob("*.terraform.lock.hcl")):
        label = lock.name.split(".")[0]
        named.add(label)
        yield label, locked(lock), lock
    for name, pin in pins().items():
        if name not in named:
            yield name, {name: pin}, None


def write_module(
    directory: Path, providers: Dict[str, Dict[str, str]], lock: Optional[Path] = None
) -> None:
    """A module that asks for ``providers``, with ``lock`` as its dependency lock file."""
    directory.mkdir(parents=True, exist_ok=True)
    asked = "".join(
        f"    {name} = {{\n"
        f'      source  = "{provider["source"]}"\n'
        f'      version = "{provider["version"]}"\n'
        "    }\n"
        for name, provider in providers.items()
    )
    (directory / "main.tf").write_text(
        f"terraform {{\n  required_providers {{\n{asked}  }}\n}}\n", encoding="utf-8"
    )
    if lock is not None:
        shutil.copyfile(lock, directory / LOCK_NAME)


def run(command: Sequence[str], cwd: Path, env: Dict[str, str]) -> None:
    """Run ``command``, again after a pause when it fails; the last failure ends the script."""
    for attempt, pause in enumerate((*BACKOFF, None), start=1):
        if subprocess.run(list(command), cwd=cwd, env=env, check=False).returncode == 0:
            return
        if pause is None:
            break
        print(f"::warning::{' '.join(command)} failed (try {attempt}); again in {pause}s")
        time.sleep(pause)
    sys.exit(f"::error::{' '.join(command)} failed {len(BACKOFF) + 1} times")


def registry_env() -> Dict[str, str]:
    """The environment without a CLI configuration or plugin cache of the job's own, so the
    command asks the registry itself."""
    env = dict(os.environ)
    for name in ("TF_CLI_CONFIG_FILE", "TF_PLUGIN_CACHE_DIR"):
        env.pop(name, None)
    return env


def mirror(target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    env = registry_env()
    with tempfile.TemporaryDirectory() as scratch:
        for label, providers, lock in modules():
            module = Path(scratch) / label
            write_module(module, providers, lock)
            run(["tofu", "providers", "mirror", str(target.resolve())], module, env)


def config_text(mirror_dir: Path) -> str:
    """No ``direct`` block: what the mirror lacks is not fetched from anywhere else."""
    path = mirror_dir.resolve().as_posix()
    return f'provider_installation {{\n  filesystem_mirror {{\n    path = "{path}"\n  }}\n}}\n'


def direct() -> None:
    env = registry_env()
    for label, providers, lock in modules():
        with tempfile.TemporaryDirectory() as scratch:
            module = Path(scratch)
            write_module(module, providers, lock)
            print(f"::group::{label} from the registry", flush=True)
            run(["tofu", "init", "-backend=false", "-input=false"], module, env)
            run(["tofu", "validate"], module, env)
            print("::endgroup::", flush=True)


def main(argv: List[str]) -> int:
    if len(argv) == 2 and argv[0] == "mirror":
        mirror(Path(argv[1]))
    elif len(argv) == 3 and argv[0] == "config":
        Path(argv[2]).write_text(config_text(Path(argv[1])), encoding="utf-8")
    elif argv == ["direct"]:
        direct()
    else:
        print("usage: tofu_providers.py mirror DIR | config DIR FILE | direct", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
