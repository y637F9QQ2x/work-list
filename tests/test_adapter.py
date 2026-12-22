"""bn_adapter against the fake Binary Ninja API."""

from __future__ import annotations

import json
import os
import random
import stat
import threading

import pytest

import binaryninja as bn
from _support import Clock, Ids, make_item
from work_list import bn_adapter as adapter
from work_list.core.errors import ParseError
from work_list.core.layout import encode_item
from work_list.core.store import WorkListStore, encode_document


def _store(*items):
    return WorkListStore(items, clock=Clock(), id_factory=Ids())


# ------------------------------------------------------------- logging/locks


class TestLoggingAndLocks:
    def test_logger_per_session(self, view):
        logger = adapter.get_logger(view)
        assert logger is adapter.get_logger(view)
        assert bn.log.Logger.created == [(view.file.session_id, "Work List")]
        logger.log_info("hello")
        assert bn.log.messages[-1] == ("info", "Work List", "hello")
        assert adapter.get_logger() is not logger  # session 0

    def test_logger_fallback(self, view, monkeypatch):
        monkeypatch.setattr(bn.log, "Logger", None)  # calling it raises TypeError
        logger = adapter.get_logger(view)
        logger.log_debug("d")
        logger.log_info("i")
        logger.log_warn("w")
        logger.log_error("e")
        assert bn.log.find(contains="[Work List] ") == ["[Work List] d", "[Work List] i", "[Work List] w", "[Work List] e"]

    def test_fallback_without_module_functions(self):
        logger = adapter._ModuleLogger(object())
        logger.log_info("ignored")  # nothing to call, nothing raised

    def test_session_ids(self, view):
        assert adapter._session_id(view) == view.file.session_id
        assert adapter._session_id(object()) == 0

        class Weird:
            class file:  # noqa: N801
                session_id = True

        assert adapter._session_id(Weird()) == 0

    def test_session_lock(self, view):
        lock = adapter.session_lock(view)
        assert isinstance(lock, type(threading.Lock())) and adapter.session_lock(view) is lock
        other = bn.FakeBinaryView(b"")
        assert adapter.session_lock(other) is not lock


# ------------------------------------------------------------------ storage


