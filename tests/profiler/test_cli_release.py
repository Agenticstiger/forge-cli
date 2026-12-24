# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid profile --privacy-unit``: a release under differential privacy, as an operator runs it."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import stat
import sys
from collections import Counter
from pathlib import Path

import pytest

from fluid_build.cli import _profile_release, main
from fluid_build.profiler import _stats
from tests.profiler._fake_backend import FakeBackend
from tests.profiler.dp import _release_data as data
from tests.profiler.dp import _release_run as run
from tests.profiler.dp._privacy import need

NULL_POOL_SENTENCE = "Rows with no key value (a null in a key column) are taken together as one entity, bounded the same way: the stated loss holds for that entity as a whole and for each of its rows. An entity that holds only some of those rows, or rows both with and without a key value, is covered at a larger loss: by group privacy at most 4 times rho, or 9 times rho when it holds rows of both kinds."

pytestmark = pytest.mark.unit

pytest.importorskip("flux_stats.noise")


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("orders.fluid.yaml", "orders.profile-request.yml"):
        shutil.copy(data.FIXTURES / name, tmp_path / name)
    shutil.copy(data.FIXTURES / "shop.fluid.yaml", tmp_path / "shop.fluid.yaml")
    shutil.copy(data.FIXTURES / "shop.profile-request.yml", tmp_path / "shop.profile-request.yml")
    data.write_orders(tmp_path / "orders.csv", data.orders())
    return tmp_path


@pytest.fixture
def registry(monkeypatch):
    backend = FakeBackend()
    monkeypatch.setattr(_stats, "load_backend", lambda: backend)
    return backend


@pytest.fixture
def selected(monkeypatch):
    return run.stub_selection(monkeypatch)


def _argv(*more, record="rec.json", rho="1", c="3"):
    return [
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
        c,
        "--rho",
        rho,
        "--release-record",
        record,
        *more,
    ]


def _again(*more, record="rec.json"):
    return [
        "profile",
        "orders.fluid.yaml",
        "--request",
        "orders.profile-request.yml",
        "--source",
        "orders=orders.csv",
        "--release-record",
        record,
        "--rederive",
        *more,
    ]


def _out(capsys):
    seen = capsys.readouterr()
    return seen.out + seen.err


def _seed(workspace) -> str:
    return json.loads((workspace / "rec.json").read_text(encoding="utf-8"))["seed"]


def _numbers(text, workspace):
    """The whole numbers a text holds on their own: not part of a decimal, a word or a path."""
    for place in {str(workspace), str(workspace.resolve())}:
        text = text.replace(place, "<workspace>")
    return set(re.findall(r"(?<![\w.])\d+(?![\w.])", text))


# ---- a release ------------------------------------------------------------------------------


def test_a_release_writes_its_record_then_its_profile_and_prints_the_pin(
    workspace, registry, selected, capsys
):
    assert main(_argv()) == 0
    out = " ".join(_out(capsys).split())
    profile, record = workspace / "orders.profile.json", workspace / "rec.json"
    data_ = profile.read_bytes()
    document = json.loads(data_)
    stored = json.loads(record.read_text(encoding="utf-8"))
    digest = "sha256:" + hashlib.sha256(data_).hexdigest()
    assert stored["profile"]["digest"] == digest
    assert f"profile: {{digest: {digest}}}" in out
    assert registry.checked == [data_.decode("utf-8")]
    assert document["privacy"] == {
        "measure": "zeroConcentratedDP",
        "privacyLoss": {"rho": "1"},
        "privacyUnit": {"expose": "orders"},
        "publicStructure": True,
    }
    if sys.platform != "win32":
        assert stat.S_IMODE(profile.stat().st_mode) == 0o600
        assert stat.S_IMODE(record.stat().st_mode) == 0o600
    assert stored["selection"] == {"rho": "0.1", "cliques": [["status", "channel"]]}
    # what the report says
    assert "each entity contributes at most 3 rows of exposes[orders]" in out
    assert "so the stated loss holds for each entity and for each row of it" in out
    assert (
        "rho 1 in all (zero-concentrated): 0.1 choosing the cliques, 0.9 measuring 2 tables" in out
    )
    assert "epsilon 8.434 at delta 1e-6" in out
    assert "clique of status, channel: noise scale 3.162278, share rho 0.45" in out
    assert "histogram of amount: noise scale 3.162278, share rho 0.45" in out
    assert "Cliques chosen with AIM: status, channel." in out
    assert "Not released (a key column: its values name an entity)" in out
    assert "rowCount of orders" in out and "format 1-2-0 holds no noisy form of it" in out
    assert "Keep the release record inside the data owner's boundary" in out
    assert "the noise can be taken off" in out
    assert "cannot ship on flux-engine" not in out
    assert " ".join(NULL_POOL_SENTENCE.split()) in " ".join(out.split())
    assert (
        "The noise is pseudorandom, drawn from HMAC-SHA256 keyed by the recorded seed, so the "
        "guarantee holds as long as HMAC-SHA256 behaves as a pseudorandom function." in out
    )
    assert (
        "Choosing the cliques uses OpenDP's AIM, which OpenDP ships behind its contrib flag." in out
    )
    assert (
        "The guarantee covers data that meets the contract (required columns hold a value, "
        "values lie in their declared levels and ranges, and in rows mode the primary key is "
        "unique); data that does not is refused, releases nothing, and the refusal is for the "
        "data owner (it names a column and a row): a refusal is not covered by the guarantee."
        in out
    )


def test_the_profile_the_release_writes_reads_back_through_flux_stats(
    workspace, registry, selected
):
    from flux_stats.profile import load_profile_text

    assert main(_argv()) == 0
    load_profile_text((workspace / "orders.profile.json").read_text(encoding="utf-8"))


def test_the_default_out_is_named_after_the_release_table_and_out_names_another(
    workspace, registry, selected
):
    assert main(_argv("--out", "p/r.json")) == 0
    assert (workspace / "p" / "r.json").is_file()
    assert not (workspace / "orders.profile.json").exists()


