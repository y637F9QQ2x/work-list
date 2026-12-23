"""The per-item storage layout, collaboration merges, migration and backup descriptions."""

from __future__ import annotations

import copy
import json

import pytest

import binaryninja as bn
from _support import Clock, Ids, make_item
from work_list import bn_adapter as adapter
from work_list.core.layout import encode_index, encode_item
from work_list.core.store import WorkListStore, encode_document

ITEM = adapter.ITEM_METADATA_PREFIX


def _store(*items):
    return WorkListStore(items, clock=Clock(), id_factory=Ids())


def _writes_since(view, count):
    return view.metadata_writes[count:]


def _ids(view):
    return adapter.load_store(view)[0].ids()


class TestOneValuePerItem:
    def test_a_change_rewrites_one_item(self, view):
        store = _store(*[make_item(f"i{n}", f"Item {n}") for n in range(50)])
        adapter.save_store(view, store)
        before = len(view.metadata_writes)
        store.update("i7", title="Edited")
        adapter.save_store(view, store)
        assert _writes_since(view, before) == [ITEM + "i7", adapter.REVISION_METADATA_KEY]
        assert adapter.load_store(view)[0].get("i7").title == "Edited"

    def test_adding_and_deleting(self, view):
        store = _store(make_item("a"), make_item("b"))
        adapter.save_store(view, store)
        before = len(view.metadata_writes)
        store.delete("a")
        store.create("New", item_id="n")
        adapter.save_store(view, store)
        assert _writes_since(view, before) == [ITEM + "n", adapter.INDEX_METADATA_KEY, adapter.REVISION_METADATA_KEY]
        assert ITEM + "a" not in view.metadata_store and _ids(view) == ["b", "n"]

    def test_a_save_without_changes_writes_nothing(self, view):
        store = _store(make_item("a"))
        adapter.save_store(view, store)
        token = adapter.revision_token(view)
        before = len(view.metadata_writes)
        adapter.save_store(view, store)
        assert len(view.metadata_writes) == before and adapter.revision_token(view) == token
        empty = bn.FakeBinaryView(b"")
        adapter.save_store(empty, _store())  # an empty list still gets an index and a token
        assert json.loads(empty.metadata_store[adapter.INDEX_METADATA_KEY])["ids"] == []
        assert adapter.revision_token(empty) is not None

    def test_order_is_kept(self, view):
        adapter.save_store(view, _store(make_item("c"), make_item("a"), make_item("b")))
        assert _ids(view) == ["c", "a", "b"]


