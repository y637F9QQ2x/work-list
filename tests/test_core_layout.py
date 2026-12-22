"""The per-item storage layout (core.layout) and the backup index (core.backups)."""

from __future__ import annotations

import json
import random

import pytest

from _support import json_mutations, make_item, mutate, random_items
from work_list.core import backups as backups_module
from work_list.core import layout as layout_module
from work_list.core.backups import (
    BackupInfo,
    clean_origin,
    decode_backup_index,
    encode_backup_index,
    remember_backup,
    value_digest,
)
from work_list.core.errors import CapacityError, NewerSchemaError, ParseError, SchemaError, ValidationError
from work_list.core.layout import (
    MAX_INDEX_VALUE_LENGTH,
    MAX_ITEM_VALUE_LENGTH,
    StoredItem,
    assemble,
    backup_document,
    decode_index,
    decode_index_counted,
    decode_item,
    encode_index,
    encode_item,
    inexact_backup_values,
    order_items,
    plan_save,
)
from work_list.core.models import (
    MAX_ADDRESS,
    MAX_ID_LENGTH,
    MAX_LABEL_LENGTH,
    MAX_LABELS,
    MAX_NOTES_LENGTH,
    MAX_OWNER_LENGTH,
    MAX_TITLE_LENGTH,
)
from work_list.core.store import MAX_ITEMS, decode_document

SEED = 42
ITERATIONS = 2000


def _value(**document):
    return json.dumps(document)


# ------------------------------------------------------------------- items


class TestItemValues:
    def test_round_trip(self):
        item = make_item("a1", "T\xe9st \U0001f4dd", addr=0x400110, func_addr=0x400100, labels=["x"], notes="n\nm")
        text = encode_item(item, 0x400000)
        assert text.isascii() and " " not in text.split('"title"')[0]
        assert decode_item(text) == StoredItem(item, 0x400000)
        assert decode_item(text.encode("utf-8"), "a1").item == item
        assert decode_item(bytearray(text.encode("utf-8"))).image_base == 0x400000
        assert decode_item(encode_item(item)) == StoredItem(item, None)

    def test_unknown_keys_are_ignored(self):
        raw = _value(format="work-list-item", schema=2, future=1, item={"id": "a", "title": "T", "later": True})
        assert decode_item(raw).item == make_item("a", "T", created="", updated="")

    @pytest.mark.parametrize(
        ("raw", "message"),
        [
            (5, "is a int, not text"),
            ("[]", "must be a JSON object"),
            ("{oops", "invalid JSON"),
            (_value(format="other", schema=2, item={}), "format is 'other'"),
            (_value(format="work-list-item", item={"id": "a", "title": "T"}), "no valid schema number"),
            (_value(format="work-list-item", schema=True, item={}), "no valid schema number"),
            (_value(format="work-list-item", schema=1, item={}), "unsupported item value schema 1"),
            (_value(format="work-list-item", schema=2), "has no 'item' object"),
            (_value(format="work-list-item", schema=2, item={"id": "a"}), "missing required field 'title'"),
            (_value(format="work-list-item", schema=2, item=[1]), "an item must be an object"),
            (_value(format="work-list-item", schema=2, image_base=-1, item={"id": "a", "title": "T"}), "image_base"),
            (b"\xff\xfe\x00", "item value"),
        ],
    )
    def test_invalid_values(self, raw, message):
        with pytest.raises(ParseError, match=message):
            decode_item(raw)

    def test_newer_and_older_schemas(self):
        with pytest.raises(NewerSchemaError, match="schema 3, which is newer than the supported schema 2"):
            decode_item(_value(format="work-list-item", schema=3, item={}))
        with pytest.raises(SchemaError):
            decode_item(_value(format="work-list-item", schema=0, item={}))

    def test_the_key_must_match_the_id(self):
        with pytest.raises(ParseError, match="does not match its key"):
            decode_item(encode_item(make_item("a")), "b")

    def test_encode_checks_its_input(self):
        with pytest.raises(TypeError):
            encode_item({"id": "a"})  # type: ignore[arg-type]
        with pytest.raises(ValidationError):
            encode_item(make_item("a"), -5)

    def test_relocation(self):
        item = make_item("a", addr=0x400110, func_addr=0x400100)
        stored = StoredItem(item, 0x400000)
        moved = stored.at(0x10000)
        assert (moved.addr, moved.func_addr) == (0x10110, 0x10100)
        assert stored.at(0x400000) is item and stored.at(None) is item
        assert StoredItem(item, None).at(0x10000) is item
        general = StoredItem(make_item("g"), 0x400000)
        assert general.at(0) is general.item
        wrapped = StoredItem(make_item("w", addr=0x10), 0x100).at(0)
        assert wrapped.addr == (0x10 - 0x100) % (1 << 64)  # modulo 2**64, like a rebase


