# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Tests for ``fluid_build.util.safe_yaml`` — billion-laughs / anchor-bomb
denial-of-service defense for untrusted YAML (G1)."""

from __future__ import annotations

import copy
import io
import pickle
import random
from pathlib import Path
from typing import List

import pytest
import yaml

from fluid_build.util.safe_yaml import (
    MAX_YAML_ALIASES,
    MAX_YAML_BASE60_PLACES,
    CSafeLoader,
    DuplicateKeyError,
    SafeLoader,
    UnsafeYamlError,
    load_json_unique,
    load_yaml_safe,
)
from tests._pyyaml_releases import RELEASES, flatten_mapping_6_0_3, with_uncapped_base60


def test_loads_plain_yaml() -> None:
    assert load_yaml_safe("a: 1\nb: [x, y]") == {"a": 1, "b": ["x", "y"]}


def test_none_returns_none() -> None:
    assert load_yaml_safe(None) is None


def test_accepts_bytes_and_streams() -> None:
    assert load_yaml_safe(b"k: v") == {"k": "v"}
    assert load_yaml_safe(io.StringIO("k: v")) == {"k": "v"}


def test_a_few_aliases_are_allowed() -> None:
    """Legitimate, modest anchor reuse must still parse."""
    doc = "anchor: &a value\nref1: *a\nref2: *a"
    assert load_yaml_safe(doc) == {"anchor": "value", "ref1": "value", "ref2": "value"}


def test_rejects_oversized_input() -> None:
    huge = "x: " + ("a" * (6 * 1024 * 1024))
    with pytest.raises(UnsafeYamlError):
        load_yaml_safe(huge)


def test_rejects_alias_bomb() -> None:
    """A classic billion-laughs payload — nested anchors each referenced
    many times — is rejected before the expensive compose step."""
    lines = ["l0: &l0 [a, a, a, a, a, a, a, a, a]"]
    prev = "l0"
    for i in range(1, 9):
        cur = f"l{i}"
        refs = ", ".join([f"*{prev}"] * 9)
        lines.append(f"{cur}: &{cur} [{refs}]")
        prev = cur
    with pytest.raises(UnsafeYamlError):
        load_yaml_safe("\n".join(lines))


def test_alias_cap_boundary() -> None:
    """One alias reference over the cap is enough to reject the document."""
    refs = "\n".join(f"r{i}: *a" for i in range(MAX_YAML_ALIASES + 1))
    with pytest.raises(UnsafeYamlError):
        load_yaml_safe("a: &a 1\n" + refs)


def _doubling_chain(levels: int) -> str:
    """Each level is a list of two aliases to the level below: 2 aliases per
    level, 2**levels leaves. 24 levels stay under the 50-alias cap."""
    lines = ["l0: &l0 [lol]"]
    for i in range(1, levels + 1):
        lines.append(f"l{i}: &l{i} [*l{i - 1}, *l{i - 1}]")
    return "\n".join(lines)


def test_rejects_doubling_chain_under_the_alias_cap() -> None:
    """48 aliases pass a count cap of 50 yet expand to 2**24 leaves (100,663,294
    nodes); a 44-alias chain like this one held `fluid validate` for over 90 s."""
    doc = _doubling_chain(24)
    assert doc.count("*") <= MAX_YAML_ALIASES
    with pytest.raises(UnsafeYamlError, match="expand"):
        load_yaml_safe(doc)


def test_recursive_alias_is_left_to_its_consumers() -> None:
    """The expansion walk counts an alias inside its own anchor once and ends.
    The document still loads as the cycle it is: the contract API refuses it
    with its documented ``contract_load_failed``."""
    data = load_yaml_safe("a: &a [x, *a]")
    assert data["a"][1] is data["a"]


def test_recursive_alias_does_not_hide_an_expansion() -> None:
    doc = _doubling_chain(24) + "\nloop: &loop [*l24, *loop]"
    with pytest.raises(UnsafeYamlError, match="expand"):
        load_yaml_safe(doc)


def test_budget_counts_what_aliases_add_not_document_size() -> None:
    """One alias sends this 800-node document through the expansion walk; it
    adds one node, so it loads under a budget of 50."""
    doc = "anchor: &a x\nref: *a\n" + "\n".join(f"k{i}: [a, b]" for i in range(200))
    assert load_yaml_safe(doc, max_alias_expansion=50)["ref"] == "x"


def test_ratio_cap_refuses_a_chain_under_the_node_budget() -> None:
    """13 levels add 49,120 nodes, inside the 100,000 default, but grow a 30-node
    document more than 1,600-fold, so the ratio rule refuses it on its own."""
    try:
        load_yaml_safe(_doubling_chain(13))
    except UnsafeYamlError as refused:
        assert "from 30 to 49150 nodes" in str(refused)
    else:
        pytest.fail("a 1,638-fold expansion loaded")


@pytest.mark.parametrize("refs, refused", [(39, False), (45, True)])
def test_default_expansion_cap(refs: int, refused: bool) -> None:
    """A 2,501-node block aliased 39 times adds 97,539 nodes; 45 times adds
    112,545, over the 100,000 default. Neither trips the ratio rule."""
    block = "{" + ", ".join(f"f{i}: v" for i in range(1250)) + "}"
    doc = f"base: &b {block}\n" + "\n".join(f"r{i}: *b" for i in range(refs))
    if refused:
        with pytest.raises(UnsafeYamlError, match="expand"):
            load_yaml_safe(doc)
    else:
        assert len(load_yaml_safe(doc)) == refs + 1


@pytest.mark.parametrize(
    "tag", ["!!python/object/apply:os.getcwd []", "!!python/name:os.getcwd ''"]
)
def test_alias_path_constructs_safe_tags_only(tag: str) -> None:
    """With an alias the document is composed and constructed by hand; that
    path must refuse Python object tags exactly as ``yaml.safe_load`` does."""
    with pytest.raises(yaml.YAMLError):
        load_yaml_safe(f"a: &x 1\nb: *x\nc: {tag}")


def test_stream_is_read_only_up_to_the_cap() -> None:
    """A stream is refused after one unit past the cap, not read whole."""

    class _Stream:
        def __init__(self) -> None:
            self.sizes: list = []

        def read(self, size: int = -1) -> str:
            self.sizes.append(size)
            return "x" * (size if size > 0 else 10_000_000)

    stream = _Stream()
    with pytest.raises(UnsafeYamlError, match="safety cap"):
        load_yaml_safe(stream, max_bytes=1_000)
    assert stream.sizes == [1_001]


def test_short_reads_are_read_to_the_end() -> None:
    """A raw stream may return fewer units than asked before its end; the
    bounded read keeps reading instead of parsing the first chunk."""

    class _Trickle(io.RawIOBase):
        def __init__(self, data: bytes) -> None:
            self.data = data

        def readable(self) -> bool:
            return True

        def read(self, size: int = -1) -> bytes:
            chunk, self.data = self.data[:7], self.data[7:]
            return chunk

    assert load_yaml_safe(_Trickle(b"name: a-long-enough-value\nid: x\n")) == {
        "name": "a-long-enough-value",
        "id": "x",
    }
    with pytest.raises(UnsafeYamlError, match="safety cap"):
        load_yaml_safe(_Trickle(b"k: " + b"v" * 100), max_bytes=50)


@pytest.mark.parametrize("as_bytes", [False, True], ids=["str", "bytes"])
def test_size_cap_counts_utf8_bytes(as_bytes: bool) -> None:
    """400 three-byte characters are 1,203 bytes: over a 1,000-byte cap
    whether they arrive as text or as bytes."""
    doc = "k: " + "\u20ac" * 400
    with pytest.raises(UnsafeYamlError, match="1000-byte"):
        load_yaml_safe(doc.encode("utf-8") if as_bytes else doc, max_bytes=1_000)
    assert load_yaml_safe("k: " + "\u20ac" * 300, max_bytes=1_000) == {"k": "\u20ac" * 300}


def test_depth_cap_boundary() -> None:
    """A document nested to the cap loads; one level more is refused, not
    left to PyYAML's ``RecursionError``, and so is one 20,000 levels deep,
    which PyYAML's scanner took tens of seconds to read to the end.
    ``a: [[1]]`` is three levels."""
    assert load_yaml_safe("[" * 128 + "]" * 128) is not None
    for depth in (129, 20_000):
        with pytest.raises(UnsafeYamlError, match="more than 128 levels"):
            load_yaml_safe("[" * depth + "]" * depth)
    assert load_yaml_safe("a: [[1]]", max_depth=3) == {"a": [[1]]}
    with pytest.raises(UnsafeYamlError, match="more than 2 levels"):
        load_yaml_safe("a: [[1]]", max_depth=2)


def test_aliases_repeating_a_long_string_are_refused() -> None:
    """Twenty aliases add few nodes but repeat a 1,000,000-character string
    twenty times; the node budget alone let it through."""
    big = "x" * 1_000_000
    doc = f"s: &s {big}\nl1: &l1 [*s, *s, *s, *s]\nl2: &l2 [*l1, *l1, *l1, *l1]\n"
    with pytest.raises(UnsafeYamlError, match="repeat 20000000 characters"):
        load_yaml_safe(doc)


def test_character_budget_boundary() -> None:
    """Two aliases to a ten-character string add 20 characters: allowed at
    20, not at 19."""
    doc = "a: &a abcdefghij\nb: *a\nc: *a\n"
    assert load_yaml_safe(doc, max_alias_expansion_chars=20)["c"] == "abcdefghij"
    with pytest.raises(UnsafeYamlError, match="repeat 20 characters"):
        load_yaml_safe(doc, max_alias_expansion_chars=19)


def test_reusing_a_block_is_allowed() -> None:
    """Ordinary DRY reuse of one anchored block stays well inside the budget."""
    block = "{" + ", ".join(f"f{i}: v{i}" for i in range(100)) + "}"
    refs = "\n".join(f"r{i}: *b" for i in range(40))
    data = load_yaml_safe(f"base: &b {block}\n{refs}")
    assert data["r39"] == data["base"]


def test_expansion_budget_boundary() -> None:
    """Five aliases to a ten-item list add 55 nodes: allowed at 55, not at 54."""
    doc = "base: &b [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]\n" + "\n".join(f"r{i}: *b" for i in range(5))
    assert load_yaml_safe(doc, max_alias_expansion=55)["r4"] == list(range(1, 11))
    with pytest.raises(UnsafeYamlError):
        load_yaml_safe(doc, max_alias_expansion=54)


def test_odcs_reader_applies_the_caps(tmp_path: Path) -> None:
    """ODCS/ODPS files come from other teams and catalogs; the reader the
    Bitol import, the contractId resolver and ``--seed-from`` share used a
    plain ``yaml.safe_load``."""
    from fluid_build.providers.odcs.io import read_input

    path = tmp_path / "bomb.odcs.yaml"
    path.write_text(
        "apiVersion: v3.1.0\nkind: DataContract\n" + _doubling_chain(18), encoding="utf-8"
    )
    with pytest.raises(UnsafeYamlError):
        read_input(path)


def test_callers_report_a_refused_file_as_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Callers that caught ``yaml.YAMLError`` alone crashed with
    ``UnsafeYamlError``; the expansion budget refuses more inputs than the
    alias count did, so each must report the file as it reports bad YAML."""
    import logging
    import sys
    import types

    from fluid_build.forge.core import artifact_fanout, validators
    from fluid_build.forge.federation import load_federation_manifest

    bomb = _doubling_chain(13)
    contract = tmp_path / "contract.fluid.yaml"
    contract.write_text(bomb, encoding="utf-8")
    assert artifact_fanout._contract_is_reference_only(contract) is False
    assert artifact_fanout._load_schedule_contract(contract, None, logging.getLogger()) is None
    # Every emitter loads through _load_contract; `fluid generate artifacts`
    # reports a FanoutError and nothing else.
    with pytest.raises(artifact_fanout.FanoutError, match="did not parse"):
        artifact_fanout._load_contract(contract)

    manifest = tmp_path / "federation" / "upstreams.yaml"
    manifest.parent.mkdir()
    manifest.write_text(bomb, encoding="utf-8")
    assert load_federation_manifest(tmp_path).workspaces == []

    # The parse runs before the validator library is used.
    monkeypatch.setitem(sys.modules, "openapi_spec_validator", types.ModuleType("stub"))
    monkeypatch.setattr(validators, "_openapi_validator_available", lambda: True)
    issues = validators.validate_openapi("api.yaml", bomb.encode(), strict=True)
    assert [issue.code for issue in issues] == ["OAS-PARSE"]


