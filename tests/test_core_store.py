"""WorkListStore CRUD, Filter/Sort combinations, documents and schema migration."""

from __future__ import annotations

import codecs
import dataclasses
import json
import os
import random
import re
import time

import pytest

from _support import Clock, Ids, make_item, random_item
from work_list.core import store as store_module
from work_list.core.errors import (
    CapacityError,
    DuplicateIdError,
    NewerSchemaError,
    NotFoundError,
    ParseError,
    SchemaError,
    ValidationError,
    WorkListError,
)
from work_list.core.models import Priority, Status, WorkItem
from work_list.core.reader import MAX_INPUT_BYTES
from work_list.core.store import (
    CURRENT_SCHEMA,
    FORMAT_NAME,
    MAX_ITEMS,
    MAX_JSON_DEPTH,
    SORT_KEYS,
    Filter,
    LoadResult,
    Sort,
    WorkListStore,
    decode_document,
    encode_document,
    load_document_object,
    migrate_document,
    parse_json,
    upgrade_item_v1,
)


@pytest.fixture
def store(clock: Clock, ids: Ids) -> WorkListStore:
    return WorkListStore(clock=clock, id_factory=ids)


# ----------------------------------------------------------------------- CRUD


class TestCrud:
    def test_create_stamps_and_stores(self, store):
        item = store.create(
            "Check key schedule",
            addr=0x401000,
            func_addr=0x400F00,
            priority="high",
            owner="alice",
            labels=("crypto", "review"),
            notes="see init",
        )
        assert item.id == "id0001"
        assert item.created == item.updated == "2026-01-01T00:00:00Z"
        assert (item.status, item.priority) == (Status.TODO, Priority.HIGH)
        assert item.labels == ["crypto", "review"]
        assert store.get("id0001") is item and store.find("id0001") is item
        assert len(store) == 1 and "id0001" in store and list(store) == [item]
        assert store.items() == [item] and store.ids() == ["id0001"]
        assert repr(store) == "<WorkListStore 1 items>"

    def test_create_with_explicit_id(self, store):
        item = store.create("T", item_id="custom-1")
        assert item.id == "custom-1"
        with pytest.raises(DuplicateIdError):
            store.create("T", item_id="custom-1")
        with pytest.raises(ValidationError):
            store.create("T", item_id="bad id")

    def test_create_validates(self, store):
        with pytest.raises(ValidationError, match="title"):
            store.create("")
        with pytest.raises(ValidationError):
            store.create("T", labels="a,b")
        assert len(store) == 0

    def test_create_retries_colliding_ids(self, clock):
        values = iter(["dup", "dup", "fresh"])
        store = WorkListStore(clock=clock, id_factory=lambda: next(values))
        assert store.create("one").id == "dup"
        assert store.create("two").id == "fresh"

    def test_create_gives_up_after_repeated_collisions(self, clock):
        store = WorkListStore(clock=clock, id_factory=lambda: "same")
        store.create("one")
        with pytest.raises(WorkListError, match="could not generate an unused item id"):
            store.create("two")

    def test_create_rejects_invalid_generated_ids(self, clock):
        store = WorkListStore(clock=clock, id_factory=lambda: "not valid")
        with pytest.raises(ValidationError):
            store.create("one")

    def test_bad_clock_values(self, ids):
        with pytest.raises(ValidationError, match="clock value"):
            WorkListStore(clock=lambda: "noon", id_factory=ids).create("t")
        with pytest.raises(ValidationError, match="empty timestamp"):
            WorkListStore(clock=lambda: "", id_factory=ids).create("t")
        item = WorkListStore(clock=lambda: "2026-01-01T09:00:00+09:00", id_factory=ids).create("t")
        assert item.created == "2026-01-01T00:00:00Z"

    def test_default_clock_and_ids(self):
        item = WorkListStore().create("real clock")
        assert len(item.id) == 32 and item.created.endswith("Z")

    def test_get_find_missing(self, store):
        assert store.find("nope") is None and store.find(5) is None  # type: ignore[arg-type]
        with pytest.raises(NotFoundError, match="no work item has the id 'nope'"):
            store.get("nope")
        assert 5 not in store
        assert issubclass(NotFoundError, LookupError)

    def test_update_changes_fields_and_bumps_updated(self, store):
        item = store.create("T", addr=0x10)
        updated = store.update(item.id, status="in progress", labels=["x"], addr=None, notes="n")
        assert updated.status is Status.IN_PROGRESS and updated.labels == ["x"] and updated.addr is None
        assert updated.created == item.created and updated.updated == "2026-01-01T00:00:01Z"
        assert store.get(item.id) is updated

    def test_update_without_effective_change_is_a_no_op(self, store):
        item = store.create("Title", owner="bob")
        calls = store._clock.calls  # type: ignore[attr-defined]
        assert store.update(item.id, title="  Title ", owner="bob") is item
        assert store.update(item.id) is item
        assert store._clock.calls == calls  # type: ignore[attr-defined]

    def test_update_never_moves_updated_backwards(self, ids):
        stamps = iter(["2026-01-02T00:00:00Z", "2025-01-01T00:00:00Z"])
        store = WorkListStore(clock=lambda: next(stamps), id_factory=ids)
        item = store.create("T")
        assert store.update(item.id, title="U").updated == "2026-01-02T00:00:00Z"

    @pytest.mark.parametrize("field", ["id", "created", "updated"])
    def test_update_rejects_managed_fields(self, store, field):
        item = store.create("T")
        with pytest.raises(ValidationError, match="cannot be changed"):
            store.update(item.id, **{field: "x"})

    def test_update_rejects_unknown_fields_and_bad_values(self, store):
        item = store.create("T")
        with pytest.raises(ValidationError, match="unknown field 'colour'"):
            store.update(item.id, colour="red")
        with pytest.raises(ValidationError):
            store.update(item.id, title="")
        assert store.get(item.id) is item
        with pytest.raises(NotFoundError):
            store.update("missing", title="x")

    def test_update_keeps_position(self, store):
        first, second, third = (store.create(name) for name in "abc")
        store.update(second.id, title="B")
        assert [item.title for item in store] == ["a", "B", "c"]

    def test_delete(self, store):
        item = store.create("T")
        other = store.create("U")
        assert store.delete(item.id) is item
        assert store.items() == [other]
        with pytest.raises(NotFoundError):
            store.delete(item.id)

    def test_add_and_upsert(self, store):
        item = make_item("x1")
        assert store.add(item) is item
        with pytest.raises(DuplicateIdError):
            store.add(make_item("x1"))
        with pytest.raises(TypeError):
            store.add({"id": "x2"})  # type: ignore[arg-type]
        changed = dataclasses.replace(item, title="changed")
        store.add(make_item("x2"))
        assert store.upsert(changed) is changed
        assert store.ids() == ["x1", "x2"] and store.get("x1").title == "changed"
        store.upsert(make_item("x3"))
        assert store.ids() == ["x1", "x2", "x3"]

    def test_replace_all_is_atomic(self, store):
        store.add(make_item("keep"))
        with pytest.raises(DuplicateIdError):
            store.replace_all([make_item("a"), make_item("a")])
        with pytest.raises(TypeError):
            store.replace_all([make_item("a"), "b"])  # type: ignore[list-item]
        assert store.ids() == ["keep"]
        store.replace_all([make_item("n1"), make_item("n2")])
        assert store.ids() == ["n1", "n2"]
        store.clear()
        assert len(store) == 0

    def test_capacity(self, clock, ids):
        store = WorkListStore([make_item("a")], clock=clock, id_factory=ids, max_items=2)
        assert store.max_items == 2
        store.create("b")
        with pytest.raises(CapacityError):
            store.create("c")
        with pytest.raises(CapacityError):
            store.add(make_item("d"))
        with pytest.raises(CapacityError):
            store.upsert(make_item("e"))
        store.upsert(dataclasses.replace(store.get("a"), title="still fits"))
        with pytest.raises(CapacityError):
            store.replace_all([make_item(f"x{n}") for n in range(3)])
        with pytest.raises(CapacityError):
            WorkListStore([make_item(f"x{n}") for n in range(3)], max_items=2)
        for bad in (-1, True, 1.5):
            with pytest.raises(ValueError):
                WorkListStore(max_items=bad)  # type: ignore[arg-type]

    def test_constructor_rejects_duplicates(self):
        with pytest.raises(DuplicateIdError):
            WorkListStore([make_item("a"), make_item("a")])

    def test_iteration_is_a_snapshot(self, store):
        store.create("a")
        store.create("b")
        for item in store:
            store.delete(item.id)
        assert len(store) == 0

    def test_add_new(self, store):
        store.add(make_item("same", "Same"))
        store.add(make_item("diff", "Mine"))
        summary = store.add_new(
            [make_item("same", "Same", updated="2027-01-01T00:00:00Z"), make_item("diff", "Theirs"), make_item("new", "New")]
        )
        assert (summary.added, summary.unchanged, summary.conflicting) == (["new"], ["same"], ["diff"])
        assert store.get("diff").title == "Mine" and store.ids() == ["same", "diff", "new"]
        with pytest.raises(DuplicateIdError):
            store.add_new([make_item("z"), make_item("z")])
        assert "z" not in store

    def test_add_new_respects_capacity_atomically(self):
        store = WorkListStore([make_item("a")], max_items=2)
        with pytest.raises(CapacityError):
            store.add_new([make_item("b"), make_item("c")])
        assert store.ids() == ["a"]

    def test_address_and_function_lookups(self, store):
        a = store.add(make_item("a", addr=0x10, func_addr=0x8))
        b = store.add(make_item("b", addr=0x8))
        store.add(make_item("c", addr=0x20, func_addr=0x18))
        assert store.at_address(0x10) == [a] and store.at_address(0x99) == []
        assert store.in_function(0x8) == [a, b]
        with pytest.raises(ValidationError):
            store.at_address(-1)

    def test_counts(self, store):
        store.add(make_item("a"))
        store.add(make_item("b", status="done"))
        store.add(make_item("c", status="done"))
        assert store.counts() == {Status.TODO: 1, Status.IN_PROGRESS: 0, Status.DONE: 2, Status.WONTFIX: 0}


