# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""State on an S3-compatible store: what ``tofu init`` is told, and when it refuses.

OpenTofu's S3 backend checks the caller against STS, the region and the account, and addresses
buckets by virtual host, none of which MinIO, Ceph or SeaweedFS serve. Its endpoint comes from the
environment, but the four switches that turn those off have no environment variable, so forge-cli
passes them as ``-backend-config`` flags at init for a custom endpoint, and records the endpoint
its state was initialised at so that a later run with another endpoint is refused instead of
reading an empty state under the same bucket and key (``iac/s3_endpoint.py``).
"""

from __future__ import annotations

import json
import logging
import os
import stat
import types
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from fluid_build.credentials.protected_env import is_protected_env_key
from fluid_build.iac import runner
from fluid_build.iac import s3_endpoint as s3
from fluid_build.iac.backend import parse_backend

pytestmark = pytest.mark.unit

MINIO = "http://127.0.0.1:9000"
LOCK = "-backend-config=use_lockfile=true"
SWITCHES = [
    "-backend-config=use_path_style=true",
    "-backend-config=skip_credentials_validation=true",
    "-backend-config=skip_region_validation=true",
    "-backend-config=skip_requesting_account_id=true",
]
REGION = "-backend-config=region=us-east-1"
MODULE = {"s3": {"bucket": "state-bucket", "key": "fluid/library.loans_v1/terraform.tfstate"}}


def _record(root, endpoint, *, bucket=MODULE["s3"]["bucket"], key=MODULE["s3"]["key"]):
    """The endpoint record of a workdir whose state is this module's (or another bucket/key)."""
    s3.write_fingerprint(str(root), endpoint, bucket, key)


def _recorded_endpoint(root):
    record = s3.read_fingerprint(str(root))
    return None if record is None else record["endpoint"]


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for name in (
        *s3.ENDPOINT_ENV_VARS,
        s3.IGNORE_ENV,
        *s3.REGION_ENV_VARS,
        "FLUID_TOFU_S3_LOCKFILE",
    ):
        monkeypatch.delenv(name, raising=False)
    s3._warned.clear()


# ── Reading the endpoint ────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "env, expected",
    [
        ({}, None),
        ({"AWS_ENDPOINT_URL_S3": MINIO}, MINIO),
        ({"AWS_ENDPOINT_URL_S3": f"{MINIO}/"}, MINIO),
        (
            {"AWS_ENDPOINT_URL": "https://minio.library.example.org"},
            "https://minio.library.example.org",
        ),
        (
            {"AWS_ENDPOINT_URL_S3": "https://Store.Example.ORG:8443/s3/"},
            "https://store.example.org:8443/s3",
        ),
        ({"AWS_ENDPOINT_URL_S3": "http://[::1]:9000"}, "http://[::1]:9000"),
        # The S3-specific variable wins, as in the SDKs.
        ({"AWS_ENDPOINT_URL_S3": MINIO, "AWS_ENDPOINT_URL": "http://other:1"}, MINIO),
        # Another service's endpoint says nothing about where state lives.
        ({"AWS_ENDPOINT_URL_GLUE": "http://glue.local:4566"}, None),
        ({"AWS_ENDPOINT_URL_STS": MINIO, "AWS_ENDPOINT_URL_DYNAMODB": MINIO}, None),
        # AWS's own hosts: no custom store, so the backend keeps its checks.
        ({"AWS_ENDPOINT_URL_S3": "https://s3.eu-west-1.amazonaws.com"}, None),
        ({"AWS_ENDPOINT_URL": "https://bucket.vpce-0a1b.s3.us-east-1.vpce.amazonaws.com"}, None),
        ({"AWS_ENDPOINT_URL_S3": "https://s3.cn-north-1.amazonaws.com.cn"}, None),
        # The SDKs' switch that turns every configured endpoint off.
        ({"AWS_ENDPOINT_URL_S3": MINIO, "AWS_IGNORE_CONFIGURED_ENDPOINT_URLS": "true"}, None),
        ({"AWS_ENDPOINT_URL_S3": MINIO, "AWS_IGNORE_CONFIGURED_ENDPOINT_URLS": " TRUE "}, None),
        ({"AWS_ENDPOINT_URL_S3": MINIO, "AWS_IGNORE_CONFIGURED_ENDPOINT_URLS": "false"}, MINIO),
        ({"AWS_ENDPOINT_URL_S3": "  ", "AWS_ENDPOINT_URL": MINIO}, MINIO),
    ],
)
def test_the_endpoint_comes_from_the_s3_or_global_variable_only(env, expected):
    assert s3.s3_endpoint(env) == expected


