"""Python API of Work List for scripts and other plugins.

Binary Ninja imports plugins under a name of its choosing, so Work List also makes
this module importable as ``work_list_api`` once it is loaded::

    import work_list_api as wl

    item = wl.add_item(bv, "Check this memcpy", addr=here, labels=["memcpy"])
    for item in wl.query(bv, "status:open label:memcpy"):
        print(item.short_id, item.title)
    wl.set_status(bv, item.id, "done")

Every function works on the list stored in ``bv`` the way the commands do: it
takes the per-file lock (waiting up to :data:`LOCK_TIMEOUT` seconds for a running
Work List operation), refuses lists written by a newer Work List, saves once per
call and updates the "Work List" tags when that setting is on.  Items are
immutable :class:`~.core.models.WorkItem` objects; errors are
:class:`~.core.errors.WorkListError` subclasses.
"""

from __future__ import annotations

import contextlib
from typing import Any, Iterable, Iterator, Mapping

from . import bn_adapter as adapter
from . import plugin as _plugin
from .core.errors import ValidationError, WorkListError
from .core.models import Priority, Status, WorkItem
from .core.query import parse_query
from .core.store import WorkListStore

__all__ = [
    "LOCK_TIMEOUT",
    "BusyError",
    "Priority",
    "Status",
    "WorkItem",
    "WorkListError",
    "add_item",
    "add_items",
    "delete_item",
    "get_item",
    "items",
    "query",
    "set_status",
    "sync_tags",
    "update_item",
]

LOCK_TIMEOUT = 10.0
"""Seconds to wait for another Work List operation on the same file."""

_AUTO: Any = object()
_ITEM_KEYS = frozenset({"title", "addr", "func_addr", "status", "priority", "owner", "labels", "notes"})


class BusyError(WorkListError):
    """Another Work List operation kept the file busy for longer than LOCK_TIMEOUT."""


@contextlib.contextmanager
def _locked(bv: Any) -> Iterator[WorkListStore]:
    lock = adapter.session_lock(bv)
    if not lock.acquire(timeout=LOCK_TIMEOUT):
        raise BusyError(f"another Work List operation is still running after {LOCK_TIMEOUT:g} seconds")
    try:
        yield _plugin._load(bv)
    finally:
        lock.release()
        _plugin._start_pending_tag_check(bv)  # a full tag check a save asked for runs in the background


def items(bv: Any) -> list[WorkItem]:
    """Every work item of ``bv``, in stored order."""
    return _plugin._load(bv).items()


def get_item(bv: Any, item_id: str) -> WorkItem:
    """The item with ``item_id`` (raises NotFoundError)."""
    return _plugin._load(bv).get(item_id)


def query(bv: Any, text: str = "") -> list[WorkItem]:
    """Items matching a search such as ``"status:open label:crypto fn:main key"``.

    The syntax is the one of Work List > Search...; the result is in report order
    (open first, then by priority and address).  Function names are looked up only
    when ``fn:`` or words need them, and only for the items the other criteria let
    through.
    """
    store = _plugin._load(bv)
    criteria = parse_query(text)
    return _plugin.REPORT_ORDER.apply(_plugin._matching(bv, store, criteria))


def _values(bv: Any, spec: Mapping[str, Any]) -> dict[str, Any]:
    unknown = set(spec) - _ITEM_KEYS
    if unknown:
        raise ValidationError(f"unknown work item fields: {', '.join(sorted(unknown))}")
    if "title" not in spec:
        raise ValidationError("a work item needs a title")
    defaults = _plugin._defaults()
    values = {
        "title": spec["title"],
        "status": spec.get("status", Status.TODO),
        "priority": spec.get("priority", defaults.priority),
        "owner": spec.get("owner", defaults.owner),
        "labels": spec.get("labels", ()),
        "notes": spec.get("notes", ""),
        "addr": spec.get("addr"),
    }
    func_addr = spec.get("func_addr", _AUTO)
    if func_addr is _AUTO:
        func_addr = adapter.function_start(bv, values["addr"]) if isinstance(values["addr"], int) else None
    values["func_addr"] = func_addr
    return values


def add_item(
    bv: Any,
    title: str,
    *,
    addr: int | None = None,
    func_addr: Any = _AUTO,
    status: Status | str = Status.TODO,
    priority: Priority | str | None = None,
    owner: str | None = None,
    labels: Iterable[str] = (),
    notes: str = "",
) -> WorkItem:
    """Add one item and return it.

    ``func_addr`` defaults to the start of the function containing ``addr``;
    ``priority`` and ``owner`` default to the Work List settings.
    """
    spec: dict[str, Any] = {"title": title, "addr": addr, "status": status, "labels": labels, "notes": notes}
    if func_addr is not _AUTO:
        spec["func_addr"] = func_addr
    if priority is not None:
        spec["priority"] = priority
    if owner is not None:
        spec["owner"] = owner
    return add_items(bv, [spec])[0]


def add_items(bv: Any, specs: Iterable[Mapping[str, Any]]) -> list[WorkItem]:
    """Add several items at once (one save, one tag update); all or nothing.

    Every spec is a mapping with ``title`` and optionally the keyword arguments
    of :func:`add_item`.
    """
    prepared = [_values(bv, spec) for spec in specs]
    with _locked(bv) as store:
        staged = WorkListStore(store.items(), max_items=store.max_items)
        created = [staged.create(**values) for values in prepared]
        _plugin._save(bv, staged, [item.addr for item in created])
    return created


def update_item(bv: Any, item_id: str, **changes: Any) -> WorkItem:
    """Change fields of an item (title, addr, func_addr, status, priority, owner, labels, notes).

    Changing ``addr`` without ``func_addr`` also recomputes the function.
    """
    unknown = set(changes) - _ITEM_KEYS
    if unknown:
        raise ValidationError(f"unknown or read-only work item fields: {', '.join(sorted(unknown))}")
    with _locked(bv) as store:
        current = store.get(item_id)
        if "addr" in changes and "func_addr" not in changes and changes["addr"] != current.addr:
            addr = changes["addr"]
            changes["func_addr"] = adapter.function_start(bv, addr) if isinstance(addr, int) else None
        updated = store.update(item_id, **changes)
        if updated is not current:
            _plugin._save(bv, store, [current.addr, updated.addr])
    return updated


def set_status(bv: Any, item_id: str, status: Status | str) -> WorkItem:
    """Change the status of an item."""
    return update_item(bv, item_id, status=status)


def delete_item(bv: Any, item_id: str) -> WorkItem:
    """Delete an item and return it."""
    with _locked(bv) as store:
        removed = store.delete(item_id)
        _plugin._save(bv, store, [removed.addr])
    return removed


def sync_tags(bv: Any) -> adapter.TagSyncSummary:
    """Make every "Work List" tag match the open items (like Work List > Sync Tags)."""
    with _locked(bv) as store:
        summary = adapter.sync_tags(bv, store.items())
        _plugin._mark_tags_checked(bv)
        return summary