def test_a_release_of_a_child_table_lists_the_other_table_and_says_it_cannot_ship_yet(
    workspace, registry, selected, capsys
):
    argv = [
        "profile",
        "shop.fluid.yaml",
        "--request",
        "shop.profile-request.yml",
        "--source",
        "orders=orders.csv",
        "--privacy-unit",
        "customers",
        "--release-table",
        "orders",
        "--max-rows-per-unit",
        "2",
        "--rho",
        "0.5",
        "--release-record",
        "rec.json",
    ]
    assert main(argv) == 0
    out = " ".join(_out(capsys).split())
    document = json.loads((workspace / "orders.profile.json").read_text(encoding="utf-8"))
    assert set(document["tables"]) == {"customers", "orders"}
    assert set(document["tables"]["customers"]) == {"columns"}
    assert "an entity is a row of exposes[customers]" in out and "through placed_by" in out
    assert (
        "cannot ship on flux-engine 0.9 until it skips a table the release holds no statistic"
        in out
    )
    assert "table customers" in out


def test_a_release_of_each_row_needs_no_bound(workspace, registry, selected, capsys):
    argv = [
        "profile",
        "orders.fluid.yaml",
        "--request",
        "orders.profile-request.yml",
        "--source",
        "orders.csv",
        "--privacy-unit",
        "orders",
        "--rho",
        "1",
        "--release-record",
        "rec.json",
    ]
    assert main(argv) == 0
    assert "each row of exposes[orders] is one entity" in _out(capsys)
    assert json.loads((workspace / "rec.json").read_text())["unit"]["mode"] == "rows"


@pytest.mark.parametrize("rho", ["1.5", "1.000001", "10"])
def test_a_rho_above_one_is_refused_before_a_record_is_read_and_writes_nothing(
    workspace, registry, selected, capsys, rho
):
    (workspace / "orders.csv").unlink()  # a read would be a different refusal
    assert main(_argv(rho=rho)) == 1
    out = " ".join(_out(capsys).split())
    assert "profile_release_rho_above_ceiling" in out
    assert f"rho {rho} is above 1" in out and "--rho 1 or less" in out
    assert not (workspace / "orders.profile.json").exists()
    assert not (workspace / "rec.json").exists()
    assert selected == []


def test_a_rho_of_one_is_taken_without_a_warning(workspace, registry, selected, capsys):
    assert main(_argv(rho="1")) == 0
    out = _out(capsys)
    assert "above 1" not in out and "a large privacy loss" not in out


def test_a_record_that_states_a_rho_above_one_is_not_drawn_again(
    workspace, registry, selected, capsys
):
    assert main(_argv()) == 0
    (workspace / "orders.profile.json").unlink()
    record = workspace / "rec.json"
    stated = json.loads(record.read_text(encoding="utf-8"))
    stated["privacyLoss"]["rho"] = "1.5"
    record.write_text(json.dumps(stated), encoding="utf-8")
    capsys.readouterr()
    assert main(_again()) == 1
    out = " ".join(_out(capsys).split())
    assert "profile_release_rho_above_ceiling" in out
    assert "the release record states rho 1.5 is above 1" in out
    assert "make a new release at --rho 1 or less, with a new release record" in out
    assert not (workspace / "orders.profile.json").exists()
    assert stated["seed"] not in out


def _ask_a_query(workspace, sql="SELECT order_id FROM orders WHERE status = 'paid'"):
    """The fixture request in format 1-1-0, also asking the rate of one consumer query."""
    request = workspace / "orders.profile-request.yml"
    text = request.read_text(encoding="utf-8")
    request.write_text(
        text.replace("/profile-request/1-0-0/", "/profile-request/1-1-0/") + '"queries":\n'
        '  - "name": "big_orders"\n'
        f'    "sql": "{sql}"\n'
        '    "unit":\n'
        '      "table": "orders"\n',
        encoding="utf-8",
    )


def test_a_release_answers_a_query_that_passes_with_noise(workspace, registry, selected, capsys):
    _ask_a_query(workspace)
    assert main(_argv()) == 0
    out = " ".join(_out(capsys).split())
    assert "query/big_orders" in out and "SELECT" not in out
    written = json.loads((workspace / "orders.profile.json").read_text(encoding="utf-8"))
    (entry,) = written["queries"]
    assert entry["name"] == "big_orders" and entry["unit"] == {"table": "orders"}
    assert entry["statistics"][0]["disclosure"] == "noisy"


def test_a_release_names_an_ask_fluid_profile_does_not_form(workspace, registry, selected, capsys):
    _ask_a_query(workspace, "SELECT count(*) FROM orders")
    assert main(_argv()) == 0
    out = " ".join(_out(capsys).split())
    assert "query big_orders" in out and "Not released" in out
    assert "SELECT" not in out
    assert "queries" not in json.loads(
        (workspace / "orders.profile.json").read_text(encoding="utf-8")
    )


def test_strict_refuses_a_release_whose_request_asks_what_fluid_profile_does_not_form(
    workspace, registry, selected, capsys
):
    _ask_a_query(workspace, "SELECT count(*) FROM orders")
    (workspace / "orders.csv").unlink()  # a read would be a different refusal
    assert main([*_argv(), "--strict"]) == 1
    out = _out(capsys)
    assert "profile_request_not_formed" in out and "query big_orders" in out
    assert "SELECT" not in out
    assert not (workspace / "rec.json").exists() and selected == []


# ---- nothing data-dependent leaves outside the noise ---------------------------------------------


def test_no_true_count_appears_in_what_a_release_prints_logs_or_writes_beyond_the_noise(
    workspace, registry, selected, capsys, caplog
):
    caplog.set_level(logging.DEBUG)
    rows = data.orders()
    per_entity = Counter(row[1] for row in rows)
    kept_at_most = 3
    secrets = {
        len(rows),
        len(per_entity),
        sum(max(0, count - kept_at_most) for count in per_entity.values()),
        max(per_entity.values()),
        len({row[0] for row in rows}),
    }
    cells = Counter((row[2], row[3]) for row in rows)
    secrets |= {count for count in cells.values() if count >= 10}
    secrets |= {count for count in Counter(row[2] for row in rows).values() if count >= 10}
    assert main(_argv()) == 0
    text = _out(capsys) + caplog.text
    seed = _seed(workspace)
    assert seed not in text
    assert seed not in (workspace / "orders.profile.json").read_text(encoding="utf-8")
    shown = _numbers(text, workspace)
    for secret in secrets:
        assert str(secret) not in shown, secret
    # the record names the plan and the tables, and no count either
    record = (workspace / "rec.json").read_text(encoding="utf-8")
    stored = json.loads(record)
    stored.pop("seed")
    rest = json.dumps(stored)
    for secret in secrets:
        assert not re.search(rf"(?<![\w.]){secret}(?![\w.])", rest), secret


