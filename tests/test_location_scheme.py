# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A URL scheme in a location is read the same way by every classifier.

A binding written ``S3://bucket/out/members.csv`` validated, and the acquisition build on
DuckDB then took it for a relative local path: the run reported success and the file landed in
a folder named ``S3:``. One classifier matched the scheme in any case, two matched only
``s3://``. They all ask ``util.location_scheme`` now, and a writer hands one spelling on.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from fluid_build.build_runners.duckdb.runner import (
    _is_remote_uri,
    _required_extensions,
    _resolve_destination_path,
)
from fluid_build.providers._duckdb_sandbox import DuckDBAllowlist, is_remote_location
from fluid_build.providers.local.local import _is_s3_uri
from fluid_build.util.location_scheme import has_scheme, lower_scheme, url_scheme
from tests.build_runners.test_duckdb_destination_bucket import _Ctx

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("no_ambient_aws_identity")]

SPELLINGS = ["s3://garden/out/members.csv", "S3://garden/out/members.csv", "s3://garden/OUT/m.csv"]


class TestTheHelper:
    @pytest.mark.parametrize(
        "text, scheme",
        [
            ("s3://b/k", "s3"),
            ("S3://b/k", "s3"),
            ("Https://host/x", "https"),
            ("data/x.csv", None),
            ("./s3://b/k", None),
            ("C:\\data\\x.csv", None),
            ("C://data/x.csv", None),  # a drive letter written with two slashes is a path
            ("s3:/b/k", None),
            ("", None),
            (None, None),
            (3, None),
        ],
    )
    def test_url_scheme(self, text: Any, scheme: Any) -> None:
        assert url_scheme(text) == scheme

    def test_only_the_scheme_changes_case(self) -> None:
        assert lower_scheme("S3://Garden/Out/X.csv") == "s3://Garden/Out/X.csv"
        assert lower_scheme("out/X.csv") == "out/X.csv"
        assert lower_scheme(None) is None

    def test_has_scheme(self) -> None:
        assert has_scheme("GS://b/k", "s3", "gs") is True
        assert has_scheme("out/k", "s3", "gs") is False


class TestEveryClassifierAgrees:
    @pytest.mark.parametrize("uri", SPELLINGS)
    def test_the_local_provider_reads_an_object(self, uri: str) -> None:
        assert _is_s3_uri(uri) is True

    @pytest.mark.parametrize("uri", SPELLINGS)
    def test_the_runner_reads_a_remote_uri_and_loads_the_object_store_extensions(
        self, uri: str
    ) -> None:
        assert _is_remote_uri(uri) is True
        assert _required_extensions("filesystem", uri) == ["httpfs"]

    @pytest.mark.parametrize("uri", SPELLINGS)
    def test_the_sandbox_reads_a_remote_location_and_grants_its_prefix_lower_case(
        self, uri: str
    ) -> None:
        assert is_remote_location(uri) is True
        allow = DuckDBAllowlist.none().with_locations(uri)
        assert allow.remote_prefixes
        assert all(p.startswith("s3://") for p in allow.remote_prefixes), allow.remote_prefixes


class TestALandingNamesTheObjectNotAFolder:
    @pytest.mark.parametrize("path", ["s3://garden/out/members.csv", "S3://garden/out/members.csv"])
    def test_both_spellings_resolve_to_the_same_object(self, tmp_path: Path, path: str) -> None:
        binding = {"platform": "local", "format": "csv", "location": {"path": path}}
        got = _resolve_destination_path(
            _Ctx(binding, tmp_path, streams=["members"]), "members", "csv", tmp_path
        )
        assert got == "s3://garden/out/members.csv"
        assert not list(tmp_path.iterdir()), "nothing is created on this machine"

    @pytest.mark.parametrize("path", ["ftp://garden/out/members.csv", "FTP://garden/x.csv"])
    def test_a_scheme_a_build_cannot_write_is_refused_not_made_a_folder(
        self, tmp_path: Path, path: str
    ) -> None:
        from fluid_build.build_runners.duckdb.runner import UnreadableLocationError

        binding = {"platform": "local", "format": "csv", "location": {"path": path}}
        with pytest.raises(UnreadableLocationError) as caught:
            _resolve_destination_path(
                _Ctx(binding, tmp_path, streams=["members"]), "members", "csv", tmp_path
            )
        assert "ftp://" in caught.value.what and "s3://bucket/key" in caught.value.fix
        assert not list(tmp_path.iterdir())


class TestWhatReachesDuckdbHasOneSpelling:
    def test_a_resolved_binding_path_names_the_scheme_in_lower_case(self, tmp_path: Path) -> None:
        from fluid_build.util.binding_paths import resolve_binding_path

        assert resolve_binding_path("S3://Garden/Out/x.csv", tmp_path) == "s3://Garden/Out/x.csv"
        assert resolve_binding_path("out/x.csv", tmp_path) == str(tmp_path / "out" / "x.csv")

    def test_an_output_spec_is_handed_to_the_copy_in_lower_case(self) -> None:
        from fluid_build.providers.local.local import LocalProvider

        got = LocalProvider._remote_output({"path": "S3://garden/out/x.parquet"})
        assert got == ("s3://garden/out/x.parquet", "parquet")
        assert LocalProvider._remote_output({"path": "out/x.parquet"}) is None
