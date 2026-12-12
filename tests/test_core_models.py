"""WorkItem, enums, timestamps, addresses, labels and text validation."""

from __future__ import annotations

import copy
import dataclasses
import json
import pickle

import pytest

from _support import make_item
from work_list.core.errors import ParseError, ValidationError, WorkListError
from work_list.core.models import (
    CONTENT_FIELDS,
    EDITABLE_FIELDS,
    FIELD_NAMES,
    MAX_ADDRESS,
    MAX_LABELS,
    MAX_NOTES_LENGTH,
    MAX_OWNER_LENGTH,
    MAX_TITLE_LENGTH,
    Labels,
    Priority,
    Status,
    WorkItem,
    changed_fields,
    describe,
    format_address,
    new_item_id,
    normalize_labels,
    normalize_timestamp,
    parse_address,
    parse_labels,
    timestamp_from_epoch,
    utc_now,
    validate_address,
    validate_id,
)


class TestEnums:
    def test_members_and_values(self):
        assert [member.name for member in Status] == ["TODO", "IN_PROGRESS", "DONE", "WONTFIX"]
        assert [member.value for member in Status] == ["todo", "in_progress", "done", "wontfix"]
        assert [member.name for member in Priority] == ["LOW", "MEDIUM", "HIGH", "CRITICAL"]
        assert [member.value for member in Priority] == ["low", "medium", "high", "critical"]

    def test_ranks_labels_and_open_states(self):
        assert [member.rank for member in Status] == [0, 1, 2, 3]
        assert [member.rank for member in Priority] == [0, 1, 2, 3]
        assert [member.label for member in Status] == ["To do", "In progress", "Done", "Won't fix"]
        assert [member.label for member in Priority] == ["Low", "Medium", "High", "Critical"]
        assert [member.is_open for member in Status] == [True, True, False, False]

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("todo", Status.TODO),
            ("TODO", Status.TODO),
            ("To do", Status.TODO),
            (" to-do ", Status.TODO),
            ("in_progress", Status.IN_PROGRESS),
            ("In progress", Status.IN_PROGRESS),
            ("IN-PROGRESS", Status.IN_PROGRESS),
            ("inprogress", Status.IN_PROGRESS),
            ("done", Status.DONE),
            ("Done", Status.DONE),
            ("wontfix", Status.WONTFIX),
            ("Won't fix", Status.WONTFIX),
            ("won\u2019t fix", Status.WONTFIX),
            ("WONT_FIX", Status.WONTFIX),
        ],
    )
    def test_status_parse(self, text, expected):
        assert Status.parse(text) is expected

    @pytest.mark.parametrize("text", ["", " ", "open", "closed", "finished", "todo!", "x" * 33, "t\xf6do"])
    def test_status_parse_rejects(self, text):
        with pytest.raises(ValidationError, match="unknown status"):
            Status.parse(text)

    @pytest.mark.parametrize("value", [None, 1, 0, True, b"todo", ["todo"]])
    def test_status_parse_rejects_non_strings(self, value):
        with pytest.raises(ValidationError, match="status must be a string"):
            Status.parse(value)

    @pytest.mark.parametrize(
        ("text", "expected"),
        [("low", Priority.LOW), ("Medium", Priority.MEDIUM), (" HIGH ", Priority.HIGH), ("Critical", Priority.CRITICAL)],
    )
    def test_priority_parse(self, text, expected):
        assert Priority.parse(text) is expected
        assert Priority.parse(expected) is expected

    @pytest.mark.parametrize("value", ["", "urgent", "1", "med", 2, None, "x" * 40])
    def test_priority_parse_rejects(self, value):
        with pytest.raises(ValidationError, match="priority"):
            Priority.parse(value)

    def test_validation_errors_are_value_errors(self):
        with pytest.raises(ValueError):
            Status.parse("nope")
        assert issubclass(ValidationError, WorkListError)