def test_a_refusal_names_the_column_and_the_row_and_never_a_value_or_a_count(
    workspace, registry, selected, capsys
):
    rows = data.orders()
    text = (workspace / "orders.csv").read_text(encoding="utf-8").splitlines()
    text[4] = text[4].replace("online", "kiosk").replace("store", "kiosk")  # data row 3
    (workspace / "orders.csv").write_text("\n".join(text) + "\n", encoding="utf-8")
    assert main(_argv()) == 1
    out = " ".join(_out(capsys).split())
    assert "profile_record_outside_declared_domain" in out
    assert "column 'channel' row 3" in out
    assert "kiosk" not in out
    assert str(len(rows)) not in _numbers(out, workspace)
    assert (
        not (workspace / "orders.profile.json").exists() and not (workspace / "rec.json").exists()
    )


# ---- re-derivation ------------------------------------------------------------------------------


def test_the_release_is_drawn_again_from_its_record_to_the_same_bytes(
    workspace, registry, selected, capsys
):
    assert main(_argv()) == 0
    first = (workspace / "orders.profile.json").read_bytes()
    record = (workspace / "rec.json").read_bytes()
    (workspace / "orders.profile.json").unlink()
    capsys.readouterr()
    selected.clear()
    assert main(_again()) == 0
    out = _out(capsys)
    assert (workspace / "orders.profile.json").read_bytes() == first
    assert (workspace / "rec.json").read_bytes() == record
    assert selected == []  # no selection ran: the record's cliques are used
    assert "Drawn again from the release record" in out and "Cliques from the release record" in out
    assert "Wrote the release record" not in out
    assert _seed(workspace) not in out
    # flags that agree with the record are accepted
    assert main(_again("--privacy-unit", "orders", "--rho", "1.0", "--max-rows-per-unit", "3")) == 0


@pytest.mark.parametrize(
    "flags",
    [
        ["--rho", "0.5"],
        ["--privacy-unit", "customers"],
        ["--max-rows-per-unit", "2"],
        ["--max-rows-per-cell", "1"],
        ["--unit-key", "order_id"],
        ["--release-table", "customers"],
    ],
)
def test_a_flag_that_disagrees_with_the_record_is_refused(
    workspace, registry, selected, capsys, flags
):
    assert main(_argv()) == 0
    (workspace / "orders.profile.json").unlink()
    capsys.readouterr()
    assert main(_again(*flags)) == 1
    assert "profile_release_rederive_disagrees" in _out(capsys)
    assert not (workspace / "orders.profile.json").exists()


def test_changed_records_refuse_and_write_nothing(workspace, registry, selected, capsys):
    assert main(_argv()) == 0
    (workspace / "orders.profile.json").unlink()
    record = (workspace / "rec.json").read_bytes()
    text = (workspace / "orders.csv").read_text(encoding="utf-8")
    (workspace / "orders.csv").write_text(text.replace("paid", "placed", 1), encoding="utf-8")
    capsys.readouterr()
    assert main(_again()) == 1
    out = _out(capsys)
    assert "profile_release_rederive_mismatch" in out
    assert not (workspace / "orders.profile.json").exists()
    assert (workspace / "rec.json").read_bytes() == record
    assert _seed(workspace) not in out


def test_a_changed_request_refuses_and_writes_nothing(workspace, registry, selected, capsys):
    assert main(_argv()) == 0
    (workspace / "orders.profile.json").unlink()
    request = workspace / "orders.profile-request.yml"
    request.write_text("# edited\n" + request.read_text(encoding="utf-8"), encoding="utf-8")
    capsys.readouterr()
    assert main(_again()) == 1
    assert "profile_release_record_mismatch" in _out(capsys)
    assert not (workspace / "orders.profile.json").exists()


def test_a_record_that_states_other_than_the_plan_computes_refuses_and_writes_nothing(
    workspace, registry, selected, capsys
):
    assert main(_argv()) == 0
    (workspace / "orders.profile.json").unlink()
    path = workspace / "rec.json"
    stored = json.loads(path.read_text(encoding="utf-8"))
    stored["tables"][0]["scale"] = "1.5"
    path.write_text(json.dumps(stored), encoding="utf-8")
    capsys.readouterr()
    assert main(_again()) == 1
    assert "profile_release_record_mismatch" in _out(capsys)
    assert not (workspace / "orders.profile.json").exists()


def test_another_seed_is_another_release_and_does_not_re_derive(
    workspace, registry, selected, capsys
):
    assert main(_argv()) == 0
    (workspace / "orders.profile.json").unlink()
    path = workspace / "rec.json"
    stored = json.loads(path.read_text(encoding="utf-8"))
    stored["seed"] = "00" * 32
    path.write_text(json.dumps(stored), encoding="utf-8")
    capsys.readouterr()
    assert main(_again()) == 1
    out = _out(capsys)
    assert "profile_release_rederive_mismatch" in out and "0" * 64 not in out


def test_the_record_to_re_derive_from_must_exist(workspace, registry, selected, capsys):
    assert main(_again()) == 1
    assert "profile_release_record_missing" in _out(capsys)


# ---- the record's path --------------------------------------------------------------------------


def test_an_existing_record_is_refused_for_a_new_release_and_left_as_it_was(
    workspace, registry, selected, capsys
):
    (workspace / "rec.json").write_text("mine", encoding="utf-8")
    assert main(_argv()) == 1
    assert "profile_record_exists" in _out(capsys)
    assert (workspace / "rec.json").read_text(encoding="utf-8") == "mine"
    assert not (workspace / "orders.profile.json").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="needs symbolic links")
def test_a_record_that_is_a_link_is_refused(workspace, registry, selected, capsys):
    (workspace / "elsewhere").write_text("x", encoding="utf-8")
    (workspace / "rec.json").symlink_to(workspace / "elsewhere")
    assert main(_argv()) == 1
    assert "profile_release_record_is_a_link" in _out(capsys)
    assert (workspace / "elsewhere").read_text(encoding="utf-8") == "x"


