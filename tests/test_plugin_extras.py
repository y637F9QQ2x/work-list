"""Plugin commands: merges after a rebase, functions following addresses, prompts naming the
item, tags outside the undo history, backup descriptions and capped merge reports."""

from __future__ import annotations

import json

import pytest

import binaryninja as bn
from _support import make_item
from test_plugin import _write, choice_calls, confirm_text, form, form_calls, last_box, our_tags, put, stored
from work_list import bn_adapter as adapter
from work_list import plugin as work_list_plugin
from work_list.core.exporters import to_csv, to_json
from work_list.core.models import Status

YES = bn.MessageBoxButtonResult.YesButton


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


def _export(plugin, bv, path, fmt):
    bn.queue_answers("get_save_filename_input", str(path))
    plugin.EXPORT_COMMANDS[fmt](bv)


def _merge(plugin, bv, path, *, confirm=True):
    bn.queue_answers("get_open_filename_input", str(path))
    if confirm:
        bn.queue_answers("show_message_box", YES)
    plugin.merge_changes(bv)


def _preview():
    return next(report for report in reversed(bn.reports) if report["title"] == "Work List: Merge Preview")


# ------------------------------------------------------------ rebased views


class TestMergeAfterARebase:
    def _two_items(self, view):
        put(
            view,
            make_item("x", "X", addr=0x400110, func_addr=0x400100),
            make_item("y", "Y", addr=0x400210, func_addr=0x400200),
        )

    def test_csv_export_merged_after_the_view_was_rebased(self, plugin, view, tmp_path):
        self._two_items(view)
        _export(plugin, view, tmp_path / "f0.csv", "csv")
        view.rebase_in_place(0x10000)
        assert stored(view).get("x").addr == 0x10110
        edited = (tmp_path / "f0.csv").read_bytes().replace(b",X,", b",X edited,")
        (tmp_path / "back.csv").write_bytes(edited)
        _merge(plugin, view, tmp_path / "back.csv")
        x, y = stored(view).get("x"), stored(view).get("y")
        assert (x.title, x.addr, x.func_addr) == ("X edited", 0x10110, 0x10100)
        assert (y.addr, y.func_addr) == (0x10210, 0x10200)
        text = confirm_text()
        assert "0 items added, 1 item changed and 0 items removed." in text
        assert "its addresses were moved from 0x400000 (the image base when the list it comes from was recorded) to 0x10000" in text
        assert "addr:" not in _preview()["contents"]  # only the title changed

    def test_json_export_merged_after_the_view_was_rebased(self, plugin, view, tmp_path):
        self._two_items(view)
        _export(plugin, view, tmp_path / "f0.json", "json")
        view.rebase_in_place(0x10000)
        document = json.loads((tmp_path / "f0.json").read_text(encoding="utf-8"))
        document["items"][0]["status"] = "done"
        (tmp_path / "back.json").write_text(json.dumps(document), encoding="utf-8")
        _merge(plugin, view, tmp_path / "back.json")
        x = stored(view).get("x")
        assert (x.status, x.addr, x.func_addr) == (Status.DONE, 0x10110, 0x10100)
        assert "moved from image base 0x400000 to 0x10000" in confirm_text()

    def test_rows_added_to_a_csv_export_are_imported_at_the_new_base(self, plugin, view, tmp_path):
        self._two_items(view)
        _export(plugin, view, tmp_path / "f0.csv", "csv")
        view.rebase_in_place(0x10000)
        # The spreadsheet got a new row, with an address copied from the old disassembly.
        rows = [make_item("x", "X", addr=0x400110, func_addr=0x400100), make_item("n1", "New", addr=0x400150, func_addr=0x400100)]
        path = _write(tmp_path, "more.csv", to_csv(rows))
        bn.queue_answers("get_open_filename_input", path)
        plugin.import_items(view)
        new = stored(view).get("n1")
        assert (new.addr, new.func_addr) == (0x10150, 0x10100)
        assert "its addresses were moved from 0x400000" in last_box()["text"]
        assert "1 item already in the list." in last_box()["text"]

    def test_imports_without_a_recorded_list_are_not_moved(self, plugin, view, tmp_path):
        path = _write(tmp_path, "hand.csv", to_csv([make_item("h", "Hand", addr=0x400150, func_addr=0x400100)]))
        bn.queue_answers("get_open_filename_input", path)
        plugin.import_items(view)
        assert stored(view).get("h").addr == 0x400150 and "moved" not in last_box()["text"]

    def test_csv_from_a_copy_at_another_base_is_flagged(self, plugin, view, tmp_path):
        self._two_items(view)
        adapter.save_base(view, stored(view).items())
        foreign = [
            make_item("x", "X from B", addr=0x10110, func_addr=0x10100),
            make_item("y", "Y", addr=0x10210, func_addr=0x10200),
        ]
        path = tmp_path / "b.csv"
        path.write_text(to_csv(foreign), encoding="utf-8", newline="")
        bn.queue_answers("get_open_filename_input", str(path))
        plugin.merge_changes(view)  # declined
        text = confirm_text()
        assert "Every located item in the file is -0x3f0000 away from its address in the base list." in text
        assert "use JSON between such copies" in text
        assert stored(view).get("x").title == "X"


