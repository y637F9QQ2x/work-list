"""bn_adapter: tag placement, rebasing, backups, function lookups and file encodings."""

from __future__ import annotations

import json

import pytest

import binaryninja as bn
from _support import Clock, Ids, make_item
from work_list import bn_adapter as adapter
from work_list.core.errors import ParseError, ValidationError
from work_list.core.store import WorkListStore, encode_document


def _store(*items):
    return WorkListStore(items, clock=Clock(), id_factory=Ids())


def _placed(bv):
    """``(kind, function start or None, address, text)`` for every one of our tags."""
    found = [("data", None, addr, tag.data) for addr, tag in bv.get_tags() if tag.type.name == adapter.TAG_TYPE_NAME]
    for (start, addr), tags in bv._address_tags.items():
        found += [("address", start, addr, tag.data) for tag in tags if tag.type.name == adapter.TAG_TYPE_NAME]
    return sorted(found, key=lambda entry: (entry[2], entry[0], entry[1] or 0, entry[3]))


# ---------------------------------------------------------------- tag kinds


class TestTagPlacement:
    def test_code_addresses_get_function_address_tags(self, view):
        summary = adapter.sync_tags(view, [make_item("a", "In main", addr=0x400110), make_item("b", "Data", addr=0x400900)])
        assert summary.added == 2
        assert _placed(view) == [
            ("address", 0x400100, 0x400110, "To do, Medium: In main [a]"),
            ("data", None, 0x400900, "To do, Medium: Data [b]"),
        ]

    def test_shared_code_uses_the_innermost_function(self, view):
        adapter.sync_tags(view, [make_item("a", "Shared", addr=0x400224)])
        assert _placed(view) == [("address", 0x400220, 0x400224, "To do, Medium: Shared [a]")]

    def test_old_data_tags_inside_functions_are_converted(self, view):
        adapter.ensure_tag_type(view)
        view.add_tag(0x400110, adapter.TAG_TYPE_NAME, "To do, Medium: Item [a]")  # legacy data tag inside a function (single-document layout)
        summary = adapter.sync_tags(view, [make_item("a", addr=0x400110)])
        assert (summary.added, summary.removed, summary.unchanged) == (1, 1, 0)
        assert _placed(view) == [("address", 0x400100, 0x400110, "To do, Medium: Item [a]")]
        assert adapter.sync_tags(view, [make_item("a", addr=0x400110)]) == adapter.TagSyncSummary(unchanged=1)

    def test_tags_in_other_functions_at_the_address_are_removed(self, view):
        adapter.ensure_tag_type(view)
        view.get_function_at(0x400200).add_tag(adapter.TAG_TYPE_NAME, "stale", 0x400224)
        adapter.sync_tags(view, [make_item("a", "Shared", addr=0x400224)])
        assert _placed(view) == [("address", 0x400220, 0x400224, "To do, Medium: Shared [a]")]
        adapter.sync_tags(view, [])
        assert _placed(view) == []

    def test_function_tags_of_our_type_are_left_alone(self, view):
        adapter.ensure_tag_type(view)
        view.get_function_at(0x400100).add_tag(adapter.TAG_TYPE_NAME, "set by hand")  # a function tag
        assert adapter.sync_tags(view, []) == adapter.TagSyncSummary()
        assert view._function_tags[0x400100][0].data == "set by hand"

    def test_items_moved_by_a_function_change_are_retagged(self, view):
        adapter.sync_tags(view, [make_item("a", addr=0x400900)])
        assert _placed(view)[0][0] == "data"
        view.add_function(0x400900, 0x10, "late")  # a function is defined there later
        summary = adapter.sync_tags(view, [make_item("a", addr=0x400900)])
        assert (summary.added, summary.removed) == (1, 1)
        assert _placed(view) == [("address", 0x400900, 0x400900, "To do, Medium: Item [a]")]

    def test_views_without_tags_by_type_fall_back_to_data_tags(self, view, monkeypatch):
        adapter.sync_tags(view, [make_item("a", addr=0x400900)])
        monkeypatch.setattr(view, "tags_by_type", None)
        assert adapter.sync_tags(view, []).removed == 1

    def test_broken_tag_queries_count_as_no_tags(self, view, monkeypatch):
        monkeypatch.setattr(view, "get_tags_at", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("x")))
        func = view.get_function_at(0x400100)
        monkeypatch.setattr(func, "get_tags_at", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("x")))
        assert adapter.sync_tags(view, [make_item("a", addr=0x400110)]).added == 1

    def test_address_tag_changes_are_not_undoable(self, view):
        adapter.sync_tags(view, [make_item("a", addr=0x400110)])
        adapter.sync_tags(view, [])
        assert _placed(view) == [] and not view.undo()
        assert _placed(view) == []