class TestCollaboration:
    """Binary Ninja merges collaboration snapshots key by key; edits of different items combine."""

    @staticmethod
    def _merge(base, mine, theirs):
        """A key-by-key merge: a key changed on one side takes that side; on both sides, theirs wins."""
        merged = {}
        for key in set(base) | set(mine) | set(theirs):
            values = [side.get(key, None) for side in (base, mine, theirs)]
            original, local, remote = values
            if local == remote:
                result = local
            elif local == original:
                result = remote
            elif remote == original:
                result = local
            else:
                result = remote  # a real conflict on this key: one side wins
            if result is not None:
                merged[key] = result
        return merged

    def test_two_analysts_add_and_edit_different_items(self, view):
        adapter.save_store(view, _store(make_item("shared", "Shared"), make_item("edited", "Edit me")))
        base = copy.deepcopy(view.metadata_store)
        other = bn.FakeBinaryView(b"", file=bn.FakeFileMetadata("b.bndb"), start=0x400000)
        other.metadata_store = copy.deepcopy(base)
        mine = adapter.load_store(view)[0]
        mine.create("Added by A", item_id="from_a")
        adapter.save_store(view, mine)
        theirs = adapter.load_store(other)[0]
        theirs.create("Added by B", item_id="from_b")
        theirs.update("edited", title="Edited by B")
        theirs.delete("shared")
        adapter.save_store(other, theirs)
        view.metadata_store = self._merge(base, view.metadata_store, other.metadata_store)
        merged, report = adapter.load_store(view)
        # The index conflicted (B's won), but A's item is still there: the item values decide.
        assert sorted(merged.ids()) == ["edited", "from_a", "from_b"]
        assert merged.ids()[-1] == "from_a" and merged.get("edited").title == "Edited by B"
        assert report.problem is None
        adapter.save_store(view, merged)  # the next save repairs the index
        assert json.loads(view.metadata_store[adapter.INDEX_METADATA_KEY])["ids"] == merged.ids()

    def test_values_are_found_without_key_enumeration(self, view, monkeypatch):
        adapter.save_store(view, _store(make_item("a"), make_item("b")))
        view.handle = None  # no native key listing either
        monkeypatch.setattr(bn.FakeBinaryView, "metadata", property(lambda self: (_ for _ in ()).throw(RuntimeError("x"))))
        assert _ids(view) == ["a", "b"]  # the index names them
        monkeypatch.setattr(bn.FakeBinaryView, "metadata", property(lambda self: None))
        assert _ids(view) == ["a", "b"]
        view.store_metadata(adapter.INDEX_METADATA_KEY, "garbage")
        assert _ids(view) == []  # nothing names the items any more
        view.store_metadata(adapter.INDEX_METADATA_KEY, encode_index(["a", "missing"]))
        assert _ids(view) == ["a"]

    def test_dropped_index_entries_are_logged_once_per_value(self, view):
        adapter.save_store(view, _store(make_item("a"), make_item("b")))
        assert not bn.log.find("warn", "item index")  # a clean index says nothing
        bad = json.dumps({"format": "work-list-index", "schema": 2, "ids": ["b", "b", "bad id", 5, "a"]})
        view.store_metadata(adapter.INDEX_METADATA_KEY, bad)
        assert _ids(view) == ["b", "a"]  # the items are all kept, in the order the index gives
        (warning,) = bn.log.find("warn", "item index")
        assert "has 3 entries that cannot be used" in warning and "no item is lost" in warning
        assert _ids(view) == ["b", "a"]
        assert len(bn.log.find("warn", "item index")) == 1  # the unchanged value is not reported again
        view.store_metadata(adapter.INDEX_METADATA_KEY, json.dumps({"format": "work-list-index", "schema": 2, "ids": ["a", "a", "b"]}))
        assert _ids(view) == ["a", "b"]
        assert "has 1 entry that cannot be used" in bn.log.find("warn", "item index")[-1]

    def test_a_save_rewrites_a_dirty_index(self, view):
        adapter.save_store(view, _store(make_item("a"), make_item("b")))
        bad = json.dumps({"format": "work-list-index", "schema": 2, "ids": ["b", "b", "bad id", 5, "a"]})
        view.store_metadata(adapter.INDEX_METADATA_KEY, bad)
        store, _ = adapter.load_store(view)
        assert store.ids() == ["b", "a"] and len(bn.log.find("warn", "item index")) == 1
        adapter.save_store(view, store)  # nothing changed but the index, which is dirty
        assert json.loads(view.metadata_store[adapter.INDEX_METADATA_KEY])["ids"] == ["b", "a"]
        for cache in ("_SNAPSHOTS", "_DECODED", "_INDEXES"):
            getattr(adapter, cache).clear()  # a new session
        assert adapter.load_store(view)[0].ids() == ["b", "a"]
        assert len(bn.log.find("warn", "item index")) == 1  # the clean index is not reported again
        adapter.save_store(view, adapter.load_store(view)[0])
        assert len(bn.log.find("warn", "item index")) == 1

    def test_index_ids_carry_the_dropped_count(self, view):
        bad = json.dumps({"format": "work-list-index", "schema": 2, "ids": ["b", "b", "bad id", 5, "a"]})
        first = adapter._index_ids(view, bad)
        again = adapter._index_ids(view, bad)  # from the session cache
        assert first == again == ["b", "a"] and first.dropped == again.dropped == 3
        first.append("x")  # the caller's copy, not the cached list
        assert adapter._index_ids(view, bad) == ["b", "a"]
        assert adapter._index_ids(view, encode_index(["a"])).dropped == 0


