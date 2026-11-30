"""The few ``binaryninja._binaryninjacore`` functions Work List calls (see :mod:`.metadata`)."""

from __future__ import annotations

from typing import Any


class FakeMetadataHandle:
    """Stand-in for a ``BNMetadata`` pointer: a value, or a key/value store of values."""

    def __init__(self, value: Any) -> None:
        self.value = value


def BNBinaryViewGetMetadata(view: Any) -> FakeMetadataHandle | None:  # noqa: N802  (the real name)
    """The view's metadata as one key/value store; nothing is converted to Python yet."""
    target = getattr(view, "view", None)
    if target is None:
        return None
    target.key_listings = getattr(target, "key_listings", 0) + 1
    return FakeMetadataHandle(dict(target.metadata_store))
