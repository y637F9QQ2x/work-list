"""Plugin commands end to end against the fake Binary Ninja API."""

from __future__ import annotations

import html
import json
import random
import sys
import types

import pytest

import binaryninja as bn
from _support import make_item
from work_list import bn_adapter as adapter
from work_list import plugin as work_list_plugin
from work_list.core.errors import CapacityError
from work_list.core.exporters import from_csv, from_json, to_csv, to_json
from work_list.core.models import Priority, Status
from work_list.core.store import WorkListStore, encode_document


@pytest.fixture
def plugin():
    work_list_plugin._register_settings()
    work_list_plugin._TAGS_CHECKED.clear()
    work_list_plugin._TAGS_PENDING.clear()
    work_list_plugin._HINTED.clear()
    yield work_list_plugin
    work_list_plugin._TAGS_CHECKED.clear()
    work_list_plugin._TAGS_PENDING.clear()
    work_list_plugin._HINTED.clear()


@pytest.fixture
def no_qt(monkeypatch):
    """Make the Unicode choice dialog unavailable (as in headless Binary Ninja)."""
    monkeypatch.setitem(sys.modules, "PySide6", None)
    monkeypatch.setitem(sys.modules, "PySide6.QtWidgets", None)


@pytest.fixture
def ui_module(monkeypatch):
    """A stand-in for binaryninjaui, which the Unicode choice dialog imports before PySide6."""
    monkeypatch.setitem(sys.modules, "binaryninjaui", types.ModuleType("binaryninjaui"))


def stored(bv) -> WorkListStore:
    store, _ = adapter.load_store(bv)
    return store


def put(bv, *items) -> None:
    adapter.save_store(bv, WorkListStore(items))


PROMPTS = {
    "title": "Title (required)",
    "labels": "Labels (comma-separated)",
    "address": "Address (hex or symbol, empty for none)",
}


def form(**values):
    """Answer for get_form_input keyed by field prompt."""
    return {PROMPTS.get(key, key.capitalize()): value for key, value in values.items()}


def last_box():
    return bn.message_boxes[-1]


def last_text():
    """The text of the last message box without its HTML escapes."""
    return html.unescape(last_box()["text"])


def confirm_text():
    """The text of the last Yes/No question, without HTML escapes."""
    asked = [box for box in bn.message_boxes if box["buttons"] == bn.MessageBoxButtonSet.YesNoButtonSet]
    return html.unescape(asked[-1]["text"])


def our_tags(bv):
    """Our tags in every scope (data tags and function address tags)."""
    tag_type = bv.get_tag_type(adapter.TAG_TYPE_NAME)
    if tag_type is None:
        return []
    return sorted((addr, tag.data) for addr, tag in bv.tags_by_type(tag_type))


def form_calls():
    return [call[1] for call in bn.interaction_calls if call[0] == "get_form_input"]


def choice_calls():
    return [call[1] for call in bn.interaction_calls if call[0] in ("get_choice_input", "get_large_choice_input")]


# ------------------------------------------------------------------- adding


class TestAdding:
    def test_add_item_here(self, plugin, view):
        bn.queue_answers("get_form_input", form(title="Check key schedule", priority=2, owner="alice", labels="crypto, review", notes="n"))
        plugin.add_item_here(view, 0x400110)
        (item,) = stored(view).items()
        assert (item.title, item.addr, item.func_addr) == ("Check key schedule", 0x400110, 0x400100)
        assert (item.priority, item.owner, item.labels, item.notes) == (Priority.HIGH, "alice", ["crypto", "review"], "n")
        assert item.status is Status.TODO and item.created.endswith("Z")
        title, prompts = bn.interaction_calls[-1][1]
        assert title == "Work List: Add Item at 0x400110"
        assert prompts == ["Title (required)", "Status", "Priority", "Owner", "Labels (comma-separated)", "Notes"]
        assert bn.log.find("info", "added work item")
        assert bn.log.find("info", "at 0x400110: Check key schedule")
        assert not bn.message_boxes

    def test_add_item_outside_functions(self, plugin, view):
        bn.queue_answers("get_form_input", form(title="Data blob"))
        plugin.add_item_here(view, 0x400900)
        assert stored(view).items()[0].func_addr is None

    def test_cancelled_form_adds_nothing(self, plugin, view):
        plugin.add_item_here(view, 0x400110)  # no answer queued: the dialog is cancelled
        assert len(stored(view)) == 0 and not bn.message_boxes

    def test_invalid_input_reopens_the_form_with_what_was_typed(self, plugin, view):
        bn.queue_answers("get_form_input", form(title="   ", notes="long notes\nkept"), form(title="Fixed"))
        plugin.add_item_here(view, 0x400110)
        first, second = form_calls()
        assert first[1][0] == "Title (required)"
        assert second[1][0] == "Please correct this: title must not be empty"
        (item,) = stored(view).items()
        assert (item.title, item.notes) == ("Fixed", "long notes\nkept")  # the notes survived the error
        assert not bn.message_boxes

    def test_invalid_input_then_cancel_stores_nothing(self, plugin, view):
        bn.queue_answers("get_form_input", form(title="ok", labels="bad\tlabel"))
        plugin.add_general_item(view)
        assert len(form_calls()) == 2 and "U+0009" in form_calls()[1][1][0]
        assert len(stored(view)) == 0 and not bn.message_boxes

    def test_overlong_title_is_explained(self, plugin, view):
        bn.queue_answers("get_form_input", form(title="x" * 300))
        plugin.add_general_item(view)
        assert form_calls()[1][1][0] == "Please correct this: title is 300 characters long; the limit is 256"

    def test_add_item_for_function(self, plugin, view):
        bn.queue_answers("get_form_input", form(title="Reverse it", status=1))
        plugin.add_item_for_function(view, view.get_function_at(0x400200))
        item = stored(view).items()[0]
        assert (item.addr, item.func_addr, item.status) == (0x400200, 0x400200, Status.IN_PROGRESS)
        assert bn.interaction_calls[-1][1][0] == "Work List: Add Item for helper"

    def test_add_general_item(self, plugin, view):
        bn.queue_answers("get_form_input", form(title="Write report"))
        plugin.add_general_item(view)
        item = stored(view).items()[0]
        assert item.addr is None and item.func_addr is None
        assert "Address (hex or symbol, empty for none)" not in form_calls()[0][1]

    def test_defaults_come_from_settings(self, plugin, view):
        settings = bn.Settings()
        settings.set_string(plugin.SETTING_DEFAULT_OWNER, " carol ")
        settings.set_string(plugin.SETTING_DEFAULT_PRIORITY, "critical")
        bn.queue_answers("get_form_input", form(title="Defaults"))
        plugin.add_general_item(view)
        item = stored(view).items()[0]
        assert item.owner == "carol" and item.priority is Priority.CRITICAL
        settings.set_string(plugin.SETTING_DEFAULT_PRIORITY, "bogus")
        bn.queue_answers("get_form_input", form(title="Fallback"))
        plugin.add_general_item(view)
        assert stored(view).items()[1].priority is Priority.MEDIUM

    def test_odd_form_results_fall_back_to_defaults(self, plugin, view):
        bn.queue_answers("get_form_input", {"Title (required)": b"bytes title", "Status": 99, "Priority": None, "Owner": None, "Notes": None})
        plugin.add_general_item(view)
        item = stored(view).items()[0]
        assert (item.title, item.status, item.priority, item.owner, item.notes) == ("bytes title", Status.TODO, Priority.MEDIUM, "", "")

    def test_tags_are_on_by_default(self, plugin, view):
        assert bn.Settings().get_bool(plugin.SETTING_TAG_OPEN_ITEMS) is True
        bn.queue_answers("get_form_input", form(title="Tagged"))
        plugin.add_item_here(view, 0x400110)
        tags = our_tags(view)
        assert len(tags) == 1 and tags[0][0] == 0x400110 and "Tagged" in tags[0][1]
        # Inside a function the tag is an address tag of that function (shown inline in code views).
        assert list(view._address_tags) == [(0x400100, 0x400110)] and view.get_tags() == []
        bn.queue_answers("get_form_input", form(title="Untagged general item"))
        plugin.add_general_item(view)
        assert len(our_tags(view)) == 1

    def test_tags_can_be_turned_off(self, plugin, view):
        bn.Settings().set_bool(plugin.SETTING_TAG_OPEN_ITEMS, False)
        bn.queue_answers("get_form_input", form(title="Plain"), form(title="Second"))
        plugin.add_item_here(view, 0x400110)
        plugin.add_item_here(view, 0x400120)
        assert our_tags(view) == []
        assert len(bn.log.find("info", "Tip: turn on Settings > Work List > Update Tags Automatically")) == 1

    def test_first_change_in_a_session_repairs_every_tag(self, plugin, view):
        put(view, make_item("old", "Untagged so far", addr=0x400210))
        adapter.sync_tags(view, [make_item("gone", "Stale", addr=0x400300)])  # a stale tag (e.g. after undo)
        bn.queue_answers("get_form_input", form(title="New"), form(title="Newer"))
        plugin.add_item_here(view, 0x400110)
        assert [addr for addr, _ in our_tags(view)] == [0x400110, 0x400210]
        adapter.sync_tags(view, [make_item("gone", "Stale", addr=0x400300)], [0x400300])
        plugin.add_item_here(view, 0x400120)  # later changes touch only their own addresses
        assert [addr for addr, _ in our_tags(view)] == [0x400110, 0x400120, 0x400210, 0x400300]


# ------------------------------------------------------------------ editing


