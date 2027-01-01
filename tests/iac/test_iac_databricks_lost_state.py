# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``databricks_lost_state``: what an apply without its earlier state finds again by name, and the
test files it clears, against a stub of the workspace API."""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Tuple

import pytest

from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.importer import ImportBlock
from fluid_build.iac.providers import databricks_lost_state as lost
from fluid_build.iac.providers.databricks_alerts import OwnerAlert, product_of
from fluid_build.iac.providers.databricks_dbt_tests import rules_folders
from fluid_build.iac.providers.databricks_jobs import DbtJob

NAME = "fluid shop.orders daily (main.sales)"
ALERT_NAME = "fluid main.sales.orders data quality"
SUMMARY = "shop.orders orders: main.sales.orders data quality is unhealthy"
TAGS = {"fluid_product": "shop.orders", "fluid_build": "daily"}
RESOURCES = {
    "databricks_job": {"shop_orders_daily": {"name": NAME, "tags": {**TAGS, "team": "sales"}}},
    "databricks_alert_v2": {"orders": {"display_name": ALERT_NAME, "custom_summary": SUMMARY}},
    "databricks_sql_table": {"orders": {"name": "orders"}},
}
JOB, ALERT = "databricks_job.shop_orders_daily", "databricks_alert_v2.orders"
ME = "ci@garden.example.org"
ROOT = f"/Users/{ME}/.fluid/orders/sales/daily/files"


class NotFound(Exception):
    pass


class Workspace:
    """The four lists this module reads, and the one call it writes with."""

    def __init__(self, jobs=(), alerts=(), files=(), fail: Optional[str] = None) -> None:
        self.jobs, self.alerts, self.files = list(jobs), list(alerts), set(files)
        self.fail, self.calls, self.listing = fail, [], {}
        self.api_client = self

    def do(self, method: str, path: str, query: Any = None, body: Any = None) -> Dict[str, Any]:
        self.calls.append((method, path))
        if self.fail and self.fail in path:
            raise RuntimeError(f"the workspace said no: {(query or body or {}).get('path')}")
        if path.endswith("/scim/v2/Me"):
            return {"userName": ME}
        if path == "/api/2.2/jobs/list":
            return {"jobs": self.jobs}
        if path == "/api/2.0/alerts":
            return {"alerts": self.alerts}
        if path == "/api/2.0/workspace/delete":
            assert set(body) == {"path"}, "never a recursive delete"
            self.files.remove(body["path"])
            return {}
        assert (method, path) == ("GET", "/api/2.0/workspace/list"), (method, path)
        folder = query["path"]
        if folder in self.listing:
            return self.listing[folder]
        below = [f for f in self.files if f.startswith(f"{folder}/")]
        if not below:
            raise NotFound(f"Path ({folder}) doesn't exist.")
        out: Dict[str, str] = {}
        for file in below:
            head, _, rest = file[len(folder) + 1 :].partition("/")
            out[f"{folder}/{head}"] = "DIRECTORY" if rest else "FILE"
        return {"objects": [{"path": p, "object_type": kind} for p, kind in out.items()]}


def job(
    job_id: int = 7, tags: Optional[Mapping[str, str]] = None, name: str = NAME, maker: Any = ME
) -> Dict[str, Any]:
    found = {
        "job_id": job_id,
        "settings": {"name": name, "tags": dict(TAGS if tags is None else tags)},
    }
    return found if maker is None else {**found, "creator_user_name": maker}


def alert(alert_id: str = "a-1", maker: Any = ME, **more: Any) -> Dict[str, Any]:
    found = {"id": alert_id, "display_name": ALERT_NAME, "custom_summary": SUMMARY, **more}
    return found if maker is None else {**found, "owner_user_name": maker}


def find(workspace: Workspace, in_state=()) -> Tuple[List[ImportBlock], List[str]]:
    said: List[str] = []
    blocks = lost.imports_by_name(RESOURCES, set(in_state), said.append, lambda: workspace)
    return blocks, said


class TestImportsByName:
    def test_one_job_and_one_alert_are_taken_over(self) -> None:
        blocks, said = find(Workspace([job(7)], [alert("a-1")]))
        assert blocks == [ImportBlock(JOB, "7"), ImportBlock(ALERT, "a-1")]
        assert "(id 7)" in said[0] and "(id a-1)" in said[1]

    def test_none_is_created_as_before(self) -> None:
        assert find(Workspace()) == ([], [])

    def test_what_the_state_holds_is_not_looked_for(self) -> None:
        workspace = Workspace([job(7), job(8)], [alert()])
        assert find(workspace, [JOB, ALERT]) == ([], [])
        assert workspace.calls == []

    def test_only_the_exact_name_counts(self) -> None:
        near = [job(7, name=NAME.upper()), job(8, name=f"{NAME} copy")]
        assert find(Workspace(near, [alert(display_name=f"{ALERT_NAME} 2")])) == ([], [])

    def test_an_alert_in_the_trash_is_not_found_again(self) -> None:
        assert find(Workspace([], [alert(lifecycle_state="DELETED")])) == ([], [])

    @pytest.mark.parametrize(
        "workspace, kind",
        [
            (Workspace([job(7), job(8)]), "databricks-job-several"),
            (Workspace([], [alert("7"), alert("8")]), "databricks-alert-several"),
        ],
    )
    def test_several_stop_the_run_and_name_the_ids(self, workspace: Workspace, kind: str) -> None:
        with pytest.raises(UnsupportedBindingError) as refused:
            find(workspace)
        assert refused.value.kind == kind
        assert "ids 7, 8" in str(refused.value) and "Nothing was changed" in str(refused.value)

    @pytest.mark.parametrize("maker", ["other@garden.example.org", None, "", "Unavailable"])
    @pytest.mark.parametrize("what", ["job", "alert"])
    def test_what_another_identity_made_is_not_taken_over(self, what: str, maker: Any) -> None:
        """Its maker goes on being able to change it, and the name and the tags can be copied."""
        workspace = (
            Workspace([job(7, maker=maker)])
            if what == "job"
            else Workspace([], [alert("7", maker)])
        )
        with pytest.raises(UnsupportedBindingError) as refused:
            find(workspace)
        assert refused.value.kind == f"databricks-{what}-of-another-identity"
        assert "id 7 of" in str(refused.value) and ME in str(refused.value)

    def test_anothers_beside_ones_own_does_not_block_the_run(self) -> None:
        other = "other@garden.example.org"
        workspace = Workspace(
            [job(7), job(8, {}, maker=other)], [alert("a-2", other), alert("a-1", ME.upper())]
        )
        blocks, said = find(workspace)
        assert blocks == [ImportBlock(JOB, "7"), ImportBlock(ALERT, "a-1")]
        assert [line for line in said if "(ids 8)" in line or "(ids a-2)" in line] == said[1::2]

    @pytest.mark.parametrize(
        "summary, says",
        [
            ("shop.returns orders: main.sales.orders data quality is unhealthy", "'shop.returns'"),
            ("[critical] shop orders: main.sales.orders freshness is unhealthy", "'shop'"),
            ("Orders look bad today", "names no product"),
            (None, "names no product"),
        ],
    )
    def test_an_alert_of_another_product_on_the_table_is_left(
        self, summary: Any, says: str
    ) -> None:
        """Its name says only the table: taken over, each apply would take it from the other and
        its owner would hear nothing more."""
        with pytest.raises(UnsupportedBindingError) as refused:
            find(Workspace([], [alert("a-1", custom_summary=summary)]))
        assert refused.value.kind == "databricks-alert-of-another" and says in str(refused.value)

    def test_two_ids_that_cannot_be_read_back_are_not_the_same_product(self) -> None:
        """An id with a blank, which the schema refuses, names no product in a summary."""
        spaced = "shop orders orders: main.sales.orders data quality is unhealthy"
        resources = {
            "databricks_alert_v2": {"o": {"display_name": ALERT_NAME, "custom_summary": spaced}}
        }
        workspace = Workspace(
            [], [alert("a-1", custom_summary=spaced.replace("orders", "returns", 1))]
        )
        with pytest.raises(UnsupportedBindingError) as refused:
            lost.imports_by_name(resources, (), print, lambda: workspace)
        assert refused.value.kind == "databricks-alert-of-another"

    def test_an_alert_is_found_again_when_its_severity_or_expose_changed(self) -> None:
        summary = "[warning] shop.orders orders_v2: main.sales.orders freshness is unhealthy"
        assert find(Workspace([], [alert("a-1", custom_summary=summary)]))[0]

    def test_a_list_that_never_ends_is_not_taken_for_none(self) -> None:
        workspace = Workspace()
        workspace.do = lambda method, path, query=None: {"next_page_token": "again"}  # type: ignore
        with pytest.raises(UnsupportedBindingError) as refused:
            lost.imports_by_name(RESOURCES, {JOB}, print, lambda: workspace)
        assert refused.value.kind == "databricks-lookup-failed" and "never ended" in str(
            refused.value
        )

    @pytest.mark.parametrize("answer", [None, [], "no", {"has_more": True}])
    def test_an_answer_that_cannot_be_read_is_not_taken_for_none(self, answer: Any) -> None:
        workspace = Workspace()
        workspace.do = lambda method, path, query=None: answer  # type: ignore
        with pytest.raises(UnsupportedBindingError) as refused:
            lost.imports_by_name(RESOURCES, {ALERT}, print, lambda: workspace)
        assert refused.value.kind == "databricks-lookup-failed"

    def test_a_token_is_followed_from_an_empty_page_without_has_more(self) -> None:
        """A live Jobs list has no ``has_more``."""
        pages = [{"jobs": [], "next_page_token": "2"}, {"jobs": [job(7)]}]
        workspace = Workspace()
        workspace.do = lambda method, path, query=None: (  # type: ignore
            {"userName": ME} if path.endswith("/Me") else pages.pop(0)
        )
        found = lost.imports_by_name(RESOURCES, {ALERT}, print, lambda: workspace)
        assert found == [ImportBlock(JOB, "7")] and pages == []

    def test_a_credential_that_is_refused_keeps_its_own_way_out(self) -> None:
        own = UnsupportedBindingError("databricks-auth", "two credentials", ("Unset one.",))

        def refused_client() -> Any:
            raise own

        with pytest.raises(UnsupportedBindingError) as refused:
            lost.imports_by_name(RESOURCES, (), print, refused_client)
        assert refused.value is own

    @pytest.mark.parametrize("tags", [{}, {**TAGS, "fluid_build": "hourly"}])
    def test_a_job_that_is_not_this_builds_stops_the_run(self, tags: Dict[str, str]) -> None:
        with pytest.raises(UnsupportedBindingError) as refused:
            find(Workspace([job(7, tags)]))
        assert refused.value.kind == "databricks-job-of-another" and "id 7" in str(refused.value)

    @pytest.mark.parametrize("bad", ["", "--help", "a b", "../x"])
    def test_an_id_that_is_none_never_reaches_the_import(self, bad: str) -> None:
        with pytest.raises(UnsupportedBindingError) as refused:
            find(Workspace([], [alert(bad)]))
        assert refused.value.kind == "databricks-alert-unreadable"

    @pytest.mark.parametrize("path", ["jobs/list", "alerts"])
    def test_a_look_up_that_fails_stops_the_run(self, path: str) -> None:
        with pytest.raises(UnsupportedBindingError) as refused:
            find(Workspace([job()], [alert()], fail=path))
        assert refused.value.kind == "databricks-lookup-failed"
        assert "the workspace said no" in str(refused.value)

    def test_without_the_extra_it_says_so_and_goes_on(self) -> None:
        def no_sdk() -> Any:
            raise ImportError("databricks")

        said: List[str] = []
        assert lost.imports_by_name(RESOURCES, (), said.append, no_sdk) == []
        assert NAME in said[0] and "data-product-forge[databricks]" in said[0]


def dbt_job(**more: Any) -> DbtJob:
    values = {
        "build_id": "daily",
        "name": NAME,
        "address": JOB,
        "source": "WORKSPACE",
        "trigger": "manual",
        "files": ("dbt_project.yml", "tests/fluid_dq/orders/filled.sql"),
        "root": "/.fluid/orders/sales/daily/files",
        "test_folders": ("tests/fluid_dq",),
        **more,
    }
    return DbtJob(**values)


NOW = f"{ROOT}/tests/fluid_dq/orders/filled.sql"
OLD = f"{ROOT}/tests/fluid_dq/orders/amounts.sql"
OWN = f"{ROOT}/tests/own.sql"


class TestOldTests:
    def _run(self, workspace: Workspace, *jobs: DbtJob, dry_run: bool = False) -> List[str]:
        said: List[str] = []
        lost.remove_old_tests(jobs or (dbt_job(),), said.append, lambda: workspace, dry_run=dry_run)
        return said

    def test_only_a_test_the_contract_does_not_write_is_deleted(self) -> None:
        workspace = Workspace(files=[NOW, OLD, OWN])
        [said] = self._run(workspace)
        assert workspace.files == {NOW, OWN}
        assert "tests/fluid_dq/orders/amounts.sql" in said and "removed" in said

    def test_a_contract_with_no_rule_left_clears_them_all(self) -> None:
        workspace = Workspace(files=[NOW, OLD, OWN])
        self._run(workspace, dbt_job(files=("dbt_project.yml",)))
        assert workspace.files == {OWN}

    def test_a_test_in_a_later_test_path_goes_too(self) -> None:
        """The path an earlier apply wrote to may not be the first one any more."""
        moved = f"{ROOT}/checks/fluid_dq/orders/filled.sql"
        workspace = Workspace(files=[NOW, OLD, moved])
        files = ("dbt_project.yml", "checks/fluid_dq/orders/filled.sql")
        folders = ("checks/fluid_dq", "tests/fluid_dq")
        self._run(workspace, dbt_job(files=files, test_folders=folders))
        assert workspace.files == {moved}

    def test_a_name_the_workspace_spells_otherwise_is_the_same_file(self) -> None:
        """``é`` is one character or two, and a project on a Mac may bring the second."""
        one, two = "tests/fluid_dq/orders/caf\u00e9.sql", "tests/fluid_dq/orders/cafe\u0301.sql"
        for uploaded, listed in ((one, two), (two, one)):
            workspace = Workspace(files=[f"{ROOT}/{listed}", OLD])
            self._run(workspace, dbt_job(files=("dbt_project.yml", uploaded)))
            assert workspace.files == {f"{ROOT}/{listed}"}

    def test_a_dry_run_names_them_and_deletes_none(self) -> None:
        workspace = Workspace(files=[NOW, OLD])
        [said] = self._run(workspace, dry_run=True)
        assert workspace.files == {NOW, OLD} and "amounts.sql" in said and "removed" not in said

    def test_nothing_old_says_nothing(self) -> None:
        assert self._run(Workspace(files=[NOW])) == []
        assert self._run(Workspace()) == []

    def test_a_git_source_uploads_no_test_and_asks_nothing(self) -> None:
        workspace = Workspace(files=[OLD])
        assert self._run(workspace, dbt_job(source="GIT", test_folders=())) == []
        assert workspace.calls == []

    def test_a_path_outside_the_folder_is_never_deleted(self) -> None:
        """Whatever the server lists: another file is not this folder's."""
        elsewhere = "/Users/somebody/report.sql"
        workspace = Workspace(files=[elsewhere])
        folder = f"{ROOT}/tests/fluid_dq"
        workspace.listing[folder] = {
            "objects": [
                {"path": elsewhere, "object_type": "FILE"},
                {"path": f"{folder}x/y.sql", "object_type": "FILE"},
                {"path": f"{folder}/../../dbt_project.yml", "object_type": "FILE"},
                {"path": f"{folder}/..", "object_type": "DIRECTORY"},
                {"path": f"{folder}/../../../../../other/files", "object_type": "DIRECTORY"},
                {"path": f"{folder}/", "object_type": "DIRECTORY"},
                {"path": f"{folder}/book", "object_type": "NOTEBOOK"},
                "not an object",
            ]
        }
        assert self._run(workspace) == [] and workspace.files == {elsewhere}

    @pytest.mark.parametrize("path", ["workspace/list", "workspace/delete", "scim"])
    def test_a_failure_is_said_and_does_not_fail_the_apply(self, path: str) -> None:
        [said] = self._run(Workspace(files=[NOW, OLD], fail=path))
        assert "the workspace said no" in said and ME not in said


