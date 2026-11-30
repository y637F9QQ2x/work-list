"""Three-way merge of work lists for collaboration.

Items are matched by id.  For every id the base (common ancestor), local and remote
versions decide the outcome:

* added on one side -> kept; added on both sides -> merged field by field;
* deleted on one side and unchanged on the other -> deleted;
* deleted on one side and changed on the other -> conflict;
* changed on one side -> that side's version;
* changed on both sides -> merged field by field: a field changed on one side only
  takes that change, a field changed differently on both sides is a conflict.

The location (``addr`` together with ``func_addr``) merges as one value, so the
result never pairs an address from one side with a function from the other.
Labels merge as sets (additions and removals from both sides are combined; labels
that differ only in case are the same label) and never conflict unless the result
would exceed the label limit.  ``created`` keeps the earliest known value when both
sides disagree, ``updated`` the latest.  Conflicts are resolved in favour of
``prefer`` (local by default; ``resolutions`` can choose a side per id, or per
field of an id) and reported in :attr:`MergeResult.conflicts`, so a caller can show
them or merge again with other choices.  "Changed" always means a difference in content; a different
``updated`` timestamp alone is not a change.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field, replace
from typing import Any, Iterable, Mapping

from .errors import MergeError
from .models import MAX_LABELS, WorkItem, changed_fields

__all__ = ["Conflict", "ConflictKind", "MergeResult", "SCALAR_FIELDS", "Side", "three_way_merge"]

SCALAR_FIELDS: tuple[str, ...] = ("title", "addr", "func_addr", "status", "priority", "owner", "notes")
"""Fields merged as single values (``labels`` and the timestamps have own rules).