def test_a_loader_subclass_builds_the_value_with_or_without_aliases() -> None:
    class Upper(SafeLoader):
        pass

    Upper.add_constructor(
        "tag:yaml.org,2002:str", lambda loader, node: loader.construct_scalar(node).upper()
    )
    assert load_yaml_safe("a: x", loader=Upper) == {"A": "X"}
    assert load_yaml_safe("a: &v x\nb: *v", loader=Upper) == {"A": "X", "B": "X"}
    assert load_yaml_safe("a: x") == {"a": "x"}  # the default loader is the safe one


# ── unique_keys: the strict mode the contract composition reads with (SG-18) ──


def test_a_duplicate_key_keeps_the_last_value_by_default() -> None:
    """Every reader but the composition keeps PyYAML's last-wins, unchanged."""
    assert load_yaml_safe("a: 1\na: 2\n") == {"a": 2}
    assert load_yaml_safe("x: &x 1\na: *x\na: 2\n") == {"x": 1, "a": 2}


@pytest.mark.parametrize(
    ("text", "line", "key", "first"),
    [
        ("a: 1\nb: 2\na: 3\n", 3, "a", 1),
        ("x:\n  y: 1\n  z:\n    k: 1\n    k: 2\n", 5, "k", 4),
        ("- {a: 1, a: 2}\n", 1, "a", 1),
        ("x:\n  $ref: ./a.yaml\n  $ref: ./b.yaml\n", 3, "$ref", 2),
        ("a: &x {k: 1}\nb: *x\nb: 2\n", 3, "b", 2),
        ("1: one\n1: uno\n", 2, "1", 1),
    ],
    ids=["top-level", "nested", "flow", "two-refs", "with-aliases", "int-key"],
)
def test_unique_keys_refuses_a_key_written_twice_naming_both_lines(
    text: str, line: int, key: str, first: int
) -> None:
    """The line of each occurrence: the second, where the error points, and the first,
    the one to compare it with, even when both are spelled the same."""
    with pytest.raises(DuplicateKeyError) as info:
        load_yaml_safe(text, unique_keys=True, name="frag.yaml")

    assert str(info.value) == (
        f"frag.yaml:{line}: duplicate key {key!r} (first at line {first}; YAML 1.2 requires "
        "unique keys); remove one of them"
    )
    assert (info.value.key, info.value.line, info.value.name) == (key, line, "frag.yaml")
    assert info.value.first == (key, first)
    assert isinstance(info.value, UnsafeYamlError), "a refused input, as the caps are"


