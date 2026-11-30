"""CSV/JSON/Markdown/text exporters, CSV reader, round trips and escaping."""

from __future__ import annotations

import csv
import io
import json
import re

import pytest

from _support import Ids, make_item
from work_list.core.errors import CapacityError, DuplicateIdError, ParseError
from work_list.core.exporters import (
    CSV_COLUMNS,
    MAX_CSV_COLUMNS,
    conflicts_to_markdown,
    format_csv_records,
    from_csv,
    from_json,
    guard_cell,
    load_csv,
    load_json,
    merge_preview_markdown,
    parse_csv_records,
    to_csv,
    to_json,
    to_markdown,
    to_text,
    unguard_cell,
)
from work_list.core.merge import three_way_merge
from work_list.core.models import FIELD_NAMES, Priority, Status, WorkItem
from work_list.core.store import decode_document


@pytest.fixture
def items() -> list[WorkItem]:
    return [
        make_item("a1b2c3d4e5", "Decrypt config | blob", addr=0x401000, func_addr=0x400F00, status="in_progress",
                  priority="high", owner="alice", labels=["crypto", "config"], notes="key at 0x403000\nsee `xor`",
                  created="2026-01-03T00:00:00Z", updated="2026-01-04T05:06:07Z"),
        make_item("b2", '=HYPERLINK("http://x","click")', owner="+bob", labels=["-dash", "@at"],
                  notes="'quoted\n\"double\", comma", created="", updated=""),
        make_item("c3", "\u4e2d\u6587 title \U0001f4dd", addr=0, status="wontfix", priority="low", notes="```\ncode\n```"),
    ]


# ---------------------------------------------------------------------- JSON


class TestJson:
    def test_round_trip(self, items):
        text = to_json(items)
        assert text.endswith("\n") and "\u4e2d\u6587" in text  # readable UTF-8, not \u escapes
        assert from_json(text) == items
        assert from_json(text.encode("utf-8")) == items
        assert load_json(text).items == items and not load_json(text).warnings

    def test_same_format_as_the_store(self, items):
        assert json.loads(to_json(items)) == json.loads(to_json(decode_document(to_json(items)).items))
        assert json.loads(to_json(items))["schema"] == 2

    def test_empty(self):
        assert from_json(to_json([])) == []

    def test_indent(self, items):
        assert to_json(items, indent=4).startswith('{\n    "format"')

    def test_strictness(self):
        text = json.dumps({"format": "work-list", "schema": 2, "items": [{"id": "a", "title": "t", "x": 1}]})
        with pytest.raises(ParseError):
            from_json(text)
        assert from_json(text, strict=False) == [WorkItem("a", "t")]
        assert load_json(text).warnings == ["item 1: ignored unknown fields 'x'"]

    def test_duplicates_rejected_on_export(self):
        with pytest.raises(DuplicateIdError):
            to_json([make_item("a"), make_item("a")])


# ----------------------------------------------------------------------- CSV


