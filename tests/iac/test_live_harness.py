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
from email.utils import format_datetime
from typing import Any, Dict, List, Optional

import pytest

from . import _live_sweep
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

    @pytest.mark.parametrize(
        "name",
        [
            # An object of a run whose prefix is ``fluid-iactest-lane-x``.
            "fluid-iactest-lane-x-3f9a1c-state-0123456789",
            "fluid_iactest_lane_x_3f9a1c_db_0123456789",
            "FLUID_IACTEST_LANE_X_3F9A1C_0123456789",
            "fluid-iactest-lane-x-3f9a1c-0123456789",
        ],
    )
    def test_an_object_of_a_nested_lane_prefix_is_not_another_runs_stale_object(self, name):
        names = _names("77aa00")
        assert names.in_family(name)
        assert not names.generated(name)
        assert not names.sweepable(name, STALE, now=NOW, after=DEFAULT_SWEEP_AFTER)

    @pytest.mark.parametrize(
        "name",
        [
            # The shape written before names carried a run token.
            "fluid-iactest-glue-0123456789",
            "fluid-iactest-iceberg-bucket-0123456789",
            "fluid_iactest_dbtcli_mesh_ext_0123456789",
            "FLUID_IACTEST_CLI_0123456789",
            "FLUID_IACTEST_CAPPROBE_01234567",
            # The current shape of another run.
            "fluid-iactest-3f9a1c-state-0123456789",
            "fluid_iactest_3f9a1c_db_0123456789",
            "FLUID_IACTEST_3F9A1C_0123456789",
        ],
    )
    def test_legacy_and_current_names_of_the_family_are_still_swept_when_stale(self, name):
        names = _names("77aa00")
        assert names.generated(name)
        assert names.sweepable(name, STALE, now=NOW, after=DEFAULT_SWEEP_AFTER)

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


# ---------------------------------------------------------------------------
# Ages are read on the service's clock, not the machine's
# ---------------------------------------------------------------------------

BORN = datetime(2026, 12, 17, 6, 0, tzinfo=timezone.utc)
OTHER_RUN_OBJECT = "fluid-iactest-77aa00-state-0123456789"


def _http_date(moment: datetime) -> str:
    return format_datetime(moment, usegmt=True)


class _AccountWithClock(_FakeAws):
    """S3 that stamps its ``list_buckets`` answer the way botocore does."""

    def __init__(self, buckets: Dict[str, datetime], headers: Optional[Dict[str, str]]) -> None:
        super().__init__(buckets)
        self.headers = headers

    def list_buckets(self):
        answer = super().list_buckets()
        if self.headers is not None:
            answer["ResponseMetadata"] = {"HTTPHeaders": self.headers}
        return answer


def _sweep_without_now(account: _FakeAws, monkeypatch, local_now: datetime):
    monkeypatch.setattr(_live_sweep, "_local_now", lambda: local_now)
    return sweep_aws(
        lambda _service: account,
        lambda _service: account,
        _names("3f9a1c"),
        after=DEFAULT_SWEEP_AFTER,
    )