def test_unique_keys_compares_keys_as_constructed() -> None:
    """YAML 1.1 reads ``on`` and ``yes`` as the one key ``True``: a dict keeps one."""
    with pytest.raises(DuplicateKeyError) as info:
        load_yaml_safe("on: 1\nyes: 2\n", unique_keys=True)

    assert str(info.value) == (
        "line 2: duplicate key 'yes' (the same key as 'on' at line 1; YAML 1.2 requires "
        "unique keys); remove one of them"
    )


@pytest.mark.parametrize(
    "text",
    [
        "{=: 1}\n",
        "=: 1\na: 2\n",
        "ops:\n  =: eq\n  '!=': ne\n",
        "base: &b {=: 1}\nuse: {<<: *b, =: 2}\n",
        "? !!value =\n: 1\n",
    ],
    ids=["flow", "block", "nested", "merged-then-overridden", "explicit-tag"],
)
def test_unique_keys_reads_a_plain_equals_key_as_stock_pyyaml_does(text: str) -> None:
    """YAML 1.1 tags a plain ``=`` key ``tag:yaml.org,2002:value``, and PyYAML's
    ``flatten_mapping`` makes it the string ``"="``. The duplicate check runs before that,
    so it must read the key as it becomes: SafeLoader has no constructor for the tag, and
    constructing it refused every file holding ``{=: 1}``, which ``yaml.safe_load`` reads."""
    assert load_yaml_safe(text, unique_keys=True) == yaml.safe_load(text)


