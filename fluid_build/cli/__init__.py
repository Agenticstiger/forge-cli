# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

# fluid_build/cli/__init__.py
from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from typing import Any, List, Optional

from fluid_build._errors import spell
from fluid_build.cli.console import cprint, cprint_literal, info, warning
from fluid_build.cli.console import error as console_error
from fluid_build.cli.forge_banner import compact_next_line

# Import the leaf module directly (not via ``fluid_build.observability``) so
# we don't trigger the package's full ``__init__`` here. The package init
# loads ``observability.reporter`` which pulls in ``build_runners`` →
# ``build_runners.base`` → ``cli._common`` → re-enters this module before
# ``install_secret_redacting_filter`` is bound. ``secret_redactor`` itself
# is a stdlib-only leaf (``logging``/``re``/``traceback``) and has no
# transitive deps back into this package.
from fluid_build.observability.secret_redactor import (
    install_secret_redacting_filter,
    redact_secret_text,
    register_secrets_from_environ,
)

from ._common import CLIError
from ._errors import FluidUserError as _FluidUserError
from .bootstrap import register_core_commands  # your aggregator that wires subcommands
from .core import CLIContext, FluidCLIError
from .help_formatter import RICH_AVAILABLE as HELP_RICH_AVAILABLE
from .help_formatter import print_command_help, print_first_run_help, print_main_help
from .performance import (
    MemoryMonitor,
    get_performance_stats,
    optimize_startup,
    profile_command,
    run_health_checks,
)
from .security import ProductionLogger, SecurityContext, set_security_context

# Import provider errors for structured catch in main()
try:
    from ..providers.base import ProviderError, ProviderInternalError
except ImportError:
    ProviderError = ProviderInternalError = None

LOG = logging.getLogger("fluid.cli")
DEFAULT_REGION = os.getenv("FLUID_REGION", "europe-west3")


class ProductionCLI:
    """Production-ready CLI with enhanced features and monitoring"""

    def __init__(self):
        self.start_time = time.time()
        self.memory_monitor = MemoryMonitor()
        self.logger = None

    def setup_production_environment(self) -> None:
        """Setup production environment optimizations"""
        # Apply startup optimizations
        optimize_startup()

        # Start memory monitoring
        self.memory_monitor.start_monitoring()

        # Setup enhanced security context
        security_context = SecurityContext()
        # Allow common data file extensions in production
        security_context.allowed_extensions.update(
            {".log", ".csv", ".parquet", ".avro", ".orc", ".feather"}
        )
        set_security_context(security_context)


class _LazyVersionAction(argparse._VersionAction):
    """``--version`` whose text is built when the flag is used.

    The text carries the roadmap's "next:" line, read from the bundled
    ``copilot/roadmap.md``; computing it in ``build_parser`` put the copilot
    package and a file read on every ``fluid`` start.
    """

    def __call__(self, parser: Any, namespace: Any, values: Any, option_string: Any = None) -> None:
        from fluid_build import __version__ as _ver

        version_text = f"FLUID Forge CLI v{_ver}"
        next_line = compact_next_line()
        if next_line:
            version_text = f"{version_text}\n{next_line}"
        self.version = version_text
        super().__call__(parser, namespace, values, option_string)