class TestAwsServiceClock:
    def test_a_fast_machine_clock_does_not_make_another_runs_bucket_stale(self, monkeypatch):
        service_time = BORN + timedelta(minutes=20)
        account = _AccountWithClock({OTHER_RUN_OBJECT: BORN}, {"date": _http_date(service_time)})
        report = _sweep_without_now(account, monkeypatch, BORN + timedelta(hours=13))
        assert report.dropped == []
        assert report.kept == [OTHER_RUN_OBJECT]
        assert set(account.buckets) == {OTHER_RUN_OBJECT}

    def test_a_bucket_older_than_the_stale_period_on_the_service_clock_is_dropped(
        self, monkeypatch
    ):
        account = _AccountWithClock(
            {OTHER_RUN_OBJECT: BORN}, {"date": _http_date(BORN + timedelta(hours=13))}
        )
        report = _sweep_without_now(account, monkeypatch, BORN + timedelta(minutes=20))
        assert report.dropped == [OTHER_RUN_OBJECT]
        assert account.buckets == {}

    @pytest.mark.parametrize("headers", [None, {}, {"server": "AmazonS3"}])
    def test_a_response_without_a_date_header_falls_back_to_the_local_clock(
        self, monkeypatch, headers
    ):
        stale_locally = _AccountWithClock({OTHER_RUN_OBJECT: BORN}, headers)
        report = _sweep_without_now(stale_locally, monkeypatch, BORN + timedelta(hours=13))
        assert report.dropped == [OTHER_RUN_OBJECT]
        fresh_locally = _AccountWithClock({OTHER_RUN_OBJECT: BORN}, headers)
        report = _sweep_without_now(fresh_locally, monkeypatch, BORN + timedelta(minutes=20))
        assert report.dropped == []

    @pytest.mark.parametrize("value", ["not a date", "", "Thu, 99 Dec 2026 07:15:00 GMT"])
    def test_an_unparsable_date_header_falls_back_to_the_local_clock(self, monkeypatch, value):
        account = _AccountWithClock({OTHER_RUN_OBJECT: BORN}, {"date": value})
        report = _sweep_without_now(account, monkeypatch, BORN + timedelta(hours=13))
        assert report.dropped == [OTHER_RUN_OBJECT]

    @pytest.mark.parametrize(
        "header",
        [
            "Thu, 17 Dec 2026 07:15:00 GMT",
            "Thu, 17 Dec 2026 09:15:00 +0200",
            "Thu, 17 Dec 2026 07:15:00 -0000",
        ],
    )
    def test_a_date_header_in_any_zone_is_read_as_one_utc_time(self, header):
        answer = {"ResponseMetadata": {"HTTPHeaders": {"date": header}}}
        read = _live_sweep._aws_service_time(answer)
        assert read == datetime(2026, 12, 17, 7, 15, tzinfo=timezone.utc)
        assert read.tzinfo is not None

    @pytest.mark.parametrize("value", [1734419700, 1734419700.5])
    def test_a_date_header_that_is_not_text_is_no_time_and_keeps_the_listing(
        self, monkeypatch, value
    ):
        answer = {"ResponseMetadata": {"HTTPHeaders": {"date": value}}}
        assert _live_sweep._aws_service_time(answer) is None
        account = _AccountWithClock({OTHER_RUN_OBJECT: BORN}, {"date": value})
        report = _sweep_without_now(account, monkeypatch, BORN + timedelta(hours=13))
        assert report.failed == [] and report.dropped == [OTHER_RUN_OBJECT]
        assert report.clock == "local"

    def test_a_failed_bucket_listing_reads_every_service_on_the_local_clock(self, monkeypatch):
        class _NoListing(_FakeAws):
            def list_buckets(self):
                raise RuntimeError("buckets not readable")

        report = _sweep_without_now(_NoListing({}), monkeypatch, BORN + timedelta(hours=13))
        assert ("<list s3>", "RuntimeError") in report.failed
        assert report.clock == "local" and "machine's clock" in report.line()

    def test_the_report_says_whose_clock_the_ages_were_read_on(self, monkeypatch):
        served = _AccountWithClock({OTHER_RUN_OBJECT: BORN}, {"date": _http_date(BORN)})
        report = _sweep_without_now(served, monkeypatch, BORN + timedelta(hours=13))
        assert report.clock == "service" and "machine's clock" not in report.line()
        silent = _AccountWithClock({OTHER_RUN_OBJECT: BORN}, {})
        report = _sweep_without_now(silent, monkeypatch, BORN + timedelta(hours=13))
        assert report.clock == "local" and "machine's clock" in report.line()

    def test_an_explicit_now_wins_over_the_service_clock(self, monkeypatch):
        account = _AccountWithClock(
            {OTHER_RUN_OBJECT: BORN}, {"date": _http_date(BORN + timedelta(hours=13))}
        )
        monkeypatch.setattr(_live_sweep, "_local_now", lambda: BORN + timedelta(hours=13))
        report = sweep_aws(
            lambda _s: account,
            lambda _s: account,
            _names("3f9a1c"),
            after=DEFAULT_SWEEP_AFTER,
            now=BORN + timedelta(minutes=20),
        )
        assert report.dropped == []


