# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What a failed tofu test reports, and when a provider failure may become a skip."""

from __future__ import annotations

import os
import re

import pytest

#: Set to 1 by a CI lane whose providers come from a mirror and not from the registry.
MIRROR_VARIABLE = "FLUID_TEST_PROVIDER_MIRROR"


def tofu_output(error: BaseException) -> str:
    """What tofu printed, kept in the context of forge's ``opentofu_*`` errors. Their text is
    the event name alone, so a traceback does not show it."""
    if not str(getattr(error, "event", "")).startswith("opentofu_"):
        return ""
    return str(getattr(error, "context", {}).get("error") or "")


def registry_outage_may_skip() -> bool:
    """A laptop or a lane on the registry skips on an outage. A lane on the mirror does not
    ask the registry, so a provider it cannot get is a gap in the mirror and fails."""
    return os.environ.get(MIRROR_VARIABLE) != "1"


#: How ``tofu init`` begins an error about getting a provider (OpenTofu 1.12 and 1.13).
_PROVIDER_STEP = re.compile(
    r"failed to (?:query available provider packages|resolve provider packages|install provider)\b"
)
#: Why it could not: the registry did not answer, or answered that it is down. A version that does
#: not exist, a provider nobody has and a checksum that differs begin alike and are none of these.
_NOT_REACHED = re.compile(
    r"could not connect to |failed to request discovery document|request failed after "
    r"|failed to retrieve (?:authentication checksums|cryptographic signature) for provider"
    r"|context deadline exceeded|client\.timeout exceeded|i/o timeout|tls handshake timeout"
    r"|no such host|connection reset|connection refused|unexpected eof"
    r"|\b50[234] (?:bad gateway|service unavailable|gateway time-?out)"
)
_ERROR = re.compile(r"^[\s│]*Error: ", re.MULTILINE)


def is_registry_outage(printed: str) -> bool:
    """Whether ``printed``, by a ``tofu init`` that failed, says that the registry could not be
    reached, and nothing else. With one other error in it the answer is no."""
    errors = [
        " ".join(text.replace("│", " ").split()).lower() for text in _ERROR.split(printed or "")[1:]
    ]
    return bool(errors) and all(
        _PROVIDER_STEP.match(text) and _NOT_REACHED.search(text) for text in errors
    )


def skip_on_registry_outage(printed: str) -> None:
    """Skip the running test when the ``tofu init`` that printed this met an outage of the registry
    and may skip for it. Every other failed init is the test's own to report."""
    if registry_outage_may_skip() and is_registry_outage(printed):
        pytest.skip(f"tofu init could not reach the provider registry: {printed.strip()[:300]}")


def failed_for_an_outage(error: BaseException) -> bool:
    """Whether ``error`` is forge's own report of a ``tofu init`` that met an outage. The text of
    any other failure is not looked at: it may hold a path, a hash or a line number that reads like
    one, and a test about a refused connection says so on purpose."""
    return (
        registry_outage_may_skip()
        and getattr(error, "event", None) == "opentofu_init_failed"
        and is_registry_outage(tofu_output(error))
    )