# ------------------------------------------------------------- filter / sort


@pytest.fixture
def populated() -> WorkListStore:
    items = [
        make_item("a1", "Decrypt config blob", addr=0x401000, func_addr=0x400F00, status="todo", priority="high",
                  owner="Alice", labels=["crypto", "config"], notes="XOR key at 0x403000", created="2026-01-03T00:00:00Z"),
        make_item("b2", "Rename network handlers", addr=0x402000, status="in_progress", priority="medium",
                  owner="bob", labels=["network"], created="2026-01-01T00:00:00Z"),
        make_item("c3", "check anti-debug", addr=0x401000, status="done", priority="critical",
                  owner="alice", labels=["anti-debug", "Crypto"], created="2026-01-02T00:00:00Z"),
        make_item("d4", "Document structs", status="wontfix", priority="low", created="2026-01-05T00:00:00Z"),
        make_item("e5", "Trace allocator", addr=0x400500, status="todo", priority="critical", owner="",
                  labels=[], notes="heap", created=""),
    ]
    return WorkListStore(items)


def _ids(items: list[WorkItem]) -> list[str]:
    return [item.id for item in items]


class TestFilter:
    def test_no_criteria_match_everything(self, populated):
        assert _ids(populated.filter()) == ["a1", "b2", "c3", "d4", "e5"]
        assert Filter().is_empty and not Filter(status="todo").is_empty

    @pytest.mark.parametrize(
        ("criteria", "expected"),
        [
            ({"status": "todo"}, ["a1", "e5"]),
            ({"status": Status.DONE}, ["c3"]),
            ({"status": ["todo", "In progress"]}, ["a1", "b2", "e5"]),
            ({"status": []}, ["a1", "b2", "c3", "d4", "e5"]),
            ({"priority": "critical"}, ["c3", "e5"]),
            ({"priority": [Priority.LOW, "high"]}, ["a1", "d4"]),
            ({"owner": "alice"}, ["a1", "c3"]),
            ({"owner": " ALICE "}, ["a1", "c3"]),
            ({"owner": ""}, ["d4", "e5"]),
            ({"label": "crypto"}, ["a1", "c3"]),
            ({"label": ["CRYPTO", "config"]}, ["a1"]),
            ({"label": ["", " "]}, ["a1", "b2", "c3", "d4", "e5"]),
            ({"label": "missing"}, []),
            ({"search_text": "decrypt"}, ["a1"]),
            ({"search_text": "xor KEY"}, ["a1"]),
            ({"search_text": "0x401000"}, ["a1", "c3"]),
            ({"search_text": "400f00"}, ["a1"]),
            ({"search_text": "anti-debug"}, ["c3"]),
            ({"search_text": "bob"}, ["b2"]),
            ({"search_text": "e5"}, ["e5"]),
            ({"search_text": "network rename"}, ["b2"]),
            ({"search_text": "network config"}, []),
            ({"search_text": "   "}, ["a1", "b2", "c3", "d4", "e5"]),
            # Combinations: every criterion must hold.
            ({"status": "todo", "priority": "critical"}, ["e5"]),
            ({"owner": "alice", "label": "crypto", "status": ["todo", "done"]}, ["a1", "c3"]),
            ({"owner": "alice", "search_text": "debug"}, ["c3"]),
            ({"status": "todo", "label": "crypto", "search_text": "blob", "priority": "high", "owner": "alice"}, ["a1"]),
            ({"status": "done", "priority": "low"}, []),
        ],
    )
    def test_criteria(self, populated, criteria, expected):
        assert _ids(populated.filter(**criteria)) == expected
        assert _ids(populated.filter(Filter(**criteria))) == expected
        assert _ids(Filter(**criteria).apply(populated.items())) == expected

    def test_normalised_fields(self):
        criteria = Filter(status="todo", priority=["low"], owner=" Bob ", label=["A", "b"], search_text=" Foo  bar ")
        assert criteria.status == frozenset({Status.TODO})
        assert criteria.priority == frozenset({Priority.LOW})
        assert criteria.owner == "bob"
        assert criteria.label == frozenset({"a", "b"})
        assert criteria.search_text == ("foo", "bar")

    @pytest.mark.parametrize(
        "criteria",
        [
            {"status": "open"},
            {"status": 5},
            {"status": [1]},
            {"priority": "urgent"},
            {"owner": 5},
            {"owner": "x" * 1000},
            {"label": 5},
            {"label": [5]},
            {"search_text": 5},
            {"search_text": "x" * 1025},
            {"status": ["todo"] * 65},
        ],
    )
    def test_invalid_criteria(self, criteria):
        with pytest.raises(ValidationError):
            Filter(**criteria)

    def test_filter_argument_errors(self, populated):
        with pytest.raises(TypeError):
            populated.filter(Filter(), status="todo")
        with pytest.raises(TypeError):
            populated.filter({"status": "todo"})  # type: ignore[arg-type]


