# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``bindings.json`` lists on Google Cloud what ``fluid apply`` deploys: every principal, on the
dataset, table or bucket it is granted on, with its roles. Compared with the module itself."""

from __future__ import annotations

import argparse
import json
import logging
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import pytest

from fluid_build.iac import get_iac_plugin, published_texts
from fluid_build.policy import gcp_bindings
from fluid_build.policy.compiler import NO_GRANTS, compile_policy

pytestmark = [pytest.mark.unit, pytest.mark.provider]

READERS, WRITERS = "group:readers@library.org", "group:writers@library.org"


def _expose(
    name: str, fmt: Optional[str], location: Dict[str, Any], **binding: Any
) -> Dict[str, Any]:
    place = {"platform": "gcp", "location": {"region": "europe-west1", **location}, **binding}
    if fmt:
        place["format"] = fmt
    return {
        "exposeId": name,
        "binding": place,
        "contract": {"schema": [{"name": "branch", "type": "string"}]},
    }


def _table(name: str, dataset: str = "library", **location: Any) -> Dict[str, Any]:
    where = {"project": "library-prod", "dataset": dataset, "table": name, **location}
    return _expose(name, "bigquery_table", where)


def _grant(principal: str = READERS, *permissions: str, **more: Any) -> Dict[str, Any]:
    return {"principal": principal, "permissions": list(permissions or ["read"]), **more}


def _only(name: str) -> List[str]:
    return [f"$.exposes[?(@.exposeId=='{name}')]"]


def _contract(exposes: List[Dict[str, Any]], *grants: Dict[str, Any], **more: Any) -> Dict:
    return {
        "fluidVersion": "0.7.7",
        "id": "library",
        "exposes": exposes,
        "accessPolicy": {"grants": list(grants or [_grant()])},
        **more,
    }


def _deployed(contract: Dict[str, Any]) -> Set[Tuple[str, str, str]]:
    """``{(resource type, principal, role)}`` of the members of the contract's principals."""
    resources = get_iac_plugin("gcp").emit(contract, [])
    return {
        (kind, body["member"], body["role"])
        for kind, bodies in resources.items()
        if kind.endswith("_iam_member") and "kms" not in kind
        for body in bodies.values()
    }


_TYPES = {
    "bigquery.dataset": "google_bigquery_dataset_iam_member",
    "bigquery.table": "google_bigquery_table_iam_member",
    "gcs.bucket": "google_storage_bucket_iam_member",
    "datacatalog.policy_tag": "google_data_catalog_policy_tag_iam_member",
    "bigquery.data_policy": "google_bigquery_datapolicy_data_policy_iam_member",
}


def _reported(bindings: List[Dict[str, Any]]) -> Set[Tuple[str, str, str]]:
    return {(_TYPES[b["resource_type"]], b["principal"], r) for b in bindings for r in b["roles"]}


_SHELF = {"project": "library-prod", "dataset": "library", "view": "late", "query": "SELECT 1"}
_ICEBERG = {"bucket": "library-lake", "path": "loans/", "catalog": "biglake"}


@pytest.mark.parametrize(
    ("expose", "resource"),
    [
        (_table("loans"), "library-prod.library"),
        (_expose("late", "bigquery_view", _SHELF), "library-prod.library"),
        (_expose("late", None, {"dataset": "library", "table": "late"}), "library"),
        (_expose("files", "gcs_bucket", {"bucket": "library-files"}), "library-files"),
        (_expose("files", "gcs_file", {"bucket": "library-files", "path": "a/"}), "library-files"),
        (_expose("loans", "iceberg", _ICEBERG), "library-lake"),
    ],
    ids=["table", "view", "no-format", "bucket", "file", "iceberg"],
)
def test_every_shape_that_apply_grants_on_is_listed(expose, resource):
    contract = _contract([expose], _grant(), _grant(WRITERS, "read", "write"))
    bindings, warnings = compile_policy(contract)
    assert _reported(bindings) == _deployed(contract) != set()
    assert {b["resource_id"] for b in bindings} == {resource}
    assert {b["principal"] for b in bindings} == {READERS, WRITERS}
    assert warnings == []


def test_one_grant_on_one_table_is_one_entry():
    """The shape that readers of the file know."""
    (binding,), warnings = compile_policy(_contract([_table("loans")]))
    assert binding == {
        "provider": "gcp",
        "resource_type": "bigquery.dataset",
        "resource_id": "library-prod.library",
        "project": "library-prod",
        "dataset": "library",
        "principal": READERS,
        "roles": ["roles/bigquery.dataViewer"],
    }
    assert warnings == []


