# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid profile --consumer``: a consumer is served only what its clearance allows.

The contract is the gym of ``tests/policy/_consumers.py``: ``dues`` is confidential, ``clubs``
public, ``rooms`` internal, ``lessons`` internal with a confidential column, ``members``
restricted. A refusal comes before any record is read and before any file is written.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

from fluid_build.cli import main
from fluid_build.profiler import _stats, sources
from tests.policy import _consumers
from tests.profiler import _gym
from tests.profiler._fake_backend import FakeBackend
from tests.profiler.dp import _release_data as data
from tests.profiler.test_tier_distorted import rows

pytestmark = pytest.mark.unit

SECRET = "gym-profile-secret-0123456789abcdef-0123456789"  # pragma: allowlist secret


@pytest.fixture(autouse=True)
def secret(monkeypatch):
    monkeypatch.setenv("FLUID_DISTORTION_SECRET", SECRET)


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "contract.fluid.yaml").write_text(
        yaml.safe_dump(_consumers.contract()), encoding="utf-8"
    )
    _gym.write(tmp_path, rows())
    _gym.write(
        tmp_path,
        [{"club": f"club{n % 12:02d}", "region": "north"} for n in range(60)],
        "clubs.ndjson",
    )
    _gym.write(tmp_path, [{"room": f"r{n}", "floor": n % 3} for n in range(60)], "rooms.ndjson")
    _gym.write(
        tmp_path,
        [{"lesson": f"l{n % 5}", "fee": f"{10 + n % 7}.50"} for n in range(60)],
        "lessons.ndjson",
    )
    _gym.write(
        tmp_path, [{"member": f"m{n}", "plan": f"p{n % 3}"} for n in range(60)], "members.ndjson"
    )
    return tmp_path