@pytest.mark.parametrize("text", ['=: 1\n"=": 2\n', "'=': 1\n=: 2\n", "{=: 1, =: 2}\n"])
def test_unique_keys_refuses_a_plain_equals_key_beside_the_same_key(text: str) -> None:
    """A plain ``=`` is the key ``"="``: written beside a quoted one, a dict keeps one."""
    assert len(yaml.safe_load(text)) == 1, "stock PyYAML drops one of the two"

    with pytest.raises(DuplicateKeyError) as info:
        load_yaml_safe(text, unique_keys=True, name="f")

    assert (info.value.key, info.value.line) == ("=", text.count("\n"))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("d: &d {a: 1, b: 2}\nitem:\n  <<: *d\n  b: 3\n", {"a": 1, "b": 3}),
        ("d: &d {a: 1}\nitem:\n  b: 3\n  <<: *d\n", {"a": 1, "b": 3}),
        ("d: &d {a: 1}\ne: &e {a: 2}\nitem:\n  <<: [*d, *e]\n", {"a": 1}),
    ],
    ids=["override", "merge-last", "merge-list"],
)
def test_unique_keys_lets_a_mapping_override_what_a_merge_brings_in(
    text: str, expected: object
) -> None:
    assert load_yaml_safe(text, unique_keys=True)["item"] == expected


def test_unique_keys_reads_a_merge_source_written_inline_and_used_again() -> None:
    """A mapping merged into another is flattened there first, in place: checked in
    ``construct_mapping`` (the usual PyYAML #165 hook), ``*mid`` would be refused for
    the merged ``a`` beside its own."""
    text = "base: &base {a: 1}\ntop:\n  <<: &mid\n    <<: *base\n    a: 2\n  b: 3\nother: *mid\n"

    assert load_yaml_safe(text, unique_keys=True) == {
        "base": {"a": 1},
        "top": {"a": 2, "b": 3},
        "other": {"a": 2},
    }


def test_unique_keys_refuses_a_second_merge_key_and_reads_one_list_of_merges() -> None:
    """A ``<<`` is a merge directive, not a data key, so the duplicate check passes it by; a
    second one in a mapping is refused by the merge rules (PyYAML 6.0.3 merges both, 6.0.5
    only the last). One list of mappings merges several, and the duplicate check still runs
    on the keys the mapping writes."""
    defaults = "a: &a {x: 1, k: from-a}\nb: &b {y: 2, k: from-b}\n"

    with pytest.raises(yaml.constructor.ConstructorError) as refused:
        load_yaml_safe(defaults + "m:\n  <<: *a\n  <<: *b\n  z: 3\n", unique_keys=True)
    assert str(refused.value.problem).startswith("found a second merge key")
    assert refused.value.problem_mark is not None and refused.value.problem_mark.line == 4

    merged = load_yaml_safe(defaults + "m:\n  <<: [*b, *a]\n  z: 3\n", unique_keys=True)
    assert merged["m"] == {"x": 1, "y": 2, "k": "from-b", "z": 3}

    explicit = load_yaml_safe(defaults + "m:\n  <<: [*a, *b]\n  k: own\n", unique_keys=True)
    assert explicit["m"] == {"x": 1, "y": 2, "k": "own"}, "a key the mapping writes wins"

    with pytest.raises(DuplicateKeyError) as info:
        load_yaml_safe(
            defaults + "m:\n  <<: [*a, *b]\n  z: 3\n  z: 4\n", unique_keys=True, name="f"
        )
    assert str(info.value) == (
        "f:6: duplicate key 'z' (first at line 5; YAML 1.2 requires unique keys); remove one "
        "of them"
    ), "a data key written twice beside a merge is still refused"


