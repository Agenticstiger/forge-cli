# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What every sign-in forge makes to Snowflake sets, so that it reaches Snowflake and nothing else.

snowflake-connector-python and gosnowflake (the driver of the OpenTofu Snowflake provider) probe
the cloud they run on at each sign-in, for telemetry: the instance metadata endpoints, and an AWS
STS ``GetCallerIdentity`` signed with this machine's AWS credentials, which runs the operator's
``credential_process``. Connector 5 turns that off with ``disable_platform_detection=True`` (it
accepts ``platform_detection_timeout_seconds`` and ignores it, and still warns that it does not
know ``disable_platform_detection``: forge hides that warning), connector 4 with
``platform_detection_timeout_seconds=0`` (it ignores the other), and both connectors and
gosnowflake with ``SNOWFLAKE_DISABLE_PLATFORM_DETECTION=true`` in the environment (connector 4
takes only ``true``).

An operator who sets :data:`SWITCH` to ``false`` (or ``0``, ``off``, ``no``) keeps the probe; any
other value, a blank one or none, and forge turns it off. A project's files may not set
:data:`SWITCH` (``credentials.protected_env``), so the value read here is the operator's.

Standard library only, so every caller can import it without a heavy dependency.
"""

from __future__ import annotations

import os
import threading
import warnings
from contextlib import contextmanager
from typing import Any, Dict, Iterator, Mapping, MutableMapping, Optional

#: The variable both connectors and gosnowflake read.
SWITCH = "SNOWFLAKE_DISABLE_PLATFORM_DETECTION"

#: The values of :data:`SWITCH` with which the operator keeps the probe.
_PROBE_KEPT = frozenset({"false", "0", "off", "no"})

#: The warning connector 5 gives for ``disable_platform_detection``, an argument it reads.
_UNKNOWN_ARGUMENT = "Unknown parameter 'disable_platform_detection'"

# :func:`probe_off` callers in this process, and the value :data:`SWITCH` had before the first.
_LOCK = threading.Lock()
_holders = 0
_before: Optional[str] = None


def _probe_kept(environ: Optional[Mapping[str, str]] = None) -> bool:
    """Whether the operator set :data:`SWITCH` to keep the probe."""
    value = (os.environ if environ is None else environ).get(SWITCH)
    return value is not None and value.strip().lower() in _PROBE_KEPT


def connector_arguments(environ: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    """The ``snowflake.connector.connect`` arguments that turn the probe off for a sign-in in
    this process: none when the operator keeps the probe."""
    if _probe_kept(environ):
        return {}
    # Connector 5 reads the argument and still warns that it does not know it: nothing to act
    # on, and an error under ``-W error``. That one warning is hidden, no other.
    warnings.filterwarnings("ignore", message=_UNKNOWN_ARGUMENT, category=UserWarning)
    return {"disable_platform_detection": True, "platform_detection_timeout_seconds": 0.0}


def child_environment(
    env: MutableMapping[str, str], environ: Optional[Mapping[str, str]] = None
) -> MutableMapping[str, str]:
    """``env``, the environment of a child process that signs in to Snowflake, with the probe off:
    :data:`SWITCH` is ``true``, unless the operator keeps the probe in ``environ``, the
    environment ``env`` was built from (this process's by default)."""
    if not _probe_kept(environ):
        env[SWITCH] = "true"
    return env


@contextmanager
def probe_off() -> Iterator[None]:
    """:data:`SWITCH` set to ``true`` in this process while a sign-in whose connect call forge does
    not build runs (a dlt or Airbyte load, the doctor's identity check), unless the operator keeps
    the probe. Overlapping callers share it: the last one to leave puts the variable back as it
    was before the first."""
    global _holders, _before
    if _probe_kept():
        yield
        return
    with _LOCK:
        if _holders == 0:
            _before = os.environ.get(SWITCH)
            os.environ[SWITCH] = "true"
        _holders += 1
    try:
        yield
    finally:
        with _LOCK:
            _holders -= 1
            if _holders == 0:
                if _before is None:
                    os.environ.pop(SWITCH, None)
                else:
                    os.environ[SWITCH] = _before