class TestTimestamps:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            # RFC 3339 date-times (our own examples): fractional seconds, a negative offset
            # that moves the date, and an offset with minutes only.
            ("2019-06-30T22:10:05.25Z", "2019-06-30T22:10:05Z"),
            ("2011-03-08T20:05:11-07:00", "2011-03-09T03:05:11Z"),
            ("1952-07-15T09:15:42.375+00:45", "1952-07-15T08:30:42Z"),
            # Other ISO 8601 spellings.
            ("2026-11-29T12:00:00Z", "2026-11-29T12:00:00Z"),
            ("2026-11-29 12:00:00", "2026-11-29T12:00:00Z"),
            ("2026-11-29t12:00:00z", "2026-11-29T12:00:00Z"),
            ("2026-11-29T12:00:00+0530", "2026-11-29T06:30:00Z"),
            ("2026-11-29T12:00:00,999999999-00:00", "2026-11-29T12:00:00Z"),
            ("2026-01-01T00:30:00+01:00", "2025-12-31T23:30:00Z"),
            ("2024-02-29T00:00:00Z", "2024-02-29T00:00:00Z"),
            ("0001-01-01T00:00:00Z", "0001-01-01T00:00:00Z"),
            ("9999-12-31T23:59:59Z", "9999-12-31T23:59:59Z"),
            ("  2026-11-29T12:00:00Z  ", "2026-11-29T12:00:00Z"),
            ("2026-11-29T12:00Z", "2026-11-29T12:00:00Z"),  # ISO 8601 allows leaving out the seconds
            ("2026-11-29 12:00+09:00", "2026-11-29T03:00:00Z"),
            ("", ""),
            ("   ", ""),
        ],
    )
    def test_normalize(self, text, expected):
        assert normalize_timestamp(text) == expected
        assert normalize_timestamp(expected) == expected  # idempotent

    @pytest.mark.parametrize(
        "text",
        [
            "2016-12-31T23:59:60Z",  # leap second: RFC 3339 allows it, datetime cannot hold it
            "2025-02-29T00:00:00Z",
            "2026-13-01T00:00:00Z",
            "2026-00-10T00:00:00Z",
            "2026-11-31T00:00:00Z",
            "2026-11-29T24:00:00Z",
            "2026-11-29T12:60:00Z",
            "0000-01-01T00:00:00Z",
            "2026-11-29",
            "2026-11-29T12Z",
            "2026-11-29T12:00:Z",
            "2026-11-29T12:00:00+24:00",
            "2026-11-29T12:00:00+05:60",
            "2026-11-29T12:00:00.Z",
            "2026-11-29T12:00:00.1234567890Z",
            "26-11-29T12:00:00Z",
            "\u0662\u0660\u0662\u0666-11-29T12:00:00Z",  # Arabic-Indic digits are not accepted
            "2026-11-29T12:00:00Z extra",
            "x" * 41,
        ],
    )
    def test_normalize_rejects(self, text):
        with pytest.raises(ValidationError):
            normalize_timestamp(text, "created")

    def test_normalize_rejects_out_of_range_after_offset(self):
        with pytest.raises(ValidationError, match="out of range"):
            normalize_timestamp("9999-12-31T23:00:00-02:00")
        with pytest.raises(ValidationError, match="out of range"):
            normalize_timestamp("0001-01-01T00:30:00+01:00")

    @pytest.mark.parametrize("value", [None, 0, 1.5, b"2026-01-01T00:00:00Z"])
    def test_normalize_rejects_non_strings(self, value):
        with pytest.raises(ValidationError, match="must be a string"):
            normalize_timestamp(value)

    @pytest.mark.parametrize(
        ("seconds", "expected"),
        [
            (0, "1970-01-01T00:00:00Z"),
            (1_000_000_000, "2001-09-09T01:46:40Z"),
            (1_234_567_890, "2009-02-13T23:31:30Z"),
            (1_700_000_000, "2023-11-14T22:13:20Z"),
            (2_147_483_647, "2038-01-19T03:14:07Z"),
            (253_402_300_799, "9999-12-31T23:59:59Z"),
            (1_234_567_890.999, "2009-02-13T23:31:30Z"),
            (0.0, "1970-01-01T00:00:00Z"),
        ],
    )
    def test_from_epoch_known_answers(self, seconds, expected):
        assert timestamp_from_epoch(seconds) == expected

    @pytest.mark.parametrize("seconds", [-1, 253_402_300_800, float("nan"), float("inf"), -0.5e300, 1e300, 10**400])
    def test_from_epoch_out_of_range(self, seconds):
        with pytest.raises(ValidationError, match="out of range"):
            timestamp_from_epoch(seconds)

    @pytest.mark.parametrize("seconds", [True, None, "0", [0]])
    def test_from_epoch_rejects_non_numbers(self, seconds):
        with pytest.raises(ValidationError, match="must be a number"):
            timestamp_from_epoch(seconds)

    def test_utc_now_is_canonical(self):
        value = utc_now()
        assert normalize_timestamp(value) == value and value.endswith("Z") and len(value) == 20