class TestStorage:
    def test_missing_document_gives_an_empty_store(self, view):
        store, report = adapter.load_store(view)
        assert len(store) == 0 and report.result is None and report.error is None

    def test_save_and_load(self, view):
        store = _store(make_item("a", "T\xe9st", addr=0x400100))
        adapter.save_store(view, store)
        stored = view.metadata_store[adapter.ITEM_METADATA_PREFIX + "a"]  # one value per item
        assert isinstance(stored, str) and stored.isascii()
        value = json.loads(stored)
        assert (value["format"], value["schema"], value["image_base"]) == ("work-list-item", 2, 0x400000)
        assert value["item"]["title"] == "T\xe9st"
        assert json.loads(view.metadata_store[adapter.INDEX_METADATA_KEY])["ids"] == ["a"]
        assert adapter.METADATA_KEY not in view.metadata_store
        loaded, report = adapter.load_store(view)
        assert loaded.items() == store.items() and report.result.items == store.items()
        assert not bn.log.find("warn") and not bn.log.find("error")

    def test_load_uses_injected_clock_and_ids(self, view):
        store, _ = adapter.load_store(view, clock=Clock("2030-01-01T00:00:00Z"), id_factory=Ids("x"))
        assert store.create("t").id == "x0001"
        adapter.save_store(view, store)
        again, _ = adapter.load_store(view, clock=Clock("2031-01-01T00:00:00Z"), id_factory=Ids("y"))
        assert again.create("u").created == "2031-01-01T00:00:00Z"

    def test_unreadable_document_is_backed_up(self, view):
        view.store_metadata(adapter.METADATA_KEY, "{definitely not json")
        store, report = adapter.load_store(view)
        assert len(store) == 0 and report.error and report.backed_up
        assert view.metadata_store[adapter.BACKUP_METADATA_KEY] == "{definitely not json"
        assert len(bn.log.find("error", "cannot be read")) == 1
        _, again = adapter.load_store(view)
        assert not again.backed_up  # same value already backed up
        assert len(bn.log.find("error", "cannot be read")) == 1  # reported once
        adapter.save_store(view, _store(make_item("new")))
        assert view.metadata_store[adapter.BACKUP_METADATA_KEY] == "{definitely not json"

    def test_non_text_metadata_is_treated_as_unreadable(self, view):
        view.store_metadata(adapter.METADATA_KEY, {"not": "a string"})
        store, report = adapter.load_store(view)
        assert len(store) == 0 and "is a dict" in report.error
        assert view.metadata_store[adapter.BACKUP_METADATA_KEY] == {"not": "a string"}

    def test_bytes_metadata_is_decoded(self, view):
        view.store_metadata(adapter.METADATA_KEY, encode_document([make_item("a")]).encode("utf-8"))
        store, _ = adapter.load_store(view)
        assert store.ids() == ["a"]

    def test_partly_readable_document(self, view):
        document = {"format": "work-list", "schema": 2, "items": [{"id": "ok", "title": "fine"}, {"id": "bad", "title": ""}]}
        view.store_metadata(adapter.METADATA_KEY, json.dumps(document))
        store, report = adapter.load_store(view)
        assert store.ids() == ["ok"] and report.backed_up and report.result.skipped == 1
        assert bn.log.find("warn", "1 stored work items cannot be read")
        assert bn.log.find("warn", "item 2 skipped: title must not be empty")
        count = len(bn.log.messages)
        adapter.load_store(view)
        assert len(bn.log.messages) == count  # the same document is reported once per session

    def test_backup_failure_is_logged(self, view, monkeypatch):
        view.store_metadata(adapter.METADATA_KEY, "garbage")
        original = view.store_metadata

        def failing(key, value, *args, **kwargs):
            if key == adapter.BACKUP_METADATA_KEY:
                raise RuntimeError("disk full")
            original(key, value)

        monkeypatch.setattr(view, "store_metadata", failing)
        store, report = adapter.load_store(view)
        assert len(store) == 0 and not report.backed_up
        assert bn.log.find("error", "could not back up the stored work list: disk full")

    def test_newer_schema_documents_are_protected(self, view):
        newer = json.dumps({"format": "work-list", "schema": 3, "items": [{"id": "future", "title": "T", "eta": 1}]})
        view.store_metadata(adapter.METADATA_KEY, newer)
        store, report = adapter.load_store(view)
        assert len(store) == 0 and report.read_only and "newer than the supported schema 2" in report.error
        assert bn.log.find("error", "it is left unchanged")
        with pytest.raises(adapter.AdapterError, match="written by a newer version of Work List"):
            adapter.save_store(view, _store(make_item("mine")))
        assert view.metadata_store[adapter.METADATA_KEY] == newer
        assert view.metadata_store[adapter.BACKUP_METADATA_KEY] == newer
        # Once something else replaced the stored list, saving works again.
        view.store_metadata(adapter.METADATA_KEY, encode_document([make_item("other")]))
        adapter.save_store(view, _store(make_item("mine")))
        assert adapter.load_store(view)[0].ids() == ["mine"]

    def test_protection_cache_is_bounded(self):
        newer = json.dumps({"format": "work-list", "schema": 9, "items": []})
        for _ in range(adapter._CACHE_LIMIT + 5):
            bv = bn.FakeBinaryView(b"")
            bv.store_metadata(adapter.METADATA_KEY, newer)
            assert adapter.load_store(bv)[1].read_only
        assert len(adapter._PROTECTED) <= adapter._CACHE_LIMIT

    def test_schema_1_documents_are_migrated(self, view):
        view.store_metadata(adapter.METADATA_KEY, json.dumps({"version": 1, "items": [{"id": "old", "title": "Legacy", "address": "0x400100"}]}))
        store, report = adapter.load_store(view)
        assert store.get("old").addr == 0x400100 and report.result.migrated
        assert bn.log.find("info", "read a schema 1 work list")
        adapter.save_store(view, store)
        assert adapter.METADATA_KEY not in view.metadata_store  # converted to one value per item
        assert json.loads(view.metadata_store[adapter.ITEM_METADATA_PREFIX + "old"])["schema"] == 2

    def test_peek(self, view):
        assert adapter.peek(view) is None
        adapter.save_store(view, _store(make_item("a", addr=0x400100), make_item("b")))
        snapshot = adapter.peek(view)
        assert len(snapshot) == 2 and snapshot.has_address(0x400100) and not snapshot.has_address(0x400101)
        assert adapter.peek(view) is snapshot  # cached while the stored values are unchanged
        view.store_metadata(adapter.ITEM_METADATA_PREFIX + "c", encode_item(make_item("c")))
        view.store_metadata(adapter.REVISION_METADATA_KEY, "another writer")
        fresh = adapter.peek(view)
        assert fresh is not snapshot and [item.id for item in fresh.items] == ["a", "b", "c"]
        view.store_metadata(adapter.INDEX_METADATA_KEY, '{"format": "work-list-index", "schema": 3, "ids": []}')
        view.store_metadata(adapter.REVISION_METADATA_KEY, "third writer")
        assert adapter.peek(view) is None  # written by a newer version

    def test_peek_reads_only_the_token_while_it_is_unchanged(self, view, monkeypatch):
        adapter.save_store(view, _store(make_item("a", addr=0x400100)))
        token = view.metadata_store[adapter.REVISION_METADATA_KEY]
        assert isinstance(token, str) and len(token) == 32 and adapter.revision_token(view) == token
        queried = []
        real = view.query_metadata
        monkeypatch.setattr(view, "query_metadata", lambda key: queried.append(key) or real(key))
        snapshot = adapter.peek(view)
        assert snapshot.has_address(0x400100) and queried == [adapter.REVISION_METADATA_KEY]
        adapter.save_store(view, _store(make_item("b")))
        assert view.metadata_store[adapter.REVISION_METADATA_KEY] != token  # every save changes it

    def test_peek_without_a_token_reads_the_document(self, view):
        view.store_metadata(adapter.METADATA_KEY, encode_document([make_item("a", addr=0x400100)]))
        first = adapter.peek(view)
        assert first.has_address(0x400100) and adapter.peek(view) is first
        view.store_metadata(adapter.METADATA_KEY, encode_document([make_item("b")]))
        assert [item.id for item in adapter.peek(view).items] == ["b"]  # no token: the text decides
        adapter.load_store(view)
        view.store_metadata(adapter.REVISION_METADATA_KEY, "new")
        assert [item.id for item in adapter.peek(view).items] == ["b"]  # re-tagged with the token

    def test_decoded_lists_are_cached_by_content(self, view, monkeypatch):
        view.store_metadata(adapter.METADATA_KEY, encode_document([make_item("old")]))
        calls = []
        real = adapter.decode_document
        monkeypatch.setattr(adapter, "decode_document", lambda *args, **kwargs: calls.append(1) or real(*args, **kwargs))
        adapter.load_store(view)
        adapter.load_store(view)
        assert calls == [1]  # a document is decoded once while its text is unchanged
        adapter.save_store(view, _store(make_item("a"), make_item("b")))
        decoded = []
        real_item = adapter.decode_item
        monkeypatch.setattr(adapter, "decode_item", lambda *args, **kwargs: decoded.append(args[1]) or real_item(*args, **kwargs))
        first, report = adapter.load_store(view)
        second, _ = adapter.load_store(view)
        assert sorted(decoded) == ["a", "b"]  # each item value once
        assert first.items() == second.items() and first is not second
        report.result.items.append("garbage")  # callers get copies
        first.create("changes to one store stay there")
        assert adapter.load_store(view)[0].ids() == ["a", "b"]
        store = _store(make_item("a"), make_item("b", "changed"))
        adapter.save_store(view, store)
        third, _ = adapter.load_store(view)
        assert sorted(decoded) == ["a", "b", "b"]  # only the changed value is decoded again
        assert third.get("b").title == "changed"
        assert adapter.peek(view).items == tuple(third.items())

    def test_partly_readable_document_cache_keeps_its_report(self, view):
        document = {"format": "work-list", "schema": 2, "items": [{"id": "ok", "title": "t"}, {"id": "bad", "title": ""}]}
        view.store_metadata(adapter.METADATA_KEY, json.dumps(document))
        _, first = adapter.load_store(view)
        _, second = adapter.load_store(view)
        assert first.result == second.result and second.result.skipped == 1 and second.result.warnings

    def test_peek_cache_is_bounded(self):
        views = [bn.FakeBinaryView(b"") for _ in range(adapter._CACHE_LIMIT + 5)]
        for bv in views:
            adapter.save_store(bv, _store(make_item("a")))
            assert adapter.peek(bv) is not None
        assert len(adapter._SNAPSHOTS) <= adapter._CACHE_LIMIT

    def test_report_cache_is_bounded(self):
        for index in range(adapter._CACHE_LIMIT + 5):
            bv = bn.FakeBinaryView(b"")
            bv.store_metadata(adapter.METADATA_KEY, f"broken {index}")
            adapter.load_store(bv)
        assert len(adapter._REPORTED) <= adapter._CACHE_LIMIT

    def test_merge_base_is_the_last_merged_list(self, view):
        assert adapter.load_base(view) == [] and adapter.merge_candidates(view) == []
        items = [make_item("a"), make_item("b", status="done")]
        adapter.save_base(view, items)
        assert adapter.load_base(view) == items
        adapter.record_export(view, [make_item("c")])
        assert adapter.load_base(view) == items  # an export is not a merge
        (export, merged) = adapter.merge_candidates(view)
        assert (export.origin, merged.origin) == ("export", "merge") and list(merged.items) == items

    def test_exports_are_remembered_by_revision(self, view):
        items = [make_item("a", addr=0x400110)]
        revision = adapter.record_export(view, items)
        assert len(revision) == 32
        stored = json.loads(view.metadata_store[adapter.EXPORT_METADATA_PREFIX + revision])
        assert stored["revision"] == revision and stored["image_base"] == 0x400000
        index = json.loads(view.metadata_store[adapter.EXPORTS_METADATA_KEY])
        assert [entry["revision"] for entry in index["entries"]] == [revision]
        assert index["entries"][0]["count"] == 1 and index["entries"][0]["origin"] == "export"
        assert adapter.record_export(view, list(items)) == revision  # same content, same revision
        assert len(json.loads(view.metadata_store[adapter.EXPORTS_METADATA_KEY])["entries"]) == 1
        assert adapter.export_revisions(view, items) == (revision, None)
        merged = adapter.record_merge(view, [make_item("m")])
        assert adapter.export_revisions(view, items) == (revision, merged)

    def test_export_history_is_bounded_and_keeps_the_merge_base(self, view):
        merged = adapter.record_merge(view, [make_item("m")])
        revisions = [adapter.record_export(view, [make_item(f"e{n}")]) for n in range(12)]
        kept = [snapshot.revision for snapshot in adapter.merge_candidates(view)]
        assert len(kept) == 8 and merged in kept and kept[:7] == revisions[::-1][:7]
        for dropped in revisions[:5]:
            assert adapter.EXPORT_METADATA_PREFIX + dropped not in view.metadata_store

    def test_unreadable_lineage_metadata_is_ignored(self, view):
        view.store_metadata(adapter.EXPORTS_METADATA_KEY, "not json")
        assert adapter.merge_candidates(view) == []
        assert bn.log.find("warn", "the list of recorded exports cannot be read")
        revision = adapter.record_export(view, [make_item("a")])
        view.store_metadata(adapter.EXPORT_METADATA_PREFIX + revision, "garbage")
        assert adapter.merge_candidates(view) == []
        assert bn.log.find("warn", "a recorded export cannot be read")
        view.metadata_store.pop(adapter.EXPORT_METADATA_PREFIX + revision)
        assert adapter.merge_candidates(view) == []  # listed but missing

    def test_version_1_merge_base_is_still_used(self, view):
        legacy = [make_item("a"), make_item("b")]
        view.store_metadata(adapter.BASE_METADATA_KEY, encode_document(legacy))
        (snapshot,) = adapter.merge_candidates(view)
        assert snapshot.origin == "merge" and list(snapshot.items) == legacy and snapshot.saved == ""
        assert adapter.load_base(view) == legacy
        assert adapter.export_revisions(view, [])[1] == snapshot.revision
        view.store_metadata(adapter.BASE_METADATA_KEY, "[]")
        assert adapter.merge_candidates(view) == [] and adapter.export_revisions(view, [])[1] is None

    def test_exports_are_remembered_as_text_not_escapes(self, view, monkeypatch):
        from work_list.core import store as store_module

        notes = "\u4e2d\u6587" * 150  # 900 bytes of UTF-8, 1800 characters as \\u escapes
        items = [make_item(f"i{n}", notes=notes) for n in range(4)]
        monkeypatch.setattr(store_module, "MAX_INPUT_BYTES", 6000)  # above the UTF-8 size, below the escaped one
        revision = adapter.record_export(view, items)
        stored = view.metadata_store[adapter.EXPORT_METADATA_PREFIX + revision]
        assert "\u4e2d\u6587" in stored and len(stored.encode("utf-8")) <= 6000
        (snapshot,) = adapter.merge_candidates(view)
        assert snapshot.revision == revision and list(snapshot.items) == items

    def test_an_oversized_export_index_is_started_again(self, view):
        from work_list.core.reader import MAX_INDEX_LENGTH

        view.store_metadata(adapter.EXPORTS_METADATA_KEY, "x" * (MAX_INDEX_LENGTH + 1))
        assert adapter.merge_candidates(view) == []
        assert bn.log.find("warn", "the list of recorded exports cannot be read (the export index is")
        revision = adapter.record_export(view, [make_item("a")])  # exports are not blocked
        assert [snapshot.revision for snapshot in adapter.merge_candidates(view)] == [revision]

    def test_relocate_incoming(self, view):
        from work_list.core.store import LoadResult

        items = [make_item("a", addr=0x10110, func_addr=0x10100)]
        moved, base = adapter.relocate_incoming(view, LoadResult(items, image_base=0x10000))
        assert base == 0x10000 and (moved[0].addr, moved[0].func_addr) == (0x400110, 0x400100)
        assert adapter.relocate_incoming(view, LoadResult(items)) == (items, None)


