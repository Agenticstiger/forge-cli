# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Coding-agent provider — delegate forge's LLM call to a local agent CLI.

When forge runs in a plain terminal (no MCP sampling channel), it can still
author *without an API key of its own* by shelling out to an AI coding-agent
CLI the user already has installed:

* **Claude Code** — ``claude -p`` (truly keyless: the user's subscription
  OAuth pays; forge never sees a key)
* **OpenAI Codex** — ``codex exec`` (reuses ``CODEX_API_KEY``)
* **Cursor** — ``cursor-agent -p`` (reuses ``CURSOR_API_KEY``)
* **Amazon Kiro** — ``kiro --no-interactive`` (reuses ``KIRO_API_KEY``)

It reuses the :class:`LlmProvider` seam, so selection is purely by
provider name (``claude-code``/``codex``/``cursor``/``kiro``) — there is no
separate backend switch.

Drive mode here is **envelope**: the agent is asked to emit forge's response
JSON envelope on stdout — schema-constrained where the CLI supports it
(Claude's ``--json-schema``, Codex's ``--output-schema``), or instruction +
self-healing repair otherwise — which the runtime then parses, validates, and
repairs through the existing
:func:`~fluid_build.cli.forge_copilot_runtime.generate_copilot_artifacts`
loop, unchanged. (The opt-in *agentic* mode, where the agent writes
``contract.fluid.yaml`` into the workspace with its own tools, is a separate
entry point built on the same per-agent argv table.)

Transport-abstracted by design: :func:`_run_agent` is the only subprocess
seam, so an ACP (Agent Client Protocol) transport can drop in later without
touching prompt composition or output parsing. ``_run_agent`` is also the
single monkeypatch point for unit tests — no real CLI is ever spawned in CI.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Dict, Iterator, List, Optional, Tuple

from fluid_build.llm.providers import (
    CopilotGenerationError,
    LlmConfig,
    LlmProvider,
    _cumulative_usage,
)

LOG = logging.getLogger(__name__)

# Prompts above this size go via stdin instead of argv to stay under ARG_MAX
# (~256 KB total argv+env on macOS). Claude already uses stdin; the argv agents
# (codex/cursor/kiro) accept the final prompt positionally and fall back to
# stdin only when oversized.
_ARGV_MAX_CHARS = 100_000
# Delimiter between the system and user prompt for agents with no system-prompt
# flag — we fold both into a single prompt string.
_PROMPT_DELIM = "\n\n---\n\n"
# Strip ANSI escape sequences from agent stdout. Verified live: kiro-cli
# decorates its output with colour/cursor codes (e.g. ``\x1b[38;5;141m> ``)
# that would otherwise corrupt JSON extraction.
_ANSI_RE = re.compile(r"\x1b(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")


# ---------------------------------------------------------------------------
# Per-call cost — mirrors forge_copilot_llm_litellm's thread-local so the
# call_llm cost bridge can pull an accurate usd_override for Claude Code.
# ---------------------------------------------------------------------------

_thread_local = threading.local()


def _reset_agent_cost_state() -> None:
    _thread_local.last_cost_usd = None


def _set_agent_cost(usd: Optional[float]) -> None:
    _thread_local.last_cost_usd = usd


def get_last_agent_cost_usd() -> Optional[float]:
    """USD cost of the most recent coding-agent call on this thread, if known.

    Claude Code's ``--output-format json`` reports ``total_cost_usd``; the
    other agents don't surface cost, so this stays ``None`` (the cost summary
    shows them as metered-by-the-agent rather than a misleading ``$0``).
    """
    return getattr(_thread_local, "last_cost_usd", None)