# ------------------------------------------------------------------ rebasing


class TestImageBase:
    def test_view_base(self, view):
        assert adapter.view_base(view) == 0x400000
        assert adapter.view_base(object()) is None

        class OnlyStart:
            start = 0x1000

        class Broken:
            @property
            def image_base(self):
                raise RuntimeError("x")

            start = True

        assert adapter.view_base(OnlyStart()) == 0x1000
        assert adapter.view_base(Broken()) is None

    def test_saved_lists_record_the_image_base(self, view):
        adapter.save_store(view, _store(make_item("a", addr=0x400110)))
        assert json.loads(view.metadata_store[adapter.ITEM_METADATA_PREFIX + "a"])["image_base"] == 0x400000

    def test_rebased_views_move_the_addresses(self, view):
        adapter.save_store(view, _store(make_item("a", addr=0x400110, func_addr=0x400100), make_item("b")))
        stored = dict(view.metadata_store)
        view.rebase_in_place(0x140000000)
        store, report = adapter.load_store(view)
        assert (store.get("a").addr, store.get("a").func_addr) == (0x140000110, 0x140000100)
        assert report.relocated_from == 0x400000
        assert bn.log.find("info", "the image base changed from 0x400000 to 0x140000000")
        assert view.metadata_store == stored  # nothing written by reading
        assert adapter.peek(view).has_address(0x140000110)
        writes = len(view.metadata_writes)
        adapter.save_store(view, store)
        assert len(view.metadata_writes) == writes  # unchanged items keep their recorded base
        store.update("a", title="moved on")
        adapter.save_store(view, store)
        assert json.loads(view.metadata_store[adapter.ITEM_METADATA_PREFIX + "a"])["image_base"] == 0x140000000
        assert json.loads(view.metadata_store[adapter.ITEM_METADATA_PREFIX + "b"])["image_base"] == 0x400000
        again, report = adapter.load_store(view)
        assert again.get("a").addr == 0x140000110 and again.get("a").func_addr == 0x140000100

    def test_lists_without_a_base_are_not_moved(self, view):
        view.store_metadata(adapter.METADATA_KEY, encode_document([make_item("a", addr=0x10)]))
        store, report = adapter.load_store(view)
        assert store.get("a").addr == 0x10 and report.relocated_from is None

    def test_cached_snapshots_follow_the_base(self, view):
        adapter.save_store(view, _store(make_item("a", addr=0x400110)))
        assert adapter.peek(view).has_address(0x400110)
        view.rebase_in_place(0x800000)
        assert adapter.peek(view).has_address(0x800110)

    def test_recorded_exports_are_moved_too(self, view):
        adapter.record_export(view, [make_item("a", addr=0x400110)])
        view.rebase_in_place(0x10000)
        (snapshot,) = adapter.merge_candidates(view)
        assert snapshot.items[0].addr == 0x10110


# ------------------------------------------------------------------- backups