class TestSort:
    @pytest.mark.parametrize(
        ("key", "reverse", "expected"),
        [
            ("created", False, ["b2", "c3", "a1", "d4", "e5"]),  # e5 has no timestamp -> last
            ("created", True, ["d4", "a1", "c3", "b2", "e5"]),
            ("id", False, ["a1", "b2", "c3", "d4", "e5"]),
            ("id", True, ["e5", "d4", "c3", "b2", "a1"]),
            ("title", False, ["c3", "a1", "d4", "b2", "e5"]),  # case-insensitive
            ("priority", False, ["d4", "b2", "a1", "c3", "e5"]),  # ties by created
            ("priority", True, ["c3", "e5", "a1", "b2", "d4"]),  # ties still by created ascending
            ("-priority", False, ["c3", "e5", "a1", "b2", "d4"]),
            ("-priority", True, ["d4", "b2", "a1", "c3", "e5"]),
            ("status", False, ["a1", "e5", "b2", "c3", "d4"]),
            ("status", True, ["d4", "c3", "b2", "a1", "e5"]),
            ("addr", False, ["e5", "c3", "a1", "b2", "d4"]),  # no address -> last
            ("addr", True, ["b2", "c3", "a1", "e5", "d4"]),  # ... in both directions
            ("func_addr", False, ["a1", "b2", "c3", "d4", "e5"]),
            ("owner", False, ["a1", "c3", "b2", "d4", "e5"]),  # "Alice" < "alice"; unassigned last
            ("owner", True, ["b2", "c3", "a1", "d4", "e5"]),
            ("updated", False, ["b2", "c3", "a1", "d4", "e5"]),
            (("status", "-priority"), False, ["e5", "a1", "b2", "c3", "d4"]),
            (["-priority", "title"], False, ["c3", "e5", "a1", "b2", "d4"]),
            (("status", "-priority"), True, ["d4", "c3", "b2", "a1", "e5"]),
            (("addr", "-created"), False, ["e5", "a1", "c3", "b2", "d4"]),
        ],
    )
    def test_orders(self, populated, key, reverse, expected):
        assert _ids(populated.sort(key, reverse)) == expected
        assert _ids(Sort(key, reverse).apply(reversed(populated.items()))) == expected  # input order is irrelevant

    def test_default_is_created(self, populated):
        assert _ids(populated.sort()) == ["b2", "c3", "a1", "d4", "e5"]
        assert Sort().key == ("created",)

    def test_sort_given_items(self, populated):
        subset = populated.filter(status="todo")
        assert _ids(populated.sort("-priority", items=subset)) == ["e5", "a1"]

    def test_normalised_key(self):
        assert Sort(" -Priority ").key == ("-priority",)
        assert Sort(["status", "-addr"]).key == ("status", "-addr")
        assert set(SORT_KEYS) == {"id", "title", "addr", "func_addr", "status", "priority", "owner", "created", "updated"}

    @pytest.mark.parametrize("key", ["colour", "", "--priority", 5, [], [5], ["status", "nope"], None])
    def test_invalid_keys(self, key):
        with pytest.raises(ValidationError):
            Sort(key)

    def test_invalid_reverse(self):
        with pytest.raises(ValidationError, match="reverse"):
            Sort("id", reverse=1)  # type: ignore[arg-type]

    def test_query_combines_filter_and_sort(self, populated):
        assert _ids(populated.query(Filter(status=["todo", "done"]), Sort("-priority"))) == ["c3", "e5", "a1"]
        assert _ids(populated.query()) == ["a1", "b2", "c3", "d4", "e5"]
        assert _ids(populated.query(order=Sort("id", True))) == ["e5", "d4", "c3", "b2", "a1"]
        assert _ids(populated.query(Filter(owner="bob"))) == ["b2"]

    def test_sort_is_deterministic_for_equal_keys(self):
        items = [make_item(f"x{n}", "same", created="2026-01-01T00:00:00Z") for n in (3, 1, 2)]
        assert _ids(Sort("title").apply(items)) == ["x1", "x2", "x3"]
        assert _ids(Sort("title", True).apply(items)) == ["x1", "x2", "x3"]


