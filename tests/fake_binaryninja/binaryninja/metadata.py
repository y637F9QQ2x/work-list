"""``binaryninja.metadata.Metadata`` as far as Work List uses it.

As in the real class, iterating a key/value store yields its keys only; the
values are converted by ``value`` (or indexing).
"""

from __future__ import annotations

import copy
from typing import Any, Iterator

from ._binaryninjacore import FakeMetadataHandle

__all__ = ["Metadata"]


class Metadata:
    def __init__(self, value: Any = None, *, handle: FakeMetadataHandle | None = None) -> None:
        self.handle = handle if handle is not None else FakeMetadataHandle(copy.deepcopy(value))

    @property
    def is_dict(self) -> bool:
        return isinstance(self.handle.value, dict)

    def __iter__(self) -> Iterator[Any]:
        if self.is_dict:
            yield from list(self.handle.value)
        elif isinstance(self.handle.value, list):
            yield from copy.deepcopy(self.handle.value)
        else:
            raise TypeError("this metadata value is neither a list nor a key/value store")

    def __getitem__(self, key: Any) -> Any:
        return copy.deepcopy(self.handle.value[key])

    @property
    def value(self) -> Any:
        return copy.deepcopy(self.handle.value)
