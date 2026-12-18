# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The live tiers' names, sweeps and Snowflake sign-in, without any cloud.

Concurrent live runs share one account, so a sweep must drop only its own run's objects
and other runs' stale ones (``tests/iac/_live_names.py``). These tests run the sweeps
over fake listings, and read the key pair the way the verification connection does.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import pytest

from ._live_names import DEFAULT_SWEEP_AFTER, LiveNames, live_prefix, sweep_after
from ._live_snowflake import (
    LiveSnowflakeKeyError,
    connect_kwargs,
    missing_settings,
    snowflake_account,
)
from ._live_sweep import BOOTSTRAP_TAG, sweep_aws, sweep_gcp, sweep_snowflake

pytestmark = [pytest.mark.unit]

NOW = datetime(2026, 12, 14, 21, 0, tzinfo=timezone.utc)
FRESH = NOW - timedelta(minutes=20)
STALE = NOW - timedelta(hours=13)


def _names(run: str, prefix: str = "fluid-iactest") -> LiveNames:
    return LiveNames(prefix=prefix, run=run)


# ---------------------------------------------------------------------------
# Names and the stale rule
# ---------------------------------------------------------------------------


class TestPrefix:
    def test_default(self):
        assert live_prefix({}) == "fluid-iactest"

    @pytest.mark.parametrize(
        "raw, folded",
        [
            ("fluid-lane-docs", "fluid-lane-docs"),
            ("FLUID_lane_x", "fluid-lane-x"),
            ("  fluid--lane..x  ", "fluid-lane-x"),
            ("-_-", "fluid-iactest"),
            ("prod-data", "fluid-prod-data"),
            ("a" * 40, "fluid-" + "a" * 18),
        ],
    )
    def test_an_operator_prefix_is_folded_into_the_bucket_alphabet(self, raw, folded):
        assert live_prefix({"FLUID_IAC_LIVE_NAME_PREFIX": raw}) == folded


class TestSweepAfter:
    def test_default_is_twelve_hours(self):
        assert sweep_after({}) == DEFAULT_SWEEP_AFTER == timedelta(hours=12)

    def test_hours_are_read(self):
        assert sweep_after({"FLUID_IAC_LIVE_SWEEP_AFTER_HOURS": "1.5"}) == timedelta(minutes=90)

    @pytest.mark.parametrize("raw", ["0", "-3", "0.001", "soon"])
    def test_a_value_that_would_sweep_running_tests_is_refused(self, raw):
        with pytest.raises(ValueError, match="FLUID_IAC_LIVE_SWEEP_AFTER_HOURS"):
            sweep_after({"FLUID_IAC_LIVE_SWEEP_AFTER_HOURS": raw})


