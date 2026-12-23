"""Seeded fuzzing of every parser plus property tests (round trips, merge, store, queries).

Every test uses ``random.Random(42)`` so failures are reproducible.  Parsers may
only raise :class:`ParseError`; validators only :class:`ValidationError`.
"""

from __future__ import annotations

import json
import random
from dataclasses import replace

import pytest

from _support import Clock, Ids, json_mutations, mutate, random_item, random_items, random_label, random_text
from work_list.core.backups import MAX_BACKUP_ENTRIES, BackupInfo, decode_backup_index, encode_backup_index
from work_list.core.errors import ParseError, ValidationError
from work_list.core.exporters import (
    conflicts_to_markdown,
    from_csv,
    from_json,
    load_csv,
    parse_csv_records,
    to_csv,
    to_json,
    to_markdown,
    to_text,
)
from work_list.core.layout import StoredItem, decode_index, decode_item, encode_index, encode_item
from work_list.core.lineage import MAX_SNAPSHOTS, ExportEntry, decode_export_index, encode_export_index
from work_list.core.merge import ConflictKind, Side, three_way_merge
from work_list.core.models import Priority, Status, WorkItem, normalize_timestamp, parse_address, parse_labels
from work_list.core.query import build_query, parse_query
from work_list.core.reader import ByteReader, decode_text
from work_list.core.store import (
    MAX_ITEMS,
    SORT_KEYS,
    Filter,
    Sort,
    WorkListStore,
    decode_document,
    encode_document,
    load_document_object,
    migrate_document,
    parse_json,
    upgrade_item_v1,
)

ITERATIONS = 2000
SEED = 42

_TOKENS = [
    b"{", b"}", b"[", b"]", b",", b":", b'"', b"\\", b"\\u0000", b"\\ud800", b"null", b"true", b"-",
    b"1e999", b"9" * 30, b"NaN", b"\x00", b"\xff", b"\xc3", b"\r\n", b"\n", b"'", b"=", b"\xef\xbb\xbf",
    "\u202e".encode(), "\U0001f4dd".encode(), b'"schema"', b'"version"', b'"items"', b'"format"',
]


def _mutate_bytes(rng: random.Random, data: bytes) -> bytes:
    buffer = bytearray(data)
    for _ in range(rng.randint(1, 4)):
        choice = rng.random()
        position = rng.randrange(len(buffer) + 1)
        if choice < 0.25 and buffer:
            index = rng.randrange(len(buffer))
            buffer[index] ^= 1 << rng.randrange(8)
        elif choice < 0.45:
            buffer[position:position] = rng.choice(_TOKENS)
        elif choice < 0.6 and buffer:
            del buffer[position : position + rng.randint(1, 8)]
        elif choice < 0.7:
            buffer = buffer[: rng.randrange(len(buffer) + 1)]
        elif choice < 0.8 and buffer:
            start = rng.randrange(len(buffer))
            buffer[position:position] = buffer[start : start + rng.randint(1, 16)]
        else:
            buffer[position:position] = bytes(rng.getrandbits(8) for _ in range(rng.randint(1, 6)))
    return bytes(buffer)


_TEXT_TOKENS = [
    "{", "}", "[", "]", ",", ":", '"', "\\", "\\u0000", "\\ud800", "null", "true", "-1", "1e999", "9" * 30,
    "NaN", "\u202e", "\U0001f4dd", '"schema":', '"items":', '"id":', '"title":', '""', "\r\n", "\n", "'", "=",
    '"x",', ";", "0x", "2026-13-01T00:00:00Z",
]


