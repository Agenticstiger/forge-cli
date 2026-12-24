# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Load one generated file with the real Prefect, run its flow, and print what happened, as JSON.

``test_prefect_operations.py`` runs this with the Python that ``FLUID_PREFECT_PYTHON`` names, an
environment that holds Prefect and nothing of forge. The cloud libraries are stand-ins whose every
call succeeds and is written down, except the calls named on the command line, which raise, and
those named with a ``slow:`` before them, which take three seconds. The flow runs in Prefect's own
test harness: a temporary database, and no server but a local one. The two ``Secret`` blocks a
Snowflake flow signs in with are saved there first, as the file tells its user to.
"""

from __future__ import annotations

import functools
import importlib.util
import inspect
import json
import sys
import time
import types
from typing import Any, Dict, List

CALLS: List[str] = []
LOGIN: Dict[str, Any] = {}
#: Digits only: read as JSON, which ``Secret.get`` does, this password is a number.
BLOCKS = {"snowflake-user": "gardener", "snowflake-password": "20261224"}


class Refused(Exception):
    """What a service answers to a call that fails."""


class _Anything:
    """Takes any call, says yes, and writes the call down."""

    meta = types.SimpleNamespace(region_name="eu-central-1")
    total_rows = 1

    def __init__(self, path: str, failing: List[str]) -> None:
        self._path, self._failing = path, failing

    def __getattr__(self, name: str) -> Any:
        if name == "exceptions":
            return types.SimpleNamespace(
                BucketAlreadyOwnedByYou=KeyError, AlreadyExistsException=KeyError
            )
        return _Anything(f"{self._path}.{name}", self._failing)

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        CALLS.append(self._path)
        if any(f"slow:{self._path}".endswith(name) for name in self._failing if ":" in name):
            time.sleep(3)
        if any(self._path.endswith(name) for name in self._failing):
            raise Refused(self._path)
        if self._path.endswith("fetchall"):
            return [(1,)]
        return self

    def __getitem__(self, key: str) -> Any:
        """What a state that is asked for says: Athena's holds another mapping, Redshift's a word."""
        if key == "Status" and self._path.endswith("describe_statement"):
            return "FINISHED"
        return {"State": "SUCCEEDED", "Status": self, "QueryExecution": self}.get(key, f"a-{key}")

    def get(self, key: str, default: Any = None) -> Any:
        return default


def _stand_ins(failing: List[str]) -> None:
    def module(name: str, **members: Any) -> None:
        made = types.ModuleType(name)
        vars(made).update(members)
        sys.modules[name] = made
        parent, _, child = name.rpartition(".")
        if parent in sys.modules:
            setattr(sys.modules[parent], child, made)

    module("boto3", client=lambda service, **_: _Anything(service, failing))
    module("botocore")
    module("botocore.config", Config=lambda **_: None)
    module("google")
    module("google.cloud")
    for name in ("bigquery", "storage", "pubsub_v1"):
        module(f"google.cloud.{name}")
        for kind in ("Client", "Dataset", "PublisherClient"):
            setattr(sys.modules[f"google.cloud.{name}"], kind, _Anything(name, failing))
    module("google.api_core")
    module("google.api_core.exceptions", AlreadyExists=KeyError)
    module("snowflake")

    def connect(**login: Any) -> Any:
        LOGIN.update(login)
        return _Anything("connect", failing)()

    module("snowflake.connector", connect=connect)


def _noted(name: str, fn: Any, ran: List[str]) -> Any:
    """``fn``, which writes down that the task called ``name`` has started."""

    @functools.wraps(fn)
    def started() -> Any:
        ran.append(name)
        return fn()

    return started


def main(path: str, failing: List[str]) -> None:
    _stand_ins(failing)
    import prefect
    from prefect.blocks.system import Secret
    from prefect.testing.utilities import prefect_test_harness

    spec = importlib.util.spec_from_file_location("generated_flow", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    found = vars(module).values()
    (flow,) = [value for value in found if isinstance(value, prefect.Flow)]
    tasks = [value for value in found if isinstance(value, prefect.Task)]
    ran: List[str] = []
    for task in tasks:
        task.retry_delay_seconds = 0  # a repeat is made, and not waited for
        task.fn = _noted(task.name, task.fn, ran)

    served: Dict[str, Any] = {}
    real = inspect.signature(prefect.Flow.serve)

    def serve(*args: Any, **kwargs: Any) -> None:
        """Starts nothing. An argument the real ``serve`` does not take is a ``TypeError``."""
        served.update(real.bind(*args, **kwargs).arguments)

    prefect.Flow.serve = serve  # type: ignore
    with open(path, encoding="utf-8") as source:
        code = compile(source.read(), path, "exec")
    exec(code, {"__name__": "__main__"})  # noqa: S102 - the generated file, as `python` runs it

    served.pop("self")

    with prefect_test_harness(server_startup_timeout=120):
        for name, value in BLOCKS.items():
            Secret(value=value).save(name)
        state = flow(return_state=True)
    schedule = served.pop("schedule", None)
    print(
        json.dumps(
            {
                "prefect": prefect.__version__,
                "flow": flow.name,
                "tasks": {task.name: task.retries for task in tasks},
                "served": served,
                "schedule": schedule and {"cron": schedule.cron, "timezone": schedule.timezone},
                "state": state.type.value,
                "ran": ran,
                "calls": CALLS,
                "login": LOGIN,
            }
        )
    )


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2:])