class TestLiveNames:
    def test_every_form_carries_the_run(self):
        names = _names("3f9a1c")
        assert names.name("iceberg-bucket", "0123456789") == (
            "fluid-iactest-3f9a1c-iceberg-bucket-0123456789"
        )
        assert names.underscored == "fluid_iactest_3f9a1c"
        assert names.snowflake_database("CLI").startswith("FLUID_IACTEST_3F9A1C_CLI_")
        assert names.snowflake_database().startswith("FLUID_IACTEST_3F9A1C_")

    @pytest.mark.parametrize(
        "prefix, volume",
        [
            ("fluid-gate-3f9a1c", "FLUID_GATE_3F9A1C_AB12CD_ICEBERG_VOL"),
            ("fluid-iactest", "FLUID_IACTEST_AB12CD_ICEBERG_VOL"),
        ],
    )
    def test_the_iceberg_volume_carries_the_runs_family(self, prefix, volume):
        """The volume is account level, so its name must start with the run's family for a
        sweep to find it."""
        from fluid_build.providers._iceberg_catalog import iceberg_external_volume_name

        names = _names("ab12cd", prefix)
        name = iceberg_external_volume_name({"id": names.iceberg_contract_id()})
        assert name == volume
        assert re.fullmatch(r"[A-Z][A-Z0-9_]*", name)
        assert name.startswith(f"{names.snowflake}_")

    def test_the_longest_bucket_name_fits_s3(self):
        # 16 is the longest slug the live tests use (``dbtcli_athena_db``).
        assert len(_names("3f9a1c", "a" * 24).name("x" * 16, "0123456789")) <= 63

    def test_a_process_gets_its_own_run(self):
        assert LiveNames.for_this_process({}).run != LiveNames.for_this_process({}).run

    @pytest.mark.parametrize(
        "name",
        [
            "fluid-iactest-3f9a1c-bucket-0123456789",
            "fluid_iactest_3f9a1c_db_0123456789",
            "FLUID_IACTEST_3F9A1C_0123456789",
        ],
    )
    def test_its_own_objects_are_swept_at_any_age(self, name):
        names = _names("3f9a1c")
        assert names.sweepable(name, FRESH, now=NOW, after=DEFAULT_SWEEP_AFTER)
        assert names.sweepable(name, None, now=NOW, after=DEFAULT_SWEEP_AFTER)

    @pytest.mark.parametrize(
        "name",
        [
            "fluid-iactest-77aa00-bucket-0123456789",
            "FLUID_IACTEST_77AA00_0123456789",
            # Made before names carried a run.
            "fluid-iactest-bucket-0123456789",
            "FLUID_IACTEST_0123456789",
        ],
    )
    def test_another_runs_object_waits_until_it_is_stale(self, name):
        names = _names("3f9a1c")
        assert not names.sweepable(name, FRESH, now=NOW, after=DEFAULT_SWEEP_AFTER)
        assert names.sweepable(name, STALE, now=NOW, after=DEFAULT_SWEEP_AFTER)

    def test_an_object_of_unknown_age_is_kept_for_another_run(self):
        names = _names("3f9a1c")
        assert not names.sweepable(
            "fluid-iactest-77aa00-topic-1", None, now=NOW, after=DEFAULT_SWEEP_AFTER
        )

    @pytest.mark.parametrize(
        "name",
        ["fluid-iacboot-state", "fluid-lane-docs-bucket", "TELCO_LAB", "my-fluid-iactest-x"],
    )
    def test_nothing_outside_the_prefix_is_ever_swept(self, name):
        names = _names("3f9a1c")
        assert not names.sweepable(name, STALE, now=NOW, after=DEFAULT_SWEEP_AFTER)

    def test_a_lane_prefix_keeps_the_stale_rule_inside_it(self):
        lane = _names("3f9a1c", "fluid-lane-docs")
        assert lane.sweepable("FLUID_LANE_DOCS_77AA00_X", STALE, now=NOW, after=DEFAULT_SWEEP_AFTER)
        assert not lane.sweepable(
            "FLUID_IACTEST_77AA00_X", STALE, now=NOW, after=DEFAULT_SWEEP_AFTER
        )

    def test_a_naive_creation_time_reads_as_utc(self):
        names = _names("3f9a1c")
        naive = STALE.replace(tzinfo=None)
        assert names.sweepable(
            "fluid-iactest-77aa00-x-1", naive, now=NOW, after=DEFAULT_SWEEP_AFTER
        )

    @pytest.mark.parametrize(
        "name",
        [
            "fluid-iactest-shared",
            "fluid_iactest_reports",
            "FLUID_IACTEST_PROD",
            "fluid-iactest-backup-20261201",
            "fluid-iactest-decade",
        ],
    )
    def test_a_name_somebody_chose_is_never_swept_for_another_run(self, name):
        names = _names("3f9a1c")
        assert not names.sweepable(name, STALE, now=NOW, after=DEFAULT_SWEEP_AFTER)

    def test_a_short_prefix_sweeps_only_its_own_run(self):
        names = _names("3f9a1c", "fluid")
        assert names.sweepable(names.name("x", "1"), FRESH, now=NOW, after=DEFAULT_SWEEP_AFTER)
        assert not names.sweepable(
            "fluid-77aa00-x-0123456789", STALE, now=NOW, after=DEFAULT_SWEEP_AFTER
        )


# ---------------------------------------------------------------------------
# AWS: two runs at once never drop each other's objects
# ---------------------------------------------------------------------------


class _Paginator:
    def __init__(self, pages: List[Dict[str, Any]]) -> None:
        self._pages = pages

    def paginate(self, **_kwargs: Any):
        return iter(self._pages)


