# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The AWS client of a check that asks a live service once: one attempt, and an answer in time.

``cli/_preflight.py`` and ``cli/_default_bucket.py`` share it. It is a module of its own so that
``fluid apply``, which needs only this, does not load the preflight's checks of every other service.
"""

from __future__ import annotations

from typing import Any, Optional

#: A live check answers within this, or fails: a runner with no route out must not
#: hang on SDK retries.
LIVE_TIMEOUT_S = 10


def aws_client(service: str, *, path_style: bool = False, region: Optional[str] = None) -> Any:
    import boto3
    from botocore.config import Config

    config = Config(
        connect_timeout=LIVE_TIMEOUT_S,
        read_timeout=LIVE_TIMEOUT_S,
        # One attempt in every retry mode: legacy mode reads ``max_attempts`` as
        # retries after the first try, so ``max_attempts: 1`` would send twice.
        retries={"total_max_attempts": 1},
        **({"s3": {"addressing_style": "path"}} if path_style else {}),
    )
    return boto3.client(service, config=config, **({"region_name": region} if region else {}))


__all__ = ["LIVE_TIMEOUT_S", "aws_client"]
