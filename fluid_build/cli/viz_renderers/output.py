# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Output writer — multi-format dispatcher (DOT / SVG / PNG / HTML / JSON). Extracted from ``viz_graph.py`` so the format-specific code stays self-contained.

The public entry point :func:`_write_output` is re-imported by
``viz_graph`` at top level so existing test patches that target
``fluid_build.cli.viz_graph._write_output`` still resolve.
"""

from __future__ import annotations

import logging
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple, Union

from fluid_build.cli._common import CLIError
from fluid_build.cli._logging import error, info, warn

# Reference module-level helpers via the ``_viz`` alias rather than
# importing them directly. Tests routinely
# ``patch("fluid_build.cli.viz_graph._prepare_output_directory", ...)``
# — patching binds the new value on the ``viz_graph`` module's
# namespace, which only takes effect for callers who do attribute
# access at call-time. Direct ``from … import name`` would snapshot
# the original at import time and miss every patch.


def _write_output(
    dot: str,
    config: GraphConfig,
    metrics: GraphMetrics,
    logger: logging.Logger,
) -> None:
    """Enhanced output writer with security hardening and better error handling."""
    secure_logger = ProductionLogger(logger)

    try:
        out_path = _viz._prepare_output_directory(config.output_path, config.force_overwrite)

        # Track input metrics
        metrics.dot_size = len(dot.encode("utf-8"))

        # If DOT requested or Graphviz not available, write DOT
        graphviz_available, graphviz_version = _viz._check_graphviz_installation()

        if config.format == "dot" or not graphviz_available:
            if config.format != "dot" and not graphviz_available:
                warn(
                    logger,
                    "graphviz_not_available_writing_dot",
                    out=str(out_path.with_suffix(".dot")),
                )
                out_path = out_path.with_suffix(".dot")

            # Secure file write
            from fluid_build.cli.security import write_file_secure

            write_file_secure(out_path, dot, "DOT graph file")
            metrics.output_size = _viz._get_file_size(out_path)

            if not config.quiet:
                info(
                    logger,
                    "viz_graph_output_written",
                    out=str(out_path),
                    fmt="dot",
                    size_bytes=metrics.output_size,
                )

            if config.open_when_done:
                _viz._shell_open(out_path, logger)
            return

        # Render using Graphviz with security safeguards
        fmt_map = {"svg": "svg", "png": "png", "html": "svg"}
        gv_fmt = fmt_map.get(config.format, "svg")

        # Validate format to prevent injection
        if not gv_fmt.isalnum():
            raise ValueError(f"Invalid Graphviz format: {gv_fmt}")

        # Use a secure temporary file for DOT input. The DOT body can
        # carry contract ids / column names, so create it with an
        # unpredictable name via ``mkstemp`` and immediately tighten the
        # mode to 0o600 — ``NamedTemporaryFile`` leaves it group/world
        # readable on a default umask, exposing the transient file to
        # any local user for the lifetime of the ``dot`` render.
        tmp_fd, tmp_dot_path = tempfile.mkstemp(prefix="fluid-viz-", suffix=".dot")
        try:
            os.chmod(tmp_dot_path, 0o600)
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as tmp_dot:
                tmp_dot.write(dot)
        except BaseException:
            # Don't leak the descriptor / file if setup fails.
            try:
                os.close(tmp_fd)
            except OSError:
                pass
            Path(tmp_dot_path).unlink(missing_ok=True)
            raise

        try:
            # Graphviz renders to its standard output and forge writes the file, so the
            # output is never written through a link at its name (util/own_files).
            cmd = ["dot", f"-T{gv_fmt}", tmp_dot_path]

            # Validate and sanitize custom Graphviz args
            if config.graphviz_args:
                sanitized_args = []
                for arg in config.graphviz_args:
                    # Allow only safe Graphviz options
                    if (
                        arg.startswith("-")
                        and len(arg) > 1
                        and arg[1:].replace("=", "").replace(":", "").isalnum()
                        # -o and -O name output files: forge writes the output itself.
                        and not arg.startswith(("-o", "-O"))
                    ):
                        sanitized_args.append(arg)
                    else:
                        secure_logger.log_safe(
                            "warning", f"Skipping potentially unsafe Graphviz argument: {arg}"
                        )

                if sanitized_args:
                    # Custom args go before the input file.
                    cmd = cmd[:-1] + sanitized_args + cmd[-1:]

            rendered = subprocess.run(
                cmd,
                check=True,
                capture_output=True,
                timeout=30,
                cwd=Path.cwd(),
                env={**os.environ, "PATH": os.environ.get("PATH", "")},
            ).stdout
            if not rendered:
                # Nothing on its standard output: the DOT text is written instead, below.
                raise subprocess.CalledProcessError(0, cmd, stderr=b"no output")

            if config.format == "html":
                # Wrap SVG into HTML with secure file operations
                from fluid_build.cli.security import write_file_secure

                svg_content = rendered.decode("utf-8")
                html_content = _viz._create_html_wrapper(svg_content, config, metrics)
                write_file_secure(out_path, html_content, "HTML wrapper")
            else:
                from fluid_build.util.own_files import write_bytes

                write_bytes(out_path, rendered)

            metrics.output_size = _viz._get_file_size(out_path)

            if not config.quiet:
                info(
                    logger,
                    "viz_graph_output_written",
                    out=str(out_path),
                    fmt=config.format,
                    size_bytes=metrics.output_size,
                    graphviz_version=graphviz_version,
                )

            if config.open_when_done:
                _viz._shell_open(out_path, logger)

        except subprocess.TimeoutExpired:
            error(logger, "graphviz_timeout", timeout_seconds=30)
            raise CLIError(1, "graphviz_timeout", {"timeout": 30})
        except subprocess.CalledProcessError as e:
            secure_logger.log_safe(
                "error", "Graphviz render failed", stderr=e.stderr, returncode=e.returncode
            )
            # Fallback: write DOT file
            from fluid_build.cli.security import write_file_secure

            dot_path = out_path.with_suffix(".dot")
            write_file_secure(dot_path, dot, "fallback DOT file")
            warn(logger, "falling_back_to_dot_output", out=str(dot_path))
            if config.open_when_done:
                _viz._shell_open(dot_path, logger)
        finally:
            # Clean up temporary file securely
            try:
                temp_path = Path(tmp_dot_path)
                if temp_path.exists():
                    temp_path.unlink()
            except Exception:
                pass

    except Exception as e:
        secure_logger.log_safe(
            "error", "Output write failed", error=str(e), output_path=config.output_path
        )
        raise CLIError(1, "output_write_failed", {"error": str(e), "path": config.output_path})


# Imported last, not first: ``viz_graph`` re-exports this module's writers
# when it loads, so importing it before they exist made
# ``import fluid_build.cli.viz_renderers.output`` fail when run first
# (circular import). ``_viz`` and the names below are only read at call time.
from fluid_build.cli import viz_graph as _viz  # noqa: E402
from fluid_build.cli.viz_graph import (  # noqa: E402
    GraphConfig,
    GraphMetrics,
    ProductionLogger,
)