class TestKeyListing:
    """Loads and saves list the metadata keys without converting the other values."""

    @staticmethod
    def _crowded(view):
        """A list of three items with a lost index entry, next to backups, exports and foreign data."""
        adapter.save_store(view, _store(make_item("a"), make_item("b"), make_item("c")))
        view.store_metadata(adapter.INDEX_METADATA_KEY, encode_index(["a", "b"]))  # "c" lost (a merge)
        big = "x" * 100_000
        for key in adapter.BACKUP_KEYS:
            view.store_metadata(key, big + key)
        view.store_metadata(adapter.EXPORT_METADATA_PREFIX + "r1", big)
        view.store_metadata("other.plugin.blob", big)
        view.metadata_queries.clear()
        view.full_metadata_reads = view.key_listings = 0

    def test_load_and_save_read_only_the_work_list_values(self, view):
        self._crowded(view)
        store, report = adapter.load_store(view)
        assert store.ids() == ["a", "b", "c"] and report.problem is None
        store.update("b", title="Edited")
        adapter.save_store(view, store)
        assert adapter.load_store(view)[0].get("b").title == "Edited"
        assert view.full_metadata_reads == 0 and view.key_listings == 3
        read = set(view.metadata_queries)
        assert {ITEM + "a", ITEM + "b", ITEM + "c", adapter.INDEX_METADATA_KEY} <= read
        assert not read & set(adapter.BACKUP_KEYS)
        assert adapter.EXPORT_METADATA_PREFIX + "r1" not in read and "other.plugin.blob" not in read

    def test_a_value_removed_while_listing_is_skipped(self, view, monkeypatch):
        self._crowded(view)
        listed = list(view.metadata_store) + [ITEM + "gone"]
        monkeypatch.setattr(adapter, "_metadata_keys", lambda bv: listed)
        assert _ids(view) == ["a", "b", "c"]

    @pytest.mark.parametrize("breakage", ["no handle", "raising handle", "no store", "not a dict", "no module", "raises"])
    def test_without_a_native_listing_every_value_is_read(self, view, monkeypatch, breakage):
        import sys

        from binaryninja import _binaryninjacore as core
        from binaryninja import metadata

        self._crowded(view)
        if breakage == "no handle":
            view.handle = None
        elif breakage == "raising handle":
            monkeypatch.setattr(bn.FakeBinaryView, "handle", property(lambda self: (_ for _ in ()).throw(RuntimeError("x"))), raising=False)
            del view.__dict__["handle"]
        elif breakage == "no store":
            monkeypatch.setattr(core, "BNBinaryViewGetMetadata", lambda handle: None)
        elif breakage == "not a dict":
            monkeypatch.setattr(core, "BNBinaryViewGetMetadata", lambda handle: core.FakeMetadataHandle(["a"]))
        elif breakage == "no module":
            monkeypatch.setitem(sys.modules, "binaryninja.metadata", None)
        else:
            monkeypatch.setattr(metadata.Metadata, "__iter__", lambda self: (_ for _ in ()).throw(RuntimeError("x")))
        assert _ids(view) == ["a", "b", "c"]  # the lost entry is still found
        assert view.full_metadata_reads == 1


class TestUnreadableValues:
    def test_unreadable_items_stay_where_they_are(self, view):
        adapter.save_store(view, _store(make_item("ok", "Fine"), make_item("bad", "Bad")))
        view.store_metadata(ITEM + "bad", "{broken")
        view.store_metadata(ITEM + "future", json.dumps({"format": "work-list-item", "schema": 3, "item": {}}))
        store, report = adapter.load_store(view)
        assert store.ids() == ["ok"] and report.result.skipped == 2 and report.first and report.backed_up
        assert report.kept_in_place and "They are kept unchanged in the database" in report.problem
        assert bn.log.find("warn", "2 stored work items cannot be read (1 written by a newer Work List)")
        assert bn.log.find("warn", "stored work item 'bad' skipped: invalid JSON")
        ((_, backup, info),) = adapter.describe_backups(view)
        assert info.origin == adapter.ORIGIN_UNREADABLE and info.saved.endswith("Z")
        assert adapter.read_stored(view, backup).skipped == 2  # the backup keeps their data
        assert "{broken" in backup
        count = len(bn.log.messages)
        _, again = adapter.load_store(view)
        assert not again.first and len(bn.log.messages) == count  # reported once
        store.delete("ok")
        store.create("Other", item_id="other")
        adapter.save_store(view, store)
        assert view.metadata_store[ITEM + "bad"] == "{broken" and ITEM + "future" in view.metadata_store
        assert len(adapter.list_backups(view)) == 1  # the same unreadable values: no second backup
        _, after = adapter.load_store(view)
        assert not after.first

    def test_unreadable_index(self, view):
        adapter.save_store(view, _store(make_item("b", created="2026-02-01T00:00:00Z"), make_item("a")))
        view.store_metadata(adapter.INDEX_METADATA_KEY, "not an index")
        store, report = adapter.load_store(view)
        assert store.ids() == ["a", "b"]  # oldest first
        assert bn.log.find("warn", "the stored item order cannot be read")
        assert report.result.skipped == 0 and report.problem is None
        adapter.save_store(view, store)
        assert json.loads(view.metadata_store[adapter.INDEX_METADATA_KEY])["ids"] == ["a", "b"]

    def test_index_of_a_newer_version(self, view):
        adapter.save_store(view, _store(make_item("a")))
        newer = json.dumps({"format": "work-list-index", "schema": 3, "ids": ["a"]})
        view.store_metadata(adapter.INDEX_METADATA_KEY, newer)
        view.store_metadata(adapter.REVISION_METADATA_KEY, "written by the newer version")
        with pytest.raises(adapter.AdapterError, match="newer version of Work List"):
            adapter.save_store(view, _store(make_item("mine")))  # refused even before a load
        store, report = adapter.load_store(view)
        assert len(store) == 0 and report.read_only and report.problem is None
        assert bn.log.find("error", "it is left unchanged")
        with pytest.raises(adapter.AdapterError):
            adapter.save_store(view, _store(make_item("mine")))
        assert view.metadata_store[adapter.INDEX_METADATA_KEY] == newer and adapter.peek(view) is None
        assert adapter.list_backups(view) == []  # nothing is replaced, so nothing is backed up

    def test_unreadable_values_that_cannot_be_backed_up(self, view, monkeypatch):
        view.store_metadata(ITEM + "bad", "{broken")
        monkeypatch.setattr(adapter, "backup_document", lambda *a: (_ for _ in ()).throw(adapter.WorkListError("too big")))
        _, report = adapter.load_store(view)
        assert not report.backed_up and bn.log.find("error", "could not back up the stored work items")