class TestAddresses:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("0x401000", 0x401000),
            ("0X401000", 0x401000),
            ("401000", 0x401000),
            ("deadBEEF", 0xDEADBEEF),
            ("0x1400_01000", 0x140001000),
            ("00000001`40001000", 0x140001000),
            ("0", 0),
            ("0xffffffffffffffff", MAX_ADDRESS),
            ("  0x10  ", 0x10),
            ("", None),
            ("   ", None),
        ],
    )
    def test_parse(self, text, expected):
        assert parse_address(text) == expected

    @pytest.mark.parametrize(
        "text",
        ["0x", "x10", "0x-1", "-1", "0x1__2", "0x_1", "1_", "`1", "0x10000000000000000", "12g", "0o17", "\uff11\uff10", "1" * 65],
    )
    def test_parse_rejects(self, text):
        with pytest.raises(ValidationError):
            parse_address(text)

    def test_parse_rejects_non_text(self):
        with pytest.raises(ValidationError, match="must be text"):
            parse_address(0x10)

    def test_validate(self):
        assert validate_address(None) is None
        assert validate_address(0) == 0
        assert validate_address(MAX_ADDRESS) == MAX_ADDRESS
        value = validate_address(_IntSubclass(5))
        assert value == 5 and type(value) is int
        for bad in (-1, MAX_ADDRESS + 1, 10**100):
            with pytest.raises(ValidationError, match="outside"):
                validate_address(bad, "addr")
        for bad in (True, 1.0, "0x10", [1]):
            with pytest.raises(ValidationError, match="must be an integer or None"):
                validate_address(bad)

    def test_format(self):
        assert format_address(None) == ""
        assert format_address(0) == "0x0"
        assert format_address(0x401000) == "0x401000"
        assert parse_address(format_address(MAX_ADDRESS)) == MAX_ADDRESS


class _IntSubclass(int):
    pass


def test_forbidden_character_classes_are_exact():
    """Every code point is checked against the documented forbidden sets."""
    from work_list.core import models

    single_line = (
        set(range(0x00, 0x20))  # C0 controls
        | set(range(0x7F, 0xA0))  # DEL and C1 controls
        | {0x2028, 0x2029}  # line and paragraph separators
        | set(range(0x202A, 0x202F))  # bidirectional embeddings and overrides
        | set(range(0x2066, 0x206A))  # bidirectional isolates
        | set(range(0xD800, 0xE000))  # surrogates
    )
    notes = single_line - {0x09, 0x0A, 0x2028, 0x2029}
    single_hits = {code for code in range(0x110000) if models._SINGLE_LINE_FORBIDDEN.search(chr(code))}
    notes_hits = {code for code in range(0x110000) if models._NOTES_FORBIDDEN.search(chr(code))}
    assert single_hits == single_line
    assert notes_hits == notes


