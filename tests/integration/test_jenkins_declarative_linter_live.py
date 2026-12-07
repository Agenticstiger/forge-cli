# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""LIVE proof: every Jenkinsfile ``fluid generate ci --system jenkins`` compiles on Jenkins.

A unit test reads the text of the file, and only Jenkins compiles it. The approval stage once
ended in ``milestone(label: 'apply approved')``, which the pipeline-milestone-step plugin
refuses (``Missing required parameter: "ordinal"``): the first build of every adopted pipeline
failed at parse time, before any stage ran, and nothing in the suite could see it.

This module generates the Jenkinsfile of each shape in
``tests/forge/core/pipeline_systems/jenkins_shapes.py`` (both install modes, the copyartifact
baseline, every add-on stage, every cloud login) and posts it to Jenkins' declarative linter,
``POST /pipeline-model-converter/validate``
(https://www.jenkins.io/doc/book/pipeline/development/#linter). It also posts the old
``milestone(label: ...)`` line once, which the linter must refuse: a linter that accepts it
proves nothing about the others.

The Jenkins is a throwaway one: the official LTS image pinned by digest, with exactly the
plugins a generated file lists, each at a pinned version (``tests/integration/jenkins/``).
Gating: ``integration`` + ``emulated_heavy``; self-skips unless ``FLUID_JENKINS_URL`` names
such a Jenkins. It runs only in the CI integration stage (the ``jenkins-declarative-linter``
job of ``.github/workflows/integration-emulated-heavy.yml``), never in the light suite.
Locally, with a Docker daemon of your own::

    docker build -t fluid-jenkins-lint tests/integration/jenkins
    docker run -d --name fluid-jenkins -p 127.0.0.1:8080:8080 fluid-jenkins-lint
    FLUID_JENKINS_URL=http://127.0.0.1:8080 python -m pytest -v -m emulated_heavy \\
      tests/integration/test_jenkins_declarative_linter_live.py
"""

from __future__ import annotations

import http.cookiejar
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Tuple

import pytest

from fluid_build.forge.core.pipeline_systems.jenkins import JenkinsTemplate
from fluid_build.forge.core.pipeline_templates import (
    PipelineConfig,
    PipelineProvider,
    PipelineTemplateGenerator,
)
from tests.forge.core.pipeline_systems.jenkins_shapes import SHAPES

_URL = os.environ.get("FLUID_JENKINS_URL", "").rstrip("/")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.emulated_heavy,
    # Jenkins takes a minute or two to start, and the plugins' first compile is slow.
    pytest.mark.timeout(900),
    pytest.mark.skipif(
        not _URL,
        reason=(
            "set FLUID_JENKINS_URL to a Jenkins with the plugins of "
            "tests/integration/jenkins/plugins.txt (CI builds one from that folder)"
        ),
    ),
]

#: The step the generated file used to end its approval with: a label and no ordinal.
_OLD_MILESTONE = """\
pipeline {
    agent any
    stages {
        stage('Approve') {
            steps {
                milestone(label: 'apply approved')
            }
        }
    }
}
"""


class _Jenkins:
    """The few requests this test makes, with the session cookie a CSRF crumb is tied to."""

    def __init__(self, base: str) -> None:
        if urllib.parse.urlsplit(base).scheme not in ("http", "https"):
            raise ValueError("FLUID_JENKINS_URL must be an http(s) URL")
        self.base = base
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
        )

    def _open(self, request: urllib.request.Request) -> bytes:
        with self._opener.open(request, timeout=120) as response:  # nosec B310 - scheme checked
            return response.read()

    def get_json(self, path: str) -> Dict[str, Any]:
        loaded = json.loads(self._open(urllib.request.Request(self.base + path)))
        assert isinstance(loaded, dict)
        return loaded

    def _crumb(self) -> Dict[str, str]:
        """The CSRF header a Jenkins with a crumb issuer wants; none for one without."""
        try:
            crumb = self.get_json("/crumbIssuer/api/json")
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return {}
            raise
        return {str(crumb["crumbRequestField"]): str(crumb["crumb"])}

    def lint(self, jenkinsfile: str) -> Tuple[bool, List[str]]:
        """``(accepted, messages)`` from the declarative linter. It answers in plain text:
        ``Jenkinsfile successfully validated.``, or ``Errors encountered validating Jenkinsfile:``
        with one message per line (https://www.jenkins.io/doc/book/pipeline/development/)."""
        request = urllib.request.Request(
            self.base + "/pipeline-model-converter/validate",
            data=urllib.parse.urlencode({"jenkinsfile": jenkinsfile}).encode("utf-8"),
            headers=self._crumb(),
            method="POST",
        )
        body = self._open(request).decode("utf-8", "replace")
        if "successfully validated" in body:
            return True, []
        return False, [line for line in body.splitlines() if line.strip()]

    def wait_until_ready(self, seconds: int = 420) -> None:
        deadline = time.monotonic() + seconds
        last = "no answer"
        while time.monotonic() < deadline:
            try:
                self.get_json("/api/json?tree=mode")
                return
            except urllib.error.HTTPError as exc:  # 503 while Jenkins is getting ready
                last = f"HTTP {exc.code}"
            except OSError as exc:
                last = type(exc).__name__
            time.sleep(3)
        pytest.fail(f"Jenkins at {self.base} was not ready after {seconds} s (last: {last})")

    def plugins(self) -> Dict[str, str]:
        data = self.get_json(
            "/pluginManager/api/json?depth=1&tree=plugins[shortName,version,active]"
        )
        return {p["shortName"]: p["version"] for p in data["plugins"] if p.get("active")}


@pytest.fixture(scope="module")
def jenkins() -> _Jenkins:
    server = _Jenkins(_URL)
    server.wait_until_ready()
    return server


def _generated(options: Dict[str, object]) -> str:
    config = PipelineConfig(provider=PipelineProvider.JENKINS, **options)
    return PipelineTemplateGenerator().generate_pipeline(config)["Jenkinsfile"]


def test_every_plugin_a_generated_file_lists_is_installed(jenkins: _Jenkins) -> None:
    """The lint below means something only on a Jenkins that has what the header names."""
    needed = JenkinsTemplate.required_plugins(
        PipelineConfig(provider=PipelineProvider.JENKINS, diff_last_applied=True)
    )
    installed = jenkins.plugins()
    missing = [name for name in needed if name not in installed]
    assert not missing, f"missing from {jenkins.base}: {missing}"
    assert "pipeline-milestone-step" in installed and "pipeline-model-definition" in installed


def test_the_linter_refuses_a_milestone_without_its_ordinal(jenkins: _Jenkins) -> None:
    """The guard fails once on purpose: the line the generated file used to carry."""
    accepted, errors = jenkins.lint(_OLD_MILESTONE)
    assert not accepted, "the linter accepted milestone(label: ...), so it cannot vouch for a file"
    assert any("ordinal" in error for error in errors), errors


@pytest.mark.parametrize("shape", sorted(SHAPES))
def test_the_declarative_linter_accepts_the_generated_jenkinsfile(
    jenkins: _Jenkins, shape: str
) -> None:
    accepted, errors = jenkins.lint(_generated(SHAPES[shape]))
    milestone = jenkins.plugins().get("pipeline-milestone-step", "not installed")
    assert accepted, f"[{shape}] pipeline-milestone-step {milestone}:\n" + "\n".join(errors)