def build_parser(argv: Optional[List[str]] = None) -> argparse.ArgumentParser:
    """Enhanced CLI parser with production features and comprehensive help.

    ``argv=None`` (the default) builds the FULL tree: every command's real
    subparser. That is what tests, ``fluid describe``, ``scripts/`` and the docs
    drift gate enumerate. Passing the argv about to be parsed (``main`` does)
    builds the LAZY tree instead: every command is listed (name + help) but only
    the invoked one is imported and registered for real -- see
    ``cli/bootstrap.py::register_core_commands``.
    """
    p = argparse.ArgumentParser(
        prog="fluid",
        description="""
FLUID Forge CLI — The Declarative Data Product Control Plane

Build, validate, and deploy data products from a single YAML contract
with enterprise-grade governance, multi-cloud portability, and AI-native
policy enforcement.

🚀 Quick Start:
  fluid init --template hello-world      # Scaffold a new project
  fluid validate contract.fluid.yaml     # Check schema & dependencies
  fluid plan contract.fluid.yaml         # Preview the execution plan
  fluid apply contract.fluid.yaml --yes  # Deploy it

Use 'fluid <command> --help' for detailed help on individual commands.
        """.strip(),
        epilog="""
Common Commands:
  fluid validate <contract.yaml>              # Validate contract schema
  fluid plan <contract.yaml>                  # Generate execution plan
  fluid apply <contract.yaml> --yes           # Execute data product build
  fluid graph <contract.yaml> --out graph.dot # Generate lineage graph
  fluid doctor                                # Run self-diagnostic checks
  fluid forge --template customer360          # AI-powered project scaffold

Templates (fluid init --template <name>):
  hello-world             # Minimal starter
  customer-360            # Multi-source analytics
  incremental-processing  # Append/merge patterns
  policy-examples         # RBAC and AI agent governance

Environment Variables:
  FLUID_LOG_LEVEL    - Logging level (DEBUG, INFO, WARNING, ERROR)
  FLUID_LOG_FILE     - Write logs to file
  FLUID_PROVIDER     - Default infrastructure provider
  FLUID_PROJECT      - Cloud project/account identifier
  FLUID_REGION       - Cloud region/location

For more information, visit: https://github.com/Agenticstiger/forge-cli
        """,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        # Before Python 3.12 argparse checks every option on the line against this parser first,
        # a command's own too: with abbreviations, ``fluid preview create --pr 7`` was "ambiguous"
        # here (--provider, --project, --profile) and never reached the command.
        allow_abbrev=False,
    )

    # Global options with enhanced help
    p.add_argument(
        "--log-level",
        default=os.getenv("FLUID_LOG_LEVEL", "INFO"),
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Set logging level (env: FLUID_LOG_LEVEL)",
    )
    p.add_argument(
        "--log-file",
        default=os.getenv("FLUID_LOG_FILE"),
        help="Write logs to file (env: FLUID_LOG_FILE)",
    )
    p.add_argument(
        "--provider",
        # Deliberately NO argparse ``choices``. The provider set is a registry
        # (built-ins + ``fluid_build.providers`` entry-point plugins), and the
        # hardcoded enum disagreed with it in both directions: it rejected
        # ``redshift`` and ``datamesh_manager`` (then registered; since retired,
        # see ``RETIRED_PROVIDERS``), and accepted ``azure``, which is not
        # registered at all — and a pip-installed provider plugin could never be
        # passed. Enumerating the
        # registry here is not an option: discovery imports every provider
        # module, and ``build_parser()`` is the ``fluid --help`` cold path.
        # The value is validated against the live registry in
        # :func:`_validate_global_args`, after the parse.
        default=os.getenv("FLUID_PROVIDER"),
        help="Infrastructure provider (env: FLUID_PROVIDER; see `fluid providers`)",
    )
    # Kept beside the option: `fluid export` asks whether the project was typed, and a typed one
    # may have the same text. argparse hands this very object on when nothing was.
    project_default = os.getenv("FLUID_PROJECT")
    p.set_defaults(project_default=project_default)
    p.add_argument(
        "--project",
        default=project_default,
        help="Cloud project/account identifier (env: FLUID_PROJECT)",
    )
    p.add_argument(
        "--region",
        default=DEFAULT_REGION,
        help=f"Cloud region/location (env: FLUID_REGION, default: {DEFAULT_REGION})",
    )
    p.add_argument("--config-dir", help="Custom configuration directory (default: ~/.fluid)")
    p.add_argument("--no-color", action="store_true", help="Disable colored output")
    p.add_argument("--version", action=_LazyVersionAction, version="")

    # Production and monitoring options
    prod_group = p.add_argument_group("Production & Monitoring")
    prod_group.add_argument(
        "--profile", action="store_true", help="Enable performance profiling for commands"
    )
    prod_group.add_argument(
        "--health-check", action="store_true", help="Run operational health checks and exit"
    )
    prod_group.add_argument(
        "--stats", action="store_true", help="Show performance statistics and exit"
    )
    prod_group.add_argument(
        "--safe-mode", action="store_true", help="Enable enhanced security validations"
    )
    prod_group.add_argument(
        "--debug", action="store_true", help="Enable debug mode with detailed logging"
    )

    sp = p.add_subparsers(
        dest="cmd",
        title="Available Commands",
        description="Use 'fluid <command> --help' for command-specific help",
        metavar="COMMAND",
    )
    register_core_commands(sp, argv)  # lazy when argv is given, else every command

    # UX hardening — wire shell tab completion via argcomplete when
    # available. Soft-import: a missing argcomplete dep silently
    # disables completion rather than failing the whole CLI. Users
    # opt in by running ``eval "$(register-python-argcomplete fluid)"``
    # in their shell rc per the README. Zero overhead when not in
    # completion mode.
    # ``autocomplete`` is a no-op unless the shell set ``_ARGCOMPLETE``, so the
    # import is skipped outside completion.
    if "_ARGCOMPLETE" in os.environ:
        try:
            import argcomplete

            argcomplete.autocomplete(p)
        except ImportError:
            # argcomplete is optional: without it, tab completion stays off.
            pass

    return p


