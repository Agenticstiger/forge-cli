# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Preview environments: the reserved ``pr-<number>`` names, the preview database names and
the record ``fluid preview create`` writes."""

from __future__ import annotations

import json
import os
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from fluid_build import preview_env as pe

pytestmark = pytest.mark.unit


class TestReservedNames:
    @pytest.mark.parametrize("name", ["pr-1", "pr-42", "pr-999999999"])
    def test_a_canonical_preview_name_gives_its_number(self, name: str) -> None:
        assert pe.is_reserved_env(name)
        assert pe.preview_number(name) == int(name[3:])

    @pytest.mark.parametrize("name", ["PR-7", "Pr-7", "pr-07", "pr-0", "pr-1234567890"])
    def test_other_spellings_are_reserved_but_name_no_preview(self, name: str) -> None:
        assert pe.is_reserved_env(name)
        assert pe.preview_number(name) is None

    @pytest.mark.parametrize(
        "name", ["prod", "pr", "pr-", "pr-x", "pre-7", "pr-7a", "spr-7", "", None, 7]
    )
    def test_ordinary_names_are_not_reserved(self, name: object) -> None:
        assert not pe.is_reserved_env(name)
        assert pe.preview_number(name) is None

    def test_the_refusal_names_the_environment_and_says_what_to_do(self) -> None:
        text = pe.reserved_env_refusal("pr-7", "--env")
        assert "--env 'pr-7'" in text
        assert "reserved" in text and "pr-<number>" in text


class TestPreviewDatabaseName:
    def test_the_name_is_the_source_and_the_number(self) -> None:
        assert pe.preview_database_name("LIBRARY", 7) == "LIBRARY__PR_7"

    @pytest.mark.parametrize(
        "source", ["library", "Library", "LIB-RARY", 'LIB"X', "", "1LIB", "LIB X"]
    )
    def test_a_source_that_is_not_an_upper_case_unquoted_name_is_refused(self, source: str) -> None:
        with pytest.raises(ValueError, match="upper-case unquoted"):
            pe.preview_database_name(source, 7)

    @pytest.mark.parametrize("pr", [0, -1, 1_000_000_000, True, "7", 7.0])
    def test_a_number_that_is_not_a_pull_request_number_is_refused(self, pr: object) -> None:
        with pytest.raises(ValueError, match="pull request number"):
            pe.preview_database_name("LIBRARY", pr)  # type: ignore[arg-type]

    def test_a_name_longer_than_snowflake_takes_is_refused(self) -> None:
        with pytest.raises(ValueError, match="255"):
            pe.preview_database_name("L" * 250, 123456)

    @pytest.mark.parametrize(
        "name,source,pr",
        [("LIBRARY__PR_7", "LIBRARY", 7), ("GYM_A__PR_12", "GYM_A", 12)],
    )
    def test_a_preview_name_is_matched_back_to_its_source_and_number(
        self, name, source, pr
    ) -> None:
        assert pe.parse_preview_database_name(name) == (source, pr)

    @pytest.mark.parametrize(
        "name",
        ["LIBRARY", "LIBRARY__PR_07", "LIBRARY__PR_", "__PR_7", "library__PR_7", "LIBRARY__PR_7X"],
    )
    def test_other_names_match_nothing(self, name: str) -> None:
        assert pe.parse_preview_database_name(name) is None


class TestTtl:
    @pytest.mark.parametrize("text,hours", [("72h", 72), ("1h", 1), ("3d", 72), ("14d", 336)])
    def test_hours_and_days_are_read(self, text: str, hours: int) -> None:
        assert pe.parse_ttl(text) == timedelta(hours=hours)

    @pytest.mark.parametrize("text", ["0h", "15d", "337h", "1w", "h", "-1h", "1.5h", ""])
    def test_a_ttl_outside_one_hour_to_fourteen_days_is_refused(self, text: str) -> None:
        with pytest.raises(ValueError, match="between 1h and 14d"):
            pe.parse_ttl(text)


def _record(**over: object) -> pe.PreviewRecord:
    now = datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc)
    fields = dict(
        pr=7,
        from_env="prod",
        contract_id="library.loans",
        created_at=now,
        expires_at=now + timedelta(hours=72),
        at=None,
        role="LIBRARY_DEPLOY",
        reviewer_roles=("LIBRARY_REVIEW",),
        tag_home=("LIBRARY", "LENDING"),
        databases=(
            pe.PreviewDatabase(source="LIBRARY", preview="LIBRARY__PR_7", schemas=("LENDING",)),
        ),
        privacy="done",
        semantic_views_reading_source=("LIBRARY__PR_7.LENDING.LOANS_MODEL",),
    )
    fields.update(over)
    return pe.PreviewRecord(**fields)  # type: ignore[arg-type]


class TestRecord:
    def test_the_record_lives_under_the_project_and_round_trips(self, tmp_path: Path) -> None:
        record = _record()
        path = pe.save_record(tmp_path, record)
        assert path.parent.parent == tmp_path / ".fluid" / "previews" and path.name == "pr-7.json"
        assert path.parent.name.startswith("library.loans-")
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
        again = pe.load_record(tmp_path, "library.loans", 7)
        assert again == record
        document = json.loads(path.read_text())
        assert document["env"] == "pr-7" and document["format"] == 1

    def test_a_missing_record_is_none(self, tmp_path: Path) -> None:
        assert pe.load_record(tmp_path, "library.loans", 7) is None

    def test_a_record_whose_preview_name_is_not_the_source_and_number_is_refused(
        self, tmp_path: Path
    ) -> None:
        bad = _record(databases=(pe.PreviewDatabase("LIBRARY", "LIBRARY", ("LENDING",)),))
        with pytest.raises(ValueError, match="LIBRARY__PR_7"):
            pe.save_record(tmp_path, bad)

    def test_a_record_edited_to_name_a_source_as_its_preview_is_refused_on_load(
        self, tmp_path: Path
    ) -> None:
        pe.save_record(tmp_path, _record())
        path = pe.record_path(tmp_path, "library.loans", 7)
        document = json.loads(path.read_text())
        document["databases"][0]["preview"] = "LIBRARY"
        path.write_text(json.dumps(document))
        with pytest.raises(ValueError, match="not the preview of"):
            pe.load_record(tmp_path, "library.loans", 7)

    def test_a_record_with_another_number_in_its_file_is_refused(self, tmp_path: Path) -> None:
        pe.save_record(tmp_path, _record())
        path = pe.record_path(tmp_path, "library.loans", 7)
        document = json.loads(path.read_text())
        document["pr"] = 8
        path.write_text(json.dumps(document))
        with pytest.raises(ValueError, match="pr-7"):
            pe.load_record(tmp_path, "library.loans", 7)

    @pytest.mark.parametrize("privacy", ["pending", "failed", "done"])
    def test_the_privacy_state_is_kept(self, tmp_path: Path, privacy: str) -> None:
        pe.save_record(tmp_path, _record(privacy=privacy))
        assert pe.load_record(tmp_path, "library.loans", 7).privacy == privacy

    def test_an_unknown_privacy_state_is_refused(self) -> None:
        with pytest.raises(ValueError, match="privacy"):
            _record(privacy="open").validate()

    def test_a_from_env_that_is_itself_a_preview_is_refused(self) -> None:
        with pytest.raises(ValueError, match="from_env"):
            _record(from_env="pr-3").validate()

    def test_two_sources_with_one_name_are_refused(self) -> None:
        one = pe.PreviewDatabase("LIBRARY", "LIBRARY__PR_7", ("LENDING",))
        with pytest.raises(ValueError, match="twice"):
            _record(databases=(one, one)).validate()

    def test_records_are_listed_by_number(self, tmp_path: Path) -> None:
        pe.save_record(
            tmp_path,
            _record(
                pr=12, databases=(pe.PreviewDatabase("LIBRARY", "LIBRARY__PR_12", ("LENDING",)),)
            ),
        )
        pe.save_record(tmp_path, _record())
        assert [r.pr for r in pe.list_records(tmp_path)[0]] == [7, 12]

    def test_delete_removes_only_that_record(self, tmp_path: Path) -> None:
        pe.save_record(tmp_path, _record())
        pe.save_record(
            tmp_path,
            _record(
                pr=12, databases=(pe.PreviewDatabase("LIBRARY", "LIBRARY__PR_12", ("LENDING",)),)
            ),
        )
        assert pe.delete_record(tmp_path, "library.loans", 7) is True
        assert pe.delete_record(tmp_path, "library.loans", 7) is False
        assert [r.pr for r in pe.list_records(tmp_path)[0]] == [12]

    def test_two_products_with_one_number_keep_two_records(self, tmp_path: Path) -> None:
        gym = _record(
            contract_id="gym.visits",
            databases=(pe.PreviewDatabase("GYM", "GYM__PR_7", ("VISITS",)),),
            tag_home=("GYM", "VISITS"),
        )
        pe.save_record(tmp_path, _record())
        pe.save_record(tmp_path, gym)
        assert pe.load_record(tmp_path, "library.loans", 7).previews == ("LIBRARY__PR_7",)
        assert pe.load_record(tmp_path, "gym.visits", 7).previews == ("GYM__PR_7",)
        assert [r.contract_id for r in pe.list_records(tmp_path)[0]] == [
            "gym.visits",
            "library.loans",
        ]

    def test_a_record_of_another_product_in_a_products_folder_is_refused(
        self, tmp_path: Path
    ) -> None:
        pe.save_record(tmp_path, _record())
        path = pe.record_path(tmp_path, "library.loans", 7)
        document = json.loads(path.read_text())
        document["contract_id"] = "gym.visits"
        path.write_text(json.dumps(document))
        with pytest.raises(ValueError, match="another product"):
            pe.load_record(tmp_path, "library.loans", 7)

    def test_a_corrupt_record_is_named_and_the_others_still_listed(self, tmp_path: Path) -> None:
        pe.save_record(tmp_path, _record())
        bad = pe.record_path(tmp_path, "library.loans", 9)
        bad.write_text("{not json")
        records, problems = pe.list_records(tmp_path)
        assert [r.pr for r in records] == [7]
        assert len(problems) == 1 and "pr-9.json" in problems[0]