@pytest.mark.parametrize(
    "value",
    [
        "http://admin:hunter2@127.0.0.1:9000",  # pragma: allowlist secret
        "http://admin@127.0.0.1:9000",
        "https://:hunter2@minio.example.org",
        "ftp://minio.example.org",
        "s3://bucket",
        "file:///var/run/store",
        "minio.example.org:9000",
        "http://",
        "http://minio.example.org:99999",
        "http://minio.example.org:9000?token=hunter2",
        "http://minio.example.org:9000/#hunter2",
        "http://minio.example.org/${hunter2}",
        'http://minio.example.org/"',
        "http://minio.example.org/\\x",
        "http://minio.example.org:9000/a b",
    ],
)
def test_an_endpoint_that_cannot_be_used_is_refused_without_being_shown(value):
    with pytest.raises(s3.S3EndpointError) as refused:
        s3.s3_endpoint({"AWS_ENDPOINT_URL_S3": value})
    message = str(refused.value)
    assert "AWS_ENDPOINT_URL_S3" in message and "hunter2" not in message and value not in message
    assert "Set it to the store's address" in message


def test_http_to_a_host_that_is_not_loopback_warns_once(caplog):
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            assert s3.s3_endpoint({"AWS_ENDPOINT_URL_S3": "http://minio.library.example.org:9000"})
    assert caplog.text.count("s3_state_endpoint_cleartext") == 1
    assert "unencrypted" in caplog.text


@pytest.mark.parametrize(
    "value",
    [
        MINIO,
        "http://localhost:9000",
        "http://[::1]:9000",
        "https://minio.example.org",
    ],
)
def test_loopback_and_https_endpoints_do_not_warn(value, caplog):
    with caplog.at_level(logging.WARNING):
        assert s3.s3_endpoint({"AWS_ENDPOINT_URL_S3": value})
    assert "cleartext" not in caplog.text


def test_a_project_dotenv_cannot_set_the_endpoint_the_gate_reads():
    # The gate is the operator's environment: every variable it reads is protected from a
    # project .env (credentials/protected_env.py), so a checked-out repository cannot point the
    # state, or switch off its credential checks.
    for name in (*s3.ENDPOINT_ENV_VARS, s3.IGNORE_ENV):
        assert is_protected_env_key(name), name


@pytest.mark.parametrize(
    "module_region, env, expected",
    [
        (None, {}, True),
        ("", {}, True),
        ("eu-west-1", {}, False),
        (None, {"AWS_REGION": "eu-west-1"}, False),
        (None, {"AWS_DEFAULT_REGION": "ap-south-1"}, False),
        (None, {"AWS_REGION": "  "}, True),
    ],
)
def test_a_region_is_defaulted_only_when_nothing_names_one(module_region, env, expected):
    settings = s3.init_settings(MINIO, module_region, env)
    assert ("region" in settings) is expected
    assert settings["use_path_style"] is True and len(settings) == 4 + int(expected)


def test_no_endpoint_adds_nothing_not_even_a_region():
    assert s3.init_settings(None, None, {}) == {}


# ── tofu init ───────────────────────────────────────────────────────────────
class Init:
    """``runner.tofu_init`` against a fake ``tofu``: the arguments it was given."""

    def __init__(self, monkeypatch, root: Path, *, succeeds: bool = True) -> None:
        self.root = root
        self.calls: List[List[str]] = []
        monkeypatch.setattr(runner, "tofu_version", lambda: (1, 13, 1))

        def fake(args, **_):
            self.calls.append(list(args))
            return runner.TofuResult("init", 0 if succeeds else 1, "", "", [])

        monkeypatch.setattr(runner, "_run", fake)

    def module(self, backend: Optional[Dict[str, Any]] = None) -> bytes:
        document = {"terraform": {"backend": MODULE if backend is None else backend}}
        text = json.dumps(document, indent=2, sort_keys=True)
        (self.root / "main.tf.json").write_text(text, encoding="utf-8")
        return text.encode()

    def recorded(self, config: Dict[str, Any], kind: str = "s3") -> None:
        (self.root / ".terraform").mkdir(exist_ok=True)
        (self.root / ".terraform" / "terraform.tfstate").write_text(
            json.dumps({"backend": {"type": kind, "config": config}})
        )

    def run(self, env: Optional[Dict[str, str]] = None, **kwargs: Any):
        result = runner.tofu_init(str(self.root), env=env or {}, **kwargs)
        return result, (self.calls[-1] if self.calls else None)


