# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""DEMO (reverted before review): fails on one Python version only, so that one shard fails."""

import sys


def test_fails_on_one_python_version() -> None:
    assert sys.version_info[:2] != (3, 13)
