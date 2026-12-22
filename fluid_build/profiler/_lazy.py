# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A sequence formed the first time anything reads it.

What a profile counts where its records are held (DuckDB) leaves some per-record sequences
unformed: each row's group, each row's key, a mean's values. Most profiles never read them, so
each is a :class:`ReadWhenAsked`, formed in full the first time it is read and kept.
"""

from __future__ import annotations

from typing import Any, Callable, Iterator, Optional, Sequence, TypeVar

__all__ = ["ReadWhenAsked"]

T = TypeVar("T")


class ReadWhenAsked(Sequence[T]):
    """The sequence *form* returns, formed on the first read and kept."""

    def __init__(self, form: Callable[[], Sequence[T]]) -> None:
        self._form: Optional[Callable[[], Sequence[T]]] = form
        self._found: Sequence[T] = ()

    def _formed(self) -> Sequence[T]:
        if self._form is not None:
            self._found, self._form = self._form(), None
        return self._found

    def __getitem__(self, at: Any) -> Any:
        return self._formed()[at]

    def __iter__(self) -> Iterator[T]:
        return iter(self._formed())

    def __len__(self) -> int:
        return len(self._formed())

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Sequence):
            return NotImplemented
        return tuple(self) == tuple(other)

    __hash__ = None  # type: ignore[assignment]
