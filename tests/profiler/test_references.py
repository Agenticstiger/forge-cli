# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Tables released whole: which a profile publishes, how the rows are written, what it refuses.

The records are a library's branches. A branch table is published whole only where the contract
marks it public, a counted relationship reaches it, it is small, every column is unlabelled and
its key is unique and never null.
"""

from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any, Dict, Tuple

import pytest

from fluid_build.profiler import history, references, runner
from fluid_build.profiler._stats import Request, RequestColumn, RequestTable, load_backend
from fluid_build.profiler.runner import ExposeSource, profile_exposes
from tests.profiler import _library as library

pytestmark = pytest.mark.unit

pytest.importorskip("flux_stats.profile")
from flux_stats.profile import load_profile_text  # noqa: E402

BRANCHES = library.keys(12)
MEMBERS = library.spread(BRANCHES, [20] * 12)


def _run(
    tmp_path: Path, built: Dict[str, Any], branch_rows: Any = None, members: Any = None
) -> Any:
    return library.profile(
        tmp_path,
        built,
        library.branches(BRANCHES) if branch_rows is None else branch_rows,
        library.cards(MEMBERS if members is None else members),
    )


def _notes(result: Any) -> Dict[str, str]:
    return dict(result.not_measured)


# -- the gate ------------------------------------------------------------------------------------


def _many(count: int) -> Dict[str, Any]:
    return {"branch_rows": library.branches(library.keys(count))}


def _cases() -> Dict[str, Dict[str, Any]]:
    """Each case: the arguments of the contract and the rows, and whether the branch is published."""
    cases: Dict[str, Dict[str, Any]] = {
        "public": {"expect": True},
        "internal": {"contract": {"classification": "Internal"}, "expect": False},
        "confidential": {"contract": {"classification": "Confidential"}, "expect": False},
        "restricted": {"contract": {"classification": "Restricted"}, "expect": False},
        "lower case": {"contract": {"classification": "public"}, "expect": False},
        "no label": {"contract": {"classification": None}, "expect": False},
        "contract level only": {
            "contract": {"classification": None, "metadata": {"classification": "public"}},
            "expect": False,
        },
        "contract level beside another": {
            "contract": {"classification": "Internal", "metadata": {"classification": "public"}},
            "expect": False,
        },
        "not referenced": {"contract": {"related": False}, "expect": False},
        "versioned": {
            "contract": {"versioned": True},
            "branch_rows": [
                {**row, "valid_from": "2020-01-01", "valid_to": None}
                for row in library.branches(BRANCHES)
            ],
            "expect": False,
        },
        "64 rows": {
            **_many(64),
            "members": library.spread(library.keys(64), [1] * 64),
            "expect": True,
        },
        "65 rows": {
            **_many(65),
            "members": library.spread(library.keys(65), [1] * 65),
            "expect": False,
        },
        "duplicate key": {
            "branch_rows": library.branches(BRANCHES) + [{"branch_id": BRANCHES[0], "city": "x"}],
            "expect": False,
        },
        "null key": {
            "branch_rows": library.branches(BRANCHES) + [{"branch_id": None, "city": "x"}],
            "expect": False,
        },
        "float column": {
            "contract": {"branch_columns": [{"name": "area", "type": "float"}]},
            "branch_rows": [{**row, "area": "1.5"} for row in library.branches(BRANCHES)],
            "expect": False,
        },
        "composite key": {
            "contract": {"composite": True},
            "branch_rows": [{**row, "region": "north"} for row in library.branches(BRANCHES)],
            "composite": True,
            "expect": False,
        },
        "restricted column": {
            "contract": {
                "policy": {
                    "authz": {
                        "columnRestrictions": [
                            {"principal": "group:staff", "columns": ["city"], "access": "deny"}
                        ]
                    }
                }
            },
            "expect": False,
        },
        "masked column": {
            "contract": {
                "policy": {"privacy": {"masking": [{"column": "city", "strategy": "hash"}]}}
            },
            "expect": False,
        },
        "row filter": {
            "contract": {
                "policy": {
                    "authz": {
                        "rowFilters": [{"principal": "group:staff", "where": "city = 'north'"}]
                    }
                }
            },
            "expect": False,
        },
        "row level policy": {
            "contract": {"policy": {"privacy": {"rowLevelPolicy": {"expression": "true"}}}},
            "expect": False,
        },
        "no row filter": {"contract": {"policy": {"authz": {"rowFilters": []}}}, "expect": True},
    }
    for tag in ("pii", "PHI", "Sensitive", "phi"):
        cases[f"tag {tag}"] = {
            "contract": {
                "branch_columns": [{"name": "label", "type": "string", "tags": ["geo", tag]}]
            },
            "branch_rows": [{**row, "label": "x"} for row in library.branches(BRANCHES)],
            "expect": False,
        }
    for tag in ("pii", "Sensitive"):
        # a schema-invalid single tag (a string, not a list) is still one tag
        cases[f"tag {tag} as a plain string"] = {
            "contract": {"branch_columns": [{"name": "label", "type": "string", "tags": tag}]},
            "branch_rows": [{**row, "label": "x"} for row in library.branches(BRANCHES)],
            "expect": False,
        }
    cases["a plain string tag that is no label"] = {
        "contract": {"branch_columns": [{"name": "label", "type": "string", "tags": "geo"}]},
        "branch_rows": [{**row, "label": "x"} for row in library.branches(BRANCHES)],
        "expect": True,
    }
    cases["tag that is no label"] = {
        "contract": {
            "branch_columns": [{"name": "label", "type": "string", "tags": ["geo", "reference"]}]
        },
        "branch_rows": [{**row, "label": "x"} for row in library.branches(BRANCHES)],
        "expect": True,
    }
    for level in (
        "internal",
        "confidential",
        "restricted",
        "pii",
        "phi",
        "cleartext",
        "treated",
        "anonymized",
        "pseudonymized",
        "tokenized",
        "encrypted",
    ):
        cases[f"sensitivity {level}"] = {
            "contract": {
                "branch_columns": [{"name": "label", "type": "string", "sensitivity": level}]
            },
            "branch_rows": [{**row, "label": "x"} for row in library.branches(BRANCHES)],
            "expect": False,
        }
    cases["sensitivity none"] = {
        "contract": {
            "branch_columns": [{"name": "label", "type": "string", "sensitivity": "none"}]
        },
        "branch_rows": [{**row, "label": "x"} for row in library.branches(BRANCHES)],
        "expect": True,
    }

    # a label, a semantic type or an expose-level tag that marks personal data
    def labelled_column(**entry: Any) -> Dict[str, Any]:
        return {
            "contract": {"branch_columns": [{"name": "label", "type": "string", **entry}]},
            "branch_rows": [{**row, "label": "x"} for row in library.branches(BRANCHES)],
        }

    for labels in (
        {"pii": "true"},
        {"PII": "yes"},
        {"Phi": "x"},
        {"sensitive": "x"},
        {"data-class": "pii"},
        {"data-class": "PHI"},
        {"category": "Sensitive"},
        {"category": " sensitive "},
        {"sensitivity": "high"},
        {"Sensitivity": "Restricted"},
        {"team": "library", "kind": "pii"},
        {"contains-pii": "true"},
        {"kind": "personal-data"},
        {"kind": "Personal_Data"},
        {"data.class": "PII_email"},
        {"containsPII": "yes"},
        {"pii-level": "x"},
    ):
        cases[f"labels {labels}"] = {**labelled_column(labels=labels), "expect": False}
    for labels in (
        {"team": "library", "region": "north"},
        {"sensitivity": "none"},
        {"Sensitivity": "NONE"},
        {"data-class": "reference"},
        {"note": "no personal data"},
        {"note": "pipeline", "owner": "alphi"},
        {"kind": "personal", "other": "data"},
    ):
        cases[f"harmless labels {labels}"] = {**labelled_column(labels=labels), "expect": True}
    cases["labels as a list that names pii"] = {
        **labelled_column(labels=["geo", "PII"]),
        "expect": False,
    }
    cases["labels as a list that is harmless"] = {
        **labelled_column(labels=["geo", "reference"]),
        "expect": True,
    }
    # a tag split on its separators, as forge's own classifier writes them (pii-email)
    for tag in ("pii-email", "pii-ip-address", "contains-pii", "has.phi", "personal-data"):
        cases[f"column tag {tag}"] = {**labelled_column(tags=[tag]), "expect": False}
    cases["column tag personal_data"] = {
        **labelled_column(tags=["geo", "personal_data"]),
        "expect": False,
    }
    cases["harmless column tags"] = {
        **labelled_column(tags=["reference", "pipeline", "company-wide", "piiless", "personal"]),
        "expect": True,
    }
    for semantic in (
        "email",
        "Phone",
        "PERSON_NAME",
        "date-of-birth",
        "IP Address",
        "EmailAddress",
        "US_SSN",
        "IPAddress",
        "MACAddress",
        "e-mail",
        "UserName",
        "CreditCardNumber",
        "USA_PASSPORT_NUMBER",
        "pii",
        "personal-data",
        "confidential",
    ):
        cases[f"semantic type {semantic}"] = {
            **labelled_column(semanticType=semantic),
            "expect": False,
        }
    for semantic in (
        "identifier",
        "primary_key",
        "country_code",
        "currency",
        "category",
        "location",
        "postal_code",
        "country_name",
    ):
        cases[f"harmless semantic type {semantic}"] = {
            **labelled_column(semanticType=semantic),
            "expect": True,
        }
    tag_builders = {
        "expose": lambda tags: {"expose": {"tags": tags}},
        "policy": lambda tags: {"policy": {"tags": tags}},
        "authz": lambda tags: {"policy": {"authz": {"tags": tags}}},
        "privacy": lambda tags: {"policy": {"privacy": {"tags": tags}}},
    }

    def built_tags(where: str, tags: Any) -> Dict[str, Any]:
        return tag_builders[where](tags)

    for where, built in tag_builders.items():
        for tag in ("pii", "PHI", "Sensitive"):
            cases[f"{where} tag {tag}"] = {"contract": built([tag]), "expect": False}
        cases[f"{where} tag as a plain string"] = {"contract": built("pii"), "expect": False}
        cases[f"harmless {where} tags"] = {"contract": built(["reference", "geo"]), "expect": True}
    for where, built in {
        "expose": lambda labels: {"expose": {"labels": labels}},
        "policy": lambda labels: {"policy": {"labels": labels}},
        "authz": lambda labels: {"policy": {"authz": {"labels": labels}}},
        "privacy": lambda labels: {"policy": {"privacy": {"labels": labels}}},
    }.items():
        for labels in (
            {"pii": "true"},
            {"data-class": "PHI"},
            {"sensitivity": "high"},
            {"contains-pii": "yes"},
            {"kind": "personal-data"},
        ):
            cases[f"{where} labels {labels}"] = {"contract": built(labels), "expect": False}
        for labels in ({"team": "library"}, {"sensitivity": "none"}):
            cases[f"harmless {where} labels {labels}"] = {
                "contract": built(labels),
                "expect": True,
            }
        for tag in ("pii-email", "contains-pii", "personal-data"):
            cases[f"{where} tag {tag}"] = {"contract": built_tags(where, [tag]), "expect": False}
    cases["expose tags beside a sensitive one"] = {
        "contract": {"expose": {"tags": ["reference", "Pii"]}},
        "expect": False,
    }
    return cases


@pytest.fixture(autouse=True)
def _history_withheld_without_its_audits(monkeypatch: pytest.MonkeyPatch) -> None:
    """The library's tracked column fails the rule, and its audits read their whole budget before
    withholding it whole. These tests read the references, so the column is withheld whole
    without the audits, as it is after them, in every job: each test profiles the library well
    over a hundred times. A followed key's history is released through its audits in
    test_reference_follow.py and in the followed-key oracle."""
    monkeypatch.setattr(history, "_released_entries", lambda *args, **kwargs: None)


def _outcomes(tmp_path: Path, only: Tuple[str, ...] = ()) -> Dict[str, bool]:
    """Each case's outcome; *only* keeps the cases whose name starts with one of its prefixes."""
    found: Dict[str, bool] = {}
    for number, (name, case) in enumerate(_cases().items()):
        if only and not name.startswith(only):
            continue
        folder = tmp_path / str(number)
        folder.mkdir()
        result = library.profile(
            folder,
            library.contract(**case.get("contract", {})),
            case.get("branch_rows", library.branches(BRANCHES)),
            library.cards(
                case.get("members", MEMBERS), region="north" if case.get("composite") else None
            ),
        )
        found[name] = "branch" in result.document.get("references", {})
    return found