@pytest.fixture
def init(monkeypatch, tmp_path) -> Init:
    return Init(monkeypatch, tmp_path)


def _flags(args: Optional[List[str]]) -> List[str]:
    return [a for a in args or [] if a.startswith("-backend-config=") or a == "-reconfigure"]


def test_no_endpoint_gives_the_lockfile_flag_and_nothing_else(init):
    init.module()
    _, args = init.run()
    assert _flags(args) == [LOCK]
    assert _recorded_endpoint(init.root) == ""  # recorded as AWS S3, so a later one is seen


@pytest.mark.parametrize("variable", ["AWS_ENDPOINT_URL_S3", "AWS_ENDPOINT_URL"])
def test_a_custom_endpoint_gives_the_switches_and_a_default_region(init, variable):
    before = init.module()
    _, args = init.run({variable: MINIO})
    assert _flags(args) == [LOCK, *SWITCHES, REGION]
    # The endpoint itself stays in the environment, where tofu reads it; the module is as it was.
    assert not any("endpoint" in a for a in args)
    assert (init.root / "main.tf.json").read_bytes() == before


def test_a_region_in_the_module_or_the_environment_is_left_alone(init):
    init.module({"s3": {**MODULE["s3"], "region": "eu-west-1"}})
    assert _flags(init.run({"AWS_ENDPOINT_URL_S3": MINIO})[1]) == [LOCK, *SWITCHES]
    init.module()
    env = {"AWS_ENDPOINT_URL_S3": MINIO, "AWS_REGION": "eu-north-1"}
    assert _flags(init.run(env)[1]) == [LOCK, *SWITCHES]


@pytest.mark.parametrize(
    "env",
    [
        {"AWS_ENDPOINT_URL_GLUE": "http://glue.local:4566"},
        {"AWS_ENDPOINT_URL_S3": "https://s3.us-east-1.amazonaws.com"},
        {"AWS_ENDPOINT_URL_S3": MINIO, "AWS_IGNORE_CONFIGURED_ENDPOINT_URLS": "true"},
    ],
    ids=["another service", "AWS's own host", "ignored"],
)
def test_state_on_real_aws_keeps_its_credential_checks(init, env):
    init.module()
    assert _flags(init.run(env)[1]) == [LOCK]


@pytest.mark.parametrize(
    "value",
    [
        "http://admin:hunter2@127.0.0.1:9000",  # pragma: allowlist secret
        "ftp://127.0.0.1:9000",
        "http://",
    ],
)
def test_an_unusable_endpoint_fails_the_init_before_tofu_runs(init, value):
    init.module()
    result, args = init.run({"AWS_ENDPOINT_URL_S3": value})
    assert args is None and not result.ok and result.returncode == 2
    assert "AWS_ENDPOINT_URL_S3" in result.stderr and "hunter2" not in result.stderr
    assert not (init.root / s3.FINGERPRINT_FILE).exists()


def test_the_lockfile_opt_out_does_not_drop_the_switches(init, monkeypatch):
    monkeypatch.setenv("FLUID_TOFU_S3_LOCKFILE", "0")
    init.module()
    assert _flags(init.run({"AWS_ENDPOINT_URL_S3": MINIO})[1]) == [*SWITCHES, REGION]


def test_gcs_and_local_state_take_no_endpoint_switches(init):
    init.module({"gcs": {"bucket": "b", "prefix": "p"}})
    assert _flags(init.run({"AWS_ENDPOINT_URL_S3": MINIO})[1]) == []
    (init.root / "main.tf.json").write_text(json.dumps({"terraform": {}}))
    assert _flags(init.run({"AWS_ENDPOINT_URL_S3": MINIO})[1]) == []
    assert not (init.root / s3.FINGERPRINT_FILE).exists()


