"""Core behaviour added for usability: spreadsheet round trips, search, reports, merge details."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from _support import make_item
from work_list.core.errors import MergeError, ParseError, ValidationError
from work_list.core.exporters import (
    conflicts_to_markdown,
    describe_conflict,
    from_csv,
    guard_cell,
    load_csv,
    merge_preview_markdown,
    parse_csv_records,
    to_csv,
    to_json,
    to_markdown,
    to_text,
    unguard_cell,
)
from work_list.core.merge import Conflict, ConflictKind, Side, three_way_merge
from work_list.core.models import (
    MAX_ADDRESS,
    MAX_LABELS,
    WorkItem,
    normalize_labels,
    normalize_spreadsheet_timestamp,
    relocate_address,
)
from work_list.core.reader import decode_text, decode_text_detailed
from work_list.core.store import Filter, WorkListStore, decode_document, encode_document, load_document_object


# ------------------------------------------------------------------ models


class TestSpreadsheetTimestamps:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("2026-01-31T12:00:00Z", "2026-01-31T12:00:00Z"),
            ("2026/01/31 12:00", "2026-01-31T12:00:00Z"),
            ("2026/1/31 9:05:07", "2026-01-31T09:05:07Z"),
            ("2026.01.31", "2026-01-31T00:00:00Z"),
            ("2026-1-31", "2026-01-31T00:00:00Z"),
            ("1/31/2026 1:05 PM", "2026-01-31T13:05:00Z"),
            ("1/31/2026 12:05 a.m.", "2026-01-31T00:05:00Z"),
            ("12/31/2026 12:00 pm", "2026-12-31T12:00:00Z"),
            ("31.01.2026 12:00:30", "2026-01-31T12:00:30Z"),
            ("31-01-2026", "2026-01-31T00:00:00Z"),
            ("5/5/2026", "2026-05-05T00:00:00Z"),
            ("", ""),
        ],
    )
    def test_accepted(self, text, expected):
        assert normalize_spreadsheet_timestamp(text) == expected

    @pytest.mark.parametrize(
        ("text", "message"),
        [
            ("1/2/2026", "ambiguous"),
            ("2026/02/30", "not a valid date and time"),
            ("2026/01/31 25:00", "not a valid date and time"),
            ("1/31/2026 13:00 PM", "invalid 12-hour time"),
            ("1/31/2026 0:00 AM", "invalid 12-hour time"),
            ("2026/01-31", "not a date and time such as"),
            ("yesterday", "not a date and time such as"),
            ("x" * 41, "not a date and time"),
        ],
    )
    def test_rejected(self, text, message):
        with pytest.raises(ValidationError, match=message):
            normalize_spreadsheet_timestamp(text, "created")

    def test_non_strings(self):
        with pytest.raises(ValidationError, match="must be a string"):
            normalize_spreadsheet_timestamp(5)


class TestLabelsAndAddresses:
    def test_labels_are_unique_ignoring_case(self):
        assert normalize_labels(["Crypto", "crypto", "CRYPTO", "b"]) == ["b", "Crypto"]
        assert WorkItem(id="a", title="t", labels=["x", "X"]).labels == ["x"]

    def test_case_duplicates_do_not_count_against_the_limit(self):
        labels = [f"l{n}" for n in range(MAX_LABELS)] + [f"L{n}" for n in range(MAX_LABELS)]
        assert len(normalize_labels(labels)) == MAX_LABELS

    def test_relocate_address(self):
        assert relocate_address(None, 5) is None
        assert relocate_address(0x10, 0x10) == 0x20
        assert relocate_address(0x10, -0x20) == MAX_ADDRESS - 0xF


# ------------------------------------------------------------------ reader


class TestEncodingFallback:
    def test_utf8_and_marks_need_no_fallback(self):
        assert decode_text_detailed("caf\xe9".encode("utf-8"), fallback_encodings=["cp1252"]) == ("caf\xe9", None)
        assert decode_text_detailed("\ufeffx") == ("x", None)
        assert decode_text_detailed(b"\xef\xbb\xbfx", fallback_encodings=["cp1252"]) == ("x", None)

    def test_fallbacks_in_order(self):
        data = "\u65e5\u672c".encode("cp932")
        assert decode_text_detailed(data, fallback_encodings=["bogus-codec", "cp932", "cp1252"]) == ("\u65e5\u672c", "cp932")
        assert decode_text_detailed("caf\xe9".encode("cp1252"), fallback_encodings=[5, "cp1252"]) == ("caf\xe9", "cp1252")  # type: ignore[list-item]

    def test_nothing_decodes(self):
        with pytest.raises(ParseError, match="not valid UTF-8 \\(byte offset 0\\)"):
            decode_text_detailed(b"\x81", fallback_encodings=["cp1252"])  # 0x81 is undefined in cp1252
        with pytest.raises(ParseError, match="not valid UTF-16"):
            decode_text_detailed(b"\xff\xfe\x00", fallback_encodings=["cp1252"])  # a mark rules out fallbacks
        with pytest.raises(ParseError, match="not valid UTF-8"):
            decode_text(b"\xe9")


# --------------------------------------------------------------------- CSV


class TestSpreadsheetCsv:
    def test_semicolon_and_tab_separators(self):
        assert parse_csv_records("a;b\r\n1;2\r\n", delimiter=";") == [["a", "b"], ["1", "2"]]
        assert parse_csv_records('"x;y";z', delimiter=";") == [["x;y", "z"]]
        assert parse_csv_records("a\tb", delimiter="\t") == [["a", "b"]]
        with pytest.raises(ValueError, match="unsupported CSV delimiter"):
            parse_csv_records("a", delimiter="|")
        with pytest.raises(ParseError, match="after a closing quote"):
            parse_csv_records('"x",y', delimiter=";")

    def test_delimiter_is_detected_from_the_header(self):
        (item,) = from_csv("id;title;labels\r\nx1;T, with comma;a\r\n")
        assert (item.id, item.title) == ("x1", "T, with comma")
        (item,) = from_csv("\r\nid\ttitle\r\nx1\tT\r\n")
        assert item.title == "T"
        with pytest.raises(ParseError, match="no header row"):
            load_csv("\r\n\r\n")

    def test_columns_are_reported(self):
        result = load_csv("Title,ID,Notes\r\nT,x1,n\r\n")
        assert result.columns == frozenset({"id", "title", "notes"})
        assert load_csv(to_csv([make_item("a")])).columns == frozenset(result.columns | {"addr", "func_addr", "status", "priority", "owner", "labels", "created", "updated"})

    def test_spreadsheet_timestamps(self):
        text = "id,title,created,updated\r\na,t,2026/01/31 12:00,1/31/2026 1:00 PM\r\nb,u,1/2/2026,\r\n"
        result = load_csv(text)
        first, second = result.items
        assert (first.created, first.updated) == ("2026-01-31T12:00:00Z", "2026-01-31T13:00:00Z")
        assert (second.created, second.updated) == ("", "")
        assert result.skipped == 0
        assert any("row 2: created '1/2/2026' is ambiguous" in warning and "treated as unknown" in warning for warning in result.warnings)
        with pytest.raises(ParseError, match="row 2: created '1/2/2026' is ambiguous"):
            load_csv(text, strict=True)

    def test_updated_before_created_is_raised_to_created(self):
        (item,) = from_csv("id,title,created,updated\r\na,t,2026-02-01T00:00:00Z,2026-01-01T00:00:00Z\r\n")
        assert item.updated == item.created == "2026-02-01T00:00:00Z"

    def test_other_encodings_with_a_warning(self):
        data = "id;title\r\nx1;\u65e5\u672c\u8a9e\r\n".encode("cp932")
        result = load_csv(data, encodings=["cp932"])
        assert result.items[0].title == "\u65e5\u672c\u8a9e" and result.encoding == "cp932"
        assert "the file is not UTF-8 and was read as cp932; check its non-ASCII text" in result.warnings
        with pytest.raises(ParseError, match="not valid UTF-8"):
            load_csv(data)

    def test_missing_id_column_message(self):
        with pytest.raises(ParseError, match="no 'id' column \\(it is needed to match items\\)"):
            load_csv("title\r\nx\r\n")

    @pytest.mark.parametrize("cell", ["|cmd", "\uff1d1+1", "\uff0b1", "\uff0d1", "\uff20SUM()", "\uff5cx"])
    def test_more_formula_triggers(self, cell):
        assert guard_cell(cell) == "'" + cell and unguard_cell(guard_cell(cell)) == cell

    def test_full_width_triggers_round_trip(self):
        item = make_item("a1", "\uff1dHYPERLINK()", owner="|pipe")
        assert from_csv(to_csv([item])) == [item]


# ---------------------------------------------------------------- documents


class TestDocumentHeader:
    def test_header_values_round_trip(self):
        text = encode_document([make_item("a")], image_base=0x400000, revision="a" * 32, base_revision="b" * 32)
        raw = json.loads(text)
        assert list(raw) == ["format", "schema", "image_base", "revision", "base_revision", "items"]
        result = decode_document(text)
        assert (result.image_base, result.revision, result.base_revision) == (0x400000, "a" * 32, "b" * 32)
        assert json.loads(to_json([], image_base=0, revision="c" * 8))["image_base"] == 0

    @pytest.mark.parametrize(
        ("key", "value"),
        [("image_base", -1), ("image_base", "0x1000"), ("revision", "XYZ"), ("base_revision", "a" * 7), ("revision", 5)],
    )
    def test_invalid_header_values(self, key, value):
        raw = {"format": "work-list", "schema": 2, key: value, "items": []}
        with pytest.raises(ParseError):
            load_document_object(raw, strict=True)
        result = load_document_object(raw, strict=False)
        assert getattr(result, key) is None and any(f"ignored the document key '{key}'" in w for w in result.warnings)

    def test_null_header_values_are_ignored(self):
        raw = {"format": "work-list", "schema": 2, "revision": None, "items": []}
        assert load_document_object(raw).revision is None

    def test_encoding_rejects_invalid_header_values(self):
        with pytest.raises(ValidationError):
            encode_document([], revision="not hex")
        with pytest.raises(ValidationError):
            encode_document([], image_base=-5)
        with pytest.raises(ValidationError, match="image_base must be an integer"):
            encode_document([], image_base=True)  # type: ignore[arg-type]

    def test_schema_1_documents_have_no_header_values(self):
        result = load_document_object({"version": 1, "items": []})
        assert result.image_base is None and result.revision is None


# ------------------------------------------------------------------- store


class TestStoreQueries:
    def test_in_function_uses_the_ranges(self):
        store = WorkListStore(
            [
                make_item("a", addr=0x401010),
                make_item("b", addr=0x500000, func_addr=0x401000),
                make_item("c", addr=0x401000),
                make_item("d", addr=0x402000),
                make_item("e"),
            ]
        )
        assert [item.id for item in store.in_function(0x401000)] == ["b", "c"]
        assert [item.id for item in store.in_function(0x401000, [(0x401000, 0x401100)])] == ["a", "b", "c"]
        assert [item.id for item in store.in_function(0x401000, [(0x401000, 0x401100), (0x402000, 0x402001)])] == ["a", "b", "c", "d"]

    def test_in_range(self):
        store = WorkListStore([make_item("a", addr=0x10), make_item("b", addr=0x20), make_item("c")])
        assert [item.id for item in store.in_range(0x10, 0x20)] == ["a"]
        assert store.in_range(0x20, 0x20) == []

    @pytest.mark.parametrize(
        ("ranges", "message"),
        [([(1,)], "pair"), ([5], "pair"), ([(None, 5)], "needs a start and an end"), ([(-1, 5)], "outside"), ([("a", 5)], "integer")],
    )
    def test_invalid_ranges(self, ranges, message):
        with pytest.raises(ValidationError, match=message):
            WorkListStore().in_function(0, ranges)

    def test_too_many_ranges(self, monkeypatch):
        from work_list.core import store as store_module

        monkeypatch.setattr(store_module, "MAX_ITEMS", 2)
        with pytest.raises(ValidationError, match="more than 2 address ranges"):
            WorkListStore().in_function(0, [(0, 1)] * 3)

    def test_function_criterion_and_haystack(self):
        items = [make_item("a", "One", priority="critical"), make_item("b", "Two", status="wontfix")]
        names = {"a": "DecryptBlob", "b": ""}
        assert Filter(function="crypt").apply(items, lambda item: names[item.id]) == [items[0]]
        assert Filter(function="crypt").apply(items) == []
        assert Filter(function="  ").function is None and Filter(function="  ").is_empty
        assert Filter(search_text="critical").apply(items) == [items[0]]
        assert Filter(search_text="won't").apply(items) == [items[1]]
        assert Filter(search_text="decryptblob").apply(items, lambda item: names[item.id]) == [items[0]]
        store = WorkListStore(items)
        assert store.filter(Filter(function="blob"), function_name_of=lambda item: names[item.id]) == [items[0]]
        assert store.filter(function="blob", function_name_of=lambda item: names[item.id]) == [items[0]]
        with pytest.raises(ValidationError, match="function filter must be a string"):
            Filter(function=5)


# ------------------------------------------------------------------- merge


class TestMergeLocationAndLabels:
    BASE = make_item("x", "T", addr=0x401000, func_addr=0x400F00, labels=["crypto"])

    def test_location_merges_as_one_value(self):
        moved = replace(self.BASE, addr=0x402000, func_addr=0x401F00)
        relinked = replace(self.BASE, func_addr=0x400E00)
        result = three_way_merge([self.BASE], [moved], [relinked])
        assert result.conflicts[0].fields == ("addr", "func_addr")
        assert (result.merged[0].addr, result.merged[0].func_addr) == (0x402000, 0x401F00)  # never a mix
        remote = three_way_merge([self.BASE], [moved], [relinked], prefer="remote").merged[0]
        assert (remote.addr, remote.func_addr) == (0x401000, 0x400E00)

    def test_location_conflict_reports_only_differing_parts(self):
        moved = replace(self.BASE, addr=0x402000)
        moved_elsewhere = replace(self.BASE, addr=0x403000)
        assert three_way_merge([self.BASE], [moved], [moved_elsewhere]).conflicts[0].fields == ("addr",)

    def test_location_changed_on_one_side(self):
        moved = replace(self.BASE, addr=0x402000, func_addr=None)
        retitled = replace(self.BASE, title="New")
        merged = three_way_merge([self.BASE], [retitled], [moved])
        assert merged.clean and (merged.merged[0].title, merged.merged[0].addr, merged.merged[0].func_addr) == ("New", 0x402000, None)

    def test_labels_ignore_case(self):
        local = replace(self.BASE, labels=["Crypto", "local"], notes="l")  # respelled crypto
        remote = replace(self.BASE, labels=["crypto", "remote"], owner="r")
        merged = three_way_merge([self.BASE], [local], [remote])
        assert merged.clean and merged.merged[0].labels == ["Crypto", "local", "remote"]
        respelled_remotely = three_way_merge([self.BASE], [replace(self.BASE, notes="n")], [replace(self.BASE, labels=["CRYPTO"])])
        assert respelled_remotely.merged[0].labels == ["CRYPTO"]
        added_both = three_way_merge([], [make_item("n", labels=["New"])], [make_item("n", labels=["new"], notes="x")])
        assert added_both.merged[0].labels == ["New"]

    def test_resolutions_per_item(self):
        base = [make_item("a", "A"), make_item("b", "B")]
        local = [make_item("a", "A local"), make_item("b", "B local")]
        remote = [make_item("a", "A remote"), make_item("b", "B remote")]
        result = three_way_merge(base, local, remote, resolutions={"a": "remote"})
        assert [item.title for item in result.merged] == ["A remote", "B local"]
        assert [conflict.resolution for conflict in result.conflicts] == [Side.REMOTE, Side.LOCAL]
        result = three_way_merge(base, local, remote, prefer=Side.REMOTE, resolutions={"b": Side.LOCAL})
        assert [item.title for item in result.merged] == ["A remote", "B local"]
        with pytest.raises(MergeError, match="resolutions must map"):
            three_way_merge(base, local, remote, resolutions=[("a", "remote")])  # type: ignore[arg-type]
        with pytest.raises(MergeError, match="prefer must be"):
            three_way_merge(base, local, remote, resolutions={"a": "sideways"})


# ----------------------------------------------------------------- reports


class TestFieldResolutions:
    BASE = make_item("x", "T", addr=0x401000, func_addr=0x400F00, notes="n", owner="o")

    def test_each_field_can_take_another_side(self):
        local = replace(self.BASE, title="L", notes="local notes", addr=0x402000, func_addr=0x401F00)
        remote = replace(self.BASE, title="R", notes="remote notes", addr=0x403000, func_addr=0x402F00)
        result = three_way_merge([self.BASE], [local], [remote], resolutions={"x": {"title": "remote", "addr": Side.LOCAL}})
        merged = result.merged[0]
        assert (merged.title, merged.notes, merged.addr, merged.func_addr) == ("R", "local notes", 0x402000, 0x401F00)
        (conflict,) = result.conflicts
        assert conflict.field_resolutions == (
            ("title", Side.REMOTE),
            ("addr", Side.LOCAL),
            ("func_addr", Side.LOCAL),
            ("notes", Side.LOCAL),
        )
        assert conflict.resolution is Side.LOCAL  # most fields

    def test_func_addr_choice_moves_the_whole_location(self):
        local = replace(self.BASE, addr=0x402000, func_addr=0x401F00)
        remote = replace(self.BASE, addr=0x403000, func_addr=0x402F00)
        merged = three_way_merge([self.BASE], [local], [remote], resolutions={"x": {"func_addr": "remote"}}).merged[0]
        assert (merged.addr, merged.func_addr) == (0x403000, 0x402F00)

    def test_majority_and_labels(self):
        local = replace(self.BASE, title="L", owner="lo", labels=[f"l{n}" for n in range(MAX_LABELS)])
        remote = replace(self.BASE, title="R", owner="ro", labels=[f"r{n}" for n in range(MAX_LABELS)])
        result = three_way_merge([self.BASE], [local], [remote], resolutions={"x": {"title": "remote", "labels": "remote"}})
        merged, conflict = result.merged[0], result.conflicts[0]
        assert merged.title == "R" and merged.owner == "lo" and merged.labels[0].startswith("r")
        assert conflict.resolution is Side.REMOTE  # two of three fields

    def test_field_choices_do_not_apply_to_delete_conflicts(self):
        local = replace(self.BASE, title="changed")
        result = three_way_merge([self.BASE], [local], [], resolutions={"x": {"title": "remote"}})
        assert result.merged == [local] and result.conflicts[0].field_resolutions == ()

    def test_bad_field_sides(self):
        with pytest.raises(MergeError, match="prefer must be"):
            three_way_merge([self.BASE], [self.BASE], [self.BASE], resolutions={"x": {"title": "both"}})

    def test_field_text(self):
        from work_list.core.exporters import field_text

        item = make_item("x", "T" * 100, addr=0x401000, status="in_progress", labels=["a", "b"])
        assert field_text(item, "title") == "T" * 57 + "..."
        assert field_text(item, "title", None) == "T" * 100
        assert (field_text(item, "addr"), field_text(item, "func_addr")) == ("0x401000", "none")
        assert (field_text(item, "status"), field_text(item, "labels"), field_text(item, "notes")) == ("In progress", "a, b", "empty")
        with pytest.raises(ValueError, match="unknown field"):
            field_text(item, "colour")
        with pytest.raises(TypeError):
            field_text("x", "title")  # type: ignore[arg-type]


class TestReports:
    def test_report_options(self):
        items = [
            make_item("a1", "In main", addr=0x401010),
            make_item("b2", "Data", addr=0x402000, notes="see 0x401010 and 0X401010, 0x5 but not 0x12345678901234567 or x0x9"),
            make_item("c3", "Third"),
        ]
        markdown = to_markdown(
            items,
            link_addresses=True,
            max_rows=2,
            function_names={0x401000: "main"},
            resolved_functions={"a1": 0x401000},
            address_names={0x401010: "main+0x10", 0x402000: "g_config"},
            warnings=["2 stored items cannot be read"],
        )
        assert "**Warning:** 2 stored items cannot be read" in markdown
        assert "3 items (3 to do" in markdown
        assert "[`0x401010` main+0x10](binaryninja://?expr=0x401010)" in markdown
        assert "| [main](binaryninja://?expr=0x401000) |" in markdown
        assert "[`0x402000` g\\_config]" in markdown
        assert "Only the first 2 of 3 items are listed." in markdown and "`c3`" not in markdown
        assert "Addresses in the notes: [`0x401010`](binaryninja://?expr=0x401010), [`0x5`](binaryninja://?expr=0x5)" in markdown
        assert "0x12345678901234567" not in markdown.split("Addresses in the notes:")[1]
        plain = to_markdown(items, address_names={0x401010: "main+0x10"})
        assert "`0x401010` main+0x10 |" in plain and "Addresses in the notes" not in plain

    def test_note_links_are_capped(self):
        notes = " ".join(f"0x{n:x}" for n in range(1, 40))
        markdown = to_markdown([make_item("a", notes=notes)], link_addresses=True)
        assert markdown.count("binaryninja://?expr=") == 20

    def test_empty_messages(self):
        assert to_markdown([], empty_message="No open <items>.").endswith("No open \\<items\\>.\n")
        assert to_text([], empty_message="  nothing   here ") == "Work List: 0 items (0 to do, 0 in progress, 0 done, 0 won't fix)\nnothing here\n"
        assert to_text([], warnings=["careful  now"]).split("\n")[1] == "Warning: careful now"

    def test_text_rows_are_limited(self):
        items = [make_item(f"i{n}", addr=0x401000) for n in range(3)]
        text = to_text(items, max_rows=1, resolved_functions={"i0": 0x401000}, function_names={0x401000: "main"})
        assert text.count("\n") == 3 and text.endswith("... and 2 more items\n") and "(function main)" in text

    @pytest.mark.parametrize("value", [0, -1, True, 1.5])
    def test_invalid_row_limits(self, value):
        with pytest.raises(ValueError, match="max_rows"):
            to_markdown([], max_rows=value)

    def test_conflict_details_show_full_values(self):
        base = make_item("x", "T", notes="base")
        local = replace(base, notes="mine " + "m" * 100 + "\n```\ncode")
        remote = replace(base, notes="theirs")
        conflict = three_way_merge([base], [local], [remote]).conflicts[0]
        markdown = conflicts_to_markdown([conflict])
        details = markdown.split("## Details")[1]
        assert "**notes**, mine:" in details and "m" * 100 in details and "````" in details
        assert "**notes**, theirs:" in details and "theirs" in details
        deleted = Conflict("y", ConflictKind.MODIFY_DELETE, base, local, None, ("notes",))
        assert "deleted" in conflicts_to_markdown([deleted]).split("## Details")[1]
        empty_notes = Conflict("z", ConflictKind.MODIFY_MODIFY, base, replace(base, notes=""), remote, ("notes",))
        assert "empty" in conflicts_to_markdown([empty_notes]).split("## Details")[1]
        titled = Conflict("w", ConflictKind.ADD_ADD, None, replace(base, title="L"), replace(base, title="R"), ())
        details = conflicts_to_markdown([titled]).split("## Details")[1]
        assert "**title**, mine:" in details and "\nR" in details

    def test_describe_conflict(self):
        base = make_item("x")
        conflict = Conflict("x", ConflictKind.MODIFY_MODIFY, base, base, base, ("title", "notes"))
        assert describe_conflict(conflict) == "changed on both sides (title, notes)"
        assert describe_conflict(replace(conflict, kind=ConflictKind.DELETE_MODIFY, fields=())) == "deleted here, changed in the other list"
        with pytest.raises(TypeError):
            describe_conflict("x")  # type: ignore[arg-type]

    def test_merge_preview(self):
        base = [make_item("keep", "Keep"), make_item("edit", "Edit", status="todo"), make_item("gone", "Gone", addr=0x401000)]
        remote = [base[0], replace(base[1], status="done", title="Edited"), make_item("new", "New")]
        merge = three_way_merge(base, base, remote)
        preview = merge_preview_markdown(merge, base, title="Preview", notes=["Base: export"], link_addresses=True)
        assert preview.startswith("# Preview\n\nBase: export\n\n1 added, 1 changed, 1 removed, 0 conflicts.")
        assert "## Removed (1)" in preview and "[`0x401000`](binaryninja://?expr=0x401000)" in preview
        assert "title: Edit -> Edited; status: To do -> Done" in preview
        assert "## Added (1)" in preview and "`new`" in preview
        unchanged = merge_preview_markdown(three_way_merge(base, base, base), base)
        assert "## " not in unchanged
        with pytest.raises(TypeError):
            merge_preview_markdown("nope", [])  # type: ignore[arg-type]
