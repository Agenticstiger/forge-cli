# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Which builds may ask for a signed connector image: none.

``properties.<engine>.image_signature`` names a key to check the connector image with. forge does
not pick what runs: a server, a cluster or PyAirbyte does, and Debezium Server is started as it is
installed. So forge cannot say which image that is, and a check of the name in the contract would
prove nothing.

``fluid validate``, ``fluid plan`` and ``fluid apply`` read this module through the contract checks,
and the dispatcher reads it again for a contract that reached it another way. Standard library only.
"""

from __future__ import annotations

from typing import Any, Mapping, Optional, Tuple

_WHERE_PULLED = (
    "Signatures can be enforced where the images are pulled: in the registry, or by an admission "
    "policy of the cluster that runs them."
)
_CONNECT = (
    "the Kafka Connect cluster runs the connector plugins that its workers have",
    "A policy for images (in the registry, or an admission policy of the Kubernetes cluster that "
    "runs the workers) covers only the plugins built into the worker image. Check any other "
    "plugin when you install it.",
)

#: engine -> embedded or not -> who picks what runs, and where a signature can be enforced.
_WHO_AND_WHERE: Mapping[str, Mapping[bool, Tuple[str, str]]] = {
    "airbyte": {
        True: (
            "PyAirbyte picks the connector that runs",
            "Signatures can be enforced on an Airbyte server (deployment.mode: bring-your-own), "
            "by the registry or an admission policy of the cluster that runs its connectors.",
        ),
        False: ("the Airbyte server picks the image that runs", _WHERE_PULLED),
    },
    "kafka-connect": {True: _CONNECT, False: _CONNECT},
    "debezium": {
        True: (
            "Debezium Server runs as it is installed on this machine",
            "Check its signature when you install it.",
        ),
        False: _CONNECT,
    },
}


def declared_in(build: Any) -> Optional[str]:
    """The engine whose block in ``properties`` declares an ``image_signature``, or ``None``. Its
    own engine's first, then the others: the schema takes each block in a build of any engine."""
    properties = build.get("properties") if isinstance(build, Mapping) else None
    if not isinstance(properties, Mapping):
        return None
    for name in sorted(_WHO_AND_WHERE, key=lambda name: name != _engine(build)):
        settings = properties.get(name)
        if isinstance(settings, Mapping) and settings.get("image_signature") is not None:
            return name
    return None


def _engine(build: Mapping[str, Any]) -> str:
    return str(build.get("engine") or "").strip().lower()


def image_signature_problem(build: Any, index: Optional[int] = None) -> Optional[str]:
    """Why ``build`` may not declare an ``image_signature``, or ``None`` when it declares none.

    Any block counts, an empty one too. The text names the build (``builds[i]`` when its place is
    known), who picks what runs for this engine and mode, and where signatures can be enforced.
    ``index`` is the build's place in ``builds``.
    """
    block = declared_in(build)
    if block is None:
        return None
    engine = _engine(build)
    if engine in _WHO_AND_WHERE:
        settings = build["properties"].get(engine)
        deployment = settings.get("deployment") if isinstance(settings, Mapping) else None
        # Without a mode the runners take a server.
        mode = deployment.get("mode") if isinstance(deployment, Mapping) else None
        who, where = _WHO_AND_WHERE[engine][mode == "embedded"]
        advice = (
            f"{where} Remove image_signature from the build once that is in place, or once you "
            "have decided that you do not need it."
        )
    else:
        which = f"a build on the {engine} engine" if engine else "a build with no engine"
        who = f"{which} does not read properties.{block}"
        advice = "Remove image_signature from the build."
    label = f"builds[{index}]" if index is not None else "build"
    if build.get("id"):
        label = f"{label} {str(build['id'])!r}"
    return (
        f"{label}: properties.{block}.image_signature asks for a signed connector image, and "
        f"forge does not check it: {who}. {advice}"
    )