# ------------------------------------------------------------------- index


class TestIndex:
    def test_round_trip(self):
        text = encode_index(["b", "a", "c:1"])
        assert json.loads(text) == {"format": "work-list-index", "schema": 2, "ids": ["b", "a", "c:1"]}
        assert decode_index(text) == ["b", "a", "c:1"]
        assert decode_index(encode_index([])) == []

    def test_invalid_entries_are_dropped(self):
        raw = _value(format="work-list-index", schema=2, ids=["a", "a", 5, "", "-bad", "b"])
        assert decode_index(raw) == ["a", "b"]

    def test_dropped_entries_are_counted(self, monkeypatch):
        raw = _value(format="work-list-index", schema=2, ids=["a", "a", 5, "", "-bad", "b"])
        assert decode_index_counted(raw) == (["a", "b"], 4)
        ids = decode_index(raw)
        assert ids == ["a", "b"] and isinstance(ids, list) and ids.dropped == 4  # still a plain list of ids
        assert decode_index_counted(encode_index(["a", "b"])) == (["a", "b"], 0)
        monkeypatch.setattr(layout_module, "MAX_ITEMS", 2)
        over = _value(format="work-list-index", schema=2, ids=["a", "a", "b", "c", "d"])
        assert decode_index_counted(over) == (["a"], 4)  # one repeated id, three past the limit
        assert decode_index(over) == ["a"]
        with pytest.raises(ParseError):
            decode_index_counted(_value(format="work-list-index", schema=2))

    @pytest.mark.parametrize(
        "raw",
        [
            _value(format="work-list-index", schema=2),
            _value(format="work-list-index", schema=2, ids="a"),
            _value(format="work-list-item", schema=2, ids=[]),
            "null",
            None,
        ],
    )
    def test_invalid_indexes(self, raw):
        with pytest.raises(ParseError):
            decode_index(raw)

    def test_newer_index(self):
        with pytest.raises(NewerSchemaError):
            decode_index(_value(format="work-list-index", schema=9, ids=[]))

    def test_encode_validates(self, monkeypatch):
        with pytest.raises(ValidationError, match="more than once"):
            encode_index(["a", "a"])
        with pytest.raises(ValidationError):
            encode_index(["bad id"])
        monkeypatch.setattr(layout_module, "MAX_ITEMS", 2)
        with pytest.raises(CapacityError):
            encode_index(["a", "b", "c"])


class TestValueLimits:
    """Stored values are refused by length before they are decoded or parsed."""

    def test_oversized_values_are_refused_before_parsing(self, monkeypatch):
        monkeypatch.setattr(layout_module, "parse_json", lambda text: pytest.fail("an oversized value was parsed"))
        for size, decode in ((MAX_ITEM_VALUE_LENGTH, decode_item), (MAX_INDEX_VALUE_LENGTH, decode_index)):
            for raw in (" " * (size + 1), b" " * (size + 1), bytearray(size + 1)):
                with pytest.raises(ParseError, match="limit"):
                    decode(raw)
        with pytest.raises(ParseError, match=f"item value is {MAX_ITEM_VALUE_LENGTH + 1} characters long"):
            decode_item(" " * (MAX_ITEM_VALUE_LENGTH + 1))
        with pytest.raises(ParseError, match=f"{MAX_INDEX_VALUE_LENGTH + 1} bytes long; the limit is {MAX_INDEX_VALUE_LENGTH}"):
            decode_index(b" " * (MAX_INDEX_VALUE_LENGTH + 1))

    def test_the_longest_valid_values_fit(self):
        astral = "\U0001f4dd"  # twelve characters as an escaped surrogate pair
        item = make_item(
            "x" * MAX_ID_LENGTH,
            astral * MAX_TITLE_LENGTH,
            addr=MAX_ADDRESS,
            func_addr=MAX_ADDRESS,
            status="in_progress",
            priority="critical",
            owner=astral * MAX_OWNER_LENGTH,
            labels=[chr(0x1F300 + number) * MAX_LABEL_LENGTH for number in range(MAX_LABELS)],
            notes=astral * MAX_NOTES_LENGTH,
        )
        assert len(item.labels) == MAX_LABELS
        text = encode_item(item, MAX_ADDRESS)
        assert 200_000 < len(text) <= MAX_ITEM_VALUE_LENGTH // 4
        assert decode_item(text, item.id) == StoredItem(item, MAX_ADDRESS)
        assert decode_item(text.encode("ascii"), item.id).item == item
        ids = [f"i{number:0{MAX_ID_LENGTH - 1}d}" for number in range(MAX_ITEMS)]
        index = encode_index(ids)
        assert 6_000_000 < len(index) <= MAX_INDEX_VALUE_LENGTH
        assert decode_index(index) == ids
        assert decode_item(text.ljust(MAX_ITEM_VALUE_LENGTH), item.id).item == item  # exactly at the limit