def _expected(only: Tuple[str, ...] = ()) -> Dict[str, bool]:
    return {
        name: case["expect"] for name, case in _cases().items() if not only or name.startswith(only)
    }


def test_the_gate_publishes_only_a_referenced_unlabelled_public_table_of_at_most_64_keyed_rows(
    tmp_path,
):
    assert _outcomes(tmp_path) == _expected()


def _folder(tmp_path: Path, name: str) -> Path:
    (tmp_path / name).mkdir()
    return tmp_path / name


def test_a_table_marked_public_and_left_out_is_named_with_why_and_a_published_one_is_not_named(
    tmp_path,
):
    published = _run(_folder(tmp_path, "a"), library.contract())
    assert "branch" in published.document["references"]
    assert not any("reference table" in what for what, _ in published.not_measured)
    assert not any(
        "published whole" in why and runner._FOLLOWED_KEY not in why
        for _, why in published.not_measured
    )
    unreached = _run(_folder(tmp_path, "b"), library.contract(related=False))
    assert "no relationship" in _notes(unreached)["reference table branch"]
    labelled = library.contract(
        branch_columns=[{"name": "label", "type": "string", "sensitivity": "pii"}]
    )
    rows = [{**row, "label": "secret"} for row in library.branches(BRANCHES)]
    said = _notes(_run(_folder(tmp_path, "c"), labelled, rows))["reference table branch"]
    assert "'label'" in said and "secret" not in said