class TestMigration:
    def test_a_document_is_converted_with_the_next_change(self, view):
        document = encode_document([make_item("a", addr=0x400110), make_item("b")], image_base=0x400000)
        view.store_metadata(adapter.METADATA_KEY, document)
        store, _ = adapter.load_store(view)
        assert store.ids() == ["a", "b"] and adapter.METADATA_KEY in view.metadata_store  # reading changes nothing
        store.update("b", title="changed")
        adapter.save_store(view, store)
        assert adapter.METADATA_KEY not in view.metadata_store
        assert {key for key in view.metadata_store if key.startswith(ITEM)} == {ITEM + "a", ITEM + "b"}
        ((_, backup, info),) = adapter.describe_backups(view)
        assert backup == document and info.origin == adapter.ORIGIN_UPGRADE
        again, _ = adapter.load_store(view)
        assert again.ids() == ["a", "b"] and again.get("a").addr == 0x400110

    def test_a_document_of_a_newer_version_is_never_converted(self, view):
        newer = json.dumps({"format": "work-list", "schema": 4, "items": []})
        view.store_metadata(adapter.METADATA_KEY, newer)
        with pytest.raises(adapter.AdapterError, match="newer version"):
            adapter.save_store(view, _store(make_item("mine")))  # even without a load first
        assert view.metadata_store[adapter.METADATA_KEY] == newer and ITEM + "mine" not in view.metadata_store

    def test_an_unreadable_document_is_backed_up_when_converted(self, view):
        view.store_metadata(adapter.METADATA_KEY, "{garbage")
        adapter.save_store(view, _store(make_item("new")))  # without a load first
        assert adapter.METADATA_KEY not in view.metadata_store and _ids(view) == ["new"]
        ((_, backup, info),) = adapter.describe_backups(view)
        assert backup == "{garbage" and info.origin == adapter.ORIGIN_UPGRADE

    def test_a_document_next_to_the_items(self, view):
        adapter.save_store(view, _store(make_item("current")))
        older = encode_document([make_item("old_1.0")])
        view.store_metadata(adapter.METADATA_KEY, older)
        store, report = adapter.load_store(view)
        assert store.ids() == ["current"] and report.first
        assert bn.log.find("warn", "holds a list written by an older Work List version")
        ((_, backup, info),) = adapter.describe_backups(view)
        assert backup == older and info.origin == adapter.ORIGIN_OLDER_VERSION
        adapter.save_store(view, store)  # nothing else changed: the old document goes
        assert adapter.METADATA_KEY not in view.metadata_store

    def test_a_document_that_cannot_be_backed_up_stays(self, view, monkeypatch):
        view.store_metadata(adapter.METADATA_KEY, encode_document([make_item("a")]))
        store, _ = adapter.load_store(view)
        original = view.store_metadata

        def failing(key, value, *args, **kwargs):
            if key.startswith(adapter.BACKUP_METADATA_KEY):
                raise RuntimeError("disk full")
            original(key, value)

        monkeypatch.setattr(view, "store_metadata", failing)
        adapter.save_store(view, store)
        assert adapter.METADATA_KEY in view.metadata_store and ITEM + "a" in view.metadata_store
        assert bn.log.find("error", "could not be backed up, so it is left in place")