# ---------------------------------------------------------------- documents


class TestDocuments:
    def test_encode_known_answer(self):
        item = make_item("a1", "T\xe9st", addr=16, labels=["x"])
        text = encode_document([item])
        assert text == (
            '{"format":"work-list","schema":2,"items":[{"id":"a1","title":"T\\u00e9st","addr":16,'
            '"func_addr":null,"status":"todo","priority":"medium","owner":"","labels":["x"],"notes":"",'
            '"created":"2026-01-01T00:00:00Z","updated":"2026-01-01T00:00:00Z"}]}'
        )
        assert text.isascii()
        assert '"T\xe9st"' in encode_document([item], ensure_ascii=False)
        assert encode_document([item], indent=2).startswith('{\n  "format": "work-list",')

    def test_round_trip(self, populated):
        for text in (populated.dump(), populated.dump(indent=4, ensure_ascii=False)):
            result = decode_document(text)
            assert result.items == populated.items()
            assert (result.warnings, result.schema, result.skipped, result.migrated) == ([], 2, 0, False)
        assert decode_document(populated.dump().encode("utf-8")).items == populated.items()
        loaded, result = WorkListStore.load(populated.dump())
        assert loaded.items() == populated.items() and isinstance(result, LoadResult)
        assert populated.to_document() == json.loads(populated.dump())

    def test_encode_rejects_what_decode_would_refuse(self):
        with pytest.raises(DuplicateIdError):
            encode_document([make_item("a"), make_item("a")])
        with pytest.raises(TypeError):
            encode_document(["a"])  # type: ignore[list-item]

    def test_encode_size_limit(self, monkeypatch):
        import work_list.core.store as store_module

        monkeypatch.setattr(store_module, "MAX_INPUT_BYTES", 300)
        encode_document([make_item("a")])
        with pytest.raises(CapacityError, match="the limit is 300"):
            encode_document([make_item("a", notes="x" * 300)])
        with pytest.raises(CapacityError):
            encode_document([make_item("a", notes="\xe9" * 100)], ensure_ascii=False)  # 200 bytes of UTF-8 + header

    def test_empty_document(self):
        result = decode_document('{"format": "work-list", "schema": 2, "items": []}')
        assert result.items == [] and not result.migrated

    def test_bom_and_encodings(self, populated):
        text = populated.dump(ensure_ascii=False)
        for data in (codecs.BOM_UTF8 + text.encode("utf-8"), text.encode("utf-16"), "\ufeff" + text):
            assert decode_document(data).items == populated.items()

    @pytest.mark.parametrize(
        ("document", "message"),
        [
            ("[]", "must be a JSON object, not list"),
            ('"text"', "must be a JSON object"),
            ("{}", "no schema version"),
            ('{"schema": 3, "format": "work-list", "items": []}', "newer than the supported schema 2"),
            ('{"schema": 1, "format": "work-list", "items": []}', "unsupported schema version 1"),
            ('{"schema": 0, "items": []}', "unsupported schema version 0"),
            ('{"schema": "2", "format": "work-list", "items": []}', "must be an integer"),
            ('{"schema": true, "format": "work-list", "items": []}', "must be an integer"),
            ('{"schema": 2.0, "format": "work-list", "items": []}', "must be an integer"),
            ('{"version": 2, "items": []}', "unsupported document version 2"),
            ('{"version": 1, "schema": 2, "items": []}', "both 'schema' and 'version'"),
            ('{"schema": 2, "items": []}', "no 'format' key"),
            ('{"schema": 2, "format": "other", "items": []}', "format is 'other'"),
            ('{"schema": 2, "format": "work-list"}', "no 'items' list"),
            ('{"schema": 2, "format": "work-list", "items": {}}', "'items' must be a list"),
            ('{"schema": 2, "format": "work-list", "items": [], "x": 1}', "unknown document key 'x'"),
            ('{"schema": 2, "format": "work-list", "items": [5]}', "item 1: an item must be an object"),
            ('{"schema": 2, "format": "work-list", "items": [{"id": "a"}]}', "item 1: missing required field 'title'"),
            (
                '{"schema": 2, "format": "work-list", "items": [{"id": "a", "title": "t"}, {"id": "a", "title": "u"}]}',
                "item 2: duplicate id 'a'",
            ),
            ('{"schema": 2, "format": "work-list", "items": [{"id": "a", "title": "t", "x": 1}]}', "item 1: unknown field 'x'"),
        ],
    )
    def test_strict_errors(self, document, message):
        with pytest.raises(ParseError, match=message):
            decode_document(document)

    def test_schema_errors_are_parse_errors(self):
        with pytest.raises(NewerSchemaError):
            decode_document('{"schema": 99, "format": "work-list", "items": []}')
        with pytest.raises(SchemaError) as caught:
            decode_document('{"schema": 0, "format": "work-list", "items": []}')
        assert not isinstance(caught.value, NewerSchemaError)
        assert issubclass(NewerSchemaError, SchemaError) and issubclass(SchemaError, ParseError)

    def test_lenient_mode_skips_and_reports(self):
        document = {
            "format": "work-list",
            "schema": 2,
            "items": [
                {"id": "ok1", "title": "fine"},
                {"id": "bad", "title": ""},
                "not an object",
                {"id": "ok1", "title": "duplicate"},
                {"id": "ok2", "title": "extra keys", "colour": "red", "size": 3},
            ],
            "comment": "unknown top-level key",
        }
        result = decode_document(json.dumps(document), strict=False)
        assert [item.id for item in result.items] == ["ok1", "ok2"]
        assert result.skipped == 3
        assert result.warnings == [
            "ignored unknown document keys: 'comment'",
            "item 2 skipped: title must not be empty",
            "item 3 skipped: an item must be an object, not str",
            "item 4 skipped: duplicate id 'ok1'",
            "item 5: ignored unknown fields 'colour', 'size'",
        ]

    def test_lenient_mode_caps_warnings(self):
        items = [{"id": f"x{n}", "title": ""} for n in range(80)]
        result = decode_document(json.dumps({"format": "work-list", "schema": 2, "items": items}), strict=False)
        assert result.skipped == 80 and len(result.warnings) == 51
        assert result.warnings[-1] == "... and 30 more warnings"

    def test_structural_errors_raise_even_in_lenient_mode(self):
        for document in ("[]", '{"schema": 3, "format": "work-list", "items": []}', "{not json"):
            with pytest.raises(ParseError):
                decode_document(document, strict=False)

    def test_item_count_limit(self):
        document = {"format": "work-list", "schema": 2, "items": [{"id": "a", "title": "t"}] * 3}
        with pytest.raises(ParseError, match="3 items; the limit is 2"):
            load_document_object(document, max_items=2, strict=False)
        assert MAX_ITEMS == 100_000

    def test_load_document_object_accepts_parsed_documents(self):
        result = load_document_object({"format": "work-list", "schema": 2, "items": [{"id": "a", "title": "t"}]})
        assert result.items == [WorkItem("a", "t")]
        with pytest.raises(ParseError):
            load_document_object(None)

    def test_store_load_is_lenient_by_default(self):
        document = json.dumps({"format": "work-list", "schema": 2, "items": [{"id": "a", "title": ""}, {"id": "b", "title": "t"}]})
        store, result = WorkListStore.load(document)
        assert store.ids() == ["b"] and result.skipped == 1
        with pytest.raises(ParseError):
            WorkListStore.load(document, strict=True)