def _mutate_text(rng: random.Random, text: str) -> str:
    """Like _mutate_bytes but on characters, so the result stays valid UTF-8."""
    chars = list(text)
    for _ in range(rng.randint(1, 4)):
        choice = rng.random()
        position = rng.randrange(len(chars) + 1)
        if choice < 0.35:
            chars[position:position] = list(rng.choice(_TEXT_TOKENS))
        elif choice < 0.55 and chars:
            del chars[position : position + rng.randint(1, 6)]
        elif choice < 0.65:
            chars = chars[: rng.randrange(len(chars) + 1)]
        elif choice < 0.85 and chars:
            start = rng.randrange(len(chars))
            chars[position:position] = chars[start : start + rng.randint(1, 24)]
        elif chars:
            chars[rng.randrange(len(chars))] = rng.choice('0aZ"{}[],: \xe9')
    return "".join(chars)


def _mutated(rng: random.Random, data: bytes) -> bytes:
    if rng.random() < 0.5:
        return _mutate_bytes(rng, data)
    return _mutate_text(rng, data.decode("utf-8")).encode("utf-8")


def _random_json_value(rng: random.Random, depth: int = 0):
    roll = rng.random()
    if depth > 3 or roll < 0.35:
        return rng.choice(
            [None, True, False, 0, -1, 2**64, 1.5, "", "x", "todo", "0x10", "\u202e", "a,b", "2026-01-01T00:00:00Z", 10**30]
        )
    if roll < 0.65:
        return [_random_json_value(rng, depth + 1) for _ in range(rng.randint(0, 4))]
    keys = ["id", "title", "addr", "func_addr", "status", "priority", "owner", "labels", "notes", "created", "updated",
            "schema", "version", "format", "items", "address", "state", "tags", "timestamp", "zzz"]
    return {rng.choice(keys): _random_json_value(rng, depth + 1) for _ in range(rng.randint(0, 6))}


# ------------------------------------------------------------- byte level


def test_fuzz_byte_reader():
    rng = random.Random(SEED)
    for _ in range(ITERATIONS):
        data = bytes(rng.getrandbits(8) for _ in range(rng.randint(0, 24)))
        reader = ByteReader(data)
        consumed = 0
        for _ in range(rng.randint(1, 10)):
            operation = rng.choice(["read", "peek", "skip", "u8", "uint", "seek", "consume"])
            count = rng.randint(-2, 12)
            try:
                if operation == "read":
                    assert len(reader.read(count)) == count
                elif operation == "peek":
                    assert len(reader.peek(count)) == count
                elif operation == "skip":
                    reader.skip(count)
                elif operation == "u8":
                    assert 0 <= reader.read_u8() <= 255
                elif operation == "uint":
                    assert reader.read_uint(count, rng.choice(["little", "big"])) >= 0
                elif operation == "seek":
                    reader.seek(count)
                else:
                    reader.consume(data[count : count + 2] if count >= 0 else b"")
            except ParseError:
                pass
            assert 0 <= reader.offset <= reader.size == len(data)
            consumed = reader.offset
        assert reader.remaining == len(data) - consumed


def test_fuzz_decode_text():
    rng = random.Random(SEED)
    prefixes = [b"", b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff", b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff"]
    for _ in range(ITERATIONS):
        payload = bytes(rng.getrandbits(8) for _ in range(rng.randint(0, 32)))
        data = rng.choice(prefixes) + payload
        try:
            text = decode_text(data, max_bytes=rng.choice([16, 64, 1024]))
        except ParseError:
            continue
        assert isinstance(text, str)
        text.encode("utf-8", "surrogatepass")


# ------------------------------------------------------------------ JSON

_VALID_DOCUMENT = to_json(random_items(random.Random(7), 4)).encode("utf-8")
_VALID_V1 = json.dumps(
    {
        "version": 1,
        "items": [
            {"id": "v1", "title": "Legacy", "address": "0x401000", "function": 4198144, "state": "open",
             "priority": 3, "assignee": "a", "tags": "x,y", "note": "n", "timestamp": 1_700_000_000},
            {"id": "v2", "title": "Second", "state": "closed"},
        ],
    }
).encode("utf-8")