def _profile_cli(folder: Path, built: Dict[str, Any], monkeypatch: Any, capsys: Any) -> str:
    import yaml

    from fluid_build.cli import main

    monkeypatch.chdir(folder)
    (folder / "contract.fluid.yaml").write_text(yaml.safe_dump(built), encoding="utf-8")
    library.write(folder / "branch.ndjson", library.branches(BRANCHES))
    library.write(folder / "card.ndjson", library.cards(MEMBERS))
    code = main(
        [
            "profile",
            "--allow-non-dp-release",
            "contract.fluid.yaml",
            "--source",
            "branch=branch.ndjson",
            "--source",
            "card=card.ndjson",
        ]
    )
    out = " ".join(capsys.readouterr().out.split())
    assert code == 0, out
    return out


def test_the_report_names_each_table_published_whole_and_only_then(tmp_path, monkeypatch, capsys):
    out = _profile_cli(_folder(tmp_path, "a"), library.contract(), monkeypatch, capsys)
    assert "Published whole, as the contract marks them Public: branch" in out
    assert "b01" not in out and "Not measured: reference table" not in out
    plain = _profile_cli(
        _folder(tmp_path, "b"), library.contract(classification="Internal"), monkeypatch, capsys
    )
    assert "Published whole" not in plain


def test_the_report_still_names_a_public_table_that_is_left_out(tmp_path, monkeypatch, capsys):
    out = _profile_cli(_folder(tmp_path, "a"), library.contract(related=False), monkeypatch, capsys)
    assert "Not measured: reference table branch: no relationship" in out
    assert "Published whole" not in out


def test_a_table_not_marked_public_is_not_named_as_left_out(tmp_path):
    result = _run(tmp_path, library.contract(classification="Internal"))
    assert "reference table branch" not in _notes(result)


def test_no_note_names_a_key_or_a_count(tmp_path):
    keys = library.keys(65)
    result = library.profile(
        tmp_path,
        library.contract(),
        library.branches(keys),
        library.cards(library.spread(keys, [1] * 65)),
    )
    said = " ".join(f"{what} {why}" for what, why in result.not_measured)
    assert "65" not in said and "b01" not in said and "64" not in said


# -- the rows ------------------------------------------------------------------------------------