class _BigQueryClock:
    """``client("bigquery").query(...).result()`` over fixed rows."""

    def __init__(self, rows: Any = None, error: Optional[Exception] = None) -> None:
        self.rows = rows
        self.error = error
        self.sql: List[str] = []
        self.timeouts: List[Any] = []

    def query(self, sql: str):
        self.sql.append(sql)
        if self.error is not None:
            raise self.error
        rows = self.rows

        def result(timeout=None):
            self.timeouts.append(timeout)
            return rows

        return type("Job", (), {"result": staticmethod(result)})()


class _DatasetRef:
    def __init__(self, dataset_id: str) -> None:
        self.dataset_id = dataset_id
        self.reference = dataset_id


class _GcpWithClock(_FakeGcp):
    def __init__(self, clock: _BigQueryClock, datasets: Dict[str, datetime]) -> None:
        super().__init__([])
        self.clock = clock
        self.datasets = dict(datasets)
        self.dropped_datasets: List[str] = []

    def query(self, sql: str):
        return self.clock.query(sql)

    def list_datasets(self):
        return [_DatasetRef(name) for name in self.datasets]

    def get_dataset(self, reference: str):
        return type("Dataset", (), {"created": self.datasets[reference]})()

    def delete_dataset(self, name: str, delete_contents: bool, not_found_ok: bool):
        self.dropped_datasets.append(name)


GCP_OTHER_RUN_DATASET = "fluid_iactest_77aa00_state_0123456789"


def _gcp_sweep_without_now(gcp: _GcpWithClock, monkeypatch, local_now: datetime):
    monkeypatch.setattr(_live_sweep, "_local_now", lambda: local_now)
    return sweep_gcp(lambda _s: gcp, "p", _names("3f9a1c"), after=DEFAULT_SWEEP_AFTER)


class TestGcpServiceClock:
    def test_a_fast_machine_clock_does_not_make_another_runs_dataset_stale(self, monkeypatch):
        clock = _BigQueryClock([(BORN + timedelta(minutes=20),)])
        gcp = _GcpWithClock(clock, {GCP_OTHER_RUN_DATASET: BORN})
        report = _gcp_sweep_without_now(gcp, monkeypatch, BORN + timedelta(hours=13))
        assert gcp.dropped_datasets == []
        assert report.kept == [GCP_OTHER_RUN_DATASET]
        assert clock.sql == ["SELECT CURRENT_TIMESTAMP() AS now"]

    def test_a_dataset_older_than_the_stale_period_on_the_service_clock_is_dropped(
        self, monkeypatch
    ):
        clock = _BigQueryClock([(BORN + timedelta(hours=13),)])
        gcp = _GcpWithClock(clock, {GCP_OTHER_RUN_DATASET: BORN})
        _gcp_sweep_without_now(gcp, monkeypatch, BORN + timedelta(minutes=20))
        assert gcp.dropped_datasets == [GCP_OTHER_RUN_DATASET]

    @pytest.mark.parametrize(
        "clock",
        [
            _BigQueryClock([]),
            _BigQueryClock(None),
            _BigQueryClock(error=RuntimeError("no query permission")),
        ],
    )
    def test_a_missing_or_failed_query_falls_back_to_the_local_clock(self, monkeypatch, clock):
        gcp = _GcpWithClock(clock, {GCP_OTHER_RUN_DATASET: BORN})
        _gcp_sweep_without_now(gcp, monkeypatch, BORN + timedelta(hours=13))
        assert gcp.dropped_datasets == [GCP_OTHER_RUN_DATASET]
        gcp = _GcpWithClock(clock, {GCP_OTHER_RUN_DATASET: BORN})
        _gcp_sweep_without_now(gcp, monkeypatch, BORN + timedelta(minutes=20))
        assert gcp.dropped_datasets == []

    @pytest.mark.parametrize(
        "value", ["2026-12-17 19:00:00", None, 42, datetime(2026, 12, 17, 19, 0, 0)]
    )
    def test_a_malformed_answer_falls_back_to_the_local_clock(self, monkeypatch, value):
        gcp = _GcpWithClock(_BigQueryClock([(value,)]), {GCP_OTHER_RUN_DATASET: BORN})
        _gcp_sweep_without_now(gcp, monkeypatch, BORN + timedelta(hours=13))
        assert gcp.dropped_datasets == [GCP_OTHER_RUN_DATASET]

    def test_the_clock_query_is_given_a_timeout(self, monkeypatch):
        clock = _BigQueryClock([(BORN + timedelta(minutes=20),)])
        gcp = _GcpWithClock(clock, {GCP_OTHER_RUN_DATASET: BORN})
        _gcp_sweep_without_now(gcp, monkeypatch, BORN + timedelta(hours=13))
        assert clock.timeouts == [_live_sweep._CLOCK_TIMEOUT]
        assert 0 < _live_sweep._CLOCK_TIMEOUT <= 120

    def test_the_report_says_whose_clock_the_ages_were_read_on(self, monkeypatch):
        served = _BigQueryClock([(BORN + timedelta(minutes=20),)])
        report = _gcp_sweep_without_now(
            _GcpWithClock(served, {GCP_OTHER_RUN_DATASET: BORN}), monkeypatch, BORN
        )
        assert report.clock == "service" and "machine's clock" not in report.line()
        refused = _BigQueryClock(error=RuntimeError("no query permission"))
        report = _gcp_sweep_without_now(
            _GcpWithClock(refused, {GCP_OTHER_RUN_DATASET: BORN}), monkeypatch, BORN
        )
        assert report.clock == "local" and "machine's clock" in report.line()
        report = sweep_gcp(
            lambda _s: _GcpWithClock(served, {}),
            "p",
            _names("3f9a1c"),
            after=DEFAULT_SWEEP_AFTER,
            now=BORN,
        )
        assert report.clock == "explicit" and "machine's clock" not in report.line()

    def test_an_explicit_now_wins_over_the_service_clock(self, monkeypatch):
        clock = _BigQueryClock([(BORN + timedelta(hours=13),)])
        gcp = _GcpWithClock(clock, {GCP_OTHER_RUN_DATASET: BORN})
        monkeypatch.setattr(_live_sweep, "_local_now", lambda: BORN + timedelta(hours=13))
        sweep_gcp(
            lambda _s: gcp,
            "p",
            _names("3f9a1c"),
            after=DEFAULT_SWEEP_AFTER,
            now=BORN + timedelta(minutes=20),
        )
        assert gcp.dropped_datasets == []