BAD_DOCUMENTS = ["{definitely not json", json.dumps({"schema": 2, "format": "bad", "items": [0] * 1000})]
NEWER_INDEX = json.dumps({"format": "work-list-index", "schema": 3, "ids": []})


class TestUnreadableListsAreRemembered:
    """Menu-state checks run on every menu build: a list that cannot be read is not parsed again."""

    @staticmethod
    def _count(monkeypatch, name):
        calls: list[int] = []
        real = getattr(adapter, name)
        monkeypatch.setattr(adapter, name, lambda *args, **kwargs: calls.append(1) or real(*args, **kwargs))
        return calls

    @pytest.mark.parametrize("document", BAD_DOCUMENTS, ids=["not json", "bad format"])
    def test_peek_remembers_an_unreadable_document(self, view, monkeypatch, document):
        from work_list import plugin

        view.store_metadata(adapter.METADATA_KEY, document)
        view.store_metadata(adapter.REVISION_METADATA_KEY, "constant")
        decodes = self._count(monkeypatch, "decode_document")
        assert adapter.peek(view) is None
        for _ in range(4):
            view.metadata_queries.clear()
            assert adapter.peek(view) is None and plugin._has_items(view) is False
            assert view.metadata_queries == [adapter.REVISION_METADATA_KEY] * 2  # the token only
        assert len(decodes) == 1
        adapter.save_store(view, _store(make_item("a", addr=0x400100)))  # a new token
        snapshot = adapter.peek(view)
        assert [item.id for item in snapshot.items] == ["a"] and plugin._has_items(view) is True

    def test_without_a_token_the_stored_text_decides(self, view, monkeypatch):
        view.store_metadata(adapter.METADATA_KEY, "{broken")
        decodes = self._count(monkeypatch, "decode_document")
        for _ in range(5):
            assert adapter.peek(view) is None
        assert len(decodes) == 1
        view.store_metadata(adapter.METADATA_KEY, "{broken differently")
        assert adapter.peek(view) is None and adapter.peek(view) is None
        assert len(decodes) == 2
        view.store_metadata(adapter.METADATA_KEY, encode_document([make_item("b")]))
        assert [item.id for item in adapter.peek(view).items] == ["b"]

    def test_a_token_written_later_is_used(self, view, monkeypatch):
        view.store_metadata(adapter.METADATA_KEY, "{broken")
        decodes = self._count(monkeypatch, "decode_document")
        assert adapter.peek(view) is None
        view.store_metadata(adapter.REVISION_METADATA_KEY, "added later")
        assert adapter.peek(view) is None  # the same text: re-tagged with the token
        view.metadata_queries.clear()
        assert adapter.peek(view) is None and view.metadata_queries == [adapter.REVISION_METADATA_KEY]
        assert len(decodes) == 1

    def test_a_newer_index_is_not_read_again(self, view):
        for number in range(5000):
            view.store_metadata(adapter.ITEM_METADATA_PREFIX + f"i{number}", encode_item(make_item(f"i{number}")))
        view.store_metadata(adapter.INDEX_METADATA_KEY, NEWER_INDEX)
        view.store_metadata(adapter.REVISION_METADATA_KEY, "written by a newer version")
        view.metadata_queries.clear()
        assert adapter.peek(view) is None
        assert len(view.metadata_queries) > 5000
        for _ in range(3):
            view.metadata_queries.clear()
            assert adapter.peek(view) is None
            assert view.metadata_queries == [adapter.REVISION_METADATA_KEY]

    def test_a_load_after_a_remembered_failure_still_reports_it(self, view, monkeypatch):
        view.store_metadata(adapter.METADATA_KEY, "{garbage")
        view.store_metadata(adapter.REVISION_METADATA_KEY, "t")
        decodes = self._count(monkeypatch, "decode_document")
        assert adapter.peek(view) is None
        store, report = adapter.load_store(view)  # never the remembered failure taken as an empty list
        assert len(store) == 0 and "invalid JSON" in report.error and report.first and report.backed_up
        assert report.problem.startswith("The stored work list cannot be read")
        assert view.metadata_store[adapter.BACKUP_METADATA_KEY] == "{garbage"
        _, again = adapter.load_store(view)
        assert again.error == report.error and not again.first and not again.backed_up
        assert len(decodes) == 1  # neither load parsed it again
        assert adapter.peek(view) is None

    def test_a_newer_document_stays_protected(self, view, monkeypatch):
        newer = json.dumps({"format": "work-list", "schema": 3, "items": []})
        view.store_metadata(adapter.METADATA_KEY, newer)
        decodes = self._count(monkeypatch, "decode_document")
        assert adapter.peek(view) is None
        for _ in range(2):
            store, report = adapter.load_store(view)
            assert len(store) == 0 and report.read_only and "newer than the supported schema" in report.error
        assert view.metadata_store[adapter.BACKUP_METADATA_KEY] == newer
        with pytest.raises(adapter.AdapterError, match="newer version"):
            adapter.save_store(view, _store(make_item("mine")))
        assert view.metadata_store[adapter.METADATA_KEY] == newer and len(decodes) == 1

    def test_remembered_failures_are_bounded(self):
        for index in range(adapter._CACHE_LIMIT + 5):
            bv = bn.FakeBinaryView(b"")
            bv.store_metadata(adapter.METADATA_KEY, f"broken {index}")
            assert adapter.peek(bv) is None
        assert len(adapter._SNAPSHOTS) <= adapter._CACHE_LIMIT

    def test_remembered_results_match_a_fresh_read(self):
        """Seeded walk over valid, unreadable and newer stored lists, with the token rotated on every change."""
        rng = random.Random(7)
        view = bn.FakeBinaryView(b"\x00" * 0x100, file=bn.FakeFileMetadata("walk.bndb"), start=0x400000)
        caches = ("_SNAPSHOTS", "_DECODED", "_INDEXES")
        bad_documents = BAD_DOCUMENTS + ["[]", json.dumps({"format": "work-list", "schema": 3, "items": []})]
        bad_items = ["{bad", json.dumps({"format": "work-list-item", "schema": 3, "item": {}})]

        def summary(snapshot):
            return None if snapshot is None else (snapshot.items, snapshot.result().skipped)

        def fresh():
            kept = {name: dict(getattr(adapter, name)) for name in caches}
            for name in caches:
                getattr(adapter, name).clear()
            try:
                return summary(adapter.peek(view))
            finally:
                for name in caches:
                    getattr(adapter, name).clear()
                    getattr(adapter, name).update(kept[name])

        def drop_items():
            for key in [key for key in view.metadata_store if key.startswith(adapter.ITEM_METADATA_PREFIX)]:
                view.remove_metadata(key)
            view.remove_metadata(adapter.INDEX_METADATA_KEY)

        outcomes = {"none": 0, "list": 0}
        for step in range(2000):
            roll = rng.random()
            changed = True
            if roll < 0.15:
                if rng.random() < 0.7:
                    drop_items()
                items = [make_item(f"d{number}", addr=0x400000 + rng.randrange(0x100)) for number in range(rng.randint(0, 2))]
                view.store_metadata(adapter.METADATA_KEY, encode_document(items, image_base=rng.choice([0x400000, 0x10000])))
            elif roll < 0.3:
                if rng.random() < 0.7:
                    drop_items()
                view.store_metadata(adapter.METADATA_KEY, rng.choice(bad_documents))
            elif roll < 0.42:
                try:
                    adapter.save_store(view, _store(*[make_item(f"s{number}") for number in range(rng.randint(0, 3))]))
                except adapter.AdapterError:
                    pass  # a list of a newer version is never replaced
                changed = False  # a save rotates the token itself
            elif roll < 0.52:
                view.store_metadata(adapter.INDEX_METADATA_KEY, rng.choice([NEWER_INDEX, "{bad index", '{"format": "work-list-index", "schema": 2, "ids": ["s1", "s0"]}']))
            elif roll < 0.62:
                if rng.random() < 0.5:
                    view.store_metadata(adapter.ITEM_METADATA_PREFIX + "zz", rng.choice(bad_items))
                else:
                    view.remove_metadata(adapter.ITEM_METADATA_PREFIX + "zz")
            elif roll < 0.67:
                view.remove_metadata(adapter.METADATA_KEY)
            elif roll < 0.77:
                adapter.load_store(view)
                changed = False
            elif roll < 0.8:
                view.rebase_in_place(rng.choice([0x400000, 0x10000]))
                changed = False
            else:
                changed = False  # a repeated check of an unchanged list
            if changed:
                if rng.random() < 0.8:
                    view.store_metadata(adapter.REVISION_METADATA_KEY, f"token {step}")
                else:
                    view.remove_metadata(adapter.REVISION_METADATA_KEY)
            remembered = summary(adapter.peek(view))
            assert remembered == fresh(), f"step {step}"
            outcomes["none" if remembered is None else "list"] += 1
        assert outcomes["none"] > 200 and outcomes["list"] > 200