@pytest.fixture
def no_reading(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("a record was read")

    monkeypatch.setattr(sources, "read_columns", refuse)


def _run(expose: str, *more: str) -> int:
    return main(
        [
            "profile",
            "--allow-non-dp-release",
            "contract.fluid.yaml",
            "--expose",
            expose,
            "--source",
            f"{expose}.ndjson",
            *more,
        ]
    )


def _said(capsys) -> str:
    return " ".join(capsys.readouterr().out.split())


def _refused(workspace, capsys, event: str, *args: str) -> str:
    code = _run(*args)
    assert code == 1
    out = _said(capsys)
    assert event in out
    assert "nothing: no record was read" in out
    assert not list(workspace.glob("*.profile.json"))
    return out


def test_a_confidential_table_is_refused_at_full_to_an_external_consumer_cleared_internal(
    workspace, capsys, no_reading
):
    out = _refused(
        workspace,
        capsys,
        "consumer_above_clearance",
        "dues",
        "--consumer",
        "partner_portal",
        "--tier",
        "full",
    )
    assert "partner_portal" in out and "dues" in out
    assert "--tier coarse" in out and "distorted" in out


def _amount_counts(document):
    (own,) = [
        each
        for each in document["tables"]["dues"]["columns"]["amount"]["statistics"]
        if each["definition"] == "marginalHistogram/1"
    ]
    return own["groups"][0]["binCounts"]


def test_a_distorted_tier_that_leaves_a_sensitive_column_unmoved_is_refused_before_reading(
    workspace, capsys, no_reading
):
    out = _refused(
        workspace,
        capsys,
        "consumer_above_clearance",
        "dues",
        "--consumer",
        "partner_portal",
        "--tier",
        "distorted",
    )
    assert "dues" in out and "region" in out
    assert "--tier coarse" in out
    assert not list(workspace.glob("*.json"))


@pytest.fixture
def moved_workspace(workspace):
    built = _consumers.without_region(_consumers.contract())
    (workspace / "contract.fluid.yaml").write_text(yaml.safe_dump(built), encoding="utf-8")
    return workspace


def test_a_distorted_tier_that_moves_every_sensitive_column_is_served(moved_workspace):
    code = _run("dues", "--consumer", "partner_portal", "--tier", "distorted")
    assert code == 0
    served = json.loads((moved_workspace / "dues.profile.json").read_text())
    assert served["confidentiality"]["tier"] == ["distorted"]


def _invoices_workspace(workspace, total_from):
    built = _consumers.with_invoices(_consumers.contract(), total_from=total_from)
    (workspace / "contract.fluid.yaml").write_text(yaml.safe_dump(built), encoding="utf-8")
    found = [
        {
            "amount": f"{10 + n % 90}.50",
            "total": "1.00",
            **({"fee": "2.50"} if total_from == "fee" else {}),
        }
        for n in range(60)
    ]
    _gym.write(workspace, found, "invoices.ndjson")
    return workspace


def test_a_derived_column_is_served_when_the_column_it_comes_from_is_moved(workspace):
    _invoices_workspace(workspace, "amount")
    code = _run("invoices", "--consumer", "partner_portal", "--tier", "distorted")
    assert code == 0


def test_a_derived_column_is_refused_when_the_column_it_comes_from_is_not_moved(
    workspace, capsys, no_reading
):
    _invoices_workspace(workspace, "fee")
    out = _refused(
        workspace,
        capsys,
        "consumer_above_clearance",
        "invoices",
        "--consumer",
        "partner_portal",
        "--tier",
        "distorted",
    )
    assert "fee" in out and "total" in out and "--tier coarse" in out


@pytest.mark.parametrize("tier", ["coarse", "coarse,distorted"])
def test_a_coarse_tier_still_lowers_a_table_whatever_the_rules_move(workspace, tier):
    code = _run("dues", "--consumer", "partner_portal", "--tier", tier)
    assert code == 0


def test_the_same_consumer_is_served_the_distorted_profile(moved_workspace):
    workspace = moved_workspace
    code = _run("dues", "--consumer", "partner_portal", "--tier", "distorted")
    assert code == 0
    served = json.loads((workspace / "dues.profile.json").read_text())
    assert served["confidentiality"]["tier"] == ["distorted"]
    code = _run("dues", "--consumer", "front_desk", "--tier", "full", "--out", "full.json")
    assert code == 0
    measured = json.loads((workspace / "full.json").read_text())
    pairs = [
        (each, other)
        for each, other in zip(_amount_counts(served), _amount_counts(measured), strict=True)
        if each is not None and other is not None
    ]
    assert len(pairs) >= 5
    assert all(each != other for each, other in pairs)


def test_the_moved_amounts_the_consumer_is_served_from_are_not_the_measured_ones(tmp_path):
    from tests.profiler.test_tier_distorted import _moved_records

    data = rows()
    exact, moved = _moved_records(tmp_path, _consumers.contract(), data)
    pairs = list(zip(exact.values["amount"], moved.values["amount"], strict=True))
    assert len(pairs) == len(data)
    assert all(str(measured) != str(released) for measured, released in pairs)


def test_the_same_consumer_is_served_the_coarse_profile(workspace):
    code = _run("dues", "--consumer", "partner_portal", "--tier", "coarse")
    assert code == 0
    served = json.loads((workspace / "dues.profile.json").read_text())
    assert served["confidentiality"]["tier"] == ["coarse"]


def test_a_consumer_with_no_tier_is_refused_when_full_is_not_allowed(workspace, capsys, no_reading):
    out = _refused(
        workspace, capsys, "consumer_above_clearance", "dues", "--consumer", "partner_portal"
    )
    assert "no tier is picked" not in out and "--tier" in out


def test_a_public_table_with_no_tier_is_served_as_a_run_without_the_flag(workspace):
    code = _run("clubs", "--consumer", "newsletter", "--out", "with.json")
    assert code == 0
    code = _run("clubs", "--out", "without.json")
    assert code == 0
    assert (workspace / "with.json").read_bytes() == (workspace / "without.json").read_bytes()


def test_a_table_the_consumer_does_not_list_is_refused(workspace, capsys, no_reading):
    _refused(workspace, capsys, "consumer_expose_not_declared", "dues", "--consumer", "newsletter")


@pytest.mark.parametrize("tier", [None, "full", "coarse", "distorted", "coarse,distorted"])
def test_a_restricted_table_never_goes_to_an_external_consumer(workspace, capsys, no_reading, tier):
    more = ["--tier", tier] if tier else []
    out = _refused(
        workspace,
        capsys,
        "consumer_restricted_never_leaves",
        "members",
        "--consumer",
        "partner_portal",
        *more,
    )
    assert "declared assumptions" in out


def test_an_internal_table_without_a_sensitive_column_goes_to_an_external_consumer(workspace):
    code = _run("rooms", "--consumer", "partner_portal", "--tier", "full")
    assert code == 0


def test_an_internal_table_with_a_confidential_column_is_refused_at_full(
    workspace, capsys, no_reading
):
    _refused(
        workspace,
        capsys,
        "consumer_above_clearance",
        "lessons",
        "--consumer",
        "partner_portal",
        "--tier",
        "full",
    )


def test_a_consumer_cleared_for_the_table_is_served_at_full(workspace):
    code = _run("dues", "--consumer", "front_desk", "--tier", "full")
    assert code == 0
    code = _run("members", "--consumer", "audit_team", "--tier", "full", "--out", "m.json")
    assert code == 0


def test_an_unknown_consumer_is_refused_by_name_before_reading(workspace, capsys, no_reading):
    _refused(workspace, capsys, "consumer_unknown", "dues", "--consumer", "nobody")


@pytest.mark.parametrize("name", ["", "Partner_Portal", "partner_portal​", "café"])
def test_an_odd_consumer_name_is_a_refusal_and_not_a_traceback(workspace, capsys, no_reading, name):
    code = _run("dues", "--consumer", name)
    assert code == 1
    out = _said(capsys)
    assert "consumer_unknown" in out and "Traceback" not in out


def _rewrite_contract(workspace, built) -> None:
    (workspace / "contract.fluid.yaml").write_text(yaml.safe_dump(built), encoding="utf-8")


def test_a_name_two_entries_carry_is_refused_whichever_comes_first(workspace, capsys, no_reading):
    bare = {"name": "partner_portal", "type": "application"}
    stated = {
        "name": "partner_portal",
        "type": "application",
        "audience": "external",
        "clearance": "internal",
    }
    for entries in ([bare, stated], [stated, bare]):
        _rewrite_contract(workspace, _consumers.contract(entries))
        out = _refused(
            workspace, capsys, "consumer_ambiguous", "members", "--consumer", "partner_portal"
        )
        assert "partner_portal" in out


def test_a_copy_of_a_restricted_expose_after_the_original_is_refused(workspace, capsys, no_reading):
    import copy

    built = _consumers.contract()
    public_copy = copy.deepcopy(built["exposes"][-1])
    public_copy["policy"]["classification"] = "Public"
    built["exposes"].append(public_copy)
    _rewrite_contract(workspace, built)
    out = _refused(
        workspace, capsys, "consumer_expose_ambiguous", "members", "--consumer", "partner_portal"
    )
    assert "members" in out and "Traceback" not in out


def test_a_second_consumer_flag_is_refused_by_name_before_anything_is_read(
    workspace, capsys, no_reading
):
    with pytest.raises(SystemExit) as raised:
        _run("dues", "--consumer", "front_desk", "--consumer", "partner_portal")
    assert raised.value.code == 2
    err = capsys.readouterr().err
    assert "--consumer" in err and "more than once" in err
    assert not list(workspace.glob("*.profile.json"))


def _with_request(workspace, tier: str, *more: str) -> int:
    from tests.profiler.test_tier_request import request_document

    (workspace / "request.yml").write_text(
        json.dumps(request_document(tier=tier)), encoding="utf-8"
    )
    return main(
        [
            "profile",
            "--allow-non-dp-release",
            "contract.fluid.yaml",
            "--source",
            "dues.ndjson",
            "--request",
            "request.yml",
            *more,
        ]
    )


def test_a_request_that_names_the_coarse_tier_serves_the_consumer_coarse(workspace):
    assert _with_request(workspace, "coarse", "--consumer", "partner_portal") == 0
    served = json.loads((workspace / "dues.profile.json").read_text())
    assert served["confidentiality"]["tier"] == ["coarse"]


def test_the_same_consumer_without_the_request_is_refused_at_full(workspace, capsys, no_reading):
    """The request is what lowers the tier above: without it the run is at full."""
    _refused(workspace, capsys, "consumer_above_clearance", "dues", "--consumer", "partner_portal")


def test_the_report_names_the_consumer_and_its_audience(workspace, capsys):
    code = _run("clubs", "--consumer", "newsletter")
    assert code == 0
    out = _said(capsys)
    assert "newsletter" in out and "external" in out


def test_a_consumer_that_states_neither_field_is_served_as_without_the_flag(workspace):
    code = _run("dues", "--consumer", "legacy_board", "--out", "with.json")
    assert code == 0
    code = _run("dues", "--out", "without.json")
    assert code == 0
    assert (workspace / "with.json").read_bytes() == (workspace / "without.json").read_bytes()


# -- a private release counts as full fidelity --------------------------------------------------


@pytest.fixture
def release_workspace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    backend = FakeBackend()
    monkeypatch.setattr(_stats, "load_backend", lambda: backend)
    text = (data.FIXTURES / "orders.fluid.yaml").read_text(encoding="utf-8")
    consumers = [
        {"name": "outsider", "type": "application", "audience": "external", "clearance": "public"},
        {
            "name": "front_desk",
            "type": "application",
            "audience": "internal",
            "clearance": "internal",
        },
    ]
    (tmp_path / "orders.fluid.yaml").write_text(
        text + yaml.safe_dump({"consumers": consumers}), encoding="utf-8"
    )
    request = (data.FIXTURES / "orders.profile-request.yml").read_text(encoding="utf-8")
    (tmp_path / "orders.profile-request.yml").write_text(
        "\n".join(
            line
            for line in request.splitlines()
            if '"digest"' not in line and line != '"contract":'
        )
        + "\n",
        encoding="utf-8",
    )
    data.write_orders(tmp_path / "orders.csv", data.orders())
    return tmp_path


def _release(*more: str) -> int:
    return main(
        [
            "profile",
            "orders.fluid.yaml",
            "--request",
            "orders.profile-request.yml",
            "--source",
            "orders=orders.csv",
            "--privacy-unit",
            "orders",
            "--unit-key",
            "customer_id",
            "--max-rows-per-unit",
            "3",
            "--rho",
            "1",
            "--release-record",
            "rec.json",
            *more,
        ]
    )


def test_a_private_release_is_served_only_where_full_fidelity_is(
    release_workspace, capsys, no_reading
):
    assert _release("--consumer", "outsider") == 1
    out = _said(capsys)
    assert "consumer_above_clearance" in out and "nothing: no record was read" in out
    assert not (release_workspace / "orders.profile.json").exists()
    assert not (release_workspace / "rec.json").exists()


def test_a_private_release_is_served_to_a_consumer_cleared_for_full(release_workspace, monkeypatch):
    from tests.profiler.dp import _release_run as run

    run.stub_selection(monkeypatch)
    assert _release("--consumer", "front_desk") == 0
    assert (release_workspace / "orders.profile.json").is_file()


# -- no byte changes without the flag -----------------------------------------------------------

GOLDEN = Path(__file__).parent / "fixtures" / "consumer_clearance"


_PRODUCER = re.compile(rb'"_producer":"[^"]*"')


def _without_producer(raw: bytes) -> bytes:
    """The document with the installed release's ``_producer`` URI replaced by one fixed text,
    every other byte as written."""
    found = _PRODUCER.findall(raw)
    assert len(found) == 1
    return _PRODUCER.sub(b'"_producer":"fixed"', raw)


@pytest.mark.parametrize("tier", [None, "distorted"])
@pytest.mark.parametrize("version", [None, "0.0.1.test"])
def test_a_run_without_the_flag_writes_the_bytes_it_wrote_before_the_flag_existed(
    workspace, monkeypatch, tier, version
):
    """The two files were written by the commit before ``--consumer`` existed, from this
    workspace, and are never regenerated by the code under test. They hold the producer URI of
    the release that wrote them, so that one value is set aside on both sides."""
    if version is not None:
        import fluid_build

        monkeypatch.setattr(fluid_build, "__version__", version)
    name = f"{tier or 'plain'}.profile.json"
    more = ["--tier", tier] if tier else []
    code = _run("dues", *more, "--out", name)
    assert code == 0
    written = (workspace / name).read_bytes()
    if version is not None:
        assert version.encode() in written
    assert _without_producer(written) == _without_producer((GOLDEN / name).read_bytes())


# -- a derived column recomputed only where a condition holds ----------------------------------


def _invoices_with_when(when: str):
    built = _consumers.with_invoices(_consumers.contract(), total_from="amount")
    invoices = built["exposes"][-1]["contract"]
    invoices["schema"].append({"name": "status", "type": "enum('paid', 'open')"})
    invoices["invariants"][0]["when"] = when
    return built


@pytest.mark.parametrize("when", ["status = 'paid'", "total > 1000", "1 = 2"])
def test_a_distorted_tier_is_refused_when_a_derived_column_is_recomputed_only_under_a_when(
    workspace, capsys, no_reading, when
):
    _rewrite_contract(workspace, _invoices_with_when(when))
    out = _refused(
        workspace,
        capsys,
        "consumer_above_clearance",
        "invoices",
        "--consumer",
        "partner_portal",
        "--tier",
        "distorted",
    )
    assert "total is recomputed only where a condition holds" in out
    assert "--tier coarse" in out


def test_a_derived_column_with_an_arm_that_has_no_when_is_served_at_a_distorted_tier(
    workspace,
):
    built = _invoices_with_when("status = 'paid'")
    invoices = built["exposes"][-1]["contract"]
    invoices["invariants"].append(
        {"id": "total_rest", "derive": "total", "expr": "ROUND(amount * 12, 2)"}
    )
    _rewrite_contract(workspace, built)
    found = [
        {
            "amount": f"{10 + n % 90}.50",
            "total": f"{(10 + n % 90 + 0.5) * 12:.2f}",
            "status": "paid" if n % 2 else "open",
        }
        for n in range(60)
    ]
    _gym.write(workspace, found, "invoices.ndjson")
    code = _run("invoices", "--consumer", "partner_portal", "--tier", "distorted")
    assert code == 0


# -- a summary over a column a when limits, whatever else is profiled --------------------------


def _totals_workspace(workspace, *, when):
    built = _consumers.with_dues_totals(when=when)
    _rewrite_contract(workspace, built)
    _gym.write(
        workspace,
        [
            {
                "dues_id": n,
                "club_id": n % 4,
                "status": "paid" if n % 2 else "open",
                "amount": f"{10 + n % 90}.50",
                "total": "1.00",
            }
            for n in range(60)
        ],
        "dues.ndjson",
    )
    _gym.write(
        workspace,
        [{"club_id": n, "region_id": n % 2, "dues_total": "1.00"} for n in range(4)],
        "club.ndjson",
    )
    return workspace


@pytest.mark.parametrize("sources", [("club",), ("club", "dues")])
def test_a_sum_over_a_column_a_when_limits_is_refused_whether_or_not_its_source_is_profiled(
    workspace, capsys, no_reading, sources
):
    _totals_workspace(workspace, when="status = 'paid'")
    args = ["profile", "--allow-non-dp-release", "contract.fluid.yaml"]
    for each in sources:
        args += ["--source", f"{each}={each}.ndjson"]
    args += ["--consumer", "partner_portal", "--tier", "distorted"]
    code = main(args)
    assert code == 1
    out = _said(capsys)
    assert "profile_consumer_above_clearance" in out
    assert ("dues_total" in out) == (sources == ("club",))
    assert "nothing: no record was read" in out
    assert not list(workspace.glob("*.profile.json"))


def test_a_sum_over_a_column_with_no_when_is_served_at_a_distorted_tier(workspace):
    _totals_workspace(workspace, when=None)
    args = ["profile", "--allow-non-dp-release", "contract.fluid.yaml"]
    for each in ("club", "dues"):
        args += ["--source", f"{each}={each}.ndjson"]
    args += ["--consumer", "partner_portal", "--tier", "distorted"]
    code = main(args)
    assert code == 0


# -- a malformed entry for another consumer ----------------------------------------------------


def test_a_consumer_that_states_neither_field_is_served_beside_a_malformed_other_entry(workspace):
    built = _consumers.contract()
    built["consumers"].append({"name": "other", "type": "ml", "audience": "sideways"})
    _rewrite_contract(workspace, built)
    code = _run("dues", "--consumer", "legacy_board", "--out", "with.json")
    assert code == 0
    code = _run("dues", "--out", "without.json")
    assert code == 0
    assert (workspace / "with.json").read_bytes() == (workspace / "without.json").read_bytes()


# -- a classification or sensitivity that is not a word, on an expose that is not profiled -----


@pytest.mark.parametrize("kind", ["class", "sens"])
def test_a_badly_stated_expose_that_is_not_profiled_is_no_unhandled_error(workspace, capsys, kind):
    _totals_workspace(workspace, when=None)
    built = _consumers.with_dues_totals(board=True)
    board = built["exposes"][2]
    if kind == "class":
        board["policy"]["classification"] = "Secret"
    else:
        board["contract"]["schema"][-1]["sensitivity"] = "secret"
    _rewrite_contract(workspace, built)
    args = ["profile", "--allow-non-dp-release", "contract.fluid.yaml"]
    args += ["--source", "dues=dues.ndjson", "--consumer", "partner_portal", "--tier", "coarse"]
    code = main(args)
    assert code == 0
    out = _said(capsys)
    assert "Unexpected error" not in out and "Traceback" not in out
    assert (workspace / "dues.profile.json").exists()