class _FakeAws:
    """An account's S3 buckets (with creation times) and nothing else."""

    def __init__(
        self,
        buckets: Dict[str, datetime],
        tagged: Optional[set] = None,
        unreadable: Optional[set] = None,
    ) -> None:
        self.buckets = dict(buckets)
        self.tagged = tagged or set()
        self.unreadable = unreadable or set()

    # s3
    def list_buckets(self):
        return {"Buckets": [{"Name": n, "CreationDate": c} for n, c in self.buckets.items()]}

    def get_bucket_tagging(self, Bucket: str):
        if Bucket in self.tagged:
            return {"TagSet": [{"Key": BOOTSTRAP_TAG[0], "Value": BOOTSTRAP_TAG[1]}]}
        error = RuntimeError("tags not readable")
        code = "AccessDenied" if Bucket in self.unreadable else "NoSuchTagSet"
        error.response = {"Error": {"Code": code}}  # what botocore's ClientError carries
        raise error

    def delete_bucket(self, Bucket: str):
        del self.buckets[Bucket]

    # the paginated services list nothing
    def get_paginator(self, operation: str):
        key = {
            "get_databases": "DatabaseList",
            "list_streams": "StreamSummaries",
            "list_functions": "Functions",
            "list_state_machines": "stateMachines",
        }[operation]
        return _Paginator([{key: []}])

    def list_workgroups(self):
        return {"workgroups": []}

    def list_namespaces(self):
        return {"namespaces": []}

    # s3 resource
    def Bucket(self, name: str):  # noqa: N802 - the boto3 resource method name
        class _Empty:
            def delete(self):
                return None

        class _Bucket:
            objects = type("O", (), {"all": staticmethod(lambda: _Empty())})()
            object_versions = type("V", (), {"all": staticmethod(lambda: _Empty())})()

        return _Bucket()


def _sweep(account: _FakeAws, names: LiveNames):
    return sweep_aws(
        lambda _service: account,
        lambda _service: account,
        names,
        after=DEFAULT_SWEEP_AFTER,
        now=NOW,
    )


class TestAwsSweep:
    def test_two_runs_at_once_never_drop_each_others_buckets(self):
        run_a, run_b = _names("aaaaaa"), _names("bbbbbb")
        mine_a, mine_b = run_a.name("state", "1"), run_b.name("state", "2")
        account = _FakeAws({mine_a: FRESH, mine_b: FRESH})

        report_a = _sweep(account, run_a)
        assert report_a.dropped == [mine_a]
        assert report_a.kept == [mine_b]
        assert set(account.buckets) == {mine_b}  # run B's bucket survives run A's sweep

        report_b = _sweep(account, run_b)
        assert report_b.dropped == [mine_b]
        assert account.buckets == {}

    def test_a_crashed_runs_stale_bucket_goes_and_a_bootstrap_bucket_stays(self):
        names = _names("aaaaaa")
        crashed = "fluid-iactest-cccccc-lake-3"
        bootstrap = "fluid-iactest-ccdddd-state-4"
        stranger = "team-data-bucket"
        account = _FakeAws({crashed: STALE, bootstrap: STALE, stranger: STALE}, tagged={bootstrap})
        report = _sweep(account, names)
        assert report.dropped == [crashed]
        assert set(account.buckets) == {bootstrap, stranger}
        assert not report.failed

    def test_a_bucket_whose_tags_cannot_be_read_is_kept(self):
        names = _names("aaaaaa")
        mine = names.name("state", "1")
        account = _FakeAws({mine: FRESH}, unreadable={mine})
        report = _sweep(account, names)
        assert report.dropped == []
        assert set(account.buckets) == {mine}

    def test_a_service_that_cannot_be_listed_is_reported_and_the_sweep_goes_on(self):
        names = _names("aaaaaa")
        mine = names.name("state", "1")
        account = _FakeAws({mine: FRESH})

        def _client(service: str):
            if service == "glue":
                raise PermissionError("not allowed")
            return account

        report = sweep_aws(_client, lambda _s: account, names, after=DEFAULT_SWEEP_AFTER, now=NOW)
        assert report.dropped == [mine]
        assert report.failed == [("<client glue>", "PermissionError")]


# ---------------------------------------------------------------------------
# Snowflake
# ---------------------------------------------------------------------------


class _FakeCursor:
    def __init__(self, conn: "_FakeSnowflake") -> None:
        self.conn = conn
        self.description: Any = None
        self._rows: List[tuple] = []

    def execute(self, sql: str):
        self.conn.statements.append(sql)
        if sql.startswith("SELECT CURRENT_TIMESTAMP()"):
            self.description = [("CURRENT_TIMESTAMP()",), ("CURRENT_ROLE()",)]
            self._rows = [(NOW, self.conn.role)]
        elif sql.startswith("SHOW DATABASES"):
            self.description = [("created_on",), ("name",), ("owner",)]
            self._rows = [(c, n, o) for n, (c, o) in self.conn.databases.items()]
        elif sql.startswith("DROP DATABASE"):
            name = sql.split(" ", 4)[-1].strip('"')
            if name in self.conn.refuse:
                raise RuntimeError("002003 (02000): insufficient privileges on account 987654")
            self.conn.databases.pop(name, None)

    def fetchall(self):
        return list(self._rows)

    def close(self):
        return None