def test_the_document_names_format_1_3_0_with_the_public_rule_and_the_rows_read_back(tmp_path):
    result = _run(tmp_path, library.contract())
    document = result.document
    assert document["_schemaURL"].endswith("/1-3-0/FluxProfile.json")
    assert document["disclosureRules"]["public"] == {}
    entry = document["references"]["branch"]
    assert entry["disclosure"] == "public" and entry["columns"] == ["branch_id", "city"]
    assert [row[0] for row in entry["rows"]] == sorted(BRANCHES)
    read, _ = load_profile_text(result.canonical.decode("utf-8"))
    table = read.references["branch"]
    assert table.disclosure == "public"
    assert list(table.columns) == entry["columns"]
    assert [list(row) for row in table.rows] == entry["rows"]
    assert read.disclosure_rules["public"] is not None


def test_a_profile_without_a_public_table_has_no_references_and_keeps_its_format(tmp_path):
    result = _run(tmp_path, library.contract(classification="Internal"))
    assert "references" not in result.document
    assert "public" not in result.document["disclosureRules"]
    assert "references" not in json.loads(result.canonical)


def test_the_rows_are_sorted_by_the_text_of_the_key_and_the_columns_stay_in_contract_order(
    tmp_path,
):
    keys = library.keys(12, kind="integer")
    members = library.spread(keys, [20] * 12)
    built = library.contract(key_type="integer")
    rows = library.branches(keys)
    random.Random(7).shuffle(rows)
    result = library.profile(tmp_path, built, rows, library.cards(members))
    assert "history" in result.document["tables"]["card"]
    sent = result.document["references"]["branch"]
    assert [row[0] for row in sent["rows"]] == sorted(str(each) for each in keys)
    assert sent["rows"][0][0] == "1" and sent["rows"][1][0] == "10"  # text order, not numeric


def test_a_cell_is_spelled_as_the_format_says(tmp_path):
    extra = [
        {"name": "price", "type": "decimal(10,2)"},
        {"name": "opened", "type": "date"},
        {"name": "stamped", "type": "timestamp"},
        {"name": "open", "type": "boolean"},
        {"name": "note", "type": "string"},
    ]
    rows = [
        {
            **row,
            "price": "12.50" if number % 2 else "-0.0",
            "opened": "2021-03-04",
            "stamped": "2021-03-04T10:00:00Z",
            "open": number % 2 == 0,
            "note": "Zürich" if number == 0 else None,
        }
        for number, row in enumerate(library.branches(BRANCHES))
    ]
    result = _run(tmp_path, library.contract(branch_columns=extra), rows)
    entry = result.document["references"]["branch"]
    assert entry["columns"] == ["branch_id", "city", "price", "opened", "stamped", "open", "note"]
    first = next(row for row in entry["rows"] if row[0] == "b01")
    second = next(row for row in entry["rows"] if row[0] == "b02")
    assert first[2:] == ["0", "2021-03-04", "1614852000000", "true", "Zürich"]
    assert second[2:] == ["12.5", "2021-03-04", "1614852000000", "false", None]


def test_shuffled_source_rows_give_the_same_bytes(tmp_path):
    first = _run(tmp_path, library.contract())
    (tmp_path / "again").mkdir()
    rows = library.branches(BRANCHES)
    random.Random(3).shuffle(rows)
    again = _run(tmp_path / "again", library.contract(), rows)
    assert first.canonical == again.canonical and first.digest == again.digest


def test_the_decimal_text_of_a_number_is_canonical():
    from fractions import Fraction

    assert references.decimal_text(Fraction(0)) == "0"
    assert references.decimal_text(Fraction(-5)) == "-5"
    assert references.decimal_text(Fraction(15, 10)) == "1.5"
    assert references.decimal_text(Fraction(-1, 8)) == "-0.125"
    assert references.decimal_text(Fraction(1, 1000)) == "0.001"
    with pytest.raises(ValueError):
        references.decimal_text(Fraction(1, 3))


# -- what writes none ----------------------------------------------------------------------------


def test_a_request_profile_writes_no_references(tmp_path):
    asked = Request(
        contract_digest=None,
        fractional_bits=16,
        tables=(
            RequestTable("branch", True, (RequestColumn("city", "category"),)),
            RequestTable("card", True, (RequestColumn("branch_id", "category"),)),
        ),
    )
    result = profile_exposes(
        library.contract(),
        [
            ExposeSource(
                "branch", library.write(tmp_path / "b.ndjson", library.branches(BRANCHES))
            ),
            ExposeSource("card", library.write(tmp_path / "c.ndjson", library.cards(MEMBERS))),
        ],
        backend=load_backend(),
        request=asked,
    )
    assert "references" not in result.document
    assert "public" not in result.document["disclosureRules"]
    assert not any("reference table" in what for what, _ in result.not_measured)


def test_a_private_release_writes_no_references_whatever_the_contract_marks_public():
    from fluid_build.profiler.dp import release
    from tests.profiler._fake_backend import FakeBackend
    from tests.profiler.dp import _release_data as data
    from tests.profiler.dp import _release_run as run

    pytest.importorskip("flux_stats.noise")
    marked = run.contract("orders")
    for expose in marked["exposes"]:
        expose["policy"] = {"classification": "Public"}
    backend = FakeBackend()
    plan = release.plan_release(
        marked,
        run.request("orders", backend),
        backend,
        unit="orders",
        rho=release.parse_rho("1"),
        unit_key=("customer_id",),
        max_rows_per_unit=3,
    )
    drawn = run.draw(plan, data.orders())
    document = json.loads(drawn.canonical)
    assert "references" not in document
    assert document["disclosureRules"] == {"noisy": {}}
    load_profile_text(drawn.canonical.decode("utf-8"))