``addr`` and ``func_addr`` are merged together, as one location."""

_LOCATION = ("addr", "func_addr")


class ConflictKind(enum.Enum):
    ADD_ADD = "add/add"
    """Both sides added the id with different content."""
    MODIFY_MODIFY = "modify/modify"
    """Both sides changed the same field to different values."""
    MODIFY_DELETE = "modify/delete"
    """Changed locally, deleted remotely."""
    DELETE_MODIFY = "delete/modify"
    """Deleted locally, changed remotely."""


class Side(enum.Enum):
    LOCAL = "local"
    REMOTE = "remote"


@dataclass(frozen=True)
class Conflict:
    """One id whose versions could not be combined automatically.

    ``fields`` lists the conflicting fields (for delete conflicts: the fields the
    surviving side changed).  ``resolution`` is the side whose version was used;
    when the conflict was resolved field by field, ``field_resolutions`` maps each
    conflicting field to its side and ``resolution`` is the side of most fields.
    """

    item_id: str
    kind: ConflictKind
    base: WorkItem | None
    local: WorkItem | None
    remote: WorkItem | None
    fields: tuple[str, ...] = ()
    resolution: Side = Side.LOCAL
    field_resolutions: tuple[tuple[str, Side], ...] = ()


@dataclass(frozen=True)
class MergeResult:
    """``merged`` holds the result (local order first, then remote additions).

    ``added``, ``removed`` and ``changed`` list ids relative to the local input.
    """

    merged: list[WorkItem]
    conflicts: list[Conflict]
    added: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)

    @property
    def clean(self) -> bool:
        return not self.conflicts


def _side(value: Any) -> Side:
    if isinstance(value, Side):
        return value
    if isinstance(value, str):
        for side in Side:
            if side.value == value.strip().lower():
                return side
    raise MergeError(f"prefer must be 'local' or 'remote', not {value!r}")


def _index(items: Iterable[WorkItem], name: str) -> dict[str, WorkItem]:
    if isinstance(items, (str, bytes, dict)):
        raise MergeError(f"{name} must be a list of work items")
    try:
        iterator = iter(items)
    except TypeError:
        raise MergeError(f"{name} must be a list of work items") from None
    result: dict[str, WorkItem] = {}
    for item in iterator:
        if not isinstance(item, WorkItem):
            raise MergeError(f"{name} contains {type(item).__name__} instead of a WorkItem")
        if item.id in result:
            raise MergeError(f"{name} contains the id {item.id!r} more than once")
        result[item.id] = item
    return result


def _spellings(labels: Iterable[str]) -> dict[str, str]:
    return {label.casefold(): label for label in labels}


def _merge_labels(base: Iterable[str], local: Iterable[str], remote: Iterable[str]) -> set[str]:
    """Set merge on case-insensitive keys; a changed spelling wins over the base one."""
    b, l, r = _spellings(base), _spellings(local), _spellings(remote)
    keys = (l.keys() & r.keys()) | (l.keys() - b.keys()) | (r.keys() - b.keys())
    result = set()
    for key in keys:
        if key in l and (l[key] != b.get(key) or key not in r):
            result.add(l[key])
        else:
            result.add(r[key])
    return result


def _pick(base: Any, local: Any, remote: Any, has_base: bool) -> tuple[Any, bool]:
    """Three-way choice for one value: ``(value, conflict)``; local on conflict."""
    if local == remote:
        return local, False
    if has_base and local == base:
        return remote, False
    if has_base and remote == base:
        return local, False
    return local, True


def _merge_fields(
    base: WorkItem | None, local: WorkItem, remote: WorkItem, prefer: Side, by_field: Mapping[str, Side]
) -> tuple[WorkItem, tuple[str, ...]]:
    has_base = base is not None
    values: dict[str, Any] = {}
    conflicts: list[str] = []

    def winner_of(name: str) -> WorkItem:
        return local if _field_side(name, prefer, by_field) is Side.LOCAL else remote

    for name in SCALAR_FIELDS:
        if name == "func_addr":
            continue  # merged with addr
        if name == "addr":
            mine, theirs = (local.addr, local.func_addr), (remote.addr, remote.func_addr)
            original = (base.addr, base.func_addr) if base is not None else None
            location, conflict = _pick(original, mine, theirs, has_base)
            if conflict:
                conflicts.extend(field_name for index, field_name in enumerate(_LOCATION) if mine[index] != theirs[index])
                winner = winner_of("addr")
                location = (winner.addr, winner.func_addr)
            values["addr"], values["func_addr"] = location
            continue
        base_value = getattr(base, name, None)
        value, conflict = _pick(base_value, getattr(local, name), getattr(remote, name), has_base)
        if conflict:
            conflicts.append(name)
            value = getattr(winner_of(name), name)
        values[name] = value
    labels = _merge_labels(base.labels if base is not None else (), local.labels, remote.labels)
    if len(labels) > MAX_LABELS:
        conflicts.append("labels")
        labels = set(winner_of("labels").labels)
    created, conflict = _pick(getattr(base, "created", None), local.created, remote.created, has_base)
    if conflict:
        created = min((stamp for stamp in (local.created, remote.created) if stamp), default="")
    merged = replace(
        local,
        labels=sorted(labels),
        created=created,
        updated=max(local.updated, remote.updated),
        **values,
    )
    return merged, tuple(conflicts)


def _newer(local: WorkItem, remote: WorkItem) -> WorkItem:
    """Identical content on both sides: keep local, with the later ``updated``."""
    if remote.updated > local.updated:
        return replace(local, updated=remote.updated)
    return local


def _field_choice(
    fields: tuple[str, ...], prefer: Side, by_field: Mapping[str, Side]
) -> tuple[Side, tuple[tuple[str, Side], ...]]:
    """The overall side and the per-field sides of a conflict resolved field by field."""
    if not by_field:
        return prefer, ()
    chosen = tuple((name, _field_side(name, prefer, by_field)) for name in fields)
    mine = sum(1 for _, side in chosen if side is Side.LOCAL)
    return (Side.LOCAL if mine * 2 >= len(chosen) else Side.REMOTE), chosen


def _field_side(name: str, prefer: Side, by_field: Mapping[str, Side]) -> Side:
    """The side chosen for a field; ``addr`` and ``func_addr`` share one choice."""
    names = ("addr", "func_addr") if name in ("addr", "func_addr") else (name,)
    return next((by_field[other] for other in names if other in by_field), prefer)


def _merge_one(
    item_id: str,
    base: WorkItem | None,
    local: WorkItem | None,
    remote: WorkItem | None,
    prefer: Side,
    by_field: Mapping[str, Side] | None = None,
) -> tuple[WorkItem | None, Conflict | None]:
    by_field = by_field or {}
    if local is not None and remote is not None:
        if local.same_content(remote):
            return _newer(local, remote), None
        if base is not None:
            if remote.same_content(base):
                return local, None
            if local.same_content(base):
                return remote, None
        merged, fields = _merge_fields(base, local, remote, prefer, by_field)
        if not fields:
            return merged, None
        kind = ConflictKind.ADD_ADD if base is None else ConflictKind.MODIFY_MODIFY
        side, chosen = _field_choice(fields, prefer, by_field)
        return merged, Conflict(item_id, kind, base, local, remote, fields, side, chosen)
    if local is not None:
        if base is None:
            return local, None  # added locally
        if local.same_content(base):
            return None, None  # deleted remotely, untouched locally
        fields = changed_fields(base, local)
        conflict = Conflict(item_id, ConflictKind.MODIFY_DELETE, base, local, None, fields, prefer)
        return (local if prefer is Side.LOCAL else None), conflict
    assert remote is not None  # every id comes from the local or the remote side
    if base is None:
        return remote, None  # added remotely
    if remote.same_content(base):
        return None, None  # deleted locally, untouched remotely
    fields = changed_fields(base, remote)
    conflict = Conflict(item_id, ConflictKind.DELETE_MODIFY, base, None, remote, fields, prefer)
    return (remote if prefer is Side.REMOTE else None), conflict


def _resolutions(value: Mapping[str, Any] | None) -> tuple[dict[str, Side], dict[str, dict[str, Side]]]:
    """``(side per id, side per field per id)`` from the ``resolutions`` argument."""
    if value is None:
        return {}, {}
    if not isinstance(value, Mapping):
        raise MergeError("resolutions must map item ids to 'local', 'remote' or a mapping of fields to them")
    sides: dict[str, Side] = {}
    fields: dict[str, dict[str, Side]] = {}
    for item_id, choice in value.items():
        if isinstance(choice, Mapping):
            fields[str(item_id)] = {str(name): _side(side) for name, side in choice.items()}
        else:
            sides[str(item_id)] = _side(choice)
    return sides, fields


def three_way_merge(
    base: Iterable[WorkItem],
    local: Iterable[WorkItem],
    remote: Iterable[WorkItem],
    *,
    prefer: Side | str = Side.LOCAL,
    resolutions: Mapping[str, Any] | None = None,
) -> MergeResult:
    """Merge ``local`` and ``remote`` changes made since ``base`` (see module docs).

    ``resolutions`` maps item ids to the side that wins their conflicts, or to a
    mapping of field names to sides (``addr`` and ``func_addr`` go together; fields
    not named, and delete conflicts, follow ``prefer``); other conflicts go to
    ``prefer``.  Raises :class:`MergeError` if an input is not a
    collection of work items or contains an id twice.  The result is
    deterministic for given inputs.
    """
    side = _side(prefer)
    chosen, chosen_fields = _resolutions(resolutions)
    base_map = _index(base, "base")
    local_map = _index(local, "local")
    remote_map = _index(remote, "remote")
    order = list(local_map) + [item_id for item_id in remote_map if item_id not in local_map]
    merged: list[WorkItem] = []
    conflicts: list[Conflict] = []
    for item_id in order:
        outcome, conflict = _merge_one(
            item_id,
            base_map.get(item_id),
            local_map.get(item_id),
            remote_map.get(item_id),
            chosen.get(item_id, side),
            chosen_fields.get(item_id),
        )
        if conflict is not None:
            conflicts.append(conflict)
        if outcome is not None:
            merged.append(outcome)
    merged_ids = {item.id for item in merged}
    return MergeResult(
        merged=merged,
        conflicts=conflicts,
        added=[item.id for item in merged if item.id not in local_map],
        removed=[item_id for item_id in local_map if item_id not in merged_ids],
        changed=[
            item.id for item in merged if item.id in local_map and not item.same_content(local_map[item.id])
        ],
    )