class TestBackupDescriptions:
    def test_backup_current_of_items(self, view):
        adapter.save_store(view, _store(make_item("a", addr=0x400110)))
        view.store_metadata(ITEM + "bad", "{x")
        assert adapter.backup_current(view, "before merging t.json") is True
        ((key, raw, info),) = adapter.describe_backups(view)
        decoded = adapter.read_stored(view, raw)
        assert [item.id for item in decoded.items] == ["a"] and decoded.skipped == 1
        assert info.origin == "before merging t.json" and key == adapter.BACKUP_METADATA_KEY
        assert adapter.backup_current(view, "again") is False  # the same list

    def test_values_a_backup_cannot_keep_exactly_are_reported(self, view):
        adapter.save_store(view, _store(make_item("a")))
        deep: object = "leaf"
        for _ in range(40):
            deep = [deep]
        view.store_metadata(ITEM + "deep", deep)
        view.store_metadata(ITEM + "bytes", b"\xff\xfe")  # kept exactly (as base64): not counted
        adapter.load_store(view)  # the first load backs up the unreadable values
        message = "1 stored work item value that cannot be read is not kept exactly in the backup"
        assert len(bn.log.find("warn", message)) == 1
        assert adapter.backup_current(view, "before merging t.json") is True
        assert len(bn.log.find("warn", message)) == 2
        assert view.metadata_store[ITEM + "deep"] == deep  # the stored value is left as it is

    def test_backup_current_failure(self, view, monkeypatch):
        adapter.save_store(view, _store(make_item("a")))
        monkeypatch.setattr(adapter, "backup_document", lambda *a: (_ for _ in ()).throw(adapter.WorkListError("big")))
        with pytest.raises(adapter.AdapterError, match=r"could not back up the stored work list \(big\); nothing was changed"):
            adapter.backup_current(view)
        assert bn.log.find("error", "could not back up") and adapter.list_backups(view) == []

    @pytest.mark.parametrize("layout", ["items", "document"])
    def test_backup_current_fails_when_the_backup_cannot_be_stored(self, view, monkeypatch, layout):
        if layout == "items":
            adapter.save_store(view, _store(make_item("a")))
        else:
            view.store_metadata(adapter.METADATA_KEY, encode_document([make_item("a")]))
        original = view.store_metadata

        def failing(key, value, *args, **kwargs):
            if key.startswith(adapter.BACKUP_METADATA_KEY):
                raise RuntimeError("disk full")
            original(key, value)

        monkeypatch.setattr(view, "store_metadata", failing)
        with pytest.raises(adapter.AdapterError, match="could not back up the stored work list"):
            adapter.backup_current(view)
        assert bn.log.find("error", "could not back up the stored work list: disk full")

    def test_a_list_too_large_for_an_escaped_backup_is_backed_up(self, view, monkeypatch):
        from work_list.core import layout as layout_module

        notes = "\u4e2d\u6587" * 150  # 300 characters, 1800 as \\u escapes
        adapter.save_store(view, _store(*[make_item(f"i{n}", notes=notes) for n in range(4)]))
        monkeypatch.setattr(layout_module, "MAX_INPUT_BYTES", 4000)  # below the escaped size, above the length
        assert adapter.backup_current(view, "before a change") is True
        ((_, backup),) = adapter.list_backups(view)
        assert len(backup) <= 4000 and not backup.isascii()
        assert [item.notes for item in adapter.read_stored(view, backup).items] == [notes] * 4

    def test_descriptions_follow_the_rotation(self, view):
        for number in range(10):
            view.store_metadata(adapter.METADATA_KEY, encode_document([make_item(f"n{number}")]))
            adapter.backup_current(view, f"reason {number}")
        described = adapter.describe_backups(view)
        assert [info.origin for _, _, info in described] == [f"reason {number}" for number in range(9, 1, -1)]
        index = json.loads(view.metadata_store[adapter.BACKUP_INFO_METADATA_KEY])
        assert len(index["entries"]) == adapter.MAX_BACKUPS  # descriptions of dropped backups are dropped

    def test_backups_without_a_description(self, view):
        view.store_metadata(adapter.BACKUP_METADATA_KEY, "made by an older version")
        assert adapter.describe_backups(view) == [(adapter.BACKUP_METADATA_KEY, "made by an older version", None)]
        view.store_metadata(adapter.BACKUP_INFO_METADATA_KEY, "garbage")
        assert adapter.describe_backups(view)[0][2] is None
        view.store_metadata(adapter.METADATA_KEY, "unreadable")
        adapter.load_store(view)  # a new backup next to the undescribed one; the broken index is replaced
        (newest, oldest) = adapter.describe_backups(view)
        assert newest[2].origin == adapter.ORIGIN_UNREADABLE and oldest[2] is None

    def test_a_failing_description_does_not_fail_the_backup(self, view, monkeypatch):
        original = view.store_metadata

        def failing(key, value, *args, **kwargs):
            if key == adapter.BACKUP_INFO_METADATA_KEY:
                raise RuntimeError("no room")
            original(key, value)

        monkeypatch.setattr(view, "store_metadata", failing)
        view.store_metadata(adapter.METADATA_KEY, "broken")
        _, report = adapter.load_store(view)
        assert report.backed_up and bn.log.find("warn", "could not record when the backup was made: no room")