# ---------------------------------------------------------------------------
# Every service a sweep reaches: the stale object goes, the fresh one stays
# ---------------------------------------------------------------------------

STALE_RUN, FRESH_RUN = "cccccc", "dddddd"


def _pair(slug: str, *, underscored: bool = False) -> tuple:
    """A stale and a fresh object of two other runs, in one service's name form."""
    stale = f"fluid-iactest-{STALE_RUN}-{slug}-0123456789"
    fresh = f"fluid-iactest-{FRESH_RUN}-{slug}-0123456789"
    if underscored:
        return stale.replace("-", "_"), fresh.replace("-", "_")
    return stale, fresh


class _Calls:
    """An account that lists what it is given and records each delete."""

    def __init__(self) -> None:
        self.calls: List[tuple] = []
        self.listing: Dict[str, List[Dict[str, Any]]] = {}
        self.tables: Dict[str, List[str]] = {}

    def get_paginator(self, operation: str):
        if operation == "get_tables":
            parent = self

            class _Tables:
                def paginate(self, DatabaseName: str):  # noqa: N803 - boto3 keyword
                    return iter([{"TableList": [{"Name": t} for t in parent.tables[DatabaseName]]}])

            return _Tables()
        key = {
            "get_databases": "DatabaseList",
            "list_streams": "StreamSummaries",
            "list_functions": "Functions",
            "list_state_machines": "stateMachines",
        }[operation]
        return _Paginator([{key: self.listing.get(key, [])}])

    def list_buckets(self):
        return {"Buckets": []}

    def list_workgroups(self):
        return {"workgroups": self.listing.get("workgroups", [])}

    def list_namespaces(self):
        return {"namespaces": self.listing.get("namespaces", [])}

    def delete_table(self, DatabaseName: str, Name: str):  # noqa: N803
        self.calls.append(("delete_table", DatabaseName, Name))

    def delete_database(self, Name: str):  # noqa: N803
        self.calls.append(("delete_database", Name))

    def delete_stream(self, StreamName: str, EnforceConsumerDeletion: bool):  # noqa: N803
        self.calls.append(("delete_stream", StreamName, EnforceConsumerDeletion))

    def delete_function(self, FunctionName: str):  # noqa: N803
        self.calls.append(("delete_function", FunctionName))

    def delete_state_machine(self, stateMachineArn: str):  # noqa: N803
        self.calls.append(("delete_state_machine", stateMachineArn))

    def delete_workgroup(self, workgroupName: str):  # noqa: N803
        self.calls.append(("delete_workgroup", workgroupName))

    def delete_namespace(self, namespaceName: str):  # noqa: N803
        self.calls.append(("delete_namespace", namespaceName))


