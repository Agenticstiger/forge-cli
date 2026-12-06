# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid profile`` under the contract's ``privacy`` block, as an operator runs it."""

from __future__ import annotations

import json
import re

import pytest

from fluid_build.cli import main
from fluid_build.profiler import _stats
from tests.profiler._fake_backend import FakeBackend

pytestmark = pytest.mark.unit

CONTRACT = """\
fluidVersion: "0.7.7"
kind: DataProduct
id: gym.visits
name: Visits
exposes:
  - exposeId: visits
    kind: table
    binding: {platform: local, format: csv, location: {path: out/visits.csv}}
    contract:
      schema:
        - {name: minutes, type: "decimal(10,2)"}
        - {name: studio, type: string}
        - {name: member_email, type: string}
"""

ROWS = 40


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    rows = [
        {
            "minutes": f"{(n % 4) * 10}.50",
            "studio": ["north", "south"][n % 2],
            "member_email": f"member{n}@example.org",
        }
        for n in range(ROWS)
    ]
    (tmp_path / "visits.ndjson").write_text(
        "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8"
    )
    return tmp_path


@pytest.fixture
def registry(monkeypatch):
    backend = FakeBackend()
    monkeypatch.setattr(_stats, "load_backend", lambda: backend)
    return backend


def _contract(workspace, block: str = "") -> None:
    (workspace / "contract.fluid.yaml").write_text(CONTRACT + block, encoding="utf-8")


def _profile(*flags: str) -> int:
    return main(["profile", "contract.fluid.yaml", "--source", "visits.ndjson", *flags])


def _out(capsys) -> str:
    seen = capsys.readouterr()
    return " ".join((seen.out + seen.err).split())


def _no_count(text: str) -> None:
    """Nothing the records decide: not the row count, not a share of it."""
    assert not re.search(rf"(?<![\w.]){ROWS}(?![\w.])", text)
    assert "member0@" not in text


@pytest.mark.parametrize(
    "block",
    [
        "privacy:\n  maxRho: 0.5\n",
        "privacy:\n  formalDpRequired: true\n",
        "privacy:\n  sensitiveColumns:\n    - {expose: visits, column: member_email}\n",
    ],
)
def test_the_opt_in_flag_does_not_override_a_block_that_requires_the_formal_guarantee(
    workspace, registry, capsys, block
):
    _contract(workspace, block)
    assert _profile("--allow-non-dp-release") == 1
    out = _out(capsys)
    assert "profile_policy_needs_formal_privacy" in out
    assert "formalDpRequired" in out and "nothing: no record was read" in out
    assert registry.checked == []
    assert not (workspace / "visits.profile.json").exists()
    _no_count(out)


def test_a_block_that_requires_the_formal_guarantee_refuses_a_call_without_the_flag_too(
    workspace, registry, capsys
):
    _contract(workspace, "privacy:\n  maxRho: 0.5\n")
    assert _profile() == 1
    out = _out(capsys)
    assert "profile_policy_needs_formal_privacy" in out
    assert registry.checked == []


def test_the_owner_s_opt_in_alone_does_not_write_the_profile(workspace, registry, capsys):
    _contract(workspace, "privacy:\n  formalDpRequired: false\n")
    assert _profile() == 1
    out = _out(capsys)
    assert "profile_needs_formal_privacy" in out and "--allow-non-dp-release" in out
    assert registry.checked == []
    assert not (workspace / "visits.profile.json").exists()


def test_the_flag_beside_the_owner_s_opt_in_writes_it_and_names_both(workspace, registry, capsys):
    _contract(workspace, "privacy:\n  formalDpRequired: false\n")
    assert _profile("--allow-non-dp-release") == 0
    out = _out(capsys)
    assert (
        "Released without differential privacy (--allow-non-dp-release, which the contract's "
        "privacy.formalDpRequired: false permits)" in out
    )
    assert (workspace / "visits.profile.json").exists()