def test_the_backend_block_a_spec_gives_is_unchanged_by_all_of_it():
    # The apply broker's tests assert this block (tests/test_apply_broker_state.py): the switches
    # are init flags, never part of it.
    assert parse_backend("s3://state-bucket/fluid/x/terraform.tfstate?region=eu-west-1") == {
        "s3": {
            "bucket": "state-bucket",
            "key": "fluid/x/terraform.tfstate",
            "region": "eu-west-1",
        }
    }
    assert parse_backend("s3://b/k") == {"s3": {"bucket": "b", "key": "k"}}


# ── The endpoint a workdir's state lives at ─────────────────────────────────
RECORDED = {
    **MODULE["s3"],
    "use_lockfile": True,
    **{k: v for k, v in s3.SWITCHES},
    "region": "us-east-1",
}


def test_the_endpoint_is_recorded_after_a_good_init_and_not_after_a_failed_one(
    monkeypatch, tmp_path
):
    failing = Init(monkeypatch, tmp_path, succeeds=False)
    failing.module()
    failing.run({"AWS_ENDPOINT_URL_S3": MINIO})
    assert not (tmp_path / s3.FINGERPRINT_FILE).exists()
    working = Init(monkeypatch, tmp_path)
    working.run({"AWS_ENDPOINT_URL_S3": MINIO})
    assert _recorded_endpoint(tmp_path) == MINIO
    mode = stat.S_IMODE(os.stat(tmp_path / s3.FINGERPRINT_FILE).st_mode)
    assert mode & 0o077 == 0


def test_an_unchanged_endpoint_and_switch_set_adds_no_reconfigure(init):
    init.module()
    init.recorded(RECORDED)
    _record(init.root, MINIO)
    assert _flags(init.run({"AWS_ENDPOINT_URL_S3": MINIO})[1]) == [LOCK, *SWITCHES, REGION]


def test_an_unchanged_endpoint_with_a_changed_switch_set_reconfigures(init):
    init.module()
    older = {k: v for k, v in RECORDED.items() if k != "skip_requesting_account_id"}
    init.recorded(older)
    _record(init.root, MINIO)
    args = init.run({"AWS_ENDPOINT_URL_S3": MINIO})[1]
    assert _flags(args) == [LOCK, *SWITCHES, REGION, "-reconfigure"]


def test_a_reconfigure_never_rides_along_with_a_force_copy(init):
    init.module()
    init.recorded({k: v for k, v in RECORDED.items() if k != "use_path_style"})
    _record(init.root, MINIO)
    args = init.run({"AWS_ENDPOINT_URL_S3": MINIO}, force_copy=True)[1]
    assert "-reconfigure" not in args and "-force-copy" in args


@pytest.mark.parametrize(
    "before, now",
    [
        (MINIO, "http://127.0.0.1:9100"),
        (MINIO, None),
        ("", MINIO),
        (MINIO, "https://minio.library.example.org"),
    ],
    ids=["another host", "removed", "added", "another scheme"],
)
@pytest.mark.parametrize("kwargs", [{}, {"force_copy": True}, {"reconfigure": True}])
def test_a_changed_endpoint_under_the_same_bucket_and_key_is_refused(init, before, now, kwargs):
    init.module()
    init.recorded(RECORDED)
    _record(init.root, before)
    env = {"AWS_ENDPOINT_URL_S3": now} if now else {}
    result, args = init.run(env, **kwargs)
    assert args is None and not result.ok
    message = result.stderr
    assert (before or "AWS S3") in message and (now or "AWS S3") in message
    assert s3.FINGERPRINT_FILE in message and "it is a separate state" in message
    assert "empty state" in message and len(message) <= 500  # what ``fluid diff`` keeps
    # What it protects: the record is not rewritten to bless the new endpoint.
    assert _recorded_endpoint(init.root) == before


def test_a_workdir_older_than_the_record_adopts_the_endpoint_it_is_given(init):
    # State kept through an S3 gateway works today; forge-cli must not refuse it on upgrade.
    init.module()
    init.recorded({**MODULE["s3"], "use_lockfile": True})
    assert _recorded_endpoint(init.root) is None
    result, args = init.run({"AWS_ENDPOINT_URL_S3": "https://s3.gateway.library.example.org"})
    assert result.ok and "-reconfigure" in args
    assert _recorded_endpoint(init.root) == "https://s3.gateway.library.example.org"