def _sweep_calls(account: _Calls):
    return sweep_aws(
        lambda _service: account,
        lambda _service: account,
        _names("3f9a1c"),
        after=DEFAULT_SWEEP_AFTER,
        now=NOW,
    )


class TestAwsDeletePaths:
    def test_glue_drops_the_tables_of_the_stale_database_and_then_the_database(self):
        stale, fresh = _pair("db", underscored=True)
        account = _Calls()
        account.listing["DatabaseList"] = [
            {"Name": stale, "CreateTime": STALE},
            {"Name": fresh, "CreateTime": FRESH},
        ]
        account.tables = {stale: ["t1", "t2"], fresh: ["keep"]}
        report = _sweep_calls(account)
        assert account.calls == [
            ("delete_table", stale, "t1"),
            ("delete_table", stale, "t2"),
            ("delete_database", stale),
        ]
        assert report.dropped == [stale] and report.kept == [fresh]

    def test_kinesis_drops_the_stale_stream_only(self):
        stale, fresh = _pair("kinesis")
        account = _Calls()
        account.listing["StreamSummaries"] = [
            {"StreamName": stale, "StreamCreationTimestamp": STALE},
            {"StreamName": fresh, "StreamCreationTimestamp": FRESH},
        ]
        report = _sweep_calls(account)
        assert account.calls == [("delete_stream", stale, True)]
        assert report.kept == [fresh]

    def test_lambda_reads_its_iso_text_age_and_drops_the_stale_function_only(self):
        def _iso(moment: datetime) -> str:
            return moment.strftime("%Y-%m-%dT%H:%M:%S.000+0000")

        stale, fresh = _pair("lambda")
        account = _Calls()
        account.listing["Functions"] = [
            {"FunctionName": stale, "LastModified": _iso(STALE)},
            {"FunctionName": fresh, "LastModified": _iso(FRESH)},
            {"FunctionName": _pair("unknown")[0], "LastModified": "yesterday"},
        ]
        report = _sweep_calls(account)
        assert account.calls == [("delete_function", stale)]
        assert fresh in report.kept

    def test_step_functions_drops_the_stale_state_machine_by_arn(self):
        stale, fresh = _pair("sfn")
        account = _Calls()
        account.listing["stateMachines"] = [
            {
                "name": stale,
                "stateMachineArn": f"arn:aws:states:r:1:stateMachine:{stale}",
                "creationDate": STALE,
            },
            {
                "name": fresh,
                "stateMachineArn": f"arn:aws:states:r:1:stateMachine:{fresh}",
                "creationDate": FRESH,
            },
        ]
        report = _sweep_calls(account)
        assert account.calls == [
            ("delete_state_machine", f"arn:aws:states:r:1:stateMachine:{stale}")
        ]
        assert report.kept == [fresh]

    def test_redshift_serverless_drops_stale_workgroups_before_stale_namespaces(self):
        wg_stale, wg_fresh = _pair("rswg")
        ns_stale, ns_fresh = _pair("rsns")
        account = _Calls()
        account.listing["workgroups"] = [
            {"workgroupName": wg_stale, "creationDate": STALE},
            {"workgroupName": wg_fresh, "creationDate": FRESH},
        ]
        account.listing["namespaces"] = [
            {"namespaceName": ns_stale, "creationDate": STALE},
            {"namespaceName": ns_fresh, "creationDate": FRESH},
        ]
        report = _sweep_calls(account)
        assert account.calls == [
            ("delete_workgroup", wg_stale),
            ("delete_namespace", ns_stale),
        ]
        assert sorted(report.kept) == sorted([wg_fresh, ns_fresh])