@pytest.mark.parametrize(
    "overlay",
    [
        "privacy:\n  formalDpRequired: true\n",
        "privacy:\n  sensitiveColumns:\n    - {expose: visits, column: minutes}\n",
        "privacy: null\n",
        "name: Visits overlaid\nprivacy:\n  minimumCell: 10\n",
    ],
)
def test_an_environment_overlay_cannot_change_the_privacy_block(
    workspace, registry, capsys, overlay
):
    _contract(
        workspace,
        "privacy:\n  formalDpRequired: false\n  minimumCell: 25\n"
        "  sensitiveColumns:\n    - {expose: visits, column: member_email}\n",
    )
    (workspace / "overlays").mkdir()
    (workspace / "overlays" / "dev.yaml").write_text(overlay, encoding="utf-8")
    assert _profile("--allow-non-dp-release", "--env", "dev") == 1
    out = _out(capsys)
    assert "profile_privacy_policy_overlay" in out and "--env dev" in out
    assert registry.checked == []
    assert not (workspace / "visits.profile.json").exists()


def test_an_overlay_that_leaves_the_block_alone_is_taken(workspace, registry, capsys):
    _contract(workspace, "privacy:\n  formalDpRequired: false\n")
    (workspace / "overlays").mkdir()
    (workspace / "overlays" / "dev.yaml").write_text("name: Visits in dev\n", encoding="utf-8")
    assert _profile("--allow-non-dp-release", "--env", "dev") == 0, _out(capsys)


def test_an_overlay_cannot_add_a_block_the_contract_does_not_have(workspace, registry, capsys):
    _contract(workspace)
    (workspace / "overlays").mkdir()
    (workspace / "overlays" / "dev.yaml").write_text(
        "privacy:\n  formalDpRequired: false\n", encoding="utf-8"
    )
    assert _profile("--allow-non-dp-release", "--env", "dev") == 1
    assert "profile_privacy_policy_overlay" in _out(capsys)


def test_without_the_block_the_flag_is_still_the_opt_in(workspace, registry, capsys):
    _contract(workspace)
    assert _profile() == 1
    assert "profile_needs_formal_privacy" in _out(capsys)
    assert _profile("--allow-non-dp-release") == 0
    assert "Released without differential privacy (--allow-non-dp-release)" in _out(capsys)


def test_the_raised_minimum_cell_is_the_check_the_document_states(workspace, registry, capsys):
    _contract(workspace, "privacy:\n  formalDpRequired: false\n  minimumCell: 25\n")
    assert _profile("--allow-non-dp-release") == 0
    document = json.loads((workspace / "visits.profile.json").read_text(encoding="utf-8"))
    assert document["disclosureRules"]["contract-privacy"]["minimumCell"] == 25
    assert "acro-default" not in document["disclosureRules"]


def test_a_sensitive_column_is_not_profiled_and_the_report_says_why(workspace, registry, capsys):
    _contract(
        workspace,
        "privacy:\n  formalDpRequired: false\n"
        "  sensitiveColumns:\n    - {expose: visits, column: member_email}\n",
    )
    assert _profile("--allow-non-dp-release") == 0
    out = _out(capsys)
    assert "Not profiled: column 'member_email': the contract's privacy block lists it" in out
    text = (workspace / "visits.profile.json").read_text(encoding="utf-8")
    assert "member_email" not in text and "example.org" not in text


@pytest.mark.parametrize(
    "block, named",
    [
        ("privacy:\n  formalDpRequired: false\n  minimumCell: 5\n", "privacy.minimumCell"),
        ("privacy:\n  formalDpRequired: maybe\n", "privacy.formalDpRequired"),
        (
            "privacy:\n  formalDpRequired: false\n"
            "  sensitiveColumns:\n    - {expose: visits, column: email}\n",
            "'email'",
        ),
        ("privacy:\n", "privacy is not a block"),
    ],
)
def test_a_block_that_cannot_be_enforced_refuses_the_profile_by_name(
    workspace, registry, capsys, block, named
):
    _contract(workspace, block)
    assert _profile("--allow-non-dp-release") == 1
    out = _out(capsys)
    assert "profile_privacy_policy_invalid" in out and named in out
    assert registry.checked == []
    assert not (workspace / "visits.profile.json").exists()


