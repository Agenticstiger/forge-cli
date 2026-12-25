# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A command's own option is never read as a shortened global one.

Before Python 3.12 argparse compares every option on the line with the top parser's, a command's
own too. While that parser took abbreviations, ``fluid preview create --pr 7`` was refused as
ambiguous between ``--provider``, ``--project`` and ``--profile``.
"""

from __future__ import annotations

import argparse
from typing import Iterator, List, Tuple

import pytest

from fluid_build.cli import build_parser

pytestmark = pytest.mark.unit

CONTRACT = "contract.fluid.yaml"
#: The number before and after the contract, in both spellings.
SPELLINGS = (
    ["--pr", "7", CONTRACT],
    ["--pr=7", CONTRACT],
    [CONTRACT, "--pr", "7"],
    [CONTRACT, "--pr=7"],
)


@pytest.fixture(scope="module")
def full() -> argparse.ArgumentParser:
    return build_parser()


def _leaves(
    parser: argparse.ArgumentParser, path: Tuple[str, ...] = ()
) -> Iterator[Tuple[Tuple[str, ...], argparse.ArgumentParser]]:
    below = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    if not below:
        yield path, parser
    for action in below:
        for name, sub in action.choices.items():
            yield from _leaves(sub, (*path, name))


@pytest.mark.parametrize("command", ["create", "destroy"])
@pytest.mark.parametrize("rest", SPELLINGS, ids=" ".join)
def test_the_number_of_a_pull_request_is_read(
    full: argparse.ArgumentParser, command: str, rest: List[str]
) -> None:
    argv = ["preview", command, *rest]
    for parser in (full, build_parser(argv)):
        args = parser.parse_args(argv)
        assert (args.pr, args.contract) == (7, CONTRACT)


def test_no_option_of_a_command_can_be_taken_for_a_global_one(
    full: argparse.ArgumentParser,
) -> None:
    names = sorted({o for a in full._actions for o in a.option_strings if o.startswith("--")})
    leaves = list(_leaves(full))
    assert len(leaves) > 50 and "--provider" in names
    short_for = {
        f"fluid {' '.join(path)} {option}": [n for n in names if n.startswith(option)]
        for path, leaf in leaves
        for action in leaf._actions
        for option in action.option_strings
        if option.startswith("--") and option not in names
    }
    taken = {where: hits for where, hits in short_for.items() if len(hits) > 1}
    assert "fluid preview create --pr" in taken, "the walk no longer reaches the option it is for"
    assert not (full.allow_abbrev and taken), taken


@pytest.mark.parametrize("argv", [["--log-l", "DEBUG", "version"], ["--prov", "aws", "version"]])
def test_a_shortened_global_option_is_refused(
    full: argparse.ArgumentParser, argv: List[str], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as stopped:
        full.parse_args(argv)
    assert stopped.value.code == 2
    capsys.readouterr()