# ---------------------------------------------------------------- assembly


class TestAssemble:
    def test_order(self):
        items = [
            make_item("late", created="2026-03-01T00:00:00Z"),
            make_item("unknown", created=""),
            make_item("early", created="2026-01-01T00:00:00Z"),
            make_item("x", created="2026-02-01T00:00:00Z"),
            make_item("w", created="2026-02-01T00:00:00Z"),
        ]
        ordered = order_items(["x", "gone", "late"], items)
        assert [item.id for item in ordered] == ["x", "late", "early", "w", "unknown"]
        assert [item.id for item in order_items(None, items)] == ["early", "w", "x", "late", "unknown"]

    def test_values_become_the_list(self):
        values = {
            "b": encode_item(make_item("b", addr=0x10110), 0x10000),
            "a": encode_item(make_item("a", addr=0x400120), 0x400000),
            "c": encode_item(make_item("c")),
        }
        result = assemble(["a", "b"], values, 0x400000)
        assert [item.id for item in result.items] == ["a", "b", "c"]
        assert result.items[1].addr == 0x400110 and result.moved_from == (0x10000,)
        assert set(result.stored) == {"a", "b", "c"} and not result.unreadable and result.warnings() == []
        assert assemble(None, {}, None).items == []

    def test_unreadable_values_are_reported(self):
        values = {
            "ok": encode_item(make_item("ok")),
            "broken": "{oops",
            "bad key": encode_item(make_item("x")),
            "other": encode_item(make_item("mismatch")),
            "future": _value(format="work-list-item", schema=3, item={"id": "future", "title": "T"}),
        }
        result = assemble(None, values, 0)
        assert [item.id for item in result.items] == ["ok"]
        assert sorted(result.unreadable) == ["bad key", "broken", "future", "other"]
        assert result.newer == ("future",)
        assert "invalid JSON" in result.unreadable["broken"] and "does not match" in result.unreadable["other"]
        assert any(line.startswith("stored work item 'broken' skipped: invalid JSON") for line in result.warnings())

    def test_custom_decoder(self):
        seen = []

        def decode(item_id, raw):
            seen.append(item_id)
            return StoredItem(make_item(item_id, raw))

        result = assemble(["b"], {"a": "A", "b": "B"}, None, decode=decode)
        assert sorted(seen) == ["a", "b"] and [item.title for item in result.items] == ["B", "A"]

    def test_more_values_than_a_list_holds(self, monkeypatch):
        monkeypatch.setattr(layout_module, "MAX_ITEMS", 2)
        values = {name: encode_item(make_item(name)) for name in ("a", "b", "c")}
        result = assemble(["c", "b", "a"], values, None)
        assert [item.id for item in result.items] == ["c", "b"]
        assert result.unreadable == {"a": "a work list holds at most 2 items"} and "a" not in result.stored


# -------------------------------------------------------------------- saving


def _apply(values, plan):
    values = dict(values)
    values.update(plan.writes)
    for item_id in plan.removals:
        values.pop(item_id)
    return values