def test_an_overlay_cannot_turn_a_required_formal_guarantee_off(workspace, registry, capsys):
    _contract(workspace, "privacy:\n  maxRho: 0.5\n")
    (workspace / "overlays").mkdir()
    (workspace / "overlays" / "dev.yaml").write_text(
        "privacy:\n  formalDpRequired: false\n", encoding="utf-8"
    )
    assert _profile("--allow-non-dp-release", "--env", "dev") == 1
    assert "profile_privacy_policy_overlay" in _out(capsys)
    assert registry.checked == []


def test_the_report_names_what_the_privacy_block_leaves_out(workspace, registry, capsys):
    _contract(
        workspace,
        "privacy:\n  formalDpRequired: false\n"
        "  sensitiveColumns:\n    - {expose: visits, column: member_email}\n",
    )
    assert _profile("--allow-non-dp-release") == 0
    out = _out(capsys)
    assert (
        "Left out under the contract's privacy block (sensitiveColumns): visits.member_email; "
        "an ask that reads one is not measured." in out
    )


def test_the_report_names_the_columns_the_contract_ties_to_a_sensitive_one(
    workspace, registry, capsys
):
    text = CONTRACT.replace(
        "        - {name: member_email, type: string}\n",
        "        - {name: member_email, type: string}\n"
        "        - {name: member_handle, type: string}\n"
        "      invariants:\n"
        "        - {id: handle_is_email, derive: member_handle, expr: member_email}\n",
    )
    (workspace / "contract.fluid.yaml").write_text(
        text + "privacy:\n  formalDpRequired: false\n"
        "  sensitiveColumns:\n    - {expose: visits, column: member_email}\n",
        encoding="utf-8",
    )
    rows = [
        {
            "minutes": f"{(n % 4) * 10}.50",
            "studio": ["north", "south"][n % 2],
            "member_email": f"member{n}@example.org",
            "member_handle": f"member{n}@example.org",
        }
        for n in range(ROWS)
    ]
    (workspace / "visits.ndjson").write_text(
        "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8"
    )
    assert _profile("--allow-non-dp-release") == 0
    out = _out(capsys)
    assert (
        "Left out under the contract's privacy block (sensitiveColumns): visits.member_email, "
        "and tied to them by the contract: visits.member_handle; "
        "an ask that reads one is not measured." in out
    )
    document = (workspace / "visits.profile.json").read_text(encoding="utf-8")
    assert "member_handle" not in document and "member_email" not in document


# -- an overlay that takes a tie away, and a bundle that holds an overlay ----------------------------


def _library_contract(workspace, extra_block: str = "") -> None:
    from tests.profiler import _library as library

    built = library.contract()
    built["privacy"] = {
        "formalDpRequired": False,
        "sensitiveColumns": [{"expose": "branch", "column": "branch_id"}],
    }
    (workspace / "contract.fluid.yaml").write_text(json.dumps(built), encoding="utf-8")


def _refused_event(workspace, env, contract_path="contract.fluid.yaml"):
    import logging

    from fluid_build._contract_loader import CLIError, load_contract_with_overlay
    from fluid_build.cli.profile_cmd import refuse_policy_overlay

    log = logging.getLogger("test.overlay")
    contract = load_contract_with_overlay(contract_path, env, log)
    try:
        refuse_policy_overlay("profile", env, contract_path, contract, log)
    except CLIError as exc:
        return exc
    return None


#: An overlay that rewrites the relationship tying card.branch_id to branch.branch_id.
_TIE_AWAY = {
    "exposes": [
        {
            "exposeId": "card",
            "semantics": {"relationships": [{"name": "home_branch", "fromColumns": ["member_id"]}]},
        }
    ]
}


def _overlay(workspace, document) -> None:
    (workspace / "overlays").mkdir()
    (workspace / "overlays" / "dev.yaml").write_text(json.dumps(document), encoding="utf-8")