class TestIdsAndText:
    @pytest.mark.parametrize("value", ["a", "A1", "9", "id-1.2_3:4", "x" * 64, new_item_id()])
    def test_valid_ids(self, value):
        assert validate_id(value) == value

    @pytest.mark.parametrize("value", ["", "-a", ".a", "_a", "a b", " a", "a/b", "x" * 65, "\xe9", "a\n", "a,b"])
    def test_invalid_ids(self, value):
        with pytest.raises(ValidationError, match="must be 1-64"):
            validate_id(value)

    def test_id_must_be_a_string(self):
        with pytest.raises(ValidationError, match="id must be a string"):
            validate_id(5)

    def test_new_item_ids_are_unique_hex(self):
        values = {new_item_id() for _ in range(200)}
        assert len(values) == 200
        assert all(len(value) == 32 and int(value, 16) >= 0 for value in values)

    def test_describe(self):
        assert describe("abc") == "'abc'"
        assert describe("x" * 100) == repr("x" * 40) + "..."
        assert describe(None) == "None" and describe(True) == "True" and describe(1.5) == "1.5"
        assert describe(12) == "12"
        assert describe(10**5000) == f"an integer of {(10**5000).bit_length()} bits"
        assert describe([1, 2]) == "a value of type list"


class TestLabels:
    def test_normalize(self):
        assert normalize_labels(["b", "a", "b", " c "]) == ["a", "b", "c"]
        assert normalize_labels(("Zeta", "alpha", "Beta")) == ["alpha", "Beta", "Zeta"]
        assert normalize_labels(None) == []
        assert normalize_labels(iter(["x"])) == ["x"]
        assert normalize_labels({"set-member"}) == ["set-member"]
        assert normalize_labels(["needs review", "a:b/c"]) == ["a:b/c", "needs review"]

    def test_parse(self):
        assert parse_labels("crypto, review;network") == ["crypto", "network", "review"]
        assert parse_labels(" , ;;") == []
        assert parse_labels("") == []
        with pytest.raises(ValidationError, match="must be text"):
            parse_labels(["a"])

    @pytest.mark.parametrize(
        ("value", "message"),
        [
            ("abc", "must be a list of strings"),
            (b"abc", "must be a list of strings"),
            ({"a": 1}, "must be a list of strings"),
            (5, "must be a list of strings"),
            ([""], "must not be empty"),
            (["  "], "must not be empty"),
            ([5], "must be a string"),
            (["a,b"], "must not contain ',' or ';'"),
            (["a;b"], "must not contain ',' or ';'"),
            (["a\tb"], "U\\+0009"),
            (["a\u202eb"], "U\\+202E"),
            (["x" * 65], "the limit is 64"),
            ([f"l{n}" for n in range(MAX_LABELS + 1)], "the limit is 32"),
            (["same"] * 1000, "too many labels"),
        ],
    )
    def test_rejects(self, value, message):
        with pytest.raises(ValidationError, match=message):
            normalize_labels(value)

    def test_labels_are_read_only(self):
        labels = normalize_labels(["a", "b"])
        assert isinstance(labels, list) and isinstance(labels, Labels)
        for operation in (
            lambda: labels.append("c"),
            lambda: labels.extend(["c"]),
            lambda: labels.insert(0, "c"),
            lambda: labels.remove("a"),
            lambda: labels.pop(),
            lambda: labels.clear(),
            lambda: labels.sort(),
            lambda: labels.reverse(),
            lambda: labels.__setitem__(0, "z"),
            lambda: labels.__delitem__(0),
            lambda: labels.__iadd__(["c"]),
            lambda: labels.__imul__(2),
        ):
            with pytest.raises(TypeError, match="read-only"):
                operation()
        assert labels == ["a", "b"]

    def test_labels_behave_like_values(self):
        labels = normalize_labels(["a", "b"])
        assert labels == ["a", "b"] and hash(labels) == hash(("a", "b"))
        assert repr(labels) == "['a', 'b']"
        assert copy.copy(labels) is labels and copy.deepcopy(labels) is labels
        assert pickle.loads(pickle.dumps(labels)) == labels
        assert json.dumps(labels) == '["a", "b"]'
        assert labels + ["c"] == ["a", "b", "c"]

    def test_hand_made_labels_are_revalidated(self):
        with pytest.raises(ValidationError):
            make_item(labels=Labels(["bad,label"]))
        assert make_item(labels=Labels(["b", "a", "a"])).labels == ["a", "b"]