# ------------------------------------------------------ functions follow addresses


class TestFunctionsFollowAddresses:
    def _base(self, view):
        item = make_item("x", "X", addr=0x400110, func_addr=0x400100)
        put(view, item)
        adapter.save_base(view, [item])
        return item

    def test_an_edited_csv_address_takes_its_function(self, plugin, view, tmp_path):
        self._base(view)
        _export(plugin, view, tmp_path / "f0.csv", "csv")
        moved = (tmp_path / "f0.csv").read_bytes().replace(b"0x400110", b"0x400210")
        (tmp_path / "moved.csv").write_bytes(moved)
        _merge(plugin, view, tmp_path / "moved.csv")
        x = stored(view).get("x")
        assert (x.addr, x.func_addr) == (0x400210, 0x400200)  # now in helper, not main
        assert "addr: 0x400110 -&gt; 0x400210; func_addr: 0x400100 -&gt; 0x400200" in _preview()["contents"].replace(
            "->", "-&gt;"
        )

    def test_a_csv_without_the_function_column(self, plugin, view, tmp_path):
        self._base(view)
        path = _write(tmp_path, "narrow.csv", "id,title,addr\r\nx,X,0x400210\r\n")
        _merge(plugin, view, path)
        assert stored(view).get("x").func_addr == 0x400200

    def test_an_address_outside_functions(self, plugin, view, tmp_path):
        self._base(view)
        path = _write(tmp_path, "data.csv", "id,title,addr,func_addr\r\nx,X,0x400900,0x400100\r\n")
        _merge(plugin, view, path)
        x = stored(view).get("x")
        assert (x.addr, x.func_addr) == (0x400900, None)

    def test_a_function_edited_with_the_address_is_kept(self, plugin, view, tmp_path):
        self._base(view)
        path = _write(tmp_path, "both.csv", "id,title,addr,func_addr\r\nx,X,0x400230,0x400200\r\n")
        _merge(plugin, view, path)
        x = stored(view).get("x")
        assert (x.addr, x.func_addr) == (0x400230, 0x400200)  # function_start would say inner (0x400220)

    def test_json_files_follow_the_same_rule(self, plugin, view, tmp_path):
        base = self._base(view)
        path = _write(tmp_path, "t.json", to_json([make_item("x", "X", addr=0x400210, func_addr=0x400100, created=base.created)]))
        _merge(plugin, view, path)
        assert stored(view).get("x").func_addr == 0x400200

    def test_without_a_base_the_local_item_is_the_reference(self, plugin, view, tmp_path):
        put(view, make_item("x", "X", addr=0x400110, func_addr=0x400100))
        path = _write(tmp_path, "t.csv", "id,title,addr,func_addr\r\nx,X,0x400210,0x400100\r\n")
        bn.queue_answers("get_open_filename_input", path)
        bn.queue_answers("get_choice_input", 1)  # no base: the location is a conflict; take the file's
        bn.queue_answers("show_message_box", YES)
        plugin.merge_changes(view)
        x = stored(view).get("x")
        assert (x.addr, x.func_addr) == (0x400210, 0x400200)

    def test_imported_items_without_a_function_column(self, plugin, view, tmp_path):
        path = _write(tmp_path, "new.csv", "id,title,addr\r\nn1,New,0x400210\r\nn2,Data,0x400900\r\nn3,General,\r\n")
        bn.queue_answers("get_open_filename_input", path)
        plugin.import_items(view)
        result = stored(view)
        assert result.get("n1").func_addr == 0x400200
        assert result.get("n2").func_addr is None and result.get("n3").func_addr is None
        path = _write(tmp_path, "given.csv", "id,title,addr,func_addr\r\nn4,Given,0x400210,\r\n")
        bn.queue_answers("get_open_filename_input", path)
        plugin.import_items(view)
        assert stored(view).get("n4").func_addr is None  # the file said: no function


