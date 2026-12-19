# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The allow-list a published standards document carries a build by, and the reduction of
every other block it carries verbatim (``fluid_build/providers/_export_safety.py``)."""

from __future__ import annotations

import pytest

from fluid_build.providers._export_safety import (
    DROP,
    carried,
    carried_build,
    carried_builds,
)

pytestmark = pytest.mark.unit

_BUILD = {
    "id": "ingest_loans",
    "description": "Loans from the circulation desk.",
    "pattern": "acquisition",
    "engine": "duckdb",
    "repository": "https://git.example.com/library/loans.git",
    "properties": {
        "source": {
            "kind": "postgres",
            "mode": "incremental_append",
            "connection": {
                "host": "{{ env.LIB_HOST }}",
                "user": "{{ env.LIB_USER }}",
                "password": "{{ env.LIB_PASSWORD }}",
            },
            "streams": ["public.loans"],
            "options": {"sslmode": "require"},
        },
        "sql": "SELECT * FROM loans",
        "token": "lib-s3cret-0001",
    },
    "execution": {
        "trigger": {"type": "schedule", "schedule": "0 4 * * *", "timezone": "UTC"},
        "runtime": {"env": {"LIB_PASSWORD": "lib-s3cret-0002"}},  # pragma: allowlist secret
        "retries": {"count": 3},
    },
    "outputs": ["loans"],
    "dependencies": ["ingest_members"],
    "labels": {"cost-center": "lending"},
}


def test_a_build_keeps_only_its_allow_listed_keys() -> None:
    assert carried_build(_BUILD, [0]) == {
        "id": "ingest_loans",
        "description": "Loans from the circulation desk.",
        "pattern": "acquisition",
        "engine": "duckdb",
        "outputs": ["loans"],
        "dependencies": ["ingest_members"],
        "properties": {
            "source": {
                "kind": "postgres",
                "mode": "incremental_append",
                "streams": ["public.loans"],
            }
        },
        "execution": {"trigger": {"type": "schedule", "schedule": "0 4 * * *", "timezone": "UTC"}},
    }


def test_an_allow_listed_value_is_still_checked() -> None:
    """A key on the list does not carry what its value cannot: a description holding a
    pasted connection string goes."""
    build = {
        "id": "ingest_loans",
        "description": "postgres://etl:lib-s3cret-0003@db.library.example/loans",  # pragma: allowlist secret
    }
    dropped = [0]
    assert carried_build(build, dropped) == {"id": "ingest_loans"}
    assert dropped == [1]


def test_streams_are_carried_only_as_names() -> None:
    build = {"id": "b", "properties": {"source": {"streams": [{"name": "x", "password": "p"}]}}}
    assert carried_build(build, [0]) == {"id": "b"}


def test_a_build_with_nothing_publishable_goes() -> None:
    assert carried_builds([{"properties": {"sql": "SELECT 1"}}, _BUILD])[0]["id"] == "ingest_loans"
    assert len(carried_builds([{"properties": {"sql": "SELECT 1"}}])) == 0


def test_a_singular_build_mapping_is_read_as_one_build() -> None:
    assert carried_builds({"id": "only"}) == [{"id": "only"}]


@pytest.mark.parametrize(
    "block",
    [
        {"password": "{{ env.LIB_PASSWORD }}"},
        {"api_key": "{{ secret.LIB_API }}"},
        {"secretRef": "vault://kv/library#token"},  # pragma: allowlist secret
        {"password_env": "LIB_PASSWORD"},  # pragma: allowlist secret
        {"connection": {"host": "db.library.example", "port": 5432}},
        {"Connection-String": "Server=db;Database=loans"},
        {"note": "{{ env.LIB_DB_PASSWORD }}"},
        {"note": "{{ secret.ANYTHING }}"},
        {
            "url": "https://reader:lib-s3cret-0004@catalog.library.example/loans"  # pragma: allowlist secret
        },  # pragma: allowlist secret
        {"note": "ghp_abcdefghijklmnopqrstuvwxyz0123456789"},  # pragma: allowlist secret
    ],
)
def test_a_carried_block_leaves_out_what_can_hold_a_credential(block: dict) -> None:
    assert carried(block, where="test") is DROP


@pytest.mark.parametrize(
    "block",
    [
        {"principal": "arn:aws:iam::{{ env.AWS_ACCOUNT_ID }}:role/readers"},
        {"key": "member_id"},
        {"authz": {"readers": ["group:readers@library.example"]}},
        {"primaryKey": True},
        {"location": {"path": "data/loans/loans.parquet"}},
        {"url": "https://catalog.library.example/loans"},
    ],
)
def test_a_carried_block_keeps_ordinary_configuration(block: dict) -> None:
    """``key``, ``authz`` and ``primaryKey`` name no secret, and a placeholder of a variable
    that is not credential-shaped (an account id) is configuration, not a credential."""
    assert carried(block, where="test") == block


def test_only_the_internal_part_of_a_block_goes() -> None:
    binding = {
        "platform": "local",
        "location": {"path": "data/loans/loans.parquet"},
        "properties": {
            "password": "lib-s3cret-0005",  # pragma: allowlist secret
            "compression": "zstd",
        },  # pragma: allowlist secret
    }
    assert carried(binding, where="test") == {
        "platform": "local",
        "location": {"path": "data/loans/loans.parquet"},
        "properties": {"compression": "zstd"},
    }


def test_the_log_names_a_count_never_a_key_or_value(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("WARNING", logger="fluid_build.providers._export_safety")
    carried(
        {"password": "lib-s3cret-0006", "keep": "x"},  # pragma: allowlist secret
        where="Test export",  # pragma: allowlist secret
    )  # pragma: allowlist secret
    text = caplog.text
    assert "Test export left out 1 value(s)" in text
    assert "password" not in text and "lib-s3cret-0006" not in text


def test_what_is_left_out_does_not_depend_on_the_secrets_the_process_holds() -> None:
    """A secret registered from the environment is not a reason to leave out a bucket that
    happens to share its value: the document would differ from machine to machine."""
    from fluid_build.observability import secret_redactor

    secret_redactor.register_secret("library-archive-2026")
    try:
        block = {"bucket": "library-archive-2026"}
        assert carried(block, where="test") == block
    finally:
        secret_redactor.forget_known_secrets()


def test_a_build_keeps_the_cron_it_runs_on_and_its_dependencies() -> None:
    """``cron`` is one of the two spellings of a schedule; the builds a build waits for are
    objects of ``buildId`` and ``condition``, as FLUID writes them."""
    build = {
        "id": "b2",
        "execution": {"trigger": {"type": "schedule", "cron": "0 3 * * *", "timezone": "UTC"}},
        "dependencies": [
            {"buildId": "b1", "condition": "success", "note": "dropped"},
            "b0",
            {"condition": "always"},
        ],
    }
    assert carried_build(build, [0]) == {
        "id": "b2",
        "dependencies": [{"buildId": "b1", "condition": "success"}, "b0"],
        "execution": {"trigger": {"type": "schedule", "cron": "0 3 * * *", "timezone": "UTC"}},
    }


@pytest.mark.parametrize(
    "block",
    [
        {"secretEnv": "FLUID_DISTORTION_GYM"},  # pragma: allowlist secret
        {"secretKeyring": "distortion.gym"},  # pragma: allowlist secret
        {"schemaSignature": "sha256:" + "ab12" * 16},
        {"schemaSignature": "sha256:" + "AB12" * 16},
    ],
)
def test_a_name_or_a_digest_stays_under_a_key_that_sounds_like_a_secret(block: dict) -> None:
    """The schema restricts ``secretEnv`` to ``FLUID_DISTORTION_*`` names and ``secretKeyring``
    to ``distortion.*`` entries, and ``schemaSignature`` is a content digest: none is a
    credential, and dropping one changes what a re-import runs with."""
    assert carried(block, where="test") == block


@pytest.mark.parametrize(
    "block",
    [
        {"secretEnv": "hunter2"},  # pragma: allowlist secret
        {"secretEnv": "PGPASSWORD"},  # pragma: allowlist secret
        {"secretKeyring": "hunter2"},  # pragma: allowlist secret
        {"secretKeyring": "stored-credentials.prod"},  # pragma: allowlist secret
        {"password": "sha256:" + "ab12" * 16},  # pragma: allowlist secret
        {"schemaSignature": "hunter2"},
        {"auth": {"value": "hunter2"}},
    ],
)
def test_a_value_that_is_no_name_or_digest_is_left_out(block: dict) -> None:
    """The exceptions are exact: the variable must be one the schema allows there, not any
    name (the environment also holds the operator's credentials)."""
    assert carried(block, where="test") is DROP


def test_publishable_is_the_same_check_as_the_scrub() -> None:
    from fluid_build.providers._export_safety import publishable

    assert publishable("group:analysts@library.example")
    assert publishable("#library-team")
    assert not publishable("{{ secret.reader }}")
    assert not publishable("https://u:p@h/x")
    assert not publishable("{{ env.DB_PASSWORD }}")


@pytest.mark.parametrize(
    "text",
    [
        "http:///etl:lib-pw-0004@minio.example/x",
        "http:////etl:lib-pw-0004@minio.example/x",
        "http:\\\\etl:lib-pw-0004@minio.example/x",
    ],
)
def test_userinfo_a_parser_reads_behind_extra_slashes_or_a_backslash_is_left_out(text: str) -> None:
    from fluid_build.providers._export_safety import publishable

    assert not publishable(text)


_PASSWORD = "hunter2"  # pragma: allowlist secret


@pytest.mark.parametrize(
    "text",
    [
        f"http:etl:{_PASSWORD}@minio.library.example/x",
        f"https:/etl:{_PASSWORD}@minio.library.example/x",
        "HTTPS:etl@minio.library.example",
        f"wss:/etl:{_PASSWORD}@feed.library.example",
        f"ftp:etl:{_PASSWORD}@files.library.example",
        f"http:\\etl:{_PASSWORD}@minio.library.example",
        f"//etl:{_PASSWORD}@minio.library.example/x",
        f"url=//etl:{_PASSWORD}@minio.library.example/x",
        f"\\\\etl:{_PASSWORD}@minio.library.example\\share",
        f"the files are at https:etl:{_PASSWORD}@minio.library.example for now",
    ],
)
def test_userinfo_behind_a_scheme_with_no_slashes_is_left_out(text: str) -> None:
    """A URL parser reads ``https:user:password@host`` and ``https:/user:password@host`` as
    the same URL with two slashes after its scheme, and ``//user:password@host`` as a URL with no
    scheme."""
    from fluid_build.providers._export_safety import publishable

    assert not publishable(text)


@pytest.mark.parametrize(
    "text",
    [
        "//cdn.library.example/lib.js",
        "the files are at //cdn.library.example",
        "https:docs.library.example/@library",
        "http:docs.library.example/guide",
        "ws:feed.library.example",
        "mailto:reader@library.example",
        "user:alice@library.example",
        "group:readers@library.example",
        "serviceAccount:etl@lib-prod.iam.gserviceaccount.com",
        "reader@library.example",
        "git@github.com:library/loans.git",
        "@lib_stage/loans",
        "/data//reports/loans@2024.parquet",
        "s3://lib-archive//reports/x@y",
        "a//b@c",
    ],
)
def test_text_that_is_no_url_with_userinfo_stays(text: str) -> None:
    """A principal such as ``user:alice@...`` or an e-mail address is no ``user:password@``
    part, and a ``//`` inside a path opens no authority."""
    from fluid_build.providers._export_safety import publishable

    assert publishable(text)


@pytest.mark.parametrize(
    "text",
    ["https://mastodon.social/@library", "https://registry.example/@scope/pkg", "file:///data/x"],
)
def test_a_link_with_an_at_sign_in_its_path_stays(text: str) -> None:
    from fluid_build.providers._export_safety import publishable

    assert publishable(text)


@pytest.mark.parametrize(
    "text",
    [
        "https://storage.example/b/o?X-Goog-Signature=0123456789abcdef",
        "https://store.example/c/b?sv=2024&sig=Zm9vYmFy%2Bg",
        "https://api.example/v1/items?token=abc&page=2",
        "https://maps.example/api?key=AIzaSyA-fake",
        "https://app.example/cb#access_token=abc",
        f"https://minio.library.example:9000/?t%6fken={_PASSWORD}",
        f"https://minio.library.example/b?%73ig={_PASSWORD}",
        f"https:/minio.library.example/b?token={_PASSWORD}",
        f"http:minio.library.example/b?token={_PASSWORD}",
        f"//minio.library.example/b?token={_PASSWORD}",
        f"https://x.library.example/a?\uff54\uff4f\uff4b\uff45\uff4e={_PASSWORD}",
    ],
)
def test_a_signed_link_is_left_out(text: str) -> None:
    from fluid_build.providers._export_safety import publishable

    assert not publishable(text)


@pytest.mark.parametrize(
    "text",
    ["https://docs.example/guide?page=2&lang=en", "https://docs.example/a?utm_source=news#intro"],
)
def test_a_link_with_ordinary_parameters_stays(text: str) -> None:
    from fluid_build.providers._export_safety import publishable

    assert publishable(text)


@pytest.mark.parametrize(
    "block",
    [
        {"host": f"etl:{_PASSWORD}@db.library.example"},
        {"host": "etl@db.library.example"},
        {"Hostname": f"etl:{_PASSWORD}@db.library.example"},
        {"endpointUrl": f"http:etl:{_PASSWORD}@minio.library.example:9000"},
        {"endpoint_url": f"etl:{_PASSWORD}@minio.library.example:9000"},
        {"uri": f"etl:{_PASSWORD}@catalog.library.example/api"},
        {"bootstrapServers": f"etl:{_PASSWORD}@broker.library.example:9092"},
        {
            "brokers": [
                "broker1.library.example:9092",
                f"etl:{_PASSWORD}@broker2.library.example:9092",
            ]
        },
        {"\uff48\uff4f\uff53\uff54": f"etl:{_PASSWORD}@db.library.example"},
        {"database.hostname": f"etl:{_PASSWORD}@db.library.example"},
        {"bootstrap.servers": f"etl:{_PASSWORD}@broker.library.example:9092"},
        {"schema.registry.url": f"etl:{_PASSWORD}@registry.library.example"},
    ],
)
def test_a_host_that_holds_a_user_is_left_out(block: dict) -> None:
    """A bare host is no URL, so no URL check reads it: a key that names a host, an address or
    a URL holds no ``@`` before its first ``/``."""
    assert carried(block, where="test") is DROP


@pytest.mark.parametrize(
    "block",
    [
        {"host": "db.library.example", "port": 5432},
        {"host": "db.library.example:5432"},
        {"endpointUrl": "https://minio.library.example:9000/x"},
        {"url": "https://docs.library.example/@library"},
        {"uri": "//cdn.library.example/@library"},
        {"brokers": ["broker1.library.example:9092", "broker2.library.example:9092"]},
        {"path": "@lib_stage/loans"},
        {"location": "@lib_stage/loans"},
        {"readers": ["user:alice@library.example"]},
        {"owner": "reader@library.example"},
        {"owner": "user:alice@library.example"},
        {"contact_url": "mailto:reader@library.example"},
        {"contactUri": "mailto:reader@library.example"},
        {"location": {"bucket": "lib-archive", "path": "@lib_stage/loans", "table": "db:schema"}},
    ],
)
def test_a_host_without_a_user_and_a_principal_stay(block: dict) -> None:
    assert carried(block, where="test") == block


@pytest.mark.parametrize(
    "block",
    [
        {"location": {"bucket": f"etl:{_PASSWORD}@minio.library.example"}},
        {"location": {"path": f"etl:{_PASSWORD}@files.library.example/loans.csv"}},
        {"location": {"options": {"table": f"etl:{_PASSWORD}@db.library.example"}}},
        {"location": {"stages": [f"etl:{_PASSWORD}@files.library.example"]}},
        {"location": f"etl:{_PASSWORD}@files.library.example/loans.csv"},
        {"binding": {"location": {"bucket": f"etl:{_PASSWORD}@minio.library.example"}}},
    ],
)
def test_a_location_value_that_starts_with_a_user_and_password_is_left_out(block: dict) -> None:
    """A location names where data lives, never a principal, so ``user:password@`` in front of
    any of its values is a credential, whatever the key is called."""
    assert carried(block, where="test") is DROP


@pytest.mark.parametrize(
    "text",
    [
        f"https://libuser:Zq9#{_PASSWORD}@h.library.example/x",
        f"https://libuser:Zq9?{_PASSWORD}@h.library.example/x",
        f"s3://libuser:Zq9#{_PASSWORD}@lib-archive/x",
        f"ftp://libuser:Zq9#{_PASSWORD}@files.library.example/x",
        f"https:libuser:Zq9#{_PASSWORD}@h.library.example",
        f"https:libuser:Zq9?{_PASSWORD}@h.library.example",
        f"//libuser:Zq9#{_PASSWORD}@h.library.example/x",
        f"ws:libuser:Zq9#{_PASSWORD}@h.library.example",
        f"FTP:/libuser:Zq9#{_PASSWORD}@h.library.example",
        f"postgresql:/admin:{_PASSWORD}@db.library.example/x",
        f"s3:/admin:{_PASSWORD}@minio.library.example/b",
    ],
)
def test_userinfo_whose_password_holds_a_query_mark_or_a_hash_is_left_out(text: str) -> None:
    """A password pasted without escaping ends a URL parser's authority early, but it is
    still the credential the author put in front of the host."""
    from fluid_build.providers._export_safety import publishable

    assert not publishable(text)


@pytest.mark.parametrize(
    "text",
    [
        "https://example.library:8080/path@x",
        "https://api.library.example/v1?email=a@b.example",
        "https://registry.library.example:4873/@scope%2fpkg",
        "https://docs.library.example/a?next=https://y.example/b@c",
        "file:/etc/lib@2x.conf",
        "C:/data/lib@2x.csv",
        "postgresql://db.library.example:5432/loans",
    ],
)
def test_a_link_with_a_port_a_query_or_a_path_that_holds_an_at_sign_stays(text: str) -> None:
    from fluid_build.providers._export_safety import publishable

    assert publishable(text)


@pytest.mark.parametrize(
    "mark",
    ["/", "?", "#", "\\"],
)
@pytest.mark.parametrize("key", ["host", "hostname", "url", "endpointUrl", "address"])
def test_a_password_that_holds_a_delimiter_does_not_hide_a_user_in_front_of_a_host(
    key: str, mark: str
) -> None:
    block = {key: f"libuser:Zq9{mark}{_PASSWORD}@db.library.example"}
    assert carried(block, where="test") is DROP


@pytest.mark.parametrize(
    "block",
    [
        {"host": f"scott/{_PASSWORD}@db.library.example"},
        {"host": f"scott/{_PASSWORD}@//db.library.example:1521/ORCL"},
        {"url": f"scott/{_PASSWORD}@db.library.example"},
        {"address": f"libuser:{_PASSWORD}@db.library.example"},
        {"addr": f"libuser:{_PASSWORD}@db.library.example"},
        {"authority": f"libuser:{_PASSWORD}@db.library.example"},
        {"netloc": f"libuser:{_PASSWORD}@db.library.example"},
        {"hostPort": "libuser@db.library.example:5432"},
        {"host_and_port": "libuser@db.library.example:5432"},
        {"contactPoints": ["db1.library.example", f"libuser:{_PASSWORD}@db2.library.example"]},
        {"seeds": "libuser@db1.library.example"},
        {"fqdn": "libuser@db1.library.example"},
        {"dsn": "anything"},
        {"connString": "anything"},
        {"conn_str": "anything"},
    ],
)
def test_more_names_for_a_host_hold_no_user_either(block: dict) -> None:
    assert carried(block, where="test") is DROP


@pytest.mark.parametrize(
    "block",
    [
        {"repo_url": "git@github.com:library/loans.git"},
        {"source": {"url": "git@github.com:library/loans.git"}},
        {"support_url": "help@library.example"},
        {"catalog_endpoint": "@lib_stage/loans"},
        {"address": "reader@library.example"},
        {"imageUri": "registry.library.example/loans:1.0@sha256:" + "ab" * 32},
        {"owner": {"location": "Zurich @ Hardturm"}},
        {"metadata": {"owner": {"location": "Zurich @ Hardturm"}}},
        {"binding": {"location": {"stage": "@lib_stage/loans"}}},
        {"binding": {"location": {"uri": "https://lk.library.example/catalog?owner=a@b"}}},
        {"binding": {"location": {"uri": "https://lk.library.example/catalog#a@b"}}},
    ],
)
def test_an_address_without_a_password_and_a_place_that_is_no_binding_stay(block: dict) -> None:
    assert carried(block, where="test") == block


@pytest.mark.parametrize(
    "block",
    [
        {"binding": {"location": {"table": f"scott/{_PASSWORD}@db.library.example"}}},
        {"location": {"path": f"libuser:Zq9/{_PASSWORD}@files.library.example/loans.csv"}},
        {
            "exposes": {
                "archive": {"binding": {"location": {"topic": f"libuser:Zq9?{_PASSWORD}@b"}}}
            }
        },
        {"binding": {"location": {"path": "data/logo@2x.png"}}},
    ],
)
def test_a_value_of_a_binding_location_with_an_at_sign_in_it_is_left_out(block: dict) -> None:
    """A place a binding names holds no ``@`` other than a stage's leading one, so one anywhere
    else may be a password's end, whatever characters the password holds."""
    assert carried(block, where="test") is DROP


@pytest.mark.parametrize(
    "text",
    [
        "https://x.example/f?sign=" + _PASSWORD,
        "https://x.example/f?signed=" + _PASSWORD,
        "https://x.example/f?hmac=" + _PASSWORD,
        "https://x.example/f?jsessionid=" + _PASSWORD,
        "https://x.example/f?PHPSESSID=" + _PASSWORD,
        "https://x.example/f?otp=" + _PASSWORD,
    ],
)
def test_more_signed_link_parameters_are_left_out(text: str) -> None:
    from fluid_build.providers._export_safety import publishable

    assert not publishable(text)


@pytest.mark.parametrize(
    "block",
    [
        {
            "binding": {
                "location": {
                    "endpointUrl": f"https://libuser:Zq9 {_PASSWORD}@minio.library.example"
                }
            }
        },
        {"binding": {"location": {"uri": f"s3://libuser:Zq9 {_PASSWORD}@lib-archive/x"}}},
        {
            "binding": {
                "location": {
                    "table": f"libuser:Zq9/{_PASSWORD}@db.library.example https://x.example"
                }
            }
        },
    ],
)
def test_a_url_in_a_location_is_read_without_its_spaces(block: dict) -> None:
    """A space is no part of a URL, so a password that holds one is still the credential in
    front of the host; a value that only holds ``://`` somewhere is no URL."""
    assert carried(block, where="test") is DROP


@pytest.mark.parametrize(
    "block",
    [
        {
            "expects": [
                {
                    "id": "src",
                    "location": {"database": f"libuser:Zq9/{_PASSWORD}@db.library.example"},
                }
            ]
        },
        {
            "exposes": [
                {"id": "src", "location": {"table": f"scott/{_PASSWORD}@db.library.example"}}
            ]
        },
    ],
)
def test_the_location_of_a_legacy_expect_or_expose_is_held_to_the_same_rule(block: dict) -> None:
    result = carried(block, where="test")
    assert result == {next(iter(block)): [{"id": "src"}]}


@pytest.mark.parametrize(
    "block",
    [
        {"expects": [{"id": "src", "location": {"table": "orders"}}]},
        {"binding": {"location": {"endpointUrl": "https://minio.library.example:9000/x y"}}},
    ],
)
def test_a_location_without_an_at_sign_stays(block: dict) -> None:
    assert carried(block, where="test") == block


@pytest.mark.parametrize("gap", [" ", "\t", "\n"])
@pytest.mark.parametrize("key", ["endpointUrl", "url", "uri", "address", "catalog_endpoint"])
def test_a_url_under_a_url_like_key_is_read_without_its_white_space(key: str, gap: str) -> None:
    """The same rule as a location's: a space, a tab or a line break is no part of a URL, so a
    password that holds one is still the credential in front of the host."""
    block = {
        key: f"https://libuser:Zq9{gap}{_PASSWORD}@minio.library.example/x"  # pragma: allowlist secret
    }  # pragma: allowlist secret
    assert carried(block, where="test") is DROP


@pytest.mark.parametrize(
    "block",
    [
        {"endpointUrl": "https://minio.library.example:9000/x y"},
        {"url": "https://lk.library.example/catalog?owner=a@b c"},
        {"uri": "s3://lib-archive/my folder/a@b"},
        {"address": "https://docs.library.example/@library"},
    ],
)
def test_a_url_with_no_user_under_a_url_like_key_stays(block: dict) -> None:
    assert carried(block, where="test") == block


@pytest.mark.parametrize(
    "text",
    [
        f" https://libuser:Zq9 {_PASSWORD}@minio.library.example/x",
        f"\nhttps://libuser:Zq9 {_PASSWORD}@minio.library.example/x",
        f"see https://libuser:Zq9 {_PASSWORD}@minio.library.example/x",
        f"jdbc:postgresql://libuser:Zq9 {_PASSWORD}@db.library.example/x",
        f"https://libuser:Zq9 /{_PASSWORD}@minio.library.example/x",
        f"https://libuser:Zq9\\ {_PASSWORD}@minio.library.example/x",
        f"https://  libuser:{_PASSWORD}@minio.library.example/x",
        f"https ://libuser:Zq9{_PASSWORD}@minio.library.example",  # pragma: allowlist secret
        f"https://a.library.example/x https://libuser:{_PASSWORD}@minio.library.example",
        f"s3://libuser:Zq9\t{_PASSWORD}@lib-archive/x",  # pragma: allowlist secret
        f"https:///libuser:Zq9 {_PASSWORD}@minio.library.example/x",
        f"https:////libuser:Zq9 {_PASSWORD}@minio.library.example/x",
        f"postgres:///libuser:Zq9\t{_PASSWORD}@db.library.example/loans",  # pragma: allowlist secret
        f"https://\\libuser:Zq9 {_PASSWORD}@minio.library.example/x",
        f"https://libuser:2024 {_PASSWORD}@minio.library.example/x",
        "https://u:1234 5@h",
        "https://u:12 pass word@h/db",
        "https://u:123,x y@h",
        "https://u:99; zz@h",
        f"Connect with https://svc:2024 {_PASSWORD}@db.library.example/x please",
        f"https://libuser\t:{_PASSWORD}@minio.library.example/x",
    ],
)
def test_a_url_anywhere_in_a_text_is_read_without_its_white_space(text: str) -> None:
    """Every ``scheme://`` in a text is a URL, read without its white space: a password that
    holds a space, a tab or a slash is the credential in front of the host wherever the URL sits."""
    from fluid_build.providers._export_safety import publishable

    assert not publishable(text)


@pytest.mark.parametrize(
    "text",
    [
        "see https://docs.library.example/guide for details, mail reader@library.example",
        "Ask reader@library.example, docs: https://docs.library.example/x",
        "https://example.library:8080/path@x and more",
        "jdbc:postgresql://h.library.example/db?email=a@b.example",
        "see https://mastodon.social/@library and https://docs.library.example/x y",
        "git clone git@github.com:library/loans.git from https://github.com/library/loans",
        "reader@library.example wrote on https://docs.library.example/a b c",
        "mailto:reader@library.example or https://docs.library.example",
    ],
)
def test_text_with_urls_that_have_no_user_and_an_address_stays(text: str) -> None:
    from fluid_build.providers._export_safety import publishable

    assert publishable(text)


@pytest.mark.parametrize("key", ["url", "endpointUrl", "address", "uri"])
@pytest.mark.parametrize(
    "value",
    [
        "jdbc:postgresql://h.library.example/db?email=reader@library.example",
        "see https://docs.library.example/guide, then write to reader@library.example",
        "git@github.com:library/loans.git (mirror: https://git.library.example/loans)",
        "https://mastodon.social/@library",
        "http://[::1]:8080/path@x",
    ],
)
def test_text_that_holds_a_url_with_no_user_stays_under_a_url_like_key(
    key: str, value: str
) -> None:
    assert carried({key: value}, where="test") == {key: value}


@pytest.mark.parametrize("key", ["notes", "description", "url", "endpointUrl", "label"])
def test_a_url_with_a_password_that_holds_white_space_is_left_out_under_any_key(key: str) -> None:
    block = {
        key: f"contact the team, then use https://libuser:Zq9 {_PASSWORD}@minio.library.example/x"
    }
    assert carried(block, where="test") is DROP


@pytest.mark.parametrize("key", ["url", "endpointUrl", "address", "uri"])
def test_an_address_with_a_password_in_front_of_a_url_is_left_out_under_a_url_like_key(
    key: str,
) -> None:
    value = f"libuser:Zq9/{_PASSWORD}@db.library.example https://x.library.example"
    assert carried({key: value}, where="test") is DROP


def test_a_full_width_key_is_the_key() -> None:
    assert carried({"\uff50\uff41\uff53\uff53\uff57\uff4f\uff52\uff44": "x"}, where="t") is DROP


@pytest.mark.parametrize(
    "text",
    [
        "a" * 400_000,
        "eyJ" * 100_000,
        "a" * 200_000 + "://x",
        "a" * 200_000 + "@",
        ":///" * 50_000,
        "x:\\" * 50_000 + "@",
        "http:" * 100_000 + "@",
        "a://" * 200_000 + "@",
        "https://" + "a " * 300_000 + "@",
        "https://u:" + "a /" * 200_000 + "@h",
        "x ://" * 100_000 + "@",
        "https:" * 100_000,
        "//" * 100_000 + "@",
        "https://x.example/" + "?a" * 100_000,
        "https://x.example/?" + "a" * 400_000,
        "https://x.example/" + "?a=1&" * 100_000 + "t%6fken",
        "://" + "a:" * 200_000,
        "://a:" * 100_000 + "@",
        "http://" + "a" * 400_000 + ":" + "b" * 400_000,
        "x:/" * 100_000 + "@",
    ],
)
def test_a_long_run_of_letters_costs_linear_time(text: str) -> None:
    """A pattern that starts again at every letter of a run is quadratic in its length: a
    pasted blob of 40 000 letters took ten seconds per string, so the same pattern would take
    minutes here. The bound is CPU time, so a loaded machine does not move it, and it is far above
    what the slowest string needs (about three seconds) and far below what a quadratic pattern
    costs."""
    import time

    from fluid_build.providers._export_safety import publishable

    started = time.process_time()  # CPU time: a loaded machine slows the wall clock, not this
    publishable(text)
    assert time.process_time() - started < 15


_PAIR_VALUE = "plain-looking-value"


@pytest.mark.parametrize("name_key", ["property", "name", "key", "label", "parameterName"])
@pytest.mark.parametrize("value_key", ["value", "values", "default"])
@pytest.mark.parametrize("name", ["dbPassword", "api_token", "client_secret", "ｐａｓｓｗｏｒｄ"])
def test_a_name_and_value_pair_whose_name_is_a_secret_is_left_out_whole(
    name_key: str, value_key: str, name: str
) -> None:
    """An ODCS custom property is ``{property: dbPassword, value: ...}``: neither key sounds
    like a secret, so the pair is read as the entry ``dbPassword: ...`` that every other block
    is held to."""
    pair = {name_key: name, value_key: _PAIR_VALUE, "description": "Where the value comes from"}
    block = {"customProperties": [pair, {"property": "team", "value": "loans"}]}
    assert carried(block, where="test") == {
        "customProperties": [{"property": "team", "value": "loans"}]
    }


def test_a_pair_nested_in_a_list_of_a_block_is_read_as_well() -> None:
    role = {"role": "reader", "customProperties": [{"property": "token", "value": _PAIR_VALUE}]}
    assert carried({"roles": [role]}, where="test") == {"roles": [{"role": "reader"}]}


@pytest.mark.parametrize(
    ("mapping", "kept"),
    [
        (
            {"name": "api_key", "logicalType": "string", "default": "n/a"},
            {"name": "api_key", "logicalType": "string"},
        ),
        (
            {"name": "password_hash", "type": "string", "default": None},
            {"name": "password_hash", "type": "string"},
        ),
        (
            {"name": "password", "value": _PAIR_VALUE, "type": "string"},
            {"name": "password", "type": "string"},
        ),
        (
            {"property": "dbPassword", "value": _PAIR_VALUE, "unit": "none"},
            {"property": "dbPassword", "unit": "none"},
        ),
    ],
)
def test_a_pair_that_sits_in_a_larger_definition_loses_its_value_and_not_the_definition(
    mapping: dict, kept: dict
) -> None:
    """A custom property is a name, a value and at most a description, and goes whole, as a
    custom property without a value is no custom property. A column or a parameter that holds
    the same two keys beside others (a type, a unit) is a definition: only the value goes."""
    assert carried({"items": [mapping]}, where="test") == {"items": [kept]}


@pytest.mark.parametrize(
    "pair",
    [
        {"property": "team", "value": "loans"},
        {"property": "key", "value": "k1"},
        {"property": "region", "values": ["eu", "us"]},
        {"label": "owner", "value": "reader@library.example"},
        {"name": "password", "description": "the rule the password follows"},
        {"property": 5, "value": _PAIR_VALUE},
        {"property": "dbPassword"},
    ],
)
def test_a_name_and_value_pair_that_names_no_secret_stays(pair: dict) -> None:
    assert carried({"customProperties": [pair]}, where="test") == {"customProperties": [pair]}


def test_a_mapping_with_many_name_and_value_keys_is_not_checked_name_by_value(monkeypatch) -> None:
    """Many different keys fold to ``name`` and ``value`` (``n_ame``, ``n-ame``, ...). A pair has
    one name and one value, so a mapping that holds many of each is no pair and costs one check
    per key, not one per name and value."""
    import fluid_build.providers._export_safety as safety

    calls: list = []
    real = safety._key_is_internal

    def counting(key, value, *where):
        calls.append(key)
        return real(key, value, *where)

    monkeypatch.setattr(safety, "_key_is_internal", counting)
    mapping = {}
    for i in range(400):
        tag = format(i, "09b").replace("0", "_").replace("1", "-")
        mapping[f"n{tag}ame"] = f"item{i}"
        mapping[f"v{tag}alue"] = f"text{i}"
    safety.strip_internal(mapping, [0])
    assert len(calls) <= 2 * len(mapping) + 64


def test_a_mapping_with_more_name_keys_than_a_pair_has_loses_its_values_to_a_secret_name() -> None:
    mapping = {
        "property": "password",
        "name": "a",
        "key": "b",
        "label": "c",
        "variable": "d",
        "value": _PAIR_VALUE,
    }
    assert carried({"entries": [mapping]}, where="test") is DROP


@pytest.mark.parametrize("name_key", ["parameter", "param", "field", "attribute", "propertyName"])
@pytest.mark.parametrize("value_key", ["v", "value", "val"])
def test_a_pair_is_read_under_the_other_names_a_pair_uses(name_key: str, value_key: str) -> None:
    pair = {name_key: "dbPassword", value_key: _PAIR_VALUE}
    block = {"entries": [pair, {name_key: "team", value_key: "loans"}]}
    assert carried(block, where="test") == {"entries": [{name_key: "team", value_key: "loans"}]}


@pytest.mark.parametrize(
    "key",
    [
        "connectString",
        "connect_string",
        "oracleConnection",
        "dbConnection",
        "jdbc_connection_string",
        "reportingDsn",
        "mongoConnStr",
    ],
)
def test_a_key_that_ends_in_a_connection_word_is_left_out(key: str) -> None:
    block = {key: "scott/zzmarker@orcl", "kept": "library"}  # pragma: allowlist secret
    assert carried(block, where="test") == {"kept": "library"}


@pytest.mark.parametrize(
    "key", ["connectionTimeout", "connection_pool_size", "reconnectDelay", "connected"]
)
def test_a_key_that_only_mentions_a_connection_stays(key: str) -> None:
    assert carried({key: 30}, where="test") == {key: 30}


@pytest.mark.parametrize(
    "key", ["validationConnection", "sourceConnection", "validation_connection"]
)
@pytest.mark.parametrize("name", ["conn-ok", "warehouse_prod", "glue.connection-1", 30, None])
def test_a_key_that_ends_in_a_connection_word_and_holds_a_plain_name_stays(
    key: str, name: object
) -> None:
    """A Glue connection is named by a key such as ``validationConnection``: the value is the
    name of a connection kept elsewhere, and no connection."""
    assert carried({key: name, "kept": "library"}, where="test") == {key: name, "kept": "library"}


@pytest.mark.parametrize(
    "value",
    [{"host": "db.library.example"}, ["db.library.example"], "postgres://db.library.example/loans"],
)
def test_a_key_that_ends_in_a_connection_word_and_holds_more_than_a_name_is_left_out(
    value: object,
) -> None:
    assert carried({"jdbcConnection": value, "kept": "library"}, where="test") == {
        "kept": "library"
    }


@pytest.mark.parametrize("key", ["connection", "dsn", "connectionString"])
def test_a_connection_key_is_left_out_whatever_it_holds(key: str) -> None:
    assert carried({key: "plain", "kept": "library"}, where="test") == {"kept": "library"}


@pytest.mark.parametrize(
    "mapping",
    [
        {"title": "Password reset guide", "content": "Visit the portal"},
        {"name": "Password policy", "content": "https://wiki.library.example/policy"},
        {"id": "password-policy", "data": "8 characters at least"},
    ],
)
def test_a_documentation_entry_that_mentions_a_secret_word_stays(mapping: dict) -> None:
    assert carried({"entries": [mapping]}, where="test") == {"entries": [mapping]}


@pytest.mark.parametrize(
    "text",
    [
        "See https://wiki.example.com for details. Contact: data-team@example.com",
        "Orders.\nDocs: https://wiki.example.com\nOwner: alice@example.com",
        "Loaded nightly from https://api.example.com; ping @data-team on Slack",
        "Docs at https://wiki.example.com:8443 and mail alice@example.com",
        "Loaded nightly from https://api.example.com:8443; ping data-team@example.com",
        "Served on https://api.example.com:8443, mail alice@example.com",
        "(https://api.example.com:8443) is the endpoint. Ask alice@example.com",
        "Docs: https://wiki.example.com:8443. Owner alice@example.com",
        "Docs: https://wiki.example.com, owner alice@example.com",
        "Docs https://wiki.example.com. Ask #data or mail ops@example.com (runbook "
        "https://runbook.example.com)",
        "https://wiki.example.com for details, mail alice@example.com",
        "http://localhost is the dev server; write to dev@example.com",
        "Connect to http://localhost:8080 first, then mail dev@example.com",
        "Served at https://localhost:8443; ask #data or mail ops@example.com",
        "Reach https://10.0.0.5:8080, or mail ops@example.com",
        "Mirror: https://git.example.com/org/repo.git, maintainer bob@example.com",
    ],
)
def test_prose_with_a_url_that_has_no_user_and_an_address_after_it_stays(text: str) -> None:
    """A URL with no path, white space and a later ``@`` is not one authority: the text between
    them is prose. Only a ``user:`` that opens the authority lets a password hold white space."""
    from fluid_build.providers._export_safety import publishable

    assert publishable(text)
    for key in ("description", "notes", "docs"):
        assert carried({key: text}, where="test") == {key: text}


@pytest.mark.parametrize(
    "value",
    ["https://lib user@minio.library.example/x", "https:///lib user@minio.library.example/x"],
)
def test_a_url_value_is_read_without_its_white_space_under_a_url_key_and_in_a_location(
    value: str,
) -> None:
    """A value that is a URL holds none of its own white space, so one in it is the user's."""
    assert carried({"url": value}, where="test") is DROP
    assert carried({"binding": {"location": {"path": value}}}, where="test") is DROP
