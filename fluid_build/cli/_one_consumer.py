# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The ``--consumer`` flag takes one consumer per run: a second one is refused by name."""

from __future__ import annotations

import argparse
from typing import Any, Optional, Sequence, Union


class OneConsumer(argparse.Action):
    """Store the consumer's name; refuse a flag that comes a second time.

    argparse would keep the last value and drop the first without a word, so a run could be
    checked for one consumer while the operator named two.
    """

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Union[str, Sequence[Any], None],
        option_string: Optional[str] = None,
    ) -> None:
        if getattr(namespace, self.dest, None) is not None:
            raise argparse.ArgumentError(
                self, "was given more than once: one consumer is served per run"
            )
        setattr(namespace, self.dest, values)