class TestPlanSave:
    def test_first_save_writes_everything(self):
        items = [make_item("a"), make_item("b", addr=0x400110)]
        plan = plan_save(items, {}, None, 0x400000)
        assert sorted(plan.writes) == ["a", "b"] and plan.removals == [] and decode_index(plan.index) == ["a", "b"]
        assert not plan.empty

    def test_one_change_writes_one_value(self):
        items = [make_item("a"), make_item("b"), make_item("c")]
        stored = {item.id: StoredItem(item, 0x400000) for item in items}
        changed = [items[0], make_item("b", "Edited"), items[2]]
        plan = plan_save(changed, stored, ["a", "b", "c"], 0x400000)
        assert list(plan.writes) == ["b"] and plan.index is None and plan.removals == []
        assert plan_save(items, stored, ["a", "b", "c"], 0x400000).empty

    def test_removal_and_order(self):
        items = [make_item("a"), make_item("b")]
        stored = {item.id: StoredItem(item) for item in items + [make_item("gone")]}
        plan = plan_save(list(reversed(items)), stored, ["a", "b", "gone"], None)
        assert plan.writes == {} and plan.removals == ["gone"] and decode_index(plan.index) == ["b", "a"]

    def test_unreadable_values_are_kept(self):
        plan = plan_save([make_item("a")], {"a": StoredItem(make_item("a"))}, ["a", "x"], None, keep=["x"])
        assert plan.removals == [] and decode_index(plan.index) == ["a"]

    def test_items_at_another_base_are_not_rewritten(self):
        item = make_item("a", addr=0x400110, func_addr=0x400100)
        stored = {"a": StoredItem(item, 0x400000)}
        moved = StoredItem(item, 0x400000).at(0x10000)
        assert plan_save([moved], stored, ["a"], 0x10000).empty
        plan = plan_save([make_item("a", "new", addr=0x10110)], stored, ["a"], 0x10000)
        assert decode_item(plan.writes["a"]) == StoredItem(make_item("a", "new", addr=0x10110), 0x10000)

    def test_invalid_input(self, monkeypatch):
        with pytest.raises(ValidationError, match="more than once"):
            plan_save([make_item("a"), make_item("a")], {}, None, None)
        with pytest.raises(TypeError):
            plan_save(["a"], {}, None, None)  # type: ignore[list-item]
        monkeypatch.setattr(layout_module, "MAX_ITEMS", 1)
        with pytest.raises(CapacityError):
            plan_save([make_item("a"), make_item("b")], {}, None, None)

    def test_property_saves_then_loads_give_the_same_list(self):
        rng = random.Random(SEED)
        values: dict = {}
        index = None
        items = random_items(rng, 30)
        base = 0x400000
        for _ in range(120):
            roll = rng.random()
            if roll < 0.4 and items:
                position = rng.randrange(len(items))
                items[position] = mutate(rng, items[position])
            elif roll < 0.55 and items:
                del items[rng.randrange(len(items))]
            elif roll < 0.7:
                items.append(random_items(rng, 1)[0].__class__(id=f"n{rng.getrandbits(32):08x}", title="new"))
            elif roll < 0.8:
                rng.shuffle(items)
            else:
                shift = rng.choice([0x1000, -0x1000, 0x10000])
                items = [StoredItem(item, base).at(base + shift) for item in items]
                base += shift
            loaded = assemble(index, values, base)
            plan = plan_save(items, loaded.stored, index, base)
            values = _apply(values, plan)
            if plan.index is not None:
                index = decode_index(plan.index)
            again = assemble(index, values, base)
            assert again.items == items and not again.unreadable
            assert plan_save(items, again.stored, index, base).empty


# -------------------------------------------------------------------- backups