class TestCsvRecords:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            # RFC 4180 section 2 examples.
            ("aaa,bbb,ccc\r\nzzz,yyy,xxx\r\n", [["aaa", "bbb", "ccc"], ["zzz", "yyy", "xxx"]]),
            ("aaa,bbb,ccc\r\nzzz,yyy,xxx", [["aaa", "bbb", "ccc"], ["zzz", "yyy", "xxx"]]),
            ('"aaa","bbb","ccc"\r\nzzz,yyy,xxx\r\n', [["aaa", "bbb", "ccc"], ["zzz", "yyy", "xxx"]]),
            ('"aaa","b\r\nbb","ccc"\r\nzzz,yyy,xxx\r\n', [["aaa", "b\r\nbb", "ccc"], ["zzz", "yyy", "xxx"]]),
            ('"aaa","b""bb","ccc"\r\n', [["aaa", 'b"bb', "ccc"]]),
            ("field_name,field_name,field_name\r\naaa,bbb,ccc\r\n", [["field_name"] * 3, ["aaa", "bbb", "ccc"]]),
            # Other line endings, empty fields and blank lines.
            ("a,b\nc,d\n", [["a", "b"], ["c", "d"]]),
            ("a,b\rc,d", [["a", "b"], ["c", "d"]]),
            ("a,,\r\n,,", [["a", "", ""], ["", "", ""]]),
            ('"",""', [["", ""]]),
            ("a\r\n\r\nb", [["a"], [""], ["b"]]),
            ("", []),
            ("x", [["x"]]),
            ("a, b ,c", [["a", " b ", "c"]]),
            ('"a,b","c\nd"', [["a,b", "c\nd"]]),
        ],
    )
    def test_known_answers(self, text, expected):
        assert parse_csv_records(text) == expected

    @pytest.mark.parametrize(
        ("text", "message"),
        [
            ('"abc', "unterminated quoted field starting on line 1"),
            ('a,b\r\nc,"d', "unterminated quoted field starting on line 2"),
            ('a,"b"c', "unexpected text after a closing quote on line 1"),
            ('ab"c', "unexpected quote inside an unquoted field on line 1"),
            ('a\n"b" x', "unexpected text after a closing quote on line 2"),
        ],
    )
    def test_malformed(self, text, message):
        with pytest.raises(ParseError, match=message):
            parse_csv_records(text)

    def test_limits(self):
        with pytest.raises(ParseError, match="more than 3 fields"):
            parse_csv_records("a,b,c,d", max_fields=3)
        with pytest.raises(ParseError, match="longer than 4 characters"):
            parse_csv_records("abcde", max_field_length=4)
        with pytest.raises(ParseError, match="longer than 4 characters"):
            parse_csv_records('"ab""cde"', max_field_length=4)
        with pytest.raises(ParseError, match="more than 2 records"):
            parse_csv_records("a\nb\nc\n", max_records=2)
        with pytest.raises(ParseError, match="more than 2 records"):
            parse_csv_records("a\nb\nc", max_records=2)
        assert parse_csv_records("a\nb\n", max_records=2) == [["a"], ["b"]]
        with pytest.raises(ParseError, match="must be text"):
            parse_csv_records(b"a,b")  # type: ignore[arg-type]

    def test_agrees_with_the_standard_library(self, items):
        # csv.reader is the reference implementation for well-formed input.
        text = to_csv(items) + 'x,"a\r\nb",,"""q"""\r\n'
        assert parse_csv_records(text) == list(csv.reader(io.StringIO(text, newline="")))

    def test_writer_matches_the_standard_library(self):
        rows = [["plain", "with,comma", 'with "quote"', "with\nnewline", "with\rcr", "", " padded "], ["x"] * 7]
        buffer = io.StringIO(newline="")
        csv.writer(buffer, lineterminator="\r\n").writerows(rows)
        assert format_csv_records(rows) == buffer.getvalue()

    def test_formula_guard(self):
        for cell in ("=1+1", "+1", "-1", "@SUM(A1)", "\tx", "\rx", "'x", "'=x", "''", "'"):
            guarded = guard_cell(cell)
            assert guarded == "'" + cell and unguard_cell(guarded) == cell
        for cell in ("", "a", "0x401000", " =x", "1-2", "a=b", "x'"):
            assert guard_cell(cell) == cell and unguard_cell(cell) == cell


