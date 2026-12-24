# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Provider-agnostic OpenTofu runner — wraps the ``tofu`` CLI via subprocess.

Consumes OpenTofu's machine-readable ``-json`` output (a stable,
versioned protocol) rather than scraping human text. The runner shells
``tofu`` only — never ``terraform`` — so the execution path stays MPL.

Credentials are passed by the caller via the ``env`` mapping (a full
environment, e.g. ``os.environ | provider_env``); the runner never
embeds them in argv or in the ``.tf.json``.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, NamedTuple, Optional, Sequence, Tuple

from . import data_dir, data_dir_cleanup
from .credentials import TOFU_WRAPPER_ENV_NAMES
from .s3_endpoint import (
    DEFAULT_REGION,
    SWITCHES,
    S3EndpointError,
    changed_endpoint_error,
    flags_for,
    init_settings,
    read_fingerprint,
    s3_endpoint,
    write_fingerprint,
)

# Per-command wall-clock cap. A hung ``tofu`` (e.g., an unauthenticated
# interactive auth prompt that ``-input=false`` did not catch, or a cloud
# API that hangs the keepalive) is a real prod-risk; CI workflow timeouts
# are too coarse a backstop. Default 30min — long enough for a real apply
# of dozens of resources, short enough that a stuck process surfaces.
# Override with ``FLUID_TOFU_TIMEOUT_SECONDS`` if a particular apply
# legitimately exceeds it (e.g., Lake Formation tag propagation, which
# can take many minutes for the eventual consistency to settle).
_DEFAULT_TOFU_TIMEOUT_SECONDS = 1800
_MIN_REQUIRED_VERSION = (1, 12, 0)
# S3-native state locking (``use_lockfile``) arrived in OpenTofu 1.10.
_S3_LOCKFILE_MIN_VERSION = (1, 10, 0)
# After SIGINT, how long tofu gets to finish the call it is in, give its state lock
# back and exit before it is killed: the same on a timeout, on Ctrl-C and on a signal. A
# lock in a bucket or a table is given back over the network, and one that stays behind
# stops every later run until someone runs ``tofu force-unlock``.
_TIMEOUT_GRACE_SECONDS = 30

logger = logging.getLogger(__name__)


def _resolve_timeout() -> int:
    raw = os.environ.get("FLUID_TOFU_TIMEOUT_SECONDS")
    if not raw:
        return _DEFAULT_TOFU_TIMEOUT_SECONDS
    try:
        value = int(raw)
    except ValueError:
        return _DEFAULT_TOFU_TIMEOUT_SECONDS
    return value if value > 0 else _DEFAULT_TOFU_TIMEOUT_SECONDS


class TofuError(RuntimeError):
    """The ``tofu`` binary is unavailable on PATH."""


class TofuVersionError(RuntimeError):
    """The discovered ``tofu`` is older than the required minimum."""