def test_several_roles_on_one_resource_are_one_entry():
    grants = [_grant(), _grant(READERS, "write")]
    (binding,), _ = compile_policy(_contract([_table("loans")], *grants))
    assert sorted(binding["roles"]) == ["roles/bigquery.dataEditor", "roles/bigquery.dataViewer"]


def test_a_grant_on_one_of_two_tables_is_listed_on_that_table():
    contract = _contract([_table("loans"), _table("fines")], _grant(resources=_only("fines")))
    (binding,), _ = compile_policy(contract)
    assert binding["resource_type"] == "bigquery.table"
    assert binding["resource_id"] == "library-prod.library.fines" and binding["table"] == "fines"
    assert _reported([binding]) == _deployed(contract)


def test_a_principal_is_listed_as_the_identity_it_is_mapped_to():
    expose = _table("loans")
    expose["binding"]["principals"] = {"group:desk": [READERS, "serviceAccount:x@a.iam.gserviceaccount.com"]}  # fmt: skip
    contract = _contract([expose], _grant("group:desk"))
    bindings, _ = compile_policy(contract)
    assert {b["principal"] for b in bindings} == {
        READERS,
        "serviceAccount:x@a.iam.gserviceaccount.com",
    }
    assert _reported(bindings) == _deployed(contract)


def test_a_grant_on_a_shared_bucket_says_its_condition():
    expose = _expose("files", "gcs_bucket", {"bucket": "library-pool", "path": "loans/"})
    contract = _contract([expose], packaging={"mode": "shared", "pool": "library-pool"})
    (binding,), _ = compile_policy(contract)
    assert binding["resource_id"] == "library-pool" and "loans/" in binding["condition"]


def _restricted(name: str, dataset: str, **rule: Any) -> Dict[str, Any]:
    expose = _table(name, dataset)
    limit = {"principal": READERS, "columns": ["branch"], "access": "allow"}
    expose["policy"] = {"authz": {"columnRestrictions": [{**limit, **rule}]}}
    return expose


def test_the_readers_of_a_restricted_column_are_listed_by_their_table():
    contract = _contract([_restricted("loans", "adults"), _restricted("fines", "children")])
    bindings, _ = compile_policy(contract)
    assert _reported(bindings) == _deployed(contract)
    tags = {b["resource_id"] for b in bindings if b["resource_type"] == "datacatalog.policy_tag"}
    assert tags == {
        "library-prod.adults.loans: loans branch",
        "library-prod.children.fines: fines branch",
    }


def test_access_that_no_grant_of_the_contract_names_is_listed():
    """``policy.authz.readers`` reads a restricted column without an ``accessPolicy`` grant."""
    expose = _restricted("loans", "library")
    expose["policy"]["authz"]["readers"] = [READERS]
    contract = _contract([expose])
    del contract["accessPolicy"]
    bindings, warnings = compile_policy(contract)
    assert _reported(bindings) == _deployed(contract) != set()
    assert NO_GRANTS in warnings


class TestWhatApplyRefuses:
    """It deploys a contract whole or not at all, so nothing of it is listed."""

    @pytest.mark.parametrize(
        ("contract", "named"),
        [
            (_contract([_table("loans")], _grant("team-library"), _grant(WRITERS)), "team-library"),
            (_contract([_table("loans")], _grant(conditions={"ip": "x"}), _grant(WRITERS)), READERS),
            (_contract([_table("loans")], _grant(resources=["$.exposes[0]"]), _grant(WRITERS)), READERS),
            (_contract([_table("loans")], sovereignty={"jurisdiction": "US", "enforcementMode": "strict"}), "europe-west1"),
        ],
        ids=["no identity", "conditions", "unreadable scope", "sovereignty"],
    )  # fmt: skip
    def test_there_is_no_entry_and_the_reason_is_a_warning(self, contract, named):
        with pytest.raises(Exception):  # noqa: B017 - each refusal has a type of its own
            get_iac_plugin("gcp").emit(contract, [])
        bindings, warnings = compile_policy(contract)
        assert bindings == []
        (said,) = [w for w in warnings if "none of its access is deployed" in w]
        assert named in said

    def test_the_entries_of_another_cloud_stay(self):
        files = _expose("files", "s3_file", {"bucket": "library-files"}, platform="aws")
        contract = _contract([_table("loans"), files], _grant("team-library"))
        bindings, _ = compile_policy(contract)
        assert {b["provider"] for b in bindings} == {"aws"}


