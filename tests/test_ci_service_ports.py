# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""No service of a workflow asks for a host port that the runner may be using already.

Linux takes the port of an outgoing connection from 32768 to 60999. A service on such a port
sometimes finds it taken ("address already in use"), its job fails before a test ran, and a
pull request falls out of the merge queue.
"""

from __future__ import annotations

from pathlib import Path
from typing import Iterator, Tuple

import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


def _fixed_host_ports() -> Iterator[Tuple[str, int]]:
    for path in sorted(WORKFLOWS.glob("*.yml")):
        jobs = yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]
        for job, body in jobs.items():
            for service, spec in (body.get("services") or {}).items():
                for port in spec.get("ports") or []:
                    host, _, container = str(port).rpartition(":")
                    if container and host:
                        yield f"{path.name}: {job}, {service}", int(host.rpartition(":")[2])


def test_every_fixed_host_port_lies_below_the_ports_of_outgoing_connections() -> None:
    ports = dict(_fixed_host_ports())
    assert ports, "no service with a fixed host port was read"
    assert not {where: port for where, port in ports.items() if port >= 32768}