class TestBackups:
    def test_rotation_keeps_eight_distinct_backups(self, view):
        for number in range(10):
            view.store_metadata(adapter.METADATA_KEY, f"broken {number}")
            adapter.load_store(view)
        values = [raw for _, raw in adapter.list_backups(view)]
        assert values == [f"broken {number}" for number in range(9, 1, -1)]
        assert [key for key, _ in adapter.list_backups(view)] == list(adapter.BACKUP_KEYS)

    def test_a_value_already_backed_up_is_not_copied_again(self, view):
        view.store_metadata(adapter.METADATA_KEY, "broken")
        adapter.load_store(view)
        adapter._REPORTED.clear()  # as in a new session
        _, report = adapter.load_store(view)
        assert not report.backed_up and len(adapter.list_backups(view)) == 1

    def test_backup_current(self, view):
        assert adapter.backup_current(view) is False  # nothing stored
        adapter.save_store(view, _store(make_item("a")))
        assert adapter.backup_current(view) is True
        assert adapter.backup_current(view) is False  # same value
        assert adapter.read_stored(view, adapter.list_backups(view)[0][1]).items[0].id == "a"

    def test_list_backups_skips_failing_keys(self, view, monkeypatch):
        view.store_metadata(adapter.BACKUP_METADATA_KEY, "x")
        real = view.query_metadata

        def flaky(key):
            if key.endswith(".1"):
                raise RuntimeError("x")
            return real(key)

        monkeypatch.setattr(view, "query_metadata", flaky)
        assert adapter.list_backups(view) == [(adapter.BACKUP_METADATA_KEY, "x")]

    def test_read_stored_rejects_garbage(self, view):
        with pytest.raises(ParseError):
            adapter.read_stored(view, "garbage")
        with pytest.raises(ParseError, match="is a int"):
            adapter.read_stored(view, 5)

    def test_problem_text(self, view):
        assert adapter.LoadReport().problem is None
        view.store_metadata(adapter.METADATA_KEY, "garbage")
        _, report = adapter.load_store(view)
        assert report.first and report.problem.startswith("The stored work list cannot be read (invalid JSON")
        assert "Restore Backup..." in report.problem
        _, again = adapter.load_store(view)
        assert not again.first
        newer = json.dumps({"format": "work-list", "schema": 5, "items": []})
        view.store_metadata(adapter.METADATA_KEY, newer)
        assert adapter.load_store(view)[1].problem is None  # read-only lists are refused instead
        document = {"format": "work-list", "schema": 2, "items": [{"id": "a", "title": ""}, {"id": "b", "title": ""}]}
        view.store_metadata(adapter.METADATA_KEY, json.dumps(document))
        assert adapter.load_store(view)[1].problem.startswith("2 stored work items cannot be read")

    def test_remove_metadata_failures_are_ignored(self, view, monkeypatch):
        monkeypatch.setattr(view, "remove_metadata", lambda key: (_ for _ in ()).throw(RuntimeError("x")))
        adapter._remove(view, "k")
        monkeypatch.setattr(view, "remove_metadata", None)
        adapter._remove(view, "k")


# ------------------------------------------------------------------ lookups


class TestLookups:
    def test_containing_function_and_ranges(self, view):
        assert adapter.containing_function(view, 0x400150).name == "main"
        assert adapter.containing_function(view, 0x400900) is None
        assert adapter.function_ranges(view.get_function_at(0x400100)) == [(0x400100, 0x400180)]
        func = view.get_function_at(0x400200)
        func.address_ranges = [bn.FakeAddressRange(0x400200, 0x400240), (5, 1), "junk", (1, 2, 3)]
        assert adapter.function_ranges(func) == [(0x400200, 0x400240)]

        class Broken:
            @property
            def address_ranges(self):
                raise RuntimeError("x")

        assert adapter.function_ranges(Broken()) == []

    def test_resolve_functions(self, view):
        items = [make_item("a", addr=0x400110), make_item("b", addr=0x400110, func_addr=0x400100), make_item("c"), make_item("d", addr=0x400900)]
        assert adapter.resolve_functions(view, items) == {"a": 0x400100}

    def test_address_names(self, view):
        view.define_user_symbol(bn.FakeSymbol(bn.SymbolType.DataSymbol, 0x400800, "g_config"))
        items = [
            make_item("a", addr=0x400110, func_addr=0x400100),
            make_item("b", addr=0x400100, func_addr=0x400100),
            make_item("c", addr=0x400800),
            make_item("d", addr=0x400810),
            make_item("e", addr=0x400800),
            make_item("f"),
            make_item("g", addr=0x400150),
        ]
        names = adapter.function_names(view, [0x400100])
        result = adapter.address_names(view, items, names, {"g": 0x400100})
        assert result == {0x400110: "main+0x10", 0x400800: "g_config", 0x400150: "main+0x50"}

    def test_address_names_tolerate_failures(self, view, monkeypatch):
        monkeypatch.setattr(view, "get_symbol_at", lambda addr: (_ for _ in ()).throw(RuntimeError("x")))
        assert adapter.address_names(view, [make_item("a", addr=0x400800)], {}, {}) == {}

    def test_navigate(self, view):
        assert adapter.navigate(view, 0x400110) is True and view.navigations == [("Linear:PE", 0x400110)]
        assert adapter.navigate(object(), 1) is False


# --------------------------------------------------------------------- files