# -- mutants -------------------------------------------------------------------------------------


def _differs(tmp_path: Path, only: Tuple[str, ...] = ()) -> bool:
    return _outcomes(tmp_path, only) != _expected(only)


#: The cases of the labels, the semantic types and the expose-level tags and labels: a mutant of
#: one of those checks need only run its own.
_LABEL_CASES = ("labels", "harmless labels")
_SEMANTIC_CASES = ("semantic type", "harmless semantic type")
_EXPOSE_CASES = tuple(
    f"{prefix}{where} {kind}"
    for where in ("expose", "policy", "authz", "privacy")
    for kind in ("tag", "labels")
    for prefix in ("", "harmless ")
) + ("expose tags",)


def test_mutant_every_expose_counts_as_public(tmp_path, monkeypatch):
    monkeypatch.setattr(references, "_marked_public", lambda expose: True)
    assert _differs(tmp_path)


def test_mutant_the_classification_is_read_without_its_case(tmp_path, monkeypatch):
    def folded(expose: Any) -> bool:
        policy = expose.get("policy")
        return isinstance(policy, dict) and str(policy.get("classification")).lower() == "public"

    monkeypatch.setattr(references, "_marked_public", folded)
    assert _differs(tmp_path)


def test_mutant_an_expose_with_no_label_counts_as_public(tmp_path, monkeypatch):
    def unlabelled(expose: Any) -> bool:
        policy = expose.get("policy") or {}
        return policy.get("classification") in ("Public", None)

    monkeypatch.setattr(references, "_marked_public", unlabelled)
    assert _differs(tmp_path)


def test_mutant_the_cap_is_one_row_short(tmp_path, monkeypatch):
    monkeypatch.setattr(references, "MOST_REFERENCE_ROWS", 63)
    assert _differs(tmp_path)


def test_mutant_the_cap_is_one_row_over(tmp_path, monkeypatch):
    monkeypatch.setattr(references, "MOST_REFERENCE_ROWS", 65)
    assert _differs(tmp_path)


def test_mutant_no_label_holds_a_column_back(tmp_path, monkeypatch):
    monkeypatch.setattr(references, "_labelled", lambda expose: frozenset())
    assert _differs(tmp_path)


def test_mutant_only_some_sensitivity_values_are_labels(tmp_path, monkeypatch):
    def partly(expose: Any) -> Any:
        schema = expose["contract"]["schema"]
        return frozenset(
            entry["name"] for entry in schema if entry.get("sensitivity") in ("pii", "phi")
        )

    monkeypatch.setattr(references, "_labelled", partly)
    assert _differs(tmp_path)


def test_mutant_a_row_filter_is_no_restriction(tmp_path, monkeypatch):
    def only_a_policy(expose: Any) -> bool:
        privacy = (expose.get("policy") or {}).get("privacy") or {}
        return privacy.get("rowLevelPolicy") is not None

    monkeypatch.setattr(references, "_restricts_rows", only_a_policy)
    assert _differs(tmp_path)


def test_mutant_a_row_level_policy_is_no_restriction(tmp_path, monkeypatch):
    def only_filters(expose: Any) -> bool:
        authz = (expose.get("policy") or {}).get("authz") or {}
        return bool(authz.get("rowFilters"))

    monkeypatch.setattr(references, "_restricts_rows", only_filters)
    assert _differs(tmp_path)


def test_mutant_no_tag_marks_a_column(tmp_path, monkeypatch):
    monkeypatch.setattr(references, "_tagged_sensitive", lambda entry: False)
    assert _differs(tmp_path)


def test_mutant_a_tag_that_is_a_plain_string_is_no_tag(tmp_path, monkeypatch):
    def only_lists(entry: Any) -> bool:
        tags = entry.get("tags")
        return isinstance(tags, list) and any(
            isinstance(tag, str) and tag.casefold() in ("pii", "phi", "sensitive") for tag in tags
        )

    monkeypatch.setattr(references, "_tagged_sensitive", only_lists)
    assert _differs(tmp_path)


def test_mutant_a_tag_is_read_without_folding_its_case(tmp_path, monkeypatch):
    monkeypatch.setattr(
        references,
        "_tagged_sensitive",
        lambda entry: any(tag in ("pii", "phi", "sensitive") for tag in entry.get("tags", ())),
    )
    assert _differs(tmp_path)


def test_a_table_refused_for_a_label_a_semantic_type_or_a_tag_is_named_without_a_value(tmp_path):
    secrets = ("hushlabel", "emailish")
    for number, contract in enumerate(
        (
            {
                "branch_columns": [
                    {"name": "label", "labels": {"data-class": "PII", "x": secrets[0]}}
                ]
            },
            {"branch_columns": [{"name": "label", "labels": {"sensitivity": secrets[0]}}]},
            {"branch_columns": [{"name": "label", "semanticType": "email_address"}]},
            {"expose": {"tags": ["Phi", secrets[0]]}},
            {"policy": {"tags": ["sensitive"]}},
        )
    ):
        for column in contract.get("branch_columns", ()):
            column["type"] = "string"
        rows = [{**row, "label": "x"} for row in library.branches(BRANCHES)]
        result = library.profile(
            _folder(tmp_path, str(number)),
            library.contract(**contract),
            rows,
            library.cards(MEMBERS),
        )
        assert "references" not in result.document
        said = _notes(result)["reference table branch"]
        assert said
        for word in ("PII", "pii", "Phi", "email_address", *secrets):
            assert word not in said, (word, said)
        if "branch_columns" in contract:
            assert "'label'" in said