@pytest.mark.parametrize(
    "project, folders",
    [
        (b"name: a\n", ("tests/fluid_dq",)),
        (b"test-paths: [checks, tests, checks]\n", ("checks/fluid_dq", "tests/fluid_dq")),
        (b"test-paths: []\n", ()),
        (b"test-paths: ['../elsewhere', '/tmp', tests]\n", ("tests/fluid_dq",)),
        (b'test-paths: ["\\ud800"]\n', ()),
    ],
)
def test_the_folders_of_the_rules_tests(project: bytes, folders: Tuple[str, ...]) -> None:
    assert rules_folders([("dbt_project.yml", project)]) == folders


@pytest.mark.parametrize("severity", [None, "info", "warning", "critical"])
def test_the_product_is_read_back_from_the_summary_the_alert_is_given(severity: Any) -> None:
    given = OwnerAlert("shop.orders-v2", "o", "main", "s", "t", "status", "a@b.example", severity)
    assert product_of(given.body("wh")) == "shop.orders-v2"


def test_the_settings_of_the_client_stay_out_of_a_message() -> None:
    exc = RuntimeError(
        "no access. Config: host=https://adb.example, token=***. Env: DATABRICKS_HOST"
    )
    assert lost._why(exc) == "no access"
    far = RuntimeError(f"{'x' * 380} /Users/{ME}/.fluid is locked")
    assert "ci@" not in lost._why(far, f"/Users/{ME}")