class _FakeSnowflake:
    def __init__(self, databases: Dict[str, tuple], role: Optional[str] = "FLUID_IACTEST") -> None:
        self.databases = dict(databases)
        self.role = role
        self.statements: List[str] = []
        self.refuse: set = set()

    def cursor(self):
        return _FakeCursor(self)


class TestSnowflakeSweep:
    def test_drops_its_own_and_stale_databases_only(self):
        names = _names("3f9a1c")
        mine = "FLUID_IACTEST_3F9A1C_0123456789"
        running = "FLUID_IACTEST_77AA00_0123456789"
        crashed = "FLUID_IACTEST_CAPPROBE_01234567"
        lab = "TELCO_LAB"
        foreign = "FLUID_IACTEST_99BB00_0000000000"
        conn = _FakeSnowflake(
            {
                mine: (FRESH, "FLUID_IACTEST"),
                running: (FRESH, "FLUID_IACTEST"),
                crashed: (STALE, "FLUID_IACTEST"),
                lab: (STALE, "FLUID_IACTEST"),
                foreign: (STALE, "ACCOUNTADMIN"),  # another role's: not this suite's
            }
        )
        report = sweep_snowflake(conn, names, after=DEFAULT_SWEEP_AFTER)
        assert sorted(report.dropped) == sorted([mine, crashed])
        assert report.kept == [running]
        assert set(conn.databases) == {running, lab, foreign}
        assert f'DROP DATABASE IF EXISTS "{mine}"' in conn.statements

    def test_an_unknown_role_drops_nothing(self):
        names = _names("3f9a1c")
        mine = "FLUID_IACTEST_3F9A1C_0123456789"
        conn = _FakeSnowflake({mine: (FRESH, "FLUID_IACTEST")}, role=None)
        report = sweep_snowflake(conn, names, after=DEFAULT_SWEEP_AFTER)
        assert report.dropped == [] and set(conn.databases) == {mine}

    def test_a_failed_drop_is_reported_by_name_and_class_only(self):
        names = _names("3f9a1c")
        mine = "FLUID_IACTEST_3F9A1C_0123456789"
        conn = _FakeSnowflake({mine: (FRESH, "FLUID_IACTEST")})
        conn.refuse.add(mine)
        report = sweep_snowflake(conn, names, after=DEFAULT_SWEEP_AFTER)
        assert report.failed == [(mine, "RuntimeError")]
        line = report.line()
        assert mine in line and "RuntimeError" in line
        assert "987654" not in line  # the service's message never reaches the report


# ---------------------------------------------------------------------------
# Google Cloud: Pub/Sub reports no age
# ---------------------------------------------------------------------------


class _Topic:
    def __init__(self, name: str) -> None:
        self.name = f"projects/p/topics/{name}"


class _FakeGcp:
    def __init__(self, topics: List[str]) -> None:
        self.topics = list(topics)
        self.deleted: List[str] = []

    def list_datasets(self):
        return []

    def list_buckets(self, prefix: str):
        return []

    def list_topics(self, request):
        return [_Topic(t) for t in self.topics]

    def list_subscriptions(self, request):
        return []

    def delete_topic(self, request):
        self.deleted.append(request["topic"].rsplit("/", 1)[-1])


def test_gcp_pubsub_of_unknown_age_goes_only_with_its_own_run():
    names = _names("3f9a1c")
    mine, other = names.name("events", "1"), "fluid-iactest-77aa00-events-2"
    gcp = _FakeGcp([mine, other, "orders"])
    report = sweep_gcp(lambda _s: gcp, "p", names, after=DEFAULT_SWEEP_AFTER, now=NOW)
    assert gcp.deleted == [mine]
    assert report.kept == [other]


def test_the_gcp_tier_starts_tofu_with_the_gcp_credentials(monkeypatch):
    from .conftest import gcp_tofu_env

    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/nonexistent/key.json")
    monkeypatch.setenv("SNOWFLAKE_ACCOUNT", "org-acct")
    env = gcp_tofu_env()
    assert env["GOOGLE_APPLICATION_CREDENTIALS"] == "/nonexistent/key.json"
    assert "SNOWFLAKE_ACCOUNT" not in env


# ---------------------------------------------------------------------------
# Snowflake sign-in: the variables the provider reads
# ---------------------------------------------------------------------------