class TestEditing:
    def test_edit_item_here(self, plugin, view):
        put(view, make_item("a1", "Old", addr=0x400110, labels=["x"]))
        bn.queue_answers("get_form_input", form(title="New", status=2, labels="y, z"))
        plugin.edit_item_here(view, 0x400110)
        item = stored(view).get("a1")
        assert (item.title, item.status, item.labels) == ("New", Status.DONE, ["y", "z"])
        assert item.updated > item.created
        assert form_calls()[0][1] == [
            "Title (required)",
            "Address (hex or symbol, empty for none)",
            "Status",
            "Priority",
            "Owner",
            "Labels (comma-separated)",
            "Notes",
        ]

    def test_form_is_prefilled(self, plugin, view, monkeypatch):
        put(view, make_item("a1", "Old", addr=0x400110, status="in_progress", priority="low", owner="o", labels=["b", "a"], notes="n"))
        seen = {}
        original = bn.get_form_input

        def capture(fields, title):
            seen.update({field.prompt: field.default for field in fields})
            return original(fields, title)

        monkeypatch.setattr(bn, "get_form_input", capture)
        plugin.edit_item_here(view, 0x400110)  # cancelled
        assert seen == {
            "Title (required)": "Old",
            "Address (hex or symbol, empty for none)": "0x400110",
            "Status": 1,
            "Priority": 0,
            "Owner": "o",
            "Labels (comma-separated)": "a, b",
            "Notes": "n",
        }

    def test_unchanged_edit_does_not_write(self, plugin, view):
        put(view, make_item("a1", "Same", addr=0x400110))
        writes = len(view.metadata_writes)
        bn.queue_answers("get_form_input", {"Title (required)": "Same"})
        plugin.edit_item_here(view, 0x400110)
        assert len(view.metadata_writes) == writes

    def test_edit_moves_the_item_and_its_tag(self, plugin, view):
        put(view, make_item("a1", "Movable", addr=0x400110, func_addr=0x400100))
        bn.queue_answers("get_form_input", form(title="Movable", address="0x400210"))
        plugin.edit_item(view)
        item = stored(view).get("a1")
        assert (item.addr, item.func_addr) == (0x400210, 0x400200)  # the function follows the address
        assert [addr for addr, _ in our_tags(view)] == [0x400210]
        created = item.created
        bn.queue_answers("get_form_input", form(title="Movable", address=""))
        plugin.edit_item(view)
        item = stored(view).get("a1")
        assert (item.addr, item.func_addr, item.created) == (None, None, created)  # same id and history
        assert our_tags(view) == []

    def test_edit_accepts_symbols_and_expressions(self, plugin, view):
        put(view, make_item("a1", "Item", addr=0x400110))
        bn.queue_answers("get_form_input", form(title="Item", address="helper+8"))
        plugin.edit_item(view)
        item = stored(view).get("a1")
        assert (item.addr, item.func_addr) == (0x400208, 0x400200)
        bn.queue_answers("get_form_input", form(title="Item", address="$+0x10"))  # $ is the current address
        plugin.edit_item(view)
        assert stored(view).get("a1").addr == 0x400218

    def test_edit_rejects_a_bad_address_and_keeps_the_input(self, plugin, view):
        put(view, make_item("a1", "Item", addr=0x400110))
        bn.queue_answers("get_form_input", form(title="Renamed", address="zz"), form(address="0x400120"))
        plugin.edit_item(view)
        assert form_calls()[1][1][0] == "Please correct this: address 'zz' is not a hexadecimal address, symbol or expression"
        item = stored(view).get("a1")
        assert (item.title, item.addr) == ("Renamed", 0x400120)  # the title typed the first time was kept

    def test_choose_between_items_at_one_address(self, plugin, view):
        put(view, make_item("a1", "First", addr=0x400110, priority="low"), make_item("b2", "Second", addr=0x400110, priority="high", labels=["x"]))
        bn.queue_answers("get_choice_input", 1)  # ordered by priority: Second, First
        bn.queue_answers("get_form_input", form(title="First edited"))
        plugin.edit_item_here(view, 0x400110)
        assert stored(view).get("a1").title == "First edited"
        choices = bn.interaction_calls[0][1][2]
        assert choices == ["b2  [To do, High] Second @ 0x400110 in main  #x", "a1  [To do, Low] First @ 0x400110 in main"]

    def test_non_latin_choices_fall_back_to_escapes_without_qt(self, plugin, view, no_qt):
        put(view, make_item("a1", "\u4e2d\u6587", addr=0x400110), make_item("b2", "caf\xe9", addr=0x400110))
        plugin.edit_item_here(view, 0x400110)  # choice cancelled
        assert bn.interaction_calls[0][1][2] == [
            "a1  [To do, Medium] \\u4e2d\\u6587 @ 0x400110 in main",
            "b2  [To do, Medium] caf\xe9 @ 0x400110 in main",
        ]

    def test_non_latin_choices_use_the_unicode_dialog(self, plugin, view, monkeypatch, ui_module):
        seen = {}

        class QInputDialog:
            @staticmethod
            def getItem(parent, title, prompt, items, current, editable):
                seen.update(title=title, prompt=prompt, items=list(items), editable=editable)
                return items[1], True

        widgets = types.ModuleType("PySide6.QtWidgets")
        widgets.QInputDialog = QInputDialog
        monkeypatch.setitem(sys.modules, "PySide6", types.ModuleType("PySide6"))
        monkeypatch.setitem(sys.modules, "PySide6.QtWidgets", widgets)
        put(view, make_item("a1", "\u4e2d\u6587", addr=0x400110), make_item("b2", "\u65e5\u672c", addr=0x400110))
        bn.queue_answers("get_form_input", form(title="edited"))
        plugin.edit_item_here(view, 0x400110)
        assert seen["items"][0] == "a1  [To do, Medium] \u4e2d\u6587 @ 0x400110 in main" and seen["editable"] is False
        assert stored(view).get("b2").title == "edited"
        assert not choice_calls()  # the charmap-encoded choice input was not used

    def test_unicode_dialog_cancel_and_duplicates(self, plugin, monkeypatch, ui_module):
        calls = []

        class QInputDialog:
            @staticmethod
            def getItem(parent, title, prompt, items, current, editable):
                calls.append(list(items))
                return ("", False) if len(calls) == 1 else (items[1], True)

        widgets = types.ModuleType("PySide6.QtWidgets")
        widgets.QInputDialog = QInputDialog
        monkeypatch.setitem(sys.modules, "PySide6.QtWidgets", widgets)
        with pytest.raises(plugin._Cancelled):
            plugin._ask_choice("p", "t", ["\u4e2d", "\u4e2d"])
        assert plugin._ask_choice("p", "t", ["\u4e2d", "\u4e2d"]) == 1
        assert calls[1] == ["\u4e2d", "\u4e2d (2)"]

    def test_unicode_dialog_needs_the_ui_thread(self, plugin, monkeypatch, no_qt):
        monkeypatch.setattr(bn, "is_main_thread", lambda: False)
        assert plugin._qt_choice("p", "t", ["\u4e2d"]) is plugin._NOT_SHOWN
        monkeypatch.setattr(bn, "is_main_thread", lambda: (_ for _ in ()).throw(RuntimeError("x")))
        assert plugin._on_ui_thread() is False
        bn.set_ui_enabled(False)
        assert plugin._qt_choice("p", "t", ["\u4e2d"]) is plugin._NOT_SHOWN

    def test_unicode_dialog_imports_binaryninjaui_before_pyside6(self, plugin, monkeypatch):
        looked_up = []

        class Widgets(types.ModuleType):
            def __getattr__(self, name):  # only called for names the module lacks
                looked_up.append(name)
                raise AttributeError(name)

        monkeypatch.setitem(sys.modules, "PySide6.QtWidgets", Widgets("PySide6.QtWidgets"))
        monkeypatch.setitem(sys.modules, "binaryninjaui", None)  # not importable
        assert plugin._qt_choice("p", "t", ["\u4e2d"]) is plugin._NOT_SHOWN
        assert looked_up == []  # PySide6 was not touched without binaryninjaui
        monkeypatch.setitem(sys.modules, "binaryninjaui", types.ModuleType("binaryninjaui"))
        assert plugin._qt_choice("p", "t", ["\u4e2d"]) is plugin._NOT_SHOWN
        assert "QInputDialog" in looked_up  # with binaryninjaui loaded, PySide6 comes next

    def test_failing_unicode_dialog_falls_back(self, plugin, monkeypatch, ui_module):
        class QInputDialog:
            @staticmethod
            def getItem(*args):
                raise RuntimeError("no application")

        widgets = types.ModuleType("PySide6.QtWidgets")
        widgets.QInputDialog = QInputDialog
        monkeypatch.setitem(sys.modules, "PySide6.QtWidgets", widgets)
        bn.queue_answers("get_choice_input", 0)
        assert plugin._ask_choice("p", "t", ["\u4e2d"]) == 0
        assert choice_calls()[0][2] == ["\\u4e2d"]

    def test_no_item_here(self, plugin, view):
        plugin.edit_item_here(view, 0x400110)
        assert "there is no matching work item" in last_box()["text"]
        put(view, make_item("a1", "Somewhere else", addr=0x400110))
        plugin.delete_item_here(view, 0x400900)  # outside every function
        assert "there is no matching work item" in last_box()["text"]

    def test_items_of_the_function_are_offered_where_no_item_is(self, plugin, view):
        # IL views report statement addresses that can differ from the instruction of the item.
        put(view, make_item("a1", "In main", addr=0x400110, func_addr=0x400100), make_item("b2", "Elsewhere", addr=0x400210))
        assert plugin._has_item_near(view, 0x400150) is True
        assert plugin._has_item_near(view, 0x400900) is False
        bn.queue_answers("get_choice_input", 2)
        plugin.set_status_here(view, 0x400150)
        assert stored(view).get("a1").status is Status.DONE

    def test_edit_item_from_a_large_list(self, plugin, view):
        put(view, *[make_item(f"i{n:02d}", f"Item {n}") for n in range(25)])
        bn.queue_answers("get_large_choice_input", 3)
        bn.queue_answers("get_form_input", form(title="Picked"))
        plugin.edit_item(view)
        assert bn.interaction_calls[0][0] == "get_large_choice_input"
        assert sum(1 for item in stored(view) if item.title == "Picked") == 1

    def test_out_of_range_choice_cancels(self, plugin, view):
        put(view, make_item("a1", "A"), make_item("b2", "B"))
        bn.queue_answers("get_choice_input", 7)
        plugin.edit_item(view)
        assert not any(call[0] == "get_form_input" for call in bn.interaction_calls)

    def test_set_status_here(self, plugin, view):
        put(view, make_item("a1", "Task", addr=0x400110))
        bn.queue_answers("get_choice_input", 2)
        plugin.set_status_here(view, 0x400110)
        assert stored(view).get("a1").status is Status.DONE
        assert bn.interaction_calls[0][1][2] == ["To do", "In progress", "Done", "Won't fix"]
        assert bn.interaction_calls[0][1][0] == 'New status for a1 "Task" at 0x400110 in main (now To do):'
        assert bn.log.find("info", "work item a1 is now done")

    def test_set_status_from_the_whole_list(self, plugin, view):
        put(view, make_item("a1", "General"), make_item("b2", "Other"))
        bn.queue_answers("get_choice_input", 1, 3)
        plugin.set_status(view)
        assert stored(view).get("b2").status is Status.WONTFIX

    def test_set_status_to_the_same_value(self, plugin, view):
        put(view, make_item("a1", "Task", addr=0x400110))
        writes = len(view.metadata_writes)
        bn.queue_answers("get_choice_input", 0)
        plugin.set_status_here(view, 0x400110)
        assert len(view.metadata_writes) == writes

    def test_set_status_updates_tags(self, plugin, view):
        put(view, make_item("a1", "Task", addr=0x400110))
        adapter.sync_tags(view, stored(view).items())
        bn.queue_answers("get_choice_input", 2)
        plugin.set_status_here(view, 0x400110)
        assert our_tags(view) == []  # done items carry no tag

    def test_set_status_of_items_in_function(self, plugin, view):
        put(
            view,
            make_item("a1", "One", addr=0x400110, func_addr=0x400100),
            make_item("b2", "Two", addr=0x400120),  # in main's range, no function recorded
            make_item("c3", "Three", addr=0x400210),
        )
        func = view.get_function_at(0x400100)
        bn.queue_answers("get_choice_input", 2)
        plugin.set_status_in_function(view, func)  # the confirmation defaults to No
        assert "Set 2 work items in main to Done?" in last_box()["text"]
        assert all(item.status is Status.TODO for item in stored(view))
        bn.queue_answers("get_choice_input", 2)
        bn.queue_answers("show_message_box", bn.MessageBoxButtonResult.YesButton)
        plugin.set_status_in_function(view, func)
        assert [item.status for item in stored(view)] == [Status.DONE, Status.DONE, Status.TODO]
        bn.queue_answers("get_choice_input", 2)
        plugin.set_status_in_function(view, func)
        assert "Every work item in main is already done." in last_box()["text"]
        plugin.set_status_in_function(view, view.get_function_at(0x400220))
        assert "there are no work items in inner" in last_box()["text"]

    def test_set_status_of_one_item_in_function_needs_no_confirmation(self, plugin, view):
        put(view, make_item("a1", "One", addr=0x400110))
        bn.queue_answers("get_choice_input", 1)
        plugin.set_status_in_function(view, view.get_function_at(0x400100))
        assert stored(view).get("a1").status is Status.IN_PROGRESS and not bn.message_boxes

    def test_move_item_here(self, plugin, view):
        put(view, make_item("a1", "Was general"), make_item("b2", "Already here", addr=0x400210))
        plugin.move_item_here(view, 0x400210)  # cancelled: the choice is shown even for one candidate
        assert stored(view).get("a1").addr is None
        assert choice_calls()[0][:2] == ("Work item to move to 0x400210:", "Work List: Move Item")
        assert choice_calls()[0][2] == ["a1  [To do, Medium] Was general"]
        bn.queue_answers("get_choice_input", 0)
        plugin.move_item_here(view, 0x400210)
        item = stored(view).get("a1")
        assert (item.addr, item.func_addr) == (0x400210, 0x400200)
        assert bn.log.find("info", "moved work item a1 to 0x400210")
        assert [addr for addr, _ in our_tags(view)] == [0x400210, 0x400210]

    def test_delete_item_here(self, plugin, view):
        put(view, make_item("a1", "Doomed <b>", addr=0x400110))
        plugin.delete_item_here(view, 0x400110)  # the confirmation defaults to No
        assert len(stored(view)) == 1
        assert last_box()["text"] == "<p>Delete work item a1 &quot;Doomed &lt;b&gt;&quot;?<br>This cannot be undone.</p>"
        bn.queue_answers("show_message_box", bn.MessageBoxButtonResult.YesButton)
        plugin.delete_item_here(view, 0x400110)
        assert len(stored(view)) == 0
        assert bn.log.find("info", "deleted work item a1")

    def test_delete_item_from_the_list(self, plugin, view):
        put(view, make_item("a1", "A"), make_item("b2", "B"))
        bn.queue_answers("get_choice_input", 0)
        bn.queue_answers("show_message_box", bn.MessageBoxButtonResult.YesButton)
        plugin.delete_item(view)
        assert stored(view).ids() == ["b2"]

    def test_by_id_actions(self, plugin, view):
        put(view, make_item("a1", "A", addr=0x400110), make_item("b2", "B"))
        plugin.set_status_by_id(view, "a1", Status.IN_PROGRESS)
        assert stored(view).get("a1").status is Status.IN_PROGRESS
        bn.queue_answers("get_form_input", form(title="A2"))
        plugin.edit_item_by_id(view, "a1")
        assert stored(view).get("a1").title == "A2"
        bn.queue_answers("show_message_box", bn.MessageBoxButtonResult.YesButton)
        plugin.delete_item_by_id(view, "b2")
        assert stored(view).ids() == ["a1"]

    def test_remove_done_items(self, plugin, view):
        plugin.remove_done_items(view)
        assert "There are no done or won't-fix work items." in last_text()
        put(view, make_item("a1", "Open"), make_item("b2", "Done", status="done"), make_item("c3", "No", status="wontfix"))
        plugin.remove_done_items(view)  # declined
        assert len(stored(view)) == 3
        assert "Remove 2 done or won't-fix work items?" in last_text()
        bn.queue_answers("show_message_box", bn.MessageBoxButtonResult.YesButton)
        plugin.remove_done_items(view)
        assert stored(view).ids() == ["a1"] and "Removed 2 work items." in last_box()["text"]
        ((_, backup),) = adapter.list_backups(view)
        assert [item.id for item in adapter.read_stored(view, backup).items] == ["a1", "b2", "c3"]

    def test_refresh_function_links(self, plugin, view):
        put(
            view,
            make_item("a1", "No function yet", addr=0x400110),
            make_item("b2", "Wrong function", addr=0x400210, func_addr=0x400100),
            make_item("c3", "Right", addr=0x400120, func_addr=0x400100),
            make_item("d4", "General"),
            make_item("e5", "Function gone", addr=0x400900, func_addr=0x400900),
        )
        plugin.refresh_function_links(view)
        got = {item.id: item.func_addr for item in stored(view)}
        assert got == {"a1": 0x400100, "b2": 0x400200, "c3": 0x400100, "d4": None, "e5": None}
        assert "Updated the function of 3 work items." in last_box()["text"]
        plugin.refresh_function_links(view)
        assert "Every work item already has the right function." in last_box()["text"]


