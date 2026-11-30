"""Which tags should mark open work items in the view (pure planning helpers).

The adapter turns the plan into Binary Ninja data tags of one tag type; keeping
the decision here makes it testable without Binary Ninja.
"""

from __future__ import annotations

from typing import Iterable

from .models import WorkItem

__all__ = ["plan_tags", "tag_text"]


def tag_text(item: WorkItem) -> str:
    """Tag data for an item, e.g. ``"To do, High: Check key schedule [1a2b3c4d]"``."""
    return f"{item.status.label}, {item.priority.label}: {item.title} [{item.short_id}]"


def _order(item: WorkItem) -> tuple[int, bool, str, str]:
    return (-item.priority.rank, not item.created, item.created, item.id)


def plan_tags(items: Iterable[WorkItem]) -> dict[int, list[str]]:
    """``address -> tag texts`` for open items that have an address.

    Addresses appear in ascending order; at one address the most important item
    comes first (then the oldest, then by id).  Done and won't-fix items get no tag.
    """
    selected: dict[int, list[WorkItem]] = {}
    for item in items:
        if not isinstance(item, WorkItem):
            raise TypeError(f"expected a WorkItem, not {type(item).__name__}")
        if item.is_open and item.addr is not None:
            selected.setdefault(item.addr, []).append(item)
    return {addr: [tag_text(item) for item in sorted(selected[addr], key=_order)] for addr in sorted(selected)}