# ---------------------------------------------------------------- locations


class TestLocations:
    def test_function_start(self, view):
        assert adapter.function_start(view, 0x400100) == 0x400100
        assert adapter.function_start(view, 0x400150) == 0x400100
        assert adapter.function_start(view, 0x400210) == 0x400200
        assert adapter.function_start(view, 0x400224) == 0x400220  # nearest start below wins
        assert adapter.function_start(view, 0x400220) == 0x400220
        assert adapter.function_start(view, 0x400050) is None

    def test_function_start_when_every_candidate_starts_above(self, view):
        func = view.get_function_at(0x400200)
        func.address_ranges.append((0x400000, 0x400010))  # a chunk below the entry point
        assert adapter.function_start(view, 0x400008) == 0x400200

    def test_function_start_tolerates_api_failures(self, view, monkeypatch):
        monkeypatch.setattr(view, "get_functions_containing", lambda addr: (_ for _ in ()).throw(RuntimeError("x")))
        assert adapter.function_start(view, 0x400100) is None

    def test_function_start_ignores_bad_function_objects(self, view, monkeypatch):
        class Broken:
            @property
            def start(self):
                raise RuntimeError("gone")

        class Negative:
            start = -1

        monkeypatch.setattr(view, "get_functions_containing", lambda addr: [Broken(), Negative(), None])
        assert adapter.function_start(view, 0x400100) is None

    def test_location_of(self, view):
        assert adapter.location_of(view, 0x400110) == (0x400110, 0x400100)
        assert adapter.location_of(view, 0x400900) == (0x400900, None)

    def test_function_names(self, view, monkeypatch):
        assert adapter.function_names(view, [0x400100, 0x400200, None, 0x400999, 0x400100]) == {
            0x400100: "main",
            0x400200: "helper",
        }
        monkeypatch.setattr(adapter, "MAX_NAME_LOOKUPS", 1)
        assert adapter.function_names(view, [0x400200, 0x400100]) == {0x400100: "main"}

    def test_function_names_tolerate_failures(self, view, monkeypatch):
        def broken(addr):
            if addr == 0x400100:
                raise RuntimeError("x")
            return view.__class__.get_function_at(view, addr)

        monkeypatch.setattr(view, "get_function_at", broken)
        assert adapter.function_names(view, [0x400100, 0x400200]) == {0x400200: "helper"}

    def test_name_lookups_poll_and_may_be_stopped(self, view, monkeypatch):
        monkeypatch.setattr(adapter, "POLL_INTERVAL", 2)
        items = [make_item(f"i{n}", addr=0x400110 + n) for n in range(5)]
        calls = []
        resolved = adapter.resolve_functions(view, items, poll=lambda: calls.append("r"))
        names = adapter.function_names(view, [0x400100, 0x400200, 0x400220], poll=lambda: calls.append("f"))
        places = adapter.address_names(view, items, names, resolved, poll=lambda: calls.append("a"))
        assert calls == ["r"] * 3 + ["f"] * 2 + ["a"] * 3  # steps 0, 2 and 4 (0 and 2 of three addresses)
        # The results do not depend on the poll.
        assert resolved == adapter.resolve_functions(view, items)
        assert names == adapter.function_names(view, [0x400100, 0x400200, 0x400220])
        assert places == adapter.address_names(view, items, names, resolved)

        def stop():
            raise adapter.SyncCancelled("cancelled")

        for lookup in (
            lambda: adapter.resolve_functions(view, items, poll=stop),
            lambda: adapter.function_names(view, [0x400100], poll=stop),
            lambda: adapter.address_names(view, items, names, resolved, poll=stop),
        ):
            with pytest.raises(adapter.SyncCancelled):
                lookup()

    def test_module_name(self, view):
        assert adapter.module_name(view) == "sample.exe"
        bv = bn.FakeBinaryView(b"", file=bn.FakeFileMetadata("/tmp/other.bndb", ""))
        assert adapter.module_name(bv) == "other.bndb"
        assert adapter.module_name(bn.FakeBinaryView(b"", file=bn.FakeFileMetadata("", ""))) == "binary"
        assert adapter.module_name(object()) == "binary"
        folder = bn.FakeBinaryView(b"", file=bn.FakeFileMetadata("C:/work/db.bndb", "C:/samples/"))
        assert adapter.module_name(folder) == "db.bndb"  # a bare folder name is skipped


