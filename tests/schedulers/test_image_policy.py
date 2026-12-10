# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The operator's allowlist of images a contract may name for a scheduled task.

The matcher compares whole components (host and port, then repository path components), never a
string prefix, so a lookalike host or a sibling path does not pass.
"""

from __future__ import annotations

import pytest

from fluid_build.schedulers.airflow import _image_policy as policy

pytestmark = pytest.mark.unit

DIGEST = "@sha256:" + "c" * 64
VAR = "FLUID_SCHEDULE_IMAGE_ALLOWLIST"


def _img(name: str) -> str:
    return name + DIGEST


@pytest.mark.parametrize(
    "allowlist, image",
    [
        ("registry.example/team", "registry.example/team/tool"),
        ("registry.example/team", "registry.example/team"),
        ("registry.example/team/tool", "registry.example/team/tool"),
        ("registry.example/team", "registry.example/team/sub/deeper/tool"),
        ("registry.example:5000/team", "registry.example:5000/team/tool"),
        ("REGISTRY.Example/team", "registry.example/team/tool"),
        ("registry.example/team", "Registry.EXAMPLE/team/tool"),
        ("other.example/x,registry.example/team", "registry.example/team/tool"),
        ("other.example/x, registry.example/team ", "registry.example/team/tool"),
        ("registry.example/team", "registry.example/team/tool:1.2"),
        ("docker.io/library", "library/loans"),
        # a host with a port is compared without regard to case, as one without
        ("Registry.Example:5000/x", "registry.example:5000/x"),
        ("registry.example:5000/x", "REGISTRY.EXAMPLE:5000/x/tool"),
    ],
)
def test_an_image_under_a_listed_entry_is_allowed(allowlist, image):
    assert policy.check_image(_img(image), allowlist) is None


@pytest.mark.parametrize(
    "allowlist, image",
    [
        (None, "registry.example/team/tool"),
        ("", "registry.example/team/tool"),
        ("   ", "registry.example/team/tool"),
        ("registry.example/team", "other.example/team/tool"),
        # a string prefix would let these through
        ("registry.example/team", "registry.example/team-evil/tool"),
        ("registry.example/team", "registry.example/teams"),
        ("registry.example", "registry.example.com.evil.net/team/tool"),
        ("registry.example/team", "registry.example.com.evil.net/team/tool"),
        ("registry.example/team", "registry.example/other/team/tool"),
        ("registry.example/team/tool", "registry.example/team"),
        ("registry.example/team", "registry.example:5000/team/tool"),
        ("registry.example:5000/team", "registry.example/team/tool"),
        ("registry.example:5000/team", "registry.example:5001/team/tool"),
        ("registry.example/Team", "registry.example/team/tool"),
        ("registry.example/team", "library/team"),
    ],
)
def test_anything_else_is_refused(allowlist, image):
    reason = policy.check_image(_img(image), allowlist)
    assert reason and VAR in reason and "--task-image" in reason


@pytest.mark.parametrize(
    "entry",
    [
        "https://registry.example/team",
        "oci://registry.example/team",
        "registry.example/*",
        "*.example/team",
        "registry.example/te?m",
        "@".join(["user", "registry.example/team"]),
        "registry.example/team@sha256:" + "d" * 64,
        "registry.example/te am",
        "registry.example//team",
        "registry.example/team/",
        "registry.example/",
        "registry.example",
        "/team",
        "registry.example/team:1.2",
        "registry.example:/team",
        "registry.example:99999/team",
        "registry.example:abc/team",
        "registry..example/team",
        "-registry.example/team",
        "registry.example/..",
        "registry.example/team/..",
    ],
)
def test_a_malformed_entry_denies_the_whole_list(entry):
    allowlist = f"registry.example/team,{entry}"
    reason = policy.check_image(_img("registry.example/team/tool"), allowlist)
    assert reason and VAR in reason and "not valid" in reason
    # the entry's text never reaches the message
    assert entry not in reason


@pytest.mark.parametrize(
    "allowlist, image",
    [
        # an image with no registry host is on docker.io, and a one-component repository
        # there is under library/, as Docker reads them
        ("docker.io/acme", "acme/tool"),
        ("docker.io/acme", "docker.io/acme/tool"),
        ("docker.io/library", "ubuntu"),
        ("docker.io/library", "docker.io/ubuntu"),
        ("docker.io/library", "acme"),
        ("docker.io/library/ubuntu", "ubuntu"),
        ("DOCKER.IO/library", "ubuntu"),
        # an entry with no registry host is on docker.io as well
        ("acme/tool", "acme/tool"),
        ("acme/tool", "docker.io/acme/tool"),
        ("acme/tool", "acme/tool/sub"),
        # a first component with a dot, a colon or the name localhost is a host
        ("localhost/x", "localhost/x/y"),
        ("localhost:5000/x", "localhost:5000/x/y"),
    ],
)
def test_docker_hub_names_are_read_as_docker_reads_them(allowlist, image):
    assert policy.check_image(_img(image), allowlist) is None


@pytest.mark.parametrize(
    "allowlist, image",
    [
        ("docker.io/acme", "acme"),
        ("docker.io/acme", "docker.io/acme"),
        ("docker.io/library", "acme/tool"),
        ("docker.io/library/ubuntu", "acme"),
        ("acme/tool", "acme/other"),
        ("acme/tool", "registry.example/acme/tool"),
        ("docker.io/acme", "registry.example/acme/tool"),
        # no alias of docker.io is added
        ("index.docker.io/library", "ubuntu"),
        ("docker.io/library", "index.docker.io/library/ubuntu"),
        # a host with a dot or a port is never docker.io
        ("docker.io/acme", "acme.example/tool"),
        ("docker.io/acme", "acme:5000/tool"),
    ],
)
def test_a_one_component_name_is_not_the_org_of_that_name(allowlist, image):
    reason = policy.check_image(_img(image), allowlist)
    assert reason and VAR in reason


def test_an_empty_entry_is_malformed():
    reason = policy.check_image(_img("registry.example/team/tool"), "registry.example/team,")
    assert reason and "not valid" in reason
    reason = policy.check_image(_img("registry.example/team/tool"), ",registry.example/team")
    assert reason and "not valid" in reason


def test_more_than_twenty_entries_deny_everything():
    entries = [f"registry.example/team{i}" for i in range(21)]
    reason = policy.check_image(_img("registry.example/team0/tool"), ",".join(entries))
    assert reason and "not valid" in reason and "20" in reason
    ok = policy.check_image(_img("registry.example/team0/tool"), ",".join(entries[:20]))
    assert ok is None


def test_a_secret_looking_part_of_an_entry_is_never_printed():
    entry = "@".join(["user:hunter2token", "registry.example/team"])  # pragma: allowlist secret
    reason = policy.check_image(_img("registry.example/team/tool"), entry)
    assert reason and "hunter2token" not in reason and "registry.example" not in reason


@pytest.mark.parametrize(
    "image",
    [
        "registry.example/team/tool",
        "registry.example/team/tool:1.2",
        "registry.example/team/tool@sha256:abc",
        "not an image",
        "",
    ],
)
def test_an_image_that_is_not_pinned_by_digest_is_refused(image):
    reason = policy.check_image(image, "registry.example/team")
    assert reason and "digest" in reason


def test_the_environment_is_read_when_no_list_is_given(monkeypatch):
    monkeypatch.delenv(VAR, raising=False)
    assert policy.check_image(_img("registry.example/team/tool"))
    monkeypatch.setenv(VAR, "registry.example/team")
    assert policy.check_image(_img("registry.example/team/tool")) is None
    monkeypatch.setenv(VAR, "")
    assert policy.check_image(_img("registry.example/team/tool"))


def test_the_module_imports_only_the_standard_library():
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(policy))
    roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            roots.add((node.module or "").split(".")[0])
    assert roots <= {"__future__", "os", "re", "typing", "dataclasses", "collections"}