class TestBackupDocument:
    def test_readable_and_unreadable_values(self):
        unreadable = {
            "z": "{oops",
            "y": _value(format="work-list-item", schema=3, item={"id": "y", "title": ""}),
            "x": b"\xff",
            "w": {"nested": [1.5, float("nan"), b"b", None, True]},
            "v": 7,
        }
        text = backup_document([make_item("a", addr=0x400110)], unreadable, 0x400000)
        document = json.loads(text)
        assert document["image_base"] == 0x400000 and document["items"][0]["id"] == "a"
        assert document["items"][1] == 7 and document["items"][2] == {"nested": [1.5, "nan", "b", None, True]}
        # Bytes that are not UTF-8 are kept as base64; an item value of a newer schema keeps its header.
        assert document["items"][3] == {"unreadable": True, "encoding": "base64", "data": "/w=="}
        assert document["items"][4] == json.loads(unreadable["y"])
        assert document["items"][5] == "{oops"
        result = decode_document(text, strict=False)
        assert [item.id for item in result.items] == ["a"] and result.skipped == 5
        assert "image_base" not in json.loads(backup_document([], {}))
        assert inexact_backup_values(unreadable) == 1  # only the NaN in "w" could not be kept exactly

    def test_deep_values_are_cut(self):
        deep: object = "leaf"
        for _ in range(40):
            deep = [deep]
        text = backup_document([], {"d": deep})
        assert text.count("[") <= 18
        assert inexact_backup_values({"d": deep}) == 1

    def test_odd_values_are_described(self):
        text = backup_document([], {"o": object(), "t": ("a",)})
        assert json.loads(text)["items"][0] == "a value of type object" and json.loads(text)["items"][1] == ["a"]
        assert inexact_backup_values({"o": object(), "t": ("a",)}) == 1

    def test_size_limit(self, monkeypatch):
        monkeypatch.setattr(layout_module, "MAX_INPUT_BYTES", 50)
        with pytest.raises(CapacityError, match="the backup would be"):
            backup_document([make_item("a", "x" * 100)], {})

    def test_text_is_not_escaped(self, monkeypatch):
        # As \\u escapes these notes are six times longer: a list within the plugin's limits
        # could not be backed up.  The limit applies to characters, as when the backup is read.
        notes = "\u4e2d\u6587" * 300
        items = [make_item(f"i{n}", notes=notes) for n in range(3)]
        monkeypatch.setattr(layout_module, "MAX_INPUT_BYTES", 3000)
        text = backup_document(items, {}, 0x400000)
        assert len(text) <= 3000 and len(json.dumps(json.loads(text))) > 3000  # the escaped form is too long
        assert "\u4e2d\u6587" in text
        assert decode_document(text).items == items

    def test_unpaired_surrogates_are_escaped(self):
        text = backup_document([make_item("a", "T\xe9st")], {"u": '{"format": "x", "text": "\\ud800"}'})
        text.encode("utf-8")  # storable as UTF-8 text
        assert text.isascii() and "\\ud800" in text and "\\u00e9" in text
        result = decode_document(text, strict=False)
        assert [item.title for item in result.items] == ["T\xe9st"] and result.skipped == 1


class TestBackupsKeepUnreadableValuesExactly:
    """A backup made before the list is replaced can be the only copy of an unreadable value."""

    @staticmethod
    def _entries(text):
        return json.loads(text)["items"]

    def test_bytes_that_are_not_utf8_are_kept_as_base64(self):
        import base64

        raw = {
            "bad": b"\xff\xfe{\x80\x00",  # not UTF-8: decode_text refuses it
            "huge": bytearray(b"\xc3" * (MAX_ITEM_VALUE_LENGTH + 1)),  # too long to parse and not UTF-8
            "nested": [b"\x81", {"k": b"ok"}],
        }
        entries = self._entries(backup_document([], raw))
        assert [base64.b64decode(entries[0]["data"])] == [raw["bad"]] and entries[0]["encoding"] == "base64"
        assert base64.b64decode(entries[1]["data"]) == bytes(raw["huge"]) and entries[1]["unreadable"] is True
        assert entries[2] == [{"unreadable": True, "encoding": "base64", "data": "gQ=="}, {"k": "ok"}]
        assert inexact_backup_values(raw) == 0
        assert decode_document(backup_document([], raw), strict=False).skipped == 3

    def test_utf8_bytes_and_text_past_the_parse_budget_are_kept(self, monkeypatch):
        monkeypatch.setattr(layout_module, "_BACKUP_PARSE_BUDGET", 0)
        raw = {"a": "T\xe9st".encode("utf-8") + b"{", "b": b"\xe9\x00", "c": "{\ud800"}
        entries = self._entries(backup_document([], raw))
        assert entries[0] == "T\xe9st{" and entries[1]["data"] == "6QA=" and entries[2] == "{\ud800"
        assert inexact_backup_values(raw) == 0

    @pytest.mark.parametrize(
        "header",
        [
            {"image_base": 0x10000},  # recorded at another image base
            {"schema": 3},  # written by a newer Work List
            {"schema": True},
            {"image_base": True},
            {"revision": "r1"},  # a header key this version does not know
        ],
    )
    def test_item_values_keep_a_header_the_document_does_not_repeat(self, header):
        value = {"format": "work-list-item", "schema": 2, "image_base": 0x400000, "item": {"id": "y", "title": "Y"}}
        value.update(header)
        text = backup_document([], {"y": json.dumps(value)}, 0x400000)
        assert self._entries(text) == [value]
        # Read back, the value is an entry that cannot be read, not an item at the wrong place.
        result = decode_document(text, strict=False)
        assert result.items == [] and result.skipped == 1

    def test_an_item_value_whose_header_matches_keeps_only_the_item(self):
        for base, header in [(0x400000, {"image_base": 0x400000}), (None, {}), (None, {"image_base": None})]:
            value = {"format": "work-list-item", "schema": 2, **header, "item": {"id": "y", "title": "Y", "addr": 5}}
            text = backup_document([], {"y": json.dumps(value)}, base)
            assert self._entries(text) == [value["item"]]
            assert [item.addr for item in decode_document(text, strict=False).items] == [5]
        # The same base given another way still differs from no base at all.
        value = {"format": "work-list-item", "schema": 2, "item": {"id": "y", "title": "Y"}}
        assert self._entries(backup_document([], {"y": json.dumps(value)}, 0x400000)) == [value]

    def test_what_json_cannot_hold_is_counted(self):
        raw = {
            "keys": {1: "a", "1": "b"},  # str(1) collides with "1"
            "nan": [float("inf")],
            "odd": {"x": {1, 2}},
            "fine": {"x": [1, "two", None, b"three", 4.5]},
            "text": "{not json",
        }
        assert inexact_backup_values(raw) == 3
        assert inexact_backup_values({}) == 0