def test_a_record_that_is_the_profile_or_a_source_is_refused(workspace, registry, selected, capsys):
    assert main(_argv(record="orders.profile.json")) == 1
    assert "profile_release_record_is_the_profile" in _out(capsys)
    assert main(_argv(record="orders.csv")) == 1
    assert "profile_release_record_is_the_source" in _out(capsys)
    assert not (workspace / "orders.profile.json").exists()
    assert (workspace / "orders.csv").read_text(encoding="utf-8").startswith("order_id")


# ---- every refusal ---------------------------------------------------------------------------------


def _swap(argv, flag, value):
    argv = list(argv)
    argv[argv.index(flag) + 1] = value
    return argv


def _without(argv, flag, count=2):
    argv = list(argv)
    place = argv.index(flag)
    del argv[place : place + count]
    return argv


@pytest.mark.parametrize(
    "build, event",
    [
        (lambda a: _without(a, "--request"), "profile_release_needs_request"),
        (lambda a: _without(a, "--release-record"), "profile_release_needs_record"),
        (lambda a: _without(a, "--rho"), "profile_release_needs_rho"),
        (lambda a: _without(a, "--privacy-unit"), "profile_release_needs_unit"),
        (lambda a: _swap(a, "--rho", "0"), "profile_release_rho_invalid"),
        (lambda a: _swap(a, "--rho", "1e3"), "profile_release_rho_invalid"),
        (lambda a: _swap(a, "--rho", "-1"), "profile_release_rho_invalid"),
        (lambda a: _swap(a, "--rho", "9" * 101), "profile_release_rho_invalid"),
        (lambda a: _swap(a, "--rho", "0.000000000002"), "profile_release_rho_too_small"),
        (lambda a: _swap(a, "--privacy-unit", "nowhere"), "unit_expose_unknown"),
        (lambda a: _swap(a, "--unit-key", "nope"), "unit_key_column_unknown"),
        (lambda a: _swap(a, "--max-rows-per-unit", "0"), "unit_bound_out_of_range"),
        (lambda a: _swap(a, "--max-rows-per-unit", "5000"), "unit_bound_out_of_range"),
        (lambda a: [*a, "--max-rows-per-cell", "4"], "unit_bound_out_of_range"),
        (lambda a: [*a, "--release-table", "customers"], "unit_expose_unknown"),
        (
            lambda a: _without(a, "--unit-key", 2) + ["--max-rows-per-unit", "2"],
            "unit_bound_in_rows_mode",
        ),
        (lambda a: [*a, "--bundle", "somewhere"], "profile_request_with_bundle"),
        (lambda a: _swap(a, "--source", "kafka:shop.orders"), "profile_release_topic"),
        (lambda a: [*a, "--offsets", "0:0-9"], "profile_release_topic"),
        (lambda a: [*a, "--env", "prod"], "profile_request_with_env"),
        (lambda a: [*a, "--expose", "orders"], "profile_request_with_expose"),
        (lambda a: [*a, "--fractional-bits", "8"], "profile_request_fractional_bits_conflict"),
    ],
    ids=lambda value: value if isinstance(value, str) else "",
)
def test_every_refusal_comes_before_a_record_is_read_and_writes_nothing(
    workspace, registry, selected, capsys, build, event
):
    (workspace / "orders.csv").unlink()  # a read would be a different refusal
    assert main(build(_argv())) == 1
    out = _out(capsys)
    assert event in out, out
    assert (
        not (workspace / "orders.profile.json").exists() and not (workspace / "rec.json").exists()
    )
    assert selected == []


def test_an_unreadable_request_or_one_that_lists_nothing_releasable_is_refused(
    workspace, registry, selected, capsys
):
    request = workspace / "orders.profile-request.yml"
    text = "".join(
        line
        for line in request.read_text(encoding="utf-8").splitlines(keepends=True)
        if "levelHistogram/1" not in line and "marginalHistogram/1" not in line
    )
    request.write_text(text, encoding="utf-8")
    # the request's contract digest still names the contract, so the request is read
    assert main(_argv()) == 1
    assert "profile_release_nothing_to_release" in _out(capsys)
    assert main(_swap(_argv(), "--request", "missing.yml")) != 0


def _release_of_orders_with_a_source_for_customers(workspace, *more):
    (workspace / "customers.csv").write_text("id,name\n1,Ada\n", encoding="utf-8")
    return [
        "profile",
        "shop.fluid.yaml",
        "--request",
        "shop.profile-request.yml",
        "--source",
        "customers=customers.csv",
        "--source",
        "orders=orders.csv",
        "--privacy-unit",
        "customers",
        "--release-table",
        "orders",
        "--max-rows-per-unit",
        "2",
        "--rho",
        "0.5",
        "--release-record",
        "rec.json",
        *more,
    ]


def test_a_source_for_another_table_is_noted_since_only_the_release_table_is_read(
    workspace, registry, selected, capsys
):
    assert main(_release_of_orders_with_a_source_for_customers(workspace)) == 0
    out = " ".join(_out(capsys).split())
    assert "--source customers names exposes[customers], which this release does not read" in out
    assert "reads the release table exposes[orders] only" in out
    assert "no record of it was read" in out
    assert "customers.csv" not in out and "Ada" not in out
    assert (workspace / "rec.json").is_file()


def test_strict_refuses_a_source_for_another_table_since_only_the_release_table_is_read(
    workspace, registry, selected, capsys
):
    argv = _release_of_orders_with_a_source_for_customers(workspace, "--strict")
    assert main(argv) == 1
    assert "profile_release_source_unused" in _out(capsys)
    assert not (workspace / "rec.json").exists()


def test_a_request_made_for_another_contract_is_refused(workspace, registry, selected, capsys):
    argv = [
        "profile",
        "shop.fluid.yaml",
        "--request",
        "orders.profile-request.yml",
        "--source",
        "orders.csv",
        "--privacy-unit",
        "customers",
        "--release-table",
        "orders",
        "--rho",
        "1",
        "--release-record",
        "rec.json",
    ]
    assert main(argv) == 1
    assert "profile_request_digest_mismatch" in _out(capsys)