class TestFileEncodings:
    def test_fallback_encodings(self, monkeypatch):
        monkeypatch.setattr(adapter.locale, "getpreferredencoding", lambda do_setlocale=True: "cp932")
        assert adapter.fallback_encodings() == ("cp932", "cp1252")
        monkeypatch.setattr(adapter.locale, "getpreferredencoding", lambda do_setlocale=True: "UTF-8")
        assert adapter.fallback_encodings() == ("cp1252",)
        monkeypatch.setattr(adapter.locale, "getpreferredencoding", lambda do_setlocale=True: "no-such-codec")
        assert adapter.fallback_encodings() == ("cp1252",)
        monkeypatch.setattr(adapter.locale, "getpreferredencoding", lambda do_setlocale=True: (_ for _ in ()).throw(RuntimeError("x")))
        assert adapter.fallback_encodings() == ("cp1252",)

    def test_csv_in_the_system_code_page(self, tmp_path, monkeypatch):
        monkeypatch.setattr(adapter.locale, "getpreferredencoding", lambda do_setlocale=True: "cp932")
        path = tmp_path / "excel.csv"
        path.write_bytes("id,title\r\nx1,\u65e5\u672c\r\n".encode("cp932"))
        result = adapter.read_items_file(str(path))
        assert result.items[0].title == "\u65e5\u672c" and result.encoding == "cp932"
        with pytest.raises(ParseError, match="excel.csv: CSV input is not valid UTF-8"):
            adapter.read_items_file(str(path), encodings=())

    def test_non_utf8_json_is_refused(self, tmp_path):
        path = tmp_path / "list.json"
        path.write_bytes("{\"x\": \"caf\xe9\"}".encode("cp1252"))
        with pytest.raises(ParseError, match="list.json is not valid UTF-8"):
            adapter.read_items_file(str(path))

    def test_files_without_extension(self, tmp_path):
        utf16 = tmp_path / "list"
        utf16.write_bytes('{"format": "work-list", "schema": 2, "items": [{"id": "a", "title": "A"}]}'.encode("utf-16"))
        assert adapter.read_items_file(str(utf16)).items[0].id == "a"
        ansi = tmp_path / "rows"
        ansi.write_bytes("id;title\r\na;caf\xe9\r\n".encode("cp1252"))
        assert adapter.read_items_file(str(ansi), encodings=["cp1252"]).items[0].title == "caf\xe9"

    def test_merge_reads_keep_rows_without_ids_out(self, tmp_path):
        path = tmp_path / "rows.csv"
        path.write_text("id,title\r\na,A\r\n,B\r\n", encoding="utf-8")
        result = adapter.read_items_file(str(path), id_factory=None)
        assert [item.id for item in result.items] == ["a"] and result.skipped == 1
        assert result.columns == frozenset({"id", "title"})


class TestParseLocation:
    def test_hex_symbols_and_expressions(self, view):
        assert adapter.parse_location(view, "") is None and adapter.parse_location(view, "  ") is None
        assert adapter.parse_location(view, "0x400110") == 0x400110
        assert adapter.parse_location(view, "400110") == 0x400110
        assert adapter.parse_location(view, "main") == 0x400100
        assert adapter.parse_location(view, "main+0x20") == 0x400120
        assert adapter.parse_location(view, "$+4", 0x400200) == 0x400204
        assert adapter.parse_location(view, ".text") == 0x400000

    def test_without_an_expression_parser(self, view, monkeypatch):
        monkeypatch.setattr(view, "parse_expression", None)
        assert adapter.parse_location(view, "0x10") == 0x10
        with pytest.raises(ValidationError, match="'main' is not a hexadecimal address, symbol or expression"):
            adapter.parse_location(view, "main")

    def test_unusable_results_fall_back_to_hex(self, view, monkeypatch):
        monkeypatch.setattr(view, "parse_expression", lambda text, here: -1)
        assert adapter.parse_location(view, "10") == 0x10
        monkeypatch.setattr(view, "parse_expression", lambda text, here: True)
        assert adapter.parse_location(view, "20") == 0x20

    def test_errors(self, view):
        with pytest.raises(ValidationError, match="not a hexadecimal address, symbol or expression"):
            adapter.parse_location(view, "no such thing")
        with pytest.raises(ValidationError, match="must be text"):
            adapter.parse_location(view, 5)  # type: ignore[arg-type]