class TestAPermissionWithoutARole:
    @pytest.mark.parametrize(
        ("expose", "permissions", "named"),
        [
            (_table("loans"), ["read", "manage"], "manage gives no role"),
            (_expose("f", "gcs_file", {"bucket": "b"}), ["insert", "update"], "insert, update gives"),
            (_table("loans"), None, "it names no permission"),
        ],
    )  # fmt: skip
    def test_is_a_warning(self, expose, permissions, named):
        grant = {"principal": READERS, **({"permissions": permissions} if permissions else {})}
        contract = _contract([expose], grant)
        bindings, warnings = compile_policy(contract)
        assert _reported(bindings) == _deployed(contract)
        assert [w for w in warnings if READERS in w and named in w], warnings

    def test_so_is_a_grant_on_an_expose_that_takes_none(self):
        topic = _expose("events", "pubsub_topic", {"topic": "{{ env.TOPIC }}"})
        nowhere = _expose("shelf", "iceberg", {"region": "{{ env.REGION }}"})
        bindings, warnings = compile_policy(_contract([topic, nowhere]))
        assert bindings == []
        said = [w for w in warnings if "deploys no access there" in w]
        assert ["'events'" in said[0], "'shelf'" in said[1]] == [True, True]


class TestValuesOfTheEnvironment:
    """The contract is judged as apply reads it. Others read the file, and a variable's name does
    not say whether its value is a secret, so neither the file nor a warning holds one."""

    #: One word of it stands in every value below.
    HELD = "hushhush"

    def _contract(self, **changes: Any) -> Dict[str, Any]:
        expose = _table("loans", project="{{ env.LIBRARY_PROJECT }}", region="{{ env.REGION }}")
        expose["binding"]["principals"] = {"group:desk": "{{ env.DESK }}"}
        rule = {"allowedRegions": ["europe-west1"]}
        return _contract([expose], _grant("group:desk"), **{"sovereignty": rule, **changes})

    @pytest.fixture(autouse=True)
    def _values(self, monkeypatch):
        monkeypatch.setenv("LIBRARY_PROJECT", f"{self.HELD}-project")
        monkeypatch.setenv("REGION", "europe-west1")
        monkeypatch.setenv("DESK", f"group:{self.HELD}@library.org")

    def _compile(self, contract: Dict[str, Any], caplog: Any) -> Tuple[List[Any], List[str]]:
        with caplog.at_level(logging.DEBUG):
            bindings, warnings = compile_policy(contract)
        assert self.HELD not in json.dumps([bindings, warnings]) + caplog.text
        return bindings, warnings

    def test_are_judged_and_not_written(self, caplog):
        """The contract as it is written is refused: a placeholder is no region, no identity."""
        (binding,), warnings = self._compile(self._contract(), caplog)
        assert binding == {
            "provider": "gcp",
            "resource_type": "bigquery.dataset",
            "resource_id": "{{ env.LIBRARY_PROJECT }}.library",
            "project": "{{ env.LIBRARY_PROJECT }}",
            "dataset": "library",
            "principal": "{{ env.DESK }}",
            "roles": ["roles/bigquery.dataViewer"],
        }
        assert warnings == []

    def test_two_of_them_stay_two_entries(self, monkeypatch, caplog):
        monkeypatch.setenv("BOARD", f"user:{self.HELD}.board@library.org")
        contract = self._contract()
        binding = contract["exposes"][0]["binding"]
        binding["principals"]["group:board"] = "{{ env.BOARD }}"
        contract["accessPolicy"]["grants"].append(_grant("group:board", "write"))
        bindings, _ = self._compile(contract, caplog)
        assert {b["principal"]: b["roles"] for b in bindings} == {
            "{{ env.DESK }}": ["roles/bigquery.dataViewer"],
            "{{ env.BOARD }}": ["roles/bigquery.dataEditor"],
        }

    @pytest.mark.parametrize(
        ("value", "location", "bucket"),
        [
            (f"gs://{HELD}-lake/loans", {"warehouse": "{{ env.PLACE }}"}, "{{ env.PLACE }}"),
            (
                f"{HELD}-lake",
                {"warehouse": "gs://a-{{ env.PLACE }}/loans"},
                "a-{{ env.PLACE }}",
            ),
        ],
        ids=["a part of a value", "a part of a text"],
    )
    def test_a_part_of_one_is_not_written_either(
        self, monkeypatch, caplog, value, location, bucket
    ):
        monkeypatch.setenv("PLACE", value)
        contract = _contract([_expose("loans", "iceberg", location)])
        (entry,), warnings = self._compile(contract, caplog)
        assert entry["bucket"] == entry["resource_id"] == bucket and warnings == []

    @pytest.mark.parametrize("spelled", ["serviceaccount:{}", "serviceAccount: {}", "{}"])
    def test_an_identity_is_not_written_however_it_is_spelled(self, monkeypatch, caplog, spelled):
        address = f"{self.HELD}@a.iam.gserviceaccount.com"
        monkeypatch.setenv("DESK", spelled.format(address))
        contract = self._contract()
        if spelled == "{}":  # a grant may name one without its kind, a mapping may not
            del contract["exposes"][0]["binding"]["principals"]
            contract["accessPolicy"]["grants"] = [_grant("{{ env.DESK }}")]
        assert _reported(self._compile(contract, caplog)[0]) != set()

    @pytest.mark.parametrize("scope", [None, "loans"], ids=["both", "one"])
    def test_two_tables_in_one_dataset_of_a_variable(self, monkeypatch, caplog, scope):
        monkeypatch.setenv("PLACE", self.HELD)
        exposes = [_table("loans", "{{ env.PLACE }}"), _table("fines", "{{ env.PLACE }}")]
        for expose in exposes:
            expose["binding"]["principals"] = {"group:desk": "{{ env.DESK }}"}
        grant = _grant("group:desk", **({"resources": _only(scope)} if scope else {}))
        (entry,), warnings = self._compile(_contract(exposes, grant), caplog)
        assert entry["dataset"] == "{{ env.PLACE }}" and warnings == []
        assert entry["resource_type"] == ("bigquery.table" if scope else "bigquery.dataset")

    @pytest.mark.parametrize("other", ["{{ env.SAME }}", HELD], ids=["a variable", "a text"])
    def test_two_that_are_one_only_here_stay_apart(self, monkeypatch, other):
        """Where the contract is applied the variables can hold two datasets."""
        monkeypatch.setenv("PLACE", self.HELD)
        monkeypatch.setenv("SAME", self.HELD)
        exposes = [_table("loans", "{{ env.PLACE }}"), _table("fines", other)]
        bindings, warnings = compile_policy(_contract(exposes))
        assert [b["dataset"] for b in bindings] == ["{{ env.PLACE }}", other] and warnings == []

        bindings, warnings = compile_policy(_contract(exposes, _grant(resources=_only("fines"))))
        assert bindings == []  # on the table here, on the whole dataset where the two differ
        assert [w for w in warnings if "cannot be listed" in w and "PLACE" in w]

    def test_two_groups_that_are_one_only_here_keep_their_own_roles(self, monkeypatch, caplog):
        monkeypatch.setenv("WRITERS", f"group:{self.HELD}@library.org")  # as DESK
        contract = self._contract()
        contract["exposes"][0]["binding"]["principals"]["group:board"] = "{{ env.WRITERS }}"
        contract["accessPolicy"]["grants"].append(_grant("group:board", "write"))
        bindings, _ = self._compile(contract, caplog)
        assert {b["principal"]: b["roles"] for b in bindings} == {
            "{{ env.DESK }}": ["roles/bigquery.dataViewer"],
            "{{ env.WRITERS }}": ["roles/bigquery.dataEditor"],
        }

    def test_two_fields_with_one_value_keep_their_own_names(self, monkeypatch):
        monkeypatch.setenv("LIBRARY_PROJECT", "same-place")
        monkeypatch.setenv("PLACE", "same-place")
        expose = _table("loans", "{{ env.PLACE }}", project="{{ env.LIBRARY_PROJECT }}")
        (entry,), _ = compile_policy(_contract([expose]))
        assert entry["resource_id"] == "{{ env.LIBRARY_PROJECT }}.{{ env.PLACE }}"

    @pytest.mark.parametrize(
        ("written", "value"),
        [
            ("group:{{ env.WHO }}", f"{HELD}@library.org"),
            ("group:{{ env.WHO }}@library.org", HELD),
            ("group:desk@{{ env.WHO }}", f"{HELD}.org"),
            ("serviceAccount:{{ env.WHO }}", f"{HELD}@a.iam.gserviceaccount.com"),
        ],
    )
    def test_an_identity_with_a_variable_in_it(self, monkeypatch, caplog, written, value):
        monkeypatch.setenv("WHO", value)
        contract = self._contract()
        contract["exposes"][0]["binding"]["principals"] = {"group:desk": written}
        (entry,), warnings = self._compile(contract, caplog)
        assert entry["principal"] == written and warnings == []

    @pytest.mark.parametrize("team", ["platform", "kind", "type"])
    def test_a_team_named_like_a_field(self, caplog, team):
        contract = self._contract()
        contract["exposes"][0]["binding"]["principals"] = {team: "{{ env.DESK }}"}
        contract["accessPolicy"]["grants"] = [_grant(team)]
        (entry,), _ = self._compile(contract, caplog)
        assert entry["principal"] == "{{ env.DESK }}"

    def test_nor_one_made_of_words_of_the_contract(self, monkeypatch):
        monkeypatch.setenv("DESK", "group:loans-desk@library.org")
        bindings, _ = compile_policy(self._contract())
        assert "loans-desk" not in json.dumps(bindings) and len(bindings) == 1

    @pytest.mark.parametrize("path", ["/{{ env.TENANT }}/", "{{ env.TENANT }}"])
    @pytest.mark.parametrize("value", [HELD, f"/{HELD}/"])
    def test_the_path_of_a_shared_bucket_keeps_its_placeholder(
        self, monkeypatch, caplog, path, value
    ):
        monkeypatch.setenv("TENANT", value)
        place = {"bucket": "library-pool", "path": path}
        packaging = {"mode": "shared", "pool": "library-pool"}
        contract = _contract([_expose("files", "gcs_bucket", place)], packaging=packaging)
        (entry,), _ = self._compile(contract, caplog)
        assert "{{ env.TENANT }}" in entry["condition"] and entry["bucket"] == "library-pool"

    def test_what_only_the_value_decides_is_not_listed(self, monkeypatch, caplog):
        """Filled in, the grant is for a principal that the binding maps to somebody else."""
        monkeypatch.setenv("TEAM", self.HELD)
        expose = _table("loans")
        expose["binding"]["principals"] = {f"group:{self.HELD}@library.org": WRITERS}
        contract = _contract([expose], _grant("group:{{ env.TEAM }}@library.org"))
        with caplog.at_level(logging.DEBUG):
            bindings, warnings = compile_policy(contract)
        assert bindings == []
        assert [w for w in warnings if "cannot be listed" in w and "TEAM" in w]

    @pytest.mark.parametrize("mode", ["advisory", HELD])
    def test_a_setting_that_is_no_text_of_an_entry(self, monkeypatch, caplog, mode):
        monkeypatch.setenv("MODE", mode)
        rule = {"allowedRegions": ["europe-west1"], "enforcementMode": "{{ env.MODE }}"}
        contract = self._contract(sovereignty=rule)
        if mode == "advisory":
            assert len(self._compile(contract, caplog)[0]) == 1
            return
        with pytest.raises(RuntimeError) as stopped:
            compile_policy(contract)
        assert self.HELD not in str(stopped.value)

    def test_nor_in_a_log_line_of_the_emitter(self, caplog):
        """It warns of a restriction for somebody who cannot read the table, by name."""
        expose = _restricted("loans", "library", principal="group:desk")
        expose["binding"]["principals"] = {"group:desk": "{{ env.DESK }}"}
        self._compile(_contract([expose]), caplog)

    def test_a_refusal_does_not_show_them(self, monkeypatch, caplog):
        monkeypatch.setenv("REGION", f"{self.HELD}-east1")
        bindings, warnings = self._compile(self._contract(), caplog)
        (said,) = [w for w in warnings if "none of its access is deployed" in w]
        assert bindings == [] and "fluid plan shows the reason" in said

    def test_one_that_is_not_set_is_named_with_the_refusal(self, monkeypatch, caplog):
        monkeypatch.delenv("REGION")
        bindings, warnings = self._compile(self._contract(), caplog)
        (said,) = [w for w in warnings if "Not set here" in w]
        assert bindings == [] and "REGION" in said

    def test_one_that_is_not_set_and_decides_nothing_is_written_as_it_is(self, monkeypatch):
        monkeypatch.delenv("LIBRARY_PROJECT")
        contract = _contract([_table("loans", project="{{ env.LIBRARY_PROJECT }}")])
        (binding,), warnings = compile_policy(contract)
        assert binding["project"] == "{{ env.LIBRARY_PROJECT }}" and warnings == []


