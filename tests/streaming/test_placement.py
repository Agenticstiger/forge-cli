# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid apply`` and ``fluid generate flink`` ask the contract's sovereignty policy where a
managed Flink build puts data and runs, before anything is deployed or written."""

import copy
import json
import logging
from unittest.mock import patch

import pytest
import yaml

from fluid_build._contract_loader import CLIError
from fluid_build._errors import SovereigntyViolationError
from fluid_build.cli import build_parser
from fluid_build.cli.apply import run as apply
from fluid_build.cli.plan import check_managed_streaming_placement
from fluid_build.cli.plan import run as plan
from fluid_build.policy.sovereignty import (
    client_regions,
    contract_placements,
    placement_view,
    validate_sovereignty,
)
from fluid_build.streaming.compiler import compile_contract
from fluid_build.streaming.placement import _cluster, _host_region

pytestmark = pytest.mark.usefixtures("in_a_scratch_directory")

LOG = logging.getLogger("test.streaming.placement")
HERE, ALSO, THERE = "eu-west-1", "eu-central-1", "us-east-1"
EKS = "arn:aws:eks:{}:111122223333:cluster/library"


@pytest.fixture
def placed(contract):
    """The example in an allowed region, on a cluster in one."""
    contract["sovereignty"] = {"allowedRegions": [HERE, ALSO], "enforcementMode": "strict"}
    contract["exposes"][0]["binding"]["location"]["region"] = HERE
    _deployment(contract)["context"] = EKS.format(HERE)
    return contract


def _flink(contract):
    return next(b for b in contract["builds"] if b["id"] == "ingest-orders")["properties"][
        "parameters"
    ]["flink"]


def _deployment(contract):
    return _flink(contract)["deployment"]


def _to_session(contract, gateway):
    cfg = _flink(contract)
    del cfg["deployment"]
    cfg.update(management="session", session={"gateway": gateway})


def _source(contract, folder):
    path = folder / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract))
    return path


def _apply(contract, folder, *flags):
    return _apply_file(_source(contract, folder), *flags)


def _apply_file(path, *flags):
    """What ran, in order: nothing here may reach a hook, a cluster, a gateway or an engine."""
    ran = []

    def seen(name, result):
        return lambda *a, **k: ran.append(name) or result

    with (
        patch("fluid_build.cli.apply._run_apply_hooks_for_source", side_effect=seen("hooks", 0)),
        patch("fluid_build.streaming.runtime.reconcile", side_effect=seen("reconcile", [])),
        patch("fluid_build.cli.apply._run_simple_apply", side_effect=seen("engine", 0)),
    ):
        try:
            rc = apply(build_parser().parse_args(["apply", str(path), "--yes", *flags]), LOG)
        except SovereigntyViolationError as exc:
            return exc, ran
    assert rc == 0
    return None, ran


def _said(caplog):
    return [r.getMessage() for r in caplog.records if "sovereignty (" in r.getMessage()]


def _block_expose(contract):
    contract["exposes"][0]["binding"]["location"]["region"] = THERE
    return f"orders: Region '{THERE}' not in allowed regions list"


def _name_no_region(contract):
    del contract["exposes"][0]["binding"]["location"]["region"]
    return "orders: Binding declares no region"


def _block_client_region(contract):
    _flink(contract)["catalogProperties"] = {"client.region": THERE}
    return f"orders, catalogProperties.client.region of ingest-orders: Region '{THERE}'"


def _block_endpoint(contract):
    endpoint = f"https://s3.{THERE}.amazonaws.com"
    _flink(contract)["catalogProperties"] = {"s3.endpoint": endpoint}
    return f"the catalogProperties.s3.endpoint host: Region '{THERE}'"


def _block_catalog(contract):
    location = contract["exposes"][0]["binding"]["location"]
    location["uri"] = f"https://s3tables.{THERE}.amazonaws.com/iceberg"
    return f"the catalog host: Region '{THERE}'"


def _block_cluster(contract):
    _deployment(contract)["context"] = EKS.format(THERE)
    return f"cluster/library: Region '{THERE}'"


def _block_gateway(contract):
    _to_session(contract, f"https://flink.{THERE}.elb.amazonaws.com")
    return f"the SQL Gateway flink.{THERE}.elb.amazonaws.com: Region '{THERE}'"


BLOCKED = [
    _block_expose,
    _name_no_region,
    _block_client_region,
    _block_endpoint,
    _block_catalog,
    _block_cluster,
    _block_gateway,
]


class TestStrict:
    @pytest.mark.parametrize("block", BLOCKED)
    @pytest.mark.parametrize("flags", [(), ("--mode", "dry-run")], ids=["apply", "dry-run"])
    def test_a_blocked_place_is_refused_before_anything_runs(self, placed, tmp_path, block, flags):
        said = block(placed)
        refused, ran = _apply(placed, tmp_path, *flags)
        assert refused is not None and ran == []
        assert said in refused.what
        assert refused.what.startswith("Managed Flink placement refused by the sovereignty policy:")
        assert f"allows {HERE}, {ALSO}" in refused.why

    def test_allowed_places_are_deployed_and_nothing_is_said(self, placed, tmp_path, caplog):
        assert _apply(placed, tmp_path) == (None, ["hooks", "reconcile"])
        assert _said(caplog) == []

    def test_the_fix_names_where_each_place_is_written(self, placed, tmp_path):
        _block_catalog(placed)
        refused, _ = _apply(placed, tmp_path)
        for setting in (
            "binding.location.region",
            "binding.location.uri",
            "catalogProperties",
            "deployment.context",
            "session.gateway",
        ):
            assert setting in refused.fix

    @pytest.mark.parametrize("name", ["BLOCKED_SHELF", "SHELF_TOKEN"])
    @pytest.mark.parametrize("key", ["deniedRegions", "allowedRegions"])
    def test_a_policy_with_a_variable_nobody_read_is_refused(
        self, placed, tmp_path, monkeypatch, name, key
    ):
        """A denied region that stays a placeholder meets no region. A name that looks like a
        credential is never filled in, set or not."""
        monkeypatch.setenv("SHELF_TOKEN", THERE)
        monkeypatch.delenv("BLOCKED_SHELF", raising=False)
        placed["sovereignty"] = {"enforcementMode": "strict", key: [f"{{{{ env.{name} }}}}"]}
        refused, ran = _apply(placed, tmp_path)
        assert f"{key} names a variable that was not read" in refused.what and ran == []
        assert THERE not in str(refused)

    @pytest.mark.parametrize("platform", ["aws", "kubernetes", "local"])
    @pytest.mark.parametrize("own", [True, False], ids=["client-region", "binding"])
    def test_a_region_the_tables_do_not_know_is_refused_on_every_platform(
        self, placed, tmp_path, platform, own
    ):
        """The job writes to S3 whatever its expose calls the platform."""
        placed["sovereignty"] = {"enforcementMode": "strict", "jurisdiction": "EU"}
        placed["exposes"][0]["binding"]["platform"] = platform
        if own:
            _flink(placed)["catalogProperties"] = {"client.region": "eu-shelf-1"}
        else:
            placed["exposes"][0]["binding"]["location"]["region"] = "eu-shelf-1"
        refused, ran = _apply(placed, tmp_path)
        assert "does not match required jurisdiction" in refused.what and ran == []
        assert validate_sovereignty(placed)[0] is False

    @pytest.mark.parametrize("name", [f"fips-{THERE}", f"{THERE}-fips", "aws-global"])
    @pytest.mark.parametrize("own", [True, False], ids=["client-region", "binding"])
    def test_another_spelling_of_a_denied_region_is_refused(self, placed, tmp_path, name, own):
        placed["sovereignty"] = {"enforcementMode": "strict", "deniedRegions": [THERE]}
        if own:
            _flink(placed)["catalogProperties"] = {"client.region": name}
        else:
            placed["exposes"][0]["binding"]["location"]["region"] = name
        refused, ran = _apply(placed, tmp_path)
        setting = "catalogProperties.client.region" if own else "binding.location.region"
        assert f"orders, {setting} of ingest-orders: Region" in refused.what
        assert "explicitly denied" in refused.what and ran == []
        assert validate_sovereignty(placed)[0] is False

    def test_a_plan_made_without_the_check_is_refused_too(self, placed, tmp_path):
        _block_expose(placed)
        out = tmp_path / "plan.json"
        argv = ["plan", str(_source(placed, tmp_path)), "--out", str(out)]
        argv += ["--no-check-sovereignty", "--mode", "dry-run"]
        assert plan(build_parser().parse_args(argv), LOG) == 0
        refused, ran = _apply_file(out, "--mode", "dry-run")
        assert "orders: Region" in refused.what and ran == []

    def test_a_region_from_the_environment_is_asked_by_its_value(
        self, placed, tmp_path, monkeypatch
    ):
        placed["exposes"][0]["binding"]["location"]["region"] = "{{ env.SHELF_REGION }}"
        _flink(placed)["catalogProperties"] = {"client.region": HERE}
        monkeypatch.setenv("SHELF_REGION", THERE)
        refused, ran = _apply(placed, tmp_path)
        assert f"orders: Region '{THERE}'" in refused.what and ran == []

    def test_a_contract_without_a_policy_is_not_asked(self, placed, tmp_path, caplog):
        _block_expose(placed)
        del placed["sovereignty"]
        assert _apply(placed, tmp_path) == (None, ["hooks", "reconcile"])
        assert _said(caplog) == []


class TestAnUnknownRegion:
    """A cluster or a gateway whose name states no region: said by name, never refused."""

    def test_a_cluster(self, placed, tmp_path, caplog):
        _deployment(placed)["context"] = "development"
        assert _apply(placed, tmp_path) == (None, ["hooks", "reconcile"])
        (line,) = _said(caplog)
        assert "the cluster of the kube context development" in line
        assert line.endswith("so where that is was not checked")

    def test_storage_that_is_no_cloud(self, placed, tmp_path, caplog):
        placed["exposes"][0]["binding"]["platform"] = "local"
        _name_no_region(placed)
        assert _apply(placed, tmp_path) == (None, ["hooks", "reconcile"])
        (line,) = _said(caplog)
        assert "neither client.region nor its expose names the region" in line

    def test_a_gateway(self, placed, tmp_path, caplog):
        _to_session(placed, "http://flink-gateway.library.example:8083")
        assert _apply(placed, tmp_path) == (None, ["hooks", "reconcile"])
        (line,) = _said(caplog)
        assert "the name of the SQL Gateway flink-gateway.library.example" in line

    @pytest.mark.parametrize("key", ["s3.endpoint", "uri"])
    def test_an_aws_host(self, placed, tmp_path, caplog, key):
        if key == "uri":
            placed["exposes"][0]["binding"]["location"]["uri"] = "https://s3.amazonaws.com/x"
        else:
            _flink(placed)["catalogProperties"] = {key: "https://s3.amazonaws.com"}
        assert _apply(placed, tmp_path) == (None, ["hooks", "reconcile"])
        (line,) = _said(caplog)
        assert "no region could be read from" in line and "s3.amazonaws.com" in line

    @pytest.mark.parametrize("location", [{}, {"location": "EU"}], ids=["none", "gcp-location"])
    def test_a_place_without_a_region_is_said_once(self, placed, caplog, location):
        """An expose on a cloud that names no region is a finding itself; one placed by
        ``location`` is not, and then says nothing about S3."""
        placed["sovereignty"] = {"enforcementMode": "advisory", "jurisdiction": "EU"}
        _name_no_region(placed)
        placed["exposes"][0]["binding"]["platform"] = "gcp"
        placed["exposes"][0]["binding"]["location"].update(location)
        check_managed_streaming_placement(placed, LOG)
        (line,) = _said(caplog)
        assert ("neither client.region nor its expose" in line) is bool(location)


class TestAdvisory:
    def test_each_finding_is_logged_once_and_the_job_is_deployed(self, placed, tmp_path, caplog):
        placed["sovereignty"]["enforcementMode"] = "advisory"
        _block_expose(placed)
        _block_cluster(placed)
        assert _apply(placed, tmp_path) == (None, ["hooks", "reconcile"])
        lines = _said(caplog)
        assert len(lines) == len(set(lines)) == 2
        assert all(line.startswith("flink sovereignty (warning): ") for line in lines)

    def test_a_denied_region_is_refused(self, placed, tmp_path):
        placed["sovereignty"].update(enforcementMode="advisory", deniedRegions=[THERE])
        _block_client_region(placed)
        refused, ran = _apply(placed, tmp_path)
        assert "explicitly denied" in refused.what and ran == []


class TestBesideOtherWork:
    @pytest.fixture
    def both(self, placed, mixed):
        """The managed build, and a batch build with an AWS expose of its own."""
        mixed.update(sovereignty=placed["sovereignty"])
        mixed["exposes"][0] = copy.deepcopy(placed["exposes"][0])
        _deployment(mixed)["context"] = EKS.format(HERE)
        mixed["exposes"][1]["binding"] = {
            "platform": "aws",
            "format": "parquet",
            "location": {
                "database": "library",
                "table": "alarms",
                "bucket": "library-shelves",
                "path": "alarms/",
                "region": HERE,
            },
        }
        return mixed

    def test_the_managed_half_is_refused(self, both, caplog):
        _block_expose(both)
        with pytest.raises(SovereigntyViolationError, match="orders"):
            check_managed_streaming_placement(both, LOG)

    def test_a_blocked_expose_of_the_other_half_is_refused_with_it(self, both):
        both["exposes"][1]["binding"]["location"]["region"] = THERE
        with pytest.raises(SovereigntyViolationError, match="alarms") as refused:
            check_managed_streaming_placement(both, LOG)
        assert refused.value.why.endswith("these are the places the contract names.")

    def test_a_border_between_the_halves_is_seen(self, both):
        both["sovereignty"] = {"enforcementMode": "strict"}
        both["exposes"][1]["binding"]["location"]["region"] = THERE
        with pytest.raises(SovereigntyViolationError, match="orders: Cross-border"):
            check_managed_streaming_placement(both, LOG)

    def test_the_finding_of_the_other_half_is_left_to_it(self, both, caplog):
        both["sovereignty"]["enforcementMode"] = "advisory"
        both["exposes"][1]["binding"]["location"]["region"] = THERE
        both["sovereignty"]["dataResidency"] = False
        both["exposes"][0]["binding"]["location"]["region"] = THERE
        check_managed_streaming_placement(both, LOG)
        (line,) = _said(caplog)
        assert "orders: Region" in line

    def test_a_border_of_the_jobs_own_is_not_lost_behind_one_of_the_others(self, both, caplog):
        """The border check stops at its first finding."""
        both["sovereignty"] = {"enforcementMode": "advisory"}
        other = copy.deepcopy(both["exposes"][1])
        other["exposeId"] = "alarms_too"
        other["binding"]["location"]["region"] = THERE
        both["exposes"].append(other)
        _deployment(both)["context"] = EKS.format(THERE)
        check_managed_streaming_placement(both, LOG)
        (line,) = _said(caplog)
        assert "cluster/library: Cross-border" in line

    def test_an_expose_on_another_cloud_is_not_this_checks(self, both, caplog):
        both["exposes"][1]["binding"] = {"platform": "gcp", "location": {"region": "us-east1"}}
        both["sovereignty"].update(dataResidency=False)
        check_managed_streaming_placement(both, LOG)
        assert _said(caplog) == []

    def test_apply_asks_before_either_half(self, mixed, placed, tmp_path):
        mixed["sovereignty"] = placed["sovereignty"]
        mixed["exposes"][0]["binding"]["location"]["region"] = THERE
        refused, ran = _apply(mixed, tmp_path)
        assert "orders" in refused.what and ran == []
        flags = ("--mode", "amend-and-build", "--build-id")
        refused, ran = _apply(mixed, tmp_path, *flags, "ingest-orders")
        assert "orders" in refused.what and ran == []

    def test_a_build_of_the_engines_alone_does_not_ask(self, mixed, placed, tmp_path):
        """The managed half is not touched then: the run goes on to that build."""
        mixed["sovereignty"] = placed["sovereignty"]
        mixed["exposes"][0]["binding"]["location"]["region"] = THERE
        flags = ("--mode", "amend-and-build", "--build-id", "alarms-daily")
        with patch("fluid_build.cli.apply._apply_managed_half", return_value=17) as managed:
            args = ["apply", str(_source(mixed, tmp_path)), "--yes", *flags]
            assert apply(build_parser().parse_args(args), LOG) == 17
        managed.assert_called_once()


class TestOneAnswer:
    """``fluid validate`` and ``fluid plan`` refuse the client region ``fluid apply`` refuses."""

    def _validate(self, contract, folder):
        args = build_parser().parse_args(["validate", str(_source(contract, folder))])
        return args.func(args, LOG)

    def _plan(self, contract, folder):
        argv = ["plan", str(_source(contract, folder)), "--out", str(folder / "plan.json")]
        return plan(build_parser().parse_args([*argv, "--mode", "dry-run"]), LOG)

    def test_an_allowed_binding_does_not_hide_a_blocked_client_region(
        self, placed, tmp_path, capsys
    ):
        assert self._validate(placed, tmp_path) == 0
        assert self._plan(placed, tmp_path) == 0
        (tmp_path / "plan.json").unlink()
        said = _block_client_region(placed)
        capsys.readouterr()
        assert self._validate(placed, tmp_path) != 0
        shown = capsys.readouterr()
        flat = " ".join((shown.out + shown.err).split())
        assert "catalogProperties.client.region of ingest-orders" in flat and THERE in flat
        with pytest.raises(CLIError) as refused:
            self._plan(placed, tmp_path)
        assert refused.value.event == "sovereignty_violation"
        assert any(THERE in error for error in refused.value.context["errors"])
        assert not (tmp_path / "plan.json").exists()
        assert said in _apply(placed, tmp_path)[0].what

    def test_beside_a_region_from_the_environment(self, placed, tmp_path, monkeypatch):
        """``fluid plan`` asks about a copy of the contract then."""
        monkeypatch.setenv("SHELF_REGION", HERE)
        placed["exposes"][0]["binding"]["location"]["region"] = "{{ env.SHELF_REGION }}"
        _block_client_region(placed)
        with pytest.raises(CLIError) as refused:
            self._plan(placed, tmp_path)
        assert refused.value.event == "sovereignty_violation"

    def test_the_copy_takes_the_region_and_nothing_else_of_the_flink_block(self, placed):
        _flink(placed).update(
            catalogAuth={"type": "oauth2", "credentialEnv": "SHELF_TOKEN"},
            catalogProperties={"client.region": THERE, "s3.endpoint": "https://shelf.example"},
        )
        view = placement_view(placed)
        (build,) = view["builds"]
        assert build["properties"]["parameters"] == {
            "flink": {"catalogProperties": {"client.region": THERE}}
        }
        text = json.dumps(view)
        assert not any(word in text for word in ("SHELF_TOKEN", "shelf.example", "kafka"))
        assert client_regions(view) == client_regions(placed) != []

    @pytest.mark.parametrize("binding", [None, HERE, THERE])
    @pytest.mark.parametrize("own", [None, HERE, THERE])
    def test_it_is_the_region_the_job_is_compiled_with(self, contract, binding, own):
        location = contract["exposes"][0]["binding"]["location"]
        location.update({"region": binding} if binding else {})
        if own:
            _flink(contract)["catalogProperties"] = {"client.region": own}
        (artifact,) = compile_contract(contract)
        compiled = artifact.resources[1]["spec"]["flinkConfiguration"].get("s3.endpoint.region")
        asked = dict(contract_placements(contract))
        last = list(asked.values())[-1]
        assert compiled == last == (own or binding)
        assert (f"'client.region' = '{compiled}'" in artifact.sql) is bool(compiled)

    def test_a_build_that_is_not_managed_is_not_read(self, placed):
        _block_client_region(placed)
        placed["fluidVersion"] = "0.7.5"
        assert client_regions(placed) == [] == client_regions(placement_view(placed))

    @pytest.mark.parametrize("shape", [3, [], "eu", {"catalogProperties": 3}, None])
    def test_a_block_of_another_shape_is_left_to_the_schema(self, placed, shape):
        placed["builds"][0]["properties"]["parameters"]["flink"] = shape
        assert client_regions(placed) == [] == client_regions(placement_view(placed))


def test_generate_flink_writes_no_file_for_a_blocked_place(placed, tmp_path):
    out = tmp_path / "generated"
    argv = ["generate", "flink", str(_source(placed, tmp_path)), "--out", str(out)]
    args = build_parser().parse_args(argv)
    assert args.func(args, LOG) == 0
    assert json.loads((out / "manifest.json").read_text())
    _block_client_region(placed)
    other = tmp_path / "other"
    argv = ["generate", "flink", str(_source(placed, tmp_path)), "--out", str(other)]
    args = build_parser().parse_args(argv)
    with pytest.raises(SovereigntyViolationError, match="client.region"):
        args.func(args, LOG)
    assert not other.exists()


@pytest.mark.parametrize(
    "context, region",
    [
        (EKS.format("eu-west-1"), "eu-west-1"),
        ("arn:aws-cn:eks:cn-north-1:111122223333:cluster/library", "cn-north-1"),
        ("reader@library.us-east-1.eksctl.io", "us-east-1"),
        ("gke_library_europe-west1_shelves", None),
        ("http://[", None),
        ("development", None),
    ],
)
def test_the_region_a_kube_context_states(context, region):
    cfg = {"management": "operator", "deployment": {"context": context}}
    assert _cluster(cfg) == (f"the cluster of the kube context {context}", region)


@pytest.mark.parametrize(
    "url, region",
    [
        ("https://s3.us-east-1.amazonaws.com", "us-east-1"),
        ("https://s3-us-west-2.amazonaws.com", "us-west-2"),
        ("https://S3.dualstack.US-EAST-1.amazonaws.com:443/x", "us-east-1"),
        ("https://shelves-eu-west-1.s3.us-east-1.amazonaws.com", "us-east-1"),
        ("https://glue.cn-north-1.amazonaws.com.cn/iceberg", "cn-north-1"),
        ("https://s3.us-gov-west-1.amazonaws.com", "us-gov-west-1"),
        ("https://s3.eusc-de-east-1.amazonaws.eu", "eusc-de-east-1"),
        ("https://s3.us-east-1.amazonaws.com.", "us-east-1"),
        ("https://s3-fips.us-east-1.amazonaws.com", "us-east-1"),
        ("https://s3-fips-us-gov-west-1.amazonaws.com", "us-gov-west-1"),
        ("https://s3.us-isob-east-1.amazonaws.com", "us-isob-east-1"),
        ("https://s3-external-1.amazonaws.com", "us-east-1"),
        ("https://glue.cn-north-1.api.amazonwebservices.com.cn/iceberg", "cn-north-1"),
        ("https://s3.us-iso-east-1.c2s.ic.gov", "us-iso-east-1"),
        ("http://ec2-1-2-3-4.compute-1.amazonaws.com:8083", "us-east-1"),
        ("http://ip-10-0-0-1.ec2.internal:8083", "us-east-1"),
        ("http://ip-10-0-0-1.eu-west-1.compute.internal:8083", "eu-west-1"),
        ("https://x1.eu-west-1.awsapprunner.com", "eu-west-1"),
        # A bucket can be a label, and looks like a region only to a loose pattern.
        ("https://library-shelves-2.s3.amazonaws.com", None),
        ("https://my-lake-2.s3.eu-west-1.amazonaws.com", "eu-west-1"),
        ("https://s3.amazonaws.com", None),
        ("https://minio.us-east-1.library.example", None),
        ("https://us-east-1.notamazonaws.com", None),
        ("http://iceberg-rest:8181", None),
        (None, None),
    ],
)
def test_the_region_a_host_states(url, region):
    assert _host_region(url) == region