# ------------------------------------------------- prompts name the item


class TestPromptsNameTheItem:
    def test_set_status_here_from_the_function(self, plugin, view):
        put(view, make_item("a1", "Far item", addr=0x400120, func_addr=0x400100))
        bn.queue_answers("get_choice_input", 2)
        plugin.set_status_here(view, 0x400150)  # no item at 0x400150, one in its function
        assert choice_calls()[0][0] == (
            'New status for a1 "Far item" at 0x400120 in main, found in the function containing 0x400150 (now To do):'
        )
        assert stored(view).get("a1").status is Status.DONE

    def test_set_status_of_an_item_without_an_address(self, plugin, view):
        put(view, make_item("g1", "General"))
        bn.queue_answers("get_choice_input", 1)
        plugin.set_status(view)
        assert choice_calls()[0][0] == 'New status for g1 "General" (no address) (now To do):'

    def test_delete_here_from_the_function(self, plugin, view):
        put(view, make_item("a1", "Far item", addr=0x400120))
        plugin.delete_item_here(view, 0x400150)  # declined
        text = confirm_text()
        assert text.startswith('<p>a1 "Far item" at 0x400120 in main is not at 0x400150; it was found in the function')
        assert '<br>Delete work item a1 "Far item"?' in text and len(stored(view)) == 1
        bn.queue_answers("show_message_box", YES)
        plugin.delete_item_here(view, 0x400120)
        assert confirm_text() == '<p>Delete work item a1 "Far item"?<br>This cannot be undone.</p>'
        assert len(stored(view)) == 0

    def test_edit_here_from_the_function(self, plugin, view):
        put(view, make_item("a1", "Far item", addr=0x400120))
        plugin.edit_item_here(view, 0x400150)  # cancelled
        assert form_calls()[0][0] == "Work List: Edit Item a1 (found in the function containing 0x400150)"
        plugin.edit_item_here(view, 0x400120)
        assert form_calls()[1][0] == "Work List: Edit Item a1"


# ---------------------------------------------------------- tags and undo