def _csv(workspace, edit):
    lines = (workspace / "orders.csv").read_text(encoding="utf-8").splitlines()
    edit(lines)
    (workspace / "orders.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _field(line, place, value):
    parts = line.split(",")
    parts[place] = value
    return ",".join(parts)


@pytest.mark.parametrize(
    "edit, event, where",
    [
        (
            lambda lines: lines.__setitem__(6, _field(lines[6], 2, "")),
            "profile_release_null",
            "column 'status' row 5",
        ),
        (
            lambda lines: lines.__setitem__(3, _field(lines[3], 4, "1000.01")),
            "profile_record_outside_declared_domain",
            "column 'amount' row 2",
        ),
        (
            lambda lines: lines.__setitem__(3, _field(lines[3], 4, "-1")),
            "profile_record_outside_declared_domain",
            "column 'amount' row 2",
        ),
        (
            lambda lines: lines.__setitem__(9, _field(lines[9], 3, "x")),
            "profile_record_outside_declared_domain",
            "column 'channel' row 8",
        ),
        (
            lambda lines: lines.__setitem__(9, _field(lines[9], 2, "refunded")),
            "profile_record_outside_declared_domain",
            "column 'status' row 8",
        ),
    ],
)
def test_a_record_a_release_cannot_hold_is_refused_before_anything_is_written(
    workspace, registry, selected, capsys, edit, event, where
):
    _csv(workspace, edit)
    assert main(_argv()) == 1
    out = " ".join(_out(capsys).split())
    assert event in out and where in out
    assert "refunded" not in out and "1000.01" not in out
    assert (
        not (workspace / "orders.profile.json").exists() and not (workspace / "rec.json").exists()
    )


def test_a_repeated_primary_key_refuses_a_release_of_each_row(
    workspace, registry, selected, capsys
):
    _csv(workspace, lambda lines: lines.__setitem__(5, "1" + lines[5][lines[5].index(",") :]))
    argv = _without(_argv(), "--unit-key")
    argv = _without(argv, "--max-rows-per-unit")
    assert main(argv) == 1
    assert "profile_release_repeated_key" in _out(capsys)
    assert not (workspace / "rec.json").exists()


def test_cliques_that_hold_too_many_cells_refuse_after_the_selection_and_write_nothing(
    workspace, registry, selected, capsys, monkeypatch
):
    from fluid_build.profiler.dp import selection

    def too_big(*a, **k):
        raise ValueError("the maximal cliques hold more cells than allowed")

    monkeypatch.setattr(selection, "release_structure", too_big)
    assert main(_argv()) == 1
    out = " ".join(_out(capsys).split())
    assert "profile_release_structure_too_large" in out
    assert "more cells than a release may measure" in out
    assert "spent the selection share of this release's budget, rho 0.1, on these records" in out
    assert "list fewer categorical columns" in out
    assert not (workspace / "orders.profile.json").exists()
    assert not (workspace / "rec.json").exists()


def test_a_null_key_row_is_bounded_with_the_others_and_the_report_says_so(
    workspace, registry, selected, capsys
):
    _csv(
        workspace,
        lambda lines: [lines.__setitem__(n, _field(lines[n], 1, "")) for n in range(2, 12)],
    )
    assert main(_argv()) == 0
    out = " ".join(_out(capsys).split())
    assert "are taken together as one entity" in out


def test_the_extra_is_needed_to_choose_cliques_and_nothing_is_read_without_it(
    workspace, registry, capsys, monkeypatch
):
    import importlib.util

    real = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util, "find_spec", lambda name, *a: None if name == "opendp" else real(name, *a)
    )
    (workspace / "orders.csv").unlink()
    assert main(_argv()) == 1
    out = " ".join(_out(capsys).split())
    assert "profile_release_selection_unavailable" in out
    assert "pip install 'data-product-forge[privacy]'" in out
    assert not (workspace / "rec.json").exists()


# ---- the flags ------------------------------------------------------------------------------------


def test_a_call_without_a_release_flag_is_not_a_release():
    import argparse

    assert not _profile_release.wanted(argparse.Namespace())
    assert not _profile_release.wanted(argparse.Namespace(rederive=False, rho=None))
    assert _profile_release.wanted(argparse.Namespace(rho="1"))
    assert _profile_release.wanted(argparse.Namespace(max_rows_per_unit=0))
    assert _profile_release.wanted(argparse.Namespace(rederive=True))


def _profile_help():
    import argparse

    from fluid_build.cli import build_parser

    parser = build_parser(["profile"])
    (actions,) = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    return " ".join(actions.choices["profile"].format_help().split())


def test_the_help_has_a_section_on_the_private_release():
    text = _profile_help()
    for flag in (
        "--privacy-unit",
        "--release-table",
        "--unit-key",
        "--rho",
        "--max-rows-per-unit",
        "--max-rows-per-cell",
        "--release-record",
        "--rederive",
    ):
        assert flag in text
    assert "private release (differential privacy)" in text
    assert "What it guarantees" in text and "What it does not do" in text
    assert "for which unit" in text.lower()
    assert "one entity is one row of the unit's expose" in text
    assert "recorded inside the data owner's boundary" in text
    assert "with it and the profile the noise can be taken off" in text
    assert " ".join(NULL_POOL_SENTENCE.split()) in " ".join(text.split())
    assert "What the guarantee rests on" in text
    assert (
        "the noise is pseudorandom, drawn from HMAC-SHA256 keyed by the recorded seed, so the "
        "guarantee holds as long as HMAC-SHA256 behaves as a pseudorandom function" in text
    )
    assert (
        "Choosing the cliques uses OpenDP's AIM, which OpenDP ships behind its contrib flag" in text
    )
    assert (
        "The guarantee covers data that meets the contract (required columns hold a value, "
        "values lie in their declared levels and ranges, and in rows mode the primary key is "
        "unique); data that does not is refused, releases nothing, and the refusal is for the "
        "data owner (it names a column and a row): a refusal is not covered by the guarantee"
        in " ".join(text.split())
    )


def test_the_text_of_the_release_holds_no_en_or_em_dash():
    here = Path(__file__).resolve()
    root = here.parents[2]
    files = [
        root / "fluid_build" / "cli" / "_profile_release.py",
        root / "fluid_build" / "profiler" / "dp" / "release.py",
        root / "fluid_build" / "profiler" / "dp" / "bounding.py",
        here,
        here.with_name("test_release_seam.py"),
        here.parent / "dp" / "test_release.py",
        here.parent / "dp" / "test_bounding.py",
    ]
    for path in files:
        text = path.read_text(encoding="utf-8")
        assert chr(0x2013) not in text and chr(0x2014) not in text, path