def _check_document_result(result) -> None:
    ids = [item.id for item in result.items]
    assert len(ids) == len(set(ids))
    assert all(isinstance(item, WorkItem) for item in result.items)
    # Whatever was accepted must survive a round trip unchanged.
    assert decode_document(encode_document(result.items)).items == result.items


@pytest.mark.parametrize("strict", [True, False])
def test_fuzz_decode_document_mutations(strict):
    rng = random.Random(SEED)
    accepted = 0
    for _ in range(ITERATIONS):
        data = _mutated(rng, rng.choice([_VALID_DOCUMENT, _VALID_V1]))
        try:
            result = decode_document(data, strict=strict)
        except ParseError:
            continue
        accepted += 1
        _check_document_result(result)
    assert accepted > 0


@pytest.mark.parametrize("strict", [True, False])
def test_fuzz_decode_document_structures(strict):
    rng = random.Random(SEED)
    for _ in range(ITERATIONS):
        document = {
            rng.choice(["format", "schema", "version", "items", "extra"]): _random_json_value(rng)
            for _ in range(rng.randint(0, 5))
        }
        if rng.random() < 0.7:
            document["items"] = [_random_json_value(rng) for _ in range(rng.randint(0, 5))]
        if rng.random() < 0.6:
            document.pop("version", None)
            document.update({"format": "work-list", "schema": 2})
        elif rng.random() < 0.5:
            document.pop("schema", None)
            document.pop("format", None)
            document["version"] = 1
        text = json.dumps(document)
        try:
            parsed = parse_json(text)
        except ParseError:
            continue  # a JSON-level limit, e.g. an integer with more than 24 digits
        try:
            result = load_document_object(parsed, strict=strict)
        except ParseError:
            with pytest.raises(ParseError):
                decode_document(text, strict=strict)
            with pytest.raises(ParseError):
                migrate_document(parsed, strict=strict)  # the same document rules apply
            continue
        _check_document_result(result)
        assert decode_document(text, strict=strict) == result
        migrated = migrate_document(parsed, strict=strict)
        assert migrated["schema"] == 2 and [entry["id"] for entry in migrated["items"]] == [item.id for item in result.items]


def test_fuzz_parse_json_random_text():
    rng = random.Random(SEED)
    alphabet = '{}[]",:0123456789-+.eE truefalsnul\\u"' + "\x00\u202e\U0001f4dd"
    for _ in range(ITERATIONS):
        text = random_text(rng, 0, 40, alphabet)
        try:
            parse_json(text)
        except ParseError:
            pass


def test_fuzz_parse_json_nesting():
    rng = random.Random(SEED)
    for _ in range(ITERATIONS):
        depth = rng.randint(0, 80)
        opener = "".join(rng.choice(["[", '{"k":']) for _ in range(depth))
        text = opener + rng.choice(["1", "", '"x"', "[]"]) + "]" * rng.randint(0, depth)
        try:
            parse_json(text)
        except ParseError:
            pass


def test_fuzz_from_dict_and_v1_upgrade():
    rng = random.Random(SEED)
    for _ in range(ITERATIONS):
        entry = _random_json_value(rng)
        if isinstance(entry, dict) and rng.random() < 0.5:
            entry.setdefault("id", rng.choice(["a1", "", "bad id", 5]))
            entry.setdefault("title", rng.choice(["T", "", None, "x" * 300]))
        try:
            item = WorkItem.from_dict(entry, strict=rng.random() < 0.5)
            assert WorkItem.from_dict(item.to_dict()) == item
        except ParseError:
            pass
        try:
            upgraded = upgrade_item_v1(entry, strict=rng.random() < 0.5)
            assert isinstance(upgraded, dict)
        except ParseError:
            pass


# ------------------------------------------------------------------- CSV

_VALID_CSV = to_csv(random_items(random.Random(11), 4)).encode("utf-8")