# --------------------------------------------------------------------- tags


def _our_tags(bv):
    """Our tags in every scope (data tags and function address tags)."""
    tag_type = bv.get_tag_type(adapter.TAG_TYPE_NAME)
    if tag_type is None:
        return []
    return sorted((addr, tag.data) for addr, tag in bv.tags_by_type(tag_type))


def _placed(bv):
    """``(kind, function start or None, address, text)`` for every one of our tags."""
    found = [("data", None, addr, tag.data) for addr, tag in bv.get_tags() if tag.type.name == adapter.TAG_TYPE_NAME]
    for (start, addr), tags in bv._address_tags.items():
        found += [("address", start, addr, tag.data) for tag in tags if tag.type.name == adapter.TAG_TYPE_NAME]
    return sorted(found, key=lambda entry: (entry[2], entry[0], entry[1] or 0, entry[3]))


class TestTags:
    def test_full_sync(self, view):
        items = [
            make_item("a", "Open", addr=0x400100, priority="high"),
            make_item("b", "Done", addr=0x400110, status="done"),
            make_item("c", "General"),
            make_item("d", "Second at same address", addr=0x400100, status="in_progress"),
        ]
        summary = adapter.sync_tags(view, items)
        assert summary == adapter.TagSyncSummary(added=2, removed=0, unchanged=0, skipped=0)
        assert _our_tags(view) == [
            (0x400100, "In progress, Medium: Second at same address [d]"),
            (0x400100, "To do, High: Open [a]"),
        ]
        tag_type = view.get_tag_type(adapter.TAG_TYPE_NAME)
        assert tag_type.icon == adapter.TAG_ICON
        assert view.transactions == 0 and view.undo_stack == []  # not part of the undo history
        assert view.forgotten_undo_states == 1
        assert adapter.sync_tags(view, items) == adapter.TagSyncSummary(unchanged=1)
        assert view.forgotten_undo_states == 1  # nothing to change, nothing recorded

    def test_sync_removes_stale_tags_and_keeps_other_tags(self, view):
        view.create_tag_type("Bugs", "B")
        view.add_tag(0x400120, "Bugs", "not ours")
        view.add_tag(0x400130, "Bugs", "auto, not ours", user=False)
        adapter.sync_tags(view, [make_item("a", "Old", addr=0x400120)])
        adapter.sync_tags(view, [make_item("a", "New title", addr=0x400140)])
        assert _our_tags(view) == [(0x400140, "To do, Medium: New title [a]")]
        others = sorted((addr, tag.data) for addr, tag in view.get_tags() if tag.type.name == "Bugs")
        assert others == [(0x400120, "not ours"), (0x400130, "auto, not ours")]
        summary = adapter.sync_tags(view, [])
        assert summary.removed == 1 and _our_tags(view) == []
        assert not isinstance(view.tag_types[adapter.TAG_TYPE_NAME], list)  # the tag type was created once

    def test_sync_updates_changed_text(self, view):
        adapter.sync_tags(view, [make_item("a", "T", addr=0x400100)])
        summary = adapter.sync_tags(view, [make_item("a", "T", addr=0x400100, priority="critical")])
        assert (summary.added, summary.removed) == (1, 1)
        assert _our_tags(view) == [(0x400100, "To do, Critical: T [a]")]

    def test_partial_sync_touches_only_the_given_addresses(self, view):
        adapter.sync_tags(view, [make_item("a", "A", addr=0x400100), make_item("b", "B", addr=0x400200)])
        items = [make_item("a", "A2", addr=0x400100), make_item("b", "B2", addr=0x400200)]
        summary = adapter.sync_tags(view, items, [0x400100, None, "x"])  # type: ignore[list-item]
        assert summary.added == 1 and summary.removed == 1
        assert _our_tags(view) == [(0x400100, "To do, Medium: A2 [a]"), (0x400200, "To do, Medium: B [b]")]
        assert adapter.sync_tags(view, items, []) == adapter.TagSyncSummary()

    def test_invalid_addresses_are_skipped(self, view):
        summary = adapter.sync_tags(view, [make_item("a", "Elsewhere", addr=0x10), make_item("b", "Here", addr=0x400100)])
        assert summary.skipped == 1 and summary.added == 1
        assert _our_tags(view) == [(0x400100, "To do, Medium: Here [b]")]

    def test_cancellation_reverts_the_whole_sync(self, view):
        items = [make_item(f"i{n}", "T", addr=0x400100 + n) for n in range(5)]
        calls = []

        def cancelled():
            calls.append(1)
            return len(calls) > 3

        with pytest.raises(adapter.SyncCancelled):
            adapter.sync_tags(view, items, is_cancelled=cancelled)
        assert _our_tags(view) == [] and view.transactions == 0

    def test_progress(self, view):
        seen = []
        adapter.sync_tags(view, [make_item("a", addr=0x400100), make_item("b", addr=0x400101)], progress=lambda d, t: seen.append((d, t)))
        assert seen == [(0, 4), (1, 4), (2, 4), (3, 4)]  # reading the tags fills the first half, changing them the second

    def test_cancel_while_reading_the_tags(self, view, monkeypatch):
        items = [make_item(f"i{n}", "T", addr=0x400100 + n) for n in range(20)]
        placed = []
        real = adapter._placement
        monkeypatch.setattr(adapter, "_placement", lambda bv, addr: placed.append(addr) or real(bv, addr))
        seen = []
        with pytest.raises(adapter.SyncCancelled):
            adapter.sync_tags(view, items, is_cancelled=lambda: len(placed) >= 5, progress=lambda d, t: seen.append(d))
        assert len(placed) == 5 < len(items) and seen == [0, 1, 2, 3, 4]
        assert _our_tags(view) == [] and view.forgotten_undo_states == 0  # nothing was changed

    def test_cancel_while_changing_the_tags_reverts_them(self, view):
        items = [make_item(f"i{n}", "T", addr=0x400100 + n) for n in range(5)]
        calls = []

        def cancelled():
            calls.append(1)
            return len(calls) > len(items) + 2  # after reading every tag and changing two addresses

        with pytest.raises(adapter.SyncCancelled):
            adapter.sync_tags(view, items, is_cancelled=cancelled)
        assert len(calls) == len(items) + 3
        assert _our_tags(view) == [] and view.transactions == 0 and view.forgotten_undo_states == 0

    def test_views_without_undo_transactions(self, view, monkeypatch):
        monkeypatch.setattr(view, "begin_undo_actions", None)
        monkeypatch.setattr(view, "undoable_transaction", None)
        assert adapter.sync_tags(view, [make_item("a", addr=0x400100)]).added == 1

    def test_views_without_undo_actions_use_one_undo_step(self, view, monkeypatch):
        monkeypatch.setattr(view, "forget_undo_actions", None)  # an older API
        adapter.sync_tags(view, [make_item("a", addr=0x400100)])
        assert view.transactions == 1 and view.undo()
        assert _our_tags(view) == []

    def test_ensure_tag_type_is_idempotent(self, view):
        first = adapter.ensure_tag_type(view)
        assert adapter.ensure_tag_type(view) is first and len(view.tag_types) == 1

    def test_tags_with_broken_types_are_ignored(self):
        class Broken:
            @property
            def type(self):
                raise RuntimeError("x")

        assert adapter._is_ours(Broken()) is False

    def test_undo_does_not_touch_the_tags(self, view):
        # The list is not part of the undo history; tags derived from it must not be either,
        # or Undo would leave tags that disagree with the list.
        with view.undoable_transaction():
            view.set_comment_at(0x400100, "the analyst's own change")
        adapter.sync_tags(view, [make_item("a", addr=0x400100)])
        adapter.sync_tags(view, [])
        assert _our_tags(view) == []
        assert view.undo()  # undoes the analyst's change only
        assert _our_tags(view) == [] and view.get_comment_at(0x400100) == ""
        assert view.undo() is False


