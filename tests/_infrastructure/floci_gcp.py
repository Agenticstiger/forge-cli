# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""floci-gcp: one local container for the BigQuery, Cloud Storage and Pub/Sub APIs.

floci-gcp (https://github.com/floci-io/floci-gcp, MIT) serves the BigQuery v2 REST API, the
Cloud Storage JSON API and Pub/Sub (gRPC and REST) on one port. The ``floci_gcp`` fixture
starts the image pinned below on a free loopback port and yields its endpoint, so a test can
drive the official Google clients and the real ``fluid`` CLI with no GCP project and no
credentials.

The shape follows the suite's own ``bigquery_emulator_client`` (``docker run -d``, ``docker
port``, a readiness poll, ``docker rm -f``) and the floci org's testcontainers-floci module
(the ``/_floci/health`` probe and the client endpoint variables).

BigQuery runs in mock mode (``FLOCI_GCP_SERVICES_BIGQUERY_MOCK=true``): datasets, tables,
``insertAll``, ``tabledata.list``, plain DDL, and ``SELECT`` / ``COUNT(*)`` with equality
filters and ``LIMIT``. A query outside that subset fails with HTTP 400 naming the construct,
never with a wrong answer. Full GoogleSQL needs floci's DuckDB sidecar, which floci-gcp starts
through the host's Docker socket. No socket is mounted here, so the emulator cannot start
other containers.

floci-gcp 0.14.0 does not serve row access policies, table IAM or Data Catalog, and it drops
a schema field's policy tags on write (checked 2026-12-14). A test of those needs real
BigQuery.

The fixture skips, naming what is missing, without Docker or the Google client libraries (the
``test-emulators-heavy`` extra), so the light suite never needs Docker. Tests that use it
carry the ``integration`` and ``emulated_heavy`` markers.
"""

from __future__ import annotations

import http.client
import json
import os
import shutil
import socket
import subprocess
import time
import urllib.request
import uuid
import warnings
from pathlib import Path
from typing import Any, Dict, Iterator, NamedTuple, Optional

import pytest

#: floci-gcp 0.14.0 (2026-11-30), by digest: a moved tag cannot change what runs.
FLOCI_GCP_IMAGE = "floci/floci-gcp:0.14.0@sha256:30ebee6fd89537e7be300a2d0111549c6c8a8bae5a3284ec95397db700d1f760"  # pragma: allowlist secret

#: The project every test uses. floci-gcp registers a project on first use.
FLOCI_GCP_PROJECT = "fluid-floci"

_CONTAINER_PORT = 4588
_START_TIMEOUT_S = 300  # the first run pulls the image (pytest-timeout allows 600)
_READY_TIMEOUT_S = 60.0

#: Variable prefixes that can carry a Google identity or a gcloud setting into a process.
_GOOGLE_ENV_PREFIXES = ("GOOGLE_", "GCP_", "GCLOUD_", "CLOUDSDK_")

#: Every container the fixture starts carries this label, valued ``<host>:<pid>`` of the test
#: process, so a later run can remove one a killed process left behind.
_OWNER_LABEL = "fluid.test.floci-gcp.owner"


def _with_loopback(no_proxy: str) -> str:
    """``no_proxy`` with 127.0.0.1 and localhost added, so loopback traffic skips any proxy."""
    entries = [e for e in no_proxy.split(",") if e.strip()]
    return ",".join(entries + [h for h in ("127.0.0.1", "localhost") if h not in entries])


class FlociGcp(NamedTuple):
    """A running floci-gcp container."""

    endpoint: str
    project: str

    @property
    def grpc_host(self) -> str:
        """``host:port`` for the gRPC clients (Pub/Sub reads it without a scheme)."""
        return self.endpoint.split("://", 1)[1]

    def client_env(self) -> Dict[str, str]:
        """The variables that point the Google clients, and forge-cli, at this emulator."""
        return {
            "BIGQUERY_EMULATOR_HOST": self.endpoint,
            "STORAGE_EMULATOR_HOST": self.endpoint,
            "PUBSUB_EMULATOR_HOST": self.grpc_host,
        }

    def process_env(self, home: Path) -> Dict[str, str]:
        """An environment for a ``fluid`` process that can reach only this emulator.

        No Google identity: every ``GOOGLE_*``, ``GCP_*``, ``GCLOUD_*`` and ``CLOUDSDK_*``
        variable is dropped, gcloud reads an empty folder under ``home``, and there is no
        metadata-server probe, so no token is read and none is sent to the emulator. The
        loopback endpoint bypasses any proxy.
        """
        gcloud = home / "gcloud"
        gcloud.mkdir(parents=True, exist_ok=True)
        env = {
            k: v for k, v in os.environ.items() if not k.upper().startswith(_GOOGLE_ENV_PREFIXES)
        }
        no_proxy = _with_loopback(env.get("NO_PROXY", ""))
        env.update(self.client_env())
        # google-auth skips the metadata server only for the lowercase value.
        env.update(CLOUDSDK_CONFIG=str(gcloud), NO_GCE_CHECK="true", NO_COLOR="1")
        env.update(NO_PROXY=no_proxy, no_proxy=no_proxy)
        return env

    def bigquery_client(self) -> Any:
        """A ``google-cloud-bigquery`` client for this emulator, with no credentials."""
        from google.api_core.client_options import ClientOptions
        from google.auth.credentials import AnonymousCredentials
        from google.cloud import bigquery

        return bigquery.Client(
            project=self.project,
            credentials=AnonymousCredentials(),
            client_options=ClientOptions(api_endpoint=self.endpoint),
        )


def _missing_client() -> Optional[str]:
    """The first Google client library that is not importable, or ``None``."""
    for module in ("google.auth", "google.cloud.bigquery"):
        try:
            __import__(module)
        except ImportError:
            return module
    return None


def _docker_available() -> bool:
    """Return True if a Docker daemon answers."""
    if shutil.which("docker") is None:
        return False
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _alive(pid: int) -> bool:
    """Whether a process with this id runs on this host."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True  # it exists, owned by another user
    return True