class _Blob:
    def __init__(self, bucket: str, name: str, log: List[tuple]) -> None:
        self.bucket, self.name, self.log = bucket, name, log

    def delete(self):
        self.log.append(("delete_blob", self.bucket, self.name))


class _GcsBucket:
    def __init__(self, name: str, blobs: List[str], log: List[tuple]) -> None:
        self.name, self.blobs, self.log = name, blobs, log

    def list_blobs(self):
        return [_Blob(self.name, b, self.log) for b in self.blobs]

    def delete(self, force: bool):
        self.log.append(("delete_bucket", self.name, force))


class _Named:
    def __init__(self, name: str, kind: str) -> None:
        self.name = f"projects/p/{kind}/{name}"


class _GcpServices:
    """BigQuery, GCS and Pub/Sub over fixed listings, recording each delete."""

    def __init__(self) -> None:
        self.calls: List[tuple] = []
        self.datasets: Dict[str, datetime] = {}
        self.buckets: Dict[str, tuple] = {}
        self.topics: List[str] = []
        self.subscriptions: List[str] = []

    # BigQuery (no clock query: the sweeps below pass ``now``)
    def list_datasets(self):
        return [_DatasetRef(name) for name in self.datasets]

    def get_dataset(self, reference: str):
        return type("Dataset", (), {"created": self.datasets[reference]})()

    def delete_dataset(self, name: str, delete_contents: bool, not_found_ok: bool):
        self.calls.append(("delete_dataset", name, delete_contents, not_found_ok))

    # GCS
    def list_buckets(self, prefix: str):
        return [
            type("B", (), {"name": name, "time_created": created})()
            for name, (created, _blobs) in self.buckets.items()
        ]

    def bucket(self, name: str):
        return _GcsBucket(name, self.buckets[name][1], self.calls)

    # Pub/Sub
    def list_topics(self, request):
        return [_Named(t, "topics") for t in self.topics]

    def list_subscriptions(self, request):
        return [_Named(s, "subscriptions") for s in self.subscriptions]

    def delete_subscription(self, request):
        self.calls.append(("delete_subscription", request["subscription"]))

    def delete_topic(self, request):
        self.calls.append(("delete_topic", request["topic"]))


def _gcp_sweep_calls(account: _GcpServices):
    return sweep_gcp(lambda _s: account, "p", _names("3f9a1c"), after=DEFAULT_SWEEP_AFTER, now=NOW)


class TestGcpDeletePaths:
    def test_bigquery_drops_the_stale_dataset_with_its_tables_only(self):
        stale, fresh = _pair("bq", underscored=True)
        account = _GcpServices()
        account.datasets = {stale: STALE, fresh: FRESH}
        report = _gcp_sweep_calls(account)
        assert account.calls == [("delete_dataset", stale, True, True)]
        assert report.kept == [fresh]

    def test_gcs_empties_the_stale_bucket_and_then_deletes_it(self):
        stale, fresh = _pair("gcs")
        account = _GcpServices()
        account.buckets = {stale: (STALE, ["a.txt", "b.txt"]), fresh: (FRESH, ["keep.txt"])}
        report = _gcp_sweep_calls(account)
        assert account.calls == [
            ("delete_blob", stale, "a.txt"),
            ("delete_blob", stale, "b.txt"),
            ("delete_bucket", stale, True),
        ]
        assert report.kept == [fresh]

    def test_pubsub_subscriptions_go_before_topics_and_only_this_runs_own_go(self):
        own = _names("3f9a1c")
        sub_own, topic_own = own.name("ps-sub", "1"), own.name("ps", "2")
        sub_other, topic_other = _pair("ps-sub")[0], _pair("ps")[0]  # stale, but no age is known
        account = _GcpServices()
        account.subscriptions = [sub_own, sub_other]
        account.topics = [topic_own, topic_other]
        report = _gcp_sweep_calls(account)
        assert account.calls == [
            ("delete_subscription", f"projects/p/subscriptions/{sub_own}"),
            ("delete_topic", f"projects/p/topics/{topic_own}"),
        ]
        assert sorted(report.kept) == sorted([sub_other, topic_other])