class TestJsonHardening:
    def test_valid_json(self):
        assert parse_json('{"a": [1, -2, 3.5, true, null, "x"]}') == {"a": [1, -2, 3.5, True, None, "x"]}

    @pytest.mark.parametrize(
        ("text", "message"),
        [
            ('{"a": 1, "a": 2}', "duplicate JSON key 'a'"),
            ('{"a": {"b": 1, "b": 1}}', "duplicate JSON key 'b'"),
            ("[" + "1" * 25 + "]", "more than 24 digits"),
            ("[-" + "1" * 25 + "]", "more than 24 digits"),
            ("[NaN]", "NaN is not valid JSON"),
            ("[Infinity]", "Infinity is not valid JSON"),
            ("[-Infinity]", "-Infinity is not valid JSON"),
            ("[1." + "0" * 70 + "]", "number is too long"),
            ("{", "invalid JSON at line 1, column 2"),
            ('{"a": 1,}', "invalid JSON"),
            ("", "invalid JSON at line 1, column 1"),
            ('"\x01"', "invalid JSON"),  # raw control character in a string
            ("[1] [2]", "invalid JSON"),
            ("\ufeff{}", "invalid JSON"),  # a BOM is only stripped by decode_text
        ],
    )
    def test_rejected(self, text, message):
        with pytest.raises(ParseError, match=message):
            parse_json(text)

    def test_nesting_limit(self):
        assert parse_json("[" * MAX_JSON_DEPTH + "]" * MAX_JSON_DEPTH) is not None
        with pytest.raises(ParseError, match="deeper than 32 levels"):
            parse_json("[" * (MAX_JSON_DEPTH + 1) + "]" * (MAX_JSON_DEPTH + 1))
        with pytest.raises(ParseError, match="deeper than"):
            parse_json('{"a":' * 100_000)  # would hit the recursion limit without the pre-scan
        with pytest.raises(ParseError, match="deeper than"):
            parse_json("[" * 1_000_000)

    def test_brackets_inside_strings_do_not_count(self):
        text = '{"a": "' + "[" * 100 + '\\"' + "{" * 100 + '"}'
        assert parse_json(text) == {"a": "[" * 100 + '"' + "{" * 100}

    @pytest.mark.parametrize(
        "text",
        [
            '"' + '\\"' * 50_000,  # unterminated string of escaped quotes
            '\\"' * 50_000,  # escaped quotes outside any string
            '["' + '\\"' * 50_000 + "\\",  # ... ending in a lone backslash
            '{"k": "' + "a\\\"" * 50_000,
        ],
        ids=["unterminated", "no-opening-quote", "trailing-backslash", "in-object"],
    )
    def test_unterminated_strings_are_scanned_in_linear_time(self, text):
        # The depth pre-scan used to restart at every quote inside such input, which is
        # quadratic: about half a minute for these 100 kB, hours for a few MB.
        started = time.perf_counter()
        with pytest.raises(ParseError, match="invalid JSON"):
            parse_json(text)
        elapsed = time.perf_counter() - started
        # Bound only catches the quadratic regression (~30s+ for this input), not runner speed.
        # Clock comparisons are opt-in (WORK_LIST_PERF): shared CI runners are far slower.
        if os.environ.get("WORK_LIST_PERF"):
            assert elapsed < 30.0, f"parse_json took {elapsed:.1f}s on {len(text)} characters"

    def test_nesting_before_an_unterminated_string_still_counts(self):
        with pytest.raises(ParseError, match="deeper than"):
            parse_json("[" * 100 + '"abc')
        # json stops at the unterminated string, so brackets after it cannot nest.
        with pytest.raises(ParseError, match="Unterminated string"):
            parse_json('["' + "[" * 100_000)

    def test_large_inputs_are_rejected_before_parsing(self):
        with pytest.raises(ParseError, match="the limit is"):
            decode_document(b" " * (MAX_INPUT_BYTES + 1))

    def test_non_text(self):
        with pytest.raises(ParseError, match="must be text"):
            parse_json(b"{}")  # type: ignore[arg-type]