@pytest.mark.parametrize("first", ["gcp", "aws"])
def test_the_first_expose_still_decides_the_provider_of_policy_apply(first):
    exposes = [
        _table("loans"),
        _expose("files", "s3_file", {"bucket": "library-files"}, platform="aws"),
    ]
    bindings, _ = compile_policy(_contract(exposes if first == "gcp" else exposes[::-1]))
    assert bindings[0]["provider"] == first and len({b["provider"] for b in bindings}) == 2


def test_beside_an_expose_on_another_cloud_a_grant_is_listed_where_it_is_deployed():
    location = {"bucket": "library-files", "database": "library", "table": "loans"}
    shelf = _expose("shelf", "iceberg", location, platform="aws")
    contract = _contract([_table("loans"), shelf], _grant(resources=_only("loans")))
    bindings, _ = compile_policy(contract)
    assert _reported([b for b in bindings if b["provider"] == "gcp"]) == _deployed(contract)


class TestTheLogDuringACompile:
    """Only the emitter is silent, and only for the time of the call."""

    OWN = "fluid_build.iac.with_a_level_of_its_own"

    @pytest.mark.parametrize("refused", [False, True])
    def test_a_host_still_writes(self, monkeypatch, caplog, refused):
        real, own = gcp_bindings._bindings, logging.getLogger(self.OWN)
        monkeypatch.setattr(own, "level", logging.INFO)
        names = (*gcp_bindings._EMITTER_LOGGERS, self.OWN)
        before = [logging.getLogger(name).level for name in names]

        def during(contract: Any) -> Any:
            logging.getLogger("host.audit").info("from the caller")
            writer = threading.Thread(
                target=logging.getLogger("fluid.cli").warning, args=("from another thread",)
            )
            writer.start()
            writer.join()
            for name in (*names, "fluid_build.iac.first_used_here"):
                logging.getLogger(name).critical("from the emitter")
            return real(contract)

        monkeypatch.setattr(gcp_bindings, "_bindings", during)
        grant = _grant(**({"conditions": {"expression": "true"}} if refused else {}))
        with caplog.at_level(logging.DEBUG):
            bindings, _ = compile_policy(_contract([_table("loans", "library")], grant))
        assert bool(bindings) is not refused
        said = [record.getMessage() for record in caplog.records]
        assert "from the caller" in said and "from another thread" in said
        assert "from the emitter" not in said
        assert [logging.getLogger(name).level for name in names] == before

        caplog.clear()
        own.info("after it")
        assert caplog.messages == ["after it"]

    def test_the_warning_of_a_masked_description_is_left_for_apply(self, monkeypatch, caplog):
        """It names the product, and a variable can hold that name."""
        monkeypatch.setenv("PRODUCT", "library.held")
        contract = _contract([_table("loans", "library")])
        contract["id"] = "{{ env.PRODUCT }}"
        contract["description"] = "Read it with password=Tr0ub4dor-and-3"
        published_texts.forget_warnings()
        bindings, _ = compile_policy(contract)
        assert bindings and "library.held" not in caplog.text
        get_iac_plugin("gcp").emit({**contract, "id": "library.held"}, [])
        assert "library.held" in caplog.text


def test_policy_apply_reports_each_resource_by_its_name(tmp_path: Path, monkeypatch, caplog):
    from fluid_build.cli.policy_apply import run

    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "library-prod")
    exposes = [_table("loans"), _table("fines"), _expose("f", "gcs_bucket", {"bucket": "files"})]
    contract = _contract(exposes, _grant(resources=_only("fines")), _grant(WRITERS))
    path = tmp_path / "bindings.json"
    bindings, warnings = compile_policy(contract)
    path.write_text(json.dumps({"bindings": bindings, "warnings": warnings}), encoding="utf-8")
    args = argparse.Namespace(bindings=str(path), mode="check", provider=None, project=None)
    with caplog.at_level(logging.DEBUG, logger="test.policy_apply"):
        assert run(args, logging.getLogger("test.policy_apply")) == 0
    for resource in (
        "bigquery.table library-prod.library.fines:",
        "bigquery.dataset library-prod.library:",
        "gcs.bucket files:",
    ):
        assert resource in caplog.text