def test_a_record_for_another_bucket_or_key_is_not_this_guard_s_business(init):
    init.module()
    init.recorded({**RECORDED, "key": "fluid/other/terraform.tfstate"})
    _record(init.root, MINIO, key="fluid/other/terraform.tfstate")
    result, args = init.run({"AWS_ENDPOINT_URL_S3": "http://127.0.0.1:9100"})
    assert result.ok and "-reconfigure" not in args
    # The record is of the state it just initialised.
    assert s3.read_fingerprint(str(init.root)) == {
        "endpoint": "http://127.0.0.1:9100",
        **{"bucket": MODULE["s3"]["bucket"], "key": MODULE["s3"]["key"]},
    }


def test_the_record_still_guards_when_the_terraform_directory_is_gone(init):
    # ``rm -rf .terraform``, or a cache that restores the workdir without it: the record names
    # the bucket and key, so the guard does not depend on what tofu recorded.
    init.module()
    _record(init.root, MINIO)
    result, args = init.run({"AWS_ENDPOINT_URL_S3": "http://127.0.0.1:9100"})
    assert args is None and not result.ok and "empty state" in result.stderr
    assert _recorded_endpoint(init.root) == MINIO


def test_a_state_move_between_keys_on_one_store_is_not_refused(init):
    # The scratch directory of ``state_migration`` runs init twice, then once with force_copy,
    # against one endpoint: the guard sees the same one every time.
    init.module()
    for kwargs in ({}, {"force_copy": True}):
        result, _ = init.run({"AWS_ENDPOINT_URL_S3": MINIO}, **kwargs)
        assert result.ok
        init.recorded(RECORDED)


def test_a_default_region_that_the_environment_now_names_is_let_go_with_a_reconfigure(init):
    # First init at the store with no region anywhere: ``region=us-east-1`` was passed and
    # recorded. Exporting AWS_REGION afterwards stops passing it, and tofu refuses a changed
    # backend config without -reconfigure.
    init.module()
    init.recorded(RECORDED)
    _record(init.root, MINIO)
    env = {"AWS_ENDPOINT_URL_S3": MINIO, "AWS_REGION": "eu-west-1"}
    assert _flags(init.run(env)[1]) == [LOCK, *SWITCHES, "-reconfigure"]


def test_switches_recorded_for_an_endpoint_that_is_gone_are_let_go_with_a_reconfigure(init):
    # No record (deleted as the refusal says): the state is now on AWS S3 and no endpoint is set.
    init.module()
    init.recorded(RECORDED)
    assert _flags(init.run({})[1]) == [LOCK, "-reconfigure"]


@pytest.mark.parametrize(
    "value, expected",
    [
        ("http://minio.library.example.org:80", "http://minio.library.example.org"),
        ("https://minio.library.example.org:443/", "https://minio.library.example.org"),
        ("http://minio.library.example.org:8080", "http://minio.library.example.org:8080"),
        ("https://minio.library.example.org:80", "https://minio.library.example.org:80"),
        ("https://Store.Library.Example.ORG./", "https://store.library.example.org"),
    ],
)
def test_one_endpoint_written_two_ways_is_one_endpoint(value, expected, caplog):
    assert s3.s3_endpoint({"AWS_ENDPOINT_URL_S3": value}) == expected


@pytest.mark.parametrize(
    "value",
    [
        "https://s3.amazonaws.com.",
        "https://s3.us-east-1.amazonaws.com:443",
        "https://s3.eusc-de-east-1.amazonaws.eu",
        "https://s3.us-east-1.api.aws",
        "https://amazonaws.com",
    ],
)
def test_every_aws_domain_is_aws_however_it_is_written(value):
    assert s3.s3_endpoint({"AWS_ENDPOINT_URL_S3": value}) is None


@pytest.mark.parametrize(
    "content",
    [
        "[" * 200_000,
        "x" * 100_000,
        "[]",
        '{"endpoint": 1, "bucket": "b", "key": "k"}',
        "{}",
        "\x00",
        # An endpoint is printed in the refusal: a planted record cannot carry a terminal escape.
        json.dumps({"endpoint": "\x1b[2J\x1b]0;x\x07", "bucket": "b", "key": "k"}),
        json.dumps({"endpoint": "http://h/ x", "bucket": "b", "key": "k"}),
    ],
    ids=[
        "nested",
        "huge",
        "not an object",
        "wrong type",
        "empty object",
        "binary",
        "terminal escape",
        "space",
    ],
)
def test_a_record_that_is_not_ours_reads_as_no_record(tmp_path, content):
    (tmp_path / s3.FINGERPRINT_FILE).write_text(content, encoding="utf-8")
    assert s3.read_fingerprint(str(tmp_path)) is None