# --------------------------------------------------------------- navigation


class TestNavigation:
    def test_go_to_item(self, plugin, view):
        put(view, make_item("a1", "General"), make_item("b2", "Located", addr=0x400210))
        plugin.go_to_item(view)  # only one item has an address
        assert view.navigations == [(view.view, 0x400210)]
        assert plugin._has_located_items(view) is True

    def test_go_to_item_without_located_items(self, plugin, view):
        put(view, make_item("a1", "General"))
        assert plugin._has_located_items(view) is False
        plugin.go_to_item(view)
        assert "no work item has an address" in last_box()["text"]

    def test_next_and_previous_open_item(self, plugin, view):
        put(
            view,
            make_item("a1", "One", addr=0x400110),
            make_item("b2", "Two", addr=0x400200),
            make_item("c3", "Done", addr=0x400300, status="done"),
            make_item("d4", "Three", addr=0x400400),
        )
        plugin.next_open_item(view, 0x400110)
        plugin.next_open_item(view, 0x400200)
        plugin.next_open_item(view, 0x400400)  # wraps around
        plugin.previous_open_item(view, 0x400110)  # wraps around
        plugin.previous_open_item(view, 0x400400)
        assert [addr for _, addr in view.navigations] == [0x400200, 0x400400, 0x400110, 0x400400, 0x400200]
        assert len(bn.log.find("info", "wrapped around")) == 2

    def test_navigation_without_ui(self, plugin, view, monkeypatch):
        put(view, make_item("a1", "One", addr=0x400110))
        monkeypatch.setattr(view, "navigate", lambda name, addr: False)
        plugin.next_open_item(view, 0x400000)
        assert "The next open work item is at 0x400110." in last_box()["text"]
        plugin.go_to_item(view)
        assert "Work item a1 is at 0x400110." in last_box()["text"]
        monkeypatch.setattr(view, "navigate", lambda name, addr: (_ for _ in ()).throw(RuntimeError("x")))
        assert adapter.navigate(view, 1) is False

    def test_no_open_items_to_step_to(self, plugin, view):
        put(view, make_item("a1", "Done", addr=0x400110, status="done"))
        plugin.previous_open_item(view, 0x400200)
        assert "no open work item has an address" in last_box()["text"]


# ------------------------------------------------------------------ reports


class TestReports:
    def test_show_work_list(self, plugin, view):
        put(
            view,
            make_item("a1", "Done thing", addr=0x400300, status="done"),
            make_item("b2", "Urgent", addr=0x400110, func_addr=0x400100, priority="critical"),
            make_item("c3", "Normal", addr=0x400200),
        )
        plugin.show_work_list(view)
        report = bn.reports[-1]
        assert report["view"] is view and report["title"] == "Work List: sample.exe"
        rows = [line for line in report["contents"].split("\n") if line.startswith("| `")]
        assert [row.split(" | ")[0] for row in rows] == ["| `b2`", "| `c3`", "| `a1`"]
        assert "[main](binaryninja://?expr=0x400100)" in report["contents"]
        assert "[`0x400110` main+0x10](binaryninja://?expr=0x400110)" in report["contents"]
        # c3 has no recorded function: it is resolved from its address for display.
        assert "[helper](binaryninja://?expr=0x400200)" in rows[1]
        assert report["plaintext"].startswith("Work List: sample.exe: 3 items")

    def test_empty_reports_say_why(self, plugin, view):
        plugin.show_work_list(view)
        assert "No work items yet." in bn.reports[-1]["contents"]
        put(view, make_item("a1", "Done", status="done"))
        plugin.show_open_items(view)
        assert "No open work items. (1 item done or won't fix.)" in bn.reports[-1]["contents"]
        plugin.show_function_items(view, view.get_function_at(0x400100))
        assert "No work items in main." in bn.reports[-1]["contents"]
        bn.queue_answers("get_text_line_input", "nothing")
        plugin.search_items(view)
        assert 'No work items match "nothing".' in bn.reports[-1]["contents"]
        assert 'No work items match "nothing".' in bn.reports[-1]["plaintext"]

    def test_data_addresses_show_their_symbol(self, plugin, view):
        view.define_user_symbol(bn.FakeSymbol(bn.SymbolType.DataSymbol, 0x400800, "g_config"))
        put(view, make_item("a1", "Config", addr=0x400800))
        plugin.show_work_list(view)
        assert "[`0x400800` g\\_config](binaryninja://?expr=0x400800)" in bn.reports[-1]["contents"]

    def test_report_rows_are_limited(self, plugin, view, monkeypatch):
        monkeypatch.setattr(plugin, "REPORT_ROW_LIMIT", 2)
        put(view, *[make_item(f"i{n}", f"Item {n}", notes=f"note {n} at 0x400110") for n in range(5)])
        plugin.show_work_list(view)
        contents = bn.reports[-1]["contents"]
        assert sum(1 for line in contents.split("\n") if line.startswith("| `")) == 2
        assert "Only the first 2 of 5 items are listed." in contents and contents.count("### `") == 2
        assert "Addresses in the notes: [`0x400110`](binaryninja://?expr=0x400110)" in contents
        assert "... and 3 more items" in bn.reports[-1]["plaintext"]

    def test_reports_cut_long_notes(self, plugin, view, monkeypatch):
        monkeypatch.setattr(plugin, "REPORT_NOTE_LIMIT", 10)
        put(view, make_item("a1", "Long", notes="x" * 50))
        plugin.show_work_list(view)
        contents = bn.reports[-1]["contents"]
        assert "\n" + "x" * 10 + "\n" in contents and "x" * 11 not in contents
        assert "... (40 more characters; export the list to read them)" in contents

    def test_show_open_items(self, plugin, view):
        put(view, make_item("a1", "Done", status="done"), make_item("b2", "Open"), make_item("c3", "Busy", status="in_progress"))
        plugin.show_open_items(view)
        contents = bn.reports[-1]["contents"]
        assert "`b2`" in contents and "`c3`" in contents and "`a1`" not in contents
        assert bn.reports[-1]["title"] == "Open Work Items: sample.exe"

    def test_show_items_in_function(self, plugin, view):
        put(
            view,
            make_item("a1", "In main", addr=0x400110, func_addr=0x400100),
            make_item("b2", "Elsewhere", addr=0x400210, func_addr=0x400200),
            make_item("c3", "In main without link", addr=0x400150),
        )
        plugin.show_function_items(view, view.get_function_at(0x400100))
        contents = bn.reports[-1]["contents"]
        assert "`a1`" in contents and "`c3`" in contents and "`b2`" not in contents
        assert bn.reports[-1]["title"] == "Work Items in main: sample.exe"

    def test_show_items_in_selection(self, plugin, view):
        put(view, make_item("a1", "In", addr=0x400110), make_item("b2", "Out", addr=0x400210), make_item("c3", "General"))
        plugin.show_selection_items(view, 0x400100, 0x100)
        contents = bn.reports[-1]["contents"]
        assert "`a1`" in contents and "`b2`" not in contents
        assert bn.reports[-1]["title"] == "Work Items in 0x400100-0x400200: sample.exe"
        plugin.show_selection_items(view, 0x400500, 0)
        assert "No work items between 0x400500 and 0x400501." in bn.reports[-1]["contents"]

    def test_search(self, plugin, view):
        put(view, make_item("a1", "Decrypt config"), make_item("b2", "Parse config", notes="xor"))
        bn.queue_answers("get_text_line_input", "config XOR")
        plugin.search_items(view)
        contents = bn.reports[-1]["contents"]
        assert "`b2`" in contents and "`a1`" not in contents
        assert bn.reports[-1]["title"] == "Work Items Matching 'config XOR': sample.exe"
        bn.queue_answers("get_text_line_input", "   ")
        plugin.search_items(view)
        plugin.search_items(view)  # cancelled prompt
        assert len(bn.reports) == 1

    def test_search_finds_function_names_status_and_priority(self, plugin, view):
        put(
            view,
            make_item("a1", "First", addr=0x400110),  # in main, function resolved from the address
            make_item("b2", "Second", addr=0x400210, func_addr=0x400200, priority="high", labels=["crypto"]),
            make_item("c3", "Third", status="in_progress", owner="alice"),
        )
        for query, expected in [
            ("main", ["a1"]),
            ("high", ["b2"]),
            ("in progress", ["c3"]),
            ("fn:help", ["b2"]),
            ("label:crypto priority:high+", ["b2"]),
            ("owner:alice status:open", ["c3"]),
            ("owner:-", ["a1", "b2"]),
        ]:
            bn.queue_answers("get_text_line_input", query)
            plugin.search_items(view)
            rows = [line.split(" | ")[0][3:-1] for line in bn.reports[-1]["contents"].split("\n") if line.startswith("| `")]
            assert sorted(rows) == expected, query

    def test_search_looks_up_function_names_only_where_needed(self, plugin, view, monkeypatch):
        items = [make_item(f"d{n}", f"Done {n}", addr=0x400110, status="done") for n in range(30)]
        items += [make_item("o1", "Open one", addr=0x400110), make_item("o2", "Open two", addr=0x400210)]
        put(view, *items)
        looked_up: list[list[str]] = []
        real = adapter.resolve_functions

        def counting(bv, wanted):
            looked_up.append([item.id for item in wanted])
            return real(bv, wanted)

        monkeypatch.setattr(adapter, "resolve_functions", counting)

        def search(query):
            looked_up.clear()
            bn.queue_answers("get_text_line_input", query)
            plugin.search_items(view)
            rows = [line.split(" | ")[0][3:-1] for line in bn.reports[-1]["contents"].split("\n") if line.startswith("| `")]
            return sorted(rows)

        # No fn: and no words: names are looked up only for the report rows.
        assert search("status:open") == ["o1", "o2"]
        assert [sorted(ids) for ids in looked_up] == [["o1", "o2"]]
        # fn: or words: only the items the other criteria let through are looked up.
        assert search("status:open fn:main") == ["o1"]
        assert [sorted(ids) for ids in looked_up] == [["o1", "o2"], ["o1"]]
        assert search("status:open help") == ["o2"]
        assert [sorted(ids) for ids in looked_up] == [["o1", "o2"], ["o2"]]
        # Nothing else narrows the search: every item is looked up.
        assert search("fn:main") == sorted(["o1"] + [f"d{n}" for n in range(30)])
        assert len(looked_up[0]) == len(items)

    def test_search_syntax_errors_are_explained(self, plugin, view):
        put(view, make_item("a1", "x"))
        bn.queue_answers("get_text_line_input", "status:paused")
        plugin.search_items(view)
        assert "unknown status 'paused'" in last_text() and "Search syntax" in last_text()

    def test_filter_form_builds_a_search(self, plugin, view):
        put(
            view,
            make_item("a1", "Mine", owner="alice", labels=["crypto"], priority="high"),
            make_item("b2", "Theirs", owner="bob", labels=["crypto"]),
            make_item("c3", "Unassigned"),
        )
        bn.queue_answers(
            "get_form_input",
            {"Status": 1, "Priority": 2, "Owner (empty: anyone, -: unassigned)": "alice", "Labels (comma-separated, all must match)": "crypto"},
        )
        plugin.filter_items(view)
        report = bn.reports[-1]
        assert report["title"] == "Work Items Matching 'status:open priority:high+ owner:alice label:crypto': sample.exe"
        assert "`a1`" in report["contents"] and "`b2`" not in report["contents"]
        bn.queue_answers("get_form_input", {"Status": 0, "Owner (empty: anyone, -: unassigned)": "-", "Function name contains": " ", "Words": "unassigned"})
        plugin.filter_items(view)
        assert bn.reports[-1]["title"] == "Work Items Matching 'owner:- unassigned': sample.exe"
        bn.queue_answers("get_form_input", {"Status": 0})
        plugin.filter_items(view)  # no criteria: the whole list
        assert bn.reports[-1]["title"] == "Work List: sample.exe"
        plugin.filter_items(view)  # cancelled
        assert len(bn.reports) == 3

    def test_filter_form_with_a_bad_label(self, plugin, view):
        put(view, make_item("a1", "x"))
        bn.queue_answers("get_form_input", {"Labels (comma-separated, all must match)": "a\tb"})
        plugin.filter_items(view)
        assert "U+0009" in last_box()["text"] and not bn.reports

    def test_show_my_items(self, plugin, view):
        put(view, make_item("a1", "Mine", owner="Alice"), make_item("b2", "Theirs", owner="bob"))
        plugin.show_my_items(view)
        assert "Default Owner (work_list.defaultOwner)" in last_box()["text"] and not bn.reports
        assert last_box()["icon"] == bn.MessageBoxIcon.InformationIcon  # a hint, not an error
        bn.Settings().set_string(plugin.SETTING_DEFAULT_OWNER, "alice")
        plugin.show_my_items(view)
        assert bn.reports[-1]["title"] == "Work Items of alice: sample.exe"
        assert "`a1`" in bn.reports[-1]["contents"] and "`b2`" not in bn.reports[-1]["contents"]
        bn.Settings().set_string(plugin.SETTING_DEFAULT_OWNER, "carol")
        plugin.show_my_items(view)
        assert "No work items are assigned to carol." in bn.reports[-1]["contents"]

    def test_show_items_with_label(self, plugin, view):
        put(view, make_item("a1", "Plain"))
        plugin.show_label_items(view)
        assert "no work item has a label" in last_box()["text"]
        put(view, make_item("a1", "One", labels=["Crypto"]), make_item("b2", "Two", labels=["crypto", "to check"]), make_item("c3", "Three"))
        bn.queue_answers("get_choice_input", 1)
        plugin.show_label_items(view)
        assert choice_calls()[-1][2] == ["Crypto", "to check"]
        assert bn.reports[-1]["title"] == "Work Items Matching 'label:\"to check\"': sample.exe"
        assert "`b2`" in bn.reports[-1]["contents"] and "`a1`" not in bn.reports[-1]["contents"]

    def test_report_without_a_view_bound_report_api(self, plugin):
        class View:
            file = bn.FakeFileMetadata("plain.bin")

            def __init__(self):
                self.metadata = {}

            def query_metadata(self, key):
                return self.metadata[key]

            def get_function_at(self, addr):
                return None

        plugin.show_work_list(View())
        assert bn.reports[-1]["view"] is None and bn.reports[-1]["title"] == "Work List: plain.bin"

    def test_newer_schema_lists_are_refused_by_every_command(self, plugin, view, tmp_path):
        newer = json.dumps({"format": "work-list", "schema": 3, "items": []})
        view.store_metadata(adapter.METADATA_KEY, newer)
        bn.queue_answers("get_form_input", {"Title (required)": "never asked"})
        plugin.add_general_item(view)
        assert "the stored work list cannot be used" in last_box()["text"]
        assert bn.pending_answers() == {"get_form_input": [{"Title (required)": "never asked"}]}  # no form shown
        plugin.show_work_list(view)
        assert "newer than the supported schema 2" in last_box()["text"] and not bn.reports
        bn.queue_answers("get_save_filename_input", str(tmp_path / "out.json"))
        plugin.EXPORT_COMMANDS["json"](view)
        assert not (tmp_path / "out.json").exists() and adapter.merge_candidates(view) == []
        assert view.metadata_store[adapter.METADATA_KEY] == newer

    def test_unreadable_document_is_reported_once_and_marked_in_reports(self, plugin, view):
        view.store_metadata(adapter.METADATA_KEY, "garbage")
        plugin.show_work_list(view)
        warning = bn.message_boxes[0]
        assert warning["icon"] == bn.MessageBoxIcon.WarningIcon
        assert "The stored work list cannot be read" in warning["text"] and "Restore Backup..." in warning["text"]
        contents = bn.reports[-1]["contents"]
        assert "No work items yet." in contents and "**Warning:** The stored work list cannot be read" in contents
        assert bn.log.find("error", "cannot be read")
        plugin.show_work_list(view)
        assert len(bn.message_boxes) == 1  # shown once per session
        assert "**Warning:**" in bn.reports[-1]["contents"]  # but every report keeps the warning

    def test_warning_from_a_background_task_goes_to_the_main_thread(self, plugin, view, monkeypatch):
        monkeypatch.setattr(bn, "is_main_thread", lambda: False)
        view.store_metadata(adapter.METADATA_KEY, "garbage")
        plugin.sync_tags_command(view)
        warnings = [box for box in bn.message_boxes if box["icon"] == bn.MessageBoxIcon.WarningIcon]
        assert len(warnings) == 1 and len(bn.main_thread_calls) == 2  # the warning and the result

    def test_single_missing_column(self, plugin, view, tmp_path):
        local = make_item("a1", "T", notes="kept")
        put(view, local)
        adapter.save_base(view, [local])
        text = to_csv([make_item("a1", "New")]).replace(",notes,", ",").replace(",,2026", ",2026")
        bn.queue_answers("get_open_filename_input", _write(tmp_path, "nonotes.csv", text))
        bn.queue_answers("show_message_box", bn.MessageBoxButtonResult.YesButton)
        plugin.merge_changes(view)
        assert "The file has no notes column;" in confirm_text()
        assert stored(view).get("a1").notes == "kept"

    def test_partly_readable_document_warning(self, plugin, view):
        document = {"format": "work-list", "schema": 2, "items": [{"id": "ok", "title": "fine"}, {"id": "bad", "title": ""}]}
        view.store_metadata(adapter.METADATA_KEY, json.dumps(document))
        plugin.show_open_items(view)
        assert "1 stored work item cannot be read and are left out" in bn.message_boxes[0]["text"]
        assert "Warning: 1 stored work item cannot be read" in bn.reports[-1]["plaintext"]