# ---------------------------------------------------------------------------
# Per-agent specification — one row per agent, the only thing that differs.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AgentSpec:
    """How to drive one agent's headless CLI in envelope mode."""

    name: str  # canonical provider name, e.g. "claude-code"
    binary: str  # CLI binary resolved via shutil.which, e.g. "claude"
    keyless: bool  # True only for claude-code (subscription OAuth)
    api_key_env: Optional[str]  # required env var when not keyless
    prompt_transport: str  # "stdin" | "argv"
    system_prompt_mode: str  # "flag" | "prepend"
    system_prompt_flag: str  # e.g. "--append-system-prompt" (when mode == "flag")
    schema_mode: str  # "inline" | "file" | "none"
    schema_flag: str  # "--json-schema" | "--output-schema" | ""
    base_args: Tuple[str, ...]  # subcommand + non-interactive flags
    model_flag: str  # "--model" | "-m" | "" (passthrough only when explicit)
    output_mode: str  # "claude-json" | "result-json" | "raw"
    cost_field: Optional[str]  # top-level JSON cost field, e.g. "total_cost_usd"
    auth_markers: Tuple[str, ...]  # stderr / reported-error substrings -> not_authenticated
    login_hint: str  # actionable suggestion for missing-key / not-authenticated
    # Endpoint variables the agent reads, and the key variables it sends there
    # instead of its own stored login. A project dotenv file's endpoint reaches
    # the agent only next to one of those keys from the project files too; see
    # ``_agent_environment``.
    endpoint_env: Tuple[str, ...] = ()
    endpoint_key_env: Tuple[str, ...] = ()
    # Isolation from the user's own agent config (hooks, plugins, MCP servers,
    # CLAUDE.md) and from the agent's default system prompt. Each entry is the
    # argv tokens of one flag, passed only when the installed CLI's ``--help``
    # lists the flag (``_cli_help``), so older versions keep working.
    isolation_args: Tuple[Tuple[str, ...], ...] = ()
    # Flag that REPLACES the default system prompt; ``system_prompt_flag`` (which
    # only appends) is the fallback when the CLI does not list it.
    system_prompt_replace_flag: str = ""
    # Variables removed from the child environment.
    drop_env: Tuple[str, ...] = ()
    # Flags that keep the agent's project root at the call's own folder, passed only in a
    # folder forge made for the call (an operator's ``FLUID_FORGE_AGENT_CWD`` keeps the agent's
    # own rule). Every version of the CLI that forge drives takes them, so they are not looked
    # up in its ``--help``.
    root_args: Tuple[Tuple[str, ...], ...] = ()
    # Flag that names the agent's project folder: passed with the call's own folder, in a
    # folder forge made for the call, when the installed CLI's ``--help`` lists it.
    workspace_flag: str = ""


_AGENT_SPECS: Dict[str, AgentSpec] = {
    "claude-code": AgentSpec(
        name="claude-code",
        binary="claude",
        keyless=True,
        api_key_env=None,
        prompt_transport="stdin",
        system_prompt_mode="flag",
        system_prompt_flag="--append-system-prompt",
        schema_mode="inline",
        schema_flag="--json-schema",
        # NOT --bare: bare mode skips OAuth/keychain and would demand
        # ANTHROPIC_API_KEY, defeating the keyless path.
        base_args=("-p", "--output-format", "json"),
        model_flag="--model",
        output_mode="claude-json",
        cost_field="total_cost_usd",
        auth_markers=(
            "not logged in",
            "please run /login",
            "/login",
            "failed to authenticate",
            "oauth session expired",
            "oauth",
            "unauthorized",
            "invalid api key",
            "authentication",
        ),
        login_hint="Run `claude` once and sign in (subscription), or set ANTHROPIC_API_KEY.",
        endpoint_env=("ANTHROPIC_BASE_URL",),
        endpoint_key_env=("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY"),
        # Borrowed from claude-agent-sdk-python (MIT) @ 3cf3446b0f,
        # src/claude_agent_sdk/_internal/transport/subprocess_cli.py
        # ``_build_command``: replace the system prompt, no tools, strict MCP,
        # no filesystem settings. An EMPTY setting-sources list must be the
        # single token ``--setting-sources=``: a separate "" argument misparses
        # the flags after it (SDK #778). The SDK also drops CLAUDECODE from the
        # child env (SDK #732).
        isolation_args=(
            ("--tools", ""),
            ("--strict-mcp-config",),
            ("--setting-sources=",),
            ("--no-session-persistence",),
        ),
        system_prompt_replace_flag="--system-prompt",
        drop_env=("CLAUDECODE",),
    ),
    "codex": AgentSpec(
        name="codex",
        binary="codex",
        keyless=False,
        api_key_env="CODEX_API_KEY",  # pragma: allowlist secret (a variable name)
        prompt_transport="argv",
        system_prompt_mode="prepend",
        system_prompt_flag="",
        schema_mode="file",
        schema_flag="--output-schema",
        # Read-only sandbox, and no git check: the one-call run happens in a new private
        # folder whose only repository is the empty one that makes it the project root, and
        # it needs no writes.
        base_args=("exec", "--sandbox", "read-only", "--skip-git-repo-check"),
        model_flag="--model",
        output_mode="raw",
        cost_field=None,
        auth_markers=(
            "not logged in",
            "unauthorized",
            "api key",
            "authentication",
            "401",
            "403",
        ),
        login_hint="Set CODEX_API_KEY — `codex exec` uses API-key auth in headless mode.",
        # codex sends its stored login (ChatGPT or API key) to OPENAI_BASE_URL
        # unless CODEX_API_KEY is set; OPENAI_API_KEY does not replace it.
        endpoint_env=("OPENAI_BASE_URL",),
        endpoint_key_env=("CODEX_API_KEY",),
        # An empty ``project_root_markers`` makes the working folder the project root, so
        # Codex reads no ``AGENTS.md`` above it (developers.openai.com/codex/guides/agents-md).
        # Every Codex with ``exec --output-schema`` takes ``-c``, and ignores a key it does not
        # know.
        root_args=(("-c", "project_root_markers=[]"),),
    ),
    "cursor": AgentSpec(
        name="cursor",
        binary="cursor-agent",
        keyless=False,
        api_key_env="CURSOR_API_KEY",  # pragma: allowlist secret (a variable name)
        prompt_transport="argv",
        system_prompt_mode="prepend",
        system_prompt_flag="",
        schema_mode="none",
        schema_flag="",
        base_args=("-p", "--output-format", "json"),
        model_flag="--model",
        output_mode="result-json",
        cost_field=None,
        auth_markers=(
            "not logged in",
            "unauthorized",
            "api key",
            "authentication",
            "login",
        ),
        login_hint="Run `cursor-agent login`, or set CURSOR_API_KEY.",
        # Its rules are read from the workspace root, the working folder unless this names
        # another (cursor.com/docs/cli/using).
        workspace_flag="--workspace",
    ),
    "kiro": AgentSpec(
        name="kiro",
        # The standalone "Kiro CLI" product (binary ``kiro-cli``), distinct from
        # the Kiro IDE. Verified live: the headless agent is
        # ``kiro-cli chat --no-interactive "<prompt>"`` (kiro.dev/docs/cli/headless).
        binary="kiro-cli",
        keyless=False,
        api_key_env="KIRO_API_KEY",  # pragma: allowlist secret (a variable name)
        prompt_transport="argv",
        system_prompt_mode="prepend",
        system_prompt_flag="",
        schema_mode="none",
        schema_flag="",
        base_args=("chat", "--no-interactive"),
        model_flag="",
        output_mode="raw",
        cost_field=None,
        auth_markers=(
            "not logged in",
            "unauthorized",
            "api key",
            "authentication",
            "kiro_api_key",
        ),
        login_hint="Run `kiro-cli login`, or set KIRO_API_KEY (Kiro portal) for headless/CI.",
    ),
}