def test_a_selection_that_chooses_no_clique_says_so_and_names_the_way_out(
    workspace, registry, monkeypatch, capsys
):
    run.stub_selection(monkeypatch, chosen=())
    assert main(_argv()) == 0
    out = " ".join(_out(capsys).split())
    assert "Cliques chosen with AIM: none." in out
    assert "WARNING: choosing the cliques with AIM chose none" in out
    assert "spends a new privacy loss" in out
    assert "one-way marginals only" in out and "--clique-method mst" in out
    stored = json.loads((workspace / "rec.json").read_text(encoding="utf-8"))
    assert stored["selection"]["cliques"] == []


def test_a_selection_that_chooses_cliques_prints_no_warning(workspace, registry, selected, capsys):
    assert main(_argv()) == 0
    assert "WARNING: choosing the cliques" not in _out(capsys)


# ---- with the real selection ---------------------------------------------------------------------


def test_one_release_with_the_real_selection(workspace, registry, capsys):
    need("opendp")
    need("mbi")
    need("polars")
    assert main(_argv("--out", "real.profile.json")) == 0
    out = _out(capsys)
    stored = json.loads((workspace / "rec.json").read_text(encoding="utf-8"))
    assert stored["selection"]["rho"] == "0.1"
    assert all(len(clique) >= 2 for clique in stored["selection"]["cliques"])
    assert stored["versions"]["opendp"]
    assert "Cliques chosen with AIM" in out
    first = (workspace / "real.profile.json").read_bytes()
    (workspace / "real.profile.json").unlink()
    assert main(_again("--out", "real.profile.json")) == 0
    assert (workspace / "real.profile.json").read_bytes() == first


def test_the_command_help_lists_the_flags_and_an_example(capsys):
    try:
        rc = main(["profile", "--help"])
    except SystemExit as exited:
        rc = exited.code
    assert rc == 0
    text = " ".join(capsys.readouterr().out.split())
    assert "private release (differential privacy)" in text and "--rederive" in text
    assert "a release under differential privacy" in text
    assert "an entity owns every row that belongs to it" in text


# ---- weights ------------------------------------------------------------------------------------

REQUEST_URL_1_4_0 = (
    "https://agenticstiger.github.io/flux/engine/spec/profile-request/1-4-0/FluxProfileRequest.json"
)


def _weigh(workspace, weights=None):
    """The orders request with ``status`` and ``channel`` as clique columns, and *weights*."""
    import yaml

    path = workspace / "orders.profile-request.yml"
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    document["tables"]["orders"]["cliqueColumns"] = ["status", "channel"]
    document["_schemaURL"] = REQUEST_URL_1_4_0.replace("1-4-0", "1-2-0")
    if weights is not None:
        document["_schemaURL"] = REQUEST_URL_1_4_0
        document["weights"] = dict(weights)
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")


def _losses(document):
    """Each statistic's share, by what it measures: the clique, or a column's histogram."""
    table = document["tables"]["orders"]
    found = {
        ",".join(each["columns"]): each["noise"]["privacyLoss"]["rho"]
        for each in table.get("cliques", [])
    }
    for name, column in table["columns"].items():
        for statistic in column.get("statistics", []):
            found[name] = statistic["noise"]["privacyLoss"]["rho"]
    return found


def test_a_release_splits_rho_by_the_request_weights_and_states_each_share(
    workspace, registry, selected, capsys
):
    from flux_stats.profile import load_profile_text

    _weigh(workspace, {"cliques": 3, "columns": 1})
    assert main(_argv()) == 0
    out = " ".join(_out(capsys).split())
    text = (workspace / "orders.profile.json").read_text(encoding="utf-8")
    load_profile_text(text)
    document = json.loads(text)
    # cliques: 0.75, a tenth of it choosing them; columns: 0.25 for the one histogram of amount
    assert _losses(document) == {"status,channel": "0.675", "amount": "0.25"}
    stored = json.loads((workspace / "rec.json").read_text(encoding="utf-8"))
    assert stored["weights"] == {
        "source": "request",
        "classes": [
            {"class": "cliques", "weight": 3, "rho": "0.75"},
            {"class": "columns", "weight": 1, "rho": "0.25"},
        ],
    }
    assert stored["selection"]["rho"] == "0.075"
    assert "Budget by class (the request's weights): cliques rho 0.75, columns rho 0.25." in out
    assert "rho 1 in all (zero-concentrated): 0.075 choosing the cliques, 0.925 measuring" in out


def test_the_owner_weights_replace_the_request_weights(workspace, registry, selected, capsys):
    _weigh(workspace, {"cliques": 3, "columns": 1})
    assert main(_argv("--class-weights", "columns=1,cliques=1")) == 0
    out = " ".join(_out(capsys).split())
    document = json.loads((workspace / "orders.profile.json").read_text(encoding="utf-8"))
    assert _losses(document) == {"status,channel": "0.45", "amount": "0.5"}
    stored = json.loads((workspace / "rec.json").read_text(encoding="utf-8"))
    assert stored["weights"]["source"] == "owner"
    assert [each["weight"] for each in stored["weights"]["classes"]] == [1, 1]
    assert "Budget by class (the owner's weights, --class-weights): cliques rho 0.5" in out


def test_the_owner_weights_weigh_a_request_that_holds_none(workspace, registry, selected, capsys):
    _weigh(workspace)
    assert main(_argv("--class-weights", "cliques=1,columns=3")) == 0
    stored = json.loads((workspace / "rec.json").read_text(encoding="utf-8"))
    assert stored["weights"]["classes"][1] == {"class": "columns", "weight": 3, "rho": "0.75"}


def test_the_request_weights_set_aside_split_rho_as_without_weights(
    workspace, registry, selected, capsys
):
    _weigh(workspace, {"cliques": 3, "columns": 1})
    assert main(_argv("--ignore-request-weights")) == 0
    out = " ".join(_out(capsys).split())
    document = json.loads((workspace / "orders.profile.json").read_text(encoding="utf-8"))
    assert _losses(document) == {"status,channel": "0.45", "amount": "0.45"}
    stored = json.loads((workspace / "rec.json").read_text(encoding="utf-8"))
    assert stored["weights"] == {"source": "none"}
    assert stored["selection"]["rho"] == "0.1"
    assert "the request's weights are set aside (--ignore-request-weights)" in out