# --------------------------------------------------------------- tags/tasks


class TestBackgroundCommands:
    def test_sync_tags(self, plugin, view):
        put(view, make_item("a1", "Open", addr=0x400110), make_item("b2", "Far away", addr=0x10))
        plugin.sync_tags_command(view)
        task = bn.BackgroundTaskThread.started[-1]
        assert task.finished and task.error is None
        assert [addr for addr, _ in our_tags(view)] == [0x400110]
        assert "Added 1 tag and removed 0 tags; 0 addresses already up to date." in last_box()["text"]
        assert "1 address skipped" in last_box()["text"]
        assert bn.main_thread_calls  # the message is shown on the main thread
        assert not adapter.session_lock(view).locked()

    def test_sync_tags_without_skipped_addresses(self, plugin, view):
        put(view, make_item("a1", "Open", addr=0x400110))
        plugin.sync_tags_command(view)
        plugin.sync_tags_command(view)
        assert last_box()["text"] == "<p>Added 0 tags and removed 0 tags; 1 address already up to date.</p>"

    def test_lock_is_released_only_once(self, plugin, view):
        lock = adapter.session_lock(view)
        lock.acquire()
        task = plugin._SyncTagsTask(view, lock)
        task.release_lock()
        task.release_lock()  # a second call must not release someone else's lock
        assert not lock.locked()

    def test_sync_tags_cancelled(self, plugin, view):
        put(view, *[make_item(f"i{n}", "T", addr=0x400100 + n) for n in range(4)])
        bn.BackgroundTaskThread.cancel_after_updates = 2
        plugin.sync_tags_command(view)
        assert our_tags(view) == [] and not bn.message_boxes
        assert bn.log.find("info", "Sync Tags cancelled")
        assert not adapter.session_lock(view).locked()

    def test_sync_tags_can_be_cancelled_while_reading_the_tags(self, plugin, view, monkeypatch):
        put(view, *[make_item(f"i{n:02d}", "T", addr=0x400100 + n) for n in range(40)])
        placed = []
        real = adapter._placement
        monkeypatch.setattr(adapter, "_placement", lambda bv, addr: placed.append(addr) or real(bv, addr))
        bn.BackgroundTaskThread.cancel_after_updates = 3
        plugin.sync_tags_command(view)
        task = bn.BackgroundTaskThread.started[-1]
        assert bn.log.find("info", "Sync Tags cancelled") and our_tags(view) == [] and not bn.message_boxes
        assert len(placed) == 3 < 40  # cancelled before every tag was read
        assert task.progress_history[1:] == [f"Work List: updating tags ({percent}%)" for percent in (0, 1, 2)]

    def test_busy(self, plugin, view):
        lock = adapter.session_lock(view)
        lock.acquire()
        try:
            plugin.sync_tags_command(view)
            assert "still running" in last_box()["text"]
            bn.queue_answers("get_form_input", form(title="x"))
            plugin.add_general_item(view)
            assert "still running" in last_box()["text"]
        finally:
            lock.release()
        assert len(stored(view)) == 0

    def test_task_errors_are_reported_and_release_the_lock(self, plugin, view, monkeypatch):
        monkeypatch.setattr(adapter, "sync_tags", lambda *a, **k: (_ for _ in ()).throw(OSError("view closed")))
        plugin.sync_tags_command(view)
        assert last_box()["text"] == "<p>Sync Tags: view closed</p>"
        monkeypatch.setattr(adapter, "sync_tags", lambda *a, **k: (_ for _ in ()).throw(KeyError("boom")))
        plugin.sync_tags_command(view)
        assert "Sync Tags failed unexpectedly" in last_box()["text"]
        assert bn.log.find("error", "Traceback")
        assert not adapter.session_lock(view).locked()

    def test_task_start_failure_releases_the_lock(self, plugin, view, monkeypatch):
        monkeypatch.setattr(plugin._SyncTagsTask, "start", lambda self: (_ for _ in ()).throw(RuntimeError("no threads")))
        plugin.sync_tags_command(view)
        assert "failed unexpectedly: no threads" in last_box()["text"]
        assert not adapter.session_lock(view).locked()
        monkeypatch.setattr(plugin, "_SyncTagsTask", lambda bv, lock: (_ for _ in ()).throw(RuntimeError("no task")))
        plugin.sync_tags_command(view)
        assert not adapter.session_lock(view).locked()

    def test_a_task_that_cannot_start_is_finished(self, plugin, view, monkeypatch):
        created = []
        real_init = plugin._SyncTagsTask.__init__

        def init(self, *args, **kwargs):
            real_init(self, *args, **kwargs)
            created.append(self)

        monkeypatch.setattr(plugin._SyncTagsTask, "__init__", init)
        monkeypatch.setattr(plugin._SyncTagsTask, "start", lambda self: (_ for _ in ()).throw(RuntimeError("no threads")))
        plugin.sync_tags_command(view)
        (task,) = created
        assert task.finished  # not left in the task list
        assert "failed unexpectedly: no threads" in last_box()["text"]
        assert not adapter.session_lock(view).locked()
        # A finish that fails as well does not hide the start error.
        monkeypatch.setattr(plugin._SyncTagsTask, "finish", lambda self: (_ for _ in ()).throw(RuntimeError("gone")))
        plugin.sync_tags_command(view)
        assert "failed unexpectedly: no threads" in last_box()["text"] and "gone" not in last_box()["text"]
        assert not adapter.session_lock(view).locked()

    @pytest.mark.parametrize("fmt", ["csv", "json", "markdown"])
    def test_export(self, plugin, view, tmp_path, fmt):
        items = [make_item("a1", "=1+1", addr=0x400110, func_addr=0x400100), make_item("b2", "Second")]
        put(view, *items)
        path = tmp_path / f"out.{fmt}"
        bn.queue_answers("get_save_filename_input", str(path))
        plugin.EXPORT_COMMANDS[fmt](view)
        call = bn.interaction_calls[-1]
        extension = {"csv": ".csv", "json": ".json", "markdown": ".md"}[fmt]
        assert call[0] == "get_save_filename_input" and call[1][2] == "sample-work-list" + extension
        data = path.read_bytes()
        # An export never changes the merge base; mergeable formats are remembered as candidates.
        assert adapter.load_base(view) == []
        candidates = adapter.merge_candidates(view)
        if fmt == "csv":
            assert data.startswith(adapter.UTF8_BOM)
            assert from_csv(data) == items and b"'=1+1" in data
            assert [list(c.items) for c in candidates] == [items]
        elif fmt == "json":
            assert from_json(data) == items
            document = json.loads(data)
            assert document["revision"] == candidates[0].revision and document["image_base"] == 0x400000
            assert "base_revision" not in document
        else:
            text = data.decode("utf-8")
            assert text.startswith("# Work List: sample.exe") and "| main |" in text
            assert "binaryninja://" not in text and candidates == []
        assert f"Exported 2 work items to {path}." in last_box()["text"]

    def test_export_without_formula_guard(self, plugin, view, tmp_path):
        bn.Settings().set_bool(plugin.SETTING_CSV_FORMULA_GUARD, False)
        put(view, make_item("a1", "=1+1"))
        bn.queue_answers("get_save_filename_input", str(tmp_path / "raw.csv"))
        plugin.EXPORT_COMMANDS["csv"](view)
        assert b"\r\na1,=1+1," in (tmp_path / "raw.csv").read_bytes()

    def test_export_cancelled_and_failing(self, plugin, view, tmp_path):
        put(view, make_item("a1", "A"))
        plugin.EXPORT_COMMANDS["json"](view)  # dialog cancelled
        assert not bn.BackgroundTaskThread.started
        bn.queue_answers("get_save_filename_input", str(tmp_path / "missing" / "out.json"))
        plugin.EXPORT_COMMANDS["json"](view)
        assert last_box()["icon"] == bn.MessageBoxIcon.ErrorIcon and "Export JSON" in last_box()["text"]
        assert adapter.merge_candidates(view) == []  # nothing written, nothing remembered
        assert not adapter.session_lock(view).locked()

    def test_export_is_cancellable_and_reports_progress(self, plugin, view, tmp_path):
        put(view, make_item("a1", "A"))
        writes = len(view.metadata_writes)
        bn.BackgroundTaskThread.cancel_after_updates = 1
        bn.queue_answers("get_save_filename_input", str(tmp_path / "out.json"))
        plugin.EXPORT_COMMANDS["json"](view)
        task = bn.BackgroundTaskThread.started[-1]
        assert task.can_cancel is True and task.progress_history[1] == "Work List: exporting JSON (loading)"
        assert bn.log.find("info", "Export JSON cancelled") and not bn.message_boxes
        assert list(tmp_path.iterdir()) == []  # no file
        assert len(view.metadata_writes) == writes and adapter.EXPORTS_METADATA_KEY not in view.metadata_store
        assert not adapter.session_lock(view).locked()
        bn.BackgroundTaskThread.cancel_after_updates = None
        bn.queue_answers("get_save_filename_input", str(tmp_path / "out.md"))
        plugin.EXPORT_COMMANDS["markdown"](view)
        phases = [text.split("(")[-1] for text in bn.BackgroundTaskThread.started[-1].progress_history[1:]]
        assert phases == ["loading)", "looking up functions)", "encoding)", "writing)"]

    @pytest.mark.parametrize("stage", ["functions", "symbols", "encoding"])
    def test_markdown_export_can_be_cancelled_while_it_works(self, plugin, view, tmp_path, monkeypatch, stage):
        # Items in main (function lookups) and outside every function (symbol lookups).
        put(view, *[make_item(f"i{n:03d}", "T", addr=0x400110 if n % 2 else 0x400900 + n) for n in range(300)])
        calls = []

        def cancel_after(count):
            calls.append(None)
            if len(calls) == count:
                bn.BackgroundTaskThread.started[-1].cancel()

        if stage == "functions":
            real_start = adapter.function_start
            monkeypatch.setattr(adapter, "function_start", lambda bv, addr: cancel_after(10) or real_start(bv, addr))
        elif stage == "symbols":
            real_symbol = view.get_symbol_at
            monkeypatch.setattr(view, "get_symbol_at", lambda addr: cancel_after(10) or real_symbol(addr))
        else:
            real_markdown = plugin.to_markdown

            def markdown(*args, **kwargs):
                cancel_after(1)
                return real_markdown(*args, **kwargs)

            monkeypatch.setattr(plugin, "to_markdown", markdown)
        bn.queue_answers("get_save_filename_input", str(tmp_path / "out.md"))
        plugin.EXPORT_COMMANDS["markdown"](view)
        assert bn.log.find("info", "Export Markdown cancelled") and not bn.message_boxes
        assert list(tmp_path.iterdir()) == []  # nothing written
        assert len(calls) <= 10 + adapter.POLL_INTERVAL  # stopped soon after the cancellation, not after 300 lookups
        assert not adapter.session_lock(view).locked()

    def test_an_export_too_large_to_remember_is_still_written(self, plugin, view, tmp_path, monkeypatch):
        put(view, make_item("a1", "A"))
        monkeypatch.setattr(adapter, "record_export", lambda bv, items: (_ for _ in ()).throw(CapacityError("too big")))
        path = tmp_path / "big.csv"
        bn.queue_answers("get_save_filename_input", str(path))
        plugin.EXPORT_COMMANDS["csv"](view)
        assert path.exists() and from_csv(path.read_bytes()) == [make_item("a1", "A")]
        box = last_box()
        assert box["icon"] == bn.MessageBoxIcon.WarningIcon
        assert f"Exported 1 work item to {path}." in html.unescape(box["text"])
        assert "too large to be remembered as a merge base" in box["text"]
        assert bn.log.find("warn", "will not treat missing items as deleted")