# ── merge keys and base60 ints: one reading on every PyYAML 6.0 release, or a refusal ──


@pytest.fixture(params=sorted(RELEASES))
def pyyaml(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """The installed PyYAML, and the installed one with 6.0.4's or 6.0.5's merge copy in."""
    RELEASES[request.param](monkeypatch)
    return str(request.param)


_DEFAULTS = "a: &a {x: 1, kind: from-a}\nb: &b {y: 2, kind: from-b}\n"

_READERS = ["load_yaml_safe", "unique_keys", "subclass", "plain-subclass", "SafeLoader", "C"]


def _read(how: str, text: str) -> object:
    if how == "load_yaml_safe":
        return load_yaml_safe(text)
    if how == "unique_keys":
        return load_yaml_safe(text, unique_keys=True)
    if how == "subclass":

        class Own(SafeLoader):
            pass

        return load_yaml_safe(text, loader=Own)
    if how == "plain-subclass":

        class Plain(yaml.SafeLoader):
            pass

        return load_yaml_safe(text, loader=Plain)  # given the rules on the way in
    if how == "SafeLoader":
        return yaml.load(text, Loader=SafeLoader)
    if CSafeLoader is None:
        pytest.skip("PyYAML is built without libyaml")
    return yaml.load(text, Loader=CSafeLoader)


@pytest.mark.parametrize("how", _READERS)
def test_a_merge_reads_as_pyyaml_6_0_3_reads_it_whichever_release_is_installed(
    pyyaml: str, how: str
) -> None:
    """The first mapping of a list wins (6.0.4 lets the last win for a key longer than one
    character), the mapping's own keys win over every merge, and a merge of a mapping that
    merges another brings both."""
    text = _DEFAULTS + (
        "listed:\n  <<: [*b, *a]\n"
        "own:\n  <<: [*a, *b]\n  kind: mine\n"
        "c: &c {<<: *a, z: 3}\n"
        "chained:\n  <<: *c\n  y: 9\n"
    )
    loaded = _read(how, text)
    assert isinstance(loaded, dict)
    assert loaded["listed"] == {"x": 1, "y": 2, "kind": "from-b"}
    assert loaded["own"] == {"x": 1, "y": 2, "kind": "mine"}
    assert loaded["chained"] == {"x": 1, "kind": "from-a", "z": 3, "y": 9}


_READ_DIFFERENTLY = {
    "two merge keys": ("m:\n  <<: *a\n  <<: *b\n", "found a second merge key"),
    "a merge key written out": ("m: {<<: *a, !!merge other: *b}\n", "found a second merge key"),
    "one mapping listed twice": ("m: {<<: [*a, *b, *a]}\n", "this merge brings twice"),
    "a mapping and one that merges it": (
        "c: &c {<<: *a, z: 3}\nm: {<<: [*a, *c]}\n",
        "this merge brings twice",
    ),
    "a mapping and an inline merge of it": ("m: {<<: [*a, {<<: *a}]}\n", "this merge brings twice"),
    "a merge key that is not a scalar": ("m:\n  ? !!merge [x]\n  : *a\n", "not a scalar"),
}


@pytest.mark.parametrize("shape", sorted(_READ_DIFFERENTLY))
@pytest.mark.parametrize("how", _READERS)
def test_yaml_that_pyyaml_releases_read_differently_is_refused(
    pyyaml: str, how: str, shape: str
) -> None:
    """PyYAML 6.0.3 merges every ``<<`` of a mapping and 6.0.5 only the last one, and a mapping
    a merge brings twice takes another place in each. A reader on one release could then be
    given another tree than a reader on the other, so every forge loader refuses those shapes
    on every release, naming the fix."""
    text, problem = _READ_DIFFERENTLY[shape]
    with pytest.raises(yaml.constructor.ConstructorError) as refused:
        _read(how, _DEFAULTS + text)
    assert problem in str(refused.value.problem)
    assert str(refused.value.problem).endswith("<<: [*b, *a]")


def test_the_rewrite_the_refusal_suggests_reads_as_6_0_3_read_the_two_lines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``<<: *a`` then ``<<: *b`` let the later merge win a key both bring, on 6.0.3; in a list
    the first mapping wins, so the refusal suggests ``<<: [*b, *a]``, which builds 6.0.3's tree
    for the two lines, key order included, on every release."""
    two_lines = _DEFAULTS + "m:\n  <<: *a\n  <<: *b\n  z: 3\n"
    rewrite = _DEFAULTS + "m:\n  <<: [*b, *a]\n  z: 3\n"
    with pytest.raises(yaml.constructor.ConstructorError) as refused:
        load_yaml_safe(two_lines)
    assert "<<: *a then <<: *b becomes <<: [*b, *a]" in str(refused.value.problem)
    ours = load_yaml_safe(rewrite)
    monkeypatch.setattr(yaml.constructor.SafeConstructor, "flatten_mapping", flatten_mapping_6_0_3)
    as_6_0_3_read_it = yaml.load(two_lines, Loader=yaml.SafeLoader)
    assert ours == as_6_0_3_read_it
    assert list(ours["m"].items()) == list(as_6_0_3_read_it["m"].items())
    assert ours["m"]["kind"] == "from-b"


def test_the_simulated_pyyaml_6_0_5_merges_only_the_last_merge_key_of_a_mapping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Keeps the simulation honest: with its merge copy swapped in, yaml.safe_load drops the
    # earlier ``<<`` of a mapping, as yaml/pyyaml#1018 does.
    RELEASES["pyyaml-6.0.5-merge-copy"](monkeypatch)
    assert yaml.safe_load(_DEFAULTS + "m:\n  <<: *a\n  <<: *b\n")["m"] == {
        "y": 2,
        "kind": "from-b",
    }


def test_load_yaml_safe_gives_any_safe_loader_the_rules_and_refuses_any_other() -> None:
    class Upper(yaml.SafeLoader):
        pass

    Upper.add_constructor(
        "tag:yaml.org,2002:str", lambda loader, node: loader.construct_scalar(node).upper()
    )
    assert load_yaml_safe("a: x", loader=Upper) == {"A": "X"}  # its own constructors stay
    with pytest.raises(yaml.constructor.ConstructorError, match="second merge key"):
        load_yaml_safe(_DEFAULTS + "m:\n  <<: *a\n  <<: *b\n", loader=Upper)
    for unsafe in (yaml.FullLoader, yaml.UnsafeLoader, yaml.Loader, yaml.BaseLoader):
        with pytest.raises(TypeError, match="yaml.SafeLoader, yaml.CSafeLoader or a subclass"):
            load_yaml_safe("a: 1", loader=unsafe)


def test_with_forge_rules_is_made_once_and_keeps_what_a_subclass_adds() -> None:
    from fluid_build.util.safe_yaml import with_forge_rules

    assert with_forge_rules(yaml.SafeLoader) is SafeLoader
    assert with_forge_rules(SafeLoader) is SafeLoader
    if CSafeLoader is not None:
        assert with_forge_rules(yaml.CSafeLoader) is CSafeLoader

    flattened = []

    class Counting(yaml.SafeLoader):
        def flatten_mapping(self, node: yaml.MappingNode) -> None:
            flattened.append(node)
            super().flatten_mapping(node)

    ruled = with_forge_rules(Counting)
    assert with_forge_rules(Counting) is ruled
    assert yaml.load(_DEFAULTS + "m: {<<: [*b, *a]}\n", Loader=ruled)["m"]["kind"] == "from-b"
    assert flattened, "the subclass's own flatten_mapping runs, and reaches the rules"
    with pytest.raises(yaml.constructor.ConstructorError, match="second merge key"):
        yaml.load(_DEFAULTS + "m:\n  <<: *a\n  <<: *b\n", Loader=ruled)


def test_the_libyaml_loader_with_the_rules_builds_the_pure_loaders_tree() -> None:
    from fluid_build.util.safe_yaml import with_forge_rules

    if not hasattr(yaml, "CSafeLoader"):
        pytest.skip("PyYAML is built without libyaml")
    c_loader = with_forge_rules(yaml.CSafeLoader)
    ref = (
        "defaults: &d {binding: {platform: local}}\n"
        "exposes:\n  - <<: *d\n    id: x\n    schema: {$ref: ./schema.yaml}\n"
    )
    assert yaml.load(ref, Loader=c_loader) == yaml.load(ref, Loader=SafeLoader)
    two = _DEFAULTS + "exposes:\n  - <<: *a\n    <<: *b\n"
    for loader in (c_loader, SafeLoader):
        with pytest.raises(yaml.constructor.ConstructorError, match="second merge key"):
            yaml.load(two, Loader=loader)


def _merge_document(rng: random.Random) -> str:
    """A random document of anchored mappings that merge earlier ones, through one alias, a
    list of aliases or an inline mapping, and a ``top`` that does too."""
    keys = ["a", "k", "kind", "timeout", "name", "x", "1", "yes", "on"]

    def mapping(depth: int, anchors: List[str]) -> str:
        parts: List[str] = []
        written: set = set()
        for _ in range(rng.randint(0, 4)):
            roll = rng.random()
            if roll < 0.35 and anchors:
                if rng.random() < 0.5:
                    parts.append("<<: *" + rng.choice(anchors))
                else:
                    named = ", ".join("*" + rng.choice(anchors) for _ in range(rng.randint(1, 3)))
                    parts.append(f"<<: [{named}]")
            elif roll < 0.45 and depth < 3:
                parts.append("<<: " + mapping(depth + 1, anchors))
            else:
                key = rng.choice(keys)
                if key not in written:  # a key written twice is another refusal
                    written.add(key)
                    parts.append(f"{key}: {rng.randint(0, 9)}")
        return "{" + ", ".join(parts) + "}"

    anchors: List[str] = []
    lines = []
    for index in range(rng.randint(1, 5)):
        lines.append(f"m{index}: &m{index} " + mapping(0, list(anchors)))
        anchors.append(f"m{index}")
    lines.append("top: " + mapping(0, anchors))
    return "\n".join(lines) + "\n"


@pytest.mark.parametrize("seed", [1, 2, 3, 4])
def test_every_merge_document_forge_accepts_reads_as_plain_pyyaml_reads_it(seed: int) -> None:
    """20,000 random merge documents, 5,000 a seed: each one forge accepts builds the tree that
    plain ``yaml.SafeLoader`` builds, key order included, on PyYAML 6.0.3 and on 6.0.5. So a
    reader that parses with plain PyYAML and one that parses with forge cannot be given two
    trees. 6.0.4, which reads a merge list differently, is excluded from the install."""
    if yaml.__version__ == "6.0.4":
        pytest.skip("PyYAML 6.0.4 reads a merge list differently; the package excludes it")
    rng = random.Random(seed)
    accepted = 0
    for _ in range(5000):
        text = _merge_document(rng)
        try:
            ours = repr(yaml.load(text, Loader=SafeLoader))
        except yaml.constructor.ConstructorError as refused:
            assert "<<: [*b, *a]" in str(refused.problem), text
            continue
        accepted += 1
        assert ours == repr(yaml.load(text, Loader=yaml.SafeLoader)), text
    assert accepted > 1000  # the generator still makes documents forge reads


def _base60(places: int, sign: str = "") -> str:
    return sign + ":".join(["59"] * places)


@pytest.mark.parametrize("uncapped", [False, True], ids=["installed", "pyyaml-6.0.3-base60"])
def test_a_base60_int_of_more_than_1000_places_is_refused_on_every_release(
    monkeypatch: pytest.MonkeyPatch, uncapped: bool
) -> None:
    """PyYAML 6.0.5 refuses a base60 int of more than 1000 places (yaml/pyyaml#1036); forge's
    loaders refuse it, with the same message, whichever release is installed."""
    if uncapped:
        with_uncapped_base60(monkeypatch)
        assert yaml.safe_load("v: " + _base60(1001))["v"] > 0  # the simulation builds it
    assert MAX_YAML_BASE60_PLACES == 1000
    places = sum(59 * 60**place for place in range(1000))
    assert load_yaml_safe("v: " + _base60(1000)) == {"v": places}
    assert load_yaml_safe("v: " + _base60(1000, "-")) == {"v": -places}
    assert load_yaml_safe("v: 1:30\nw: -1_0:0\nx: 0x1F\ny: 017") == {
        "v": 90,
        "w": -600,
        "x": 31,
        "y": 15,
    }
    for text in ("v: " + _base60(1001), "v: " + _base60(1001, "+"), "[" + _base60(5000) + "]"):
        with pytest.raises(yaml.constructor.ConstructorError) as refused:
            load_yaml_safe(text)
        assert str(refused.value).startswith("while constructing a sexagesimal int\n")
        assert str(refused.value).endswith("exceeded maximum (1000) places")
        with pytest.raises(yaml.constructor.ConstructorError, match="exceeded maximum"):
            load_yaml_safe(text, unique_keys=True)


def test_a_long_base60_int_is_refused_before_it_is_built(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each place multiplies a growing int by 60: a million places would take minutes to build
    on PyYAML 6.0.4 and earlier. The places are counted first, so the code that builds the int is
    never called, whichever PyYAML is installed: the call is replaced here for all of them."""

    def refuse_to_build(self: object, node: yaml.ScalarNode) -> object:
        # The call that multiplies a growing int by 60, once for each place. Raising here ends a
        # run that reaches it at once, where building a million places would take minutes.
        raise AssertionError("a base60 int past the cap was handed to the code that builds it")

    monkeypatch.setattr(yaml.constructor.SafeConstructor, "construct_yaml_int", refuse_to_build)
    node = yaml.ScalarNode("tag:yaml.org,2002:int", _base60(1_000_000))
    loader = SafeLoader("")
    try:
        with pytest.raises(yaml.constructor.ConstructorError, match=r"maximum \(1000\) places"):
            loader.construct_object(node)
    finally:
        loader.dispose()


def test_load_json_unique_refuses_a_name_written_twice() -> None:
    assert load_json_unique('{"a": [{"b": 1}], "c": null}') == {"a": [{"b": 1}], "c": None}
    with pytest.raises(DuplicateKeyError) as info:
        load_json_unique('{"a": {"k": 1, "k": 2}}', name="f.json")

    assert str(info.value) == (
        "f.json: duplicate key 'k' (RFC 8259 section 4: the names within an object SHOULD be "
        "unique, and what a reader does with a repeated one is unpredictable, so it is "
        "refused; JSON parsing gives no line); remove one of them"
    )
    assert (info.value.line, info.value.first) == (None, None), "json.loads reports no line"


@pytest.mark.parametrize("read", ["yaml", "json"])
def test_a_duplicate_key_is_quoted_as_an_excerpt_however_long(read: str) -> None:
    """A 1.5 MB key written twice made a 1.5 MB message, printed by every command that
    reads the file; the message quotes 200 characters of it and names how many more."""
    key = "k" * 100_000
    with pytest.raises(DuplicateKeyError) as info:
        if read == "yaml":
            # An explicit key: YAML caps an implicit one at 1,024 characters.
            load_yaml_safe(f"? {key}\n: 1\n? {key}\n: 2\n", unique_keys=True, name="f.yaml")
        else:
            load_json_unique(f'{{"{key}": 1, "{key}": 2}}', name="f.json")

    message = str(info.value)
    assert len(message) < 600, f"a {len(message):,}-character message"
    assert f"duplicate key '{'k' * 199}... (99,802 more characters) (" in message
    assert info.value.key == key, "the error keeps the key itself"


def test_the_first_spelling_of_a_key_is_quoted_as_an_excerpt_too() -> None:
    """``1.000...0`` and ``1.0`` are one float key, so the first spelling is quoted with
    the second: cut as well, however long it is."""
    first = "1." + "0" * 100_000
    with pytest.raises(DuplicateKeyError) as info:
        load_yaml_safe(f"? {first}\n: a\n1.0: b\n", unique_keys=True)

    message = str(info.value)
    assert len(message) < 600, f"a {len(message):,}-character message"
    assert f"line 3: duplicate key '1.0' (the same key as '{first[:199]}... (" in message
    assert info.value.first == (first, 1)


@pytest.mark.parametrize("read", ["yaml", "json"])
def test_a_duplicate_key_error_keeps_its_fields_when_pickled_or_copied(read: str) -> None:
    """A service hands errors across processes (``multiprocessing``, a task queue) and
    copies them: rebuilt from ``args``, the message, the error lost its key and place."""
    with pytest.raises(DuplicateKeyError) as info:
        if read == "yaml":
            load_yaml_safe("on: 1\nb: 2\nyes: 3\n", unique_keys=True, name="f.yaml")
        else:
            load_json_unique('{"k": 1, "k": 2}', name="f.json")
    error = info.value
    error.reported_by = "the caller"  # type: ignore[attr-defined]

    for twin in (
        pickle.loads(pickle.dumps(error)),
        copy.copy(error),
        copy.deepcopy(error),
    ):
        assert type(twin) is DuplicateKeyError
        assert str(twin) == str(error)
        assert (twin.key, twin.name, twin.line, twin.first, twin.json_object) == (
            error.key,
            error.name,
            error.line,
            error.first,
            error.json_object,
        )
        assert twin.reported_by == "the caller", "state a caller adds is kept too"


# ── a parse error quotes no credential ─────────────────────────────────────


_PW = "Zq7wvNk3pLm9"  # pragma: allowlist secret
_URL = "postgresql://gym:" + _PW + "@db.gym.example/members"


def _error(text: str) -> str:
    with pytest.raises(yaml.MarkedYAMLError) as info:
        load_yaml_safe(text, unique_keys=True)
    return str(info.value)


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(f"name: x\ndescription: {_URL}: [unclosed\n", id="long-line-cut-mid-url"),
        pytest.param(f"a: {_URL}: [x\n", id="short-line"),
        pytest.param(f"padding: {'y' * 200}\ndescription: {_URL}: [z\n", id="second-line"),
        pytest.param(f"# {_URL}\nkey: [unclosed\nother: 1\n", id="secret-on-another-line"),
    ],
)
def test_a_parse_error_quotes_no_part_of_a_url_password(text: str) -> None:
    message = _error(text)
    assert _PW not in message and _PW[4:] not in message
    assert "line " in message and "column " in message