# ----------------------------------------------------------------- migration

V1_DOCUMENT = {
    "version": 1,
    "items": [
        {
            "id": "legacy-1",
            "title": "Unpack the second stage",
            "address": "0x401000",
            "function": 4198144,
            "state": "in-progress",
            "priority": 4,
            "assignee": "alice",
            "tags": "packer, stage2,,  ",
            "note": "starts at the TLS callback",
            "timestamp": 1_234_567_890,
        },
        {"id": "legacy-2", "title": "Minimal entry"},
        {
            "id": "legacy-3",
            "title": "Closed one",
            "address": None,
            "function": "00000001`40001000",
            "state": "Closed",
            "priority": 1,
            "assignee": None,
            "tags": None,
            "note": None,
            "timestamp": 1_000_000_000.75,
        },
        {"id": "legacy-4", "title": "Won't fix", "state": "wontfix", "priority": 3, "state_extra": 1},
    ],
}

V2_EXPECTED = {
    "format": FORMAT_NAME,
    "schema": CURRENT_SCHEMA,
    "items": [
        {
            "id": "legacy-1",
            "title": "Unpack the second stage",
            "addr": 0x401000,
            "func_addr": 4198144,
            "status": "in_progress",
            "priority": "critical",
            "owner": "alice",
            "labels": ["packer", "stage2"],
            "notes": "starts at the TLS callback",
            "created": "2009-02-13T23:31:30Z",
            "updated": "2009-02-13T23:31:30Z",
        },
        {
            "id": "legacy-2",
            "title": "Minimal entry",
            "addr": None,
            "func_addr": None,
            "status": "todo",
            "priority": "medium",
            "owner": "",
            "labels": [],
            "notes": "",
            "created": "",
            "updated": "",
        },
        {
            "id": "legacy-3",
            "title": "Closed one",
            "addr": None,
            "func_addr": 0x140001000,
            "status": "done",
            "priority": "low",
            "owner": "",
            "labels": [],
            "notes": "",
            "created": "2001-09-09T01:46:40Z",
            "updated": "2001-09-09T01:46:40Z",
        },
        {
            "id": "legacy-4",
            "title": "Won't fix",
            "addr": None,
            "func_addr": None,
            "status": "wontfix",
            "priority": "high",
            "owner": "",
            "labels": [],
            "notes": "",
            "created": "",
            "updated": "",
        },
    ],
}