class TestCommandsRunInTasks:
    """Import, Refresh Function Links and Remove Done Items work in background tasks."""

    @staticmethod
    def _hold_tasks(monkeypatch):
        """Started tasks are recorded but not run, as if they were still running in the background."""
        held = []
        monkeypatch.setattr(bn.BackgroundTaskThread, "start", lambda self: held.append(self))
        return held

    @staticmethod
    def _finish(held):
        while held:
            held.pop(0).run()  # a task that saved starts the automatic tag check: it is run as well

    def test_commands_return_while_their_task_holds_the_lock(self, plugin, view, tmp_path, monkeypatch):
        put(view, make_item("a1", "Open", addr=0x400110), make_item("b2", "Done", addr=0x400120, status="done"))
        held = self._hold_tasks(monkeypatch)
        lock = adapter.session_lock(view)

        def import_new():
            bn.queue_answers("get_open_filename_input", _write(tmp_path, "in.json", to_json([make_item("n1", "New")])))
            plugin.import_items(view)

        def remove_done():
            bn.queue_answers("show_message_box", bn.MessageBoxButtonResult.YesButton)
            plugin.remove_done_items(view)

        for command, task_type in (
            (import_new, plugin._ImportTask),
            (lambda: plugin.refresh_function_links(view), plugin._RefreshLinksTask),
            (remove_done, plugin._RemoveDoneTask),
        ):
            command()
            assert len(held) == 1 and isinstance(held[0], task_type) and held[0].can_cancel
            assert lock.locked()  # the command returned; its task owns the lock until it ends
            plugin.sync_tags_command(view)  # meanwhile, another command is refused
            assert "still running" in last_box()["text"] and len(held) == 1
            self._finish(held)
            assert not lock.locked()
        assert stored(view).ids() == ["a1", "n1"] and stored(view).get("a1").func_addr == 0x400100

    @pytest.mark.parametrize("command", ["Import Items", "Refresh Function Links", "Remove Done Items"])
    def test_cancelled_tasks_change_nothing(self, plugin, view, tmp_path, command):
        put(view, make_item("a1", "Open", addr=0x400110), make_item("b2", "Done", status="done"))
        writes = list(view.metadata_writes)
        bn.BackgroundTaskThread.cancel_after_updates = 1
        if command == "Import Items":
            bn.queue_answers("get_open_filename_input", _write(tmp_path, "in.json", to_json([make_item("n1", "New")])))
            plugin.import_items(view)
        elif command == "Refresh Function Links":
            plugin.refresh_function_links(view)
        else:
            bn.queue_answers("show_message_box", bn.MessageBoxButtonResult.YesButton)
            plugin.remove_done_items(view)
        assert bn.log.find("info", f"{command} cancelled")
        assert view.metadata_writes == writes and stored(view).ids() == ["a1", "b2"]
        assert stored(view).get("a1").func_addr is None and adapter.list_backups(view) == []
        assert not adapter.session_lock(view).locked()

    def test_remove_done_items_releases_the_lock_after_asking(self, plugin, view):
        put(view, make_item("a1", "Done", status="done"))
        plugin.remove_done_items(view)  # declined
        assert not adapter.session_lock(view).locked() and not bn.BackgroundTaskThread.started
        put(view, make_item("a1", "Open"))
        plugin.remove_done_items(view)  # nothing to remove
        assert not adapter.session_lock(view).locked() and "There are no done" in last_text()

    def test_the_first_save_checks_every_tag_after_the_lock_is_released(self, plugin, view, monkeypatch):
        put(view, make_item("old", "Untagged so far", addr=0x400210))
        adapter.sync_tags(view, [make_item("gone", "Stale", addr=0x400300)])
        locked_when_started = []
        real_start = plugin._start

        def spy(factory, bv):
            locked_when_started.append(adapter.session_lock(bv).locked())
            real_start(factory, bv)

        monkeypatch.setattr(plugin, "_start", spy)
        bn.queue_answers("get_form_input", form(title="New"), form(title="Later"))
        plugin.add_item_here(view, 0x400110)
        assert locked_when_started == [False]  # started once, after the command released the lock
        (task,) = bn.BackgroundTaskThread.started
        assert isinstance(task, plugin._SyncTagsTask) and task.automatic and task.can_cancel
        assert [addr for addr, _ in our_tags(view)] == [0x400110, 0x400210]  # the stale tag is gone
        assert plugin._first_tag_check(view) is False and not bn.message_boxes
        assert bn.log.find("info", "checked every Work List tag")
        plugin.add_item_here(view, 0x400120)
        assert len(bn.BackgroundTaskThread.started) == 1  # later saves update their own addresses only
        assert [addr for addr, _ in our_tags(view)] == [0x400110, 0x400120, 0x400210]

    def test_a_failed_full_tag_check_is_tried_again_with_the_next_save(self, plugin, view, monkeypatch):
        real = adapter.sync_tags

        def full_check_fails(bv, items, addresses=None, **kwargs):
            if addresses is None:
                raise RuntimeError("tag API failed")
            return real(bv, items, addresses, **kwargs)

        monkeypatch.setattr(adapter, "sync_tags", full_check_fails)
        bn.queue_answers("get_form_input", form(title="One"), form(title="Two"))
        plugin.add_item_here(view, 0x400110)
        assert "Sync Tags failed unexpectedly: tag API failed" in last_box()["text"]
        assert plugin._first_tag_check(view) is True  # a failed check is not marked done
        monkeypatch.setattr(adapter, "sync_tags", real)
        plugin.add_item_here(view, 0x400120)
        assert plugin._first_tag_check(view) is False
        assert [addr for addr, _ in our_tags(view)] == [0x400110, 0x400120]
        assert not adapter.session_lock(view).locked()

    def test_a_busy_session_keeps_the_tag_check_pending(self, plugin, view):
        put(view, make_item("a1", "Open", addr=0x400110))
        store = stored(view)
        lock = adapter.session_lock(view)
        lock.acquire()
        try:
            plugin._save(view, store, [0x400110])
            plugin._start_pending_tag_check(view)  # another operation holds the lock
            assert plugin._first_tag_check(view) is True and adapter._session_id(view) in plugin._TAGS_PENDING
        finally:
            lock.release()
        plugin._start_pending_tag_check(view)
        assert plugin._first_tag_check(view) is False and not plugin._TAGS_PENDING
        plugin._TAGS_PENDING.add(adapter._session_id(view))
        plugin._forget_tag_check(view)  # the setting was turned off: no automatic check is due
        assert not plugin._TAGS_PENDING