def test_a_table_with_a_restricted_row_or_a_sensitive_tag_is_named_without_a_value(tmp_path):
    for number, contract in enumerate(
        (
            {"policy": {"authz": {"rowFilters": [{"principal": "g", "where": "city = 'north'"}]}}},
            {"policy": {"privacy": {"rowLevelPolicy": {"expression": "city = 'north'"}}}},
            {"branch_columns": [{"name": "label", "type": "string", "tags": ["PII"]}]},
        )
    ):
        rows = [{**row, "label": "x"} for row in library.branches(BRANCHES)]
        result = library.profile(
            _folder(tmp_path, str(number)),
            library.contract(**contract),
            rows,
            library.cards(MEMBERS),
        )
        assert "references" not in result.document
        said = _notes(result)["reference table branch"]
        assert "north" not in said and "PII" not in said and said


def test_mutant_no_label_marks_a_column(tmp_path, monkeypatch):
    monkeypatch.setattr(references, "_labels_name_sensitive", lambda entry: False)
    assert _differs(tmp_path, _LABEL_CASES)


def _label_map(entry: Any) -> Dict[Any, Any]:
    labels = entry.get("labels")
    return labels if isinstance(labels, dict) else {}


def _labels_read(read: Any, tmp_path: Path, monkeypatch: Any) -> bool:
    monkeypatch.setattr(references, "_labels_name_sensitive", read)
    return _differs(tmp_path, _LABEL_CASES)


def test_mutant_a_label_is_read_by_its_key_only(tmp_path, monkeypatch):
    def keys(entry: Any) -> bool:
        return any(
            str(key).strip().casefold() in ("pii", "phi", "sensitive", "sensitivity")
            for key in _label_map(entry)
        )

    assert _labels_read(keys, tmp_path, monkeypatch)


def test_mutant_a_label_is_read_by_its_value_only(tmp_path, monkeypatch):
    def values(entry: Any) -> bool:
        return any(
            isinstance(value, str) and value.strip().casefold() in ("pii", "phi", "sensitive")
            for value in _label_map(entry).values()
        )

    assert _labels_read(values, tmp_path, monkeypatch)


def test_mutant_a_sensitivity_label_is_never_a_label(tmp_path, monkeypatch):
    def without(entry: Any) -> bool:
        return any(
            str(key).strip().casefold() in ("pii", "phi", "sensitive")
            or str(value).strip().casefold() in ("pii", "phi", "sensitive")
            for key, value in _label_map(entry).items()
        )

    assert _labels_read(without, tmp_path, monkeypatch)


def test_mutant_any_sensitivity_label_counts_even_none(tmp_path, monkeypatch):
    def always(entry: Any) -> bool:
        labels = _label_map(entry)
        return any(str(key).casefold() == "sensitivity" for key in labels) or any(
            str(key).casefold() in ("pii", "phi", "sensitive")
            or str(value).strip().casefold() in ("pii", "phi", "sensitive")
            for key, value in labels.items()
        )

    assert _labels_read(always, tmp_path, monkeypatch)


def test_mutant_a_label_is_read_without_folding_its_case(tmp_path, monkeypatch):
    def exact(entry: Any) -> bool:
        labels = _label_map(entry)
        return any(
            key in ("pii", "phi", "sensitive") or value in ("pii", "phi", "sensitive")
            for key, value in labels.items()
        ) or any(key == "sensitivity" and value != "none" for key, value in labels.items())

    assert _labels_read(exact, tmp_path, monkeypatch)


def test_mutant_labels_as_a_list_are_no_labels(tmp_path, monkeypatch):
    original = references._labels_name_sensitive

    def only_maps(entry: Any) -> bool:
        return isinstance(entry.get("labels"), dict) and original(entry)

    assert _labels_read(only_maps, tmp_path, monkeypatch)


def test_mutant_no_semantic_type_is_personal(tmp_path, monkeypatch):
    monkeypatch.setattr(references, "_typed_personal", lambda entry: False)
    assert _differs(tmp_path, _SEMANTIC_CASES)


def test_mutant_every_semantic_type_is_personal(tmp_path, monkeypatch):
    monkeypatch.setattr(references, "_typed_personal", lambda entry: "semanticType" in entry)
    assert _differs(tmp_path, _SEMANTIC_CASES)


def test_mutant_no_expose_tag_marks_the_table(tmp_path, monkeypatch):
    monkeypatch.setattr(references, "_exposed_as_personal", lambda expose: False)
    assert _differs(tmp_path, _EXPOSE_CASES)


def test_mutant_an_expose_tag_is_read_without_folding_its_case(tmp_path, monkeypatch):
    def exact(expose: Any) -> bool:
        policy = expose.get("policy") or {}
        holders = [expose, policy, policy.get("authz") or {}, policy.get("privacy") or {}]
        return any(
            tag in ("pii", "phi", "sensitive")
            for each in holders
            for tag in (each.get("tags") if isinstance(each.get("tags"), list) else [])
        )

    monkeypatch.setattr(references, "_exposed_as_personal", exact)
    assert _differs(tmp_path, _EXPOSE_CASES)