def _remove_orphans() -> None:
    """Remove containers this fixture started on this host for a test process that is gone.

    A process killed outright (pytest-timeout's ``os._exit``, SIGKILL, a cancelled job) never
    reaches the fixture's ``finally``. A live owner's container is left alone.
    """
    fmt = '{{.ID}} {{.Label "%s"}}' % _OWNER_LABEL
    try:
        listed = subprocess.run(
            ["docker", "ps", "-a", "--filter", f"label={_OWNER_LABEL}", "--format", fmt],
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return
    host = socket.gethostname()
    for line in listed.splitlines():
        container, _, owner = line.partition(" ")
        owner_host, _, pid = owner.rpartition(":")
        if owner_host == host and pid.isdigit() and not _alive(int(pid)):
            subprocess.run(["docker", "rm", "-f", container], capture_output=True, timeout=60)


def _host_port(name: str) -> Optional[int]:
    """The loopback port Docker mapped to the container's port, or ``None``."""
    try:
        mapping = subprocess.run(
            ["docker", "port", name, f"{_CONTAINER_PORT}/tcp"],
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout.strip()
        return int(mapping.splitlines()[0].rsplit(":", 1)[-1])
    except (OSError, subprocess.SubprocessError, IndexError, ValueError):
        return None


def _wait_until_up(endpoint: str) -> None:
    """Poll ``/_floci/health`` until floci-gcp reports ``UP``, or skip."""
    # No proxy: the probe goes to the loopback port and nowhere else.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + _READY_TIMEOUT_S
    last = "no answer"
    while time.monotonic() < deadline:
        try:
            with opener.open(f"{endpoint}/_floci/health", timeout=5) as response:
                status = json.loads(response.read().decode("utf-8")).get("status")
            if status == "UP":
                return
            last = f"status {status!r}"
        except (OSError, ValueError, http.client.HTTPException) as exc:
            last = type(exc).__name__
        time.sleep(0.5)
    pytest.skip(f"floci-gcp was not up within {_READY_TIMEOUT_S:.0f}s ({last})")


@pytest.fixture(scope="session")
def floci_gcp() -> Iterator[FlociGcp]:
    """One floci-gcp container for the session, on a free loopback port, removed after."""
    missing = _missing_client()
    if missing:
        pytest.skip(f"{missing} is not installed: pip install -e '.[test-emulators-heavy]'")
    if not _docker_available():
        pytest.skip("Docker is not available: floci-gcp runs in a container")

    _remove_orphans()
    name = f"fluid-floci-gcp-{uuid.uuid4().hex[:8]}"
    patch = pytest.MonkeyPatch()
    # The Google clients in this process honour HTTP(S)_PROXY: keep loopback off the proxy.
    for key in ("NO_PROXY", "no_proxy"):
        patch.setenv(key, _with_loopback(os.environ.get(key, "")))
    try:
        try:
            started = subprocess.run(
                [
                    "docker",
                    "run",
                    "-d",
                    "--name",
                    name,
                    "--label",
                    f"{_OWNER_LABEL}={socket.gethostname()}:{os.getpid()}",
                    "-p",
                    f"127.0.0.1::{_CONTAINER_PORT}",
                    "-e",
                    "FLOCI_GCP_SERVICES_BIGQUERY_MOCK=true",
                    FLOCI_GCP_IMAGE,
                ],
                capture_output=True,
                text=True,
                timeout=_START_TIMEOUT_S,
            )
        except subprocess.TimeoutExpired:
            pytest.skip(f"floci-gcp did not start within {_START_TIMEOUT_S}s")
        if started.returncode != 0:
            pytest.skip(f"could not start floci-gcp: {started.stderr.strip()[:200]}")
        port = _host_port(name)
        if port is None:
            pytest.skip(f"floci-gcp: Docker reported no host port for {_CONTAINER_PORT}/tcp")
        endpoint = f"http://127.0.0.1:{port}"
        _wait_until_up(endpoint)
        yield FlociGcp(endpoint=endpoint, project=FLOCI_GCP_PROJECT)
    finally:
        patch.undo()
        try:
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            warnings.warn(f"could not remove the floci-gcp container {name}", stacklevel=1)