class TestCsvItems:
    def test_known_answer(self):
        item = make_item("a1", "Fix, then \"ship\"", addr=0x401000, labels=["b", "a"], notes="l1\nl2",
                         owner="=cmd", created="2026-01-01T00:00:00Z", updated="2026-01-02T00:00:00Z")
        assert to_csv([item]) == (
            "id,title,addr,func_addr,status,priority,owner,labels,notes,created,updated\r\n"
            'a1,"Fix, then ""ship""",0x401000,,todo,medium,\'=cmd,a;b,"l1\nl2",2026-01-01T00:00:00Z,2026-01-02T00:00:00Z\r\n'
        )
        assert to_csv([item], formula_guard=False).count("'=cmd") == 0

    def test_header_only(self):
        assert to_csv([]) == ",".join(CSV_COLUMNS) + "\r\n"
        assert from_csv(to_csv([])) == []
        assert CSV_COLUMNS == FIELD_NAMES

    @pytest.mark.parametrize("guard", [True, False])
    def test_round_trip(self, items, guard):
        text = to_csv(items, formula_guard=guard)
        assert from_csv(text, formula_guard=guard) == items
        assert from_csv(text.encode("utf-8"), formula_guard=guard) == items
        assert from_csv(b"\xef\xbb\xbf" + text.encode("utf-8"), formula_guard=guard) == items
        assert from_csv(text.encode("utf-16"), formula_guard=guard) == items

    def test_guarded_cells_are_plain_text_for_spreadsheets(self, items):
        rows = list(csv.reader(io.StringIO(to_csv(items), newline="")))
        for row in rows[1:]:
            for cell in row:
                assert not cell or cell[0] not in "=+-@\t\r"

    def test_columns_in_any_order_and_case(self):
        text = "Title,STATUS,id,Labels\r\nFirst,done,x1,b;a\r\nSecond,,x2,\r\n"
        first, second = from_csv(text)
        assert (first.id, first.title, first.status, first.labels) == ("x1", "First", Status.DONE, ["a", "b"])
        assert (second.status, second.priority, second.labels) == (Status.TODO, Priority.MEDIUM, [])

    def test_hand_written_values(self):
        text = (
            "id,title,addr,func_addr,status,priority,owner,labels,notes,created,updated\n"
            "h1,Hand made,401000,0X400F00,In progress,CRITICAL, carol ,\"x, y; z\",,2026-01-01 10:00:00+01:00,\n"
        )
        (item,) = from_csv(text)
        assert (item.addr, item.func_addr, item.status, item.priority) == (0x401000, 0x400F00, Status.IN_PROGRESS, Priority.CRITICAL)
        assert item.owner == "carol" and item.labels == ["x", "y", "z"]
        assert item.created == "2026-01-01T09:00:00Z" and item.updated == ""

    def test_generated_ids_for_rows_without_one(self):
        text = "title,priority\r\nFirst,high\r\nSecond,low\r\n"
        with pytest.raises(ParseError, match="no 'id' column"):
            from_csv(text)
        first, second = from_csv(text, id_factory=Ids("csv"))
        assert (first.id, second.id) == ("csv0001", "csv0002")
        blank = from_csv("id,title\r\n,Untitled id\r\n", id_factory=Ids())
        assert blank[0].id == "id0001"
        with pytest.raises(ParseError, match="row 1: the id is empty"):
            from_csv("id,title\r\n,x\r\n")

    def test_blank_lines_are_skipped(self):
        assert [item.id for item in from_csv("\r\n\r\nid,title\r\n\r\na,t\r\n\r\n")] == ["a"]

    @pytest.mark.parametrize(
        ("text", "message"),
        [
            ("", "has no header row"),
            ("\r\n\r\n", "has no header row"),
            ("id,id,title\r\n", "repeats the column 'id'"),
            ("id\r\n", "no 'title' column"),
            ("id,title,colour\r\n", "unknown CSV column 'colour'"),
            ("id,title\r\na,b,c\r\n", "row 1: it has 3 fields, the header has 2"),
            ("id,title\r\na,\r\n", "row 1: title must not be empty"),
            ("id,title,addr\r\na,t,zz\r\n", "row 1: addr 'zz' is not a hexadecimal address"),
            ("id,title,status\r\na,t,paused\r\n", "row 1: unknown status 'paused'"),
            ("id,title,priority\r\na,t,urgent\r\n", "row 1: unknown priority 'urgent'"),
            ("id,title,labels\r\na,t,\"x\ty\"\r\n", "row 1: a label must not contain the character U\\+0009"),
            ("id,title,created\r\na,t,yesterday\r\n", "row 1: created 'yesterday' is not a date and time"),
            ("id,title\r\na,t\r\na,u\r\n", "row 2: duplicate id 'a'"),
            ("id,title\r\nbad id,t\r\n", "row 1: id 'bad id' must be"),
            ('id,title\r\na,"t\r\n', "unterminated quoted field"),
        ],
    )
    def test_strict_errors(self, text, message):
        with pytest.raises(ParseError, match=message):
            from_csv(text)

    def test_lenient_mode(self):
        text = "id,title,colour\r\na,ok,red\r\nb,,\r\nc,also ok,blue,extra\r\na,dup,x\r\nd,fine,\r\n"
        result = load_csv(text)
        assert [item.id for item in result.items] == ["a", "d"]
        assert result.skipped == 3
        assert result.warnings == [
            "ignored unknown CSV column 'colour'",
            "row 2 skipped: title must not be empty",
            "row 3 skipped: it has 4 fields, the header has 3",
            "row 4 skipped: duplicate id 'a'",
        ]
        assert from_csv(text, strict=False) == result.items

    def test_too_many_columns(self):
        header = ",".join(["id", "title"] + [f"c{n}" for n in range(MAX_CSV_COLUMNS)])
        with pytest.raises(ParseError, match="more than 64 fields"):
            load_csv(header + "\r\n")

    def test_export_size_limit(self, monkeypatch):
        import work_list.core.exporters as exporters

        monkeypatch.setattr(exporters, "MAX_INPUT_BYTES", 200)
        to_csv([make_item("a")])
        with pytest.raises(CapacityError, match="the limit is 200"):
            to_csv([make_item("a", notes="n" * 200)])

    def test_rejects_invalid_input_types(self):
        with pytest.raises(ParseError):
            from_csv(12)  # type: ignore[arg-type]
        with pytest.raises(DuplicateIdError):
            to_csv([make_item("a"), make_item("a")])