class TestBackupParseBudget:
    """Parsed values take about twenty times their text: a backup parses a bounded amount."""

    @staticmethod
    def _counting(monkeypatch):
        handed: list[int] = []
        real = layout_module.parse_json
        monkeypatch.setattr(layout_module, "parse_json", lambda text: handed.append(len(text)) or real(text))
        return handed

    def test_values_past_the_budget_are_kept_as_text(self, monkeypatch):
        handed = self._counting(monkeypatch)
        size = MAX_ITEM_VALUE_LENGTH - 16
        unreadable = {f"v{number:02d}": json.dumps(f"{number:02d}" + "x" * size) for number in range(40)}
        text = backup_document([make_item("a")], unreadable)
        budget = layout_module._BACKUP_PARSE_BUDGET
        assert 0 < sum(handed) <= budget + MAX_ITEM_VALUE_LENGTH
        parsed = len(handed)
        assert parsed < len(unreadable)
        entries = json.loads(text)["items"][1:]
        assert len(entries) == len(unreadable)
        for number, (item_id, entry) in enumerate(zip(sorted(unreadable), entries)):
            if number < parsed:
                assert entry == json.loads(unreadable[item_id])  # parsed: its JSON
            else:
                assert entry == unreadable[item_id]  # kept verbatim as text

    def test_an_oversized_value_goes_in_as_text(self, monkeypatch):
        handed = self._counting(monkeypatch)
        big = json.dumps({"format": "work-list-item", "item": {"id": "b", "notes": "n" * MAX_ITEM_VALUE_LENGTH}})
        text = backup_document([], {"big": big, "small": "[1]"})
        assert handed == [3]  # only the small value was parsed
        assert json.loads(text)["items"] == [big, [1]]

    def test_memory_of_parsed_values_is_bounded(self, monkeypatch):
        import tracemalloc

        monkeypatch.setattr(layout_module, "_BACKUP_PARSE_BUDGET", 64 * 1024)
        value = "[" + "[]," * (16 * 1024) + "[]]"  # about 48 KiB of text, one list per three characters
        unreadable = {f"v{number:02d}": value for number in range(40)}
        tracemalloc.start()
        try:
            text = backup_document([], unreadable)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        entries = json.loads(text)["items"]
        parsed = sum(1 for entry in entries if isinstance(entry, list))
        assert parsed == 2 and entries[-1] == value  # the rest are kept as text
        # Parsing all 40 values would hold about 40 x 1 MiB of lists at once.
        assert peak < 12 * 1024 * 1024

    def test_a_backup_too_large_stops_before_it_is_written(self, monkeypatch):
        monkeypatch.setattr(layout_module, "MAX_INPUT_BYTES", 10_000)
        monkeypatch.setattr(layout_module, "_dump_document", lambda *args, **kwargs: pytest.fail("dumped"))
        unreadable = {f"v{number:02d}": "x" * 3000 for number in range(40)}
        with pytest.raises(CapacityError, match="the backup would be more than 10000 characters long"):
            backup_document([], unreadable)