def test_the_line_that_holds_the_password_is_shown_masked() -> None:
    message = _error(f"name: x\ndescription: {_URL}: [unclosed\n")
    assert "description: postgresql://gym:***REDACTED***@db.gym.example/members" in message


def test_a_line_that_holds_nothing_to_mask_is_not_quoted_from_a_secret_document() -> None:
    """It could be the middle of a secret that spans lines, so only its place is given."""
    message = _error(f"url: {_URL}\nkey: [unclosed\nother: 1\n")
    assert "[unclosed" not in message and "line " in message


def test_a_document_with_no_credential_keeps_pyyaml_s_own_message() -> None:
    text = "name: Gym members\ndescription: a long free text line: [unclosed\n"
    with pytest.raises(yaml.MarkedYAMLError) as plain:
        yaml.safe_load(text)
    assert _error(text) == str(plain.value)


@pytest.mark.parametrize("read", ["yaml", "json"])
def test_a_duplicate_key_that_is_a_url_is_masked_before_it_is_cut(read: str) -> None:
    """A long password would be cut before its "@", where nothing can recognize it."""
    password = _PW * 30
    key = "postgresql://gym:" + password + "@db.gym.example/x"
    with pytest.raises(DuplicateKeyError) as info:
        if read == "yaml":
            load_yaml_safe(f"{key}: 1\n{key}: 2\n", unique_keys=True, name="c.yaml")
        else:
            load_json_unique(f'{{"{key}": 1, "{key}": 2}}', name="c.json")
    message = str(info.value)
    assert _PW not in message and "***REDACTED***" in message