def test_fuzz_csv_records():
    rng = random.Random(SEED)
    alphabet = 'ab,"\r\n \'=x'
    for _ in range(ITERATIONS):
        text = random_text(rng, 0, 30, alphabet)
        try:
            records = parse_csv_records(text, max_fields=8, max_field_length=12, max_records=10)
        except ParseError:
            continue
        assert all(isinstance(record, list) and record for record in records)
        assert all(len(record) <= 8 and all(len(field) <= 12 for field in record) for record in records)


@pytest.mark.parametrize("strict", [True, False])
def test_fuzz_load_csv_mutations(strict):
    rng = random.Random(SEED)
    accepted = 0
    for _ in range(ITERATIONS):
        data = _mutated(rng, _VALID_CSV)
        try:
            result = load_csv(data, strict=strict, id_factory=Ids() if rng.random() < 0.5 else None)
        except ParseError:
            continue
        accepted += 1
        ids = [item.id for item in result.items]
        assert len(ids) == len(set(ids))
        assert from_csv(to_csv(result.items)) == result.items
    assert accepted > 0


# --------------------------------------------------- stored indexes, queries


def test_fuzz_export_index():
    rng = random.Random(SEED)
    entries = [ExportEntry("a" * 32, "2026-01-01T00:00:00Z", 3, "merge"), ExportEntry("b" * 32, "", 0, "export")]
    accepted = 0
    for mutated in json_mutations(rng, encode_export_index(entries), ITERATIONS):
        try:
            result = decode_export_index(mutated)
        except ParseError:
            continue
        accepted += 1
        assert len(result) <= MAX_SNAPSHOTS and all(isinstance(entry, ExportEntry) for entry in result)
        assert decode_export_index(encode_export_index(result)) == result
    assert accepted > 0


_ITEM_VALUE = encode_item(random_items(random.Random(13), 1)[0], 0x400000)
_INDEX_VALUE = encode_index(["a1", "b2", "c" * 32, "d-4"])
_BACKUP_INDEX = encode_backup_index(
    [BackupInfo("a" * 32, "2026-01-01T00:00:00Z", "before merging theirs.json"), BackupInfo("b" * 32, "", "")]
)


@pytest.mark.parametrize("as_bytes", [False, True], ids=["text", "bytes"])
def test_fuzz_decode_item(as_bytes):
    """Stored item values (written by any copy, merged by collaboration) only raise ParseError."""
    rng = random.Random(SEED)
    accepted = 0
    for mutated in json_mutations(rng, _ITEM_VALUE, ITERATIONS):
        raw = mutated.encode("utf-8", "surrogatepass") if as_bytes else mutated
        expected = rng.choice([None, "x", None])
        try:
            stored = decode_item(raw, expected)
        except ParseError:
            continue
        accepted += 1
        assert isinstance(stored, StoredItem) and isinstance(stored.item, WorkItem)
        assert expected is None or stored.item.id == expected
        assert decode_item(encode_item(stored.item, stored.image_base)) == stored  # what is accepted survives
    assert accepted > 0


def test_fuzz_decode_item_structures():
    rng = random.Random(SEED)
    for _ in range(ITERATIONS):
        document = {rng.choice(["format", "schema", "image_base", "item", "extra"]): _random_json_value(rng) for _ in range(rng.randint(0, 5))}
        if rng.random() < 0.7:
            document.update({"format": "work-list-item", "schema": 2})
        if rng.random() < 0.6:
            document["item"] = _random_json_value(rng)
        try:
            stored = decode_item(json.dumps(document))
        except ParseError:
            continue
        assert decode_item(encode_item(stored.item, stored.image_base)) == stored


@pytest.mark.parametrize("as_bytes", [False, True], ids=["text", "bytes"])
def test_fuzz_decode_index(as_bytes):
    rng = random.Random(SEED)
    accepted = 0
    for mutated in json_mutations(rng, _INDEX_VALUE, ITERATIONS):
        raw = mutated.encode("utf-8", "surrogatepass") if as_bytes else mutated
        try:
            ids = decode_index(raw)
            dropped = ids.dropped
        except ParseError:
            with pytest.raises(ParseError):
                decode_index(raw)
            continue
        accepted += 1
        assert decode_index(raw) == ids and dropped >= 0
        assert len(ids) == len(set(ids)) <= MAX_ITEMS and all(isinstance(item_id, str) for item_id in ids)
        assert decode_index(encode_index(ids)) == ids
    assert accepted > 0