# -------------------------------------------------------------------- files


class TestFiles:
    def test_read_file_bytes(self, tmp_path):
        path = tmp_path / "list.json"
        path.write_bytes(b"abc")
        assert adapter.read_file_bytes(str(path)) == b"abc"
        with pytest.raises(ParseError, match="larger than 2 bytes"):
            adapter.read_file_bytes(str(path), limit=2)
        with pytest.raises(adapter.AdapterError, match="cannot read"):
            adapter.read_file_bytes(str(tmp_path / "missing.json"))

    @pytest.mark.parametrize(
        ("name", "text", "expected"),
        [
            ("a.json", "id,title", "json"),
            ("a.JSON", "", "json"),
            ("a.csv", "{", "csv"),
            ("a.txt", '  {"format": 1}', "json"),
            ("a", "id,title", "csv"),
        ],
    )
    def test_detect_format(self, name, text, expected):
        assert adapter.detect_format(name, text) == expected

    def test_read_items_file(self, tmp_path):
        items = [make_item("a", "=formula"), make_item("b")]
        from work_list.core.exporters import to_csv, to_json

        json_path = tmp_path / "list.json"
        json_path.write_text(to_json(items), encoding="utf-8")
        assert adapter.read_items_file(str(json_path)).items == items
        csv_path = tmp_path / "list.csv"
        csv_path.write_bytes(adapter.UTF8_BOM + to_csv(items).encode("utf-8"))
        assert adapter.read_items_file(str(csv_path)).items == items
        unguarded = adapter.read_items_file(str(csv_path), formula_guard=False)
        assert unguarded.items[0].title == "'=formula"
        no_ids = tmp_path / "plain.txt"
        no_ids.write_text("title\nFirst\n\nSecond\n", encoding="utf-8")
        result = adapter.read_items_file(str(no_ids), id_factory=Ids("f"))
        assert [(item.id, item.title) for item in result.items] == [("f0001", "First"), ("f0002", "Second")]
        broken = tmp_path / "broken.json"
        broken.write_text('{"format": "work-list", "schema": 2, "items": [{"id": "x", "title": ""}]}', encoding="utf-8")
        assert adapter.read_items_file(str(broken)).skipped == 1
        bad = tmp_path / "bad.json"
        bad.write_bytes(b"\xff\xff")
        with pytest.raises(ParseError, match="bad.json is not valid UTF-8"):
            adapter.read_items_file(str(bad))

    def test_write_text_file(self, tmp_path):
        path = tmp_path / "out.csv"
        adapter.write_text_file(str(path), "a,\xe9\r\n", bom=True)
        assert path.read_bytes() == b"\xef\xbb\xbfa,\xc3\xa9\r\n"
        adapter.write_text_file(str(path), "replaced\n")
        assert path.read_bytes() == b"replaced\n"
        assert os.listdir(tmp_path) == ["out.csv"]

    def test_write_text_file_cleans_up_on_failure(self, tmp_path, monkeypatch):
        def fail(src, dst):
            raise PermissionError("locked")

        monkeypatch.setattr(adapter.os, "replace", fail)
        with pytest.raises(PermissionError):
            adapter.write_text_file(str(tmp_path / "out.md"), "x")
        assert os.listdir(tmp_path) == []

    def test_write_text_file_leaves_no_temporary_file_next_to_a_read_only_target(self, tmp_path, monkeypatch):
        path = tmp_path / "out.csv"
        path.write_bytes(b"old")
        os.chmod(path, stat.S_IREAD)  # copymode makes the temporary file read-only as well
        real = os.replace

        def fail(src, dst):
            raise PermissionError("access denied")  # what Windows does for a read-only target

        monkeypatch.setattr(adapter.os, "replace", fail)
        try:
            with pytest.raises(PermissionError):
                adapter.write_text_file(str(path), "new")
            assert os.listdir(tmp_path) == ["out.csv"] and path.read_bytes() == b"old"
        finally:
            monkeypatch.setattr(adapter.os, "replace", real)
            for name in os.listdir(tmp_path):
                os.chmod(tmp_path / name, stat.S_IREAD | stat.S_IWRITE)

    def test_write_text_file_into_a_missing_folder(self, tmp_path):
        with pytest.raises(OSError):
            adapter.write_text_file(str(tmp_path / "nope" / "out.md"), "x")

    def test_a_failing_write_leaves_no_temporary_file(self, tmp_path, monkeypatch):
        (tmp_path / "out.json").write_text("previous", encoding="utf-8")
        monkeypatch.setattr(adapter.os, "fsync", lambda fd: (_ for _ in ()).throw(OSError("disk full")))
        with pytest.raises(OSError, match="disk full"):
            adapter.write_text_file(str(tmp_path / "out.json"), "new")
        assert os.listdir(tmp_path) == ["out.json"]  # no .work-list-*.tmp left behind
        assert (tmp_path / "out.json").read_text(encoding="utf-8") == "previous"  # the old file is intact

    def test_only_its_own_temporary_file_can_be_discarded(self, tmp_path):
        directory = str(tmp_path)
        other = tmp_path / "other"
        other.mkdir()
        user_file = tmp_path / "notes.tmp"
        elsewhere = other / ".work-list-0123456789abcdef.tmp"
        own = tmp_path / ".work-list-0123456789abcdef.tmp"
        for path in (user_file, elsewhere, own):
            path.write_text("x", encoding="utf-8")
        adapter._discard_temporary(str(user_file), directory)  # not named like a temporary file
        adapter._discard_temporary(str(elsewhere), directory)  # not in the folder of this write
        adapter._discard_temporary(str(tmp_path / "missing.json"), directory)
        assert user_file.exists() and elsewhere.exists()
        adapter._discard_temporary(str(own), directory)
        assert not own.exists()
        adapter._discard_temporary(str(own), directory)  # already gone: no error

    def test_temporary_names_are_new_files(self, tmp_path, monkeypatch):
        names = iter(["taken", "taken", "free"])
        monkeypatch.setattr(adapter.secrets, "token_hex", lambda size: next(names))
        (tmp_path / ".work-list-taken.tmp").write_text("someone else's", encoding="utf-8")
        adapter.write_text_file(str(tmp_path / "out.txt"), "data")
        assert (tmp_path / "out.txt").read_text(encoding="utf-8") == "data"
        assert (tmp_path / ".work-list-taken.tmp").read_text(encoding="utf-8") == "someone else's"
        monkeypatch.setattr(adapter.secrets, "token_hex", lambda size: "taken")
        with pytest.raises(adapter.AdapterError, match="cannot create a temporary file"):
            adapter.write_text_file(str(tmp_path / "out.txt"), "other")
        assert (tmp_path / "out.txt").read_text(encoding="utf-8") == "data"
        assert sorted(os.listdir(tmp_path)) == [".work-list-taken.tmp", "out.txt"]

    @pytest.mark.skipif(os.name == "nt", reason="POSIX file permissions")
    def test_exports_get_the_usual_permissions(self, tmp_path):
        previous = os.umask(0o022)
        try:
            new = tmp_path / "new.csv"
            adapter.write_text_file(str(new), "x")
            assert stat.S_IMODE(new.stat().st_mode) == 0o644  # like open(), not mkstemp's 0o600
            shared = tmp_path / "shared.csv"
            shared.write_text("old", encoding="utf-8")
            shared.chmod(0o640)
            adapter.write_text_file(str(shared), "new")
            assert stat.S_IMODE(shared.stat().st_mode) == 0o640 and shared.read_text(encoding="utf-8") == "new"
        finally:
            os.umask(previous)
        assert sorted(os.listdir(tmp_path)) == ["new.csv", "shared.csv"]
