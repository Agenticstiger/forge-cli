# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The cloud target a saved plan is bound to, read as each provider reads it.

No cloud SDK or network: boto3 and google-auth are stand-ins put into
``sys.modules`` for one test, and the module-level seams are patched.
"""

from __future__ import annotations

import json
import logging
import sys
import types
from typing import Any, Dict

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.iac import target_identity as ti

pytestmark = [pytest.mark.unit]


def _module(provider: str, **settings: Any) -> Dict[str, Any]:
    return {"provider": {provider: settings}} if settings else {}


class TestAws:
    def test_account_and_region(self, monkeypatch):
        monkeypatch.setattr(ti, "aws_caller_account", lambda env, region: ("123456789012", ""))
        identity, unread = ti.target_identity("aws", {}, {"AWS_REGION": "eu-west-1"})
        assert identity == {"account": "123456789012", "region": "eu-west-1"}
        assert unread == {}

    @pytest.mark.parametrize(
        "module, env, region",
        [
            (_module("aws", region="eu-central-1"), {"AWS_REGION": "us-east-1"}, "eu-central-1"),
            ({}, {"AWS_REGION": "us-east-1", "AWS_DEFAULT_REGION": "us-west-2"}, "us-east-1"),
            ({}, {"AWS_DEFAULT_REGION": "us-west-2"}, "us-west-2"),
        ],
        ids=["provider-block-wins", "AWS_REGION-before-default", "AWS_DEFAULT_REGION"],
    )
    def test_region_precedence(self, monkeypatch, module, env, region):
        monkeypatch.setattr(ti, "aws_caller_account", lambda env, region: ("1", ""))
        assert ti.target_identity("aws", module, env)[0]["region"] == region

    def test_what_cannot_be_read_says_why(self, monkeypatch):
        monkeypatch.setattr(ti, "aws_caller_account", lambda env, region: ("", "no creds"))
        monkeypatch.setattr(ti, "aws_profile_region", lambda env: "")
        identity, unread = ti.target_identity("aws", {}, {})
        assert identity == {}
        assert unread == {
            "account": "no creds",
            "region": "no provider region, AWS_REGION, AWS_DEFAULT_REGION or region in the profile",
        }

    def test_a_region_set_only_in_the_profile_is_bound(self, monkeypatch):
        # tofu reads the profile's region from the shared config file too.
        seen: Dict[str, Any] = {}

        def account(env, region):
            seen["region"] = region
            return "1", ""

        monkeypatch.setattr(ti, "aws_caller_account", account)
        monkeypatch.setattr(ti, "aws_profile_region", lambda env: "ap-south-1")
        identity, unread = ti.target_identity("aws", {}, {"AWS_PROFILE": "p"})
        assert identity == {"account": "1", "region": "ap-south-1"} and unread == {}
        assert seen["region"] == "ap-south-1"

    def test_the_env_region_wins_over_the_profile(self, monkeypatch):
        monkeypatch.setattr(ti, "aws_caller_account", lambda env, region: ("1", ""))
        monkeypatch.setattr(ti, "aws_profile_region", lambda env: pytest.fail("not read"))
        assert ti.target_identity("aws", {}, {"AWS_REGION": "eu-west-1"})[0]["region"] == (
            "eu-west-1"
        )

    def test_sts_gets_the_runs_own_credentials(self, monkeypatch):
        seen: Dict[str, Any] = {}

        class _Client:
            def get_caller_identity(self):
                return {"Account": "123456789012", "Arn": "arn:aws:iam::123456789012:user/x"}

        class _Session:
            def __init__(self, **kwargs):
                seen["session"] = kwargs

            region_name = "eu-west-1"

            def client(self, name, endpoint_url=None, region_name=None):
                seen["client"] = (name, endpoint_url, region_name)
                return _Client()

        boto3 = types.ModuleType("boto3")
        boto3.session = types.SimpleNamespace(Session=_Session)
        monkeypatch.setitem(sys.modules, "boto3", boto3)
        env = {
            "AWS_ACCESS_KEY_ID": "AKIAEXAMPLE",  # pragma: allowlist secret
            "AWS_SECRET_ACCESS_KEY": "example",  # pragma: allowlist secret
            "AWS_ENDPOINT_URL_STS": "http://localhost:4566",
        }
        assert ti.aws_caller_account(env, "eu-west-1") == ("123456789012", "")
        assert seen["session"]["aws_access_key_id"] == "AKIAEXAMPLE"
        assert seen["session"]["region_name"] == "eu-west-1"
        assert seen["client"] == ("sts", "http://localhost:4566", None)

    def test_an_sts_failure_is_a_reason_named_by_type(self, monkeypatch):
        class _Session:
            def __init__(self, **kwargs):
                pass

            region_name = None

            def client(self, name, endpoint_url=None, region_name=None):
                raise RuntimeError("secret detail that must not be printed")

        boto3 = types.ModuleType("boto3")
        boto3.session = types.SimpleNamespace(Session=_Session)
        monkeypatch.setitem(sys.modules, "boto3", boto3)
        account, why = ti.aws_caller_account({}, None)
        assert account == ""
        assert why == "sts GetCallerIdentity failed (RuntimeError)"

    def test_without_a_region_sts_still_gets_one(self, monkeypatch):
        seen: Dict[str, Any] = {}

        class _Session:
            def __init__(self, **kwargs):
                self.region_name = profile_region

            def client(self, name, endpoint_url=None, region_name=None):
                seen["client_region"] = region_name
                return types.SimpleNamespace(get_caller_identity=lambda: {"Account": "1"})

        boto3 = types.ModuleType("boto3")
        boto3.session = types.SimpleNamespace(Session=_Session)
        monkeypatch.setitem(sys.modules, "boto3", boto3)
        profile_region = None
        assert ti.aws_caller_account({}, None) == ("1", "")
        assert seen["client_region"] == "us-east-1"
        profile_region = "cn-north-1"  # the profile's own region is kept (another partition)
        assert ti.aws_caller_account({}, None) == ("1", "")
        assert seen["client_region"] is None

    @pytest.mark.parametrize(
        "env, profile",
        [
            ({"AWS_PROFILE": "a", "AWS_DEFAULT_PROFILE": "b"}, "a"),
            ({"AWS_DEFAULT_PROFILE": "b"}, "b"),
            ({}, None),
        ],
        ids=["AWS_PROFILE-first", "AWS_DEFAULT_PROFILE", "none"],
    )
    def test_the_profile_is_the_one_tofu_uses(self, monkeypatch, env, profile):
        # The Go SDK reads AWS_PROFILE, then AWS_DEFAULT_PROFILE; botocore the other way
        # round, so the name is passed.
        seen: Dict[str, Any] = {}

        class _Session:
            def __init__(self, **kwargs):
                seen.update(kwargs)

            region_name = "ap-south-1"

            def client(self, name, endpoint_url=None, region_name=None):
                return types.SimpleNamespace(get_caller_identity=lambda: {"Account": "1"})

        boto3 = types.ModuleType("boto3")
        boto3.session = types.SimpleNamespace(Session=_Session)
        monkeypatch.setitem(sys.modules, "boto3", boto3)
        assert ti.aws_caller_account(env, None) == ("1", "")
        assert seen["profile_name"] == profile
        seen.clear()
        assert ti.aws_profile_region(env) == "ap-south-1"
        assert seen["profile_name"] == profile and seen["region_name"] is None

    def test_an_unreadable_profile_is_no_region(self, monkeypatch):
        class _Session:
            def __init__(self, **kwargs):
                raise RuntimeError("ProfileNotFound")

        boto3 = types.ModuleType("boto3")
        boto3.session = types.SimpleNamespace(Session=_Session)
        monkeypatch.setitem(sys.modules, "boto3", boto3)
        assert ti.aws_profile_region({"AWS_PROFILE": "gone"}) == ""
        monkeypatch.setitem(sys.modules, "boto3", None)
        assert ti.aws_profile_region({}) == ""

    def test_without_boto3_it_says_how_to_install_it(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "boto3", None)
        account, why = ti.aws_caller_account({}, None)
        assert account == "" and "data-product-forge[aws]" in why


class TestGcp:
    @pytest.mark.parametrize(
        "module, env, project",
        [
            (_module("google", project="from-block"), {"GOOGLE_PROJECT": "env"}, "from-block"),
            ({}, {"GOOGLE_CLOUD_PROJECT": "b", "GCLOUD_PROJECT": "c"}, "b"),
            ({}, {"GOOGLE_PROJECT": "a", "GOOGLE_CLOUD_PROJECT": "b"}, "a"),
            ({}, {"CLOUDSDK_CORE_PROJECT": "d"}, "d"),
        ],
        ids=["provider-block-wins", "GOOGLE_CLOUD_PROJECT", "GOOGLE_PROJECT-first", "CLOUDSDK"],
    )
    def test_project_precedence(self, module, env, project):
        assert ti.target_identity("gcp", module, env)[0]["project"] == project

    def test_region(self):
        identity, _ = ti.target_identity("gcp", {}, {"GOOGLE_PROJECT": "p", "GCLOUD_REGION": "r"})
        assert identity == {"project": "p", "region": "r"}

    def test_the_credentials_own_project_is_not_read(self, monkeypatch):
        # The provider reads no such default, so binding it would bind the wrong project.
        monkeypatch.setitem(sys.modules, "google.auth", None)
        identity, unread = ti.target_identity("gcp", {}, {})
        assert identity == {}
        assert unread["project"].startswith("no provider project and no GOOGLE_PROJECT")


class TestOtherProviders:
    def test_snowflake_reads_the_names_the_plugin_derives(self):
        identity, unread = ti.target_identity(
            "snowflake",
            {},
            {"SNOWFLAKE_ORGANIZATION_NAME": "myorg", "SNOWFLAKE_ACCOUNT_NAME": "acct1"},
        )
        assert identity == {"organization": "MYORG", "account": "ACCT1"}
        assert unread == {}

    def test_databricks_host_is_normalised(self):
        identity, _ = ti.target_identity(
            "databricks", {}, {"DATABRICKS_HOST": "https://DBC-1.cloud.databricks.com/"}
        )
        assert identity == {"host": "https://dbc-1.cloud.databricks.com"}

    def test_an_unknown_provider_binds_nothing(self):
        assert ti.target_identity("local", {}, {"AWS_REGION": "x"}) == ({}, {})
        assert not ti.has_reader("confluent") and not ti.has_reader("local")
        assert all(ti.has_reader(p) for p in ("aws", "gcp", "snowflake", "databricks", "kafka"))


class TestKafka:
    """A saved Kafka plan carries the brokers it was made for in its provider block, and the
    credentials of the apply are the operator's own (``KAFKA_SASL_*``): without a reader,
    nothing stopped an apply that names other brokers from sending them to the old ones."""

    def test_the_brokers_the_module_names_in_a_fixed_order(self):
        module = _module(
            "kafka", bootstrap_servers=["Kafka-2.example.net:9093", "kafka-1.example.net:9093"]
        )

        identity, unread = ti.target_identity("kafka", module, {})

        assert identity == {"brokers": "kafka-1.example.net:9093,kafka-2.example.net:9093"}
        assert unread == {}

    def test_the_operators_variable_stands_in_when_the_module_names_none(self):
        identity, _ = ti.target_identity(
            "kafka", {}, {"KAFKA_BOOTSTRAP_SERVERS": "b.example.net:9092, a.example.net:9092"}
        )

        assert identity == {"brokers": "a.example.net:9092,b.example.net:9092"}

    def test_the_module_comes_before_the_variable(self):
        module = _module("kafka", bootstrap_servers=["a.example.net:9092"])

        identity, _ = ti.target_identity(
            "kafka", module, {"KAFKA_BOOTSTRAP_SERVERS": "b.example.net:9092"}
        )

        assert identity == {"brokers": "a.example.net:9092"}

    @pytest.mark.parametrize(
        "entry",
        [
            "alice:hunter2" + "@" + "broker.example.net:9092",  # pragma: allowlist secret
            "broker.example.net:9092/path",
            "broker example.net:9092",
            "broker.example.net:99999",
            "alice:hunter2:9092",  # pragma: allowlist secret
        ],
        ids=["userinfo", "path", "space", "port", "colons that are no address"],
    )
    def test_an_entry_that_is_not_host_and_port_is_never_recorded_or_named(self, entry):
        """It may hold a credential: the reader reports the brokers as unreadable and keeps
        the entry out of the identity and out of the reason."""
        by_module = ti.target_identity("kafka", _module("kafka", bootstrap_servers=[entry]), {})
        by_variable = ti.target_identity(
            "kafka", {}, {"KAFKA_BOOTSTRAP_SERVERS": f"a:9092,{entry}"}
        )

        for identity, unread in (by_module, by_variable):
            assert identity == {}
            assert unread == {"brokers": "a bootstrap server entry is not host:port"}
            assert "hunter2" not in repr((identity, unread))

    @pytest.mark.parametrize("entry", ["::1", "[::1]:9092", "localhost", "Kafka-1.example.net"])
    def test_a_host_an_address_or_a_bracketed_address_is_a_broker(self, entry):
        identity, unread = ti.target_identity(
            "kafka", _module("kafka", bootstrap_servers=[entry]), {}
        )

        assert identity == {"brokers": entry.lower()} and unread == {}

    def test_a_list_entry_that_is_not_text_is_never_taken_for_a_broker(self):
        module = _module("kafka", bootstrap_servers=["a:9092", None, 7])

        assert ti.target_identity("kafka", module, {}) == (
            {},
            {"brokers": "a bootstrap server entry is not host:port"},
        )

    def test_what_cannot_be_read_says_why(self):
        identity, unread = ti.target_identity("kafka", {}, {})

        assert identity == {}
        assert set(unread) == {"brokers"} and "KAFKA_BOOTSTRAP_SERVERS" in unread["brokers"]

    def test_other_brokers_are_a_change_and_the_same_in_another_order_are_not(self):
        assert ti.compare({"brokers": "a:9092"}, {"brokers": "b:9092"}) == (["brokers"], [])
        first = ti.target_identity("kafka", _module("kafka", bootstrap_servers=["b:1", "a:1"]), {})
        again = ti.target_identity("kafka", _module("kafka", bootstrap_servers=["a:1", "B:1"]), {})
        assert ti.compare(first[0], again[0]) == ([], [])

    def test_describe_names_the_brokers(self):
        assert ti.describe("kafka", {"brokers": "a:9092,b:9092"}) == "kafka brokers a:9092,b:9092"


class TestAKafkaPlanIsBoundToItsBrokers:
    """Through the engine: the saved plan records the brokers, and the apply refuses others."""

    @staticmethod
    def _engine(monkeypatch, tmp_path, brokers):
        eng = types.SimpleNamespace(
            provider="kafka",
            module=json.dumps({"provider": {"kafka": {"bootstrap_servers": brokers}}}),
            env={},
            target=types.SimpleNamespace(backend=None),
            workdir=str(tmp_path),
        )
        monkeypatch.setattr(engine.runner, "tofu_version", lambda: (1, 13, 1))
        monkeypatch.setattr(engine, "_locked_providers", lambda workdir: {})
        return eng

    def test_the_target_record_holds_the_brokers(self, monkeypatch, tmp_path):
        eng = self._engine(monkeypatch, tmp_path, ["kafka-1.example.net:9093"])

        assert engine._target_record(eng)["identity"] == {"brokers": "kafka-1.example.net:9093"}

    def test_an_apply_that_names_other_brokers_is_refused_before_anything_runs(
        self, monkeypatch, tmp_path
    ):
        planned = self._engine(monkeypatch, tmp_path, ["kafka-1.example.net:9093"])
        record = {"target": engine._target_record(planned)}
        applying = self._engine(monkeypatch, tmp_path, ["other.example.net:9093"])

        with pytest.raises(engine.CLIError) as refused:
            engine._refuse_another_target(
                applying, types.SimpleNamespace(), logging.getLogger("t"), record
            )

        assert refused.value.event == "apply_plan_digest_tofu_plan_target_mismatch"
        text = str(refused.value.context["error"])
        assert "kafka brokers kafka-1.example.net:9093" in text and "other.example.net:9093" in text

    def test_an_apply_that_names_the_same_brokers_goes_on(self, monkeypatch, tmp_path):
        planned = self._engine(monkeypatch, tmp_path, ["b.example.net:9093", "a.example.net:9093"])
        record = {"target": engine._target_record(planned)}
        applying = self._engine(monkeypatch, tmp_path, ["a.example.net:9093", "b.example.net:9093"])

        engine._refuse_another_target(
            applying, types.SimpleNamespace(), logging.getLogger("t"), record
        )

    def test_an_apply_that_cannot_read_the_brokers_is_refused(self, monkeypatch, tmp_path):
        planned = self._engine(monkeypatch, tmp_path, ["kafka-1.example.net:9093"])
        record = {"target": engine._target_record(planned)}
        applying = self._engine(monkeypatch, tmp_path, [])

        with pytest.raises(engine.CLIError) as refused:
            engine._refuse_another_target(
                applying, types.SimpleNamespace(), logging.getLogger("t"), record
            )

        assert refused.value.event == "apply_plan_digest_tofu_plan_target_unverified"


class TestCompareAndDescribe:
    def test_changed_and_unverified(self):
        recorded = {"account": "1", "region": "eu-west-1"}
        assert ti.compare(recorded, {"account": "2", "region": "eu-west-1"}) == (["account"], [])
        assert ti.compare(recorded, {"account": "1"}) == ([], ["region"])

    def test_a_field_read_only_now_is_not_compared(self):
        assert ti.compare({"account": "1"}, {"account": "1", "region": "x"}) == ([], [])

    def test_describe(self):
        assert ti.describe("aws", {"region": "eu-west-1", "account": "1"}) == (
            "aws account 1, region eu-west-1"
        )
        assert ti.describe("local", {}) == "local (no target fields bound)"


_LOCK = """# This file is maintained automatically by "tofu init".
provider "registry.opentofu.org/hashicorp/aws" {
  version     = "6.73.0"
  constraints = ">= 6.0.0"
  hashes = [
    "h1:abc=",
  ]
}

provider "registry.opentofu.org/hashicorp/null" {
  version = "3.3.2"
  hashes = [
    "h1:def=",
  ]
}
"""


class TestLockedProviders:
    def test_reads_each_provider_and_its_version(self, tmp_path):
        (tmp_path / ".terraform.lock.hcl").write_text(_LOCK, encoding="utf-8")
        assert engine._locked_providers(str(tmp_path)) == {
            "registry.opentofu.org/hashicorp/aws": "6.73.0",
            "registry.opentofu.org/hashicorp/null": "3.3.2",
        }

    def test_no_lock_is_no_providers(self, tmp_path):
        assert engine._locked_providers(str(tmp_path)) == {}