def test_fuzz_decode_index_structures():
    rng = random.Random(SEED)
    for _ in range(ITERATIONS):
        entries = [rng.choice(["a1", "a1", "", "bad id", 5, None, "x" * 300, "b2", ["a1"]]) for _ in range(rng.randint(0, 8))]
        document = {"format": "work-list-index", "schema": rng.choice([2, 2, 1, 3, "2"]), "ids": entries}
        try:
            ids = decode_index(json.dumps(document))
            dropped = ids.dropped
        except ParseError:
            continue
        assert len(ids) + dropped == len(entries)  # every entry is either used or counted


@pytest.mark.parametrize("as_bytes", [False, True], ids=["text", "bytes"])
def test_fuzz_decode_backup_index(as_bytes):
    rng = random.Random(SEED)
    accepted = 0
    for mutated in json_mutations(rng, _BACKUP_INDEX, ITERATIONS):
        raw = mutated.encode("utf-8", "surrogatepass") if as_bytes else mutated
        try:
            entries = decode_backup_index(raw)
        except ParseError:
            continue
        accepted += 1
        assert len(entries) <= MAX_BACKUP_ENTRIES and all(isinstance(entry, BackupInfo) for entry in entries)
        assert len({entry.digest for entry in entries}) == len(entries)
        assert decode_backup_index(encode_backup_index(entries)) == entries
    assert accepted > 0


_QUERY_TOKENS = [
    "status:open", "prio:high+", "owner:-", 'label:"x"', "fn:", "\\", '"', ",", "+", "-", "a", "owner:", "status:",
    "label:", "tag:y", "status:done,todo", 'owner:"none"', "owner:none", "priority:low,critical", 'fn:"a b"', ":",
]


def test_fuzz_query():
    """Search text never raises anything but ValidationError; the Filter fields survive build_query."""
    rng = random.Random(SEED)
    accepted = 0
    for _ in range(ITERATIONS):
        text = ""
        for _ in range(rng.randint(0, 6)):
            part = rng.choice(_QUERY_TOKENS) if rng.random() < 0.7 else random_text(rng, 1, 4, 'ab:"\\ ,+-\xe9')
            text += rng.choice([" ", " ", ""]) + part
        try:
            criteria = parse_query(text)
        except ValidationError:
            continue
        accepted += 1
        query = build_query(
            status=",".join(sorted(member.value for member in criteria.status or ())),
            priority=",".join(sorted(member.value for member in criteria.priority or ())),
            owner=criteria.owner,
            labels=sorted(criteria.label or ()),
            function=criteria.function or "",
        )
        rebuilt = parse_query(query)
        fields = ("status", "priority", "owner", "label", "function")
        assert [getattr(rebuilt, name) for name in fields] == [getattr(criteria, name) for name in fields], (text, query)
    assert accepted > 0


# ------------------------------------------------------------ validators


@pytest.mark.parametrize(
    "parser",
    [normalize_timestamp, parse_address, parse_labels, Status.parse, Priority.parse],
    ids=["timestamp", "address", "labels", "status", "priority"],
)
def test_fuzz_validators(parser):
    rng = random.Random(SEED)
    alphabet = "0123456789-:+TZtz .,_`xXabcdefABCDEF;' \u0660\uff11\t\n" + "todoneinprgsswfxlwmhc"
    for _ in range(ITERATIONS):
        value = random_text(rng, 0, 30, alphabet)
        try:
            result = parser(value)
        except ValidationError:
            continue
        assert parser(value) == result  # deterministic
        if parser is normalize_timestamp and result:
            assert normalize_timestamp(result) == result and len(result) == 20