class TestValuesBinaryNinjaCannotConvert:
    """query_metadata can raise more than KeyError (deep arrays, unknown types, bad text)."""

    @staticmethod
    def _failing(view, monkeypatch, failures):
        real = view.query_metadata

        def query(key):
            if key in failures:
                raise failures[key]
            return real(key)

        monkeypatch.setattr(view, "query_metadata", query)

    def test_one_bad_value_does_not_make_the_list_unusable(self, view, monkeypatch):
        adapter.save_store(view, _store(make_item("ok", "Fine"), make_item("deep", "Deep")))
        view.store_metadata(adapter.BACKUP_KEYS[0], "a backup")
        self._failing(
            view,
            monkeypatch,
            {ITEM + "deep": RecursionError("maximum recursion depth exceeded"), adapter.BACKUP_KEYS[0]: TypeError()},
        )
        unreadable = adapter._query(view, ITEM + "deep")
        assert isinstance(unreadable, adapter._Unreadable) and "RecursionError" in unreadable.reason
        assert unreadable == adapter._query(view, ITEM + "deep") and len({unreadable, adapter._query(view, ITEM + "deep")}) == 1
        store, report = adapter.load_store(view)  # does not raise
        assert store.ids() == ["ok"] and report.result.skipped == 1
        assert "1 stored work item cannot be read" in report.problem
        assert bn.log.find("warn", "stored work item 'deep' skipped")
        assert adapter.peek(view) is not None and [item.id for item in adapter.peek(view).items] == ["ok"]
        store.update("ok", title="Still fine")
        adapter.save_store(view, store)
        assert ITEM + "deep" in view.metadata_store  # left untouched
        assert adapter.load_store(view)[0].get("ok").title == "Still fine"
        assert adapter.backup_current(view, "before a change") is True  # the bad slot does not block backups
        assert adapter.BACKUP_KEYS[0] not in [key for key, _, _ in adapter.describe_backups(view)]

    def test_an_unreadable_old_document_is_never_taken_for_backed_up(self, view, monkeypatch):
        view.store_metadata(adapter.METADATA_KEY, encode_document([make_item("a")]))
        view.store_metadata(adapter.BACKUP_METADATA_KEY, "a backup")
        error = TypeError("unknown metadata type")
        self._failing(view, monkeypatch, {adapter.METADATA_KEY: error, adapter.BACKUP_METADATA_KEY: error})
        store, report = adapter.load_store(view)
        assert len(store) == 0 and "is a _Unreadable" in report.error
        with pytest.raises(adapter.AdapterError, match="could not back up"):
            adapter.backup_current(view)  # equal reasons, but an unreadable value is never a copy
        adapter.save_store(view, _store(make_item("new")))
        assert adapter.METADATA_KEY in view.metadata_store  # not removed: it could not be backed up
        assert bn.log.find("error", "could not be backed up, so it is left in place")

    def test_unreadable_lineage_values(self, view, monkeypatch):
        revision = adapter.record_export(view, [make_item("a")])
        key = adapter.EXPORT_METADATA_PREFIX + revision
        self._failing(view, monkeypatch, {adapter.EXPORTS_METADATA_KEY: TypeError(), key: UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")})
        assert adapter.merge_candidates(view) == []
        assert bn.log.find("warn", "the list of recorded exports cannot be read")
        monkeypatch.undo()
        self._failing(view, monkeypatch, {key: UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")})
        assert adapter.merge_candidates(view) == []  # the snapshot cannot be read
        assert adapter.record_export(view, [make_item("a")]) == revision  # so it is written again
        monkeypatch.undo()
        (snapshot,) = adapter.merge_candidates(view)
        assert snapshot.revision == revision

    def test_a_view_without_metadata_access_still_raises(self):
        with pytest.raises(AttributeError):
            adapter._query(object(), adapter.INDEX_METADATA_KEY)


class TestHostileValues:
    """A crafted database must not make every command parse the same bad value again."""

    @staticmethod
    def _count_decodes(monkeypatch):
        items: list[str] = []
        indexes: list[int] = []
        real_item, real_index = adapter.decode_item, adapter.decode_index
        monkeypatch.setattr(adapter, "decode_item", lambda raw, item_id=None: items.append(item_id) or real_item(raw, item_id))
        monkeypatch.setattr(adapter, "decode_index", lambda raw: indexes.append(1) or real_index(raw))
        return items, indexes

    def test_a_bad_value_is_decoded_once(self, view, monkeypatch):
        adapter.save_store(view, _store(make_item("a"), make_item("b")))
        view.store_metadata(ITEM + "evil", json.dumps({"format": "work-list-item", "schema": 2, "item": [[]] * 5000}))
        items, indexes = self._count_decodes(monkeypatch)
        store, report = adapter.load_store(view)
        assert store.ids() == ["a", "b"] and report.result.skipped == 1
        assert bn.log.find("warn", "stored work item 'evil' skipped: an item must be an object")
        store.update("a", title="Edited")
        adapter.save_store(view, store)
        again, report = adapter.load_store(view)
        assert again.ids() == ["a", "b"] and report.result.skipped == 1
        assert [item.id for item in adapter.peek(view).items] == ["a", "b"]
        adapter._SNAPSHOTS.clear()  # a peek that has to read the values again
        assert [item.id for item in adapter.peek(view).items] == ["a", "b"]
        assert items.count("evil") == 1  # never parsed again while it is unchanged
        assert items.count("a") == 2 and items.count("b") == 1  # "a" changed once
        assert len(indexes) == 1  # the unchanged index too
        view.store_metadata(ITEM + "evil", "{also broken")
        _, report = adapter.load_store(view)
        assert report.result.skipped == 1 and items.count("evil") == 2  # a new value is decoded

    def test_an_oversized_value_is_never_parsed(self, view, monkeypatch):
        from work_list.core import layout as layout_module

        adapter.save_store(view, _store(make_item("a")))
        big = json.dumps({"format": "work-list-item", "schema": 2, "item": {"id": "big", "title": "x" * layout_module.MAX_ITEM_VALUE_LENGTH}})
        view.store_metadata(ITEM + "big", big)
        handed: list[int] = []
        real = layout_module.parse_json
        monkeypatch.setattr(layout_module, "parse_json", lambda text: handed.append(len(text)) or real(text))
        store, report = adapter.load_store(view)
        assert store.ids() == ["a"] and report.result.skipped == 1 and report.backed_up
        assert bn.log.find("warn", "stored work item 'big' skipped: item value is")
        assert max(handed, default=0) <= layout_module.MAX_ITEM_VALUE_LENGTH
        ((_, backup),) = adapter.list_backups(view)
        assert big in json.loads(backup)["items"]  # kept verbatim in the backup

    def test_newer_values_stay_newer_on_the_cached_path(self, view, monkeypatch):
        adapter.save_store(view, _store(make_item("a")))
        view.store_metadata(ITEM + "future", json.dumps({"format": "work-list-item", "schema": 3, "item": {}}))
        items, _ = self._count_decodes(monkeypatch)
        layout = adapter._read_layout(view)
        for _ in range(3):
            assembled, _, _ = adapter._assembled(view, layout, adapter.view_base(view))
            assert assembled.newer == ("future",) and "newer than the supported schema" in assembled.unreadable["future"]
        assert items.count("future") == 1

    def test_a_newer_index_is_refused_on_every_save(self, view, monkeypatch):
        adapter.save_store(view, _store(make_item("a")))
        view.store_metadata(adapter.INDEX_METADATA_KEY, json.dumps({"format": "work-list-index", "schema": 3, "ids": ["a"]}))
        _, indexes = self._count_decodes(monkeypatch)
        for _ in range(3):
            with pytest.raises(adapter.AdapterError, match="newer version of Work List"):
                adapter.save_store(view, _store(make_item("mine")))
        _, report = adapter.load_store(view)
        assert report.read_only
        assert len(indexes) == 1 and ITEM + "mine" not in view.metadata_store

    def test_index_cache_is_bounded(self):
        newer = json.dumps({"format": "work-list-index", "schema": 3, "ids": []})
        for _ in range(adapter._CACHE_LIMIT + 5):
            bv = bn.FakeBinaryView(b"")
            bv.store_metadata(adapter.INDEX_METADATA_KEY, newer)
            assert adapter.load_store(bv)[1].read_only
        assert len(adapter._INDEXES) <= adapter._CACHE_LIMIT


class TestDecodeCache:
    def test_cache_is_bounded(self):
        for _ in range(adapter._CACHE_LIMIT + 5):
            bv = bn.FakeBinaryView(b"")
            adapter.save_store(bv, _store(make_item("a")))
            adapter.load_store(bv)
        assert len(adapter._DECODED) <= adapter._CACHE_LIMIT

    def test_values_stored_by_hand(self, view):
        view.store_metadata(ITEM + "x", encode_item(make_item("x", addr=0x10110), 0x10000))
        store, report = adapter.load_store(view)
        assert store.get("x").addr == 0x400110 and report.relocated_from == 0x10000
        assert bn.log.find("info", "the image base changed from 0x10000 to 0x400000")


class TestRemediationRegressions:
    def test_an_out_of_range_number_in_an_unreadable_value_does_not_break_loading(self, view):
        adapter.save_store(view, _store(make_item("ok", "Fine")))
        bad = '{"format":"work-list-item","schema":2,"item":{"id":"bad1","title":1e999}}'
        view.store_metadata(ITEM + "bad1", bad)
        store, report = adapter.load_store(view)  # used to raise a bare ValueError (inf)
        assert store.ids() == ["ok"] and report.result.skipped == 1 and report.backed_up
        assert "1e999" in view.metadata_store[adapter.BACKUP_KEYS[0]]  # kept as its text
        assert adapter.backup_current(view, "before a change") is True

    def test_the_list_cannot_grow_past_what_can_be_backed_up(self, view, monkeypatch):
        monkeypatch.setattr(adapter, "MAX_INPUT_BYTES", 4_000)
        store = _store(*[make_item(f"i{n}", f"Item {n}", notes="x" * 900) for n in range(3)])
        adapter.save_store(view, store)
        before = dict(view.metadata_store)
        store.create("One too many", notes="y" * 900)
        with pytest.raises(adapter.AdapterError, match="more than can be exported or backed up"):
            adapter.save_store(view, store)
        assert view.metadata_store == before  # nothing was changed
        monkeypatch.setattr(adapter, "MAX_INPUT_BYTES", 2_000)  # already too large: shrinking is still allowed
        store, _ = adapter.load_store(view)
        store.delete("i0")
        adapter.save_store(view, store)
        assert _ids(view) == ["i1", "i2"]

    def test_backup_rotation_compacts_around_empty_slots(self, view):
        keys = adapter.BACKUP_KEYS
        old = [f"old {n}" for n in range(len(keys))]
        for key, value in zip(keys, old):
            view.store_metadata(key, value)
        view.remove_metadata(keys[1])
        assert adapter._backup(view, "new") is True
        stored = [view.metadata_store.get(key) for key in keys]
        expected = ["new", old[0]] + old[2:]
        assert stored == expected[: len(keys)]  # no backup twice, none dropped while a slot was free
        view.remove_metadata(keys[0])
        view.remove_metadata(keys[1])
        assert adapter._backup(view, "newer") is True
        stored = [view.metadata_store.get(key) for key in keys]
        assert stored == ["newer"] + old[2:] + [None]

    def test_an_unreadable_backup_slot_is_not_overwritten(self, view, monkeypatch):
        keys = adapter.BACKUP_KEYS
        for key in keys[:3]:
            view.store_metadata(key, f"value of {key}")
        real = view.query_metadata

        def query(key):
            if key == keys[1]:
                raise TypeError("unknown metadata type")
            return real(key)

        monkeypatch.setattr(view, "query_metadata", query)
        assert adapter._backup(view, "new") is True
        assert view.metadata_store[keys[1]] == f"value of {keys[1]}"  # left alone
        assert [view.metadata_store.get(key) for key in (keys[0], keys[2], keys[3])] == [
            "new",
            f"value of {keys[0]}",
            f"value of {keys[2]}",
        ]

    def test_a_load_racing_a_save_never_caches_the_old_list_under_the_new_token(self, view, monkeypatch):
        adapter.save_store(view, _store(make_item("a", "First")))
        real = adapter._read_layout
        racing = [True]

        def read_layout(bv):
            layout = real(bv)
            if racing:
                racing.clear()  # another thread saves right after this read
                adapter.save_store(view, _store(make_item("a", "First"), make_item("b", "Second")))
            return layout

        adapter._SNAPSHOTS.clear()
        monkeypatch.setattr(adapter, "_read_layout", read_layout)
        adapter.load_store(view)
        assert not racing
        assert [item.id for item in adapter.peek(view).items] == ["a", "b"]

    def test_the_load_report_does_not_claim_a_backup_that_was_not_made(self, view, monkeypatch):
        adapter.save_store(view, _store(make_item("ok", "Fine")))
        view.store_metadata(ITEM + "bad", "not json")
        real = view.store_metadata

        def store_metadata(key, value):
            if key in adapter.BACKUP_KEYS:
                raise RuntimeError("the database is read-only")
            real(key, value)

        monkeypatch.setattr(view, "store_metadata", store_metadata)
        _, report = adapter.load_store(view)
        assert report.first and not report.backed_up
        assert adapter.BACKUP_METADATA_KEY not in report.problem and "no backup copy" in report.problem
        assert bn.log.find("warn", "not copied to a backup")
        _, again = adapter.load_store(view)  # later reads (the sidebar) say the same
        assert not again.first and again.problem == report.problem
        monkeypatch.setattr(view, "store_metadata", real)
        adapter._REPORTED.clear()  # as in a new session: the backup is made now
        _, fixed = adapter.load_store(view)
        assert fixed.backed_up and adapter.BACKUP_METADATA_KEY in fixed.problem