class TestTagsAndUndo:
    def test_automatic_tag_changes_are_not_undoable(self, plugin, view):
        bn.queue_answers("get_form_input", form(title="Tagged"))
        plugin.add_item_here(view, 0x400110)
        assert [addr for addr, _ in our_tags(view)] == [0x400110]
        assert view.undo_stack == [] and view.undo() is False
        assert [addr for addr, _ in our_tags(view)] == [0x400110]  # tags and list still agree
        bn.queue_answers("get_choice_input", 2)
        plugin.set_status_here(view, 0x400110)
        assert our_tags(view) == [] and view.undo_stack == []

    def test_turning_the_setting_back_on_checks_every_tag(self, plugin, view):
        settings = bn.Settings()
        bn.queue_answers("get_form_input", form(title="First"), form(title="While off"), form(title="After"))
        plugin.add_item_here(view, 0x400110)
        settings.set_bool(plugin.SETTING_TAG_OPEN_ITEMS, False)
        plugin.add_item_here(view, 0x400120)
        assert [addr for addr, _ in our_tags(view)] == [0x400110]
        settings.set_bool(plugin.SETTING_TAG_OPEN_ITEMS, True)
        plugin.add_item_here(view, 0x400210)  # the first change with the setting on again checks every tag
        assert [addr for addr, _ in our_tags(view)] == [0x400110, 0x400120, 0x400210]

    def test_sync_tags_counts_as_the_full_check(self, plugin, view):
        put(view, make_item("a", addr=0x400110))
        plugin.sync_tags_command(view)
        assert plugin._first_tag_check(view) is False
        assert view.undo_stack == []

    def test_api_sync_counts_as_the_full_check(self, plugin, view):
        from work_list import api

        put(view, make_item("a", addr=0x400110))
        api.sync_tags(view)
        assert plugin._first_tag_check(view) is False

    def test_tag_check_state(self, plugin, view):
        # Asking does not mark the check done; only a full synchronisation does.
        assert plugin._first_tag_check(view) is True and plugin._first_tag_check(view) is True
        plugin._mark_tags_checked(view)
        assert plugin._first_tag_check(view) is False
        plugin._forget_tag_check(view)
        assert plugin._first_tag_check(view) is True
        plugin._forget_tag_check(view)
        plugin._forget_tag_check(view)  # forgetting twice is harmless
        plugin._mark_tags_checked(view)
        assert plugin._first_tag_check(view) is False


# ------------------------------------------------------- backup descriptions


class TestBackupLabels:
    def test_labels_say_when_and_why(self, plugin, view, tmp_path):
        put(view, make_item("a", "Open"), make_item("b", "Closed", status="done"))
        bn.queue_answers("show_message_box", YES)
        plugin.remove_done_items(view)
        path = _write(tmp_path, "t.json", to_json([make_item("a", "Open"), make_item("n", "New")]))
        _merge(plugin, view, path)
        bn.queue_answers("get_choice_input", 1, 1)  # the older backup, replace the list
        bn.queue_answers("show_message_box", YES)
        plugin.restore_backup(view)
        newest, older = choice_calls()[0][2]
        assert newest.startswith("Backup 1 (newest, 20") and " UTC, before merging t.json): 1 item: Open, ..." in newest
        assert older.startswith("Backup 2 (20") and " UTC, before Remove Done Items): 2 items: Open, ..." in older
        assert stored(view).ids() == ["a", "b"]
        bn.queue_answers("get_choice_input", 0, 0)
        plugin.restore_backup(view)
        assert "before restoring a backup): 2 items: Open, ..." in choice_calls()[2][2][0]

    def test_backups_of_older_versions_have_plain_labels(self, plugin, view):
        view.store_metadata(adapter.BACKUP_METADATA_KEY, json.dumps({"format": "work-list", "schema": 2, "items": []}))
        view.store_metadata(adapter.BACKUP_KEYS[1], json.dumps({"format": "work-list", "schema": 2, "items": []}) + " ")
        plugin.restore_backup(view)  # cancelled
        assert choice_calls()[0][2] == ["Backup 1 (newest): 0 items", "Backup 2: 0 items"]


# ------------------------------------------------------------ merge reports