class TestMigration:
    def test_v1_to_v2_known_answer(self):
        assert migrate_document(V1_DOCUMENT, strict=False) == V2_EXPECTED

    def test_decoding_a_v1_document(self):
        result = decode_document(json.dumps(V1_DOCUMENT), strict=False)
        assert result.schema == 1 and result.migrated and result.skipped == 0
        assert result.warnings == ["item 4: ignored unknown fields 'state_extra'"]
        assert [item.to_dict() for item in result.items] == V2_EXPECTED["items"]

    def test_v1_strict_mode_rejects_unknown_fields(self):
        with pytest.raises(ParseError, match="item 4: unknown field 'state_extra'"):
            decode_document(json.dumps(V1_DOCUMENT))

    def test_migrated_store_is_written_in_the_current_schema(self):
        store, result = WorkListStore.load(json.dumps(V1_DOCUMENT))
        assert result.migrated
        rewritten = json.loads(store.dump())
        assert rewritten == V2_EXPECTED
        again = decode_document(store.dump())
        assert again.schema == CURRENT_SCHEMA and not again.migrated and again.items == store.items()

    def test_migrate_current_schema_normalises(self):
        document = {"format": "work-list", "schema": 2, "items": [{"id": "a", "title": "  t  ", "labels": ["b", "a"]}]}
        migrated = migrate_document(document)
        assert migrated["items"][0]["title"] == "t" and migrated["items"][0]["labels"] == ["a", "b"]

    @pytest.mark.parametrize(
        ("entry", "message"),
        [
            ("text", "an item must be an object"),
            ({"title": "t"}, "missing required field 'id'"),
            ({"id": "a"}, "missing required field 'title'"),
            ({"id": "a", "title": "t", "state": "paused"}, "unknown state 'paused'"),
            ({"id": "a", "title": "t", "state": 3}, "unknown state 3"),
            ({"id": "a", "title": "t", "priority": 5}, "priority must be an integer from 1 to 4"),
            ({"id": "a", "title": "t", "priority": "high"}, "priority must be an integer from 1 to 4"),
            ({"id": "a", "title": "t", "priority": True}, "priority must be an integer from 1 to 4"),
            ({"id": "a", "title": "t", "address": "zz"}, "address 'zz' is not a hexadecimal address"),
            ({"id": "a", "title": "t", "address": -5}, "address -5 is outside"),
            ({"id": "a", "title": "t", "function": 1.5}, "function must be an integer"),
            ({"id": "a", "title": "t", "tags": ["a"]}, "tags must be a comma-separated string"),
            ({"id": "a", "title": "t", "timestamp": "2009"}, "a Unix time must be a number"),
            ({"id": "a", "title": "t", "timestamp": -1}, "Unix time -1 is out of range"),
            ({"id": "a", "title": "t", "assignee": 5}, "assignee must be a string"),
            ({"id": "a", "title": "t", "note": ["x"]}, "note must be a string"),
            ({"id": "a", "title": "t", "colour": "red"}, "unknown field 'colour'"),
        ],
    )
    def test_v1_item_errors(self, entry, message):
        with pytest.raises(ParseError, match=message):
            upgrade_item_v1(entry)
        with pytest.raises(ParseError, match="item 1: " + message):
            decode_document(json.dumps({"version": 1, "items": [entry]}))

    def test_v1_lenient_mode_skips_bad_items(self):
        document = {"version": 1, "items": [{"id": "a", "title": "t", "priority": 9}, {"id": "b", "title": "ok"}], "extra": 1}
        result = decode_document(json.dumps(document), strict=False)
        assert [item.id for item in result.items] == ["b"] and result.skipped == 1
        assert result.warnings == [
            "ignored unknown document keys: 'extra'",
            "item 1 skipped: priority must be an integer from 1 to 4, not 9",
        ]

    def test_v1_item_values_are_validated_after_upgrade(self):
        with pytest.raises(ParseError, match="item 1: title must not be empty"):
            decode_document(json.dumps({"version": 1, "items": [{"id": "a", "title": " "}]}))
        with pytest.raises(ParseError, match="must not contain ',' or ';'"):
            decode_document(json.dumps({"version": 1, "items": [{"id": "a", "title": "t", "tags": "a;b"}]}))

    def test_v1_header_errors(self):
        with pytest.raises(ParseError, match="unknown document key 'format'"):
            decode_document('{"version": 1, "format": "work-list", "items": []}')
        with pytest.raises(ParseError, match="no 'items' list"):
            decode_document('{"version": 1}')
        with pytest.raises(SchemaError):
            decode_document('{"version": "1", "items": []}')


# ---------------------------------------------------- bounded C-level calls