class TestBackupFailuresChangeNothing:
    """Merge, restore and clean-up replace the list only after the backup they promise was made."""

    @staticmethod
    def _no_backups(monkeypatch):
        def refuse(*args):
            raise CapacityError("the backup would be too large")

        monkeypatch.setattr(adapter, "backup_document", refuse)

    def test_merge_changes(self, plugin, view, tmp_path, monkeypatch):
        base = [make_item("keep", "Keep"), make_item("gone", "Delete me")]
        put(view, *base)
        adapter.save_base(view, base)
        bn.queue_answers("get_open_filename_input", _write(tmp_path, "t.json", to_json([base[0], make_item("new", "New")])))
        bn.queue_answers("show_message_box", bn.MessageBoxButtonResult.YesButton)
        self._no_backups(monkeypatch)
        writes = list(view.metadata_writes)
        plugin.merge_changes(view)
        assert last_box()["icon"] == bn.MessageBoxIcon.ErrorIcon
        assert "Merge Changes: could not back up the stored work list" in last_box()["text"]
        assert "nothing was changed" in last_box()["text"]
        assert view.metadata_writes == writes and stored(view).ids() == ["keep", "gone"]

    def test_restore_backup(self, plugin, view, monkeypatch):
        put(view, make_item("old", "Old"))
        adapter.backup_current(view)
        put(view, make_item("new", "New"))
        bn.queue_answers("get_choice_input", 0, 1)  # the backup, replace the list
        bn.queue_answers("show_message_box", bn.MessageBoxButtonResult.YesButton)
        self._no_backups(monkeypatch)
        writes = list(view.metadata_writes)
        plugin.restore_backup(view)
        assert last_box()["icon"] == bn.MessageBoxIcon.ErrorIcon
        assert "Restore Backup: could not back up the stored work list" in last_box()["text"]
        assert view.metadata_writes == writes and stored(view).ids() == ["new"]

    def test_remove_done_items(self, plugin, view, monkeypatch):
        put(view, make_item("a1", "Open"), make_item("b2", "Done", status="done"))
        bn.queue_answers("show_message_box", bn.MessageBoxButtonResult.YesButton)
        self._no_backups(monkeypatch)
        writes = list(view.metadata_writes)
        plugin.remove_done_items(view)
        assert last_box()["icon"] == bn.MessageBoxIcon.ErrorIcon
        assert "Remove Done Items: could not back up the stored work list" in last_box()["text"]
        assert view.metadata_writes == writes and stored(view).ids() == ["a1", "b2"]
        assert not adapter.session_lock(view).locked()


# ----------------------------------------------------------- import / merge


def _write(tmp_path, name, text):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8", newline="")
    return str(path)


class TestImport:
    def test_import_items(self, plugin, view, tmp_path):
        put(view, make_item("same", "Same"), make_item("diff", "Mine"))
        incoming = [make_item("same", "Same"), make_item("diff", "Theirs"), make_item("new", "New", addr=0x400110)]
        bn.queue_answers("get_open_filename_input", _write(tmp_path, "in.json", to_json(incoming)))
        plugin.import_items(view)
        assert stored(view).ids() == ["same", "diff", "new"] and stored(view).get("diff").title == "Mine"
        text = last_box()["text"]
        assert "Added 1 work item from in.json." in text
        assert "1 item already in the list." in text
        assert "1 item skipped because the list has an item with the same id and different content" in text

    def test_import_csv_without_ids(self, plugin, view, tmp_path):
        bn.queue_answers("get_open_filename_input", _write(tmp_path, "hand.csv", "title,priority\r\nFirst,high\r\n,\r\nSecond,low\r\n"))
        plugin.import_items(view)
        assert [item.title for item in stored(view)] == ["First", "Second"]
        assert all(len(item.id) == 32 for item in stored(view))
        assert "1 entry could not be read (see the log)." in last_box()["text"]
        assert bn.log.find("warn", "hand.csv: row 2 skipped: title must not be empty")

    def test_import_spreadsheet_csv(self, plugin, view, tmp_path):
        # Excel's "CSV (Comma delimited)": code page instead of UTF-8, no BOM, dates rewritten.
        text = "id;title;created;updated\r\nx1;Caf\xe9 check;2026/01/31 12:00;31.01.2026 13:00\r\n"
        path = tmp_path / "excel.csv"
        path.write_bytes(text.encode("cp1252"))
        bn.queue_answers("get_open_filename_input", str(path))
        plugin.import_items(view)
        (item,) = stored(view).items()
        assert (item.title, item.created, item.updated) == ("Caf\xe9 check", "2026-01-31T12:00:00Z", "2026-01-31T13:00:00Z")
        assert "The file is not UTF-8; it was read as" in last_box()["text"]

    def test_import_moves_addresses_to_this_image_base(self, plugin, view, tmp_path):
        exported = to_json([make_item("a", "A", addr=0x10110, func_addr=0x10100)], image_base=0x10000)
        bn.queue_answers("get_open_filename_input", _write(tmp_path, "based.json", exported))
        plugin.import_items(view)
        assert (stored(view).get("a").addr, stored(view).get("a").func_addr) == (0x400110, 0x400100)
        assert "moved from image base 0x10000 to 0x400000" in last_box()["text"]

    def test_import_nothing_new(self, plugin, view, tmp_path):
        put(view, make_item("a", "A"))
        writes = len(view.metadata_writes)
        bn.queue_answers("get_open_filename_input", _write(tmp_path, "same.json", to_json([make_item("a", "A")])))
        plugin.import_items(view)
        assert len(view.metadata_writes) == writes and "Added 0 work items" in last_box()["text"]

    def test_import_broken_file(self, plugin, view, tmp_path):
        bn.queue_answers("get_open_filename_input", _write(tmp_path, "broken.json", "{oops"))
        plugin.import_items(view)
        assert "Import Items: invalid JSON" in last_box()["text"]
        bn.queue_answers("get_open_filename_input", str(tmp_path / "missing.json"))
        plugin.import_items(view)
        assert "cannot read" in last_box()["text"]

    def test_import_cancelled(self, plugin, view):
        plugin.import_items(view)
        assert not bn.message_boxes