def _pem(passphrase: Optional[bytes]) -> bytes:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    encryption = (
        serialization.BestAvailableEncryption(passphrase)
        if passphrase
        else serialization.NoEncryption()
    )
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, encryption
    )


_BASE = {"SNOWFLAKE_ACCOUNT": "org-acct", "SNOWFLAKE_USER": "svc"}


class TestSnowflakeSignIn:
    def test_the_account_can_come_from_the_provider_variables(self):
        env = {"SNOWFLAKE_ORGANIZATION_NAME": "org", "SNOWFLAKE_ACCOUNT_NAME": "acct"}
        assert snowflake_account(env) == "org-acct"

    def test_missing_settings_name_variables(self):
        missing = missing_settings({})
        assert any("SNOWFLAKE_ACCOUNT" in m for m in missing)
        assert "SNOWFLAKE_USER" in missing
        assert any("SNOWFLAKE_PRIVATE_KEY_PATH" in m for m in missing)
        assert missing_settings({**_BASE, "SNOWFLAKE_PRIVATE_KEY_PATH": "/k.p8"}) == []

    def test_an_encrypted_key_file_signs_in_with_jwt(self, tmp_path):
        key_file = tmp_path / "key.p8"
        key_file.write_bytes(_pem(b"correct horse"))
        kwargs = connect_kwargs(
            {
                **_BASE,
                "SNOWFLAKE_ROLE": "R",
                "SNOWFLAKE_WAREHOUSE": "W",
                "SNOWFLAKE_PRIVATE_KEY_PATH": str(key_file),
                "SNOWFLAKE_PRIVATE_KEY_PASSPHRASE": "correct horse",  # pragma: allowlist secret
            }
        )
        assert kwargs["authenticator"] == "SNOWFLAKE_JWT"
        assert isinstance(kwargs["private_key"], bytes)
        assert kwargs["private_key"][:1] == b"\x30"  # DER: an ASN.1 SEQUENCE
        assert "password" not in kwargs
        assert (kwargs["account"], kwargs["user"], kwargs["role"], kwargs["warehouse"]) == (
            "org-acct",
            "svc",
            "R",
            "W",
        )

    def test_with_both_set_the_pem_text_the_provider_reads_wins(self, tmp_path):
        stale = tmp_path / "stale.p8"
        stale.write_bytes(b"not a key")
        kwargs = connect_kwargs(
            {
                **_BASE,
                "SNOWFLAKE_PRIVATE_KEY_PATH": str(stale),
                "SNOWFLAKE_PRIVATE_KEY": _pem(None).decode(),
            }
        )
        assert kwargs["private_key"][:1] == b"\x30"

    def test_pem_text_stored_on_one_line_is_read(self):
        pem = _pem(None).decode().replace("\n", "\\n")
        kwargs = connect_kwargs({**_BASE, "SNOWFLAKE_PRIVATE_KEY": pem})
        assert kwargs["private_key"][:1] == b"\x30"

    def test_a_wrong_passphrase_names_the_variable_and_never_the_value(self, tmp_path):
        key_file = tmp_path / "key.p8"
        key_file.write_bytes(_pem(b"correct horse"))
        with pytest.raises(LiveSnowflakeKeyError) as err:
            connect_kwargs(
                {
                    **_BASE,
                    "SNOWFLAKE_PRIVATE_KEY_PATH": str(key_file),
                    "SNOWFLAKE_PRIVATE_KEY_PASSPHRASE": "battery staple",  # pragma: allowlist secret
                }
            )
        assert "SNOWFLAKE_PRIVATE_KEY_PASSPHRASE" in str(err.value)
        assert "battery" not in str(err.value)

    def test_an_encrypted_key_without_a_passphrase_says_so(self):
        with pytest.raises(LiveSnowflakeKeyError, match="is not set"):
            connect_kwargs({**_BASE, "SNOWFLAKE_PRIVATE_KEY": _pem(b"pw").decode()})

    def test_a_missing_key_file_is_named(self, tmp_path):
        with pytest.raises(LiveSnowflakeKeyError, match="SNOWFLAKE_PRIVATE_KEY_PATH"):
            connect_kwargs({**_BASE, "SNOWFLAKE_PRIVATE_KEY_PATH": str(tmp_path / "gone.p8")})

    def test_a_password_still_signs_in(self):
        kwargs = connect_kwargs({**_BASE, "SNOWFLAKE_PASSWORD": "pw"})  # pragma: allowlist secret
        assert kwargs["password"] == "pw"  # pragma: allowlist secret
        assert "authenticator" not in kwargs and "private_key" not in kwargs