# The depth check as it was before it scanned in windows: two re.sub calls over the
# whole text (the reference for the windowed scan).
_OLD_JSON_STRING = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*(?:"|\\?\Z)', re.DOTALL)
_OLD_NOT_BRACKET = re.compile(r"[^\[\]{}]+")


def _old_check_depth(text: str, limit: int) -> None:
    skeleton = _OLD_NOT_BRACKET.sub("", _OLD_JSON_STRING.sub("", text))
    if len(skeleton) <= limit:
        return
    depth = 0
    for char in skeleton:
        if char == "[" or char == "{":
            depth += 1
            if depth > limit:
                raise ParseError(f"JSON nesting is deeper than {limit} levels")
        else:
            depth -= 1


def _outcome(check, text: str, limit: int) -> str | None:
    try:
        check(text, limit)
    except ParseError as exc:
        return str(exc)
    return None


class _Spy:
    """Wraps a compiled pattern and records how many characters each call may examine."""

    def __init__(self, pattern, spans):
        self.pattern = pattern
        self.spans = spans

    def match(self, text, pos, endpos):
        self.spans.append(endpos - pos)
        return self.pattern.match(text, pos, endpos)

    def finditer(self, text, pos, endpos):
        self.spans.append(endpos - pos)
        return self.pattern.finditer(text, pos, endpos)


class TestWindowedDepthCheck:
    def test_matches_the_whole_text_scan(self, monkeypatch):
        rng = random.Random(42)
        alphabet = '[]{}"\\ a\n'
        for _ in range(2000):
            text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 60)))
            limit = rng.randint(0, 4)
            window = rng.choice([2, 3, 4, 5, 6, 7, 1 << 20])
            monkeypatch.setattr(store_module, "_DEPTH_WINDOW", window)
            expected = _outcome(_old_check_depth, text, limit)
            assert _outcome(store_module._check_depth, text, limit) == expected, (text, limit, window)

    def test_no_call_examines_more_than_a_window(self, monkeypatch):
        spans: list[int] = []
        monkeypatch.setattr(store_module, "_STRING_BODY", _Spy(store_module._STRING_BODY, spans))
        monkeypatch.setattr(store_module, "_BRACKET", _Spy(store_module._BRACKET, spans))
        monkeypatch.setattr(store_module, "_DEPTH_WINDOW", 64)
        document = {"items": [{"title": "x" * 150 + '"[{' + "\\", "labels": ["[", "{"]} for _ in range(40)]}
        assert parse_json(json.dumps(document)) == document
        with pytest.raises(ParseError, match="deeper than"):
            parse_json("[" * 300)
        with pytest.raises(ParseError, match="invalid JSON"):
            parse_json('"' + "a\\" * 200)  # an unterminated string, escapes across window edges
        assert spans and max(spans) <= 64

    def test_the_window_must_hold_an_escape(self, monkeypatch):
        monkeypatch.setattr(store_module, "_DEPTH_WINDOW", 1)
        with pytest.raises(AssertionError):
            store_module._check_depth("[]", 32)


def _json_dumps(document, indent, ensure_ascii):
    if indent is None:
        return json.dumps(document, ensure_ascii=ensure_ascii, separators=(",", ":"), allow_nan=False)
    return json.dumps(document, ensure_ascii=ensure_ascii, indent=indent, allow_nan=False)


_ODD_ENTRIES = [7, "unreadable \ud800 value", [1.5, None, True], {"nested": ["\u4e2d\u6587", {}, []]}, {}, []]


class TestItemByItemEncoding:
    def test_byte_identical_to_one_json_dumps(self):
        rng = random.Random(42)
        for _ in range(2000):
            items: list = [random_item(rng, f"i{n}").to_dict() for n in range(rng.randint(0, 4))]
            if rng.random() < 0.3:
                items += rng.sample(_ODD_ENTRIES, rng.randint(1, 3))
            document: dict = {"format": FORMAT_NAME, "schema": CURRENT_SCHEMA}
            if rng.random() < 0.5:
                document["image_base"] = rng.randrange(1 << 64)
            if rng.random() < 0.3:
                document["revision"] = "0123456789abcdef" * 2
            document["items"] = items
            for indent in (None, 2, 0, 4):
                for ensure_ascii in (True, False):
                    expected = _json_dumps(document, indent, ensure_ascii)
                    assert store_module._dump_document(document, indent=indent, ensure_ascii=ensure_ascii) == expected

    @pytest.mark.parametrize(
        ("document", "indent"),
        [
            ({"items": [{"a": 1}]}, 2),  # no header
            ({"items": []}, None),
            ({"format": "x", "items": "not a list"}, None),
            ({"items": [1], "format": "x"}, None),  # items is not the last key
            ({}, 2),
            ({"format": "x", "items": [{"a": [1, 2]}]}, "\t"),  # an indent that is not a number
            ({"format": "x", "items": [{"a": 1}]}, True),
        ],
    )
    def test_other_documents_are_encoded_like_json_dumps(self, document, indent):
        for ensure_ascii in (True, False):
            expected = _json_dumps(document, indent, ensure_ascii)
            assert store_module._dump_document(document, indent=indent, ensure_ascii=ensure_ascii) == expected

    def test_not_a_number_is_still_rejected(self):
        with pytest.raises(ValueError):
            store_module._dump_document({"format": "x", "items": [{"a": float("nan")}]}, indent=None, ensure_ascii=True)

    def test_documents_use_it(self, monkeypatch):
        calls = []
        real = store_module._dump_document
        monkeypatch.setattr(store_module, "_dump_document", lambda *args, **kwargs: calls.append(kwargs) or real(*args, **kwargs))
        encode_document([make_item("a")], indent=2, ensure_ascii=False)
        assert calls == [{"indent": 2, "ensure_ascii": False}]


def test_an_out_of_range_number_is_a_parse_error():
    for text in ("1e999", "-1e999", '{"a": [1E400]}'):
        with pytest.raises(ParseError, match="out of range"):
            store_module.parse_json(text)
    assert store_module.parse_json("1.5e300") == 1.5e300