# ------------------------------------------------------------ round trips


def test_fuzz_round_trips():
    rng = random.Random(SEED)
    for _ in range(ITERATIONS):
        items = random_items(rng, rng.randint(0, 6))
        assert from_json(to_json(items)) == items
        assert decode_document(encode_document(items)).items == items
        assert decode_document(encode_document(items, ensure_ascii=False).encode("utf-8")).items == items
        guard = rng.random() < 0.5
        assert from_csv(to_csv(items, formula_guard=guard), formula_guard=guard) == items
        markdown = to_markdown(items, link_addresses=guard)
        table = markdown.split("\n## Notes\n")[0]  # notes may contain anything
        assert sum(1 for line in table.split("\n") if line.startswith("| `")) == len(items)
        assert to_text(items).count("\n") == len(items) + 1


def test_fuzz_item_construction_is_idempotent():
    rng = random.Random(SEED)
    for _ in range(ITERATIONS):
        item = random_item(rng)
        assert replace(item) == item
        assert WorkItem(**{name: getattr(item, name) for name in item.to_dict()}) == item


# ------------------------------------------------------------------ merge


def _content(items):
    return {item.id: item.content_key() for item in items}


def test_fuzz_merge_properties():
    rng = random.Random(SEED)
    kinds = set()
    for _ in range(ITERATIONS):
        base = random_items(rng, rng.randint(0, 6))
        local = [mutate(rng, item) if rng.random() < 0.3 else item for item in base if rng.random() < 0.85]
        remote = [mutate(rng, item) if rng.random() < 0.3 else item for item in base if rng.random() < 0.85]
        if rng.random() < 0.3:
            local.append(random_item(rng, "n-local"))
        if rng.random() < 0.3:
            remote.append(random_item(rng, "n-remote"))
        if rng.random() < 0.2:
            shared = random_item(rng, "n-shared")
            local.append(shared)
            remote.append(mutate(rng, shared) if rng.random() < 0.5 else shared)
        rng.shuffle(remote)

        result = three_way_merge(base, local, remote)
        flipped = three_way_merge(base, remote, local, prefer=Side.REMOTE)
        merged_ids = [item.id for item in result.merged]
        assert len(merged_ids) == len(set(merged_ids))
        assert set(merged_ids) <= {item.id for item in local} | {item.id for item in remote}
        # Swapping sides and the preference gives the same content.
        assert _content(result.merged) == _content(flipped.merged)
        assert sorted(c.item_id for c in result.conflicts) == sorted(c.item_id for c in flipped.conflicts)
        # Merging with an unchanged side yields the other side, without conflicts.
        for unchanged_local in (three_way_merge(base, base, remote),):
            assert unchanged_local.clean and _content(unchanged_local.merged) == _content(remote)
        unchanged_remote = three_way_merge(base, local, base)
        assert unchanged_remote.clean and _content(unchanged_remote.merged) == _content(local)
        same = three_way_merge(base, local, local)
        assert same.clean and same.merged == local
        # Conflict-free merges are the same whichever side is preferred.
        if result.clean:
            assert three_way_merge(base, local, remote, prefer="remote") == result
        # Bookkeeping relative to the local list.
        local_ids = {item.id for item in local}
        assert set(result.added) == set(merged_ids) - local_ids
        assert set(result.removed) == local_ids - set(merged_ids)
        for item in result.merged:
            assert WorkItem.from_dict(item.to_dict()) == item
        kinds.update(conflict.kind for conflict in result.conflicts)
    assert kinds == set(ConflictKind)  # the generator reaches every conflict kind
    assert conflicts_to_markdown(result.conflicts)


# ------------------------------------------------------------------ store