@dataclass
class TofuResult:
    """Outcome of a single ``tofu`` invocation."""

    command: str
    returncode: int
    stdout: str
    stderr: str
    events: List[Dict[str, Any]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.returncode == 0


def tofu_path() -> Optional[str]:
    """Return the path to the ``tofu`` binary, or ``None`` if not installed."""
    return shutil.which("tofu")


def _require_tofu() -> str:
    path = tofu_path()
    if path is None:
        raise TofuError(
            "the `tofu` (OpenTofu) binary was not found on PATH — install it "
            "from https://opentofu.org/docs/intro/install/"
        )
    return path


#: All a ``tofu --version`` probe gets: where programs are, the home directory,
#: what a Go binary needs on Windows, and the names setup-opentofu's wrapper
#: needs (``TOFU_CLI_PATH``, ``GITHUB_OUTPUT``), without which it fails in GitHub
#: Actions. No credential, proxy or OpenTofu setting: a version check needs none.
VERSION_PROBE_ENV_NAMES: Tuple[str, ...] = (
    "PATH",
    "HOME",
    "SYSTEMROOT",
    "USERPROFILE",
    "PATHEXT",
    *sorted(TOFU_WRAPPER_ENV_NAMES),
)

_VERSION_RE = re.compile(r"OpenTofu\s+v?(\d+)\.(\d+)\.(\d+)", re.IGNORECASE)
_PLATFORM_RE = re.compile(r'"platform"\s*:\s*"([A-Za-z0-9_]+)"')


def _probe(*args: str) -> Optional["subprocess.CompletedProcess[str]"]:
    """``tofu <args>`` run for a quick answer with :data:`VERSION_PROBE_ENV_NAMES` only, never
    this process's whole environment, or ``None`` without ``tofu`` or when it does not answer."""
    path = tofu_path()
    if path is None:
        return None
    try:
        return subprocess.run(
            [path, *args],
            capture_output=True,
            text=True,
            timeout=10,
            env={n: os.environ[n] for n in VERSION_PROBE_ENV_NAMES if n in os.environ},
        )
    except (subprocess.TimeoutExpired, OSError):
        return None


def tofu_version() -> Optional[tuple]:
    """Return the installed ``tofu`` version tuple, or ``None`` on failure.

    Cheap probe (``tofu --version``) called once per CLI invocation and
    cached on the process; intended for the engine's startup gate, not
    for hot-path use. It runs with :data:`VERSION_PROBE_ENV_NAMES` only, never
    this process's whole environment.
    """
    proc = _probe("--version")
    if proc is None:
        return None
    match = _VERSION_RE.search(proc.stdout) or _VERSION_RE.search(proc.stderr)
    if not match:
        return None
    return tuple(int(p) for p in match.groups())


def tofu_platform() -> Optional[str]:
    """The platform the installed ``tofu`` is built for (``linux_amd64``), or ``None``.

    Read from ``tofu version -json``, as :func:`tofu_version` reads the version. A provider is
    installed for this platform, so it is the build the provider runs as. A plugin asks only
    when its module depends on the build.
    """
    proc = _probe("version", "-json")
    if proc is None:
        return None
    try:
        platform = json.loads(proc.stdout).get("platform")
    except (ValueError, AttributeError):
        # A wrapper or a banner around the JSON: read the field from the text.
        found = _PLATFORM_RE.search(proc.stdout)
        platform = found.group(1) if found else None
    return platform if isinstance(platform, str) and platform else None


def require_tofu_version() -> None:
    """Fail loud if the installed ``tofu`` is older than the supported floor.

    Catches the silent-mixup case where a host has ``terraform`` installed
    but no ``tofu``, OR the case where an out-of-date ``tofu`` builds an
    incompatible plan — the apply engine would otherwise discover the
    mismatch only mid-apply, after partial state has been mutated.
    """
    version = tofu_version()
    if version is None:
        # ``tofu --version`` did not parse — keep going (a future tofu
        # output format change should not brick the engine). The
        # downstream commands will surface any real failure.
        return
    if version < _MIN_REQUIRED_VERSION:
        raise TofuVersionError(
            f"tofu {'.'.join(str(p) for p in version)} is older than the "
            f"required minimum {'.'.join(str(p) for p in _MIN_REQUIRED_VERSION)} — "
            "upgrade from https://opentofu.org/docs/intro/install/"
        )


def _parse_json_events(stdout: str) -> List[Dict[str, Any]]:
    """Parse OpenTofu's newline-delimited JSON log stream."""
    events: List[Dict[str, Any]] = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue  # a non-JSON line slipped through; ignore it
    return events


def _kill(child: "subprocess.Popen[str]", own_group: bool) -> None:
    """Kill ``child``, and with a group of its own whatever is left of that: a tofu that did not
    end, a wrapper that started it, and the providers.

    tofu stops its providers when it ends by itself. When it is killed they stay: a provider
    ignores an interrupt and does not notice that tofu is gone (hashicorp/go-plugin,
    ``server.go``). The group outlives tofu as long as one of them is left.
    """
    if not own_group:
        child.kill()
        return
    with contextlib.suppress(ProcessLookupError, PermissionError):  # nothing is left of it
        os.killpg(child.pid, signal.SIGKILL)


def _group_left(child: "subprocess.Popen[str]") -> bool:
    """Is a process of its group still there, once ``child`` itself has been waited for?"""
    try:
        os.killpg(child.pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # there, and ending (macOS says so of one not yet waited for)
        return True
    return True


def _stop(
    child: "subprocess.Popen[str]", own_group: bool, cause: Optional[BaseException] = None
) -> str:
    """End ``child`` and what it started, and return what it had printed.

    SIGINT first: tofu stops the operation, releases the state lock and ends its providers. A
    SIGKILL leaves the lock behind, so only a tofu that is still there after the grace period, or
    a second Ctrl-C, gets one. ``cause`` is what this process was stopped by, ``None`` for a
    timeout. Another signal that arrives meanwhile waits for tofu too; after a timeout it is
    raised then, else ``cause`` is what the caller goes on with.

    With a group of its own the interrupt goes to the group, as a terminal sends it, and the
    group is waited for: the ``tofu`` on PATH can be a wrapper that ends before the tofu it runs.
    """
    deadline = time.monotonic() + _TIMEOUT_GRACE_SECONDS
    interrupted, later = isinstance(cause, KeyboardInterrupt), cause
    asked, stdout = False, None
    while True:
        try:
            if not asked:
                asked = True
                if own_group:
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.killpg(child.pid, signal.SIGINT)
                elif not interrupted:  # else it is in the terminal's group, and has heard it
                    child.send_signal(signal.SIGINT)
                logger.warning(
                    "Stopping OpenTofu: it gets up to %s seconds to give its state lock back.",
                    _TIMEOUT_GRACE_SECONDS,
                )
            if stdout is None:
                stdout = child.communicate(timeout=max(0.0, deadline - time.monotonic()))[0] or ""
            while own_group and _group_left(child) and time.monotonic() < deadline:
                time.sleep(0.05)
            break
        except (subprocess.TimeoutExpired, OSError, ValueError):  # ValueError: Windows
            break
        except KeyboardInterrupt as exc:
            if interrupted:
                _kill(child, own_group)
                raise
            interrupted, later = True, later or exc
        except SystemExit as exc:
            later = later or exc
    if own_group or stdout is None:
        _kill(child, own_group)
    if stdout is None:
        stdout = child.communicate()[0] or ""
    if later is not cause and later is not None:
        raise later
    return stdout


@contextlib.contextmanager
def _signals_raise() -> Iterator[None]:
    """While tofu runs, SIGTERM (a stopped container or pod) and SIGHUP (a closed terminal)
    raise ``SystemExit(128 + n)`` instead of ending this process at once, so tofu is stopped on
    the way out. A handler someone else has set is left, and so is a signal that is ignored.
    For the main thread only."""
    names = (getattr(signal, name, None) for name in ("SIGTERM", "SIGHUP"))
    mine = [n for n in names if n is not None and signal.getsignal(n) is signal.SIG_DFL]

    def stop(signum: int, _frame: Any) -> None:
        signal.signal(signum, signal.SIG_IGN)
        raise SystemExit(128 + signum)

    for signum in mine:
        signal.signal(signum, stop)
    try:
        yield
    finally:
        for signum in mine:
            signal.signal(signum, signal.SIG_DFL)


def _run(
    args: List[str],
    *,
    workdir: str,
    env: Mapping[str, str],
    command: str,
) -> TofuResult:
    if env is None:  # Popen(env=None) hands tofu this process's whole environment
        raise TypeError(
            "tofu needs an explicit environment (iac.credentials.build_tofu_env): "
            "env=None would hand it this process's whole environment"
        )
    tofu = _require_tofu()
    timeout = _resolve_timeout()
    # OpenTofu's data directory (providers, the recorded backend) goes outside the project
    # unless the operator named one: see ``iac/data_dir.py``.
    tofu_env = data_dir.env_for(workdir, env)
    # In the main thread tofu gets a session of its own, so its process group holds tofu and the
    # providers it starts and nothing else, and one call ends them all. A terminal's Ctrl-C then
    # reaches this process alone, which passes it on. Where it does not arrive as an exception, in
    # another thread (``fluid_build.engine`` runs its stages in one), under a handler of the
    # host's (``asyncio.run`` sets one) or under ``SIG_DFL``, which ends this process at once, tofu
    # stays where the terminal finds it, as before. A process that ignores Ctrl-C (a background
    # job of a script) goes on, and its tofu with it.
    main = threading.current_thread() is threading.main_thread()
    arrives = signal.getsignal(signal.SIGINT) in (signal.default_int_handler, signal.SIG_IGN)
    own_group = main and arrives and hasattr(os, "killpg")
    timed_out = False
    with _signals_raise() if main else contextlib.nullcontext():
        child = subprocess.Popen(
            [tofu, *args],
            cwd=workdir,
            env=tofu_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=own_group,
        )
        try:
            stdout, stderr = child.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out, stdout = True, _stop(child, own_group)
        except BaseException as exc:
            _stop(child, own_group, exc)
            raise
        else:
            if own_group and child.returncode < 0:  # killed from outside, its providers were not
                _kill(child, own_group)
    if timed_out:
        # Surface the partial output if any — the timeout itself is the
        # signal (apply engine treats a TofuResult with returncode != 0
        # as a failure). Use returncode=124 to mirror coreutils ``timeout``.
        return TofuResult(
            command=command,
            returncode=124,
            stdout=stdout or "",
            stderr=(
                f"`tofu {command}` exceeded the {timeout}s wall-clock "
                "limit (FLUID_TOFU_TIMEOUT_SECONDS overrides the default)."
            ),
            events=[],
        )
    proc = subprocess.CompletedProcess(child.args, child.returncode, stdout, stderr)
    events = _parse_json_events(proc.stdout) if "-json" in args else []
    return TofuResult(
        command=command,
        returncode=proc.returncode,
        stdout=proc.stdout,
        stderr=proc.stderr,
        events=events,
    )


def _same_store(
    workdir: str,
    config: Mapping[str, Any],
    *,
    env: Mapping[str, str],
    with_region: bool = True,
) -> Optional[Mapping[str, Any]]:
    """The S3 backend config ``workdir`` recorded, when it is this module's own: the same
    bucket and key, and the same region when the module names one (``with_region``). ``None``
    for a workdir that recorded no backend, another kind, or another bucket, key or region."""
    from .state_migration import recorded_backend

    recorded = recorded_backend(Path(workdir), env)
    if not recorded or set(recorded) != {"s3"}:
        return None
    have = recorded["s3"] or {}
    fields = ("bucket", "key") + (("region",) if with_region and config.get("region") else ())
    return have if all(have.get(k) == config.get(k) for k in fields) else None


def _needs_reconfigure(
    workdir: str, config: Mapping[str, Any], wanted: Mapping[str, Any], *, env: Mapping[str, str]
) -> bool:
    """True when ``workdir`` was initialised on this same S3 state with other values than the
    ``-backend-config`` ones ``wanted`` (``use_lockfile``, the S3-compatible store's switches, a
    default region), or still holds one of the switches or the default region that is no longer
    passed (the environment now names a region).

    A changed backend config is refused by ``tofu init`` without ``-reconfigure``. That is safe
    only for the state this module names (:func:`_same_store`): a recorded backend that differs
    in bucket, key or region is left to tofu's own error, never repointed.
    """
    have = _same_store(workdir, config, env=env)
    if have is None:
        return False
    if any(have.get(key) != value for key, value in wanted.items()):
        return True
    stale = [name for name, _ in SWITCHES if have.get(name) is True and name not in wanted]
    default_region_dropped = (
        have.get("region") == DEFAULT_REGION and not config.get("region") and "region" not in wanted
    )
    return bool(stale) or default_region_dropped


def _drops_saved_lockfile(
    workdir: str, config: Mapping[str, Any], *, env: Mapping[str, str]
) -> bool:
    """True when ``workdir`` saved ``use_lockfile=true`` for this same bucket and key.

    With no ``-backend-config`` override tofu reuses that saved partial config, so
    an opt-out (or a tofu we will not pass the flag to) needs ``-reconfigure`` to
    drop it. Same bucket and key, so no state moves.
    """
    have = _same_store(workdir, config, env=env, with_region=False)
    return have is not None and have.get("use_lockfile") is True


class _S3Init(NamedTuple):
    """What an S3 backend adds to ``tofu init``."""

    args: List[str]
    #: The module's backend is S3.
    s3: bool = False
    #: The custom endpoint this init is made against (:mod:`.s3_endpoint`), if any.
    endpoint: Optional[str] = None
    #: The state object (the module's bucket and key), for the endpoint record.
    bucket: str = ""
    key: str = ""
    #: The workdir already holds an endpoint record (so protection began earlier).
    recorded: bool = False


def _module_s3_backend(workdir: str) -> Optional[Dict[str, Any]]:
    try:
        with open(os.path.join(workdir, "main.tf.json"), encoding="utf-8") as fh:
            backend = json.load(fh).get("terraform", {}).get("backend", {})
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(backend, dict) or not isinstance(backend.get("s3"), dict):
        return None
    return backend["s3"]


def _lockfile_wanted() -> bool:
    """Whether this init passes ``use_lockfile=true``: the installed tofu (>= 1.10) takes it
    and ``FLUID_TOFU_S3_LOCKFILE`` has not switched it off, for a role that cannot write the
    ``<key>.tflock`` object. An old or unreadable tofu is warned about."""
    if os.environ.get("FLUID_TOFU_S3_LOCKFILE", "").strip().lower() in ("0", "false", "no", "off"):
        return False
    version = tofu_version()
    if version is not None and version >= _S3_LOCKFILE_MIN_VERSION:
        return True
    if version is None:
        reason = (
            "the OpenTofu version could not be read, so the lock flag was skipped "
            "rather than risk an unrecognised build failing init"
        )
    else:
        reason = (
            f"OpenTofu {'.'.join(str(p) for p in version)} predates 1.10, so two applies "
            "on the same product can race. Upgrade OpenTofu to 1.10 or newer, "
            "or run with --ensure-opentofu (pins a version that locks)"
        )
    logger.warning(
        json.dumps(
            {
                "event": "s3_state_unlocked",
                "tofu_version": ".".join(str(p) for p in version) if version else None,
                "message": f"S3 state is not locked: {reason}.",
            }
        )
    )
    return False


def _s3_backend_args(workdir: str, *, env: Mapping[str, str], force_copy: bool = False) -> _S3Init:
    """What the module's S3 backend adds to ``tofu init``, as ``-backend-config`` flags.

    They are passed at init, not emitted into the module, so the module's bytes (an adopter
    may keep them as golden files) and the block ``iac/backend.py`` returns do not change:

    * ``use_lockfile=true`` (tofu >= 1.10; switched off by ``FLUID_TOFU_S3_LOCKFILE=0`` for a
      role that cannot write the ``<key>.tflock`` object);
    * for a custom endpoint in ``env`` (:func:`.s3_endpoint.s3_endpoint`), the switches an
      S3-compatible store needs and tofu has no environment variable for, and a default region.

    ``-reconfigure`` rides along when a kept workdir recorded this state with other values, and
    when it saved the lockfile but the flag is no longer passed (so the opt-out takes effect).
    Never with ``force_copy``: tofu lets ``-reconfigure`` win over ``-force-copy`` and would
    silently skip the state copy. A workdir whose state (this bucket and key) was initialised at
    another endpoint refuses (:class:`.s3_endpoint.S3EndpointError`): the endpoint is not in the
    recorded config, so tofu would take the same bucket and key at the new store and read an
    empty state. The record names the bucket and key, so removing ``.terraform`` does not lift it.
    """
    config = _module_s3_backend(workdir)
    if config is None:
        return _S3Init([])
    endpoint = s3_endpoint(env)
    record = read_fingerprint(workdir)
    if (
        record is not None
        and (record["bucket"], record["key"]) == (config.get("bucket"), config.get("key"))
        and record["endpoint"] != (endpoint or "")
    ):
        raise changed_endpoint_error(record["endpoint"], endpoint)
    lockfile = _lockfile_wanted()
    wanted: Dict[str, Any] = {"use_lockfile": True} if lockfile else {}
    wanted.update(init_settings(endpoint, config.get("region"), env))
    args = flags_for(wanted)
    if not force_copy and (
        _needs_reconfigure(workdir, config, wanted, env=env)
        or (not lockfile and _drops_saved_lockfile(workdir, config, env=env))
    ):
        args.append("-reconfigure")
    return _S3Init(
        args,
        True,
        endpoint,
        str(config.get("bucket") or ""),
        str(config.get("key") or ""),
        record is not None,
    )


def _run_init(args: List[str], workdir: str, env: Mapping[str, str]) -> TofuResult:
    """``tofu init`` with ``args``. A data directory that cannot be used fails the init with the
    reason; a changed-backend refusal says which folder still holds the old record (a wiped
    workspace does not clear it)."""
    try:
        # What an older release recorded in the workdir (the backend, the workspace) comes along
        # once, before anything reads it; a directory that cannot be used fails here too.
        data_dir.import_old_record(workdir, env)
        result = _run(args, workdir=workdir, env=env, command="init")
    except data_dir.DataDirError as exc:
        return TofuResult(command="init", returncode=2, stdout="", stderr=str(exc), events=[])
    if result.ok or "Backend configuration changed" not in (result.stderr or result.stdout or ""):
        return result
    hint = data_dir.reset_hint(workdir, env)
    if not hint:
        return result
    return TofuResult(
        command=result.command,
        returncode=result.returncode,
        stdout=result.stdout,
        stderr=f"{result.stderr}\n{hint}",
        events=result.events,
    )


def _after_good_init(workdir: str, env: Mapping[str, str], s3: _S3Init) -> None:
    """What follows an ``init`` that worked: the older release's ``.terraform`` is removed from
    forge's own workdir, so are the data directories of workdirs deleted from a temporary folder, and an S3 workdir
    records where its state was initialised."""
    removed = data_dir_cleanup.remove_unused(workdir, env)
    if removed:
        logger.info(
            json.dumps(
                {
                    "event": "tofu_data_dirs_removed",
                    "message": "Removed OpenTofu data directories (providers and the recorded "
                    "backend) of workspaces deleted from a temporary folder, unused for "
                    f"{data_dir_cleanup.keep_days()} days.",
                    "directories": removed,
                }
            )
        )
    if data_dir.remove_old_data_dir(workdir, env):
        logger.info(
            json.dumps(
                {
                    "event": "tofu_old_data_dir_removed",
                    "message": "An older release kept OpenTofu's data in this workdir's "
                    ".terraform folder. forge now keeps it outside the project, so the old "
                    "folder (and any provider links in it) was removed.",
                    "workdir": str(workdir),
                }
            )
        )
    if not s3.s3 or not write_fingerprint(workdir, s3.endpoint, s3.bucket, s3.key) or s3.recorded:
        return
    logger.info(
        json.dumps(
            {
                "event": "s3_endpoint_recorded",
                "message": "This workdir now records where its S3 state is initialised "
                "(s3-endpoint.json: the endpoint, when one is set, the bucket and the "
                "key; no credential). A later run with another endpoint under the same "
                "bucket and key is refused.",
            }
        )
    )


def tofu_init(
    workdir: str,
    *,
    backend: bool = True,
    env: Mapping[str, str],
    reconfigure: bool = False,
    force_copy: bool = False,
    plugin_dir: Optional[str] = None,
):
    """``tofu init`` — install providers (and initialise the backend).

    ``reconfigure`` passes ``-reconfigure``: take the module's backend as
    given and ignore the one the data directory recorded, moving no state.
    ``force_copy`` passes ``-force-copy``, which implies ``-migrate-state``:
    copy the recorded backend's state into the module's backend without a
    prompt, overwriting whatever the destination holds (OpenTofu
    ``backendMigrateState_s_s``), so a caller checks the destination first.
    ``plugin_dir`` passes ``-plugin-dir``: providers come only from that
    directory, "as if it had been configured as a ``filesystem_mirror``"
    (opentofu.org/docs/cli/commands/init), so nothing is downloaded.
    """
    args = ["init", "-input=false", "-no-color"]
    s3 = _S3Init([])
    if not backend:
        args.append("-backend=false")
    else:
        try:
            s3 = _s3_backend_args(workdir, env=env, force_copy=force_copy)
        except S3EndpointError as exc:
            return TofuResult(command="init", returncode=2, stdout="", stderr=str(exc), events=[])
        args.extend(a for a in s3.args if a not in args)
    if reconfigure and "-reconfigure" not in args:
        args.append("-reconfigure")
    if force_copy:
        args.append("-force-copy")
    if plugin_dir:
        args.append(f"-plugin-dir={plugin_dir}")
    result = _run_init(args, workdir, env)
    if result.ok:
        _after_good_init(workdir, env, s3)
    return result


def tofu_state_pull(workdir: str, *, env: Mapping[str, str]) -> TofuResult:
    """``tofu state pull`` — the backend's current state document, as JSON text.

    A key that holds no state prints a document with an empty ``lineage``
    and serial 0 (measured on OpenTofu 1.12 against an S3 backend), not an
    error; see :mod:`fluid_build.iac.state_migration` for how that is read.
    """
    return _run(["state", "pull"], workdir=workdir, env=env, command="state-pull")


def tofu_validate(workdir: str, *, env: Mapping[str, str]) -> TofuResult:
    """``tofu validate`` — check config syntax + provider-schema correctness."""
    return _run(["validate", "-no-color"], workdir=workdir, env=env, command="validate")


def tofu_plan(workdir: str, *, out_file: str = "tfplan", env: Mapping[str, str]) -> TofuResult:
    """``tofu plan`` — write a binary plan to ``out_file`` for later apply."""
    return _run(
        ["plan", "-input=false", "-no-color", "-json", f"-out={out_file}"],
        workdir=workdir,
        env=env,
        command="plan",
    )


def tofu_plan_check(
    workdir: str, *, env: Mapping[str, str], targets: Sequence[str] = ()
) -> TofuResult:
    """``tofu plan`` to look, never to apply: no refresh, no lock, nothing saved.

    Without ``-out`` there is no plan file, so no copy of the state reaches the disk.
    ``-refresh=false`` compares the module with the state as recorded, and
    ``-lock=false`` reads a state another run holds
    (opentofu.org/docs/cli/commands/plan). ``targets`` limits the plan to those addresses
    (``-target``); a data source is read, and its postconditions checked, either way.
    """
    return _run(
        [
            "plan",
            "-input=false",
            "-no-color",
            "-json",
            "-refresh=false",
            "-lock=false",
            *(f"-target={target}" for target in targets),
        ],
        workdir=workdir,
        env=env,
        command="plan-check",
    )


#: ``tofu plan -detailed-exitcode``: succeeded with a non-empty diff.
PLAN_HAS_CHANGES = 2


def tofu_plan_detailed(workdir: str, *, out_file: str, env: Mapping[str, str]) -> TofuResult:
    """``tofu plan -detailed-exitcode -out=<out_file>``, for reading, not applying.

    The exit code is 0 for no changes, 1 for an error and
    :data:`PLAN_HAS_CHANGES` for changes (opentofu.org/docs/cli/commands/plan),
    so a caller must read ``returncode`` rather than ``ok``. The plan refreshes
    every managed object first and writes nothing to state; the saved file is
    read back with :func:`tofu_show_plan`.
    """
    return _run(
        ["plan", "-input=false", "-no-color", "-detailed-exitcode", f"-out={out_file}"],
        workdir=workdir,
        env=env,
        command="plan-detailed",
    )


def tofu_show_plan(
    workdir: str, *, plan_file: str, env: Mapping[str, str]
) -> Optional[Dict[str, Any]]:
    """The saved plan as ``tofu show -json`` prints it, or ``None``.

    ``None`` for a failed command or output that is not one JSON object, so
    a caller can tell "no plan to read" from an empty one.
    """
    result = _run(["show", "-json", plan_file], workdir=workdir, env=env, command="show-plan")
    if not result.ok:
        return None
    try:
        payload = json.loads(result.stdout or "")
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def tofu_apply(workdir: str, *, plan_file: str = "tfplan", env: Mapping[str, str]) -> TofuResult:
    """``tofu apply`` — apply a previously-saved plan file (no re-prompt)."""
    return _run(
        ["apply", "-input=false", "-no-color", "-json", plan_file],
        workdir=workdir,
        env=env,
        command="apply",
    )


def tofu_refresh(workdir: str, *, targets: Sequence[str], env: Mapping[str, str]) -> TofuResult:
    """``tofu apply -refresh-only`` of ``targets``: the state takes what the cloud has."""
    args = ["apply", "-refresh-only", "-auto-approve", "-input=false", "-no-color", "-json"]
    args.extend(f"-target={address}" for address in targets)
    return _run(args, workdir=workdir, env=env, command="refresh")


def tofu_destroy(workdir: str, *, env: Mapping[str, str]) -> TofuResult:
    """``tofu destroy`` — tear down everything in state (used by rollback)."""
    return _run(
        ["destroy", "-input=false", "-no-color", "-json", "-auto-approve"],
        workdir=workdir,
        env=env,
        command="destroy",
    )


def tofu_state_list(workdir: str, *, env: Mapping[str, str]) -> List[str]:
    """``tofu state list`` — resource addresses currently tracked in state.

    Returns an empty list when there is no state yet (fresh workdir) or the
    command fails — callers treat "not in state" as "not yet adopted".
    """
    result = _run(["state", "list"], workdir=workdir, env=env, command="state-list")
    if not result.ok:
        return []
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def tofu_state_resources(workdir: str, *, env: Mapping[str, str]) -> List[Dict[str, Any]]:
    """Resources in the CURRENT state, from ``tofu show -json`` (no refresh).

    Read before planning, so a caller can compare what state recorded with what
    the new module asks for. Best-effort like :func:`tofu_state_list`: ``[]``
    for no state, an unreadable one, or a failed command.
    """
    result = _run(["show", "-json"], workdir=workdir, env=env, command="show-state")
    if not result.ok:
        return []
    try:
        doc = json.loads(result.stdout or "{}")
    except ValueError:
        return []
    out: List[Dict[str, Any]] = []
    stack = [(doc.get("values") or {}).get("root_module") or {}]
    while stack:
        mod = stack.pop()
        out.extend(mod.get("resources") or [])
        stack.extend(mod.get("child_modules") or [])
    return out


def tofu_prior_state_resources(
    workdir: str,
    *,
    plan_file: str = "tfplan",
    env: Mapping[str, str],
) -> List[Dict[str, Any]]:
    """Resources in the refreshed pre-apply state, from ``tofu show -json``.

    ``tofu plan -out=<plan_file>`` records the state as refreshed from the
    cloud, so this is what the provider *actually* has right now — including
    attributes ``lifecycle.ignore_changes`` suppressed from the diff, which
    ``resource_changes`` by definition does not carry.

    Best-effort like :func:`tofu_state_list`: an unreadable / absent plan or
    an older ``tofu`` returns ``[]`` and callers treat that as "nothing to
    compare", never as an apply failure.
    """
    result = _run(["show", "-json", plan_file], workdir=workdir, env=env, command="show-plan")
    if not result.ok:
        return []
    try:
        payload = json.loads(result.stdout or "{}")
    except json.JSONDecodeError:
        return []
    root = ((payload.get("prior_state") or {}).get("values") or {}).get("root_module") or {}
    resources = root.get("resources")
    return [r for r in resources if isinstance(r, dict)] if isinstance(resources, list) else []


def tofu_import(
    workdir: str,
    address: str,
    resource_id: str,
    *,
    env: Mapping[str, str],
) -> TofuResult:
    """``tofu import`` — adopt one pre-existing cloud resource into state.

    Best-effort by design: importing a resource that does not exist fails
    with a clear provider error, which the caller tolerates (the resource
    is then created by ``tofu apply`` instead).
    """
    return _run(
        ["import", "-input=false", "-no-color", address, resource_id],
        workdir=workdir,
        env=env,
        command="import",
    )


def tofu_state_rm(workdir: str, addresses: List[str], *, env: Mapping[str, str]) -> TofuResult:
    """``tofu state rm`` — stop tracking resources in state. The cloud objects
    stay as they are: this only forgets them (OpenTofu's ``state rm``)."""
    return _run(["state", "rm", *addresses], workdir=workdir, env=env, command="state-rm")


def _resource_events(
    result: TofuResult, kind: str, body: str
) -> Iterator[Tuple[str, Mapping[str, Any]]]:
    """``(action, resource)`` of each ``kind`` event of a ``-json`` stream (OpenTofu's
    machine-readable UI): a ``planned_change`` carries them under ``change``, an
    ``apply_*`` hook event under ``hook``."""
    for event in result.events:
        if event.get("type") == kind:
            detail = event.get(body) or {}
            yield str(detail.get("action") or ""), detail.get("resource") or {}


def planned_removals(result: TofuResult) -> List[Tuple[str, str]]:
    """``(address, resource type)`` of every resource a plan deletes or replaces.

    Read from the ``planned_change`` events of ``tofu plan -json`` (OpenTofu's
    machine-readable UI: ``change.action`` is ``delete`` or ``replace`` for the two
    that remove an object). The ``change_summary`` event's ``remove`` counts the
    same resources, so a caller can tell which of them hold data.
    """
    return [
        (str(resource.get("addr") or ""), str(resource.get("resource_type") or ""))
        for action, resource in _resource_events(result, "planned_change", "change")
        if action in ("delete", "replace")
    ]


def planned_forgets(result: TofuResult) -> List[str]:
    """The addresses a ``tofu plan -json`` run takes out of the state without destroying
    anything, from its ``planned_change`` events."""
    return [
        str(resource.get("addr") or "")
        for action, resource in _resource_events(result, "planned_change", "change")
        if action in ("remove", "forget")
    ]


def saved_plan_forgets(shown: Mapping[str, Any]) -> List[str]:
    """:func:`planned_forgets` for a plan read back with ``tofu show -json``."""
    return [
        str(change.get("address") or "")
        for change, actions in _managed_changes(shown)
        if "forget" in actions
    ]


def planned_moves(result: TofuResult) -> List[Tuple[str, str]]:
    """The ``(old, new)`` addresses of what a ``tofu plan -json`` run moves in the state, from
    the ``previous_resource`` of its ``planned_change`` events. The ``change_summary`` event
    does not count a move."""
    moves = []
    for event in result.events:
        detail = event.get("change") or {} if event.get("type") == "planned_change" else {}
        previous = (detail.get("previous_resource") or {}).get("addr")
        if previous:
            moves.append((str(previous), str((detail.get("resource") or {}).get("addr") or "")))
    return moves


def planned_removal_counts(result: TofuResult) -> Tuple[int, int]:
    """``(deletes, replacements)`` a ``tofu plan -json`` run would make, from its
    ``planned_change`` events. A ``removed`` block that keeps the object (``remove``)
    is neither."""
    actions = [action for action, _ in _resource_events(result, "planned_change", "change")]
    return actions.count("delete"), actions.count("replace")


def errored_resources(result: TofuResult) -> List[Tuple[str, str]]:
    """``(address, action)`` of every resource ``tofu apply -json`` failed on, from its
    ``apply_errored`` events (the diagnostic that follows one carries no address)."""
    return [
        (str(resource.get("addr") or ""), action)
        for action, resource in _resource_events(result, "apply_errored", "hook")
    ]


def planned_deletes(shown: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """``{"address", "type", "before"}`` of each managed resource a saved plan, as ``tofu
    show -json`` prints it, only deletes (a replaced one comes back, so it is not one)."""
    deletes: List[Dict[str, Any]] = []
    for change in shown.get("resource_changes") or []:
        detail = change.get("change") if isinstance(change, Mapping) else None
        if not isinstance(detail, Mapping) or change.get("mode", "managed") != "managed":
            continue
        if list(detail.get("actions") or []) != ["delete"]:
            continue
        before = detail.get("before")
        deletes.append(
            {
                "address": str(change.get("address") or ""),
                "type": str(change.get("type") or ""),
                "before": before if isinstance(before, Mapping) else {},
            }
        )
    return deletes


def change_summary(result: TofuResult) -> Dict[str, int]:
    """Extract the ``{add, change, remove}`` counts from a plan/apply result."""
    for event in result.events:
        if event.get("type") == "change_summary":
            changes = event.get("changes") or {}
            return {key: int(changes.get(key, 0)) for key in ("add", "change", "remove")}
    return {"add": 0, "change": 0, "remove": 0}


def _managed_changes(shown: Mapping[str, Any]) -> Iterator[Tuple[Mapping[str, Any], List[str]]]:
    """``(resource change, its actions)`` of each managed resource in a saved plan, as
    ``tofu show -json`` prints it (opentofu.org/docs/internals/json-format)."""
    for change in shown.get("resource_changes") or []:
        detail = change.get("change") if isinstance(change, Mapping) else None
        if not isinstance(detail, Mapping) or change.get("mode", "managed") != "managed":
            continue
        yield change, [str(action) for action in detail.get("actions") or []]


def saved_plan_changes(shown: Mapping[str, Any]) -> Dict[str, int]:
    """The ``{add, change, remove}`` counts of a saved plan, as :func:`change_summary`
    reads them from a ``tofu plan -json`` stream: a replace counts as one add and one
    remove, an import or a forget as neither."""
    counts = {"add": 0, "change": 0, "remove": 0}
    for _change, actions in _managed_changes(shown):
        counts["add"] += actions.count("create")
        counts["change"] += actions.count("update")
        counts["remove"] += actions.count("delete")
    return counts


def saved_plan_removals(shown: Mapping[str, Any]) -> List[Tuple[str, str]]:
    """``(address, resource type)`` of every resource a saved plan deletes or replaces:
    :func:`planned_removals` for a plan read back with ``tofu show -json``."""
    return [
        (str(change.get("address") or ""), str(change.get("type") or ""))
        for change, actions in _managed_changes(shown)
        if "delete" in actions
    ]


def saved_plan_placed(shown: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    """The resources a saved plan creates, updates or imports, each with its planned ``values``
    (the shape :func:`tofu_state_resources` gives). One it only deletes or leaves alone puts
    nothing anywhere."""
    placed: List[Mapping[str, Any]] = []
    for change, actions in _managed_changes(shown):
        detail = change["change"]
        if {"create", "update"} & set(actions) or detail.get("importing"):
            after = detail.get("after")
            placed.append({**change, "values": after if isinstance(after, Mapping) else {}})
    return placed


def gitlab_plan_report(shown: Mapping[str, Any]) -> str:
    """The GitLab ``artifacts:reports:terraform`` file for a saved plan.

    Byte for byte what the GitLab OpenTofu component writes
    (gitlab.com/components/opentofu ``src/gitlab-tofu.sh``, ``write_plan_json``
    at 9e5d830a): ``jq -r`` over ``tofu show -json`` with its ``plan_jq_filter``,
    which counts the ``create``, ``update`` and ``delete`` actions of every
    resource change (data sources included), pretty-printed with two spaces.
    """
    actions = [
        action
        for change in shown.get("resource_changes") or []
        if isinstance(change, Mapping) and isinstance(change.get("change"), Mapping)
        for action in change["change"].get("actions") or []
    ]
    report = {key: actions.count(key) for key in ("create", "update", "delete")}
    return json.dumps(report, indent=2) + "\n"
