# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid validate`` and ``--fragment`` (scenarios K-10 to K-20).

Spec 9: ``fluid validate --fragment <$defs name> <file>`` checks one fragment; the schema
version comes from ``--schema-version`` or the nearest root contract. ``fluid validate`` on a
whole contract validates the composed document against the canonical schema, never the
authoring one.

A SPEC GAP scenario (SG-30: K-14's exit code, K-17, K-18) pins today's behaviour. A test marked
``xfail(strict=True)`` shows a defect; the reason names it.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import jsonschema
import pytest
import yaml

from fluid_build import contract_refs, loader

_REPO = Path(__file__).resolve().parents[2]
_SCHEMAS = Path(loader.__file__).parent / "schemas"


# ── fixtures ────────────────────────────────────────────────────────────


@pytest.fixture(scope="module", autouse=True)
def _the_checkout_under_test_is_the_one_running() -> None:
    running = Path(loader.__file__).resolve()
    assert running.is_relative_to(_REPO), f"{running} is not inside {_REPO}"


_CACHE: List[str] = []  # ["--cache-dir", <dir>]: validate keeps its schema cache in tmp_path


@pytest.fixture(scope="module", autouse=True)
def _private_schema_cache(tmp_path_factory: pytest.TempPathFactory) -> Any:
    _CACHE[:] = ["--cache-dir", str(tmp_path_factory.mktemp("schema-cache"))]
    yield
    _CACHE.clear()


@pytest.fixture(autouse=True)
def _fresh_loader_state(monkeypatch: pytest.MonkeyPatch) -> Any:
    def clear() -> None:
        for name in dir(loader):
            if name.startswith("_NOTED_") and isinstance(getattr(loader, name), set):
                getattr(loader, name).clear()
        contract_refs._NOTED_REF_WARNINGS.clear()  # the resolver's registry: not a loader attribute

    clear()
    monkeypatch.delenv("FLUID_REF_ROOT", raising=False)
    monkeypatch.delenv("FLUID_IGNORE_WORKSPACE_REF_ROOT", raising=False)
    yield
    clear()


def _expose() -> Dict[str, Any]:
    return {
        "exposeId": "orders",
        "kind": "table",
        "version": "1.0.0",
        "binding": {
            "platform": "local",
            "format": "csv",
            "location": {"path": "out/orders.csv"},
        },
        "contract": {
            "schema": [
                {"name": "order_id", "type": "string", "required": True},
                {"name": "amount", "type": "number"},
            ],
            "quality": [
                {"rule": "id_present", "expression": "order_id IS NOT NULL", "severity": "error"}
            ],
        },
    }


def _root_doc(version: str = "0.7.6") -> Dict[str, Any]:
    return {
        "fluidVersion": version,
        "kind": "DataProduct",
        "id": "frag.test",
        "name": "Fragment test",
        "domain": "ops",
        # No owner email: a placeholder address is an authoring-lint warning, and
        # test_k19 needs a whole contract that validates clean.
        "metadata": {"layer": "Silver", "owner": {"team": "ops"}},
        "exposes": [{"$ref": "./fragments/exposes/orders.yaml"}],
    }


def _dump(path: Path, document: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    return path


def _project(
    tmp_path: Path,
    expose: Optional[Dict[str, Any]] = None,
    version: str = "0.7.6",
    name: str = "proj",
) -> Tuple[Path, Path]:
    """``(root contract, expose fragment)``: a contract whose one expose is kept in a fragment."""
    root = tmp_path / name
    contract = _dump(root / "contract.fluid.yaml", _root_doc(version))
    fragment = _dump(root / "fragments" / "exposes" / "orders.yaml", expose or _expose())
    return contract, fragment


def _validate(capsys: pytest.CaptureFixture, *argv: Any) -> Tuple[int, str, str]:
    from fluid_build.cli import main

    rc = main(["validate", *_CACHE, *[str(a) for a in argv]])
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def _json_errors(out: str) -> List[str]:
    return json.loads(out)["errors"]


def _split_error(text: str) -> Tuple[str, str]:
    """``(path, message)`` of an error, with or without the ``file:line (path): `` prefix."""
    located = re.match(r"^\S+:\d+ \((?P<path>[^)]*)\): (?P<msg>.*)$", text, re.S)
    if located:
        return located["path"], located["msg"]
    plain = re.match(r"^(?P<path>[^:]*): (?P<msg>.*)$", text, re.S)
    assert plain, text
    return plain["path"], plain["msg"]


def _as_expose_errors(errors: List[str], prefix: str) -> List[Tuple[str, str]]:
    """The errors under ``prefix`` (``exposes[0]``) with the prefix taken off, sorted."""
    out = []
    for text in errors:
        path, message = _split_error(text)
        if path == prefix or path.startswith(prefix + ".") or path.startswith(prefix + "["):
            out.append((path[len(prefix) :].lstrip(".") or "root", message))
    return sorted(out)


# ── K-10 ────────────────────────────────────────────────────────────────


def test_k10_a_dangling_ref_fails_validate_and_names_the_ref_the_file_and_the_pointer(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    contract, fragment = _project(tmp_path)
    fragment.unlink()

    rc, out, err = _validate(capsys, contract)

    assert rc == 1
    text = out + err
    assert "contract_load_failed" in text
    assert "./fragments/exposes/orders.yaml" in text  # the ref, as written
    assert str(contract.resolve()) in text  # the file it is written in
    assert "/exposes/0" in text  # where in that file


def test_k10_a_composed_contract_that_is_invalid_fails_with_the_canonical_schema_error(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    from fluid_build.loader import compose_contract

    broken = _expose()
    broken["kind"] = 42
    contract, _ = _project(tmp_path, broken)
    schema = json.loads((_SCHEMAS / "fluid-schema-0.7.6.json").read_text("utf-8"))
    validator = jsonschema.validators.validator_for(schema)(schema)
    expected = sorted(e.message for e in validator.iter_errors(compose_contract(contract).document))
    assert expected

    rc, out, _ = _validate(capsys, contract, "--format", "json")

    assert rc == 1
    got = sorted(_split_error(text)[1] for text in _json_errors(out))
    assert got == expected


def test_k10_validate_checks_the_canonical_schema_never_the_authoring_one(
    tmp_path: Path, capsys: pytest.CaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fluid_build.schema_manager import FluidSchemaManager

    contract, fragment = _project(tmp_path)
    used: List[Dict[str, Any]] = []
    original = FluidSchemaManager._validate_with_jsonschema

    def spy(self: Any, document: Any, schema: Dict[str, Any], *args: Any, **kwargs: Any) -> Any:
        used.append(schema)
        return original(self, document, schema, *args, **kwargs)

    monkeypatch.setattr(FluidSchemaManager, "_validate_with_jsonschema", spy)
    assert _validate(capsys, contract)[0] == 0
    assert _validate(capsys, "--fragment", "expose", fragment)[0] == 0

    assert len(used) == 2
    for schema in used:
        assert "authoring" not in str(schema.get("$id", ""))
        assert "fragmentRef" not in schema.get("$defs", {})
    assert "fluid-schema-0.7.6" in used[0]["$id"]


# ── K-11 ────────────────────────────────────────────────────────────────


def test_k11_a_valid_fragment_passes_and_the_output_names_the_def_and_the_version(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    _, fragment = _project(tmp_path)

    rc, out, _ = _validate(capsys, "--fragment", "expose", fragment)

    assert rc == 0
    assert "Valid expose fragment (schema v0.7.6)" in out


def test_k11_the_fragment_of_a_split_contract_passes(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    from fluid_build.cli import main

    contract = _dump(
        tmp_path / "p" / "contract.fluid.yaml", {**_root_doc(), "exposes": [_expose()]}
    )
    assert main(["split", str(contract)]) == 0
    capsys.readouterr()

    rc, out, _ = _validate(
        capsys, "--fragment", "expose", contract.parent / "fragments/exposes/orders.yaml"
    )

    assert rc == 0 and "Valid expose fragment (schema v0.7.6)" in out


# ── K-12 ────────────────────────────────────────────────────────────────


def _kind_and_platform(e: Dict[str, Any]) -> None:
    e["kind"] = "not-a-kind"
    del e["binding"]["platform"]


def _unknown_key(e: Dict[str, Any]) -> None:
    e["bogus"] = 1


def _no_contract(e: Dict[str, Any]) -> None:
    del e["contract"]


def _location_type(e: Dict[str, Any]) -> None:
    e["binding"]["location"] = 5


def _column_type(e: Dict[str, Any]) -> None:
    e["contract"]["schema"][1]["type"] = 42


def _version_type(e: Dict[str, Any]) -> None:
    e["version"] = 5


@pytest.mark.parametrize(
    "mutate",
    [_kind_and_platform, _unknown_key, _no_contract, _location_type, _column_type, _version_type],
    ids=lambda f: f.__name__.strip("_"),
)
def test_k12_a_fragment_reports_the_schema_errors_the_whole_contract_does(
    tmp_path: Path, capsys: pytest.CaptureFixture, mutate: Callable[[Dict[str, Any]], None]
) -> None:
    broken = _expose()
    mutate(broken)
    contract, fragment = _project(tmp_path, broken)

    rc_whole, out_whole, _ = _validate(capsys, contract, "--format", "json")
    rc_alone, out_alone, _ = _validate(capsys, "--fragment", "expose", fragment, "--format", "json")

    assert rc_whole == rc_alone == 1
    alone = sorted(_split_error(text) for text in _json_errors(out_alone))
    whole = _as_expose_errors(_json_errors(out_whole), "exposes[0]")
    assert alone and alone == whole


def test_k12_the_errors_of_the_narrow_case_name_the_fragment_file_and_line(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    broken = _expose()
    _kind_and_platform(broken)
    contract, fragment = _project(tmp_path, broken)
    lines = fragment.read_text("utf-8").splitlines()
    kind_line = next(n for n, text in enumerate(lines, 1) if text.startswith("kind:"))

    _, out_whole, _ = _validate(capsys, contract)
    _, out_alone, _ = _validate(capsys, "--fragment", "expose", fragment)

    assert f"fragments/exposes/orders.yaml:{kind_line} (exposes[0].kind)" in out_whole
    assert f"fragments/exposes/orders.yaml:{kind_line} (kind)" in out_alone


def test_k12_an_escaped_key_is_checked_as_it_composes_and_named_where_it_is_written_sg05(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    """SG-05: ``$$ref`` composes to the literal key ``$ref``. A fragment is checked as it
    composes (``'$ref' was unexpected`` in a closed expose), and the error names the line
    the key is written on, ``$$ref``, as the whole contract's error does."""
    expose = _expose()
    expose["$$ref"] = "#/not/a/reference"
    contract, fragment = _project(tmp_path, expose)
    lines = fragment.read_text("utf-8").splitlines()
    key_line = next(n for n, text in enumerate(lines, 1) if text.startswith("$$ref:"))

    rc_whole, out_whole, _ = _validate(capsys, contract)
    rc_alone, out_alone, _ = _validate(capsys, "--fragment", "expose", fragment)

    assert (rc_whole, rc_alone) == (1, 1)
    for out in (out_whole, out_alone):
        assert "'$ref' was unexpected" in out
        assert "'$$ref' was unexpected" not in out
        assert f"fragments/exposes/orders.yaml:{key_line} " in out


# ── K-13 ────────────────────────────────────────────────────────────────


def _loose_fragment(tmp_path: Path) -> Path:
    """A self-contained expose fragment with no contract anywhere above it."""
    return _dump(tmp_path / "loose" / "fragments" / "orders.yaml", _expose())


def test_k13_without_a_root_contract_the_run_asks_for_a_schema_version(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    """No guess and no silent retry (the 0.7.4 fallback draft 26 warned about): the run
    stops, says why, and says what to pass."""
    rc, out, err = _validate(capsys, "--fragment", "expose", _loose_fragment(tmp_path))

    flat = " ".join((out + err).split())
    assert rc == 1 and "schema_version_required" in flat
    assert "no contract.fluid.yaml above orders.yaml could be taken" in flat
    assert "Pass --schema-version" in flat
    assert "schema v0.7.4" not in flat and "retrying previous" not in flat


def test_quiet_prints_a_version_below_the_minimum(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    """Every CLIError branch prints under ``--quiet``, not only the generic one."""
    contract, _ = _project(tmp_path, version="0.7.5")

    rc, out, err = _validate(capsys, contract, "--min-version", ">=0.7.6", "--quiet")

    flat = " ".join((out + err).split())
    assert rc == 2
    assert "does not meet minimum requirement >=0.7.6" in flat and "💡" not in flat


def test_k13_quiet_still_says_why_the_run_stopped(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    """``--quiet`` is "errors only": a run that stops says why, without the hints."""
    rc, out, err = _validate(capsys, "--fragment", "expose", _loose_fragment(tmp_path), "--quiet")

    flat = " ".join((out + err).split())
    assert rc == 1
    assert "schema_version_required" in flat and "Pass --schema-version" in flat
    assert "💡" not in flat


@pytest.mark.parametrize("root", ["none", "unreadable"])
def test_k13_a_fragment_valid_in_0_7_6_gets_no_false_error_from_a_guessed_older_schema(
    tmp_path: Path, capsys: pytest.CaptureFixture, monkeypatch: pytest.MonkeyPatch, root: str
) -> None:
    # The premise, pinned rather than borrowed: a default that predates the field.
    # With 0.7.6 the default since #752, a guess would accept the field, and the
    # test could no longer fail.
    from fluid_build.schema_manager import FluidSchemaManager

    monkeypatch.setattr(FluidSchemaManager, "PREVIEW_VERSIONS", frozenset({"0.7.6", "0.7.7"}))
    assert FluidSchemaManager.latest_bundled_version() == "0.7.5"
    fragment = _expose()
    fragment["contract"]["id"] = "stable-contract-id-1"  # NEW in v0.7.6: older schemas refuse it
    where = _dump(tmp_path / "loose" / "sub" / "orders.yaml", fragment)
    if root == "unreadable":
        (tmp_path / "loose" / "contract.fluid.yaml").write_text("fluidVersion: [\n", "utf-8")
    assert _validate(capsys, "--fragment", "expose", where, "--schema-version", "0.7.6")[0] == 0

    rc, out, err = _validate(capsys, "--fragment", "expose", where)

    assert "'id' was unexpected" not in out + err


def test_k13_with_a_schema_version_flag_the_loose_fragment_validates(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    rc, out, _ = _validate(
        capsys, "--fragment", "expose", _loose_fragment(tmp_path), "--schema-version", "0.7.6"
    )

    assert rc == 0
    assert "Valid expose fragment (schema v0.7.6)" in out


@pytest.mark.parametrize("version", ["0.7.5", "0.7.6"])
def test_k13_the_version_comes_from_the_nearest_root_contract(
    tmp_path: Path, capsys: pytest.CaptureFixture, version: str
) -> None:
    _, fragment = _project(tmp_path, version=version)

    rc, out, _ = _validate(capsys, "--fragment", "expose", fragment)

    assert rc == 0 and f"(schema v{version})" in out


def test_k13_the_flag_wins_over_the_root_contract_and_the_nearest_contract_wins_over_a_farther_one(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    _dump(tmp_path / "contract.fluid.yaml", _root_doc("0.7.4"))  # a farther contract
    _, fragment = _project(tmp_path, version="0.7.6", name="inner")

    assert "(schema v0.7.6)" in _validate(capsys, "--fragment", "expose", fragment)[1]
    assert (
        "(schema v0.7.5)"
        in _validate(capsys, "--fragment", "expose", fragment, "--schema-version", "0.7.5")[1]
    )


def _root_without_version(contract: Path) -> None:
    root = _root_doc()
    del root["fluidVersion"]
    _dump(contract, root)


def _unreadable_root(contract: Path) -> None:
    contract.write_text("fluidVersion: [\n", encoding="utf-8")


def _root_with_dangling_version_ref(contract: Path) -> None:
    root = _root_doc()
    root["fluidVersion"] = {"$ref": "./v.yaml"}
    _dump(contract, root)


@pytest.mark.parametrize(
    "write_root, why",
    [
        (_root_without_version, "declares no fluidVersion"),
        (_unreadable_root, "does not load:"),
        (_root_with_dangling_version_ref, "does not load: $ref target not found: ./v.yaml"),
    ],
    ids=["no-version", "unreadable", "dangling-version-ref"],
)
def test_k13_the_run_names_the_root_contract_that_gave_no_version(
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
    write_root: Callable[[Path], None],
    why: str,
) -> None:
    """With no --schema-version the run asks for one, and says why the nearest root contract
    gave none: it declares none, it does not load, or its fluidVersion ref is not there."""
    contract, fragment = _project(tmp_path)
    write_root(contract)

    rc, out, err = _validate(capsys, "--fragment", "expose", fragment)

    flat = " ".join((out + err).split())
    assert rc == 1 and "schema_version_required" in flat
    assert f"{contract.resolve()}, the nearest contract above it, {why}" in flat
    assert "Pass --schema-version" in flat


def test_k13_a_root_that_does_not_compose_still_gives_its_version(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    """Only the version is read from the root. A dangling ref elsewhere in it (the fragment
    under check may be the reason) does not stop the fragment from being checked."""
    contract, fragment = _project(tmp_path, version="0.7.5")
    root = _root_doc("0.7.5")
    root["builds"] = [{"$ref": "./fragments/builds/not-written-yet.yaml"}]
    _dump(contract, root)
    assert _validate(capsys, contract)[0] == 1  # the contract itself does not load

    rc, out, err = _validate(capsys, "--fragment", "expose", fragment)

    assert rc == 0, out + err
    assert "Valid expose fragment (schema v0.7.5)" in out


def test_k13_a_version_kept_in_a_fragment_of_the_root_is_followed(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    contract, fragment = _project(tmp_path)
    root = _root_doc()
    root["fluidVersion"] = {"$ref": "./version.yaml"}
    _dump(contract, root)
    (contract.parent / "version.yaml").write_text("'0.7.4'\n", encoding="utf-8")

    rc, out, err = _validate(capsys, "--fragment", "expose", fragment)

    assert rc == 0, out + err
    assert "(schema v0.7.4)" in out


def test_k13_the_version_of_a_json_root_contract_is_read(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    fragment = _dump(tmp_path / "p" / "fragments" / "orders.yaml", _expose())
    (tmp_path / "p" / "contract.fluid.json").write_text(
        json.dumps(_root_doc("0.7.4")), encoding="utf-8"
    )

    rc, out, err = _validate(capsys, "--fragment", "expose", fragment)

    assert rc == 0, out + err
    assert "(schema v0.7.4)" in out


def _root_that_is_a_ref_to_its_base(contract: Path) -> None:
    _dump(contract.parent / "base.yaml", _root_doc("0.7.4"))
    _dump(contract, {"$ref": "./base.yaml", "name": "Overridden"})


def _version_behind_a_pointer(contract: Path) -> None:
    root = _root_doc()
    root["labels"] = {"ver": "0.7.4"}
    root["fluidVersion"] = {"$ref": "#/labels/ver"}
    _dump(contract, root)


@pytest.mark.parametrize(
    "write_root",
    [_root_that_is_a_ref_to_its_base, _version_behind_a_pointer],
    ids=["root-is-a-ref", "version-is-a-pointer"],
)
def test_k13_the_version_is_read_from_the_root_as_composed(
    tmp_path: Path, capsys: pytest.CaptureFixture, write_root: Callable[[Path], None]
) -> None:
    """The version is the one the whole contract has: a root that is a ``$ref`` to its base,
    or a ``fluidVersion`` that is a same-document pointer, is composed before it is read. 0.7.4 is never the version a guess would pick.
    """
    contract, fragment = _project(tmp_path)
    write_root(contract)
    assert _validate(capsys, contract)[0] == 0  # the whole contract reads 0.7.4 too

    rc, out, err = _validate(capsys, "--fragment", "expose", fragment)

    assert rc == 0, out + err
    assert "(schema v0.7.4)" in out


@pytest.mark.parametrize("text", ["[]", "null", '"0.7.6"'])
def test_k13_a_json_root_that_is_not_an_object_is_named_as_one(
    tmp_path: Path, capsys: pytest.CaptureFixture, text: str
) -> None:
    fragment = _dump(tmp_path / "p" / "fragments" / "orders.yaml", _expose())
    contract = tmp_path / "p" / "contract.fluid.json"
    contract.write_text(text, encoding="utf-8")

    rc, out, err = _validate(capsys, "--fragment", "expose", fragment)

    flat = " ".join((out + err).split())
    assert rc == 1 and "schema_version_required" in flat
    assert f"{contract.resolve()}, the nearest contract above it, does not load:" in flat
    assert "object" in flat and "attribute" not in flat


def test_k13_a_root_version_ref_is_confined_as_every_ref_is(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    contract, fragment = _project(tmp_path)
    (tmp_path / "outside.yaml").write_text("'0.7.6'\n", encoding="utf-8")
    root = _root_doc()
    root["fluidVersion"] = {"$ref": "../outside.yaml"}
    _dump(contract, root)

    rc, out, err = _validate(capsys, "--fragment", "expose", fragment)

    flat = " ".join((out + err).split())
    assert rc == 1 and "schema_version_required" in flat
    assert "escapes the ref root" in flat and "Valid expose fragment" not in flat


def test_k13_a_version_behind_a_ref_needs_the_rest_of_the_root_to_load(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    """The trade-off of reading the version as the whole contract would: a version kept
    behind a ``$ref`` is read from the composed root, so a part of the root that does not
    compose stops the lookup, and the run says which part (a written-out version does not
    need the rest of the root, see the K13 'does not compose' test)."""
    contract, fragment = _project(tmp_path)
    root = _root_doc()
    root["fluidVersion"] = {"$ref": "./version.yaml"}
    root["builds"] = [{"$ref": "./builds/missing.yaml"}]
    _dump(contract, root)
    (contract.parent / "version.yaml").write_text("'0.7.4'\n", encoding="utf-8")

    rc, out, err = _validate(capsys, "--fragment", "expose", fragment)

    flat = " ".join((out + err).split())
    assert rc == 1 and "schema_version_required" in flat
    assert "does not load: $ref target not found: ./builds/missing.yaml" in flat
    assert "Pass --schema-version" in flat


def test_k13_the_message_has_one_period_where_the_loader_ended_with_one(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    contract, fragment = _project(tmp_path)
    (tmp_path / "outside.yaml").write_text("'0.7.6'\n", encoding="utf-8")
    root = _root_doc()
    root["fluidVersion"] = {"$ref": "../outside.yaml"}
    _dump(contract, root)

    _, out, err = _validate(capsys, "--fragment", "expose", fragment)

    flat = " ".join((out + err).split())

    assert "escapes the ref root" in flat and ".. Pass --schema-version" not in flat


@pytest.mark.parametrize(
    "argv",
    [
        ["--fragment", "a/\x1b]0;PWNED\x1b\\b.yaml"],
        ["--fragment", "x\x1b[2J"],
    ],
    ids=["kind-read-as-a-path", "kind"],
)
def test_k14x_a_terminal_escape_in_the_kind_is_printed_as_text(
    tmp_path: Path, capsys: pytest.CaptureFixture, monkeypatch: pytest.MonkeyPatch, argv: List[str]
) -> None:
    """Argv is echoed in the error: an escape sequence in it is spelled, never sent."""
    monkeypatch.chdir(tmp_path)

    rc, out, err = _validate(capsys, *argv)

    assert rc == 1 and "fragment_file_required" in out + err
    assert "\x1b" not in out + err and "\\x1b" in out + err


def test_k18_a_terminal_escape_in_a_contract_value_is_printed_as_text(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    """A ``$ref`` that names a missing file is quoted in ``contract_load_failed``: an escape
    sequence in it (a contract from a pull request) never reaches the terminal."""
    expose = _expose()
    expose["binding"] = {"$ref": "./nope\x1b]0;PWNED\x1b\\.yaml"}
    fragment = _dump(tmp_path / "loose" / "e.yaml", expose)

    rc, out, err = _validate(capsys, "--fragment", "expose", fragment, "--schema-version", "0.7.6")

    assert rc == 1 and "contract_load_failed" in out + err
    assert "\x1b" not in out + err


@pytest.mark.parametrize(
    "event",
    [
        "schema_version_required",
        "fragment_file_required",
        "fragment_bundle_unsupported",
        "fragment_kind_unknown",
        "fragment_env_unsupported",
        "fragment_has_pointers",
        "schema_not_available",
    ],
)
def test_every_refusal_of_a_fragment_run_carries_guidance(event: str) -> None:
    from fluid_build._error_catalog import suggestions_for

    assert suggestions_for(event)


def test_k13_a_root_over_the_size_cap_is_not_read(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    from fluid_build.util.safe_yaml import MAX_YAML_BYTES

    contract, fragment = _project(tmp_path)
    padding = "#" + "x" * 1023 + "\n"
    text = contract.read_text(encoding="utf-8")
    contract.write_text(text + padding * (MAX_YAML_BYTES // len(padding) + 1), encoding="utf-8")

    rc, out, err = _validate(capsys, "--fragment", "expose", fragment)

    flat = " ".join((out + err).split())
    assert rc == 1 and "schema_version_required" in flat
    assert f"over the {MAX_YAML_BYTES}-byte" in flat


@pytest.mark.parametrize("value", [7, ["0.7.6"], False])
def test_k13_a_root_version_that_is_not_text_is_refused_as_one(
    tmp_path: Path, capsys: pytest.CaptureFixture, value: Any
) -> None:
    contract, fragment = _project(tmp_path)
    root = _root_doc()
    root["fluidVersion"] = value
    _dump(contract, root)

    rc, out, err = _validate(capsys, "--fragment", "expose", fragment)

    flat = " ".join((out + err).split())
    assert rc == 1 and "invalid_schema_version" in flat
    assert "cli_unhandled_exception" not in flat


def test_k13_a_version_that_is_not_one_is_refused_cleanly(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    _, fragment = _project(tmp_path)

    rc, out, err = _validate(capsys, "--fragment", "expose", fragment, "--schema-version", "bogus")

    flat = " ".join((out + err).split())
    assert rc == 1
    assert "invalid_schema_version" in flat and "version: bogus" in flat
    assert "cli_unhandled_exception" not in flat


def test_k13_a_fragment_that_does_not_load_is_told_so_before_a_version_is_asked_for(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    """With no root contract and no ``--schema-version`` the run asks for the version, but
    first it loads the file: what is wrong with the fragment itself comes first."""
    escaping = _dump(
        tmp_path / "loose" / "d" / "cols.yaml", [{"name": "id", "type": {"$ref": "../x.md"}}]
    )
    broken = _dump(tmp_path / "loose" / "e" / "orders.yaml", _expose())
    broken.write_text("exposeId: [\n", encoding="utf-8")

    for fragment, said in ((escaping, "escapes the ref root"), (broken, "contract_load_failed")):
        rc, out, err = _validate(capsys, "--fragment", "schema", fragment)

        assert rc == 1 and said in " ".join((out + err).split())
        assert "schema_version_required" not in out + err


# ── K-14 ────────────────────────────────────────────────────────────────


def test_k14_an_unknown_kind_is_refused_and_the_valid_kinds_are_listed(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    _, fragment = _project(tmp_path)

    rc, out, err = _validate(capsys, "--fragment", "exposee", fragment)

    text = out + err
    assert rc != 0  # SG-30: the exit code for an unknown name has no oracle; today it is 1
    assert "'exposee' is not a kind of fragment in schema 0.7.6" in text
    for kind in ("expose", "build", "column", "sovereignty", "accessPolicy", "quality", "schema"):
        assert re.search(rf"\b{kind}\b", text.split("kinds:", 1)[1]), kind


def test_k14_a_kind_the_schema_version_lacks_is_an_error_naming_the_version(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    fragment = _dump(tmp_path / "d.yaml", {"purpose": "x"})

    rc, out, err = _validate(
        capsys, "--fragment", "descriptionObject", fragment, "--schema-version", "0.7.5"
    )

    assert rc != 0
    assert "'descriptionObject' is not a kind of fragment in schema 0.7.5" in out + err
    # and the same kind is fine where it exists
    assert (
        _validate(capsys, "--fragment", "descriptionObject", fragment, "--schema-version", "0.7.6")[
            0
        ]
        == 0
    )


def test_k14x_a_fragment_run_without_a_file_does_not_validate_the_contract_beside_it(
    tmp_path: Path, capsys: pytest.CaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    contract, _ = _project(tmp_path)
    monkeypatch.chdir(contract.parent)

    rc, out, err = _validate(capsys, "--fragment", "expose")

    assert rc != 0
    assert "Invalid expose fragment" not in out + err
    assert "required" in (out + err).lower()


def test_k14x_a_fragment_run_without_a_file_is_refused_before_workspace_discovery(
    tmp_path: Path, capsys: pytest.CaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In a workspace, the fill-in is every product: a missing file must stop the run before
    discovery, or an empty ``$FILE`` in CI turns into a green whole-workspace validation."""
    workspace = tmp_path / "ws"
    _project(workspace, name="a")
    _project(workspace, name="b")
    (workspace / "fluid.workspace.yaml").write_text(
        "schema_version: 1\nkind: WorkspaceConfig\nworkspace:\n  name: demo\n", encoding="utf-8"
    )
    monkeypatch.chdir(workspace)

    rc, out, err = _validate(capsys, "--fragment", "expose")

    assert rc == 1 and "fragment_file_required" in out + err
    assert "Validating" not in out + err and "products valid" not in out + err


def test_k14x_an_empty_kind_is_refused_not_ignored(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    _, fragment = _project(tmp_path)

    rc, out, err = _validate(capsys, "--fragment", "", fragment)

    flat = " ".join((out + err).split())
    assert rc != 0  # SG-30: an unknown kind is a refusal, whatever its exit code
    assert "fragment_kind_unknown" in flat
    assert "'' is not a kind of fragment in schema 0.7.6" in flat
    assert "kinds:" in flat  # the valid kinds are listed, as for any unknown kind


@pytest.mark.parametrize(
    ("kind", "shown"), [("expose", "expose"), ("", "KIND")], ids=["a-kind", "an-empty-kind"]
)
def test_k14x_the_error_for_a_missing_file_says_how_to_call_it(
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    shown: str,
) -> None:
    monkeypatch.chdir(tmp_path)  # no contract anywhere: the file is still what is missing

    rc, out, err = _validate(capsys, "--fragment", kind)

    assert rc == 1
    assert "fragment_file_required" in out + err
    assert f"fluid validate --fragment {shown} <file>" in " ".join((out + err).split())


@pytest.mark.parametrize("name", ["orders.yaml", "orders.JSON", "exposes/orders"])
def test_k14x_a_kind_left_out_is_named_as_the_file_it_was_read_as(
    tmp_path: Path, capsys: pytest.CaptureFixture, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """``--fragment <file>`` with the KIND left out: the file was read as the KIND, and the
    error says so instead of asking for a file that was given."""
    monkeypatch.chdir(tmp_path)

    rc, out, err = _validate(capsys, "--fragment", name)

    flat = " ".join((out + err).split())
    assert rc == 1 and "fragment_file_required" in flat
    assert f"--fragment takes a KIND, then the file, and '{name}' reads as the file" in flat
    assert f"fluid validate --fragment KIND {name}" in flat


# ── K-15 ────────────────────────────────────────────────────────────────

_VALID = {
    "build": {
        "id": "transform",
        "pattern": "embedded-logic",
        "engine": "sql",
        "properties": {"sql": "SELECT 1"},
    },
    "sovereignty": {"jurisdiction": "EU", "dataResidency": True},
    "accessPolicy": {"grants": [{"principal": "group:a@example.com", "permissions": ["read"]}]},
    "column": {"name": "id", "type": "string", "required": True},
    "dqRule": {"id": "r1", "type": "completeness", "severity": "error"},
    "dqSpec": {"rules": [{"id": "r1", "type": "completeness", "severity": "error"}]},
    "exposePolicy": {"authn": "none"},
    "teamMember": {"username": "jdoe", "email": "jdoe@example.com"},
    "binding": {"platform": "local", "format": "csv", "location": {"path": "out/a.csv"}},
    "exposeContract": {"schema": [{"name": "id", "type": "string"}]},
    "descriptionObject": {"purpose": "P", "usage": "U", "limitations": "L"},
    "consumeRef": {"productId": "up.stream", "exposeId": "events"},
    "labels": {"team": "ops"},
    "tags": ["finance", "core"],
    "semver": "1.0.0",
    "isoDuration": "PT1H",
}


@pytest.mark.parametrize("kind", sorted(_VALID))
def test_k15_a_valid_fragment_of_each_kind_passes(
    tmp_path: Path, capsys: pytest.CaptureFixture, kind: str
) -> None:
    fragment = _dump(tmp_path / f"{kind}.yaml", _VALID[kind])

    rc, out, err = _validate(capsys, "--fragment", kind, fragment, "--schema-version", "0.7.6")

    assert rc == 0, out + err
    assert f"Valid {kind} fragment (schema v0.7.6)" in out


@pytest.mark.parametrize(
    "kind", ["build", "column", "sovereignty", "binding", "teamMember", "semver"]
)
def test_k15_a_wrong_fragment_of_the_same_kinds_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture, kind: str
) -> None:
    wrong: Any = [1, 2] if kind != "semver" else 12
    fragment = _dump(tmp_path / f"{kind}.yaml", wrong)

    rc, out, _ = _validate(capsys, "--fragment", kind, fragment, "--schema-version", "0.7.6")

    assert rc == 1 and f"Invalid {kind} fragment" in out


@pytest.mark.slow
def test_k15_every_defs_name_of_the_schema_is_a_kind(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    schema = json.loads((_SCHEMAS / "fluid-schema-0.7.6.json").read_text("utf-8"))
    fragment = _dump(tmp_path / "empty-object.yaml", {})
    for name in sorted(schema["$defs"]):
        rc, out, err = _validate(capsys, "--fragment", name, fragment, "--schema-version", "0.7.6")
        assert rc in (0, 1), name
        assert "not a kind of fragment" not in out + err, name
        assert "Traceback" not in out + err and "cli_unhandled_exception" not in out + err, name


# ── K-16 ────────────────────────────────────────────────────────────────


def test_k16_a_fragment_run_applies_no_contract_wide_check(
    tmp_path: Path, capsys: pytest.CaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fluid_build import loader
    from fluid_build.cli import validate

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a whole-contract step ran for a fragment")

    for name in (
        "_reject_pre_07_contract",
        "_run_contract_rules",
        "_run_extension_validators",
        "_run_role_validators",
        "_load_with_overlay_warnings",
    ):
        monkeypatch.setattr(validate, name, forbidden)
    monkeypatch.setattr(loader, "load_with_overlay", forbidden)
    monkeypatch.setattr(loader, "load_overlay_document", forbidden)
    contract, fragment = _project(tmp_path)

    rc, out, _ = _validate(capsys, "--fragment", "expose", fragment)

    assert rc == 0 and "Valid expose fragment" in out
    # the same patches do stop a whole-contract run, so the fragment run really avoided them
    rc, out, err = _validate(capsys, contract)
    assert rc == 1 and "a whole-contract step ran" in out + err


def test_k16_the_kind_of_an_expose_is_not_checked_against_the_contract_kinds(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    _, fragment = _project(tmp_path)
    assert yaml.safe_load(fragment.read_text("utf-8"))["kind"] == "table"
    assert _validate(capsys, "--fragment", "expose", fragment)[0] == 0

    bad = _expose()
    bad["kind"] = "DataProduct"  # a contract kind, not an expose kind
    _, bad_fragment = _project(tmp_path, bad, name="other")
    rc, out, err = _validate(capsys, "--fragment", "expose", bad_fragment)
    assert rc == 1
    assert "'DataProduct' is not one of ['table'" in out + err  # the expose kinds, not contract's


# ── K-17, K-18 (SG-30) ──────────────────────────────────────────────────


def _with_policy_ref(tmp_path: Path, ref: str) -> Tuple[Path, Path]:
    broken = _expose()
    broken["policy"] = {"$ref": ref}
    contract, fragment = _project(tmp_path, broken)
    _dump(contract.parent / "policy.yaml", {"gold": {"authn": "none"}})
    _dump(tmp_path / "outside.yaml", {"authn": "none"})
    return contract, fragment


def test_k17_a_ref_inside_the_fragment_resolves_against_the_root_contracts_directory(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    contract, fragment = _with_policy_ref(tmp_path, "../../policy.yaml#/gold")

    assert _validate(capsys, contract)[0] == 0  # in the whole contract
    rc, out, err = _validate(capsys, "--fragment", "expose", fragment)  # and on its own
    assert rc == 0, out + err


def test_k17_a_ref_that_leaves_the_root_contracts_directory_is_refused_in_both(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    contract, fragment = _with_policy_ref(tmp_path, "../../../outside.yaml")

    for argv in ((contract,), ("--fragment", "expose", fragment)):
        rc, out, err = _validate(capsys, *argv)
        assert rc == 1
        assert "escapes the ref root" in out + err and "../../../outside.yaml" in out + err


def test_k18_a_list_root_quality_fragment_is_checked_as_a_list(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    good = _dump(tmp_path / "good.yaml", _expose()["contract"]["quality"])
    wrong = _dump(tmp_path / "wrong.yaml", [{"rule": "r", "expression": "x", "severity": "loud"}])
    not_a_list = _dump(tmp_path / "dict.yaml", {"rule": "r"})

    assert _validate(capsys, "--fragment", "quality", good, "--schema-version", "0.7.6")[0] == 0
    rc, out, _ = _validate(capsys, "--fragment", "quality", wrong, "--schema-version", "0.7.6")
    assert rc == 1 and "'loud' is not one of" in out
    rc, out, _ = _validate(capsys, "--fragment", "quality", not_a_list, "--schema-version", "0.7.6")
    assert rc == 1 and "is not of type 'array'" in out


def test_k18_a_text_fragment_is_refused_without_a_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    """SG-30: a .sql file is no fragment of any kind; the path gate refuses the extension."""
    sql = tmp_path / "transform.sql"
    sql.write_text("SELECT 1 AS id\n", encoding="utf-8")

    rc, out, err = _validate(capsys, "--fragment", "build", sql, "--schema-version", "0.7.6")

    assert rc == 1 and "Traceback" not in out + err
    assert "invalid_file_extension" in out + err


def test_k18_a_fragment_that_holds_a_pointer_asks_for_the_whole_contract(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    broken = _expose()
    broken["description"] = {"$ref": "#/description/purpose"}
    _, fragment = _project(tmp_path, broken)

    rc, out, err = _validate(capsys, "--fragment", "expose", fragment)

    assert rc == 1
    assert "same-document pointers" in out + err and "validate the contract" in out + err


def test_k18_a_fragment_run_refuses_an_env(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    _, fragment = _project(tmp_path)

    rc, out, err = _validate(capsys, "--fragment", "expose", fragment, "--env", "prod")

    assert rc == 1
    assert "fragment_env_unsupported" in out + err and "--env" in out + err


@pytest.mark.parametrize("name", ["b.tgz", "b.tar.gz", "B.TGZ"])
def test_k18_a_fragment_run_refuses_a_bundle(
    tmp_path: Path, capsys: pytest.CaptureFixture, name: str
) -> None:
    """A bundle given with --fragment is refused, never validated as a bundle in its place."""
    bundle = tmp_path / name
    bundle.write_bytes(b"\x1f\x8b not read")

    rc, out, err = _validate(capsys, "--fragment", "expose", bundle, "--format", "json")

    assert rc == 1
    assert "fragment_bundle_unsupported" in out + err
    assert "bundleDigest" not in out


def test_k18_json_and_yml_fragments_validate_like_yaml(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    (tmp_path / "e.json").write_text(json.dumps(_expose()), encoding="utf-8")
    (tmp_path / "e.yml").write_text(yaml.safe_dump(_expose()), encoding="utf-8")
    for name in ("e.json", "e.yml"):
        rc, out, err = _validate(
            capsys, "--fragment", "expose", tmp_path / name, "--schema-version", "0.7.6"
        )
        assert rc == 0, out + err


def test_k18_a_nested_ref_error_names_the_file_it_was_written_in(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    nested = _expose()
    nested["contract"]["schema"] = {"$ref": "../schemas/orders.yaml"}
    contract, fragment = _project(tmp_path, nested)
    columns = _dump(
        contract.parent / "fragments" / "schemas" / "orders.yaml", [{"name": "a", "type": 42}]
    )
    line = columns.read_text("utf-8").splitlines().index("  type: 42") + 1

    _, out_whole, _ = _validate(capsys, contract)
    rc, out_alone, _ = _validate(capsys, "--fragment", "expose", fragment)

    assert rc == 1
    assert f"fragments/schemas/orders.yaml:{line} (exposes[0].contract.schema[0].type)" in out_whole
    assert f"fragments/schemas/orders.yaml:{line} (contract.schema[0].type)" in out_alone


# ── K-19 ────────────────────────────────────────────────────────────────


def test_k19_the_json_output_has_the_version_and_the_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    broken = _expose()
    _kind_and_platform(broken)
    _, fragment = _project(tmp_path, broken)

    rc, out, _ = _validate(capsys, "--fragment", "expose", fragment, "--format", "json")

    document = json.loads(out)
    assert rc == 1 and document["valid"] is False and document["schema_version"] == "0.7.6"
    assert len(document["errors"]) == 2


def test_k19_the_json_output_names_the_kind_whatever_the_verdict(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    contract, fragment = _project(tmp_path)
    wrong = _dump(tmp_path / "wrong.yaml", [{"rule": "r", "expression": "x", "severity": "loud"}])

    ok = json.loads(_validate(capsys, "--fragment", "expose", fragment, "--format", "json")[1])
    bad = json.loads(
        _validate(
            capsys, "--fragment", "quality", wrong, "--schema-version", "0.7.6", "--format", "json"
        )[1]
    )

    assert (ok["valid"], ok["fragment"], ok["schema_version"]) == (True, "expose", "0.7.6")
    assert (bad["valid"], bad["fragment"], bad["schema_version"]) == (False, "quality", "0.7.6")
    assert bad["errors"]
    # A whole contract is not a fragment: its document is the one it always was.
    whole = json.loads(_validate(capsys, contract, "--format", "json")[1])
    # The note about where a quality rule runs is a finding like any other, so it is
    # left out here: the order of the document's own keys is what this pins.
    assert [k for k in whole if k not in ("notes", "issues")] == [
        "valid",
        "schema_version",
        "errors",
        "warnings",
        "validation_time",
    ]


# ── K-20 ────────────────────────────────────────────────────────────────


def test_k20_a_path_with_dotdot_meets_the_same_gate_as_plain_validate(
    tmp_path: Path, capsys: pytest.CaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    contract, fragment = _project(tmp_path, name="x")
    (tmp_path / "sub").mkdir()
    monkeypatch.chdir(tmp_path / "sub")

    rc_plain, out_plain, err_plain = _validate(capsys, "../x/contract.fluid.yaml")
    rc_frag, out_frag, err_frag = _validate(
        capsys, "--fragment", "expose", "../x/fragments/exposes/orders.yaml"
    )

    assert rc_plain == rc_frag == 1
    assert "path_traversal_detected" in out_plain + err_plain
    assert "path_traversal_detected" in out_frag + err_frag
    # and with the same spelling absent, the same fragment is fine
    assert _validate(capsys, "--fragment", "expose", fragment)[0] == 0


def test_a_symlinked_contract_above_a_fragment_does_not_choose_its_ref_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A planted ``contract.fluid.yaml`` link must not point a fragment's root at a home
    directory: the link is not taken, so the fragment keeps its own directory's root."""
    from fluid_build.cli import main

    home = tmp_path / "home"
    (home / ".docker").mkdir(parents=True)
    (home / ".profile").write_text("# profile\n", encoding="utf-8")
    (home / ".docker" / "config.json").write_text('{"auths": {"r": {"auth": "SECRET-1"}}}', "utf-8")
    repo = tmp_path / "repo"
    (repo / "fragments" / "exposes").mkdir(parents=True)
    (repo / "contract.fluid.yaml").symlink_to(home / ".profile")
    fragment = repo / "fragments" / "exposes" / "orders.yaml"
    fragment.write_text(
        "exposeId: {$ref: ../../../home/.docker/config.json}\nkind: table\n", encoding="utf-8"
    )
    monkeypatch.chdir(repo)

    code = main(["validate", "--fragment", "expose", "fragments/exposes/orders.yaml"])
    out = capsys.readouterr()

    assert code == 1
    assert "SECRET-1" not in out.out + out.err
    assert "escapes the ref root" in out.out + out.err


def test_the_contract_lookup_stops_at_the_fragments_repository(tmp_path: Path) -> None:
    from fluid_build.cli.validate import _nearest_contract

    (tmp_path / "contract.fluid.yaml").write_text("id: outer\n", encoding="utf-8")
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    fragment = repo / "fragments" / "x.yaml"
    fragment.parent.mkdir()
    fragment.write_text("a: 1\n", encoding="utf-8")

    assert _nearest_contract(fragment) is None
    (repo / "contract.fluid.yaml").write_text("id: inner\n", encoding="utf-8")
    assert _nearest_contract(fragment) == (repo / "contract.fluid.yaml").resolve()


def test_a_contract_in_a_home_or_temp_root_is_never_a_fragments_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Outside any repository the walk stops before a home directory, a temp root or ``/``:
    a contract lying there belongs to no fragment below it."""
    from fluid_build.cli.validate import _nearest_contract
    from fluid_build.providers import _duckdb_sandbox

    home = (tmp_path / "home").resolve()
    (home / "Downloads").mkdir(parents=True)
    (home / "contract.fluid.yaml").write_text("id: anyone\n", encoding="utf-8")
    fragment = home / "Downloads" / "x.yaml"
    fragment.write_text("a: 1\n", encoding="utf-8")
    monkeypatch.setattr(_duckdb_sandbox, "_home_dirs", lambda: (str(home),))

    assert _nearest_contract(fragment) is None