# ------------------------------------------------------------------ reports


class TestMarkdown:
    def test_structure(self, items):
        text = to_markdown(items, title="Work List: sample.exe", function_names={0x400F00: "decrypt_config"})
        lines = text.split("\n")
        assert lines[0] == "# Work List: sample.exe"
        assert lines[2] == "3 items (1 to do, 1 in progress, 0 done, 1 won't fix)"
        assert "| ID | Status | Priority | Title | Address | Function | Owner | Labels | Updated |" in lines
        row = next(line for line in lines if line.startswith("| `a1b2c3d4`"))
        assert row == (
            "| `a1b2c3d4` | In progress | High | Decrypt config \\| blob | `0x401000` | decrypt\\_config "
            "| alice | config, crypto | 2026-01-04T05:06:07Z |"
        )
        assert "## Notes" in lines and "### `a1b2c3d4` Decrypt config \\| blob" in lines
        assert text.endswith("\n")

    def test_summary_counts(self, items):
        assert "3 items (1 to do, 1 in progress, 0 done, 1 won't fix)" in to_markdown(items)
        assert "1 item (1 to do" in to_markdown([make_item()])

    def test_every_row_has_nine_cells(self, items):
        for line in to_markdown(items).split("\n"):
            if line.startswith("| `"):
                assert len(re.findall(r"(?<!\\)\|", line)) == 10

    def test_escaping_prevents_markup_and_html(self):
        nasty = make_item("x1", "<script>alert(1)</script> **bold** [link](javascript:x) `code` _u_ ~s~ &amp; #h | \\",
                          owner="<b>o</b>", labels=["<i>", "a|b"])
        text = to_markdown([nasty], title="T <img src=x>")
        assert "<script>" not in text and "<b>" not in text and "<img src=x>" not in text and "<i>" not in text
        assert re.search(r"(?<!\\)[<>]", text) is None  # every angle bracket is escaped
        assert "\\<script\\>alert(1)\\</script\\> \\*\\*bold\\*\\* \\[link\\](javascript:x) \\`code\\` \\_u\\_ \\~s\\~ \\&amp; \\#h \\| \\\\" in text
        assert "\\<b\\>o\\</b\\>" in text and "a\\|b" in text
        assert text.startswith("# T \\<img src=x\\>")

    def test_notes_are_fenced_safely(self, items):
        text = to_markdown(items)
        assert "```\nkey at 0x403000\nsee `xor`\n```" in text
        assert "````\n```\ncode\n```\n````" in text  # fence longer than any run inside

    def test_links_and_function_names(self, items):
        text = to_markdown(items, function_names={0x400F00: "sub_400f00"}, link_addresses=True)
        assert "[`0x401000`](binaryninja://?expr=0x401000)" in text
        assert "[sub\\_400f00](binaryninja://?expr=0x400f00)" in text
        assert "[`0x0`](binaryninja://?expr=0x0)" in text
        unnamed = to_markdown(items, link_addresses=True)
        assert "[`0x400f00`](binaryninja://?expr=0x400f00)" in unnamed
        blank_name = to_markdown(items, function_names={0x400F00: "   "})
        assert "`0x400f00`" in blank_name

    def test_empty(self):
        assert to_markdown([]) == "# Work List\n\nNo work items.\n"

    def test_deterministic(self, items):
        assert to_markdown(items) == to_markdown(list(items))


class TestText:
    def test_lines(self, items):
        text = to_text(items, title="Work List: sample.exe", function_names={0x400F00: "decrypt  config"})
        lines = text.rstrip("\n").split("\n")
        assert lines[0] == "Work List: sample.exe: 3 items (1 to do, 1 in progress, 0 done, 1 won't fix)"
        assert lines[1] == (
            "a1b2c3d4  In progress  High      0x401000            Decrypt config | blob  "
            "(function decrypt config; owner alice; labels config, crypto)"
        )
        assert lines[2].startswith("b2        To do        Medium    -                   =HYPERLINK")
        assert lines[2].endswith("(owner +bob; labels -dash, @at)")
        assert lines[3] == "c3        Won't fix    Low       0x0                 \u4e2d\u6587 title \U0001f4dd"

    def test_function_without_name(self, items):
        assert "(function 0x400f00;" in to_text(items)

    def test_empty(self):
        assert to_text([]) == "Work List: 0 items (0 to do, 0 in progress, 0 done, 0 won't fix)\n"