def test_a_record_that_cannot_be_written_leaves_nothing_behind(tmp_path):
    (tmp_path / s3.FINGERPRINT_FILE).mkdir()  # os.replace onto a directory fails
    s3.write_fingerprint(str(tmp_path), MINIO, "b", "k")
    assert sorted(path.name for path in tmp_path.iterdir()) == [s3.FINGERPRINT_FILE]


# ── The preflight's look at the state bucket ────────────────────────────────
def test_the_preflight_addresses_the_state_bucket_by_path_for_a_custom_endpoint(monkeypatch):
    # botocore's default is <bucket>.<host>, which a store with no wildcard DNS does not serve.
    from fluid_build.cli import _preflight

    seen: Dict[str, Any] = {}

    def client(service, *, path_style=False):
        seen["path_style"] = path_style
        return types.SimpleNamespace(head_bucket=lambda Bucket: seen.update(bucket=Bucket))

    monkeypatch.setattr(_preflight, "_aws_client", client)

    monkeypatch.setenv("AWS_ENDPOINT_URL_S3", "https://minio.library.example.org")
    assert _preflight._backend_reachable("s3://state-bucket/k") == "state bucket readable"
    assert seen == {"path_style": True, "bucket": "state-bucket"}

    monkeypatch.delenv("AWS_ENDPOINT_URL_S3")
    _preflight._backend_reachable("s3://state-bucket/k")
    assert seen["path_style"] is False
    monkeypatch.setenv("AWS_ENDPOINT_URL_S3", "https://s3.eu-west-1.amazonaws.com")
    _preflight._backend_reachable("s3://state-bucket/k")
    assert seen["path_style"] is False


def test_the_preflight_refuses_an_endpoint_state_cannot_use(monkeypatch):
    from fluid_build.cli import _preflight

    monkeypatch.setattr(_preflight, "_aws_client", lambda *a, **k: pytest.fail("no client"))
    monkeypatch.setenv(
        "AWS_ENDPOINT_URL_S3",
        "http://admin:hunter2@minio.library.example.org",  # pragma: allowlist secret
    )
    with pytest.raises(s3.S3EndpointError, match="holds no credentials"):
        _preflight._backend_reachable("s3://state-bucket/k")


def test_the_doctor_row_says_what_is_wrong_with_the_endpoint_and_how_to_fix_it(monkeypatch):
    from fluid_build.cli import _preflight

    monkeypatch.setenv("AWS_ENDPOINT_URL_S3", "ftp://minio.library.example.org")
    row = _preflight._check("state-backend", lambda: _preflight._backend_reachable("s3://b/k"))
    assert row["status"] == "failed"
    assert "AWS_ENDPOINT_URL_S3 is not an http(s) URL" in row["detail"]
    assert "ftp://" not in row["detail"]


def test_the_first_record_says_so_once_and_the_file_holds_no_credential(init, caplog, monkeypatch):
    # An operator can see when protection began; the line echoes no URL, and the file holds the
    # normalised endpoint, the bucket and the key, and nothing else.
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "hunter2-secret-key")  # pragma: allowlist secret
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIDHUNTER2")
    init.module()
    env = {
        "AWS_ENDPOINT_URL_S3": "http://127.0.0.1:9000",
        "AWS_SECRET_ACCESS_KEY": "hunter2-secret-key",  # pragma: allowlist secret
    }
    with caplog.at_level(logging.INFO, logger="fluid_build.iac.runner"):
        assert init.run(env)[0].ok
        assert init.run(env)[0].ok
    lines = [r for r in caplog.records if "s3_endpoint_recorded" in r.getMessage()]
    assert len(lines) == 1, "said at the first record only"
    assert "127.0.0.1" not in lines[0].getMessage() and "hunter2" not in lines[0].getMessage()
    document = json.loads((init.root / s3.FINGERPRINT_FILE).read_text())
    assert document == {
        "endpoint": "http://127.0.0.1:9000",
        "bucket": MODULE["s3"]["bucket"],
        "key": MODULE["s3"]["key"],
    }
    assert "hunter2" not in (init.root / s3.FINGERPRINT_FILE).read_text()