def test_fuzz_store_operations_against_a_model():
    rng = random.Random(SEED)
    store = WorkListStore(clock=Clock(), id_factory=Ids(), max_items=40)
    model: dict[str, WorkItem] = {}
    for step in range(ITERATIONS):
        operation = rng.choice(["create", "create", "update", "delete", "upsert", "add_new", "bad"])
        try:
            if operation == "create":
                item = store.create(
                    rng.choice(["Task", "  padded  ", "x" * 10]),
                    addr=rng.choice([None, 0x401000, 0x402000]),
                    status=rng.choice(list(Status)),
                    labels=[random_label(rng) for _ in range(rng.randint(0, 3))],
                )
                model[item.id] = item
            elif operation == "update" and model:
                target = rng.choice(list(model))
                before = model[target]
                after = store.update(target, **rng.choice([{"title": "Renamed"}, {"status": "done"}, {"labels": []}, {}]))
                assert after.created == before.created and after.updated >= before.updated
                model[target] = after
            elif operation == "delete" and model:
                target = rng.choice(list(model))
                assert store.delete(target) == model.pop(target)
            elif operation == "upsert" and model:
                target = rng.choice(list(model))
                model[target] = store.upsert(replace(model[target], notes=f"step {step}"))
            elif operation == "add_new":
                extra = random_item(rng, f"ext{step % 7}")
                summary = store.add_new([extra])
                if summary.added:
                    model[extra.id] = extra
            else:
                store.update("missing", title="x")
        except (ValidationError, ParseError):
            pass
        except Exception as exc:  # only the documented error types may escape
            from work_list.core.errors import WorkListError

            assert isinstance(exc, WorkListError), exc
        assert store.items() == list(model.values())
        assert len(store) <= 40
    assert WorkListStore.load(store.dump())[0].items() == store.items()


def _reference_filter(items, status, priority, owner, label, words):
    result = []
    for item in items:
        if status and item.status not in status:
            continue
        if priority and item.priority not in priority:
            continue
        if owner is not None and item.owner.lower() != owner.strip().lower():
            continue
        if label and not all(any(have.lower() == want.strip().lower() for have in item.labels) for want in label):
            continue
        haystack = " ".join(
            [item.id, item.title, item.owner, item.notes, *item.labels]
            + [item.status.value, item.status.label, item.priority.value, item.priority.label]
            + [f"{item.addr:#x}" if item.addr is not None else "", f"{item.func_addr:#x}" if item.func_addr is not None else ""]
        ).lower()
        if words and not all(word.lower() in haystack for word in words.split()):
            continue
        result.append(item)
    return result


def test_fuzz_filter_against_a_reference():
    rng = random.Random(SEED)
    items = [replace(item, owner=rng.choice(["", "alice", "bob"])) for item in random_items(rng, 30)]
    for _ in range(ITERATIONS):
        status = rng.sample(list(Status), rng.randint(0, 2))
        priority = rng.sample(list(Priority), rng.randint(0, 2))
        owner = rng.choice([None, "", "alice", " BOB "])
        label = rng.sample(sorted({lbl for item in items for lbl in item.labels}) + ["absent"], rng.randint(0, 1))
        words = rng.choice([None, "", "a", "0x4", "alice", "e x", "\xe9"])
        criteria = Filter(status=status, priority=priority, owner=owner, label=label, search_text=words)
        expected = _reference_filter(items, status, priority, owner, label, words or "")
        assert criteria.apply(items) == expected


def test_fuzz_sort_is_a_deterministic_permutation():
    rng = random.Random(SEED)
    items = random_items(rng, 25)
    for _ in range(ITERATIONS):
        keys = [rng.choice(["", "-"]) + rng.choice(SORT_KEYS) for _ in range(rng.randint(1, 3))]
        order = Sort(keys, reverse=rng.random() < 0.5)
        shuffled = list(items)
        rng.shuffle(shuffled)
        result = order.apply(shuffled)
        assert sorted(item.id for item in result) == sorted(item.id for item in items)
        assert result == order.apply(items)  # independent of the input order