@pytest.mark.parametrize("where", ["expose", "policy", "authz", "privacy"])
def test_mutant_an_expose_tag_is_not_read_at_one_place(tmp_path, monkeypatch, where):
    def missing(expose: Any) -> bool:
        policy = expose.get("policy") or {}
        holders = {
            "expose": expose,
            "policy": policy,
            "authz": policy.get("authz") or {},
            "privacy": policy.get("privacy") or {},
        }
        del holders[where]
        return any(references._tagged_sensitive(each) for each in holders.values())

    monkeypatch.setattr(references, "_exposed_as_personal", missing)
    assert _differs(tmp_path, _EXPOSE_CASES)


def test_mutant_a_versioned_target_is_published(tmp_path, monkeypatch):
    import dataclasses

    original = references.form_references

    def forgetting(stage: Any) -> Any:
        return original(
            dataclasses.replace(
                stage,
                relationships=[
                    dataclasses.replace(each, entity=False) for each in stage.relationships
                ],
            )
        )

    monkeypatch.setattr(references, "form_references", forgetting)
    assert _differs(tmp_path)


# -- the personal semantic types -----------------------------------------------------------------


def test_every_class_the_contract_writer_gives_a_semantic_type_is_personal_here():
    from fluid_build.copilot import pii

    assert set(pii.PII_SENSITIVITY_MAP) <= references.PERSONAL_SEMANTIC_TYPES


def test_the_personal_semantic_types_are_spelled_as_they_are_read_and_hold_no_key_or_place():
    types = references.PERSONAL_SEMANTIC_TYPES
    assert all(references._semantic_name(each) == each for each in types)
    assert not types & {"identifier", "primary_key", "id", "key", "uuid", "location", "country"}
    assert {"email", "phone", "person_name", "national_id", "address", "dob", "ip_address"} <= types


@pytest.mark.parametrize("kind", sorted(references.PERSONAL_SEMANTIC_TYPES))
def test_each_personal_semantic_type_is_refused_in_any_spelling(kind):
    spellings = {
        kind,
        kind.upper(),
        f" {kind.title()} ",
        kind.replace("_", "-"),
        kind.replace("_", " "),
    }
    for spelling in spellings:
        assert references._typed_personal({"semanticType": spelling}), spelling
        assert references._typed_personal(
            {"semanticType": "".join(w.title() for w in kind.split("_"))}
        )


@pytest.mark.parametrize(
    "kind",
    ["identifier", "primary_key", "country_code", "currency", "category", "", "emails", 7, None],
)
def test_a_harmless_or_malformed_semantic_type_is_no_personal_data(kind):
    assert not references._typed_personal({"semanticType": kind})
    assert not references._typed_personal({})


#: Spellings of personal data as Presidio, Google Cloud Sensitive Data Protection and Amazon Macie
#: write them, and as contracts write them, listed by hand: not derived from the set under test.
REAL_WORLD_PERSONAL_TYPES = (
    # Presidio entity names
    "EMAIL_ADDRESS",
    "PHONE_NUMBER",
    "PERSON",
    "IP_ADDRESS",
    "MAC_ADDRESS",
    "US_SSN",
    "US_PASSPORT",
    "US_DRIVER_LICENSE",
    "US_ITIN",
    "US_BANK_NUMBER",
    "CREDIT_CARD",
    "IBAN_CODE",
    "MEDICAL_LICENSE",
    "NRP",
    # Google Cloud Sensitive Data Protection infoTypes
    "PERSON_NAME",
    "FIRST_NAME",
    "LAST_NAME",
    "STREET_ADDRESS",
    "DATE_OF_BIRTH",
    "CREDIT_CARD_NUMBER",
    "PASSPORT",
    "DRIVERS_LICENSE_NUMBER",
    "USER_NAME",
    "AGE",
    "GENDER",
    "ETHNIC_GROUP",
    "MARITAL_STATUS",
    "MEDICAL_RECORD_NUMBER",
    "FINANCIAL_ACCOUNT_NUMBER",
    "TAX_IDENTIFICATION_NUMBER",
    # Amazon Macie managed data identifiers
    "NAME",
    "ADDRESS",
    "LATITUDE_LONGITUDE",
    "BANK_ACCOUNT_NUMBER",
    "USA_SOCIAL_SECURITY_NUMBER",
    "USA_PASSPORT_NUMBER",
    "UK_PASSPORT_NUMBER",
    "UK_NATIONAL_INSURANCE_NUMBER",
    "UK_NHS_NUMBER",
    "GERMANY_DRIVERS_LICENSE",
    "CANADA_SOCIAL_INSURANCE_NUMBER",
    "GERMANY_TAX_IDENTIFICATION_NUMBER",
    "USA_INDIVIDUAL_TAX_IDENTIFICATION_NUMBER",
    "USA_HEALTH_INSURANCE_CLAIM_NUMBER",
    "VEHICLE_IDENTIFICATION_NUMBER",
    # as people write them in a contract
    "e-mail",
    "E-mail",
    "e_mail",
    "eMail",
    "email",
    "Email Address",
    "emailAddress",
    "UserName",
    "user_name",
    "CreditCardNumber",
    "card_number",
    "IPAddress",
    "MACAddress",
    "ip",
    "phone_no",
    "mobile",
    "surname",
    "given_name",
    "family_name",
    "tax_id",
    "national_insurance_number",
    "customer_email",
    "date-of-birth",
    "birthDate",
    # a label where a kind of data belongs
    "pii",
    "PII",
    "phi",
    "sensitive",
    "personal",
    "personal_data",
    "personal-data",
    "confidential",
)

HARMLESS_TYPES = (
    "country",
    "currency",
    "category",
    "postal_code",
    "location",
    "identifier",
    "uuid",
    "date",
    "timestamp",
    "status",
    "code",
    "country_code",
    "country_name",
    "branch_name",
    "currency_code",
    "primary_key",
    "zip_code",
    "city",
    "region",
    "url",
    "version",
    "iban_prefix",
)