class TestWorkItem:
    def test_positional_construction_in_spec_order(self):
        item = WorkItem(
            "w1",
            "Title",
            0x401000,
            0x400F00,
            Status.IN_PROGRESS,
            Priority.HIGH,
            "alice",
            ["b", "a"],
            "notes",
            "2026-01-01T00:00:00Z",
            "2026-01-02T00:00:00Z",
        )
        assert [field.name for field in dataclasses.fields(item)] == list(FIELD_NAMES)
        assert item.labels == ["a", "b"] and item.status is Status.IN_PROGRESS

    def test_defaults(self):
        item = WorkItem("w1", "Title")
        assert (item.addr, item.func_addr, item.status, item.priority) == (None, None, Status.TODO, Priority.MEDIUM)
        assert (item.owner, item.labels, item.notes, item.created, item.updated) == ("", [], "", "", "")

    def test_normalisation(self):
        item = WorkItem(
            id="w1",
            title="  Title  ",
            status="in progress",
            priority="HIGH",
            owner=" bob ",
            labels=["z", "a"],
            notes="  line1\r\nline2\rline3\n  ",
            created="2026-01-01 01:00:00+01:00",
            updated="2026-01-01T00:00:01.5Z",
        )
        assert item.title == "Title" and item.owner == "bob"
        assert item.status is Status.IN_PROGRESS and item.priority is Priority.HIGH
        assert item.notes == "line1\nline2\nline3"
        assert item.created == "2026-01-01T00:00:00Z" and item.updated == "2026-01-01T00:00:01Z"
        assert item.short_id == "w1" and item.is_open

    def test_short_id(self):
        assert WorkItem("0123456789abcdef", "t").short_id == "01234567"

    @pytest.mark.parametrize(
        ("changes", "message"),
        [
            ({"id": ""}, "id"),
            ({"title": ""}, "title must not be empty"),
            ({"title": "   "}, "title must not be empty"),
            ({"title": "x" * (MAX_TITLE_LENGTH + 1)}, "the limit is 256"),
            ({"title": "two\nlines"}, "U\\+000A"),
            ({"title": "nul\x00"}, "U\\+0000"),
            ({"title": "bidi\u202eoverride"}, "U\\+202E"),
            ({"title": "isolate\u2066x"}, "U\\+2066"),
            ({"title": "sep\u2028x"}, "U\\+2028"),
            ({"title": "c1\x85x"}, "U\\+0085"),
            ({"title": "surrogate\ud800x"}, "U\\+D800"),
            ({"title": 5}, "title must be a string"),
            ({"owner": None}, "owner must be a string"),
            ({"owner": "x" * (MAX_OWNER_LENGTH + 1)}, "the limit is 64"),
            ({"owner": "a\tb"}, "U\\+0009"),
            ({"notes": "x" * (MAX_NOTES_LENGTH + 1)}, "the limit is 16384"),
            ({"notes": "bell\x07"}, "U\\+0007"),
            ({"notes": "rlo\u202e"}, "U\\+202E"),
            ({"notes": None}, "notes must be a string"),
            ({"addr": -1}, "outside"),
            ({"func_addr": "0x10"}, "must be an integer"),
            ({"status": "open"}, "unknown status"),
            ({"priority": 3}, "priority must be a string"),
            ({"labels": "a,b"}, "must be a list of strings"),
            ({"created": "yesterday"}, "created"),
            ({"updated": 5}, "updated must be a string"),
        ],
    )
    def test_invalid_fields(self, changes, message):
        values = {"id": "w1", "title": "Title", **changes}
        with pytest.raises(ValidationError, match=message):
            WorkItem(**values)

    def test_notes_allow_tabs_newlines_and_unicode(self):
        text = "a\tb\n\u4e2d\U0001f4dd \u2028 x"
        assert WorkItem("w1", "t", notes=text).notes == text

    def test_limits_are_inclusive(self):
        item = WorkItem(
            "x" * 64,
            "t" * MAX_TITLE_LENGTH,
            owner="o" * MAX_OWNER_LENGTH,
            labels=[f"l{n}" for n in range(MAX_LABELS)],
            notes="n" * MAX_NOTES_LENGTH,
            addr=MAX_ADDRESS,
            func_addr=0,
        )
        assert len(item.labels) == MAX_LABELS

    def test_immutable_and_hashable(self):
        item = make_item(labels=["a"])
        with pytest.raises(dataclasses.FrozenInstanceError):
            item.title = "other"  # type: ignore[misc]
        with pytest.raises(TypeError):
            item.labels.append("b")
        assert hash(item) == hash(make_item(labels=["a"]))
        assert {item, make_item(labels=["a"])} == {item}

    def test_replace_revalidates(self):
        item = make_item()
        assert dataclasses.replace(item, status="done").status is Status.DONE
        with pytest.raises(ValidationError):
            dataclasses.replace(item, title="")

    def test_content_comparison_ignores_updated(self):
        a = make_item(updated="2026-01-01T00:00:00Z")
        b = dataclasses.replace(a, updated="2026-05-01T00:00:00Z")
        assert a != b and a.same_content(b) and a.content_key() == b.content_key()
        c = dataclasses.replace(a, notes="x")
        assert not a.same_content(c)
        assert CONTENT_FIELDS == FIELD_NAMES[:-1]
        assert changed_fields(a, c) == ("notes",)
        assert changed_fields(a, b) == ()
        assert changed_fields(a, dataclasses.replace(a, status="done", labels=["q"])) == ("status", "labels")

    def test_editable_fields(self):
        assert EDITABLE_FIELDS == set(FIELD_NAMES) - {"id", "created", "updated"}

    def test_to_dict_and_from_dict_round_trip(self):
        item = make_item(
            "w1",
            "Title",
            addr=0x401000,
            status="done",
            priority="critical",
            owner="alice",
            labels=["b", "a"],
            notes="n",
        )
        data = item.to_dict()
        assert list(data) == list(FIELD_NAMES)
        assert data == {
            "id": "w1",
            "title": "Title",
            "addr": 0x401000,
            "func_addr": None,
            "status": "done",
            "priority": "critical",
            "owner": "alice",
            "labels": ["a", "b"],
            "notes": "n",
            "created": "2026-01-01T00:00:00Z",
            "updated": "2026-01-01T00:00:00Z",
        }
        assert type(data["labels"]) is list
        assert WorkItem.from_dict(data) == item
        assert WorkItem.from_dict(json.loads(json.dumps(data))) == item

    def test_from_dict_minimal_and_lenient(self):
        assert WorkItem.from_dict({"id": "a", "title": "t"}) == WorkItem("a", "t")
        assert WorkItem.from_dict({"id": "a", "title": "t", "extra": 1}, strict=False) == WorkItem("a", "t")

    @pytest.mark.parametrize(
        ("data", "message"),
        [
            ([], "an item must be an object"),
            ("x", "an item must be an object"),
            ({"title": "t"}, "missing required field 'id'"),
            ({"id": "a"}, "missing required field 'title'"),
            ({"id": "a", "title": "t", "extra": 1}, "unknown field 'extra'"),
            ({"id": "a", "title": "t", "labels": "a,b"}, "labels must be a list"),
            ({"id": "a", "title": "t", "labels": {"a": 1}}, "labels must be a list"),
            ({"id": "a", "title": "t", "addr": "0x10"}, "addr must be an integer"),
            ({"id": "a", "title": "t", "addr": 1.0}, "addr must be an integer"),
            ({"id": "a", "title": "t", "status": None}, "status must be a string"),
            ({"id": 5, "title": "t"}, "id must be a string"),
            ({"id": "a", "title": "t", "labels": [1]}, "a label must be a string"),
        ],
    )
    def test_from_dict_errors_are_parse_errors(self, data, message):
        with pytest.raises(ParseError, match=message):
            WorkItem.from_dict(data)