class TestLargeMerges:
    def test_the_preview_is_capped(self, plugin, view, tmp_path, monkeypatch):
        monkeypatch.setattr(plugin, "REPORT_ROW_LIMIT", 2)
        put(view, make_item("keep", "Keep"))
        remote = [make_item("keep", "Keep")] + [make_item(f"n{number}", f"New {number}") for number in range(5)]
        bn.queue_answers("get_open_filename_input", _write(tmp_path, "big.json", to_json(remote)))
        plugin.merge_changes(view)  # declined
        contents = _preview()["contents"]
        assert "## Added (5)" in contents and "New 1" in contents and "New 2" not in contents
        assert "Only the first 2 of 5 items are listed here." in contents

    def _conflicts(self, view, count, **fields):
        base = [make_item(f"c{number}", "Base", **fields) for number in range(count)]
        put(view, *[make_item(f"c{number}", f"Mine {number}", **fields) for number in range(count)])
        adapter.save_base(view, base)
        return [make_item(f"c{number}", f"Theirs {number}", **fields) for number in range(count)]

    def test_the_conflict_report_is_capped(self, plugin, view, tmp_path, monkeypatch):
        monkeypatch.setattr(plugin, "REPORT_ROW_LIMIT", 1)
        remote = self._conflicts(view, 3)
        bn.queue_answers("get_open_filename_input", _write(tmp_path, "t.json", to_json(remote)))
        plugin.merge_changes(view)  # the conflict question is cancelled
        report = next(r for r in bn.reports if r["title"] == "Work List: Merge Conflicts")
        assert "3 conflicts." in report["contents"] and "Only the first 1 of 3 conflicts are listed here." in report["contents"]

    def test_one_choice_for_the_remaining_conflicts(self, plugin, view, tmp_path):
        remote = self._conflicts(view, 3)
        bn.queue_answers("get_open_filename_input", _write(tmp_path, "t.json", to_json(remote)))
        bn.queue_answers("get_choice_input", 2, 3)  # decide each; then "take theirs for this and the rest"
        bn.queue_answers("show_message_box", YES)
        plugin.merge_changes(view)
        calls = choice_calls()
        assert len(calls) == 2 and calls[1][2] == [
            "Keep my version",
            "Take the version in the file",
            "Keep my version for this and the 2 remaining conflicts",
            "Take the version in the file for this and the 2 remaining conflicts",
        ]
        assert [item.title for item in stored(view)] == ["Theirs 0", "Theirs 1", "Theirs 2"]
        assert "3 conflicts resolved as you chose (0 yours, 3 from the file)." in confirm_text()

    def test_the_remaining_choice_after_individual_ones(self, plugin, view, tmp_path):
        remote = self._conflicts(view, 3)
        bn.queue_answers("get_open_filename_input", _write(tmp_path, "t.json", to_json(remote)))
        bn.queue_answers("get_choice_input", 2, 1, 2)  # decide each: theirs; then "keep mine for this and the 1 remaining"
        bn.queue_answers("show_message_box", YES)
        plugin.merge_changes(view)
        calls = choice_calls()
        assert calls[2][2][2] == "Keep my version for this and the 1 remaining conflict"
        assert len(calls) == 3 and [item.title for item in stored(view)] == ["Theirs 0", "Mine 1", "Mine 2"]

    def test_field_by_field_stays_available(self, plugin, view, tmp_path):
        base = [make_item(f"c{number}", "Base", notes="base") for number in range(2)]
        put(view, *[make_item(f"c{number}", f"Mine {number}", notes="mine") for number in range(2)])
        adapter.save_base(view, base)
        remote = [make_item(f"c{number}", f"Theirs {number}", notes="theirs") for number in range(2)]
        bn.queue_answers("get_open_filename_input", _write(tmp_path, "t.json", to_json(remote)))
        bn.queue_answers("get_choice_input", 2, 4)  # decide each; "take theirs for this and the remaining one"
        bn.queue_answers("show_message_box", YES)
        plugin.merge_changes(view)
        assert choice_calls()[1][2][2:] == [
            "Choose field by field",
            "Keep my version for this and the 1 remaining conflict",
            "Take the version in the file for this and the 1 remaining conflict",
        ]
        assert [(item.title, item.notes) for item in stored(view)] == [("Theirs 0", "theirs"), ("Theirs 1", "theirs")]