def _spelling_mismatches() -> Any:
    """The hand-written spellings read wrongly: a personal one let through, a harmless one refused."""
    wrong = [
        each
        for each in REAL_WORLD_PERSONAL_TYPES
        if not references._typed_personal({"semanticType": each})
    ]
    wrong += [each for each in HARMLESS_TYPES if references._typed_personal({"semanticType": each})]
    return wrong


def test_the_hand_written_real_world_spellings_are_refused_and_the_harmless_types_are_not():
    assert len(REAL_WORLD_PERSONAL_TYPES) >= 40 and len(HARMLESS_TYPES) >= 10
    assert _spelling_mismatches() == []


def test_the_label_like_semantic_types_are_in_the_set():
    assert references._LABEL_LIKE_TYPES <= references.PERSONAL_SEMANTIC_TYPES
    assert {"pii", "phi", "sensitive", "personal", "personal_data", "confidential"} == set(
        references._LABEL_LIKE_TYPES
    )


def test_a_tag_or_label_is_read_by_its_parts():
    for text in ("pii-email", "contains-pii", "has.phi", "x_sensitive_y", "ContainsPII", "PII"):
        assert references._marks_sensitive(text), text
    for text in ("personal-data", "Personal_Data", "personal data"):
        assert references._marks_sensitive(text), text
    for text in ("piiless", "pipeline", "sensitivity", "personal", "data", "alphi", ""):
        assert not references._marks_sensitive(text), text


def test_the_tags_forge_writes_for_a_personal_column_are_each_refused():
    from fluid_build.copilot import pii

    tags = [f"pii-{each}".replace("_", "-") for each in pii.PII_SENSITIVITY_MAP]
    assert tags and all(references._tagged_sensitive({"tags": [tag]}) for tag in tags)


def _mutant_hand_list_differs(monkeypatch: Any, name: str, value: Any) -> bool:
    monkeypatch.setattr(references, name, value)
    return bool(_spelling_mismatches())


def test_mutant_an_acronym_before_a_word_is_not_split(monkeypatch):
    import re

    assert _mutant_hand_list_differs(monkeypatch, "_ACRONYM_JOINT", re.compile(r"(?!)"))


def test_mutant_a_camel_case_joint_is_not_split(monkeypatch):
    import re

    assert _mutant_hand_list_differs(monkeypatch, "_CAMEL_JOINT", re.compile(r"(?!)"))


def test_mutant_only_a_space_separates_the_parts_of_a_type(monkeypatch):
    import re

    assert _mutant_hand_list_differs(monkeypatch, "_NAME_SEPARATORS", re.compile(r"\s+"))


def test_mutant_the_label_like_words_are_no_personal_type(monkeypatch):
    held = references.PERSONAL_SEMANTIC_TYPES - references._LABEL_LIKE_TYPES
    assert _mutant_hand_list_differs(monkeypatch, "PERSONAL_SEMANTIC_TYPES", held)


def test_mutant_a_type_is_read_whole_only(monkeypatch):
    def whole(entry: Any) -> bool:
        semantic = entry.get("semanticType")
        return (
            isinstance(semantic, str)
            and references._semantic_name(semantic) in references.PERSONAL_SEMANTIC_TYPES
        )

    monkeypatch.setattr(references, "_typed_personal", whole)
    assert _spelling_mismatches()


def test_mutant_a_type_that_ends_a_longer_one_counts_whatever_it_is(monkeypatch):
    assert _mutant_hand_list_differs(monkeypatch, "_WHOLE_VALUE_ONLY", frozenset())


def test_mutant_a_tag_is_read_whole_not_by_its_parts(tmp_path, monkeypatch):
    monkeypatch.setattr(
        references,
        "_marks_sensitive",
        lambda value: value.strip().casefold() in ("pii", "phi", "sensitive", "personal-data"),
    )
    assert _differs(tmp_path)


def test_mutant_personal_data_is_no_phrase(tmp_path, monkeypatch):
    monkeypatch.setattr(references, "_PERSONAL_PHRASES", frozenset())
    assert _differs(tmp_path)


def test_mutant_the_labels_of_an_expose_are_not_read(tmp_path, monkeypatch):
    def tags_only(expose: Any) -> bool:
        policy = expose.get("policy") or {}
        holders = [expose, policy, policy.get("authz") or {}, policy.get("privacy") or {}]
        return any(references._tagged_sensitive(each) for each in holders)

    monkeypatch.setattr(references, "_exposed_as_personal", tags_only)
    assert _differs(tmp_path, _EXPOSE_CASES)


@pytest.mark.parametrize("where", ["expose", "policy", "authz", "privacy"])
def test_mutant_the_labels_of_an_expose_are_not_read_at_one_place(tmp_path, monkeypatch, where):
    def missing(expose: Any) -> bool:
        policy = expose.get("policy") or {}
        holders = {
            "expose": expose,
            "policy": policy,
            "authz": policy.get("authz") or {},
            "privacy": policy.get("privacy") or {},
        }
        return any(
            references._tagged_sensitive(each)
            or (name != where and references._labels_name_sensitive(each))
            for name, each in holders.items()
        )

    monkeypatch.setattr(references, "_exposed_as_personal", missing)
    assert _differs(tmp_path, _EXPOSE_CASES)


def test_the_unmutated_gate_matches_its_expected_outcomes(tmp_path):
    assert not _differs(tmp_path)