class TestBackupIndex:
    def test_digests(self):
        assert value_digest("a") != value_digest(b"a") != value_digest(["a"])
        assert value_digest({"a": 1, "b": 2}) == value_digest({"b": 2, "a": 1})
        assert len(value_digest(object())) == 32 and value_digest("\ud800") == value_digest("\ud800")
        mixed = {1: "a", "b": 2}  # keys json cannot sort
        assert len(value_digest(mixed)) == 32 and value_digest(mixed) == value_digest({3: "z", "c": 4})  # by type only
        assert value_digest(float("nan")) == value_digest(float("nan"))

    def test_clean_origin(self):
        assert clean_origin("before  merging\tx.json\n") == "before merging x.json"
        assert clean_origin("a\u202eb\x00c") == "a b c"
        assert clean_origin(5) == ""
        long = clean_origin("x" * 500)
        assert len(long) == backups_module.MAX_ORIGIN_LENGTH and long.endswith("...")

    def test_round_trip(self):
        entries = [BackupInfo("0" * 32, "2026-01-31T12:00:00Z", "before merging t.json"), BackupInfo("1" * 32)]
        text = encode_backup_index(entries)
        assert decode_backup_index(text) == entries
        assert decode_backup_index(text.encode("utf-8")) == entries

    def test_invalid_entries_are_dropped(self):
        rows = [
            {"digest": "0" * 32, "saved": "2026-01-31 12:00", "origin": "o\u202e"},
            {"digest": "0" * 32, "origin": "duplicate"},
            {"digest": "bad"},
            {"digest": "1" * 32, "saved": "yesterday"},
            "row",
        ]
        result = decode_backup_index(json.dumps({"format": "work-list-backups", "entries": rows}))
        assert result == [BackupInfo("0" * 32, "2026-01-31T12:00:00Z", "o")]

    @pytest.mark.parametrize(
        "raw",
        [b"\xff", 5, "[]", json.dumps({"format": "x", "entries": []}), json.dumps({"format": "work-list-backups"})],
    )
    def test_invalid_indexes(self, raw):
        with pytest.raises(ParseError):
            decode_backup_index(raw)

    def test_oversized_indexes_are_refused_before_parsing(self, monkeypatch):
        from work_list.core.backups import MAX_INDEX_LENGTH

        assert MAX_INDEX_LENGTH == 1 << 20
        with pytest.raises(ParseError, match=f"the backup index is {MAX_INDEX_LENGTH + 1} characters long; the limit"):
            decode_backup_index(" " * (MAX_INDEX_LENGTH + 1))
        with pytest.raises(ParseError, match=f"the backup index is {MAX_INDEX_LENGTH + 1} bytes long; the limit"):
            decode_backup_index(b" " * (MAX_INDEX_LENGTH + 1))
        monkeypatch.setattr(backups_module, "parse_json", lambda text: pytest.fail("parsed"))
        with pytest.raises(ParseError, match="limit"):
            decode_backup_index(bytearray(MAX_INDEX_LENGTH + 1))
        text = encode_backup_index([BackupInfo("0" * 32, origin="x" * 200)] * 1)
        monkeypatch.undo()
        assert decode_backup_index(text.ljust(MAX_INDEX_LENGTH)) == [BackupInfo("0" * 32, origin="x" * 200)]

    def test_encode_validates(self):
        with pytest.raises(TypeError):
            encode_backup_index(["x"])  # type: ignore[list-item]
        with pytest.raises(ValidationError):
            encode_backup_index([BackupInfo("short")])
        with pytest.raises(ValidationError):
            encode_backup_index([BackupInfo("0" * 32, "never")])
        many = [BackupInfo(f"{number:032x}") for number in range(40)]
        assert len(json.loads(encode_backup_index(many))["entries"]) == backups_module.MAX_BACKUP_ENTRIES
        assert len(decode_backup_index(encode_backup_index(many))) == backups_module.MAX_BACKUP_ENTRIES

    def test_remember(self):
        old = [BackupInfo("1" * 32, origin="one"), BackupInfo("2" * 32, origin="two"), BackupInfo("3" * 32)]
        new = BackupInfo("4" * 32, origin="four")
        assert remember_backup(old, new, ["1" * 32, "3" * 32]) == [new, old[0], old[2]]
        again = remember_backup(old, BackupInfo("1" * 32, origin="again"), ["1" * 32, "2" * 32])
        assert [entry.origin for entry in again] == ["again", "two"]
        many = [BackupInfo(f"{number:032x}") for number in range(40)]
        assert len(remember_backup(many, new, [entry.digest for entry in many])) == backups_module.MAX_BACKUP_ENTRIES