class TestConflictReport:
    def test_table(self):
        base = make_item("conflict01", "Base", notes="n")
        local = make_item("conflict01", "Mine | *", status="done", notes="n")
        remote = make_item("conflict01", "Theirs", status="wontfix", notes="n")
        deleted_base = make_item("gone", "Gone")
        modified = make_item("gone", "Gone", priority="high", labels=["x"])
        result = three_way_merge([base, deleted_base], [local], [remote, modified])
        text = conflicts_to_markdown(result.conflicts, title="Merge conflicts with other.json")
        assert text.startswith("# Merge conflicts with other.json\n\n2 conflicts.")
        assert "| `conflict` | changed on both sides | title, status | title: Mine \\| \\*; status: Done | title: Theirs; status: Won't fix |" in text
        assert "| `gone` | deleted here, changed in the other list | priority, labels | deleted | priority: High; labels: x |" in text

    def test_all_kinds_and_values(self):
        long_notes = "word " * 30
        base = make_item("m", "T", addr=1)
        local_changed = make_item("m", "T", addr=None, notes=long_notes)
        added_local = make_item("add", "Mine", owner="")
        added_remote = make_item("add", "Theirs", owner="o")
        result = three_way_merge([base], [local_changed, added_local], [added_remote])
        text = conflicts_to_markdown(result.conflicts)
        assert "| `m` | changed here, deleted in the other list | addr, notes | addr: none; notes: " in text
        assert "... | deleted |" in text
        assert "| `add` | added on both sides with different content | title, owner | title: Mine; owner: empty | title: Theirs; owner: o |" in text

    def test_empty_and_types(self):
        assert conflicts_to_markdown([]) == "# Merge conflicts\n\nNo conflicts.\n"
        with pytest.raises(TypeError):
            conflicts_to_markdown(["x"])  # type: ignore[list-item]

    def test_conflict_without_fields(self):
        from work_list.core.merge import Conflict, ConflictKind

        conflict = Conflict("z", ConflictKind.DELETE_MODIFY, make_item("z"), None, make_item("z", "New title"))
        assert "| `z` | deleted here, changed in the other list | - | deleted | New title |" in conflicts_to_markdown([conflict])


class TestMergeReportLimits:
    """Merge reports of huge files are capped like the other reports."""

    def test_conflict_report_rows(self):
        base = [make_item(f"c{n}", "Base") for n in range(5)]
        local = [make_item(f"c{n}", f"Mine {n}") for n in range(5)]
        remote = [make_item(f"c{n}", f"Theirs {n}") for n in range(5)]
        result = three_way_merge(base, local, remote)
        text = conflicts_to_markdown(result.conflicts, max_rows=2)
        assert text.startswith("# Merge conflicts\n\n5 conflicts.")
        assert "Mine 1" in text and "Mine 2" not in text and "Theirs 4" not in text
        assert "Only the first 2 of 5 conflicts are listed here." in text
        assert text.count("### `") == 2  # the details are cut the same way
        full = conflicts_to_markdown(result.conflicts, max_rows=5)
        assert "Only the first" not in full and full == conflicts_to_markdown(result.conflicts)
        with pytest.raises(ValueError):
            conflicts_to_markdown(result.conflicts, max_rows=0)

    def test_preview_rows(self):
        local = [make_item(f"l{n}", f"Local {n}") for n in range(3)]
        remote = [make_item(f"r{n}", f"Remote {n}") for n in range(4)] + [make_item("l0", "Changed")]
        result = three_way_merge(local, local, remote)
        text = merge_preview_markdown(result, local, max_rows=2)
        assert "## Added (4)" in text and "Remote 1" in text and "Remote 2" not in text
        assert "Only the first 2 of 4 items are listed here." in text
        assert "## Removed (2)" in text and "## Changed (1)" in text
        assert text.count("Only the first") == 1
        assert "Only the first" not in merge_preview_markdown(result, local)
        with pytest.raises(ValueError):
            merge_preview_markdown(result, local, max_rows=True)  # type: ignore[arg-type]