def test_an_overlay_that_takes_a_tie_away_without_touching_the_block_is_refused(workspace):
    _library_contract(workspace)
    _overlay(workspace, _TIE_AWAY)
    refused = _refused_event(workspace, "dev")
    assert refused is not None
    assert refused.event == "profile_privacy_policy_overlay"
    assert "card.branch_id" in str(refused.context)


def test_an_overlay_that_leaves_every_tie_in_place_is_taken(workspace):
    _library_contract(workspace)
    (workspace / "overlays").mkdir()
    (workspace / "overlays" / "dev.yaml").write_text(
        json.dumps({"name": "Library in dev"}), encoding="utf-8"
    )
    assert _refused_event(workspace, "dev") is None


def _bundle(workspace, env=None, fmt="tgz"):
    import logging

    from fluid_build.cli import bundle as bundle_cmd

    argv = ["bundle", "contract.fluid.yaml", "--format", fmt, "--out", f"out.{fmt}"]
    parser = __import__("argparse").ArgumentParser(prog="fluid")
    parser.add_argument("--provider", default=None)
    parser.add_argument("--project", default=None)
    parser.add_argument("--region", default=None)
    bundle_cmd.register(parser.add_subparsers(dest="cmd"))
    args = parser.parse_args(argv + (["--env", env] if env else []))
    return bundle_cmd.run(args, logging.getLogger("test.bundle"))


def test_a_bundle_whose_overlay_changes_the_privacy_block_is_not_written(workspace):
    from fluid_build._contract_loader import CLIError

    _library_contract(workspace)
    (workspace / "overlays").mkdir()
    (workspace / "overlays" / "dev.yaml").write_text(
        json.dumps({"privacy": {"minimumCell": 25}}), encoding="utf-8"
    )
    with pytest.raises(CLIError) as refused:
        _bundle(workspace, "dev")
    assert refused.value.event == "bundle_privacy_policy_overlay"
    assert not (workspace / "out.tgz").exists()


def test_a_bundle_built_with_an_env_reports_one_compile(workspace, caplog):
    _library_contract(workspace)
    (workspace / "overlays").mkdir()
    (workspace / "overlays" / "dev.yaml").write_text(
        json.dumps({"name": "Library in dev"}), encoding="utf-8"
    )
    with caplog.at_level("INFO", logger="test.bundle"):
        assert _bundle(workspace, "dev") == 0
    events = [r.getMessage() for r in caplog.records if r.name == "test.bundle"]
    assert events.count("compile_start") == 1
    assert events.count("compile_done") == 1


def _manifest_source(workspace):
    import tarfile

    with tarfile.open(workspace / "out.tgz", "r:gz") as tar:
        return json.loads(tar.extractfile("MANIFEST.json").read())["source"]


def test_a_bundle_whose_overlay_leaves_the_block_and_its_ties_alone_is_profiled(workspace):
    _library_contract(workspace)
    (workspace / "overlays").mkdir()
    (workspace / "overlays" / "dev.yaml").write_text(
        json.dumps({"name": "Library in dev"}), encoding="utf-8"
    )
    assert _bundle(workspace, "dev") == 0
    assert _manifest_source(workspace)["privacyBlock"] == "unchanged"
    assert _refused_event(workspace, None, "out.tgz") is None


@pytest.mark.parametrize("fmt", ["tgz", "yaml", "json"])
def test_a_bundle_whose_overlay_takes_a_tie_away_is_not_written(workspace, fmt):
    from fluid_build._contract_loader import CLIError

    _library_contract(workspace)
    _overlay(workspace, _TIE_AWAY)
    with pytest.raises(CLIError) as refused:
        _bundle(workspace, "dev", fmt)
    assert refused.value.event == "bundle_privacy_policy_overlay"
    assert "card.branch_id" in str(refused.value.context)
    assert not (workspace / f"out.{fmt}").exists()