# ---------------------------------------------------------------------- fuzz


def _mutations(rng, text):
    return json_mutations(rng, text, ITERATIONS)


def test_fuzz_item_values_and_indexes():
    rng = random.Random(SEED)
    item_text = encode_item(make_item("a1", addr=0x400110, labels=["x"]), 0x400000)
    for text in _mutations(rng, item_text):
        try:
            decode_item(text, "a1")
        except ParseError:
            pass
    for text in _mutations(rng, encode_index(["a", "b", "c"])):
        try:
            decode_index(text)
        except ParseError:
            pass


_FILLERS = [" ", "[", "]", "{", "}", '"', "\\u0041", "\\", "0", "-1", "\U0001f4dd", ",", ":", "null"]


def _inflated(rng, text, target_length):
    """``text`` with one filler repeated at a random place until it is about ``target_length`` long."""
    filler = rng.choice(_FILLERS)
    count = max(0, (target_length - len(text)) // len(filler))
    position = rng.randrange(len(text) + 1)
    return text[:position] + filler * count + text[position:]


def _as_stored(rng, text):
    roll = rng.random()
    if roll < 0.2:
        return text.encode("utf-8")
    if roll < 0.3:
        return bytearray(text.encode("utf-8"))
    return text


@pytest.mark.parametrize("which", ["item", "index"])
def test_fuzz_values_inflated_around_the_limits(monkeypatch, which):
    """Values inflated just over the limit are refused unparsed; values within it only raise ParseError.

    The limits are lowered so that every mutation is cheap; the real limits are read the
    same way (see TestValueLimits for values of the real sizes).
    """
    rng = random.Random(SEED)
    if which == "item":
        text, name, decode = encode_item(make_item("a1", addr=0x400110, labels=["x"]), 0x400000), "MAX_ITEM_VALUE_LENGTH", decode_item
    else:
        text, name, decode = encode_index(["a", "b", "c"]), "MAX_INDEX_VALUE_LENGTH", decode_index
    limit = len(text) + 64
    monkeypatch.setattr(layout_module, name, limit)
    real_parse = layout_module.parse_json
    for _ in range(ITERATIONS):
        over = rng.random() < 0.5
        inflated = _inflated(rng, text, limit + rng.randint(1, 8) if over else limit - rng.randint(0, 64))
        raw = _as_stored(rng, inflated)
        if len(raw) > limit:
            monkeypatch.setattr(layout_module, "parse_json", lambda text: pytest.fail("an oversized value was parsed"))
            with pytest.raises(ParseError, match="limit"):
                decode(raw)
            monkeypatch.setattr(layout_module, "parse_json", real_parse)
            continue
        try:
            decode(raw)
        except ParseError:
            pass


def test_values_inflated_past_the_real_limits():
    rng = random.Random(SEED)
    targets = [
        (encode_item(make_item("a1", addr=0x400110, labels=["x"]), 0x400000), MAX_ITEM_VALUE_LENGTH, decode_item),
        (encode_index(["a", "b", "c"]), MAX_INDEX_VALUE_LENGTH, decode_index),
    ]
    for number in range(24):
        text, limit, decode = targets[number % 2]
        raw = _as_stored(rng, _inflated(rng, text, limit + 13))
        while len(raw) <= limit:
            raw = raw + raw[:16]
        with pytest.raises(ParseError, match="limit"):
            decode(raw)


def test_fuzz_backup_index():
    rng = random.Random(SEED)
    text = encode_backup_index([BackupInfo("0" * 32, "2026-01-31T12:00:00Z", "x")])
    for mutated in _mutations(rng, text):
        try:
            entries = decode_backup_index(mutated)
        except ParseError:
            continue
        assert all(isinstance(entry, BackupInfo) for entry in entries)


def test_a_backup_keeps_an_out_of_range_number_as_text():
    value = '{"format":"work-list-item","schema":2,"item":{"id":"bad1","title":1e999}}'
    text = layout_module.backup_document([], {"bad1": value})  # used to raise a bare ValueError
    assert json.loads(text)["items"] == [value]
