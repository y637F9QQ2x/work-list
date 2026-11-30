"""Tag planning for open work items."""

from __future__ import annotations

import pytest

from _support import make_item
from work_list.core.tags import plan_tags, tag_text


def test_tag_text():
    item = make_item("1a2b3c4d5e", "Check key schedule", addr=0x401000, priority="high")
    assert tag_text(item) == "To do, High: Check key schedule [1a2b3c4d]"
    assert tag_text(make_item("x", "T", status="in_progress", priority="low")) == "In progress, Low: T [x]"


def test_plan_covers_open_items_with_addresses_only():
    items = [
        make_item("a", "open here", addr=0x20),
        make_item("b", "done", addr=0x20, status="done"),
        make_item("c", "wontfix", addr=0x30, status="wontfix"),
        make_item("d", "no address"),
        make_item("e", "in progress", addr=0x10, status="in_progress"),
    ]
    assert plan_tags(items) == {
        0x10: ["In progress, Medium: in progress [e]"],
        0x20: ["To do, Medium: open here [a]"],
    }
    assert list(plan_tags(items)) == [0x10, 0x20]  # ascending addresses


def test_order_at_one_address():
    items = [
        make_item("z", "low", addr=0x10, priority="low"),
        make_item("y", "critical later", addr=0x10, priority="critical", created="2026-01-02T00:00:00Z"),
        make_item("x", "critical earlier", addr=0x10, priority="critical", created="2026-01-01T00:00:00Z"),
        make_item("w", "critical unknown time", addr=0x10, priority="critical", created=""),
        make_item("v", "critical same time", addr=0x10, priority="critical", created="2026-01-01T00:00:00Z"),
    ]
    assert [text.rsplit("[", 1)[1] for text in plan_tags(items)[0x10]] == ["v]", "x]", "y]", "w]", "z]"]


def test_empty_and_type_errors():
    assert plan_tags([]) == {}
    with pytest.raises(TypeError):
        plan_tags(["x"])  # type: ignore[list-item]