class TestMerge:
    def _setup(self, view):
        base = [make_item("keep", "Keep"), make_item("edit", "Edit me"), make_item("gone", "Delete me", addr=0x400120)]
        put(view, *base)
        adapter.save_base(view, base)
        return base

    def test_clean_merge(self, plugin, view, tmp_path):
        base = self._setup(view)
        remote = [base[0], make_item("edit", "Edited remotely", updated="2026-02-01T00:00:00Z"), make_item("new", "New")]
        path = _write(tmp_path, "theirs.json", to_json(remote))
        bn.queue_answers("get_open_filename_input", path)
        bn.queue_answers("show_message_box", bn.MessageBoxButtonResult.YesButton)
        plugin.merge_changes(view)
        assert stored(view).ids() == ["keep", "edit", "new"]
        assert stored(view).get("edit").title == "Edited remotely"
        confirm = bn.message_boxes[0]
        assert confirm["buttons"] == bn.MessageBoxButtonSet.YesNoButtonSet
        assert "1 item added, 1 item changed and 1 item removed." in confirm["text"]
        assert "Removed:<br>- gone Delete me" in confirm["text"]
        assert "The current list is kept as a backup" in confirm["text"]
        preview = bn.reports[-1]
        assert preview["title"] == "Work List: Merge Preview"
        assert "## Removed (1)" in preview["contents"] and "## Changed (1)" in preview["contents"]
        assert "title: Edit me -&gt; Edited remotely" in preview["contents"] or "title: Edit me -> Edited remotely" in preview["contents"]
        assert adapter.load_base(view) == remote  # the file is the new common base
        assert "Merged theirs.json" in last_box()["text"]
        ((_, backup),) = adapter.list_backups(view)
        assert [item.id for item in adapter.read_stored(view, backup).items] == ["keep", "edit", "gone"]

    def test_long_removal_lists_are_cut(self, plugin, view, tmp_path):
        base = [make_item(f"i{n:02d}", f"Item {n}") for n in range(13)]
        put(view, *base)
        adapter.save_base(view, base)
        bn.queue_answers("get_open_filename_input", _write(tmp_path, "few.json", to_json(base[:1])))
        plugin.merge_changes(view)  # declined
        text = confirm_text()
        assert "- i12 Item 12" not in text and "- i10 Item 10" in text
        assert "... and 2 more (see the preview report)" in text

    def test_merge_declined(self, plugin, view, tmp_path):
        self._setup(view)
        bn.queue_answers("get_open_filename_input", _write(tmp_path, "theirs.csv", to_csv([make_item("keep", "Keep")])))
        plugin.merge_changes(view)  # confirmation defaults to No
        assert stored(view).ids() == ["keep", "edit", "gone"]
        assert len(bn.message_boxes) == 1 and adapter.list_backups(view) == []

    def test_conflicts_keep_mine(self, plugin, view, tmp_path):
        base = self._setup(view)
        put(view, base[0], make_item("edit", "Mine"), base[2])
        remote = [base[0], make_item("edit", "Theirs"), base[2]]
        bn.queue_answers("get_open_filename_input", _write(tmp_path, "theirs.json", to_json(remote)))
        bn.queue_answers("get_choice_input", 0)
        plugin.merge_changes(view)
        report = bn.reports[-1]
        assert report["title"] == "Work List: Merge Conflicts" and "changed on both sides" in report["contents"]
        assert "## Details" in report["contents"]
        assert bn.interaction_calls[-1][1][2] == [
            "Keep my version for every conflict",
            "Take the version in the file for every conflict",
            "Decide for each conflict",
            "Cancel (to read the conflict report first)",
        ]
        assert stored(view).get("edit").title == "Mine"
        assert "Nothing to merge" in last_box()["text"]
        assert adapter.load_base(view) == remote

    def test_conflicts_take_theirs(self, plugin, view, tmp_path):
        base = self._setup(view)
        put(view, base[0], make_item("edit", "Mine", addr=0x400110), base[2])
        remote = [base[0], make_item("edit", "Theirs", addr=0x400130), base[2]]
        plugin._mark_tags_checked(view)  # this session already checked every tag
        bn.queue_answers("get_open_filename_input", _write(tmp_path, "theirs.json", to_json(remote)))
        bn.queue_answers("get_choice_input", 1)
        bn.queue_answers("show_message_box", bn.MessageBoxButtonResult.YesButton)
        plugin.merge_changes(view)
        assert stored(view).get("edit").title == "Theirs"
        assert "1 conflict resolved in favour of the version in the file." in bn.message_boxes[0]["text"]
        # Only the addresses of changed items are re-tagged (0x400110 lost its item).
        assert sorted(addr for addr, _ in our_tags(view)) == [0x400130]

    def test_decide_for_each_conflict(self, plugin, view, tmp_path):
        base = [make_item("a", "A"), make_item("b", "B")]
        put(view, make_item("a", "A mine"), make_item("b", "B mine"))
        adapter.save_base(view, base)
        remote = [make_item("a", "A theirs"), make_item("b", "B theirs")]
        bn.queue_answers("get_open_filename_input", _write(tmp_path, "t.json", to_json(remote)))
        bn.queue_answers("get_choice_input", 2, 1, 0)  # decide each: a -> theirs, b -> mine
        bn.queue_answers("show_message_box", bn.MessageBoxButtonResult.YesButton)
        plugin.merge_changes(view)
        assert [item.title for item in stored(view)] == ["A theirs", "B mine"]
        prompts = [call[0] for call in choice_calls()]
        assert prompts[1] == 'Conflict 1 of 2: a "A mine" was changed on both sides (title).'
        assert "2 conflicts resolved as you chose (1 yours, 1 from the file)." in bn.message_boxes[0]["text"]

    def test_decide_field_by_field(self, plugin, view, tmp_path):
        base = [make_item("a", "A", notes="n", addr=0x400110, func_addr=0x400100)]
        put(view, make_item("a", "A mine", notes="mine", addr=0x400120, func_addr=0x400100))
        adapter.save_base(view, base)
        remote = [make_item("a", "A theirs", notes="theirs", addr=0x400210, func_addr=0x400200)]
        bn.queue_answers("get_open_filename_input", _write(tmp_path, "t.json", to_json(remote)))
        bn.queue_answers("get_choice_input", 2, 2, 1, 0, 1)  # each, field by field: title theirs, location mine, notes theirs
        bn.queue_answers("show_message_box", bn.MessageBoxButtonResult.YesButton)
        plugin.merge_changes(view)
        (item,) = stored(view).items()
        assert (item.title, item.addr, item.func_addr, item.notes) == ("A theirs", 0x400120, 0x400100, "theirs")
        calls = choice_calls()
        assert calls[1][2] == ["Keep my version", "Take the version in the file", "Choose field by field"]
        assert calls[2][0] == 'a "A mine": which title?' and calls[2][2] == ["Mine: A mine", "Theirs: A theirs"]
        assert calls[3][0] == 'a "A mine": which addr and func_addr?'
        assert calls[3][2] == ["Mine: 0x400120; 0x400100", "Theirs: 0x400210; 0x400200"]
        assert "1 conflict resolved as you chose (0 yours, 0 from the file, 1 field by field)." in confirm_text()

    def test_single_field_conflicts_offer_no_field_choice(self, plugin, view, tmp_path):
        base = [make_item("a", "A")]
        put(view, make_item("a", "A mine"))
        adapter.save_base(view, base)
        bn.queue_answers("get_open_filename_input", _write(tmp_path, "t.json", to_json([make_item("a", "A theirs")])))
        bn.queue_answers("get_choice_input", 2)  # decide each, then cancel the first question
        plugin.merge_changes(view)
        assert choice_calls()[1][2] == ["Keep my version", "Take the version in the file"]
        assert stored(view).get("a").title == "A mine"

    def test_conflicts_without_a_report_window(self, plugin, view, tmp_path, monkeypatch):
        base = self._setup(view)
        put(view, base[0], make_item("edit", "Mine"), base[2])
        monkeypatch.setattr(view, "show_markdown_report", None)
        bn.queue_answers("get_open_filename_input", _write(tmp_path, "t.json", to_json([base[0], make_item("edit", "Theirs"), base[2]])))
        bn.queue_answers("get_choice_input", 1)
        bn.queue_answers("show_message_box", bn.MessageBoxButtonResult.YesButton)
        plugin.merge_changes(view)
        assert bn.reports and all(report["view"] is None for report in bn.reports)  # the global report API
        assert stored(view).get("edit").title == "Theirs"

    def test_conflict_choice_cancelled(self, plugin, view, tmp_path):
        base = self._setup(view)
        put(view, base[0], make_item("edit", "Mine"), base[2])
        bn.queue_answers("get_open_filename_input", _write(tmp_path, "t.json", to_json([base[0], make_item("edit", "Theirs"), base[2]])))
        plugin.merge_changes(view)
        assert stored(view).get("edit").title == "Mine" and adapter.load_base(view) == base
        bn.queue_answers("get_open_filename_input", _write(tmp_path, "t.json", to_json([base[0], make_item("edit", "Theirs"), base[2]])))
        bn.queue_answers("get_choice_input", 3)  # "Cancel (to read the conflict report first)"
        plugin.merge_changes(view)
        assert stored(view).get("edit").title == "Mine" and not bn.message_boxes

    def test_merge_refuses_partly_unreadable_files(self, plugin, view, tmp_path):
        self._setup(view)
        document = {"format": "work-list", "schema": 2, "items": [{"id": "keep", "title": "Keep"}, {"id": "x", "title": ""}]}
        bn.queue_answers("get_open_filename_input", _write(tmp_path, "partial.json", json.dumps(document)))
        plugin.merge_changes(view)
        assert "1 entry could not be read (see the log), and a merge would treat them as deleted" in last_box()["text"]
        assert stored(view).ids() == ["keep", "edit", "gone"]

    def test_merge_never_invents_ids(self, plugin, view, tmp_path):
        self._setup(view)
        bn.queue_answers("get_open_filename_input", _write(tmp_path, "noid.csv", "id,title\r\nkeep,Keep\r\n,New row\r\n"))
        plugin.merge_changes(view)
        assert "Rows without an id cannot be matched with the list." in last_box()["text"]
        bn.queue_answers("get_open_filename_input", _write(tmp_path, "nocolumn.csv", "title\r\nKeep\r\n"))
        plugin.merge_changes(view)
        assert "the CSV header has no 'id' column (it is needed to match items)" in last_text()
        assert stored(view).ids() == ["keep", "edit", "gone"]

    def test_missing_csv_columns_mean_unchanged(self, plugin, view, tmp_path):
        local = make_item("a1", "Title", addr=0x400110, func_addr=0x400100, status="done", notes="important")
        put(view, local)
        adapter.save_base(view, [local])
        bn.queue_answers("get_open_filename_input", _write(tmp_path, "narrow.csv", "id,title\r\na1,New title\r\n"))
        bn.queue_answers("show_message_box", bn.MessageBoxButtonResult.YesButton)
        plugin.merge_changes(view)
        item = stored(view).get("a1")
        assert (item.title, item.addr, item.status, item.notes, item.created) == ("New title", 0x400110, Status.DONE, "important", local.created)
        assert "The file has no addr, func_addr, status, priority, owner, labels, notes, created, updated columns;" in bn.message_boxes[0]["text"]

    def test_first_merge_without_a_base_never_deletes(self, plugin, view, tmp_path):
        put(view, make_item("mine", "Mine"), make_item("shared", "Shared"))
        bn.queue_answers("get_open_filename_input", _write(tmp_path, "t.json", to_json([make_item("shared", "Shared"), make_item("theirs", "Theirs")])))
        bn.queue_answers("show_message_box", bn.MessageBoxButtonResult.YesButton)
        plugin.merge_changes(view)
        assert stored(view).ids() == ["mine", "shared", "theirs"]
        assert "No earlier export or merge matches the file, so nothing is deleted" in bn.message_boxes[0]["text"]

    def _export(self, plugin, bv, path, fmt="json"):
        bn.queue_answers("get_save_filename_input", str(path))
        plugin.EXPORT_COMMANDS[fmt](bv)

    def test_a_later_export_does_not_change_what_a_merge_deletes(self, plugin, view, tmp_path):
        # A sends F0 to B, adds y, exports a CSV report; B sends back F0 with an edit.
        put(view, make_item("x", "X"))
        self._export(plugin, view, tmp_path / "f0.json")
        f0 = json.loads((tmp_path / "f0.json").read_text(encoding="utf-8"))
        put(view, make_item("x", "X"), make_item("y", "Y added later"))
        self._export(plugin, view, tmp_path / "report.csv", "csv")
        f0["items"][0]["title"] = "X edited by B"  # B edits the file by hand; its revision still names F0
        bn.queue_answers("get_open_filename_input", _write(tmp_path, "f0-back.json", json.dumps(f0)))
        bn.queue_answers("show_message_box", bn.MessageBoxButtonResult.YesButton)
        plugin.merge_changes(view)
        assert [(item.id, item.title) for item in stored(view)] == [("x", "X edited by B"), ("y", "Y added later")]
        assert "The file comes from the list exported on" in confirm_text()

    def test_the_same_scenario_with_csv_uses_the_closest_export(self, plugin, view, tmp_path):
        put(view, make_item("x", "X"))
        self._export(plugin, view, tmp_path / "f0.csv", "csv")
        put(view, make_item("x", "X"), make_item("y", "Y added later"))
        self._export(plugin, view, tmp_path / "backup.json")
        edited = (tmp_path / "f0.csv").read_bytes().replace(b",X,", b",X edited,")
        (tmp_path / "f0-back.csv").write_bytes(edited)
        bn.queue_answers("get_open_filename_input", str(tmp_path / "f0-back.csv"))
        bn.queue_answers("show_message_box", bn.MessageBoxButtonResult.YesButton)
        plugin.merge_changes(view)
        assert [(item.id, item.title) for item in stored(view)] == [("x", "X edited"), ("y", "Y added later")]
        assert "does not say which list it came from" in confirm_text()

    def test_round_trip_between_two_copies(self, plugin, view, tmp_path):
        # Copy B is loaded at another image base.
        other_file = bn.FakeFileMetadata("C:/b/sample.exe.bndb", "C:/b/sample.exe")
        copy_b = bn.FakeBinaryView(bytes(0x1000), file=other_file, start=0x10000, view_type="PE")
        copy_b.add_function(0x10100, 0x80, "main")
        put(view, make_item("x", "X", addr=0x400110, func_addr=0x400100), make_item("z", "Z"))
        self._export(plugin, view, tmp_path / "a1.json")
        bn.queue_answers("get_open_filename_input", str(tmp_path / "a1.json"))
        bn.queue_answers("show_message_box", bn.MessageBoxButtonResult.YesButton)
        plugin.merge_changes(copy_b)  # B has no base: everything is added
        assert stored(copy_b).get("x").addr == 0x10110
        store_b = stored(copy_b)
        store_b.update("x", status="done")
        store_b.delete("z")
        adapter.save_store(copy_b, store_b)
        self._export(plugin, copy_b, tmp_path / "b1.json")
        b1 = json.loads((tmp_path / "b1.json").read_text(encoding="utf-8"))
        assert b1["base_revision"] == json.loads((tmp_path / "a1.json").read_text(encoding="utf-8"))["revision"]
        store_a = stored(view)
        store_a.create("Added by A meanwhile", item_id="w")
        adapter.save_store(view, store_a)
        self._export(plugin, view, tmp_path / "a-report.csv", "csv")  # unrelated export in between
        bn.queue_answers("get_open_filename_input", str(tmp_path / "b1.json"))
        bn.queue_answers("show_message_box", bn.MessageBoxButtonResult.YesButton)
        plugin.merge_changes(view)
        result = {item.id: item for item in stored(view)}
        assert sorted(result) == ["w", "x"]  # z deleted by B, w kept
        assert result["x"].status is Status.DONE and result["x"].addr == 0x400110
        assert "exported by a copy that had merged" in confirm_text()

    def test_merge_from_another_image_base_without_lineage(self, plugin, view, tmp_path):
        put(view, make_item("x", "X", addr=0x400110))
        theirs = to_json([make_item("x", "X", addr=0x10110, status="done")], image_base=0x10000)
        bn.queue_answers("get_open_filename_input", _write(tmp_path, "t.json", theirs))
        bn.queue_answers("get_choice_input", 1)  # no base: the status change is a conflict
        bn.queue_answers("show_message_box", bn.MessageBoxButtonResult.YesButton)
        plugin.merge_changes(view)
        item = stored(view).get("x")
        assert item.addr == 0x400110 and item.status is Status.DONE  # the address did not conflict
        assert "moved from image base 0x10000 to 0x400000" in bn.message_boxes[0]["text"]


class TestRestoreBackup:
    def test_no_backup(self, plugin, view):
        plugin.restore_backup(view)
        assert "There is no backup" in last_box()["text"]

    def test_add_missing_items_from_a_backup(self, plugin, view):
        view.store_metadata(adapter.METADATA_KEY, json.dumps({"format": "work-list", "schema": 2, "items": [{"id": "a", "title": "A"}, {"id": "b", "title": ""}]}))
        store = stored(view)  # backs the partly readable list up
        store.create("New", item_id="n")
        adapter.save_store(view, store)
        bn.queue_answers("get_choice_input", 0, 0)
        plugin.restore_backup(view)
        (label,) = choice_calls()[0][2]
        assert label.startswith("Backup 1 (newest, 20") and " UTC, stored items that could not be read): " in label
        assert label.endswith(": 1 item, 1 unreadable: A, ...")
        assert "Added 0 work items from the backup." in last_box()["text"]

    def test_replace_the_list_with_a_backup(self, plugin, view):
        put(view, make_item("old", "Old"))
        adapter.backup_current(view)
        put(view, make_item("new", "New"), make_item("other", "Other", status="done"))
        bn.queue_answers("get_choice_input", 0, 1)
        plugin.restore_backup(view)  # the confirmation defaults to No
        assert stored(view).ids() == ["new", "other"]
        bn.queue_answers("get_choice_input", 0, 1)
        bn.queue_answers("show_message_box", bn.MessageBoxButtonResult.YesButton)
        plugin.restore_backup(view)
        assert stored(view).ids() == ["old"]
        assert "The list was replaced by the backup (1 item)." in last_box()["text"]
        assert len(adapter.list_backups(view)) == 2  # the replaced list was backed up as well
        bn.queue_answers("get_choice_input", 0, 0)
        plugin.restore_backup(view)  # the newest backup is the list before the restore
        assert sorted(stored(view).ids()) == ["new", "old", "other"]
        assert "Added 2 work items from the backup." in last_box()["text"]

    def test_unreadable_backup(self, plugin, view):
        view.store_metadata(adapter.BACKUP_METADATA_KEY, "garbage")
        bn.queue_answers("get_choice_input", 0)
        plugin.restore_backup(view)
        assert choice_calls()[0][2][0].startswith("Backup 1 (newest): cannot be read (invalid JSON")
        assert "this backup cannot be read" in last_box()["text"]

    def test_conflicting_items_are_left_alone(self, plugin, view):
        put(view, make_item("a", "Old title"))
        adapter.backup_current(view)
        put(view, make_item("a", "New title"))
        bn.queue_answers("get_choice_input", 0, 0)
        plugin.restore_backup(view)
        assert "1 item differ from the list and were left as they are." in last_box()["text"]