def _ensure_fluid_home() -> None:
    """Create ``~/.fluid`` (best effort), as every run did before commands were lazy."""
    from pathlib import Path as _Path

    try:
        (_Path.home() / ".fluid").mkdir(exist_ok=True)
    except (OSError, RuntimeError):
        # No writable or resolvable HOME: the first-run checks see it missing, as before.
        pass


def _force_utf8_streams() -> None:
    """Ensure stdout/stderr can encode the CLI's Unicode output.

    Windows defaults non-TTY stdout/stderr to cp1252. The help banner and most
    command output use emoji, box-drawing, and pointer characters that cp1252
    cannot encode, so the very first ``print()`` raised ``UnicodeEncodeError``
    ('charmap' codec) before argparse even ran — every ``fluid`` command failed
    on startup when output was piped/captured (the original Windows-CI crash).

    ``TextIOWrapper.reconfigure`` is the standard fix (PEP 528); ``errors=
    "replace"`` degrades any stray unencodable char to U+FFFD rather than
    crashing. Surgical + safe:

    - Only streams that are NOT already UTF-8 are touched, so POSIX (already
      UTF-8) is a complete no-op — no change to its encoding or errors mode.
    - Streams a test harness / pipe wrapper swapped in may lack
      ``reconfigure`` (skipped) or refuse it (caught); the encoding fix must
      never be what aborts the CLI.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        current = (getattr(stream, "encoding", None) or "").lower().replace("-", "")
        if current.startswith("utf8"):
            continue  # already UTF-8 — leave its encoding and errors mode alone
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            # Detached buffer / non-reconfigurable stream — not worth crashing over.
            pass


def _render_missing_optional(e: Any, args: argparse.Namespace, context: Any, cli: Any) -> int:
    """Print an optional-dependency hint (message + stable slug) and return exit 1."""
    from fluid_build._console import _redact_error_str, _redact_str, literal_text
    from fluid_build._error_catalog import slug_for

    slug = slug_for(e.event)
    cli.logger.log_safe(
        "error",
        "CLI optional dependency missing",
        extra={
            "cmd": getattr(args, "cmd", None),
            "event": e.event,
            "error_slug": slug,
            "module": e.module,
            "extra": e.extra,
            "exit_code": e.exit_code,
        },
    )
    import contextlib

    # ``fluid forge --agent``: stdout carries the JSON-Lines events only, so the
    # remedy goes to stderr with the rest of the run's human output.
    agent = getattr(args, "agent", False)
    with contextlib.redirect_stdout(sys.stderr) if agent else contextlib.nullcontext():
        context.console.print(literal_text(_redact_error_str(f"❌ {e}"), "red"))
        context.console.print(literal_text(f"[{slug}]", "dim"))
    return int(e.exit_code)


#: The fields of an error whose text a command prints.
_PRINTED = ("message", "context", "suggestions", "what", "where", "why", "fix", "extras")


def _as_written(value: Any) -> Any:
    """``value``, which a command is about to print, with the places of the 0.8 contract that it
    read as the file has them (``_written_places.said``). The module is there once a command has
    read such a contract, so ``fluid --help`` never imports it."""
    written = sys.modules.get("fluid_build._written_places")
    return value if written is None else written.said(value)


def _say_as_written(error: BaseException) -> None:
    """:func:`_as_written` of each field of ``error`` that is printed, in place."""
    for name in _PRINTED:
        if hasattr(error, name):
            setattr(error, name, _as_written(getattr(error, name)))


def main(argv: Optional[List[str]] = None) -> int:
    """Enhanced main entry point with production features and comprehensive error handling"""
    # First, before anything can start a subprocess: read the store token
    # `fluid ship` handed this stage from its pipe (and take the variables
    # naming it out of the environment), so no child of this process (tofu,
    # dbt, a project's build step) can reach it.
    from fluid_build.secrets._ship_token import take as take_ship_token

    take_ship_token()
    # Must run before ANY output: the banner below is Unicode-heavy and would
    # crash on a cp1252 console otherwise (xsdOYJ6E).
    _force_utf8_streams()
    # Project dotenv files reach this process only through
    # credentials.dotenv_store, which drops the names a project file may not
    # set. dbt (which loads the nearest .env when it starts) and litellm
    # (which loads one when it is imported, found from its install directory,
    # so a virtualenv inside the project finds the project's) would read them
    # again without that filter. An operator who exported the switch keeps it;
    # the project's own code (a python build step) does not get FLUID's.
    from fluid_build.credentials.dotenv_store import switch_off_dotenv_loading

    switch_off_dotenv_loading()
    cli = ProductionCLI()
    if "fluid_build._written_places" in sys.modules:  # a new command: no contract is read yet
        sys.modules["fluid_build._written_places"].forget()

    try:
        # Setup production environment first
        cli.setup_production_environment()

        if argv is None:
            argv = sys.argv[1:]
        # Lazy tree: only the invoked command's module is imported. Shell
        # completion needs every command's options, so it gets the full tree.
        parser = build_parser(None if "_ARGCOMPLETE" in os.environ else argv)
        # ~/.fluid used to be created on every run by the forge registries the
        # eager tree imported. The first-run check below and `fluid init` read
        # its existence, so it is created here, keeping their behaviour.
        _ensure_fluid_home()

        # Intercept help requests for beautiful Rich-formatted output

        if not argv or argv[0] in ("-h", "--help", "help"):
            if HELP_RICH_AVAILABLE:
                # First-run? Show compact onboarding instead of the full wall of commands
                from pathlib import Path as _Path

                if not (_Path.home() / ".fluid").exists():
                    print_first_run_help(parser)
                else:
                    print_main_help(parser)
                return 0
            else:
                parser.print_help()
                return 0

        # Per-command help intercept:  fluid <cmd> --help / -h
        #
        # Only fires for top-level command help (exactly two tokens like
        # ``fluid forge --help``). Deeper chains such as ``fluid forge
        # data-model --help`` or ``fluid forge data-model from-intent
        # --help`` must fall through to argparse so the subparser emits
        # its own help — otherwise users can never see the data-model
        # subcommand flags.
        _help_flags = {"-h", "--help"}
        if (
            HELP_RICH_AVAILABLE
            and len(argv) == 2
            and argv[1] in _help_flags
            and argv[0] not in _help_flags
        ):
            cmd_name = argv[0]
            print_command_help(parser, cmd_name)
            return 0

        args = parser.parse_args(argv)
        if getattr(args, "_lazy_stub", False):
            # Safety net: the argv peek missed the command, so its parser was a
            # stub. Parse again with that command's real parser.
            args = build_parser([args.cmd]).parse_args(argv)

        # Handle special production commands first
        if getattr(args, "health_check", False):
            return cli._handle_health_check()

        if getattr(args, "stats", False):
            return cli._handle_performance_stats()

        # Setup enhanced logging
        cli.logger = _setup_enhanced_logging(
            args.log_level,
            args.log_file,
            getattr(args, "no_color", False),
            getattr(args, "debug", False),
        )

        # Validate global arguments. An unknown `--provider` is fatal (exit 2 —
        # argparse's own invalid-choice code), preserving the strictness the
        # hardcoded `choices` list had; the check just consults the live
        # registry instead of a stale literal.
        #
        # Discovery imports every provider module, so it runs ONLY when a
        # provider was actually requested — `fluid <anything>` without
        # `--provider` / `FLUID_PROVIDER` keeps its current startup cost
        # (tests/perf/test_startup_budget.py).
        requested_provider = _infrastructure_provider(args)
        # A retired name needs no discovery: the answer is the same whatever the
        # registry holds, and a registry that failed to load must not hide it.
        from fluid_build.providers import retired_provider_hint

        retired = bool(requested_provider) and retired_provider_hint(requested_provider) is not None
        known_providers = (
            _known_provider_names()
            if requested_provider and requested_provider != _PROVIDER_AUTO and not retired
            else []
        )
        if known_providers and (
            getattr(args, "generate_sub", None) == "iac"
            or getattr(args, "cmd", None) in _IAC_PROVIDER_COMMANDS
        ):
            # `--provider` names an IaC cloud, not only a provider, for the commands that
            # run the OpenTofu engine (kafka and confluent have an IaC plugin and no
            # provider): accept both sets.
            from fluid_build.iac.registry import known_iac_platforms

            known_providers = sorted({*known_providers, *known_iac_platforms()})
        _validate_global_args(args, cli.logger, known_providers=known_providers)
        if retired:
            return 2
        if requested_provider and known_providers and requested_provider not in known_providers:
            return 2

        # Create CLI context
        context = CLIContext()

        # Store additional context information for commands
        context.safe_mode = getattr(args, "safe_mode", False)
        context.debug = getattr(args, "debug", False)
        context.quiet = getattr(args, "quiet", False)

        # Enhanced startup logging (only show in debug mode or if explicitly requested)
        if getattr(args, "debug", False) or os.getenv("FLUID_LOG_LEVEL", "").upper() == "DEBUG":
            cli.logger.log_safe(
                "info",
                "CLI starting",
                extra={
                    "cmd": getattr(args, "cmd", None),
                    "provider": getattr(args, "provider", None),
                    "project": getattr(args, "project", None),
                    "region": getattr(args, "region", None),
                    "log_level": args.log_level,
                    "safe_mode": getattr(args, "safe_mode", False),
                },
            )

        try:
            # Execute command with optional profiling
            profiling_enabled = getattr(args, "profile", False)

            if profiling_enabled and hasattr(args, "cmd") and args.cmd:
                with profile_command(args.cmd):
                    result = cli._execute_command(args)
            else:
                result = cli._execute_command(args)

            # Log final performance stats if requested
            if profiling_enabled or getattr(args, "debug", False):
                total_time = time.time() - cli.start_time
                memory_stats = cli.memory_monitor.get_stats() or {}
                peak_memory = memory_stats.get("peak_mb", 0) or 0

                cli.logger.log_safe(
                    "info",
                    "Command completed",
                    extra={
                        "cmd": getattr(args, "cmd", None),
                        "total_time": f"{total_time:.3f}s",
                        "peak_memory": f"{peak_memory:.1f}MB",
                        "exit_code": result,
                    },
                )

            return int(result or 0)

        except FluidCLIError as e:
            # Handle known CLI errors with enhanced formatting
            _say_as_written(e)
            e.format_for_user(context.console)
            cli.logger.log_safe(
                "error",
                "CLI command error",
                extra={
                    "cmd": getattr(args, "cmd", None),
                    "event": e.event,
                    "error_slug": getattr(e, "error_slug", None),
                    "exit_code": e.exit_code,
                },
            )
            return e.exit_code

        except _FluidUserError as e:
            # Typed-error catalog ([cli/_errors.py](fluid_build/cli/_errors.py)).
            # Prefer JSON when callers pipe to tooling (--json on the
            # active subcommand); otherwise render the rich five-field
            # panel to stderr. Exit code 1 = user error per the catalog
            # contract (0/1/2/3/4 in CHANGELOG).
            _say_as_written(e)
            if getattr(args, "json", False):
                sys.stdout.write(e.as_json() + "\n")
            else:
                sys.stderr.write(e.render(color=not getattr(args, "no_color", False)))
            cli.logger.log_safe(
                "error",
                "CLI typed user error",
                extra={
                    "cmd": getattr(args, "cmd", None),
                    "code": e.code,
                    "what": spell(e.what),
                },
            )
            return 1

        except CLIError as e:
            # Handle lightweight CLI errors from command modules. Render the
            # same surface as FluidCLIError (stable slug tag + catalog-driven
            # suggestions + docs link) so users get actionable guidance no
            # matter which error class a command raised.
            _say_as_written(e)
            slug = getattr(e, "error_slug", None)
            cli.logger.log_safe(
                "error",
                "CLI command error",
                extra={
                    "cmd": getattr(args, "cmd", None),
                    "event": e.event,
                    "error_slug": slug,
                    "exit_code": e.exit_code,
                },
            )
            # The message, context values and suggestions are data, not markup:
            # Rich reads a lowercase ``[word]`` as a style tag and drops it, so
            # ``exposes[orders] names Iceberg catalog ...`` printed as ``exposes
            # names ...`` and ``pip install 'pkg[gcp]'`` lost its extra. A ``Text``
            # styles the label and keeps the value literal; ``rich.markup.escape``
            # would not do, as it doubles a trailing backslash (``C:\work\``).
            # soft_wrap on a context value: a remediation is a command, and Rich's
            # word-wrap puts a real newline inside it, so pasting a printed
            # ``tofu state rm <address>`` line runs it without its address.
            from rich.text import Text

            from fluid_build._console import _redact_error_str, _redact_str, literal_text

            message = literal_text(_redact_error_str(f"❌ {e.message}"), "red")
            if slug:
                message.append(f"  [{slug}]", style="dim")
            context.console.print(message)
            if e.context:
                for key, value in e.context.items():
                    # Provider text (a tofu diagnostic's detail) lands here: redacted
                    # and with control characters spelled out, as the handlers below.
                    context.console.print(
                        Text.assemble(
                            "  ",
                            (f"{key}:", "dim"),
                            literal_text(
                                _redact_str(redact_secret_text(f" {value}", short_values=False))
                            ),
                        ),
                        soft_wrap=True,
                    )
            suggestions = getattr(e, "suggestions", None) or []
            if suggestions:
                context.console.print("\n[yellow]💡 Suggestions:[/yellow]")
                for suggestion in suggestions:
                    context.console.print(
                        literal_text(
                            _redact_str(redact_secret_text(f"  • {suggestion}", short_values=False))
                        )
                    )
            docs_url = getattr(e, "docs_url", None)
            if docs_url:
                # soft_wrap: a docs link is a URL, and Rich word-wraps at the terminal
                # width, which puts a real newline INSIDE it. `_console.cprint_json`
                # already exists for exactly this reason ("for prose that is what you
                # want; for a serialized document it is a correctness bug"), and a URL
                # is the same category. The dead `forge.fluid.dev/ref/...` links this
                # replaced were short enough to fit in 80 columns; the real ones are
                # not, so fixing the destination without this would trade a link that
                # went nowhere for a link you cannot click.
                context.console.print(
                    f"\n[cyan]📖 Documentation: {docs_url}[/cyan]", soft_wrap=True
                )
            return e.exit_code

        except KeyboardInterrupt:
            context.console.print("\n[yellow]⚠️ Operation cancelled by user[/yellow]")
            cli.logger.log_safe(
                "info", "CLI interrupted by user", extra={"cmd": getattr(args, "cmd", None)}
            )
            # 128 + SIGINT: `fluid ship`, CI and schedulers tell a cancelled command, which
            # may have changed its target, from one that failed.
            return 130

        except SystemExit as e:
            # Handle explicit sys.exit() calls
            cli.logger.log_safe(
                "info", "CLI system exit", extra={"cmd": getattr(args, "cmd", None), "code": e.code}
            )
            raise

        except Exception as e:  # noqa: BLE001
            # An optional package is absent (``fluid_build._optional``). Checked
            # here rather than as its own ``except`` clause so the module is only
            # imported on the failure path: ``fluid --help`` stays at its budget.
            # ``str(e)`` is the whole remedy (``<feature> needs <pkg> ... pip
            # install the extra``): print it and exit 1, no traceback.
            from fluid_build._optional import MissingOptionalDependency

            if isinstance(e, MissingOptionalDependency):
                return _render_missing_optional(e, args, context, cli)

            # The exception text is data, not markup, as in the CLIError branch
            # above. Parsed as markup, an error quoting ``[/]`` raised
            # ``MarkupError`` from this handler, and the outer fallback then
            # died on the same text with a traceback. It is redacted too: that
            # crash used to keep a secret beside a ``[/]`` off the screen.
            from fluid_build._console import _redact_error_str, _redact_str, literal_text

            # Structured catch for provider errors (before generic Exception)
            if ProviderError is not None and isinstance(e, ProviderError):
                said = _as_written(str(e))
                context.console.print(
                    literal_text(_redact_error_str(f"❌ Provider error: {said}"), "red")
                )
                cli.logger.log_safe(
                    "error",
                    "Provider error",
                    extra={
                        "cmd": getattr(args, "cmd", None),
                        "error": said,
                        "type": type(e).__name__,
                    },
                )
                context.console.print(
                    "\n[yellow]💡 Check provider configuration and credentials.[/yellow]"
                )
                context.console.print(
                    "[yellow]Run 'fluid doctor' for diagnostics or 'fluid providers' to list available providers.[/yellow]"
                )
                return 1

            # Handle unexpected errors with enhanced context
            said = _as_written(str(e))
            context.console.print(
                literal_text(_redact_error_str(f"❌ Unexpected error: {said}"), "red")
            )
            cli.logger.log_safe(
                "error",
                "CLI unhandled exception",
                extra={
                    "cmd": getattr(args, "cmd", "unknown"),
                    "error": said,
                    "type": type(e).__name__,
                },
            )

            # Show debug traceback if enabled
            if getattr(args, "debug", False):
                import traceback

                context.console.print("\n[red]Debug traceback:[/red]")
                trace = _as_written(traceback.format_exc())
                context.console.print(literal_text(_redact_error_str(trace)))

            # Provide helpful guidance
            context.console.print("\n[yellow]💡 This appears to be an unexpected error.[/yellow]")
            context.console.print("[yellow]Use --debug for more details or check logs.[/yellow]")

            return 2

    except Exception as e:
        # Ultimate fallback for parser errors, etc.
        console_error(f"CLI initialization failed: {e}")
        return 2


# Add production CLI methods to the class
def _handle_health_check(self) -> int:
    """Handle health check command"""
    results = run_health_checks()

    cprint("=== Operational Health Check ===")
    for check_name, check_result in results["checks"].items():
        status = check_result["status"].upper()
        error = f" ({check_result.get('error', '')})" if check_result.get("error") else ""
        cprint_literal(f"{check_name}: {status}{error}")

    overall = "HEALTHY" if results["overall_healthy"] else "UNHEALTHY"
    cprint(f"\nOverall Status: {overall}")

    return 0 if results["overall_healthy"] else 1


def _handle_performance_stats(self) -> int:
    """Handle performance stats command"""
    stats = get_performance_stats()

    cprint("=== Performance Statistics ===")
    startup_stats = stats.get("startup_stats", {})
    cache_stats = stats.get("cache_stats", {})
    memory_stats = stats.get("memory_stats", {})

    cprint(f"Startup Time: {startup_stats.get('startup_time', 0):.3f}s")
    cprint(f"Cache Hit Ratio: {cache_stats.get('hit_ratio', 0):.2%}")
    cprint(f"Cache Size: {cache_stats.get('size', 0)} items")
    if memory_stats:
        cprint(f"Memory Growth: {memory_stats.get('growth_mb', 0):.1f}MB")

    return 0


def _execute_command(self, args: argparse.Namespace) -> int:
    """Execute the specified command"""
    if hasattr(args, "func"):
        return args.func(args, self.logger.logger if self.logger else LOG)
    else:
        if self.logger:
            self.logger.log_safe("error", "No command function found")
        else:
            LOG.error("No command function found")
        return 2


# Attach methods to ProductionCLI class
ProductionCLI._handle_health_check = _handle_health_check
ProductionCLI._handle_performance_stats = _handle_performance_stats
ProductionCLI._execute_command = _execute_command


def _setup_enhanced_logging(
    level: str, log_file: Optional[str], no_color: bool = False, debug: bool = False
) -> ProductionLogger:
    """Enhanced logging setup with production security features"""
    numeric = getattr(logging, str(level).upper(), logging.INFO)

    # Override level for debug mode
    if debug:
        numeric = logging.DEBUG

    # Create formatter based on output type
    if log_file:
        # Structured logging for files
        formatter = logging.Formatter(
            '{"time":"%(asctime)s","level":"%(levelname)s","name":"%(name)s","message":"%(message)s"}'
        )
    else:
        # Human-readable for console
        if no_color:
            formatter = logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
        else:
            # Simple format for console
            formatter = logging.Formatter("%(message)s")

    # Setup root logger — clear any pre-existing handlers (from a prior CLI
    # invocation in the same interpreter or from ``logging.basicConfig``
    # side-effects elsewhere) so the CLI always owns the output pipeline.
    root_logger = logging.getLogger()
    for existing_handler in list(root_logger.handlers):
        root_logger.removeHandler(existing_handler)
    root_logger.setLevel(numeric)

    # Console handler — send to stderr so stdout stays clean for command output
    console_handler = logging.StreamHandler(sys.stderr)
    console_handler.setLevel(numeric)
    console_handler.setFormatter(formatter)
    # A warning already printed to the console (``fluid_console_shown``) stays in
    # the log file but is not echoed here a second time.
    console_handler.addFilter(lambda record: not getattr(record, "fluid_console_shown", False))
    root_logger.addHandler(console_handler)

    # File handler if specified
    if log_file:
        try:
            file_handler = logging.FileHandler(log_file)
            file_handler.setLevel(numeric)
            file_handler.setFormatter(
                logging.Formatter(
                    '{"time":"%(asctime)s","level":"%(levelname)s","name":"%(name)s","message":"%(message)s"}'
                )
            )
            root_logger.addHandler(file_handler)
        except Exception as e:
            LOG.warning(f"Failed to setup file logging: {e}")

    from ._logging import leave_libraries_out, wire_log_wanted

    leave_libraries_out(root_logger)
    install_secret_redacting_filter(root_logger)
    # Hand the redactor the literal value of every credential-named env var, so
    # it masks them by exact match instead of by pattern. This is the layer that
    # makes a password containing ``;`` ``,`` ``}`` ``]`` ``"`` or a space
    # redactable at all — an assignment pattern must guess where the value ends
    # and truncates at the first such character, emitting the tail verbatim. The
    # values never leave the process; the registry is in-memory only.
    register_secrets_from_environ()

    if wire_log_wanted():
        sys.stderr.write(
            "FLUID_LOG_WIRE is set: this log shows what the clients send and receive. "
            "It can hold logins. Do not pass it on.\n"
        )
    # litellm prints through a handler of its own, which the filter above does not see.
    for name in ("LiteLLM", "LiteLLM Router", "LiteLLM Proxy"):
        logging.getLogger(name).setLevel(logging.NOTSET if wire_log_wanted() else logging.WARNING)

    # Return production logger wrapper
    return ProductionLogger(LOG)


#: ``fluid generate iac --provider`` defaults to this sentinel, meaning
#: "detect the cloud from the contract's bindings" (``generate_iac
#: ._resolve_provider``). It is never a registry entry, so the registry check
#: below must not reject it — that default lands on the SAME ``args.provider``
#: the global flag populates.
_PROVIDER_AUTO = "auto"

#: Commands whose ``--provider`` may name an IaC cloud that has a plugin and no provider
#: (``kafka``, ``confluent``): they resolve it through ``generate_iac._resolve_provider``.
_IAC_PROVIDER_COMMANDS = frozenset({"apply", "plan", "diff", "verify"})

#: Commands whose ``provider`` is a list of their own and no infrastructure provider:
#: ``fluid auth login azure`` signs in to a cloud forge has no provider for.
_OWN_PROVIDER_COMMANDS = frozenset({"auth"})


def _infrastructure_provider(args: argparse.Namespace) -> Optional[str]:
    """The infrastructure provider the command line or ``FLUID_PROVIDER`` names."""
    if getattr(args, "cmd", None) in _OWN_PROVIDER_COMMANDS:
        return None
    return getattr(args, "provider", None)


def _known_provider_names() -> List[str]:
    """Sorted names from the live provider registry, or ``[]`` if unavailable.

    The same set ``fluid providers`` prints. Fails open (empty list ⇒ no
    complaint) so a discovery problem can never block a run — the provider
    resolution downstream reports its own, more specific error.
    """
    try:
        from fluid_build import providers as registry

        return registry.registered_provider_names()
    except Exception:  # noqa: BLE001 - advisory check; never crash the CLI
        return []


def _validate_global_args(
    args: argparse.Namespace,
    logger: Optional[ProductionLogger] = None,
    *,
    known_providers: Optional[List[str]] = None,
) -> None:
    """Enhanced validation of global arguments with security considerations"""
    issues = []
    warnings = []

    # Provider validation
    if _infrastructure_provider(args):
        # Registry-driven, post-parse: `--provider` carries no argparse
        # `choices` because the provider set is pluggable and enumerating it
        # would drag provider discovery onto the `--help` path. Checking it
        # here means the accepted values are exactly what `fluid providers`
        # lists, plugins included.
        from fluid_build.providers import retired_provider_hint

        retired_hint = retired_provider_hint(args.provider)
        known = (
            []
            if retired_hint
            else (_known_provider_names() if known_providers is None else known_providers)
        )
        if retired_hint:
            issues.append(retired_hint)
        elif known and args.provider not in known and args.provider != _PROVIDER_AUTO:
            issues.append(
                f"Unknown provider '{args.provider}' — installed providers: "
                f"{', '.join(known)} (see `fluid providers`)"
            )

        # Only GCP requires an explicit --project; AWS resolves account from STS/env
        if args.provider == "gcp" and not getattr(args, "project", None):
            issues.append(f"Provider '{args.provider}' requires --project to be specified")

        # Security check for local provider in production (only show in debug mode)
        if args.provider == "local" and not getattr(args, "debug", False):
            # Only show this warning in debug mode or if explicitly requested
            if getattr(args, "debug", False) or os.getenv("FLUID_LOG_LEVEL", "").upper() == "DEBUG":
                warnings.append(
                    "Local provider detected - ensure this is intended for production use"
                )

    # Environment variable guidance (only show in debug mode)
    if not os.getenv("FLUID_PROVIDER") and not getattr(args, "provider", None):
        # Only show this tip in debug mode to reduce noise
        if getattr(args, "debug", False) or os.getenv("FLUID_LOG_LEVEL", "").upper() == "DEBUG":
            warnings.append(
                "💡 Tip: Set FLUID_PROVIDER environment variable to avoid specifying --provider each time"
            )

    # Security mode recommendations
    if not getattr(args, "safe_mode", False) and os.getenv("PRODUCTION"):
        warnings.append("💡 Consider using --safe-mode in production environments")

    # Log issues and warnings
    if logger:
        for issue in issues:
            logger.log_safe("error", f"⚠️ {issue}")
        for warning in warnings:
            logger.log_safe("info", warning)
    else:
        for issue in issues:
            LOG.error(f"⚠️ {issue}")
        for warning in warnings:
            LOG.info(warning)
