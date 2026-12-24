# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Tests for generate_contracts_from_scan (init_scan.py).

The CI/CD generator tests that used to live here were deleted alongside
``init.py``'s ``generate_cicd`` and its four platform-specific helpers
(``generate_jenkinsfile``, ``generate_github_actions``, ``generate_gitlab_ci``,
``generate_cloudbuild``) when that dead code was removed.  ``fluid
generate ci`` is the one CI generator and is tested in ``test_generate_ci.py``.
"""

import logging

import pytest

from fluid_build.cli.init_scan import generate_contracts_from_scan


@pytest.fixture
def logger():
    return logging.getLogger("test_init_gen")


class TestGenerateContractsFromScan:

    def test_terraform_project(self, logger):
        results = {
            "project_type": "terraform",
            "metadata": {"target_platform": "aws"},
        }
        contracts = generate_contracts_from_scan(results, "aws", logger)
        assert len(contracts) == 1
        assert contracts[0]["name"] == "terraform-import"
        assert contracts[0]["exposes"][0]["binding"]["platform"] == "aws"

    def test_sql_project(self, logger):
        results = {
            "project_type": "sql",
            "metadata": {},
        }
        contracts = generate_contracts_from_scan(results, "local", logger)
        assert len(contracts) == 1
        assert contracts[0]["name"] == "sql-import"
        assert contracts[0]["exposes"][0]["binding"]["platform"] == "local"