# ---------------------------------------------------------------- sidebar


class TestSidebarRows:
    def test_rows(self, plugin, view):
        put(
            view,
            make_item("a1", "Open", addr=0x400110, priority="high", labels=["b", "a"], owner="o"),
            make_item("b2", "Done", status="done"),
            make_item("c3", "General"),
        )
        rows, status = plugin.sidebar_rows(view)
        assert [row.item_id for row in rows] == ["a1", "c3"] and status == "2 of 3 work items shown"
        assert rows[0].cells == ("To do", "High", "Open", "0x400110", "main", "o", "a, b")
        assert rows[0].addr == 0x400110 and rows[1].addr is None
        assert len(rows[0].sort_keys) == len(plugin.SIDEBAR_COLUMNS)
        rows, _ = plugin.sidebar_rows(view, "", open_only=False)
        assert [row.item_id for row in rows] == ["a1", "c3", "b2"]
        rows, _ = plugin.sidebar_rows(view, "fn:main", open_only=False)
        assert [row.item_id for row in rows] == ["a1"]

    def test_rows_with_problems(self, plugin, view):
        rows, status = plugin.sidebar_rows(view, "status:bogus")
        assert rows == [] and status.startswith("Search: unknown status")
        view.store_metadata(adapter.METADATA_KEY, json.dumps({"format": "work-list", "schema": 9, "items": []}))
        assert plugin.sidebar_rows(view) == ([], "This list was written by a newer Work List; update Work List to see it.")
        view.store_metadata(adapter.METADATA_KEY, "garbage")
        rows, status = plugin.sidebar_rows(view)
        assert rows == [] and "The stored work list cannot be read" in status

    def test_rows_are_filtered_from_data_read_once(self, plugin, view, monkeypatch):
        put(view, make_item("a1", "Open", addr=0x400110), make_item("b2", "Done", status="done"))
        data = plugin.sidebar_data(view)
        assert data.functions == {"a1": "main", "b2": ""} and data.problem is None and data.message is None
        monkeypatch.setattr(adapter, "load_store", lambda *args, **kwargs: pytest.fail("the list was read again"))
        monkeypatch.setattr(adapter, "function_names", lambda *args, **kwargs: pytest.fail("functions were looked up"))
        rows, status = plugin.sidebar_filter(data, "fn:main", open_only=False)
        assert [row.item_id for row in rows] == ["a1"] and status == "1 of 2 work items shown"
        assert [row.item_id for row in plugin.sidebar_filter(data, "", open_only=False)[0]] == ["a1", "b2"]
        assert plugin.sidebar_filter(data, "status:bogus")[1].startswith("Search: unknown status")
        assert plugin.sidebar_filter(plugin.SidebarData(message="why"), "x") == ([], "why")

    def test_rows_of_kernel_addresses(self, plugin):
        # Qt keeps item data in a QVariant, whose integers are signed 64-bit: an address of
        # 2**63 or more (a kernel image) must not reach it as an int.
        view = bn.FakeBinaryView(b"\x00" * 0x1000, start=0xFFFFFFFF81000000)
        addresses = {"k0": 0x7FFFFFFFFFFFFFFF, "k1": 0x8000000000000000, "k2": 0xFFFFFFFF81000110, "k3": 0xFFFFFFFFFFFFFFFF}
        put(view, *[make_item(item_id, f"Kernel {item_id}", addr=addr) for item_id, addr in addresses.items()], make_item("g", "General"))
        rows, status = plugin.sidebar_rows(view)
        assert status == "5 of 5 work items shown"
        assert {row.item_id: row.addr for row in rows} == {**addresses, "g": None}  # the original ints
        for row in rows:
            assert all(not isinstance(key, int) or -(1 << 63) <= key < (1 << 63) for key in row.sort_keys), row
        ordered = sorted(rows, key=lambda row: row.sort_keys[3])
        assert [row.addr for row in ordered] == [None] + sorted(addresses.values())
        assert [row.cells[3] for row in ordered][-1] == "0xffffffffffffffff"
        for row in rows:
            assert plugin._address_from_qt(plugin._qt_address(row.addr)) == row.addr

    def test_address_keys_sort_in_numeric_order(self, plugin):
        rng = random.Random(1234)
        addresses = [0, 1, (1 << 63) - 1, 1 << 63, (1 << 64) - 1]
        addresses += [rng.getrandbits(64) for _ in range(2000)]
        addresses += [rng.getrandbits(rng.randint(1, 64)) for _ in range(500)]
        items = tuple(make_item(f"i{number}", addr=addr) for number, addr in enumerate(addresses)) + (make_item("none"),)
        rows, _ = plugin.sidebar_filter(plugin.SidebarData(items), "", open_only=False)
        assert len(rows) == len(addresses) + 1
        assert all(isinstance(row.sort_keys[3], str) for row in rows)
        ordered = sorted(rows, key=lambda row: row.sort_keys[3])
        assert [row.addr for row in ordered] == [None] + sorted(addresses)
        for addr in addresses + [None]:
            value = plugin._qt_address(addr)
            assert value is None or isinstance(value, str)
            assert plugin._address_from_qt(value) == addr
        assert plugin._address_from_qt("") is None and plugin._address_from_qt(5) is None
        assert plugin._address_from_qt("not hex") is None

    def test_sidebar_needs_the_ui(self, plugin):
        bn.set_ui_enabled(False)
        assert plugin._register_sidebar() is False
        bn.set_ui_enabled(True)
        assert plugin._register_sidebar() is False  # no binaryninjaui module outside the UI


# ---------------------------------------------------------- helpers/guards


class TestGuardsAndHelpers:
    def test_is_valid_callbacks(self, plugin, view):
        assert plugin._has_items(view) is False and plugin._has_item_at(view, 0x400110) is False
        assert plugin._has_item_near(view, 0x400110) is False and plugin._has_located_items(view) is False
        put(view, make_item("a1", addr=0x400110))
        assert plugin._has_items(view) is True
        assert plugin._has_item_at(view, 0x400110) is True and plugin._has_item_at(view, 0x400111) is False
        assert plugin._has_items_in_function(view, view.get_function_at(0x400100)) is True
        assert plugin._has_items_in_function(view, view.get_function_at(0x400200)) is False
        put(view, make_item("b2", addr=0x400230))  # no function recorded, address inside helper
        assert plugin._has_items_in_function(view, view.get_function_at(0x400200)) is True
        put(view, make_item("c3", addr=0x400900, func_addr=0x400220))
        assert plugin._has_items_in_function(view, view.get_function_at(0x400220)) is True
        assert plugin._has_located_items(view, 0x400110) is True
        assert plugin._has_items(object()) is False  # broken views never raise

    def test_item_near_uses_the_function_link(self, plugin, view):
        put(view, make_item("a1", addr=0x400900, func_addr=0x400200))  # address outside, function recorded
        assert plugin._has_item_near(view, 0x400210) is True
        assert plugin._has_item_near(view, 0x400110) is False

    def test_item_near_uses_the_function_range(self, plugin, view):
        put(view, make_item("a1", addr=0x400120))  # inside main, no function recorded
        assert plugin._has_item_near(view, 0x400150) is True
        assert plugin._has_item_near(view, 0x400210) is False

    def test_headless_mode_only_logs(self, plugin, view):
        bn.set_ui_enabled(False)
        plugin.edit_item_here(view, 0x400110)
        assert not bn.message_boxes and bn.log.find("error", "there is no matching work item")

    def test_ui_check_failure_means_headless(self, plugin, monkeypatch):
        monkeypatch.setattr(bn, "core_ui_enabled", lambda: (_ for _ in ()).throw(RuntimeError("x")))
        assert plugin._ui_enabled() is False

    def test_settings_fallbacks(self, plugin, monkeypatch):
        monkeypatch.setattr(bn, "Settings", lambda: (_ for _ in ()).throw(RuntimeError("x")))
        assert plugin._setting_bool("k", True) is True and plugin._setting_str("k", "d") == "d"

    def test_non_string_setting(self, plugin, monkeypatch):
        class Odd:
            def get_string(self, key):
                return 5

        monkeypatch.setattr(bn, "Settings", Odd)
        assert plugin._setting_str("k", "d") == "d"

    def test_unexpected_errors_are_logged_with_a_traceback(self, plugin, view, monkeypatch):
        monkeypatch.setattr(adapter, "load_store", lambda bv: (_ for _ in ()).throw(ZeroDivisionError("bug")))
        plugin.show_work_list(view)
        assert "Show Work List failed unexpectedly: bug" in last_box()["text"]
        assert bn.log.find("error", "ZeroDivisionError")

    def test_message_html(self, plugin):
        assert plugin._html("a < b\nc & d") == "<p>a &lt; b<br>c &amp; d</p>"

    def test_warning_messages(self, plugin, view):
        plugin._message(view, "T", "careful", warning=True)
        assert last_box()["icon"] == bn.MessageBoxIcon.WarningIcon and bn.log.find("warn", "careful")

    def test_plural(self, plugin):
        assert plugin._plural(1, "entry", "entries") == "1 entry"
        assert plugin._plural(2, "entry", "entries") == "2 entries"
        assert plugin._plural(0, "tag") == "0 tags"

    def test_as_text(self, plugin):
        assert plugin._as_text(None) is None and plugin._as_text(b"\xff") == "\ufffd" and plugin._as_text(5) == "5"

    def test_latin1(self, plugin):
        assert plugin._latin1("caf\xe9 \u4e2d") == "caf\xe9 \\u4e2d"
        assert plugin._is_latin1("caf\xe9") and not plugin._is_latin1("\u4e2d")

    def test_main_thread_fallback(self, plugin, monkeypatch):
        calls = []
        monkeypatch.setattr(bn, "execute_on_main_thread", None)
        plugin._on_main_thread(lambda: calls.append(1))
        assert calls == [1]

    def test_tag_check_cache_is_bounded(self, plugin):
        for session in range(plugin._CACHE_LIMIT + 3):
            bv = bn.FakeBinaryView(b"")
            assert plugin._first_tag_check(bv) is True
            plugin._mark_tags_checked(bv)
            assert plugin._first_tag_check(bv) is False
        assert len(plugin._TAGS_CHECKED) <= plugin._CACHE_LIMIT

    def test_tag_hint_cache_is_bounded(self, plugin):
        bn.Settings().set_bool(plugin.SETTING_TAG_OPEN_ITEMS, False)
        for _ in range(plugin._CACHE_LIMIT + 3):
            plugin._hint_tags(bn.FakeBinaryView(b""))
        assert len(plugin._HINTED) <= plugin._CACHE_LIMIT

    def test_saved_time_text(self, plugin):
        assert plugin._saved("2026-01-31T12:00:00Z") == "2026-01-31 12:00:00 UTC"
        assert plugin._saved("") == "an earlier session"

    def test_stored_document_is_untouched_by_reports(self, plugin, view):
        view.store_metadata(adapter.METADATA_KEY, encode_document([make_item("a", addr=0x10)], image_base=0x0))
        writes = list(view.metadata_writes)
        plugin.show_work_list(view)
        assert view.metadata_writes == writes  # relocation happens in memory, saved with the next change
        assert "`0x400010`" in bn.reports[-1]["contents"]
