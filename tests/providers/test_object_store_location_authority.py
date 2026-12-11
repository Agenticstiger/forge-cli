# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""An http(s) location, and the endpoint variables, are written as a plain host.

``urlparse`` leaves a ``%2e`` in a host as it is, and a resolver then finds no such name, while
DuckDB's HTTP client decodes the escape and calls the host it spells. The check therefore reads
the authority as written and refuses anything but plain ASCII, and it reads ``host.`` as ``host``.
"""

from __future__ import annotations

import pytest

from fluid_build.providers._object_store_policy import (
    ObjectStoreNotAllowedError,
    check_object_store_location,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "location",
    [
        "http://169%2e254%2e169%2e254/latest/data",
        "http://%31%36%39.254.169.254/x",
        "http://127%2e0%2e0%2e1/x",
        "https://minio%2einternal/x",
        "http://169.254.169.254%2f/x",
        "http://host\\@169.254.169.254/x",
        "http://ho st/x",
        "http://host\t/x",
        "http://höst/x",
        "http://169。254。169。254/x",
        "http://u:" + "p%40ss" + "@minio/x",
        "http:///169.254.169.254:80/x",
        "http:///127.0.0.1:9000/x",
        "https:///minio:9000/x",
        "http://u@/x",
        "http://:80/x",
    ],
)
def test_a_location_host_that_is_not_plain_ascii_is_refused(location) -> None:
    with pytest.raises(ObjectStoreNotAllowedError, match="not written as a plain host"):
        check_object_store_location(location)


@pytest.mark.parametrize(
    "location",
    ["http://169.254.169.254./x", "http://169.254.169.254../x", "https://169.254.169.254.:80/x"],
)
def test_a_trailing_dot_is_the_same_host(location) -> None:
    with pytest.raises(ObjectStoreNotAllowedError, match="link-local or cloud-metadata"):
        check_object_store_location(location)


@pytest.mark.parametrize(
    "location",
    [
        "http://localhost:9000/x",
        "http://minio:9000/x",
        "https://example.com/data.parquet",
        "http://10.0.0.5/x",
        "http://user@minio/x",
        "http://minio/x?sig=a%2Fb",
        "https://example.com/a%20b.csv",
        "https://example.com/x#a%20b",
    ],
)
def test_an_ordinary_location_is_unchanged(location) -> None:
    check_object_store_location(location)


@pytest.mark.parametrize("var", ["AWS_ENDPOINT_URL", "AWS_ENDPOINT_URL_S3"])
@pytest.mark.parametrize(
    "value", ["http://169%2e254%2e169%2e254", "169%2e254%2e169%2e254:80", "http://höst:9000"]
)
def test_the_endpoint_variables_are_read_the_same_way(monkeypatch, var, value) -> None:
    monkeypatch.setenv(var, value)
    with pytest.raises(ObjectStoreNotAllowedError, match="not written as a plain host"):
        check_object_store_location("s3://lake/key.parquet")


def test_an_ordinary_endpoint_variable_is_unchanged(monkeypatch) -> None:
    monkeypatch.setenv("AWS_ENDPOINT_URL_S3", "http://localhost:4566")
    check_object_store_location("s3://lake/key.parquet")