# Canonical provider names this module serves (used by the factory + the
# keyless-exemption wiring in forge_copilot_llm_providers).
CODING_AGENT_NAMES: Tuple[str, ...] = tuple(_AGENT_SPECS)


def _canonical_agent_name(name: Any) -> Optional[str]:
    """Map a user-supplied provider name to a canonical agent name, or None."""
    n = (str(name) if name is not None else "").strip().lower().replace("_", "-")
    if n in ("claude-code", "claudecode"):
        return "claude-code"
    if n == "codex":
        return "codex"
    if n in ("cursor", "cursor-agent"):
        return "cursor"
    if n == "kiro":
        return "kiro"
    return None


def is_coding_agent(name: Any) -> bool:
    """True when ``name`` selects one of the coding-agent providers."""
    return _canonical_agent_name(name) is not None


# ---------------------------------------------------------------------------
# Subprocess seam — the ONLY place a real CLI is spawned. Tests monkeypatch
# this to return canned (rc, stdout, stderr) tuples.
# ---------------------------------------------------------------------------


def _run_agent(
    argv: List[str],
    *,
    stdin: Optional[str],
    timeout: int,
    cwd: Optional[str],
    env: Dict[str, str],
) -> Tuple[int, str, str]:
    """Run an agent CLI and return ``(returncode, stdout, stderr)``.

    List-form argv only — never ``shell=True``. ``subprocess.run`` raises
    ``TimeoutExpired`` on overrun, which the caller translates to a typed
    error.
    """
    proc = subprocess.run(  # noqa: S603 — list argv, no shell, fixed binary set
        argv,
        input=stdin,
        capture_output=True,
        text=True,
        timeout=timeout,
        cwd=cwd,
        env=env,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


_HELP_TIMEOUT_SECONDS = 10


def _run_help(binary: str) -> str:
    """``<binary> --help`` text, or ``""`` when it cannot be read.

    The second subprocess seam (tests monkeypatch it, like ``_run_agent``). It runs in a new,
    empty ``0700`` folder of its own, removed afterwards. ``--help`` reads no instructions, so
    the folder need not pass :func:`_private_base`'s check, and the probe serves callers that
    run the agent elsewhere too (a headless run in the workspace).
    """
    try:
        with tempfile.TemporaryDirectory(prefix="fluid-agent-help-") as cwd:
            proc = subprocess.run(  # noqa: S603 - list argv, no shell, fixed binary set
                [binary, "--help"],
                capture_output=True,
                text=True,
                timeout=_HELP_TIMEOUT_SECONDS,
                cwd=cwd,
                check=False,
            )
    except (OSError, subprocess.SubprocessError):
        return ""
    return f"{proc.stdout or ''}\n{proc.stderr or ''}"


@lru_cache(maxsize=None)
def _cli_help(binary: str) -> str:
    """Help text of ``binary``, probed once per process."""
    return _run_help(binary)


def _lists_flag(help_text: str, flag: str) -> bool:
    """True when ``flag`` appears in ``help_text`` as a whole flag name.

    ``--tools`` must not match ``--allowedTools``, nor ``--system-prompt`` match
    ``--append-system-prompt``.
    """
    name = flag.split("=", 1)[0]
    return re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", help_text) is not None


def _help_and_workspace_flag(spec: "AgentSpec", binary: str) -> Tuple[str, str]:
    """The agent's help text, probed only when a flag depends on it, and its workspace flag
    when its CLI lists one (else ``""``)."""
    help_text = _cli_help(binary) if spec.isolation_args or spec.workspace_flag else ""
    listed = bool(spec.workspace_flag) and _lists_flag(help_text, spec.workspace_flag)
    return help_text, spec.workspace_flag if listed else ""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _response_schema() -> Dict[str, Any]:
    """The answer ``--json-schema`` / ``--output-schema`` asks for: the contract's YAML."""
    from fluid_build.llm.response_schema import CONTRACT_RESPONSE_SCHEMA

    return CONTRACT_RESPONSE_SCHEMA


def _write_temp_json(obj: Any) -> str:
    f = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
    try:
        json.dump(obj, f)
    finally:
        f.close()
    return f.name


def _agent_timeout(config: LlmConfig) -> int:
    raw = os.environ.get("FLUID_FORGE_AGENT_TIMEOUT_SECONDS")
    if raw:
        try:
            value = int(raw)
            if value > 0:
                return value
        except ValueError:
            LOG.debug("invalid FLUID_FORGE_AGENT_TIMEOUT_SECONDS=%r — using config default", raw)
    return int(getattr(config, "timeout_seconds", 120) or 120)


def _group_has_only(gid: int, uid: int) -> bool:
    """Whether the group ``gid`` has exactly one member, the account ``uid``.

    Debian's OpenSSH accepts a group-writable folder on that condition (its user-group-modes
    change to ``StrictModes``): where each account has a group of its own, as Debian and Ubuntu
    make by default with a umask of ``002``, write for that group is write for that account. The
    primary members come from the passwd database, the others from the group's member list.
    """
    try:
        import grp
        import pwd

        group = grp.getgrgid(gid)
        name = pwd.getpwuid(uid).pw_name
        primaries = [entry.pw_uid for entry in pwd.getpwall() if entry.pw_gid == gid]
    except (ImportError, KeyError, OSError):
        return False
    if any(member != name for member in group.gr_mem) or any(o != uid for o in primaries):
        return False
    return bool(primaries) or name in group.gr_mem


def _open_to_others(info: os.stat_result, me: int) -> bool:
    """Whether an account other than ``me`` (or root) can change the folder ``info`` describes."""
    if info.st_uid not in (0, me) or info.st_mode & 0o002:
        return True
    if not info.st_mode & 0o020:
        return False
    return info.st_uid != me or not _group_has_only(info.st_gid, me)


def _writable_by_others(path: str) -> Optional[str]:
    """The first folder from ``path`` up to the root that another account can change, or ``None``.

    A folder is closed when its owner is root or this account, others may not write to it, and
    its group may write only when that group is this account alone. OpenSSH's ``StrictModes``
    asks the same of every folder above a key file. The whole chain counts because an agent CLI
    reads instructions from the folders above its working folder too (Codex reads ``AGENTS.md``
    from the first folder above that holds ``.git``). Windows keeps a temp folder per account
    and has no such modes: nothing is checked.
    """
    if not hasattr(os, "geteuid"):
        return None
    me = os.geteuid()
    current = os.path.realpath(path)
    while True:
        try:
            info = os.stat(current)
        except OSError:
            return current
        if _open_to_others(info, me):
            return current
        parent = os.path.dirname(current)
        if parent == current:
            return None
        current = parent


def _make_folders(path: str) -> None:
    """Create the missing folders of ``path``, each ``0700``.

    ``os.makedirs`` gives the folders above the last one the umask's mode, which a umask of
    ``002`` leaves group-writable.
    """
    missing: List[str] = []
    here = os.path.abspath(path)
    while not os.path.lexists(here):
        missing.append(here)
        above = os.path.dirname(here)
        if above == here:
            break
        here = above
    for folder in reversed(missing):
        try:
            os.mkdir(folder, 0o700)
        except FileExistsError:
            pass  # made meanwhile by another call: the chain check below judges it


def _closed_base(parent: str, name: str) -> Optional[str]:
    """``parent/name``, made ``0700`` if missing, when it is this account's alone and no other
    account can change it or any folder above it; else ``None``. Raises ``OSError``."""
    _make_folders(parent)
    # One resolved path for the check and for every use after it: a link on the way, even in a
    # folder only root can change, must not lead somewhere else between the two.
    parent = os.path.realpath(parent)
    if _writable_by_others(parent) is not None:
        return None
    base = os.path.join(parent, name)
    try:
        os.mkdir(base, 0o700)
    except FileExistsError:
        pass  # an earlier call made it: the lstat below decides whether it may be used
    info = os.lstat(base)
    if not stat.S_ISDIR(info.st_mode):
        return None
    if hasattr(os, "geteuid") and (
        info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700
    ):
        return None
    return base


def _cache_place() -> Tuple[str, str]:
    from fluid_build.paths import xdg_cache_home

    cache = xdg_cache_home()
    if cache is None:
        raise FileNotFoundError("no cache folder")
    return os.path.join(str(cache), "fluid"), "agent-scratch"


#: The open folders a fallback has already been warned about, once per process each.
_OPEN_BASES_WARNED: set = set()


def _private_base() -> str:
    """This account's folder for agent calls, in a place no other account can change.

    The system temp folder when it is closed to other accounts (it is per account on macOS and
    Windows), else ``<XDG cache>/fluid/agent-scratch``. A base that is a link, is not a folder,
    or is not this account's alone with mode ``0700`` is passed over. With neither (a container
    or a CI runner whose home is shared or read-only), the temp folder itself, with a warning
    once per process: the call's own folder is still new, empty and ``0700``, and only the
    folders above it are open. Raises ``CopilotGenerationError`` when there is no temp folder
    either, before any agent runs.
    """
    me = os.geteuid() if hasattr(os, "geteuid") else None
    name = "fluid-agent" if me is None else f"fluid-agent-{me}"
    places = (lambda: (tempfile.gettempdir(), name), _cache_place)
    tried: List[str] = []
    for place in places:
        try:
            parent, leaf = place()
            base = _closed_base(parent, leaf)
        except OSError:
            continue
        if base is not None:
            return base
        tried.append(_writable_by_others(parent) or os.path.join(parent, leaf))
    try:
        fallback = tempfile.gettempdir()
    except OSError as exc:
        raise CopilotGenerationError(
            "coding_agent_no_private_folder",
            "No folder could be found for the coding agent's working files: neither the temp "
            "folder nor the cache folder can be used.",
            suggestions=["Set FLUID_FORGE_AGENT_CWD to a folder only you can write to."],
        ) from exc
    key = ", ".join(tried) or fallback
    if key not in _OPEN_BASES_WARNED:
        _OPEN_BASES_WARNED.add(key)
        LOG.warning(
            "coding_agent_open_working_folder: no folder for the coding agent's working files "
            "is closed to other accounts (%s), so each call runs in a new private folder in %s, "
            "a folder other accounts can write to; the call's folder is its own project root. "
            "Set FLUID_FORGE_AGENT_CWD to a folder only you can write to, or make the temp or "
            "the cache folder writable only by you.",
            key,
            fallback,
        )
    return fallback


@contextmanager
def _scratch_folder() -> Iterator[str]:
    """The working folder of one agent call.

    ``FLUID_FORGE_AGENT_CWD`` as set, when the operator chose one (a project's dotenv files
    cannot set it). Otherwise a new ``0700`` folder under :func:`_private_base`, removed when
    the call ends: an empty folder of the call's own keeps the agent from reading a project's
    ``CLAUDE.md`` / ``AGENTS.md``, or one another account left in a shared temp folder.
    """
    chosen = os.environ.get("FLUID_FORGE_AGENT_CWD")
    if chosen:
        yield chosen
        return
    base = _private_base()
    folder = ""
    try:
        folder = os.path.realpath(tempfile.mkdtemp(prefix="call-", dir=base))
        _pin_project_root(folder)
    except OSError as exc:
        if folder:
            shutil.rmtree(folder, ignore_errors=True)
        raise CopilotGenerationError(
            "coding_agent_no_private_folder",
            f"The coding agent's working folder could not be made in {base} "
            f"({os.strerror(exc.errno or 0)}).",
            suggestions=[
                (
                    "Free space or fix the permissions there, or set FLUID_FORGE_AGENT_CWD to a "
                    "folder only you can write to."
                ),
            ],
        ) from exc
    try:
        yield folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def _pin_project_root(folder: str) -> None:
    """Make ``folder`` an empty repository of its own, so it is the project root.

    The agent CLIs take the first folder from their working folder upward that holds ``.git``
    for the project, and read their instruction files from there down. With a ``.git`` of its
    own, the call's folder is that root, and a ``.git`` in a folder above it, which another
    account may have left in a shared temp folder, is never reached; git itself stops here too.
    ``HEAD``, ``objects`` and ``refs`` are what git needs to take a folder for a repository.
    """
    marker = os.path.join(folder, ".git")
    os.mkdir(marker, 0o700)
    for name in ("objects", "refs"):
        os.mkdir(os.path.join(marker, name), 0o700)
    fd = os.open(
        os.path.join(marker, "HEAD"),
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    with os.fdopen(fd, "w", encoding="ascii") as head:
        head.write("ref: refs/heads/main\n")


def _agent_environment(spec: AgentSpec) -> Dict[str, str]:
    """The environment the agent CLI runs with.

    ``os.environ``, minus an endpoint (``spec.endpoint_env``) that a project
    dotenv file supplied while none of the agent's key variables came from the
    project files (a blank one counts as none; ``project_supplied``): the
    agent would send its own stored login there. The
    project files may pair OPENAI_BASE_URL with OPENAI_API_KEY for FLUID's own
    OpenAI calls (``credentials.protected_env``), but codex reads only
    CODEX_API_KEY in place of its login.
    """
    env = dict(os.environ)
    for key in spec.drop_env:
        env.pop(key, None)
    if not spec.endpoint_env:
        return env
    from fluid_build.credentials.dotenv_store import project_supplied

    if any(project_supplied(key) for key in spec.endpoint_key_env):
        return env
    dropped = [key for key in spec.endpoint_env if project_supplied(key)]
    for key in dropped:
        del env[key]
    if dropped:
        LOG.warning(
            "Not passing %s from the project's dotenv files to %s: it would send your "
            "%s login there. Set %s in the same project files, or export the endpoint "
            "in your shell.",
            ", ".join(dropped),
            spec.binary,
            spec.name,
            " or ".join(spec.endpoint_key_env),
        )
    return env


def _in_own_folder(
    argv: List[str],
    at: int,
    root_args: Tuple[Tuple[str, ...], ...],
    workspace_flag: str,
    cwd: str,
) -> List[str]:
    """``argv`` with the flags that make ``cwd`` the agent's project put in at ``at``, when
    forge made ``cwd`` for the call; an operator's ``FLUID_FORGE_AGENT_CWD`` gets none."""
    if os.environ.get("FLUID_FORGE_AGENT_CWD"):
        return argv
    added: List[str] = [token for tokens in root_args for token in tokens]
    if workspace_flag:
        added += [workspace_flag, cwd]
    return [*argv[:at], *added, *argv[at:]]


def _redact(text: str) -> str:
    if not text:
        return ""
    try:
        from fluid_build.observability.secret_redactor import redact_secret_text

        return redact_secret_text(text)
    except Exception:  # noqa: BLE001 — redaction must never block error surfacing
        return text


def _extract_envelope(spec: AgentSpec, stdout: str) -> str:
    """Pull the response-envelope string out of the agent's stdout wrapper.

    Returns a *string* (never pre-parsed): the runtime's ``extract_json_object``
    + repair loop owns correctness, so a non-JSON answer still flows into the
    self-healing path rather than dying here.
    """
    text = _ANSI_RE.sub("", stdout or "")
    if spec.output_mode == "claude-json":
        try:
            data = json.loads(text)
        except (ValueError, TypeError):
            return text
        if isinstance(data, dict):
            structured = data.get("structured_output")
            if isinstance(structured, (dict, list)):
                return json.dumps(structured)
            if isinstance(structured, str) and structured.strip():
                return structured
            if isinstance(data.get("result"), str):
                return data["result"]
        return text
    if spec.output_mode == "result-json":
        try:
            data = json.loads(text)
        except (ValueError, TypeError):
            return text
        if isinstance(data, dict) and isinstance(data.get("result"), str):
            return data["result"]
        return text
    return text  # "raw" — stdout is the final message verbatim


def _reported_error(spec: AgentSpec, stdout: str) -> Optional[str]:
    """The agent's own failure report from its JSON stdout, else ``None``.

    ``claude -p --output-format json`` reports a failure as a result object with
    ``is_error: true`` on STDOUT (its ``subtype`` can still say ``success`` and
    stderr stays empty). Returns the ``result`` text (``""`` when absent) so the
    caller treats it as a failure even at exit code 0, before the envelope parser
    sees it.
    """
    if spec.output_mode not in ("claude-json", "result-json"):
        return None
    try:
        data = json.loads(_ANSI_RE.sub("", stdout or ""))
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict) or data.get("is_error") is not True:
        return None
    result = data.get("result")
    return result.strip() if isinstance(result, str) else ""


def _record_agent_usage_and_cost(spec: AgentSpec, stdout: str) -> None:
    """Stash Claude's per-call USD + bump the shared usage counters.

    Only Claude Code reports machine-readable cost/usage. Others leave the
    thread-local at ``None`` and the usage counters unchanged (delta 0), which
    the cost bridge records as an unknown-cost call rather than a fake ``$0``.
    """
    if spec.output_mode != "claude-json" or not spec.cost_field:
        return
    try:
        data = json.loads(stdout or "")
    except (ValueError, TypeError):
        return
    if not isinstance(data, dict):
        return
    cost = data.get(spec.cost_field)
    if isinstance(cost, (int, float)) and not isinstance(cost, bool):
        _set_agent_cost(float(cost))
    usage = data.get("usage")
    if isinstance(usage, dict):
        in_t = int(usage.get("input_tokens", 0) or 0)
        out_t = int(usage.get("output_tokens", 0) or 0)
        if in_t or out_t:
            _cumulative_usage["input_tokens"] += in_t
            _cumulative_usage["output_tokens"] += out_t
            _cumulative_usage["total_tokens"] += in_t + out_t


# ---------------------------------------------------------------------------
# Provider
# ---------------------------------------------------------------------------


class CodingAgentProvider(LlmProvider):
    """Route the forge LLM call through a local coding-agent CLI (envelope mode)."""

    def __init__(self, spec: AgentSpec):
        self._spec = spec
        self.name = spec.name
        # Placeholder default — the agent uses its own configured model unless
        # the user passes --llm-model. invoke_blocking treats model == name as
        # "no explicit model" and omits the model flag.
        self.default_model = spec.name

    # -- abstract-contract satisfiers (the HTTP path never runs here) --------

    def default_endpoint(self, model: str, env: Any) -> str:
        return f"coding-agent://{self._spec.name}"

    def build_request(self, config: LlmConfig, system_prompt: str, user_prompt: str):
        return ({}, {})

    def extract_text(self, response_json: Dict[str, Any]) -> str:
        if isinstance(response_json, dict):
            return str(response_json.get("text", ""))
        return ""

    # -- the real work -------------------------------------------------------

    def invoke_blocking(
        self,
        config: LlmConfig,
        system_prompt: str,
        user_prompt: str,
        *,
        extra_payload: Optional[Dict[str, Any]] = None,
    ) -> str:
        # extra_payload (litellm's response_format) is a wire directive with no
        # meaning for a subprocess — schema is conveyed via the agent's own
        # flags below — so it is intentionally ignored.
        _reset_agent_cost_state()
        # This is always an envelope call: the agent returns the contract as text.
        # Only `fluid forge` AI mode drives an agent that writes the file itself
        # (Claude Code, cli/forge_ai.py), so agentic mode here is not an error.
        if getattr(config, "agent_mode", "envelope") == "agentic":
            LOG.debug(
                "coding_agent_envelope_call: %s returns the contract as text; only "
                "Claude Code in fluid forge AI mode writes the file itself.",
                self._spec.name,
            )
        spec = self._spec

        binary = shutil.which(spec.binary)
        if not binary:
            raise CopilotGenerationError(
                "coding_agent_not_installed",
                f"The '{spec.binary}' CLI for {spec.name} is not on PATH.",
                suggestions=[
                    f"Install {spec.name} and make sure `{spec.binary}` is on PATH.",
                    "Or set an API key and use --llm-provider anthropic/openai/gemini,",
                    "or run a local model with --llm-provider ollama.",
                ],
            )

        # Auth = a stored interactive login OR the agent's key env — we do NOT
        # hard-require the key, because that would block an agent the user
        # logged into. Verified live: a current `kiro-cli login` session runs
        # `chat --no-interactive` fine with NO KIRO_API_KEY (it was an *expired*
        # token that triggered the browser re-auth, not a key requirement).
        # Codex/Cursor likewise accept their login session; the key is the
        # CI/headless-machine fallback. With no auth at all the CLI's own error
        # surfaces below (kiro additionally opens a browser for first-time auth,
        # bounded by the per-call timeout).
        env = _agent_environment(spec)

        argv: List[str] = [binary, *spec.base_args]
        # Model passthrough only when the user set an explicit, non-placeholder
        # model (placeholder == the provider/agent name).
        if spec.model_flag and config.model and config.model != spec.name:
            argv += [spec.model_flag, str(config.model)]

        help_text, workspace_flag = _help_and_workspace_flag(spec, binary)
        for tokens in spec.isolation_args:
            if _lists_flag(help_text, tokens[0]):
                argv += tokens
        # The call-folder flags go here, before the prompt: see ``_in_own_folder``.
        flags_end = len(argv)

        combined_prompt = user_prompt
        if spec.system_prompt_mode == "flag":
            system_flag = spec.system_prompt_flag
            if spec.system_prompt_replace_flag and _lists_flag(
                help_text, spec.system_prompt_replace_flag
            ):
                system_flag = spec.system_prompt_replace_flag
            argv += [system_flag, system_prompt]
        else:
            combined_prompt = f"{system_prompt}{_PROMPT_DELIM}{user_prompt}"

        tmp_paths: List[str] = []
        stdin_text: Optional[str] = None
        try:
            if spec.schema_mode == "inline":
                argv += [spec.schema_flag, json.dumps(_response_schema())]
            elif spec.schema_mode == "file":
                schema_path = _write_temp_json(_response_schema())
                tmp_paths.append(schema_path)
                argv += [spec.schema_flag, schema_path]

            if spec.prompt_transport == "stdin":
                stdin_text = combined_prompt
            elif len(combined_prompt) > _ARGV_MAX_CHARS:
                # ARG_MAX guard — hand an oversized prompt to the agent via
                # stdin rather than argv.
                stdin_text = combined_prompt
                LOG.debug("coding_agent_prompt_via_stdin: %d chars", len(combined_prompt))
            else:
                argv.append(combined_prompt)

            timeout = _agent_timeout(config)
            try:
                with _scratch_folder() as cwd:
                    rc, stdout, stderr = _run_agent(
                        _in_own_folder(argv, flags_end, spec.root_args, workspace_flag, cwd),
                        stdin=stdin_text,
                        timeout=timeout,
                        cwd=cwd,
                        env=env,
                    )
            except subprocess.TimeoutExpired as exc:
                raise CopilotGenerationError(
                    "coding_agent_timeout",
                    f"{spec.name} did not finish within {timeout}s.",
                    suggestions=[
                        "Ensure the agent is authenticated (e.g. `kiro-cli login`) or its "
                        "key env is set — an unauthenticated agent may block on interactive login.",
                        "Raise the budget with FLUID_FORGE_AGENT_TIMEOUT_SECONDS.",
                        "Simplify the request, or try a different agent / an API key.",
                    ],
                ) from exc
        finally:
            for path in tmp_paths:
                try:
                    os.unlink(path)
                except OSError:  # pragma: no cover — best-effort cleanup
                    pass

        reported = _reported_error(spec, stdout)
        if rc != 0 or reported is not None:
            reason = "\n".join(part for part in (reported, (stderr or "").strip()) if part)
            lowered = reason.lower()
            if any(marker in lowered for marker in spec.auth_markers):
                raise CopilotGenerationError(
                    "coding_agent_not_authenticated",
                    f"{spec.name} is installed but not authenticated.",
                    suggestions=[spec.login_hint],
                )
            outcome = f"exited with code {rc}" if rc != 0 else "reported an error"
            raise CopilotGenerationError(
                "coding_agent_failed",
                f"{spec.name} {outcome}: {_redact(reason)[:500]}",
                suggestions=[
                    f"Run `{spec.binary}` manually to confirm it works.",
                    "Or fall back to an API key / Ollama.",
                ],
            )

        envelope = _extract_envelope(spec, stdout)
        _record_agent_usage_and_cost(spec, stdout)
        return envelope

    def invoke_streaming(
        self,
        config: LlmConfig,
        system_prompt: str,
        user_prompt: str,
        *,
        extra_payload: Optional[Dict[str, Any]] = None,
    ) -> Iterator[str]:
        # Streaming is deferred: yield the blocking result as one chunk. The
        # runtime's streaming wrapper concatenates chunks, so this is
        # transparent.
        yield self.invoke_blocking(config, system_prompt, user_prompt, extra_payload=extra_payload)


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------

_PROVIDER_CACHE: Dict[str, CodingAgentProvider] = {}


def get_coding_agent_provider(name: str) -> CodingAgentProvider:
    """Resolve a :class:`CodingAgentProvider` by (possibly aliased) name."""
    canonical = _canonical_agent_name(name)
    if canonical is None:
        raise CopilotGenerationError(
            "unknown_coding_agent",
            f"Unknown coding-agent provider: {name!r}",
            suggestions=[f"Valid coding agents: {', '.join(CODING_AGENT_NAMES)}"],
        )
    cached = _PROVIDER_CACHE.get(canonical)
    if cached is None:
        cached = CodingAgentProvider(_AGENT_SPECS[canonical])
        _PROVIDER_CACHE[canonical] = cached
    return cached


__all__ = [
    "AgentSpec",
    "CODING_AGENT_NAMES",
    "CodingAgentProvider",
    "get_coding_agent_provider",
    "get_last_agent_cost_usd",
    "is_coding_agent",
]