def test_a_release_without_weights_states_none_and_prints_no_budget_by_class(
    workspace, registry, selected, capsys
):
    assert main(_argv()) == 0
    assert "Budget by class" not in _out(capsys)
    assert "weights" not in json.loads((workspace / "rec.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    "flags, said",
    [
        (["--class-weights", "kiosk=1,cliques=1,columns=1"], "not one of"),
        (["--class-weights", "cliques=1"], "does not weigh the class columns"),
        (["--class-weights", "cliques=1,columns=1,dates=1"], "weighs the class dates"),
        (["--class-weights", "cliques=1,columns=0"], "whole number from 1 to 1000000"),
        (["--class-weights", "cliques=1,columns=1000001"], "whole number from 1 to 1000000"),
        (["--class-weights", "cliques=1,columns=x9"], "whole number from 1 to 1000000"),
        (["--class-weights", "cliques=1,cliques=2,columns=1"], "names the class cliques twice"),
        (["--class-weights", "cliques"], "CLASS=N"),
        (["--class-weights", ""], "CLASS=N"),
    ],
)
def test_owner_weights_the_request_cannot_take_are_refused_before_a_record_is_read(
    workspace, registry, selected, capsys, flags, said
):
    _weigh(workspace)
    (workspace / "orders.csv").unlink()
    assert main(_argv(*flags)) == 1
    out = " ".join(_out(capsys).split())
    assert "profile_release_class_weights" in out and said in out, out
    assert "kiosk" not in out and "x9" not in out
    assert not (workspace / "rec.json").exists()
    assert selected == []


def test_an_unknown_class_is_never_echoed_and_the_classes_are_listed(
    workspace, registry, selected, capsys
):
    _weigh(workspace)
    assert main(_argv("--class-weights", "\x1b[31mred=1,cliques=1,columns=1")) == 1
    out = _out(capsys)
    assert "red" not in out and "\x1b" not in out
    assert "cliques, columns, dates, history, linked, nullCounts, queries" in " ".join(out.split())


def test_the_two_weight_flags_cannot_be_given_together(workspace, registry, selected, capsys):
    _weigh(workspace, {"cliques": 3, "columns": 1})
    argv = _argv("--class-weights", "cliques=1,columns=1", "--ignore-request-weights")
    assert main(argv) == 1
    assert "profile_release_weights_conflict" in _out(capsys)


@pytest.mark.parametrize(
    "flags", [["--class-weights", "cliques=1,columns=1"], ["--ignore-request-weights"]]
)
def test_a_weight_flag_needs_a_private_release(workspace, registry, selected, capsys, flags):
    argv = [
        "profile",
        "orders.fluid.yaml",
        "--request",
        "orders.profile-request.yml",
        "--source",
        "orders=orders.csv",
        *flags,
    ]
    assert main(argv) == 1
    assert "profile_release_needs_record" in _out(capsys)


def test_a_weighted_release_is_drawn_again_and_its_weights_flags_are_refused(
    workspace, registry, selected, capsys
):
    _weigh(workspace, {"cliques": 3, "columns": 1})
    assert main(_argv("--class-weights", "cliques=2,columns=1")) == 0
    first = (workspace / "orders.profile.json").read_bytes()
    (workspace / "orders.profile.json").unlink()
    capsys.readouterr()
    assert main(_again()) == 0
    assert (workspace / "orders.profile.json").read_bytes() == first
    (workspace / "orders.profile.json").unlink()
    for flags in (["--class-weights", "cliques=2,columns=1"], ["--ignore-request-weights"]):
        capsys.readouterr()
        assert main(_again(*flags)) == 1
        assert "profile_release_rederive_disagrees" in _out(capsys)


@pytest.mark.parametrize(
    "edit",
    [
        lambda w: w["classes"][0].update(rho="0.7"),
        lambda w: w["classes"][0].update(weight=3),
        lambda w: w.update(source="request"),
        lambda w: w.update(source="none") or w.pop("classes"),
        lambda w: w.update(source="elsewhere"),
        lambda w: w["classes"].append({"class": "dates", "weight": 1, "rho": "0"}),
    ],
)
def test_a_record_whose_weights_were_changed_refuses_and_writes_nothing(
    workspace, registry, selected, capsys, edit
):
    _weigh(workspace, {"cliques": 3, "columns": 1})
    assert main(_argv("--class-weights", "cliques=2,columns=1")) == 0
    (workspace / "orders.profile.json").unlink()
    path = workspace / "rec.json"
    stored = json.loads(path.read_text(encoding="utf-8"))
    edit(stored["weights"])
    path.write_text(json.dumps(stored), encoding="utf-8")
    capsys.readouterr()
    assert main(_again()) == 1
    assert "profile_release_record_mismatch" in _out(capsys)
    assert not (workspace / "orders.profile.json").exists()


def test_a_record_without_weights_for_a_request_that_holds_some_refuses(
    workspace, registry, selected, capsys
):
    _weigh(workspace, {"cliques": 3, "columns": 1})
    assert main(_argv()) == 0
    (workspace / "orders.profile.json").unlink()
    path = workspace / "rec.json"
    stored = json.loads(path.read_text(encoding="utf-8"))
    stored.pop("weights")
    path.write_text(json.dumps(stored), encoding="utf-8")
    capsys.readouterr()
    assert main(_again()) == 1
    assert "profile_release_record_mismatch" in _out(capsys)


def test_no_true_count_appears_in_what_a_weighted_release_prints_logs_or_writes(
    workspace, registry, selected, capsys, caplog
):
    _weigh(workspace, {"cliques": 3, "columns": 1})
    test_no_true_count_appears_in_what_a_release_prints_logs_or_writes_beyond_the_noise(
        workspace, registry, selected, capsys, caplog
    )


def test_a_release_with_the_request_weights_set_aside_is_drawn_again(
    workspace, registry, selected, capsys
):
    _weigh(workspace, {"cliques": 3, "columns": 1})
    assert main(_argv("--ignore-request-weights")) == 0
    first = (workspace / "orders.profile.json").read_bytes()
    (workspace / "orders.profile.json").unlink()
    capsys.readouterr()
    assert main(_again()) == 0, _out(capsys)
    assert (workspace / "orders.profile.json").read_bytes() == first


def test_a_release_with_the_request_weights_is_drawn_again(workspace, registry, selected, capsys):
    _weigh(workspace, {"cliques": 3, "columns": 1})
    assert main(_argv()) == 0
    first = (workspace / "orders.profile.json").read_bytes()
    (workspace / "orders.profile.json").unlink()
    capsys.readouterr()
    assert main(_again()) == 0, _out(capsys)
    assert (workspace / "orders.profile.json").read_bytes() == first


def test_a_release_with_owner_weights_on_a_request_without_weights_is_drawn_again(
    workspace, registry, selected, capsys
):
    _weigh(workspace)
    assert main(_argv("--class-weights", "cliques=1,columns=3")) == 0
    first = (workspace / "orders.profile.json").read_bytes()
    (workspace / "orders.profile.json").unlink()
    capsys.readouterr()
    assert main(_again()) == 0, _out(capsys)
    assert (workspace / "orders.profile.json").read_bytes() == first


@pytest.mark.parametrize("weights", [{"source": "none"}, {"source": "request", "classes": []}])
def test_a_record_that_sets_aside_or_names_request_weights_the_request_lacks_refuses(
    workspace, registry, selected, capsys, weights
):
    _weigh(workspace)
    assert main(_argv()) == 0
    (workspace / "orders.profile.json").unlink()
    path = workspace / "rec.json"
    stored = json.loads(path.read_text(encoding="utf-8"))
    stored["weights"] = weights
    path.write_text(json.dumps(stored), encoding="utf-8")
    capsys.readouterr()
    assert main(_again()) == 1
    assert "profile_release_record_mismatch" in _out(capsys)
    assert not (workspace / "orders.profile.json").exists()


@pytest.mark.parametrize(
    "owner, value",
    [(None, True), (None, "1"), ("cliques=1,columns=1", True), ("cliques=1,columns=1", 1.0)],
)
def test_a_record_weight_that_is_not_a_plain_whole_number_refuses(
    workspace, registry, selected, capsys, owner, value
):
    _weigh(workspace, {"cliques": 1, "columns": 1})
    assert main(_argv(*(["--class-weights", owner] if owner else []))) == 0
    (workspace / "orders.profile.json").unlink()
    path = workspace / "rec.json"
    text = path.read_text(encoding="utf-8")
    stored = json.loads(text)
    stored["weights"]["classes"][0]["weight"] = value
    text = json.dumps(stored)
    if isinstance(value, float):
        text = text.replace('"weight": 1.0', '"weight": 1')  # the reader takes no float
        stored = json.loads(text)
        stored["weights"]["classes"][0]["weight"] = True
        text = json.dumps(stored)
    path.write_text(text, encoding="utf-8")
    capsys.readouterr()
    assert main(_again()) == 1
    assert "profile_release_record_mismatch" in _out(capsys)


def test_owner_weights_take_spaces_around_names_and_numbers(workspace, registry, selected):
    _weigh(workspace)
    assert main(_argv("--class-weights", " cliques = 1 , columns= 3 ")) == 0
    stored = json.loads((workspace / "rec.json").read_text(encoding="utf-8"))
    assert [each["weight"] for each in stored["weights"]["classes"]] == [1, 3]


@pytest.mark.parametrize("number", ["01", "0000001", "+1", "1_0"])
def test_owner_weights_with_a_leading_zero_or_a_sign_are_refused_with_the_rule(
    workspace, registry, selected, capsys, number
):
    _weigh(workspace)
    assert main(_argv("--class-weights", f"cliques=1,columns={number}")) == 1
    out = " ".join(_out(capsys).split())
    assert "profile_release_class_weights" in out
    assert "without a leading zero" in out


def test_the_help_says_how_the_weight_flags_behave():
    from fluid_build.cli._profile_release import HELP

    text = " ".join(HELP.split())
    assert "--class-weights takes one list" in text
    assert "on a request that holds no weights changes nothing" in text
    assert all(len(line) <= 100 for line in HELP.splitlines()[:240] if "class" in line)


def _stderr_at_read(monkeypatch, capsys):
    """What was written to stderr when the first record is read."""
    from fluid_build.profiler import sources

    seen = []
    real = sources.read_columns

    def read(*args, **kwargs):
        if not seen:
            seen.append(capsys.readouterr().err)
        return real(*args, **kwargs)

    monkeypatch.setattr(sources, "read_columns", read)
    return seen


def test_the_budget_by_class_is_on_stderr_before_a_record_is_read(
    workspace, registry, selected, capsys, monkeypatch
):
    _weigh(workspace, {"cliques": 3, "columns": 1})
    seen = _stderr_at_read(monkeypatch, capsys)
    assert main(_argv()) == 0
    (before,) = seen
    line = "Budget by class (the request's weights): cliques rho 0.75, columns rho 0.25."
    assert line in " ".join(before.split())
    assert _numbers(before, workspace) == set()


def test_a_release_without_weights_writes_nothing_to_stderr_before_the_read(
    workspace, registry, selected, capsys, monkeypatch
):
    seen = _stderr_at_read(monkeypatch, capsys)
    assert main(_argv()) == 0
    assert seen == [""]


def test_an_owner_record_that_lists_too_few_classes_is_a_record_mismatch(
    workspace, registry, selected, capsys
):
    _weigh(workspace, {"cliques": 3, "columns": 1})
    assert main(_argv("--class-weights", "cliques=2,columns=1")) == 0
    path = workspace / "rec.json"
    original = path.read_text(encoding="utf-8")
    for classes in ([], lambda listed: listed[:1]):
        (workspace / "orders.profile.json").unlink(missing_ok=True)
        stored = json.loads(original)
        listed = stored["weights"]["classes"]
        stored["weights"]["classes"] = classes if isinstance(classes, list) else classes(listed)
        path.write_text(json.dumps(stored), encoding="utf-8")
        capsys.readouterr()
        assert main(_again()) == 1
        out = _out(capsys)
        assert "profile_release_record_mismatch" in out
        assert "profile_release_class_weights" not in out
