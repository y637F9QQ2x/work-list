"""The scripting API (importable as work_list_api once the plugin is registered)."""

from __future__ import annotations

import threading

import pytest

import binaryninja as bn
from _support import make_item
from work_list import api
from work_list import bn_adapter as adapter
from work_list import plugin
from work_list.core.errors import CapacityError, NotFoundError, ValidationError, WorkListError
from work_list.core.models import Priority, Status
from work_list.core.store import WorkListStore


@pytest.fixture(autouse=True)
def settings():
    plugin._register_settings()
    plugin._TAGS_CHECKED.clear()
    plugin._TAGS_PENDING.clear()
    yield
    plugin._TAGS_CHECKED.clear()
    plugin._TAGS_PENDING.clear()


def _tags(bv):
    tag_type = bv.get_tag_type(adapter.TAG_TYPE_NAME)
    return [] if tag_type is None else sorted(addr for addr, _ in bv.tags_by_type(tag_type))


class TestApi:
    def test_add_item_fills_the_function_and_the_defaults(self, view):
        bn.Settings().set_string(plugin.SETTING_DEFAULT_OWNER, "carol")
        bn.Settings().set_string(plugin.SETTING_DEFAULT_PRIORITY, "high")
        item = api.add_item(view, "Check memcpy", addr=0x400110, labels=["memcpy"])
        assert (item.addr, item.func_addr, item.owner, item.priority) == (0x400110, 0x400100, "carol", Priority.HIGH)
        assert api.items(view) == [item] and api.get_item(view, item.id) == item
        assert _tags(view) == [0x400110]
        general = api.add_item(view, "General", func_addr=None, priority="low", owner="")
        assert (general.addr, general.func_addr, general.owner, general.priority) == (None, None, "", Priority.LOW)
        explicit = api.add_item(view, "Explicit", addr=0x400110, func_addr=0x400200)
        assert explicit.func_addr == 0x400200

    def test_add_items_is_all_or_nothing(self, view):
        created = api.add_items(view, [{"title": "One", "addr": 0x400210}, {"title": "Two", "status": "done"}])
        assert [item.title for item in created] == ["One", "Two"] and created[0].func_addr == 0x400200
        with pytest.raises(ValidationError, match="title must not be empty"):
            api.add_items(view, [{"title": "Three"}, {"title": ""}])
        with pytest.raises(ValidationError, match="unknown work item fields: colour"):
            api.add_items(view, [{"title": "x", "colour": "red"}])
        with pytest.raises(ValidationError, match="needs a title"):
            api.add_items(view, [{}])
        assert [item.title for item in api.items(view)] == ["One", "Two"]

    def test_add_items_respects_the_capacity(self, view, monkeypatch):
        adapter.save_store(view, WorkListStore([make_item("a")], max_items=1))
        real = WorkListStore.__init__

        def small(self, items=(), **kwargs):
            kwargs["max_items"] = 1
            real(self, items, **kwargs)

        monkeypatch.setattr(WorkListStore, "__init__", small)
        with pytest.raises(CapacityError):
            api.add_item(view, "too many")

    def test_update_item(self, view):
        item = api.add_item(view, "Movable", addr=0x400110)
        moved = api.update_item(view, item.id, addr=0x400210, title="Moved")
        assert (moved.title, moved.addr, moved.func_addr) == ("Moved", 0x400210, 0x400200)
        assert _tags(view) == [0x400210]
        detached = api.update_item(view, item.id, addr=None)
        assert (detached.addr, detached.func_addr) == (None, None)
        relinked = api.update_item(view, item.id, addr=0x400110, func_addr=0x400200)
        assert relinked.func_addr == 0x400200
        same = api.update_item(view, item.id, title="Moved")
        assert same == relinked  # nothing changed, nothing written
        with pytest.raises(ValidationError, match="unknown or read-only work item fields: created"):
            api.update_item(view, item.id, created="2026-01-01T00:00:00Z")
        with pytest.raises(NotFoundError):
            api.update_item(view, "missing", title="x")

    def test_set_status_and_delete(self, view):
        item = api.add_item(view, "Task", addr=0x400110)
        assert api.set_status(view, item.id, "done").status is Status.DONE
        assert _tags(view) == []
        api.set_status(view, item.id, Status.TODO)
        assert api.delete_item(view, item.id).id == item.id
        assert api.items(view) == [] and _tags(view) == []

    def test_query(self, view):
        api.add_item(view, "Decrypt", addr=0x400110, priority="critical", labels=["crypto"])
        api.add_item(view, "Done", status="done")
        api.add_item(view, "Helper", addr=0x400210)
        assert [item.title for item in api.query(view, "fn:main")] == ["Decrypt"]
        assert [item.title for item in api.query(view, "status:open")] == ["Decrypt", "Helper"]
        assert [item.title for item in api.query(view)] == ["Decrypt", "Helper", "Done"]
        with pytest.raises(ValidationError):
            api.query(view, "status:bogus")

    def test_query_looks_up_function_names_only_where_needed(self, view, monkeypatch):
        items = [make_item(f"d{n}", f"Done {n}", addr=0x400110, status="done") for n in range(30)]
        items += [make_item("o1", "Open one", addr=0x400110), make_item("o2", "Open two", addr=0x400210)]
        adapter.save_store(view, WorkListStore(items))
        looked_up: list[list[str]] = []
        real = adapter.resolve_functions

        def counting(bv, wanted, **kwargs):
            looked_up.append(sorted(item.id for item in wanted))
            return real(bv, wanted, **kwargs)

        monkeypatch.setattr(adapter, "resolve_functions", counting)

        def query(text):
            looked_up.clear()
            return sorted(item.id for item in api.query(view, text))

        assert query("status:open") == ["o1", "o2"] and looked_up == []  # no name needed: none looked up
        assert query("") == sorted(item.id for item in items) and looked_up == []
        assert query("status:open fn:main") == ["o1"] and looked_up == [["o1", "o2"]]
        assert query("status:open help") == ["o2"] and looked_up == [["o1", "o2"]]
        assert query("fn:main") == sorted(["o1"] + [f"d{n}" for n in range(30)])
        assert len(looked_up[0]) == len(items)  # nothing else narrows the query: every item is looked up

    def test_sync_tags(self, view):
        adapter.save_store(view, WorkListStore([make_item("a", addr=0x400110)]))
        assert api.sync_tags(view).added == 1

    def test_busy(self, view, monkeypatch):
        monkeypatch.setattr(api, "LOCK_TIMEOUT", 0.01)
        lock = adapter.session_lock(view)
        held = threading.Event()
        release = threading.Event()

        def hold():
            with lock:
                held.set()
                release.wait(5)

        thread = threading.Thread(target=hold)
        thread.start()
        held.wait(5)
        try:
            with pytest.raises(api.BusyError, match="still running"):
                api.add_item(view, "x")
        finally:
            release.set()
            thread.join(5)
        assert isinstance(api.BusyError("x"), WorkListError)
        assert not lock.locked()

    def test_newer_lists_are_refused(self, view):
        view.store_metadata(adapter.METADATA_KEY, '{"format": "work-list", "schema": 7, "items": []}')
        with pytest.raises(adapter.AdapterError, match="cannot be used"):
            api.items(view)
        with pytest.raises(adapter.AdapterError, match="cannot be used"):
            api.add_item(view, "x")
        assert not adapter.session_lock(view).locked()