def _an_expose_copied_under_a_new_name(workspace) -> None:
    from tests.profiler import _library as library

    branch = next(e for e in library.contract()["exposes"] if e["exposeId"] == "branch")
    _overlay(workspace, {"exposes": [{**branch, "exposeId": "branch_copy"}]})


def test_an_overlay_that_adds_an_expose_is_refused_by_the_profile(workspace):
    _library_contract(workspace)
    _an_expose_copied_under_a_new_name(workspace)
    refused = _refused_event(workspace, "dev")
    assert refused is not None
    assert refused.event == "profile_privacy_policy_overlay"
    assert "branch_copy" in str(refused.context)


def test_a_bundle_whose_overlay_adds_an_expose_is_not_written(workspace):
    from fluid_build._contract_loader import CLIError

    _library_contract(workspace)
    _an_expose_copied_under_a_new_name(workspace)
    with pytest.raises(CLIError) as refused:
        _bundle(workspace, "dev")
    assert refused.value.event == "bundle_privacy_policy_overlay"
    assert "branch_copy" in str(refused.value.context)


def _a_column_added_to_an_expose(workspace) -> None:
    import copy

    from tests.profiler import _library as library

    branch = copy.deepcopy(
        next(e for e in library.contract()["exposes"] if e["exposeId"] == "branch")
    )
    branch["contract"]["schema"].append({"name": "branch_alt", "type": "string"})
    _overlay(workspace, {"exposes": [branch]})


def test_an_overlay_that_adds_a_column_is_refused_by_the_profile(workspace):
    _library_contract(workspace)
    _a_column_added_to_an_expose(workspace)
    refused = _refused_event(workspace, "dev")
    assert refused is not None
    assert refused.event == "profile_privacy_policy_overlay"
    assert "branch.branch_alt" in str(refused.context)


@pytest.mark.parametrize("fmt", ["tgz", "yaml", "json"])
def test_a_bundle_whose_overlay_adds_a_column_is_not_written(workspace, fmt):
    from fluid_build._contract_loader import CLIError

    _library_contract(workspace)
    _a_column_added_to_an_expose(workspace)
    with pytest.raises(CLIError) as refused:
        _bundle(workspace, "dev", fmt)
    assert refused.value.event == "bundle_privacy_policy_overlay"
    assert "branch.branch_alt" in str(refused.value.context)
    assert not (workspace / f"out.{fmt}").exists()


def test_a_bundle_of_a_contract_without_a_block_records_no_privacy_check(workspace):
    from tests.profiler import _library as library

    (workspace / "contract.fluid.yaml").write_text(json.dumps(library.contract()), encoding="utf-8")
    _overlay(workspace, {"name": "Library in dev"})
    assert _bundle(workspace, "dev") == 0
    assert "privacyBlock" not in _manifest_source(workspace)


def test_a_bundle_built_with_an_env_that_records_no_check_is_refused_by_the_profile(workspace):
    """A bundle from an earlier forge holds its overlay merged and says nothing of the block."""
    import io
    import tarfile

    _library_contract(workspace)
    (workspace / "overlays").mkdir()
    (workspace / "overlays" / "dev.yaml").write_text(
        json.dumps({"name": "Library in dev"}), encoding="utf-8"
    )
    assert _bundle(workspace, "dev") == 0
    with tarfile.open(workspace / "out.tgz", "r:gz") as tar:
        members = [(m, tar.extractfile(m).read()) for m in tar.getmembers()]
    with tarfile.open(workspace / "out.tgz", "w:gz") as tar:
        for member, data in members:
            if member.name == "MANIFEST.json":
                manifest = json.loads(data)
                del manifest["source"]["privacyBlock"]
                data = json.dumps(manifest).encode("utf-8")
                member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
    refused = _refused_event(workspace, None, "out.tgz")
    assert refused is not None
    assert refused.event == "profile_privacy_policy_overlay"
    assert "--env dev" in str(refused.context)


def test_a_bundle_built_without_an_env_is_profiled_as_before(workspace):
    _library_contract(workspace)
    assert _bundle(workspace) == 0
    assert _refused_event(workspace, None, "out.tgz") is None
