# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What every sign-in forge makes to Snowflake sets, so that it reaches Snowflake and nothing else.

snowflake-connector-python and gosnowflake (the driver of the OpenTofu Snowflake provider) probe
the cloud they run on at each sign-in, for telemetry: the instance metadata endpoints, and an AWS
STS ``GetCallerIdentity`` signed with this machine's AWS credentials, which runs the operator's
``credential_process``. Connector 5 turns that off with ``disable_platform_detection=True`` (it
accepts ``platform_detection_timeout_seconds`` and ignores it), connector 4 with
``platform_detection_timeout_seconds=0`` (it ignores the other), and both connectors and
gosnowflake with ``SNOWFLAKE_DISABLE_PLATFORM_DETECTION=true`` in the environment. An operator
who set that variable has decided for themselves: forge then passes nothing and leaves it as set.

Standard library only, so every caller can import it without a heavy dependency.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from typing import Any, Dict, Iterator, Mapping, MutableMapping, Optional

#: The variable both connectors and gosnowflake read. ``true`` is the one value all three honour
#: (connector 4 takes nothing else).
SWITCH = "SNOWFLAKE_DISABLE_PLATFORM_DETECTION"


def connector_arguments(environ: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    """The ``snowflake.connector.connect`` arguments that turn the probe off for a sign-in in
    this process: none when the operator set :data:`SWITCH` (the connector reads it)."""
    if SWITCH in (os.environ if environ is None else environ):
        return {}
    return {"disable_platform_detection": True, "platform_detection_timeout_seconds": 0.0}


def child_environment(
    env: MutableMapping[str, str], environ: Optional[Mapping[str, str]] = None
) -> MutableMapping[str, str]:
    """``env``, the environment of a child process that signs in to Snowflake, with the probe off.

    ``environ`` is the environment ``env`` was built from (this process's by default): when the
    operator set :data:`SWITCH` there, ``env`` is left as it is."""
    if SWITCH not in (os.environ if environ is None else environ):
        env.setdefault(SWITCH, "true")
    return env


@contextmanager
def probe_off() -> Iterator[None]:
    """:data:`SWITCH` set in this process while a sign-in whose connect call forge does not build
    runs (a dlt load, the doctor's identity check), unless the operator set it."""
    if SWITCH in os.environ:
        yield
        return
    os.environ[SWITCH] = "true"
    try:
        yield
    finally:
        os.environ.pop(SWITCH, None)
